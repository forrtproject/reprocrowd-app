"""Companion RO-Crate 1.1 metadata generation and offline validation for archives."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Iterable, Literal
from urllib.parse import quote, unquote, urlsplit

from . import __version__, identifiers
from .schemas.evidence import ExecutionEvidence
from .schemas.exports import ExcludedFiles, LicenseMap
from .schemas.manifest import Manifest
from .schemas.package_provenance import ExportedEditProvenance
from .schemas.paper import PaperEvidence

FILE = "ro-crate-metadata.json"
# Crates exported before Process Run Crate 0.5 used the bare RO-Crate context; validate() still accepts them for import.
LEGACY_CONTEXT = "https://w3id.org/ro/crate/1.1/context"
CONTEXT = [LEGACY_CONTEXT, {"sha256": "https://w3id.org/ro/terms/workflow-run#sha256"}]
CRATE_PROFILE = "https://w3id.org/ro/crate/1.1"
PROCESS_RUN_PROFILE = "https://w3id.org/ro/wfrun/process/0.5"
REPOSITORY_URL = "https://github.com/forrtproject/reprocrowd-app"
_SPDX_PREFIX = "https://spdx.org/licenses/"
_LINK_FIELDS = ("hasPart", "about", "mentions", "isBasedOn", "instrument", "object", "result", "sdPublisher", "conformsTo",
                "license", "additionalProperty")
_SOFTWARE_TYPES = {"SoftwareApplication", "SoftwareSourceCode", "ComputationalWorkflow"}
# Track B code a run executes: analysis scripts, notebooks and workflow files (not setup scripts or docs).
_CODE_SUFFIXES = {".r", ".rmd", ".qmd", ".py", ".ipynb", ".do", ".jl", ".smk", ".sps", ".sas"}
_CODE_NAMES = {"snakefile"}
_NOT_RUN_NAMES = {"install.r", "requirements.txt", "readme.md", "agent_prompt.md"}
_COMPARISON_RESULTS = ("comparison.json", "verdict.json", "report.html")
_LOCAL_FORBIDDEN = {"targets.json", "actions.json", "metadata/openalex.json", "interpretation.json", "evidence/run.log", "AGENT_PROMPT.md"}
_FORBIDDEN_DIRS = {".reprocrowd", "fulltext", "fulltexts", "extractions"}


def _doi_url(doi: str) -> str:
    clean = doi.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if clean.lower().startswith(prefix):
            clean = clean[len(prefix):]
    try:
        clean = identifiers.doi(clean)
    except Exception:
        clean = clean.strip()
    return f"https://doi.org/{clean}"


def _safe_http_url(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme in ("http", "https") and parts.hostname and not parts.username and not parts.password:
        return raw
    return None


_SPDX_ALIASES = {
    "cc-by": "CC-BY-4.0",
    "cc-by-sa": "CC-BY-SA-4.0",
    "cc-by-nc": "CC-BY-NC-4.0",
    "cc-by-nc-sa": "CC-BY-NC-SA-4.0",
    "cc0": "CC0-1.0",
    "public-domain": "PDM-1.0",
}


def _spdx_url(license_id: str | None) -> str | None:
    if not license_id:
        return None
    if license_id.startswith(("http://", "https://")):
        return _safe_http_url(license_id)
    spdx_id = _SPDX_ALIASES.get(license_id.casefold(), license_id)
    return f"{_SPDX_PREFIX}{spdx_id}"


def _is_forbidden_local(path: str) -> bool:
    norm = path.replace("\\", "/").lstrip("/")
    if norm in _LOCAL_FORBIDDEN:
        return True
    first = norm.partition("/")[0].casefold()
    return first in _FORBIDDEN_DIRS


def _context() -> list[Any]:
    """A fresh copy of ``CONTEXT`` for each crate, so that changing one crate's context leaves the module constant alone."""
    return [LEGACY_CONTEXT, dict(CONTEXT[1])]


def _hex(digest: str | None) -> str | None:
    """A plain hex SHA-256 digest, as the ``wfrun:sha256`` term expects."""
    if not isinstance(digest, str) or not digest:
        return None
    return digest.removeprefix("sha256:")


def _file_id(path: str) -> str:
    return quote(path, safe="/")


def _iso(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw).isoformat(timespec="seconds")
    except ValueError:
        return raw


def _is_code_file(path: str) -> bool:
    name = PurePosixPath(path).name.casefold()
    if name in _NOT_RUN_NAMES:
        return False
    return name in _CODE_NAMES or PurePosixPath(name).suffix in _CODE_SUFFIXES


