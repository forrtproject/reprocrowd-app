// Shapes of the ReproCrowd backend's JSON (see backend/schemas and the live /openapi.json).

import type { Task } from "../provider-types";
export interface Box { page: number; x0: number; y0: number; x1: number; y1: number; origin: "top" | "bottom" }
export interface Sentence { id: string; text: string; boxes?: Box[] | null }
export interface Paragraph { id: string; sentences: Sentence[]; boxes?: Box[] | null }
export interface Section { id: string; title: string; level: number; paragraphs: Paragraph[] }
export interface Figure { id: string; label: string; section: string | null; caption: Sentence[]; boxes?: Box[] | null }
export interface Table extends Figure { rows: string[][] }
export interface Document {
  schema_version: string;
  title: string | null;
  source: { method: "parse" | "reconcile"; format: string | null; fulltexts: string[]; llm_call?: string | null };
  sections: Section[];
  figures: Figure[];
  tables: Table[];
}

export interface CheckResult { passed: boolean; checked_at: string; notes: string[] }
export type Origin =
  | { type: "local"; path: string }
  | { type: "url"; url: string; candidate: string; label: string }
  | { type: "conversion"; source: string; converter: string; detail: string }
  | { type: "upload"; filename: string }
  | { type: "fetched"; url: string; repo: string; id: string; label: string; path?: string | null; commit?: string | null; ref?: string | null; subtree?: string | null };
export type ResourceMeta =
  | { kind: "fulltext"; added_at: string; flavor: "pdf" | "tei" | "jats" | "docling" | "docx" | "md"; origin: Origin; check: CheckResult; document_role?: DocumentRole | null }
  | { kind: "extraction"; added_at: string; method: "parse" | "reconcile"; fulltexts: string[]; llm_call?: string | null }
  | { kind: "input"; added_at: string; role: Role; note: string; used: boolean; archive?: string | null; origin: Origin }
  | { kind: "script"; added_at: string; template: string; generated_hash: string }
  | { kind: "metadata" | "curation" | "export" | "schema" | "code" | "output" | "report" | "figure"; added_at: string };
export interface Resource {
  name: string;
  path: string;
  type: "file" | "json";
  format: string;
  mediatype: string;
  bytes: number;
  hash: string;
  jsonSchema?: string | null;
  reprocrowd: ResourceMeta;
}
export type Role = "data" | "code" | "other";
export const ROLES: Role[] = ["data", "code", "other"];
/** What a full text is (#130); null or absent when not stated. */
export type DocumentRole = "article" | "supplement" | "codebook" | "preregistration" | "other";

/** A detected link. `source` tells links to different branches or folders of one repository apart; git links carry the
 *  ref, subtree and commit they resolved to, and after a fetch the names of the resources they added or found present. */
export interface AcquireLink {
  repo: string; id: string; source: string; kind: string; label: string; url: string; tree?: string;
  ref?: string | null; subtree?: string | null; commit?: string; added?: string[]; existing?: string[];
}
/** A link whose repository couldn't be read (no `file`), or one file of it that couldn't be downloaded. */
export interface AcquireFailure { repo: string; id: string; source: string; url: string; code: string; error: string; file?: string; file_url?: string }
/** One file of a detected link; `present`: fetched before (same record and download URL), so a fetch skips it;
 *  `duplicate_of`: the same download listed under an earlier link; `saved_as`/`conflict`: the package path it would get,
 *  and the file in the package already holding its plain name. */
export interface AcquireFile {
  repo: string; id: string; source: string; path: string; name: string; size: number | null; key: string; download_url: string; present?: boolean;
  commit?: string | null; saved_as?: string; conflict?: string; duplicate_of?: string;
}
/** What an acquire would download (`size` null: unknown); `limit_bytes` is the download limit, per link; downloads above
 *  `warn_bytes` (0: none) are flagged; `taken`: the paths already used in inputs/ (a file's `saved_as` assumes every file
 *  is chosen). */
export interface AcquirePreview {
  links: AcquireLink[]; files: AcquireFile[]; total_bytes: number; present_bytes?: number; unknown_size?: number;
  limit_bytes: number; warn_bytes?: number; failures: AcquireFailure[]; taken?: string[];
}
export interface AcquireResult { links: AcquireLink[]; resources: Resource[]; existing: Resource[]; failures: AcquireFailure[] }

export interface Identifier { scheme: string; value: string }
export type PackageTrack = "recreation" | "original_code";
export interface PackageSummary {
  track: PackageTrack | null;
  id: string;
  path: string;
  title: string | null;
  identifier: Identifier | null;
  identifiers: Record<string, string>;
  metadata_fetched_at: string | null;
  resources: Record<string, number>;
  metadata_error?: string;
  text_notes?: string[];
  /** In the package list only: where the package stands, from what is recorded (null: not recorded). */
  activity?: PackageActivity | null;
  /** Whether this backend can work with the versions of the package's files (#245). */
  version: PackageVersion;
}

/** writable: every file at the current version; read_only: some file older, shown without changes; unsupported: some file at
 * an older version this backend can't read; newer: some file newer than this backend. Every other endpoint refuses the last two. */
export type PackageAccess = "writable" | "read_only" | "unsupported" | "newer";

export interface StoredFileVersion {
  path: string;
  schema_name: string;
  version: string | null;
  current: string;
  readable: string[];
  state: "readable" | "unsupported" | "newer";
}

export interface PackageVersion {
  access: PackageAccess;
  files: StoredFileVersion[];
  written_by: { name: string; version: string } | null;
  /** For people: what is wrong and what to do. */
  message: string;
}

export type StepState = "done" | "running" | "failed" | "stopped" | "outdated" | "todo";
/** A stage of the workflow, in its order. `state` is null when nothing recorded says; `reason`: why it is out of date. */
export interface StageStatus { stage: string; state: StepState | null; reason: string | null }

export interface JobActivity {
  status: JobStatus;
  at: string;
  /** It ran with an extraction or AI settings that changed since, so how it ended no longer counts. */
  outdated?: boolean;
}

export interface PackageActivity {
  created_at: string;
  last_activity_at?: string;
  last_run: JobActivity | null;
  last_job?: JobActivity | null;
  extraction_status?: AutomationStatus | null;
  has_target_history?: boolean;
  /** Some job records couldn't be read: a later run may be missing from last_run. */
  runs_unreadable?: boolean;
  compared: { matched: number; total: number } | null;
  verdict: PackageStatus | null;
  verdict_headline: string | null;
  report_at: string | null;
  deposit: { status: "draft" | "published"; sandbox: boolean } | null;
  automation_status?: AutomationState["status"] | null;
  /** As for a job. */
  automation_outdated?: boolean;
  /** A check's results were made with an extraction or AI settings that changed since. */
  outdated?: boolean;
  provenance_mode?: ProvenanceMode | null;
}

