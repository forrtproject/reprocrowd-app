from pathlib import Path

import httpx
import pytest
import respx

from reprocrowd import acquire
from reprocrowd.config import Settings
from reprocrowd.errors import ApiError
from reprocrowd.package import Package, init_package


SHA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    """No real DNS in tests: every name is public, except *.internal.test, which is on the local network."""
    real = acquire._addresses
    monkeypatch.setattr(acquire, "_addresses", lambda host, port: ["192.168.1.1"] if host.endswith(".internal.test")
                        else real(host, port) if host[:1].isdigit() or ":" in host else ["93.184.216.34"])


def _make_pkg(tmp_path) -> Package:
    root = tmp_path / "pkg"
    init_package(root, "pkg", None)
    return Package("pkg", root)


def test_detect():
    text = (
        "Data are available at https://doi.org/10.5281/zenodo.123456 and "
        "https://zenodo.org/records/654321. "
        "Code lives at https://github.com/forrtproject/reprocrowd-app and "
        "https://gitlab.com/owner/repo. The OSF project is https://osf.io/ab3cd/ "
        "and the article 10.6084/m9.figshare.999 is also cited."
    )
    links = acquire.detect(text)
    got = {(l.repo, l.id) for l in links}
    assert ("zenodo", "123456") in got
    assert ("zenodo", "654321") in got
    assert ("github", "forrtproject/reprocrowd-app") in got
    assert ("gitlab", "owner/repo") in got
    assert ("osf", "ab3cd") in got
    assert ("figshare", "999") in got


def test_detect_restricted():
    text = "Data at 10.5281/zenodo.1 and code at https://github.com/o/r"
    links = acquire.detect(text, repos=["zenodo"])
    assert [(l.repo, l.id) for l in links] == [("zenodo", "1")]


@respx.mock
def test_fetch_zenodo(tmp_path):
    respx.get("https://zenodo.org/api/records/123456").mock(return_value=httpx.Response(200, json={
        "metadata": {"title": "Replication data"},
        "files": [{"key": "data.csv", "size": 11, "links": {"self": "https://zenodo.org/api/files/123/data.csv"}}],
    }))
    respx.get("https://zenodo.org/api/files/123/data.csv").mock(return_value=httpx.Response(200, content=b"a,b\n1,2\n"))
    pkg = _make_pkg(tmp_path)
    link = acquire.Link(repo="zenodo", url="https://zenodo.org/records/123456", id="123456", kind="data",
                        label="Zenodo record 123456")
    res = acquire.fetch(pkg, link)
    assert [r.name for r in res] == ["in-data.csv"]
    m = pkg.load()
    r = m.get("in-data.csv")
    assert r.reprocrowd.role == "data"
    assert r.reprocrowd.origin.model_dump() == {"type": "fetched", "url": "https://zenodo.org/api/files/123/data.csv",
                                                "repo": "zenodo", "id": "123456", "label": "fetched from Zenodo record 123456",
                                                "path": "data.csv", "commit": None, "ref": None, "subtree": None}
    assert (pkg.path(r.path)).read_bytes() == b"a,b\n1,2\n"


@respx.mock
def test_fetch_github(tmp_path):
    respx.get("https://api.github.com/repos/owner/repo").mock(return_value=httpx.Response(200, json={"default_branch": "main"}))
    respx.get("https://api.github.com/repos/owner/repo/branches/main").mock(return_value=httpx.Response(200, json={"commit": {"sha": SHA}}))
    respx.get(f"https://api.github.com/repos/owner/repo/git/trees/{SHA}?recursive=1").mock(
        return_value=httpx.Response(200, json={"tree": [
            {"type": "blob", "path": "analysis.R", "size": 100},
            {"type": "tree", "path": "data"},
        ]}))
    respx.get(f"https://raw.githubusercontent.com/owner/repo/{SHA}/analysis.R").mock(
        return_value=httpx.Response(200, content=b"print('hi')\n"))
    pkg = _make_pkg(tmp_path)
    link = acquire.Link(repo="github", url="https://github.com/owner/repo", id="owner/repo", kind="code",
                        label="GitHub repository owner/repo")
    res = acquire.fetch(pkg, link)
    assert [r.name for r in res] == ["in-analysis.r"]
    r = pkg.load().get("in-analysis.r")
    assert r.reprocrowd.role == "code"
    assert r.reprocrowd.origin.commit == SHA and r.reprocrowd.origin.path == "analysis.R"  # pinned (#91)


@respx.mock
def test_fetch_gitlab(tmp_path):
    import urllib.parse
    project = urllib.parse.quote("owner/repo", safe="")
    respx.get(f"https://gitlab.com/api/v4/projects/{project}").mock(return_value=httpx.Response(200, json={"default_branch": "main"}))
    respx.get(f"https://gitlab.com/api/v4/projects/{project}/repository/branches/main").mock(return_value=httpx.Response(200, json={"commit": {"id": SHA}}))
    respx.get(f"https://gitlab.com/api/v4/projects/{project}/repository/tree").mock(
        return_value=httpx.Response(200, json=[{"type": "blob", "path": "analysis.py", "size": 50}]))
    respx.get(f"https://gitlab.com/owner/repo/-/raw/{SHA}/analysis.py").mock(
        return_value=httpx.Response(200, content=b"print('hi')\n"))
    pkg = _make_pkg(tmp_path)
    link = acquire.Link(repo="gitlab", url="https://gitlab.com/owner/repo", id="owner/repo", kind="code",
                        label="GitLab repository owner/repo")
    res = acquire.fetch(pkg, link)
    assert [r.name for r in res] == ["in-analysis.py"]
    origin = pkg.load().get("in-analysis.py").reprocrowd.origin
    assert origin.commit == SHA and origin.path == "analysis.py"  # pinned (#91)


@respx.mock
def test_fetch_osf(tmp_path):
    respx.get("https://api.osf.io/v2/nodes/ab3cd/files/").mock(return_value=httpx.Response(200, json={
        "data": [
            {"attributes": {"kind": "folder", "name": "data"}, "links": {"self": "https://api.osf.io/v2/nodes/ab3cd/files/data/"}},
        ]}))
    respx.get("https://api.osf.io/v2/nodes/ab3cd/files/data/").mock(return_value=httpx.Response(200, json={
        "data": [
            {"attributes": {"kind": "file", "name": "raw.csv", "size": 9}, "links": {"download": "https://osf.io/download/ab3cd/"}},
        ]}))
    respx.get("https://osf.io/download/ab3cd/").mock(return_value=httpx.Response(200, content=b"a,b\n1,2\n"))
    pkg = _make_pkg(tmp_path)
    link = acquire.Link(repo="osf", url="https://osf.io/ab3cd", id="ab3cd", kind="data", label="OSF project ab3cd")
    res = acquire.fetch(pkg, link)
    assert [r.name for r in res] == ["in-raw.csv"]


@respx.mock
def test_fetch_osf_osfstorage(tmp_path):
    """The real OSF response: the node's files endpoint returns an ``osfstorage`` folder whose
    contents are in ``relationships.files.links.related.href``, not in ``links.self``."""
    respx.get("https://api.osf.io/v2/nodes/ab3cd/files/").mock(return_value=httpx.Response(200, json={
        "data": [
            {"attributes": {"kind": "folder", "name": "osfstorage", "path": "/"},
             "relationships": {"files": {"links": {"related": {"href": "https://api.osf.io/v2/nodes/ab3cd/files/osfstorage/"}}}},
             "links": {}},
        ]}))
    respx.get("https://api.osf.io/v2/nodes/ab3cd/files/osfstorage/").mock(return_value=httpx.Response(200, json={
        "data": [
            {"attributes": {"kind": "file", "name": "raw.csv", "size": 9},
             "links": {"download": "https://osf.io/download/ab3cd/"}},
        ]}))
    respx.get("https://osf.io/download/ab3cd/").mock(return_value=httpx.Response(200, content=b"a,b\n1,2\n"))
    pkg = _make_pkg(tmp_path)
    link = acquire.Link(repo="osf", url="https://osf.io/ab3cd", id="ab3cd", kind="data", label="OSF project ab3cd")
    res = acquire.fetch(pkg, link)
    assert [r.name for r in res] == ["in-raw.csv"]
    assert (pkg.path(res[0].path)).read_bytes() == b"a,b\n1,2\n"


@respx.mock
def test_fetch_figshare(tmp_path):
    respx.get("https://api.figshare.com/v2/articles/999").mock(return_value=httpx.Response(200, json={
        "title": "Article",
        "files": [{"name": "data.csv", "size": 11, "download_url": "https://ndownloader.figshare.com/files/1"}],
    }))
    respx.get("https://ndownloader.figshare.com/files/1").mock(return_value=httpx.Response(200, content=b"a,b\n1,2\n"))
    pkg = _make_pkg(tmp_path)
    link = acquire.Link(repo="figshare", url="https://figshare.com/articles/999", id="999", kind="data",
                        label="Figshare article 999")
    res = acquire.fetch(pkg, link)
    assert [r.name for r in res] == ["in-data.csv"]


