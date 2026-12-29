"""The package manifest: a Frictionless Data Package (datapackage.json) with ReproCrowd properties.

Standard Data Package properties (name, path, format, mediatype, bytes, hash) stay standard, so
``frictionless validate datapackage.json`` checks file integrity. ReproCrowd-specific properties live under
``reprocrowd`` on the package and on each resource.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import PureWindowsPath
from typing import Annotated, Literal, Union

from pydantic import AliasChoices, ConfigDict, Field, field_validator, model_validator

from .common import Identifier, Model, Producer, Program

RESOURCE_NAME = r"^[a-z0-9][a-z0-9._-]*$"
#: Line breaks and other control characters, which no package path may contain: paths end up in generated code (a
#: line break in a comment would start a line of code) and in commands.
CONTROL_CHARS = r"\x00-\x1f\x7f\x85\u2028\u2029"
RESOURCE_PATH = rf"^[^{CONTROL_CHARS}]+$"
_CONTROL = re.compile(f"[{CONTROL_CHARS}]")
_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def unsafe_parts(parts: list[str]) -> bool:
    """Path components that leave the package or misbehave: .., backslashes, control characters, Windows drive prefixes."""
    return any(p == ".." or "\\" in p or _CONTROL.search(p) or PureWindowsPath(p).drive for p in parts)

Flavor = Literal["pdf", "tei", "jats", "docling", "docx", "md"]
Role = Literal["data", "code", "other"]


class LocalOrigin(Model):
    type: Literal["local"] = "local"
    path: str = Field(description="name of the local file or folder it was copied from. Only the name: a full path would publish the "
                                  "user's folder layout (often their real name) with the package")

    @field_validator("path")
    @classmethod
    def _name_only(cls, v: str) -> str:
        # Older packages hold the absolute path; it is cut to the name when the package is next saved.
        # PureWindowsPath splits on both / and \.
        return PureWindowsPath(v).name or v


class UrlOrigin(Model):
    type: Literal["url"] = "url"
    url: str = Field(description="download URL (secrets such as API keys removed)")
    candidate: str = Field(description="candidate id it was chosen as")
    label: str = Field(description='where the candidate came from, e.g. "OpenAlex best OA location"')


class ConvertedOrigin(Model):
    type: Literal["conversion"] = "conversion"
    source: str = Field(description="resource name of the PDF it was converted from")
    converter: str = Field(description="converter name (grobid, docling)")
    detail: str = Field(default="", description="e.g. the GROBID URL or the docling command")


class UploadOrigin(Model):
    type: Literal["upload"] = "upload"
    filename: str = Field(description="file name the client sent (multipart upload)")


class FetchedOrigin(Model):
    type: Literal["fetched"] = "fetched"
    url: str = Field(description="download URL (secrets such as API keys removed)")
    repo: str = Field(description="repository type the file came from (zenodo, github, gitlab, osf, figshare, ...)")
    id: str = Field(description="repository-specific identifier (DOI, owner/repo, record id, ...)")
    label: str = Field(description="where the link was found, e.g. 'data availability statement'")
    path: str | None = Field(default=None, description="repository-relative path of the file")
    commit: str | None = Field(default=None, description="commit the file was fetched at (git repositories): the files of one fetch "
                                                         "all come from the same commit, whatever is pushed meanwhile")
    ref: str | None = Field(default=None, description="git repositories: the branch, tag or commit the manuscript's link named "
                                                      "(/tree/<ref>, /commit/<sha>, /releases/tag/<tag>); null: the repository's default branch")
    subtree: str | None = Field(default=None, description="git repositories: the folder or file the manuscript's link named "
                                                          "(/tree/<ref>/<subtree>); null: the whole repository")


class CheckResult(Model):
    passed: bool
    checked_at: datetime
    notes: list[str] = Field(default_factory=list, description="non-fatal observations (e.g. page count)")


DocumentRole = Literal["article", "supplement", "codebook", "preregistration", "other"]


class FulltextMeta(Model):
    kind: Literal["fulltext"] = "fulltext"
    added_at: datetime
    flavor: Flavor
    document_role: DocumentRole | None = Field(default=None, description="what the document is: the main article or a supplement, "
                                                                     "codebook, preregistration or other document; null: not stated")
    origin: Annotated[Union[LocalOrigin, UrlOrigin, ConvertedOrigin, UploadOrigin], Field(discriminator="type")]
    check: CheckResult


class ExtractionMeta(Model):
    kind: Literal["extraction"] = "extraction"
    added_at: datetime
    method: Literal["parse", "reconcile"]
    fulltexts: list[str] = Field(description="full-text resources it was made from")
    llm_call: str | None = None


class InputMeta(Model):
    kind: Literal["input"] = "input"
    added_at: datetime
    role: Role
    note: str = ""
    used: bool = Field(default=True, description="false: kept on disk but not part of the reproduction")
    archive: str | None = Field(default=None, description="resource name of the zip archive this file was unpacked from")
    origin: Annotated[Union[LocalOrigin, UploadOrigin, FetchedOrigin], Field(discriminator="type")]


class ScriptMeta(Model):
    """A file written from a master-script template."""

    kind: Literal["script"] = "script"
    added_at: datetime
    template: str = Field(description="template id")
    generated_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$", description="hash as generated; a different current hash means the file was edited (e.g. by the agent)")


class OtherMeta(Model):
    """metadata: OpenAlex record · curation: targets/actions · export: files derived for the agent · schema: JSON Schema
    copies · code: files created by the agent or the user · output: files under outputs/ (written by runs) ·
    report: report.html and comparison.json · figure: originals of figure targets (targets/figures/)."""

    kind: Literal["metadata", "curation", "export", "schema", "code", "output", "report", "figure"]
    added_at: datetime
    method: Literal["published", "crop", "page"] | None = Field(default=None, description="figure: the image as published, an exact crop, or the whole page the figure is on")
    page: int | None = Field(default=None, ge=1, description="figure: page of the PDF")
    source: str | None = Field(default=None, description="figure: where a published image was downloaded from")


ResourceMeta = Annotated[Union[FulltextMeta, ExtractionMeta, InputMeta, ScriptMeta, OtherMeta], Field(discriminator="kind")]


PackagePath = Annotated[str, Field(pattern=RESOURCE_PATH, json_schema_extra={
    "not": {"pattern": r"^/|\\|(^|/)\.\.(/|$)|(^|/)[a-zA-Z]:|^[A-Za-z][A-Za-z0-9+.-]*://"},
})]


class Resource(Model):
    """One file of the package (Frictionless Data Resource)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = Field(pattern=RESOURCE_NAME, description="unique id, e.g. ft-grobid, ex-grobid, in-data-csv")
    path: PackagePath = Field(description="package-relative, /-separated")
    type: Literal["file", "json"] = Field(description='"json" for JSON files (frictionless parses them), "file" otherwise')
    format: str
    mediatype: str
    bytes: int = Field(ge=0)
    hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    jsonSchema: PackagePath | None = Field(default=None, description="package-relative path of the JSON Schema the file must satisfy")
    # Packages made before the rename call it "metareader"; they load, and are saved under the new name.
    reprocrowd: ResourceMeta = Field(validation_alias=AliasChoices("reprocrowd", "metareader"))

    @field_validator("path", "jsonSchema")
    @classmethod
    def _package_relative(cls, v: str | None) -> str | None:
        # Manifest uniqueness compares strings, so reject aliases that Package.path would normalise.
        # No URLs either: validation (frictionless) would fetch them, so opening a package could make the app request
        # any address, including ones on the user's own network (#91).
        if v is not None:
            parts = v.split("/")
            if _URL.match(v) or any(p in ("", ".") for p in parts) or unsafe_parts(parts):
                raise ValueError(f"not a package-relative path: {v!r}")
        return v


