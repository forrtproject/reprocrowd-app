"""Request and response bodies of the HTTP API (stored-file schemas are in reprocrowd.schemas)."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, SecretStr, create_model, model_validator

from .. import deps, extraction_stage
from ..package import Track
from ..activity import PackageActivity
from ..versions import PackageVersion
from ..schemas.ai_settings import Task
from ..schemas.badges import BadgeKind
from ..schemas.attempts import AttemptsFile, AttemptsSummary, RevisionChange
from ..schemas.common import Identifier, Model
from ..schemas.comparison import TableCellCounts
from ..schemas.curation import Action, ActionFields, Comparator, Ref, Target, TargetFields, TargetType
from ..schemas.descriptive import Descriptive
from ..schemas.interpretation import Interpretation, InterpretationAudience
from ..schemas.manifest import RESOURCE_NAME, DocumentRole
from ..schemas.jobs import Job, TodoStatus
from ..schemas.step_settings import Aspect, StatedIn
from ..schemas.manifest import DoiCheck, PaperSharing, PaperSource, Resource, Role, Submitter, ZenodoCreator
from ..schemas.original_code import SHA256, ClaimStatus, ExtractionMapping, Judgement, LineEdit, OriginalCodeSpec, PackageStatus, PackageVerdict, PatchCategory


class Req(Model):
    """Base of request bodies: unknown fields are rejected."""


# ---------- service ----------


class Health(BaseModel):
    status: Literal["ok"] = "ok"
    version: str = Field(description="the backend's release")
    api_version: int = Field(description="the API's compatibility version: raised when a client written for an earlier one would fail")


class LlmProfileView(BaseModel):
    available: bool = False
    name: str
    default: bool
    argv: list[str] = Field(description="read-only: configured in the service, never set by callers")
    model: str
    effort: str
    timeout_s: int
    output: str = Field(description="how stdout is read (text, claude-json, opencode-json, codex-json, agy-stream-json); whether the profile takes a chosen model")


class AiChoiceRequest(Req):
    profile: str | None = Field(default=None, description="an agent profile for coding, else an LLM profile; default: the one the task has now")
    model: str | None = Field(default=None, description="override the profile's model")


class AiSettingsPatch(Req):
    tasks: dict[Task, AiChoiceRequest | None] = Field(min_length=1, description="only the tasks to change; null: the service's default")


class PromptPreview(BaseModel):
    """What a call would send. Nothing was run or stored."""

    available: bool = False
    output_protocol: str = "text"
    exec_restriction: str = "not_applicable"
    timeout_s: int = 1800
    structured_output: bool = False
    prompt: str = Field(description="the full prompt, as it would go to the command's stdin")
    argv: list[str] = Field(description="the exact command line")
    profile: str = Field(description="the profile used: the requested one, or the default")
    model: str
    effort: str
    output_schema: str | None = Field(default=None, description="JSON Schema the CLI is told to constrain its output to, if the profile supports that")
    env: dict[str, str] = Field(default_factory=dict, description="environment variables added for this run (e.g. a no-analysis permission setting); "
                                                                 "never credentials")


class RunningJob(BaseModel):
    """A job running now, and the package it runs in."""

    package: str = Field(description="package id")
    job: Job


class RunningWork(BaseModel):
    """Something running now, and the package it runs in."""

    package: str = Field(description="package id")
    kind: str = Field(description="`automation` (Full AI), `extraction`, or the type of a job")


class RecipeView(BaseModel):
    name: str
    task: str
    description: str
    default: bool
    prompt: str
    schema_name: str
    schema_text: str
    adapter_name: str
    adapter_source: str
    derived_from: str | None
    digest: str


class TemplateView(BaseModel):
    id: str
    label: str
    language: str
    command: str
    master: str
    usable: bool = Field(description="whether this computer has the program that runs it")
    automatic: bool = Field(description="whether the automated workflow uses it when no template is chosen")


# ---------- packages ----------


class PackageCreate(Req):
    track: Track | None = "recreation"
    path: str = Field(description="folder on the service's machine; created if missing, must be empty")
    identifier: str | None = Field(default=None, description="DOI, OpenAlex id (W…), pmid:…, or pmcid:…")
    fetch_metadata: bool = Field(default=False, description="query OpenAlex with the identifier right away")
    adopt: bool = Field(default=False, description="register a folder that already contains a package")
    starts_over: str | None = Field(default=None, description="id of an earlier reproduction of the same paper, at any version: the new "
                                    "package names it in `related` and carries nothing over from it")

    @model_validator(mode="after")
    def _new(self):
        if self.adopt and self.starts_over is not None:
            raise ValueError("starts_over is for a new package; an adopted one stays as it is")
        return self


class PaperChecks(Req):
    path: str
    checks: list[BadgeKind] = Field(min_length=1)


class PaperCreate(Req):
    checks: list[BadgeKind] | None = Field(default=None, description="The checks of interest; [] chooses none yet (the app adds them on the "
                                                                       "paper's page). Omit to select computational and recreation. Selection starts no work.")
    starts_over: str | None = None
    path: str = Field(description="reproduction folder on the service's machine; created if missing, must be empty")
    identifier: str | None = Field(default=None, description="DOI, OpenAlex id (W…), pmid:…, or pmcid:…, recorded in paper.json and all three packages")
    fetch_metadata: bool = Field(default=False, description="query OpenAlex with the identifier right away, for all three packages")


class PackageSummary(BaseModel):
    paper_path: str | None = None
    track: Literal["recreation", "original_code"] | None = None
    id: str
    path: str
    title: str | None
    identifier: Identifier | None
    identifiers: dict[str, str]
    metadata_fetched_at: datetime | None
    resources: dict[str, int] = Field(description="number of resources per kind")
    activity: PackageActivity | None = Field(default=None, description="where the package stands (last run, comparison, verdict, report, deposit); in the package list only")
    version: PackageVersion = Field(description="whether this backend can work with the versions of the package's files: writable, "
                                        "read_only (shown, never changed), unsupported or newer (refused by every other endpoint)")


class MetadataRequest(Req):
    identifier: str | None = Field(default=None, description="defaults to the package's identifier")


class MetadataSummary(BaseModel):
    title: str | None
    publication_year: int | None
    authors: list[str | None]
    venue: str | None
    identifiers: dict[str, str]
    open_access: bool | None


# ---------- full texts and extractions ----------


class FulltextFromPath(Req):
    path: str = Field(description="local file (pdf, TEI/JATS XML, Docling JSON) on the service's machine")
    name: str | None = Field(default=None, description="resource name; default ft-<file stem>-<format>")
    document_role: DocumentRole | None = Field(default=None, description="what the document is (the main article, a supplement, ...); "
                                                                         "null: not stated")


class DetectDoiRequest(Req):
    path: str = Field(description="local paper file (PDF, DOCX, Markdown) on the service's machine")


class DetectDoiResponse(BaseModel):
    doi: str | None = Field(default=None, description="canonical DOI if one was found in the file's metadata or inspected text")
    source: Literal["pdf_metadata", "text"] | None = Field(default=None, description="where the DOI was found")


class FulltextFromCandidate(Req):
    candidate: str = Field(description="id from GET …/fulltexts/candidates")
    name: str | None = None
    document_role: DocumentRole | None = Field(default=None, description="what the document is; null: not stated")


class FulltextFromConversion(Req):
    source: str = Field(description="PDF full text to convert")
    converter: str = Field(description="converter name from GET /converters (grobid → TEI, docling → Docling JSON)")
    name: str | None = None
    document_role: DocumentRole | None = Field(default=None, description="what the document is; default: the source's role")


FulltextCreate = Union[FulltextFromPath, FulltextFromCandidate, FulltextFromConversion]


class SiblingTextCopyRequest(Req):
    fulltexts: list[str] | None = Field(default=None, description="specific fulltext resource names to copy from the paper extraction package or sibling track (default: all)")
    extractions: bool = Field(default=True, description="also copy parsed extractions of the copied fulltexts without re-parsing")


class SiblingTextCopy(BaseModel):
    fulltexts: list[Resource]
    extractions: list[Resource]


class ConverterView(BaseModel):
    name: str
    configured: bool
    available: bool = Field(description="set up to run (not probed): docling, its command and the absolute paths in its command line "
                                        "exist; grobid, a URL is set")
    output: str
    detail: str


class CandidateView(BaseModel):
    id: str
    label: str
    url: str
    format: str
    filename: str
    openalex_auth: bool


class CandidateList(BaseModel):
    candidates: list[CandidateView]
    notes: list[str]


class ExtractionParse(Req):
    method: Literal["parse"]
    fulltext: str = Field(description="full-text resource (tei, jats or docling)")
    name: str | None = Field(default=None, pattern=RESOURCE_NAME, description="ignored by PUT (the name is in the path)")


class ExtractionReconcile(Req):
    method: Literal["reconcile"]
    sources: list[str] = Field(min_length=1, description="full-text resources the LLM reads")
    prompt: str | None = Field(default=None, description="custom prompt template; placeholders $files, $schema, $instructions. Omit for the default")
    instructions: str = Field(default="", description="extra instructions added to the prompt")
    profile: str | None = Field(default=None, description="LLM profile name; default from the service config")
    model: str | None = Field(default=None, description="override the profile's model, e.g. a model chosen from the CLI's available ones")
    name: str | None = Field(default=None, pattern=RESOURCE_NAME)


ExtractionCreate = Annotated[Union[ExtractionParse, ExtractionReconcile], Field(discriminator="method")]


# ---------- inputs ----------


class InputCreate(Req):
    path: str = Field(description="local file on the service's machine; zip archives are unpacked")
    role: Role | None = Field(default=None, description="default: guessed from the file extension")
    note: str = ""
    unpack: bool = Field(default=True, description="unpack zip archives into inputs/<stem>/")


class FulltextUploadForm(Req):
    """multipart/form-data fields of an upload (the file is the `file` part)."""

    name: str | None = None
    document_role: DocumentRole | None = Field(default=None, description="what the document is; null: not stated")


class FulltextPatch(Req):
    """JSON merge patch (RFC 7396)."""

    document_role: DocumentRole | None = Field(default=None, description="what the document is (article, supplement, codebook, "
                                                                         "preregistration, other); null clears it")


class InputUploadForm(Req):
    """multipart/form-data fields of an upload (the file is the `file` part)."""

    role: Role | None = None
    note: str = ""
    unpack: bool = True


class InputPatch(Req):
    """JSON merge patch (RFC 7396)."""

    role: Role | None = None
    note: str | None = None
    used: bool | None = None


class InputsDelete(Req):
    """Delete several inputs at once, all or nothing."""

    which: Literal["all", "unused"] = Field(description="all: every input. unused: the files marked unused (used: false), and the "
                                                        "archives none of whose members is used; partly used archives stay")


class InputsDeleted(BaseModel):
    deleted: list[str] = Field(description="names of the resources deleted (archives with their members)")


class AcquireCreate(Req):
    """Detect data/code repository links in a manuscript and fetch them as inputs."""

    fulltext: str | None = Field(default=None, description="resource name of the full text to scan; default: the first full text")
    role: Role | None = Field(default=None, description="default role for fetched files; default: guessed per file")
    note: str = ""
    unpack: bool = Field(default=True, description="unpack zip archives into inputs/<stem>/")
    repos: list[str] | None = Field(default=None, description="restrict detection to these repositories (zenodo, github, gitlab, osf, figshare)")
    selected: list[str] | None = Field(default=None, description="only fetch these files, by their key (repo:source:path); omit to fetch everything")
    commits: dict[str, Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]] | None = Field(
        default=None, description="git links: the commit to fetch per link, keyed repo:source, as the preview reported it, so the download "
                                  "matches what was shown even if the branch moved since; omit to fetch each ref's current commit")


class AcquireFile(BaseModel):
    """One file an acquire run would download, with its size (before anything is fetched)."""

    repo: str
    id: str
    source: str = Field(description="what the link points to: the id, or id/tree/<ref>[/<subtree>] for a branch, tag, commit or folder "
                                    "of a git repository (id/tag/<tag> for a release link, id/commit/<sha> for a commit link, id/<path> "
                                    "for a link the app can't fetch); links to different branches or folders are different sources")
    path: str
    name: str
    size: int | None = Field(description="bytes, from the repository's metadata; null when the repository doesn't say (GitLab never does)")
    key: str = Field(description="stable selection key: repo:source:path")
    download_url: str
    present: bool = Field(default=False, description="already in the package: fetched before from the same repository record and "
                                                     "download URL, so acquire skips it (it is listed in `existing`)")
    commit: str | None = Field(default=None, description="git repositories: the commit the file would be taken from")
    saved_as: str = Field(default="", description="package path the file would be stored at if every listed file is chosen (see "
                                                  "`taken`); empty for files acquire skips")
    conflict: str = Field(default="", description="a file already in the package that holds the plain name; nothing is overwritten, "
                                                  "the new file is stored under `saved_as` instead")
    duplicate_of: str = Field(default="", description="key of the same download (same file at the same commit) listed under an earlier "
                                                      "link; it is fetched once and not counted twice")


class AcquirePreview(BaseModel):
    """What an acquire would download: the detected links, their files with sizes, and the total."""

    links: list[dict[str, Any]] = Field(description="detected repository links, with their repo, id, source, kind and label; git links "
                                                    "also with the ref, subtree and commit they resolved to")
    files: list[AcquireFile] = Field(description="the links' files, with their sizes; those already in the package have `present` set")
    total_bytes: int = Field(description="sum of the known sizes of every file that would be downloaded, i.e. not `present` or a duplicate")
    present_bytes: int = Field(default=0, description="sum of the sizes of the files already in the package, which acquire skips")
    unknown_size: int = Field(default=0, description="how many of the files that would be downloaded have an unknown size")
    limit_bytes: int = Field(description="the download limit, which applies to each link separately; files beyond it are skipped")
    warn_bytes: int = Field(default=0, description="downloads larger than this deserve a warning, and single files larger than this "
                                                   "start unchosen (warn_download_mb); 0: no warning")
    failures: list[dict[str, Any]] = Field(default_factory=list, description="per-link failures: repo, id, source, url, code, error")
    taken: list[str] = Field(default_factory=list, description="the package paths already used in inputs/: a file's `saved_as` assumes "
                                                               "every listed file is chosen, and these give the names of a smaller choice")


class AcquireResult(BaseModel):
    """Result of an acquire run: the links found and the resources added or already present."""

    links: list[dict[str, Any]] = Field(description="detected repository links, with their repo, id, source, kind and label; git links "
                                                    "also with the ref, subtree and commit they resolved to; links fetched from also with "
                                                    "the names of the resources they `added` and found `existing`")
    resources: list[Resource] = Field(description="input resources added")
    existing: list[Resource] = Field(default_factory=list, description="input resources skipped because the same repository file is already present")
    failures: list[dict[str, Any]] = Field(default_factory=list, description="what could not be fetched: per link (repo, id, source, url, code, error) when the repository itself "
                                          "couldn't be read, or per file (the same plus file and file_url) when one file couldn't be downloaded "
                                          "or was skipped; the link's other files are still added. code: acquire_too_large (skipped for the "
                                          "download limit, max_download_mb per link), acquire_not_found, acquire_ambiguous (a git link that could name "
                                          "several branches, tags or folders), acquire_unsupported (a git link to a release asset, archive or comparison), acquire_failed, unknown_repository "
                                          "or unexpected")


# ---------- targets and actions ----------


class Origin(BaseModel):
    source: Literal["manual", "llm"]
    run: str | None = None
    edited: bool | None = Field(default=None, description="LLM entries: the user changed fields")
    disabled: bool | None = None
    disabled_reason: str | None = Field(default=None, description="LLM entries: why the entry (or its whole run) was left out, if given")


class TargetView(BaseModel):
    item: Target
    origin: Origin


class BlindedTarget(Model):
    """A target without its reported value (expected, printed) or note. ``refs`` are ids; no passage text is included."""

    blinded: Literal[True]
    id: str
    external_id: str | None = None
    type: TargetType
    description: str
    comparator: Comparator | None = None
    decimals: int | None = None
    unit: str | None = None
    options: list[str] | None = Field(default=None, description="categorical: the answers the claim chooses among, sorted so that their order reveals nothing")
    refs: list[Ref]
    unreferenced: bool = False


class BlindedTargetView(BaseModel):
    item: BlindedTarget
    origin: Origin


class TargetsImport(Req):
    source_namespace: str = Field(default="", pattern=r"^[A-Za-z0-9._/-]*$", description="where the ids come from; stored as a prefix of external_id (namespace:id), so two sources may use the same ids")
    items: list[TargetFields] = Field(min_length=1, description="targets, each with an external_id")


class TargetsImported(BaseModel):
    imported: int = Field(description="targets added; items imported before with the same content are not added again")
    id_map: dict[str, str] = Field(description="external_id as sent → target id in this package")


# ---------- original code (Track A) ----------


class RepairCreate(Req):
    target_file: str = Field(description="package-relative path of the author's code file")
    edits: list[LineEdit] = Field(min_length=1)
    category: PatchCategory
    output_changing: bool | None = Field(default=None, description="default: false for path_portability, encoding, non_interactive and output_dir_creation, true otherwise")
    working_dir: str = Field(default=".", description="folder of the staged workspace the script is run in")
    target_input_resource: str | None = Field(default=None, description="path_portability: name of the input the new path points to")
    rationale: str = Field(min_length=1)


class RepairApproval(Req):
    """The fingerprints as the person saw them; any drift is refused."""

    expected_plan_fingerprint: str
    expected_composed_plan_fingerprint: str
    attested_by: str = Field(min_length=1, description="who takes responsibility for the approval")


class MappingTarget(BaseModel):
    id: str
    type: TargetType
    description: str
    incompatible: bool


class MappingReview(BaseModel):
    """One consistent view for reviewing selectors without disclosing reported values."""

    spec: OriginalCodeSpec | None
    spec_sha256: str | None
    target_set_sha256: str | None
    targets: list[MappingTarget]


class MappingConfirmation(Req):
    """Confirm a stored selector without resubmitting its contents."""

    reviewer: str = Field(min_length=1)


class MappingUpdate(Req):
    """Change one mapping, preserving the other selectors exactly. A null mapping removes it."""

    expected_spec_sha256: str = Field(pattern=SHA256)
    expected_target_set_sha256: str = Field(pattern=SHA256)
    mapping: ExtractionMapping | MappingConfirmation | None


class PortApproval(Req):
    """The translation and the original as the person reviewed them; any other file is refused."""

    expected_port_sha256: str = Field(pattern=SHA256, description="the translation (ports/…)")
    expected_source_sha256: str = Field(pattern=SHA256, description="the author script it translates")
    attested_by: str = Field(min_length=1, description="who takes responsibility for the approval")


class BlockerAcceptance(Req):
    """Accept one of the assistant's suggested blockers, as reviewed in this configuration."""

    expected_spec_sha256: str = Field(pattern=SHA256, description="the hash of original_code.json the suggestion was reviewed in")
    accepted_by: str = Field(min_length=1, description="who takes responsibility for declaring the blocker")


