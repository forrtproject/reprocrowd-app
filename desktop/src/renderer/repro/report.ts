// Step 7: the report, the package archive, and the deposit on Zenodo. A deposit is uploaded as a draft (with a
// reserved DOI) that you can look at on Zenodo; publishing registers the DOI for good and is a separate step here or
// on Zenodo. The archive applies the paper access policy. Inputs can be omitted from the upload.
// A GitHub pilot is the lighter, unreviewed alternative: an issue per reproduction, the files of each run in a release.
import { ApiError, cliModel, DepositPreview, profileModelOption, host, LlmModel, LlmModels, modelCompatible, PilotAccount, PilotPreview, PilotRecord, pkg, ZenodoAccount, ZenodoRecord } from "../api";
import { settingsDialog } from "../settings";
import type { AssessmentCitations, ArchiveInfo, DescriptiveBudgets, DescriptiveRequest, DescriptiveView, GithubPilot, InterpretationPrompt, InterpretationRequest, InterpretationView, Job, LlmProfile, OverallAssessment, PackageSummary, PackageVerdict, PromptPreview, ReportResult, SourceLicenseInfo, ValidationReport, ZenodoDeposit } from "../types";
import { choose, confirmDialog, dataUrl, esc, modal, modelLabel, orcidProblem, pilotLabel, showError, showPrompt, sizeText, vettingHtml, when } from "../util";
import { claimCountsHtml, provenanceLabel, verdictBadge } from "./original-code";
import { PaperSharingPanel } from "./paper-sharing";
import { packageImage, STATUS_LABEL, tableCellsText } from "./run";
import { scriptFreeReport } from "./report-preview";
import type { Step, Wizard } from "./wizard";

const dimensionLabel = (dim: string) => esc(dim === "parameter_model" ? "Parameter / model" : dim[0].toUpperCase() + dim.slice(1));

function citations(item: AssessmentCitations) {
  return (item.paper_evidence ?? []).map((p) => `<blockquote>${p.quote ? `“${esc(p.quote)}”` : "Quote omitted"}
    <small>${esc([p.extraction, p.passage].filter(Boolean).join(" · "))}${!p.quote || p.verbatim ? "" : " · Paraphrased"}</small></blockquote>`).join("") +
    item.code_evidence.map((c) => `<p class="small"><code>${esc(c.path)}</code> ${c.cell ? "cell " + c.cell : ""} lines ${c.line_start}–${c.line_end}${c.verbatim ? "" : " · Check citation"}</p>`).join("");
}

/**
 * The report links its figures relative to the package folder, but the preview is a sandboxed srcdoc frame, where
 * they would resolve against the UI's own address. So the images go into the previewed HTML; report.html stays as is.
 * The saved prompt of the interpretive assessment (llm-calls/, which the files API doesn't serve) isn't linked: `promptHint`
 * says where it is.
 */
export async function reportPreview(html: string, promptHint: string): Promise<string> {
  const doc = new DOMParser().parseFromString(html, "text/html");
  doc.querySelectorAll<HTMLAnchorElement>('a[href^="llm-calls/"]').forEach((a) => {
    const note = doc.createElement("b");
    note.textContent = `View prompt used: ${promptHint}`;
    a.replaceWith(note);
  });
  const local = [...doc.images].filter((img) => !/^[a-z][a-z0-9+.-]*:/i.test(img.getAttribute("src") ?? ""));
  await Promise.all(
    local.map(async (img) => {
      const path = img.getAttribute("src")!.split("/").map(encodeURIComponent).join("/");
      // An image that can't be read shows as its alt text, as it would in report.html itself.
      img.src = await packageImage(`/files/${path}`).then((f) => dataUrl(f.data, f.type)).catch(() => "");
    }),
  );
  scriptFreeReport(doc);
  return `<!doctype html>${doc.documentElement.outerHTML}`;
}

/** The first refusal with this code among the deposit and pilot previews. */
export function refusal(code: string, ...previews: unknown[]): ApiError | undefined {
  return previews.find((p): p is ApiError => p instanceof ApiError && p.code === code);
}

/** Refusals the Working report and Package archive cards explain, so the deposit and pilot cards don't repeat their raw text. */
const EXPLAINED_ABOVE = new Set(["report_stale", "run_stale"]);
export const explainedAbove = (e: unknown) => e instanceof ApiError && EXPLAINED_ABOVE.has(e.code ?? "");

const DEPOSIT_STATUS: Record<ZenodoDeposit["status"], string> = { draft: "Draft", published: "Published", discarded: "Discarded", gone: "Deleted on Zenodo" };
const GROUP_LABEL: Record<string, string> = { inputs: "All registered inputs, including unused files and author code" };
const OVERALL_LABEL: Record<OverallAssessment, string> = {
  conclusions_supported: "Conclusions supported",
  conclusions_supported_with_caveats: "Conclusions supported with caveats",
  conclusions_partially_supported: "Conclusions partially supported",
  conclusions_not_supported: "Conclusions not supported",
  methods_only: "Methods only",
  unassessable_blocked: "Unassessable / blocked",
};

/** Descriptive can be read without report.html, including the interpretation and its citations. */
function interpretationFindings(it: InterpretationView["interpretation"]) {
  const findings = [
    ...it.claim_assessments.map((x) => [x.title, x.explanation, x.evidence] as const),
    ...it.false_assurance_flags.map((x) => [x.title, x.explanation, x.evidence] as const),
    ...it.paper_error_candidates.map((x) => [x.title, x.evidence_of_error, x.evidence] as const),
    ...it.scope_and_limitations.map((x) => [x.topic, x.summary, x.evidence] as const),
  ];
  return findings.map(([title, text, evidence]) => `<details><summary>${esc(title)}</summary><p>${esc(text)}</p>
    ${evidence.map((e) => `<blockquote>${esc(e.quote)}<small>${esc(e.source.replaceAll("_", " "))} · ${esc(e.locator)}${e.verbatim ? "" : " · Paraphrased"}</small></blockquote>`).join("")}</details>`).join("");
}

export class ReportStep implements Step {
  title = "Report & deposit";
  private report?: string;
  private reportResult?: ReportResult;
  private interpretation?: InterpretationView;
  /** interpretation.json exists but can't be read: it can still be removed or regenerated. */
  private interpretationError?: string;
  private descriptive?: DescriptiveView;
  /** descriptive.json exists but can't be read: it can still be removed or regenerated. */
  private descriptiveError?: string;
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
  /** A paper from a local file: the declaration publishing needs, and the file's check against its DOI. */
  private sharing: PaperSharingPanel;

  constructor(private w: Wizard, private assessmentOnly = false) {
    this.sharing = new PaperSharingPanel(w);
  }

