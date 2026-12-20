"""Whole-package validation in one go:

0. version     the versions of the stored files (versions.py): a package this backend can't read gets that one problem, and
               the files of a read-only package are checked against their own schema copies, not the current models
1. manifest   datapackage.json against the Manifest model
2. frictionless  file integrity (bytes, sha256) and the Data Package descriptor
3. jsonschema  every resource with a jsonSchema, against the schema copy in the package
4. model       the same JSON files against the Pydantic models (cross-field rules JSON Schema can't express)
5. semantic    references resolve, inputs/targets/bundles exist, no cycles, untracked files
"""
from __future__ import annotations

import json
from typing import Literal

import jsonschema
from frictionless import validate as fl_validate
from pydantic import BaseModel, ValidationError

from .curation import CURATIONS, Context, Curation, action_cycle
from .errors import ApiError, pydantic_errors
from .files import untracked
from . import lint, versions
from .package import MANIFEST, Package
from .schemas import SCHEMAS, schema_path
from .schemas.curation import bundle_errors
from .schemas.manifest import Manifest

Stage = Literal["version", "manifest", "frictionless", "jsonschema", "model", "semantic", "code"]


class Issue(BaseModel):
    stage: Stage
    resource: str | None = None
    message: str


class ValidationReport(BaseModel):
    valid: bool
    errors: list[Issue]
    warnings: list[Issue]



def validate_package(pkg: Package, *, code_checks: lint.CodeCheckReport | None = None) -> ValidationReport:
    errors: list[Issue] = []
    warnings: list[Issue] = []

    def err(stage: Stage, msg: str, res: str | None = None):
        errors.append(Issue(stage=stage, resource=res, message=msg))

    def warn(stage: Stage, msg: str, res: str | None = None):
        warnings.append(Issue(stage=stage, resource=res, message=msg))

    # 0. version: before anything is read with this backend's models
    version = versions.check(pkg.root)
    if version.access in ("unsupported", "newer"):
        err("version", version.message)
        return ValidationReport(valid=False, errors=errors, warnings=warnings)
    if version.access == "read_only":
        warn("version", version.message)

    # 1. manifest
    manifest_path = pkg.path(MANIFEST)
    if (manifest_path.exists() or manifest_path.is_symlink()) and versions.regular_stat(pkg.root.resolve(), manifest_path) is None:
        err("manifest", f"{MANIFEST} is not a regular file inside the package")
        return ValidationReport(valid=False, errors=errors, warnings=warnings)
    try:
        m = versions.read("datapackage", json.loads(manifest_path.read_bytes()))
        assert isinstance(m, Manifest)
    except (ValidationError, FileNotFoundError, ValueError) as e:
        msgs = pydantic_errors(e) if isinstance(e, ValidationError) else [str(e)]
        for msg in msgs:
            err("manifest", msg)
        return ValidationReport(valid=False, errors=errors, warnings=warnings)

    # Every file must be a regular file inside the package: a symlink would put its target (an SSH key, say) into the archive.
    root = pkg.root.resolve()
    for r in m.resources:
        for rel in filter(None, (r.path, r.jsonSchema)):
            try:
                p = pkg.path(rel)
            except ApiError as e:
                err("manifest", e.message, r.name)
                continue
            if p.is_symlink() or (p.exists() and not p.resolve().is_relative_to(root)):
                err("manifest", f"{rel} is a symbolic link or lies outside the package; replace it with the file itself", r.name)
            elif p.exists() and not p.is_file():  # a folder, or a FIFO that would hang the integrity check
                err("manifest", f"{rel} is not a regular file", r.name)
    if errors:
        return ValidationReport(valid=False, errors=errors, warnings=warnings)

    # 2. frictionless: integrity of every file
    report = fl_validate(str(pkg.path(MANIFEST)))
    for task in report.tasks:
        for e in task.errors:
            err("frictionless", f"{e.type}: {e.note}", task.name)
    for e in report.errors:
        err("frictionless", f"{e.type}: {e.note}")

    # 3 + 4. JSON resources against their schema and model
    name_of = {schema_path(n): n for n in SCHEMAS}
    for r in m.resources:
        if not r.jsonSchema:
            continue
        try:
            data = pkg.read_json(r.path)
            schema = pkg.read_json(r.jsonSchema)
        except (FileNotFoundError, json.JSONDecodeError) as e:
            err("jsonschema", str(e), r.name)
            continue
        for e in jsonschema.Draft202012Validator(schema).iter_errors(data):
            err("jsonschema", f"{'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}", r.name)
        if name := name_of.get(r.jsonSchema):
            try:
                versions.read(name, data)  # an older file of a read-only package through its reader
            except ValidationError as e:
                for msg in pydantic_errors(e):
                    err("model", msg, r.name)
            except ValueError as e:
                err("model", str(e), r.name)
    if errors:  # semantic checks assume well-formed files
        return ValidationReport(valid=False, errors=errors, warnings=warnings)
    if version.access == "read_only":  # they read the files with this version's models, which older files don't fit
        return ValidationReport(valid=True, errors=errors, warnings=warnings)

    # 5. semantic
    ctx = Context(pkg)
    for r in m.by_kind("extraction"):
        for ft in r.reprocrowd.fulltexts:
            if not m.get(ft):
                warn("semantic", f"source full text {ft} no longer exists", r.name)
    for kind in CURATIONS:
        cur = Curation(pkg, kind)
        everything = cur.effective(include_disabled=True)
        actions = [a for a, _ in everything] if kind == "actions" else None
        bundles = cur.load().bundles if kind == "targets" else []
        for msg in bundle_errors(bundles) + [f"{b.id}: {e}" for b in bundles for e in ctx.ref_errors(b.refs)]:
            err("semantic", msg, kind)
        for item, origin in everything:
            for msg in ctx.item_errors(cur.spec, item, actions, bundles):
                (warn if origin.get("disabled") else err)("semantic", f"{item.id}: {msg}", kind)
        if kind == "actions":
            enabled = [a for a, o in everything if not o.get("disabled")]
            if cycle := action_cycle(enabled):
                err("semantic", f"dependency cycle {' → '.join(cycle)}", kind)
            enabled_targets = {t.id for t, _ in Curation(pkg, "targets").effective()}
            used_inputs = {r.name for r in m.by_kind("input") if r.reprocrowd.used}
            for a in enabled:
                for t in a.produces:
                    if t not in enabled_targets:
                        warn("semantic", f"{a.id} produces {t}, which is disabled", kind)
                for i in a.inputs:
                    if i not in used_inputs:
                        warn("semantic", f"{a.id} uses input {i}, which is marked unused", kind)
    if m.reprocrowd.track == "original_code":
        from . import original_code  # imports the verdict, which imports this module

        for msg, disabled in original_code.package_label_errors(pkg):
            (warn if disabled else err)("semantic", msg, original_code.RESOURCE)
    for rel in untracked(pkg, m):
        warn("semantic", f"untracked file {rel} (POST /packages/{{pkg}}:sync registers it)")
    # 6. code: confidence-gated static code and portability warnings (never block validation)
    cc = code_checks if code_checks is not None else lint.check_package(pkg)
    for f in cc.findings:
        loc = f"{f.file}:{f.line}" if f.file and f.line else f.file
        warn("code", f"[{f.rule}] {f.message}", loc)
    return ValidationReport(valid=not errors, errors=errors, warnings=warnings)

