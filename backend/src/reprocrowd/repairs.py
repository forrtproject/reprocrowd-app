"""Patches to author code: proposed, approved or rejected by a person, and applied only to staged copies.

inputs/ is never changed. repairs.json is local (it holds author source lines); REPRODUCTION-NOTES.txt, which is archived, discloses
the approved patches with hashes and line ranges, without source lines.

A patch is bound to the exact file, the exact bundle and, for several patches to one file, to all of them together: an approval
names the fingerprints the person saw, and any drift since is refused (``patch_stale``).
"""
from __future__ import annotations

import difflib
import hashlib
import posixpath
import re
from typing import Any

from pydantic import ValidationError

from . import apply_patch, jobs
from .curation import canonical_sha256
from .errors import ApiError, conflict, invalid, not_found, pydantic_errors
from .inputs import guess_role
from .original_code import bundle_fingerprint, file_digest, load_spec, port_problem, require_track, resolve_script, staging_map, used_inputs
from . import history
from .package import Package, atomic_write, dump_json
from .portability import NotMechanical, PathChange, path_changes, verify_mechanical
from .schemas.common import now
from .schemas.manifest import CONTROL_CHARS, OtherMeta, Resource
from .schemas.original_code import (MECHANICAL, BundleLocator, ByteEdit, LineEdit, OriginalCodeSpec, OriginalLocator, PatchedFile, RepairPatch,
                                    RepairPatchRecord, RepairsFile)

FILE = "repairs.json"
NOTES = "REPRODUCTION-NOTES.txt"
PATCH = "repairs/patch.json"
APPLIER = "repairs/apply_patch.py"
AI_ATTESTER = "Applied by AI (unreviewed)"
AUTO_ATTESTER = "auto:technical_adaptation"
_BOM = b"\xef\xbb\xbf"
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# ---------- applying edits ----------


def decode(data: bytes) -> tuple[str, str, bytes]:
    """(text, encoding, byte order mark). Latin-1 maps every byte to itself, so any file comes back unchanged."""
    bom = _BOM if data.startswith(_BOM) else b""
    body = data[len(bom):]
    try:
        return body.decode("utf-8"), "utf-8", bom
    except UnicodeDecodeError:
        return body.decode("latin-1"), "latin-1", bom


def _hunks(text: str, edits: list[LineEdit]) -> list[tuple[int, int, str, int]]:
    """(start, end, replacement, line) per edit, in order: the characters of ``text`` the edit replaces and what replaces them.
    Line ends are kept as they are: a replaced line keeps its own; added lines get the file's."""
    lines = _LINE.findall(text)
    ends = [line[len(line.rstrip("\r\n")):] for line in lines]
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))
    newline = next((e for e in ends if e), "\n")
    out = []
    at = 0
    for e in sorted(edits, key=lambda e: e.start_line):
        first, last = e.start_line - 1, e.end_line
        if first < at:
            raise invalid("patch_apply_failed", f"edits overlap at line {e.start_line}", {"line": e.start_line})
        if last > len(lines):
            raise invalid("patch_apply_failed", f"line {e.end_line} is past the end of the file ({len(lines)} lines)", {"line": e.end_line})
        for i, want in enumerate(e.expected_lines, first):
            if lines[i][:len(lines[i]) - len(ends[i])] != want:
                raise invalid("patch_apply_failed", f"line {i + 1} is not the expected line", {"line": i + 1})
        replacement = "".join(line + (newline if k < len(e.replacement_lines) - 1 else ends[last - 1]) for k, line in enumerate(e.replacement_lines))
        out.append((starts[first], starts[last], replacement, e.start_line))
        at = last
    return out


def apply_edits(data: bytes, edits: list[LineEdit]) -> bytes:
    """The file with the edits applied. Everything else stays byte for byte: encoding, line ends, the end of the file."""
    text, encoding, bom = decode(data)
    out: list[str] = []
    at = 0
    for start, end, replacement, _ in _hunks(text, edits):
        out += [text[at:start], replacement]
        at = end
    try:
        return bom + "".join(out + [text[at:]]).encode(encoding)
    except UnicodeEncodeError as e:
        raise invalid("patch_apply_failed", f"a replacement line can't be written in the file's encoding ({encoding}): {e.reason}")


def byte_edits(data: bytes, edits: list[LineEdit]) -> tuple[str, list[ByteEdit]]:
    """(encoding, edits) that turn ``data`` into ``apply_edits(data, edits)`` by byte offsets, quoting only inserted text: each
    hunk is diffed against what it replaces, and only the differing pieces become edits. A commented-out line is an insertion of
    the comment mark; a line wrapped in a guard is two insertions around it."""
    text, encoding, bom = decode(data)
    out = []
    for start, end, replacement, line in _hunks(text, edits):
        old = text[start:end]
        for op, a0, a1, b0, b1 in difflib.SequenceMatcher(None, old, replacement, autojunk=False).get_opcodes():
            if op == "equal":
                continue
            before = old[:a0]
            out.append(ByteEdit(offset=len(bom) + len(text[:start + a0].encode(encoding)), length=len(old[a0:a1].encode(encoding)),
                                replacement=replacement[b0:b1],
                                line=line + before.count("\n") + before.count("\r") - before.count("\r\n")))
    return encoding, out