export interface Ref { extraction: string; id: string }
export type ResultType = "number" | "categorical" | "table" | "figure";
export const COMPARATORS = ["=", "<", "<=", ">", ">=", "~"] as const;
export type Comparator = (typeof COMPARATORS)[number];
interface Referenced { refs: Ref[]; unreferenced?: boolean; note?: string | null }
export interface Target extends Referenced {
  id: string;
  type: ResultType;
  description: string;
  printed?: string | null;
  expected?: number | string | string[][] | null;
  comparator?: Comparator | null;
  decimals?: number | null;
  unit?: string | null;
  /** Categorical: every answer the claim chooses among, the expected one among them. */
  options?: string[] | null;
  /** The finding it belongs to, a TargetBundle's id. */
  bundle?: string | null;
  /** Numbers in a bundle: what the number is in the finding (free text, e.g. point, interval_lower, p_value). */
  role?: string | null;
}
/** A finding that several targets report parts of, such as an estimate with its interval and test. */
export interface TargetBundle {
  id: string;
  parent?: string | null;
  kind?: string | null;
  description: string;
  measure?: string | null;
  method?: string | null;
  refs: Ref[];
  /** The LLM run that created it, which may have been deleted since; null: made by hand. */
  run?: string | null;
}
/** One methods unit of the analysis. Actions are a flat list: which step uses which is the workflow code's. */
export interface Action extends Referenced {
  id: string;
  kind: "transform" | "analysis";
  summary: string;
  inputs: string[];
  produces: string[];
}
export type Item = Target | Action;

/** Decisions are recorded by the backend and never recalculated by the desktop. */
interface ModelIdentity {
  /** The model passed to the CLI. */
  requested?: string | null;
  /** The model identified from the CLI output (named by Claude stream-json and Antigravity, inferred from Claude's
   * modelUsage); null for Codex, OpenCode and ambiguous modelUsage. */
  reported?: string | null;
  /** Stored model identity comparison. Null unless both names were known. */
  mismatch?: boolean | null;
}
export type ModelVetting = ModelIdentity & ({
  list_version: string;
  vetted: boolean;
  entry?: string | null;
} | {
  status: "meets" | "below" | "unknown";
  effort: string | null;
  list_version: string | null;
  benchmark: {
    source: string;
    index_version: string;
    extract_date: string;
    reference: string;
    reference_effort: string;
  } | null;
});

/** How a model was asked for targets or actions. The digest covers what was used, a custom prompt included. */
export interface RecipeUse { name: string; digest: string; custom_prompt: boolean }

export interface LlmCall {
  id: string;
  task: string;
  profile: string;
  argv: string[];
  model: string;
  /** Primary model inferred from Claude’s modelUsage. Unknown for ambiguous counts or unsupported formats. */
  model_used?: string | null;
  /** Advisory model decision when the record was made; absent in older records. */
  vetting?: ModelVetting | null;
  effort: string;
  /** Targets and actions. */
  recipe?: RecipeUse | null;
  /** The other tasks. */
  template?: "default" | "custom" | null;
  instructions: string;
  prompt: string;
  output: string;
  output_format?: string;
  output_schema?: string | null;
  started_at: string;
  duration_ms: number;
  exit_code: number | null;
}
/** What a call would send (POST …:preview); nothing was run. */
/** GET …/interpretation/prompt: the prompt saved with the stored assessment's own LLM call. */
export interface InterpretationPrompt { call_id: string; path: string; template: "default" | "custom"; instructions: string; profile: string; model: string; effort: string; argv: string[]; started_at: string; prompt: string }
export interface PromptPreview { available: boolean; output_protocol: string; exec_restriction: "tool_allowlist" | "cli_settings" | "unsupported" | "not_applicable"; timeout_s: number; structured_output: boolean; prompt: string; argv: string[]; profile: string; model: string; effort: string; output_schema?: string | null; env?: Record<string, string> }
export interface LlmEntry<T> { base: T; edit?: Partial<T> | null; disabled?: boolean; disabled_reason?: string | null }
/** What a call's prompt showed of the paper, and who chose it. */
export interface Shown {
  selected_by: "whole_document" | "request" | "selection" | "fallback" | "follow_up"; passages: string[]; characters: number; table_cells: boolean; sha256: string;
  chunk?: { number: number; of: number };
  selection?: { call: string | null; left_out: { id: string; title: string; reason: string }[]; note: string | null };
}
export interface VerbatimFinding {
  item: string;
  field: string;
  location: string;
  normalized_span: [number, number];
}

export interface LlmRun<T> {
  id: string;
  disabled?: boolean;
  disabled_reason?: string | null;
  request: { extraction?: string; scope?: { sections?: string[]; items?: string[] }; instructions?: string; shown?: Shown; [k: string]: unknown };
  call: LlmCall;
  entries: LlmEntry<T>[];
  rejected?: { item: unknown; errors: string[] }[];
}
export interface CurationFile<T> { schema_version: string; kind: "targets" | "actions"; manual: T[]; llm_runs: LlmRun<T>[] }
export interface TargetsFile extends CurationFile<Target> { kind: "targets"; bundles: TargetBundle[] }

/** `usable`: its program is on this computer; `automatic`: what the automated workflow uses when nothing is chosen. */
export interface TemplateView { id: string; label: string; language: string; command: string; master: string; usable: boolean; automatic: boolean }
export interface LlmProfile { available: boolean; name: string; default: boolean; argv: string[]; model: string; effort: string; timeout_s: number; output: string }
export interface AgentProfile extends LlmProfile { exec_restriction: "tool_allowlist" | "cli_settings" | "unsupported"; tools: string[]; exec_tools: string[]; events: string; no_exec_argv?: string[]; no_exec_env?: Record<string, string> }
export interface Converter { name: string; configured: boolean; output: string; detail: string }
export interface Candidate { id: string; label: string; url: string; format: string; filename: string; openalex_auth: boolean }

export interface TodoStatus { remaining: number; files: { path: string; remaining: number; lines: { line: number; text: string }[] }[] }
export interface ScriptState { template: string | null; command: string | null; master: string | null; agent_prompt: string | null; todo: TodoStatus | null; files: Resource[] }

