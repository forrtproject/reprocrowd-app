"""repairs/patch.json: the approved repairs of a Track A run as a patch any reader can replay offline, with or without the
originals in the ZIP. Synthetic author code only."""
import io
import json
import shutil
import subprocess
import sys
import zipfile

import pytest
import respx

from reprocrowd import apply_patch, repairs
from reprocrowd.package import Registry
from reprocrowd.schemas.original_code import LineEdit
from test_api import mock_openalex, problem
from test_original_code_e2e import DOI, confined, report, writes  # noqa: F401
from test_original_code_run import approve, configure, run_job
from test_original_code_stage1 import entry, mapping, pkg_a, propose, target  # noqa: F401
from test_pilots import REPO, TOKEN, gh  # noqa: F401
from test_zenodo import ME, consistent, mock_zenodo, uploaded_zip

# ---------- the format ----------

FILES = {
    "plain": b"a = 1\nb = 2\nc = 3\n",
    "crlf": b"a = 1\r\nb = 2\r\nc = 3\r\n",
    "bom": b"\xef\xbb\xbfa = 1\nb = 2\nc = 3\n",
    "latin1": "a = 'caf\xe9'\nb = 2\nc = 3\n".encode("latin-1"),
    "no_final_newline": b"a = 1\nb = 2\nc = 3",
    "unicode": "a = 'π'\nb = 2\nc = 'ü'".encode(),
}


def edit(data, start, end, *replacement):
    text = repairs.decode(data)[0]
    lines = text.splitlines()
    return LineEdit(start_line=start, end_line=end, expected_lines=lines[start - 1:end], replacement_lines=list(replacement))


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("changes", [
    [(1, 1, "a = 10")],  # one edit
    [(1, 1, "# a = 1"), (3, 3, "c = 30", "d = 4")],  # commented out, and a line added
    [(2, 2)],  # a line removed
    [(3, 3, "c = 'ç'")],  # the last line, which may have no line end
    [(1, 3, "x = 0")],  # several lines into one
])
def test_byte_edits_recreate_the_staged_file_exactly(name, changes):
    data = FILES[name]
    edits = [edit(data, *c) for c in changes]
    try:
        want = repairs.apply_edits(data, edits)
    except Exception:  # 'ç' in a file whose encoding can't hold it is refused, as before
        assert name not in ("plain", "crlf", "bom", "unicode", "no_final_newline")
        return
    encoding, out = repairs.byte_edits(data, edits)
    assert apply_patch.splice(data, [e.model_dump() for e in out], encoding) == want
    assert encoding == ("latin-1" if name == "latin1" else "utf-8")


def test_only_inserted_text_is_quoted():
    data = b"keep_this_context_line()\ninput('press enter to continue')\ny = compute_secret_model(2)\nreadline_secret()\nz = 1\n"
    edits = [edit(data, 2, 2, "# input('press enter to continue')"), edit(data, 3, 3, "y = compute_secret_model(3)"),
             edit(data, 4, 5, "if (interactive()) {", "  readline_secret()", "}", "z = 1")]  # a guard, and a line kept below it
    encoding, out = repairs.byte_edits(data, edits)
    assert apply_patch.splice(data, [e.model_dump() for e in out], encoding) == repairs.apply_edits(data, edits)
    assert [e.replacement for e in out][:2] == ["# ", "3"] and [e.line for e in out][:2] == [2, 3]
    inserted = "".join(e.replacement for e in out)
    assert not any(w in inserted for w in ("keep_this", "input(", "compute_secret", "readline_secret", "z = 1"))
    assert repairs.quoted_lines(data, edits) == []


def test_a_repeated_original_line_is_found():
    data = b"first_private_line()\nsecond = 2\n"
    assert repairs.quoted_lines(data, [edit(data, 2, 2, "second = 2", "first_private_line()")]) == ["first_private_line()"]
    assert repairs.quoted_lines(data, [edit(data, 1, 2, "first_private_line()", "first_private_line()")]) == ["first_private_line()"]


