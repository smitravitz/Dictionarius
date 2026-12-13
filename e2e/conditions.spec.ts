import { test, expect, type Page } from "@playwright/test";

// Conditions after a fragment (src/query.ts, ADR-0006): the fragment's words that also
// satisfy AND / OR / NOT over other fragments, counted the way a plain search is.

async function open(page: Page) {
  await page.goto("/?index=headwords-sample.bin");
  await expect(page.locator("#status")).toHaveText(/^[\d,]+ words$/);
  await expect(page.locator("#loader")).toHaveCount(0);
}

const summary = (page: Page) => page.locator("#summary");
const rows = (page: Page) => page.locator("li.word:not(.pending)");

/** The counts the summary shows: [start, end, in all]. */
async function counted(page: Page): Promise<number[]> {
  await expect(summary(page)).toHaveText(/^[\d,]+ starts? with “.+” · [\d,]+ ends? with it · [\d,]+ in all$/);
  const text = (await summary(page).textContent())!;
  return [...text.matchAll(/[\d,]+/g)].map((m) => Number(m[0].replace(/,/g, "")));
}

test("a fragment with conditions lists only its words that meet them, counted as a search is", async ({ page }) => {
  await open(page);
  await page.locator("#q").fill("at");
  const [, , plain] = await counted(page);

  await page.locator("#q").fill(`"at" AND contains "b" OR doesn't have "c"`);
  await expect(page.locator(".active-filter.condition")).toHaveText("Only words with “b” or without “c”");
  const [, , narrowed] = await counted(page);
  expect(narrowed).toBeGreaterThan(0);
  expect(narrowed).toBeLessThan(plain);
  const words = await rows(page).evaluateAll((els) => els.map((el) => el.getAttribute("aria-label")!.toLowerCase()));
  expect(words.length).toBeGreaterThan(0);
  for (const w of words) expect(w.includes("at") && (w.includes("b") || !w.includes("c")), w).toBe(true);
  // The fragment is what's lit in each row, as in a plain search.
  await expect(rows(page).first().locator(".frag")).toHaveText(/^at$/i);
});

test("the short forms work, and the cross takes the conditions away, keeping the fragment", async ({ page }) => {
  await open(page);
  await page.locator("#q").fill("at +e -s");
  await expect(page.locator(".active-filter.condition")).toHaveText("Only words with “e” and without “s”");
  await counted(page);
  const words = await rows(page).evaluateAll((els) => els.map((el) => el.getAttribute("aria-label")!.toLowerCase()));
  for (const w of words) expect(w.includes("e") && !w.includes("s"), w).toBe(true);

  await page.getByRole("button", { name: "Clear the conditions" }).click();
  await expect(page.locator("#q")).toHaveValue("at");
  await expect(page.locator(".active-filter.condition")).toHaveCount(0);
  await counted(page);
});

test("conditions nothing can meet say so, and conditions with no fragment ask for one", async ({ page }) => {
  await open(page);
  await page.locator("#q").fill("at AND NOT a");
  await expect(summary(page)).toHaveText("No word with “at” can meet these conditions.");
  await expect(rows(page)).toHaveCount(0);
  await page.locator("#q").fill("(NOT e)");
  await expect(summary(page)).toHaveText("Start with a fragment to search for, then add conditions.");
});

test("plain text still searches as typed: a phrase, a suffix, a word that's an operator", async ({ page }) => {
  await open(page);
  for (const text of ["-ism", "not"]) {
    await page.locator("#q").fill(text);
    await expect(page.locator(".active-filter.condition")).toHaveCount(0);
  }
});