def _one_or_many(refs: list[dict[str, str]]) -> dict[str, str] | list[dict[str, str]]:
    return refs[0] if len(refs) == 1 else refs


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.casefold().removeprefix("reprocrowd:")).strip("-") or "x"


def _prop_prefix(entity_id: str) -> str:
    if entity_id == "./":
        return "#root-prop-"
    # Several Dataset nodes (one per package in a paper index) carry properties with the same names; the hash keeps their IDs apart.
    return f"#{_slug(entity_id)[-40:]}-{hashlib.sha256(entity_id.encode('utf-8')).hexdigest()[:8]}-prop-"


def _license_entity(url: str) -> dict[str, Any]:
    name = url[len(_SPDX_PREFIX):] if url.startswith(_SPDX_PREFIX) else url
    return {"@id": url, "@type": "CreativeWork", "name": name, "url": url}


def _flatten(descriptor: dict[str, Any], root: dict[str, Any], entities: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the ``@graph`` flattened: licenses and property values become contextual entities referenced by ``@id``."""
    contextual: dict[str, dict[str, Any]] = {}
    for node in [root, *entities.values()]:
        lic = node.get("license")
        if isinstance(lic, str):
            contextual.setdefault(lic, _license_entity(lic))
            node["license"] = {"@id": lic}
        props = node.get("additionalProperty")
        if isinstance(props, list):
            prefix = _prop_prefix(node["@id"])
            refs: list[dict[str, str]] = []
            for prop in props:
                if not isinstance(prop, dict) or set(prop) == {"@id"}:
                    refs.append(prop)
                    continue
                pid = base = prefix + _slug(str(prop.get("name", "value")))
                n = 2
                while pid in contextual or pid in entities:
                    pid, n = f"{base}-{n}", n + 1
                contextual[pid] = {"@id": pid, **{k: v for k, v in prop.items() if k != "@id"}}
                refs.append({"@id": pid})
            node["additionalProperty"] = _one_or_many(refs)
    merged = {**contextual, **entities}
    return [descriptor, root] + [merged[k] for k in sorted(merged)]


def _entity_types(entity: dict[str, Any]) -> set[str]:
    t = entity.get("@type")
    if isinstance(t, str):
        return {t}
    if isinstance(t, list):
        return {x for x in t if isinstance(x, str)}
    return set()


def _ref_ids(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value]
    out: list[str] = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("@id"), str):
            out.append(item["@id"])
    return out


def _build_paper_entity(manifest: Manifest, paper: PaperEvidence, *, paper_title: str | None = None) -> dict[str, Any]:
    doi = manifest.reprocrowd.identifiers.get("doi") or (
        manifest.reprocrowd.identifier.value
        if manifest.reprocrowd.identifier and manifest.reprocrowd.identifier.scheme == "doi"
        else None
    )
    entity_id = _doi_url(doi) if doi else "#target-paper"
    entity: dict[str, Any] = {
        "@id": entity_id,
        "@type": "ScholarlyArticle",
    }
    title = paper_title or manifest.title
    if title:
        entity["name"] = title
    if doi:
        entity["identifier"] = entity_id
    elif manifest.reprocrowd.identifier:
        entity["identifier"] = f"{manifest.reprocrowd.identifier.scheme}:{manifest.reprocrowd.identifier.value}"
    if paper.pdf and paper.pdf.source_license:
        lic = _spdx_url(paper.pdf.source_license)
        if lic:
            entity["license"] = lic
    return entity


def build_for_archive(
    manifest: Manifest,
    *,
    licenses: LicenseMap,
    paper: PaperEvidence,
    package_kind: Literal["reproduction", "extraction"] = "reproduction",
    execution: ExecutionEvidence | None = None,
    excluded: ExcludedFiles | None = None,
    edit_provenance: ExportedEditProvenance | None = None,
    upstream: dict[str, Any] | None = None,
    published_at: datetime | None = None,
    root_license: str | None = None,
    paper_title: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic, flattened RO-Crate 1.1 JSON-LD descriptor for a shareable ZIP.

    With execution evidence the crate also conforms to Process Run Crate 0.5: ``#execution-run`` records the run (the code it
    executed as ``instrument``, its inputs as ``object``, its outputs as ``result``) and ``#comparison`` the comparison and report.

    Note: ``datapackage.json`` itself is listed as a File entity without ``contentSize`` or
    ``sha256`` to avoid a cryptographic cycle (``datapackage.json`` records the size and
    SHA-256 of ``ro-crate-metadata.json``).
    """
    lic_by_path = {entry.path: entry for entry in licenses.files}
    paper_entity = _build_paper_entity(manifest, paper, paper_title=paper_title)
    paper_id = paper_entity["@id"]

    descriptor: dict[str, Any] = {
        "@id": FILE,
        "@type": "CreativeWork",
        "conformsTo": {"@id": CRATE_PROFILE},
        "about": {"@id": "./"},
    }

    software_entity: dict[str, Any] = {
        "@id": "#reprocrowd",
        "@type": "SoftwareApplication",
        "name": "ReproCrowd",
        "version": __version__,
        "url": REPOSITORY_URL,
    }

    entities: dict[str, dict[str, Any]] = {
        paper_id: paper_entity,
        "#reprocrowd": software_entity,
    }

    included_paths: list[str] = []

    # datapackage.json (no size/sha256 to avoid hash cycle with this file)
    dp_entity: dict[str, Any] = {
        "@id": "datapackage.json",
        "@type": "File",
        "encodingFormat": "application/json",
        "description": "Frictionless Data Package manifest with byte sizes and SHA-256 digests.",
    }
    dp_lic = lic_by_path.get("datapackage.json")
    if dp_lic and dp_lic.rights == "ours" and (spdx := _spdx_url(dp_lic.license)):
        dp_entity["license"] = spdx
    entities["datapackage.json"] = dp_entity
    included_paths.append("datapackage.json")

    resource_by_path: dict[str, Any] = {}
    for r in sorted(manifest.resources, key=lambda res: res.path):
        if r.path == FILE:
            continue
        resource_by_path[r.path] = r
        ent: dict[str, Any] = {
            "@id": _file_id(r.path),
            "@type": "File",
            "name": r.path,
            "encodingFormat": r.mediatype,
            "contentSize": str(r.bytes),
        }
        if sha := _hex(r.hash):
            ent["sha256"] = sha
        lic_entry = lic_by_path.get(r.path)
        if lic_entry is not None:
            if lic_entry.rights == "ours" and (spdx := _spdx_url(lic_entry.license)):
                ent["license"] = spdx
            elif lic_entry.source_license and (src_spdx := _spdx_url(lic_entry.source_license)):
                ent["license"] = src_spdx
        entities[ent["@id"]] = ent
        included_paths.append(r.path)

    included_paths.sort()

    # Five Safes-inspired entities for files intentionally omitted from this archive copy.
    # They are intentionally NOT listed in root hasPart.
    excluded_ids: list[str] = []
    if excluded is not None:
        for idx, f in enumerate(sorted(excluded.files, key=lambda item: item.path), 1):
            eid = f"#excluded-{idx}"
            ex_ent: dict[str, Any] = {
                "@id": eid,
                "@type": "File",
                "name": f.path,
                "contentSize": str(f.bytes),
                "description": "Omitted from this archive copy; see excluded-files.json.",
            }
            if sha := _hex(f.hash):
                ex_ent["sha256"] = sha
            if isinstance(f.origin, dict):
                safe_url = _safe_http_url(f.origin.get("url"))
                if safe_url:
                    ex_ent["url"] = safe_url
            entities[eid] = ex_ent
            excluded_ids.append(eid)

    # Upstream extraction and related package lineage.
    is_based_on: list[dict[str, str]] = []
    if isinstance(upstream, dict):
        src_doi = upstream.get("source_doi")
        src_url = _safe_http_url(upstream.get("source_url"))
        up_hash = upstream.get("archive_sha256")
        if isinstance(src_doi, str) and src_doi.strip():
            up_id = _doi_url(src_doi)
        elif src_url:
            up_id = src_url
        else:
            up_id = "#upstream-extraction"
        up_ent: dict[str, Any] = {
            "@id": up_id,
            "@type": "Dataset",
            "name": "Upstream extraction package",
        }
        if isinstance(src_doi, str) and src_doi.strip():
            up_ent["identifier"] = _doi_url(src_doi)
        if isinstance(up_hash, str) and up_hash.startswith("sha256:"):
            up_ent["sha256"] = _hex(up_hash)
        entities[up_id] = up_ent
        is_based_on.append({"@id": up_id})

    for idx, rel_pkg in enumerate(manifest.reprocrowd.related, 1):
        if rel_pkg.doi:
            rel_id = _doi_url(rel_pkg.doi)
            entities.setdefault(rel_id, {
                "@id": rel_id,
                "@type": "Dataset",
                "name": "Earlier reproduction package",
                "identifier": rel_id,
            })
            if {"@id": rel_id} not in is_based_on:
                is_based_on.append({"@id": rel_id})
        elif rel_pkg.manifest_sha256:
            rel_id = f"#related-{idx}"
            entities[rel_id] = {
                "@id": rel_id,
                "@type": "Dataset",
                "name": "Earlier reproduction package",
                "sha256": _hex(rel_pkg.manifest_sha256),
            }
            is_based_on.append({"@id": rel_id})

    # Process Run Crate CreateAction when execution evidence exists.
    mentions: list[dict[str, str]] = []
    output_refs = [{"@id": _file_id(p)} for p in included_paths
                   if p.startswith("outputs/") and (res := resource_by_path.get(p)) is not None and res.reprocrowd.kind in ("output", "figure")]
    if execution is not None:
        run = execution.run if isinstance(execution.run, dict) else {}
        exit_code = run.get("exit_code")
        run_status = run.get("status")
        succeeded = exit_code == 0 if isinstance(exit_code, int) and not isinstance(exit_code, bool) else run_status == "succeeded"
        # Track A records the files it launched; author scripts live in inputs/ (kind "input"), so match by path, not kind.
        # Blocked and skipped entrypoints never ran, so they stay inputs rather than instruments.
        ran = {path for e in execution.entrypoints if e.status not in ("blocked", "skipped") for path in (e.path, e.staged_path)}
        instruments: list[dict[str, str]] = []
        objects: list[dict[str, str]] = []

        for path in included_paths:
            res = resource_by_path.get(path)
            if res is None:
                continue
            kind = res.reprocrowd.kind
            executed = path in ran if ran else kind in ("script", "code") and _is_code_file(path)
            if executed:
                entities[_file_id(path)]["@type"] = ["File", "SoftwareSourceCode"]
                instruments.append({"@id": _file_id(path)})
            elif kind == "input" or path in ("results_schema.json", "analysis_plan.json"):
                objects.append({"@id": _file_id(path)})

        objects.extend({"@id": eid} for eid in excluded_ids)
        if not instruments:  # e.g. a -without-inputs copy, which leaves the executed code out
            instruments.append({"@id": "#reprocrowd"})

        action: dict[str, Any] = {
            "@id": "#execution-run",
            "@type": "CreateAction",
            "name": f"ReproCrowd {manifest.reprocrowd.track or 'reproduction'} execution",
            "actionStatus": "http://schema.org/CompletedActionStatus" if succeeded else "http://schema.org/FailedActionStatus",
            "instrument": _one_or_many(instruments),
        }
        if isinstance(run.get("command"), str) and run["command"]:
            action["description"] = f"Command: {run['command']}"
        if objects:
            action["object"] = objects
        if output_refs:
            action["result"] = output_refs
        # evidence.collect() records when the run job was created; older evidence may say started_at.
        if start_time := _iso(run.get("started_at") or run.get("created_at")):
            action["startTime"] = start_time
        if end_time := _iso(run.get("finished_at")):
            action["endTime"] = end_time
        entities["#execution-run"] = action
        mentions.append({"@id": "#execution-run"})

    comparison_results = [{"@id": _file_id(p)} for p in included_paths if p in _COMPARISON_RESULTS]
    if comparison_results:
        comparison: dict[str, Any] = {
            "@id": "#comparison",
            "@type": "CreateAction",
            "name": "ReproCrowd comparison and report",
            "description": "Compares the run's outputs with the targets and writes the report.",
            "instrument": {"@id": "#reprocrowd"},
        }
        if output_refs:
            comparison["object"] = output_refs
        comparison["result"] = comparison_results
        if published_at is not None:
            comparison["endTime"] = published_at.isoformat()
        entities["#comparison"] = comparison
        mentions.append({"@id": "#comparison"})

    # Root Dataset entity (uses manifest.name, not manifest.title, so a paper title stays only on the exempt ScholarlyArticle node).
    if package_kind == "extraction":
        default_name = f"ReproCrowd extraction package: {manifest.name}"
        default_desc = "Standalone ReproCrowd extraction package containing frozen targets, passage fingerprints, and licensing metadata."
        default_lic = root_license or "CC0-1.0"
    else:
        track = manifest.reprocrowd.track or "reproduction"
        default_name = f"ReproCrowd {track} archive: {manifest.name}"
        default_desc = "Shareable ReproCrowd reproduction archive packaged as both a Frictionless Data Package and an RO-Crate 1.1 crate."
        default_lic = root_license or "CC-BY-4.0"

    root: dict[str, Any] = {
        "@id": "./",
        "@type": "Dataset",
        "name": default_name,
        "description": default_desc,
        "hasPart": [{"@id": _file_id(p)} for p in included_paths],
        "about": {"@id": paper_id},
        "sdPublisher": {"@id": "#reprocrowd"},
    }
    if execution is not None:
        root["conformsTo"] = {"@id": PROCESS_RUN_PROFILE}
        entities[PROCESS_RUN_PROFILE] = {"@id": PROCESS_RUN_PROFILE, "@type": "CreativeWork", "name": "Process Run Crate", "version": "0.5"}
    if published_at is not None:
        root["datePublished"] = published_at.isoformat()
    if spdx_root := _spdx_url(default_lic):
        root["license"] = spdx_root
    if mentions:
        root["mentions"] = _one_or_many(mentions)
    if is_based_on:
        root["isBasedOn"] = is_based_on[0] if len(is_based_on) == 1 else is_based_on
    if edit_provenance is not None:
        root["additionalProperty"] = [
            {
                "@type": "PropertyValue",
                "name": "reprocrowd:provenance_mode",
                "value": edit_provenance.mode,
            }
        ]

    # Deterministic ordering: descriptor, root, then sorted entity IDs.
    return {"@context": _context(), "@graph": _flatten(descriptor, root, entities)}


def validate(
    crate: dict[str, Any],
    members: Iterable[str],
    *,
    excluded_paths: Iterable[str] = (),
) -> list[str]:
    """Validate an RO-Crate 1.1 JSON-LD object against archive members and exclusion rules."""
    problems: list[str] = []
    if not isinstance(crate, dict):
        return ["RO-Crate descriptor is not a JSON object"]
    context = crate.get("@context")
    if context not in (CONTEXT, LEGACY_CONTEXT):
        problems.append(f"RO-Crate @context must be {CONTEXT!r} (or {LEGACY_CONTEXT!r} for older archives)")
    current = context == CONTEXT
    graph = crate.get("@graph")
    if not isinstance(graph, list):
        return problems + ["RO-Crate @graph must be a list"]

    by_id: dict[str, dict[str, Any]] = {}
    for i, node in enumerate(graph):
        if not isinstance(node, dict):
            problems.append(f"@graph[{i}] is not an object")
            continue
        nid = node.get("@id")
        if not isinstance(nid, str) or not nid:
            problems.append(f"@graph[{i}] is missing a non-empty @id")
            continue
        if nid in by_id:
            problems.append(f"duplicate @id in @graph: {nid}")
            continue
        by_id[nid] = node

    descriptor = by_id.get(FILE)
    if descriptor is None:
        problems.append(f"missing metadata descriptor entity {FILE}")
    else:
        if "CreativeWork" not in _entity_types(descriptor):
            problems.append(f"{FILE} must have @type CreativeWork")
        if descriptor.get("about") != {"@id": "./"}:
            problems.append(f"{FILE} must set about to {{\"@id\": \"./\"}}")

    root = by_id.get("./")
    if root is None:
        return problems + ["missing root Dataset entity ./"]
    if "Dataset" not in _entity_types(root):
        problems.append("root entity ./ must include @type Dataset")

    has_part_ids = _ref_ids(root.get("hasPart"))
    has_part = [unquote(ref) for ref in has_part_ids]
    has_part_set = set(has_part)
    if len(has_part) != len(has_part_set):
        problems.append("root hasPart lists duplicate entries")

    expected_members = {m for m in members if m != FILE}
    for m in sorted(expected_members - has_part_set):
        problems.append(f"archive member missing from RO-Crate hasPart: {m}")
    for p in sorted(has_part_set):
        # current crates percent-encode file IDs; older ones used the raw path
        if _file_id(p) not in by_id and p not in by_id:
            problems.append(f"root hasPart entry has no @graph entity: {p}")
        if _is_forbidden_local(p):
            problems.append(f"forbidden local path in RO-Crate hasPart: {p}")

    excluded_set = set(excluded_paths)
    for ex in sorted(has_part_set & excluded_set):
        problems.append(f"excluded path must not appear in RO-Crate hasPart: {ex}")

    for nid, node in by_id.items():
        for field in _LINK_FIELDS:
            if field not in node:
                continue
            for ref in _ref_ids(node[field]):
                if ref not in by_id and not ref.startswith(("http://", "https://")):
                    problems.append(f"unresolved reference in {nid}.{field}: {ref}")
        if current:
            # a flattened graph nests no objects: every object value is a reference to another node
            for key, value in node.items():
                if key.startswith("@"):
                    continue
                for item in value if isinstance(value, list) else [value]:
                    if isinstance(item, dict) and (set(item) != {"@id"} or not isinstance(item["@id"], str)):
                        problems.append(f"nested object in {nid}.{key}: the @graph must be flattened")
                        break
            for ref in _ref_ids(node.get("conformsTo")):
                if ref != CRATE_PROFILE and ref not in by_id:
                    problems.append(f"profile {ref} in {nid}.conformsTo has no contextual entity in @graph")
        if "CreateAction" in _entity_types(node):
            for ref in _ref_ids(node.get("instrument")):
                if ref in by_id and not _entity_types(by_id[ref]) & _SOFTWARE_TYPES:
                    problems.append(f"{nid}.instrument {ref} is not software (SoftwareApplication, SoftwareSourceCode or ComputationalWorkflow)")

    return problems


def for_paper_index(index: Any) -> dict[str, Any]:
    """Emit a paper-level RO-Crate 1.1 Collection JSON-LD graph for a ``PaperIndex``."""
    doi = index.paper.doi or index.paper.identifiers.get("doi")
    paper_id = _doi_url(doi) if doi else "#target-paper"
    paper_entity: dict[str, Any] = {"@id": paper_id, "@type": "ScholarlyArticle"}
    if index.paper.title:
        paper_entity["name"] = index.paper.title
    if doi:
        paper_entity["identifier"] = paper_id

    descriptor: dict[str, Any] = {
        "@id": FILE,
        "@type": "CreativeWork",
        "conformsTo": {"@id": CRATE_PROFILE},
        "about": {"@id": "./"},
    }
    software: dict[str, Any] = {
        "@id": "#reprocrowd",
        "@type": "SoftwareApplication",
        "name": "ReproCrowd",
        "version": __version__,
        "url": REPOSITORY_URL,
    }

    entities: dict[str, dict[str, Any]] = {
        paper_id: paper_entity,
        "#reprocrowd": software,
    }
    pkg_entity_id: dict[str, str] = {}
    has_part: list[dict[str, str]] = []
    for p in sorted(index.packages, key=lambda item: item.id):
        eid = _doi_url(p.doi) if p.doi and _doi_url(p.doi) != paper_id else f"#pkg-{p.id}"
        pkg_entity_id[p.id] = eid
        ent: dict[str, Any] = {
            "@id": eid,
            "@type": "Dataset",
            "name": p.title or p.id,
            "additionalProperty": [
                {"@type": "PropertyValue", "name": "reprocrowd:package_kind", "value": p.package_kind},
                {"@type": "PropertyValue", "name": "reprocrowd:source", "value": p.source},
            ],
        }
        if p.doi:
            ent["identifier"] = _doi_url(p.doi)
        if safe_u := _safe_http_url(p.url):
            ent["url"] = safe_u
        if sha := _hex(p.archive_sha256):
            ent["sha256"] = sha
        if p.published_at:
            ent["datePublished"] = p.published_at
        if p.verdict_status:
            ent["additionalProperty"].append(
                {"@type": "PropertyValue", "name": "reprocrowd:verdict_status", "value": p.verdict_status}
            )
        entities[eid] = ent
        has_part.append({"@id": eid})

    derived_map: dict[str, list[dict[str, str]]] = {}
    for edge in index.lineage:
        if edge.relation != "isDerivedFrom":
            continue
        from_eid = pkg_entity_id.get(edge.from_id)
        to_eid = pkg_entity_id.get(edge.to_id)
        if from_eid and to_eid:
            ref = {"@id": to_eid}
            if ref not in derived_map.setdefault(from_eid, []):
                derived_map[from_eid].append(ref)
    for eid, refs in derived_map.items():
        entities[eid]["isBasedOn"] = refs[0] if len(refs) == 1 else refs

    root: dict[str, Any] = {
        "@id": "./",
        "@type": ["Dataset", "Collection"],
        "name": f"ReproCrowd paper index: {doi or 'paper'}",
        "description": "Synthesized per-paper index of published ReproCrowd extraction, computational, recreation, and descriptive packages.",
        "about": {"@id": paper_id},
        "hasPart": has_part,
        "sdPublisher": {"@id": "#reprocrowd"},
    }
    return {"@context": _context(), "@graph": _flatten(descriptor, root, entities)}
