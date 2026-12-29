"""Input files of the reproduction (data / code / other), under inputs/. Zip archives are unpacked; the
archive and each member are resources, members point to their archive."""
from __future__ import annotations

import mimetypes
import shutil
import zipfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator

from .config import settings
from .errors import ApiError, conflict, invalid, not_found
from .package import Package, slug
from .schemas.common import now
from .schemas.manifest import InputMeta, LocalOrigin, Manifest, Resource, Role, UploadOrigin
from .uploads import copy_limited, upload_name

DATA_EXT = {"csv", "tsv", "tab", "txt", "dat", "json", "jsonl", "ndjson", "xml", "xlsx", "xls", "ods", "sav", "zsav", "por", "dta",
            "sas7bdat", "xpt", "rds", "rdata", "rda", "feather", "parquet", "arrow", "h5", "hdf5", "nc", "mat", "sqlite", "db",
            "gpkg", "shp", "geojson", "npy", "npz", "pkl", "pickle"}
CODE_EXT = {"r", "rmd", "qmd", "py", "ipynb", "do", "ado", "sas", "sps", "m", "jl", "stan", "sh", "bash", "sql", "c", "cpp",
            "h", "js", "ts", "java", "scala", "go", "rs", "f90", "pl", "rb", "smk", "nf", "wdl", "mk"}
CODE_NAMES = {"snakefile", "makefile", "dockerfile", "_targets.r", "description", "requirements.txt", "environment.yml", "renv.lock"}
# What gets unpacked is decided by file type, not content: xlsx, docx, ods, npz, jar... are zip files inside too, but
# they are single files that stay whole.
ARCHIVE_SUFFIXES = {".zip"}
ZIP_DOCUMENTS = {"xlsx", "docx", "ods", "odt", "pptx", "npz"}


def guess_role(path: str) -> Role:
    name = Path(path).name.lower()
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    if name in CODE_NAMES or ext in CODE_EXT:
        return "code"
    if ext in DATA_EXT:
        return "data"
    return "other"


def paper_source(root: Path, path: str) -> Path:
    source = _source(path)
    if source.is_relative_to(root) or root.is_relative_to(source):
        raise ApiError(400, "invalid_path", "Choose source files outside the paper project, not its packages or generated results.")
    return source


def _directory_files(src: Path) -> Iterator[Path]:
    """The same visible regular files for routing and import. R projects can have a .here marker."""
    for p in src.rglob("*"):
        rel = p.relative_to(src)
        hidden = any(part.startswith(".") for part in rel.parts[:-1]) or (rel.name.startswith(".") and rel.name != ".here")
        if not hidden and not p.is_symlink() and p.is_file():
            yield rel


def check_study_inputs(source: Path) -> None:
    """Fail before importing a mixed deposit. File types cannot tell study data from author output in it."""
    generated = {"datapackage.json", "repairs.json", "same_results.json", "main_claims.json", "descriptive.json", "verdict.json", "original_code.json",
                 "comparison.json", "provisional.json", "interpretation.json", "report.html", "other_track.json", "extraction_snapshot.json"}

    def check(rel: Path) -> None:
        if rel.suffix.lower() in ARCHIVE_SUFFIXES:
            raise invalid("request_invalid", f"Add {rel} separately to check its contents before sharing study data.")
        folder = next((p for p in rel.parts[:-1] if p.lower() in {"outputs", "repairs", "llm-calls", "jobs", "snapshots"}), None)
        if folder or guess_role(str(rel)) == "code" or rel.name.lower() in generated:
            reason = f"is in a potential results folder ({folder})" if folder else "looks like author code or results"
            raise invalid("request_invalid", f"{rel} {reason}. Add the project under Author scripts "
                          "(--role code), then add only study data separately for recreation.")

    def check_file(path: Path, rel: Path) -> None:
        if not path.is_file():
            return  # let the importer report a missing file before classifying its name
        is_archive = path.suffix.lower() in ARCHIVE_SUFFIXES
        if not is_archive or path != source:
            check(rel)
        if not is_archive and not zipfile.is_zipfile(path):
            return
        if not is_archive and path.suffix.lower()[1:] not in ZIP_DOCUMENTS:
            raise invalid("invalid_archive", f"{rel} is a ZIP archive. Give it a .zip extension and add it separately.")
        try:
            with zipfile.ZipFile(path) as archive:
                for info in archive.infolist():
                    if not info.is_dir():
                        check(Path(info.filename.replace("\\", "/")))
        except zipfile.BadZipFile as e:
            raise invalid("invalid_archive", f"{rel}: {e}") from e

    if source.is_dir():
        reserved = {"outputs", "repairs", "llm-calls", "jobs", "snapshots"}
        if source.name.lower() in reserved:
            raise invalid("request_invalid", f"{source.name} is a reserved generated folder and cannot be imported as study data.")
        for rel in _directory_files(source):
            check_file(source / rel, rel)
    else:
        check_file(source, Path(source.name))


