"""Live and archived evidence of what the local process actually ran."""
import json
from pathlib import Path
from typing import Any

from . import files, jobs, recreation
from .curation import canonical_sha256, load_frozen
from .errors import ApiError, conflict
from .package import Package, sha256_file, atomic_write
from .schemas.common import now
from .schemas.evidence import ExecutionEvidence, TargetEvidence
from .schemas.manifest import OtherMeta

LOG_LIMIT = 5 * 1024 * 1024


def digest(pkg: Package, path: str) -> str | None:
    p = pkg.path(path)
    return f"sha256:{sha256_file(p)}" if p.is_file() else None


#: Fields of a launched file that change no run. Editing them leaves the run current (the report still goes stale), unless the
#: run was recorded with the hash of the file's bytes (before launch hashes existed): any change to the bytes makes that run stale.
#: original_code.json: blockers say why claims can't be checked, and the verdict reads the current ones; the source bundle's
#: locator says where the authors' deposit can be obtained (repairs/patch.json names it).
NOT_LAUNCHED = ("blockers", "suggested_blockers")
NOT_LAUNCHED_SOURCE = ("source_url", "repository", "record_id", "commit", "archive_name", "archive_sha256")
#: results_schema.json: the selection records which extracted targets were left out and why, the bundles which findings the targets
#: belong to. No script reads either.
NOT_LAUNCHED_SCHEMA = ("selection", "bundles")


def _launched(data: dict) -> dict:
    out = {k: v for k, v in data.items() if k not in NOT_LAUNCHED}
    if isinstance(out.get("source_bundle"), dict):
        out["source_bundle"] = {k: v for k, v in out["source_bundle"].items() if k not in NOT_LAUNCHED_SOURCE}
    return out


def _json(pkg: Package, path: str) -> dict | None:
    try:
        data = json.loads(pkg.path(path).read_bytes())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _spec(pkg: Package) -> dict | None:
    return _json(pkg, "original_code.json")


def launch_digest(pkg: Package, path: str) -> str | None:
    """The hash of what a run is launched from: the bytes, except for original_code.json and results_schema.json, whose hash
    leaves out what changes no run (falling back to the bytes if the file can't be read as a JSON object)."""
    h = digest(pkg, path)
    if h is None or path not in ("original_code.json", "results_schema.json") or (data := _json(pkg, path)) is None:
        return h
    try:
        if path == "original_code.json":
            return "launch2-" + canonical_sha256(_launched(data))
        return "launch-" + canonical_sha256({k: v for k, v in data.items() if k not in NOT_LAUNCHED_SCHEMA})
    except ValueError:  # not hashable as JSON (NaN)
        return h


def _earlier_launch_digests(pkg: Package) -> set[str]:
    """What runs recorded before the current launch hash hold for original_code.json while it is unchanged: the bytes' hash,
    or the hash without blockers only."""
    out = {h} if (h := digest(pkg, "original_code.json")) else set()
    if (data := _spec(pkg)) is not None:
        try:
            out.add("launch-" + canonical_sha256({k: v for k, v in data.items() if k not in NOT_LAUNCHED}))
        except ValueError:
            pass
    return out


#: Documentation a recreation run never reads: Markdown and reStructuredText notes, and the usual read-me, licence and notice
#: files. Only outside inputs/: a text file registered as an input is data, whatever its name.
_DOC_SUFFIXES = {".md", ".markdown", ".rst"}
_DOC_NAMES = {"readme", "readme.txt", "agent_prompt.md", "license", "license.txt", "copying", "copying.txt", "notice", "notice.txt"}
#: What the app writes at the top of a recreation package, never analysis code: an unregistered copy (before a sync) adds no file
#: to what the run launched from. results_schema.json and analysis_plan.json are in the snapshot by name.
_NON_ANALYSIS_TOP = {
    "report.html", "comparison.json", "verdict.json", "interpretation.json", "descriptive.json", "inputs.json", "licenses.json",
    "attempts.json", "other_track.json", "targets.json", "actions.json", "provisional.json", "attestations.json", "original_code.json",
    "repairs.json", "REPRODUCTION-NOTES.txt",
}
_NON_ANALYSIS_PREFIXES = ("inputs/", "outputs/", "evidence/", "extractions/", "fulltext/", "fulltexts/", "metadata/", "figures/", "schemas/")


def is_documentation(rel: str) -> bool:
    """A non-executable documentation file. Never asked of a resource of kind input: a text file used as data is an input."""
    p = Path(rel)
    return p.suffix.lower() in _DOC_SUFFIXES or p.name.lower() in _DOC_NAMES


