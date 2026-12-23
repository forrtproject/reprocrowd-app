import os
import zlib
from concurrent.futures import ThreadPoolExecutor

import pytest

from reprocrowd import codegen, history as h, original_code_agent
from reprocrowd.package import Package


@pytest.fixture
def package(tmp_path):
    return Package("test", tmp_path)


def append(pkg, action="test", **kwargs):
    return h.record_event(pkg, action=action, component="code", **kwargs)


def test_append_and_context(package):
    with h.actor_context("automation", automation_id="pass"):
        first = append(package)
        prefix = package.path(h.LOG).read_bytes()
        with h.actor_context("model", llm_call_id="call"):
            second = append(package)
        third = append(package)
    last = append(package)
    assert package.path(h.LOG).read_bytes().startswith(prefix)
    assert h.read_events(package).events == [first, second, third, last]
    assert [first.seq, second.seq, third.seq, last.seq] == [1, 2, 3, 4]
    assert second.actor == "model" and second.llm_call_id == "call" and second.automation_id == "pass"
    assert third.actor == "automation" and third.llm_call_id is None
    assert last.actor == "person" and last.automation_id is None


def test_parallel_app_writes_during_agent(package):
    before = [f(package) for f in (codegen._libraries, original_code_agent._libraries)]
    watch = h.Guard(package)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: append(package, str(i), llm_call_id=str(i)), range(30)))
    assert [e.seq for e in h.read_events(package).events] == list(range(1, 31))
    assert before == [f(package) for f in (codegen._libraries, original_code_agent._libraries)]
    assert not watch.changed(package)
    package.path(h.LOG).write_bytes(b"forged")
    assert watch.changed(package)


def test_blob(package):
    digest = h.store_blob(package, b"content")
    assert h.store_blob(package, b"content") == digest
    assert h.read_blob(package, digest) == b"content"
    blob, = package.root.rglob("*.z")
    assert blob.name == digest[7:] + ".z" and blob.parent.name == digest[7:9]
    for bad in ("../a", "sha256:" + "../" * 22, digest.upper(), digest + "a"):
        assert h.read_blob(package, bad) is None
    for data in (b"garbage", zlib.compress(b"other"), blob.read_bytes()[:-1]):
        blob.write_bytes(data)
        assert h.read_blob(package, digest) is None


def test_hash_only(package):
    for name in ("inputs/x.py", "fulltext/x.md", "fulltexts/x.pdf", "extractions/x", "figures/f", "article.PDF",
                 "jobs/x", "llm-calls/x", "archive/x", "schemas/x", ".reprocrowd/x", ".git/x", "outputs/data.csv", "big.py"):
        data = b"x" * (h.MAX_BLOB_BYTES + 1) if name == "big.py" else b"x"
        change = h.file_change(package, name, before_bytes=data, after_bytes=data)
        assert change.before_sha256 == change.after_sha256 and change.after_sha256.startswith("sha256:")
        assert change.before_blob is change.after_blob is None
    assert not list(package.root.rglob("*.z"))


def test_external(package):
    path = package.path("analysis.py")
    path.write_bytes(b"old")
    assert h.detect_external_edits(package) is None
    change = h.file_change(package, path.name, after_bytes=b"old")
    append(package, files=[change])
    assert h.detect_external_edits(package) is None
    path.write_bytes(b"new")
    e = h.detect_external_edits(package)
    assert (e.component, e.action, e.actor) == ("code", "changed_outside_app", "external")
    assert e.files[0].before_blob == change.after_blob
    assert h.read_blob(package, e.files[0].after_blob) == b"new"
    path.unlink()
    assert h.detect_external_edits(package).files[0].after_sha256 is None
    assert h.detect_external_edits(package) is None


@pytest.mark.skipif(os.name == "nt", reason="symlinks require privileges")
@pytest.mark.parametrize("rel", [".reprocrowd", h.FOLDER, h.LOG, h.STATE, h.FOLDER + "/blobs"])
def test_links(package, rel):
    target = package.path("outside")
    directory = rel not in (h.LOG, h.STATE)
    if directory:
        target.mkdir()
    else:
        target.write_bytes(b"")
    link = package.path(rel)
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target, target_is_directory=directory)
    with pytest.raises(OSError):
        if rel.endswith("blobs"):
            h.store_blob(package, b"data")
        else:
            append(package)
    assert not list(target.iterdir()) if directory else target.read_bytes() == b""


def test_unwritable_history_does_not_block_package_edits(package, monkeypatch):
    from reprocrowd.package import init_package

    def broken(*args, **kwargs):
        raise OSError("history storage unavailable")

    monkeypatch.setattr(h, "record_event", broken)
    init_package(package.root, "project", None)
    with package.edit() as manifest:
        manifest.title = "An edited title"
    assert package.load().title == "An edited title"


def test_history_clients(client, pkg, monkeypatch):
    import json

    from typer.testing import CliRunner

    from reprocrowd import Workspace, cli
    from reprocrowd.package import Registry

    package = Registry().get(pkg)
    start = append(package).seq
    expected = append(package, "edited")
    append(package)
    params = dict(component="code", since_seq=start, limit=1)
    url = f"/v1/packages/{pkg}/history"
    result = client.get(url, params=params)
    assert result.status_code == 200
    assert result.json()["total"] == 2
    assert [e["id"] for e in result.json()["events"]] == [expected.id]
    assert Workspace().package(pkg).history(**params).events == [expected]
    for bad in ({"limit": 0}, {"since_seq": -1}, {"component": "invalid"}):
        assert client.get(url, params=bad).status_code == 422

    monkeypatch.setattr(cli, "call", lambda method, path, params: client.request(method, "/v1" + path, params=params).json())
    args = ["history", pkg, "--component", "code", "--since-seq", str(start), "--limit", "1"]
    runner = CliRunner()
    assert json.loads(runner.invoke(cli.app, [*args, "--json"]).stdout) == result.json()
    table = runner.invoke(cli.app, args)
    assert table.exit_code == 0 and "edited" in table.stdout and "package_created" not in table.stdout
