# Schemas

Generated from the Pydantic models in `src/reprocrowd/schemas/` by `reprocrowd-schemas export`; do not edit.
The JSON Schemas are in `schemas/`; every package gets a copy in its own `schemas/` folder.

Validation beyond what JSON Schema expresses (references resolve, ids unique, no dependency cycles) is
done by `GET /packages/{p}/validation` (src/reprocrowd/validation.py).

## `execution-evidence`: evidence/execution.json

File: `schemas/execution-evidence.schema.json`

### Root

| Field | Type | Req. | Description |
|---|---|---|---|
| `schema_version` | `"1"` |  | default `1` |
| `track` | `"recreation"` \| `"original_code"` \| null |  |  |
| `run` | object \| null |  |  |
| `stale` | list of string \| null |  |  |
| `stale_reason` | string \| null |  |  |
| `added_since_run` | list of string |  |  |
| `stale_hashes` | map of string \| null |  | current hash of each stale or added file (null if deleted), so a later edit to an already stale file is detected |
| `results_match_run` | boolean \| null |  |  |
| `determinism` | [DeterminismCheck](#determinismcheck) \| null |  | two-run determinism check recorded by the latest run, if run twice |
| `isolation` | [RunIsolation](#runisolation) \| null |  | clean-room isolation recorded by the latest run |
| `codegen` | object \| null |  |  |
| `targets` | list of [TargetEvidence](#targetevidence) |  |  |
| `log_path` | string \| null |  |  |
| `log_truncated` | boolean |  | default `False` |
| `log_sha256` | string \| null |  |  |
| `launch_basis` | map of string \| null |  | original code: hashes of the files a run would be launched from now |
| `verdict_summary` | object \| null |  | original code: from verdict.json, if it is up to date |
| `environment_snapshot` | object \| null |  |  |
| `applied_patches` | list of object |  |  |
| `entrypoints` | list of [EntrypointRunRecord](#entrypointrunrecord) |  |  |
| `claim_determinism` | [DeterminismCheck](#determinismcheck) \| null |  |  |

### DeterminismCheck

Outcome of running the master script twice and comparing outputs/results.json and produced output files.

| Field | Type | Req. | Description |
|---|---|---|---|
| `runs` | integer | yes |  |
| `status` | `"identical"` \| `"numerically_close"` \| `"different"` \| `"failed"` | yes |  |
| `run1_results_sha256` | string \| null |  |  |
| `run2_results_sha256` | string \| null |  |  |
| `differences` | list of [DeterminismDiff](#determinismdiff) |  |  |
| `summary` | string | yes |  |

### DeterminismDiff

One difference observed between two consecutive runs of the master script.

| Field | Type | Req. | Description |
|---|---|---|---|
| `target` | string \| null |  | target id in outputs/results.json, if applicable |
| `path` | string \| null |  | package-relative output file path, if applicable |
| `kind` | `"missing_in_run"` \| `"value_changed"` \| `"table_changed"` \| `"file_changed"` \| `"parse_error"` | yes |  |
| `detail` | string | yes |  |
| `max_rel_diff` | number \| null |  | largest relative numeric change between runs, if numeric |
| `looks_like_clock` | boolean |  | heuristic: the difference looks like a clock/timestamp reading; default `False` |

### EntrypointRunRecord

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes |  |
| `path` | string | yes |  |
| `staged_path` | string | yes |  |
| `runner` | string | yes |  |
| `status` | `"succeeded"` \| `"failed"` \| `"blocked"` \| `"skipped"` \| `"timeout"` \| `"cancelled"` | yes |  |
| `exit_code` | integer \| null |  |  |
| `duration_ms` | integer \| null |  |  |
| `sentinel_ok` | boolean \| null |  |  |
| `blocker_code` | string \| null |  |  |
| `error` | string \| null |  |  |
| `log_path` | string \| null |  |  |
| `artifacts` | map of string |  |  |
| `copied_from_workspace` | list of string |  |  |
| `provenance` | `"unmodified_author_code"` \| `"technical_adaptation"` \| `"code_correction"` \| `"translated"` \| null |  |  |
| `applied_patch_ids` | list of string |  |  |

### Ref

Points at one sentence, figure or table of an extraction.

| Field | Type | Req. | Description |
|---|---|---|---|
| `extraction` | string | yes | resource name of the extraction, e.g. ex-grobid |
| `id` | string | yes | sentence (sec3.p2.s1, fig1.s1), figure (fig1) or table (tab1) id in that extraction |

### RunIsolation

Clean-room settings applied to the script run (honest record, not an OS container).

| Field | Type | Req. | Description |
|---|---|---|---|
| `network_denied_by` | `"namespace"` \| `"sandbox"` \| `"proxy"` | yes | how network access was denied: Linux network namespace, macOS sandbox-exec, or dead-proxy env vars only |
| `clean_home` | boolean |  | private empty HOME/TMPDIR and scratch R library (user libraries stay readable); default `True` |
| `tz` | string |  | default `UTC` |
| `locale` | string |  | default `C.UTF-8` |
| `runtime_caches` | list of string |  | runtime cache files left behind in the package by the run |
| `platform` | string \| null |  |  |
| `backend` | `"macos_sandbox_exec"` \| `"linux_bwrap"` \| `"none"` \| null |  |  |
| `confined` | boolean \| null |  |  |
| `fs_write_confined` | boolean \| null |  |  |
| `home_read_denied` | boolean \| null |  |  |
| `localhost_allowed` | boolean \| null |  |  |
| `sandbox_inactive_platform` | string \| null |  |  |
| `override_unconfined` | boolean \| null |  |  |
| `requested_policy` | string \| null |  |  |
| `residual_risks` | list of string |  |  |

### TargetEvidence

| Field | Type | Req. | Description |
|---|---|---|---|
| `target` | string | yes |  |
| `refs` | list of [Ref](#ref) | yes |  |
| `step` | string \| null |  |  |
| `step_evidence` | `"declared_matches_plan"` \| `"declared_conflicts_plan"` \| `"declared_unchecked"` \| `"planned_only"` \| `"none"` \| `"extracted"` \| `"extraction_failed"` \| `"not_extracted"` | yes | recreation: the plan step the output names, against the plan; original code (the last three): the backend's extraction from the files the entrypoint wrote |
| `level` | `"process"` |  | default `process` |
| `artifact_relpath` | string \| null |  | original code: the file the value was read from |
| `artifact_sha256` | string \| null |  |  |
| `copied_from_workspace` | boolean \| null |  |  |
| `provenance` | string \| null |  |  |
| `error_code` | string \| null |  |  |

## `datapackage`: datapackage.json

File: `schemas/datapackage.schema.json`

### Root

datapackage.json

| Field | Type | Req. | Description |
|---|---|---|---|
| `name` | string | yes | pattern `^[a-z0-9][a-z0-9._-]*$` |
| `title` | string \| null |  |  |
| `resources` | list of [Resource](#resource) |  |  |
| `reprocrowd` | [PackageMeta](#packagemeta) | yes |  |

### ArchiveInfo

The last ZIP of the package (PUT …/archive).

| Field | Type | Req. | Description |
|---|---|---|---|
| `path` | string | yes | package-relative, under archive/ (not itself a resource) |
| `bytes` | integer | yes |  |
| `sha256` | string | yes |  |
| `created_at` | string (date-time) | yes |  |
| `manifest_sha256` | string | yes | hash of the datapackage.json inside the archive |
| `files` | integer | yes |  |
| `source_manifest_sha256` | string \| null |  | hash of the working package's resource list and paper identity |
| `paper_access` | `"open"` \| `"closed"` \| null |  | null for older archives that must be recreated |
| `pdf_status` | `"annotated"` \| `"no_licensed_pdf"` \| `"pdf_unavailable"` \| null |  |  |
| `annotated_passages` | integer \| null |  |  |

### CheckResult

| Field | Type | Req. | Description |
|---|---|---|---|
| `passed` | boolean | yes |  |
| `checked_at` | string (date-time) | yes |  |
| `notes` | list of string |  | non-fatal observations (e.g. page count) |

### ConvertedOrigin

| Field | Type | Req. | Description |
|---|---|---|---|
| `type` | `"conversion"` |  | default `conversion` |
| `source` | string | yes | resource name of the PDF it was converted from |
| `converter` | string | yes | converter name (grobid, docling) |
| `detail` | string |  | e.g. the GROBID URL or the docling command; default `` |

### ExtractionMeta

| Field | Type | Req. | Description |
|---|---|---|---|
| `kind` | `"extraction"` |  | default `extraction` |
| `added_at` | string (date-time) | yes |  |
| `method` | `"parse"` \| `"reconcile"` | yes |  |
| `fulltexts` | list of string | yes | full-text resources it was made from |
| `llm_call` | string \| null |  |  |

### FetchedOrigin

| Field | Type | Req. | Description |
|---|---|---|---|
| `type` | `"fetched"` |  | default `fetched` |
| `url` | string | yes | download URL (secrets such as API keys removed) |
| `repo` | string | yes | repository type the file came from (zenodo, github, gitlab, osf, figshare, ...) |
| `id` | string | yes | repository-specific identifier (DOI, owner/repo, record id, ...) |
| `label` | string | yes | where the link was found, e.g. 'data availability statement' |
| `path` | string \| null |  | repository-relative path of the file |
| `commit` | string \| null |  | commit the file was fetched at (git repositories): the files of one fetch all come from the same commit, whatever is pushed meanwhile |

### FulltextMeta

| Field | Type | Req. | Description |
|---|---|---|---|
| `kind` | `"fulltext"` |  | default `fulltext` |
| `added_at` | string (date-time) | yes |  |
| `flavor` | `"pdf"` \| `"tei"` \| `"jats"` \| `"docling"` \| `"docx"` \| `"md"` | yes |  |
| `document_role` | `"article"` \| `"supplement"` \| `"codebook"` \| `"preregistration"` \| `"other"` \| null |  | what the document is; null: not stated |
| `origin` | [LocalOrigin](#localorigin) \| [UrlOrigin](#urlorigin) \| [ConvertedOrigin](#convertedorigin) \| [UploadOrigin](#uploadorigin) | yes |  |
| `check` | [CheckResult](#checkresult) | yes |  |

### GithubPilot

One run of this reproduction submitted as a GitHub pilot: a release with the files in the submitter's fork, a
comment on the reproduction's issue, and the copy the pilots repository's Action makes. Keyed by run_key (archive
hash + left-out groups); a retry resumes the same record.

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^pil-[0-9a-f]+$` |
| `repo` | string | yes | owner/name |
| `reproduction_id` | string | yes | pattern `^repro-[0-9a-f]{10}$` |
| `run_key` | string | yes | pattern `^[0-9a-f]{12}$` |
| `version` | integer \| null |  | run number within the reproduction, assigned by the pilots repository when it copies the run |
| `status` | `"partial"` \| `"submitted"` \| `"published"` | yes | partial: a step failed, submitting again resumes; submitted: files and comment are up, the pilots repository hasn't copied them yet; published: the copy exists |
| `tag` | string | yes |  |
| `issue_number` | integer \| null |  |  |
| `issue_url` | string \| null |  |  |
| `files_repo` | string |  | owner/name of the repository holding the submitted files (the submitter's fork); default `` |
| `files_url` | string \| null |  | the submitted release |
| `release_url` | string \| null |  | the pilots repository's copy, once made |
| `comment_url` | string \| null |  |  |
| `archive_sha256` | string | yes | hash of the package archive it was made from |
| `exclude` | list of `"paper"` \| `"inputs"` |  |  |
| `excluded` | list of string |  |  |
| `assets` | list of [PilotAsset](#pilotasset) |  |  |
| `synthetic` | boolean |  | default `False` |
| `note` | string |  | default `` |
| `error` | string \| null |  | why the last attempt stopped, or why the pilots repository refused the run |
| `created_at` | string (date-time) | yes |  |
| `published_at` | string (date-time) \| null |  |  |
| `checked_at` | string (date-time) \| null |  | when the pilots repository was last asked about this run |

### Identifier

A work identifier that OpenAlex can resolve.

| Field | Type | Req. | Description |
|---|---|---|---|
| `scheme` | `"doi"` \| `"openalex"` \| `"pmid"` \| `"pmcid"` | yes |  |
| `value` | string | yes | normalized: DOI lower-case without resolver prefix, OpenAlex id like W123, PMID digits, PMCID like PMC123 |

### InputMeta

| Field | Type | Req. | Description |
|---|---|---|---|
| `kind` | `"input"` |  | default `input` |
| `added_at` | string (date-time) | yes |  |
| `role` | `"data"` \| `"code"` \| `"other"` | yes |  |
| `note` | string |  | default `` |
| `used` | boolean |  | false: kept on disk but not part of the reproduction; default `True` |
| `archive` | string \| null |  | resource name of the zip archive this file was unpacked from |
| `origin` | [LocalOrigin](#localorigin) \| [UploadOrigin](#uploadorigin) \| [FetchedOrigin](#fetchedorigin) | yes |  |

### LocalOrigin

| Field | Type | Req. | Description |
|---|---|---|---|
| `type` | `"local"` |  | default `local` |
| `path` | string | yes | name of the local file or folder it was copied from. Only the name: a full path would publish the user's folder layout (often their real name) with the package |

### OtherMeta

metadata: OpenAlex record · curation: targets/actions · export: files derived for the agent · schema: JSON Schema
copies · code: files created by the agent or the user · output: files under outputs/ (written by runs) ·
report: report.html and comparison.json · figure: originals of figure targets (targets/figures/).

| Field | Type | Req. | Description |
|---|---|---|---|
| `kind` | `"metadata"` \| `"curation"` \| `"export"` \| `"schema"` \| `"code"` \| `"output"` \| `"report"` \| `"figure"` | yes |  |
| `added_at` | string (date-time) | yes |  |
| `method` | `"published"` \| `"crop"` \| `"page"` \| null |  | figure: the image as published, an exact crop, or the whole page the figure is on |
| `page` | integer \| null |  | figure: page of the PDF |
| `source` | string \| null |  | figure: where a published image was downloaded from |

### PackageMeta

| Field | Type | Req. | Description |
|---|---|---|---|
| `track` | `"recreation"` \| `"original_code"` \| null |  | None: older package with unspecified workflow; recreation is not certified blinding |
| `version` | `"1.0"` |  | default `1.0` |
| `created_at` | string (date-time) | yes |  |
| `identifier` | [Identifier](#identifier) \| null |  | identifier the package was created for |
| `identifiers` | map of string |  | all identifiers known from OpenAlex (doi, openalex, pmid, pmcid) |
| `metadata_fetched_at` | string (date-time) \| null |  |  |
| `archive` | [ArchiveInfo](#archiveinfo) \| null |  |  |
| `interpretation_revision` | integer |  | advances with every save and removal of interpretation.json: a generation that started at another revision is refused; default `0` |
| `submissions` | list of [Submission](#submission) |  |  |
| `deposits` | list of [ZenodoDeposit](#zenododeposit) |  | Zenodo deposits |
| `reproduction_id` | string \| null |  | identity of this reproduction on pilot destinations (one GitHub issue); set on the first pilot submission |
| `pilots` | list of [GithubPilot](#githubpilot) |  | GitHub pilot submissions, one per run key |

### PilotAsset

| Field | Type | Req. | Description |
|---|---|---|---|
| `name` | string | yes |  |
| `bytes` | integer | yes |  |
| `sha256` | string | yes | pattern `^[0-9a-f]{64}$` |
| `url` | string \| null |  | download URL once the release is published |

### Resource

One file of the package (Frictionless Data Resource).

| Field | Type | Req. | Description |
|---|---|---|---|
| `name` | string | yes | unique id, e.g. ft-grobid, ex-grobid, in-data-csv; pattern `^[a-z0-9][a-z0-9._-]*$` |
| `path` | string | yes | package-relative, /-separated; pattern `^[^\x00-\x1f\x7f\x85\u2028\u2029]+$` |
| `type` | `"file"` \| `"json"` | yes | "json" for JSON files (frictionless parses them), "file" otherwise |
| `format` | string | yes |  |
| `mediatype` | string | yes |  |
| `bytes` | integer | yes |  |
| `hash` | string | yes | pattern `^sha256:[0-9a-f]{64}$` |
| `jsonSchema` | string \| null |  | package-relative path of the JSON Schema the file must satisfy |
| `reprocrowd` | [FulltextMeta](#fulltextmeta) \| [ExtractionMeta](#extractionmeta) \| [InputMeta](#inputmeta) \| [ScriptMeta](#scriptmeta) \| [OtherMeta](#othermeta) | yes |  |

### ScriptMeta

A file written from a master-script template.

| Field | Type | Req. | Description |
|---|---|---|---|
| `kind` | `"script"` |  | default `script` |
| `added_at` | string (date-time) | yes |  |
| `template` | string | yes | template id |
| `generated_hash` | string | yes | hash as generated; a different current hash means the file was edited (e.g. by the agent); pattern `^sha256:[0-9a-f]{64}$` |

### Submission

An upload of the archive to the package database.

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^sub-[0-9a-f]+$` |
| `database` | string | yes | database URL at the time |
| `upload_id` | string | yes |  |
| `finish_url` | string | yes | where the user signs in and confirms the submission |
| `status_url` | string | yes |  |
| `expires` | string | yes | unconfirmed uploads expire |
| `status` | `"pending"` \| `"submitted"` \| `"deleted"` \| `"gone"` | yes | gone: expired or discarded without confirmation |
| `submitted_at` | string (date-time) | yes |  |
| `checked_at` | string (date-time) \| null |  |  |
| `archive_sha256` | string | yes |  |
| `note` | string |  | default `` |
| `package_url` | string \| null |  | the package's page once confirmed |

### UploadOrigin

| Field | Type | Req. | Description |
|---|---|---|---|
| `type` | `"upload"` |  | default `upload` |
| `filename` | string | yes | file name the client sent (multipart upload) |

### UrlOrigin

| Field | Type | Req. | Description |
|---|---|---|---|
| `type` | `"url"` |  | default `url` |
| `url` | string | yes | download URL (secrets such as API keys removed) |
| `candidate` | string | yes | candidate id it was chosen as |
| `label` | string | yes | where the candidate came from, e.g. "OpenAlex best OA location" |

### ZenodoCreator

| Field | Type | Req. | Description |
|---|---|---|---|
| `name` | string | yes | "Family, Given" |
| `orcid` | string \| null |  |  |
| `affiliation` | string \| null |  |  |

### ZenodoDeposit

A deposit of the package on Zenodo: a draft until it is published (then it has its DOI for good).

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^zen-[0-9a-f]+$` |
| `server` | string | yes | Zenodo base URL at the time |
| `sandbox` | boolean | yes | deposited to Zenodo's test instance |
| `deposition_id` | integer | yes |  |
| `status` | `"draft"` \| `"published"` \| `"discarded"` \| `"gone"` | yes | gone: deleted on Zenodo (only drafts can be) |
| `title` | string | yes |  |
| `doi` | string \| null |  | reserved while a draft, registered once published |
| `url` | string | yes | the draft's edit page, or the published record |
| `file` | string | yes | name of the uploaded ZIP |
| `sha256` | string | yes | hash of the uploaded ZIP |
| `archive_sha256` | string | yes | hash of the package archive it was made from |
| `interpretation_sha256` | string \| null |  | historical assessment hash in a legacy deposit. New deposits omit the assessment and are checked against archive_sha256 |
| `exclude` | list of `"paper"` \| `"inputs"` |  | groups of files left out of the upload |
| `excluded` | list of string |  | the resources that were left out |
| `community` | string \| null |  |  |
| `creators` | list of [ZenodoCreator](#zenodocreator) | yes |  |
| `note` | string |  | default `` |
| `created_at` | string (date-time) | yes |  |
| `published_at` | string (date-time) \| null |  |  |
| `checked_at` | string (date-time) \| null |  |  |

## `paper-evidence`: evidence/paper.json (cited paper passages in the shareable archive)

File: `schemas/paper-evidence.schema.json`

### Root

Cited passages and the status of the article PDF in a shareable archive.

| Field | Type | Req. | Description |
|---|---|---|---|
| `policy` | `"reprocrowd-paper-evidence/1"` |  | default `reprocrowd-paper-evidence/1` |
| `access` | `"open"` \| `"closed"` | yes |  |
| `pdf` | [PublishedPdf](#publishedpdf) \| null |  |  |
| `pdf_status` | `"annotated"` \| `"no_licensed_pdf"` \| `"pdf_unavailable"` | yes |  |
| `passages` | list of [PaperPassage](#paperpassage) | yes |  |

### PaperPassage

| Field | Type | Req. | Description |
|---|---|---|---|
| `extraction` | string | yes | resource name of the extraction, e.g. ex-grobid |
| `id` | string | yes | sentence (sec3.p2.s1, fig1.s1), figure (fig1) or table (tab1) id in that extraction |
| `kind` | `"sentence"` \| `"figure"` \| `"table"` | yes |  |
| `sha256` | string | yes | pattern `^[0-9a-f]{64}$` |
| `targets` | list of string | yes |  |
| `pdf_page` | integer \| null |  | page of the unique text match in the annotated PDF |
| `quote` | string \| null |  | sentence or caption verified against the licensed PDF, with Unicode and whitespace normalized. The PDF's source licence applies. |

### PublishedPdf

| Field | Type | Req. | Description |
|---|---|---|---|
| `path` | `"paper/annotated.pdf"` |  | default `paper/annotated.pdf` |
| `source_url` | string | yes |  |
| `source_license` | string | yes |  |
| `source_sha256` | string | yes | pattern `^[0-9a-f]{64}$` |
| `source_title` | string \| null |  |  |
| `source_authors` | list of string |  |  |

## `document`: extractions/<id>.json

File: `schemas/document.schema.json`

### Root

A paper's text as sections > paragraphs > sentences, plus figures and tables.

| Field | Type | Req. | Description |
|---|---|---|---|
| `schema_version` | `"1.0"` |  | default `1.0` |
| `title` | string \| null |  |  |
| `source` | [DocumentSource](#documentsource) | yes |  |
| `sections` | list of [Section](#section) | yes |  |
| `figures` | list of [Figure](#figure) |  |  |
| `tables` | list of [Table](#table) |  |  |

### Box

A rectangle on a PDF page.

| Field | Type | Req. | Description |
|---|---|---|---|
| `page` | integer | yes | 1-based page number |
| `x0` | number | yes |  |
| `y0` | number | yes |  |
| `x1` | number | yes |  |
| `y1` | number | yes |  |
| `origin` | `"top"` \| `"bottom"` | yes | "top": y measured from the page top (GROBID); "bottom": PDF native |

### DocumentSource

| Field | Type | Req. | Description |
|---|---|---|---|
| `method` | `"parse"` \| `"reconcile"` | yes |  |
| `format` | string \| null |  | source format for parse (tei, jats, docling); null for reconcile |
| `fulltexts` | list of string | yes | resource names of the full texts this was made from |
| `llm_call` | string \| null |  | id of the LLM call (reconcile only) |

### Figure

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^fig\d+$` |
| `label` | string | yes |  |
| `section` | string \| null |  | id of the section the figure appears in |
| `caption` | list of [Sentence](#sentence) | yes |  |
| `boxes` | list of [Box](#box) \| null |  |  |

### Paragraph

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^sec\d+\.p\d+$` |
| `sentences` | list of [Sentence](#sentence) | yes |  |
| `boxes` | list of [Box](#box) \| null |  |  |

### Section

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^sec\d+$` |
| `title` | string | yes |  |
| `level` | integer | yes |  |
| `paragraphs` | list of [Paragraph](#paragraph) | yes |  |

### Sentence

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^(sec\d+\.p\d+\|fig\d+\|tab\d+)\.s\d+$` |
| `text` | string | yes |  |
| `boxes` | list of [Box](#box) \| null |  |  |

### Table

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^tab\d+$` |
| `label` | string | yes |  |
| `section` | string \| null |  | id of the section the table appears in |
| `caption` | list of [Sentence](#sentence) | yes |  |
| `rows` | list of list of string | yes |  |
| `boxes` | list of [Box](#box) \| null |  |  |

## `document-draft`: parser / reconcile-LLM output, before ids are assigned

File: `schemas/document-draft.schema.json`

### Root

Document content without ids, in reading order (output of parsers and of the reconcile LLM).

| Field | Type | Req. | Description |
|---|---|---|---|
| `title` | string \| null |  |  |
| `sections` | list of [DraftSection](#draftsection) | yes |  |
| `figures` | list of [DraftFigure](#draftfigure) |  | figures not tied to a section |
| `tables` | list of [DraftTable](#drafttable) |  | tables not tied to a section |

### DraftFigure

| Field | Type | Req. | Description |
|---|---|---|---|
| `label` | string | yes | e.g. "Figure 2" |
| `caption` | list of [DraftSentence](#draftsentence) |  |  |
| `boxes` | list of [Box](#box) \| null |  |  |

### DraftParagraph

| Field | Type | Req. | Description |
|---|---|---|---|
| `sentences` | list of [DraftSentence](#draftsentence) | yes | sentences in order; a plain string is shorthand for {"text": ...} |
| `boxes` | list of [Box](#box) \| null |  |  |

### DraftSection

| Field | Type | Req. | Description |
|---|---|---|---|
| `title` | string | yes | section heading; "" if the source has none |
| `level` | integer |  | 1 = top level, 2 = subsection, …; default `1` |
| `paragraphs` | list of [DraftParagraph](#draftparagraph) |  |  |
| `figures` | list of [DraftFigure](#draftfigure) |  | figures that appear in this section |
| `tables` | list of [DraftTable](#drafttable) |  | tables that appear in this section |

### DraftSentence

| Field | Type | Req. | Description |
|---|---|---|---|
| `text` | string | yes |  |
| `boxes` | list of [Box](#box) \| null |  |  |

### DraftTable

| Field | Type | Req. | Description |
|---|---|---|---|
| `label` | string | yes | e.g. "Table 1" |
| `caption` | list of [DraftSentence](#draftsentence) |  |  |
| `boxes` | list of [Box](#box) \| null |  |  |
| `rows` | list of list of string |  | cell texts, header row(s) included |

## `targets`: targets.json

File: `schemas/targets.schema.json`

### Root

targets.json

| Field | Type | Req. | Description |
|---|---|---|---|
| `schema_version` | `"1.0"` |  | default `1.0` |
| `kind` | `"targets"` |  | default `targets` |
| `manual` | list of [Target](#target) |  |  |
| `llm_runs` | list of [LlmRun_Target_](#llmrun_target_) |  |  |
| `last_item` | integer |  | highest item number ever issued; ids of deleted items are not reused; default `0` |
| `last_run` | integer |  | highest run number ever issued; numbers of deleted runs are not reused; default `0` |

### LlmCall

Everything needed to understand (and repeat) one LLM call.

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | also the folder llm-calls/<id>/ holding prompt.txt, stdout.txt, stderr.txt |
| `task` | `"reconcile"` \| `"targets"` \| `"actions"` \| `"interpretation"` | yes |  |
| `profile` | string | yes | name of the LLM profile in the service config |
| `argv` | list of string | yes | the exact command line that was run (prompt goes to stdin) |
| `model` | string | yes | model passed to the CLI; "" = the CLI default |
| `effort` | string | yes | effort level passed to the CLI; "" = the CLI default |
| `template` | `"default"` \| `"custom"` | yes | whether the built-in prompt template or a caller-supplied one was used |
| `instructions` | string |  | extra instructions appended to the template; default `` |
| `prompt` | string | yes | the full prompt sent |
| `output` | string | yes | stdout of the call. In run records kept with the package (targets.json, actions.json) event-stream CLIs keep only answer and turn-status events; the raw stdout is in llm-calls/<id>/stdout.txt |
| `output_format` | `"text"` \| `"claude-json"` \| `"opencode-json"` \| `"codex-json"` |  | how stdout was read; default `text` |
| `output_schema` | string \| null |  | name of the JSON Schema the CLI was asked to constrain its output to (structured output) |
| `started_at` | string (date-time) | yes |  |
| `duration_ms` | integer | yes |  |
| `exit_code` | integer \| null |  |  |

### LlmEntry_Target_

| Field | Type | Req. | Description |
|---|---|---|---|
| `base` | [Target](#target) | yes | the item as extracted from the LLM output (never changed) |
| `edit` | object \| null |  | user changes: fields of the item that override base |
| `disabled` | boolean |  | default `False` |

### LlmRun_Target_

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^run\d+$` |
| `disabled` | boolean |  | true: none of the run's entries are effective; default `False` |
| `request` | object | yes | what was asked: extraction, scope, … |
| `call` | [LlmCall](#llmcall) | yes |  |
| `entries` | list of [LlmEntry_Target_](#llmentry_target_) | yes |  |
| `rejected` | list of [Rejected](#rejected) |  | items of the output that failed validation |

### Rejected

| Field | Type | Req. | Description |
|---|---|---|---|
| `item` | any | yes | the LLM's item as returned |
| `errors` | list of string | yes |  |

### Target

| Field | Type | Req. | Description |
|---|---|---|---|
| `refs` | list of [Ref](#ref) |  |  |
| `unreferenced` | boolean |  | set to allow an empty refs list; then note is required; default `False` |
| `note` | string \| null |  |  |
| `type` | `"number"` \| `"categorical"` \| `"table"` \| `"figure"` | yes |  |
| `printed` | string \| null |  | exact numeric token, without unit or comparator; preserves printed precision |
| `description` | string | yes | self-contained: variable, model/test, subgroup |
| `expected` | number \| integer \| string \| list of list of string \| null |  | number for number, string for categorical, rows of cell strings for table, null for figure |
| `comparator` | `"="` \| `"<"` \| `"<="` \| `">"` \| `">="` \| `"~"` \| null |  | for numbers: how the paper states it ("p < .001" -> "<"); null means "=" |
| `decimals` | integer \| null |  | decimals as printed |
| `unit` | string \| null |  |  |
| `external_id` | string \| null |  | id of this result in the source it was imported from (namespace:id) |
| `id` | string | yes | pattern `^T\d{3,}$` |

## `actions`: actions.json

File: `schemas/actions.schema.json`

### Root

actions.json

| Field | Type | Req. | Description |
|---|---|---|---|
| `schema_version` | `"1.0"` |  | default `1.0` |
| `kind` | `"actions"` |  | default `actions` |
| `manual` | list of [Action](#action) |  |  |
| `llm_runs` | list of [LlmRun_Action_](#llmrun_action_) |  |  |
| `last_item` | integer |  | highest item number ever issued; ids of deleted items are not reused; default `0` |
| `last_run` | integer |  | highest run number ever issued; numbers of deleted runs are not reused; default `0` |

### Action

| Field | Type | Req. | Description |
|---|---|---|---|
| `refs` | list of [Ref](#ref) |  |  |
| `unreferenced` | boolean |  | set to allow an empty refs list; then note is required; default `False` |
| `note` | string \| null |  |  |
| `kind` | `"transform"` \| `"analysis"` | yes |  |
| `summary` | string | yes | imperative description, specific enough to code |
| `inputs` | list of string |  | input resource names (in-…) used directly |
| `depends_on` | list of string |  | ids of actions that must run first |
| `produces` | list of string |  | ids of targets this action computes |
| `id` | string | yes | pattern `^A\d{2,}$` |

### LlmEntry_Action_

| Field | Type | Req. | Description |
|---|---|---|---|
| `base` | [Action](#action) | yes | the item as extracted from the LLM output (never changed) |
| `edit` | object \| null |  | user changes: fields of the item that override base |
| `disabled` | boolean |  | default `False` |

### LlmRun_Action_

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^run\d+$` |
| `disabled` | boolean |  | true: none of the run's entries are effective; default `False` |
| `request` | object | yes | what was asked: extraction, scope, … |
| `call` | [LlmCall](#llmcall) | yes |  |
| `entries` | list of [LlmEntry_Action_](#llmentry_action_) | yes |  |
| `rejected` | list of [Rejected](#rejected) |  | items of the output that failed validation |

## `target-llm-output`: output of the target-extraction prompt

File: `schemas/target-llm-output.schema.json`

### Root

Output format of the target-extraction prompt.

| Field | Type | Req. | Description |
|---|---|---|---|
| `targets` | list of [TargetLlmItem](#targetllmitem) | yes |  |

### TargetLlmItem

| Field | Type | Req. | Description |
|---|---|---|---|
| `type` | `"number"` \| `"categorical"` \| `"table"` \| `"figure"` | yes |  |
| `description` | string | yes |  |
| `expected` | number \| integer \| string \| list of list of string \| null |  |  |
| `comparator` | `"="` \| `"<"` \| `"<="` \| `">"` \| `">="` \| `"~"` \| null |  |  |
| `decimals` | integer \| null |  |  |
| `unit` | string \| null |  |  |
| `external_id` | string \| null |  | leave null unless the document itself labels its results with ids |
| `refs` | list of string | yes | ids in brackets the result comes from |

## `action-llm-output`: output of the action-extraction prompt

File: `schemas/action-llm-output.schema.json`

### Root

Output format of the action-extraction prompt.

| Field | Type | Req. | Description |
|---|---|---|---|
| `actions` | list of [ActionLlmItem](#actionllmitem) | yes |  |

### ActionLlmItem

| Field | Type | Req. | Description |
|---|---|---|---|
| `key` | string | yes | A1, A2, … in order; used by depends_on |
| `kind` | `"transform"` \| `"analysis"` | yes |  |
| `summary` | string | yes |  |
| `refs` | list of string | yes |  |
| `inputs` | list of string |  | input names (in-…) used directly |
| `depends_on` | list of string |  | keys of earlier actions |
| `produces` | list of string |  | target ids computed by this action |

## `results-schema`: results_schema.json

File: `schemas/results-schema.schema.json`

### Root

results_schema.json: the enabled targets at the time the master script was created. The list is called
"results", as in the package database's format.

| Field | Type | Req. | Description |
|---|---|---|---|
| `schema_version` | `"1.0"` |  | default `1.0` |
| `paper` | [Paper](#paper) | yes |  |
| `results` | list of [Target](#target) | yes | the targets |
| `target_set_sha256` | string \| null |  | hash of the targets alone (set when they are frozen without a master script) |
| `disabled_targets` | list of string |  | ids of targets disabled when the targets were frozen |

### Paper

| Field | Type | Req. | Description |
|---|---|---|---|
| `doi` | string \| null |  | the paper's DOI, if known (the package database requires it) |
| `title` | string \| null |  |  |
| `identifier` | [Identifier](#identifier) \| null |  |  |
| `identifiers` | map of string |  |  |

## `analysis-plan`: analysis_plan.json

File: `schemas/analysis-plan.schema.json`

### Root

analysis_plan.json: load steps (one per used data input), the enabled actions, the results step.

| Field | Type | Req. | Description |
|---|---|---|---|
| `schema_version` | `"1.0"` |  | default `1.0` |
| `steps` | list of [PlanStep](#planstep) | yes |  |

### PlanStep

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | L01… load steps, A… actions, OUT the results step |
| `kind` | `"load"` \| `"transform"` \| `"analysis"` \| `"results"` | yes |  |
| `summary` | string | yes |  |
| `refs` | list of [Ref](#ref) |  |  |
| `note` | string \| null |  | the action's note: anything beyond the referenced text, or where an unreferenced action comes from |
| `inputs` | list of string |  | package-relative paths of input files |
| `depends_on` | list of string |  |  |
| `produces` | list of string |  | target ids |

## `inputs`: inputs.json (written with the archive)

File: `schemas/inputs.schema.json`

### Root

inputs.json: the input files (also in datapackage.json), in the package database's format.

| Field | Type | Req. | Description |
|---|---|---|---|
| `inputs` | list of [InputEntry](#inputentry) | yes |  |

### InputEntry

| Field | Type | Req. | Description |
|---|---|---|---|
| `path` | string | yes |  |
| `role` | string | yes |  |
| `note` | string |  | default `` |
| `used` | boolean |  | default `True` |
| `archive` | string \| null |  | path of the zip archive it was unpacked from |

## `licenses`: licenses.json (written with the archive)

File: `schemas/licenses.schema.json`

### Root

licenses.json (written with the archive): which licence applies to which file. Our licence covers only our own
contribution; third-party articles, data and code keep their original terms.

| Field | Type | Req. | Description |
|---|---|---|---|
| `policy` | `"reprocrowd-licensing/1"` | yes | version of the licence policy |
| `rules` | map of string | yes | the policy in words, by category |
| `paper_license` | string \| null |  | the article's licence as reported by OpenAlex; null = unknown |
| `files` | list of [LicenseEntry](#licenseentry) | yes |  |

### LicenseEntry

| Field | Type | Req. | Description |
|---|---|---|---|
| `path` | string | yes | archive-relative path |
| `kind` | string | yes | resource kind (fulltext, input, script, output, report, …) |
| `rights` | `"ours"` \| `"third-party"` | yes | ours: authored for this reproduction; third-party: the article's or the source's |
| `license` | string \| null |  | SPDX id of the licence we grant; null for third-party material (see source_license) |
| `source_license` | string \| null |  | licence of third-party material in this file, as reported by the source |
| `source` | string \| null |  | origin of third-party material in this file (DOI, URL or repository id) |
| `note` | string |  | default `` |

## `results-output`: outputs/results.json

File: `schemas/results-output.schema.json`

### Root

outputs/results.json, written by the reproduction code.

| Field | Type | Req. | Description |
|---|---|---|---|
| `results` | list of [OutputResult](#outputresult) | yes |  |

### OutputResult

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | target id |
| `value` | number \| integer \| string \| null |  | number/categorical targets; unrounded |
| `table` | list of list of string \| number \| integer \| null \| null |  | table targets; same layout as expected |
| `unit` | `"%"` \| `"proportion"` \| null |  | number targets reported in %: the scale of value |
| `file` | string \| null |  | figure targets: package-relative image path |
| `step` | string \| null |  | plan step that produced it |
| `note` | string \| null |  |  |

## `job`: jobs/<id>.json (including original-code entrypoint records)

File: `schemas/job.schema.json`

### Root

jobs/<id>.json

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^job-[0-9a-z-]+$` |
| `type` | `"codegen"` \| `"run"` \| `"install_deps"` \| `"original_code_assist"` | yes |  |
| `status` | `"running"` \| `"succeeded"` \| `"failed"` \| `"cancelled"` \| `"timeout"` \| `"interrupted"` | yes |  |
| `profile` | string \| null |  | agent profile (codegen, original_code_assist) |
| `argv` | list of string | yes | the command that runs (configured, never caller-supplied) |
| `request` | object |  |  |
| `created_at` | string (date-time) | yes |  |
| `finished_at` | string (date-time) \| null |  |  |
| `duration_ms` | integer \| null |  |  |
| `exit_code` | integer \| null |  |  |
| `stdout` | string | yes | package-relative path of the raw stdout |
| `stderr` | string | yes |  |
| `events_format` | `"claude-stream-json"` \| `"opencode-json"` \| `"codex-json"` \| `"text"` | yes |  |
| `result` | [CodegenResult](#codegenresult) \| [RunResult](#runresult) \| [InstallDepsResult](#installdepsresult) \| [OriginalCodeAssistResult](#originalcodeassistresult) \| null |  |  |
| `error` | string \| null |  |  |

### CodegenResult

| Field | Type | Req. | Description |
|---|---|---|---|
| `type` | `"codegen"` |  | default `codegen` |
| `commit_before` | string \| null |  | package git commit before the agent ran |
| `commit_after` | string \| null |  | commit of the agent's changes (null: nothing changed) |
| `changed_files` | list of string |  |  |
| `todo` | [TodoStatus](#todostatus) | yes |  |
| `git_note` | string \| null |  | why git was skipped, if it was |

### FailureHint

Actionable hint parsed from a failed run's log.

| Field | Type | Req. | Description |
|---|---|---|---|
| `kind` | `"missing_package"` \| `"path"` \| `"network"` \| `"encoding"` \| `"session_state"` \| `"permission"` \| `"syntax"` \| `"memory"` | yes |  |
| `detail` | string | yes |  |
| `suggestion` | string | yes |  |

### InstallDepsResult

What an install job did. Packages that don't exist or don't install are listed, and don't make the job fail: it fails only
if the installer itself couldn't do its work (no network, no pip, a Python that refuses user installs).

| Field | Type | Req. | Description |
|---|---|---|---|
| `type` | `"install_deps"` |  | default `install_deps` |
| `scope` | `"isolated"` \| `"global"` | yes |  |
| `r_lib_path` | string \| null |  | library the R packages went to; null: no R packages were asked for |
| `python_lib_path` | string \| null |  |  |
| `installed` | map of map of string |  | language → package → version, of the packages this job installed |
| `already_installed` | map of list of string |  |  |
| `unavailable` | list of [UnavailableDependency](#unavailabledependency) |  | packages that don't exist or couldn't be installed, and why |
| `r_github` | map of string |  | R packages installed from GitHub: package → owner/repo@commit it was built from |

### OriginalCodeAssistResult

What the assistant of an original-code package left behind, after the server's checks.

| Field | Type | Req. | Description |
|---|---|---|---|
| `type` | `"original_code_assist"` |  | default `original_code_assist` |
| `commit_before` | string \| null |  | package git commit before the agent ran |
| `commit_after` | string \| null |  | commit of the agent's admitted changes (null: nothing changed) |
| `changed_files` | list of string |  |  |
| `ports_created` | list of string |  | new files under ports/; each needs a person's approval before it can run |
| `repairs_proposed` | list of string |  | ids of the repairs the agent proposed; none is approved |
| `rejected` | list of string |  | proposals and settings that didn't pass the server's checks, and why |
| `violations` | list of string |  | changes the agent may not make, undone by the server; any makes the job fail |
| `allow_install` | boolean | yes |  |
| `git_note` | string \| null |  |  |

### RunResult

| Field | Type | Req. | Description |
|---|---|---|---|
| `commit_before` | string \| null |  | git commit of the package just before the run |
| `snapshot` | map of string \| null |  | package path -> "sha256:<hex>" of the targets, plan, scripts/code and used inputs at launch; null for older runs |
| `results_sha256` | string \| null |  | "sha256:<hex>" of outputs/results.json at finish; null if none was written |
| `log_sha256` | string \| null |  | "sha256:<hex>" of the complete run log at finish |
| `type` | `"run"` |  | default `run` |
| `command` | string | yes |  |
| `log` | string | yes | package-relative path of the run log |
| `results_file` | boolean | yes | outputs/results.json exists after the run |
| `output_errors` | list of string |  | outputs/results.json problems (format, unknown ids) |
| `output_warnings` | list of string |  | coverage problems (targets missing from the output) |
| `commit_after` | string \| null |  |  |
| `runs` | integer |  | number of script runs requested (2 = determinism check); default `1` |
| `determinism` | [DeterminismCheck](#determinismcheck) \| null |  | two-run determinism check result when runs=2 |
| `isolation` | [RunIsolation](#runisolation) \| null |  | clean-room environment and network isolation applied to the run |
| `failure_hints` | list of [FailureHint](#failurehint) |  | structured failure hints parsed from the run log when a run fails |
| `attempt_file` | string \| null |  |  |
| `extraction_file` | string \| null |  |  |
| `entrypoints` | list of [EntrypointRunRecord](#entrypointrunrecord) |  |  |
| `quarantined_preexisting` | map of string |  |  |
| `applied_patches` | list of object |  |  |
| `environment_snapshot` | object \| null |  |  |
| `claim_determinism` | [DeterminismCheck](#determinismcheck) \| null |  |  |

### TodoFile

| Field | Type | Req. | Description |
|---|---|---|---|
| `path` | string | yes |  |
| `remaining` | integer | yes |  |
| `lines` | list of [TodoLine](#todoline) | yes |  |

### TodoLine

| Field | Type | Req. | Description |
|---|---|---|---|
| `line` | integer | yes |  |
| `text` | string | yes |  |

### TodoStatus

Actionable TODO(LLM): markers left in the template's files. The header line that explains the marker
("Every TODO(LLM) block must be implemented…") is not counted: only the marker followed by a colon is.

| Field | Type | Req. | Description |
|---|---|---|---|
| `remaining` | integer | yes |  |
| `files` | list of [TodoFile](#todofile) | yes |  |

### UnavailableDependency

| Field | Type | Req. | Description |
|---|---|---|---|
| `language` | `"r"` \| `"python"` | yes |  |
| `package` | string | yes |  |
| `reason` | string | yes |  |

## `comparison`: comparison.json (written with the report; also GET …/comparison)

File: `schemas/comparison.schema.json`

### Root

GET …/comparison, and comparison.json written with the report.

| Field | Type | Req. | Description |
|---|---|---|---|
| `policy` | `"reprocrowd-compare/4"` \| `"reprocrowd-compare/3"` \| `"reprocrowd-compare/2"` \| null |  | null: an older comparison.json that recorded no policy |
| `rounding_mode` | `"either_direction_at_ties"` \| `"half_even_exact_binary"` \| null |  |  |
| `basis` | [ComparisonBasis](#comparisonbasis) \| null |  |  |
| `settings` | [CompareSettings](#comparesettings) | yes |  |
| `summary` | map of integer | yes | number of targets per status |
| `rows` | list of [CompareRow](#comparerow) | yes |  |
| `output_errors` | list of string | yes | outputs/results.json does not have the required format |
| `output_warnings` | list of string | yes | targets missing from the output, unknown ids |

### Cell

| Field | Type | Req. | Description |
|---|---|---|---|
| `printed` | string \| null |  |  |
| `comparator` | string \| null |  |  |
| `quantum` | integer \| null |  |  |
| `expected` | string | yes |  |
| `reproduced` | string | yes |  |
| `status` | `"match"` \| `"within"` \| `"deviation"` \| `"missing"` \| `"figure"` \| `"unparsable"` | yes |  |
| `deviation` | number \| null |  | % deviation of a numeric cell |

### CompareRow

| Field | Type | Req. | Description |
|---|---|---|---|
| `refs` | list of [Ref](#ref) |  |  |
| `precision` | `"printed"` \| `"explicit"` \| `"inferred"` \| null |  | where the rounding place came from: "printed" token, an "explicit" legacy decimals field, or "inferred" from an older numeric value |
| `quantum` | integer \| null |  | decimal exponent of the last printed digit (-2 for 0.17, 2 for 1.2e3) |
| `target` | string | yes |  |
| `type` | `"number"` \| `"categorical"` \| `"table"` \| `"figure"` | yes |  |
| `description` | string | yes |  |
| `status` | `"match"` \| `"within"` \| `"deviation"` \| `"missing"` \| `"figure"` \| `"unparsable"` | yes |  |
| `expected_text` | string | yes |  |
| `reproduced_text` | string | yes |  |
| `deviation` | number \| null |  | % deviation (numbers) |
| `cells` | list of list of [Cell](#cell) \| null |  | table targets: cell by cell |
| `matched` | integer \| null |  |  |
| `total` | integer \| null |  |  |
| `note` | string \| null |  | the reproduction's note on this result |

### CompareSettings

| Field | Type | Req. | Description |
|---|---|---|---|
| `rounding` | `"reported"` \| integer |  | "reported": round to the decimals printed in the paper; or a number of decimals (0–10); default `reported` |
| `threshold` | number |  | deviation in % up to which a numeric result counts as within tolerance; default `5` |

### ComparisonBasis

| Field | Type | Req. | Description |
|---|---|---|---|
| `results_sha256` | string | yes |  |
| `results_schema_sha256` | string | yes |  |
| `created_at` | string (date-time) | yes |  |
| `policy` | `"reprocrowd-compare/4"` \| `"reprocrowd-compare/3"` \| `"reprocrowd-compare/2"` |  | default `reprocrowd-compare/4` |

## `original-code`: original_code.json

File: `schemas/original-code.schema.json`

### Root

original_code.json

| Field | Type | Req. | Description |
|---|---|---|---|
| `schema_version` | `"1.0"` |  | default `1.0` |
| `author_root` | string |  | package folder that becomes the root of the staged workspace; default `inputs` |
| `staged_paths` | map of string |  | package-relative input path → path in the staged workspace, where the default is wrong |
| `source_bundle` | [SourceBundle](#sourcebundle) | yes |  |
| `entrypoints` | list of [EntrypointSpec](#entrypointspec) |  |  |
| `quarantine_preexisting` | list of string |  | package-relative paths of author outputs shipped with the code; never staged |
| `mappings` | list of [ExtractionMapping](#extractionmapping) |  |  |
| `blockers` | list of [Blocker](#blocker) |  |  |
| `allow_localhost` | boolean |  | default `False` |

### Blocker

| Field | Type | Req. | Description |
|---|---|---|---|
| `code` | `"no_author_code"` \| `"unsupported_language"` \| `"missing_runtime"` \| `"missing_dependency"` \| `"missing_input"` \| `"private_data"` \| `"license_restricted"` \| `"entrypoint_failed"` \| `"inaccessible_output"` \| `"isolation_unavailable"` \| `"rds_requires_sandbox"` \| `"unverified_extraction"` | yes |  |
| `detail` | string | yes |  |
| `entrypoint` | string \| null |  |  |
| `target_ids` | list of string |  |  |
| `origin` | `"backend"` \| `"declared"` |  | default `declared` |

### EntrypointSpec

A script to run: the authors' own, or (``ported_from``) a translation of one whose runtime isn't available, kept under
ports/. The four ``port_approved_*``/``port_*sha256`` fields are the server's: only POST …/ports/{id}:approve sets them, and
saving the configuration keeps them only while the translation, the original and the rationale are the approved ones.

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^E\d{2,}$` |
| `path` | string | yes | the script: package-relative path of a used input, or its path in the staged workspace; ported: a file under ports/ |
| `working_dir` | string |  | relative to the staged workspace; default `.` |
| `runner` | `"r_script"` \| `"r_markdown"` \| `"python_script"` \| `"stata_do"` \| `"quarto"` \| `"jupyter"` | yes |  |
| `args` | list of string |  | passed as separate arguments, never through a shell |
| `depends_on` | list of string |  | entrypoints that must run first |
| `produces_targets` | list of string |  |  |
| `required` | boolean |  | default `True` |
| `enabled` | boolean |  | default `True` |
| `ported_from` | string \| null |  | ported: package-relative path of the author script that was translated |
| `port_rationale` | string \| null |  | ported: why a translation is needed and what differs; required |
| `port_approved_by` | string \| null |  | set by the server: who reviewed and approved the translation |
| `port_approved_at` | string (date-time) \| null |  | set by the server |
| `port_sha256` | string \| null |  | set by the server: the translation as approved |
| `port_source_sha256` | string \| null |  | set by the server: the original as approved |

### ExtractionMapping

How to extract a target from an entrypoint's output using selectors or a fixed predicate.

| Field | Type | Req. | Description |
|---|---|---|---|
| `target_id` | string | yes |  |
| `entrypoint` | string | yes |  |
| `artifact_relpath` | string | yes | file the entrypoint writes, relative to the staged workspace |
| `kind` | `"csv_cell"` \| `"tsv_cell"` \| `"csv_table"` \| `"tsv_table"` \| `"json_pointer"` \| `"xlsx_cell"` \| `"xlsx_table"` \| `"html_table"` \| `"log_regex"` \| `"rds_path"` \| `"figure_file"` \| `"table_cells"` \| `"categorical_predicate"` | yes |  |
| `selector` | object | yes |  |
| `unit` | `"%"` \| `"proportion"` \| null |  |  |
| `specification_status` | `"same"` \| `"different"` |  | default `same` |
| `specification_note` | string \| null |  | required when the specification differs from the article's |
| `uses_shipped_intermediate` | boolean |  | default `False` |
| `author` | `"human"` \| `"llm"` |  | default `human` |
| `outputs_seen` | boolean |  | the outputs or reported values were visible when the mapping was written; default `False` |
| `confirmed_by` | string \| null |  |  |
| `confirmed_at` | string (date-time) \| null |  |  |
| `target_freeze_sha256` | string \| null |  | set by the server: the frozen targets the confirmation was given for |
| `mapping_fingerprint` | string \| null |  | set by the server: hash of everything a confirmation covers |

### InputDisclosure

| Field | Type | Req. | Description |
|---|---|---|---|
| `kind` | `"private_data"` \| `"redaction"` \| `"missing_input"` \| `"inaccessible_output"` \| `"shipped_intermediate"` | yes |  |
| `path` | string \| null |  |  |
| `columns` | list of string |  |  |
| `detail` | string | yes |  |

### SourceBundle

Where the authors' code and data came from. The two fingerprints are computed by the server on every save.

| Field | Type | Req. | Description |
|---|---|---|---|
| `source_url` | string \| null |  |  |
| `repository` | string \| null |  |  |
| `record_id` | string \| null |  |  |
| `commit` | string \| null |  |  |
| `archive_name` | string \| null |  |  |
| `archive_sha256` | string \| null |  |  |
| `bundle_fingerprint` | string \| null |  | hash over path and content of every used input |
| `license_info` | [SourceLicenseInfo](#sourcelicenseinfo) |  |  |
| `disclosures` | list of [InputDisclosure](#inputdisclosure) |  |  |

### SourceLicenseInfo

| Field | Type | Req. | Description |
|---|---|---|---|
| `declared_license` | string \| null |  | licence the source states for the code/data, as found |
| `redistribution_allowed` | `"yes"` \| `"no"` \| `"restricted"` \| `"unknown"` |  | default `unknown` |
| `license_source_file` | string \| null |  | file or page the licence was read from |

## `repairs`: repairs.json (local only, never archived)

File: `schemas/repairs.schema.json`

### Root

repairs.json (local; never archived)

| Field | Type | Req. | Description |
|---|---|---|---|
| `schema_version` | `"1.0"` |  | default `1.0` |
| `patches` | list of [RepairPatch](#repairpatch) |  |  |
| `last_patch` | integer |  | highest patch number ever issued; default `0` |

### LineEdit

Replaces lines ``start_line``–``end_line`` (1-based, inclusive, of the unpatched file).

| Field | Type | Req. | Description |
|---|---|---|---|
| `start_line` | integer | yes |  |
| `end_line` | integer | yes |  |
| `expected_lines` | list of string | yes | the lines now there, without line ends |
| `replacement_lines` | list of string | yes |  |

### RepairPatch

| Field | Type | Req. | Description |
|---|---|---|---|
| `id` | string | yes | pattern `^P\d{2,}$` |
| `target_file` | string | yes | package-relative path of the author's file; the file itself is never changed |
| `file_sha256` | string | yes | pattern `^sha256:[0-9a-f]{64}$` |
| `bundle_fingerprint` | string | yes | pattern `^sha256:[0-9a-f]{64}$` |
| `working_dir` | string |  | default `.` |
| `target_input_resource` | string \| null |  | path_portability: name of the input the new path points to |
| `target_input_sha256` | string \| null |  |  |
| `edits` | list of [LineEdit](#lineedit) | yes |  |
| `category` | `"path_portability"` \| `"encoding"` \| `"non_interactive"` \| `"output_dir_creation"` \| `"dependency_compat"` \| `"bugfix"` \| `"seed_added"` \| `"estimator_change"` \| `"data_filter_change"` \| `"dependency_substitution"` | yes |  |
| `output_changing` | boolean | yes |  |
| `resulting_sha256` | string | yes | the file with this patch alone; pattern `^sha256:[0-9a-f]{64}$` |
| `plan_fingerprint` | string | yes | hash of everything the approval covers; pattern `^sha256:[0-9a-f]{64}$` |
| `composed_plan_fingerprint` | string \| null |  | hash of all patches to the file together (the approved ones and this one) |
| `rationale` | string | yes |  |
| `status` | `"proposed"` \| `"approved"` \| `"rejected"` \| `"superseded"` |  | default `proposed` |
| `attested_by` | string \| null |  |  |
| `attested_at` | string (date-time) \| null |  |  |
| `created_at` | string (date-time) | yes |  |

## `attestations`: attestations.json

File: `schemas/attestations.schema.json`

### Root

attestations.json

| Field | Type | Req. | Description |
|---|---|---|---|
| `schema_version` | `"1.0"` |  | default `1.0` |
| `figures` | list of [FigureAttestation](#figureattestation) |  |  |

### FigureAttestation

| Field | Type | Req. | Description |
|---|---|---|---|
| `target_id` | string | yes |  |
| `attempt_job_id` | string | yes |  |
| `original_figure_sha256` | string \| null |  |  |
| `reproduced_figure_sha256` | string | yes |  |
| `verdict` | `"match"` \| `"mismatch"` | yes |  |
| `attested_by` | string | yes |  |
| `attested_at` | string (date-time) | yes |  |
| `note` | string |  | default `` |

## `verdict`: verdict.json (written with the report; also GET …/verdict)

File: `schemas/verdict.schema.json`

### Root

verdict.json (written with the report; also GET …/verdict). Counts of claims verified by running the authors' own code; the
exploratory comparison is kept apart from it, in comparison.json.

| Field | Type | Req. | Description |
|---|---|---|---|
| `schema_version` | `"1.0"` |  | default `1.0` |
| `policy` | `"reprocrowd-verdict/1"` |  | default `reprocrowd-verdict/1` |
| `track` | `"original_code"` |  | default `original_code` |
| `package_status` | `"reproduced_original"` \| `"reproduced_with_technical_adaptations"` \| `"reproduced_with_code_corrections"` \| `"partial_reproduction"` \| `"blocked"` \| `"failed_reproduction"` \| `"inconclusive"` \| `"stale_or_invalid"` | yes |  |
| `reason` | string | yes |  |
| `basis` | [VerdictBasis](#verdictbasis) | yes |  |
| `total_targets` | integer | yes |  |
| `disabled_targets` | list of string |  | targets disabled when the targets were frozen; not in the total |
| `counts` | map of integer | yes | number of targets per status, all five listed |
| `figures_pending_visual` | integer |  | default `0` |
| `provenance_counts` | map of integer |  |  |
| `blockers` | list of [Blocker](#blocker) |  |  |
| `confined` | boolean \| null |  | every step of the run was confined by an OS sandbox; null: no run |
| `claim_determinism_status` | string \| null |  |  |
| `claims` | list of [ClaimVerdict](#claimverdict) |  |  |

### ClaimVerdict

| Field | Type | Req. | Description |
|---|---|---|---|
| `target_id` | string | yes |  |
| `external_id` | string \| null |  |  |
| `type` | `"number"` \| `"categorical"` \| `"table"` \| `"figure"` | yes |  |
| `status` | `"verified"` \| `"verified_within_rounding"` \| `"different_specification"` \| `"unverifiable_blocked"` \| `"failed_verification"` | yes |  |
| `reason` | string | yes |  |
| `match_basis` | `"exact"` \| `"rounded"` \| `"tie"` \| `"bound_satisfied"` \| `"categorical_exact"` \| `"categorical_predicate"` \| `"figure_attested"` \| null |  | verified claims: how the value matches the printed one |
| `bound_satisfied` | boolean |  | the claim states a bound (p < .001), or a table contains one, and the value satisfies it; default `False` |
| `provenance` | `"unmodified_author_code"` \| `"technical_adaptation"` \| `"code_correction"` \| `"translated"` \| `"reconstructed"` \| null |  | from the run and patch records of the entrypoint and everything upstream of it |
| `entrypoint` | string \| null |  |  |
| `artifact_relpath` | string \| null |  |  |
| `artifact_sha256` | string \| null |  |  |
| `copied_from_workspace` | boolean |  | default `False` |
| `blocker_code` | string \| null |  | unverifiable claims: why, as a code |
| `observed_raw` | string \| null |  | value from the authors' output or a label computed by a reviewed predicate |
| `deviation` | number \| null |  | % deviation from the printed value, whatever the status |
| `figure_attestation` | [FigureAttestation](#figureattestation) \| null |  |  |

### VerdictBasis

What the verdict was computed from. A verdict whose basis no longer matches the package is out of date.

| Field | Type | Req. | Description |
|---|---|---|---|
| `policy` | `"reprocrowd-verdict/1"` |  | default `reprocrowd-verdict/1` |
| `compare_policy` | string |  | default `reprocrowd-compare/4` |
| `results_schema_sha256` | string \| null |  |  |
| `target_set_sha256` | string \| null |  |  |
| `original_code_sha256` | string \| null |  |  |
| `attempt_job_id` | string \| null |  |  |
| `results_sha256` | string \| null |  |  |
| `attestations_sha256` | string \| null |  |  |
| `created_at` | string (date-time) | yes |  |

## `interpretation`: interpretation.json (opt-in LLM-assisted interpretive assessment)

File: `schemas/interpretation.schema.json`

### Root

interpretation.json: opt-in LLM-assisted interpretive assessment layered on top of deterministic results.

| Field | Type | Req. | Description |
|---|---|---|---|
| `schema_version` | `"1.0"` |  | default `1.0` |
| `policy` | `"reprocrowd-interpretation/1"` |  | default `reprocrowd-interpretation/1` |
| `advisory_notice` | string |  | default `Opt-in LLM-assisted interpretive assessment grounded in cited evidence from this package. Separate from and does not alter the deterministic comparison (comparison.json) or original-code verdict (verdict.json). Not peer review and not a certificate of scientific validity.` |
| `basis` | [InterpretationBasis](#interpretationbasis) | yes |  |
| `provenance` | [InterpretationProvenance](#interpretationprovenance) | yes |  |
| `overall_assessment` | `"conclusions_supported"` \| `"conclusions_supported_with_caveats"` \| `"conclusions_partially_supported"` \| `"conclusions_not_supported"` \| `"unassessable_blocked"` | yes |  |
| `executive_summary` | string | yes |  |
| `claim_assessments` | list of [ClaimAssessment](#claimassessment) |  |  |
| `false_assurance_flags` | list of [FalseAssuranceFlag](#falseassuranceflag) |  |  |
| `paper_error_candidates` | list of [PaperErrorCandidate](#papererrorcandidate) |  |  |
| `scope_and_limitations` | list of [ScopeNote](#scopenote) |  |  |

### CitedEvidence

Stored citation, checked by the backend against the context the model was sent.

| Field | Type | Req. | Description |
|---|---|---|---|
| `source` | `"paper"` \| `"run_log"` \| `"comparison"` \| `"verdict"` \| `"script"` \| `"reproduction_notes"` \| `"original_code"` \| `"evidence"` | yes | which artifact this evidence comes from |
| `locator` | string | yes | concrete locator, e.g. 'T046', 'ex-paper:sec3.p2.s1', 'run.log:L12-L16', 'E01', 'REPRODUCTION-NOTES.txt' |
| `quote` | string | yes | concise verbatim excerpt or concrete observed value/diagnostic from the cited source |
| `verbatim` | boolean | yes | the quote appears word for word (ignoring case, spacing and quote marks; parts joined by '…') in the context sent to the model; false: a paraphrase or a combination, not checked against the source |

### ClaimAssessment

Stored claim assessment enriched with backend-recorded deterministic statuses.

| Field | Type | Req. | Description |
|---|---|---|---|
| `title` | string | yes | short headline for this claim or group of related claims |
| `target_ids` | list of string | yes | frozen target IDs covered by this assessment (must match results_schema.json) |
| `reproducibility` | `"not_reproduced"` \| `"blocked_or_unverifiable"` \| `"reproduced_with_caveat"` \| `"reproduced_minor_difference"` | yes |  |
| `category` | `"genuine_numerical_discrepancy"` \| `"blocked_missing_materials"` \| `"blocked_environment_or_runtime"` \| `"specification_or_implementation_difference"` \| `"unit_or_label_mismatch"` \| `"paper_reporting_error"` \| `"minor_rounding_or_precision"` \| `"unverified_or_incomplete_extraction"` | yes | primary root cause of the discrepancy, block, or caveat |
| `impact` | `"material"` \| `"qualifying"` \| `"negligible"` \| `"undetermined"` | yes | whether this matters for the paper's reported scientific conclusions |
| `affects_headline_conclusion` | boolean | yes | true if this changes, undermines, or leaves unsupported a core headline claim of the paper |
| `explanation` | string | yes | grounded explanation of why the claim did not reproduce or diverged, and why its impact is rated as above |
| `paper_refs` | list of [Ref](#ref) |  | paper passages cited (extraction name + passage id) |
| `evidence` | list of [CitedEvidence](#citedevidence) | yes |  |
| `deterministic_statuses` | map of string |  | backend-populated map of target_id → recorded deterministic status (from comparison.json and/or verdict.json) |

### FalseAssuranceFlag

Stored false-assurance caveat enriched with backend-recorded deterministic statuses.

| Field | Type | Req. | Description |
|---|---|---|---|
| `title` | string | yes |  |
| `target_ids` | list of string | yes | frozen target IDs affected (must match results_schema.json) |
| `issue_type` | `"unit_or_scale"` \| `"estimator_or_method"` \| `"contrast_or_label"` \| `"variable_swap"` \| `"scope_boundary"` \| `"other"` | yes |  |
| `impact` | `"material"` \| `"qualifying"` \| `"negligible"` \| `"undetermined"` | yes |  |
| `explanation` | string | yes | why the apparent numeric match/tolerance hides a meaningful caveat |
| `paper_refs` | list of [Ref](#ref) |  |  |
| `evidence` | list of [CitedEvidence](#citedevidence) | yes |  |
| `deterministic_statuses` | map of string |  | backend-populated map of target_id → recorded deterministic status |

### InterpretationBasis

Deterministic artifacts this interpretation was generated from; any drift makes the interpretation stale.

| Field | Type | Req. | Description |
|---|---|---|---|
| `policy` | `"reprocrowd-interpretation/1"` |  | default `reprocrowd-interpretation/1` |
| `track` | `"recreation"` \| `"original_code"` \| null |  |  |
| `results_schema_sha256` | string \| null |  |  |
| `results_sha256` | string \| null |  |  |
| `comparison_content_sha256` | string \| null |  | canonical hash of comparison.json excluding basis timestamps |
| `verdict_content_sha256` | string \| null |  | canonical hash of verdict.json excluding basis timestamps |
| `original_code_sha256` | string \| null |  |  |
| `attestations_sha256` | string \| null |  |  |
| `run_job_id` | string \| null |  |  |
| `compare_rounding` | `"reported"` \| integer \| null |  |  |
| `compare_threshold` | number \| null |  |  |
| `context_sha256` | string \| null |  | hash of the evidence sent to the model (paper excerpts, targets, comparison, verdict, execution evidence, scripts, plan, log): any change to it makes the interpretation stale |
| `created_at` | string (date-time) | yes |  |

### InterpretationProvenance

Which LLM profile, model, prompt template, and package files produced this interpretation.

| Field | Type | Req. | Description |
|---|---|---|---|
| `llm_call_id` | string | yes | id under llm-calls/ for full prompt/output audit trail |
| `profile` | string | yes |  |
| `model` | string | yes |  |
| `effort` | string | yes |  |
| `template` | `"default"` \| `"custom"` | yes |  |
| `instructions` | string |  | default `` |
| `generated_at` | string (date-time) | yes |  |
| `duration_ms` | integer | yes |  |
| `sources_consulted` | list of string |  | package-relative files included in the prompt context |

### PaperErrorCandidate

Stored paper-error candidate enriched with backend-recorded deterministic statuses.

| Field | Type | Req. | Description |
|---|---|---|---|
| `title` | string | yes |  |
| `target_ids` | list of string |  | related frozen target IDs, if any |
| `reported_in_paper` | string | yes | exact value or statement printed in the paper |
| `evidence_of_error` | string | yes | concrete internal contradiction or computational evidence (e.g. estimate outside paper's own CI, prose vs table mismatch, arithmetic impossibility) |
| `impact` | `"material"` \| `"qualifying"` \| `"negligible"` \| `"undetermined"` | yes |  |
| `paper_refs` | list of [Ref](#ref) |  |  |
| `evidence` | list of [CitedEvidence](#citedevidence) | yes |  |
| `deterministic_statuses` | map of string |  | backend-populated map of target_id → recorded deterministic status |

### ScopeNote

Stored scope/limitation note.

| Field | Type | Req. | Description |
|---|---|---|---|
| `topic` | string | yes |  |
| `summary` | string | yes |  |
| `impact` | `"material"` \| `"qualifying"` \| `"negligible"` \| `"undetermined"` | yes |  |
| `target_ids` | list of string |  |  |
| `paper_refs` | list of [Ref](#ref) |  |  |
| `evidence` | list of [CitedEvidence](#citedevidence) |  |  |

## `interpretation-llm-output`: output of the interpretive-reporting prompt

File: `schemas/interpretation-llm-output.schema.json`

### Root

Structured JSON returned by the interpretive-reporting LLM prompt.

| Field | Type | Req. | Description |
|---|---|---|---|
| `overall_assessment` | `"conclusions_supported"` \| `"conclusions_supported_with_caveats"` \| `"conclusions_partially_supported"` \| `"conclusions_not_supported"` \| `"unassessable_blocked"` | yes |  |
| `executive_summary` | string | yes | 2-6 sentence synthesis: what reproduced, what did not and why, and whether deviations alter the scientific conclusions |
| `claim_assessments` | list of [ClaimAssessmentLlm](#claimassessmentllm) |  | assessments of non-reproducible, deviating, within-tolerance, blocked, failed, or caveated claims |
| `false_assurance_flags` | list of [FalseAssuranceFlagLlm](#falseassuranceflagllm) |  | numeric matches or within-tolerance rows that hide unit, estimator, variable-swap, contrast-label, or scope caveats |
| `paper_error_candidates` | list of [PaperErrorCandidateLlm](#papererrorcandidatellm) |  | suspected reporting errors or internal inconsistencies in the paper itself (include only with strong concrete evidence) |
| `scope_and_limitations` | list of [ScopeNoteLlm](#scopenotellm) |  | scope boundaries (e.g. recreation vs original code, supplied workbook vs external cohorts, repairs/ports, missing raw data, confinement/determinism caveats) |

### ClaimAssessmentLlm

LLM assessment of a non-reproducible, deviating, blocked, or caveated claim (or homogeneous group of claims).

| Field | Type | Req. | Description |
|---|---|---|---|
| `title` | string | yes | short headline for this claim or group of related claims |
| `target_ids` | list of string | yes | frozen target IDs covered by this assessment (must match results_schema.json) |
| `reproducibility` | `"not_reproduced"` \| `"blocked_or_unverifiable"` \| `"reproduced_with_caveat"` \| `"reproduced_minor_difference"` | yes |  |
| `category` | `"genuine_numerical_discrepancy"` \| `"blocked_missing_materials"` \| `"blocked_environment_or_runtime"` \| `"specification_or_implementation_difference"` \| `"unit_or_label_mismatch"` \| `"paper_reporting_error"` \| `"minor_rounding_or_precision"` \| `"unverified_or_incomplete_extraction"` | yes | primary root cause of the discrepancy, block, or caveat |
| `impact` | `"material"` \| `"qualifying"` \| `"negligible"` \| `"undetermined"` | yes | whether this matters for the paper's reported scientific conclusions |
| `affects_headline_conclusion` | boolean | yes | true if this changes, undermines, or leaves unsupported a core headline claim of the paper |
| `explanation` | string | yes | grounded explanation of why the claim did not reproduce or diverged, and why its impact is rated as above |
| `paper_refs` | list of [Ref](#ref) |  | paper passages cited (extraction name + passage id) |
| `evidence` | list of [EvidenceExcerpt](#evidenceexcerpt) | yes | at least one concrete grounded evidence citation |

### EvidenceExcerpt

A grounded citation to a specific artifact, log line, target row, or passage in the package.

| Field | Type | Req. | Description |
|---|---|---|---|
| `source` | `"paper"` \| `"run_log"` \| `"comparison"` \| `"verdict"` \| `"script"` \| `"reproduction_notes"` \| `"original_code"` \| `"evidence"` | yes | which artifact this evidence comes from |
| `locator` | string | yes | concrete locator, e.g. 'T046', 'ex-paper:sec3.p2.s1', 'run.log:L12-L16', 'E01', 'REPRODUCTION-NOTES.txt' |
| `quote` | string | yes | concise verbatim excerpt or concrete observed value/diagnostic from the cited source |

### FalseAssuranceFlagLlm

A numeric match or within-tolerance result that still carries a substantive unit, estimator, labeling, or scope caveat.

| Field | Type | Req. | Description |
|---|---|---|---|
| `title` | string | yes |  |
| `target_ids` | list of string | yes | frozen target IDs affected (must match results_schema.json) |
| `issue_type` | `"unit_or_scale"` \| `"estimator_or_method"` \| `"contrast_or_label"` \| `"variable_swap"` \| `"scope_boundary"` \| `"other"` | yes |  |
| `impact` | `"material"` \| `"qualifying"` \| `"negligible"` \| `"undetermined"` | yes |  |
| `explanation` | string | yes | why the apparent numeric match/tolerance hides a meaningful caveat |
| `paper_refs` | list of [Ref](#ref) |  |  |
| `evidence` | list of [EvidenceExcerpt](#evidenceexcerpt) | yes |  |

### PaperErrorCandidateLlm

A suspected reporting error, typo, or internal inconsistency in the published paper itself.

| Field | Type | Req. | Description |
|---|---|---|---|
| `title` | string | yes |  |
| `target_ids` | list of string |  | related frozen target IDs, if any |
| `reported_in_paper` | string | yes | exact value or statement printed in the paper |
| `evidence_of_error` | string | yes | concrete internal contradiction or computational evidence (e.g. estimate outside paper's own CI, prose vs table mismatch, arithmetic impossibility) |
| `impact` | `"material"` \| `"qualifying"` \| `"negligible"` \| `"undetermined"` | yes |  |
| `paper_refs` | list of [Ref](#ref) |  |  |
| `evidence` | list of [EvidenceExcerpt](#evidenceexcerpt) | yes |  |

### ScopeNoteLlm

A study-level or workflow-level scope boundary or limitation affecting interpretation.

| Field | Type | Req. | Description |
|---|---|---|---|
| `topic` | string | yes |  |
| `summary` | string | yes |  |
| `impact` | `"material"` \| `"qualifying"` \| `"negligible"` \| `"undetermined"` | yes |  |
| `target_ids` | list of string |  |  |
| `paper_refs` | list of [Ref](#ref) |  |  |
| `evidence` | list of [EvidenceExcerpt](#evidenceexcerpt) |  |  |