def _analysis_file(rel: str) -> bool:
    """A recreation's file outside inputs/ that a run may execute or read: code, scripts, settings such as requirements.txt."""
    return not rel.startswith(_NON_ANALYSIS_PREFIXES) and rel not in _NON_ANALYSIS_TOP and not is_documentation(rel)


def snapshot(pkg: Package) -> dict[str, str]:
    """What a run is launched from, by role and use: the code, the inputs it uses, and the plan and targets. Documentation is left
    out, so editing it requires no new run (only a new report and archive). A recreation's files on disk count before a sync
    registers them, so a new helper script added after the run is seen as added."""
    m = pkg.load()
    if m.reprocrowd.track == "original_code":
        from .original_code import load_spec, ported_paths, used_inputs

        paths = {"results_schema.json", "original_code.json", "repairs.json", "REPRODUCTION-NOTES.txt"}
        paths.update(r.path for r in used_inputs(m))
        try:  # only the translations a run would stage: an unused draft under ports/ changes nothing
            paths.update(ported_paths(load_spec(pkg), enabled_only=True))
        except ValueError:
            pass  # an unreadable original_code.json has another hash than the run's, and the verdict reports it
        return {p: h for p in sorted(paths) if (h := launch_digest(pkg, p)) is not None}
    paths = {"results_schema.json", "analysis_plan.json"}
    for r in m.resources:
        if r.reprocrowd.kind == "input" and recreation.selected(pkg, r):
            paths.add(r.path)
        elif r.reprocrowd.kind in ("script", "code") and not r.path.startswith(("inputs/", "outputs/", "evidence/")) and not is_documentation(r.path):
            paths.add(r.path)
    paths.update(rel for rel in files.untracked(pkg, m) if _analysis_file(rel))
    return {p: h for p in sorted(paths) if (h := launch_digest(pkg, p)) is not None}


def launched_from(track: str, recorded: dict[str, str]) -> dict[str, str]:
    """A run's recorded snapshot as ``snapshot`` would take it now. Recreation runs from before documentation was left out
    (#116) also recorded README.md, AGENT_PROMPT.md and other notes outside inputs/; their edits never made a run stale."""
    if track == "original_code":
        return dict(recorded)
    return {p: h for p, h in recorded.items() if p.startswith("inputs/") or not is_documentation(p)}


def require_fresh_run(pkg: Package, *, live: ExecutionEvidence | None = None) -> ExecutionEvidence:
    """Refuse archiving or publishing when analysis code or inputs changed, were added or were removed since the latest run: a
    regenerated report can't establish what ran. No run, or one without a launch snapshot (older), has nothing to compare with."""
    ev = live if live is not None else collect(pkg)
    if ev.stale is None:
        return ev
    changed = sorted(set(ev.stale) | set(ev.added_since_run))
    if changed:
        shown = ", ".join(changed[:20]) + (", …" if len(changed) > 20 else "")
        raise conflict("run_stale", f"analysis code or inputs changed since the last run ({shown}); run the analysis again, then "
                                    "refresh the report and archive",
                       {"files": changed, "changed": list(ev.stale), "added": list(ev.added_since_run)})
    return ev


def latest_run(pkg: Package):
    return next((j for j in reversed(jobs.list_jobs(pkg)) if j.type == "run"), None)


def get(pkg: Package) -> ExecutionEvidence:
    """Only show a saved verdict that still agrees with both repeats and the current inputs."""
    from . import verdict

    with pkg.locked():
        ev = collect(pkg)
        if ev.track == "original_code" and pkg.path(verdict.FILE).is_file():
            try:
                ev.verdict_summary = verdict.summary(verdict.require_current(pkg, ev))
            except ApiError as exc:
                if exc.code != "report_stale":
                    raise
        return ev


def codegen_before(history: list, run) -> Any:
    """The code-generation job the latest run can rest on: the last that succeeded and finished before the run started. A later
    job, or one that failed, says nothing about the code that ran; a successful one says only that an agent's job ran on the code
    first, not who wrote each line."""
    if run is None:
        return None
    # created before the run too: finished_at is kept to the second, so a job started just after the run could read as finished first
    return next((j for j in reversed(history) if j.type == "codegen" and j.status == "succeeded" and j.finished_at is not None
                 and j.created_at < run.created_at and j.finished_at <= run.created_at), None)


