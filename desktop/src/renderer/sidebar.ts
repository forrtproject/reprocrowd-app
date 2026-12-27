// Two-state left sidebar:
// - Home state: dashed "+ New reproduction" button + activity-sorted paper/package list (hover/focus holds order).
// - Paper-scoped state: "← Home" (with quiet count of *other* papers needing attention) + full-height stage outline ONLY
//   (no repeated paper title, no other packages, no Full AI / Step by step toggle).
// - Persistent bottom-left Account Bar: AI CLI status/model, creator name/avatar, Zenodo status, and Settings/theme menu.
import { host, type LibraryEntry } from "./api";
import {
  groupActivityTime,
  groupLibraryEntries,
  groupNeedsAttention,
  groupProvenanceMode,
  groupStatus,
  type GroupStatus,
  pkgName,
  sortGroupsByActivity,
} from "./library-list";
import { llmDialog, loadLlmSummary, type LlmSummary } from "./llm";
import { newReproDialog } from "./new-repro";
import { BACKEND_CONFIG_SAVED, settingsDialog } from "./settings";
import type { ProvenanceMode } from "./types";
import { esc, showError } from "./util";

export interface SidebarStage {
  id: string;
  label: string;
  state: "done" | "running" | "need" | "bad" | "todo";
  stateLabel?: string;
  detail?: string;
  disabled?: boolean;
  active?: boolean;
}

export interface SidebarPaperScope {
  /** Key of the active paper/package group (excluded from "other papers need you" count). */
  groupKey: string;
  /** Optional parent paper breadcrumb shown only when inside a workflow of a v2 paper folder. */
  paperBackLabel?: string;
  onPaperBack?: () => void;
  /** Full-height stage outline (no title, no mode toggle). */
  stages: SidebarStage[];
  onStageClick: (id: string, index: number) => void;
}

export interface SidebarCallbacks {
  onHome: () => void;
  onOpenPaper: (folder: string) => void;
  onOpenPackage: (id: string) => void;
  onOpenFolder: () => void;
  onOpenExample: () => void;
  onRevealPackage: (id: string) => void;
  onRemoveGroup: (members: LibraryEntry[]) => Promise<void>;
  onConfigChanged?: (reconnect: boolean, source?: "settings" | "llm") => void;
}

export interface PaperGroup {
  key: string;
  primary: LibraryEntry;
  members: LibraryEntry[];
  title: string;
  activityMs: number;
  needsAttention: boolean;
  provenance: ProvenanceMode | null;
  status: GroupStatus;
  missing: boolean;
  example: boolean;
}

const STAGE_ICON: Record<SidebarStage["state"], string> = {
  done: "✓",
  running: "",
  need: "!",
  bad: "✕",
  todo: "",
};

/** Pure helper: concise relative activity label ("just now", "5 min ago", "2 hours ago", "3 days ago"). */
export function formatRelativeActivity(ms: number, nowMs = Date.now()): string {
  if (!Number.isFinite(ms)) return "No recorded activity";
  const diff = Math.max(0, nowMs - ms);
  const min = Math.floor(diff / 60_000);
  if (min < 1) return "Active just now";
  if (min < 60) return `Active ${min} min ago`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `Active ${hr} ${hr === 1 ? "hour" : "hours"} ago`;
  const days = Math.floor(hr / 24);
  if (days < 30) return `Active ${days} ${days === 1 ? "day" : "days"} ago`;
  const date = new Date(ms).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  return `Active ${date}`;
}

/** Pure helper: count groups other than `activeKey` that need the user's attention. */
export function countOtherNeedsAttention(groups: Pick<PaperGroup, "key" | "needsAttention">[], activeKey: string | null): number {
  return groups.filter((g) => g.key !== activeKey && g.needsAttention).length;
}

/** Pure helper: build sorted PaperGroup summaries from flat listPackages() entries. */
export function buildPaperGroups(all: LibraryEntry[]): PaperGroup[] {
  const map = groupLibraryEntries(all);
  const groups: PaperGroup[] = [];
  for (const [key, members] of map.entries()) {
    const primary =
      members.find((m) => !m.missing && m.track !== null) ??
      members.find((m) => !m.missing) ??
      members[0];
    const title = primary.paper_path
      ? primary.title || primary.paper_path.split(/[\\/]/).pop() || primary.id
      : pkgName(primary);
    const missing = members.every((m) => m.missing);
    groups.push({
      key,
      primary,
      members,
      title,
      activityMs: groupActivityTime(members),
      needsAttention: groupNeedsAttention(members),
      provenance: groupProvenanceMode(members),
      status: groupStatus(members),
      missing,
      example: members.some((m) => !!m.example),
    });
  }
  return sortGroupsByActivity(groups);
}

