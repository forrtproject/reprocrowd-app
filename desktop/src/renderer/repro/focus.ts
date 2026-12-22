// What the focused view of the paper shows: every heading, the quoted passages, the sentences next to them for
// context, and in place of everything else a gap that says what was skipped. This only plans; it touches no page.
import { type Float, sectionTree, type SectionNode } from "../doc";
import type { Document } from "../types";

export type FocusNode =
  | { type: "heading"; id: string; title: string; level: number }
  | { type: "sentence"; id: string; role: "quoted" | "context" }
  /** A figure or table, shown whole with its caption. */
  | { type: "float"; id: string }
  /** Skipped sentences, figures and tables (`ids`, in reading order). The gap's own id is stable while its first skipped element is. */
  | { type: "gap"; id: string; ids: string[]; text: string; expanded: boolean };

/** Heading id of the figures and tables that belong to no section. */
export const LOOSE = "loose-floats";

/** The furthest context reaches past a quoted sentence where the text was cut into fragments. */
const MAX_CONTEXT = 2;

interface Unit { id: string; paragraph?: string; text?: string; float?: Float; shown?: "quoted" | "context" | "float" }

const short = (text: string) => text.split(/\s+/).filter(Boolean).length < 3;
/** The text starts in the middle of a sentence or is only a parenthesis, so the one before belongs to it (or it is too short to help alone). */
const cutBefore = (text: string) => short(text) || /^["'“”‘’([]*[\p{Ll},;:)\]]/u.test(text) || /^\([^.!?]*\)[.,;]?$/.test(text);
/** The text stops in the middle of a sentence, so the one after belongs to it. */
const cutAfter = (text: string) => short(text) || !/[.!?:]["'”’)\]]*$/.test(text.trim());

/**
 * The focused view of `doc` in reading order (a section's figures and tables after its text, as the reader shows them).
 * A quoted paragraph quotes its sentences, a quoted caption its figure or table. A quoted section adds nothing: its
 * heading is there anyway. Ids that aren't in the text are ignored.
 */
export function focusPlan(doc: Document, quotedIds: Iterable<string>, expandedGaps: ReadonlySet<string> = new Set()): FocusNode[] {
  const quoted = new Set(quotedIds);
  const { roots, loose } = sectionTree(doc);
  const out: FocusNode[] = [];
  const floatUnit = (f: Float): Unit => ({ id: f.id, float: f, shown: quoted.has(f.id) || f.caption.some((s) => quoted.has(s.id)) ? "float" : undefined });
  const visit = (n: SectionNode) => {
    out.push({ type: "heading", id: n.section.id, title: n.section.title, level: n.section.level });
    const sentences: Unit[] = n.section.paragraphs.flatMap((p) =>
      p.sentences.map((s) => ({ id: s.id, paragraph: p.id, text: s.text, shown: quoted.has(s.id) || quoted.has(p.id) ? ("quoted" as const) : undefined })));
    addContext(sentences);
    pushUnits(out, [...sentences, ...n.floats.map(floatUnit)], expandedGaps);
    n.children.forEach(visit);
  };
  roots.forEach(visit);
  if (loose.length) {
    out.push({ type: "heading", id: LOOSE, title: "Figures and tables", level: 1 });
    pushUnits(out, loose.map(floatUnit), expandedGaps);
  }
  return out;
}

/** Mark the sentence on each side of every quoted one, going on past a fragment. The units are one section's. */
function addContext(units: Unit[]) {
  for (const [i, u] of units.entries()) {
    if (u.shown !== "quoted") continue;
    for (const [step, cut] of [[-1, cutBefore], [1, cutAfter]] as const) {
      for (let k = 1; k <= MAX_CONTEXT; k++) {
        const next = units[i + step * k];
        if (!next || next.shown === "quoted") break;
        next.shown = "context";
        if (!cut(next.text!)) break;
      }
    }
  }
}

function pushUnits(out: FocusNode[], units: Unit[], expandedGaps: ReadonlySet<string>) {
  for (let i = 0; i < units.length; ) {
    const u = units[i];
    if (u.shown) {
      out.push(u.shown === "float" ? { type: "float", id: u.id } : { type: "sentence", id: u.id, role: u.shown });
      i++;
      continue;
    }
    const skipped: Unit[] = [];
    while (i < units.length && !units[i].shown) skipped.push(units[i++]);
    const id = `gap:${skipped[0].id}`;
    out.push({ type: "gap", id, ids: skipped.map((s) => s.id), text: gapText(skipped), expanded: expandedGaps.has(id) });
  }
}

const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? "" : "s"}`;

/** What a gap skips, e.g. "⋯ 14 sentences in 3 paragraphs, Table 2". Many figures and tables are counted, not named. */
function gapText(skipped: Unit[]): string {
  const sentences = skipped.filter((u) => !u.float);
  const floats = skipped.flatMap((u) => (u.float ? [u.float] : []));
  const paragraphs = new Set(sentences.map((u) => u.paragraph)).size;
  const of = (kind: Float["kind"]) => floats.filter((f) => f.kind === kind);
  const parts = sentences.length ? [count(sentences.length, "sentence") + (paragraphs > 1 ? ` in ${paragraphs} paragraphs` : "")] : [];
  if (floats.length <= 3) parts.push(...floats.map((f) => f.label.trim() || `1 ${f.kind}`));
  else for (const kind of ["figure", "table"] as const) if (of(kind).length) parts.push(count(of(kind).length, kind));
  return `⋯ ${parts.join(", ")}`;
}