def collect(pkg: Package) -> ExecutionEvidence:
    """Process facts used to compute a verdict, independent of any saved verdict."""
    from .run import frozen_targets, load_plan, RESULTS
    m = pkg.load()
    history = jobs.list_jobs(pkg)
    run = next((j for j in reversed(history) if j.type == "run"), None)
    ev = ExecutionEvidence(track=m.reprocrowd.track, stale_reason="no run")
    if ev.track == "original_code":
        ev.launch_basis = snapshot(pkg)
    if run:
        ev.run = {"id": run.id, "status": run.status, "exit_code": run.exit_code,
                  "created_at": run.created_at.isoformat(), "finished_at": run.finished_at.isoformat() if run.finished_at else None,
                  "command": run.request.get("command"), "template": run.request.get("template")}
        if "code_context" in run.request:
            ev.run["code_context"] = run.request["code_context"]
        if ev.track == "original_code":
            ev.run["assistants"] = [{"id": j.id, "code_context": j.request.get("code_context", "unknown")}
                                    for j in history if j.type == "original_code_assist" and j.created_at <= run.created_at]
        result = run.result
        if result and result.type == "run" and result.snapshot is not None:
            current = ev.launch_basis if ev.launch_basis is not None else snapshot(pkg)
            # older runs hold an earlier hash of original_code.json, and runs from before the selection was left out the bytes'
            # hash of results_schema.json: still current while it gives the same
            earlier = _earlier_launch_digests(pkg) if not result.snapshot.get("original_code.json", "").startswith("launch2-") else set()
            recorded = launched_from(ev.track, result.snapshot)
            ev.stale = [p for p, h in recorded.items() if current.get(p) != h and not (p == "original_code.json" and h in earlier)
                        and not (p == "results_schema.json" and digest(pkg, p) == h)]
            ev.added_since_run = sorted(set(current) - set(recorded))
            ev.stale_hashes = {p: current.get(p) for p in sorted(set(ev.stale) | set(ev.added_since_run))}
            ev.stale_reason = None
            if ev.track == "original_code":  # a run that could compute nothing wrote no results, and there must be none
                ev.results_match_run = digest(pkg, RESULTS) == result.results_sha256
            else:
                ev.results_match_run = digest(pkg, RESULTS) == result.results_sha256 if result.results_sha256 else False
            ev.determinism = result.claim_determinism or result.determinism
            ev.isolation = result.isolation
            ev.log_sha256 = result.log_sha256
        else:
            ev.stale_reason = ("run in progress" if run.status == "running" else
                               "no run result recorded (interrupted, or the run's bookkeeping failed)" if result is None else
                               "no snapshot (older run)")
        # A log edited after the run no longer matches its recorded hash; it is not offered as the run's log.
        ev.log_path = run.stdout if pkg.path(run.stdout).is_file() and (ev.log_sha256 is None or digest(pkg, run.stdout) == ev.log_sha256) else None
    cg = codegen_before(history, run)
    if cg:
        ev.codegen = {"id": cg.id, "status": cg.status, "finished_at": cg.finished_at.isoformat() if cg.finished_at else None,
                      # null when unknown (no result, or a job up to 1.3 that ran without git), never an empty list that reads as "nothing changed"
                      "changed_files": cg.result.changed_files if cg.result and cg.result.type == "codegen" else None,
                      "profile": cg.profile, "model": cg.request.get("model"), "model_used": cg.model_used, "allow_exec": cg.request.get("allow_exec"),
                      "exec_restriction": cg.request.get("exec_restriction", "unknown"),
                      "code_context": cg.request.get("code_context", "unknown"),
                      "code_files_on_disk": cg.request.get("code_files_on_disk", [])}
        if cg.vetting:  # absent for jobs recorded before the vetted-model list, so their evidence is unchanged
            ev.codegen["vetting"] = cg.vetting.model_dump(mode="json")
    ev.code_origin = "authors_code" if ev.track == "original_code" else "coding_agent_job" if cg else "not_recorded"
    if ev.track == "original_code":
        _original_code(pkg, ev, run)
        return ev
    if not pkg.path("results_schema.json").exists():
        return ev
    plan = load_plan(pkg)
    steps = {s.id: s for s in plan.steps} if plan else {}
    try:
        raw = pkg.read_json(RESULTS) if pkg.path(RESULTS).exists() else {}
    except ValueError:
        raw = {}
    results = raw.get("results") if isinstance(raw, dict) else None
    outputs = {r["id"]: r for r in results if isinstance(r, dict) and isinstance(r.get("id"), str)} if isinstance(results, list) else {}
    for t in frozen_targets(pkg):
        declared = outputs.get(t.id, {}).get("step")
        declared = declared if isinstance(declared, str) else None
        planned = next((s.id for s in steps.values() if t.id in s.produces and s.kind != "results"), None)
        if declared and plan is None:
            state = "declared_unchecked"  # no usable plan to check the declaration against
        elif declared:
            state = "declared_matches_plan" if declared in steps and t.id in steps[declared].produces else "declared_conflicts_plan"
        else:
            state = "planned_only" if planned else "none"
        ev.targets.append(TargetEvidence(target=t.id, refs=t.refs, step=declared or planned, step_evidence=state))
    return ev


