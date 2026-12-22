// Which items the reader shows, by kind and by whether they are used. One filter for everything there: the tints and
// chips in the text, the cards, and Previous/Next.
export interface Filter {
  /** Kinds that are hidden. */
  hidden: Set<string>;
  /** Whether items that aren't used are shown; null until the user chooses: in the full text, but not in the focused
   *  view, which is there to show what is used. */
  unused: boolean | null;
}

export const noFilter = (): Filter => ({ hidden: new Set(), unused: null });

export interface Filtered { kind: string; unused: boolean }

const showsUnused = (f: Filter, focused: boolean) => f.unused ?? !focused;

export const shows = (f: Filter, i: Filtered, focused: boolean) => !f.hidden.has(i.kind) && (!i.unused || showsUnused(f, focused));

/** One entry of the legend; `kind` null stands for the items that aren't used. */
export interface LegendEntry { kind: string | null; label: string; count: number; on: boolean }

/** The legend: each kind there is, in the order of `kinds`, with its number of used items, then the unused ones. */
export function legend(items: Filtered[], kinds: string[], f: Filter, focused: boolean): LegendEntry[] {
  const present = [...new Set([...kinds, ...items.map((i) => i.kind)])].filter((k) => items.some((i) => i.kind === k));
  const out: LegendEntry[] = present.map((k) => ({ kind: k, label: k, count: items.filter((i) => i.kind === k && !i.unused).length, on: !f.hidden.has(k) }));
  const unused = items.filter((i) => i.unused).length;
  if (unused) out.push({ kind: null, label: "not used", count: unused, on: showsUnused(f, focused) });
  return out;
}

/** Show or hide what a legend entry stands for. */
export function toggle(f: Filter, kind: string | null, focused: boolean) {
  if (kind === null) f.unused = !showsUnused(f, focused);
  else if (!f.hidden.delete(kind)) f.hidden.add(kind);
}
