#!/usr/bin/env python3
"""Build Dictionarius's headword index (an FM-index) from dictionary data.

Reads headwords from a Kaikki/Wiktionary JSONL dump, a JSON file, or a plain
word list; normalizes them exactly like the app's search box; and writes:

  <out>.bin               the index the app loads straight into typed arrays
  <out>.golden.json       expected answers computed by brute force, used by
                          the TypeScript loader's tests
  <out>.safe-review.tsv   the words safe search hides, and visible ones worth a
                          look, most common first, with why
  <out>.labels.jsonl.gz   the meanings' labels safe search needs, to rebuild
                          from a word list without the dump (--labels)

The binary layout is specified in docs/index-format.md.

Every build verifies itself: it reads the .bin back and checks counts, prefix
ranges, exact lookups, locate, and extract against brute force. Any mismatch
stops the build with a non-zero exit code.

Usage:
  pip install -r scripts/requirements.txt
  python scripts/build_fm_index.py kaikki.org-dictionary-English.jsonl
  python scripts/build_fm_index.py words.txt --out /tmp/test --no-freq
"""

import argparse
import bisect
import gzip
import hashlib
import io
import json
import os
import random
import re
import struct
import sys
import tempfile
import time
import unicodedata
import zlib

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import safe_search_list  # noqa: E402

try:
    import regex  # supports \p{Diacritic}, the same rule as the app's normalize()
except ImportError:
    sys.exit("missing dependency: pip install regex")
try:
    from pydivsufsort import divsufsort
except ImportError:
    sys.exit("missing dependency: pip install pydivsufsort")
try:
    import orjson  # optional, ~5x faster JSON parsing for the multi-GB Kaikki dump

    loads = orjson.loads
except ImportError:
    loads = json.loads


# ---------------------------------------------------------------- format ----

MAGIC = b"DICTFMv1"
FORMAT_VERSION = 1
NORM_ID = "nfd-strip-diacritic-lower-trim/v1"
FLAG_FREQ = 1
FLAG_HOT = 2
FLAG_SHAPE = 4
FLAG_EXPLICIT = 8
TERM, SEP = 0x00, 0x01
BLOCK_SHIFT, SUPER_SHIFT = 8, 16
HEADER = struct.Struct("<8s9I48sI")  # 96 bytes; the last u32 is numHot
DEFAULT_HOT = 200_000

# wordfreq scores a phrase or compound at about its rarest part's frequency
# ("of a" = 7.08 like "of"; "going-to" = 5.93 like "going"), and an affix at
# its stem's ("-something" = 5.81). Subtract this much Zipf per extra part (as
# wordfreq splits it: spaces and hyphens) and once more for an affix, so these
# rank below comparable single words.
PHRASE_PENALTY = 1.0
SECTION = struct.Struct("<8sII")  # name, offset, byteLength


def log(msg):
    print(msg, flush=True)


def human(nbytes):
    for unit in ("B", "KB", "MB", "GB"):
        if nbytes < 1024:
            return f"{nbytes:.1f} {unit}"
        nbytes /= 1024
    return f"{nbytes:.1f} TB"


# --------------------------------------------------------- normalization ----

# String.prototype.trim() removes exactly these: JS WhiteSpace + LineTerminator.
JS_WHITESPACE = (
    "\t\n\v\f\r   "
    + "".join(chr(c) for c in range(0x2000, 0x200B))
    + "    　﻿"
)
DIACRITIC = regex.compile(r"\p{Diacritic}")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def normalize(s):
    """Mirror of src/normalize.ts: NFD, strip diacritics, lowercase, trim."""
    folded = DIACRITIC.sub("", unicodedata.normalize("NFD", s))
    return folded.lower().strip(JS_WHITESPACE)


# ---------------------------------------------------------------- inputs ----


def open_any(path):
    if path.lower().endswith(".gz"):
        return gzip.open(path, "rb")
    return open(path, "rb")


def detect_format(path):
    p = path.lower()
    if p.endswith((".jsonl", ".jsonl.gz", ".ndjson", ".ndjson.gz")):
        return "kaikki"
    if p.endswith((".json", ".json.gz")):
        return "json"
    return "wordlist"


# Safe search. Wiktionary labels each meaning; these labels (as wiktextract
# tags, or the categories they add) mark a meaning as vulgar or offensive.
# "derogatory", "pejorative" and plain "slang" are not enough on their own.
EXPLICIT_TAGS = frozenset({"vulgar", "offensive", "slur"})
EXPLICIT_CATEGORIES = frozenset({
    "English vulgarities", "English offensive terms", "English ethnic slurs", "English swear words",
})
# Further down a word's meanings, labels only flag it for review (see
# Labels.candidates): a slur, or a plainly offensive meaning. Hedged labels
# ("sometimes offensive", "dated, offensive") don't.
SLUR_TAGS = frozenset({"slur"})
SLUR_CATEGORIES = frozenset({"English ethnic slurs"})
HEDGES = frozenset({"sometimes", "possibly", "potentially", "occasionally", "dated", "archaic",
                    "obsolete", "historical", "rare"})
# Labels kept per meaning (and in the labels cache): the ones above and a few
# more a later rule might weigh. Categories are kept as "cat:<name>".
KEPT_TAGS = EXPLICIT_TAGS | SLUR_TAGS | HEDGES | {"derogatory", "pejorative", "ethnic", "slang", "often", "now"}
KEPT_CATEGORIES = EXPLICIT_CATEGORIES | SLUR_CATEGORIES
EXPLICIT_LABELS = EXPLICIT_TAGS | {"cat:" + c for c in EXPLICIT_CATEGORIES}
SLUR_LABELS = SLUR_TAGS | {"cat:" + c for c in SLUR_CATEGORIES}
BLOCKED = "blocked by hand"
CONTAINS = "contains a blocked fragment"
CANDIDATE = "a slur meaning further down"


def category_names(categories):
    """Category names, whether listed as strings (raw data) or {"name": ...}."""
    for c in categories or ():
        if isinstance(c, str):
            yield c
        elif isinstance(c, dict) and isinstance(c.get("name"), str):
            yield c["name"]