class ArchiveCopy(Model):
    """A copy of the ZIP that leaves a group of files out, made with it: its own file list, licences and report."""

    path: str = Field(description="package-relative, under archive/ (not itself a resource)")
    bytes: int
    sha256: str
    manifest_sha256: str = Field(description="hash of the datapackage.json inside the copy")
    files: int


class ArchiveInfo(Model):
    """The last ZIP of the package (PUT …/archive)."""

    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {"properties": {key: {"type": "null"} for key in
                        ("paper_access", "source_manifest_sha256", "pdf_status", "annotated_passages")}},
        *[{
            "required": ["paper_access", "source_manifest_sha256", "pdf_status", "annotated_passages"],
            "properties": {
                "paper_access": {"const": access},
                "source_manifest_sha256": {"type": "string"},
                "pdf_status": {"enum": statuses},
                "annotated_passages": count,
            },
        } for access, statuses, count in (
            ("open", ["annotated"], {"type": "integer"}),
            ("closed", ["no_licensed_pdf", "pdf_unavailable"], {"const": 0}),
        )],
    ]})

    path: str = Field(description="package-relative, under archive/ (not itself a resource)")
    bytes: int
    sha256: str
    created_at: datetime
    manifest_sha256: str = Field(description="hash of the datapackage.json inside the archive")
    files: int
    source_manifest_sha256: str | None = Field(default=None, description="hash of the working package's resource list and paper identity")
    paper_access: Literal["open", "closed"] | None = Field(default=None, description="null for older archives that must be recreated")
    pdf_status: Literal["annotated", "no_licensed_pdf", "pdf_unavailable"] | None = None
    annotated_passages: int | None = Field(default=None, ge=0)
    without_inputs: ArchiveCopy | None = Field(default=None, description="the copy uploaded when the inputs are left out (none if the "
                                                                          "package has no inputs, or the ZIP predates such copies)")

    @model_validator(mode="after")
    def _paper_access_status(self):
        if self.paper_access is None:
            if any(v is not None for v in (self.source_manifest_sha256, self.pdf_status, self.annotated_passages)):
                raise ValueError("legacy ZIPs cannot record partial paper access information")
        elif self.source_manifest_sha256 is None or self.annotated_passages is None:
            raise ValueError("a shareable ZIP needs a source manifest hash and annotation count")
        elif self.paper_access == "open" and self.pdf_status != "annotated":
            raise ValueError("open access requires an annotated PDF")
        elif self.paper_access == "closed" and (self.pdf_status not in ("no_licensed_pdf", "pdf_unavailable") or self.annotated_passages):
            raise ValueError("closed access cannot include PDF annotations")
        return self


