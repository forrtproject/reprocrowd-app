// The passages that items refer to.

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