def meaning_of(sense):
    """(labels, base words) for one meaning: the labels that matter here, and
    the words it is an inflection or spelling of (form_of, alt_of). None for a
    meaning without a gloss."""
    if not isinstance(sense, dict):
        return None
    labels = {t for t in sense.get("tags") or () if isinstance(t, str) and t in KEPT_TAGS}
    labels.update("cat:" + c for c in category_names(sense.get("categories")) if c in KEPT_CATEGORIES)
    bases = frozenset(
        t["word"].strip(JS_WHITESPACE)
        for key in ("form_of", "alt_of")
        for t in sense.get(key) or ()
        if isinstance(t, dict) and isinstance(t.get("word"), str)
    )
    if labels & EXPLICIT_LABELS or bases or sense.get("glosses") or sense.get("raw_glosses"):
        return (frozenset(labels), bases)
    return None


def is_slur(labels):
    """A slur, or a plainly (not "sometimes") offensive meaning."""
    return bool(labels & SLUR_LABELS) or ("offensive" in labels and not labels & HEDGES)


class Labels:
    """What Wiktionary says each headword means, gathered while reading.

    A word is explicit when its main meaning (the first meaning of its first
    entry, as the page lists it) is labelled vulgar, offensive or a slur, or
    when its main meaning is just a plural, tense or spelling of such a word,
    or of one of those ("sand-niggers": the plural of a spelling). The links
    followed are only main meanings that are nothing but a form of another
    word, so an ordinary word is never reached: "is" is a form of "be", whose
    main meaning is "to exist". Labels further down a word's meanings hide
    nothing; a word with an innocent first meaning that is mostly known as a
    bad word goes on the hand-picked block list (data/safe-search.list)
    instead.

    `allow` (search keys, normalized) keeps words visible, and with them their
    plurals and tenses."""

    def __init__(self):
        self.main = {}  # word -> (labels, bases) of its main meaning
        self.marked = {}  # word -> labels of each meaning that carries any, in order
        self.names = set()  # words whose main meaning is a proper noun (part of speech "name")
        self.seen = False  # any entry carried meanings at all
        self.pos_seen = False  # any entry said its part of speech (so `names` is known)

    def add(self, obj):
        word = obj.get("word")
        senses = obj.get("senses")
        if not isinstance(word, str) or not isinstance(senses, list):
            return
        word = word.strip(JS_WHITESPACE)  # the same trim as headwords
        self.seen = True
        pos = obj.get("pos")
        if isinstance(pos, str):
            self.pos_seen = True
        for sense in senses:
            meaning = meaning_of(sense)
            if meaning is None:
                continue
            if word not in self.main:
                self.main[word] = meaning  # the first meaning of the first entry
                if pos == "name":
                    self.names.add(word)
            if meaning[0]:
                self.marked.setdefault(word, []).append(meaning[0])

    def explicit_reasons(self, allow=frozenset()):
        """Explicit words, each with why: "main meaning" or "form of <word>"."""
        def allowed(w):
            return bool(allow) and normalize(w) in allow

        reasons = {w: "main meaning" for w, (labels, _) in self.main.items()
                   if labels & EXPLICIT_LABELS and not allowed(w)}
        # Then the words whose main meaning is a form of explicit words only,
        # and their forms in turn.
        forms_of = {}
        for w, (_, bases) in self.main.items():
            for b in bases:
                forms_of.setdefault(b, []).append(w)
        todo = list(reasons)
        while todo:
            for w in forms_of.get(todo.pop(), ()):
                bases = self.main[w][1]
                if w not in reasons and all(b in reasons for b in bases) and not allowed(w):
                    reasons[w] = f"form of {min(bases)}"
                    todo.append(w)
        return reasons

    def explicit_words(self, allow=frozenset()):
        return set(self.explicit_reasons(allow))

    def candidates(self, reasons):
        """Words left visible that Wiktionary labels a slur, or plainly
        offensive, further down: for a person to judge (a bad word goes on the
        block list; "boy" doesn't)."""
        return {w: CANDIDATE for w, marks in self.marked.items()
                if w not in reasons and any(is_slur(labels) for labels in marks)}

    def save(self, path):
        """Write what the rules need (safe search, names), so the index can be
        rebuilt (or a rule changed) without reading the whole dump again.
        Words whose main meaning is plain, carries no labels and isn't a name
        are left out. A first line {"pos": true} says parts of speech were
        read, so a word missing from the names is known not to be one."""
        with open(path, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0) as gz:
            f = io.TextIOWrapper(gz, encoding="utf-8")  # mtime 0: the same labels give the same file
            if self.pos_seen:
                f.write('{"pos": true}\n')
            for w, (labels, bases) in self.main.items():
                marks = self.marked.get(w)
                name = w in self.names
                if not (labels or bases or marks or name):
                    continue
                row = {"w": w, "m": [sorted(labels), sorted(bases)]}
                if marks:
                    row["x"] = [sorted(m) for m in marks]
                if name:
                    row["n"] = 1
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            f.detach()

    @classmethod
    def load(cls, path):
        labels = cls()
        with open_any(path) as f:
            for line in f:
                row = loads(line)
                if "w" not in row:
                    labels.pos_seen = labels.pos_seen or row.get("pos") is True
                    continue
                labels.main[row["w"]] = (frozenset(row["m"][0]), frozenset(row["m"][1]))
                if row.get("x"):
                    labels.marked[row["w"]] = [frozenset(m) for m in row["x"]]
                if row.get("n"):
                    labels.names.add(row["w"])
        labels.seen = True
        return labels


def read_safe_search_list(text):
    """(allow, block, fragments), normalized, from the encoded hand-picked list
    (data/safe-search.list, see scripts/safe_search_list.py)."""
    sections = safe_search_list.parse(text)
    allow, block, fragments = (frozenset(normalize(w) for w in sections[name]) for name in safe_search_list.SECTIONS)
    both = allow & block
    if both:
        raise ValueError(f"{len(both)} word(s) both allowed and blocked")
    return allow, block, fragments