export type DeterminismStatus = "identical" | "numerically_close" | "different" | "failed";
export interface DeterminismDiff {
  target?: string | null;
  path?: string | null;
  kind: "missing_in_run" | "value_changed" | "table_changed" | "file_changed" | "parse_error";
  detail: string;
  max_rel_diff?: number | null;
  looks_like_clock: boolean;
}
export interface DeterminismCheck {
  runs: number;
  status: DeterminismStatus;
  run1_results_sha256?: string | null;
  run2_results_sha256?: string | null;
  differences: DeterminismDiff[];
  summary: string;
  invalid_runs?: number[] | null;
  run1_output_errors?: string[] | null;
}
export interface RunIsolation {
  network_denied_by: "namespace" | "sandbox" | "proxy";
  clean_home: boolean;
  tz: string;
  locale: string;
  runtime_caches: string[];
}
export interface RunIsolationStatus {
  platform: string;
  backend: "macos_sandbox_exec" | "linux_bwrap" | "none";
  available: boolean;
  active_on_platform: boolean;
  enforce_sandbox: boolean;
  probe_verified: boolean;
  detail: string;
  residual_risks: string[];
  dependency_install_scope: DependencyInstallScope;
}
export type DependencyInstallScope = "isolated" | "global";
export interface FailureHint {
  kind: "missing_package" | "path" | "network" | "encoding" | "session_state" | "permission" | "syntax" | "memory";
  detail: string;
  suggestion: string;
}
export interface CodeFinding {
  rule: string;
  severity: "warning" | "info";
  file?: string | null;
  line?: number | null;
  message: string;
  suggestion?: string | null;
}
export interface CodeCheckReport {
  checked_files: string[];
  detected_libraries: { r: string[]; python: string[] };
  declared_libraries: { r: string[]; python: string[] };
  findings: CodeFinding[];
}

export type JobStatus = "running" | "succeeded" | "failed" | "cancelled" | "timeout" | "interrupted";
export interface InstallDepsJobCreate {
  type: "install_deps";
  r?: string[];
  r_forge?: string[];
  r_github?: string[];
  allow_github?: boolean;
  python?: string[];
  scope?: DependencyInstallScope | null;
  from_discovery?: boolean;
}
export interface InstallDepsResult {
  type: "install_deps";
  scope: DependencyInstallScope;
  r_lib_path: string | null;
  python_lib_path: string | null;
  installed: Record<string, Record<string, string>>;
  already_installed: Record<string, string[]>;
  unavailable: { language: "r" | "python"; package: string; reason: string }[];
  r_github?: Record<string, string>;
}
export interface OriginalCodeAssistJobCreate {
  type: "original_code_assist";
  profile?: string | null;
  model?: string | null;
  allow_install: boolean;
  instructions?: string;
}
export interface OriginalCodeAssistResult {
  type: "original_code_assist";
  changed_files: string[];
  ports_created: string[];
  repairs_proposed: string[];
  rejected: string[];
  violations: string[];
  allow_install: boolean;
}
export interface Job {
  id: string;
  type: "codegen" | "run" | "install_deps" | "original_code_assist";
  status: JobStatus;
  profile?: string | null;
  argv: string[];
  request: Record<string, unknown>;
  created_at: string;
  finished_at?: string | null;
  duration_ms?: number | null;
  exit_code?: number | null;
  stdout: string;
  stderr: string;
  /** The model the agent CLI reports having run; null if it doesn't say. */
  model_used?: string | null;
  /** Advisory model decision when the record was made; absent in older records. */
  vetting?: ModelVetting | null;
  result?:
    | { type: "codegen"; changed_files: string[] | null; todo: TodoStatus; revision_refusal?: string | null; revision_warning?: string | null; violations?: string[] }
    | { type: "run"; entrypoints?: { id: string; artifacts: Record<string, string> }[]; command: string; log: string; results_file: boolean; output_errors: string[]; output_warnings: string[]; runs?: number; determinism?: DeterminismCheck | null; claim_determinism?: DeterminismCheck | null; isolation?: RunIsolation | null; failure_hints?: FailureHint[] }
    | InstallDepsResult
    | OriginalCodeAssistResult
    | null;
  error?: string | null;
}
export interface JobEvent { seq: number; kind: "start" | "text" | "tool_use" | "tool_result" | "result" | "log"; text: string; tool?: string | null; is_error?: boolean | null }

export type Status = "match" | "rounding_match" | "partial" | "deviation" | "missing" | "figure" | "unparsable";
/** A table cell may also be one the Computational mapping declares the authors' code doesn't produce, or one that can't be checked because
 *  parts are missing or its source is ambiguous. Neither counts towards the total, and both are disclosed. */
export type CellStatus = Status | "not_produced" | "not_checked";
/** How far an output is from the printed value (a table: its largest over the numbers that differ). `units_off`, in units of the last
 *  digit compared, decides the status; the others are for reading and sorting. */
export interface NumericErrors { absolute_error?: number | null; units_off?: number | null; relative_error?: number | null }
export interface NumericPart extends NumericErrors { printed: string; comparator?: string | null; quantum: number; reproduced: string; status: Status }
export interface Cell extends NumericErrors { parts?: NumericPart[] | null; printed?: string | null; comparator?: string | null; expected: string; reproduced: string; status: CellStatus; quantum?: number | null; reason?: string | null }
export interface TableCellCounts { tables: number; matched: number; total: number; not_produced: number }
export interface CompareRow extends NumericErrors {
  target: string;
  type: ResultType;
  description: string;
  status: Status;
  expected_text: string;
  reproduced_text: string;
  cells?: Cell[][] | null;
  matched?: number | null;
  total?: number | null;
  not_produced?: number | null;
  note?: string | null;
  precision?: "printed" | "explicit" | "inferred" | null;
  quantum?: number | null;
  refs: Ref[];
}
export interface CompareSettings { rounding: "reported" | number; rounding_match?: boolean; partial_units: number }
export interface ComparisonBasis { results_sha256: string; results_schema_sha256: string; created_at: string; policy: ComparePolicy }
export type ComparePolicy = "reprocrowd-compare/12";
export interface Comparison { policy: ComparePolicy; rounding_mode: "either_direction_at_ties"; basis?: ComparisonBasis | null; settings: CompareSettings; summary: Record<string, number>; table_cells?: TableCellCounts | null; rows: CompareRow[]; output_errors: string[]; output_warnings: string[] }

export interface FileEntry { path: string; size: number; modified: number; resource: string | null; kind: string | null }
export interface Issue { stage: string; resource?: string | null; message: string }
export interface ValidationReport { valid: boolean; errors: Issue[]; warnings: Issue[] }
export interface ReportResult {
  matched: number;
  rounding_match: number;
  partial: number;
  path: string;
  comparison: string | null;
  summary: Record<string, number>;
  reproduced: string;
  verdict?: string | null;
  package_status?: PackageStatus | null;
  claim_counts?: ClaimCounts | null;
  judged_by?: Judgement | null;
  headline?: string | null;
  table_cells?: TableCellCounts | null;
  interpretation?: string | null;
  interpretation_stale?: boolean;
  descriptive?: string | null;
  descriptive_stale?: boolean;
  /** Recreation: the first attempt and the informed revisions (attempts.json). */
  attempts?: AttemptsSummary | null;
}

