"""Regression tests for pilot redistribution gates, zip inventory, lint symlinks, parsers, regex worker, previews, and deps."""
import hashlib
import io
import json
import os
import zipfile
from types import SimpleNamespace

import pytest

from reprocrowd import _regex_worker, data_preview, deps, lint, pilot_copy, zip_inventory
from reprocrowd.formats import docling, docx, tei


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_pilot_copy_refuses_fulltext_and_restricted_inputs():
    cmp_bytes = json.dumps({
        "policy": "reprocrowd-compare/12",
        "settings": {"rounding": "reported", "partial_units": 2},
        "summary": {"match": 1},
        "rows": [{"type": "number"}],
    }).encode()
    dp_rec = json.dumps({"reprocrowd": {"track": "recreation"}}).encode()
    lic_ft = json.dumps({
        "policy": "reprocrowd-licensing/1",
        "files": [
            {"path": "datapackage.json", "kind": "manifest", "rights": "ours", "license": "CC0-1.0"},
            {"path": "comparison.json", "kind": "report", "rights": "ours", "license": "CC-BY-4.0"},
            {"path": "licenses.json", "kind": "export", "rights": "ours", "license": "CC0-1.0"},
            {"path": "fulltext/paper.pdf", "kind": "fulltext", "rights": "third-party", "license": None},
        ],
    }).encode()
    with pytest.raises(pilot_copy.Refused, match="fulltext"):
        pilot_copy._from_zip(_zip_bytes({
            "datapackage.json": dp_rec,
            "comparison.json": cmp_bytes,
            "licenses.json": lic_ft,
            "fulltext/paper.pdf": b"%PDF-1.4 paywalled",
        }))

    # Original-code ZIP with inputs while redistribution_allowed is "no".
    dp_oc = json.dumps({"reprocrowd": {"track": "original_code"}}).encode()
    verdict_bytes = json.dumps({
        "policy": "reprocrowd-verdict/4",
        "track": "original_code",
        "package_status": "blocked",
        "basis": {},
        "total_targets": 1,
        "run_complete": False,
        "confined": False,
        "judged_by": None,
        "claims": [{"target_id": "T001", "status": "unverifiable_blocked", "blocker_code": "private_data"}],
        "required_scripts": 0,
        "failed_required_scripts": 0,
        "counts": {s: (1 if s == "unverifiable_blocked" else 0) for s in pilot_copy.CLAIM_STATUSES},
    }).encode()
    oc_bytes = json.dumps({"source": {"license": {"redistribution_allowed": "no"}}}).encode()
    lic_in = json.dumps({
        "policy": "reprocrowd-licensing/1",
        "files": [
            {"path": "datapackage.json", "kind": "manifest", "rights": "ours", "license": "CC0-1.0"},
            {"path": "verdict.json", "kind": "report", "rights": "ours", "license": "CC-BY-4.0"},
            {"path": "original_code.json", "kind": "curation", "rights": "ours", "license": "CC0-1.0"},
            {"path": "licenses.json", "kind": "export", "rights": "ours", "license": "CC0-1.0"},
            {"path": "inputs/secret.csv", "kind": "input", "rights": "third-party", "license": None},
        ],
    }).encode()
    with pytest.raises(pilot_copy.Refused, match="redistribution"):
        pilot_copy._from_zip(_zip_bytes({
            "datapackage.json": dp_oc,
            "verdict.json": verdict_bytes,
            "original_code.json": oc_bytes,
            "licenses.json": lic_in,
            "inputs/secret.csv": b"a,b\n1,2\n",
        }))


def test_zip_inventory_requires_inputs_json_when_inputs_present():
    csv = b"a\n1\n"
    lic = json.dumps({"files": [
        {"path": "datapackage.json"},
        {"path": "licenses.json"},
        {"path": "inputs/d.csv"},
    ]}).encode()
    dp = json.dumps({"resources": [
        {"path": "licenses.json", "bytes": len(lic), "hash": _sha(lic), "reprocrowd": {"kind": "export"}},
        {"path": "inputs/d.csv", "bytes": len(csv), "hash": _sha(csv), "reprocrowd": {"kind": "input"}},
    ]}).encode()
    problems = zip_inventory.check(io.BytesIO(_zip_bytes({
        "datapackage.json": dp,
        "licenses.json": lic,
        "inputs/d.csv": csv,
    })))
    assert any("no inputs.json" in p for p in problems)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink test")