def test_a_moved_or_copied_line_is_found_although_the_diff_splits_it():
    data = b"model <- lm(outcome ~ treatment + age, data = df)\nx <- 1\n"
    moved = [edit(data, 2, 2, "model <- lm(outcome ~ treatment + age, data = df)")]
    assert len(repairs.byte_edits(data, moved)[1]) > 1  # split where both lines share " <- "
    assert repairs.quoted_lines(data, moved) == ["model <- lm(outcome ~ treatment + age, data = df)"]
    suffixed = [edit(data, 2, 2, "model <- lm(outcome ~ treatment + age, data = df)  # moved")]
    assert repairs.quoted_lines(data, suffixed) == ["model <- lm(outcome ~ treatment + age, data = df)"]
    copied = [edit(data, 2, 2, "secret_helper_function(alpha, beta)")]
    assert repairs.quoted_lines(data, copied, [b"secret_helper_function(alpha, beta)\n"]) == ["secret_helper_function(alpha, beta)"]


@pytest.mark.parametrize("data, start, lines", [
    (b"df <- read.csv('data/clean.csv')\ndf <- read.csv('C:/Users/author/data/clean.csv')\n", 2, ["df <- read.csv('data/clean.csv')"]),
    (b"# View(results_data_frame)\nView(results_data_frame)\n", 2, ["# View(results_data_frame)"]),
    (b"x <- read.csv('data/participants.csv')\ndf <- read.csv('data/participants.csv')\n", 2, ["# df <- read.csv('data/participants.csv')"]),
    (b"x <- read.csv('data/participants.csv')\ndf <- read.csv('data/participants.csv')\n", 2,
     ["if (interactive()) df <- read.csv('data/participants.csv')"]),
    (b"model <- lm(outcome ~ treatment + age, data = df)\n", 1, ["if (TRUE) model <- lm(outcome ~ treatment + age, data = df)"]),
])
def test_what_a_repair_keeps_in_place_is_not_quoted(data, start, lines):
    """A path fix, a comment-out or a guard publishes only the text it adds, even where another line of the authors' matches."""
    assert repairs.quoted_lines(data, [edit(data, start, start, *lines)], [data]) == []


def record(tmp_path, data=b"x = 1\ny = 2\n", edits=None):
    edits = edits or [edit(data, 2, 2, "y = 3")]
    result = repairs.apply_edits(data, edits)
    encoding, byte_edits = repairs.byte_edits(data, edits)
    return {"policy": apply_patch.POLICY, "status": "patched", "files": [{
        "path": "inputs/proj/code/a.py", "staged_path": "code/a.py", "original_sha256": apply_patch.sha256(data), "original_bytes": len(data),
        "result_sha256": apply_patch.sha256(result), "result_bytes": len(result), "encoding": encoding,
        "edits": [e.model_dump() for e in byte_edits]}]}, result


def test_replay_finds_the_original_by_hash_and_refuses_another_version(tmp_path):
    patch, result = record(tmp_path)
    deposit = tmp_path / "deposit" / "repo-abc123" / "analysis"  # a downloaded deposit: another folder layout
    deposit.mkdir(parents=True)
    (deposit / "a.py").write_bytes(b"x = 1\ny = 2\n")
    assert apply_patch.replay(patch, [tmp_path / "deposit"]) == {"code/a.py": result}
    (deposit / "a.py").write_bytes(b"x = 1\ny = 22\n")
    with pytest.raises(apply_patch.PatchError, match="no file with the original's hash"):
        apply_patch.replay(patch, [tmp_path / "deposit"])
    (tmp_path / "zip" / "inputs/proj/code").mkdir(parents=True)
    (tmp_path / "zip" / "inputs/proj/code/a.py").write_bytes(b"x = 0\n")
    with pytest.raises(apply_patch.PatchError, match="another version"):
        apply_patch.replay(patch, [tmp_path / "zip"])


@pytest.mark.parametrize("bad", ["../a.py", "/etc/a.py", "code/../../a.py", "C:/a.py", "code\\a.py", "./a.py"])
def test_tampered_paths_are_refused(tmp_path, bad):
    patch, _ = record(tmp_path)
    patch["files"][0]["staged_path"] = bad
    with pytest.raises(apply_patch.PatchError, match="unsafe path"):
        apply_patch.replay(patch, [tmp_path])