class Submission(Model):
    """An upload of the archive to the package database."""

    id: str = Field(pattern=r"^sub-[0-9a-f]+$")
    database: str = Field(description="database URL at the time")
    upload_id: str
    finish_url: str = Field(description="where the user signs in and confirms the submission")
    status_url: str
    expires: str = Field(description="unconfirmed uploads expire")
    status: Literal["pending", "submitted", "deleted", "gone"] = Field(description="gone: expired or discarded without confirmation")
    submitted_at: datetime
    checked_at: datetime | None = None
    archive_sha256: str
    note: str = ""
    package_url: str | None = Field(default=None, description="the package's page once confirmed")


class ZenodoCreator(Model):
    name: str = Field(min_length=1, description='"Family, Given"')
    orcid: str | None = Field(default=None, pattern=r"^[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]$",
                              description="checked for its form here; publishing also checks the check digit of the responsible submitter's")
    affiliation: str | None = None

    @field_validator("orcid", mode="before")
    @classmethod
    def _orcid_form(cls, v):
        """The iD in its canonical form from its orcid.org URL, without hyphens or with a lower-case x; the check digit is
        checked when the record is published."""
        if not isinstance(v, str):
            return v
        s = re.sub(r"^https?://(www\.)?(sandbox\.)?orcid\.org/", "", v.strip(), flags=re.I).upper()
        m = re.fullmatch(r"([0-9]{4})-?([0-9]{4})-?([0-9]{4})-?([0-9]{3}[0-9X])", s)
        return "-".join(m.groups()) if m else (v.strip() or None)


