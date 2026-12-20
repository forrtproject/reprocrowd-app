"""Export package schemas and generate backend documentation on demand.

    reprocrowd-schemas export [BACKEND_ROOT]     write schemas/*.schema.json, and a frozen copy for each new version;
                                                 and schemas/config-profiles.json, the profiles of the configuration
    reprocrowd-schemas check  [BACKEND_ROOT]     exit 1 if the JSON Schemas are out of date or changed without a version bump
    reprocrowd-schemas docs   [BACKEND_ROOT]     write docs/schemas.md and docs/openapi.json

Versions follow shape changes (issue #245): schemas/frozen/<name>/<version>.schema.json holds each schema as it was when its
version was first exported. A schema that differs from the frozen copy of its version in substance (anything but the $schema
and $id metadata, the title, description and examples annotations, the names of shared definitions and the order of required
fields) needs a version bump: the model's schema_version (datapackage.json: reprocrowd.version), or a prompt format's version
in SCHEMAS. Frozen copies are never changed or removed; CI checks that too.

Extraction recipes (issue #269) are checked along with them: export writes the record of a new recipe, and check fails when a
published one changed (see recipes/__init__.py).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .. import recipes
from ..config import AgentProfile, LlmProfile
from . import SCHEMAS, json_schema, json_schema_text


def _type(p: dict[str, Any]) -> str:
    if "$ref" in p:
        name = p["$ref"].split("/")[-1]
        return f"[{name}](#{name.lower()})"
    if "const" in p:
        return f"`{p['const']!r}`".replace("'", '"')
    if "enum" in p:
        return " \\| ".join(f'`"{v}"`' if isinstance(v, str) else f"`{v}`" for v in p["enum"])
    for key in ("anyOf", "oneOf"):
        if key in p:
            return " \\| ".join(_type(x) for x in p[key])
    t = p.get("type")
    if t == "array":
        return f"list of {_type(p.get('items', {}))}"
    if t == "object" and "additionalProperties" in p and isinstance(p["additionalProperties"], dict):
        return f"map of {_type(p['additionalProperties'])}"
    if t == "string" and p.get("format"):
        return f"string ({p['format']})"
    return str(t or "any")


def _table(model: dict[str, Any]) -> list[str]:
    props = model.get("properties", {})
    if not props:
        return []
    required = set(model.get("required", []))
    rows = ["| Field | Type | Req. | Description |", "|---|---|---|---|"]
    for name, p in props.items():
        notes = [p.get("description", "")]
        if "pattern" in p:
            notes.append(f"pattern `{p['pattern']}`")
        if "default" in p and p["default"] not in (None, [], {}):
            notes.append(f"default `{p['default']}`")
        text = "; ".join(n for n in notes if n).replace("|", "\\|").replace("\n", " ")
        rows.append(f"| `{name}` | {_type(p)} | {'yes' if name in required else ''} | {text} |")
    return rows


def _model_doc(name: str, model: dict[str, Any], level: str) -> list[str]:
    out = [f"{level} {name}", ""]
    if model.get("description"):
        out += [model["description"].strip(), ""]
    table = _table(model)
    if not table and "discriminator" in model:
        out += ["One of: " + ", ".join(_type(x) for x in model.get("oneOf", [])), ""]
    return out + table + [""]


def schemas_markdown() -> str:
    out = [
        "# Schemas",
        "",
        "Generated from the Pydantic models in `src/reprocrowd/schemas/` by `reprocrowd-schemas docs`.",
        "The JSON Schemas are in `schemas/`; every package gets a copy in its own `schemas/` folder.",
        "",
        "Validation beyond what JSON Schema expresses (references resolve, ids unique, no dependency cycles) is",
        "done by `GET /packages/{p}/validation` (src/reprocrowd/validation.py).",
        "",
    ]
    documented: set[str] = set()
    for name, entry in SCHEMAS.items():
        describes = entry.describes
        s = json_schema(name)
        out += [f"## `{name}`: {describes}", "", f"File: `schemas/{name}.schema.json`. Kind: `{entry.kind}`, version `{entry.version}`.", ""]
        out += _model_doc("Root", s, "###")
        for def_name, d in s.get("$defs", {}).items():
            if def_name in documented:  # shared definitions are documented once, at first use
                continue
            documented.add(def_name)
            out += _model_doc(def_name, d, "###")
    return "\n".join(out).rstrip() + "\n"


def profiles_schema() -> str:
    """What a profile in the configuration may hold ([llm.profiles.*], [agent.profiles.*]), with its defaults. The desktop app's
    profile form is built with it, as it must work while no backend runs. No package file: nothing to freeze or version."""
    return json.dumps({kind: model.model_json_schema() for kind, model in (("llm", LlmProfile), ("agent", AgentProfile))},
                      indent=2, ensure_ascii=False) + "\n"


def schema_outputs(root: Path) -> dict[Path, str]:
    return {root / "schemas" / f"{name}.schema.json": json_schema_text(name) for name in SCHEMAS} | {
        root / "schemas" / "config-profiles.json": profiles_schema()}


FROZEN = Path("schemas") / "frozen"
_NOT_SUBSTANCE = {"title", "description", "examples"}
_NAME_MAPS = {"properties", "patternProperties", "dependentSchemas"}  # keys are field names, values schemas
_DATA = {"const", "default", "enum"}  # values are data, kept as they are


def frozen_path(root: Path, name: str) -> Path:
    return root / FROZEN / name / f"{SCHEMAS[name].version}.schema.json"


def substance(schema: dict[str, Any]) -> Any:
    """What a schema accepts and means: without $schema, $id, titles, descriptions and examples, with shared definitions inlined (so
    renaming a model changes nothing) and required fields in a fixed order. A definition that refers to itself keeps a
    reference, by its position in the inlining rather than its name."""
    defs = schema.get("$defs", {})

    def walk(node: Any, stack: tuple[str, ...]) -> Any:
        if isinstance(node, list):
            return [walk(x, stack) for x in node]
        if not isinstance(node, dict):
            return node
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref.removeprefix("#/$defs/")
            if name in stack:
                return {"$recursive": stack.index(name), **walk({k: v for k, v in node.items() if k != "$ref"}, stack)}
            inlined = walk(defs[name], stack + (name,))
            rest = walk({k: v for k, v in node.items() if k != "$ref"}, stack)
            return {**inlined, **rest} if rest else inlined
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in _NOT_SUBSTANCE or k in ("$defs", "$schema", "$id"):
                continue
            if k in _NAME_MAPS and isinstance(v, dict):
                out[k] = {field: walk(sub, stack) for field, sub in v.items()}
            elif k == "discriminator" and isinstance(v, dict) and isinstance(v.get("mapping"), dict):
                out[k] = {**v, "mapping": {tag: walk({"$ref": r}, stack) for tag, r in v["mapping"].items()}}
            elif k in _DATA:
                out[k] = v
            elif k == "required" and isinstance(v, list):
                out[k] = sorted(v)
            else:
                out[k] = walk(v, stack)
        return out

    return walk(schema, ())


def _canonical(schema: dict[str, Any]) -> str:
    """The substance as JSON text, so values Python counts as equal but JSON doesn't (true and 1, 1 and 1.0) stay apart."""
    return json.dumps(substance(schema), sort_keys=True, ensure_ascii=False)