QUOTE_MIN = 20  # characters of an original line (without surrounding whitespace) that count as quoting it


def quoted_lines(data: bytes, line_edits: list[LineEdit], originals: list[bytes] = ()) -> list[str]:
    """Lines of the original (``QUOTE_MIN`` characters or more) that the patch would publish: a line of this file or of
    ``originals`` that appears in a repair's new text mostly (at least half its characters) as inserted text, i.e. text the
    patch quotes. Each hunk is diffed as ``byte_edits`` diffs it, so what a repair keeps in place (a line wrapped in a guard,
    commented out or with a path shortened) isn't quoted, while a line moved or copied from elsewhere is, even where the
    diff splits it on characters it shares with the line it replaces."""
    text = decode(data)[0]
    lines = {c for raw in (data, *originals) for line in decode(raw)[0].splitlines() if len(c := line.strip()) >= QUOTE_MIN}
    found = set()
    for start, end, replacement, _ in _hunks(text, line_edits):
        inserted = [False] * len(replacement)
        for op, _a0, _a1, b0, b1 in difflib.SequenceMatcher(None, text[start:end], replacement, autojunk=False).get_opcodes():
            if op != "equal":
                inserted[b0:b1] = [True] * (b1 - b0)
        for line in lines:
            at = replacement.find(line)
            while at >= 0:
                if 2 * sum(inserted[at:at + len(line)]) >= len(line):
                    found.add(line)
                    break
                at = replacement.find(line, at + 1)
    return sorted(found)


# ---------- the stored file ----------


def load(pkg: Package) -> RepairsFile:
    p = pkg.path(FILE)
    return RepairsFile.model_validate(pkg.read_json(FILE)) if p.exists() else RepairsFile()


def _save(pkg: Package, f: RepairsFile) -> None:
    atomic_write(pkg.path(FILE), dump_json(RepairsFile.model_validate(f.model_dump())))
    history.local_saved(pkg, FILE)


def _find(f: RepairsFile, patch_id: str) -> RepairPatch:
    p = next((p for p in f.patches if p.id == patch_id), None)
    if p is None:
        raise not_found("repair", patch_id)
    return p


def _replace(f: RepairsFile, p: RepairPatch) -> None:
    f.patches = [p if x.id == p.id else x for x in f.patches]


# ---------- fingerprints ----------


def plan_fingerprint(p: RepairPatch) -> str:
    """Everything an approval of this patch covers, except the other patches to the file."""
    return canonical_sha256(p.model_dump(mode="json", include={
        "target_file", "file_sha256", "bundle_fingerprint", "working_dir", "target_input_resource", "target_input_sha256", "edits",
        "category", "output_changing", "resulting_sha256", "rationale"}))


def composed_fingerprint(data: bytes, patches: list[RepairPatch]) -> str:
    """All patches of one file together, with the file they result in."""
    result = apply_edits(data, [e for p in patches for e in p.edits])
    return canonical_sha256([_sha(data), sorted([p.id, p.plan_fingerprint] for p in patches), _sha(result)])


def _approved(f: RepairsFile, target_file: str) -> list[RepairPatch]:
    return [p for p in f.patches if p.status == "approved" and p.target_file == target_file]


def apply_approved(pkg: Package) -> dict[str, bytes]:
    """The patched content of every file with approved patches, by package path. Refused if a file changed since."""
    f = load(pkg)
    approved = {p.target_file for p in f.patches if p.status == "approved"}
    if not approved:
        return {}
    bundle = bundle_fingerprint(pkg)
    out = {}
    for path in sorted(approved):
        patches = _approved(f, path)
        data = pkg.path(path).read_bytes() if pkg.path(path).is_file() else b""
        for p in patches:
            if p.file_sha256 != _sha(data) or p.plan_fingerprint != plan_fingerprint(p) or _sha(apply_edits(data, p.edits)) != p.resulting_sha256:
                raise conflict("patch_stale", f"{path} or patch {p.id} changed since the patch was approved", {"patch": p.id})
            if p.bundle_fingerprint != bundle:
                raise conflict("patch_stale", f"the inputs changed since patch {p.id} was approved", {"patch": p.id})
            if not p.output_changing:
                # Where files are staged and scripts run isn't part of the approval, and decides what a path names. The rules for
                # what may claim not to change outputs can also have become stricter since.
                try:
                    _, _, input_sha = _checked(pkg, target_file=p.target_file, edits=p.edits, category=p.category, output_changing=False,
                                               working_dir=p.working_dir, target_input=p.target_input_resource)
                except ApiError as e:
                    raise conflict("patch_stale", f"patch {p.id} can no longer be applied as approved: {e.message}", {"patch": p.id})
                if input_sha != p.target_input_sha256:
                    raise conflict("patch_stale", f"the input patch {p.id} points to changed", {"patch": p.id})
        # A person approved exactly this combination (the latest approval names all patches before it).
        if composed_fingerprint(data, patches) not in {p.composed_plan_fingerprint for p in patches}:
            raise conflict("patch_stale", f"the approved patches to {path} were not approved together", {"patches": [p.id for p in patches]})
        out[path] = apply_edits(data, [e for p in patches for e in p.edits])
    return out


