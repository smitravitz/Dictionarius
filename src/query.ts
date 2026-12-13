/**
 * What a search box's text asks for: a fragment, and optionally conditions on
 * the words it finds (ADR-0006).
 *
 *   ate                                    every word with "ate" in it
 *   ate AND b                              ...that also contain "b"
 *   ate +b -c                              ...that contain "b" and not "c"
 *   "ate" AND contains "b" OR doesn't have "c"
 *                                          ...that contain "b", or lack "c"
 *
 * The first fragment is the search: the FM-index finds its words, in its order,
 * with its counts and positions. Everything typed is then one boolean
 * expression that each of those words must satisfy, with the usual precedence
 * (NOT, then AND, then OR; parentheses group). Inside the list the first
 * fragment always holds, so it's taken as true there: `ate AND b OR NOT c`
 * becomes the condition `b OR NOT c` on the words with "ate".
 *
 * Text with no operator and no quotes is a plain fragment, spaces and all, as
 * before ("ice cream" searches for the phrase). Operators, any case: AND, &,
 * + (in front of a term); OR, |; NOT, -, ! (in front of a term), without,
 * lacks, excludes, doesn't have (contain); contains, has, includes (which
 * add nothing: a term is "contains" already). Quotes make anything a term.
 *
 * Typing is never an error: an operator still waiting for its term, or a
 * bracket left open, is read as if the text stopped before it.
 */
import { normalize } from "./normalize";

/** A condition over a word's text: each `has` is a fragment it contains. */
export type Condition =
  | { kind: "has"; text: string }
  | { kind: "not"; of: Condition }
  | { kind: "and"; of: Condition[] }
  | { kind: "or"; of: Condition[] };

export interface Query {
  /** the normalized fragment searched for ("" when there's none) */
  fragment: string;
  /** what its words must also satisfy; null for none */
  condition: Condition | null;
  /** true when the conditions leave no word at all (`ate AND NOT ate`) */
  none: boolean;
  /** Equal for queries asking the same thing: the fragment alone when there's no
   *  condition, so a plain search's key is what it always was. */
  key: string;
  /** Why there's nothing to search for, when the text has conditions but no fragment first. */
  problem?: string;
}

type Token =
  | { t: "term"; text: string; quoted: boolean }
  | { t: "and" | "or" | "not" | "has" | "open" | "close" };

const NOT_WORDS = new Set(["not", "without", "lacks", "lacking", "excludes", "excluding", "doesn't", "doesnt", "don't", "dont"]);
const HAS_WORDS = new Set(["contains", "contain", "containing", "has", "have", "having", "includes", "include", "including"]);
const QUOTES: Record<string, string> = { '"': '"', "“": "”", "”": "”", "„": "“" };

/** Read what's typed: a plain fragment, or a fragment with conditions. */
export function parseQuery(typed: string): Query {
  const tokens = tokenize(typed);
  const plain = tokens.every((tok) => tok.t === "term" && !tok.quoted);
  if (plain) {
    const fragment = normalize(typed);
    return { fragment, condition: null, none: false, key: fragment };
  }
  const parser = new Parser(tokens);
  const expression = parser.parse();
  const lead = firstFragment(expression);
  if (!lead) {
    const anything = expression !== null;
    return {
      fragment: "",
      condition: null,
      none: false,
      key: "",
      problem: anything ? "Start with a fragment to search for, then add conditions." : undefined,
    };
  }
  const simplified = expression ? assumeHeld(expression, lead) : true;
  const condition = typeof simplified === "boolean" ? null : simplified;
  const none = simplified === false;
  const key = none ? `${lead}\u0002none` : condition ? `${lead}\u0002${conditionKey(condition)}` : lead;
  return { fragment: lead, condition, none, key };
}

/** The key a search for `typed` is known by (parseQuery's `key`). */
export function queryKey(typed: string): string {
  return parseQuery(typed).key;
}