@respx.mock
def test_acquire_orchestration(tmp_path, monkeypatch):
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "Data at https://doi.org/10.5281/zenodo.123456")
    respx.get("https://zenodo.org/api/records/123456").mock(return_value=httpx.Response(200, json={
        "metadata": {"title": "Replication data"},
        "files": [{"key": "data.csv", "size": 11, "links": {"self": "https://zenodo.org/api/files/123/data.csv"}}],
    }))
    respx.get("https://zenodo.org/api/files/123/data.csv").mock(return_value=httpx.Response(200, content=b"a,b\n1,2\n"))
    pkg = _make_pkg(tmp_path)
    out = acquire.acquire(pkg)
    assert out["links"][0]["repo"] == "zenodo" and out["failures"] == []
    assert out["resources"][0].reprocrowd.role == "data"


@respx.mock
def test_acquire_again_skips_files_already_fetched(tmp_path, monkeypatch):
    """Repeated acquisition is idempotent and does not download the same repository file again."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: ZENODO_TEXT)
    respx.get("https://zenodo.org/api/records/1").mock(return_value=_zenodo_files("data.csv"))
    download = respx.get("https://zenodo.org/api/files/1/data.csv").mock(
        return_value=httpx.Response(200, content=b"a,b\n1,2\n"))
    pkg = _make_pkg(tmp_path)

    first = acquire.acquire(pkg)
    second = acquire.acquire(pkg)

    assert [r.name for r in first["resources"]] == ["in-data.csv"]
    assert first["existing"] == []
    assert second["resources"] == []
    assert [r.name for r in second["existing"]] == ["in-data.csv"]
    assert [r.name for r in pkg.load().by_kind("input")] == ["in-data.csv"]
    assert download.call_count == 1


def test_budget():
    b = acquire._Budget(100)
    assert b.allow(100) and not b.allow(101)
    b.spend(60)
    assert b.allow(40) and not b.allow(41)
    assert b.remaining() == 40
    b.spend(40)
    assert b.remaining() == 0 and not b.allow(1)


@respx.mock
def test_osf_missing_links_is_skipped(tmp_path):
    """A folder without a self link, or a file without a download link, must not crash (None URL)."""
    respx.get("https://api.osf.io/v2/nodes/ab3cd/files/").mock(return_value=httpx.Response(200, json={
        "data": [
            {"attributes": {"kind": "folder", "name": "broken"}, "links": {}},
            {"attributes": {"kind": "file", "name": "no-dl.csv", "size": 5}, "links": {}},
        ]}))
    pkg = _make_pkg(tmp_path)
    link = acquire.Link(repo="osf", url="https://osf.io/ab3cd", id="ab3cd", kind="data", label="OSF project ab3cd")
    res = acquire.fetch(pkg, link)
    assert res == []


@respx.mock
def test_acquire_catches_unexpected_errors(tmp_path, monkeypatch):
    """An adapter bug must not 500 the request; it is reported as a failure instead."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "Data at https://doi.org/10.5281/zenodo.123456")

    def boom(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setitem(acquire.ADAPTERS, "zenodo", (acquire.zenodo_detect, boom))
    pkg = _make_pkg(tmp_path)
    out = acquire.acquire(pkg)
    assert out["resources"] == []
    assert out["failures"] == [{"repo": "zenodo", "id": "123456", "source": "123456", "url": "https://zenodo.org/records/123456",
                                "code": "unexpected", "error": "unexpected error: boom"}]


@respx.mock
def test_acquire_reports_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "Data at https://doi.org/10.5281/zenodo.999")
    respx.get("https://zenodo.org/api/records/999").mock(return_value=httpx.Response(404))
    pkg = _make_pkg(tmp_path)
    out = acquire.acquire(pkg)
    assert out["links"][0]["repo"] == "zenodo"
    assert out["resources"] == []
    assert out["failures"] == [{"repo": "zenodo", "id": "999", "source": "999", "url": "https://zenodo.org/records/999",
                                "code": "acquire_not_found", "error": "zenodo.org has no such record (it may have been removed or be private)"}]


ZENODO_TEXT = "Data at https://doi.org/10.5281/zenodo.1"


def _zenodo_files(*names):
    return httpx.Response(200, json={"files": [{"key": n, "links": {"self": f"https://zenodo.org/api/files/1/{n}"}} for n in names]})


@respx.mock
def test_one_failing_file_keeps_the_others(tmp_path, monkeypatch):
    """A file that fails is reported on its own; the files before and after it are still added and returned."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: ZENODO_TEXT)
    respx.get("https://zenodo.org/api/records/1").mock(return_value=_zenodo_files("a.csv", "b.csv", "c.csv"))
    respx.get("https://zenodo.org/api/files/1/a.csv").mock(return_value=httpx.Response(200, content=b"a"))
    respx.get("https://zenodo.org/api/files/1/b.csv").mock(return_value=httpx.Response(503))
    respx.get("https://zenodo.org/api/files/1/c.csv").mock(return_value=httpx.Response(200, content=b"c"))
    pkg = _make_pkg(tmp_path)
    out = acquire.acquire(pkg)
    assert [r.name for r in out["resources"]] == ["in-a.csv", "in-c.csv"]
    assert out["failures"] == [{"repo": "zenodo", "id": "1", "source": "1", "url": "https://zenodo.org/records/1", "file": "b.csv",
                                "file_url": "https://zenodo.org/api/files/1/b.csv", "code": "acquire_failed",
                                "error": "zenodo.org had a server error (HTTP 503); try again later"}]
    assert sorted(r.name for r in pkg.load().by_kind("input")) == ["in-a.csv", "in-c.csv"]
    assert not pkg.path("inputs/b.csv").exists()


@respx.mock
def test_download_network_errors_are_readable(tmp_path, monkeypatch):
    """Transport errors while downloading become plain messages, and leave no partial file behind."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: ZENODO_TEXT)
    respx.get("https://zenodo.org/api/records/1").mock(return_value=_zenodo_files("a.csv", "b.csv"))
    respx.get("https://zenodo.org/api/files/1/a.csv").mock(side_effect=httpx.ConnectError("refused"))

    def stalled():
        yield b"x" * 10
        raise httpx.ReadTimeout("stalled")
    respx.get("https://zenodo.org/api/files/1/b.csv").mock(return_value=httpx.Response(200, content=stalled()))
    pkg = _make_pkg(tmp_path)
    out = acquire.acquire(pkg)
    assert out["resources"] == []
    assert [(f["file"], f["error"]) for f in out["failures"]] == [
        ("a.csv", "could not connect to zenodo.org; check the internet connection or try again later"),
        ("b.csv", "zenodo.org did not answer in time; try again later"),
    ]
    assert not (pkg.root / "inputs").exists() or not any((pkg.root / "inputs").iterdir())