class BlockerDismissal(Req):
    """Dismiss one of the assistant's suggested blockers, as reviewed in this configuration."""

    expected_spec_sha256: str = Field(pattern=SHA256, description="the hash of original_code.json the suggestion was reviewed in")


class VerdictReviewCreate(Req):
    reviewed_by: str = Field(pattern=r"\S", max_length=200)
    expected: PackageVerdict = Field(description="The exact Computational verdict the person reviewed, as returned by GET …/verdict")


class AttestationCreate(Req):
    verdict: Literal["match", "mismatch"]
    attested_by: str = Field(min_length=1, description="who compared the two figures")
    note: str = ""
    expected_attempt_job_id: str = Field(min_length=1, description="the run whose figure the person reviewed; a newer run is refused, even with identical bytes")
    expected_reproduced_figure_sha256: str = Field(pattern=SHA256, description="the reproduced figure as the person saw it; another one is refused")
    expected_original_figure_sha256: str | None = Field(pattern=SHA256, description="the original figure as the person saw it, or null when there "
                                                        "was none and they compared with the paper; required, and anything else is refused")


class ActionView(BaseModel):
    item: Action
    origin: Origin


class ScopeModel(Req):
    sections: list[str] = Field(default_factory=list, description="section ids (all their sentences, figures and tables)")
    items: list[str] = Field(default_factory=list, description="single sentence, figure or table ids")


