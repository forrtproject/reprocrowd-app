"""Computational setup, translation, repair and mapping by an editing agent.

Manual jobs work in the package and propose changes for review. Automation uses a temporary copy with selected
inputs and run artifacts. The server validates the proposals, records the AI decisions and applies the same hash
checks as on the manual route. Neither mode can confirm a mapping. The server checks protected files after every
job, restores unauthorized changes, and retains rejected proposals locally under jobs/<id>/rejected/.
"""
from __future__ import annotations

import contextlib
import difflib
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import ValidationError

from . import blinding, childenv, curation, data_preview, deps, discovery, evidence, extractor, files, gitrepo, jobs, original_code, recreation, repairs, sandbox, staging, verdict
from .codegen import agent_profile, command
from .compare import BOUND_NOTE, unit_ambiguous
from .config import CODEX_FILES_ARGS, AgentProfile, resolve_effort, resolve_model, settings
from .errors import ApiError, conflict
from .extractions import Passages
from .package import MANIFEST, Package, Registry, atomic_write, sha256_file
from .providers import exec_restriction, stdin as cli_stdin, terminal_error
from .schemas.curation import Target
from .schemas.exports import OutputResult
from .schemas.jobs import Job, OriginalCodeAssistResult, RunResult
from .schemas.manifest import Manifest
from .schemas.original_code import PORTS, Blocker, EntrypointSpec, ExtractionMapping, OriginalCodeSpec, RepairPatch, UndirectedDifference
from .scripts import _env
from .table_layout import blinded_grid, label_positions, shape

#: Folders whose every file is checked, hidden and unregistered ones too, and which git holds completely.
_TREES = ("inputs", "outputs")
#: What an agent says about a repair; everything else in repairs.json is the server's.
_PROPOSAL = ("target_file", "edits", "category", "output_changing", "working_dir", "target_input_resource", "rationale")
_MAX_JSON = 60_000


# ---------- the prompt ----------


def _clip(text: str) -> str:
    return text if len(text) <= _MAX_JSON else text[:_MAX_JSON] + "\n… (cut; read the file)"


@dataclass
class RunFeedback:
    """Only execution and extraction diagnostics. Never feed comparison results back to the assistant."""
    job: Job | None = None
    mapping_only: bool = False
    unread: set[str] = field(default_factory=set)
    failed_preparation: set[str] = field(default_factory=set)
    failures: list[str] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    ai_ports: dict[str, str] = field(default_factory=dict)  # normalized path -> staged digest, for this pass only


DIRECTION_REJECTED = "undirected_difference needs a signed estimate with no direction stated"


def direction_rejected(rejected: list[str]) -> bool:
    """A rejected direction request leaves the mapping readable, so only a mapping round can correct it."""
    return any(DIRECTION_REJECTED in r for r in rejected)


def run_feedback(pkg: Package, job: Job, targets: dict[str, Target]) -> RunFeedback:
    feedback = RunFeedback(job, mapping_only=job.status == "succeeded")
    failed, succeeded = set(), set()
    # Check both repeats, including failures hidden by a successful second run.
    attempt = pkg.read_json(f"jobs/{job.id}/attempt.json")
    for repeat in attempt["runs"]:
        number = repeat["run"]
        for step in repeat["entrypoints"]:
            eid = step["id"]
            if step["status"] == "succeeded":
                succeeded.add(eid)
            else:
                failed.add(eid)
                feedback.failures.append(f"Run {number}, {eid}: {step['status']} ({step.get('blocker_code') or 'see log'})")
            if step.get("log_path"):
                feedback.paths.append(f"jobs/{job.id}/logs/run{number}_{eid}.log")
            feedback.paths.extend(f"jobs/{job.id}/artifacts/run{number}/{eid}/{name}" for name in step.get("artifacts", {}))
        missing = set(targets)
        for row in repeat["extractions"]:
            missing.discard(row["target_id"])
            if not row["ok"]:
                feedback.failures.append(f"Run {number}, {row['target_id']}: {row['error_code']} ({row.get('error_detail') or 'see log'})")
                feedback.unread.add(row["target_id"])
            elif row["copied_from_workspace"]:
                feedback.failures.append(f"Run {number}, {row['target_id']}: identical to a staged input. Find a computed output.")
                feedback.unread.add(row["target_id"])
            elif (target := targets.get(row["target_id"])) and target.type == "number" and target.unit:
                out = OutputResult(id=target.id, value=row["value"], interval=row.get("interval"), unit=row.get("unit"))
                if unit_ambiguous(target, out) and target.id not in feedback.unread:
                    feedback.unread.add(target.id)
                    feedback.failures.append(f"{target.id}: ambiguous percentage scale. Check the code and set the mapping's unit "
                                             'to "%" for a percentage or "proportion" for a fraction.')
        if missing:
            feedback.failures.append(f"Run {number}, unmapped: {', '.join(sorted(missing))}")
            feedback.unread.update(missing)
    # A selector can read a non-numeric string for a number. Only relay the affected id.
    if isinstance(job.result, RunResult):
        for error in job.result.output_errors:
            # Whether a captured bound proves the paper's claim belongs to comparison, never to mapping feedback.
            if error.endswith(BOUND_NOTE):
                continue
            if match := re.match(r"(?:results\[\d+\] \()?(T\d+)\)?:", error):
                feedback.unread.add(match[1])
                feedback.failures.append(f"{match[1]}: the extracted field does not supply a usable value.")
    if failed and feedback.unread:
        spec = original_code.get_spec(pkg)
        # Preserve a good repeat. Use a supplied copy only if preparation never succeeded.
        feedback.failed_preparation = {e.id for e in job.result.entrypoints
                                       if e.id not in succeeded and e.id in spec.preparation and spec.preparation[e.id].quarantined
                                       and e.status in ("failed", "blocked", "timeout")}
        # A failed optional script need not block the job, but it can block a selected target.
        if (any(m.entrypoint in failed and m.target_id in feedback.unread for m in spec.mappings)
                or any(e.id in failed and feedback.unread.intersection(e.produces_targets) for e in spec.entrypoints)):
            feedback.mapping_only = False
    return feedback