class Submitter(Model):
    """The person who takes responsibility for publishing the record: the first creator. Responsibility for the
    submission, not a review: it doesn't mark any output, mapping or figure as checked by a person."""

    name: str = Field(min_length=1)
    orcid: str = Field(pattern=r"^[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]$", description="checksum verified")
    identity: Literal["supplied"] = Field(default="supplied", description="supplied: the submitter entered the ORCID iD; no ORCID "
                                          "sign-in confirmed that it is theirs (ReproCrowd has no ORCID sign-in, which needs a registered ORCID client)")


class ZenodoDeposit(Model):
    """A deposit of the package on Zenodo: a draft until it is published (then it has its DOI for good)."""

    id: str = Field(pattern=r"^zen-[0-9a-f]+$")
    server: str = Field(description="Zenodo base URL at the time")
    sandbox: bool = Field(description="deposited to Zenodo's test instance")
    deposition_id: int
    status: Literal["draft", "published", "discarded", "gone"] = Field(description="gone: deleted on Zenodo (only drafts can be)")
    title: str
    doi: str | None = Field(default=None, description="reserved while a draft, registered once published")
    url: str = Field(description="the draft's edit page, or the published record")
    file: str = Field(description="name of the uploaded ZIP")
    sha256: str = Field(description="hash of the uploaded ZIP")
    archive_sha256: str = Field(description="hash of the package archive it was made from")
    interpretation_sha256: str | None = Field(default=None, deprecated=True, description="historical assessment hash in a legacy deposit. "
                                               "New deposits omit the assessment and are checked against archive_sha256")
    exclude: list[Literal["paper", "inputs"]] = Field(default_factory=list, description="groups of files left out of the upload")
    excluded: list[str] = Field(default_factory=list, description="the resources that were left out")
    community: str | None = None
    creators: list[ZenodoCreator]
    submitter: Submitter | None = Field(default=None, description="who took responsibility for publishing the record; set when it is "
                                        "published (null: a draft, or a record published before this was recorded)")
    paper_sharing: PaperSharing | None = Field(default=None, description="the declaration for a paper from a local file that the draft "
                                               "describes; publishing refuses the draft if the declaration has changed since")
    note: str = ""
    created_at: datetime
    published_at: datetime | None = None
    checked_at: datetime | None = None


class PilotAsset(Model):
    name: str
    bytes: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    url: str | None = Field(default=None, description="download URL once the release is published")


class GithubPilot(Model):
    """One run of this reproduction submitted as a GitHub pilot: a release with the files in the submitter's fork, a
    comment on the reproduction's issue, and the copy the pilots repository's Action makes. Keyed by run_key (archive
    hash + left-out groups); a retry resumes the same record."""

    id: str = Field(pattern=r"^pil-[0-9a-f]+$")
    repo: str = Field(description="owner/name")
    reproduction_id: str = Field(pattern=r"^repro-[0-9a-f]{10}$")
    run_key: str = Field(pattern=r"^[0-9a-f]{12}$")
    version: int | None = Field(default=None, ge=1, description="run number within the reproduction, assigned by the pilots repository when it copies the run")
    status: Literal["partial", "submitted", "published"] = Field(
        description="partial: a step failed, submitting again resumes; submitted: files and comment are up, the pilots "
                    "repository hasn't copied them yet; published: the copy exists")
    tag: str
    issue_number: int | None = None
    issue_url: str | None = None
    files_repo: str = Field(default="", description="owner/name of the repository holding the submitted files (the submitter's fork)")
    files_url: str | None = Field(default=None, description="the submitted release")
    release_url: str | None = Field(default=None, description="the pilots repository's copy, once made")
    comment_url: str | None = None
    archive_sha256: str = Field(description="hash of the package archive it was made from")
    exclude: list[Literal["paper", "inputs"]] = Field(default_factory=list)
    excluded: list[str] = Field(default_factory=list)
    assets: list[PilotAsset] = Field(default_factory=list)
    synthetic: bool = False
    note: str = ""
    error: str | None = Field(default=None, description="why the last attempt stopped, or why the pilots repository refused the run")
    created_at: datetime
    published_at: datetime | None = None
    checked_at: datetime | None = Field(default=None, description="when the pilots repository was last asked about this run")


