// One check's workflow, drawn into any page: how it runs, its status line and its stages (wizard.ts), or why it can't be
// worked on. The paper page holds one per open check; a package without a paper folder has a page with just this.
import { ApiError, isBackendDown } from "./api";
import { backendProblem } from "./backend";
import { reportProblem, summarise } from "./errors";
import { startOver } from "./library";
import type { OpenPackage } from "./open-package";
import type { Outline, OutlineItem } from "./outline";
import { mountProviders } from "./profiles";
import { reportPreview } from "./repro/report";
import { type ViewKind, Wizard } from "./repro/wizard";
import type { Task } from "../provider-types";
import type { ArchiveInfo, PackageVersion } from "./types";
import { esc, when } from "./util";

export interface CheckViewOptions {
  kind: ViewKind;
  scroller: HTMLElement;
  outline: Outline;
  /** Before the stages' ids, so that they are unique on a page with several checks. */
  prefix: string;
  /** Part of a paper's page, with the paper's own inputs above it. */
  inPaper: boolean;
  /** The way out of a package that can't be opened. */
  leave: { label: string; go(): void };
  /** Its stages, or their states, changed. */
  onStages(): void;
  /** Its title, metadata or how it was made changed. */
  onHeader(): void;
  /** Go to the extraction that the paper's checks share. */
  openExtraction?(): void;
  /** The AI settings were changed here; those of the paper's other packages are the same ones. */
  onAiChanged?(): Promise<unknown>;
}

const RECORD = "A reproduction is a record: it is never rewritten to fit a newer format. Its files stay exactly as they are.";
const START_OVER = `<button data-start-over class="primary">Start a new reproduction of this paper</button>`;

export class CheckView {
  /** The stages, for the page's outline. */
  stages: OutlineItem[] = [];
  private readonly statusEl: HTMLElement;
  private readonly stagesEl: HTMLElement;
  private readonly wizard: Wizard;
  /** Draws the AI provider line again. */
  private drawProviders?: () => void;
  /** Waits for the backend to come back, to start again at this stage. */
  private waiting?: { stop: AbortController; at?: number | "last" };

  constructor(private readonly root: HTMLElement, readonly data: OpenPackage, private readonly o: CheckViewOptions) {
    root.innerHTML = `<div class="nb-providers"></div><div class="nb-auto"></div><p class="nb-status sm" role="status" hidden></p><div class="nb-stages"></div>`;
    this.statusEl = root.querySelector(".nb-status")!;
    this.stagesEl = root.querySelector(".nb-stages")!;
    this.wizard = new Wizard({
      pkg: data.pkg,
      get state() { return data.state; },
      save: () => data.save(),
      info: () => data.info,
      summary: () => data.summary,
      refreshSummary: async () => { await data.refreshSummary(); o.onHeader(); },
      refreshMetadata: async () => { await data.refreshMetadata(); o.onHeader(); },
      meta: () => data.meta,
      ai: () => data.ai,
      refreshAi: () => data.refreshAi(),
      onAi: () => this.drawProviders?.(),
      jats: () => data.summary.jats ?? "",
      loadDoc: (name) => data.loadDoc(name),
      status: (msg, kind = "info") => this.status(msg, kind),
      autoContainer: root.querySelector<HTMLElement>(".nb-auto")!,
      stagesContainer: this.stagesEl,
      scrollContainer: o.scroller,
      outline: o.outline,
      prefix: o.prefix,
      inPaper: o.inPaper,
      onStages: (stages) => {
        this.stages = stages;
        o.onStages();
      },
      openExtraction: o.openExtraction,
      onProvenance: (prov) => {
        const changed = prov?.mode !== data.provenance?.mode;
        data.provenance = prov;
        if (changed) o.onHeader();
      },
    });
  }