def agent_prompt(pkg: Package, *, allow_install: bool, instructions: str = "", feedback: RunFeedback | None = None) -> str:
    report = discovery.discover(pkg)
    frozen = curation.load_frozen(pkg)
    targets = frozen.results if frozen else [t for t, _ in curation.Curation(pkg, "targets").effective()]
    run = feedback.job if feedback else evidence.latest_run(pkg)
    withheld = blinding.Redactor(blinding.withheld_values(targets, mapping=True))
    records = run.result.entrypoints if run and isinstance(run.result, RunResult) else []
    spec, stored = pkg.path(original_code.FILE), pkg.path(repairs.FILE)
    scope = settings().run_dependency_install_scope
    root = pkg.root.resolve()
    blinded = []
    for t in targets:
        item = curation.blinded(t) | {"description": blinding.mapping_text(t.description, withheld)}
        if t.type == "table":
            item["layout"] = blinded_grid(t.expected, withheld.distinct)
        blinded.append(item)
    prompt = _env().get_template("_ORIGINAL_CODE_AGENT.md.j2").render(
        feedback=feedback, translate=discovery.translation_candidates(report),
        report=report, unavailable=[r.name for r in report.runtimes if not r.available], run=run,
        run_error=verdict.public_text(pkg, run.error) if run else "", records=[e.model_copy(update={"error": verdict.public_text(pkg, e.error) if e.error else None}) for e in records],
        targets=blinded, shape=shape, allow_install=allow_install, scope=scope, repository=deps.R_REPOSITORY,
        r_lib=root / deps.LIBS["r"], py_lib=root / deps.LIBS["python"], instructions=blinding.mapping_text(instructions.strip(), withheld),
        spec=_clip(spec.read_text(encoding="utf-8")) if spec.is_file() else "(none yet)",
        repairs=_clip(stored.read_text(encoding="utf-8")) if stored.is_file() else "(none yet)")
    return prompt + data_preview.instructions(data_preview.paths(original_code.staging_map(pkg, original_code.load_spec(pkg))))


class Plan(NamedTuple):
    name: str
    profile: AgentProfile
    tools: list[str]
    argv: list[str]
    prompt: str
    env: dict[str, str]


def plan(pkg: Package, *, profile: str | None = None, model: str | None = None, allow_install: bool = False, instructions: str = "",
         feedback: RunFeedback | None = None) -> Plan:
    """What the job would run; nothing is written."""
    original_code.require_track(pkg)
    name, prof = agent_profile(profile)
    tools, argv, env = command(name, prof, allow_exec=allow_install, model=model)
    prompt = agent_prompt(pkg, allow_install=allow_install, instructions=instructions, feedback=feedback)
    if feedback and childenv.cli_name(argv) == "codex" and CODEX_FILES_ARGS in argv and f"mcp_servers.rc_files.command='{sys.executable}'" in argv:
        argv[argv.index(CODEX_FILES_ARGS)] = CODEX_FILES_ARGS[:-1] + ', "--edit-master", "original_code.json"]'
        files = "original_code.json" if feedback.mapping_only else "original_code.json, repairs.json and ports/<name>.R or .py"
        prompt += f"\nUse rc_files.write_script for {files}. Supply complete contents.\n"
    return Plan(name, prof, tools, argv, prompt, env)


# ---------- the state before the agent ----------


def _tree(root: Path) -> dict[str, str]:
    """relative path → what is there, of everything but folders below ``root``; links are never followed."""
    out: dict[str, str] = {}
    if root.is_symlink() or not root.is_dir():
        return out
    for current, dirs, names in os.walk(root):
        for name in [*dirs, *names]:
            p = Path(current) / name
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                out[rel] = f"link:{os.readlink(p)}"
            elif p.is_file():
                out[rel] = f"sha256:{sha256_file(p)}"
            elif not p.is_dir():
                out[rel] = "special"
    return out


def _sizes(root: Path) -> dict[str, tuple[int, int]]:
    return {p.relative_to(root).as_posix(): (st.st_size, st.st_mtime_ns) for p in root.rglob("*") if not p.is_dir() and (st := p.lstat())}


def _records(pkg: Package, jid: str) -> dict[str, bytes]:
    """The records of the package's jobs (not of this one): what a verdict rests on. They are not in git."""
    found = [p for pattern in ("job-*.json", "job-*/attempt.json", "job-*/extraction*.json") for p in pkg.path("jobs").glob(pattern)]
    return {p.relative_to(pkg.root).as_posix(): p.read_bytes() for p in found
            if jid not in (p.stem, p.parent.name) and p.is_file() and not p.is_symlink()}


