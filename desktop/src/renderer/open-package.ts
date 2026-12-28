// A package a page works with: what it holds, and what this computer remembers about it. Two checks of a paper can show
// the same package (Computational and Descriptive), so they share one of these.
import { forPackage, host, isBackendDown, type Info, type Pkg } from "./api";
import { reportProblem } from "./errors";
import { withProgress } from "./progress";
import { loadUiState, type UiState } from "./state";
import type { AiSettings, Document, PackageProvenance, PackageSummary, Resource } from "./types";

export type Summary = PackageSummary & { jats?: string; example?: boolean; metadata_error?: string; text_notes?: string[] };

const packages = new Map<string, OpenPackage>();
/** Opening a package reports its progress per window, so one opens at a time. */
let queue: Promise<unknown> = Promise.resolve();

export class OpenPackage {
  readonly pkg: Pkg;
  info!: Info;
  summary!: Summary;
  meta: any = null;
  provenance: PackageProvenance | null = null;
  state: UiState = loadUiState(null);
  /** The AI settings it shares with the other packages of its paper. */
  ai: AiSettings | null = null;
  private ready = false;
  private opening?: Promise<void>;
  private saveTimer?: number;
  private readonly docs = new Map<string, { hash: string; doc: Document }>();

  static of(id: string): OpenPackage {
    let p = packages.get(id);
    if (!p) packages.set(id, (p = new OpenPackage(id)));
    return p;
  }

  /** Keep what the page remembers about every open package, before it is left. */
  static saveAll() {
    return Promise.all([...packages.values()].map((p) => p.saveNow()));
  }

  private constructor(readonly id: string) {
    this.pkg = forPackage(id);
  }

  get writable() {
    return !this.summary.version || this.summary.version.access === "writable";
  }

  /** Read the package, fetching its text and metadata if it has none; `progress` shows how far that is. */
  open(progress: HTMLElement): Promise<void> {
    return (this.opening ??= (queue = queue.catch(() => {}).then(() => this.load(progress))) as Promise<void>).catch((e) => {
      this.opening = undefined; // so that it can be tried again
      throw e;
    });
  }

  private async load(progress: HTMLElement) {
    await host.openPackage(this.id);
    this.info = await this.pkg.info();
    // Before this window saves its state: it takes over choices that an earlier version kept there.
    this.ai = await host.aiSettings(this.id).catch((e) => {
      if (!isBackendDown(e)) reportProblem("Reading the AI settings", e);
      return null;
    });
    this.state = loadUiState(await this.pkg.loadState().catch(() => null));
    this.summary = await withProgress(progress, this.pkg.connect());
    this.ready = true;
    if (!this.writable) return;
    [this.meta, this.provenance] = await Promise.all([
      this.pkg.get<any>("/metadata").catch(() => null),
      this.pkg.get<PackageProvenance>("/provenance").catch(() => null),
    ]);
  }

  save() {
    if (!this.ready) return;
    clearTimeout(this.saveTimer);
    this.saveTimer = window.setTimeout(() => void this.saveNow(), 400);
  }

  async saveNow() {
    clearTimeout(this.saveTimer);
    if (this.ready) await this.pkg.saveState(this.state).catch(() => {});
  }

  async loadDoc(name: string): Promise<Document> {
    const res = (await this.pkg.get<Resource[]>("/extractions")).find((x) => x.name === name);
    if (!res) throw new Error(`no extraction ${name}`);
    const hit = this.docs.get(name);
    if (hit?.hash === res.hash) return hit.doc;
    const doc = await this.pkg.get<Document>(`/extractions/${encodeURIComponent(name)}`);
    this.docs.set(name, { hash: res.hash, doc });
    return doc;
  }

  async refreshAi() {
    return (this.ai = await host.aiSettings(this.id).catch(() => this.ai));
  }

  async refreshSummary() {
    this.summary = { ...(await this.pkg.get<PackageSummary>("")), jats: this.summary.jats, example: this.summary.example, text_notes: this.summary.text_notes };
  }

  async refreshMetadata() {
    [, this.info, this.meta] = await Promise.all([this.refreshSummary(), this.pkg.info(), this.pkg.get<any>("/metadata").catch(() => null)]);
  }
}