class RunCreate(Req):
    extraction: str = Field(description="extraction whose ids the items will reference")
    scope: ScopeModel = Field(default_factory=ScopeModel, description="empty = the whole document")
    instructions: str = ""
    prompt: str | None = Field(default=None, description="custom prompt template; placeholders $document, $schema, $instructions (actions also $inputs, $targets)")
    profile: str | None = None
    model: str | None = Field(default=None, description="override the profile's model, e.g. a model chosen from the CLI's available ones")
    recipe: str | None = Field(default=None, description="name of a registered extraction recipe for this task, e.g. targets/inland-slate-thistle; "
                                                         "default the task's default. A custom prompt takes the place of its prompt")


class RunPatch(Req):
    disabled: bool
    disabled_reason: str | None = Field(default=None, max_length=500, description="why the run is left out (optional; only with disabled: true)")


class BundleWordingPatch(Req):
    description: str = Field(default="", min_length=1)
    kind: str | None = Field(default=None, min_length=1)
    measure: str | None = Field(default=None, min_length=1)
    method: str | None = Field(default=None, min_length=1)


def _patch_model(name: str, fields: type[BaseModel]) -> type[BaseModel]:
    """All fields of the item optional, plus ``disabled``: a JSON merge patch body."""
    defs: dict[str, Any] = {k: (Optional[f.annotation], None) for k, f in fields.model_fields.items()}
    defs["disabled"] = (Optional[bool], Field(default=None, description="LLM entries only: exclude from the effective list"))
    defs["disabled_reason"] = (Optional[str], Field(default=None, max_length=500, description="LLM entries only: why the entry is left out "
                                                                                                "(optional; shown under “What was not checked” in the report)"))
    return create_model(name, __config__=ConfigDict(extra="forbid"), __doc__="JSON merge patch (RFC 7396) of the item's fields.", **defs)


