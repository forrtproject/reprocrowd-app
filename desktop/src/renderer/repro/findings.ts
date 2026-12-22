// The findings (bundles) that targets belong to, as the Targets step shows them: headings above the first target of a
// finding, one per level of nesting, and the target's role in it. For display only; each target is still checked by itself.
import type { Target, TargetBundle } from "../types";
import { esc } from "../util";

/** The bundles each target is shown in, outermost first. A bundle with a single target is left out: the target's own
 *  description says as much. Targets in none are absent. */
export function findingPaths(targets: Pick<Target, "id" | "bundle">[], bundles: TargetBundle[]): Map<string, TargetBundle[]> {
  const byId = new Map(bundles.map((b) => [b.id, b]));
  const around = (id: string | null | undefined) => {
    const out: TargetBundle[] = [];
    for (let b = byId.get(id ?? ""); b && !out.includes(b); b = byId.get(b.parent ?? "")) out.unshift(b);
    return out;
  };
  const size = new Map<string, number>();
  for (const t of targets) for (const b of around(t.bundle)) size.set(b.id, (size.get(b.id) ?? 0) + 1);
  return new Map(targets.map((t) => [t.id, around(t.bundle).filter((b) => size.get(b.id)! > 1)] as const).filter(([, path]) => path.length));
}

/** How many of the outer levels of `path` the one shown just before it is in too; the levels after those need a heading. */
export function sharedLevels(before: string[], path: string[]): number {
  const k = path.findIndex((id, i) => before[i] !== id);
  return k < 0 ? path.length : k;
}

export function findingTitle(b: TargetBundle): string {
  return `<b>${esc(b.description)}</b>${b.method ? ` <span class="muted">${esc(b.method)}</span>` : ""}`;
}

/** A target's role in its finding, in words: roles are free text, with underscores in those the recipes use. */
export function roleBadge(t: Pick<Target, "role">): string {
  return t.role ? `<span class="badge al-role" title="What this number is in its finding">${esc(t.role.replaceAll("_", " "))}</span>` : "";
}