function statusPill(g: PaperGroup): string {
  if (g.missing) return `<span class="tag bad">Missing</span>`;
  switch (g.status) {
    case "Running": return `<span class="tag run"><span class="spin" aria-hidden="true"></span> Running</span>`;
    case "Failed": return `<span class="tag bad">Failed</span>`;
    case "Incomplete": return `<span class="tag need">Incomplete</span>`;
    case "Done": return `<span class="tag done">Done</span>`;
    case "Not run": return `<span class="tag">Not run</span>`;
  }
}

function provPill(g: PaperGroup): string {
  if (g.example) return `<span class="tag">Example</span>`;
  if (g.provenance === "pure_ai") return `<span class="tag done">Pure AI</span>`;
  if (g.provenance === "edited_ai") return `<span class="tag need">Edited AI</span>`;
  return "";
}

export class Sidebar {
  private groups: PaperGroup[] = [];
  private scope: SidebarPaperScope | null = null;
  private filterText = "";
  private llm: LlmSummary = { level: "checking", label: "Checking AI…", detail: "Looking for coding CLIs" };
  private setup = { sandbox: true, hasName: false, hasToken: false, name: "" };
  private menuOpen = false;
  private theme: "system" | "light" | "dark" = "system";
  private lastListHtml = "";
  private refreshTimer?: number;
  private refreshId = 0;

  constructor(
    private el: HTMLElement,
    private menuEl: HTMLElement,
    private cb: SidebarCallbacks,
  ) {
    this.el.innerHTML = `
      <button type="button" id="new" aria-haspopup="dialog">+ New reproduction</button>
      <button type="button" id="back" hidden></button>
      <button type="button" id="paper-back" hidden></button>
      <div id="pk-search-wrap" hidden><input type="search" id="pk-search" placeholder="Filter papers…" aria-label="Filter papers" /></div>
      <div id="pk"></div>
      <div id="foot" role="group" aria-label="Account bar"></div>`;

    this.el.querySelector("#new")!.addEventListener("click", () => {
      this.closeDrawer();
      newReproDialog({ onCreated: this.cb.onOpenPaper });
    });
    this.el.querySelector("#back")!.addEventListener("click", () => {
      this.closeDrawer();
      this.cb.onHome();
    });
    this.el.querySelector("#paper-back")!.addEventListener("click", () => {
      this.closeDrawer();
      this.scope?.onPaperBack?.();
    });
    this.el.querySelector<HTMLInputElement>("#pk-search")!.addEventListener("input", (e) => {
      this.filterText = (e.currentTarget as HTMLInputElement).value;
      this.renderList(true);
    });

    // Click outside closes the account popover menu.
    document.addEventListener("click", (e) => {
      if (!this.menuOpen) return;
      if ((e.target as HTMLElement).closest("#menu, [data-foot='menu']")) return;
      this.closeMenu();
    });
    window.addEventListener(BACKEND_CONFIG_SAVED, () => void this.refreshAccount());
    window.addEventListener("focus", () => {
      if (!this.scope) void this.refreshPackages();
    });
    void this.refreshAccount();
    void this.refreshPackages();
  }

  /** Switch to Home state (paper list) or Paper-scoped state (stage outline only). */
  setScope(scope: SidebarPaperScope | null) {
    this.scope = scope;
    if (scope) window.clearTimeout(this.refreshTimer);
    this.render();
  }

  /** Update the active stage outline cleanly without disturbing the account bar. */
  setStages(stages: SidebarStage[]) {
    if (!this.scope) return;
    this.scope.stages = stages;
    this.renderStages();
  }

  /** Update only the active/current stage indicator during scroll-spy. */
  setActiveStage(index: number) {
    if (!this.scope) return;
    this.scope.stages.forEach((s, i) => (s.active = i === index));
    const buttons = this.el.querySelectorAll<HTMLButtonElement>("#route button[data-step]");
    buttons.forEach((b, i) => {
      const on = i === index;
      b.classList.toggle("on", on);
      if (on) b.setAttribute("aria-current", "step");
      else b.removeAttribute("aria-current");
    });
  }