// ---------- Track B attempts (attempts.json) ----------

export type BlindingStatus = "blinded" | "partial" | "unverified" | "not_blinded" | "not_recorded";
export type RevisionBasis = "ambiguity" | "departure" | "correction";

export interface RevisionChange {
  basis: RevisionBasis;
  targets: string[];
  note: string;
  refs?: Ref[];
}

export interface Blinding {
  status: BlindingStatus;
  summary: string;
  file_mask: string | null;
  withheld_files: string[];
  redacted_values: string[];
  short_values_visible: string[];
  leaks: { where: string; target: string; value: string }[];
  limits: string[];
}

export interface AttemptBrief {
  number: number;
  kind: "first" | "revision";
  blinding_status: BlindingStatus;
  run_status: "succeeded" | "run_failed" | "outputs_invalid" | "no_run" | null;
  matched: number | null;
  partial: number | null;
  /** Recorded up to reprocrowd-compare/11: within its relative tolerance. */
  within: number | null;
  total: number | null;
  frozen: boolean;
  rationale: string | null;
  changes: RevisionChange[];
  repeat_runs: number;
  edited_outside_agent: boolean | null;
}

export interface TargetChange {
  target: string;
  description: string;
  first: string | null;
  latest: string | null;
  change: "gained" | "lost" | "unchanged" | "added" | "removed";
  changed_in: number | null;
  lost_in: number[];
}

export interface AttemptsSummary {
  headline: string;
  first: AttemptBrief | null;
  latest: AttemptBrief | null;
  revisions: number;
  attempts: AttemptBrief[];
  scope_changed: boolean;
  added: string[];
  removed: string[];
  changes: TargetChange[];
  rationale_missing: number[];
  stage: "first" | "revision";
}

export interface AttemptsView {
  record: { recorded_from_start: boolean; attempts: { number: number; kind: string; frozen: boolean; runs: { job: string }[]; agent_jobs: { job: string; blinding: Blinding }[] }[] } | null;
  summary: AttemptsSummary | null;
  stage: "first" | "revision";
}

export type OverallAssessment =
  | "conclusions_supported"
  | "conclusions_supported_with_caveats"
  | "conclusions_partially_supported"
  | "conclusions_not_supported"
  | "methods_only"
  | "unassessable_blocked";
export type ConclusionImpact = "material" | "qualifying" | "negligible" | "undetermined";
export type ReproducibilityClass = "not_reproduced" | "blocked_or_unverifiable" | "reproduced_with_caveat" | "reproduced_minor_difference";
export type DiscrepancyCategory = "genuine_numerical_discrepancy" | "blocked_missing_materials" | "blocked_environment_or_runtime" | "specification_or_implementation_difference" | "unit_or_label_mismatch" | "paper_reporting_error" | "minor_rounding_or_precision" | "unverified_or_incomplete_extraction";
export type FalseAssuranceType = "unit_or_scale" | "estimator_or_method" | "contrast_or_label" | "variable_swap" | "scope_boundary" | "other";
export type EvidenceSource = "linked_check" | "descriptive" | "paper" | "run_log" | "comparison" | "verdict" | "script" | "reproduction_notes" | "original_code" | "evidence";
export interface EvidenceExcerpt { source: EvidenceSource; locator: string; quote: string; verbatim: boolean }
export interface ClaimAssessment {
  title: string;
  target_ids: string[];
  reproducibility: ReproducibilityClass;
  category: DiscrepancyCategory;
  impact: ConclusionImpact;
  affects_headline_conclusion: boolean;
  explanation: string;
  paper_refs: Ref[];
  evidence: EvidenceExcerpt[];
  deterministic_statuses: Record<string, string>;
}
export interface FalseAssuranceFlag {
  title: string;
  target_ids: string[];
  issue_type: FalseAssuranceType;
  impact: ConclusionImpact;
  explanation: string;
  paper_refs: Ref[];
  evidence: EvidenceExcerpt[];
  deterministic_statuses: Record<string, string>;
}
export interface PaperErrorCandidate {
  title: string;
  target_ids: string[];
  reported_in_paper: string;
  evidence_of_error: string;
  impact: ConclusionImpact;
  paper_refs: Ref[];
  evidence: EvidenceExcerpt[];
  deterministic_statuses: Record<string, string>;
}
export interface ScopeNote {
  topic: string;
  summary: string;
  impact: ConclusionImpact;
  target_ids: string[];
  paper_refs: Ref[];
  evidence: EvidenceExcerpt[];
}
export interface Interpretation {
  schema_version: "1.3";
  policy: "reprocrowd-interpretation/3" | "reprocrowd-interpretation/2" | "reprocrowd-interpretation/1";
  advisory_notice: string;
  basis: {
    policy: "reprocrowd-interpretation/3" | "reprocrowd-interpretation/2" | "reprocrowd-interpretation/1";
    track: PackageTrack | null;
    results_schema_sha256: string | null;
    results_sha256: string | null;
    comparison_content_sha256: string | null;
    verdict_content_sha256: string | null;
    original_code_sha256: string | null;
    attestations_sha256: string | null;
    run_job_id: string | null;
    compare_rounding: "reported" | number | null;
    /** The relative tolerance of a comparison recorded up to reprocrowd-compare/11. */
    compare_threshold: number | null;
    context_sha256: string | null;
    created_at: string;
  };
  provenance: {
    llm_call_id: string;
    profile: string;
    model: string;
    model_used?: string | null;
    /** Advisory model decision when the record was made; absent in older records. */
    vetting?: ModelVetting | null;
    effort: string;
    template: "default" | "custom";
    instructions: string;
    prompt_sha256?: string | null;
    generated_at: string;
    duration_ms: number;
    sources_consulted: string[];
  };
  overall_assessment: OverallAssessment;
  executive_summary: string;
  claim_assessments: ClaimAssessment[];
  false_assurance_flags: FalseAssuranceFlag[];
  paper_error_candidates: PaperErrorCandidate[];
  scope_and_limitations: ScopeNote[];
}
interface LlmPassRequest { profile?: string; model?: string; instructions?: string; prompt?: string }
export interface InterpretationRequest extends LlmPassRequest { audience?: "readers" | "authors" | "reviewers" }
export interface InterpretationView { interpretation: Interpretation; stale: boolean; stale_reason: string | null }