@respx.mock
def test_listing_error_keeps_files_already_added(tmp_path, monkeypatch):
    """If a later page of a listing fails, the files from earlier pages are still returned."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "see https://osf.io/ab3cd")
    respx.get("https://api.osf.io/v2/nodes/ab3cd/files/", params={"page": "2"}).mock(side_effect=httpx.ConnectError("down"))
    respx.get("https://api.osf.io/v2/nodes/ab3cd/files/").mock(return_value=httpx.Response(200, json={
        "data": [{"attributes": {"kind": "file", "name": "raw.csv"}, "links": {"download": "https://osf.io/download/1/"}}],
        "links": {"next": "https://api.osf.io/v2/nodes/ab3cd/files/?page=2"}}))
    respx.get("https://osf.io/download/1/").mock(return_value=httpx.Response(200, content=b"a,b\n"))
    out = acquire.acquire(_make_pkg(tmp_path))
    assert [r.name for r in out["resources"]] == ["in-raw.csv"]
    assert out["failures"] == [{"repo": "osf", "id": "ab3cd", "source": "ab3cd", "url": "https://osf.io/ab3cd", "code": "acquire_failed",
                                "error": "could not connect to api.osf.io; check the internet connection or try again later"}]


@respx.mock
def test_status_messages(tmp_path):
    respx.get("https://api.github.com/repos/o/r").mock(
        return_value=httpx.Response(403, headers={"x-ratelimit-remaining": "0"}, json={"message": "rate limit"}))
    respx.get("https://zenodo.org/api/records/2").mock(return_value=httpx.Response(403))
    respx.get("https://zenodo.org/api/records/3").mock(return_value=httpx.Response(200, json=[1, 2]))
    respx.get("https://zenodo.org/api/records/4").mock(return_value=httpx.Response(200, text="<html>"))
    pkg = _make_pkg(tmp_path)

    def err(repo, id):
        with pytest.raises(ApiError) as e:
            acquire.fetch(pkg, acquire.Link(repo=repo, url="", id=id, kind="data", label=""))
        return e.value.message
    assert err("github", "o/r") == "api.github.com's rate limit for anonymous requests is used up; try again in an hour"
    assert err("zenodo", "2") == "zenodo.org refused access to the record (it may be restricted or under embargo)"
    assert err("zenodo", "3") == "zenodo.org gave an unexpected answer (not the JSON its API documents)"
    assert err("zenodo", "4") == "zenodo.org gave an unexpected answer (not the JSON its API documents)"


@respx.mock
def test_osf_self_referencing_next_terminates(tmp_path):
    """A listing whose "next" points back at itself is read once, not followed forever."""
    url = "https://api.osf.io/v2/nodes/ab3cd/files/"
    route = respx.get(url).mock(return_value=httpx.Response(200, json={"data": [], "links": {"next": url}}))
    link = acquire.Link(repo="osf", url="https://osf.io/ab3cd", id="ab3cd", kind="data", label="OSF project ab3cd")
    assert acquire.fetch(_make_pkg(tmp_path), link) == []
    assert route.call_count == 1


# ---------------------------------------------------------------- download limit

def _limit(monkeypatch, nbytes):
    monkeypatch.setattr(acquire, "settings", lambda: type("S", (), {"max_download_mb": nbytes / 2**20})())


def _sized(*files):
    return httpx.Response(200, json={"files": [
        {"key": n, **({"size": size} if size else {}), "links": {"self": f"https://zenodo.org/api/files/1/{n}"}}
        for n, size in files]})


def _skips(out):
    return [(f["file"], f["error"]) for f in out["failures"] if f["code"] == "acquire_too_large"]


@respx.mock
def test_limit_known_size_is_skipped_and_reported(tmp_path, monkeypatch):
    """A file whose listed size doesn't fit is reported (not silently dropped) and not requested; smaller ones still come."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: ZENODO_TEXT)
    _limit(monkeypatch, 2 * 2**20)
    respx.get("https://zenodo.org/api/records/1").mock(return_value=_sized(("big.csv", 3 * 2**30), ("small.csv", 5)))
    big = respx.get("https://zenodo.org/api/files/1/big.csv")
    respx.get("https://zenodo.org/api/files/1/small.csv").mock(return_value=httpx.Response(200, content=b"small"))
    out = acquire.acquire(_make_pkg(tmp_path))
    assert [r.name for r in out["resources"]] == ["in-small.csv"]
    assert _skips(out) == [("big.csv", "skipped: 3 GB, more than the 2 MB download limit")]
    assert not big.called


@respx.mock
def test_limit_unknown_size_overrun_then_used_up(tmp_path, monkeypatch):
    """A file without a listed size that runs over is skipped with a message; once the limit is used up,
    the remaining files are skipped without being requested."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: ZENODO_TEXT)
    _limit(monkeypatch, 100)
    respx.get("https://zenodo.org/api/records/1").mock(
        return_value=_sized(("a.csv", 0), ("huge.csv", 0), ("b.csv", 0), ("c.csv", 0)))
    respx.get("https://zenodo.org/api/files/1/a.csv").mock(return_value=httpx.Response(200, content=b"x" * 60))
    respx.get("https://zenodo.org/api/files/1/huge.csv").mock(return_value=httpx.Response(200, content=b"x" * 500))
    respx.get("https://zenodo.org/api/files/1/b.csv").mock(return_value=httpx.Response(200, content=b"x" * 40))
    c = respx.get("https://zenodo.org/api/files/1/c.csv")
    pkg = _make_pkg(tmp_path)
    out = acquire.acquire(pkg)
    assert [r.name for r in out["resources"]] == ["in-a.csv", "in-b.csv"]
    assert _skips(out) == [("huge.csv", "skipped: larger than the 1 KB left of the 1 KB download limit"),
                           ("c.csv", "skipped: the 1 KB download limit is used up")]
    assert not c.called
    assert not pkg.path("inputs/huge.csv").exists()


@respx.mock
def test_limit_charges_a_zip_once(tmp_path, monkeypatch):
    """Unpacked members don't count again: only the downloaded archive is charged."""
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("data.csv", "a" * 4000)
    archive = buf.getvalue()
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: ZENODO_TEXT)
    _limit(monkeypatch, len(archive) + 10)
    respx.get("https://zenodo.org/api/records/1").mock(return_value=_sized(("rep.zip", 0), ("tiny.csv", 0)))
    respx.get("https://zenodo.org/api/files/1/rep.zip").mock(return_value=httpx.Response(200, content=archive))
    respx.get("https://zenodo.org/api/files/1/tiny.csv").mock(return_value=httpx.Response(200, content=b"x" * 5))
    out = acquire.acquire(_make_pkg(tmp_path))
    assert "in-tiny.csv" in [r.name for r in out["resources"]]
    assert out["failures"] == []


def test_size_text():
    assert acquire._size(0) == "0 KB"
    assert acquire._size(300) == "1 KB"
    assert acquire._size(180 * 2**20) == "180 MB"
    assert acquire._size(int(1.25 * 2**30)) == "1.2 GB"


# ---------------------------------------------------------------- GitLab pagination

@respx.mock
def test_gitlab_follows_pages(tmp_path):
    """The tree is paged; every page is read (via the Link header) and paths are URL-quoted."""
    project = "owner%2Frepo"
    tree = f"https://gitlab.com/api/v4/projects/{project}/repository/tree"
    respx.get(f"https://gitlab.com/api/v4/projects/{project}").mock(return_value=httpx.Response(200, json={"default_branch": "main"}))
    respx.get(f"https://gitlab.com/api/v4/projects/{project}/repository/branches/main").mock(return_value=httpx.Response(200, json={"commit": {"id": SHA}}))
    respx.get(tree, params={"page_token": "p2"}).mock(return_value=httpx.Response(200, json=[
        {"type": "blob", "path": "data/my file.csv"}]))
    first = respx.get(tree).mock(return_value=httpx.Response(200, json=[
        {"type": "blob", "path": "analysis.py"}, {"type": "tree", "path": "data"}],
        headers={"Link": f'<{tree}?page_token=p2&per_page=100>; rel="next"'}))
    respx.get(f"https://gitlab.com/owner/repo/-/raw/{SHA}/analysis.py").mock(return_value=httpx.Response(200, content=b"1"))
    respx.get(f"https://gitlab.com/owner/repo/-/raw/{SHA}/data/my%20file.csv").mock(return_value=httpx.Response(200, content=b"2"))
    link = acquire.Link(repo="gitlab", url="https://gitlab.com/owner/repo", id="owner/repo", kind="code", label="")
    res = acquire.fetch(_make_pkg(tmp_path), link)
    assert sorted(r.name for r in res) == ["in-analysis.py", "in-my-file.csv"]
    assert first.calls[0].request.url.params["per_page"] == "100"


# ---------------------------------------------------------------- which full text is scanned

FIXTURES = Path(__file__).parent / "fixtures"


def test_manuscript_text_uses_the_jats_full_text(tmp_path):
    from reprocrowd import fulltexts
    pkg = _make_pkg(tmp_path)
    for name in ("paper.docling.json", "paper.jats.xml"):  # the JSON one first: it must not be picked
        with open(FIXTURES / name, "rb") as f:
            fulltexts.add_upload(pkg, name, f)
    text = acquire.manuscript_text(pkg)
    assert text.strip()
    # A non-XML full text (Docling JSON) is scanned too, not just the JATS XML.
    docling = pkg.load().by_kind("fulltext")[0].name
    assert acquire.manuscript_text(pkg, docling).strip()


def test_manuscript_text_without_jats(tmp_path):
    from reprocrowd import fulltexts
    pkg = _make_pkg(tmp_path)
    with open(FIXTURES / "paper.docling.json", "rb") as f:
        fulltexts.add_upload(pkg, "paper.docling.json", f)
    assert acquire.manuscript_text(pkg).strip()