TargetPatch = _patch_model("TargetPatch", TargetFields)
ActionPatch = _patch_model("ActionPatch", ActionFields)


# ---------- scripts ----------


class ScriptRequest(Req):
    template: str = Field(description="template id from GET /templates")
    on_modified: Literal["refuse", "keep", "overwrite"] = Field(
        default="refuse", description="generated files edited since (e.g. implemented by the agent): refuse (409), keep them and regenerate "
                                      "the rest (e.g. exports after targets changed), or overwrite them")


class ScriptResult(BaseModel):
    created: bool
    template: str
    command: str
    master: str
    files: list[str] = Field(description="files written")
    kept: list[str] = Field(description="edited files left as they are (on_modified=keep)")


class ScriptState(BaseModel):
    template: str | None = Field(description="null: no master script yet")
    command: str | None
    master: str | None
    agent_prompt: str | None = Field(description="path of the suggested prompt for a coding agent")
    todo: TodoStatus | None = Field(description="actionable TODO(LLM): markers left (the explanatory header line is not counted)")
    files: list[Resource]


# ---------- jobs and files ----------


class AgentProfileView(BaseModel):
    available: bool = False
    exec_restriction: str = "unsupported"
    name: str
    default: bool
    argv: list[str] = Field(description="read-only: configured in the service; {tools} is filled from tools (+ exec_tools)")
    tools: list[str]
    exec_tools: list[str]
    no_exec_argv: list[str] = Field(default_factory=list, description="appended when the analysis must not run (allow_exec=false)")
    no_exec_env: dict[str, str] = Field(default_factory=dict, description="environment added when the analysis must not run")
    model: str
    effort: str
    timeout_s: int
    events: str


