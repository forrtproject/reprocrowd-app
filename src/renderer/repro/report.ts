// Step 7: the report, the package archive, and the deposit on Zenodo. A deposit is uploaded as a draft (with a
// reserved DOI) that you can look at on Zenodo; publishing registers the DOI for good and is a separate step here or
// on Zenodo. What goes into the upload can be chosen: the paper's own material only when its license allows.
// A GitHub pilot is the lighter, unreviewed alternative: an issue per reproduction, the files of each run in a release.
import { ApiError, cliModel, DepositPreview, host, LlmModel, LlmModels, modelCompatible, PilotAccount, PilotPreview, PilotRecord, pkg, ZenodoAccount, ZenodoRecord } from "../api";
import { settingsDialog } from "../settings";
import type { ArchiveInfo, GithubPilot, InterpretationView, Job, LlmProfile, OverallAssessment, PackageSummary, PackageVerdict, ReportResult, SourceLicenseInfo, ValidationReport, ZenodoDeposit } from "../types";
import { confirmDialog, dataUrl, esc, modal, pilotLabel, showError, showPrompt, sizeText, when } from "../util";
import { claimCountsHtml, provenanceLabel, verdictBadge } from "./original-code";
import { packageImage, STATUS_LABEL } from "./run";
import type { Step, Wizard } from "./wizard";

/**
 * The report links its figures relative to the package folder, but the preview is a sandboxed srcdoc frame, where
 * they would resolve against the UI's own address. So the images go into the previewed HTML; report.html stays as is.
 */
async function inlineImages(html: string): Promise<string> {
  const doc = new DOMParser().parseFromString(html, "text/html");
  const local = [...doc.images].filter((img) => !/^[a-z][a-z0-9+.-]*:/i.test(img.getAttribute("src") ?? ""));
  await Promise.all(
    local.map(async (img) => {
      const path = img.getAttribute("src")!.split("/").map(encodeURIComponent).join("/");
      // An image that can't be read shows as its alt text, as it would in report.html itself.
      img.src = await packageImage(`/files/${path}`).then((f) => dataUrl(f.data, f.type)).catch(() => "");
    }),
  );
  return `<!doctype html>${doc.documentElement.outerHTML}`;
}

/**
 * The full texts that came from the user's disk (a local file, an upload, or a conversion of one), as the backend
 * judges them for `local_paper_text`: such a package may be unpublished research and isn't deposited on Zenodo.
 */
function localFulltexts(resources: any[]): string[] {
  const fts = new Map<string, any>(resources.filter((r) => r.reprocrowd?.kind === "fulltext").map((r) => [r.name, r]));
  const local = (r: any, seen: Set<string>): boolean => {
    const o = r.reprocrowd.origin;
    if (o?.type === "local" || o?.type === "upload") return true;
    if (o?.type !== "conversion") return false;
    const src = fts.get(o.source);
    return !src || seen.has(src.name) || local(src, new Set([...seen, r.name]));
  };
  return [...fts.values()].filter((r) => local(r, new Set())).map((r) => r.name);
}

const DEPOSIT_STATUS: Record<ZenodoDeposit["status"], string> = { draft: "Draft", published: "Published", discarded: "Discarded", gone: "Deleted on Zenodo" };
const LOCAL_PAPER = {
  zenodo: "The paper's text comes from a file on your computer. Only reproductions of published papers, started from their DOI, can be deposited on Zenodo; the report and the ZIP are yours to keep.",
  github: "The paper's text comes from a file on your computer. Only reproductions of published papers, started from their DOI, can be submitted as GitHub pilots; the report and the ZIP are yours to keep.",
};
const GROUP_LABEL: Record<string, string> = { paper: "The paper's full texts, extractions and original figures", inputs: "The input files (the original data and code)" };
const OVERALL_LABEL: Record<OverallAssessment, string> = {
  conclusions_supported: "Conclusions supported",
  conclusions_supported_with_caveats: "Conclusions supported with caveats",
  conclusions_partially_supported: "Conclusions partially supported",
  conclusions_not_supported: "Conclusions not supported",
  unassessable_blocked: "Unassessable / blocked",
};

export class ReportStep implements Step {
  title = "Report & deposit";
  private report?: string;
  private reportResult?: ReportResult;
  private interpretation?: InterpretationView;
  /** interpretation.json exists but can't be read: it can still be removed or regenerated. */
  private interpretationError?: string;
  private llmProfiles: LlmProfile[] = [];
  private recordedVerdict?: PackageVerdict;
  private sourceLicense?: SourceLicenseInfo;
  private hasRecordedComparison = false;
  private manifest?: { resources?: any[]; reprocrowd: { archive?: ArchiveInfo | null; identifiers?: Record<string, string>; reproduction_id?: string | null } };
  private validation?: ValidationReport;
  private deposits: ZenodoDeposit[] = [];
  private lastRun?: Job;
  private account?: ZenodoAccount;
  private preview?: DepositPreview | Error;
  private records?: ZenodoRecord[] | Error;
  private pilots: GithubPilot[] = [];
  private pilotsError?: Error;
  private pilotAccount?: PilotAccount;
  private pilotPreview?: PilotPreview | Error;
  /** Pilot issues for this paper in the pilots repository, this reproduction's own included. */
  private paperPilots?: PilotRecord[] | Error;
  /** Groups left out, as chosen here (undefined: the default from the preview). */
  private exclude?: Set<string>;
  private note = "";
  /** The pilot preview follows the choice of files (#rp-pilot waits for it); only the latest request's answer counts. */
  private pilotSeq = 0;
  private pilotPending = false;

  constructor(private w: Wizard) {}