  private bindAssessments(body: HTMLElement) {
    body.querySelector("#rp-interp-run")?.addEventListener("click", (event) => {
      if ((event.currentTarget as HTMLElement).ariaDisabled === "true") {
        body.querySelector<HTMLElement>("#rp-interp-gate")!.hidden = false;
        return;
      }
      this.interpretationDialog();
    });
    body.querySelector("#rp-interp-show")?.addEventListener("click", () => host.reveal("interpretation.json"));
    body.querySelector("#rp-interp-prompt")?.addEventListener("click", () => void this.showInterpretationPrompt());
    body.querySelector("#rp-interp-rm")?.addEventListener("click", () => this.removeInterpretation());
    body.querySelector("#rp-desc-run")?.addEventListener("click", () => void this.descriptiveDialog());
    body.querySelector("#rp-desc-show")?.addEventListener("click", () => host.reveal("descriptive.json"));
    body.querySelector("#rp-desc-rm")?.addEventListener("click", () => this.removeDescriptive());
  }

  async load() {
    if (this.assessmentOnly) {
      const [view, profiles, spec, interp] = await Promise.all([
        pkg.descriptive().catch((e) => { if (e instanceof ApiError && e.code === "descriptive_invalid") return e; throw e; }),
        host.service<LlmProfile[]>("/v1/llm-profiles").catch(() => []),
        pkg.originalCode().catch(() => undefined),
        pkg.interpretation().catch((e) => (e instanceof ApiError && e.code === "interpretation_invalid" ? e : undefined)),
      ]);
      [this.descriptive, this.descriptiveError] = view instanceof ApiError ? [undefined, view.message] : [view, undefined];
      [this.interpretation, this.interpretationError] = interp instanceof ApiError ? [undefined, interp.message] : [interp, undefined];
      this.llmProfiles = profiles;
      this.sourceLicense = spec?.source_bundle.license_info;
      return;
    }
    const [manifest, deposits, pilots, jobs, validation, report, spec, interp, desc] = await Promise.all([
      pkg.get<any>("/manifest"),
      pkg.get<ZenodoDeposit[]>("/deposits"),
      pkg.get<GithubPilot[]>("/pilots").catch((e) => e as Error),
      pkg.get<Job[]>("/jobs"),
      pkg.get<ValidationReport>("/validation").catch(() => undefined),
      pkg.text("/report").catch(() => undefined),
      this.w.originalCode ? pkg.originalCode() : undefined,
      pkg.interpretation().catch((e) => (e instanceof ApiError && e.code === "interpretation_invalid" ? e : undefined)),
      this.w.originalCode ? pkg.descriptive().catch((e) => (e instanceof ApiError && e.code === "descriptive_invalid" ? e : undefined)) : undefined,
    ]);
    this.manifest = manifest;
    this.deposits = deposits;
    [this.pilots, this.pilotsError] = pilots instanceof Error ? [[], pilots] : [pilots, undefined];
    this.lastRun = jobs.filter((j) => j.type === "run").pop();
    this.validation = validation;
    this.report = report && (await reportPreview(report, "use the button in the Interpretive assessment card"));
    [this.interpretation, this.interpretationError] = interp instanceof ApiError ? [undefined, interp.problem?.detail ?? interp.message] : [interp, undefined];
    [this.descriptive, this.descriptiveError] = desc instanceof ApiError ? [undefined, desc.problem?.detail ?? desc.message] : [desc, undefined];
    if (!this.llmProfiles.length) this.llmProfiles = await host.service<LlmProfile[]>("/v1/llm-profiles").catch(() => []);
    if (this.w.originalCode) {
      this.sourceLicense = spec?.source_bundle.license_info;
      this.hasRecordedComparison = !!manifest.resources?.some((r: { path: string }) => r.path === "comparison.json");
      const recorded = (path: string) => !!report && !!manifest.resources?.some((r: { path: string }) => r.path === path);
      this.recordedVerdict = recorded("verdict.json") ? await pkg.get<PackageVerdict>("/files/verdict.json").catch(() => undefined) : undefined;
    }
    await this.sharing.load();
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
    if (this.assessmentOnly) {
      body.innerHTML = `<div class="assessment">${this.interpretationCard()}${this.descriptiveCard()}</div>`;
      this.bindAssessments(body);
      return;
    }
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
    const judge = verdict?.judged_by ?? this.reportResult?.judged_by;
    const provenance = Object.entries(verdict?.provenance_counts ?? {}).filter(([, count]) => count > 0);
    const comparison = original && verdict ? this.hasRecordedComparison : this.reportResult?.comparison != null;
    const local = this.sharing.required;
    const runCheck = this.lastRun ? `Last run: ${this.lastRun.status}${this.lastRun.status === "succeeded" ? "" : " (step 6)"}` :
      original ? "The authors' scripts ran successfully (step 6)" : "The master script ran successfully (step 6)";
    // Analysis code or inputs changed after the last run: no regenerated report can say what ran, so only a new run helps.
    const runStale = refusal("run_stale", this.preview, this.pilotPreview);
    const checks: [boolean, string, string?][] = [
      local
        ? this.sharing.check("zenodo")
        : [!!doi, doi ? `DOI ${doi}` : "The paper has a DOI (the record links to it, and OpenAlex provides its metadata)"],
      [this.lastRun?.status === "succeeded" && !runStale, runStale ? "The last run used the current analysis code and inputs (run it again in step 6)" : runCheck],
      [!!this.report, "Report created"],
      [!!archive, archive ? `ZIP created ${when(archive.created_at)}` : "ZIP created"],
      [!!a?.creator.name, a?.creator.name ? `Responsible submitter ${a.creator.name}${a.creator.orcid ? ` (ORCID iD ${a.creator.orcid}, entered by you)` : " (no ORCID iD: enough for a draft; publishing needs one)"}` : "Your name for the record (Settings)", "you"],
      [!!a?.hasToken, a?.hasToken ? `Zenodo token for ${a.sandbox ? "the sandbox" : "zenodo.org"}` : `A Zenodo token for ${a?.sandbox ? "the sandbox" : "zenodo.org"} (Settings)`, "zenodo"],
    ];
    const pv = this.preview instanceof Error ? undefined : this.preview;
    const stale = this.preview instanceof ApiError && this.preview.code === "archive_stale";
    // The package or its results changed after the report was made: the deposit and the pilot refuse it until both the
    // report and then the ZIP are made again.
    const reportStale = refusal("report_stale", this.preview, this.pilotPreview);
    // ...or one of the opt-in assessments is: regenerating the report doesn't help when the assessment itself is stale
    const interpStale = !!reportStale && (!!this.interpretation?.stale || !!this.interpretationError);
    const descStale = !!reportStale && (!!this.descriptive?.stale || !!this.descriptiveError);
    // The same archive with the same files left out is already on Zenodo (the backend would refuse it).
    const exclusions = new Set(this.excludeList());
    const exNow = [...exclusions].sort().join();
    const depositsHere = this.deposits.filter((d) => d.sandbox === a?.sandbox);
    const already = archive && depositsHere.find((d) => (d.status === "draft" || d.status === "published") && d.archive_sha256 === archive.sha256 && [...d.exclude].sort().join() === exNow);
    // Leaving out the inputs uploads the copy made without them; a ZIP from before that copy existed must be made again.
    const leavesOutInputs = !!pv && exclusions.has("inputs") && !!pv.contents.groups.inputs?.resources.length;
    const noCopy = leavesOutInputs && !pv!.contents.files_without_inputs;
    const unusable = leavesOutInputs ? pv!.contents.unusable_without_inputs : null;
    const ready = checks.every(([ok]) => ok) && !!pv && !already && !noCopy && !unusable && !this.w.running.has("deposit");
    const c = st.compare;
    const others = Array.isArray(this.records) ? this.records.filter((r) => !depositsHere.some((d) => d.deposition_id === Number(r.id))) : [];
    const groups = pv ? Object.entries(pv.contents.groups).filter(([, g]) => g.resources.length) : [];
    const lic = pv?.contents.paper_license;
    body.innerHTML = `
    <div class="cols cols-report">
      <div class="col-flex">
        <section class="card">
          <h3>Working report</h3>
          <p class="hint">${original ? "Builds report.html with the Computational verdict, provenance, blockers and exploratory comparison." : `Builds report.html with the comparison (rounding ${c.rounding === "reported" ? "as reported" : `${c.rounding} decimals`}, partial up to ±${c.partial_units} in the last digit${c.partial_units > 1 ? ", ±1 if only one significant digit is printed" : ""}), target provenance, plan, and file hashes.`}</p>
          <div class="actions"><button id="rp-report" class="primary" ${this.w.running.has("report") ? "disabled" : ""}>${this.report ? "Regenerate report" : "Create report"}</button>${this.report ? `<button id="rp-report-show">Show file</button>` : ""}</div>
          ${runStale ? `<p class="warn-inline">The analysis code or inputs changed since the last run (${esc(runStale.message.split(";")[0])}). Run the analysis again (step 6), then regenerate the report and recreate the ZIP, before depositing or submitting a pilot.</p>` : interpStale ? `<p class="warn-inline">The interpretive assessment is out of date (${esc(reportStale!.message.split(";")[0])}). Regenerate or remove it, then recreate the ZIP, before depositing or submitting a pilot.</p>` : descStale ? `<p class="warn-inline">The descriptive reproducibility check is out of date (${esc(reportStale!.message.split(";")[0])}). Regenerate or remove it, then recreate the ZIP, before depositing or submitting a pilot.</p>` : reportStale ? `<p class="warn-inline">The package or its results changed since this report was generated (${esc(reportStale.message.split(";")[0])}). Regenerate the report, then recreate the ZIP, before depositing or submitting a pilot.</p>` : ""}
          ${original && packageStatus ? `<div class="original-note">${verdictBadge(packageStatus)}
            ${judge ? `<strong>${esc(judge)}</strong>` : ""}
            ${verdict?.confined === false ? " · No OS sandbox" : ""}
            ${verdict?.reason ? `<p>${esc(verdict.reason)}</p>` : ""}
            ${counts ? claimCountsHtml(counts) : ""}
            ${provenance.length ? `<p class="small">Target provenance · ${provenance.map(([kind, count]) => `${esc(provenanceLabel(kind))} (${count})`).join(" · ")}</p>` : ""}
            ${comparison ? "" : `<p class="hint">This report has no reproduced results to compare.${packageStatus === "blocked" && this.lastRun?.status !== "succeeded" ? " You can still create a local ZIP." : ""}</p>`}
          </div>` : ""}
          ${!original && comparison && this.reportResult?.comparison != null ? `<p class="ok">✓ ${this.reportResult.matched} of ${esc(this.reportResult.reproduced.split("/")[1] ?? "?")} match${this.reportResult.rounding_match ? `, ${this.reportResult.rounding_match} of them off by 1 in the last decimal` : ""}; ${this.reportResult.partial} more partial · ${Object.entries(this.reportResult.summary).map(([k, v]) => `${STATUS_LABEL[k as keyof typeof STATUS_LABEL] ?? k}: ${v}`).join(", ")}${this.reportResult.table_cells?.total ? ` · ${esc(tableCellsText(this.reportResult.table_cells))}` : ""}</p>${this.reportResult.attempts ? `<p>${esc(this.reportResult.attempts.headline)}</p>` : ""}` : ""}
        </section>
        ${this.interpretationCard()}
        ${original ? this.descriptiveCard() : ""}
        <section class="card">
          <h3>Package archive</h3>
          <p class="hint">The shareable ZIP includes hashes for cited passages. When OpenAlex confirms an eligible licence for an available PDF, the ZIP adds the annotated PDF and machine-readable quotes verified against it.</p>
          ${errs.length ? `<details class="warn" open><summary>The package doesn't validate (${errs.length} problem${errs.length > 1 ? "s" : ""}); the ZIP needs a valid package</summary><ul>${errs.slice(0, 40).map((e) => `<li><code>${esc(e.stage)}</code> ${esc(e.resource ?? "")} ${esc(e.message)}</li>`).join("")}</ul></details>` : this.validation ? `<p class="ok">✓ The package validates (manifest, file hashes, schemas, references).</p>` : ""}
          ${warns.length ? `<details class="warn-soft"><summary>${warns.length} advisory warning${warns.length === 1 ? "" : "s"} (do not block archiving)</summary><ul>${warns.slice(0, 40).map((w) => `<li><code>${esc(w.stage)}</code> ${esc(w.resource ?? "")} ${esc(w.message)}</li>`).join("")}</ul></details>` : ""}
          <div class="actions"><button id="rp-zip" ${this.report && !this.w.running.has("zip") ? "" : "disabled"}>${archive ? "Recreate ZIP" : "Create ZIP"}</button>${archive?.paper_access && !stale && !reportStale && !runStale ? `<button id="rp-zip-show">Show file</button>` : ""}</div>
          ${archive?.paper_access === "open" ? `<p class="small"><strong>Open-access package</strong> · Annotated PDF · ${archive.annotated_passages ?? 0} located passages</p>`
            : archive?.paper_access === "closed" ? `<p class="small"><strong>Closed-access package</strong> · ${archive.pdf_status === "pdf_unavailable" ? "Licensed PDF unavailable" : "Passage hashes only"}</p>`
            : archive ? `<p class="warn-inline small">Recreate this ZIP to apply the paper access policy before sharing.</p>` : ""}
          ${archive ? `<p class="small"><code>${esc(archive.path)}</code> · ${sizeText(archive.bytes)} · ${archive.files} files · SHA-256 <code title="${esc(archive.sha256)}">${esc(archive.sha256.slice(0, 12))}…</code></p>` : `<p class="hint">A Frictionless zipped data package: <code>datapackage.json</code> and every file it lists.</p>`}
          ${original ? this.licenseHint() : ""}
          ${runStale ? `<p class="warn-inline small">The analysis code or inputs changed since the last run: run it again, regenerate the report, then recreate the ZIP.</p>` : interpStale ? `<p class="warn-inline small">The interpretive assessment is out of date: regenerate or remove it, then recreate the ZIP.</p>` : descStale ? `<p class="warn-inline small">The descriptive reproducibility check is out of date: regenerate or remove it, then recreate the ZIP.</p>` : reportStale ? `<p class="warn-inline small">The report is out of date: regenerate it first, then recreate the ZIP.</p>` : stale ? `<p class="warn-inline small">The package changed since the ZIP was made; recreate it before depositing.</p>` : ""}
        </section>
        ${this.sharing.html()}
        <section class="card submit-card">
          <h3>Deposit on Zenodo ${a?.sandbox ? `<span class="badge sandbox" title="sandbox.zenodo.org: for testing, DOIs aren't real">Sandbox</span>` : `<span class="badge live">zenodo.org</span>`}</h3>
          <ul class="checklist">${checks.map(([ok, label, fix]) => `<li class="${ok ? "ok" : "no"}">${ok ? "✓" : "✗"} ${esc(label)}${!ok && fix ? ` <a href="#" data-settings="${fix}">Settings…</a>` : ""}</li>`).join("")}</ul>
          ${pv ? `
          <h4>What is uploaded</h4>
          <p class="hint">A Zenodo record is public and permanent. ${original ? "The ZIP includes the targets, verdict and report, with outputs and comparison when available." : "The ZIP always holds the targets, plan, script, outputs, comparison and report."}</p>
          <div class="groups">${groups.map(([g, info]) => `<label class="inline"><input type="checkbox" data-group="${esc(g)}" ${exclusions.has(g) ? "" : "checked"} ${g === "inputs" && this.inputsRestricted ? "disabled" : ""} /> ${esc(GROUP_LABEL[g] ?? info.description)} <span class="muted small">(${info.resources.length} file${info.resources.length === 1 ? "" : "s"}, ${sizeText(info.bytes)})</span></label>`).join("") || `<span class="muted small">Nothing optional in this package.</span>`}</div>
          ${lic ? `<p class="small">Annotated PDF source licence · <b>${esc(lic)}</b></p>` : ""}
          ${pv.contents.groups.inputs?.resources.length ? `<p class="hint">${this.inputsRestricted ? "" : "Only include inputs you can redistribute. "}${unusable ? `<span class="warn-inline">${esc(unusable)}</span>` : noCopy ? `<span class="warn-inline">This ZIP predates the copy made without the inputs: recreate the ZIP before uploading without them.</span>` : exclusions.has("inputs") && pv.contents.retained_without_inputs ? esc(pv.contents.retained_without_inputs) : "Leaving out the inputs uploads a copy of the ZIP made without them, with its own file list, report and licences."}</p>` : ""}
          ${this.fileList(pv)}
          <label>Note for the record (optional) <textarea id="rp-note" rows="2" placeholder="e.g. what didn't reproduce and why">${esc(this.note)}</textarea></label>
          <div class="actions"><button id="rp-deposit" class="primary big" ${ready ? "" : "disabled"}>${this.w.running.has("deposit") ? "Uploading…" : `Upload to ${server} as a draft`}</button><button id="rp-metadata">Show metadata</button></div>
          ${already ? `<p class="hint">This ZIP is already on ${server} (${already.status === "draft" ? "as a draft" : "published"}). A changed package (new run or report, then a new ZIP) or another choice of files makes a new deposit.</p>` : ""}
          ` : this.preview instanceof Error && !stale && !explainedAbove(this.preview) && !(local && !this.sharing.status?.current) ? `<p class="hint">${esc(this.preview.message)}</p>` : ""}
          ${this.deposits.length ? `<h4>Deposits of this package</h4><ul class="deposits">${this.deposits.map((d) => this.depositRow(d)).join("")}</ul>` : ""}
          ${others.length ? `<h4>Other ReproCrowd records for this paper</h4><ul class="small">${others.map((r) => `<li><a href="#" data-open="${esc(r.url)}">${esc(r.creators.join("; ") || "unknown")}, ${esc(r.published ?? "")}</a>${r.doi ? ` · <code>${esc(r.doi)}</code>` : ""}</li>`).join("")}</ul>` : this.records instanceof Error ? `<p class="warn-soft small">Couldn't search ${server} for other records of this paper.</p>` : ""}
        </section>
        ${this.pilotCard([local ? this.sharing.check("github") : checks[0], ...checks.slice(1, 4)], exNow)}
      </div>
      <iframe id="rp-preview" class="preview" sandbox="allow-popups" title="Report preview"></iframe>
    </div>`;
    body.querySelector<HTMLIFrameElement>("#rp-preview")!.srcdoc = this.report ?? `<p style="font:15px 'Source Sans 3',system-ui;color:#6b7280;padding:2em">No report yet.</p>`;
    body.querySelector("#rp-report")!.addEventListener("click", async () => {
      this.recordedVerdict = undefined;
      const r = await this.w.busy("report", "Creating the report", () => pkg.put<ReportResult>("/report", { rounding: c.rounding, partial_units: c.partial_units }));
      if (r) {
        this.reportResult = r.data;
        if (this.w.originalCode) {  // the recorded verdict and comparison
          this.hasRecordedComparison = r.data.comparison != null;
          this.recordedVerdict = await pkg.get<PackageVerdict>("/files/verdict.json").catch(() => undefined);
        }
        this.w.draw();
      }
    });
    body.querySelector("#rp-report-show")?.addEventListener("click", () => host.reveal("report.html"));
    this.bindAssessments(body);
    body.querySelector("#rp-zip")!.addEventListener("click", () => this.w.busy("zip", "Creating the ZIP", () => pkg.put("/archive", {})));
    body.querySelector("#rp-zip-show")?.addEventListener("click", () => this.w.busy("zip", "Checking the ZIP", async () => {
      const checked = await pkg.get<ArchiveInfo>("/archive/status");
      await host.reveal(checked.path);
    }));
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
    this.sharing.bind(body);
    body.querySelectorAll<HTMLElement>("[data-open]").forEach((el) =>
      el.addEventListener("click", (e) => {
        e.preventDefault();
        host.openUrl(el.dataset.open!).catch((err) => showError("Opening the link", err));
      }),
    );
    body.querySelectorAll<HTMLElement>("[data-open-deposit]").forEach((el) =>
      el.addEventListener("click", (e) => {
        e.preventDefault();
        host.openDeposit(el.dataset.openDeposit!).catch((err) => showError("Opening the deposit", err));
      }),
    );
    body.querySelectorAll<HTMLButtonElement>("[data-dep]").forEach((b) => b.addEventListener("click", () => this.action(b.dataset.dep!, b.dataset.action as "refresh" | "publish" | "discard")));
  }

  /** Opt-in LLM-assisted interpretive reporting pass: clearly separated from deterministic counts/verdicts. */
  private interpretationCard() {
    const view = this.interpretation;
    const it = view?.interpretation;
    const busy = this.w.running.has("interpretation"); // generating (removing is local, and only disables)
    const removing = this.w.running.has("interpretation-rm");
    const available = this.report || (this.descriptive && !this.descriptive.stale);
    const disabled = busy || removing ? "disabled" : available ? "" : 'aria-disabled="true"';
    const counts = it
      ? [
          `${it.claim_assessments.length} claim assessment${it.claim_assessments.length === 1 ? "" : "s"}`,
          it.false_assurance_flags.length ? `${it.false_assurance_flags.length} false-assurance caveat${it.false_assurance_flags.length === 1 ? "" : "s"}` : "",
          it.scope_and_limitations.length ? `${it.scope_and_limitations.length} scope note${it.scope_and_limitations.length === 1 ? "" : "s"}` : "",
          it.paper_error_candidates.length ? `${it.paper_error_candidates.length} paper-error candidate${it.paper_error_candidates.length === 1 ? "" : "s"}` : "",
        ].filter(Boolean).join(" · ")
      : "";
    return `<section class="card">
      <h3>Interpretive assessment <span class="badge sandbox" title="Opt-in LLM-assisted assessment; never alters comparison.json or verdict.json">Opt-in · LLM-assisted</span></h3>
      <p class="hint">Choose how to explain the current Computational, Descriptive and Recreation findings to readers, authors or reviewers. This leaves the checks unchanged.</p>
      ${this.interpretationError ? `<p class="warn-inline small">${esc(this.interpretationError)}</p>` : ""}
      ${view?.stale ? `<p class="warn-inline small">${esc(view.stale_reason ?? "The stored interpretation is out of date.")} Regenerate or remove it.</p>` : ""}
      ${it && !view?.stale ? `<div class="original-note">
        <span class="badge ${it.overall_assessment === "conclusions_supported" ? "ok-badge" : it.overall_assessment === "methods_only" ? "" : "warn-badge"}">${esc(OVERALL_LABEL[it.overall_assessment] ?? it.overall_assessment)}</span>
        <p>${esc(it.executive_summary)}</p>
        ${this.assessmentOnly || !this.report ? interpretationFindings(it) : ""}
        <p class="small muted">${esc(counts)} · Profile <code>${esc(it.provenance.profile)}</code> · ${esc(modelLabel(it.provenance.model, it.provenance.model_used))} · ${vettingHtml(it.provenance.vetting)} · ${esc(when(it.provenance.generated_at))}</p>
      </div>` : ""}
      <div class="actions">
        <button id="rp-interp-run" class="llm-action${view?.stale ? " primary" : ""}" ${busy ? `aria-busy="true"` : ""} ${disabled}>${busy ? "Generating…" : it ? "Regenerate interpretation…" : "Generate interpretive assessment…"}</button>
        ${it ? `<button id="rp-interp-prompt" title="The prompt saved with this assessment, including any custom instructions">View prompt used</button>` : ""}
        ${it || this.interpretationError ? `<button id="rp-interp-show">Show JSON</button><button id="rp-interp-rm" ${busy || removing ? "disabled" : ""}>Remove</button>` : ""}
      </div>
      ${!available ? `<p id="rp-interp-gate" role="status" class="hint" hidden>Complete the Descriptive check or create a report first.</p>` : ""}
    </section>`;
  }

  /** Opt-in Track A descriptive reproducibility check: compares reported methods against author scripts in inputs/. */
  private descriptiveCard() {
    const view = this.descriptive;
    const d = view?.descriptive;
    const busy = this.w.running.has("descriptive"); // checking (removing is local, and only disables)
    const removing = this.w.running.has("descriptive-rm");
    const shared = d?.shared_differences ?? [];
    // Each discrepancy counts once. Before policy 6, analyses were counted apart from the shared differences affecting them.
    const current = d?.policy === "reprocrowd-descriptive/6";
    const own = d && current ? d.reported_analyses.flatMap((row) => row.dimensions.filter((dim) => dim.status === "differs")).length : 0;
    const found = shared.length + own;
    const counts = d
      ? (current ? [
          found ? `${found} discrepanc${found === 1 ? "y" : "ies"} affecting ${d.counts.differs ?? 0} of ${d.reported_analyses.length} ${d.reported_analyses.length === 1 ? "analysis" : "analyses"}${shared.length ? ` (${shared.length} shared by several analyses, ${own} specific to one analysis)` : ""}` : "No discrepancies",
          `${d.counts.consistent ?? 0} consistent`,
          d.counts.not_found_in_code ? `${d.counts.not_found_in_code} not found` : "",
          d.counts.unclear ? `${d.counts.unclear} unclear` : "",
        ] : [
          shared.length ? `${shared.length} shared difference${shared.length === 1 ? "" : "s"}` : "",
          `${d.counts.consistent ?? 0} consistent${shared.length ? " on their own steps" : ""}`,
          `${d.counts.differs ?? 0} differ${d.counts.differs === 1 ? "s" : ""}${shared.length ? " locally" : ""}`,
          d.counts.not_found_in_code ? `${d.counts.not_found_in_code} not found` : "",
          d.counts.unclear ? `${d.counts.unclear} unclear` : "",
        ]).filter(Boolean).join(" · ")
      : "";
    const inspected = d?.coverage.scripts.length ?? 0;
    const omitted = d?.coverage.omitted.length ?? 0;
    const nConsistent = d?.counts.consistent ?? 0;
    const nDiff = (d?.counts.differs ?? 0) + (d?.counts.not_found_in_code ?? 0);
    const nUnclear = d?.counts.unclear ?? 0;
    const [badgeCls, badgeLabel] = !d
      ? ["", ""]
      : shared.length
        ? ["warn-badge", "Shared differences need review"]
        : nDiff > 0
          ? ["warn-badge", "Reported analyses differ or were not found"]
          : nUnclear > 0
            ? ["warn-badge", "Unclear items need review"]
            : nConsistent > 0
              ? d.coverage.complete
                ? ["ok-badge", "Reported analyses consistent"]
                : ["warn-badge", "Consistent in the material inspected"]
              : ["sandbox", "No reported analyses listed"];
    return `<section class="card">
      <h3>Descriptive reproducibility <span class="badge sandbox" title="Opt-in LLM-assisted check; never alters comparison.json, verdict.json, or interpretation.json">Opt-in · LLM-assisted</span></h3>
      <p class="hint">Checks whether the authors' scripts in <code>inputs/</code> implement what the paper reports. Uses the seven dimensions of <a href="https://doi.org/10.31222/osf.io/5439n_v1">Cummins, Elson &amp; DeVito (2026)</a> and draws on Jamie Cummins’s <a href="https://github.com/JamieCummins/codebot">CodeBot</a>. Does not require running the code and never modifies <code>comparison.json</code>, <code>verdict.json</code>, or <code>interpretation.json</code>.</p>
      ${this.descriptiveError ? `<p class="warn-inline small">${esc(this.descriptiveError)}</p>` : ""}
      ${view?.stale ? `<p class="warn-inline small">${esc(view.stale_reason ?? "The stored descriptive check is out of date.")} It is hidden from <code>report.html</code> until you regenerate or remove it.</p>` : ""}
      ${d && !view?.stale && !view?.in_report && !this.assessmentOnly ? `<p class="hint">${this.report ? "Not yet included in <code>report.html</code>: regenerate the report to show this check in it." : "Create the report when ready to include this check in <code>report.html</code>."}</p>` : ""}
      ${d && !view?.stale ? `<div class="original-note">
        <span class="badge ${badgeCls}">${badgeLabel}</span>
        ${nUnclear ? `<p class="small">“Unclear” means the evidence leaves a stated method unresolved. Check the notes for missing details or unverified citations.</p>` : ""}
        <p class="${d.coverage.complete ? "small muted" : "warn-inline"}">${d.coverage.complete ? "Full coverage of the selected sources." : "<b>Partial coverage.</b>"}
          ${inspected} script${inspected === 1 ? "" : "s"} inspected, ${omitted} omitted.
          ${d.coverage.paper_sources?.length ? `Paper sources: ${esc(d.coverage.paper_sources.join(", "))}.` : ""}
          ${d.coverage.paper_complete ? "" : `Only excerpts of the paper were inspected${d.coverage.budgets ? ` (paper budget ${d.coverage.budgets.paper.toLocaleString("en")} characters)` : ""}. Some reported analyses may be missing.`}
          ${omitted ? "An analysis marked “not found” may be in an omitted script." : ""}
        </p>
        <p>${esc(d.summary)}</p>
        ${d.coverage.dropped?.map((reason) => `<p class="warn-inline small">${esc(reason)}</p>`).join("") ?? ""}
        ${d.coverage.omitted_citations ? `<p>Individual citations omitted · ${d.coverage.omitted_citations}</p>` : ""}
        ${d.coverage.repaired_citations ? `<p>Code citation ranges repaired · ${d.coverage.repaired_citations}</p>` : ""}
        ${d.coverage.dropped_questions ? `<p>Malformed or unverified questions omitted · ${d.coverage.dropped_questions}</p>` : ""}
        ${shared.map((rule) => `<details open><summary>Shared difference ${rule.id} · ${esc(rule.dimension.replaceAll("_", " "))}</summary>
          <p><b>Paper</b> ${esc(rule.paper_says)}</p><p><b>Code</b> ${esc(rule.code_does)}</p>
          <p><b>Affects</b> ${d.reported_analyses.filter((row) => rule.affected_analyses.includes(row.id))
            .map((row) => esc(row.title)).join(", ")}</p>${citations(rule)}</details>`).join("")}
        ${d.data_corrections?.length ? `<details open><summary>Questions for the authors about the data (${d.data_corrections.length})</summary>
          <p class="small muted">These questions do not affect the Descriptive badge or individual analysis results.</p>
          ${d.data_corrections.map((item) => `<h4>${esc(item.question)}</h4><p>${esc(item.description)}</p>
            <p class="small muted">${esc(item.paper_disclosure)}</p>${citations(item)}`).join("")}</details>` : ""}
        ${this.assessmentOnly ? d.reported_analyses.map((row) => `<details><summary>${esc(row.title)} · ${esc(row.status.replaceAll("_", " "))}${row.shared_difference_ids?.length
            ? (row.status === "consistent" ? " apart from " : row.status === "differs" && !row.dimensions.some((dim) => dim.status === "differs") ? " · " : " · also affected by ") + row.shared_difference_ids.map((id) => `shared difference ${id}`).join(", ") : ""}</summary>
          <p>${esc(row.summary)}</p>
          ${row.evidence_unverified ? "<p>Analysis-level evidence unverified.</p>" : ""}
          ${citations(row)}
          ${row.dimensions.map((dim) => `<h4>${dimensionLabel(dim.dimension)} · ${esc(dim.status.replaceAll("_", " "))}</h4>
            <p><b>Paper</b> ${esc(dim.paper_says)}</p><p><b>Code</b> ${esc(dim.code_does)}</p>
            ${dim.note ? `<p>${esc(dim.note)}</p>` : ""}${citations(dim)}`).join("")}
          ${(row.shared_dimensions ?? []).map((dim) => `<h4>${dimensionLabel(dim.dimension)} · reported under shared difference ${dim.shared_difference_id}</h4>
            <p><b>Paper</b> ${esc(dim.paper_says)}</p><p><b>Code</b> ${esc(dim.code_does)}</p>${dim.note ? `<p>${esc(dim.note)}</p>` : ""}${citations(dim)}`).join("")}
        </details>`).join("") : ""}
        ${this.assessmentOnly && d.code_only.length ? `<details><summary>Only in the scripts (${d.code_only.length})</summary>
          ${d.code_only.map((item) => `<h4>${esc(item.title)}</h4><p>${esc(item.description)}</p>${citations(item)}`).join("")}</details>` : ""}
        ${d.code_only.length ? `<p class="small muted">Additional observations from the scripts (${d.code_only.length}) are listed separately and do not affect the assessment of reported analyses.</p>` : ""}
        <p class="small muted">${esc(counts)} · code quotes ${esc(d.basis.code_quotes)} · Profile <code>${esc(d.provenance.profile)}</code> · ${esc(modelLabel(d.provenance.model, d.provenance.model_used))} · ${vettingHtml(d.provenance.vetting)} · ${esc(when(d.provenance.generated_at))}</p>
      </div>` : ""}
      <div class="actions">
        <button id="rp-desc-run" class="llm-action${view?.stale ? " primary" : ""}" ${busy ? `aria-busy="true" disabled` : removing ? "disabled" : ""}>${busy ? "Checking…" : d ? "Regenerate descriptive check…" : "Run descriptive check…"}</button>
        ${d || this.descriptiveError ? `<button id="rp-desc-show">Show JSON</button><button id="rp-desc-rm" ${busy || removing ? "disabled" : ""}>Remove</button>` : ""}
      </div>
    </section>`;
  }

  private llmPassDialog(opts: {
    kind: "interpretation" | "descriptive";
    title: string;
    description: string;
    placeholder: string;
    submitLabel: string;
    promptTitle: string;
    busyLabel: string;
    preview: (req: InterpretationRequest | DescriptiveRequest) => Promise<PromptPreview>;
    run: (req: InterpretationRequest | DescriptiveRequest) => Promise<unknown>;
    /** Configured default budgets: show per-run paper and code budget fields. */
    budgets?: DescriptiveBudgets;
  }) {
    const st = this.w.app.state;
    const defProfile = this.llmProfiles.find((p) => p.name === st.llmProfile)?.name ?? this.llmProfiles.find((p) => p.default)?.name ?? this.llmProfiles[0]?.name ?? "";
    const dlg = modal("dlg-wide", `<form method="dialog">
      <h3>${esc(opts.title)}</h3>
      <p class="hint">${opts.description}</p>
      <div class="form-row">
        <label>LLM profile <select name="profile">${this.llmProfiles.map((p) => `<option value="${esc(p.name)}" ${p.name === defProfile ? "selected" : ""}>${esc(p.name)}${p.available ? "" : " (CLI not found)"}</option>`).join("") || `<option value="">(default)</option>`}</select></label>
        <label class="model-row" hidden>Model <select name="model"></select></label>
        ${opts.budgets ? `<label title="How many characters of paper text are sent (default ${opts.budgets.paper.toLocaleString("en")}, set in the backend configuration under [descriptive]). Over it, small documents such as supplements and the methods and results are kept first and the rest is excerpted, so coverage is partial. A larger budget makes the call longer and more expensive.">Paper budget (characters) <input name="paper_budget" type="number" min="1000" max="5000000" step="1" value="${opts.budgets.paper}" style="width:8em" /></label>
        <label title="How many characters of the authors' scripts are sent in total (default ${opts.budgets.code.toLocaleString("en")}, set in the backend configuration under [descriptive]). Scripts that don't fit are left out whole and listed. A larger budget makes the call longer and more expensive.">Code budget (characters) <input name="code_budget" type="number" min="1000" max="5000000" step="1" value="${opts.budgets.code}" style="width:8em" /></label>` : ""}
      </div>
      ${opts.kind === "interpretation" ? `<label>Audience
        <select name="audience">
          <option value="readers">Readers — what the checks mean for the main claims</option>
          <option value="authors">Authors — whether anything needs clarification or correction</option>
          <option value="reviewers">Reviewers — how much weight to give the results of the check</option>
        </select>
      </label>` : ""}
      <label>Additional instructions (optional) <textarea name="instructions" rows="3" placeholder="${esc(opts.placeholder)}"></textarea></label>
      <menu>
        <button type="button" class="show-prompt">Show prompt</button>
        <button value="cancel" formnovalidate>Cancel</button>
        <button value="ok" class="primary llm-action">${esc(opts.submitLabel)}</button>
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
        if (modelCompatible(x, argv)) {
          const arr = byProv.get(x.provider) ?? [];
          arr.push(x);
          byProv.set(x.provider, arr);
        }
      }
      const profileModel = this.llmProfiles.find((p) => p.name === profileSel.value)?.model;
      modelSel.required = !profileModel; // without a model of its own, the profile runs only with one picked here
      modelSel.innerHTML = `${profileModelOption(profileModel)}${[...byProv.entries()]
        .map(([p, arr]) => `<optgroup label="${esc(p)}">${arr.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("")}</optgroup>`)
        .join("")}`;
      modelRow.hidden = false;
      if (st.llmModel && [...modelSel.options].some((x) => x.value === st.llmModel)) modelSel.value = st.llmModel;
    };
    profileSel.addEventListener("change", fillModels);
    host.llmModels().then((m) => { models = m; fillModels(); }).catch(() => {});
    const override = (name: "paper_budget" | "code_budget", configured?: number) => {
      const value = (form.elements.namedItem(name) as HTMLInputElement | null)?.valueAsNumber;
      return value && Number.isFinite(value) && value !== configured ? Math.round(value) : undefined;
    };
    const req = (): InterpretationRequest | DescriptiveRequest => {
      const common = {
        profile: profileSel.value || undefined,
        model: modelSel.value ? cliModel(modelSel.value) : undefined,
        instructions: (form.elements.namedItem("instructions") as HTMLTextAreaElement).value.trim(),
      };
      if (opts.kind === "interpretation") {
        const audience = (form.elements.namedItem("audience") as HTMLSelectElement).value as InterpretationRequest["audience"];
        return { ...common, audience };
      }
      return {
        ...common,
        paper_budget: override("paper_budget", opts.budgets?.paper),
        code_budget: override("code_budget", opts.budgets?.code),
      };
    };
    form.querySelector(".show-prompt")!.addEventListener("click", () => {
      showPrompt(opts.promptTitle, () => opts.preview(req()));
    });
    form.addEventListener("submit", (e) => {
      if ((e.submitter as HTMLButtonElement | null)?.value !== "ok") return;
      const body = req();
      st.llmProfile = profileSel.value;
      st.llmModel = modelSel.value;
      this.w.app.save();
      void this.w.busy(opts.kind, opts.busyLabel, () => opts.run(body));
    });
  }

  private interpretationDialog() {
    this.llmPassDialog({
      kind: "interpretation",
      title: "Opt-in interpretive assessment",
      description: "This uses paper excerpts, current Descriptive findings and recorded results, including those in the linked package for this paper. A local Recreation report also supplies the generated script and log. The authors’ source files, outputs and logs stay out. Use <b>Show prompt</b> to inspect the request. Generating replaces the interpretation in this package only. The shareable ZIP omits it.",
      placeholder: "e.g. Focus on Model 3 centring or Study 2 exclusions",
      submitLabel: "Generate",
      promptTitle: "Prompt for interpretive assessment",
      busyLabel: "Generating interpretive assessment",
      preview: (req) => pkg.previewInterpretation(req),
      run: (req) => pkg.runInterpretation(req),
    });
  }

  private async descriptiveDialog() {
    const quotesIncluded = this.sourceLicense?.redistribution_allowed === "yes";
    const budgets = await host.service<DescriptiveBudgets>("/v1/descriptive-budgets").catch(() => undefined);
    this.llmPassDialog({
      kind: "descriptive",
      title: "Opt-in descriptive reproducibility check",
      description: `Sends the paper text and the authors' scripts in <code>inputs/</code> to the selected LLM profile (never data files or run logs). Click <b>Show prompt</b> to inspect exactly what is sent. Writes <code>descriptive.json</code> (${quotesIncluded ? "code quotes included because source redistribution is allowed" : "author code quotes withheld because source redistribution is not marked yes"}) and updates the working <code>report.html</code> if current, without modifying deterministic files. The shareable ZIP includes it, labelled as advisory, without the paper quotes.`,
      placeholder: "e.g. Pay special attention to exclusion criteria and REML vs ML",
      submitLabel: "Run check",
      promptTitle: "Prompt for descriptive reproducibility check",
      busyLabel: "Running descriptive reproducibility check",
      preview: (req) => pkg.previewDescriptive(req),
      run: (req) => pkg.runDescriptive(req),
      budgets,
    });
  }

  /** The prompt the stored assessment was made with, as saved with its LLM call: never a preview from today's settings. */
  private async showInterpretationPrompt() {
    let p: InterpretationPrompt;
    try {
      p = await pkg.interpretationPrompt();
    } catch (e) {
      return showError("Showing the prompt used", e);
    }
    modal("dlg-wide", `<h3>Prompt used for this interpretive assessment</h3>
    <p class="hint">Saved on this computer with the assessment's LLM call. It stays out of the shareable ZIP.</p>
    <div class="kv">
      <span>Call</span><span><code>${esc(p.call_id)}</code> · ${esc(when(p.started_at))}</span>
      <span>Profile</span><span>${esc(p.profile)} · model ${esc(p.model || "none")} · effort ${esc(p.effort || "none")}</span>
      <span>Template</span><span>${p.template === "custom" ? "Custom prompt template" : "Default prompt template"}</span>
      <span>Instructions</span><span>${p.instructions ? esc(p.instructions) : "None"}</span>
      <span>File</span><code>${esc(p.path)}</code>
    </div>
    <h4>Prompt</h4><textarea class="mono big" readonly>${esc(p.prompt)}</textarea>
    <form method="dialog"><menu><button id="rp-prompt-reveal" type="button">Show file</button><button class="primary">Close</button></menu></form>`)
      .querySelector("#rp-prompt-reveal")!
      .addEventListener("click", () => host.reveal(p.path).catch((e) => showError("Showing the file", e)));
  }

  private async removeInterpretation() {
    const ok = await confirmDialog(
      "Remove interpretive assessment",
      "<p>Deletes <code>interpretation.json</code> and refreshes <code>report.html</code> without the interpretive section. Deterministic results stay unchanged.</p>",
      "Remove",
      true,
    );
    if (!ok) return;
    await this.w.busy("interpretation-rm", "Removing interpretive assessment", () => pkg.deleteInterpretation());
  }

  private async removeDescriptive() {
    const ok = await confirmDialog(
      "Remove descriptive reproducibility check",
      "<p>Deletes <code>descriptive.json</code> and removes the descriptive reproducibility section from <code>report.html</code>. Interpretations based on this check become out of date. The recorded results stay unchanged.</p>",
      "Remove",
      true,
    );
    if (!ok) return;
    await this.w.busy("descriptive-rm", "Removing descriptive reproducibility check", () => pkg.deleteDescriptive());
  }

  /** Every file the upload would hold (#91), flagged ones first and named above the list. */
  private fileList(pv: DepositPreview) {
    const excluded = new Set(this.excludeList());
    const sent = excluded.has("inputs") && pv.contents.files_without_inputs
      ? pv.contents.files_without_inputs
      : (pv.contents.files ?? []).filter((f) => !f.group || !excluded.has(f.group));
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
      <p class="hint">${this.w.originalCode ? `One public issue per reproduction in <code>${esc(acct?.repo ?? "")}</code>, and an immutable release with SHA-256 hashes for each run (ZIP, verdict, report, evidence, licences, and comparison if available; the exclusions above apply).` : `One public issue per reproduction in <code>${esc(acct?.repo ?? "")}</code>, and an immutable release with SHA-256 hashes for each run (the exclusions above apply). A numeric match is not a scientific certificate.`}</p>
      <ul class="checklist">${checks.map(([ok, l, fix]) => `<li class="${ok ? "ok" : "no"}">${ok ? "✓" : "✗"} ${esc(l)}${!ok && fix ? ` <a href="#" data-settings="${fix}">Settings…</a>` : ""}</li>`).join("")}</ul>
      ${this.pilotPending ? `<p class="hint">Checking the files for this choice…</p>` : pv ? `<p class="small">${esc(pv.summary)}. Licences: metadata ${esc(pv.licenses.metadata)}, report and outputs ${esc(pv.licenses.outputs)}, new code ${esc(pv.licenses.code)}; third-party material keeps its own (<code>licenses.json</code>).</p>` : this.pilotPreview instanceof Error && !explainedAbove(this.pilotPreview) ? `<p class="hint">${esc(this.pilotPreview.message)}</p>` : ""}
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
      const me = this.account?.creator;
      const problem = me?.name ? orcidProblem(me.orcid ?? "") : "Add your name in Settings.";
      if (problem) {
        if ((await choose("Your ORCID iD is needed to publish", `<p>The person who publishes a record takes responsibility for it and is named with their ORCID iD. ${esc(problem)}</p><p class="hint">Add it in Settings → Creator details. Drafts and local work don't need one.</p>`, [["close", "Close"], ["settings", "Open Settings", "primary"]])) === "settings") {
          settingsDialog(() => void this.w.render(), "zenodo");
        }
        return;
      }
      const ok = await confirmDialog(
        "Publish on Zenodo",
        `<p>Record: <b>${esc(d.title)}</b>. Review the draft on Zenodo before publishing it.</p>
         <p>Responsible submitter: <b>${esc(me!.name)}</b>, ORCID iD <code>${esc(me!.orcid)}</code> <span class="muted">(entered by you; not confirmed by ORCID sign-in)</span>. You become the record's first creator and take responsibility for publishing it. This doesn't mark any result as reviewed by a person.</p>
         <p>Publishing makes the record public${d.sandbox ? " on the sandbox" : ""} and registers its DOI${d.doi ? ` <code>${esc(d.doi)}</code>` : ""}.</p>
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