def _register(pkg: Package, m: Manifest, rel: str, meta: InputMeta) -> Resource:
    ext = rel.rsplit(".", 1)[-1].lower() if "." in Path(rel).name else ""
    mediatype = mimetypes.guess_type(rel)[0] or "application/octet-stream"
    name = Package.free_name(m, "in-" + slug(rel.removeprefix("inputs/"), 60))
    return pkg.put(m, pkg.describe(name, rel, type="file", format=ext or "bin", mediatype=mediatype, meta=meta))


MAX_DIRECTORY_FILES = 5000


def _source(path: str) -> Path:
    src = Path(path).expanduser().resolve()
    if not settings().path_allowed(src):
        raise ApiError(403, "path_not_allowed", f"{src} is outside the configured allowed_roots")
    return src


def add(pkg: Package, path: str, role: Role | None, note: str, unpack: bool) -> list[Resource]:
    """A local file (zip archives unpacked) or a whole directory."""
    src = _source(path)
    if src.is_dir():
        return add_directory(pkg, src, role, note)
    if not src.is_file():
        raise ApiError(400, "not_a_file", f"{src} is not a readable file or directory")
    return _add_file(pkg, src.name, lambda dest: shutil.copyfile(src, dest), LocalOrigin(path=src.name), role, note, unpack)


def add_upload(pkg: Package, filename: str, data: BinaryIO, role: Role | None, note: str, unpack: bool) -> list[Resource]:
    """An uploaded file (multipart): same as a local file."""
    name = upload_name(filename)
    return _add_file(pkg, name, lambda dest: copy_limited(data, dest), UploadOrigin(filename=name), role, note, unpack)


def _ensure_idle(pkg: Package) -> None:
    from . import jobs

    jobs.ensure_idle(pkg)