def _read(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() and not path.is_symlink() else None


def _used(m: Manifest) -> list[tuple[str, str]]:
    return [(r.path, r.hash) for r in original_code.used_inputs(m)]


@dataclass
class Before:
    """What the package was when the agent started, and what the server found afterwards."""

    jid: str
    commit: str
    manifest: Manifest
    fingerprint: str
    trees: dict[str, dict[str, str]]
    records: dict[str, bytes]
    libs: dict[str, tuple[int, int]]
    ports: set[str]
    spec: bytes | None
    repairs: bytes | None
    violations: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    proposed: list[str] = field(default_factory=list)


def _ports(pkg: Package) -> set[str]:
    return {PORTS + rel for rel in _tree(pkg.path("ports"))}


def _snapshot(pkg: Package, jid: str, commit: str) -> Before:
    trees = {t: _tree(pkg.path(t)) for t in _TREES}
    libs = pkg.path(deps.FOLDER)
    return Before(jid=jid, commit=commit, manifest=pkg.load(), fingerprint=original_code.bundle_fingerprint(pkg), trees=trees,
                  records=_records(pkg, jid), libs=_sizes(libs) if libs.is_dir() else {}, ports=_ports(pkg),
                  spec=_read(pkg.path(original_code.FILE)), repairs=_read(pkg.path(repairs.FILE)))


# ---------- undoing what an agent may not change ----------


def _set_aside(pkg: Package, b: Before, rel: str) -> None:
    """Move a file out of the way, to jobs/<id>/rejected/; links are just removed."""
    p = pkg.path(rel)
    if p.is_symlink():
        p.unlink()
    elif p.exists():
        dest = pkg.path(f"jobs/{b.jid}/rejected/{rel}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(p, dest)


def _restore(pkg: Package, b: Before, rel: str, digest: str) -> None:
    """Put back a file as the commit before the job has it; a violation if that isn't possible."""
    data = gitrepo.blob(pkg, b.commit, rel)
    if data is None or repairs._sha(data) != digest:
        b.violations.append(f"{rel} could not be restored; restore it before anything else")
        return
    p = pkg.path(rel)
    for parent in reversed(p.parents):  # a file or a link where a folder was
        if parent.is_relative_to(pkg.root) and parent != pkg.root and (parent.is_symlink() or (parent.exists() and not parent.is_dir())):
            parent.unlink()
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    atomic_write(p, data)


def _undo_manifest(pkg: Package, b: Before) -> Manifest:
    """The server writes the manifest, the agent doesn't: what the server last wrote counts (it may have changed the package
    meanwhile, when the user asked for it)."""
    trusted = pkg.last_saved()
    if trusted is not None and _read(pkg.path(MANIFEST)) != trusted:
        b.violations.append(f"{MANIFEST} was changed")
        _set_aside(pkg, b, MANIFEST)
        atomic_write(pkg.path(MANIFEST), trusted)
    return pkg.load()


def _undo_tree(pkg: Package, b: Before, m: Manifest, tree: str) -> None:
    root = pkg.path(tree)
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        root.unlink()
    before, after = b.trees[tree], _tree(root)
    registered, was = {r.path: r.hash for r in m.resources}, {r.path for r in b.manifest.resources}
    wrong = []
    for rel in sorted(before.keys() | after.keys()):
        path = f"{tree}/{rel}"
        if before.get(rel) == after.get(rel):
            continue
        if rel not in before and registered.get(path) == after[rel]:
            continue  # added through the app while the agent worked
        if rel not in after and path in was and path not in registered:
            continue  # deleted through the app
        wrong.append(rel)
    for rel in wrong:
        b.violations.append(f"{tree}/{rel} was {'created' if rel not in before else 'deleted' if rel not in after else 'changed'}")
        if rel in after:
            _set_aside(pkg, b, f"{tree}/{rel}")
    for rel in wrong:
        if rel in before:
            if before[rel].startswith("link:"):
                os.symlink(before[rel].removeprefix("link:"), pkg.path(f"{tree}/{rel}"))
            else:
                _restore(pkg, b, f"{tree}/{rel}", before[rel])


def _undo_resources(pkg: Package, b: Before, m: Manifest) -> None:
    """Every registered file that isn't a translation under ports/ or the files the agent may propose in is as the manifest says."""
    for r in m.resources:
        if r.path.startswith(PORTS) or r.path == original_code.FILE or r.path.startswith(tuple(f"{t}/" for t in _TREES)):
            continue
        p = pkg.path(r.path)
        if _read(p) is not None and original_code.file_digest(pkg, r.path) == r.hash:
            continue
        if b.manifest.get(r.name) and b.manifest.get(r.name).hash != r.hash:
            b.violations.append(f"{r.path} was changed, and is newer than the commit before the job")
            continue
        b.violations.append(f"{r.path} was changed")
        _set_aside(pkg, b, r.path)
        _restore(pkg, b, r.path, r.hash)


def _undo_records(pkg: Package, b: Before) -> None:
    now = _records(pkg, b.jid)
    for rel in sorted(b.records.keys() | now.keys()):
        if b.records.get(rel) == now.get(rel):
            continue
        b.violations.append(f"{rel} was {'created' if rel not in b.records else 'changed'}")
        _set_aside(pkg, b, rel)
        if rel in b.records:
            atomic_write(pkg.path(rel), b.records[rel])


def _undo_libraries(pkg: Package, b: Before) -> None:
    folder = pkg.path(deps.FOLDER)
    if folder.is_symlink():
        b.violations.append(f"{deps.FOLDER} was replaced by a link")
        folder.unlink()
    elif (_sizes(folder) if folder.is_dir() else {}) != b.libs:
        # they aren't in git, so they can't be put back; runs must not use them either
        b.violations.append(f"{deps.FOLDER} was changed without permission to install packages; it was moved away, so install the packages again")
        _set_aside(pkg, b, deps.FOLDER)


# ---------- admitting what it proposes ----------


def _put_back(pkg: Package, rel: str, data: bytes | None) -> None:
    p = pkg.path(rel)
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    if data is None or p.is_symlink():
        p.unlink(missing_ok=True)
    if data is not None:
        atomic_write(p, data)


def _problem(e: Exception) -> str:
    if isinstance(e, ValidationError):
        # A union produces errors for every alternative, for every slot. Give the
        # first useful location and distinct causes, without echoing the input.
        errors = e.errors(include_input=False, include_url=False, include_context=False)
        grid = [error for error in errors if error["loc"][:1] == ("cells",)]
        if grid:
            position = grid[0]["loc"][1:3]
            where = f" at zero-based slot {tuple(position)}" if len(position) == 2 else ""
            hint = (f"Invalid table source{where}. Use row and col (optional artifact_relpath and HTML table_index), "
                    "console with an anchored pattern, parts with at least two distinct sources, or null.")
            causes = dict.fromkeys(error["msg"].removeprefix("Value error, ") for error in grid if error["type"] == "value_error")
            return " ".join([hint, *list(causes)[:2]])[:500]
        problems = dict.fromkeys(f"{'.'.join(map(str, error['loc'])) or 'Mapping'}: {error['msg'].removeprefix('Value error, ')}"
                                 for error in errors)
        return ". ".join(list(problems)[:3])[:500]
    text = getattr(e, "message", None) or str(e) or type(e).__name__
    details = getattr(e, "details", None)
    errors = details.get("errors") if isinstance(details, dict) else None
    return " ".join(f"{text}{': ' + '; '.join(map(str, errors[:5])) if errors else ''}".split())[:500]


def _admit_repairs(pkg: Package, b: Before, data: bytes | None, *, automated: bool) -> None:
    """Propose new entries through the server's checks. The stored ones stay as they were."""
    if data == b.repairs:
        return
    stored = {p.id: p for p in repairs.load(pkg).patches}
    try:
        entries = json.loads(data or b"{}").get("patches", [])
        if not isinstance(entries, list):
            raise ValueError("patches is not a list")
    except (ValueError, AttributeError) as e:
        b.rejected.append(f"{repairs.FILE} can't be read: {_problem(e)}")
        return
    for raw in entries:
        if not isinstance(raw, dict):
            b.rejected.append(f"{repairs.FILE}: an entry is not an object")
            continue
        label = str(raw.get("id") or raw.get("target_file") or "an entry")[:100]
        old = stored.get(raw["id"]) if isinstance(raw.get("id"), str) else None
        if old is not None:
            try:
                if RepairPatch.model_validate(raw) == old:
                    continue
            except ValidationError:
                pass
        approved = raw.get("status") == "approved" or bool(raw.get("attested_by"))
        if old is not None and {k: raw.get(k) for k in _PROPOSAL} == {k: old.model_dump(mode="json").get(k) for k in _PROPOSAL}:
            if approved and old.status != "approved":
                b.violations.append(f"{repairs.FILE}: the agent approved {label}; only a person can")
            else:
                b.rejected.append(f"{repairs.FILE}: the server's fields of {label} were changed")
            continue
        # Editing an earlier AI entry in place can leave the old server fields
        # attached. Only its proposal fields go through validation as a new patch.
        carried = (automated and old and old.status == "approved" and old.attested_by == repairs.AI_ATTESTER
                   and all(raw.get(k) == v for k, v in old.model_dump(mode="json").items() if k not in _PROPOSAL))
        if approved and not carried:
            b.violations.append(f"{repairs.FILE}: the agent approved {label}; only a person can. It was recorded as a proposal")
        try:
            changing = raw.get("output_changing")
            if changing is not None and not isinstance(changing, bool):
                raise ValueError("output_changing must be true or false")
            p = repairs.propose_repair(pkg, {k: raw[k] for k in _PROPOSAL if k in raw} | {"category": str(raw.get("category"))}, automated=automated and not b.violations)
            b.proposed.append(p.id)
            if automated and not b.violations and p.status == "proposed":
                repairs.approve_repair(pkg, p.id, expected_plan_fingerprint=p.plan_fingerprint,
                                       expected_composed_plan_fingerprint=p.composed_plan_fingerprint,
                                       attested_by=repairs.AI_ATTESTER, within_job=True)
        except (ApiError, ValueError, TypeError, KeyError) as e:
            b.rejected.append(f"repair of {label}: {_problem(e)}")


def _mapping(x: ExtractionMapping, old: ExtractionMapping | None) -> ExtractionMapping:
    """The stored mapping if the agent left its content alone, else the agent's, unconfirmed and as one a model wrote."""
    new = x.model_copy(update={"author": "llm", "outputs_seen": True, "confirmed_by": None, "confirmed_at": None, "target_freeze_sha256": None,
                               "mapping_fingerprint": None})
    if old is not None and original_code.mapping_fingerprint(new) == original_code.mapping_fingerprint(old.model_copy(update={"target_freeze_sha256": None})):
        return old
    return new


def _suggested_blockers(new: OriginalCodeSpec, old: OriginalCodeSpec | None, b: Before) -> list[Blocker]:
    """Blockers the agent added, to either list, as unaccepted suggestions. Accepting one is a person's decision."""
    declared = {original_code.blocker_key(x): x for x in old.blockers} if old else {}
    suggested: list[Blocker] = []
    for x in [*new.suggested_blockers, *new.blockers]:
        stored = declared.get(original_code.blocker_key(x))
        if x.accepted_by or x.accepted_at:
            if not (stored and (stored.accepted_by, stored.accepted_at) == (x.accepted_by, x.accepted_at)):
                b.violations.append(f"{original_code.FILE}: the agent accepted the blocker {x.code}; only a person can. It was recorded as a suggestion")
        if stored is None:
            suggested.append(x)
    return suggested


_ITEMS = ("mappings", "blockers", "suggested_blockers")
_SCRIPT = ("path", "runner", "working_dir", "args", "ported_from")  # what an entrypoint runs, and how


def _kept_entrypoints(new: list[EntrypointSpec], old: OriginalCodeSpec | None, mappings: list[ExtractionMapping],
                      b: Before) -> tuple[list[EntrypointSpec], set[str]]:
    """The agent's entrypoints, with the targets whose confirmation no longer holds. A stored mapping the agent left unchanged
    keeps the entrypoint it reads: one the agent removed is put back. If the agent made it run something else, the change
    stands and a person's confirmation of the mapping is cleared, as it was given for the other script. Both are listed in
    ``rejected``."""
    if old is None:
        return new, set()
    stored_eps, stored = {e.id: e for e in old.entrypoints}, {x.target_id: x for x in old.mappings}
    out, unconfirmed = {e.id: e for e in new}, set()
    for x in mappings:
        before, e = stored.get(x.target_id), stored_eps.get(x.entrypoint)
        if e is None or before is None or _mapping(x, before) is not before:
            continue  # a new or changed mapping reads what the agent defined, and is unconfirmed anyway
        given = out.get(e.id)
        if given is None:
            out[e.id] = e
            b.rejected.append(f"{original_code.FILE}: entrypoint {e.id} removed (the stored entrypoint is kept: the mapping of {x.target_id} reads it)")
        elif before.confirmed_by and any(getattr(given, f) != getattr(e, f) for f in _SCRIPT):
            unconfirmed.add(x.target_id)
            b.rejected.append(f"{original_code.FILE}: entrypoint {e.id} changed, so the confirmation of the mapping of {x.target_id} "
                              "was cleared; a person must confirm it again")
    return [*(out.pop(e.id) for e in new), *out.values()], unconfirmed


def _omit_layout_notes(mapping: ExtractionMapping, target: Target) -> ExtractionMapping:
    """A null subheader needs no explanation. Keep every note that could refer to a result."""
    selector = mapping.selector
    if mapping.kind != "table_cells" or target.type != "table" or not selector.get("not_checked"):
        return mapping
    labels = label_positions(target.expected)
    r, c = int(selector.get("omit_header", False)), int(selector.get("omit_row_labels", False))
    remaining = [note for note in selector["not_checked"] if (note["row"] + r, note["col"] + c) not in labels]
    if len(remaining) == len(selector["not_checked"]):
        return mapping
    return mapping.model_copy(update={"selector": {**selector, "not_checked": remaining}})


def _parse_spec(pkg: Package, data: bytes, old: OriginalCodeSpec | None, b: Before, *, mapping_only: bool = False) -> OriginalCodeSpec | None:
    """The agent's original_code.json, item by item: an invalid mapping or blocker, one naming a target or entrypoint that
    doesn't exist, or a categorical predicate whose labels aren't among its target's options, is dropped (and listed in
    ``rejected`` with its reason) and the others are admitted. A stored mapping the agent left out, or replaced with one
    that is dropped, stays in place: only a person removes a mapping.
    A file invalid outside these lists is rejected whole."""
    F = original_code.FILE
    try:
        raw = json.loads(data)
        if not isinstance(raw, dict):
            raise ValueError("not a JSON object")
        items = {k: raw.pop(k, []) for k in _ITEMS}
        for k, v in items.items():
            if not isinstance(v, list):
                raise ValueError(f"{k} is not a list")
        raw["source_bundle"] = {}  # the user's, never the agent's (see _admit_spec): an older saved bundle doesn't count against it
        if mapping_only and old:
            if raw.get("entrypoints") != json.loads(b.spec).get("entrypoints"):
                b.rejected.append("Mapping rounds cannot change entrypoints. The scripts and working folders were kept.")
            base = old
        else:
            base = OriginalCodeSpec.model_validate(raw)
    except (ValueError, ValidationError) as e:
        b.rejected.append(f"{F}: {_problem(e)}")
        return None
    ids = {e.id for e in base.entrypoints}
    frozen = curation.load_frozen(pkg)
    targets, by_id = original_code.known_targets(pkg, frozen), original_code.mapping_targets(pkg, frozen)
    stored = {x.target_id: x for x in old.mappings} if old else {}
    passages = Passages(pkg)

    mappings: dict[str, ExtractionMapping] = {}
    for i, entry in enumerate(items["mappings"]):
        label = str((entry.get("target_id") if isinstance(entry, dict) else None) or f"#{i + 1}")[:100]
        try:
            # Validate the selector independently. The agent can request a magnitude comparison,
            # but only the server can supply the number-free evidence for that request.
            request = entry.pop("undirected_difference", None) if isinstance(entry, dict) else None
            x = ExtractionMapping.model_validate(entry)
            problems = original_code.mapping_reference_errors(x, ids, targets)
            target = by_id.get(x.target_id)
            if target:
                x = _omit_layout_notes(x, target)
                if problem := extractor.mapping_problem(target, x):
                    problems.append(problem)
            before = stored.get(x.target_id)
            if not (before and before.kind == x.kind and before.selector == x.selector):  # a stored predicate stays as it is
                problems += original_code.option_errors(x, target.options if target else None)
            if x.target_id in mappings:
                problems.append("a second mapping for the same target")
        except ValidationError as e:
            problems = [_problem(e)]
        if problems:
            if isinstance(entry, dict) and entry.get("confirmed_by") and getattr(stored.get(label), "confirmed_by", None) != entry["confirmed_by"]:
                b.violations.append(f"{F}: the agent confirmed the mapping of {label}; only a person can")
            kept = " (the stored mapping is kept)" if label in stored and label not in mappings else ""
            b.rejected.append(f"{F}: mapping {label} dropped: {'; '.join(problems)}{kept}")
            continue
        if (request is None and before and before.undirected_difference and not x.reversed_contrast
                and all(getattr(before, k) == getattr(x, k) for k in ("entrypoint", "artifact_relpath", "kind", "selector"))):
            request = True  # left out of an unchanged mapping: only an explicit false withdraws it
        if target and request is not None and request is not False and not extractor.absolute_column(x):
            wording = extractor.undirected_wording(target, x, passages) if request is True or isinstance(request, dict) else None
            if wording:
                x = x.model_copy(update={"undirected_difference": UndirectedDifference(paper_wording=wording)})
            else:
                b.rejected.append(f"{F}: {label} {DIRECTION_REJECTED}. Ordinary comparison applies (mapping kept). "
                                  "If the paper states a direction and the code's labels give the opposite order, "
                                  "add reversed_contrast instead.")
        mappings[x.target_id] = x
    # Only a person removes a mapping: one the agent left out, or replaced with an invalid one, stays as stored, in its place.
    # A stored mapping whose target a person deleted goes, as saving it would be refused.
    proposed = {e["target_id"] for e in items["mappings"] if isinstance(e, dict) and isinstance(e.get("target_id"), str)}
    kept = {t: x for t, x in stored.items() if t in targets}
    merged = [mappings.pop(t, x) for t, x in kept.items()] + list(mappings.values())
    for t in kept:
        if t not in proposed:
            b.rejected.append(f"{F}: mapping {t} left out (the stored mapping is kept; only a person can remove one)")

    if mapping_only:
        return base.model_copy(update={"mappings": merged})
    blockers: dict[str, list[Blocker]] = {"blockers": [], "suggested_blockers": []}
    for key in blockers:
        for i, entry in enumerate(items[key]):
            label = str((entry.get("code") if isinstance(entry, dict) else None) or f"#{i + 1}")[:100]
            try:
                x = Blocker.model_validate(entry)
                problems = original_code.blocker_reference_errors(x, ids, targets)
            except ValidationError as e:
                x, problems = None, [_problem(e)]
            if problems:
                if isinstance(entry, dict) and (entry.get("accepted_by") or entry.get("accepted_at")):
                    b.violations.append(f"{F}: the agent accepted the blocker {label}; only a person can")
                b.rejected.append(f"{F}: {key[:-1].replace('_', ' ')} {label} dropped: {'; '.join(problems)}")
                continue
            blockers[key].append(x)
    return base.model_copy(update={"mappings": merged, **blockers})


def _admit_spec(pkg: Package, b: Before, *, mapping_only: bool = False) -> None:
    """The agent's entrypoints and mappings (and, in a package without settings, where the code is), saved through the server's
    checks: they keep the stored approvals and confirmations that still hold, and accept no new ones."""
    p = pkg.path(original_code.FILE)
    rejected = len(b.rejected)
    data, linked = _read(p), p.is_symlink()
    _put_back(pkg, original_code.FILE, b.spec)
    old = original_code.load_spec(pkg)
    merged = old
    if data is not None and data != b.spec and not linked:
        new = _parse_spec(pkg, data, old, b, mapping_only=mapping_only)
        if new is not None:
            for name in ("author_root", "staged_paths"):
                if old and getattr(new, name) != getattr(old, name):
                    b.rejected.append(f"{original_code.FILE}: the assistant cannot change {name}. The stored layout was kept.")
            stored = {e.id: e for e in old.entrypoints} if old else {}
            confirmed = {x.target_id: x for x in old.mappings} if old else {}
            for e in new.entrypoints:
                given = [getattr(e, f) for f in original_code._PORT_APPROVAL]
                if any(given) and given != [getattr(stored.get(e.id), f, None) for f in original_code._PORT_APPROVAL]:
                    b.violations.append(f"{original_code.FILE}: the agent approved the translation {e.path}; only a person can")
            entrypoints, unconfirmed = _kept_entrypoints(new.entrypoints, old, new.mappings, b)
            mappings = [_mapping(x, confirmed.get(x.target_id)) for x in new.mappings]
            mappings = [m.model_copy(update={"confirmed_by": None, "confirmed_at": None}) if m.target_id in unconfirmed else m for m in mappings]
            for x, admitted in zip(new.mappings, mappings):
                before = confirmed.get(x.target_id)
                if x.confirmed_by and not admitted.confirmed_by and not (before and before.confirmed_by == x.confirmed_by):
                    b.violations.append(f"{original_code.FILE}: the agent confirmed the mapping of {x.target_id}; only a person can")
            base = old or new.model_copy(update={"source_bundle": OriginalCodeSpec(source_bundle={}).source_bundle, "allow_localhost": False,
                                                 "blockers": []})
            # the authors' bundle, its licence, quarantined outputs, declared blockers: the user's. The agent's blockers are
            # suggestions, which change no verdict until a person accepts them.
            merged = base.model_copy(update={"entrypoints": entrypoints, "mappings": mappings,
                                             "suggested_blockers": _suggested_blockers(new, old, b)})
    elif data is None and b.spec is not None:
        b.rejected.append(f"{original_code.FILE} was deleted")
    stale = merged is not None and any(e.port_approved_by and original_code.port_problem(pkg, e) for e in merged.entrypoints)
    if merged is not None and (merged != old or stale):
        try:
            original_code.save_spec(pkg, merged, within_job=True)
        except ApiError as e:
            b.rejected.append(f"{original_code.FILE}: {_problem(e)}")
    if data and not linked and len(b.rejected) > rejected:
        atomic_write(pkg.path(f"jobs/{b.jid}/rejected/{original_code.FILE}"), data)


def _applied_diff(pkg: Package, b: Before, ports: list[EntrypointSpec]) -> None:
    """Keep author lines and translated code local. Only hashes and rationale go into the notes."""
    diffs = []

    def add(src: str, dest: str, data: bytes) -> None:
        before = repairs.decode(pkg.path(src).read_bytes())[0]
        after = repairs.decode(data)[0]
        diffs.extend(difflib.unified_diff(before.splitlines(), after.splitlines(), src, dest, lineterm=""))

    for p in repairs.load(pkg).patches if b.proposed else []:
        if p.id in b.proposed and p.status == "approved" and p.attested_by == repairs.AI_ATTESTER:
            add(p.target_file, f"{p.id}/{p.target_file}", repairs.apply_edits(pkg.path(p.target_file).read_bytes(), p.edits))
    for e in ports:
        if e.ported_from:
            add(e.ported_from, e.path, pkg.path(e.path).read_bytes())
    if diffs:
        atomic_write(pkg.path(f"jobs/{b.jid}/applied.diff"), ("\n".join(diffs) + "\n").encode())


def check(pkg: Package, b: Before, *, allow_install: bool, stage: staging.Stage | None = None,
          ai_ports: dict[str, str] | None = None, mapping_only: bool = False) -> None:
    """Undo, then admit. The order matters: nothing is admitted on top of a file the agent may not change."""
    with pkg.locked():
        if not (pkg.root / ".git" / "objects").is_dir():
            b.violations.append(".git was removed")
        m = _undo_manifest(pkg, b)
        for tree in _TREES:
            _undo_tree(pkg, b, m, tree)
        _undo_resources(pkg, b, m)
        _undo_records(pkg, b)
        if not allow_install:
            _undo_libraries(pkg, b)
        if _used(m) == _used(b.manifest) and original_code.bundle_fingerprint(pkg) != b.fingerprint:
            b.violations.append("the authors' bundle is not the one the agent started from")
        if ai_ports is None:
            ai_ports = {}
        if stage and not b.violations:
            # A corrected spec can refer to a translation from an earlier round. Trust
            # only the exact bytes staged then, or a still-valid AI approval.
            existing = {stage.key(path) for path in b.ports}
            protected: set[str] = set()
            for e in original_code.get_spec(pkg).entrypoints:
                if not e.ported_from:
                    continue
                key = stage.key(e.path)
                if e.port_approved_by == repairs.AI_ATTESTER and e.port_sha256 and not original_code.port_problem(pkg, e):
                    ai_ports[key] = e.port_sha256.removeprefix("sha256:")
                elif e.port_approved_by:
                    protected.add(key)  # another entrypoint may share the same file
            protected.update(key for key in existing if key not in ai_ports or ai_ports[key] != stage.staged.get(key))
            for key in protected:
                ai_ports.pop(key, None)

            def discard(rel: str) -> bool:
                if mapping_only and (rel == repairs.FILE or rel.startswith(PORTS)):
                    b.rejected.append(f"Mapping rounds cannot change {rel}. The file was left unchanged.")
                    return True
                if stage.key(rel) not in protected:
                    return False
                b.rejected.append(f"Translation {rel} was left unchanged. Create a new file instead of overwriting an existing translation.")
                return True

            changed = staging.copy_back(stage, pkg, lambda rel: rel in (original_code.FILE, repairs.FILE)
                                        or (rel.startswith(PORTS) and rel.lower().endswith((".r", ".py"))), discard=discard)
            for path in changed:
                if path.startswith(PORTS):
                    key = stage.key(path)
                    ai_ports[key] = stage.staged[key]
        # Saving a spec reads the repair plan. Restore the validated plan first, then check new
        # repairs against the working directories in the admitted spec.
        proposals = _read(pkg.path(repairs.FILE))
        if proposals != b.repairs or pkg.path(repairs.FILE).is_symlink():
            _put_back(pkg, repairs.FILE, b.repairs)
        _admit_spec(pkg, b, mapping_only=mapping_only)
        if mapping_only:
            return
        rejected = len(b.rejected)
        _admit_repairs(pkg, b, proposals, automated=stage is not None and not b.violations)
        if proposals and len(b.rejected) > rejected:
            atomic_write(pkg.path(f"jobs/{b.jid}/rejected/{repairs.FILE}"), proposals)
        if stage and not b.violations:
            b.rejected.extend(repairs.retire_moved_folders(pkg))
            ports = []
            for e in original_code.get_spec(pkg).entrypoints:
                key = stage.key(e.path)
                if e.enabled and e.ported_from and not e.port_approved_by and key in ai_ports and ai_ports[key] == stage.staged.get(key):
                    source = stage.staged.get(stage.key(e.ported_from))
                    if source is None:
                        b.rejected.append(f"Translation {e.path}: {e.ported_from} was not staged for this job")
                        continue
                    try:
                        original_code.approve_port(pkg, e.id, expected_port_sha256="sha256:" + stage.staged[stage.key(e.path)],
                                                   expected_source_sha256="sha256:" + source, attested_by=repairs.AI_ATTESTER, within_job=True)
                        ports.append(e)
                    except ApiError as exc:
                        b.rejected.append(f"Translation {e.path}: {_problem(exc)}")
            _applied_diff(pkg, b, ports)


# ---------- the job ----------


def start(pkg: Package, *, profile: str | None = None, model: str | None = None, allow_install: bool = False, instructions: str = "",
          feedback: RunFeedback | None = None, preview_warnings: list[str] | None = None) -> Job:
    """Only the automation coordinator passes feedback. The public job route always creates proposals for review."""
    # The package lock, from planning until the job holds the package's job slot: until then another process could
    # change the manifest unrefused, and the check would take its change for the agent's.
    held = contextlib.ExitStack()
    with held:
        held.enter_context(pkg.locked())
        p = plan(pkg, profile=profile, model=model, allow_install=allow_install, instructions=instructions, feedback=feedback)
        stage = None
        argv = p.argv
        jobs.ensure_idle(pkg)
        if not gitrepo.available():
            raise conflict("program_not_found", "git isn't installed or can't be found; without it, changes an agent may not make couldn't be undone", {"program": "git"})
        scope = settings().run_dependency_install_scope
        if allow_install and scope == "isolated":
            for lang in deps.LIBS:
                deps.make_isolated_lib(pkg, lang)
        request: dict[str, Any] = {"profile": p.name, "model": resolve_model(p.name, p.profile, model), "effort": resolve_effort(p.name, p.profile), "allow_install": allow_install,
                                   "instructions": instructions, "tools": p.tools, "env": p.env, "scope": scope,
                                   "exec_restriction": "none" if allow_install else exec_restriction(p.profile, p.tools)}
        jid = jobs.new_id(pkg)
        files.sync(pkg)  # rewrites the manifest, so what the server trusts is the manifest as it is now, whoever wrote it last
        short = gitrepo.commit(pkg, f"Before the original-code assistant ({jid})", force=_TREES) or gitrepo.head(pkg)
        commit = gitrepo.full_head(pkg)
        if commit is None:
            raise conflict("package_invalid", "the package's git repository has no commit to return to")
        before = _snapshot(pkg, jid, commit)
        inputs = original_code.staging_map(pkg, original_code.load_spec(pkg))
        previews = data_preview.prepare(pkg, data_preview.paths(inputs), warnings=preview_warnings)
        if previews:
            redact = blinding.BlindView(pkg).redact
            for dest, text in previews.items():
                atomic_write(pkg.path(dest), redact(text).encode())
            request["data_previews"] = {dest: sha256_file(pkg.path(dest)) for dest in previews}
        if feedback:
            cap = sandbox.probe_sandbox()
            root = pkg.root.resolve()
            hidden = [root, *recreation._paper_siblings(root), *(q.root.resolve() for q in Registry().list() if q.root != pkg.root)]
            boundary = recreation.Access(cap.backend if cap.available else "staged", [], hidden if cap.platform == "darwin" else [])
            boundary.require_login(argv, p.env)
            allowed = [*inputs, *previews, *before.ports, original_code.FILE, *feedback.paths]
            if before.repairs is not None:
                allowed.append(repairs.FILE)
            stage = staging.prepare(pkg, [], [pkg.path(rel) for rel in allowed], only_allowed=True)
            try:
                argv = boundary.wrap(argv, root=stage.root)
            except BaseException:
                staging.cleanup(stage)
                raise
            request.update(automated=True, code_context=boundary.backend, run=feedback.job.id if feedback.job else None,
                           mapping_only=feedback.mapping_only)
        held = held.pop_all()  # kept past this block, released below once the job has started (or failed to); nothing in between can raise

    def finish(job: Job) -> OriginalCodeAssistResult:
        if job.status == "succeeded":
            try:
                with pkg.path(job.stdout).open(encoding="utf-8", errors="replace") as log:
                    failure = terminal_error(log, p.profile.events)
            except OSError as e:
                before.violations.append(f"{job.stdout} could not be read: {e.strerror or e}")
                failure = None
            if failure:
                job.status, job.error = "failed", f"the agent reported an error: {failure}"
        try:
            check(pkg, before, allow_install=allow_install, stage=stage if job.status == "succeeded" else None,
                  ai_ports=feedback.ai_ports if feedback else None, mapping_only=bool(feedback and feedback.mapping_only))
        except Exception as e:  # the result still says what was found until then
            before.violations.append(f"the package could not be checked completely: {type(e).__name__}: {_problem(e)}")
        if before.violations:
            job.status = "failed"
            job.error = "the agent made changes it may not make (undone): " + "; ".join(before.violations[:20])
        after, changed, note = None, [], None
        files.sync(pkg)
        try:
            after = gitrepo.commit(pkg, f"Original-code assistant ({jid}, {job.status}, exit {job.exit_code})")
            changed = gitrepo.changed_files(pkg, short, after)
        except RuntimeError as e:
            note = str(e)
        return OriginalCodeAssistResult(commit_before=short, commit_after=after, changed_files=changed, ports_created=sorted(_ports(pkg) - before.ports),
                                        repairs_proposed=before.proposed, rejected=before.rejected, violations=before.violations,
                                        allow_install=allow_install, git_note=note)

    with held:
        try:
            return jobs.start(pkg, jid=jid, type="original_code_assist", argv=p.argv, stdin=cli_stdin(p.prompt, p.profile.events),
                              timeout_s=p.profile.timeout_s, events_format=p.profile.events, profile=p.name, request=request, finish=finish,
                              env=p.env, env_pass=p.profile.env_pass, exec_argv=argv, cwd=stage.root if stage else None,
                              cleanup=(lambda: staging.cleanup(stage)) if stage else None)
        except BaseException:
            if stage:
                staging.cleanup(stage)
            raise