def explicit_keys(keys, forms_by_key, reasons, allow=frozenset(), block=frozenset(), fragments=frozenset()):
    """(id, reason) of each search key safe search hides: blocked keys, keys
    containing a blocked fragment, and keys whose most common written form is
    explicit (ties: the lowercase form). Call after word_frequencies(), which
    ranks forms."""
    out = []
    for i, key in enumerate(keys):
        if key in allow:
            continue
        if key in block:
            out.append((i, BLOCKED))
            continue
        if any(p in key for p in fragments):
            out.append((i, CONTAINS))
            continue
        word = main_form(key, forms_by_key[key])
        if word in reasons:
            out.append((i, reasons[word]))
    return out


def name_ids(keys, forms_by_key, names):
    """Ids of the search keys whose most common written form is a name (a
    proper noun), decided like explicit words: "turkey" ties with "Turkey"
    and stays a common word. Call after word_frequencies()."""
    return [i for i, key in enumerate(keys) if main_form(key, forms_by_key[key]) in names]


def bitset(ids, k):
    """A "bits" column: word id i is bit (i % 32) of little-endian u32 word i // 32."""
    words = np.zeros((k + 31) // 32, dtype="<u4")
    ids = np.asarray(ids, dtype=np.int64)
    np.bitwise_or.at(words, ids >> 5, (np.uint32(1) << (ids & 31).astype(np.uint32)))
    return words


def word_lengths(keys):
    """Characters (code points) per search key, as u8, capped at 255: the
    LEN column. The app counts letters before a match the same way."""
    return np.array([min(len(key), 255) for key in keys], dtype=np.uint8)


# LTRS column: bits 0-25 for a-z, then a hyphen, a space and an apostrophe
# (src/conditions.ts reads the same bits; ADR-0006).
LETTER_FLAGS = {"-": 26, " ": 27, "'": 28}


def letter_masks(keys):
    """Which letters each search key contains, as a u32 per word: the LTRS
    column. Bit i is letter chr(97 + i) for a-z, then LETTER_FLAGS."""
    out = np.zeros(len(keys), dtype="<u4")
    for i, key in enumerate(keys):
        mask = 0
        for ch in set(key):
            if "a" <= ch <= "z":
                mask |= 1 << (ord(ch) - 97)
            elif ch in LETTER_FLAGS:
                mask |= 1 << LETTER_FLAGS[ch]
        out[i] = mask
    return out


def candidate_keys(keys, forms_by_key, notes, hidden, allow=frozenset()):
    """(id, note) of each visible key with a form in `notes` (word -> why),
    for review: a key written another way ("as Name: main meaning") or
    labelled further down. Allowed keys have been reviewed already."""
    shut = {i for i, _ in hidden}
    wanted = {}
    for w, why in notes.items():
        wanted.setdefault(normalize(w), []).append((w, why))
    out = []
    for i, key in enumerate(keys):
        if i in shut or key in allow or key not in wanted:
            continue
        forms = display_forms(key, forms_by_key[key]) or [key]
        notes_here = dict(wanted[key])
        for f in forms:
            if f in notes_here:
                out.append((i, notes_here[f] if f == forms[0] else f"as {f}: {notes_here[f]}"))
                break
    return out


def safe_review_rows(keys, forms_by_key, freq, hidden, shown=()):
    """(Zipf, word, status, why) for every key safe search hides, and for each
    visible key worth a look (`hidden`, `shown`: (id, why) pairs), most common
    first, then alphabetical: the list to read through for mistakes."""
    rows = []
    for status, pairs in (("hidden", hidden), ("shown", shown)):
        for i, why in pairs:
            forms = display_forms(keys[i], forms_by_key[keys[i]])
            word = forms[0] if forms else keys[i]
            zipf = int(freq[i]) if freq is not None else 0
            rows.append((-zipf, re.sub(r"\s", " ", word), status, why))
    rows.sort()
    return [(f"{-z / 100:.2f}" if freq is not None else "", w, st, why) for z, w, st, why in rows]


class Collectors:
    """Hands each dictionary entry, as it is read, to several collectors
    (labels for safe search and names, definitions)."""

    def __init__(self, *collectors):
        self.collectors = collectors

    def add(self, obj):
        for collector in self.collectors:
            collector.add(obj)


def read_kaikki(path, lang, labels=None):
    """One JSON object per line; keep the top-level "word" of entries in `lang`,
    and tally their meanings' labels into `labels`."""
    words = []
    lines = 0
    started = time.time()
    with open_any(path) as f:
        for line in f:
            lines += 1
            if lines % 250_000 == 0:
                log(f"  {lines:,} lines read, {len(words):,} headwords ({time.time() - started:.0f}s)")
            line = line.strip()
            if not line:
                continue
            try:
                obj = loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if lang and obj.get("lang_code", lang) != lang:
                continue
            word = obj.get("word")
            if isinstance(word, str):
                words.append(word)
                if labels is not None:
                    labels.add(obj)
    log(f"  {lines:,} lines read")
    return words


def read_json(path, labels=None):
    """A JSON object (headwords are its keys) or a list of strings / {"word": ...}
    (objects may carry Kaikki-style "senses", tallied into `labels`)."""
    with open_any(path) as f:
        data = json.load(f)
    if isinstance(data, dict):
        return list(data.keys())
    words = []
    for item in data:
        if isinstance(item, str):
            words.append(item)
        elif isinstance(item, dict) and isinstance(item.get("word"), str):
            words.append(item["word"])
            if labels is not None:
                labels.add(item)
    return words


def read_wordlist(path):
    with open_any(path) as f:
        return [line.decode("utf-8", "replace") for line in f]


# ------------------------------------------------------------ word table ----


def build_word_table(raw_words):
    """Group raw headwords by normalized key; sort keys bytewise (= word IDs)."""
    forms_by_key = {}
    skipped = 0
    for word in raw_words:
        word = word.strip(JS_WHITESPACE)  # same trim as search keys (Python's misses U+FEFF)
        if not word or CONTROL.search(word):
            skipped += 1
            continue
        key = normalize(word)
        if not key:
            skipped += 1
            continue
        forms_by_key.setdefault(key, set()).add(word)

    pairs = sorted((key.encode("utf-8"), key) for key in forms_by_key)
    encoded = [p[0] for p in pairs]
    keys = [p[1] for p in pairs]
    return encoded, keys, forms_by_key, skipped


# Zipf frequency per display form, filled in by word_frequencies().
FORM_ZIPF = {}
# Written forms whose main meaning is explicit, filled in from the labels
# before display forms are ranked.
EXPLICIT_FORMS = set()


def main_form(key, forms):
    """The written form a key is judged by: its most common display form."""
    ranked = display_forms(key, forms)
    return ranked[0] if ranked else key


def display_forms(key, forms):
    """Display forms for a key, most frequent first, or None when the key
    itself is the only form. Ties: the plain key, then a form that isn't
    explicit (frequencies ignore case, so "Russian" ties with the slur
    spelling "RuSSian"), then code-point order."""
    if forms == {key}:
        return None
    return sorted(forms, key=lambda f: (-FORM_ZIPF.get(f, 0.0), f != key, f in EXPLICIT_FORMS, f))


def word_frequencies(keys, forms_by_key):
    """Rank score x 100 per word: Zipf frequency (max over its display forms),
    minus PHRASE_PENALTY per extra part and for affixes. 0 = unknown; known
    words stay >= 1."""
    from wordfreq import tokenize, zipf_frequency

    freq = np.zeros(len(keys), dtype="<u2")
    started = time.time()
    for i, key in enumerate(keys):
        if i and i % 200_000 == 0:
            log(f"  frequencies: {i:,}/{len(keys):,} ({time.time() - started:.0f}s)")
        candidates = forms_by_key[key] | {key}
        for f in candidates:
            FORM_ZIPF[f] = zipf_frequency(f, "en")
        best = max(FORM_ZIPF[f] for f in candidates)
        if best > 0:
            extra = max(0, len(tokenize(key, "en")) - 1)
            if key.startswith("-") or key.endswith("-"):
                extra += 1  # an affix such as "-something" or "anti-"
            best = max(0.01, best - PHRASE_PENALTY * extra)
        freq[i] = round(best * 100)
    return freq


# Word shapes, which rank before frequency: one word first, then hyphenated
# words, then entries with spaces (phrases, names).
SHAPE_WORD, SHAPE_HYPHENATED, SHAPE_SPACED = 0, 1, 2
HYPHENS = "-\u2010\u2011\u2012\u2013\u2014"  # hyphen-minus, hyphens and dashes


def word_shape(key):
    """0 = one word, 1 = hyphenated (no spaces), 2 = contains whitespace."""
    if any(ch in JS_WHITESPACE for ch in key):
        return SHAPE_SPACED
    if any(ch in HYPHENS for ch in key):
        return SHAPE_HYPHENATED
    return SHAPE_WORD


def rank_order(freq, shape, k):
    """Word ids by rank: shape ascending, then score descending, then id
    (alphabetical) ascending."""
    ids = np.arange(k, dtype=np.int64)
    score = np.zeros(k, dtype=np.int64) if freq is None else -freq.astype(np.int64)
    return np.lexsort((ids, score, shape.astype(np.int64)))


# -------------------------------------------------------------- FM-index ----


def build_fm(encoded):
    """Return (n, bwt, C, dense, sparse, SUPER, BLOCK, SOFF, SPOS)."""
    text = bytes([SEP]) + bytes([SEP]).join(encoded) + bytes([SEP, TERM])
    n = len(text)
    if n >= 2**31:
        sys.exit(f"indexed text too large for format v1: {n:,} bytes")

    t = np.frombuffer(text, dtype=np.uint8)
    sa = divsufsort(text)
    bwt = t[(sa.astype(np.int64) - 1) % n]
    del sa

    counts = np.bincount(bwt, minlength=256).astype(np.int64)
    C = np.zeros(257, dtype="<u4")
    C[1:] = np.cumsum(counts)

    # Dense (block rank tables) when cheaper than a position list: count > n/512.
    present = [c for c in range(256) if counts[c] > 0]
    dense = [c for c in present if counts[c] * 4 > (n >> BLOCK_SHIFT) * 2]
    sparse = [c for c in present if c not in dense]

    num_blocks = (n >> BLOCK_SHIFT) + 1
    num_supers = (n >> SUPER_SHIFT) + 1
    blocks_per_super_shift = SUPER_SHIFT - BLOCK_SHIFT
    SUPER = np.zeros((num_supers, len(dense)), dtype="<u4")
    BLOCK = np.zeros((num_blocks, len(dense)), dtype="<u2")
    cum = np.zeros(n + 1, dtype=np.uint32)
    for d, c in enumerate(dense):
        np.cumsum(bwt == c, dtype=np.uint32, out=cum[1:])  # cum[i] = occ(c, i)
        sup = cum[:: 1 << SUPER_SHIFT][:num_supers]
        blk = cum[:: 1 << BLOCK_SHIFT][:num_blocks]
        relative = blk - sup[np.arange(num_blocks) >> blocks_per_super_shift]
        if relative.max(initial=0) > 0xFFFF:
            sys.exit("internal error: block count overflows u16")
        SUPER[:, d] = sup
        BLOCK[:, d] = relative
    del cum

    positions = [np.flatnonzero(bwt == c).astype("<u4") for c in sparse]
    SOFF = np.zeros(len(sparse) + 1, dtype="<u4")
    SOFF[1:] = np.cumsum([len(p) for p in positions]) if positions else []
    SPOS = np.concatenate(positions) if positions else np.zeros(0, dtype="<u4")

    return n, text, bwt, C, dense, sparse, SUPER, BLOCK, SOFF, SPOS


# ---------------------------------------------------------------- writer ----


def align8(x):
    return (x + 7) & ~7


def write_index(path, n, k, flags, dense, sparse, sections, num_hot):
    table_end = HEADER.size + len(sections) * SECTION.size
    offset = align8(table_end)
    entries = []
    payloads = []
    for name, array in sections:
        data = np.ascontiguousarray(array).tobytes()
        entries.append((name, offset, len(data)))
        payloads.append((offset, data))
        offset = align8(offset + len(data))

    with open(path, "wb") as f:
        f.write(
            HEADER.pack(
                MAGIC, FORMAT_VERSION, flags, n, k, BLOCK_SHIFT, SUPER_SHIFT,
                len(dense), len(sparse), len(sections), NORM_ID.encode("ascii"), num_hot,
            )
        )
        for name, off, length in entries:
            f.write(SECTION.pack(name.encode("ascii"), off, length))
        pos = table_end
        for off, data in payloads:
            f.write(b"\x00" * (off - pos))
            f.write(data)
            pos = off + len(data)
    return entries


# ------------------------------------------------- reader (verification) ----


class IndexReader:
    """Independent reader of the .bin, implementing docs/index-format.md."""

    def __init__(self, buf):
        (magic, version, self.flags, self.n, self.k, self.bshift, self.sshift,
         D, S, nsec, norm_id, self.num_hot) = HEADER.unpack_from(buf, 0)
        if magic != MAGIC or version != FORMAT_VERSION:
            raise ValueError("bad magic/version")
        if norm_id.rstrip(b"\x00").decode("ascii") != NORM_ID:
            raise ValueError("normalization rule mismatch")
        sections = {}
        for i in range(nsec):
            name, off, length = SECTION.unpack_from(buf, HEADER.size + i * SECTION.size)
            if off % 8 or off + length > len(buf):
                raise ValueError(f"bad section {name!r}")
            sections[name.rstrip(b"\x00").decode("ascii")] = (off, length)

        def view(name, dtype):
            off, length = sections[name]
            dt = np.dtype(dtype)
            return np.frombuffer(buf, dtype=dt, count=length // dt.itemsize, offset=off)

        self.C = [int(x) for x in view("C", "<u4")]
        self.bwt = view("BWT", np.uint8)
        self.dense_index = {int(c): d for d, c in enumerate(view("DSYM", np.uint8))}
        self.D = D
        self.SUPER = view("SUPER", "<u4").reshape(-1, D) if D else None
        self.BLOCK = view("BLOCK", "<u2").reshape(-1, D) if D else None
        soff = view("SOFF", "<u4")
        spos = view("SPOS", "<u4")
        self.sparse = {
            int(c): spos[soff[s]:soff[s + 1]] for s, c in enumerate(view("SSYM", np.uint8))
        }
        self.freq = view("FREQ", "<u2") if self.flags & FLAG_FREQ else None
        self.vids = view("VIDS", "<u4")
        self.voff = view("VOFF", "<u4")
        self.vblob = view("VBLOB", np.uint8)
        self.hot = view("HOTK", np.uint8) if self.flags & FLAG_HOT else None
        self.shape = view("SHAPE", np.uint8) if self.flags & FLAG_SHAPE else None
        self.explicit = view("EXPLICIT", "<u4") if self.flags & FLAG_EXPLICIT else None

    def hot_keys(self):
        """Keys of the top-ranked words, in rank order."""
        if self.hot is None:
            return []
        parts = self.hot.tobytes().split(bytes([SEP]))
        if parts[-1] != b"" or len(parts) - 1 != self.num_hot:
            raise ValueError("HOTK does not hold numHot SEP-terminated keys")
        return parts[:-1]

    def occ(self, c, i):
        d = self.dense_index.get(c)
        if d is not None:
            b = i >> self.bshift
            base = int(self.SUPER[i >> self.sshift, d]) + int(self.BLOCK[b, d])
            start = b << self.bshift
            if i > start:
                base += int(np.count_nonzero(self.bwt[start:i] == c))
            return base
        pos = self.sparse.get(c)
        return 0 if pos is None else int(np.searchsorted(pos, i, side="left"))

    def lf(self, row):
        c = int(self.bwt[row])
        return self.C[c] + self.occ(c, row)

    def range(self, pattern):
        lo, hi = 0, self.n
        for c in reversed(pattern):
            lo = self.C[c] + self.occ(c, lo)
            hi = self.C[c] + self.occ(c, hi)
            if lo >= hi:
                return 0, 0
        return lo, hi

    def prefix(self, q):
        lo, hi = self.range(bytes([SEP]) + q)
        base = self.C[SEP] + 1
        return (lo - base, hi - base) if hi > lo else None

    def exact(self, q):
        lo, hi = self.range(bytes([SEP]) + q + bytes([SEP]))
        return lo - self.C[SEP] - 1 if hi - lo == 1 else None

    def locate(self, row):
        while self.bwt[row] != SEP:
            row = self.lf(row)
        return self.occ(SEP, row) - 1

    def extract(self, word_id):
        row = self.C[SEP] + (0 if word_id == self.k - 1 else word_id + 2)
        out = bytearray()
        while self.bwt[row] != SEP:
            out.append(int(self.bwt[row]))
            row = self.lf(row)
        return bytes(reversed(out))

    def display(self, word_id):
        j = bisect.bisect_left(self.vids, word_id)
        if j < len(self.vids) and self.vids[j] == word_id:
            blob = self.vblob[self.voff[j]:self.voff[j + 1]].tobytes()
            return blob.decode("utf-8").split("\x00")
        return None


# ------------------------------------------------ brute force & checking ----


def count_overlapping(text, q):
    return sum(1 for _ in re.finditer(b"(?=" + re.escape(q) + b")", text))


def brute_prefix(encoded, q):
    lo = bisect.bisect_left(encoded, q)
    hi = bisect.bisect_left(encoded, q + b"\xff")  # UTF-8 never contains 0xFF
    return (lo, hi) if hi > lo else None


def brute_exact(encoded, q):
    i = bisect.bisect_left(encoded, q)
    return i if i < len(encoded) and encoded[i] == q else None


def random_substring(rng, keys, max_chars):
    key = rng.choice(keys)
    length = rng.randint(1, min(max_chars, len(key)))
    start = rng.randint(0, len(key) - length)
    return key[start:start + length]


class Checker:
    def __init__(self):
        self.passed = 0

    def equal(self, what, got, expected):
        if got != expected:
            sys.exit(f"VERIFY FAILED: {what}: got {got!r}, expected {expected!r}")
        self.passed += 1


def verify(reader, text, encoded, keys, forms_by_key, freq, shape, explicit_ids, rng, py_order):
    check = Checker()
    check.equal("shapes", reader.shape.tolist(), shape.tolist())
    if explicit_ids is not None:
        check.equal("explicit ids", reader.explicit.tolist(), explicit_ids)
    # Hot list = keys of the first numHot words in rank order. py_order is an
    # independent sort (Python's sorted, not numpy's lexsort used to build it).
    check.equal("hot keys in rank order", reader.hot_keys(),
                [encoded[i] for i in py_order[: reader.num_hot]])
    k = len(encoded)
    # Non-ASCII words are rare in English data but exercise the multi-byte and
    # sparse-symbol paths, so always check a batch of them on top of the sample.
    non_ascii = [i for i, w in enumerate(encoded) if max(w) >= 0x80]
    sample = rng.sample(range(k), min(300, k)) + rng.sample(non_ascii, min(200, len(non_ascii)))

    for _ in range(min(40, len(non_ascii))):  # mid-word queries around a non-ASCII char
        key = keys[rng.choice(non_ascii)]
        at = next(j for j, ch in enumerate(key) if ord(ch) >= 0x80)
        q = key[max(0, at - rng.randint(0, 1)): at + rng.randint(1, 2)].encode("utf-8")
        lo, hi = reader.range(q)
        check.equal(f"count({q!r})", hi - lo, count_overlapping(text, q))
        if hi - lo <= 400:
            got = sorted({reader.locate(row) for row in range(lo, hi)})
            check.equal(f"locate({q!r})", got, [i for i, w in enumerate(encoded) if q in w])

    for wid in sample:
        check.equal(f"extract({wid})", reader.extract(wid), encoded[wid])
        check.equal(f"exact({keys[wid]!r})", reader.exact(encoded[wid]), wid)
        check.equal(f"display({wid})", reader.display(wid),
                    display_forms(keys[wid], forms_by_key[keys[wid]]))
        if freq is not None:
            check.equal(f"freq({wid})", int(reader.freq[wid]), int(freq[wid]))
    for _ in range(100):  # mutated non-words
        q = (rng.choice(keys) + rng.choice("qzx")).encode("utf-8")
        check.equal(f"exact({q!r})", reader.exact(q), brute_exact(encoded, q))

    for _ in range(300):
        key = rng.choice(keys)
        q = key[: rng.randint(1, min(5, len(key)))].encode("utf-8")  # a real prefix
        check.equal(f"prefix({q!r})", reader.prefix(q), brute_prefix(encoded, q))

    located = 0
    for _ in range(150):
        q = random_substring(rng, keys, 7).encode("utf-8")
        lo, hi = reader.range(q)
        check.equal(f"count({q!r})", hi - lo, count_overlapping(text, q))
        if hi - lo <= 400 and located < 40:
            located += 1
            got = sorted({reader.locate(row) for row in range(lo, hi)})
            expected = [i for i, w in enumerate(encoded) if q in w]
            check.equal(f"locate({q!r})", got, expected)
    return check.passed


# ----------------------------------------------------------------- golden ---

NORMALIZATION_SAMPLES = [
    "Résumé", "naïve", "Ångström", "İstanbul", "ΟΔΟΣ", "Straße", "œuvre",
    "Hawaiʻi", "C#", "  padded ", "﻿bom", "ice cream", "Ǆemal",
]


def golden(reader, text, encoded, keys, forms_by_key, freq, shape, explicit_ids, rng, bin_sha256, py_order,
           names=None):
    k = len(encoded)
    out = {
        "file": {"sha256": bin_sha256, "version": FORMAT_VERSION, "normId": NORM_ID,
                 "n": reader.n, "numWords": k, "numHot": reader.num_hot},
        "normalize": [[s, normalize(s)] for s in NORMALIZATION_SAMPLES],
        "exact": [], "prefix": [], "substring": [], "extract": [], "display": [], "freq": [],
        "rank": [], "shape": [],
    }
    if explicit_ids is not None:
        flagged = set(explicit_ids)
        clean = [i for i in rng.sample(range(k), min(40, k)) if i not in flagged][:20]
        out["explicit"] = {"count": len(explicit_ids),
                           "ids": sorted(rng.sample(explicit_ids, min(20, len(explicit_ids)))),
                           "clean": sorted(clean)}
    # Word columns: lengths re-counted here, and names with some that aren't.
    sample = sorted(rng.sample(range(k), min(20, k)) + [0, k - 1])
    out["columns"] = {"LEN": [{"id": i, "value": min(len(keys[i]), 255)} for i in sample]}
    if names is not None:
        named = set(names)
        out["columns"]["NAME"] = {"count": len(names), "ids": sorted(rng.sample(names, min(20, len(names)))),
                                  "clean": [i for i in sample if i not in named]}
    # A few words of each shape.
    for s in (SHAPE_WORD, SHAPE_HYPHENATED, SHAPE_SPACED):
        ids = np.flatnonzero(shape == s).tolist()
        out["shape"] += [{"id": i, "shape": s} for i in sorted(rng.sample(ids, min(5, len(ids))))]
    # Word ids at sample positions of the rank order (shape, score desc, id asc),
    # including both sides of the hot-list boundary.
    ranks = {0, 1, 2, k - 1} | set(rng.sample(range(k), min(12, k)))
    if 0 < reader.num_hot < k:
        ranks |= {reader.num_hot - 1, reader.num_hot}
    out["rank"] = [{"rank": r, "id": int(py_order[r])} for r in sorted(ranks)]
    variant_ids = [i for i in range(k) if display_forms(keys[i], forms_by_key[keys[i]])]
    out["normalize"] += [[f, keys[i]] for i in rng.sample(variant_ids, min(10, len(variant_ids)))
                         for f in [rng.choice(sorted(forms_by_key[keys[i]]))]]

    for i in rng.sample(range(k), min(15, k)):
        out["exact"].append({"q": keys[i], "id": i})
    for _ in range(5):
        q = rng.choice(keys) + "qzx"
        out["exact"].append({"q": q, "id": brute_exact(encoded, q.encode("utf-8"))})

    for length in (1, 1, 2, 2, 3, 3, 4, 5, 6, 8):
        pool = [w for w in rng.sample(keys, min(50, k)) if len(w) >= length] or keys
        q = rng.choice(pool)[:length]
        r = brute_prefix(encoded, q.encode("utf-8"))
        out["prefix"].append({"q": q, "start": r[0] if r else None,
                              "count": (r[1] - r[0]) if r else 0})

    for max_chars in (1, 2, 3, 3, 4, 4, 5, 5, 6, 6, 7, 8):
        q = random_substring(rng, keys, max_chars)
        qb = q.encode("utf-8")
        ids = [i for i, w in enumerate(encoded) if qb in w]
        entry = {"q": q, "occurrences": count_overlapping(text, qb), "wordCount": len(ids)}
        if len(ids) <= 50:
            entry["wordIds"] = ids
        out["substring"].append(entry)
    out["substring"].append({"q": "qzxqzx", "occurrences": 0, "wordCount": 0, "wordIds": []})

    for i in sorted(rng.sample(range(k), min(12, k)) + [0, k - 1]):
        out["extract"].append({"id": i, "word": keys[i]})
    for i in rng.sample(variant_ids, min(10, len(variant_ids))):
        out["display"].append({"id": i, "forms": display_forms(keys[i], forms_by_key[keys[i]])})
    if freq is not None:
        for i in rng.sample(range(k), min(10, k)):
            out["freq"].append({"id": i, "zipf100": int(freq[i])})
    return out


# ------------------------------------------------------------------ main ----


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("input", help="Kaikki .jsonl[.gz], .json, or word list (.txt)")
    ap.add_argument("--format", choices=["auto", "kaikki", "json", "wordlist"], default="auto")
    ap.add_argument("--out", default="dist/headwords", help="output path without extension")
    ap.add_argument("--lang", default="en", help="Kaikki lang_code to keep (default: en)")
    ap.add_argument("--limit", type=int, help="use only the first N headwords (quick tests)")
    ap.add_argument("--no-freq", action="store_true", help="skip word frequencies")
    ap.add_argument("--hot", type=int, default=DEFAULT_HOT,
                    help=f"top-ranked words in the fast mid-word list (default {DEFAULT_HOT:,}; 0 = none)")
    ap.add_argument("--seed", type=int, default=1, help="seed for verification samples")
    ap.add_argument("--labels", help="read meanings' labels from a labels cache (<out>.labels.jsonl.gz "
                                     "of an earlier build) instead of the input")
    ap.add_argument("--safe-search-list", default=safe_search_list.PATH,
                    help="safe search's hand-picked list (default: data/safe-search.list; '' for none)")
    args = ap.parse_args()

    started = time.time()
    fmt = detect_format(args.input) if args.format == "auto" else args.format
    log(f"reading {args.input} ({fmt})")
    labels = Labels.load(args.labels) if args.labels else Labels()
    if args.labels:
        log(f"  labels from {args.labels}: {len(labels.main):,} words")
    # Definitions need the entries themselves: only a dump (or JSON with
    # "senses") has them, not a word list rebuilt with --labels.
    from definitions import (LAYERS, DefinitionSpool, cpu_cores, layer_path, packing_tables, read_definitions,
                             write_definitions)
    spool = None if args.labels else DefinitionSpool(tempfile.TemporaryFile())
    collect = None if args.labels else Collectors(labels, spool)
    if fmt == "kaikki":
        raw = read_kaikki(args.input, args.lang, collect)
    elif fmt == "json":
        raw = read_json(args.input, collect)
    else:
        raw = read_wordlist(args.input)
    if args.limit:
        raw = raw[: args.limit]

    encoded, keys, forms_by_key, skipped = build_word_table(raw)
    k = len(keys)
    if k == 0:
        sys.exit("no headwords found")
    n_variants = sum(1 for key in keys if display_forms(key, forms_by_key[key]))
    log(f"  {len(raw):,} headwords read, {skipped:,} skipped, {k:,} unique search keys, "
        f"{n_variants:,} with display forms")

    freq = None
    if not args.no_freq:
        try:
            freq = word_frequencies(keys, forms_by_key)
        except ImportError:
            log("  wordfreq not installed, skipping frequencies (pip install wordfreq)")

    # Safe search's rule, worked out now: it also breaks ties between display forms.
    reasons, allow, block, fragments = {}, frozenset(), frozenset(), frozenset()
    if labels.seen:
        if args.safe_search_list:
            with open(args.safe_search_list, encoding="utf-8") as f:
                allow, block, fragments = read_safe_search_list(f.read())
            log(f"  safe search hand-picked list: {len(allow):,} allowed, {len(block):,} blocked, "
                f"{len(fragments):,} fragment(s)")
        reasons = labels.explicit_reasons(allow)
        EXPLICIT_FORMS.update(reasons)

    log("building FM-index")
    n, text, bwt, C, dense, sparse, SUPER, BLOCK, SOFF, SPOS = build_fm(encoded)

    vids, voff, blobs = [], [0], []
    for i, key in enumerate(keys):
        forms = display_forms(key, forms_by_key[key])
        if forms:
            blob = b"\x00".join(f.encode("utf-8") for f in forms)
            vids.append(i)
            blobs.append(blob)
            voff.append(voff[-1] + len(blob))

    sections = [
        ("C", C),
        ("BWT", bwt),
        ("DSYM", np.array(dense, dtype=np.uint8)),
        ("SUPER", SUPER),
        ("BLOCK", BLOCK),
        ("SSYM", np.array(sparse, dtype=np.uint8)),
        ("SOFF", SOFF),
        ("SPOS", SPOS),
    ]
    if freq is not None:
        sections.append(("FREQ", freq))
    sections += [
        ("VIDS", np.array(vids, dtype="<u4")),
        ("VOFF", np.array(voff, dtype="<u4")),
        ("VBLOB", np.frombuffer(b"".join(blobs), dtype=np.uint8)),
    ]
    shape = np.array([word_shape(key) for key in keys], dtype=np.uint8)
    sections.append(("SHAPE", shape))
    # Which keys, in which order: the definitions file carries the same hash,
    # so the app can tell the two files belong together.
    keys_hash = hashlib.sha256(bytes([SEP]).join(encoded)).digest()
    sections.append(("KEYHASH", np.frombuffer(keys_hash, dtype=np.uint8)))

    # Safe search: a key is explicit when its most common written form is.
    explicit_ids = None
    if labels.seen:
        hidden = explicit_keys(keys, forms_by_key, reasons, allow, block, fragments)
        shown = candidate_keys(keys, forms_by_key, {**labels.candidates(reasons), **reasons}, hidden, allow)
        explicit_ids = [i for i, _ in hidden]
        sections.append(("EXPLICIT", np.array(explicit_ids, dtype="<u4")))

    # Per-word columns the app filters by (see "Word columns" in docs/index-format.md).
    lengths = word_lengths(keys)
    sections.append(("LEN", lengths))
    sections.append(("LTRS", letter_masks(keys)))
    names = None
    if labels.pos_seen:  # without parts of speech, which words are names isn't known
        names = name_ids(keys, forms_by_key, labels.names)
        sections.append(("NAME", bitset(names, k)))
        log(f"  names: {len(names):,} of {k:,} words")

    # Hot list: keys of the top-ranked words, in rank order, each ending in SEP.
    # The app scans it with a plain string search, so mid-word hits come out
    # already ranked; the ids are recomputed in the app from FREQ.
    num_hot = min(max(args.hot, 0), k)
    if num_hot:
        hot_ids = rank_order(freq, shape, k)[:num_hot]
        hot_blob = b"".join(encoded[i] + bytes([SEP]) for i in hot_ids)
        sections.append(("HOTK", np.frombuffer(hot_blob, dtype=np.uint8)))

    flags = (FLAG_FREQ if freq is not None else 0) | (FLAG_HOT if num_hot else 0) | FLAG_SHAPE
    flags |= FLAG_EXPLICIT if explicit_ids is not None else 0
    out_dir = os.path.dirname(os.path.abspath(args.out))
    os.makedirs(out_dir, exist_ok=True)
    bin_path = args.out + ".bin"
    entries = write_index(bin_path, n, k, flags, dense, sparse, sections, num_hot)
    with open(bin_path, "rb") as f:
        buf = f.read()
    sha = hashlib.sha256(buf).hexdigest()

    log("verifying against brute force")
    reader = IndexReader(buf)
    rng = random.Random(args.seed)
    score = (lambda i: -int(freq[i])) if freq is not None else (lambda i: 0)
    # Independent of rank_order(): Python's sort, and the shape rule re-applied
    # with regexes (JS_WHITESPACE is the set JavaScript's \s matches).
    spaced = re.compile("[" + re.escape(JS_WHITESPACE) + "]")
    hyphen = re.compile("[" + re.escape(HYPHENS) + "]")
    py_shape = [2 if spaced.search(key) else 1 if hyphen.search(key) else 0 for key in keys]
    py_order = sorted(range(k), key=lambda i: (py_shape[i], score(i), i))
    passed = verify(reader, text, encoded, keys, forms_by_key, freq, shape, explicit_ids, rng, py_order)
    log(f"  OK: {passed:,} checks passed")

    # Definitions, by word id, for every key with any (docs/definitions-format.md).
    definitions_path = None
    if spool is not None and spool.where:
        definitions_path = args.out + ".definitions.bin"
        with_definitions = []

        def note(pairs):
            for i, found in pairs:
                with_definitions.append(i)
                yield i, found

        # Two passes over the spool: what all words share (word classes, link templates), then the words.
        tables = packing_tables(found for _, found in spool.by_key(keys, forms_by_key, display_forms))
        blocks = write_definitions(definitions_path, keys, note(spool.by_key(keys, forms_by_key, display_forms)),
                                   keys_hash, tables)
        log(f"  definitions: {len(with_definitions):,} of {k:,} words, {blocks:,} blocks a file, "
            f"compressed on {cpu_cores()} cores")
        for path in [definitions_path] + [layer_path(definitions_path, kind) for kind in LAYERS]:
            log(f"    {os.path.basename(path):<34}{human(os.path.getsize(path)):>12}")

    golden_path = args.out + ".golden.json"
    data = golden(reader, text, encoded, keys, forms_by_key, freq, shape, explicit_ids,
                  random.Random(args.seed + 1), sha, py_order, names)
    data["keysHash"] = keys_hash.hex()
    if definitions_path:
        # Some words with definitions (read back from the file), and some without.
        pick = random.Random(args.seed + 2)
        ids = sorted(pick.sample(with_definitions, min(25, len(with_definitions))))
        found = read_definitions(definitions_path, keys, ids)["entries"]
        have = set(with_definitions)
        without = [i for i in pick.sample(range(k), min(40, k)) if i not in have][:5]
        data["definitions"] = {"ids": [{"id": i, "definitions": found[i]} for i in ids] + [
            {"id": i, "definitions": None} for i in sorted(without)]}
    with open(golden_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    review_path = None
    if explicit_ids is not None:
        review_path = args.out + ".safe-review.tsv"
        with open(review_path, "w", encoding="utf-8") as f:
            f.write("zipf\tword\tstatus\twhy\n")
            for row in safe_review_rows(keys, forms_by_key, freq, hidden, shown):
                f.write("\t".join(row) + "\n")
    labels_path = None
    if labels.seen and not args.labels:
        labels_path = args.out + ".labels.jsonl.gz"
        labels.save(labels_path)

    gz = len(zlib.compress(buf, 6))
    log("")
    log(f"{'headwords (search keys)':<26}{k:>14,}")
    if explicit_ids is not None:
        log(f"{'explicit (safe search)':<26}{len(explicit_ids):>14,}")
    log(f"{'indexed text n':<26}{n:>14,} bytes")
    log(f"{'alphabet':<26}{len(dense) + len(sparse):>14} byte values "
        f"({len(dense)} dense, {len(sparse)} sparse)")
    for name, _, length in entries:
        log(f"  {name:<24}{human(length):>14}")
    log(f"{'total .bin':<26}{human(len(buf)):>14}")
    log(f"{'gzip transfer (approx)':<26}{human(gz):>14}")
    log(f"{'sha256':<26}{sha}")
    log(f"wrote {bin_path}")
    log(f"wrote {golden_path}")
    if definitions_path:
        log(f"wrote {definitions_path} and its layers (definitions by word id)")
    if review_path:
        log(f"wrote {review_path} (what safe search hides, and words to look at; most common first)")
    if labels_path:
        log(f"wrote {labels_path} (labels cache: rebuild with --labels, without the dump)")
    log(f"done in {time.time() - started:.0f}s")


if __name__ == "__main__":
    main()