@pytest.mark.parametrize("damage", [[], None, "edits", {"status": "none"}, {"policy": apply_patch.POLICY, "status": "none"},
                                    {"policy": apply_patch.POLICY, "status": "none", "files": None},
                                    {"policy": apply_patch.POLICY, "status": "patched", "files": []}, "none with files"])
def test_a_damaged_patch_is_refused_without_a_traceback(tmp_path, capsys, damage):
    patch, _ = record(tmp_path)
    if damage == "edits":
        patch["files"][0]["edits"] = [None]
    elif damage == "none with files":
        patch["status"] = "none"
    else:
        patch = damage
    (tmp_path / "patch.json").write_text(json.dumps(patch))
    assert apply_patch.main(["--patch", str(tmp_path / "patch.json"), "--source", str(tmp_path), "--check"]) == 1
    assert "Not applied" in capsys.readouterr().err


def test_originals_are_found_by_their_literal_names_and_after_a_rename(tmp_path):
    data = b"x = 1\ny = 2\n"
    patch, result = record(tmp_path, data)
    entry = patch["files"][0]
    entry.update(path="inputs/proj/Study 1 [final].R", source={"path": "code/Study 1 [final].R"}, staged_path="run.R")
    deposit = tmp_path / "deposit" / "another layout"
    deposit.mkdir(parents=True)
    (deposit / "Study 1 [final].R").write_bytes(data)
    assert apply_patch.replay(patch, [tmp_path / "deposit"]) == {"run.R": result}


@pytest.mark.parametrize("other", ["code/a.py/b.py", "Code/A.py/b.py"])
def test_a_file_that_is_also_a_folder_is_refused(tmp_path, other):
    patch, _ = record(tmp_path)
    patch["files"].append({**patch["files"][0], "staged_path": other})
    with pytest.raises(apply_patch.PatchError, match="folder of another"):
        apply_patch.replay(patch, [tmp_path])


def test_a_composed_and_a_decomposed_name_are_one_path(tmp_path):
    patch, _ = record(tmp_path)
    patch["files"] = [{**patch["files"][0], "staged_path": "caf\u00e9.py"}, {**patch["files"][0], "staged_path": "cafe\u0301.py"}]
    with pytest.raises(apply_patch.PatchError, match="patched twice"):
        apply_patch.replay(patch, [tmp_path])


def test_an_original_is_found_whatever_the_case_of_its_name(tmp_path):
    data = b"x = 1\ny = 2\n"
    patch, result = record(tmp_path, data)
    deposit = tmp_path / "deposit" / "elsewhere"
    deposit.mkdir(parents=True)
    (deposit / "A.PY").write_bytes(data)
    assert apply_patch.replay(patch, [tmp_path / "deposit"]) == {"code/a.py": result}


def test_the_script_writes_only_into_a_new_folder(tmp_path):
    patch, result = record(tmp_path)
    (tmp_path / "patch.json").write_text(json.dumps(patch))
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_bytes(b"x = 1\ny = 2\n")
    taken = tmp_path / "taken"
    taken.mkdir()
    (taken / "other").write_text("mine")
    assert apply_patch.main(["--patch", str(tmp_path / "patch.json"), "--source", str(src), "--out", str(taken)]) == 1
    assert sorted(p.name for p in taken.iterdir()) == ["other"]
    assert apply_patch.main(["--patch", str(tmp_path / "patch.json"), "--source", str(src), "--check"]) == 0
    assert apply_patch.main(["--patch", str(tmp_path / "patch.json"), "--source", str(src), "--out", str(tmp_path / "new")]) == 0
    assert (tmp_path / "new/code/a.py").read_bytes() == result and (src / "a.py").read_bytes() == b"x = 1\ny = 2\n"


def test_the_script_has_no_dependencies():
    """It ships in the ZIP: only the standard library."""
    source = repairs.apply_patch.__file__
    imports = [line for line in open(source, encoding="utf-8") if line.startswith(("import ", "from "))]
    assert all(line.split()[1].split(".")[0] in {"__future__", "argparse", "hashlib", "json", "os", "sys", "unicodedata", "pathlib"} for line in imports), imports


# ---------- a run, its ZIP and its uploads ----------

A = ("keep_this_context_line = 1\n"
     "input('press enter to continue')\n"
     "secret_model_value = 2\n"
     "guarded_private_call = 'x'\n") + writes(res__csv="n\n42\n")