def test_manuscript_text_from_local_files(tmp_path):
    """A Markdown or PDF full text added from disk is scanned for links, like the JATS XML."""
    from reprocrowd import fulltexts
    pkg = _make_pkg(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("# Methods\n\nSee the data at https://zenodo.org/records/123 and the code at https://github.com/forrt/a.\n", encoding="utf-8")
    fulltexts.add_local(pkg, str(md))
    text = acquire.manuscript_text(pkg)
    assert "zenodo.org/records/123" in text and "github.com/forrt/a" in text
    assert any(l.repo == "zenodo" for l in acquire.detect(text))


def _fulltext(pkg: Package, path: Path) -> str:
    from reprocrowd import fulltexts
    fulltexts.add_local(pkg, str(path))
    return acquire.manuscript_text(pkg)


def test_manuscript_text_jats_link_only_in_xlink_href(tmp_path):
    xml = (FIXTURES / "paper.jats.xml").read_text(encoding="utf-8").replace(
        "</body>", '<p>The data are <ext-link xmlns:xlink="http://www.w3.org/1999/xlink" ext-link-type="uri" '
        'xlink:href="https://zenodo.org/records/777">online</ext-link>.</p></body>', 1)
    p = tmp_path / "paper.jats.xml"
    p.write_text(xml, encoding="utf-8")
    text = _fulltext(_make_pkg(tmp_path), p)
    assert [(l.repo, l.id) for l in acquire.detect(text)] == [("zenodo", "777")]


def test_manuscript_text_tei_link_only_in_target(tmp_path):
    xml = (FIXTURES / "paper.tei.xml").read_text(encoding="utf-8")
    assert "</body>" in xml
    xml = xml.replace("</body>", '<p>Code: <ref type="url" target="https://github.com/forrt/b">here</ref>.</p></body>', 1)
    p = tmp_path / "paper.tei.xml"
    p.write_text(xml, encoding="utf-8")
    text = _fulltext(_make_pkg(tmp_path), p)
    assert [(l.repo, l.id) for l in acquire.detect(text)] == [("github", "forrt/b")]


def test_manuscript_text_docx_hyperlinks_and_tables(tmp_path):
    import docx
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    d = docx.Document()
    d.add_paragraph("A paper.")
    para = d.add_paragraph("The data are ")
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), d.part.relate_to("https://zenodo.org/records/888", RT.HYPERLINK, is_external=True))
    run = OxmlElement("w:r")
    t = OxmlElement("w:t")
    t.text = "on Zenodo"
    run.append(t)
    link.append(run)
    para._p.append(link)
    # An orphaned hyperlink relationship not referenced in the body must not be picked up.
    d.part.relate_to("https://zenodo.org/records/999", RT.HYPERLINK, is_external=True)
    d.add_table(rows=1, cols=2).cell(0, 1).text = "Code: https://osf.io/ab3cd"
    p = tmp_path / "paper.docx"
    d.save(str(p))
    text = _fulltext(_make_pkg(tmp_path), p)
    assert "on Zenodo" in text
    assert {(l.repo, l.id) for l in acquire.detect(text)} == {("zenodo", "888"), ("osf", "ab3cd")}


def test_osf_detect_ignores_non_project_routes():
    text = (
        "Preprint at https://osf.io/preprints/psyarxiv/abcde and "
        "https://osf.io/meetings/sips2026 and https://osf.io/registries/discover "
        "and https://osf.io/search?q=test; data at https://osf.io/xy9z2."
    )
    assert [(l.repo, l.id) for l in acquire.osf_detect(text)] == [("osf", "xy9z2")]


# ---------------------------------------------------------------- preview & selection

@respx.mock
def test_preview_lists_files_with_sizes(tmp_path, monkeypatch):
    """Preview returns the files with sizes and the total, without downloading anything."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: ZENODO_TEXT)
    respx.get("https://zenodo.org/api/records/1").mock(return_value=httpx.Response(200, json={
        "files": [{"key": "data.csv", "size": 11, "links": {"self": "https://zenodo.org/api/files/1/data.csv"}},
                  {"key": "notes.md", "size": 5, "links": {"self": "https://zenodo.org/api/files/1/notes.md"}}]}))
    out = acquire.preview(_make_pkg(tmp_path))
    assert out["total_bytes"] == 16
    keys = {f["key"] for f in out["files"]}
    assert "zenodo:1:data.csv" in keys
    assert "zenodo:1:notes.md" in keys
    assert out["failures"] == []
    urls = " ".join(str(c.request.url) for c in respx.calls)
    assert "api/files/" not in urls


@respx.mock
def test_fetch_selected(tmp_path):
    """With ``selected`` only the chosen files are downloaded."""
    respx.get("https://zenodo.org/api/records/1").mock(return_value=_zenodo_files("data.csv", "notes.md"))
    respx.get("https://zenodo.org/api/files/1/data.csv").mock(return_value=httpx.Response(200, content=b"a,b\n1,2\n"))
    pkg = _make_pkg(tmp_path)
    link = acquire.Link(repo="zenodo", url="https://zenodo.org/records/1", id="1", kind="data",
                        label="Zenodo record 1")
    res = acquire.fetch(pkg, link, selected=["zenodo:1:data.csv"])
    assert [r.name for r in res] == ["in-data.csv"]
    urls = " ".join(str(c.request.url) for c in respx.calls)
    assert "notes.md" not in urls


@respx.mock
def test_acquire_selected(tmp_path, monkeypatch):
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: ZENODO_TEXT)
    respx.get("https://zenodo.org/api/records/1").mock(return_value=_zenodo_files("data.csv", "notes.md"))
    respx.get("https://zenodo.org/api/files/1/data.csv").mock(return_value=httpx.Response(200, content=b"a,b\n1,2\n"))
    out = acquire.acquire(_make_pkg(tmp_path), selected=["zenodo:1:data.csv"])
    assert [r.name for r in out["resources"]] == ["in-data.csv"]


@respx.mock
def test_preview_osf_same_name_in_two_folders(tmp_path, monkeypatch):
    """OSF keys use the path inside the project, so same-named files in different folders stay apart."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "https://osf.io/ab3cd/")
    respx.get("https://api.osf.io/v2/nodes/ab3cd/files/").mock(return_value=httpx.Response(200, json={"data": [
        {"attributes": {"kind": "file", "name": "data.csv", "size": 3, "materialized_path": "/study1/data.csv"},
         "links": {"download": "https://osf.io/download/one/"}},
        {"attributes": {"kind": "file", "name": "data.csv", "size": 4, "materialized_path": "/study2/data.csv"},
         "links": {"download": "https://osf.io/download/two/"}}]}))
    out = acquire.preview(_make_pkg(tmp_path))
    assert [f["key"] for f in out["files"]] == ["osf:ab3cd:study1/data.csv", "osf:ab3cd:study2/data.csv"]
    assert out["limit_bytes"] == acquire.settings().max_download_mb * 2**20


@respx.mock
def test_preview_marks_files_already_fetched(tmp_path, monkeypatch):
    """Files fetched before are marked ``present`` and left out of the total, by the same check acquire skips them with:
    same repository record and download URL. A same-named file added by hand doesn't count, and neither does a file
    whose input was deleted."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: ZENODO_TEXT)
    respx.get("https://zenodo.org/api/records/1").mock(return_value=httpx.Response(200, json={
        "files": [{"key": "data.csv", "size": 11, "links": {"self": "https://zenodo.org/api/files/1/data.csv"}},
                  {"key": "notes.md", "size": 5, "links": {"self": "https://zenodo.org/api/files/1/notes.md"}}]}))
    respx.get("https://zenodo.org/api/files/1/data.csv").mock(return_value=httpx.Response(200, content=b"a,b\n1,2\n"))
    pkg = _make_pkg(tmp_path)
    upload = tmp_path / "notes.md"
    upload.write_text("my own notes\n")
    from reprocrowd import inputs
    inputs.add(pkg, str(upload), None, "", True)

    before = acquire.preview(pkg)
    assert [f["present"] for f in before["files"]] == [False, False]
    assert before["total_bytes"] == 16 and before["present_bytes"] == 0

    acquire.acquire(pkg, selected=["zenodo:1:data.csv"])
    after = acquire.preview(pkg)
    assert {f["key"]: f["present"] for f in after["files"]} == {"zenodo:1:data.csv": True, "zenodo:1:notes.md": False}
    assert after["total_bytes"] == 5 and after["present_bytes"] == 11

    inputs.delete(pkg, "in-data.csv")
    assert not any(f["present"] for f in acquire.preview(pkg)["files"])


@respx.mock
@pytest.mark.parametrize("url", ["http://127.0.0.1:8080/x", "http://[::1]/x", "http://[::ffff:10.0.0.1]/x", "http://169.254.169.254/latest",
                                 "http://router.internal.test/admin"])
def test_download_refuses_local_addresses(tmp_path, url):
    """Issue #91: a repository's download URL can't point the app at the user's own network."""
    route = respx.get(url).mock(return_value=httpx.Response(200, content=b"secret"))
    with pytest.raises(ApiError, match="local or private address"):
        acquire._download(url, tmp_path / "f", 1000)
    assert not route.called and not (tmp_path / "f").exists()


@respx.mock
def test_redirects_to_local_addresses_are_refused(tmp_path):
    respx.get("https://figshare.com/ndownloader/files/1").mock(return_value=httpx.Response(302, headers={"Location": "http://192.168.0.1/cfg"}))
    local = respx.get("http://192.168.0.1/cfg").mock(return_value=httpx.Response(200, content=b"router config"))
    with pytest.raises(ApiError, match="local or private address"):
        acquire._download("https://figshare.com/ndownloader/files/1", tmp_path / "f", 1000)
    assert not local.called