  async refreshPackages() {
    window.clearTimeout(this.refreshTimer);
    const id = ++this.refreshId;
    const all = await host.listPackages().catch(() => null); // keep the last list while offline
    if (id !== this.refreshId) return;
    if (all) this.groups = buildPaperGroups(all);
    if (this.scope) {
      this.render();
      return;
    }
    this.el.querySelector<HTMLElement>("#pk-search-wrap")!.hidden = this.groups.length <= 5;
    this.renderList(false);
    if (this.groups.some((g) => g.status === "Running")) {
      this.refreshTimer = window.setTimeout(() => void this.refreshPackages(), 3000);
    }
  }

  async refreshAccount() {
    const [setup, theme] = await Promise.all([
      host.getSetup().catch(() => ({ sandbox: true, hasName: false, name: "", hasToken: false })),
      host.getTheme().catch(() => "system" as const),
    ]);
    this.theme = theme;
    this.setup = { sandbox: setup.sandbox, hasName: setup.hasName, hasToken: setup.hasToken, name: setup.name ?? "" };
    this.renderAccount();
    try {
      this.llm = await loadLlmSummary();
    } catch (e) {
      this.llm = { level: "warn", label: "AI status unavailable", detail: (e as Error).message };
    }
    this.renderAccount();
  }

  setCreatorName(name: string) {
    this.setup.name = name;
    this.setup.hasName = !!name.trim();
    this.renderAccount();
  }

  private render() {
    const one = !!this.scope;
    this.el.classList.toggle("paper", one);
    this.el.setAttribute("aria-label", one ? "Stages" : "Paper list");

    const newBtn = this.el.querySelector<HTMLButtonElement>("#new")!;
    const backBtn = this.el.querySelector<HTMLButtonElement>("#back")!;
    const paperBackBtn = this.el.querySelector<HTMLButtonElement>("#paper-back")!;
    const searchWrap = this.el.querySelector<HTMLElement>("#pk-search-wrap")!;

    newBtn.hidden = one;
    backBtn.hidden = !one;
    if (one) {
      const otherNeeds = countOtherNeedsAttention(this.groups, this.scope?.groupKey ?? null);
      backBtn.innerHTML = `<span aria-hidden="true">←</span> Home${otherNeeds ? `<span class="tag need">${otherNeeds} need${otherNeeds === 1 ? "s" : ""} you</span>` : ""}`;
      if (this.scope?.paperBackLabel && this.scope.onPaperBack) {
        paperBackBtn.hidden = false;
        paperBackBtn.id = "paper-back";
        paperBackBtn.innerHTML = `<span aria-hidden="true">←</span> ${esc(this.scope.paperBackLabel)}`;
      } else {
        paperBackBtn.hidden = true;
      }
      searchWrap.hidden = true;
      this.renderStages();
    } else {
      paperBackBtn.hidden = true;
      searchWrap.hidden = this.groups.length <= 5;
      this.renderList(true);
    }
    this.renderAccount();
  }