def _original_code(pkg: Package, ev: ExecutionEvidence, run) -> None:
    """What the latest run recorded about the authors' code, and where each target's value was read."""
    from . import verdict
    from .original_code import load_spec

    result = run.result if run and run.result and run.result.type == "run" else None
    entries: dict[str, dict] = {}
    provenance: dict[str, str | None] = {}
    if result:
        ev.environment_snapshot, ev.claim_determinism = result.environment_snapshot, result.claim_determinism
        # without the rationales, which can quote the authors' code: REPRODUCTION-NOTES.txt discloses them with such lines removed
        ev.applied_patches = [{k: v for k, v in p.items() if k != "rationale"} for p in result.applied_patches]
        changing = verdict.changing_patch_ids(result.applied_patches)
        # provenance as the verdict names it: runs recorded before reprocrowd-verdict/2 used older names and let a translation hide a change
        ev.entrypoints = [e.model_copy(update={"error": verdict.public_text(pkg, e.error) if e.error else None,
                                               "provenance": verdict.claim_provenance(e, changing)}) for e in result.entrypoints]
        provenance = {e.id: e.provenance for e in ev.entrypoints}
        try:
            entries = {x["target_id"]: x for x in pkg.read_json(result.extraction_file or "")["entries"]}
        except (ApiError, OSError, ValueError, KeyError, TypeError):
            entries = {}  # verdict.evaluate reports it
    try:
        frozen, spec = load_frozen(pkg), load_spec(pkg)
    except ValueError:
        return  # validation and the verdict report it
    mapped = {x.target_id: x for x in spec.mappings} if spec else {}
    for t in frozen.results if frozen else []:
        raw, m = entries.get(t.id), mapped.get(t.id)
        x = raw if isinstance(raw, dict) else None
        ev.targets.append(TargetEvidence(
            target=t.id, refs=t.refs, step=m.entrypoint if m else None,
            step_evidence="not_extracted" if x is None else "extracted" if x.get("ok") is True else "extraction_failed",
            artifact_relpath=m.artifact_relpath if m else None,
            artifact_sha256=x.get("artifact_sha256") if x and isinstance(x.get("artifact_sha256"), str) else None,
            copied_from_workspace=x.get("copied_from_workspace") if x and isinstance(x.get("copied_from_workspace"), bool) else None,
            provenance=(provenance[x["entrypoint"]] if isinstance(x.get("entrypoint"), str) and x["entrypoint"] in provenance else x.get("provenance"))
            if x and isinstance(x.get("provenance"), str) else None,
            error_code=x.get("error_code") if x and isinstance(x.get("error_code"), str) else None))


def write(pkg: Package, verdict_summary: dict | None = None, *, ev: ExecutionEvidence | None = None) -> ExecutionEvidence:
    """``verdict_summary``: of the verdict written with this evidence (original code)."""
    ev = ev.model_copy(deep=True) if ev is not None else collect(pkg)
    if ev.track == "original_code":
        ev.verdict_summary = verdict_summary
        # The log of the authors' code can quote their source (Stata echoes every command) and their data: it stays here.
        ev.log_path = None
    if ev.log_path and pkg.path(ev.log_path).is_file():
        p = pkg.path(ev.log_path)
        ev.log_truncated = p.stat().st_size > LOG_LIMIT
        with p.open("rb") as f:
            if ev.log_truncated:
                f.seek(-LOG_LIMIT, 2)
            data = f.read(LOG_LIMIT)
        ev.log_path = "evidence/run.log"
        atomic_write(pkg.path(ev.log_path), data)
    with pkg.edit() as m:
        meta = OtherMeta(kind="report", added_at=now())
        if not ev.log_path and m.get("evidence-log"):
            pkg.remove(m, "evidence-log")
        if ev.log_path == "evidence/run.log":
            pkg.put(m, pkg.describe("evidence-log", ev.log_path, type="file", format="log", mediatype="text/plain", meta=meta))
        pkg.write_json(m, "execution-evidence", "evidence/execution.json", ev, schema="execution-evidence", meta=meta)
    return ev