# ---------- path_portability ----------


def _requires(reason: str) -> Exception:
    return invalid("patch_requires_output_changing", f"this patch must be marked output_changing: {reason}", {"reason": reason})


def _tail(path: str) -> list[str]:
    return [p for p in re.split(r"[/\\]", path) if p not in ("", ".")]


def _common_tail(a: str, b: str) -> int:
    n = 0
    for x, y in zip(reversed(_tail(a)), reversed(_tail(b))):
        if x != y:
            break
        n += 1
    return n


def _project_root(staged: set[str], working_dir: str) -> str:
    """Where R's here package starts: the nearest folder at or above the working directory with a project file."""
    d = working_dir
    while True:
        names = {posixpath.basename(s) for s in staged if (posixpath.dirname(s) or ".") == d}
        if names & {".here", "DESCRIPTION", "_quarto.yml"} or any(n.endswith(".Rproj") for n in names):
            return d
        if d == ".":
            return working_dir
        d = posixpath.dirname(d) or "."


def _resolve(base: str, path: str) -> str | None:
    """The workspace path a relative path stands for; None if it is absolute, a URL or leaves the workspace."""
    if not path or "\\" in path or path.startswith(("/", "~")) or ":" in path or re.search(f"[{CONTROL_CHARS}]", path):
        return None
    full = posixpath.normpath(posixpath.join(base, path))
    return None if full == ".." or full.startswith("../") else full


def verify_path_portability(pkg: Package, target_file: str, old: bytes, edits: list[LineEdit], working_dir: str, target: Resource) -> None:
    """Only paths of reading calls changed, and each now names ``target`` instead of the same file somewhere else."""
    a, _, _ = decode(old)
    try:
        found = path_changes(a, edits, posixpath.splitext(target_file)[1])
    except NotMechanical as e:
        raise _requires(str(e))
    spec = load_spec(pkg)
    staged = staging_map(pkg, spec)
    dest = staged.get(target.path)
    if dest is None:
        raise _requires(f"{target.path} is not staged")
    for e in spec.entrypoints if spec else []:
        if resolve_script(staged, e) == target_file and e.working_dir != working_dir:
            raise _requires(f"entrypoint {e.id} runs this file in {e.working_dir}, not in {working_dir}")
    root = _project_root(set(staged.values()), working_dir)
    if found.dir_changes > 1 or (found.dir_changes and any(c.kind == "file" for c in found.paths)):
        raise _requires("the code sets its own working directory, so the new path can't be resolved")
    for c in found.paths:
        _verify_change(c, root if c.kind == "here" else working_dir, dest, target, staged)


def _verify_change(c: PathChange, base: str, dest: str, target: Resource, staged: dict[str, str]) -> None:
    old_tail, resolved = _tail(c.old), _resolve(base, c.new)
    if resolved is None:
        raise _requires(f"{c.new!r} is not a relative path inside the workspace")
    if c.kind == "dir":
        if not old_tail or posixpath.basename(resolved) != old_tail[-1] or posixpath.dirname(dest) != resolved:
            raise _requires("the new working directory must be the target input's folder and keep the old folder's name")
        return
    if resolved != dest:
        raise _requires(f"{c.new!r} is not the target input ({dest} in the workspace)")
    if not old_tail or old_tail[-1] != posixpath.basename(target.path) or old_tail[-1] != posixpath.basename(dest):
        raise _requires("the file name changed")
    # Same name is not same file: the old path must not stand for another input, in the workspace or by its folders.
    before = _resolve(base, c.old)
    if before != dest and before in staged.values():
        raise _requires(f"the old path already names another input ({before})")
    score = _common_tail(c.old, dest)
    rivals = [s for s in staged.values() if s != dest and posixpath.basename(s) == old_tail[-1] and _common_tail(c.old, s) >= score]
    if rivals:
        raise _requires(f"the old path could as well stand for {', '.join(sorted(rivals))}")