  /** Open the package and draw its stages; with `at`, go to that one (`last`: the one it was left at). */
  async start(at?: number | "last") {
    this.waiting?.stop.abort();
    this.waiting = undefined;
    this.status("");
    this.stagesEl.innerHTML = `<div class="opening"><p class="muted" role="status"><span class="spinner" aria-hidden="true"></span> Opening…</p><div class="opening-progress" hidden></div></div>`;
    const { data } = this;
    try {
      await data.open(this.stagesEl.querySelector<HTMLElement>(".opening-progress")!);
      this.o.onHeader();
      const v = data.summary.version;
      if (v && !data.writable) return v.access === "read_only" ? await this.readOnly(v) : this.otherVersion(v);
      const problems = [...(data.summary.text_notes ?? []), ...(data.summary.metadata_error ? [`OpenAlex metadata: ${data.summary.metadata_error}`] : [])];
      this.status(problems.join(" "), problems.length ? "error" : "info");
      const tasks: Task[] = this.o.kind === "extraction" ? ["extraction"] :
        this.o.kind === "assessment" ? ["descriptive"] : ["extraction", "coding", "interpretation"];
      this.drawProviders = mountProviders(this.root.querySelector<HTMLElement>(".nb-providers")!, tasks, () => data.ai,
        (action) => this.wizard.confirmPureAiEdit(action), async (changes, go) => {
          data.ai = await data.pkg.changeAiSettings(changes, go);
          await (this.o.onAiChanged ?? (() => this.follow()))();
        });
      await this.wizard.start(this.o.kind, at === "last" ? data.state.step || undefined : at);
    } catch (e) {
      this.failed(e, at);
    }
  }

  go(stage: number) { return this.wizard.go(stage); }
  /** Load everything shown again. */
  render() { return this.wizard.render(); }
  /** Look for changes, such as of the AI settings, and draw only what shows them. */
  follow() { return this.wizard.refreshStates(); }
  filesChanged(paths: string[] | null) { return this.wizard.filesChanged(paths); }
  /** A closed check keeps what was typed in it, and stops asking the backend for news. */
  pause(paused: boolean) {
    this.wizard.pause(paused);
    if (paused) this.waiting?.stop.abort();
    else if (this.waiting) void this.start(this.waiting.at);
  }

  private status(msg: string, kind: "info" | "error" = "info") {
    this.statusEl.textContent = msg;
    this.statusEl.className = `nb-status sm ${kind}`;
    this.statusEl.hidden = !msg;
  }

  // ---------- when it can't be worked on ----------

  private card(html: string) {
    this.status("");
    this.stagesEl.innerHTML = `<div class="offline-card">${html}</div>`;
    this.stagesEl.querySelector("[data-leave]")?.addEventListener("click", () => this.o.leave.go());
  }

  private failed(e: unknown, at?: number | "last") {
    const leave = `<button data-leave>${esc(this.o.leave.label)}</button>`;
    if (e instanceof ApiError && e.code === "jats_unavailable") return this.card(`<h2>This article isn't supported</h2><p>${esc(e.message)}</p>
      <p class="hint">ReproCrowd works from the article's JATS XML, which Europe PMC provides for the open-access subset of PubMed Central, and PLOS for its own articles.</p>
      <div class="actions">${leave}</div>`);
    if (isBackendDown(e)) {
      this.card(`<h2>The ReproCrowd backend isn't running</h2><div class="backend-problem"></div>`);
      this.waiting = { stop: new AbortController(), at };
      return void backendProblem(this.stagesEl.querySelector(".backend-problem")!, () => void this.start(at), this.waiting.stop.signal);
    }
    reportProblem("Opening the package", e);
    this.card(`<h2>Couldn't open the package</h2><p>${esc(summarise(e))}</p><p class="hint">The banner at the top has the details.</p>
      <div class="actions"><button class="primary" data-retry>Retry</button>${leave}</div>`);
    this.stagesEl.querySelector("[data-retry]")!.addEventListener("click", () => void this.start(at));
  }

  private bindStartOver() {
    const { info, summary } = this.data;
    this.stagesEl.querySelector("[data-start-over]")?.addEventListener("click", () => startOver({ id: info.key, title: info.title, doi: info.doi, track: summary.track }));
  }

  private reveal(what: string, rel?: string) {
    void this.data.pkg.reveal(rel).catch((e) => reportProblem(`Showing the ${what}`, e));
  }

  private otherVersion(v: PackageVersion) {
    const older = v.access !== "newer";
    this.card(`<h2>Made with ${older ? "an older" : "a newer"} version of ReproCrowd</h2><p>${esc(v.message)}</p>
      <p class="hint">${esc(older ? `${RECORD} You can still look at them in its folder.` : "Opening it here could lose what the newer version recorded, so it stays as it is.")}</p>
      <div class="actions">${older ? START_OVER : ""}<button data-leave>${esc(this.o.leave.label)}</button><button data-folder>Show folder</button></div>`);
    this.bindStartOver();
    this.stagesEl.querySelector("[data-folder]")!.addEventListener("click", () => this.reveal("folder"));
  }

