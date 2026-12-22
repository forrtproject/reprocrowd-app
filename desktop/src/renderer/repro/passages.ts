// The passages that items refer to: which item belongs to which, and where an item's printed value stands in them.

export interface Printed { index: number; start: number; end: number }

const MINUS = /[-−–]/;

/** Hyphen and minus are the same sign here, and one character each, so positions stay those of the text. */
const plain = (s: string) => s.replace(/−/g, "-");

function occurrences(text: string, part: string): number[] {
  const out: number[] = [];
  for (let at = text.indexOf(part); at >= 0; at = text.indexOf(part, at + 1)) out.push(at);
  return out;
}

/**
 * Where the value `printed` stands in `texts`, if it stands there exactly once as a number of its own: not inside a
 * longer number ("2.1" in "12.1" or "2.15"), nor with another sign ("0.5" in "-0.5"; in "0.2-0.5" the dash is a range),
 * nor as part of a word or an exponent. ".05" and "0.05" are the same number. Twice, or not at all: null, as marking either place would be a guess.
 */
export function findPrinted(texts: string[], printed: string): Printed | null {
  const value = plain(printed.trim());
  if (!/\d/.test(value)) return null;
  const forms = [value, value.replace(/^(-?)0\./, "$1."), value.replace(/^(-?)\./, "$10.")].filter((f, i, all) => all.indexOf(f) === i);
  let found: Printed | null = null;
  for (const [index, raw] of texts.entries()) {
    const text = plain(raw);
    for (const [start, form] of forms.flatMap((f) => occurrences(text, f).map((at) => [at, f] as const))) {
      const end = start + form.length;
      const before = text.slice(0, start);
      const after = text.slice(end);
      if (/[\p{L}\p{N}^]$/u.test(before) || (/\d[.,]$|[.]$/.test(before) && /^\d/.test(form))) continue;
      if (MINUS.test(before.slice(-1)) && !/[\p{N}%)]\s*[-–]$/u.test(before)) continue;
      if (/^[\p{L}\p{N}]/u.test(after) || /^[.,]\d/.test(after) || /^\s*[×x*]\s*10/.test(after)) continue;
      if (found) return null;
      found = { index, start, end };
    }
  }
  return found;
}

/** A target's number as printed; an older target may only have the number and its decimals. */
export function printedOf(t: { printed?: string | null; expected?: unknown; decimals?: number | null }): string | undefined {
  if (t.printed) return t.printed;
  return typeof t.expected === "number" ? (typeof t.decimals === "number" ? t.expected.toFixed(Math.min(100, t.decimals)) : String(t.expected)) : undefined;
}

/** Items by the passage they refer to; both in the order given. An item is listed once per passage. */
export function byPassage<E>(items: { id: string; passages: E[] }[]): Map<E, string[]> {
  const out = new Map<E, string[]>();
  for (const { id, passages } of items) for (const p of new Set(passages)) out.set(p, [...(out.get(p) ?? []), id]);
  return out;
}

/** A chip's text: the item it stands for (the active one, if it is among them) and how many more there are. */
export function chipText(ids: string[], active: string | null): string {
  const id = active && ids.includes(active) ? active : ids[0];
  return ids.length > 1 ? `${id} +${ids.length - 1}` : id;
}

/** The item a press on a chip goes to: its first, then the next one each time, and round again. */
export function chipNext(ids: string[], active: string | null): string {
  return ids[(active ? ids.indexOf(active) + 1 : 0) % ids.length];
}