def version_problems(root: Path, *, write: bool) -> list[str]:
    """Schemas whose shape changed without a version bump, or (when not writing) whose version has no frozen copy yet.
    Writing adds the frozen copy of a new version; it never changes an existing one."""
    problems = []
    for name, entry in SCHEMAS.items():
        path, text = frozen_path(root, name), json_schema_text(name)
        if not path.exists():
            if write:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            else:
                problems.append(f"{name} {entry.version}: no frozen copy yet; run export")
            continue
        if _canonical(json.loads(path.read_text(encoding="utf-8"))) != _canonical(json.loads(text)):
            where = ("its version in SCHEMAS" if entry.kind == "prompt" else "reprocrowd.version (PackageMeta)" if name == "datapackage"
                     else "the model's schema_version")
            problems.append(f"{name} {entry.version}: the shape changed without a version bump; bump {where} "
                            f"(frozen copy: {path.relative_to(root).as_posix()})")
    return problems


def documentation_outputs(root: Path) -> dict[Path, str]:
    from ..api.app import app  # the HTTP API description, also served live at /openapi.json

    return {
        root / "docs" / "schemas.md": schemas_markdown(),
        root / "docs" / "openapi.json": json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n",
    }


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else "export"
    if cmd in {"-h", "--help"}:
        print(__doc__)
        return 0
    if cmd not in {"export", "check", "docs"} or len(args) > 2:
        print(__doc__, file=sys.stderr)
        return 2
    root = Path(args[1] if len(args) > 1 else ".")
    files = documentation_outputs(root) if cmd == "docs" else schema_outputs(root)
    stale = []
    for path, text in files.items():
        try:
            existing = path.read_text(encoding="utf-8") if path.exists() else None
        except (UnicodeDecodeError, OSError):  # written with another encoding: regenerate
            existing = None
        if existing != text:
            stale.append(path)
            if cmd != "check":
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
    problems = [] if cmd == "docs" else version_problems(root, write=cmd == "export")
    recipe_problems = [] if cmd == "docs" else recipes.problems(root, write=cmd == "export")
    if cmd == "check" and stale:
        print("out of date:", *map(str, stale), sep="\n  ")
    if problems:
        print("versions:", *problems, sep="\n  ", file=sys.stderr)
    if recipe_problems:
        print("recipes:", *recipe_problems, sep="\n  ", file=sys.stderr)
    if cmd != "check":
        print(f"wrote {len(stale)} file(s)")
    return 1 if problems or recipe_problems or (cmd == "check" and stale) else 0


if __name__ == "__main__":
    sys.exit(main())