  private async readOnly(v: PackageVersion) {
    const { pkg } = this.data, el = this.stagesEl;
    this.status("");
    el.innerHTML = `<section class="ed-section read-only-card">
        <h2>Made with an older version of ReproCrowd <span class="badge version-badge">Read-only</span></h2>
        <p>${esc(v.message)}</p>
        <p class="hint">${esc(RECORD)}</p>
        <div class="actions">${START_OVER}<button id="ro-report" aria-disabled="true">Show report file</button><button id="ro-zip" aria-disabled="true">Show ZIP</button><button id="ro-folder">Show folder</button></div>
        <p class="small warn-inline" id="ro-why" role="status" hidden></p>
        <p class="small" id="ro-zip-note" role="status">Checking the ZIP…</p>
      </section>
      <iframe id="ro-preview" class="preview" sandbox="allow-popups" title="Report"></iframe>`;
    this.bindStartOver();
    const reportBtn = el.querySelector<HTMLButtonElement>("#ro-report")!;
    const zipBtn = el.querySelector<HTMLButtonElement>("#ro-zip")!;
    const preview = el.querySelector<HTMLIFrameElement>("#ro-preview")!;
    el.querySelector("#ro-folder")!.addEventListener("click", () => this.reveal("folder"));
    // A button that can't show its file (yet) says why when it is pressed.
    const whyEl = el.querySelector<HTMLElement>("#ro-why")!;
    const why = new Map([[reportBtn, "The report is still being read."], [zipBtn, "The ZIP is still being checked."]]);
    let asked: HTMLButtonElement | undefined;
    const say = (b: HTMLButtonElement, reason?: string) => {
      if (reason) why.set(b, reason);
      else why.delete(b);
      b.setAttribute("aria-disabled", String(!!reason));
      if (asked !== b) return;
      whyEl.textContent = reason ?? "";
      whyEl.hidden = !reason;
    };
    const onPress = (b: HTMLButtonElement, show: () => void) => b.addEventListener("click", () => {
      asked = b;
      say(b, why.get(b));
      if (!why.has(b)) show();
      else whyEl.hidden = false;
    });
    onPress(reportBtn, () => this.reveal("report", "report.html"));
    let zipPath = "";
    onPress(zipBtn, () => this.reveal("ZIP", zipPath));
    const note = (text: string) => {
      preview.srcdoc = `<p style="font:15px 'Source Sans 3',system-ui;color:#6b7280;padding:2em">${esc(text)}</p>`;
    };
    const showReport = async () => {
      try {
        preview.srcdoc = await reportPreview(pkg, await pkg.text("/report"), "it is in the package folder, under llm-calls");
        say(reportBtn);
      } catch (e) {
        const missing = e instanceof ApiError && e.code === "report_missing";
        const text = missing ? "No report was made for this reproduction." : "The report couldn't be read.";
        note(text);
        say(reportBtn, text);
        if (missing) return;
        reportProblem("Reading the report", e);
      }
    };
    const showZip = async () => {
      const line = el.querySelector<HTMLElement>("#ro-zip-note")!;
      try {
        const zip = await pkg.get<ArchiveInfo>("/archive/status");
        line.innerHTML = `ZIP: <code>${esc(zip.path)}</code>, as it was made ${esc(when(zip.created_at))}`;
        zipPath = zip.path;
        say(zipBtn);
      } catch (e) {
        const missing = e instanceof ApiError && e.code === "archive_missing";
        if (!missing && (!(e instanceof ApiError) || e.problem?.status !== 409)) reportProblem("Checking the ZIP", e);
        line.textContent = missing ? "No ZIP was made of this reproduction, and none can be made while it is read-only."
          : `The ZIP in this package can't be shared as it is: ${(e as Error).message}`;
        say(zipBtn, missing ? "There is no ZIP to show." : "This ZIP can't be shared as it is.");
      }
    };
    await Promise.all([showReport(), showZip()]);
  }
}