class DoiCheck(Model):
    """How the paper file a reproduction was made from compares with its DOI's OpenAlex record (#76): the DOI the file
    names, the title and the authors' family names in its opening text. A check, not proof: the submitter confirms."""

    status: Literal["match", "uncertain", "mismatch", "unavailable"] = Field(
        description="match: the file names the DOI, or shows the title and an author and no other DOI; mismatch: it names another DOI "
                    "and not this one (perhaps another version, such as a preprint), or shows neither the title nor any author; uncertain: in between; unavailable: the file's text couldn't be read")
    doi: str
    doi_in_file: Literal["same", "other", "none"] = Field(description="the DOI in the file's metadata or opening text")
    other_doi: str | None = None
    title_found: bool
    authors_found: int = Field(ge=0)
    authors_checked: int = Field(ge=0, description="family names of up to the first ten authors")
    fulltexts: list[str] = Field(description="the full texts checked: local texts marked as the article (document_role); else "
                                             "unmarked local texts; else, when every local text has another role, retrieved texts "
                                             "marked as the article; else unmarked retrieved texts; else all local texts")


class PaperSource(Model):
    """A paper that has no DOI, as the submitter identified and confirmed it. No DOI is made up for it."""

    title: str = Field(min_length=1, max_length=1000)
    authors: list[str] = Field(default_factory=list, max_length=200)
    year: int | None = Field(default=None, ge=1000, le=9999)
    venue: str | None = Field(default=None, max_length=500)
    url: str | None = Field(default=None, pattern=r"^https?://\S+$", max_length=2000, description="where the paper is available")
    version: str = Field(min_length=1, max_length=200, description="which version the file is, in the submitter's words "
                                                                   "(e.g. version of record, accepted manuscript)")


class PaperSharing(Model):
    """The submitter's declaration for a reproduction made from their own copy of the paper (a local file, #131): they
    have permission to share its results. It covers the results only: the paper file is never uploaded, and the inputs
    follow their own licences. Bound to the full texts and the DOI it was made for; a change makes it out of date."""

    results_permission: Literal[True] = Field(description="the submitter declared permission to share the reproduction's results")
    fulltexts: dict[str, Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]] = Field(
        min_length=1, description="local full text name → its hash when declared")
    doi: str | None = Field(default=None, description="the DOI the file was checked against; null: identified by source instead")
    check: DoiCheck | None = Field(default=None, description="the DOI check at the time of the declaration")
    mismatch_confirmed: bool = Field(default=False, description="the submitter confirmed the file is the DOI's paper although the check "
                                                                "found a mismatch")
    source: PaperSource | None = None
    version: str | None = Field(default=None, min_length=1, max_length=200,
                                description="with a DOI: which version of the paper the file is, in the submitter's words (e.g. accepted "
                                            "manuscript); without one it is part of ``source``")
    declared_at: datetime

    @model_validator(mode="after")
    def _identified(self):
        if (self.doi is None) == (self.source is None):
            raise ValueError("a declaration names either the DOI or the paper's source")
        if (self.doi is not None) != (self.version is not None):
            raise ValueError("a declaration for a DOI names the file's version; one by source names it in the source")
        if self.doi is not None and (self.check is None or self.check.doi != self.doi):
            raise ValueError("a declaration for a DOI records the file's check against that DOI")
        if self.check is not None and self.check.status == "mismatch" and not self.mismatch_confirmed:
            raise ValueError("a declaration despite a mismatch records the submitter's confirmation")
        return self