# ---------- proposing, approving, rejecting ----------


def list_repairs(pkg: Package) -> RepairsFile:
    """As stored, with each open proposal's composed fingerprint as it is now (other patches may have been approved since)."""
    f = load(pkg)
    for p in [p for p in f.patches if p.status == "proposed"]:
        _replace(f, p.model_copy(update={"composed_plan_fingerprint": _composed_now(pkg, f, p)}))
    return f


def _composed_now(pkg: Package, f: RepairsFile, p: RepairPatch) -> str | None:
    path = pkg.path(p.target_file)
    if file_digest(pkg, p.target_file) != p.file_sha256:
        return None
    try:
        return composed_fingerprint(path.read_bytes(), [*_approved(f, p.target_file), p])
    except ApiError:  # no longer applies together with the approved patches
        return None


def _working_dirs(pkg: Package, target_file: str) -> set[str]:
    """The actual launch directories, independent of what a repair claims."""
    spec = load_spec(pkg)
    if not spec:
        return set()
    staged = staging_map(pkg, spec)
    return {e.working_dir for e in spec.entrypoints if e.enabled and resolve_script(staged, e) == target_file}


def _checked(pkg: Package, *, target_file: str, edits: list[LineEdit], category: str, output_changing: bool, working_dir: str,
             target_input: str | None) -> tuple[bytes, bytes, str | None]:
    """The file, the patched file, and the hash of the input the new path names; refused unless the patch may be recorded as asked."""
    resource = next((r for r in used_inputs(pkg.load()) if r.path == target_file), None)
    if resource is None or not pkg.path(target_file).is_file():
        raise invalid("invalid_reference", f"{target_file!r} is not a used input")
    if guess_role(target_file) != "code":
        raise invalid("invalid_reference", f"{target_file!r} is not a code file; data are never patched")
    old = pkg.path(target_file).read_bytes()
    new = apply_edits(old, edits)
    if new == old:
        raise invalid("patch_apply_failed", "the patch changes nothing")
    target = None
    if target_input is not None:
        target = next((r for r in used_inputs(pkg.load()) if r.name == target_input), None)
        if target is None or not pkg.path(target.path).is_file():
            raise invalid("invalid_reference", f"no used input {target_input!r}. Give the input's resource name or its package path.")
    if not output_changing and category not in MECHANICAL:
        raise _requires(f"a {category} patch can change results")
    if category == "path_portability" and not output_changing:
        if target is None:
            raise _requires("target_input_resource must name the input the new path points to")
        verify_path_portability(pkg, target_file, old, edits, working_dir, target)
    elif not output_changing:
        (a, encoding, _), (_, now_in, _) = decode(old), decode(new)
        try:
            if encoding != now_in:
                raise NotMechanical("the encoding of the file itself changed")
            dirs = _working_dirs(pkg, target_file) if category == "output_dir_creation" else set()
            if category == "output_dir_creation" and working_dir != "." and dirs != {working_dir}:
                raise NotMechanical("the working directory does not match the enabled entrypoint")
            verify_mechanical(category, a, edits, posixpath.splitext(target_file)[1], working_dir, multiple_working_dirs=len(dirs) > 1)
        except NotMechanical as e:
            raise _requires(str(e))
    return old, new, file_digest(pkg, target.path) if target else None


def retire_moved_folders(pkg: Package) -> list[str]:
    """An automated setup may change where a previously approved mkdir would run."""
    f = load(pkg)
    messages = []
    for p in f.patches:
        if (p.status == "approved" and p.attested_by == AI_ATTESTER and p.category == "output_dir_creation"
                and not p.output_changing and p.working_dir != "." and _working_dirs(pkg, p.target_file) != {p.working_dir}):
            # A later AI edit on another line was attested in combination with this
            # one. Bind it to the reduced plan only if that earlier hash still holds.
            approved = _approved(f, p.target_file)
            _replace(f, p.model_copy(update={"status": "superseded"}))
            for q in approved:
                if q.attested_by != AI_ATTESTER and q.attested_at >= p.attested_at:
                    _replace(f, q.model_copy(update={"status": "proposed", "attested_by": None, "attested_at": None}))
                    messages.append(f"Repair {q.id} needs review again because it was approved together with superseded repair {p.id}.")
            remaining = _approved(f, p.target_file)
            if remaining and remaining[-1].attested_by == AI_ATTESTER:
                data = pkg.path(p.target_file).read_bytes()
                if composed_fingerprint(data, approved) in {q.composed_plan_fingerprint for q in approved}:
                    _replace(f, remaining[-1].model_copy(update={"composed_plan_fingerprint": composed_fingerprint(data, remaining)}))
            messages.append(f"Repair {p.id} superseded because the working directory changed. Propose it again if needed.")
    if messages:
        _save(pkg, f)
        write_reproduction_notes(pkg)
    return messages