function tokenize(typed: string): Token[] {
  const out: Token[] = [];
  const text = typed.replace(/[‘’ʼ]/g, "'"); // curly apostrophes, as phones type them
  let i = 0;
  // A term after a space: the first is always a term, so "-ism", "not" or "orange" search as typed.
  const afterSpace = () => out.length > 0 && i > 0 && /[\s(]/.test(text[i - 1]);
  while (i < text.length) {
    const c = text[i];
    if (/\s/.test(c)) {
      i++;
      continue;
    }
    if (QUOTES[c]) {
      const close = QUOTES[c];
      let end = i + 1;
      while (end < text.length && text[end] !== close && text[end] !== '"') end++;
      out.push({ t: "term", text: text.slice(i + 1, end), quoted: true });
      i = end + 1;
      continue;
    }
    if (c === "(" || c === ")") {
      out.push({ t: c === "(" ? "open" : "close" });
      i++;
      continue;
    }
    if (c === "&" || c === "|") {
      while (text[i] === c) i++; // && and || too
      out.push({ t: c === "&" ? "and" : "or" });
      continue;
    }
    // + - ! in front of a term (after a space): has / not. Inside a word, a hyphen is a letter.
    if ((c === "+" || c === "-" || c === "!") && afterSpace() && i + 1 < text.length && !/\s/.test(text[i + 1])) {
      out.push({ t: c === "+" ? "has" : "not" });
      i++;
      continue;
    }
    let end = i;
    while (end < text.length && !/[\s()&|"“”„]/.test(text[end])) end++;
    const word = text.slice(i, end);
    i = end;
    const lower = word.toLowerCase();
    if (out.length === 0) out.push({ t: "term", text: word, quoted: false });
    else if (lower === "and") out.push({ t: "and" });
    else if (lower === "or") out.push({ t: "or" });
    else if (NOT_WORDS.has(lower)) out.push({ t: "not" });
    else if (HAS_WORDS.has(lower)) out.push({ t: "has" });
    else out.push({ t: "term", text: word, quoted: false });
  }
  // "does not have": "does" adds nothing once an operator follows it.
  return out.filter((tok, k) => !(tok.t === "term" && !tok.quoted && tok.text.toLowerCase() === "does" && out[k + 1]?.t === "not"));
}

/** Recursive descent with the usual precedence; anything missing is left out. */
class Parser {
  private at = 0;
  constructor(private readonly tokens: Token[]) {}

  parse(): Condition | null {
    let result: Condition | null = null;
    // A stray closing bracket ends an expression early: carry on after it.
    while (this.at < this.tokens.length) {
      const part = this.or();
      if (part) result = result ? { kind: "and", of: [result, part] } : part;
      if (this.peek()?.t === "close") this.at++;
      else if (!part) this.at++; // an operator with nothing after it
    }
    return result;
  }

  private peek(): Token | undefined {
    return this.tokens[this.at];
  }

  private or(): Condition | null {
    const parts: Condition[] = [];
    const first = this.and();
    if (first) parts.push(first);
    while (this.peek()?.t === "or") {
      this.at++;
      const next = this.and();
      if (next) parts.push(next);
    }
    return parts.length === 0 ? null : parts.length === 1 ? parts[0] : { kind: "or", of: parts };
  }

  private and(): Condition | null {
    const parts: Condition[] = [];
    for (;;) {
      const tok = this.peek();
      if (!tok || tok.t === "or" || tok.t === "close") break;
      if (tok.t === "and") {
        this.at++;
        continue;
      }
      const next = this.unary();
      if (next) parts.push(next);
      else if (this.peek() === tok) break; // nothing could be read here
    }
    return parts.length === 0 ? null : parts.length === 1 ? parts[0] : { kind: "and", of: parts };
  }

  private unary(): Condition | null {
    const tok = this.peek();
    if (!tok) return null;
    if (tok.t === "not") {
      this.at++;
      while (this.peek()?.t === "has") this.at++; // "doesn't have"
      const of = this.unary();
      return of ? { kind: "not", of } : null;
    }
    if (tok.t === "has") {
      this.at++;
      return this.unary();
    }
    if (tok.t === "open") {
      this.at++;
      const inner = this.or();
      if (this.peek()?.t === "close") this.at++;
      return inner;
    }
    if (tok.t === "term") {
      this.at++;
      const text = normalize(tok.text);
      return text ? { kind: "has", text } : null;
    }
    return null;
  }
}

/** The first fragment the expression asks a word to contain (not one it asks a word to lack). */
function firstFragment(c: Condition | null): string | null {
  if (!c) return null;
  switch (c.kind) {
    case "has":
      return c.text;
    case "not":
      return null;
    default:
      for (const part of c.of) {
        const found = firstFragment(part);
        if (found) return found;
        if (part.kind !== "not") return null; // the first thing asked for isn't a fragment
      }
      return null;
  }
}

/** `c` for words that contain `lead`: every fragment inside `lead` holds there. */
function assumeHeld(c: Condition, lead: string): Condition | boolean {
  switch (c.kind) {
    case "has":
      return lead.includes(c.text) ? true : c;
    case "not": {
      const of = assumeHeld(c.of, lead);
      return typeof of === "boolean" ? !of : { kind: "not", of };
    }
    case "and":
    case "or": {
      const isAnd = c.kind === "and";
      const parts: Condition[] = [];
      for (const part of c.of) {
        const p = assumeHeld(part, lead);
        if (p === !isAnd) return !isAnd; // false in an AND, true in an OR, decides it
        if (p !== isAnd) parts.push(p as Condition);
      }
      if (parts.length === 0) return isAnd;
      return parts.length === 1 ? parts[0] : { kind: c.kind, of: parts };
    }
  }
}

/** One string per condition: equal strings, equal conditions. */
export function conditionKey(c: Condition): string {
  switch (c.kind) {
    case "has":
      return JSON.stringify(c.text);
    case "not":
      return `!${conditionKey(c.of)}`;
    default:
      return `${c.kind}(${c.of.map(conditionKey).join(",")})`;
  }
}

/** Every fragment a condition reads. */
export function fragmentsOf(c: Condition | null, into = new Set<string>()): Set<string> {
  if (!c) return into;
  if (c.kind === "has") into.add(c.text);
  else if (c.kind === "not") fragmentsOf(c.of, into);
  else for (const part of c.of) fragmentsOf(part, into);
  return into;
}

/** A condition in words, for the results' summary: `with “b” or without “c”`. */
export function describeCondition(c: Condition): string {
  return say(c, true);
}

function say(c: Condition, top: boolean): string {
  switch (c.kind) {
    case "has":
      return `with “${c.text}”`;
    case "not":
      return c.of.kind === "has" ? `without “${c.of.text}”` : `not ${say(c.of, false)}`;
    default: {
      const text = c.of.map((part) => say(part, false)).join(c.kind === "and" ? " and " : " or ");
      return top ? text : `(${text})`;
    }
  }
}