  async load() {
    const [manifest, deposits, pilots, jobs, validation, report, spec, interp] = await Promise.all([
      pkg.get<any>("/manifest"),
      pkg.get<ZenodoDeposit[]>("/deposits"),
      pkg.get<GithubPilot[]>("/pilots").catch((e) => e as Error),
      pkg.get<Job[]>("/jobs"),
      pkg.get<ValidationReport>("/validation").catch(() => undefined),
      pkg.text("/report").catch(() => undefined),
      this.w.originalCode ? pkg.originalCode() : undefined,
      pkg.interpretation().catch((e) => (e instanceof ApiError && e.code === "interpretation_invalid" ? e : undefined)),
    ]);
    this.manifest = manifest;
    this.deposits = deposits;
    [this.pilots, this.pilotsError] = pilots instanceof Error ? [[], pilots] : [pilots, undefined];
    this.lastRun = jobs.filter((j) => j.type === "run").pop();
    this.validation = validation;
    this.report = report && (await inlineImages(report));
    [this.interpretation, this.interpretationError] = interp instanceof ApiError ? [undefined, interp.problem?.detail ?? interp.message] : [interp, undefined];
    if (!this.llmProfiles.length) this.llmProfiles = await host.service<LlmProfile[]>("/v1/llm-profiles").catch(() => []);
    if (this.w.originalCode) {
      this.sourceLicense = spec?.source_bundle.license_info;
      this.hasRecordedComparison = !!manifest.resources?.some((r: { path: string }) => r.path === "comparison.json");
      this.recordedVerdict = report && manifest.resources?.some((r: { path: string }) => r.path === "verdict.json")
        ? await pkg.get<PackageVerdict>("/files/verdict.json").catch(() => undefined)
        : undefined;
    }
    const doi = this.doi();
    // A preview for an earlier choice of files that is still on its way is superseded by this one.
    const seq = ++this.pilotSeq;
    let pilotPreview: PilotPreview | Error | undefined;
    // Account, preview and existing records are shown, but never block the step.
    [this.account, this.preview, this.records, this.pilotAccount, pilotPreview, this.paperPilots] = await Promise.all([
      host.zenodoAccount().catch(() => undefined),
      this.manifest?.reprocrowd.archive ? host.depositPreview({ note: "" }).catch((e) => e as Error) : Promise.resolve(undefined),
      doi ? host.zenodoRecords(doi).catch((e) => e as Error) : Promise.resolve([]),
      host.pilotAccount().catch(() => undefined),
      this.manifest?.reprocrowd.archive ? host.pilotPreview({ note: "", exclude: this.excludeList() }).catch((e) => e as Error) : Promise.resolve(undefined),
      doi ? host.pilotRecords(doi).catch((e) => e as Error) : Promise.resolve([]),
    ]);
    if (seq === this.pilotSeq) [this.pilotPreview, this.pilotPending] = [pilotPreview, false];
    if (!this.exclude && this.preview && !(this.preview instanceof Error)) this.exclude = new Set(this.preview.exclude);
  }

  /** The pilot preview for the files chosen now: the backend checks the size limit and what may be published. */
  private async refreshPilot() {
    const seq = ++this.pilotSeq;
    this.pilotPending = true;
    const pv = await host.pilotPreview({ note: "", exclude: this.excludeList() }).catch((e) => e as Error);
    if (seq !== this.pilotSeq) return;
    [this.pilotPreview, this.pilotPending] = [pv, false];
    if (this.w.steps[this.w.step] === this) this.w.draw();
  }

  private doi(): string {
    const summary: PackageSummary = this.w.app.summary();
    return this.manifest?.reprocrowd.identifiers?.doi ?? (summary.identifier?.scheme === "doi" ? summary.identifier.value : "");
  }

