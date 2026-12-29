import io
import os
import zipfile

import pytest
from conftest import FIXTURES
from test_api import problem


def test_multipart_uploads(client, pkg):
    P = f"/v1/packages/{pkg}"
    with (FIXTURES / "paper.tei.xml").open("rb") as f:
        r = client.post(P + "/fulltexts", files={"file": ("C:\\\\papers\\\\paper.tei.xml", f, "application/xml")}, data={"name": "ft-up"})
    assert r.status_code == 201, r.text
    assert r.json()["name"] == "ft-up" and r.json()["reprocrowd"]["origin"] == {"type": "upload", "filename": "paper.tei.xml"}
    r = client.post(P + "/fulltexts", files={"file": ("bad.xml", b"<TEI><text>", "application/xml")})
    assert problem(r, 422, "integrity_check_failed")["problems"]
    problem(client.post(P + "/fulltexts", files={"file": (".hidden.pdf", b"%PDF-", "application/pdf")}), 400, "invalid_filename")
    problem(client.post(P + "/fulltexts", data={"name": "no file"}, files={"other": ("x", b"x")}), 422, "request_invalid")
    problem(client.post(P + "/fulltexts", content=b"{not json", headers={"Content-Type": "application/json"}), 422, "request_invalid")

    with (FIXTURES / "replication.zip").open("rb") as f:
        r = client.post(P + "/inputs", files={"file": ("replication.zip", f, "application/zip")}, data={"note": "from the journal", "role": "other"})
    assert r.status_code == 201 and len(r.json()) == 3 and r.json()[0]["reprocrowd"]["origin"]["type"] == "upload", r.text
    problem(client.post(P + "/inputs", files={"file": ("x.csv", b"a")}, data={"role": "weird"}), 422, "request_invalid")

    from reprocrowd.config import settings

    settings().max_upload_mb = 0
    problem(client.post(P + "/inputs", files={"file": ("x.csv", b"a,b\n")}), 413, "upload_too_large")
    from pathlib import Path

    assert not (Path(client.get(P).json()["path"]) / "inputs" / "x.csv").exists()  # no partial file left
    settings().max_upload_mb = 500
    assert client.get(P + "/validation").json()["valid"]


def test_local_fulltext_cleans_up_partial_copy(pkg, monkeypatch):
    from reprocrowd import fulltexts
    from reprocrowd.package import Registry

    def fail(src, dest):
        dest.write_bytes(b"partial")
        raise OSError("copy failed")

    package = Registry().get(pkg)
    monkeypatch.setattr(fulltexts.shutil, "copyfile", fail)
    with pytest.raises(OSError, match="copy failed"):
        fulltexts.add_local(package, str(FIXTURES / "paper.pdf"))
    assert not list(package.path("fulltext").glob(".incoming-*"))


def test_local_fulltext_enforces_upload_limit(client, pkg, monkeypatch, tmp_path):
    from reprocrowd.config import settings

    monkeypatch.setattr(settings(), "max_upload_mb", 1)
    source = tmp_path / "large.pdf"
    with source.open("wb") as stream:
        stream.truncate(2**20 + 1)
    url = f"/v1/packages/{pkg}/fulltexts"
    problem(client.post(url, json={"path": str(source)}), 413, "upload_too_large")
    assert client.get(url).json() == []
    assert not list((tmp_path / "pkg/fulltext").glob(".incoming-*"))


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/worksheets/sheet1.xml", "<worksheet/>")
    return buf.getvalue()


def test_zip_based_formats_stay_whole(client, pkg, tmp_path):
    filename, role = "data.xlsx", "data"
    P = f"/v1/packages/{pkg}"
    r = client.post(P + "/inputs", files={"file": (filename, _zip_bytes())})
    assert r.status_code == 201, r.text
    assert [(x["path"], x["reprocrowd"]["role"]) for x in r.json()] == [(f"inputs/{filename}", role)]

    local = tmp_path / f"local-{filename}"  # a local path takes the same route
    local.write_bytes(_zip_bytes())
    r = client.post(P + "/inputs", json={"path": str(local)})
    assert [x["path"] for x in r.json()] == [f"inputs/{local.name}"]
    assert len(client.get(P + "/inputs").json()) == 2


def test_directory_inputs(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    d = tmp_path / "replication"
    (d / "code").mkdir(parents=True)
    (d / "data.csv").write_text("a\n1\n")
    (d / "code" / "model.R").write_text("x <- 1\n")
    (d / ".git").mkdir()
    (d / ".git" / "config").write_text("secret")
    (d / ".Rhistory").write_text("history")
    os.symlink("/etc/hostname", d / "link.txt")
    r = client.post(P + "/inputs", json={"path": str(d), "note": "replication folder"})
    assert r.status_code == 201, r.text
    got = {x["path"]: x["reprocrowd"]["role"] for x in r.json()}
    assert got == {"inputs/replication/code/model.R": "code", "inputs/replication/data.csv": "data"}
    empty = tmp_path / "empty"
    empty.mkdir()
    problem(client.post(P + "/inputs", json={"path": str(empty)}), 422, "directory_empty")


def _zip_with(*names: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ok.csv", "a\n1\n")
        for n in names:
            z.writestr(n, "x")
    return buf.getvalue()


EVIL = 'data\nimport os; os.system("touch pwned")#.csv'  # a line break would end the comment in the master script


@pytest.mark.parametrize("member", [EVIL, "../outside.txt"])
def test_unsafe_names_in_zips_are_refused(client, pkg, member):
    """Issue #91: nothing of the archive is unpacked, whichever member is unsafe."""
    from pathlib import Path

    P = f"/v1/packages/{pkg}"
    problem(client.post(P + "/inputs", files={"file": ("rep.zip", _zip_with(member))}), 422, "invalid_archive")
    root = Path(client.get(P).json()["path"])
    assert not (root / "inputs" / "rep").exists()
    assert client.get(P + "/inputs").json() == []


def test_package_paths_refuse_control_characters_and_drives(tmp_path):
    from reprocrowd.errors import ApiError
    from reprocrowd.package import Package

    p = Package("p", tmp_path)
    assert p.path("inputs/a b:c.csv") == tmp_path / "inputs" / "a b:c.csv"
    for bad in ("inputs/a\nb.csv", "inputs/a\x00b", "D:/x", "inputs/C:x", "inputs/../x", "inputs\\x"):
        with pytest.raises(ApiError):
            p.path(bad)


@pytest.mark.parametrize("path", ["http://192.168.1.1/admin", "code/./x.txt", "code//x.txt", "./x.txt", "code/"])
def test_resource_paths_must_be_canonical_and_local(path):
    """Aliases bypass manifest uniqueness and validation would fetch a URL resource."""
    from pydantic import ValidationError
    from reprocrowd.schemas.manifest import Resource

    base = {"name": "x", "type": "file", "format": "csv", "mediatype": "text/csv", "bytes": 1, "hash": "sha256:" + "0" * 64,
            "reprocrowd": {"kind": "output", "added_at": "2026-01-01T00:00:00Z"}}
    with pytest.raises(ValidationError, match="not a package-relative path"):
        Resource.model_validate(base | {"path": path})
    with pytest.raises(ValidationError, match="not a package-relative path"):
        Resource.model_validate(base | {"path": "outputs/x.csv", "jsonSchema": path})
    assert Resource.model_validate(base | {"path": "outputs/notes:2.csv"}).path == "outputs/notes:2.csv"
    assert Resource.model_validate(base | {"path": "code/x.txt", "jsonSchema": "schemas/x.json"}).path == "code/x.txt"
