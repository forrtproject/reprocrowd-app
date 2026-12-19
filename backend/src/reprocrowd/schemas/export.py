"""Export package schemas and generate backend documentation on demand.

    reprocrowd-schemas export [BACKEND_ROOT]     write schemas/*.schema.json
    reprocrowd-schemas check  [BACKEND_ROOT]     exit 1 if the JSON Schemas are out of date
    reprocrowd-schemas docs   [BACKEND_ROOT]     write docs/schemas.md and docs/openapi.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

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


def schema_outputs(root: Path) -> dict[Path, str]:
    return {root / "schemas" / f"{name}.schema.json": json_schema_text(name) for name in SCHEMAS}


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
    if cmd == "check" and stale:
        print("out of date:", *map(str, stale), sep="\n  ")
        return 1
    if cmd != "check":
        print(f"wrote {len(stale)} file(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