def _add_file(pkg: Package, filename: str, write: Callable[[Path], None], origin, role: Role | None, note: str, unpack: bool) -> list[Resource]:
    # Keep cleanup under the lock through validation and the manifest write on exit from edit().
    with pkg.locked(), ExitStack() as rollback:
        with pkg.edit() as m:
            _ensure_idle(pkg)
            rel = pkg.free_path(f"inputs/{filename}")
            dest = pkg.path(rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.touch(exist_ok=False)
            rollback.callback(dest.unlink, missing_ok=True)
            write(dest)
            is_zip = unpack and dest.suffix.lower() in ARCHIVE_SUFFIXES and zipfile.is_zipfile(dest)
            archive = _register(pkg, m, rel, InputMeta(added_at=now(), role=role or ("other" if is_zip else guess_role(rel)), note=note, origin=origin))
            added = [archive]
            if is_zip:
                try:
                    added.extend(_unpack(pkg, m, dest, rel, archive.name, origin, rollback))
                except zipfile.BadZipFile as e:
                    raise invalid("invalid_archive", f"{filename}: {e}") from e
        rollback.pop_all()
        return added


def add_directory(pkg: Package, src: Path, role: Role | None, note: str) -> list[Resource]:
    """Every regular file below ``src`` (hidden files and folders and symlinks are skipped, except ``.here``,
    which marks a project root for R's here package; zips stay packed)."""
    files = []
    for rel in sorted(_directory_files(src)):
        try:
            pkg.path(f"inputs/{rel.as_posix()}")  # before anything is copied: no line breaks etc. in the names
        except ApiError:
            raise ApiError(400, "invalid_filename", f"unusable file name {rel.as_posix()!r} in {src}; rename it, or zip the folder without it")
        files.append(rel)
        if len(files) > MAX_DIRECTORY_FILES:
            raise invalid("directory_too_large", f"{src} has more than {MAX_DIRECTORY_FILES} files; zip the part you need")
    if not files:
        raise invalid("directory_empty", f"{src} contains no regular files")
    out = []
    with pkg.edit() as m:
        _ensure_idle(pkg)
        base = pkg.free_path(f"inputs/{src.name}")
        origin = LocalOrigin(path=src.name)
        for rel in files:
            member_rel = f"{base}/{rel.as_posix()}"
            dest = pkg.path(member_rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src / rel, dest)
            out.append(_register(pkg, m, member_rel, InputMeta(added_at=now(), role=role or guess_role(member_rel), note=note, origin=origin)))
    return out


# A member this much larger unpacked than packed is a zip bomb, not data (text compresses about 10:1, sparse CSVs 100:1).
MAX_COMPRESSION_RATIO = 1000


def _check_unpack_size(pkg: Package, zpath: Path, members: list[zipfile.ZipInfo]) -> None:
    """Refuse an archive before unpacking it when it would fill the disk. The sizes are the archive's own claims, which
    bind: zipfile stops reading a member at its declared size."""
    s = settings()
    total = sum(i.file_size for i in members)
    if len(members) > s.max_unpack_files:
        raise invalid("archive_too_large", f"{zpath.name} has {len(members)} files, more than the limit of {s.max_unpack_files} (max_unpack_files)")
    if total > s.max_unpack_mb * 1_000_000:
        raise invalid("archive_too_large", f"{zpath.name} unpacks to {total / 1e9:.1f} GB, more than the limit of "
                                           f"{s.max_unpack_mb / 1000:g} GB (max_unpack_mb)")
    bomb = next((i for i in members if i.file_size > 1_000_000 and i.file_size > MAX_COMPRESSION_RATIO * max(i.compress_size, 1)), None)
    if bomb:
        raise invalid("archive_too_large", f"{bomb.filename!r} in {zpath.name} is compressed more than {MAX_COMPRESSION_RATIO}:1, "
                                           "which data never is; the archive looks like a zip bomb")
    free = shutil.disk_usage(pkg.root).free
    if total > free:
        raise invalid("archive_too_large", f"{zpath.name} unpacks to {total / 1e9:.1f} GB, but only {free / 1e9:.1f} GB is free")


def _unpack(pkg: Package, m: Manifest, zpath: Path, rel: str, archive: str, origin, rollback: ExitStack) -> list[Resource]:
    base = pkg.free_path(rel.rsplit(".", 1)[0])
    out: list[Resource] = []
    with zipfile.ZipFile(zpath) as z:
        # Every name is checked before anything is written: zip slip (..), drive prefixes, and line breaks or other control
        # characters, which would end a comment line in the generated master script.
        members = []
        targets: set[Path] = set()
        for info in z.infolist():
            parts = [p for p in info.filename.replace("\\", "/").split("/") if p not in ("", ".")]
            if info.is_dir() or not parts or parts[0] == "__MACOSX" or parts[-1] == ".DS_Store":
                continue
            member_rel = f"{base}/{'/'.join(parts)}"
            try:
                dest = pkg.path(member_rel)
            except ApiError:
                raise invalid("invalid_archive", f"unsafe path in zip: {info.filename!r}")
            if dest in targets:
                raise invalid("invalid_archive", f"duplicate path in zip: {info.filename!r}")
            targets.add(dest)
            members.append((info, member_rel, dest))
        _check_unpack_size(pkg, zpath, [info for info, _, _ in members])
        if members:
            folder = pkg.path(base)
            folder.mkdir()
            rollback.callback(shutil.rmtree, folder)
        try:
            for info, member_rel, dest in members:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as fsrc, dest.open("xb") as fdst:
                    shutil.copyfileobj(fsrc, fdst)
                out.append(_register(pkg, m, member_rel, InputMeta(added_at=now(), role=guess_role(member_rel), archive=archive, origin=origin)))
        except (FileExistsError, NotADirectoryError, IsADirectoryError) as e:
            raise invalid("invalid_archive", f"conflicting paths in zip: {info.filename!r}") from e
    return out


def get(m: Manifest, name: str) -> Resource:
    r = m.get(name)
    if r is None or r.reprocrowd.kind != "input":
        raise not_found("input", name)
    return r


def patch(pkg: Package, name: str, changes: dict[str, Any]) -> Resource:
    allowed = {"role", "note", "used"}
    unknown = set(changes) - allowed
    if unknown:
        raise invalid("schema_invalid", f"cannot change {', '.join(sorted(unknown))}; patchable: role, note, used")
    with pkg.edit() as m:
        _ensure_idle(pkg)
        r = get(m, name)
        data = r.reprocrowd.model_dump() | {k: ("" if k == "note" and v is None else v) for k, v in changes.items()}
        r.reprocrowd = InputMeta.model_validate(data)
        return r


def _remove(pkg: Package, m: Manifest, tops: list[Resource]) -> list[str]:
    """Remove top-level inputs (archives with all their members), or none of them if an action uses any."""
    from .curation import Curation  # avoid import cycle

    members: dict[str, list[str]] = {}
    for x in m.by_kind("input"):
        if x.reprocrowd.archive:
            members.setdefault(x.reprocrowd.archive, []).append(x.name)
    doomed = [n for r in tops for n in (r.name, *members.get(r.name, []))]
    users = {a.id: sorted(set(a.inputs) & set(doomed)) for a, _ in Curation(pkg, "actions").effective(include_disabled=True)}
    users = {a: names for a, names in users.items() if names}
    if users:
        names = sorted({n for ns in users.values() for n in ns})
        by_input = {n: [a for a, ns in users.items() if n in ns] for n in names}
        raise conflict("in_use", f"{', '.join(names)} used by actions {', '.join(users)}",
                       {"used_by": list(users), "inputs": names, "by_input": by_input})
    for n in doomed:
        pkg.remove(m, n)
    for d in sorted((p for p in pkg.path("inputs").rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)):
        if not any(d.iterdir()):  # folders left empty by unpacked members
            d.rmdir()
    return doomed


def delete(pkg: Package, name: str) -> list[str]:
    """Delete an input (an archive with all its members). Members can only be marked unused."""
    with pkg.edit() as m:
        _ensure_idle(pkg)
        r = get(m, name)
        if r.reprocrowd.archive:
            raise conflict("archive_member", f"{name} belongs to {r.reprocrowd.archive}; mark it unused instead (used: false)")
        return _remove(pkg, m, [r])


def delete_many(pkg: Package, which: str) -> list[str]:
    """Delete several inputs at once, all or nothing. `all`: every input. `unused`: the files marked unused, and the
    archives none of whose members is used (archives that are partly used stay, with their unused members, since
    members can't be deleted on their own). Returns the names deleted."""
    with pkg.edit() as m:
        _ensure_idle(pkg)
        res = m.by_kind("input")
        members: dict[str, list[Resource]] = {}
        for r in res:
            if r.reprocrowd.archive:
                members.setdefault(r.reprocrowd.archive, []).append(r)
        tops = [r for r in res if not r.reprocrowd.archive]
        if which == "unused":
            def unused(r: Resource) -> bool:
                return not any(x.reprocrowd.used for x in members[r.name]) if r.name in members else not r.reprocrowd.used
            tops = [r for r in tops if unused(r)]
        return _remove(pkg, m, tops)
