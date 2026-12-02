// Which lines of a file are new or changed since its previous version: an LCS over lines. Files here are at most a few
// thousand lines; the common start and end are skipped first, so an edit costs only the size of the changed region.

/** Above this many cells (changed lines before × after) every changed-region line counts as changed. */
const MAX_CELLS = 16_000_000;

/** 0-based indexes of the lines of `after` that are new or changed compared with `before`. */
export function changedLines(before: string, after: string): Set<number> {
  const a = before.split("\n");
  const b = after.split("\n");
  let start = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) start++;
  let end = 0;
  while (end < a.length - start && end < b.length - start && a[a.length - 1 - end] === b[b.length - 1 - end]) end++;
  const A = a.slice(start, a.length - end);
  const B = b.slice(start, b.length - end);
  const n = A.length;
  const m = B.length;
  const out = new Set<number>();
  if (!n || n * m > MAX_CELLS) {
    for (let j = 0; j < m; j++) out.add(start + j);
    return out;
  }
  // L[i][j]: the length of the LCS of A[i..] and B[j..]
  const w = m + 1;
  const L = new Uint32Array((n + 1) * w);
  for (let i = n - 1; i >= 0; i--)
    for (let j = m - 1; j >= 0; j--) L[i * w + j] = A[i] === B[j] ? L[(i + 1) * w + j + 1] + 1 : Math.max(L[(i + 1) * w + j], L[i * w + j + 1]);
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (A[i] === B[j]) {
      i++;
      j++;
    } else if (L[(i + 1) * w + j] >= L[i * w + j + 1]) i++;
    else out.add(start + j++);
  }
  for (; j < m; j++) out.add(start + j);
  return out;
}
