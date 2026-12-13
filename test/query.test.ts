import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";
import { parseQuery, describeCondition, type Condition } from "../src/query";
import { HeadwordIndex } from "../src/headword-index";
import { Completer } from "../src/complete";
import { Conditions } from "../src/conditions";

const has = (text: string): Condition => ({ kind: "has", text });
const not = (of: Condition): Condition => ({ kind: "not", of });

describe("parseQuery", () => {
  it("reads plain text as a fragment, spaces and all", () => {
    for (const text of ["ate", "  Ice Cream ", "-ism", "not", "orange", "and", "don't", "self-made", "at&"]) {
      const q = parseQuery(text);
      if (text === "at&") continue; // an operator after the fragment: below
      expect(q.condition).toBeNull();
      expect(q.key).toBe(q.fragment);
    }
    expect(parseQuery("  Ice Cream ").fragment).toBe("ice cream");
    expect(parseQuery("-ism").fragment).toBe("-ism");
    expect(parseQuery("not").fragment).toBe("not");
  });

  it("reads the owner's example: the first fragment, then a condition on its words", () => {
    const q = parseQuery(`"ate" AND contains "b" OR doesn't have "c"`);
    expect(q.fragment).toBe("ate");
    expect(q.condition).toEqual({ kind: "or", of: [has("b"), not(has("c"))] });
    expect(describeCondition(q.condition!)).toBe("with “b” or without “c”");
  });

  it("knows the short forms, in any case", () => {
    expect(parseQuery("ate +b -c").condition).toEqual({ kind: "and", of: [has("b"), not(has("c"))] });
    expect(parseQuery("ate & b | !c").condition).toEqual({ kind: "or", of: [has("b"), not(has("c"))] });
    expect(parseQuery("ate and b or not c").condition).toEqual(parseQuery("ate AND b OR NOT c").condition);
    expect(parseQuery("ate without c").condition).toEqual(not(has("c")));
    expect(parseQuery("ate does not have c").condition).toEqual(not(has("c")));
    expect(parseQuery("ate doesn’t contain c").condition).toEqual(not(has("c")));
    expect(parseQuery("“ate” “ion”").condition).toEqual(has("ion"));
  });

  it("follows precedence: NOT, then AND, then OR; brackets group", () => {
    expect(parseQuery("ate AND b OR c AND d").condition).toEqual({
      kind: "or",
      of: [has("b"), { kind: "and", of: [has("c"), has("d")] }],
    });
    expect(parseQuery("ate AND (b OR c) AND NOT d").condition).toEqual({
      kind: "and",
      of: [{ kind: "or", of: [has("b"), has("c")] }, not(has("d"))],
    });
  });

  it("takes the fragment as holding inside its own list", () => {
    expect(parseQuery("ate OR b").condition).toBeNull(); // every word with "ate" passes
    expect(parseQuery("ate AND at").condition).toBeNull(); // "at" is inside "ate"
    const none = parseQuery("ate AND NOT at");
    expect(none.none).toBe(true);
    expect(none.key).not.toBe(parseQuery("ate").key);
  });

  it("reads text still being typed as if it stopped before what's unfinished", () => {
    expect(parseQuery("ate AND").condition).toBeNull();
    expect(parseQuery("ate AND").key).toBe("ate");
    expect(parseQuery("ate AND NOT").condition).toBeNull();
    expect(parseQuery("ate AND (b OR").condition).toEqual(has("b"));
    expect(parseQuery('ate AND "b').condition).toEqual(has("b"));
    expect(parseQuery("ate )b").condition).toEqual(has("b"));
  });

  it("asks for a fragment first when there's none", () => {
    expect(parseQuery("(NOT e)").problem).toMatch(/Start with a fragment/);
    expect(parseQuery("NOT e").fragment).toBe("not e"); // the first word is always a term: a phrase
    expect(parseQuery("x -e").fragment).toBe("x");
    expect(parseQuery("AND").fragment).toBe("and"); // the first word is always a term
  });

  it("gives equal keys to equal searches, and the plain key to a plain search", () => {
    expect(parseQuery("ate +b").key).toBe(parseQuery('"ATE" and contains b').key);
    expect(parseQuery("ate +b").key).not.toBe(parseQuery("ate -b").key);
  });
});

const index = HeadwordIndex.fromBytes(new Uint8Array(readFileSync("test/fixtures/headwords-sample.bin")));
const keys = Array.from({ length: index.size }, (_, id) => index.key(id));

describe("conditions on a search", () => {
  const completer = new Completer(index);

  /** Every word of a search, by counting it to the end. */
  const all = (typed: string) => {
    const m = completer.search(typed);
    while (!m.count(1e6));
    return { m, words: m.rows(0, m.total!).map((s) => s.key) };
  };

  it("lists exactly the fragment's words that satisfy the condition, in the fragment's order", () => {
    const plain = all("at").words;
    const cases: [string, (k: string) => boolean][] = [
      ['"at" AND contains "b" OR doesn\'t have "c"', (k) => k.includes("b") || !k.includes("c")],
      ["at +e -s", (k) => k.includes("e") && !k.includes("s")],
      ["at AND (ion OR ing)", (k) => k.includes("ion") || k.includes("ing")],
      ["at +a", () => true], // "a" is inside "at": every word has it
      ["at -a", () => false], // ...so none lacks it
    ];
    for (const [typed, test] of cases) {
      const { m, words } = all(typed);
      expect(words).toEqual(plain.filter(test));
      expect(m.total).toBe(words.length);
      expect(m.starts).toBe(words.filter((k) => k.startsWith("at")).length);
      expect(m.ends).toBe(words.filter((k) => k.endsWith("at")).length);
    }
  });

  it("shows nothing when the conditions leave nothing", () => {
    const { m, words } = all("at AND NOT a");
    expect(words).toEqual([]);
    expect(m.total).toBe(0);
    expect(m.occurrences).toBeGreaterThan(0); // the fragment is there; the conditions hid it
  });

  it("works a condition's letters out in slices when asked to", () => {
    const fresh = new Completer(index);
    const work = fresh.preparing("ion +q");
    expect(work).not.toBeNull();
    let slices = 0;
    while (!work!.step(50)) slices++;
    expect(slices).toBeGreaterThan(0);
    expect(fresh.preparing("ion +q")).toBeNull(); // kept
    expect(fresh.preparing("ion")).toBeNull();
  });

  it("matches a brute-force scan for every letter", () => {
    const conditions = new Conditions(index);
    for (const letter of "abcdefghijklmnopqrstuvwxyz-' ") {
      const bits = conditions.keeps({ kind: "has", text: letter });
      for (let id = 0; id < keys.length; id++) {
        const got = (bits[id >>> 5] >>> (id & 31)) & 1;
        if (got !== (keys[id].includes(letter) ? 1 : 0)) throw new Error(`${letter} at ${keys[id]}`);
      }
    }
  });
});