def propose_repair(pkg: Package, data: dict[str, Any], *, automated: bool = False) -> RepairPatch:
    """``data``: target_file, edits, category, rationale, and optionally working_dir, target_input_resource and
    output_changing (default: whether the category can change results). Verified technical adaptations
    (``output_changing = False``) are auto-approved and disclosed in REPRODUCTION-NOTES.txt; changes that may affect results
    remain ``proposed`` until explicitly approved by a person or by the automation coordinator."""
    require_track(pkg)
    category = data["category"]
    output_changing = data.get("output_changing")
    if output_changing is None:
        output_changing = category not in MECHANICAL
    with pkg.locked():
        f = load(pkg)
        zero = "sha256:" + "0" * 64
        try:  # shape and paths first; the hashes are filled in below
            p = RepairPatch.model_validate({
                **data, "id": f"P{f.last_patch + 1:02d}", "output_changing": output_changing or category not in MECHANICAL,
                "created_at": now(), "file_sha256": zero, "bundle_fingerprint": zero, "resulting_sha256": zero, "plan_fingerprint": zero})
        except ValidationError as e:
            raise invalid("schema_invalid", "invalid repair", {"errors": pydantic_errors(e)})
        if p.target_input_resource and (named := next((r.name for r in used_inputs(pkg.load()) if r.path == p.target_input_resource), None)):
            p = p.model_copy(update={"target_input_resource": named})  # a package path is as exact as the name; store the name
        if category == "output_dir_creation" and p.working_dir == "." and not output_changing:
            dirs = _working_dirs(pkg, p.target_file)
            if len(dirs) == 1:
                p = p.model_copy(update={"working_dir": next(iter(dirs))})
        old, new, input_sha = _checked(pkg, target_file=p.target_file, edits=p.edits, category=category, output_changing=output_changing,
                                       working_dir=p.working_dir, target_input=p.target_input_resource)
        p = p.model_copy(update={"file_sha256": _sha(old), "bundle_fingerprint": bundle_fingerprint(pkg), "resulting_sha256": _sha(new),
                                 "target_input_sha256": input_sha})
        p = p.model_copy(update={"plan_fingerprint": plan_fingerprint(p)})
        # Exclude replaced edits from the composed hash. Nothing is saved if the new
        # proposal conflicts with any remaining approval, including a person's.
        for q in f.patches:
            if q.target_file != p.target_file:
                continue
            overlaps = any(x.start_line <= y.end_line and y.start_line <= x.end_line for x in q.edits for y in p.edits)
            if ((q.status == "proposed" and (overlaps or q.file_sha256 != p.file_sha256))
                    or (automated and overlaps and q.status == "approved" and q.attested_by == AI_ATTESTER)):
                _replace(f, q.model_copy(update={"status": "superseded"}))
        composed = composed_fingerprint(old, [*_approved(f, p.target_file), p])
        p = p.model_copy(update={"composed_plan_fingerprint": composed})
        if not p.output_changing:
            p = p.model_copy(update={"status": "approved", "attested_by": AI_ATTESTER if automated else AUTO_ATTESTER, "attested_at": now()})
        f.patches.append(p)
        f.last_patch += 1
        _save(pkg, f)
        if p.status == "approved":
            write_reproduction_notes(pkg)
        return p


def approve_repair(pkg: Package, patch_id: str, *, expected_plan_fingerprint: str, expected_composed_plan_fingerprint: str,
                   attested_by: str, within_job: bool = False) -> RepairPatch:
    require_track(pkg)
    if not within_job:
        jobs.ensure_idle(pkg)
    with pkg.locked():
        f = load(pkg)
        p = _find(f, patch_id)
        if p.status != "proposed":
            raise conflict("patch_stale", f"{patch_id} is {p.status}, not proposed", {"status": p.status})
        live = {"file_sha256": file_digest(pkg, p.target_file), "bundle_fingerprint": bundle_fingerprint(pkg), "plan_fingerprint": plan_fingerprint(p)}
        # plan_fingerprint covers file_sha256 and bundle_fingerprint as well as the edits and rationale.
        drift = [k for k, v in live.items() if v != getattr(p, k)]
        if expected_plan_fingerprint != p.plan_fingerprint and "plan_fingerprint" not in drift:
            drift.append("plan_fingerprint")
        if drift:
            raise conflict("patch_stale", f"{patch_id} no longer fits: {', '.join(drift)} changed", {"changed": drift})
        old, new, input_sha = _checked(pkg, target_file=p.target_file, edits=p.edits, category=p.category, output_changing=p.output_changing,
                                       working_dir=p.working_dir, target_input=p.target_input_resource)
        composed = composed_fingerprint(old, [*_approved(f, p.target_file), p])
        drift = [k for k, same in (("resulting_sha256", _sha(new) == p.resulting_sha256), ("target_input_sha256", input_sha == p.target_input_sha256),
                                   ("composed_plan_fingerprint", composed == expected_composed_plan_fingerprint)) if not same]
        if drift:
            raise conflict("patch_stale", f"{patch_id} no longer fits: {', '.join(drift)} changed", {"changed": drift})
        if not attested_by or not attested_by.strip():
            raise invalid("invalid_reference", "attested_by must not be empty")
        p = p.model_copy(update={"status": "approved", "attested_by": attested_by.strip(), "attested_at": now(), "composed_plan_fingerprint": composed})
        _replace(f, p)
        _save(pkg, f)
        write_reproduction_notes(pkg)
        return p


