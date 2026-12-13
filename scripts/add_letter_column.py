#!/usr/bin/env python3
"""Add the LTRS column (which letters each word has; ADR-0006) to a built headword
index, without the Wiktionary dump: the keys are read back out of the index itself
(its BWT, inverted), and the column is the one build_fm_index.py writes for them.
Every other section is copied byte for byte, so the word ids, KEYHASH and the
definitions files that pair with it are unchanged.

    python scripts/add_letter_column.py dist/headwords.bin

Replaces the file in place (an index that has LTRS already gets it written again).
Then update data/headwords.sha256 and upload the data as docs/development.md says.
"""

import argparse
import os
import struct
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(__file__))
from build_fm_index import HEADER, SECTION, SEP, align8, letter_masks  # noqa: E402

NUM_SECTIONS_AT = 40  # the header's u32 numSections (docs/index-format.md)


def read_sections(buf):
    """(name, bytes) of every section, in the file's order."""
    count = struct.unpack_from("<I", buf, NUM_SECTIONS_AT)[0]
    out = []
    for i in range(count):
        name, off, length = SECTION.unpack_from(buf, HEADER.size + i * SECTION.size)
        out.append((name.rstrip(b"\x00").decode("ascii"), bytes(buf[off:off + length])))
    return out


def keys_of(sections, k):
    """The k search keys, in id order, read back from the BWT: last-to-first mapping
    from the row of TERM's suffix walks the text backwards, one byte per step."""
    named = dict(sections)
    bwt = np.frombuffer(named["BWT"], dtype=np.uint8)
    n = len(bwt)
    # LF[i] = C[bwt[i]] + (occurrences of bwt[i] in bwt[:i]): a stable sort by byte gives it.
    order = np.argsort(bwt, kind="stable")
    lf = np.empty(n, dtype=np.int64)
    lf[order] = np.arange(n, dtype=np.int64)
    text = bytearray(n)
    row = 0  # the suffix "TERM": the text's last byte comes first
    lf_list = lf.tolist()
    bwt_bytes = named["BWT"]
    for i in range(n - 1, -1, -1):
        c = bwt_bytes[row]
        text[i - 1 if i > 0 else n - 1] = c
        row = lf_list[row]
    # The text: SEP w0 SEP w1 ... SEP w(k-1) SEP TERM.
    words = bytes(text[:-1]).split(bytes([SEP]))
    keys = [w.decode("utf-8") for w in words[1:-1]]
    if len(keys) != k:
        raise SystemExit(f"read {len(keys):,} keys back, the header says {k:,}")
    return keys


def write(path, header, sections):
    table_end = HEADER.size + len(sections) * SECTION.size
    offset = align8(table_end)
    placed = []
    for name, data in sections:
        placed.append((name, offset, data))
        offset = align8(offset + len(data))
    header = bytearray(header)
    struct.pack_into("<I", header, NUM_SECTIONS_AT, len(sections))
    folder = os.path.dirname(os.path.abspath(path))
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
        f.write(header)
        for name, off, data in placed:
            f.write(SECTION.pack(name.encode("ascii"), off, len(data)))
        pos = table_end
        for _, off, data in placed:
            f.write(b"\x00" * (off - pos))
            f.write(data)
            pos = off + len(data)
    os.replace(f.name, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("index", help="a headwords.bin built by build_fm_index.py")
    args = parser.parse_args()
    with open(args.index, "rb") as f:
        buf = f.read()
    fields = HEADER.unpack_from(buf, 0)
    k = fields[4]
    sections = [(name, data) for name, data in read_sections(buf) if name != "LTRS"]
    keys = keys_of(sections, k)
    masks = letter_masks(keys)
    # Beside LEN, as the builder places it.
    at = next((i + 1 for i, (name, _) in enumerate(sections) if name == "LEN"), len(sections))
    sections.insert(at, ("LTRS", masks.astype("<u4").tobytes()))
    write(args.index, buf[:HEADER.size], sections)
    print(f"{args.index}: LTRS added for {k:,} words ({masks.nbytes / 1e6:.1f} MB before compression)")


if __name__ == "__main__":
    main()