export type DescriptiveRowStatus = "consistent" | "differs" | "not_found_in_code" | "unclear";
export type CodeQuotesPolicy = "included" | "withheld";
/** Subset of descriptive.json read by the desktop Step 7 card (full contract in backend/schemas/descriptive.schema.json). */
export interface AssessmentCitations {
  paper_evidence?: { extraction?: string | null; passage?: string | null; quote?: string | null; verbatim: boolean }[];
  code_evidence: { path: string; cell?: number | null; line_start: number; line_end: number; verbatim: boolean }[];
}
export interface DescriptiveSummary {
  policy: string;
  basis: { code_quotes: CodeQuotesPolicy };
  provenance: { profile: string; model: string; model_used?: string | null; sub_call_ids?: string[]; vetting?: ModelVetting | null; generated_at: string };
  coverage: { dropped: string[]; dropped_questions: number; omitted_citations: number; repaired_citations: number;
    paper_sources: string[]; paper_complete: boolean; scripts: { path: string }[]; omitted: { path: string; reason: string }[]; complete: boolean; budgets?: DescriptiveBudgets | null };
  summary: string;
  counts: Record<DescriptiveRowStatus, number> & { shared_differences?: number };
  shared_differences: (AssessmentCitations & {
    id: number; dimension: string; paper_says: string; code_does: string; affected_analyses: string[];
  })[];
  reported_analyses: (AssessmentCitations & {
    id: string; shared_difference_ids: number[]; title: string; evidence_unverified: boolean; status: DescriptiveRowStatus; summary: string;
    dimensions: (AssessmentCitations & { dimension: string; status: string; note?: string; paper_says: string; code_does: string })[];
    /** Findings that restate a shared difference (absent before schema 1.7). */
    shared_dimensions?: (AssessmentCitations & { dimension: string; shared_difference_id: number; note?: string | null; paper_says: string; code_does: string })[];
  })[];
  data_corrections: (AssessmentCitations & { description: string; question: string; paper_disclosure: string })[];
  code_only: (AssessmentCitations & { id: string; title: string; description: string })[];
}
/** Character budgets of the descriptive prompt (GET /v1/descriptive-budgets gives the configured defaults). */
export interface DescriptiveBudgets { paper: number; code: number; script: number }
export interface DescriptiveRequest extends LlmPassRequest { paper_budget?: number; code_budget?: number }
export interface DescriptiveView { descriptive: DescriptiveSummary; stale: boolean; stale_reason: string | null; in_report: boolean }

export type ProvenanceClass = "unmodified_author_code" | "technical_adaptation" | "approved_change" | "translated" | "translated_with_approved_change" | "reconstructed";
export type BlockerCode = "no_author_code" | "unsupported_language" | "missing_runtime" | "missing_dependency" | "missing_input" |
  "private_data" | "license_restricted" | "entrypoint_failed" | "inaccessible_output" | "isolation_unavailable" |
  "rds_requires_sandbox" | "unverified_extraction" | "not_computed_by_code";
export type RunnerKind = "r_script" | "r_markdown" | "python_script" | "stata_do" | "quarto" | "jupyter";
export type ExtractionKind = "csv_cell" | "tsv_cell" | "csv_table" | "tsv_table" | "json_pointer" | "xlsx_cell" |
  "xlsx_table" | "html_table" | "log_regex" | "rds_path" | "figure_file" | "table_cells" | "categorical_predicate" | "derived_value";

export interface SourceLicenseInfo {
  declared_license: string | null;
  redistribution_allowed: "yes" | "no" | "restricted" | "unknown";
  license_source_file: string | null;
}
export interface SourceBundle {
  source_url: string | null;
  repository: string | null;
  record_id: string | null;
  commit: string | null;
  archive_name: string | null;
  archive_sha256: string | null;
  bundle_fingerprint: string | null;
  license_info: SourceLicenseInfo;
  disclosures: {
    kind: "private_data" | "redaction" | "missing_input" | "inaccessible_output" | "shipped_intermediate";
    path: string | null;
    columns: string[];
    detail: string;
  }[];
}
export interface EntrypointSpec {
  id: string;
  path: string;
  working_dir: string;
  runner: RunnerKind;
  args: string[];
  depends_on: string[];
  produces_targets: string[];
  required: boolean;
  enabled: boolean;
  ported_from?: string | null;
  port_rationale?: string | null;
  port_approved_by?: string | null;
  port_approved_at?: string | null;
  port_sha256?: string | null;
  port_source_sha256?: string | null;
}
export interface PortApproval {
  expected_port_sha256: string;
  expected_source_sha256: string;
  attested_by: string;
}
export interface ReversedContrast {
  code_label: string;
  paper_wording: string;
  statistic: "estimate" | "t" | "z" | "lower" | "upper";
}
export interface ExtractionMapping {
  reversed_contrast?: ReversedContrast | null;
  undirected_difference?: { paper_wording: string } | null;
  target_id: string;
  entrypoint: string;
  artifact_relpath: string;
  kind: ExtractionKind;
  selector: Record<string, unknown>;
  unit: "%" | "proportion" | null;
  specification_status: "same" | "different";
  specification_note: string | null;
  uses_shipped_intermediate: boolean;
  author: "human" | "llm";
  outputs_seen: boolean;
  confirmed_by: string | null;
  confirmed_at: string | null;
  target_freeze_sha256: string | null;
  mapping_fingerprint: string | null;
}
export interface Blocker {
  code: BlockerCode;
  detail: string;
  entrypoint: string | null;
  target_ids: string[];
  origin: "backend" | "declared" | "assistant";
  accepted_by?: string | null;
  accepted_at?: string | null;
}
export interface OriginalCodeSpec {
  schema_version: "1.7";
  author_root: string;
  staged_paths: Record<string, string>;
  source_bundle: SourceBundle;
  entrypoints: EntrypointSpec[];
  quarantine_preexisting: string[];
  preparation?: Record<string, {
    added_dependencies: string[];
    quarantined: string[];
    supplied_to: string[];
    failed_run?: string | null;
  }>;
  mappings: ExtractionMapping[];
  blockers: Blocker[];
  suggested_blockers?: Blocker[];
  allow_localhost: boolean;
}
export interface ResultsSchema {
  schema_version: "1.1";
  paper: { doi: string | null; title: string | null; identifier: Identifier | null; identifiers: Record<string, string> };
  results: Target[];
  bundles: TargetBundle[];
  target_set_sha256: string | null;
  disabled_targets?: string[];
}