def reject_repair(pkg: Package, patch_id: str) -> RepairPatch:
    """Reject a proposal, or withdraw an approval. Patches to the file approved later were approved together with a withdrawn
    one, so they go back to being proposals."""
    require_track(pkg)
    jobs.ensure_idle(pkg)
    with pkg.locked():
        f = load(pkg)
        p = _find(f, patch_id)
        if p.status == "superseded":
            raise conflict("patch_stale", f"{patch_id} was replaced by a newer proposal", {"status": p.status})
        for q in _approved(f, p.target_file) if p.status == "approved" else []:
            if q.id != p.id and q.attested_at >= p.attested_at:
                _replace(f, q.model_copy(update={"status": "proposed", "attested_by": None, "attested_at": None}))
        p = p.model_copy(update={"status": "rejected", "attested_by": None, "attested_at": None})
        _replace(f, p)
        _save(pkg, f)
        write_reproduction_notes(pkg)
        return p


# ---------- REPRODUCTION-NOTES.txt ----------


def _prose(text: str, lines: list[str]) -> str:
    """One line, without any of these lines of code (the notes are archived; the authors' code is not ours)."""
    out = re.sub(rf"[{CONTROL_CHARS}\s]+", " ", text).strip()
    code = {re.sub(r"\s+", " ", line).strip() for line in lines}
    for line in sorted((c for c in code if len(c) >= 6), key=len, reverse=True):
        out = out.replace(line, "[code omitted]")
    return out


def _port_notes(pkg: Package, spec: OriginalCodeSpec | None) -> list[str]:
    """Every approved translation. Without source lines of the original or of the translation, which can repeat them."""
    ports = [e for e in spec.entrypoints if e.ported_from and e.port_approved_by] if spec else []
    if not ports:
        return []
    out = ["PORTED SCRIPTS", "", "Translations in ports/ stand in for the unchanged originals in inputs/. Each entry records who applied it.", ""]
    for e in ports:
        rationale, approved_by = _port_text(pkg, e)
        out += [f"{e.id}  {e.path}", f"  original: {e.ported_from} {e.port_source_sha256}", f"  translation: {e.path} {e.port_sha256}",
                f"  rationale: {rationale}", f"  approved by: {approved_by}, {e.port_approved_at.isoformat() if e.port_approved_at else ''}", ""]
    return out


PORT_CHANGED = "[withheld: the original or the translation changed since the approval]"


def _port_text(pkg: Package, e) -> tuple[str, str]:
    """(rationale, approved_by) of an approved translation without source lines. Only while both files are the approved ones:
    the lines that are redacted are those on disk, so after a change a quoted line of the approved files could slip through."""
    if port_problem(pkg, e):
        return PORT_CHANGED, PORT_CHANGED
    lines = [line for rel in (e.ported_from, e.path) if pkg.path(rel).is_file() for line in decode(pkg.path(rel).read_bytes())[0].splitlines()]
    return _prose(e.port_rationale or "", lines), _prose(e.port_approved_by or "", lines)


def disclosure(pkg: Package, spec: OriginalCodeSpec | None) -> dict[str, Any]:
    """The approved patches and ported scripts for report.html, with the same rules as the notes: no source lines.
    error: why repairs.json can't be read (the patches are then unknown, not absent)."""
    try:
        f = load(pkg)
    except (ValueError, OSError) as e:
        f, error = RepairsFile(), f"{FILE} can't be read: {str(e).splitlines()[0] if str(e) else type(e).__name__}"
    else:
        error = None
    code = [line for p in f.patches for e in p.edits for line in (*e.expected_lines, *e.replacement_lines)]
    patches = []
    for p in sorted((p for p in f.patches if p.status == "approved"), key=lambda p: (p.target_file, p.id)):
        lines = ", ".join(str(e.start_line) if e.start_line == e.end_line else f"{e.start_line}–{e.end_line}"
                          for e in sorted(p.edits, key=lambda e: e.start_line))
        patches.append({"id": p.id, "target_file": p.target_file, "lines": lines, "category": p.category, "output_changing": p.output_changing,
                        "rationale": _prose(p.rationale, code), "attested_by": _prose(p.attested_by or "", code), "attested_at": p.attested_at,
                        "file_sha256": p.file_sha256, "resulting_sha256": p.resulting_sha256})
    ports = []
    for e in [e for e in spec.entrypoints if e.ported_from and e.port_approved_by] if spec else []:
        rationale, approved_by = _port_text(pkg, e)
        ports.append({"id": e.id, "path": e.path, "ported_from": e.ported_from, "port_sha256": e.port_sha256, "port_source_sha256": e.port_source_sha256,
                      "rationale": rationale, "approved_by": approved_by, "approved_at": e.port_approved_at, "changed": rationale == PORT_CHANGED})
    return {"patches": patches, "ports": ports, "error": error}


