"""Problem types (RFC 9457). Every error response is application/problem+json with
``type`` = /v1/problems/<code>, which resolves to the entry below."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

# code → (HTTP status, title)
CATALOG: dict[str, tuple[int, str]] = {
    # requests
    "target_contradiction": (422, "Printed number, value, comparator or precision contradict each other"),
    "report_stale": (409, "Results or targets changed; regenerate the report and archive"),
    "run_stale": (409, "Analysis code or inputs changed since the last run; run the analysis again, then refresh the report and archive"),
    "interpretation_invalid": (409, "interpretation.json can't be read; regenerate or remove it"),
    "doi_changed": (409, "The package's DOI changed while it was being submitted; try again"),
    "interpretation_prompt_unavailable": (409, "The prompt saved with this interpretive assessment is missing or no longer matches it"),
    "interpretation_changed": (409, "The interpretive assessment was removed or replaced while another was being generated"),
    "descriptive_inputs_missing": (409, "A Track A descriptive check requires readable paper text and at least one readable author script in inputs/"),
    "descriptive_invalid": (409, "descriptive.json can't be read; regenerate or remove it"),
    "descriptive_changed": (409, "The descriptive reproducibility check was removed or replaced while another was being generated"),
    "exec_restriction_unsupported": (409, "This profile cannot restrict analysis execution"),
    "request_invalid": (422, "The request body or parameters don't match the API schema"),
    "unauthorized": (401, "Missing or wrong bearer token"),
    "precondition_failed": (412, "If-Match doesn't match the package's current ETag"),
    "not_found": (404, "No such resource"),
    "method_not_allowed": (405, "Method not allowed on this resource"),
    "internal_error": (500, "Unexpected server error"),
    "archive_inventory_mismatch": (500, "The ZIP made doesn't describe its own files"),
    "ro_crate_invalid": (500, "The ZIP's ro-crate-metadata.json failed offline validation"),
    # packages and paths
    "baseline_missing": (409, "This package has no pure AI baseline"),
    "baseline_corrupt": (409, "The baseline cannot be restored safely"),
    "baseline_inputs_changed": (409, "Package inputs differ from the baseline"),
    "invalid_path": (400, "Invalid package-relative path"),
    "path_not_allowed": (403, "Path is outside the configured allowed roots"),
    "not_a_file": (400, "The path is not a readable file"),
    "package_exists": (409, "A package is already registered or present at this path"),
    "folder_not_empty": (409, "The folder exists and is not empty"),
    "package_missing": (410, "The registered package folder no longer exists"),
    "package_read_only": (409, "The package is at an older version and opens read-only; start a new reproduction to change it"),
    "package_version_unsupported": (409, "The package's format version is unsupported or can't be read by this backend"),
    "package_version_newer": (409, "The package is at a version newer than this backend; update ReproCrowd"),
    "paper_exists": (409, "The folder is already a reproduction folder (paper.json)"),
    "paper_invalid": (409, "The folder's paper.json can't be read"),
    "invalid_filename": (400, "Unusable upload file name"),
    "upload_too_large": (413, "The upload exceeds the configured size limit"),
    "directory_too_large": (422, "Too many files in the directory"),
    "directory_empty": (422, "The directory contains no regular files"),
    # metadata
    "invalid_identifier": (400, "Unrecognized work identifier"),
    "no_identifier": (400, "No identifier given and the package has none"),
    "metadata_exists": (409, "Metadata was already retrieved; replace it with PUT"),
    "identifier_conflict": (409, "The package was created for a different identifier; replace it with PUT"),
    "metadata_missing": (409, "Retrieve the OpenAlex metadata first"),
    "openalex_not_found": (404, "OpenAlex has no work for this identifier"),
    "openalex_failed": (502, "OpenAlex could not be reached or returned an error"),
    # full texts and extractions
    "integrity_check_failed": (422, "The file failed its format's integrity check"),
    "duplicate_fulltext": (409, "An identical full text is already in the package"),
    "download_failed": (502, "The candidate could not be downloaded"),
    "jats_check_failed": (502, "A source of JATS XML (Europe PMC, PLOS) could not be reached to check for it"),
    "in_use": (409, "Other items depend on this resource"),
    "unknown_converter": (400, "No such converter"),
    "converter_not_configured": (409, "The converter is not configured in the service"),
    "not_convertible": (422, "Converters take PDF full texts"),
    "conversion_failed": (502, "The converter failed"),
    "conversion_timeout": (504, "The converter exceeded its timeout"),
    "not_parseable": (422, "This format can't be parsed into the document schema"),
    "parse_failed": (422, "The file could not be converted into a valid document"),
    "extraction_exists": (409, "An extraction with this name exists; replace it with PUT"),
    "name_taken": (409, "The name belongs to a different kind of resource"),
    "no_sources": (400, "No source full texts given"),
    "unknown_ids": (422, "Ids are not in the extraction"),
    # LLM calls
    "unknown_profile": (400, "No LLM profile with this name is configured"),
    "images_unsupported": (409, "The selected LLM profile cannot take images"),
    "unknown_recipe": (400, "No extraction recipe with this name is registered for this task"),
    "model_missing": (409, "Neither the profile nor the request names a model; runs never use a CLI's default model"),
    "model_not_passed": (409, "The profile's command line has no {model} placeholder, so the CLI would use its own default"),
    "effort_missing": (409, "The profile names no effort level; runs never use a CLI's default effort"),
    "effort_not_passed": (409, "The profile's command line has no {effort} placeholder, so the CLI would use its own default"),
    "llm_call_failed": (502, "The LLM command could not start or exited with an error"),
    "llm_timeout": (504, "The LLM call exceeded the profile's timeout"),
    "llm_call_cancelled": (409, "The LLM call was cancelled"),
    "extraction_changed": (409, "The extraction changed while the model read it; nothing was added"),
    "extraction_replaced": (409, "A cited extraction was replaced after the targets or the plan were frozen"),
    "invalid_number": (422, "Snapshot numbers start at 1"),
    "snapshot_exists": (409, "An extraction snapshot with this number already exists"),
    "llm_output_invalid": (422, "The LLM call succeeded but its output is not valid (see stage and errors)"),
    # inputs
    "invalid_archive": (422, "The zip archive is corrupt or unsafe"),
    "archive_too_large": (422, "The zip archive unpacks to too many files or bytes"),
    "archive_member": (409, "Archive members can't be deleted; mark them unused"),
    # targets and actions
    "schema_invalid": (422, "The item doesn't satisfy its schema"),
    "invalid_reference": (422, "References (text, inputs, targets, actions) don't resolve"),
    "llm_entry": (409, "LLM entries are disabled, not deleted"),
    "manual_item": (409, "Not applicable to items added by hand"),
    "reason_without_disable": (422, "A reason is given only when leaving an item out"),
    "no_cited_targets": (409, "No target has a place in the paper yet"),
    "nothing_to_link": (409, "There are fewer than two printed numbers among the targets"),
    "no_steps": (409, "There are no analysis steps yet"),
    "quote_not_found": (422, "The quoted words are not in the passage"),
    "links_contradict": (409, "Two numbers would be linked through another one and also separated"),
    "duplicate_external_id": (409, "The external id is repeated, or already stands for another target"),
    # original code (Track A)
    "track_mismatch": (409, "Not available in this package's track"),
    "track_exec_disallowed": (409, "Agents may not execute code in original-code packages"),
    "patch_stale": (409, "The file, the inputs or other patches changed since the patch was proposed"),
    "patch_apply_failed": (422, "The patch doesn't apply to the file"),
    "patch_requires_output_changing": (422, "The patch must be marked as changing outputs"),
    "port_unapproved": (409, "A translated script must be approved before it can run"),
    "mapping_stale": (409, "The configuration or frozen targets changed during review"),
    "blocker_not_declarable": (422, "Only a blocker a person may declare can be accepted; dismiss this suggestion instead"),
    "port_stale": (409, "The translated script or original changed since approval"),
    "library_unusable": (409, "The package's own library folder can't be used"),
    "isolation_unavailable": (409, "The required sandbox isn't available on this machine"),
    "original_code_blocked": (409, "The authors' code can't be run; see the blockers"),
    "staging_collision": (409, "Two inputs would be staged at the same path"),
    "figure_not_reproduced": (409, "The latest run has no reproduced figure for this target"),
    "review_stale": (409, "The Computational verdict has changed or cannot be endorsed"),
    "attestation_stale": (409, "The run or a figure changed since it was reviewed"),
    "redistribution_restricted": (409, "The source's licence doesn't allow redistributing the inputs"),
    "repair_patch_unavailable": (409, "The approved repairs can't be published as a patch that replays to the staged code"),
    "repair_patch_unusable": (409, "Without the inputs, the patch of the repaired code doesn't say where to get the originals"),
    # scripts
    "unknown_template": (400, "No such master-script template"),
    "nothing_to_script": (422, "At least one enabled target and one enabled action are needed"),
    "script_modified": (409, "Generated files were modified; pass on_modified=keep or overwrite"),
    "script_missing": (409, "Create the master script (or freeze original-code targets) first"),
    "results_missing": (409, "outputs/results.json does not exist; run the analysis first"),
    "run_required": (409, "The first attempt is compared on the results of its latest run; run the master script first"),
    "blinding_leak": (409, "The first attempt's coding agent would see an expected value; remove it or start without blinding"),
    "first_attempt": (409, "The first attempt has no rationale: it is what the paper's description gave"),
    "package_invalid": (409, "The package doesn't validate"),
    "report_missing": (409, "Create the report first"),
    "comparison_missing": (409, "Create a report with a comparison first"),
    "archive_missing": (409, "Create the archive first"),
    "targets_not_frozen": (409, "Freeze at least one target into results_schema.json before exporting an extraction package"),
    "targets_exist": (409, "Package already has targets; pass overwrite=true to replace them"),
    "extraction_archive_invalid": (422, "The extraction archive failed validation"),
    "extraction_archive_missing": (409, "Create the extraction archive first"),
    # figure crops
    "not_a_figure_target": (422, "Crops are made for figure targets"),
    "no_figure_reference": (422, "The target doesn't reference a figure"),
    "no_coordinates": (422, "The figure can't be located in the PDF"),
    "pdf_unknown": (409, "Can't tell which PDF the coordinates refer to; name it"),
    # package database
    "database_not_configured": (409, "No package database is configured"),
    "database_unreachable": (502, "The package database could not be reached"),
    "database_error": (502, "The package database returned an unexpected answer"),
    "no_doi": (409, "Only packages for a paper with a DOI can be submitted"),
    "run_not_succeeded": (409, "The last run (of the master script, or the authors' code) must have succeeded"),
    "archive_stale": (409, "The package changed since the archive was made"),
    "paper_access_changed": (409, "The source no longer confirms the archived PDF's licence"),
    "paper_scan_failed": (409, "Could not check the paper for verbatim passages"),
    "verbatim_overlap": (409, "A shareable file or note repeats a passage of the paper"),
    "openalex_record_missing": (409, "No OpenAlex record (with a title) for the DOI"),
    "paper_sharing_undeclared": (409, "The paper's text comes from a local file; publishing needs the submitter's declaration that the results may be shared"),
    "paper_sharing_changed": (409, "The declaration for the paper file changed after the draft was uploaded"),
    "paper_sharing_stale": (409, "The declaration for the paper file is out of date (the text or the DOI changed)"),
    "results_permission_missing": (422, "The declaration needs permission to share the results"),
    "paper_not_local": (409, "The paper's text was retrieved for its DOI; no declaration is needed"),
    "paper_version_missing": (422, "Say which version of the paper the file is"),
    "paper_version_without_doi": (422, "A paper without a DOI gives its version as part of its source"),
    "paper_source_with_doi": (422, "A source is only for a paper without a DOI"),
    "paper_source_missing": (422, "A paper without a DOI needs its source and version"),
    "paper_doi_mismatch": (409, "The paper file doesn't match its DOI's record; correct the DOI or confirm the file"),
    "title_too_short": (422, "Give the paper's title to look for its DOI"),
    "duplicate_submission": (409, "An identical package was submitted before"),
    "submission_rejected": (422, "The database refused the package"),
    "database_token_invalid": (403, "The package database didn't accept the database token; sign in to it again"),
    "database_forbidden": (403, "The package database refused this account (e.g. suspended)"),
    # Zenodo
    "zenodo_token_missing": (400, "A Zenodo access token is needed"),
    "zenodo_token_invalid": (403, "Zenodo didn't accept the access token (scopes deposit:write and deposit:actions, on this server)"),
    "zenodo_creators_missing": (422, "The deposit needs at least one creator"),
    "submitter_orcid_missing": (422, "Publishing needs the ORCID iD of the responsible submitter (the first creator)"),
    "orcid_invalid": (422, "Not a valid ORCID iD (form or check digit)"),
    "zenodo_rejected": (422, "Zenodo refused the deposit's metadata"),
    "zenodo_unreachable": (502, "Zenodo could not be reached"),
    "zenodo_error": (502, "Zenodo returned an unexpected answer"),
    "deposit_not_draft": (409, "Only a draft deposit can be published or discarded"),
    "deposit_server_unknown": (409, "The deposit is recorded on a server other than the configured Zenodo server"),
    # GitHub pilots
    "github_token_missing": (400, "A GitHub token is needed"),
    "github_token_invalid": (403, "GitHub didn't accept the token"),
    "github_forbidden": (403, "GitHub refused the request; submitting needs a public pilots repository and a login that can fork it"),
    "github_rejected": (422, "GitHub rejected the request"),
    "github_rate_limited": (429, "GitHub's rate limit was reached; try again later"),
    "github_unreachable": (502, "GitHub could not be reached"),
    "github_error": (502, "GitHub returned an unexpected answer"),
    "pilot_asset_too_large": (422, "A pilot run's files, pilot.json included, must total at most 200 MiB"),
    "pilot_other_login": (409, "The run was submitted from another GitHub account, whose repository its comment names; log in as that account to resume"),
    "pilot_release_mismatch": (409, "The run's release on GitHub holds different files; published releases are never changed"),
    # jobs
    "job_running": (409, "Another job is running in this package"),
    "job_finished": (409, "The job is not running"),
    "job_elsewhere": (409, "The job runs in another process; cancel it there"),
    "job_start_failed": (502, "The job's command could not be started"),
    "program_not_found": (409, "The program the template runs (Python, R, Snakemake) isn't installed or can't be found"),
    # automated workflow (statuses of a pass; the pause and failure codes are in its `problem`, documented here too)
    "automation_running": (409, "The automated workflow or an extraction is already running in this package"),
    "automation_paused": (409, "The automated workflow is paused or interrupted; resume it or discard it before starting again"),
    "automation_not_resumable": (409, "There is no paused, interrupted, failed or cancelled automated workflow to resume"),
    "automation_stopping": (503, "The service is stopping"),
    "automation_elsewhere": (409, "The automated workflow runs in another process; cancel it there"),
    "automation_interrupted": (409, "The process running the automated workflow stopped; resume it explicitly"),
    "automation_cancelled": (409, "The automated workflow was cancelled"),
    "source_missing": (409, "No parsed full text to extract targets and actions from"),
    "source_ambiguous": (409, "Several extractions: choose the one to extract from"),
    "inputs_missing": (409, "Add the study's data before recreating the analysis"),
    "targets_empty": (409, "No enabled targets; add or enable some (they are not extracted again over a person's choices)"),
    "actions_empty": (409, "No enabled analysis steps; add or enable some (they are not extracted again over a person's choices)"),
    "targets_review": (409, "Paused for the person's review of the targets; resume to continue with the edited targets"),
    "script_stale": (409, "The master script was edited and no longer matches the targets or steps; regenerate it or undo the changes"),
    "codegen_failed": (502, "Code generation ended without success"),
    "todo_remaining": (409, "The coding agent left TODO(LLM): markers; the analysis is not run with unimplemented steps"),
    "execution_consent_required": (409, "Running the analysis needs explicit consent"),
    "run_failed": (409, "The analysis run did not succeed"),
    "outputs_invalid": (409, "The run's outputs/results.json is missing or doesn't match the targets"),
    "run_stopped": (409, "The run was cancelled or interrupted; no report was written"),
    "dependency_install_failed": (502, "The packages the scripts need could not be installed"),
    "original_code_setup_required": (409, "Set up the authors' code (entrypoints and mappings) first"),
    "mapping_review_required": (409, "Changed targets cleared mapping confirmations; review the mappings"),
    # data & code acquisition (metacheck-style)
    "no_fulltext": (409, "Add a full text to scan first"),
    "unknown_repository": (400, "No acquisition adapter for this repository"),
    "acquire_not_found": (404, "The repository has no such record or file"),
    "acquire_too_large": (413, "The repository file exceeds the download budget"),
    "acquire_ambiguous": (409, "The link could name more than one branch, tag or folder of the repository"),
    "acquire_unsupported": (422, "The link names a release asset, archive or other revision the app can't fetch as repository files"),
    "acquire_failed": (502, "The repository could not be reached or returned an error"),
}

STATUS_CODES = {404: "not_found", 405: "method_not_allowed", 401: "unauthorized"}


class Problem(BaseModel):
    """RFC 9457 problem details, with ReproCrowd extension members."""

    model_config = ConfigDict(extra="allow")

    type: str = Field(description="URI of the problem type: /v1/problems/<code>")
    title: str
    status: int
    detail: str
    instance: str | None = Field(default=None, description="request path")
    code: str = Field(description="machine-readable problem code")
    request_id: str | None = None


class ProblemType(BaseModel):
    code: str
    status: int
    title: str


def problem_types() -> list[ProblemType]:
    return [ProblemType(code=c, status=s, title=t) for c, (s, t) in CATALOG.items()]