  private renderList(force: boolean) {
    const pk = this.el.querySelector<HTMLElement>("#pk")!;
    // Hold order while pointer hovers or keyboard focus is inside the list so cards never jump mid-click.
    const hoverHold =
      !force &&
      pk.dataset.view === "list" &&
      ((window.matchMedia?.("(hover:hover)").matches && pk.matches(":hover")) || pk.contains(document.activeElement));

    const q = this.filterText.trim().toLowerCase();
    const list = q ? this.groups.filter((g) => g.title.toLowerCase().includes(q) || g.key.toLowerCase().includes(q)) : [...this.groups];
    if (hoverHold) {
      const order = new Map([...pk.querySelectorAll<HTMLElement>("[data-group]")].map((el, i) => [el.dataset.group, i]));
      list.sort((a, b) => (order.get(a.key) ?? Infinity) - (order.get(b.key) ?? Infinity));
    }
    const html = list.length
      ? list
          .map((g) => {
            const prov = provPill(g);
            return `<div class="pk${g.missing ? " missing" : ""}" data-group="${esc(g.key)}">
              <button type="button" class="pk-main" data-open-group="${esc(g.key)}"${g.missing ? ` aria-disabled="true"` : ""}>
                <b>${esc(g.title)}</b>
                <span class="pk-tags">${statusPill(g)}${prov ? ` ${prov}` : ""}</span>
                <span class="sm m pk-time">${esc(formatRelativeActivity(g.activityMs))}</span>
              </button>
              <button type="button" class="pk-more" data-group-menu="${esc(g.key)}" aria-label="More actions for ${esc(g.title)}" title="Show folder or remove">⋯</button>
            </div>`;
          })
          .join("")
      : `<p class="pk-empty sm m">${q ? "No matching papers." : "Your reproductions will appear here."}</p>`;

    if (pk.dataset.view === "list" && this.lastListHtml === html) return;
    const y = pk.scrollTop;
    const focused = (document.activeElement as HTMLElement | null)?.dataset;
    const focusKey = focused?.openGroup ?? focused?.groupMenu;
    pk.dataset.view = "list";
    pk.innerHTML = this.lastListHtml = html;
    pk.scrollTop = y;
    if (focusKey) {
      const attr = focused?.openGroup ? "data-open-group" : "data-group-menu";
      pk.querySelector<HTMLButtonElement>(`[${attr}="${CSS.escape(focusKey)}"]`)?.focus({ preventScroll: true });
    }

    pk.querySelectorAll<HTMLButtonElement>("[data-open-group]").forEach((b) => {
      b.addEventListener("click", () => {
        const g = this.groups.find((x) => x.key === b.dataset.openGroup);
        if (!g || g.missing) return;
        this.closeDrawer();
        if (g.primary.paper_path) this.cb.onOpenPaper(g.primary.paper_path);
        else this.cb.onOpenPackage(g.primary.id);
      });
    });
    pk.querySelectorAll<HTMLButtonElement>("[data-group-menu]").forEach((b) => {
      b.addEventListener("click", (e) => {
        e.stopPropagation();
        const g = this.groups.find((x) => x.key === b.dataset.groupMenu);
        if (g) this.openGroupMenu(b, g);
      });
    });
  }

  private renderStages() {
    const pk = this.el.querySelector<HTMLElement>("#pk")!;
    const focused = pk.querySelector<HTMLButtonElement>("#route button:focus")?.dataset.step;
    const stages = this.scope?.stages ?? [];
    pk.dataset.view = "paper";
    pk.innerHTML = `<ol class="st" id="route" aria-label="Workflow stages">${stages
      .map(
        (s, i) => `<li><button type="button" data-step="${i}" data-stage-id="${esc(s.id)}" class="${s.active ? "on" : ""}"${s.active ? ` aria-current="step"` : ""}${s.disabled ? ` aria-disabled="true"` : ""}>
          <span class="ic ${s.state}" aria-hidden="true">${s.state === "running" ? `<span class="spin"></span>` : STAGE_ICON[s.state]}</span>
          <span class="st-body"><span class="st-label">${esc(s.label)}</span>${s.stateLabel ? `<span class="sr-only">${esc(s.stateLabel)}</span>` : ""}${s.detail ? `<span class="m sm st-sub">${esc(s.detail)}</span>` : ""}</span>
        </button></li>`,
      )
      .join("")}</ol>`;
    pk.querySelectorAll<HTMLButtonElement>("button[data-step]").forEach((b) => {
      if (b.dataset.step === focused) b.focus({ preventScroll: true });
      b.addEventListener("click", () => {
        this.closeDrawer();
        this.scope?.onStageClick(b.dataset.stageId ?? "", Number(b.dataset.step));
      });
    });
  }

  private renderAccount() {
    const foot = this.el.querySelector<HTMLElement>("#foot")!;
    const dotClass = this.llm.level === "ok" ? "" : this.llm.level === "checking" ? "checking" : "off";
    const nameText = this.setup.name.trim() || (this.setup.hasName ? "Creator configured" : "Add your name");
    const avatar = (this.setup.name.trim() || (this.setup.hasName ? "C" : "?"))[0].toUpperCase();
    const zenText = this.setup.hasToken
      ? this.setup.sandbox
        ? "Zenodo sandbox connected"
        : "Zenodo connected"
      : "Zenodo not connected";

    foot.innerHTML = `
      <button type="button" class="fr" id="llm-btn" data-foot="ai" aria-label="AI provider: ${esc(this.llm.label)}">
        <span class="dot ${dotClass}" aria-hidden="true"></span>
        <span class="fr-text"><span class="fr-main">${esc(this.llm.label)}</span><span class="m sm fr-sub">${esc(this.llm.detail)}</span></span>
      </button>
      <button type="button" class="fr" id="settings-btn" data-foot="menu" aria-haspopup="menu" aria-expanded="${this.menuOpen}">
        <span class="av" aria-hidden="true">${esc(avatar)}</span>
        <span class="fr-text"><span class="fr-main">${esc(nameText)}</span><span class="m sm fr-sub">${esc(zenText)}</span></span>
        <span aria-hidden="true" class="fr-gear">⚙</span>
      </button>`;

    foot.querySelector("#llm-btn")!.addEventListener("click", () => {
      llmDialog((changed) => {
        void this.refreshAccount();
        if (changed) this.cb.onConfigChanged?.(false, "llm");
      });
    });
    foot.querySelector("#settings-btn")!.addEventListener("click", (e) => {
      e.stopPropagation();
      if (this.menuOpen) this.closeMenu();
      else this.openAccountMenu();
    });
  }