def write_reproduction_notes(pkg: Package) -> str | None:
    """Write (and register) the disclosure of the approved patches and ported scripts; None if there is nothing to disclose."""
    f = load(pkg)
    approved = [p for p in f.patches if p.status == "approved"]
    ports = _port_notes(pkg, load_spec(pkg))
    if not approved and not ports and not pkg.path(NOTES).exists():
        return None
    code = [line for p in f.patches for e in p.edits for line in (*e.expected_lines, *e.replacement_lines)]
    lines = ["REPRODUCTION NOTES", "", "Changes made to copies of the authors' code before it was run. The files in inputs/ are unchanged.",
             "Source lines are not quoted here: line numbers refer to the authors' file with the first hash.", ""]
    if not approved:
        lines += ["No changes.", ""]
    for p in sorted(approved, key=lambda p: (p.target_file, p.id)):
        ranges = ", ".join(str(e.start_line) if e.start_line == e.end_line else f"{e.start_line}-{e.end_line}"
                           for e in sorted(p.edits, key=lambda e: e.start_line))
        lines += [f"{p.id}  {p.target_file}", f"  lines: {ranges}", f"  file: {p.file_sha256} -> {p.resulting_sha256}", f"  category: {p.category}",
                  f"  output_changing: {'yes' if p.output_changing else 'no'}", f"  rationale: {_prose(p.rationale, code)}",
                  f"  attested by: {_prose(p.attested_by or '', code)}, {p.attested_at.isoformat() if p.attested_at else ''}", ""]
    text = "\n".join(lines + ports)
    if pkg.path(NOTES).is_file() and pkg.path(NOTES).read_bytes() == text.encode() and pkg.load().get("reproduction-notes"):
        return text
    with pkg.edit() as m:
        atomic_write(pkg.path(NOTES), text.encode())
        pkg.put(m, pkg.describe("reproduction-notes", NOTES, type="file", format="txt", mediatype="text/plain", meta=OtherMeta(kind="export", added_at=now())))
    return text


# ---------- repairs/patch.json ----------

NO_REPAIRS = "No repairs: the run executed the authors' files unchanged, so no patch is needed."
PATCHED = ("Every change made to the authors' files before the run, as byte edits of the originals. Only inserted text is quoted: "
           "no deleted text and no text the repairs left unchanged. The files in inputs/ are the unchanged originals.")
INSTRUCTIONS = [
    "Unpack the ZIP. If it holds inputs/, run: python repairs/apply_patch.py --out staged",
    "If the inputs were left out, obtain the authors' files from the source named here (source_bundle, or each file's source) and run: "
    "python repairs/apply_patch.py --source <folder with those files> --out staged",
    "The script finds each original by its original_sha256 (paths are hints only), refuses another version, checks each result against "
    "result_sha256 and writes the repaired files into the new folder at their staged_path; it never changes the originals.",
    "Python 3.9 or later, no network. --check verifies without writing anything.",
    "Every other file of the run's workspace is the unchanged file below author_root, at the same relative path; "
    "original_code.json lists the scripts that ran and any staged_paths that differ.",
]


def _unavailable(reason: str, fix: str) -> ApiError:
    return conflict("repair_patch_unavailable", f"a replayable patch of the approved repairs can't be made: {reason}. {fix} "
                                                "Nothing in the package was changed.", {"reason": reason})


def _locator(r: Resource) -> OriginalLocator | None:
    o = r.reprocrowd.origin
    if getattr(o, "type", None) != "fetched" or r.reprocrowd.archive:  # an unpacked member shares its archive's origin
        return None
    return OriginalLocator(repo=o.repo, id=o.id, url=o.url, path=o.path, commit=o.commit)


def has_locator(record: RepairPatchRecord) -> bool:
    """Whether a reader without inputs/ is told where to get every original the patch applies to."""
    b = record.source_bundle
    bundle = b is not None and any((b.source_url, b.repository, b.record_id))
    return bundle or all(f.source is not None and (f.source.url or f.source.id) for f in record.files)