@respx.mock
def test_github_refetch_at_a_new_commit_skips_known_files(tmp_path):
    """The download URL names the commit, so a file fetched before is recognised by its path, also when it was
    fetched by a version that recorded the branch URL and no path."""
    respx.get("https://api.github.com/repos/owner/repo").mock(return_value=httpx.Response(200, json={"default_branch": "main"}))
    branch = respx.get("https://api.github.com/repos/owner/repo/branches/main")
    for sha in (SHA, "b" * 40):
        respx.get(f"https://api.github.com/repos/owner/repo/git/trees/{sha}?recursive=1").mock(
            return_value=httpx.Response(200, json={"tree": [{"type": "blob", "path": "analysis.R", "size": 2}]}))
        respx.get(f"https://raw.githubusercontent.com/owner/repo/{sha}/analysis.R").mock(return_value=httpx.Response(200, content=b"1\n"))
    pkg = _make_pkg(tmp_path)
    link = acquire.Link(repo="github", url="https://github.com/owner/repo", id="owner/repo", kind="code", label="GitHub repository owner/repo")
    branch.mock(return_value=httpx.Response(200, json={"commit": {"sha": SHA}}))
    assert [r.name for r in acquire.fetch(pkg, link)] == ["in-analysis.r"]
    branch.mock(return_value=httpx.Response(200, json={"commit": {"sha": "b" * 40}}))
    assert acquire.fetch(pkg, link) == []
    with pkg.edit() as m:  # as an older version recorded it
        o = m.get("in-analysis.r").reprocrowd.origin
        o.url, o.path, o.commit = "https://raw.githubusercontent.com/owner/repo/main/analysis.R", None, None
    assert acquire.fetch(pkg, link) == []
    assert len(pkg.load().by_kind("input")) == 1


@respx.mock
def test_new_url_for_a_name_outside_git_is_a_new_file(tmp_path):
    """Matching by path is for commit-pinned git fetches only: a record whose file got a new URL is fetched again."""
    record = respx.get("https://zenodo.org/api/records/123456")
    pkg = _make_pkg(tmp_path)
    link = acquire.Link(repo="zenodo", url="https://zenodo.org/records/123456", id="123456", kind="data", label="Zenodo record 123456")
    for n in (1, 2):
        record.mock(return_value=httpx.Response(200, json={"metadata": {"title": "t"}, "files": [
            {"key": "data.csv", "size": 4, "links": {"self": f"https://zenodo.org/api/files/{n}/data.csv"}}]}))
        respx.get(f"https://zenodo.org/api/files/{n}/data.csv").mock(return_value=httpx.Response(200, content=f"v{n}\n".encode()))
        assert len(acquire.fetch(pkg, link)) == 1
    assert len(pkg.load().by_kind("input")) == 2


# ---------------------------------------------------------------- git refs and subtrees (#114)

SHA_B = "b" * 40
SHA_C = "c" * 40
GH = "https://api.github.com/repos/owner/repo"
GL = "https://gitlab.com/api/v4/projects/owner%2Frepo"


def _gh_link(tree: str = "") -> acquire.Link:
    return next(l for l in acquire.detect(f"https://github.com/owner/repo{'/tree/' + tree if tree else ''}") if l.repo == "github")


def _gh_refs(heads=(), tags=(), first="feature"):
    """GitHub's matching-refs answers for a prefix: (name, object) pairs."""
    for kind, items in (("heads", heads), ("tags", tags)):
        respx.get(f"{GH}/git/matching-refs/{kind}/{first}").mock(return_value=httpx.Response(200, json=[
            {"ref": f"refs/{kind}/{name}", "object": obj} for name, obj in items]))


def _gh_tree(sha, paths, truncated=False):
    respx.get(f"{GH}/git/trees/{sha}?recursive=1").mock(return_value=httpx.Response(200, json={
        "tree": [{"type": "blob", "path": p, "size": 2} for p in paths] + [{"type": "tree", "path": "data"}], "truncated": truncated}))
    for p in paths:
        respx.get(f"https://raw.githubusercontent.com/owner/repo/{sha}/{p}").mock(return_value=httpx.Response(200, content=b"1\n"))


def _gh_default(sha=SHA):
    """The default branch's routes, which an explicit ref must never fall back to."""
    return [respx.get(GH).mock(return_value=httpx.Response(200, json={"default_branch": "main"})),
            respx.get(f"{GH}/branches/main").mock(return_value=httpx.Response(200, json={"commit": {"sha": sha}}))]


def test_detect_git_trees():
    text = ("Code: https://github.com/owner/repo/tree/feature/x/data. Also https://github.com/owner/repo and "
            "https://github.com/owner/repo/tree/feature/x/data again, https://github.com/owner/repo/blob/v1.0/analysis.R, "
            "https://github.com/owner/repo/tree/v1.0. and https://gitlab.com/owner/repo/-/tree/release/2024/scripts/ too.")
    got = [(l.repo, l.id, l.tree, l.source) for l in acquire.detect(text)]
    assert got == [
        ("github", "owner/repo", "feature/x/data", "owner/repo/tree/feature/x/data"),
        ("github", "owner/repo", "", "owner/repo"),
        ("github", "owner/repo", "v1.0/analysis.R", "owner/repo/tree/v1.0/analysis.R"),
        ("github", "owner/repo", "v1.0", "owner/repo/tree/v1.0"),
        ("gitlab", "owner/repo", "release/2024/scripts", "owner/repo/tree/release/2024/scripts"),
    ]
    # the URL is kept as linked; a percent-encoded folder is decoded
    assert [l.url for l in acquire.detect(text)][2:] == [
        "https://github.com/owner/repo/blob/v1.0/analysis.R", "https://github.com/owner/repo/tree/v1.0",
        "https://gitlab.com/owner/repo/-/tree/release/2024/scripts"]
    enc = acquire.detect("https://github.com/owner/repo/tree/main/Study%201/data%2Bcode.")[0]
    assert (enc.tree, enc.url) == ("main/Study 1/data+code", "https://github.com/owner/repo/tree/main/Study%201/data%2Bcode")


def test_detect_commit_tag_and_unsupported_git_links():
    """Commit and release links name a revision: they are their own sources, resolved as a commit or a tag only. Links to
    release assets, archives and comparisons can't be fetched as repository files; they are listed with the reason, never
    replaced by the default branch. Other repository pages (issues, pull requests) name no revision."""
    text = (f"https://github.com/owner/repo/commit/{SHA_B} https://github.com/owner/repo/releases/tag/v1.0 "
            "https://github.com/owner/repo/releases/download/v1.0/data.zip https://github.com/owner/repo/archive/refs/tags/v1.0.zip "
            "https://github.com/owner/repo/releases/latest https://github.com/owner/repo/compare/v1...v2 "
            "https://github.com/owner/repo/issues/3 https://github.com/owner/repo/commit/nothex "
            "https://gitlab.com/owner/repo/-/tags/release/2024 https://gitlab.com/owner/repo/-/releases/v2 "
            f"https://gitlab.com/owner/repo/-/commit/{SHA_C[:8]}")
    got = [(l.repo, l.source, l.rev, bool(l.unsupported)) for l in acquire.detect(text)]
    assert got == [
        ("github", f"owner/repo/commit/{SHA_B}", "commit", False),
        ("github", "owner/repo/tag/v1.0", "tag", False),
        ("github", "owner/repo/releases/download/v1.0/data.zip", "", True),
        ("github", "owner/repo/archive/refs/tags/v1.0.zip", "", True),
        ("github", "owner/repo/releases/latest", "", True),
        ("github", "owner/repo/compare/v1...v2", "", True),
        ("github", "owner/repo", "", False),
        ("github", "owner/repo/commit/nothex", "", True),
        ("gitlab", "owner/repo/tag/release/2024", "tag", False),
        ("gitlab", "owner/repo/tag/v2", "tag", False),
        ("gitlab", f"owner/repo/commit/{SHA_C[:8]}", "commit", False),
    ]