class CodegenJobCreate(Req):
    type: Literal["codegen"]
    profile: str | None = Field(default=None, description="agent profile; default from the service config")
    allow_exec: bool = Field(default=True, description="let the agent run the analysis (the profile's exec_tools)")
    instructions: str = Field(default="", description="added to the agent prompt")
    model: str | None = Field(default=None, description="override the profile's model, e.g. a model chosen from the CLI's available ones")
    blind: bool = Field(default=True, description=(
        "first attempt of a recreation: withhold the expected values from the agent (blinded files in jobs/blind/, OS file mask, "
        "search). false starts it without blinding, recorded as not_blinded. Revisions after the first attempt is frozen are never blinded"))


class RevisionCreate(Req):
    """Why an informed revision is made, and the basis of each change."""

    rationale: str | None = Field(default=None, max_length=8000, description="why this revision was made")
    changes: list[RevisionChange] = Field(default_factory=list)


class AttemptsView(BaseModel):
    record: AttemptsFile | None = Field(description="attempts.json; null before any coding-agent job or run")
    summary: AttemptsSummary | None
    stage: Literal["first", "revision"] = Field(description="what a coding agent started now would be")


class RunJobCreate(Req):
    """Run the package's configured reproduction."""

    type: Literal["run"]
    runs: Literal[1, 2] = Field(
        default=1,
        description="1 (default): single run. 2: repeat and compare for determinism (extracted claims for original_code, outputs for recreation).",
    )
    allow_unconfined: bool = Field(default=False, description="Allow an original-code run when OS sandbox enforcement is unavailable.")


class InstallDepsJobCreate(Req):
    """Install R and Python packages a package's scripts need (the authors' code, or a recreation's)."""

    type: Literal["install_deps"]
    r: list[str] = Field(default_factory=list, description="R package names (CRAN) or exact historical versions (CRAN Archive), e.g. car@3.1-2")
    r_forge: list[str] = Field(default_factory=list, description="R package names from the official R-Forge source repository")
    r_github: list[str] = Field(default_factory=list, description="R packages from GitHub, each pinned to the reviewed commit: owner/repo@<40-character commit SHA>; requires allow_github=true")
    allow_github: bool = Field(default=False, description="Explicit opt-in to install R packages from GitHub after reviewing the repository for untrusted code")
    python: list[str] = Field(default_factory=list, description="Python distributions (PyPI), each with at most one version condition, e.g. pandas or numpy==1.26.4")
    scope: Literal["isolated", "global"] | None = Field(default=None, description="isolated: the package's own library; global: the user's libraries; "
                                                                                   "default: dependency_install_scope of the service config")
    from_discovery: bool = Field(default=False, description="also install what the scripts need and isn't installed: in original code, what a scan of the inputs reports as missing; "
                                                         "in a recreation, what its scripts load and its install.R / requirements.txt declare (only read, never run)")

    @model_validator(mode="after")
    def _names(self):
        self.r, self.r_forge = deps.check_r_specs(self.r, self.r_forge)
        self.python = deps.check_names("python", self.python)
        self.r_github = deps.check_github_specs(self.r_github)
        if self.r_github and not self.allow_github:
            raise ValueError("r_github requires allow_github=true (review each GitHub repository for untrusted code before opting in)")
        if not (self.r or self.r_forge or self.r_github or self.python or self.from_discovery):
            raise ValueError("name at least one package, or set from_discovery")
        return self


class OriginalCodeAssistJobCreate(Req):
    """Let a coding agent look for what stops the authors' code from running, and propose repairs and translations."""

    type: Literal["original_code_assist"]
    profile: str | None = Field(default=None, description="agent profile; default from the service config")
    model: str | None = Field(default=None, description="override the profile's model")
    allow_install: bool = Field(default=False, description="let the agent run commands to install packages and look at what is installed (the profile's "
                                                           "exec_tools, outside the sandbox); false: it only reads and edits")
    instructions: str = Field(default="", description="added to the agent prompt")


class RunIsolationStatus(BaseModel):
    platform: str
    backend: Literal["macos_sandbox_exec", "linux_bwrap", "none"]
    available: bool
    active_on_platform: bool
    enforce_sandbox: bool
    probe_verified: bool
    detail: str
    residual_risks: list[str]
    dependency_install_scope: Literal["isolated", "global"] = Field(description="where install jobs put packages by default")


JobCreate = Annotated[Union[CodegenJobCreate, RunJobCreate, InstallDepsJobCreate, OriginalCodeAssistJobCreate], Field(discriminator="type")]
#: Jobs that send a prompt to an agent.
AgentJobCreate = Annotated[Union[CodegenJobCreate, OriginalCodeAssistJobCreate], Field(discriminator="type")]


class FileEntry(BaseModel):
    path: str
    size: int
    modified: float = Field(description="Unix time")
    resource: str | None = Field(description="resource name; null = not in the manifest yet (see :sync)")
    kind: str | None


class SyncReport(BaseModel):
    added: list[str]
    updated: list[str]
    removed: list[str]


# ---------- report and archive ----------


class ReportResult(BaseModel):
    matched: int = Field(description="targets that match, exactly or as a rounding match (summary.match + summary.rounding_match)")
    rounding_match: int = Field(description="those of the matched targets that are off by 1 in the last decimal (same as summary.rounding_match)")
    partial: int = Field(description="targets that are partial: at most `partial_units` units off in the last digit (same as summary.partial)")
    path: str
    comparison: str | None = Field(description="null: a blocked original-code package, which has no results to compare")
    summary: dict[str, int]
    reproduced: str = Field(description="Computational: reproduced out of checked results. Recreation: matches out of non-figure targets.")
    verdict: str | None = Field(default=None, description="original code: path of verdict.json")
    package_status: PackageStatus | None = Field(default=None, description="Computational verdict, independent of the comparison's settings")
    claim_counts: dict[ClaimStatus, int] | None = Field(default=None, description="original code: targets per verdict status, not comparison counts")
    judged_by: Judgement | None = None
    headline: str | None = None
    table_cells: TableCellCounts | None = Field(default=None, description="numeric table cells over all table targets (comparison)")
    interpretation: str | None = Field(default=None, description="path of interpretation.json if an opt-in interpretation exists and is current")
    interpretation_stale: bool = Field(default=False, description="true when an earlier interpretation.json exists but is out of date")
    descriptive: str | None = Field(default=None, description="path of descriptive.json if an opt-in Descriptive check exists and is current")
    descriptive_stale: bool = Field(default=False, description="true when an earlier descriptive.json exists but is out of date")
    attempts: AttemptsSummary | None = Field(default=None, description="recreation: the first attempt and the informed revisions (attempts.json)")