def patch_record(pkg: Package) -> RepairPatchRecord:
    """The approved repairs of an original-code package as the run staged them, verified by replaying them with the applier the ZIP
    ships (from the package's inputs, by hash). Refused (``repair_patch_unavailable``) unless the replay gives exactly the staged
    bytes and the latest run applied exactly these patches."""
    from .evidence import latest_run

    spec = load_spec(pkg)
    staged = staging_map(pkg, spec)
    try:
        f = load(pkg)
    except (ValueError, OSError) as e:
        raise _unavailable(f"{FILE} can't be read ({type(e).__name__})", "Restore it from a copy, or reject and approve the repairs again.")
    approved = sorted((p for p in f.patches if p.status == "approved" and p.target_file in staged), key=lambda p: p.id)
    job = latest_run(pkg)
    run = job.result if job and job.result and job.result.type == "run" else None
    if run is not None and getattr(run, "applied_patches", None) is not None:
        ran = sorted((p.get("id"), p.get("plan_fingerprint")) for p in run.applied_patches)
        if ran != sorted((p.id, p.plan_fingerprint) for p in approved):
            raise _unavailable("the approved repairs aren't the ones the latest run applied", "Run the code again with the current repairs.")
    b = spec.source_bundle if spec else None
    bundle = BundleLocator(source_url=b.source_url, repository=b.repository, record_id=b.record_id, commit=b.commit,
                           archive_name=b.archive_name, archive_sha256=b.archive_sha256) if b else None
    if bundle is not None and not any(bundle.model_dump(exclude_none=True).values()):
        bundle = None
    common = {"run": job.id if run is not None else None, "author_root": spec.author_root if spec else "inputs", "source_bundle": bundle}
    if not approved:
        return RepairPatchRecord(status="none", statement=NO_REPAIRS, **common)
    if run is None:
        raise _unavailable("no run has applied the approved repairs", "Run the code with the current repairs.")
    try:
        patched = apply_approved(pkg)
    except ApiError as e:
        raise _unavailable(e.message, "Review the repairs again (approve or reject them) and run the code again.")
    resources = {r.path: r for r in used_inputs(pkg.load())}
    # by the recorded role and by the name (which the run's fingerprints fix: a role can be changed after the run)
    code = {r.path for r in resources.values() if "code" in (getattr(r.reprocrowd, "role", None), guess_role(r.path))} | {p.target_file for p in approved}
    redistributable = bool(b and b.license_info.redistribution_allowed == "yes")
    files = []
    for path in sorted({p.target_file for p in approved}):
        data = pkg.path(path).read_bytes()
        patches = [p for p in approved if p.target_file == path]
        encoding, edits = byte_edits(data, [e for p in patches for e in p.edits])
        # the app's verified mechanical adaptations write their own text; a person's or an agent's repair may copy the authors'
        written = [e for p in patches if p.output_changing or p.category not in MECHANICAL for e in p.edits]
        others = [pkg.path(r).read_bytes() for r in sorted(code - {path})]  # every author code file the run used
        if not redistributable and quoted_lines(data, written, others):
            raise _unavailable(f"a repair of {path} ({', '.join(p.id for p in patches)}) would quote a line of the authors' code (moved or "
                               "copied, not kept in place), which the patch would publish although the source's licence doesn't allow redistributing it",
                               "Rewrite the repair so it changes the authors' line where it is instead of repeating it, approve it and run again.")
        result = patched[path]
        files.append(PatchedFile(path=path, staged_path=staged[path], source=_locator(resources[path]), original_sha256=_sha(data),
                                 original_bytes=len(data), result_sha256=_sha(result), result_bytes=len(result), encoding=encoding,
                                 patches=[p.id for p in patches], edits=edits))
    record = RepairPatchRecord(status="patched", statement=PATCHED, instructions=INSTRUCTIONS, files=files, **common)
    try:
        replayed = apply_patch.replay(record.model_dump(mode="json"), [pkg.root])
    except apply_patch.PatchError as e:
        raise _unavailable(f"the patch doesn't replay: {e}", "Report this as a bug.")
    if replayed != {staged[p]: data for p, data in patched.items() if p in staged}:
        raise _unavailable("replaying the patch doesn't give the staged files", "Report this as a bug.")
    ran = run.staged_sha256
    # Runs recorded since the staged hashes exist (launch2- snapshots) must have them: an empty record means staging didn't finish.
    if not ran and str((run.snapshot or {}).get("original_code.json", "")).startswith("launch2-"):
        raise _unavailable("the latest run didn't finish staging the repaired files", "Run the code again with the current repairs.")
    if ran and any(ran.get(f.staged_path) != f.result_sha256 for f in files):
        raise _unavailable("the patched files aren't the ones the latest run staged", "Run the code again with the current repairs.")
    return record
