# CONTEXT — domain glossary

The shared vocabulary for Dictionarius. Code, tests, and ADRs use these terms
exactly, so names line up across the codebase. Add a term here the first time a
decision or module makes it load-bearing.

## Data & content

- **Headword** — the word being defined; the search key. All headwords are
  always present and searchable (see ADR-0001).
- **Entry** — a headword plus its senses and attribution.
- **Sense** — one meaning of a headword: part of speech + gloss.
- **Gloss** — the definition text of a sense. The bulk of app size.
- **Attribution** — the source + license carried by every entry (CC-BY-SA).

## Storage tiers (ADR-0001)

- **Core** — bundled data shipped with the app: the headword index over *all*
  words + full glosses for the top-50k by frequency. ~15 MB, fully offline.
- **Tail** — glosses for words outside the core (~1.34M).
- **Data pack** — the Tail as a file attached to a GitHub release, its checksum
  pinned in the repository. "Get the full dictionary" opens its download link in
  the user's browser; "Import a data pack" reads it through the system file
  picker. The app itself never connects (ADR-0002, proposed; it replaces
  ADR-0001's on-demand fetch, pre-download and local cache).

## Search

- **Headword index** — the structure that answers "which words match?" — an
  FM-index (compressed self-index) giving substring / mid-word search.
- **Mid-word / substring match** — finding a word by an interior fragment
  (`eren` → `serene`), not only a prefix.
- **Completer / Matches** — the live search over the Headword index
  (`src/complete.ts`): the exact match, then words by position, ranked.
- **Position** — how many characters come before the match in a headword
  (0 = the headword starts with the typed text).
- **Start screen** — what shows with nothing typed: a title page (the name set
  large, what Dictionarius does, a worked example, the word count), the field,
  and the **suggestions** (`web/examples.ts`): general fragments of words, shown
  plain ("tion", "ough", "ere"), in two lanes drifting slowly opposite ways,
  shuffled each start, each tile a little bigger the more words it finds.
  Tapping one opens its words around the middle of the list (**landing**,
  `src/landing.ts`: 43–57% of the way down, at random), drawn already in place: the worker counts the list first, and counts the suggestions ahead while idle. Typing brings back the
  usual header.
- **Position slider** — hold a blank spot in the results and slide sideways to
  jump to a position. Its **active range** is the middle 80% of the screen; the
  **position scale** (`web/position-scale.ts`) gives positions 4–6 the most
  room, puts 6 at about 75%, and squeezes positions 8 and up into the last 18%.
  Held from the right half of the screen (a right thumb), the thumb's direction
  flips: 0 at the right edge, more letters leftward. The histogram still reads
  left to right.
- **Scroller gestures** — what a press on the results means, decided in one
  place (`web/scroller-gestures.ts`): a **tap** anywhere on a row opens its word, which
  **pulses** (swells about 9% and settles, 170 ms, transform only) first (on a touch screen
  while typing, it only puts the keyboard away; a finger may stray 12 px and still tap); a
  **hold** (380 ms) on a blank spot beside the words shows the position slider, and the
  finger's first clear move (16 px) decides: sideways scrubs, up or down lets it go and
  scrolls the list; a hold (300 ms) anywhere up or down a row, across its word and 28 px
  either side, **copies** that word; a moving finger scrolls; the mouse drags the list or a row.
- **Edge strips** — in the Android app, a strip down each side of the results,
  centred on their lower half, where the phone's own edge swipe (Back) is
  turned off, so a thumb holding the slider's ends isn't taken away mid-slide
  (`web/edge-gestures.ts`, `EdgeGesturesPlugin`). Android allows 200 dp per
  edge.
- **Query** — what's typed, read (`src/query.ts`): the **fragment** (the first term: the
  search the FM-index answers, in its order, with its counts) and optionally a
  **condition** after it: AND / OR / NOT (also `&` `+`, `|`, `-` `!`, and words such as
  *contains*, *without*, *doesn't have*) over other fragments, in quotes or not, the usual
  precedence, brackets to group. The fragment holds inside its own list, so `ate AND b OR
  NOT c` is the condition `b OR NOT c` on the words with "ate". Text with no operator and
  no quotes is a plain fragment, spaces and all, and the first word is always a term (so
  "not", "-ism" and "orange" search as typed). Text still being typed is read as if it
  stopped before what's unfinished.
- **Condition** — a set over word ids (`src/conditions.ts`, ADR-0006): each fragment it names
  becomes the words containing it, from the `LTRS` letter column when the index has one
  (a–z, hyphen, space, apostrophe: at once), else by walking the FM-index (a few ms for a
  rare letter, about a second for "e", worked out in slices so the next keystroke never
  waits); then whole-bitmap AND / OR / NOT, joined to the filters' `WordFilter`. Shown
  under the summary ("Only words with “b” or without “c”") with a cross that takes it out.
- **Filter** — a rule that leaves words out of every search (`src/filters.ts`):
  a **switch** in Settings (safe search; *Disable phrases*, entries with spaces;
  *Disable names*, proper nouns; all on by default, so only common words show;
  kept on the device) or a **range** in the **Filters panel** under the cog (not
  kept: each start, and the tour's, begins on Any; word length, set with
  two **roller wheels**, Min and Max: each starts on "Any"; Max starts from the
  chosen minimum, and a new minimum puts Max back on Any). Filters read
  **word columns** in the index (`LEN`, `NAME`, `SHAPE`); a choice compiles to
  one **WordFilter** that every list and count goes through (ADR-0003).
- **Tour** — what a first run is shown (`web/guide.ts`, drawn by `web/coach.ts`): five
  things to do, in order, each moving on only when the person does it: search (tap a fragment),
  scrub (hold beside a word and slide), **copy** (hold a word), filters (the funnel),
  settings (the cog). A note at the foot says which ("2 of 5"), never covering what it's
  about; a step done is ticked, and the next waits until the person has let go and been still
  a moment (`web/hands.ts`). Each step's **show** (`web/tour-shows.ts`) acts it out, then
  asks, by **lighting** what to touch: a see-through wash drawn by the thing itself, so it
  moves with it, fading and breathing (opacity only). Fragments and words are lit in turn, in
  no particular order; Settings' options in turn once it's open. In the Filters sheet the
  wheels are shown in turn, left then right: each lit with its label while a touch swipes
  it up a little and back, the real wheel turning with it and choosing nothing; closing the
  sheet, a wheel touched or not, is the step done. The slider is held in empty
  space, which has nothing to light, so a **touch** shows it: it presses beside a word and
  slides out and back with the histogram, the real slider and list following, then the list
  is put back; again after 5 still seconds. A show never counts as the person's go, starts
  only on a still screen and gives way to any touch. Done or skipped, it's remembered on the
  device (`dictionarius.tour`). **How It Works** (the "?" by the cog) lists the controls;
  Tutorial, in its top right corner beside the title, starts the tour over on the start screen, the funnel's
  filters cleared. Finished, the note says "Tutorial complete.", and on a line of its own where to
  see it again (the "?").
- **Navigation buttons** — back, home (the start screen) and forward over the top corners
  of the list and of a word's page, in the cog's grey, for a mouse: back and forward step
  through the words followed, as a swipe does; back from the list goes home. The slider's
  histogram covers them while it's open. On by default on every device, the app's too; a
  switch in Settings turns them off, kept (`dictionarius.nav`). The title at the top left,
  Dictionarius, is a link to the start screen too.
- **Starter** — a small file beside a word list (`<list>.starter.json`, `src/starter.ts`)
  that a browser shows the app from before the word list is in: the word count, the filters,
  and each suggestion's counts and rows around 3 landing spots, worked out at build time by the
  app's own search code (`tools/web-data.ts`). Its answers are the word list's own (ADR-0008).
- **Kept on the device** — a browser's copy of the data files (Cache Storage,
  `web/data-cache.ts`), filled in the background by the data worker once the word list is in,
  by version (`?v=` the file's hash), so later visits download nothing and work offline. The
  page itself is kept by the service worker (`web/sw.js`). Web only.
- **Place** — where the person was in an app: the search, how far down, the word open
  (`web/place.ts`). Kept as it changes and as the app goes to the background, and restored on the next start
  within 30 minutes, so the phone closing it for memory doesn't lose it. Any app (the Android
  app, or the web app installed), not a page in a tab.