export interface DiscoveryReport {
  author_root_candidates: string[];
  executable_entrypoints: EntrypointSpec[];
  metadata_code_files: string[];
  unsupported_language_files: string[];
  dependency_edges: {
    source_file: string;
    target_expr: string;
    resolved_path: string | null;
    kind: "script" | "data" | "output";
    confidence: "resolved" | "ambiguous" | "unresolved";
    candidates: string[];
  }[];
  preexisting_outputs: string[];
  detected_libraries: Record<string, string[]>;
  installed_libraries: Record<string, string[]>;
  missing_libraries: Record<string, string[]>;
  runtimes: { name: string; available: boolean; path: string | null }[];
  renv_lock_detected: boolean;
  hazards: {
    rule: string;
    severity: "warning" | "info";
    file: string | null;
    line: number | null;
    message: string;
    suggestion: string | null;
  }[];
  suggested_blockers: Blocker[];
  bundle_fingerprint: string;
}

export type PatchCategory = "path_portability" | "encoding" | "non_interactive" | "output_dir_creation" |
  "dependency_compat" | "bugfix" | "seed_added" | "estimator_change" | "data_filter_change" | "dependency_substitution";
export interface LineEdit {
  start_line: number;
  end_line: number;
  expected_lines: string[];
  replacement_lines: string[];
}
export interface RepairCreate {
  target_file: string;
  edits: LineEdit[];
  category: PatchCategory;
  rationale: string;
  output_changing?: boolean | null;
  working_dir?: string;
  target_input_resource?: string | null;
}
export interface RepairPatch extends Required<RepairCreate> {
  id: string;
  output_changing: boolean;
  file_sha256: string;
  bundle_fingerprint: string;
  target_input_sha256: string | null;
  resulting_sha256: string;
  plan_fingerprint: string;
  composed_plan_fingerprint: string | null;
  status: "proposed" | "approved" | "rejected" | "superseded";
  attested_by: string | null;
  attested_at: string | null;
  created_at: string;
}
export interface RepairsFile {
  schema_version: "1.0";
  patches: RepairPatch[];
  last_patch: number;
}
export interface RepairApproval {
  expected_plan_fingerprint: string;
  expected_composed_plan_fingerprint: string;
  attested_by: string;
}

export interface AttestationCreate {
  verdict: "match" | "mismatch";
  attested_by: string;
  note?: string;
  expected_attempt_job_id: string;
  expected_reproduced_figure_sha256: string;
  /** null: there was no crop, the person compared with the paper. */
  expected_original_figure_sha256: string | null;
}
export interface FigureAttestation {
  target_id: string;
  attempt_job_id: string;
  original_figure_sha256: string | null;
  reproduced_figure_sha256: string;
  verdict: AttestationCreate["verdict"];
  attested_by: string;
  attested_at: string;
  note: string;
}
export type ClaimStatus = "verified" | "verified_within_rounding" | "different_specification" | "unverifiable_blocked" | "failed_verification";
export type ClaimCounts = Record<ClaimStatus, number>;
export type PackageStatus = "reproduced_original" | "reproduced_with_technical_adaptations" | "reproduced_with_translation" | "reproduced_with_approved_changes" |
  "reproduced_with_translation_and_approved_changes" | "partial_reproduction" |
  "blocked" | "failed_reproduction" | "inconclusive" | "stale_or_invalid";