B = "first_private_line = 'b'\nsecond_private_line = 'b'\nthird_private_line = 'b'\n"
ORIGINAL_LINES = ("keep_this_context_line", "input('press enter", "secret_model_value = 2", "first_private_line", "third_private_line",
                  "guarded_private_call")


def repaired(client, pkg, tmp_path, **bundle):
    """a.py with two patches approved one after the other (one with two edits), lib/b.py with one; a.py runs."""
    url, names = configure(client, pkg, tmp_path, {"a.py": A, "lib/b.py": B}, targets=[target(42)],
                           mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"})],
                           entrypoints=[entry(path="a.py", runner="python_script")], **({"source_bundle": bundle} if bundle else {}))
    rep = client, url + "/repairs", names, pkg
    approve(client, url, propose(rep, "a.py", (2, "pass  # was interactive"), category="bugfix", rationale="no console in the run"))
    approve(client, url, propose(rep, "a.py", (3, "secret_model_value = 3"), (4, "if True: guarded_private_call = 'x'"), category="bugfix",
                                 rationale="typo"))
    approve(client, url, propose(rep, "lib/b.py", (1, "first_private_line = 'B'"), (3, "pass"), category="dependency_compat", rationale="renamed"))
    assert run_job(client, pkg, url, runs=2)["status"] == "succeeded"
    report(client, url)
    r = client.put(url + "/archive")
    assert r.status_code in (200, 201), r.text
    return url


def staged_bytes(pkg):
    return {path.removeprefix("inputs/proj/"): data for path, data in repairs.apply_approved(pkg).items()}


def unpack(z: zipfile.ZipFile, where):
    where.mkdir()
    z.extractall(where)
    return where


def apply(cwd, *args):
    return subprocess.run([sys.executable, "-I", "repairs/apply_patch.py", *args], cwd=cwd, capture_output=True, text=True)


def no_original_lines(z: zipfile.ZipFile):
    leaks = [(n, w) for n in z.namelist() if not n.startswith("inputs/") for w in ORIGINAL_LINES if w in z.read(n).decode("utf-8", "replace")]
    assert leaks == []


def test_a_repaired_run_ships_a_patch_that_replays_from_a_clean_folder(confined, pkg_a, tmp_path):
    url = repaired(confined, pkg_a, tmp_path, source_url="https://example.org/deposit")
    z = zipfile.ZipFile(pkg_a.path(pkg_a.load().reprocrowd.archive.path))
    names = set(z.namelist())
    assert {"repairs/patch.json", "repairs/apply_patch.py", "schemas/repair-patch.schema.json"} <= names and "repairs.json" not in names
    patch = json.loads(z.read("repairs/patch.json"))
    assert (patch["status"], [f["staged_path"] for f in patch["files"]], [f["patches"] for f in patch["files"]]) == (
        "patched", ["a.py", "lib/b.py"], [["P01", "P02"], ["P03"]])
    assert patch["source_bundle"] == {"source_url": "https://example.org/deposit"} and patch["run"] == confined.get(url + "/jobs").json()[-1]["id"]
    assert z.read("repairs/apply_patch.py") == open(apply_patch.__file__, "rb").read()
    listed = {r["path"]: r for r in json.loads(z.read("datapackage.json"))["resources"]}
    licences = {f["path"]: f for f in json.loads(z.read("licenses.json"))["files"]}
    assert {p: (listed[p]["reprocrowd"]["kind"], licences[p]["license"]) for p in ("repairs/patch.json", "repairs/apply_patch.py")} == {
        "repairs/patch.json": ("export", "CC0-1.0"), "repairs/apply_patch.py": ("code", "MIT")}
    assert set(licences) >= names and listed["repairs/patch.json"]["jsonSchema"] == "schemas/repair-patch.schema.json"
    no_original_lines(z)
    html = z.read("report.html").decode()
    assert "repairs/apply_patch.py --out staged" in html and "repairs/patch.json" in html

    staged = staged_bytes(pkg_a)
    clean = unpack(z, tmp_path / "clean")  # the originals in the ZIP
    done = apply(clean, "--out", "staged")
    assert done.returncode == 0, done.stderr
    assert {p: (clean / "staged" / p).read_bytes() for p in staged} == staged
    assert sorted(p.relative_to(clean / "staged").as_posix() for p in (clean / "staged").rglob("*") if p.is_file()) == sorted(staged)

    shutil.rmtree(clean / "inputs")  # the originals obtained separately: the folder the authors' files came from
    done = apply(clean, "--source", str(tmp_path / "src"), "--out", "replayed")
    assert done.returncode == 0, done.stderr
    assert {p: (clean / "replayed" / p).read_bytes() for p in staged} == staged

    other = tmp_path / "other-version"  # another version of one original: nothing is written
    shutil.copytree(tmp_path / "src", other)
    (other / "proj/lib/b.py").write_text(B.replace("'b'", "'v2'"))
    done = apply(clean, "--source", str(other), "--out", "wrong")
    assert done.returncode == 1 and "lib/b.py: no file with the original's hash" in done.stderr and "another version" in done.stderr
    assert not (clean / "wrong").exists()
    # the rc client does the same without the service
    from typer.testing import CliRunner
    from reprocrowd.cli import app
    res = CliRunner().invoke(app, ["repairs", "replay", str(clean / "repairs/patch.json"), "--source", str(tmp_path / "src"), "--check"])
    assert res.exit_code == 0 and "2 file(s) can be recreated exactly" in res.output
    fresh = unpack(z, tmp_path / "fresh")
    res = CliRunner().invoke(app, ["repairs", "replay", str(fresh / "repairs/patch.json"), "--check"])  # from the ZIP's own inputs/
    assert res.exit_code == 0 and "2 file(s) can be recreated exactly" in res.output