- **Definitions file** — every word's definitions, beside the index, read by
  word id (`src/definitions.ts`, `docs/definitions-format.md`; ADR-0004), as a
  **core** (`headwords.definitions.bin`) and a **layer** file each for
  examples, etymology and pronunciation, any of which may be left out
  (ADR-0005; one container layout, `LayerFile`). The Android app **reads them in
  place**, a block at a time by Range request (`RangedAssets.java` answers them);
  a browser holds them whole: per
  written form, a **word class** (Wiktionary's part of speech) with numbered
  **meanings** (gloss, usage **labels**, a safe-search flag), the words a
  plural or spelling is **of**, **links** inside the gloss (as on Wiktionary),
  one short **example** of the meaning in use, **pronunciation** and
  **etymology**. Tied to the index by `KEYHASH`.
- **Entry** — a word's page: its definitions shaped by `src/entry-view.ts`
  (safe search's meanings left out and counted), drawn whole once they are in.
  Pronunciations fold to two lines and the **origin brief** to three, with
  more/less (`web/clamp.ts`). The origin brief is the word's etymology when
  all its word classes share one; a word with several gets none until the
  planned **Etymology section** shows each origin with its classes.
- **Trail** — the words followed since leaving the results, kept as a browser
  keeps history (`src/trail.ts`): opening a word from the results starts one,
  following a link adds to it. A **swipe** (a quick sideways flick,
  `web/swipe.ts`) steps along it: rightward back, leftward forward. Back goes
  straight to the results, keeping the trail, so a swipe leftward from there
  goes down it again.
- **Copy** — hold a word in the results to copy it (`web/copy-word.ts`): the
  clipboard gets its written form, and "Copied “serene”" shows over its row for about a
  second. Tried when the hold fires and, where the browser refuses that (Safari wants a
  touch), again as the finger lifts. It replaced the **peek** (the first meanings beside
  the row), which ADR-0004 and ADR-0008 still mention.

## Where it runs (ADR-0009)

- **Shell** — which way Dictionarius is running, decided in one place (`web/shell.ts`): the
  **Android app** (Capacitor), the web app **installed** from the browser (a PWA, in a window of
  its own) or a page in a **browser** tab. The first two are **apps**: Back steps out of them,
  and they keep their place.
- **History steps** — Back's stops (`main.ts`, `settleHistory`): in an app, the start screen,
  the results and a word's page (the trail is one step); in a tab, the results and a word's
  page. Going somewhere by hand takes the steps it left out of the history, so Back never does
  nothing.
- **Install** — the browser's own to offer (its menu or address bar; on iPhone, Share → Add
  to Home Screen): the app has no Install button of its own, in Settings or anywhere, and
  never holds the browser's offer back; the manifest and icons are the web build's (`tools/web-app.ts`,
  `web/icons/` from `tools/make-icons.ts`).
- **Theme** — light or dark: dark on every device, unless the person picks light with the
  switch at the top right of Settings (`web/theme.ts`, `web/theme-choice.ts`); only light is
  kept (`dictionarius.theme`), and `web/theme-boot.js` shows the theme from the first frame.
- **Still downloading** — what a word's page says while its definitions are on their way
  (after 300 ms), with dots coming and going (`web/dots.ts`; "Still loading" in the Android app,
  which downloads nothing).

## Privacy

- **Privacy budget** — `privacy.toml`: the permissions, servers and link targets
  the app may use. Today: no permissions, no servers. `scripts/audit_privacy.py`
  checks code and built APKs against it in CI.