  draw(body: HTMLElement) {
    const st = this.w.app.state;
    const archive = this.manifest?.reprocrowd.archive;
    const doi = this.doi();
    const a = this.account;
    const errs = this.validation?.errors ?? [];
    const warns = this.validation?.warnings ?? [];
    const server = a?.sandbox ? "the Zenodo sandbox" : "Zenodo";
    const original = this.w.originalCode;
    const verdict = this.recordedVerdict;
    const packageStatus = verdict?.package_status ?? this.reportResult?.package_status;
    const counts = verdict?.counts ?? this.reportResult?.claim_counts;
    const provenance = Object.entries(verdict?.provenance_counts ?? {}).filter(([, count]) => count > 0);
    const comparison = original && verdict ? this.hasRecordedComparison : this.reportResult?.comparison != null;
    const local = localFulltexts(this.manifest?.resources ?? []);
    const runCheck = this.lastRun ? `Last run: ${this.lastRun.status}${this.lastRun.status === "succeeded" ? "" : " (step 6)"}` :
      original ? "The authors' scripts ran successfully (step 6)" : "The master script ran successfully (step 6)";
    const checks: [boolean, string, string?][] = [
      local.length
        ? [false, LOCAL_PAPER.zenodo]
        : [!!doi, doi ? `DOI ${doi}` : "The paper has a DOI (the record links to it, and OpenAlex provides its metadata)"],
      [this.lastRun?.status === "succeeded", runCheck],
      [!!this.report, "Report created"],
      [!!archive, archive ? `ZIP created ${when(archive.created_at)}` : "ZIP created"],
      [!!a?.creator.name, a?.creator.name ? `Signed as ${a.creator.name}${a.creator.orcid ? ` (ORCID ${a.creator.orcid})` : ""}` : "Your name for the record (Settings)", "you"],
      [!!a?.hasToken, a?.hasToken ? `Zenodo token for ${a.sandbox ? "the sandbox" : "zenodo.org"}` : `A Zenodo token for ${a?.sandbox ? "the sandbox" : "zenodo.org"} (Settings)`, "zenodo"],
    ];
    const pv = this.preview instanceof Error ? undefined : this.preview;
    const stale = this.preview instanceof ApiError && this.preview.code === "archive_stale";
    // The package or its results changed after the report was made: the deposit and the pilot refuse it until both the
    // report and then the ZIP are made again.
    const reportStale = [this.preview, this.pilotPreview].find((p): p is ApiError => p instanceof ApiError && p.code === "report_stale");
    // ...or the opt-in assessment is: regenerating the report doesn't help then, regenerating or removing the assessment does
    const interpStale = !!reportStale && (!!this.interpretation?.stale || !!this.interpretationError);
    // The same archive with the same files left out is already on Zenodo (the backend would refuse it).
    const exclusions = new Set(this.excludeList());
    const exNow = [...exclusions].sort().join();
    const already = archive && this.deposits.find((d) => (d.status === "draft" || d.status === "published") && d.archive_sha256 === archive.sha256 && [...d.exclude].sort().join() === exNow);
    const ready = checks.every(([ok]) => ok) && !!pv && !already && !this.w.running.has("deposit");
    const c = st.compare;
    const others = Array.isArray(this.records) ? this.records.filter((r) => !this.deposits.some((d) => d.deposition_id === Number(r.id))) : [];
    const groups = pv ? Object.entries(pv.contents.groups).filter(([, g]) => g.resources.length) : [];
    const lic = pv?.contents.paper_license;
    body.innerHTML = `
    <div class="cols cols-report">
      <div class="col-flex">
        <section class="card">
          <h3>Report</h3>
          <p class="hint">${original ? "Records the verification verdict, target provenance, and any blockers, alongside the comparison when results are available." : `The comparison (rounding ${c.rounding === "reported" ? "as reported" : `${c.rounding} decimals`}, tolerance ${c.threshold} %, as set in step 6), the provenance of every target, the sources, LLM calls, inputs, plan and every file with its hash.`}</p>
          <div class="actions"><button id="rp-report" class="primary" ${this.w.running.has("report") ? "disabled" : ""}>${this.report ? "Regenerate report" : "Create report"}</button>${this.report ? `<button id="rp-report-show">Show file</button>` : ""}</div>
          ${interpStale ? `<p class="warn-inline">The interpretive assessment is out of date (${esc(reportStale!.message.split(";")[0])}). Regenerate or remove it, then recreate the ZIP, before depositing or submitting a pilot.</p>` : reportStale ? `<p class="warn-inline">The package or its results changed since this report was generated (${esc(reportStale.message.split(";")[0])}). Regenerate the report, then recreate the ZIP, before depositing or submitting a pilot.</p>` : ""}
          ${original && packageStatus ? `<div class="original-note">${verdictBadge(packageStatus)}
            ${verdict?.reason ? `<p>${esc(verdict.reason)}</p>` : ""}
            ${counts ? claimCountsHtml(counts) : ""}
            ${provenance.length ? `<p class="small">Target provenance · ${provenance.map(([kind, count]) => `${esc(provenanceLabel(kind))} (${count})`).join(" · ")}</p>` : ""}
            ${comparison ? "" : `<p class="hint">This report has no reproduced results to compare.${packageStatus === "blocked" && this.lastRun?.status !== "succeeded" ? " You can still create a local ZIP." : ""}</p>`}
          </div>` : ""}
          ${comparison && this.reportResult?.comparison != null ? `<p class="ok">✓ ${this.reportResult.matched} of ${esc(this.reportResult.reproduced.split("/")[1] ?? "?")} match; ${this.reportResult.within} more within tolerance (exploratory) · ${Object.entries(this.reportResult.summary).map(([k, v]) => `${STATUS_LABEL[k as keyof typeof STATUS_LABEL] ?? k}: ${v}`).join(", ")}</p>` : ""}
        </section>
        ${this.interpretationCard()}
        <section class="card">
          <h3>Package archive</h3>
          ${errs.length ? `<details class="warn" open><summary>The package doesn't validate (${errs.length} problem${errs.length > 1 ? "s" : ""}); the ZIP needs a valid package</summary><ul>${errs.slice(0, 40).map((e) => `<li><code>${esc(e.stage)}</code> ${esc(e.resource ?? "")} ${esc(e.message)}</li>`).join("")}</ul></details>` : this.validation ? `<p class="ok">✓ The package validates (manifest, file hashes, schemas, references).</p>` : ""}
          ${warns.length ? `<details class="warn-soft"><summary>${warns.length} advisory warning${warns.length === 1 ? "" : "s"} (do not block archiving)</summary><ul>${warns.slice(0, 40).map((w) => `<li><code>${esc(w.stage)}</code> ${esc(w.resource ?? "")} ${esc(w.message)}</li>`).join("")}</ul></details>` : ""}
          <div class="actions"><button id="rp-zip" ${this.report && !this.w.running.has("zip") ? "" : "disabled"}>${archive ? "Recreate ZIP" : "Create ZIP"}</button>${archive ? `<button id="rp-zip-show">Show file</button>` : ""}</div>
          ${archive ? `<p class="small"><code>${esc(archive.path)}</code> · ${sizeText(archive.bytes)} · ${archive.files} files · SHA-256 <code title="${esc(archive.sha256)}">${esc(archive.sha256.slice(0, 12))}…</code></p>` : `<p class="hint">A Frictionless zipped data package: <code>datapackage.json</code> and every file it lists.</p>`}
          ${original ? this.licenseHint() : ""}
          ${interpStale ? `<p class="warn-inline small">The interpretive assessment is out of date: regenerate or remove it, then recreate the ZIP.</p>` : reportStale ? `<p class="warn-inline small">The report is out of date: regenerate it first, then recreate the ZIP.</p>` : stale ? `<p class="warn-inline small">The package changed since the ZIP was made; recreate it before depositing.</p>` : ""}
        </section>
        <section class="card submit-card">
          <h3>Deposit on Zenodo ${a?.sandbox ? `<span class="badge sandbox" title="sandbox.zenodo.org: for testing, DOIs aren't real">Sandbox</span>` : `<span class="badge live">zenodo.org</span>`}</h3>
          <ul class="checklist">${checks.map(([ok, label, fix]) => `<li class="${ok ? "ok" : "no"}">${ok ? "✓" : "✗"} ${esc(label)}${!ok && fix ? ` <a href="#" data-settings="${fix}">Settings…</a>` : ""}</li>`).join("")}</ul>
          ${pv ? `
          <h4>What is uploaded</h4>
          <p class="hint">A Zenodo record is public and permanent. ${original ? "The ZIP includes the targets, verdict and report, with outputs and comparison when available." : "The ZIP always holds the targets, plan, script, outputs, comparison and report."}</p>
          <div class="groups">${groups.map(([g, info]) => `<label class="inline"><input type="checkbox" data-group="${esc(g)}" ${exclusions.has(g) ? "" : "checked"} ${g === "inputs" && this.inputsRestricted ? "disabled" : ""} /> ${esc(GROUP_LABEL[g] ?? info.description)} <span class="muted small">(${info.resources.length} file${info.resources.length === 1 ? "" : "s"}, ${sizeText(info.bytes)})</span></label>`).join("") || `<span class="muted small">Nothing optional in this package.</span>`}</div>
          ${pv.contents.groups.paper?.resources.length ? `<p class="small ${lic && !pv.contents.default_exclude.includes("paper") ? "ok" : "warn-soft"}">${lic ? `OpenAlex reports the license <b>${esc(lic)}</b> for the paper.` : "OpenAlex reports no license for the paper."} ${pv.contents.default_exclude.includes("paper") ? "Include its material only if you may redistribute it." : "Its material may be redistributed with attribution."}</p>` : ""}
          ${pv.contents.groups.inputs?.resources.length && !this.inputsRestricted ? `<p class="hint">Include the input files only if their license allows redistribution (most open data repositories use CC-BY or CC0).</p>` : ""}
          ${this.fileList(pv)}
          <label>Note for the record (optional) <textarea id="rp-note" rows="2" placeholder="e.g. what didn't reproduce and why">${esc(this.note)}</textarea></label>
          <div class="actions"><button id="rp-deposit" class="primary big" ${ready ? "" : "disabled"}>${this.w.running.has("deposit") ? "Uploading…" : `Upload to ${server} as a draft`}</button><button id="rp-metadata">Show metadata</button></div>
          ${already ? `<p class="hint">This ZIP is already on Zenodo (${already.status === "draft" ? "as a draft" : "published"}). A changed package (new run or report, then a new ZIP) or another choice of files makes a new deposit.</p>` : ""}
          ` : this.preview instanceof Error && !stale && !reportStale && !local.length ? `<p class="hint">${esc(this.preview.message)}</p>` : ""}
          ${this.deposits.length ? `<h4>Deposits of this package</h4><ul class="deposits">${this.deposits.map((d) => this.depositRow(d)).join("")}</ul>` : ""}
          ${others.length ? `<h4>Other ReproCrowd records for this paper</h4><ul class="small">${others.map((r) => `<li><a href="#" data-open="${esc(r.url)}">${esc(r.creators.join("; ") || "unknown")}, ${esc(r.published ?? "")}</a>${r.doi ? ` · <code>${esc(r.doi)}</code>` : ""}</li>`).join("")}</ul>` : this.records instanceof Error ? `<p class="warn-soft small">Couldn't search ${server} for other records of this paper.</p>` : ""}
        </section>
        ${this.pilotCard([local.length ? [false, LOCAL_PAPER.github] : checks[0], ...checks.slice(1, 4)], exNow)}
      </div>
      <iframe id="rp-preview" class="preview" sandbox="" title="Report preview"></iframe>
    </div>`;
    body.querySelector<HTMLIFrameElement>("#rp-preview")!.srcdoc = this.report ?? `<p style="font:15px 'Source Sans 3',system-ui;color:#6b7280;padding:2em">No report yet.</p>`;
    body.querySelector("#rp-report")!.addEventListener("click", async () => {
      this.recordedVerdict = undefined;
      const r = await this.w.busy("report", "Creating the report", () => pkg.put<ReportResult>("/report", { rounding: c.rounding, threshold: c.threshold }));
      if (r) {
        this.reportResult = r.data;
        this.w.draw();
      }
    });
    body.querySelector("#rp-report-show")?.addEventListener("click", () => host.reveal("report.html"));
    body.querySelector("#rp-interp-run")?.addEventListener("click", () => this.interpretationDialog());
    body.querySelector("#rp-interp-show")?.addEventListener("click", () => host.reveal("interpretation.json"));
    body.querySelector("#rp-interp-rm")?.addEventListener("click", () => this.removeInterpretation());
    body.querySelector("#rp-zip")!.addEventListener("click", () => this.w.busy("zip", "Creating the ZIP", () => pkg.put("/archive", {})));
    body.querySelector("#rp-zip-show")?.addEventListener("click", () => archive && host.reveal(archive.path));
    body.querySelectorAll<HTMLInputElement>("[data-group]").forEach((cb) =>
      cb.addEventListener("change", () => {
        this.exclude ??= new Set();
        if (cb.checked) this.exclude.delete(cb.dataset.group!);
        else this.exclude.add(cb.dataset.group!);
        void this.refreshPilot(); // marks the pilot preview pending before the redraw
        this.w.draw();
      }),
    );
    body.querySelector<HTMLTextAreaElement>("#rp-note")?.addEventListener("input", (e) => (this.note = (e.target as HTMLTextAreaElement).value));
    body.querySelector("#rp-metadata")?.addEventListener("click", () => this.showMetadata());
    body.querySelector("#rp-deposit")?.addEventListener("click", () => this.deposit());
    body.querySelectorAll<HTMLElement>("[data-settings]").forEach((el) =>
      el.addEventListener("click", (e) => {
        e.preventDefault();
        settingsDialog(() => this.w.render(), el.dataset.settings === "github" ? "github" : "zenodo");
      }),
    );
    body.querySelector("#rp-pilot")?.addEventListener("click", () => this.submitPilot());
    body.querySelectorAll<HTMLElement>("[data-open]").forEach((el) =>
      el.addEventListener("click", (e) => {
        e.preventDefault();
        host.openUrl(el.dataset.open!).catch((err) => showError("Open", err));
      }),
    );
    body.querySelectorAll<HTMLElement>("[data-open-deposit]").forEach((el) =>
      el.addEventListener("click", (e) => {
        e.preventDefault();
        host.openDeposit(el.dataset.openDeposit!).catch((err) => showError("Open", err));
      }),
    );
    body.querySelectorAll<HTMLButtonElement>("[data-dep]").forEach((b) => b.addEventListener("click", () => this.action(b.dataset.dep!, b.dataset.action as "refresh" | "publish" | "discard")));
  }

  /** Opt-in LLM-assisted interpretive reporting pass: clearly separated from deterministic counts/verdicts. */
  private interpretationCard() {
    const view = this.interpretation;
    const it = view?.interpretation;
    const busy = this.w.running.has("interpretation");
    const disabled = !this.report || busy ? "disabled" : "";
    const counts = it
      ? [
          `${it.claim_assessments.length} claim assessment${it.claim_assessments.length === 1 ? "" : "s"}`,
          it.false_assurance_flags.length ? `${it.false_assurance_flags.length} false-assurance caveat${it.false_assurance_flags.length === 1 ? "" : "s"}` : "",
          it.paper_error_candidates.length ? `${it.paper_error_candidates.length} paper-error candidate${it.paper_error_candidates.length === 1 ? "" : "s"}` : "",
        ].filter(Boolean).join(" · ")
      : "";
    return `<section class="card">
      <h3>Interpretive assessment <span class="badge sandbox" title="Opt-in LLM-assisted assessment; never alters comparison.json or verdict.json">Opt-in · LLM-assisted</span></h3>
      <p class="hint">Optionally asks an LLM to read the paper, deterministic results, logs, and notes to assess which claims did not reproduce, why, and which deviations matter for the scientific conclusions. Separate from <code>comparison.json</code> and <code>verdict.json</code>.</p>
      ${this.interpretationError ? `<p class="warn-inline small">${esc(this.interpretationError)}</p>` : ""}
      ${view?.stale ? `<p class="warn-inline small">${esc(view.stale_reason ?? "The stored interpretation is out of date.")} It is hidden from <code>report.html</code> until you regenerate or remove it.</p>` : ""}
      ${it && !view?.stale ? `<div class="original-note">
        <span class="badge ${it.overall_assessment === "conclusions_supported" ? "ok-badge" : "warn-badge"}">${esc(OVERALL_LABEL[it.overall_assessment] ?? it.overall_assessment)}</span>
        <p>${esc(it.executive_summary)}</p>
        <p class="small muted">${esc(counts)} · Profile <code>${esc(it.provenance.profile)}</code> (${esc(it.provenance.model || "default")}) · ${esc(when(it.provenance.generated_at))}</p>
      </div>` : ""}
      <div class="actions">
        <button id="rp-interp-run" ${view?.stale ? `class="primary" ` : ""}${disabled}>${busy ? "Generating…" : it ? "Regenerate interpretation…" : "Generate interpretive assessment…"}</button>
        ${it || this.interpretationError ? `<button id="rp-interp-show">Show JSON</button><button id="rp-interp-rm" ${busy ? "disabled" : ""}>Remove</button>` : ""}
      </div>
      ${!this.report ? `<p class="hint">Create the deterministic report first.</p>` : ""}
    </section>`;
  }

  private async interpretationDialog() {
    const st = this.w.app.state;
    const defProfile = this.llmProfiles.find((p) => p.name === st.llmProfile)?.name ?? this.llmProfiles.find((p) => p.default)?.name ?? this.llmProfiles[0]?.name ?? "";
    const dlg = modal("dlg-wide", `<form method="dialog">
      <h3>Opt-in interpretive assessment</h3>
      <p class="hint">Sends what the package's archive would publish to the chosen LLM profile: paper excerpts, targets with their reported and reproduced values, the deterministic comparison/verdict and execution evidence, and (recreation) the generated script and run log. For original code, the authors' output files and run log are not sent. Use <b>Show prompt</b> to see exactly what goes out. Stores <code>interpretation.json</code> and refreshes <code>report.html</code> without modifying <code>comparison.json</code> or <code>verdict.json</code>.</p>
      <div class="form-row">
        <label>LLM profile <select name="profile">${this.llmProfiles.map((p) => `<option value="${esc(p.name)}" ${p.name === defProfile ? "selected" : ""}>${esc(p.name)}${p.available ? "" : " (CLI not found)"}</option>`).join("") || `<option value="">(default)</option>`}</select></label>
        <label class="model-row" hidden>Model <select name="model"><option value="">(the CLI's default)</option></select></label>
      </div>
      <label>Additional instructions (optional) <textarea name="instructions" rows="3" placeholder="e.g. Focus on Model 3 centering or Study 2 exclusions"></textarea></label>
      <menu>
        <button type="button" class="show-prompt">Preview prompt</button>
        <button value="cancel" formnovalidate>Cancel</button>
        <button value="ok" class="primary">Generate</button>
      </menu>
    </form>`);
    const form = dlg.querySelector("form")!;
    const profileSel = form.elements.namedItem("profile") as HTMLSelectElement;
    const modelSel = form.elements.namedItem("model") as HTMLSelectElement;
    const modelRow = form.querySelector<HTMLElement>(".model-row")!;
    let models: LlmModels | undefined;
    const fillModels = () => {
      if (!models) return;
      const argv = this.llmProfiles.find((p) => p.name === profileSel.value)?.argv;
      const byProv = new Map<string, LlmModel[]>();
      for (const x of models.available) {
        if (!models.disabled.includes(x.id) && modelCompatible(x, argv)) {
          const arr = byProv.get(x.provider) ?? [];
          arr.push(x);
          byProv.set(x.provider, arr);
        }
      }
      modelSel.innerHTML = `<option value="">(the CLI's default)</option>${[...byProv.entries()]
        .map(([p, arr]) => `<optgroup label="${esc(p)}">${arr.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("")}</optgroup>`)
        .join("")}`;
      modelRow.hidden = false;
      if (st.llmModel && [...modelSel.options].some((x) => x.value === st.llmModel)) modelSel.value = st.llmModel;
    };
    profileSel.addEventListener("change", fillModels);
    host.llmModels().then((m) => { models = m; fillModels(); }).catch(() => {});
    const req = () => ({
      profile: profileSel.value || undefined,
      model: modelSel.value ? cliModel(modelSel.value) : undefined,
      instructions: (form.elements.namedItem("instructions") as HTMLTextAreaElement).value.trim(),
    });
    form.querySelector(".show-prompt")!.addEventListener("click", () => {
      showPrompt("Prompt for interpretive assessment", () => pkg.previewInterpretation(req()));
    });
    form.addEventListener("submit", (e) => {
      if ((e.submitter as HTMLButtonElement | null)?.value !== "ok") return;
      const body = req();
      st.llmProfile = profileSel.value;
      st.llmModel = modelSel.value;
      this.w.app.save();
      void this.w.busy("interpretation", "Generating interpretive assessment", () => pkg.runInterpretation(body));
    });
  }

  private async removeInterpretation() {
    const ok = await confirmDialog(
      "Remove interpretive assessment",
      "<p>Deletes <code>interpretation.json</code> and refreshes <code>report.html</code> without the interpretive section. Deterministic results stay unchanged.</p>",
      "Remove",
      true,
    );
    if (!ok) return;
    await this.w.busy("interpretation", "Removing interpretive assessment", () => pkg.deleteInterpretation());
  }

  /** Every file the upload would hold (#91), flagged ones first and named above the list. */
  private fileList(pv: DepositPreview) {
    const excluded = new Set(this.excludeList());
    const sent = (pv.contents.files ?? []).filter((f) => !f.group || !excluded.has(f.group));
    if (!sent.length) return "";
    const flagged = sent.filter((f) => f.flags.length);
    const unchecked = sent.filter((f) => !f.checked).length;
    const row = (f: (typeof sent)[number]) =>
      `<li${f.flags.length ? ` class="warn-inline"` : ""}><code>${esc(f.path)}</code> <span class="muted small">${sizeText(f.bytes)}</span>${f.flags.length ? ` <span class="small">⚠ ${esc(f.flags.join("; "))}</span>` : ""}</li>`;
    return `${flagged.length ? `<p class="warn-inline small">${flagged.length === 1 ? "One file" : `${flagged.length} files`} may not belong in a public record; check ${flagged.length === 1 ? "it" : "them"} in the list below. To leave one out, delete it (an input in the Inputs step, any other file in the package folder) and create the ZIP again.</p>` : ""}
      <details class="small"${flagged.length ? " open" : ""}><summary>All ${sent.length} files in the upload (${sizeText(sent.reduce((n, f) => n + (f.bytes || 0), 0))})</summary>
        <p class="hint">Names are checked, and the first 2 MB of each file for private keys and common token formats${unchecked ? `; ${unchecked} large file${unchecked === 1 ? "" : "s"} past the reading limit only by name` : ""}.</p>
        <ul class="rp-del-list">${[...flagged, ...sent.filter((f) => !f.flags.length)].map(row).join("")}</ul></details>`;
  }

  /** GitHub pilot: the same preconditions as a deposit (minus the Zenodo account), the same choice of files. */
  private pilotCard(base: [boolean, string, string?][], exNow: string) {
    const acct = this.pilotAccount;
    const archive = this.manifest?.reprocrowd.archive;
    const pv = this.pilotPreview instanceof Error ? undefined : this.pilotPreview;
    const checks: [boolean, string, string?][] = [...base, [!!acct?.hasToken, acct?.hasToken ? `GitHub CLI login (submits to ${acct.repo})` : "A GitHub login: run “gh auth login” (Settings)", "github"]];
    const same = archive && this.pilots.find((p) => p.repo === acct?.repo && p.archive_sha256 === archive.sha256 && [...p.exclude].sort().join() === exNow);
    const busy = this.w.running.has("pilot");
    const ready = checks.every(([ok]) => ok) && !!pv && !this.pilotPending && (!same || same.status === "partial") && !this.pilotsError && !busy;
    const refused = (p?: GithubPilot | false | null) => !!p && p.status === "submitted" && !!p.error?.startsWith("the pilots repository refused");
    const label = busy ? "Submitting…" : same?.status === "partial" ? "Resume the submission" : "Submit this run as a GitHub pilot";
    return `<section class="card submit-card">
      <h3>Pilot on GitHub <span class="badge sandbox" title="public, unreviewed; not a certificate">Unreviewed</span></h3>
      <p class="hint">${this.w.originalCode ? `Each reproduction gets an issue in <code>${esc(acct?.repo ?? "")}</code>. Each submitted run gets a release with the ZIP, verdict, report, evidence, licences and comparison if available. The file exclusions above also apply to the release.` : `A public record to discuss before anything goes to Zenodo: one issue per reproduction in <code>${esc(acct?.repo ?? "")}</code>, and for each run a release with the ZIP, report, comparison, evidence, licences and their SHA-256 hashes. A numeric match is not a scientific certificate. The files left out above are left out here too.`}</p>
      <ul class="checklist">${checks.map(([ok, l, fix]) => `<li class="${ok ? "ok" : "no"}">${ok ? "✓" : "✗"} ${esc(l)}${!ok && fix ? ` <a href="#" data-settings="${fix}">Settings…</a>` : ""}</li>`).join("")}</ul>
      ${this.pilotPending ? `<p class="hint">Checking the files for this choice…</p>` : pv ? `<p class="small">${esc(pv.summary)}. Licences: metadata ${esc(pv.licenses.metadata)}, report and outputs ${esc(pv.licenses.outputs)}, new code ${esc(pv.licenses.code)}; third-party material keeps its own (<code>licenses.json</code>).</p>` : this.pilotPreview instanceof Error && !(this.pilotPreview instanceof ApiError && this.pilotPreview.code === "report_stale") ? `<p class="hint">${esc(this.pilotPreview.message)}</p>` : ""}
      ${this.pilotsError ? `<p class="warn-inline small">Couldn't read this package's pilot records: ${esc(this.pilotsError.message)}</p>` : ""}
      <div class="actions"><button id="rp-pilot" class="primary" ${ready ? "" : "disabled"}>${label}</button></div>
      ${same?.status === "published" ? `<p class="hint">This ZIP is pilot run v${same.version}. A new run (then report and ZIP) becomes the next version on the same issue.</p>` : ""}
      ${refused(same) ? `<p class="warn-inline small">${esc(same!.error!)}. The run stays as it is; fix the cause, then create the ZIP again to submit a new run.</p>` : ""}
      ${same?.status === "submitted" && !refused(same) ? `<p class="hint">This ZIP is submitted. The pilots repository checks it, copies the files into its own release and numbers the run, usually within minutes; the issue shows its reply.</p>` : ""}
      ${same?.status === "partial" && same.error ? `<p class="warn-inline small">The last attempt stopped: ${esc(same.error)}. Submitting again resumes it without duplicates.</p>` : ""}
      ${this.pilots.length ? `<h4>Pilot runs of this package</h4><ul class="deposits">${[...this.pilots].reverse().map((p) => `<li class="deposit ${p.status}">
        <div><span class="badge st-${p.status === "published" ? "published" : "draft"}">${p.status === "published" ? `v${p.version}` : p.status === "submitted" ? (refused(p) ? "Refused" : "Waiting for the copy") : "Incomplete"}</span> ${esc(when(p.published_at ?? p.created_at))} · <code>${esc(p.run_key)}</code>${p.synthetic ? ` <span class="badge sandbox">Synthetic</span>` : ""}</div>
        <div class="actions">${p.issue_url ? `<a href="#" data-open="${esc(p.issue_url)}">Issue</a>` : ""}${p.release_url ?? p.files_url ? ` · <a href="#" data-open="${esc((p.release_url ?? p.files_url)!)}">Files</a>` : ""}${p.comment_url ? ` · <a href="#" data-open="${esc(p.comment_url)}">Run comment</a>` : ""}</div></li>`).join("")}</ul>` : ""}
      ${this.otherPilots()}
    </section>`;
  }

  /** Other people's (or your other) pilot issues for this paper: each reproduction has its own issue, so these are separate. */
  private otherPilots() {
    if (this.paperPilots instanceof Error) return `<p class="warn-soft small">Couldn't search GitHub for other pilots of this paper.</p>`;
    const own = this.manifest?.reprocrowd.reproduction_id;
    const others = (this.paperPilots ?? []).filter((p) => p.reproduction_id !== own);
    if (!others.length) return "";
    return `<h4>Other pilots of this paper</h4><ul class="small">${others.map((p) => `<li><a href="#" data-open="${esc(p.url)}">${pilotLabel(p)}</a>${p.latest_summary ? ` · ${esc(p.latest_summary)}` : ""}</li>`).join("")}</ul>`;
  }

  private async submitPilot() {
    const acct = this.pilotAccount!;
    const ok = await confirmDialog(
      "Submit a GitHub pilot",
      `<p>The issue for this reproduction in <b>${esc(acct.repo)}</b> gets a comment for this run${this.note.trim() ? ", with your note" : ""}, and the run's files are published as a release in your fork of that repository (created if needed; if you own the repository, a draft there instead), from which it copies them. <b>All of it is public.</b></p>
       <p class="hint">Copied releases are kept unchanged; later runs are added as new versions. The record says “pilot, unreviewed”.</p>`,
      "Submit",
    );
    if (!ok) return;
    this.w.running.add("pilot");
    this.w.setStatus("⏳ Submitting to GitHub…");
    this.w.draw();
    try {
      const p = await host.pilotSubmit({ note: this.note.trim(), exclude: this.excludeList() });
      const title = p.status === "published" ? `Pilot run v${p.version}` : "Pilot run submitted";
      this.w.setStatus(`${title} on GitHub`);
      modal("dlg-confirm", `<form method="dialog"><h3>${title}</h3><p>${p.status === "published" ? "The files are in the pilots repository." : "The files and the run's comment are up. The pilots repository checks them and copies the files into its own release, usually within minutes; its reply appears on the issue."}</p>
        <menu><button value="close">Close</button><button value="view" class="primary">Open the issue</button></menu></form>`).addEventListener("close", function (this: HTMLDialogElement) {
        if (this.returnValue === "view" && p.issue_url) host.openUrl(p.issue_url);
      });
    } catch (e) {
      this.w.setStatus("Not submitted", "error");
      showError("Submitting to GitHub", e);
    } finally {
      this.w.running.delete("pilot");
      await this.w.render();
    }
  }

  private depositRow(d: ZenodoDeposit) {
    const busy = this.w.running.has(`dep-${d.id}`) ? "disabled" : "";
    return `<li class="deposit ${d.status}">
      <div><span class="badge st-${d.status}">${DEPOSIT_STATUS[d.status]}</span>${d.sandbox ? ` <span class="badge sandbox">Sandbox</span>` : ""} ${esc(when(d.published_at ?? d.created_at))}
        ${d.doi ? ` · DOI <code>${esc(d.doi)}</code>${d.status === "draft" ? ` <span class="muted small">(reserved)</span>` : ""}` : ""}</div>
      <div class="small muted">${esc(d.file)}${d.exclude.length ? ` · without ${esc(d.exclude.join(", "))}` : ""}${d.note ? ` · “${esc(d.note)}”` : ""}</div>
      <div class="actions">${d.status !== "discarded" && d.status !== "gone" ? `<a href="#" data-open-deposit="${esc(d.id)}">${d.status === "draft" ? "Review the draft on Zenodo" : "Open the record"}</a>` : ""}
        ${d.status === "draft" ? `<button data-dep="${esc(d.id)}" data-action="publish" class="primary" ${busy}>Publish…</button><button data-dep="${esc(d.id)}" data-action="discard" ${busy}>Discard draft</button>` : ""}
        ${d.status === "draft" || d.status === "published" ? `<button data-dep="${esc(d.id)}" data-action="refresh" ${busy}>Check status</button>` : ""}</div>
    </li>`;
  }

  private get inputsRestricted() {
    const allowed = this.sourceLicense?.redistribution_allowed;
    return allowed === "no" || allowed === "restricted";
  }

  private licenseHint() {
    const allowed = this.sourceLicense?.redistribution_allowed ?? "unknown";
    const declared = this.sourceLicense?.declared_license;
    const detail = this.inputsRestricted ? "Zenodo and GitHub pilots exclude the authors' data and code." :
      allowed === "unknown" ? "Check the source terms before including the authors' data or code in a public record." : "";
    return `<p class="hint">Source redistribution <span class="badge ${allowed === "yes" ? "ok-badge" : "warn-badge"}">${allowed}</span>
      ${declared ? `<code>${esc(declared)}</code>` : ""} ${detail}</p>`;
  }

  private excludeList() {
    if (!this.exclude) return undefined;
    return [...new Set([...this.exclude, ...(this.inputsRestricted ? ["inputs"] : [])])];
  }

  private async showMetadata() {
    try {
      const pv = await host.depositPreview({ note: this.note.trim(), exclude: this.excludeList() });
      modal("dlg-wide", `<h3>What the deposit sends to Zenodo</h3>
        <p class="hint">Nothing has been sent. Bibliographic details come from the paper's OpenAlex record; you are the creator.</p>
        <textarea class="mono big" readonly>${esc(JSON.stringify(pv.metadata, null, 2))}</textarea>
        <form method="dialog"><menu><button class="primary">Close</button></menu></form>`);
    } catch (e) {
      showError("Showing the metadata", e);
    }
  }

  private async deposit() {
    const a = this.account!;
    const ex = this.excludeList() ?? [];
    const ok = await confirmDialog(
      "Upload to Zenodo",
      `<p>The package ZIP${ex.length ? ` (without ${esc(ex.map((g) => GROUP_LABEL[g]?.toLowerCase() ?? g).join("; "))})` : ""} is uploaded to <b>${a.sandbox ? "the Zenodo sandbox" : "zenodo.org"}</b> as a <b>draft</b> by <b>${esc(a.creator.name)}</b>, with a reserved DOI.</p>
       <p class="hint">Nothing is public yet: review the draft on Zenodo, then publish it there or here.</p>`,
      "Upload draft",
    );
    if (!ok) return;
    this.w.running.add("deposit");
    this.w.setStatus(`⏳ Uploading to ${a.sandbox ? "the Zenodo sandbox" : "Zenodo"}…`);
    this.w.draw();
    try {
      const d = await host.deposit({ note: this.note.trim(), exclude: this.excludeList(), publish: false });
      this.w.setStatus("Uploaded as a draft on Zenodo");
      modal("dlg-confirm", `<form method="dialog"><h3>Draft on Zenodo</h3>
        <p>The draft is on ${d.sandbox ? "the Zenodo sandbox" : "Zenodo"}${d.doi ? `, with the reserved DOI <code>${esc(d.doi)}</code>` : ""}. Review it there; publish it there or with <b>Publish…</b> in this step.</p>
        <menu><button value="close">Close</button><button value="view" class="primary">Review on Zenodo</button></menu></form>`).addEventListener("close", function (this: HTMLDialogElement) {
        if (this.returnValue === "view") host.openUrl(d.url);
      });
    } catch (e) {
      this.w.setStatus("Not uploaded", "error");
      if (e instanceof ApiError && e.code === "duplicate_submission") {
        const d = e.problem?.existing as ZenodoDeposit | undefined;
        modal("dlg-confirm", `<form method="dialog"><h3>Already on Zenodo</h3><p>${esc(e.message)}</p>
          <p class="hint">Any change to the package (for example a new run or report, then a new ZIP), or a different choice of files, makes it a new deposit.</p>
          <menu><button value="close">Close</button>${d?.url ? `<button value="view" class="primary">Open on Zenodo</button>` : ""}</menu></form>`).addEventListener("close", function (this: HTMLDialogElement) {
          if (this.returnValue === "view" && d?.url) host.openUrl(d.url);
        });
      } else showError("Uploading to Zenodo", e);
    } finally {
      this.w.running.delete("deposit");
      await this.w.render();
    }
  }

  private async action(id: string, action: "refresh" | "publish" | "discard") {
    const d = this.deposits.find((x) => x.id === id);
    if (!d) return;
    if (action === "publish") {
      const ok = await confirmDialog(
        "Publish on Zenodo",
        `<p>Publishing makes the record public${d.sandbox ? " on the sandbox" : ""} and registers its DOI${d.doi ? ` <code>${esc(d.doi)}</code>` : ""}.</p>
         <p><b>${d.sandbox ? "Sandbox records are for testing only." : "A published record can't be deleted; later changes become new versions."}</b></p>`,
        "Publish",
        !d.sandbox,
      );
      if (!ok) return;
    }
    if (action === "discard" && !(await confirmDialog("Discard the draft", "<p>The draft and its file are deleted on Zenodo, and the reserved DOI is released.</p>", "Discard", true))) return;
    const label = { refresh: "Checking the deposit on Zenodo", publish: "Publishing on Zenodo", discard: "Discarding the draft" }[action];
    await this.w.busy(`dep-${id}`, label, () => host.depositAction(id, action));
  }
}