export type Judgement = "Judged by AI" | "Judged by a person";
export interface ClaimVerdict {
  judged_by?: Judgement | null;
  repeat_note?: string | null;
  target_id: string;
  external_id: string | null;
  type: ResultType;
  status: ClaimStatus;
  reason: string;
  match_basis: "exact" | "rounded" | "tie" | "bound_satisfied" | "categorical_exact" | "categorical_predicate" | "figure_attested" | null;
  bound_satisfied: boolean;
  provenance: ProvenanceClass | null;
  entrypoint: string | null;
  artifact_relpath: string | null;
  artifact_sha256: string | null;
  copied_from_workspace: boolean;
  blocker_code: string | null;
  observed_raw: string | null;
  deviation: number | null;
  derivation?: string | null;
  suggested_blocker?: BlockerCode | null;
  figure_attestation: FigureAttestation | null;
}
export interface PackageVerdict {
  schema_version: "2.2";
  policy: "reprocrowd-verdict/4";
  judged_by?: Judgement | null;
  run_complete: boolean;
  required_scripts: number;
  failed_required_scripts: number;
  ai_blockers: Blocker[];
  track: "original_code";
  package_status: PackageStatus;
  reason: string;
  basis: {
    policy: "reprocrowd-verdict/4";
    compare_policy: string;
    results_schema_sha256: string | null;
    target_set_sha256: string | null;
    original_code_sha256: string | null;
    attempt_job_id: string | null;
    results_sha256: string | null;
    attestations_sha256: string | null;
    created_at: string;
  };
  total_targets: number;
  disabled_targets: string[];
  counts: ClaimCounts;
  figures_pending_visual: number;
  provenance_counts: Record<string, number>;
  blockers: Blocker[];
  suggested_blockers?: Blocker[];
  confined: boolean | null;
  claim_determinism_status: string | null;
  claims: ClaimVerdict[];
}
export interface ArchiveInfo {
  path: string; bytes: number; sha256: string; created_at: string; manifest_sha256: string; files: number;
  source_manifest_sha256?: string | null;
  paper_access?: "open" | "closed" | null;
  pdf_status?: "annotated" | "no_licensed_pdf" | "pdf_unavailable" | null;
  annotated_passages?: number | null;
}
export interface CropOutcome { target: string; ok: boolean; path?: string | null; page?: number | null; method?: "published" | "crop" | "page" | null; note?: string | null; error?: string | null; code?: string | null }
export interface FigureOriginal { target: string; path: string; method: "published" | "crop" | "page"; page?: number | null; source?: string | null }
/** A printed number: a number target, or one number in a table target's cell (`key`: T001, T006[3,1], T006[3,1]#1). */
export interface LinkedNumber { key: string; target: string; row?: number | null; col?: number | null; part: number; printed: string; comparator?: string | null; description: string; place: string }
export interface LinkedGroup { members: LinkedNumber[]; quantity?: string | null; by_person: boolean; agreement: "same" | "rounded" | "conflict"; conflicts: [string, string][] }
/** Which numbers report the same result. No comparison depends on it. */
export interface SameResults {
  linked: LinkedGroup[]; unsure: LinkedGroup[]; separated: [string, string][]; stale: boolean; changed_targets: string[]; numbers: number;
  search?: { call: string; model: string; recipe: string; found_at: string } | null;
}
/** A passage that a main claim quotes, and where it is. */
export interface ClaimPassage extends Ref { text: string; place: string }
/** A target or table cell behind a main claim. `through`: the claim names that number, and this one is linked as the same result. */
export interface ClaimEstimate { key: string; target: string; row?: number | null; col?: number | null; printed: string; description: string; place: string; through?: string | null }
export interface MainClaim { id: string; quotes: ClaimPassage[]; direct: ClaimEstimate[]; context: ClaimEstimate[]; not_extracted: ClaimPassage[]; by_person: boolean; corrected: boolean }
/** The paper's main claims. No comparison depends on them. */
export interface MainClaims {
  claims: MainClaim[]; removed: { id: string; quotes: ClaimPassage[] }[]; stale: boolean; changed_targets: string[];
  search?: { call: string; model: string; recipe: string; found_at: string } | null;
}
export type SettingLabel = "unspecified" | "assumed" | "unambiguous";
export type SettingAspect = "sample" | "missing_data" | "coding" | "groups" | "measure" | "test" | "interval" | "model" | "multiple_testing" | "other";
/** An `# ASSUMPTION:` comment in the current code. */
export interface SettingAssumption { text: string; path: string; line: number; action?: string | null }
/** One decision that whoever codes a step has to make. */
export interface StepSettingBase {
  id: string; actions: string[]; aspect: SettingAspect; question: string; stated?: { ref: Ref; quote: string } | null; detail?: string | null;
  options: string[]; targets: string[]; value?: string | null; chosen_by?: "person" | "data" | "agent" | null;
}
export interface StepSetting extends StepSettingBase { label: SettingLabel; reviewed: boolean; changed_steps: string[]; assumptions: SettingAssumption[] }
/** How well the paper specifies each step. No comparison depends on it. */
export interface StepSettings {
  settings: StepSetting[]; removed: StepSettingBase[]; steps: Record<string, SettingLabel>; unpredicted: SettingAssumption[]; stale: boolean; changed_steps: string[];
  search?: { call: string; model: string; recipe: string; found_at: string } | null;
}
/** A model's advice on a figure; it never decides a match. */
export interface FigureComparison {
  target: string; judgement: "looks_same" | "differs" | "cannot_tell"; differences: string[]; confidence: "low" | "medium" | "high"; summary: string;
  original_sha256: string; reproduced_sha256: string; call: string; model: string; compared_at: string; stale: boolean;
}
export interface FigureComparisons { figures: FigureComparison[]; skipped: { target: string; reason: string }[] }
export interface CoordinateReport { fulltext: string; format: string; has_coordinates: boolean; figures: number; tables: number; pdf: string | null; pdf_match: "verified" | "provenance" | "mismatch" | "unknown" | null }
export interface ZenodoDeposit {
  id: string;
  server: string;
  sandbox: boolean;
  deposition_id: number;
  status: "draft" | "published" | "discarded" | "gone";
  title: string;
  doi: string | null;
  url: string;
  file: string;
  sha256: string;
  archive_sha256: string;
  /** @deprecated Historical assessment hash in a legacy deposit. */
  interpretation_sha256: string | null;
  exclude: ("paper" | "inputs")[];
  excluded: string[];
  community: string | null;
  creators: { name: string; orcid?: string | null; affiliation?: string | null }[];
  /** Who took responsibility for publishing (set when published). identity "supplied": entered by them, not confirmed by ORCID sign-in. */
  submitter?: { name: string; orcid: string; identity: "supplied" } | null;
  /** The submitter's declaration for a paper from a local file, as it stood when the files were uploaded. */
  paper_sharing?: import("./api").PaperSharing | null;
  note: string;
  created_at: string;
  published_at: string | null;
  checked_at: string | null;
}

export interface GithubPilot {
  id: string;
  repo: string;
  reproduction_id: string;
  run_key: string;
  version: number | null;
  /** partial: a step failed; submitted: waiting for the pilots repository to copy the files; published: copied */
  status: "partial" | "submitted" | "published";
  tag: string;
  issue_number: number | null;
  issue_url: string | null;
  files_repo: string;
  files_url: string | null;
  release_url: string | null;
  comment_url: string | null;
  archive_sha256: string;
  exclude: ("paper" | "inputs")[];
  excluded: string[];
  assets: { name: string; bytes: number; sha256: string; url: string | null }[];
  synthetic: boolean;
  note: string;
  error: string | null;
  created_at: string;
  published_at: string | null;
}

// The automated workflow (GET/POST/DELETE …/automation; backend/src/reprocrowd/automation.py).
export type AutomationMode = "full" | "review_targets" | "extraction";
export type AutomationStage = "prerequisites" | "passages" | "targets" | "same_results" | "main_claims" | "snapshot" | "review" | "actions" | "script" | "codegen" | "correction" | "revision" | "setup" | "mappings" | "consent" | "dependencies" | "run" | "report" | "figures" | "done";
export type AutomationStatus = "running" | "paused" | "completed" | "failed" | "cancelled" | "interrupted";
export type AutomationPlace = "inputs" | "targets" | "actions" | "script" | "codegen" | "original_code" | "run" | "report" | "settings";
export interface AutomationProblem { code: string; detail: string; data: Record<string, unknown>; place: AutomationPlace | null; hint: string | null }
export interface AutomationOutcome {
  extraction_snapshot: number | null; extraction_sha256: string | null; target_count: number | null;
  report: string | null; run_job: string | null; run_status: string | null; matched: number | null; reproduced: string | null;
  judged_by: Judgement | null; headline: string | null;
  package_status: string | null; claim_counts: Record<string, number> | null; figures_pending: string[];
  unmapped: string[]; not_extracted: { target_id: string; entrypoint: string | null; artifact_relpath: string | null }[]; hint: string | null;
}
export interface AutomationOptions {
  max_revisions?: number;
  extraction?: string | null;
  template?: string | null;
  actions_recipe?: string | null;
  targets_recipe?: string | null;
  select_passages?: boolean;
  link_same_results?: boolean;
  find_step_settings?: boolean;
  find_main_claims?: boolean;
  compare_figures?: boolean;
  llm_profile?: string | null;
  llm_model?: string | null;
  agent_profile?: string | null;
  agent_model?: string | null;
}
export interface AutomationState {
  schema_version: "12";
  revision_jobs: string[];
  installed_packages: Record<string, Record<string, string>>;
  mode: AutomationMode;
  status: AutomationStatus;
  stage: AutomationStage;
  track: PackageTrack | null;
  options: AutomationOptions;
  job: string | null;
  jobs: Record<string, string>;
  review_resumed_at: string | null;
  problem: AutomationProblem | null;
  outcome: AutomationOutcome | null;
  warnings: string[];
  cancel_requested: boolean;
  started_at: string;
  updated_at: string;
}
export interface AutomationRequest extends AutomationOptions {
  action: "start" | "resume";
  mode?: AutomationMode;
  allow_execution?: boolean;
  expected_started_at?: string | null;
  expected_updated_at?: string | null;
}