def test_detect_git_link_edges():
    """A .git suffix is the repository; queries, fragments and closing brackets end a link; a link that goes on with a
    character the pattern doesn't read (main~1, a folder "(appendix)") is reported, never cut short to a larger folder or
    another revision; GitLab release assets aren't tags; commit ids may be upper case."""
    text = ("https://github.com/owner/repo.git [code](https://github.com/owner/repo/tree/main/code) "
            "<https://github.com/owner/repo/blob/main/a.R#L10> https://gitlab.com/owner/repo/-/tree/main/s?ref_type=heads "
            "https://github.com/owner/repo/tree/main~1 https://github.com/owner/repo/tree/main/(appendix)/x.csv "
            "https://gitlab.com/owner/repo/-/releases/v1.0/downloads/data.zip https://github.com/owner/repo/commit/ABCDEF1")
    got = [(l.repo, l.source, bool(l.unsupported)) for l in acquire.detect(text)]
    assert got == [
        ("github", "owner/repo", False), ("github", "owner/repo/tree/main/code", False), ("github", "owner/repo/tree/main/a.R", False),
        ("github", "owner/repo/tree/main~1", True), ("github", "owner/repo/tree/main/(appendix)/x.csv", True),  # reported
        ("github", "owner/repo/commit/abcdef1", False),
        ("gitlab", "owner/repo/tree/main/s", False), ("gitlab", "owner/repo/releases/v1.0/downloads/data.zip", True),
    ]
    assert [l.url for l in acquire.detect(text)][3:5] == [
        "https://github.com/owner/repo/tree/main~1", "https://github.com/owner/repo/tree/main/(appendix)/x.csv"]
    # ordinary endings: tags, typographic quotes and dashes, brackets; a cut-short link's URL loses closing punctuation
    ends = ("<p>https://github.com/owner/repo/tree/main</p> “https://github.com/owner/repo/tree/dev” "
            "https://github.com/owner/repo/tree/v1—see (https://github.com/owner/repo/tree/v2). https://github.com/owner/repo/tree/v3’s")
    assert [(l.source, bool(l.unsupported)) for l in acquire.detect(ends)] == [
        (f"owner/repo/tree/{r}", False) for r in ("main", "dev", "v1", "v2", "v3")]
    cut = ("[a](https://github.com/owner/repo/tree/main/(s1)/a.csv). https://github.com/owner/repo/tree/main/(s2)/b.csv "
           "https://github.com/owner/repo/tree/(v1) https://github.com/owner/repo/blob/[draft]/a.R")
    assert [(l.url, bool(l.unsupported)) for l in acquire.detect(cut)] == [
        ("https://github.com/owner/repo/tree/main/(s1)/a.csv", True), ("https://github.com/owner/repo/tree/main/(s2)/b.csv", True),
        ("https://github.com/owner/repo/tree/(v1)", True), ("https://github.com/owner/repo/blob/[draft]/a.R", True)]
    # other pages are the repository whatever follows; brackets stay balanced and the path is decoded
    assert [(l.source, bool(l.unsupported)) for l in acquire.detect(
        "https://github.com/owner/repo/wiki/Study_(1) https://github.com/owner/repo/tree/[v1] https://github.com/owner/repo/tree/main~a%20b")] == [
        ("owner/repo", False), ("owner/repo/tree/[v1]", True), ("owner/repo/tree/main~a b", True)]
    asset = acquire.detect("https://github.com/owner/repo/releases/download/v1/data(1).zip.")[0]
    assert (asset.url, "release assets" in asset.unsupported) == ("https://github.com/owner/repo/releases/download/v1/data(1).zip", True)


@respx.mock
def test_unsupported_git_link_is_reported_without_fetching(tmp_path, monkeypatch):
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "https://github.com/owner/repo/releases/download/v1/d.zip")
    default = _gh_default()
    out = acquire.preview(_make_pkg(tmp_path))
    assert out["files"] == [] and out["failures"][0]["code"] == "acquire_unsupported"
    assert "release assets" in out["failures"][0]["error"] and "default branch was not fetched" in out["failures"][0]["error"]
    assert not respx.calls and not any(r.called for r in default)


@respx.mock
def test_github_commit_url_fetches_that_commit(tmp_path):
    default = _gh_default()
    respx.get(f"{GH}/commits/{SHA_B[:7]}").mock(return_value=httpx.Response(200, json={"sha": SHA_B}))
    _gh_tree(SHA_B, ["run.py"])
    link = acquire.detect(f"see https://github.com/owner/repo/commit/{SHA_B[:7]}.")[0]
    res = acquire.fetch(_make_pkg(tmp_path), link)
    o = res[0].reprocrowd.origin
    assert (res[0].path, o.ref, o.subtree, o.commit) == ("inputs/run.py", SHA_B[:7], None, SHA_B)
    assert not any(r.called for r in default)
    # GitHub answers 422 for a commit id the repository doesn't have
    respx.get(f"{GH}/commits/{SHA_C}").mock(return_value=httpx.Response(422, json={"message": f"No commit found for SHA: {SHA_C}"}))
    with pytest.raises(ApiError, match="no commit") as e:
        acquire.fetch(_make_pkg(tmp_path / "2"), acquire.detect(f"https://github.com/owner/repo/commit/{SHA_C}")[0])
    assert e.value.code == "acquire_not_found"


@respx.mock
def test_upper_case_commit_in_a_tree_link(tmp_path):
    respx.get(f"{GH}/commits/{SHA_B}").mock(return_value=httpx.Response(200, json={"sha": SHA_B}))
    _gh_tree(SHA_B, ["code/run.py"])
    res = acquire.fetch(_make_pkg(tmp_path), _gh_link(f"{SHA_B.upper()}/code"))
    assert (res[0].reprocrowd.origin.ref, res[0].reprocrowd.origin.commit) == (SHA_B, SHA_B)


@respx.mock
def test_release_link_fetches_the_tag_never_a_same_named_branch(tmp_path):
    """/releases/tag/v1.0 is the tag v1.0 even when a branch has the same name (a /tree/ link would be ambiguous); a release
    whose tag is gone fetches nothing."""
    default = _gh_default()
    _gh_refs(heads=[("v1.0", {"type": "commit", "sha": SHA_C})], tags=[("v1.0", {"type": "commit", "sha": SHA_B})], first="v1.0")
    _gh_tree(SHA_B, ["analysis.R"])
    res = acquire.fetch(_make_pkg(tmp_path), acquire.detect("https://github.com/owner/repo/releases/tag/v1.0")[0])
    o = res[0].reprocrowd.origin
    assert (o.ref, o.subtree, o.commit) == ("v1.0", None, SHA_B)
    _gh_refs(heads=[("v2", {"type": "commit", "sha": SHA_C})], first="v2")
    with pytest.raises(ApiError, match="no tag 'v2'") as e:
        acquire.fetch(_make_pkg(tmp_path / "2"), acquire.detect("https://github.com/owner/repo/releases/tag/v2")[0])
    assert e.value.code == "acquire_not_found"
    assert not any(r.called for r in default)


@respx.mock
def test_gitlab_tag_link(tmp_path):
    default = [respx.get(GL), respx.get(f"{GL}/repository/branches/main")]
    respx.get(f"{GL}/repository/branches?search=%5Erelease&per_page=100").mock(return_value=httpx.Response(200, json=[
        {"name": "release/2024", "commit": {"id": SHA_C}}]))
    respx.get(f"{GL}/repository/tags?search=%5Erelease&per_page=100").mock(return_value=httpx.Response(200, json=[
        {"name": "release/2024", "commit": {"id": SHA_B}}]))
    respx.get(f"{GL}/repository/tree?recursive=true&ref={SHA_B}&per_page=100&pagination=keyset").mock(return_value=httpx.Response(200, json=[
        {"type": "blob", "path": "run.R"}]))
    respx.get(f"https://gitlab.com/owner/repo/-/raw/{SHA_B}/run.R").mock(return_value=httpx.Response(200, content=b"1\n"))
    res = acquire.fetch(_make_pkg(tmp_path), acquire.detect("https://gitlab.com/owner/repo/-/tags/release/2024")[0])
    assert (res[0].reprocrowd.origin.ref, res[0].reprocrowd.origin.commit) == ("release/2024", SHA_B)
    assert not any(r.called for r in default)


@respx.mock
def test_github_slash_ref_and_subtree(tmp_path):
    """/tree/feature/x/data: the branch is feature/x (its name has a slash) and only the data folder is fetched, at the
    branch's commit, with the ref and subtree in the provenance. The default branch is never asked for."""
    default = _gh_default()
    _gh_refs(heads=[("feature/x", {"type": "commit", "sha": SHA_B}), ("feature-y", {"type": "commit", "sha": SHA_C})])
    _gh_tree(SHA_B, ["README.md", "data/a.csv", "data/sub/b.csv", "database.csv"])
    pkg = _make_pkg(tmp_path)
    res = acquire.fetch(pkg, _gh_link("feature/x/data"))
    assert sorted(r.path for r in res) == ["inputs/a.csv", "inputs/b.csv"]
    o = res[0].reprocrowd.origin
    assert (o.id, o.ref, o.subtree, o.commit, o.path) == ("owner/repo", "feature/x", "data", SHA_B, "data/a.csv")
    assert o.url == f"https://raw.githubusercontent.com/owner/repo/{SHA_B}/data/a.csv"
    assert not any(r.called for r in default)


@respx.mock
def test_github_annotated_tag_is_peeled_and_a_blob_link_fetches_one_file(tmp_path):
    _gh_refs(tags=[("v1.0", {"type": "tag", "sha": "d" * 40})], first="v1.0")
    respx.get(f"{GH}/git/tags/{'d' * 40}").mock(return_value=httpx.Response(200, json={"object": {"type": "commit", "sha": SHA_B}}))
    _gh_tree(SHA_B, ["analysis.R", "other.R"])
    link = acquire.detect("https://github.com/owner/repo/blob/v1.0/analysis.R")[0]
    res = acquire.fetch(_make_pkg(tmp_path), link)
    assert [(r.path, r.reprocrowd.origin.ref, r.reprocrowd.origin.commit) for r in res] == [("inputs/analysis.R", "v1.0", SHA_B)]