class LlmPassRequest(Req):
    """Shared request fields for opt-in LLM reporting passes (interpretation and descriptive checks)."""

    profile: str | None = Field(default=None, description="LLM profile name; default from the service config")
    model: str | None = Field(default=None, description="override the profile's model, e.g. a model chosen from the CLI's available ones")
    instructions: str = Field(default="", max_length=4000, description="extra instructions added to the prompt")


class InterpretationRequest(LlmPassRequest):
    """Parameters for the opt-in LLM-assisted interpretive reporting pass."""

    audience: InterpretationAudience | None = Field(default=None, description="Audience for the built-in prompt (default readers). Omit for a custom prompt.")
    prompt: str | None = Field(default=None, description="custom prompt template; placeholders $schema, $context, $instructions. Omit for the default")


class InterpretationView(BaseModel):
    """The stored opt-in interpretive assessment plus whether it still matches the available checks."""

    interpretation: Interpretation
    stale: bool = Field(default=False, description="true if the local or linked evidence changed since this interpretation")
    stale_reason: str | None = None


class InterpretationPrompt(BaseModel):
    """The prompt saved with the stored interpretive assessment: what was actually sent, not a preview from today's settings."""

    call_id: str = Field(description="the assessment's LLM call (llm-calls/<id>/, local only)")
    path: str = Field(description="package-relative path of the saved prompt")
    template: Literal["default", "custom"]
    instructions: str = Field(description="custom instructions included in the prompt; empty if none")
    profile: str
    model: str = Field(description='model passed to the CLI; runs without one are refused, so it is empty only in records made before that')
    effort: str
    argv: list[str]
    started_at: datetime
    prompt: str = Field(description="the full prompt sent")


class DescriptiveRequest(LlmPassRequest):
    """Parameters for the opt-in Track A descriptive reproducibility check."""

    prompt: str | None = Field(default=None, description="custom prompt template; placeholders $dimensions, $schema, $context, $instructions. Omit for the default")
    paper_budget: int | None = Field(default=None, ge=1_000, le=5_000_000, description="characters of paper text to send; default: "
                                     "[descriptive] paper_budget of the service config (GET /descriptive-budgets)")
    code_budget: int | None = Field(default=None, ge=1_000, le=5_000_000, description="characters of author scripts to send in total; "
                                    "default: [descriptive] code_budget of the service config")


class DescriptiveView(BaseModel):
    """The stored opt-in Track A descriptive reproducibility check plus staleness and report inclusion status."""

    descriptive: Descriptive
    stale: bool = Field(default=False, description="true if paper text, author scripts, or source licence quote policy changed since this check")
    stale_reason: str | None = None
    in_report: bool = Field(default=False, description="true when report.html exists and currently shows this descriptive check")


# ---------- package database ----------


class DatabaseStatus(BaseModel):
    url: str
    configured: bool
    reachable: bool
    error: str | None = None


class SubmissionCreate(Req):
    note: str = Field(default="", max_length=4000, description="shown with the package in the database")
    database_token: SecretStr | None = Field(
        default=None, description="the user's token for the package database (from its /auth/client sign-in). With it the package is "
                                  "published at once under that user; without it the user confirms at finish_url. Passed on, never stored")


class JatsAvailability(BaseModel):
    doi: str
    available: bool = Field(description="Europe PMC or the publisher (PLOS) serves the paper's JATS XML")
    source: Literal["Europe PMC", "PLOS"] | None = Field(default=None, description="where the JATS XML is served, if available")
    pmcid: str | None
    url: str | None = Field(description="the JATS XML (if unavailable, the first place looked)")
    title: str | None = Field(description="from OpenAlex")
    reason: str | None = Field(description="why it isn't available")


# ---------- Zenodo ----------


class ZenodoStatus(BaseModel):
    url: str
    sandbox: bool
    token_configured: bool = Field(description="the service has a fallback token ([zenodo] token)")
    community: str | None
    reachable: bool | None = Field(description="null when not checked (probe=false)")
    error: str | None = None


class ZenodoAuth(Req):
    zenodo_token: SecretStr | None = Field(default=None, description="the user's Zenodo personal access token (scopes deposit:write, "
                                                                     "deposit:actions); passed on, never stored. Default: [zenodo] token")


class ZenodoTokenCheck(ZenodoAuth):
    sandbox: bool | None = Field(default=None, description="check against the sandbox; default from the config")


class ZenodoTokenResult(BaseModel):
    ok: bool
    url: str
    sandbox: bool


class ZenodoRecord(BaseModel):
    id: int | str | None
    doi: str | None
    title: str | None
    creators: list[str]
    published: str | None
    url: str


class DepositOptions(Req):
    note: str = Field(default="", max_length=4000, description="shown in the record's description")
    exclude: list[Literal["inputs"]] | None = Field(
        default=None, description="input files to leave out. When omitted, inputs are left out if their licence restricts redistribution. "
                                  "The archive determines which paper evidence can be shared")
    creators: list[ZenodoCreator] | None = Field(default=None, description="the record's creators (the person submitting). Default: [zenodo] creators")
    community: str | None = Field(default=None, description="Zenodo community to submit to; default from the config, \"\" for none")


class DepositCreate(DepositOptions, ZenodoAuth):
    sandbox: bool | None = Field(default=None, description="deposit to Zenodo's sandbox; default from the config")
    publish: bool = Field(default=False, description="publish at once (registers the DOI; the record can't be deleted afterwards). "
                                                     "Default: leave a draft to look at on Zenodo first")


class ExtractionDepositOptions(Req):
    note: str = Field(default="", max_length=4000, description="shown in the record's description")
    creators: list[ZenodoCreator] | None = Field(default=None, description="the record's creators (the person submitting). Default: [zenodo] creators")
    community: str | None = Field(default=None, description="Zenodo community to submit to; default from the config, \"\" for none")


