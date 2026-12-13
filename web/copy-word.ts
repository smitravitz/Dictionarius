/**
 * Hold a word in the results to copy it: the word goes to the clipboard and a small note
 * ("Copied serene") shows over its row for a moment. What a held word means is decided in
 * scroller-gestures.ts.
 *
 * The hold is a timer, not an event, and Safari lets the clipboard be written only during a
 * touch (and for about a second after it). So the copy is tried when the hold fires, and if
 * the browser refuses it there, once more as the finger lifts, which is a touch of its own.
 * Where the Clipboard API is missing (an old WebView), a hidden text field and the
 * browser's own Copy command do it.
 */

const GAP = 6; // px between the note and the row
const SHOWN_MS = 1100;

/** Put `text` on the clipboard; true when that worked. */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Refused (no touch to go with it): try the old way.
  }
  return copyTheOldWay(text);
}

function copyTheOldWay(text: string): boolean {
  const field = document.createElement("textarea");
  field.value = text;
  field.setAttribute("readonly", "");
  field.style.cssText = "position:fixed;top:0;left:0;opacity:0;pointer-events:none";
  const focused = document.activeElement as HTMLElement | null;
  document.body.append(field);
  field.select();
  let done = false;
  try {
    done = document.execCommand("copy");
  } catch {
    done = false;
  }
  field.remove();
  focused?.focus?.({ preventScroll: true });
  return done;
}

export class CopyNote {
  private timer: ReturnType<typeof setTimeout> | undefined;
  /** A copy refused when the hold fired, to try again as the finger lifts. */
  private retry: { text: string; row: Element } | null = null;

  constructor(private readonly note: HTMLElement) {}

  /** The word `text` in `row` was held: copy it. Resolves true once it's on the clipboard. */
  async held(text: string, row: Element): Promise<boolean> {
    this.retry = null;
    const done = await copyText(text);
    if (done) this.show(`Copied “${text}”`, row);
    else this.retry = { text, row };
    return done;
  }

  /** The finger lifted: a copy refused at the hold is tried again now, inside the touch. */
  async released(): Promise<boolean> {
    const retry = this.retry;
    this.retry = null;
    if (!retry) return false;
    const done = await copyText(retry.text);
    this.show(done ? `Copied “${retry.text}”` : "Couldn’t copy here", retry.row);
    return done;
  }

  private show(text: string, row: Element) {
    clearTimeout(this.timer);
    const note = this.note;
    note.textContent = text;
    note.classList.remove("showing");
    note.style.visibility = "hidden"; // measure before placing
    note.hidden = false;
    const box = row.getBoundingClientRect();
    const height = note.offsetHeight;
    const above = box.top - GAP - height;
    const top = above >= GAP ? above : Math.min(box.bottom + GAP, window.innerHeight - GAP - height);
    note.style.top = `${Math.max(GAP, top)}px`;
    note.style.visibility = "";
    void note.offsetWidth; // restart the fade
    note.classList.add("showing");
    this.timer = setTimeout(() => (note.hidden = true), SHOWN_MS);
  }
}