@respx.mock
def test_github_commit_link(tmp_path):
    respx.get(f"{GH}/commits/{SHA_B}").mock(return_value=httpx.Response(200, json={"sha": SHA_B}))
    _gh_tree(SHA_B, ["code/run.py", "data/x.csv"])
    res = acquire.fetch(_make_pkg(tmp_path), _gh_link(f"{SHA_B}/code"))
    assert [(r.path, r.reprocrowd.origin.ref, r.reprocrowd.origin.subtree) for r in res] == [("inputs/run.py", SHA_B, "code")]


@respx.mock
@pytest.mark.parametrize("heads,tags,tree,match", [
    ([("release", {"type": "commit", "sha": SHA_B})], [("release", {"type": "commit", "sha": SHA_C})], "release/data",
     "branch 'release' with folder 'data'; tag 'release' with folder 'data'"),
    ([("feature", {"type": "commit", "sha": SHA_B})], [("feature/x", {"type": "commit", "sha": SHA_C})], "feature/x/data",
     "branch 'feature' with folder 'x/data'; tag 'feature/x' with folder 'data'"),
])
def test_github_ambiguous_tree_fetches_nothing(tmp_path, heads, tags, tree, match):
    """A tree that names more than one branch or tag is an error naming the readings; nothing is fetched, and the default
    branch isn't used instead."""
    default = _gh_default()
    _gh_refs(heads=heads, tags=tags, first=tree.split("/")[0])
    with pytest.raises(ApiError) as e:
        acquire.fetch(_make_pkg(tmp_path), _gh_link(tree))
    assert e.value.code == "acquire_ambiguous" and match in e.value.message
    assert not any(r.called for r in default)
    assert not any("/git/trees/" in str(c.request.url) for c in respx.calls)


@respx.mock
def test_github_unknown_ref_or_subtree_does_not_fall_back(tmp_path):
    default = _gh_default()
    _gh_refs(first="gone")
    with pytest.raises(ApiError, match="no branch, tag or commit") as e:
        acquire.fetch(_make_pkg(tmp_path), _gh_link("gone/data"))
    assert e.value.code == "acquire_not_found"
    _gh_refs(heads=[("main", {"type": "commit", "sha": SHA_B})], first="main")
    _gh_tree(SHA_B, ["README.md", "database.csv"])
    with pytest.raises(ApiError, match="no folder or file 'data' at main"):
        acquire.fetch(_make_pkg(tmp_path / "2"), _gh_link("main/data"))
    assert not any(r.called for r in default)


@respx.mock
def test_github_truncated_listing_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "https://github.com/owner/repo")
    _gh_default()
    _gh_tree(SHA, ["a.R"], truncated=True)
    out = acquire.acquire(_make_pkg(tmp_path))
    assert [r.path for r in out["resources"]] == ["inputs/a.R"]
    assert "only part of owner/repo" in out["failures"][0]["error"]


@respx.mock
def test_gitlab_dash_tree_with_slash_tag_and_subtree(tmp_path):
    default = [respx.get(GL), respx.get(f"{GL}/repository/branches/main")]
    respx.get(f"{GL}/repository/branches?search=%5Erelease&per_page=100").mock(return_value=httpx.Response(200, json=[
        {"name": "release-old", "commit": {"id": SHA_C}}]))
    respx.get(f"{GL}/repository/tags?search=%5Erelease&per_page=100").mock(return_value=httpx.Response(200, json=[
        {"name": "release/2024", "commit": {"id": SHA_B}, "target": "e" * 40}]))
    respx.get(f"{GL}/repository/tree?recursive=true&ref={SHA_B}&per_page=100&pagination=keyset").mock(return_value=httpx.Response(200, json=[
        {"type": "blob", "path": "scripts/run.R"}, {"type": "blob", "path": "README.md"}]))
    respx.get(f"https://gitlab.com/owner/repo/-/raw/{SHA_B}/scripts/run.R").mock(return_value=httpx.Response(200, content=b"1\n"))
    link = acquire.detect("https://gitlab.com/owner/repo/-/tree/release/2024/scripts")[0]
    res = acquire.fetch(_make_pkg(tmp_path), link)
    o = res[0].reprocrowd.origin
    assert (res[0].path, o.ref, o.subtree, o.commit) == ("inputs/run.R", "release/2024", "scripts", SHA_B)
    assert not any(r.called for r in default)


@respx.mock
def test_preview_counts_a_download_two_links_share_once(tmp_path, monkeypatch):
    """The bare repository link and /tree/main reach the same files at the same commit: listed under both, counted and
    fetched once."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None:
                        "https://github.com/owner/repo and https://github.com/owner/repo/tree/main/code")
    _gh_default()
    _gh_refs(heads=[("main", {"type": "commit", "sha": SHA})], first="main")
    _gh_tree(SHA, ["code/run.R", "data.csv"])
    pkg = _make_pkg(tmp_path)
    out = acquire.preview(pkg)
    assert [(f["key"], f["duplicate_of"]) for f in out["files"]] == [
        ("github:owner/repo:code/run.R", ""), ("github:owner/repo:data.csv", ""),
        ("github:owner/repo/tree/main/code:code/run.R", "github:owner/repo:code/run.R")]
    assert out["total_bytes"] == 4
    assert [(l["source"], l["ref"], l["subtree"], l["commit"]) for l in out["links"]] == [
        ("owner/repo", None, None, SHA), ("owner/repo/tree/main/code", "main", "code", SHA)]
    got = acquire.acquire(pkg)
    assert sorted(r.path for r in got["resources"]) == ["inputs/data.csv", "inputs/run.R"]
    assert [r.path for r in got["existing"]] == ["inputs/run.R"]


@respx.mock
def test_a_file_one_link_has_stays_choosable_under_a_link_that_has_not(tmp_path, monkeypatch):
    """run.R was fetched from the bare link at SHA; main has moved on. The bare link has it (a later commit of the same
    source), /tree/main doesn't: there it is new, not a duplicate of the file the bare link skips."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None:
                        "https://github.com/owner/repo and https://github.com/owner/repo/tree/main/code")
    pkg = _make_pkg(tmp_path)
    _gh_default()
    _gh_tree(SHA, ["code/run.R"])
    acquire.fetch(pkg, _gh_link())
    respx.get(f"{GH}/branches/main").mock(return_value=httpx.Response(200, json={"commit": {"sha": SHA_B}}))
    _gh_refs(heads=[("main", {"type": "commit", "sha": SHA_B})], first="main")
    _gh_tree(SHA_B, ["code/run.R"])
    out = acquire.preview(pkg)
    assert [(f["key"], f["present"], f["duplicate_of"]) for f in out["files"]] == [
        ("github:owner/repo:code/run.R", True, ""), ("github:owner/repo/tree/main/code:code/run.R", False, "")]


@respx.mock
def test_a_file_present_under_two_links_is_reported_once(tmp_path, monkeypatch):
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None:
                        "https://github.com/owner/repo https://github.com/owner/repo/tree/main https://github.com/owner/repo/tree/main/code")
    _gh_default()
    _gh_refs(heads=[("main", {"type": "commit", "sha": SHA})], first="main")
    _gh_tree(SHA, ["code/run.R"])
    pkg = _make_pkg(tmp_path)
    acquire.acquire(pkg)
    out = acquire.preview(pkg)
    assert [(f["present"], bool(f["duplicate_of"])) for f in out["files"]] == [(True, False), (True, True), (True, True)]
    assert out["present_bytes"] == 2
    assert [r.path for r in acquire.acquire(pkg)["existing"]] == ["inputs/run.R"]


@respx.mock
def test_another_branch_is_another_source(tmp_path):
    """A file fetched from the default branch doesn't stand in for the same path on another branch (that is another
    version), but a later commit of the same branch still does."""
    _gh_default()
    _gh_refs(heads=[("dev", {"type": "commit", "sha": SHA_B})], first="dev")
    _gh_tree(SHA, ["analysis.R"])
    _gh_tree(SHA_B, ["analysis.R"])
    pkg = _make_pkg(tmp_path)
    assert [r.path for r in acquire.fetch(pkg, _gh_link())] == ["inputs/analysis.R"]
    dev = acquire.fetch(pkg, _gh_link("dev"))
    assert [(r.path, r.reprocrowd.origin.ref) for r in dev] == [("inputs/analysis-2.R", "dev")]
    _gh_refs(heads=[("dev", {"type": "commit", "sha": SHA_C})], first="dev")
    _gh_tree(SHA_C, ["analysis.R"])
    assert acquire.fetch(pkg, _gh_link("dev")) == []


@respx.mock
def test_acquire_fetches_the_commit_the_preview_showed(tmp_path, monkeypatch):
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "https://github.com/owner/repo/tree/dev")
    _gh_refs(heads=[("dev", {"type": "commit", "sha": SHA_B})], first="dev")
    _gh_tree(SHA_B, ["analysis.R"])
    pkg = _make_pkg(tmp_path)
    shown = acquire.preview(pkg)
    commits = {f'{l["repo"]}:{l["source"]}': l["commit"] for l in shown["links"]}
    assert commits == {"github:owner/repo/tree/dev": SHA_B}
    _gh_refs(heads=[("dev", {"type": "commit", "sha": SHA_C})], first="dev")  # pushed to meanwhile
    moved = respx.get(f"{GH}/git/trees/{SHA_C}?recursive=1")
    out = acquire.acquire(pkg, selected=[f["key"] for f in shown["files"]], commits=commits)
    assert [r.reprocrowd.origin.commit for r in out["resources"]] == [SHA_B]
    assert not moved.called