class ExtractionDepositCreate(ExtractionDepositOptions, ZenodoAuth):
    sandbox: bool | None = Field(default=None, description="deposit to Zenodo's sandbox; default from the config")
    publish: bool = Field(default=False, description="publish at once (registers the DOI; the record can't be deleted afterwards). "
                                                     "Default: leave a draft to look at on Zenodo first")


class ExtractionDepositPreview(BaseModel):
    metadata: dict[str, Any] = Field(description="the Zenodo metadata that would be sent")
    submitter: Submitter | None = Field(default=None, description="the responsible submitter (the first creator), if their ORCID iD is valid")
    submitter_problem: str | None = Field(default=None, description="why the deposit can be uploaded as a draft but not published yet")
    file: str = Field(description="the extraction ZIP's file name, as uploaded")
    archive_sha256: str = Field(description="SHA-256 of the extraction ZIP that would be uploaded")
    files: list[str] = Field(description="the members of the extraction ZIP")


class ExtractionDeposit(BaseModel):
    """A standalone extraction package deposited on Zenodo. Returned only: the package doesn't record it."""

    server: str
    sandbox: bool
    deposition_id: int
    status: Literal["draft", "published"]
    title: str
    doi: str | None = Field(description="the reserved DOI of a draft, or the registered DOI once published")
    url: str = Field(description="the draft's upload page, or the published record")
    file: str
    sha256: str = Field(description="SHA-256 of the uploaded extraction ZIP")
    target_set_sha256: str
    creators: list[ZenodoCreator]
    community: str | None = None
    note: str = ""
    created_at: datetime
    published_at: datetime | None = None
    submitter: Submitter | None = Field(default=None, description="the responsible submitter, when published")


class PaperSharingStatus(BaseModel):
    required: bool = Field(description="the paper's text came from a local file, so publishing needs a declaration")
    fulltexts: list[str] = Field(description="the local full texts")
    doi: str | None
    metadata: bool = Field(description="the OpenAlex record of the DOI has been fetched (the check needs it)")
    check: DoiCheck | None = Field(description="the file compared with the DOI's record, now")
    declaration: PaperSharing | None
    current: bool = Field(description="the declaration is for the current full texts and DOI")
    stale_reason: str | None = None


class PaperSharingDeclare(Req):
    results_permission: bool = Field(description="I have permission to share this reproduction's results (must be true)")
    mismatch_confirmed: bool = Field(default=False, description="the file is the DOI's paper although the check found a mismatch")
    source: PaperSource | None = Field(default=None, description="only for a paper without a DOI: what it is and which version the file is")
    version: str | None = Field(default=None, max_length=200, description="only for a paper with a DOI (required then): which version "
                                                                          "of the paper the file is, e.g. accepted manuscript")


class WorkSearch(Req):
    title: str = Field(min_length=1, max_length=1000, description="sent to OpenAlex")
    year: int | None = Field(default=None, ge=1000, le=9999, description="sent to OpenAlex as a filter")
    author: str | None = Field(default=None, max_length=300, description="not sent: only ranks the results")


class WorkCandidate(BaseModel):
    doi: str
    title: str | None
    year: int | None
    authors: list[str]
    venue: str | None
    score: float = Field(description="how well the title (and author) agree, 0–1.2")


class DepositPublish(ZenodoAuth):
    submitter: ZenodoCreator | None = Field(default=None, description="the person taking responsibility for publishing (name and ORCID iD); "
                                           "becomes the record's first creator. Default: the draft's first creator")


class DepositPreview(BaseModel):
    metadata: dict[str, Any] = Field(description="the Zenodo metadata that would be sent")
    submitter: Submitter | None = Field(default=None, description="the responsible submitter (the first creator), if their ORCID iD is valid")
    submitter_problem: str | None = Field(default=None, description="why the deposit can be uploaded as a draft but not published yet")
    contents: dict[str, Any] = Field(description="groups of files that can be left out, the paper's license and the default; files: every "
                                                "file of the package {path, bytes, group (null: always uploaded), flags: reasons it may not "
                                                "belong in a public record, e.g. a hidden file or what looks like a key in its first 2 MB, checked: false when its "
                                                "contents weren't looked at (past the per-preview limit)}")
    exclude: list[str]


# ---------- GitHub pilots ----------


class GithubAuth(Req):
    github_token: SecretStr | None = Field(default=None, description="the user's GitHub token (`gh auth token`, or classic with public_repo: it "
                                                                     "must be able to create a fork); passed on, never stored. Default: [github] token")
    repo: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", description="owner/name; default: [github] pilots_repo")


class PilotOptions(Req):
    repo: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", description="owner/name; default: [github] pilots_repo")
    note: str = Field(default="", max_length=2000, description="shown in the run's comment")
    exclude: list[Literal["inputs"]] | None = Field(default=None, description="input files to leave out. When omitted, inputs "
                                                   "are left out if their licence restricts redistribution")
    synthetic: bool = Field(default=False, description="label the issue and files as a synthetic test fixture")


class PilotCreate(PilotOptions, GithubAuth):
    pass


class GithubPilotStatus(BaseModel):
    repo: str
    api_url: str
    token_configured: bool = Field(description="the service has a fallback token ([github] token)")
    licenses: dict[str, str]


class GithubCheck(BaseModel):
    repo: str
    url: str | None
    login: str
    private: bool | None
    can_submit: bool = Field(description="the repository is public and this account can fork it (or owns it)")
    files_in: str = Field(description="where this account's run files go: its fork, or the repository itself for its owner")


class PilotRecord(BaseModel):
    number: int = Field(description="the issue number in the pilots repository")
    title: str
    url: str
    state: str | None
    author: str | None = Field(description="the GitHub login that opened the issue")
    created_at: str | None
    reproduction_id: str
    runs: int = Field(description="runs copied into the pilots repository for this issue, read from its releases; 0 while none has been")
    latest_version: int | None = Field(description="the latest copied run's version (v1, v2, …)")
    latest_date: str | None
    latest_summary: str | None = Field(description="the comparison summary of the latest copied run")
    synthetic: bool


