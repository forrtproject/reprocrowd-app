"""GET /packages/{pkg}/files/{path}?at=<commit>: a file as it was at a commit."""
from pathlib import Path

from reprocrowd import gitrepo
from reprocrowd.package import Package

from test_api import problem


def _root(client, pkg) -> Path:
    return Path(client.get(f"/v1/packages/{pkg}").json()["path"])


def _commit(root: Path, msg: str) -> str:
    sha = gitrepo.commit(Package("pkg", root), msg)
    assert sha
    return sha


def test_file_at_a_commit_and_now(client, pkg):
    root = _root(client, pkg)
    (root / "analysis.R").write_text("old <- 1\n")
    first = _commit(root, "first")
    (root / "analysis.R").write_text("new <- 2\n")
    _commit(root, "second")

    r = client.get(f"/v1/packages/{pkg}/files/analysis.R", params={"at": first})
    assert r.status_code == 200 and r.content == b"old <- 1\n"
    assert r.headers["content-type"].startswith("text/plain")
    assert client.get(f"/v1/packages/{pkg}/files/analysis.R").content == b"new <- 2\n"


def test_unknown_commit_or_path_is_not_found(client, pkg):
    root = _root(client, pkg)
    (root / "a.R").write_text("x\n")
    sha = _commit(root, "first")
    for at, path in (("deadbeef", "a.R"), (sha, "missing.R"), ("--output=x", "a.R"), (sha, "../a.R")):
        problem(client.get(f"/v1/packages/{pkg}/files/{path}", params={"at": at}), 404, "not_found")


def test_bookkeeping_paths_stay_refused_at_a_commit(client, pkg):
    root = _root(client, pkg)
    (root / "jobs").mkdir(exist_ok=True)
    (root / "jobs" / "x.json").write_text("{}")
    (root / ".hidden").write_text("h")
    sha = _commit(root, "first")
    for path in ("jobs/x.json", ".hidden"):
        problem(client.get(f"/v1/packages/{pkg}/files/{path}", params={"at": sha}), 404, "not_found")


def test_git_unavailable(client, pkg, monkeypatch):
    monkeypatch.setattr(gitrepo, "available", lambda: False)
    problem(client.get(f"/v1/packages/{pkg}/files/a.R", params={"at": "abc1234"}), 409, "git_unavailable")


def test_package_without_repository(client, pkg):
    root = _root(client, pkg)
    (root / "a.R").write_text("x\n")
    assert not (root / ".git").exists()
    problem(client.get(f"/v1/packages/{pkg}/files/a.R", params={"at": "abc1234"}), 409, "git_unavailable")


def test_a_committed_folder_is_not_found(client, pkg):
    root = _root(client, pkg)
    (root / "sub").mkdir()
    (root / "sub" / "a.R").write_text("x\n")
    (root / "sub" / ".secret").write_text("s")
    sha = _commit(root, "first")
    problem(client.get(f"/v1/packages/{pkg}/files/sub", params={"at": sha}), 404, "not_found")