export interface ExtractionStatus {
  package_id: string;
  path: string;
  status: "not_started" | "running" | "completed" | "stale" | "failed" | "paused" | "cancelled" | "interrupted";
  stage?: string | null;
  detail: string;
  target_count: number;
  bundle_count: number;
  same_result_groups: number;
  main_claims_count: number;
}
export interface ExtractionSnapshotRef {
  schema_version: "1.0";
  source_package: string;
  snapshot_number: number;
  snapshot_sha256: string;
  taken_at: string;
  applied_at: string;
  document_hashes: Record<string, string>;
  has_person_edits: boolean;
}
/** What goes along with a change that was allowed, as its query. `breaking`: it puts the checks that use the extraction out of date,
 * and the person agreed to that. */
export type Go = { breaking?: true };
/** What was made with a task's AI settings. */
export type AiSection = "extraction" | "computational" | "recreation" | "descriptive" | "interpretation";
/** One set of AI settings for a paper and all its checks. They follow the app default until something runs. */
export interface AiSettings {
  started: boolean;
  tasks: Record<Task, {
    choice: { profile: string; model: string; effort: string } | null;
    /** default: follows the app default; chosen: picked before the first run; fixed: since the first run. */
    source: "default" | "chosen" | "fixed";
    problem: string | null;
    /** Made with this choice, so another one puts it out of date. */
    used_by: AiSection[];
    /** Made with another choice. */
    outdated: AiSection[];
  }>;
  outdated: AiSection[];
}
/** How a check stands to the extraction that all checks of its paper share. */
export interface SharedExtraction {
  /** The extraction's package; null when this package keeps its own targets. */
  extraction: string | null;
  /** null for the extraction itself. own: targets from before the extraction was shared; outdated: it changed since the check used it; unavailable: the declared extraction is missing, unregistered, or unreadable. */
  use: "own" | "unused" | "current" | "outdated" | "unavailable" | null;
  /** The check took a change of the extraction and hasn't run with it yet. */
  rerun: boolean;
  target_count: number;
  /** The checks that a change to the extraction makes out of date. */
  used_by: Check[];
}
export interface ExtractionArchiveInfo {
  path: string;
  bytes: number;
  sha256: string;
  manifest_sha256: string;
  created_at: string;
  files: number;
  target_count: number;
  target_set_sha256: string;
  has_analysis_plan: boolean;
  plan_step_count: number;
  paper_access: "open" | "closed";
  pdf_status: "annotated" | "no_licensed_pdf" | "pdf_unavailable";
  annotated_passages: number;
}
export interface SourceText { extraction: string; sha256: string; cited: boolean }
export interface ExtractionCallSummary { run: string; call: string; recipe: string | null; model: string; shown?: Record<string, unknown> | null }
export interface PaperExtraction {
  sha256: string;
  texts: SourceText[];
  targets: Target[];
  bundles: TargetBundle[];
  origins: unknown[];
  calls: ExtractionCallSummary[];
  same_results: SameResults;
  main_claims: MainClaims;
}
export interface ExtractionRun { result: PaperExtraction; warnings: string[] }

export type Check = "computational" | "descriptive" | "recreation";
export interface NewPaper { folder: string; path?: string; doi?: string; startsOver?: string }
export interface Paper {
  fresh_tracks?: PackageTrack[];
  extraction_folder?: string | null;
  extraction?: ExtractionStatus | null;
  title?: string | null;
  folders: Partial<Record<PackageTrack, string>>;
  scripts: number;
  data_files: number;
  path: string;
  /** The checks of interest: none yet in a new paper; null when the saved choices can't be read. */
  selected: Check[] | null;
  packages: Record<PackageTrack, { id: string; path: string; report: string | null } | null>;
  checks: Record<Check, {
    status: "in_progress" | "skipped" | "blocked" | "ready" | "running" | "paused" | "failed" | "interrupted" | "cancelled" | "stale" | "completed";
    detail: string;
    needs_scripts: boolean;
    coverage?: string | null;
    badge?: { level: "earned" | "partial" | "not_earned" | "not_assessed"; line: string; machine: boolean } | null;
    evidence?: string | null;
    attempts?: string | null;
  }>;
}

export type ProvenanceMode = "pure_ai" | "edited_ai" | "custom";
export type ProvenanceComponent = "inputs" | "extraction" | "code" | "run" | "report";
export type EditReason = "changed_by_person" | "rerun_by_person" | "inputs_changed" | "changed_outside_app" | "copied_edits" | "review_requested";
export type Sha256Digest = `sha256:${string}`;

export interface ComponentProvenance {
  component: ProvenanceComponent;
  status: ProvenanceMode | "not_run";
  edited_at: string | null;
  reasons: EditReason[];
  changed_files: string[];
  event_ids: string[];
}

export interface PureAiBaseline {
  id: string;
  captured_at: string;
  automation_id: string | null;
  event_seq: number;
  files: { path: string; sha256: Sha256Digest; blob: Sha256Digest; component: ProvenanceComponent }[];
  input_hashes: Record<string, Sha256Digest>;
}

export interface PackageProvenance {
  schema_version: "1.0";
  mode: ProvenanceMode;
  started_at: string | null;
  baseline: PureAiBaseline | null;
  edited_at: string | null;
  reasons: EditReason[];
  components: Record<ProvenanceComponent, ComponentProvenance>;
  can_restore_baseline: boolean;
  restore_blockers: string[];
}

export interface HistoryEvent {
  schema_version: "1.0";
  seq: number;
  id: string;
  at: string;
  actor: "person" | "model" | "agent" | "automation" | "app" | "external";
  action: string;
  component: ProvenanceComponent | "package" | "assessment" | "publication";
  job_id: string | null;
  llm_call_id: string | null;
  automation_id: string | null;
  files: {
    path: string;
    before_sha256: Sha256Digest | null;
    after_sha256: Sha256Digest | null;
    before_blob: Sha256Digest | null;
    after_blob: Sha256Digest | null;
  }[];
  detail: string | null;
}

export interface HistoryList { events: HistoryEvent[]; total: number }

export interface BaselineDiff {
  baseline_id: string;
  captured_at: string;
  added: string[];
  modified: string[];
  deleted: string[];
  input_mismatches: string[];
  by_component: Partial<Record<ProvenanceComponent, string[]>>;
  events_since_baseline: HistoryEvent[];
  can_restore_baseline: boolean;
  restore_blockers: string[];
}