class PilotPreview(BaseModel):
    repo: str
    reproduction_id: str
    run_key: str
    tag: str
    issue_title: str
    summary: str
    assets: list[dict[str, Any]]
    exclude: list[str]
    excluded: list[str]
    contents: dict[str, Any]
    licenses: dict[str, Any] = Field(description="as recorded in the archive's licenses.json")
    existing: dict[str, Any] | None = Field(description="the local record if this run key was submitted before")


# ---------- same results ----------


class SameResultsFind(Req):
    llm_profile: str | None = Field(default=None, description="LLM profile, by default the default one")
    llm_model: str | None = Field(default=None, description="override the profile's model")


class SameResultsDecision(Req):
    action: Literal["same", "different", "undo"] = Field(description="same: all members report one result. different: no member reports the same result as any of "
                                                                     "the others (without others: as another member). undo: forget what was decided between them")
    members: list[str] = Field(description="numbers by key: T001, T006[3,1] for a table cell (row and column counted from 0), T006[3,1]#1 for the second number in it")
    others: list[str] = Field(default_factory=list, description="numbers by key, for different and undo")


# ---------- extraction ----------


class ApplySnapshotRequest(Req):
    source_package: str
    number: int = Field(ge=1)
    overwrite: bool = False


class ExtractionRunRequest(Req, extraction_stage.Options):
    """What to extract from the paper, and with which model."""


class ExtractionCancelled(BaseModel):
    cancelled: bool = Field(description="false: no extraction was running here")


class EvaluateExtractionRequest(Req):
    reference_path: str = Field(min_length=1, description="path to an external extraction reference JSON (inside allowed_roots, not a symlink)")
    snapshot: int | None = Field(default=None, ge=1, description="snapshot number to score; null evaluates the live extraction")


# ---------- main claims ----------


class MainClaimsFind(Req):
    llm_profile: str | None = Field(default=None, description="LLM profile, by default the default one")
    llm_model: str | None = Field(default=None, description="override the profile's model")


class MainClaimContent(Req):
    quotes: list[Ref] = Field(min_length=1, description="the sentences that state the claim, the clearest first")
    direct: list[str] = Field(default_factory=list, description="the estimates that the claim asserts, by key: T001, or T006[3,1] for a table cell (row and column counted from 0)")
    context: list[str] = Field(default_factory=list, description="related results that the claim doesn't assert, by key")
    not_extracted: list[Ref] = Field(default_factory=list, description="sentences, tables or figures that report a direct estimate which isn't a target")


# ---------- step settings ----------


class StepSettingsFind(Req):
    llm_profile: str | None = Field(default=None, description="LLM profile, by default the default one")
    llm_model: str | None = Field(default=None, description="override the profile's model")


class StepSettingPatch(Req):
    """Fields left out stay as they are."""

    actions: list[str] | None = Field(default=None, description="ids of the analysis steps it belongs to")
    aspect: Aspect | None = None
    question: str | None = Field(default=None, description="what has to be decided")
    stated: StatedIn | None = Field(default=None, description="where the paper settles it, with a quote that is in that passage; null: it doesn't")
    detail: str | None = Field(default=None, description="what the paper leaves open")
    options: list[str] | None = Field(default=None, description="plausible choices")
    targets: list[str] | None = Field(default=None, description="ids of the targets it can change")
    value: str | None = Field(default=None, description="the value to use, which makes the setting assumed, chosen by a person; null: none")
    removed: bool | None = Field(default=None, description="true: it isn't a setting of this analysis; false: it is after all")


class StepSettingAdd(Req):
    actions: list[str]
    aspect: Aspect
    question: str
    stated: StatedIn | None = None
    detail: str | None = None
    options: list[str] = Field(default_factory=list)
    targets: list[str] = Field(default_factory=list)
    value: str | None = None


# ---------- figure comparisons and crops ----------


class FigureComparisonRequest(Req):
    llm_profile: str | None = Field(default=None, description="LLM profile that accepts images")
    llm_model: str | None = Field(default=None, description="override the profile's model")
    targets: list[str] | None = Field(default=None, description="figure target ids to check, by default all enabled figures")


class CropRequest(Req):
    pdf: str | None = Field(default=None, description="PDF full text to render from, skipping the published image; default: the one the coordinates were measured on, by hash or provenance")
    scale: float = Field(default=2.0, gt=0, le=8, description="pixels per point")


class CropResult(BaseModel):
    resource: Resource
    target: str
    figure: str = Field(description="extraction and figure id")
    pdf: str | None = Field(default=None, description="PDF the image was rendered from; none for a published image")
    page: int | None = None
    size: list[int] = Field(description="width, height in pixels")
    method: Literal["published", "crop", "page"] = Field(description="published: the image file of the article · crop: the figure's area on the PDF · "
                                                                      "page: the whole page, as no full text locates the figure")
    source: str | None = Field(default=None, description="crop: the full text with the coordinates · published: the URL of the image")
    note: str | None = Field(default=None, description="why a better kind of original wasn't available, if something went wrong")


class FigureOriginal(BaseModel):
    target: str
    path: str
    method: Literal["published", "crop", "page"]
    page: int | None = None
    source: str | None = Field(default=None, description="published: the URL of the image")


class CoordinateReport(BaseModel):
    """What one full text says about where things are on the page. Figures and tables count only when the coordinates
    really mark one: formats also box running text and logos. `has_coordinates: false` is conclusive; few located
    items in a format that has coordinates only mean that it missed them."""

    fulltext: str
    format: str
    has_coordinates: bool
    figures: int
    tables: int
    pdf: str | None = Field(default=None, description="PDF the coordinates refer to")
    pdf_match: Literal["verified", "provenance", "mismatch", "unknown"] | None = Field(
        default=None, description="verified: the hash recorded in the file matches · provenance: converted from it, hash not confirmed · "
                                  "mismatch: no PDF of the package has the recorded hash · unknown: no hash, no conversion record")


class CropOutcome(BaseModel):
    target: str
    ok: bool
    path: str | None = None
    page: int | None = None
    method: Literal["published", "crop", "page"] | None = None
    note: str | None = None
    error: str | None = None
    code: str | None = None