def test_lint_skips_symlinks(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("numpy>=1.0\n")
    pkg_dir = tmp_path / "pkg"
    pkg_dir.mkdir()
    (pkg_dir / "requirements.txt").symlink_to(secret)
    (pkg_dir / "install.R").symlink_to(secret)
    assert lint.declared_libraries(pkg_dir) == {"r": set(), "python": set()}


def test_docling_cycle_and_huge_table_are_bounded(tmp_path):
    cyc = tmp_path / "cycle.json"
    cyc.write_text(json.dumps({
        "schema_name": "DoclingDocument",
        "body": {"self_ref": "#/body", "children": [{"$ref": "#/body"}]},
        "texts": [],
    }))
    assert docling.parse(cyc).sections  # terminates instead of RecursionError

    huge = tmp_path / "huge.json"
    huge.write_text(json.dumps({
        "schema_name": "DoclingDocument",
        "body": {"self_ref": "#/body", "children": [{"$ref": "#/tables/0"}]},
        "tables": [{"self_ref": "#/tables/0", "data": {"num_rows": 1_000_000, "num_cols": 1_000_000}}],
    }))
    with pytest.raises(ValueError, match="limit"):
        docling.parse(huge)


def test_docx_heading_zero_clamped_and_tei_bad_coords_skipped(tmp_path):
    docx_mod = pytest.importorskip("docx")
    p = tmp_path / "h0.docx"
    d = docx_mod.Document()
    from docx.enum.style import WD_STYLE_TYPE
    d.styles.add_style("Heading 0", WD_STYLE_TYPE.PARAGRAPH)
    d.add_paragraph("Intro", style="Heading 0")
    d.save(str(p))
    draft = docx.parse(p)
    assert draft.sections[0].level == 1

    bad = SimpleNamespace(get=lambda _k: "inf,0,0,10,10;0,0,0,10,10;1,1,2,3,4")
    boxes = tei.grobid_coords(bad)
    assert boxes and len(boxes) == 1 and boxes[0].page == 1


def test_regex_worker_skips_unmatched_optional_group():
    res = _regex_worker.evaluate_batch(
        [{"pattern": r"^(?:skip|val=(?P<value>\d+))$", "after": {"pattern": "^START$"}}],
        "START\nskip\nval=42\n",
    )
    assert res["results"] == [{"raw_token": "42"}]
    res2 = _regex_worker.evaluate_batch(
        [{"pattern": r"^(?:skip|val=(?P<value>\d+))$"}],
        "skip\nval=42\n",
    )
    assert res2["results"] == [{"raw_token": "42"}]
    assert _regex_worker._anchored_line_regex(r"(?i)(?m)^foo$") == r"(?i)(?m)^foo$"


def test_data_preview_ignores_directory_collision_and_deps_handles_bad_dist_info(tmp_path):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    (jobs_dir / "data-preview-1.txt").mkdir()
    pkg = SimpleNamespace(path=lambda rel: tmp_path / rel, root=tmp_path)
    data_preview.prepare(pkg, {})
    assert (jobs_dir / "data-preview-1.txt").is_dir()

    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "_private-1.0.dist-info").mkdir()
    (lib / "foo-1.0.dist-info").mkdir()
    (lib / "foo-2.0.dist-info").mkdir()
    # Force older version to have a newer mtime to verify version comparison wins over mtime.
    os.utime(lib / "foo-1.0.dist-info", (2_000_000_000, 2_000_000_000))
    os.utime(lib / "foo-2.0.dist-info", (1_000_000_000, 1_000_000_000))
    deps.drop_replaced(lib)
    assert (lib / "foo-2.0.dist-info").exists()
    assert not (lib / "foo-1.0.dist-info").exists()
    assert (lib / "_private-1.0.dist-info").exists()