  private openAccountMenu() {
    this.menuOpen = true;
    const t = this.theme;
    this.menuEl.hidden = false;
    this.menuEl.setAttribute("role", "menu");
    this.menuEl.innerHTML = `
      <button type="button" role="menuitem" id="adopt-btn">Open a paper or package…</button>
      <button type="button" role="menuitem" id="examples-btn">Try an example</button>
      <hr class="menu-sep" />
      <div class="menu-label sm m">Appearance</div>
      <div class="menu-theme" role="group" aria-label="Appearance">
        ${(["system", "light", "dark"] as const).map((v) => `<button type="button" data-theme-pick="${v}" aria-pressed="${t === v}">${v[0].toUpperCase() + v.slice(1)}</button>`).join("")}
      </div>
      <hr class="menu-sep" />
      <button type="button" role="menuitem" id="menu-settings">⚙ Settings…</button>`;
    this.menuEl.querySelector("#adopt-btn")!.addEventListener("click", () => {
      this.closeMenu();
      this.cb.onOpenFolder();
    });
    this.menuEl.querySelector("#examples-btn")!.addEventListener("click", () => {
      this.closeMenu();
      this.cb.onOpenExample();
    });
    this.menuEl.querySelectorAll<HTMLButtonElement>("[data-theme-pick]").forEach((b) => {
      b.addEventListener("click", async () => {
        const next = b.dataset.themePick as "system" | "light" | "dark";
        await host.setConfig({ theme: next })
          .then(() => { this.theme = next; })
          .catch((e) => showError("Changing the appearance", e));
        this.closeMenu();
      });
    });
    this.menuEl.querySelector("#menu-settings")!.addEventListener("click", () => {
      this.closeMenu();
      settingsDialog((reconnect) => {
        void this.refreshAccount();
        this.cb.onConfigChanged?.(reconnect, "settings");
      });
    });
    this.renderAccount();
  }

  private openGroupMenu(anchor: HTMLButtonElement, g: PaperGroup) {
    this.menuOpen = true;
    const rect = anchor.getBoundingClientRect();
    this.menuEl.hidden = false;
    this.menuEl.setAttribute("role", "menu");
    this.menuEl.style.bottom = "auto";
    this.menuEl.style.top = `${Math.min(window.innerHeight - 120, Math.max(8, rect.bottom + 4))}px`;
    this.menuEl.style.left = `${Math.min(280, Math.max(10, rect.left - 180))}px`;
    this.menuEl.innerHTML = `
      ${g.missing ? "" : `<button type="button" role="menuitem" data-gm="reveal">Show folder</button>`}
      <button type="button" role="menuitem" data-gm="remove">Remove from list</button>`;
    this.menuEl.querySelector('[data-gm="reveal"]')?.addEventListener("click", () => {
      this.closeMenu();
      this.cb.onRevealPackage(g.primary.id);
    });
    this.menuEl.querySelector('[data-gm="remove"]')!.addEventListener("click", () => {
      this.closeMenu();
      void this.cb.onRemoveGroup(g.members);
    });
  }

  private closeDrawer() {
    document.body.classList.remove("nav");
    const backdrop = document.getElementById("side-backdrop");
    if (backdrop) backdrop.hidden = true;
  }

  private closeMenu() {
    this.menuOpen = false;
    this.menuEl.hidden = true;
    this.menuEl.style.top = "";
    this.menuEl.style.bottom = "";
    this.menuEl.style.left = "";
    this.renderAccount();
  }
}