def test_no_repairs_is_recorded(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, targets=[target(42)],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"})], entrypoints=[entry(path="a.py", runner="python_script")])
    run_job(confined, pkg_a, url, runs=2)
    report(confined, url)
    assert confined.put(url + "/archive").status_code == 201
    z = zipfile.ZipFile(pkg_a.path(pkg_a.load().reprocrowd.archive.path))
    patch = json.loads(z.read("repairs/patch.json"))
    assert (patch["status"], patch["files"], "no patch is needed" in patch["statement"]) == ("none", [], True)
    assert "repairs/apply_patch.py" not in z.namelist()
    clean = unpack(z, tmp_path / "clean")
    done = apply_patch.main(["--patch", str(clean / "repairs/patch.json"), "--out", str(clean / "staged")])
    assert done == 0 and not (clean / "staged").exists()


def test_a_patch_that_doesn_t_replay_is_never_archived(confined, pkg_a, tmp_path, monkeypatch):
    url = repaired(confined, pkg_a, tmp_path)
    before = {rel: pkg_a.path(rel).read_bytes() for rel in ("datapackage.json", "licenses.json", "inputs.json", "repairs.json", pkg_a.load().reprocrowd.archive.path)}
    real = repairs.byte_edits
    monkeypatch.setattr(repairs, "byte_edits", lambda data, edits: (real(data, edits)[0], real(data, edits)[1][:-1]))  # an edit lost
    problem(confined.put(url + "/archive"), 409, "repair_patch_unavailable")
    assert {rel: pkg_a.path(rel).read_bytes() for rel in before} == before


@pytest.fixture
def published(confined, tmp_path):
    def make(redistribution, **bundle):
        pkg = Registry().create(tmp_path / "pub", None, track="original_code")
        with pkg.edit() as m:
            m.reprocrowd.identifiers = {"doi": DOI}
        url = repaired(confined, pkg, tmp_path, license_info={"redistribution_allowed": redistribution}, **bundle)
        return pkg, url
    return make


@respx.mock
def test_without_the_inputs_the_upload_keeps_the_patch(confined, published, tmp_path):
    mock_openalex()
    pkg, url = published("restricted", source_url="https://example.org/deposit")
    retained = confined.post(url + "/deposits:preview", json={}).json()["contents"]["retained_without_inputs"]
    assert all(n in retained for n in ("original_code.json", "repairs/patch.json", "evidence/execution.json", "report.html")), retained
    z = mock_zenodo()
    r = confined.post(url + "/deposits", json={"creators": ME, "zenodo_token": "t"})
    assert r.status_code == 201, r.text
    up = uploaded_zip(z["upload"])
    names = set(up.namelist())
    assert not any(n.startswith("inputs/") for n in names) and {"repairs/patch.json", "repairs/apply_patch.py", "REPRODUCTION-NOTES.txt"} <= names
    consistent(up)  # file list, hashes and licences: exactly the members, excluded-files.json included
    no_original_lines(up)
    clean = unpack(up, tmp_path / "from-zenodo")
    done = apply(clean, "--source", str(tmp_path / "src"), "--out", "staged")
    assert done.returncode == 0, done.stderr
    assert {p: (clean / "staged" / p).read_bytes() for p in staged_bytes(pkg)} == staged_bytes(pkg)


@respx.mock
def test_the_preview_warns_before_the_inputs_are_left_out(confined, published):  # noqa: F811
    mock_openalex()
    _, url = published("yes")  # inputs included by default, no locator
    c = confined.post(url + "/deposits:preview", json={}).json()["contents"]
    assert c["default_exclude"] == [] and "doesn't say where the authors' original files can be obtained" in c["unusable_without_inputs"]


# gh reloads the settings, so it must run before confined patches them.
def test_without_the_inputs_or_a_locator_nothing_is_uploaded(gh, confined, published):  # noqa: F811
    mock_openalex()
    pkg, url = published("restricted")
    before = {rel: pkg.path(rel).read_bytes() for rel in ("datapackage.json", "repairs.json", pkg.load().reprocrowd.archive.path)}
    for path in ("/deposits:preview", "/pilots:preview"):
        problem(confined.post(url + path, json={}), 409, "repair_patch_unusable")
    problem(confined.post(url + "/pilots", json={"github_token": TOKEN}), 409, "repair_patch_unusable")
    assert gh.issues == [] and {rel: pkg.path(rel).read_bytes() for rel in before} == before
    # what the refusal asks for: the deposit's address, a new report and ZIP, and no new run
    from reprocrowd import jobs
    runs = len([j for j in jobs.list_jobs(pkg) if j.type == "run"])
    s = confined.get(url + "/original-code").json()
    s["source_bundle"]["source_url"] = "https://example.org/deposit"
    assert confined.put(url + "/original-code", json=s).status_code == 200
    assert confined.get(url + "/evidence").json()["stale"] == []
    report(confined, url)
    assert confined.put(url + "/archive").status_code == 200
    assert confined.post(url + "/deposits:preview", json={}).status_code == 200
    z = mock_zenodo()
    r = confined.post(url + "/deposits", json={"creators": ME, "zenodo_token": "t"})
    assert r.status_code == 201, r.text
    up = uploaded_zip(z["upload"])
    assert json.loads(up.read("repairs/patch.json"))["source_bundle"]["source_url"] == "https://example.org/deposit"
    assert not any(n.startswith("inputs/") for n in up.namelist())
    assert len([j for j in jobs.list_jobs(pkg) if j.type == "run"]) == runs


def test_the_pilot_action_accepts_a_patched_run_without_its_inputs(gh, confined, published):  # noqa: F811
    _, url = published("yes", record_id="10.5281/zenodo.1")
    rec = confined.post(url + "/pilots", json={"github_token": TOKEN, "exclude": ["inputs"]}).json()
    assert rec["status"] == "submitted", rec
    assert "is copied" in gh.run_action()[0]
    asset = next(a for a in gh.releases[REPO][0]["assets"] if a["name"].endswith(".zip"))
    z = zipfile.ZipFile(io.BytesIO(gh.blob(REPO, gh.releases[REPO][0]["tag_name"], asset["name"])))
    assert "repairs/patch.json" in z.namelist() and not any(n.startswith("inputs/") for n in z.namelist())


@respx.mock
def test_the_database_receives_the_patch(confined, published):
    import httpx
    mock_openalex()
    _, url = published("yes", source_url="https://example.org/deposit")
    upload = respx.post("http://db.test/api/uploads").mock(return_value=httpx.Response(201, json={
        "id": "u", "finish_url": "http://db.test/s", "status_url": "http://db.test/api/uploads/u", "expires": "2026-11-01T00:00:00Z"}))
    assert confined.post(url + "/submissions", json={}).status_code == 201 and upload.called
    body = upload.calls.last.request.content
    assert b"repairs/patch.json" in body and b"repairs/apply_patch.py" in body


@respx.mock
def test_an_original_code_zip_without_the_patch_is_stale(confined, published, tmp_path):
    import hashlib
    from reprocrowd.package import sha256_file
    mock_openalex()
    pkg, url = published("yes", source_url="https://example.org/deposit")
    path = pkg.path(pkg.load().reprocrowd.archive.path)
    old = tmp_path / "old.zip"
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(old, "w") as z:  # as made before the patch was archived
        manifest = json.loads(src.read("datapackage.json"))
        manifest["resources"] = [r for r in manifest["resources"] if not r["path"].startswith("repairs/")]
        raw = json.dumps(manifest).encode()
        z.writestr("datapackage.json", raw)
        for n in src.namelist():
            if n != "datapackage.json" and not n.startswith("repairs/"):
                z.writestr(n, src.read(n))
    shutil.copyfile(old, path)
    with pkg.edit() as m:
        m.reprocrowd.archive = m.reprocrowd.archive.model_copy(update={"sha256": sha256_file(path), "bytes": path.stat().st_size,
                                                                     "manifest_sha256": hashlib.sha256(raw).hexdigest()})
    problem(confined.post(url + "/deposits:preview", json={}), 409, "archive_stale")


@pytest.mark.parametrize("redistribution,status", [("restricted", 409), ("yes", 201)])
def test_a_repair_that_repeats_an_original_line_is_published_only_if_allowed(confined, pkg_a, tmp_path, redistribution, status):
    url, names = configure(confined, pkg_a, tmp_path, {"a.py": A}, targets=[target(42)],
                           mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"})],
                           entrypoints=[entry(path="a.py", runner="python_script")],
                           source_bundle={"source_url": "https://example.org/d", "license_info": {"redistribution_allowed": redistribution}})
    rep = confined, url + "/repairs", names, pkg_a
    moved = {"start_line": 3, "end_line": 3, "expected_lines": ["secret_model_value = 2"],
             "replacement_lines": ["secret_model_value = 2", "keep_this_context_line = 1"]}
    approve(confined, url, confined.post(url + "/repairs", json={"target_file": "inputs/proj/a.py", "category": "bugfix", "rationale": "moved",
                                                                 "edits": [moved]}))
    run_job(confined, pkg_a, url, runs=2)
    report(confined, url)
    r = confined.put(url + "/archive")
    assert r.status_code == status, r.text
    if status == 409:
        assert r.json()["code"] == "repair_patch_unavailable" and "P01" in r.json()["detail"]


def test_the_patch_is_checked_against_what_the_run_staged(confined, pkg_a, tmp_path):
    url = repaired(confined, pkg_a, tmp_path)
    from reprocrowd import jobs
    run = next(j for j in reversed(jobs.list_jobs(pkg_a)) if j.type == "run")
    patch = json.loads(zipfile.ZipFile(pkg_a.path(pkg_a.load().reprocrowd.archive.path)).read("repairs/patch.json"))
    assert {f["staged_path"]: f["result_sha256"] for f in patch["files"]}.items() <= run.result.staged_sha256.items()
    assert "data.csv" not in run.result.staged_sha256 and run.result.staged_sha256.keys() >= {"a.py", "lib/b.py"}
    path = pkg_a.path(f"jobs/{run.id}.json")
    record = json.loads(path.read_text())
    record["result"]["staged_sha256"]["lib/b.py"] = "sha256:" + "0" * 64  # as if the run had staged another file
    path.write_text(json.dumps(record))
    r = confined.put(url + "/archive")  # the job alone disagrees with the run's attempt record
    assert r.status_code == 409 and r.json()["code"] == "report_stale", r.json()
    attempt = pkg_a.path(run.result.attempt_file)
    a = json.loads(attempt.read_text())
    a["staged_sha256"] = record["result"]["staged_sha256"]
    attempt.write_text(json.dumps(a))
    r = confined.put(url + "/archive")
    assert r.status_code == 409 and r.json()["code"] == "repair_patch_unavailable" and "latest run staged" in r.json()["detail"]