@respx.mock
def test_preview_discloses_name_conflicts_and_acquire_keeps_local_files(tmp_path, monkeypatch):
    """A fetched file whose name a file in the package already holds is stored under a free name; the preview says which
    file holds the name and where the new one would go, and the local file is never overwritten."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "https://github.com/owner/repo")
    _gh_default()
    _gh_tree(SHA, ["analysis.R", "a/data.csv", "b/data.csv"])
    pkg = _make_pkg(tmp_path)
    mine = tmp_path / "analysis.R"
    mine.write_text("my own edits\n")
    from reprocrowd import inputs
    inputs.add(pkg, str(mine), None, "", True)
    out = acquire.preview(pkg)
    assert [(f["path"], f["saved_as"], f["conflict"]) for f in out["files"]] == [
        ("analysis.R", "inputs/analysis-2.R", "inputs/analysis.R"),
        ("a/data.csv", "inputs/data.csv", ""), ("b/data.csv", "inputs/data-2.csv", "")]
    assert out["taken"] == ["inputs/analysis.R"]
    got = acquire.acquire(pkg)
    assert sorted(r.path for r in got["resources"]) == ["inputs/analysis-2.R", "inputs/data-2.csv", "inputs/data.csv"]
    assert pkg.path("inputs/analysis.R").read_text() == "my own edits\n"


@respx.mock
def test_a_smaller_choice_takes_the_plain_name(tmp_path, monkeypatch):
    """``saved_as`` assumes every file is chosen; leaving out the first of two same-named files stores the second under the
    plain name, as the dialog works out from ``taken``."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "https://github.com/owner/repo")
    _gh_default()
    _gh_tree(SHA, ["a/data.csv", "b/data.csv"])
    pkg = _make_pkg(tmp_path)
    assert [f["saved_as"] for f in acquire.preview(pkg)["files"]] == ["inputs/data.csv", "inputs/data-2.csv"]
    got = acquire.acquire(pkg, selected=["github:owner/repo:b/data.csv"])
    assert [(r.path, r.reprocrowd.origin.path) for r in got["resources"]] == [("inputs/data.csv", "b/data.csv")]


@respx.mock
def test_acquire_selected_skips_links_with_nothing_chosen(tmp_path, monkeypatch):
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: ZENODO_TEXT + " https://github.com/owner/repo")
    respx.get("https://zenodo.org/api/records/1").mock(return_value=_zenodo_files("data.csv"))
    respx.get("https://zenodo.org/api/files/1/data.csv").mock(return_value=httpx.Response(200, content=b"a\n"))
    default = _gh_default()
    out = acquire.acquire(_make_pkg(tmp_path), selected=["zenodo:1:data.csv"])
    assert [r.name for r in out["resources"]] == ["in-data.csv"] and out["failures"] == []
    assert not any(r.called for r in default)


# ---------------------------------------------------------------- download size warning (#42)

@respx.mock
def test_preview_tells_unknown_sizes_from_empty_files_and_reports_the_warning_threshold(tmp_path, monkeypatch):
    """An empty file is 0 bytes, a file the repository gives no size for is unknown (None); the preview counts the unknown
    ones and reports the warning threshold (warn_download_mb) next to the download limit."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: ZENODO_TEXT)
    monkeypatch.setattr(acquire, "settings", lambda: Settings(warn_download_mb=10))
    respx.get("https://zenodo.org/api/records/1").mock(return_value=httpx.Response(200, json={"files": [
        {"key": "big.zip", "size": 60 * 2**20, "links": {"self": "https://zenodo.org/api/files/1/big.zip"}},
        {"key": "empty.txt", "size": 0, "links": {"self": "https://zenodo.org/api/files/1/empty.txt"}},
        {"key": "unknown.csv", "links": {"self": "https://zenodo.org/api/files/1/unknown.csv"}}]}))
    out = acquire.preview(_make_pkg(tmp_path))
    assert [f["size"] for f in out["files"]] == [60 * 2**20, 0, None]
    assert (out["total_bytes"], out["unknown_size"], out["warn_bytes"]) == (60 * 2**20, 1, 10 * 2**20)


@respx.mock
def test_gitlab_sizes_are_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "https://gitlab.com/owner/repo")
    respx.get(GL).mock(return_value=httpx.Response(200, json={"default_branch": "main"}))
    respx.get(f"{GL}/repository/branches/main").mock(return_value=httpx.Response(200, json={"commit": {"id": SHA}}))
    respx.get(f"{GL}/repository/tree?recursive=true&ref={SHA}&per_page=100&pagination=keyset").mock(
        return_value=httpx.Response(200, json=[{"type": "blob", "path": "run.R"}]))
    out = acquire.preview(_make_pkg(tmp_path))
    assert [f["size"] for f in out["files"]] == [None] and out["unknown_size"] == 1


def test_warning_threshold_setting(tmp_path):
    from reprocrowd.config import load_settings
    assert load_settings(tmp_path / "missing.toml").warn_download_mb == 50
    cfg = tmp_path / "config.toml"
    cfg.write_text("[downloads]\nwarn_download_mb = 5\n")
    assert load_settings(cfg).warn_download_mb == 5
    cfg.write_text("[downloads]\nwarn_download_mb = 0\n")  # 0: no warning
    assert load_settings(cfg).warn_download_mb == 0
    cfg.write_text("[downloads]\nwarn_download_mb = -1\n")
    from pydantic import ValidationError
    with pytest.raises(ValidationError, match="warn_download_mb"):
        load_settings(cfg)


def test_size_from_metadata():
    assert [acquire._bytes(v) for v in (12, "12", 0, None, "", -3, True, float("inf"), "x")] == [12, 12, 0, None, None, None, None, None, None]

@respx.mock
def test_github_percent_encoded_subtree(tmp_path):
    _gh_refs(heads=[("main", {"type": "commit", "sha": SHA_B})], first="main")
    _gh_tree(SHA_B, ["Study 1/data.csv", "Study/other.csv"])
    respx.get(f"https://raw.githubusercontent.com/owner/repo/{SHA_B}/Study%201/data.csv").mock(return_value=httpx.Response(200, content=b"1\n"))
    link = acquire.detect("https://github.com/owner/repo/tree/main/Study%201")[0]
    res = acquire.fetch(_make_pkg(tmp_path), link)
    assert [(r.path, r.reprocrowd.origin.subtree) for r in res] == [("inputs/data.csv", "Study 1")]


@respx.mock
def test_github_peels_only_tags_the_link_could_mean(tmp_path):
    """Each annotated tag costs a request of the anonymous rate limit: v1.0.1 (a prefix match for v1.0) isn't peeled.
    A 404 from matching-refs means no such refs."""
    respx.get(f"{GH}/git/matching-refs/heads/v1.0").mock(return_value=httpx.Response(404, json={"message": "Not Found"}))
    respx.get(f"{GH}/git/matching-refs/tags/v1.0").mock(return_value=httpx.Response(200, json=[
        {"ref": "refs/tags/v1.0", "object": {"type": "tag", "sha": "d" * 40}},
        {"ref": "refs/tags/v1.0.1", "object": {"type": "tag", "sha": "e" * 40}}]))
    wanted = respx.get(f"{GH}/git/tags/{'d' * 40}").mock(return_value=httpx.Response(200, json={"object": {"type": "commit", "sha": SHA_B}}))
    other = respx.get(f"{GH}/git/tags/{'e' * 40}").mock(return_value=httpx.Response(200, json={"object": {"type": "commit", "sha": SHA_C}}))
    _gh_tree(SHA_B, ["a.R"])
    assert [r.reprocrowd.origin.commit for r in acquire.fetch(_make_pkg(tmp_path), _gh_link("v1.0"))] == [SHA_B]
    assert wanted.called and not other.called


@respx.mock
def test_preview_lists_a_file_with_an_unusable_name(tmp_path, monkeypatch):
    """A name the package can't store doesn't end the link's listing: the other files stay choosable."""
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "https://github.com/owner/repo")
    _gh_default()
    respx.get(f"{GH}/git/trees/{SHA}?recursive=1").mock(return_value=httpx.Response(200, json={"tree": [
        {"type": "blob", "path": p, "size": 2} for p in ("bad\x07name.csv", "good.csv")]}))
    out = acquire.preview(_make_pkg(tmp_path))
    assert [(f["path"], f["saved_as"]) for f in out["files"]] == [("bad\x07name.csv", ""), ("good.csv", "inputs/good.csv")]
    assert out["failures"] == []
