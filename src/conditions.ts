/**
 * Conditions on a search's words, as sets over word ids (ADR-0006: the
 * FM-index finds a fragment's words; conditions are bitmaps beside it).
 *
 * Each fragment a condition names becomes the set of words containing it, a
 * bit per word id, worked out once and kept:
 * - a single letter a–z, or a hyphen, space or apostrophe, from the index's
 *   `LTRS` column when it has one (a mask per word: at once);
 * - anything else, and every letter when there's no `LTRS`, by walking the
 *   FM-index from each occurrence back to its word (as counting a search
 *   does): from a few milliseconds for a rare letter to about a second for
 *   "e" over 1.36 M words on a desktop. That work is done in slices
 *   (`Preparing.step`), so a newer keystroke never waits behind it.
 * A condition then compiles to one bitmap by whole-word AND / OR / NOT.
 */
import type { HeadwordIndex, OffsetWalk } from "./headword-index";
import { fragmentsOf, type Condition } from "./query";

/** Bits of the LTRS column past a–z (bits 0–25). */
export const LETTER_FLAGS: Readonly<Record<string, number>> = { "-": 26, " ": 27, "'": 28 };

/** The LTRS bit for a one-character fragment, or -1 when it has none. */
export function letterBit(fragment: string): number {
  if (fragment.length !== 1) return -1;
  const code = fragment.charCodeAt(0);
  if (code >= 97 && code <= 122) return code - 97;
  return LETTER_FLAGS[fragment] ?? -1;
}

/** How many fragments' words are kept (about 170 KB each for 1.36 M words). */
const KEEP = 48;

/** Work still to do before a condition can be compiled. */
export interface Preparing {
  /** Do about `budget` units of work; true once done. */
  step(budget: number): boolean;
}

export class Conditions {
  /** Words containing each fragment, most recently used last. */
  private readonly sets = new Map<string, Uint32Array>();
  /** Walks begun and not finished (a newer search took over): resumed when asked again. */
  private readonly walks = new Map<string, OffsetWalk>();
  private readonly letters: Uint32Array | null;
  private readonly words: number;

  constructor(private readonly index: HeadwordIndex) {
    this.letters = index.column("LTRS", "u32");
    this.words = (index.size + 31) >>> 5;
  }

  /** The work `condition` needs before `compile` answers at once; null when there's none. */
  prepare(condition: Condition | null): Preparing | null {
    const missing = [...fragmentsOf(condition)].filter((f) => !this.sets.has(f) && !this.fromColumn(f));
    if (missing.length === 0) return null;
    return {
      step: (budget) => {
        let left = budget;
        while (missing.length > 0 && left > 0) {
          const fragment = missing[0];
          const walk = this.walkFor(fragment);
          while (!walk.finished && left > 0) left -= Math.max(1, walk.step(left));
          if (!walk.finished) break;
          this.keep(fragment, this.collect(walk));
          this.walks.delete(fragment);
          missing.shift();
        }
        return missing.length === 0;
      },
    };
  }

  /** The words `condition` keeps, a bit per word id. Works out (all at once) whatever
   *  `prepare` would have. */
  keeps(condition: Condition): Uint32Array {
    const work = this.prepare(condition);
    if (work) while (!work.step(Infinity));
    return this.evaluate(condition);
  }

  private evaluate(c: Condition): Uint32Array {
    switch (c.kind) {
      case "has":
        return this.wordsWith(c.text);
      case "not": {
        const of = this.evaluate(c.of);
        const out = new Uint32Array(this.words);
        for (let w = 0; w < out.length; w++) out[w] = ~of[w];
        return this.trim(out);
      }
      case "and":
      case "or": {
        const out = this.evaluate(c.of[0]).slice();
        for (const part of c.of.slice(1)) {
          const bits = this.evaluate(part);
          if (c.kind === "and") for (let w = 0; w < out.length; w++) out[w] &= bits[w];
          else for (let w = 0; w < out.length; w++) out[w] |= bits[w];
        }
        return out;
      }
    }
  }

  /** Bits past the last word are never set. */
  private trim(bits: Uint32Array): Uint32Array {
    const extra = this.words * 32 - this.index.size;
    if (extra > 0) bits[this.words - 1] &= 0xffffffff >>> extra;
    return bits;
  }

  /** Words containing `fragment` (worked out now if it wasn't). */
  private wordsWith(fragment: string): Uint32Array {
    const kept = this.sets.get(fragment);
    if (kept) {
      this.sets.delete(fragment); // most recently used goes last
      this.sets.set(fragment, kept);
      return kept;
    }
    const bits = this.fromColumn(fragment) ?? this.collect(this.finishWalk(fragment));
    this.keep(fragment, bits);
    return bits;
  }

  /** A letter's words from the LTRS column, or null (no column, or not a letter it has). */
  private fromColumn(fragment: string): Uint32Array | null {
    const bit = letterBit(fragment);
    if (!this.letters || bit < 0) return null;
    const kept = this.sets.get(fragment);
    if (kept) return kept;
    const mask = 1 << bit;
    const bits = new Uint32Array(this.words);
    const letters = this.letters;
    for (let id = 0; id < letters.length; id++) if (letters[id] & mask) bits[id >>> 5] |= 1 << (id & 31);
    this.keep(fragment, bits);
    return bits;
  }

  private walkFor(fragment: string): OffsetWalk {
    let walk = this.walks.get(fragment);
    if (!walk) {
      walk = this.index.offsetWalk(fragment);
      this.walks.set(fragment, walk);
    }
    return walk;
  }

  private finishWalk(fragment: string): OffsetWalk {
    const walk = this.walkFor(fragment);
    while (!walk.finished) walk.step(Infinity);
    this.walks.delete(fragment);
    return walk;
  }

  /** Every word a finished walk found, as bits. */
  private collect(walk: OffsetWalk): Uint32Array {
    const bits = new Uint32Array(this.words);
    for (let offset = 0; offset <= walk.maxOffset; offset++) {
      const { ranges, singles } = walk.idsAt(offset);
      for (let i = 0; i < ranges.length; i += 2) setRange(bits, ranges[i], ranges[i + 1]);
      for (const id of singles) bits[id >>> 5] |= 1 << (id & 31);
    }
    return bits;
  }

  private keep(fragment: string, bits: Uint32Array) {
    this.sets.set(fragment, bits);
    while (this.sets.size > KEEP) this.sets.delete(this.sets.keys().next().value!);
  }
}

/** Set bits [lo, hi). */
function setRange(bits: Uint32Array, lo: number, hi: number) {
  while (lo < hi && lo & 31) {
    bits[lo >>> 5] |= 1 << (lo & 31);
    lo++;
  }
  while (lo + 32 <= hi) {
    bits[lo >>> 5] = 0xffffffff;
    lo += 32;
  }
  while (lo < hi) {
    bits[lo >>> 5] |= 1 << (lo & 31);
    lo++;
  }
}