class RelatedPackage(Model):
    """Another reproduction this one refers to: by its DOI once published, else by its folder's name and content."""

    model_config = ConfigDict(json_schema_extra={"oneOf": [  # the validator below, for consumers of the published schema
        {"required": ["doi"], "properties": {"doi": {"type": "string"}, "path": {"type": "null"}, "manifest_sha256": {"type": "null"}}},
        {"required": ["path", "manifest_sha256"],
         "properties": {"doi": {"type": "null"}, "path": {"type": "string"}, "manifest_sha256": {"type": "string"}}}]})

    relation: Literal["earlier_reproduction"] = Field(default="earlier_reproduction", description="an earlier reproduction of the same "
                                                      "paper, after which this one was started anew; nothing was carried over from it")
    doi: str | None = Field(default=None, min_length=1, description="of its published Zenodo record")
    path: str | None = Field(default=None, pattern=r"^[^/\\]+$", json_schema_extra={"not": {"enum": [".", ".."]}},
                             description="name of its folder when this reproduction was started. Only the name: a full path would "
                                         "publish the user's folder layout with the package")
    manifest_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$", description="hash of its datapackage.json at that "
                                        "time, which holds the hash of every file it lists")

    @model_validator(mode="after")
    def _identified(self):
        if self.path in (".", ".."):
            raise ValueError("path must be the name of a folder")
        if not (self.doi is not None) == (self.path is None) == (self.manifest_sha256 is None):
            raise ValueError("a related package is named either by its DOI, or by its folder and the hash of its datapackage.json")
        return self


class PackageMeta(Model):
    track: Literal["recreation", "original_code"] | None = Field(default=None, description="None: older package with unspecified workflow; recreation is not certified blinding")
    version: Literal["1.1"] = "1.1"
    written_by: Producer | None = Field(default=None, description="the backend that last wrote this file; null: not recorded (a package "
                                        "from before 1.1, shown read-only)")
    front_end: Program | None = Field(default=None, description="the program that asked the backend for the last write, if it named itself")
    created_at: datetime
    identifier: Identifier | None = Field(default=None, description="identifier the package was created for")
    identifiers: dict[str, str] = Field(default_factory=dict, description="all identifiers known from OpenAlex (doi, openalex, pmid, pmcid)")
    metadata_fetched_at: datetime | None = None
    archive: ArchiveInfo | None = None
    interpretation_revision: int = Field(default=0, ge=0, description="advances with every save and removal of interpretation.json: "
                                         "a generation that started at another revision is refused")
    descriptive_revision: int = Field(default=0, ge=0, description="advances with every save and removal of descriptive.json: "
                                      "a generation that started at another revision is refused")
    submissions: list[Submission] = Field(default_factory=list)
    deposits: list[ZenodoDeposit] = Field(default_factory=list, description="Zenodo deposits")
    related: list[RelatedPackage] = Field(default_factory=list, description="other reproductions this one refers to")
    reproduction_id: str | None = Field(default=None, pattern=r"^repro-[0-9a-f]{10}$",
                                        description="identity of this reproduction on pilot destinations (one GitHub issue); set on the first pilot submission")
    pilots: list[GithubPilot] = Field(default_factory=list, description="GitHub pilot submissions, one per run key")
    paper_sharing: PaperSharing | None = Field(default=None, description="for a paper from a local file: the submitter's declaration "
                                               "that its results may be shared (needed to publish)")


class Manifest(Model):
    """datapackage.json"""

    name: str = Field(pattern=RESOURCE_NAME)
    title: str | None = None
    resources: list[Resource] = Field(default_factory=list)
    reprocrowd: PackageMeta = Field(validation_alias=AliasChoices("reprocrowd", "metareader"))

    @model_validator(mode="after")
    def _unique(self):
        for attr in ("name", "path"):
            vals = [getattr(r, attr) for r in self.resources]
            dup = {v for v in vals if vals.count(v) > 1}
            if dup:
                raise ValueError(f"duplicate resource {attr}: {', '.join(sorted(dup))}")
        return self

    def get(self, name: str) -> Resource | None:
        return next((r for r in self.resources if r.name == name), None)

    def by_kind(self, kind: str) -> list[Resource]:
        return [r for r in self.resources if r.reprocrowd.kind == kind]
