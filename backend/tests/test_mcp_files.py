"""The read-only file server given to Codex in no-analysis mode: MCP over stdio, confined to the package."""
import json
import subprocess
import sys

from reprocrowd.mcp_files import handle


def call(root, name, **args):
    r = handle(root, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]
    return r["content"][0]["text"], r.get("isError", False)


def test_tools_are_read_only_and_confined(tmp_path):
    root = tmp_path / "pkg"
    (root / "inputs").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("SECRET-CONTENT")
    (root / "analysis.py").write_text("a\nb\nc\n")
    (root / "inputs" / "data.csv").write_text("group,rt\nA,1\n")
    (tmp_path / "outside.txt").write_text("PRIVATE-CONTENT")
    (root / "link.txt").symlink_to(tmp_path / "outside.txt")
    root = root.resolve()
    tools = handle(root, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    assert {t["name"] for t in tools} == {"list_files", "read_file", "search"}
    assert all(t["annotations"]["readOnlyHint"] and not t["annotations"]["destructiveHint"] for t in tools)
    listing, _ = call(root, "list_files")
    assert listing.splitlines() == ["analysis.py", "inputs/data.csv"]  # no .git, no symlink out of the package
    assert call(root, "read_file", path="analysis.py", offset=2, limit=1) == ("b\n", False)
    for path in ("../outside.txt", str(tmp_path / "outside.txt"), "link.txt", ".git/config"):
        text, error = call(root, "read_file", path=path)
        assert error and text.startswith("refused") and "PRIVATE-CONTENT" not in text and "SECRET-CONTENT" not in text
    assert call(root, "search", pattern="A,")[0] == "inputs/data.csv:2: A,1"
    assert call(root, "search", pattern="(")[1]  # a bad pattern is an error result, not a crash
    assert handle(root, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert handle(root, {"jsonrpc": "2.0", "id": 2, "method": "resources/list"})["error"]["code"] == -32601


def test_stdio_round_trip(tmp_path):
    (tmp_path / "x.txt").write_text("hello")
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_file", "arguments": {"path": "x.txt"}}}]
    (tmp_path / "json.py").write_text("raise SystemExit('package code ran in the server')")  # -I keeps it off sys.path
    out = subprocess.run([sys.executable, "-I", "-m", "reprocrowd.mcp_files"], cwd=tmp_path, capture_output=True, text=True, timeout=30,
                         input="".join(json.dumps(m) + "\n" for m in msgs)).stdout.splitlines()
    replies = [json.loads(line) for line in out]
    assert replies[0]["result"]["serverInfo"]["name"] == "reprocrowd-files" and len(replies) == 2
    assert replies[1]["result"]["content"][0]["text"] == "hello"


def test_bounded_reads_and_errors(tmp_path, monkeypatch):
    import reprocrowd.mcp_files as m
    root = tmp_path.resolve()
    monkeypatch.setattr(m, "MAX_BYTES", 30)
    (root / "long.txt").write_text("".join(f"line {i:02d}\n" for i in range(10)))  # 8 bytes per line
    first, _ = call(root, "read_file", path="long.txt")
    assert first.startswith("line 00\n") and "continue with offset=4" in first  # never silently truncated
    assert call(root, "read_file", path="long.txt", offset=4, limit=2)[0] == "line 03\nline 04\n"
    monkeypatch.setattr(m, "MAX_SEARCH_BYTES", 10)
    assert call(root, "search", pattern="line")[0] == "no matches"  # oversized files are not searched
    monkeypatch.setattr(m, "call", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    text, error = call(root, "list_files")
    assert error and "RuntimeError" in text  # any failure is a tool error, not the end of the server


def test_special_files_and_malformed_requests(tmp_path):
    import os
    root = tmp_path.resolve()
    (root / "a.txt").write_text("hello\n")
    (root / "dangling").symlink_to(root / "missing.txt")  # a broken link must not fail every search
    if hasattr(os, "mkfifo"):
        os.mkfifo(root / "pipe")  # opening a pipe would block the search forever
    assert call(root, "list_files")[0] == "a.txt"
    assert call(root, "search", pattern="hello") == ("a.txt:1: hello", False)
    msgs = ['{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": [1]}',  # non-object params
            '{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": "x"}', "null", "{",
            '{"jsonrpc": "2.0", "id": 3, "method": "ping"}']
    out = subprocess.run([sys.executable, "-I", "-m", "reprocrowd.mcp_files"], cwd=root, capture_output=True, text=True, timeout=30,
                         input="".join(m + "\n" for m in msgs)).stdout.splitlines()
    replies = [json.loads(line) for line in out]
    assert [(r["id"], r.get("error", {}).get("code")) for r in replies] == [(1, -32602), (2, None), (None, -32600), (None, -32700), (3, None)]
    assert replies[1]["result"]["isError"] and replies[4]["result"] == {}  # a tool error, then the server still answers


def test_edit_master_is_opt_in_and_confined(tmp_path):
    def write(path, master="analysis.R"):
        args = {"name": "write_script", "arguments": {"path": path, "content": "print(1)\n"}}
        return handle(tmp_path, {"method": "tools/call", "id": 1, "params": args}, master)["result"].get("isError", False)

    for path in ("original_code.json", "repairs.json", "ports/model.py", "ports/model.R", "ports/helper.r", "ports/script.PY", "ports/mixed.Py"):
        assert not write(path, "original_code.json")
    for path in ("inputs/source.py", "outputs/results.json", "ports/../source.py", "analysis.R", "ports/model.exe"):
        assert write(path, "original_code.json")
    assert write("analysis.R", "")
    assert not write("analysis.R") and not write("install.R")
    for name in ("analysis.R", "install.R"):
        assert (tmp_path / name).read_text() == "print(1)\n"
    for path in ("analysis.py", "../analysis.R", "inputs/analysis.R", ".git/config", "outputs/results.json"):
        assert write(path)
    outside = tmp_path / "other"
    outside.write_text("original")
    (tmp_path / "analysis.R").unlink()
    (tmp_path / "analysis.R").symlink_to(outside)
    assert write("analysis.R") and outside.read_text() == "original"


def test_pdf_reader_refuses_oversized_inputs(tmp_path):
    import pytest
    from reprocrowd.mcp_files import Refused, read

    pdf = tmp_path / "large.pdf"
    with pdf.open("wb") as stream:
        stream.truncate(33 * 1024**2)
    with pytest.raises(Refused, match="32 MiB"):
        read(pdf, 1, 1)

def test_pdf_pages_have_distinct_lines():
    from types import SimpleNamespace
    from reprocrowd.mcp_files import _pdf_lines

    pages = [SimpleNamespace(extract_text=lambda: "first"), SimpleNamespace(extract_text=lambda: "second\n")]
    assert list(_pdf_lines(pages)) == ["first\n", "second\n"]


def test_patch_script_edits_in_place_and_enforces_scope(tmp_path):
    tools = handle(tmp_path, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, "analysis.py")["result"]["tools"]
    assert {"write_script", "patch_script"} <= {t["name"] for t in tools}

    def patch(path, old_text, new_text, master="analysis.py"):
        args = {"name": "patch_script", "arguments": {"path": path, "old_text": old_text, "new_text": new_text}}
        r = handle(tmp_path, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": args}, master)["result"]
        return r["content"][0]["text"], r.get("isError", False)

    # Missing file is refused
    text, err = patch("analysis.py", "a", "b")
    assert err and "does not exist" in text

    (tmp_path / "analysis.py").write_text("x = 1\ny = 2\nz = 1\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("numpy\n", encoding="utf-8")
    # Exact single match succeeds
    text, err = patch("analysis.py", "y = 2", "y = 42")
    assert not err and text == "Patched analysis.py"
    assert (tmp_path / "analysis.py").read_text(encoding="utf-8") == "x = 1\ny = 42\nz = 1\n"
    # Dependency file is editable too
    text, err = patch("requirements.txt", "numpy", "numpy\npandas")
    assert not err and (tmp_path / "requirements.txt").read_text(encoding="utf-8") == "numpy\npandas\n"
    # Missing snippet and ambiguous multi-match are refused without modifying the file
    text, err = patch("analysis.py", "missing", "nope")
    assert err and "not found" in text
    text, err = patch("analysis.py", "= 1", "= 9")
    assert err and "matched 2 places" in text
    assert (tmp_path / "analysis.py").read_text(encoding="utf-8") == "x = 1\ny = 42\nz = 1\n"
    # Path outside scope is refused
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    text, err = patch("inputs/data.csv", "1,2", "3,4")
    assert err and "editable" in text
    # Disabled when master is empty
    text, err = patch("analysis.py", "y = 42", "y = 0", master="")
    assert err
    # Symlink refusal
    outside = tmp_path / "outside.py"
    outside.write_text("secret = 1\n", encoding="utf-8")
    (tmp_path / "analysis.py").unlink()
    (tmp_path / "analysis.py").symlink_to(outside)
    text, err = patch("analysis.py", "secret = 1", "secret = 2")
    assert err and outside.read_text(encoding="utf-8") == "secret = 1\n"


def test_pdf_pagination_caches_extraction_by_stat(tmp_path, monkeypatch):
    import os
    import pytest
    import reprocrowd.mcp_files as m

    if os.name != "posix":
        pytest.skip("PDF subprocess extraction is POSIX-only")

    m._PDF_CACHE.clear()
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    spawns = 0

    class FakeProc:
        returncode = 0
        stdout = "".join(f"page line {i}\n" for i in range(1, 11)).encode("utf-8")

    def fake_run(argv, **kwargs):
        nonlocal spawns
        spawns += 1
        assert argv[4:] == ["--pdf", str(pdf)]
        return FakeProc()

    monkeypatch.setattr("subprocess.run", fake_run)
    chunk1 = m.read(pdf, offset=1, limit=3)
    chunk2 = m.read(pdf, offset=4, limit=3)
    chunk3 = m.read(pdf, offset=7, limit=4)
    assert chunk1 == "page line 1\npage line 2\npage line 3\n"
    assert chunk2 == "page line 4\npage line 5\npage line 6\n"
    assert chunk3 == "page line 7\npage line 8\npage line 9\npage line 10\n"
    assert spawns == 1  # subsequent paginated chunks served from cache!

    # Modifying the file (size/mtime change) invalidates the cache key.
    pdf.write_bytes(b"%PDF-1.4 updated content")
    m.read(pdf, offset=1, limit=2)
    assert spawns == 2
    # Cache stores compact UTF-8 bytes rather than list[str] line objects.
    assert all(isinstance(v, bytes) for v in m._PDF_CACHE.values())


def test_patch_script_preserves_crlf_line_endings(tmp_path):
    script = tmp_path / "analysis.py"
    script.write_bytes(b"x = 1\r\ny = 2\r\nz = 3\r\n")

    def patch(old_text, new_text):
        args = {"name": "patch_script", "arguments": {"path": "analysis.py", "old_text": old_text, "new_text": new_text}}
        r = handle(tmp_path, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": args}, "analysis.py")["result"]
        return r["content"][0]["text"], r.get("isError", False)

    # Multi-line patch passed with LF newlines matches CRLF file and preserves CRLF everywhere.
    text, err = patch("x = 1\ny = 2", "x = 10\ny = 20")
    assert not err and text == "Patched analysis.py"
    assert script.read_bytes() == b"x = 10\r\ny = 20\r\nz = 3\r\n"

    # Single-line edit also preserves CRLF endings across the whole file.
    text, err = patch("z = 3", "z = 30")
    assert not err
    assert script.read_bytes() == b"x = 10\r\ny = 20\r\nz = 30\r\n"


def test_pdf_cache_enforces_total_byte_cap(tmp_path, monkeypatch):
    import os
    import pytest
    import reprocrowd.mcp_files as m

    if os.name != "posix":
        pytest.skip("PDF subprocess extraction is POSIX-only")

    m._PDF_CACHE.clear()
    monkeypatch.setattr(m, "_PDF_CACHE_MAX_BYTES", 200)
    monkeypatch.setattr(m, "_PDF_CACHE_MAX", 8)
    pdfs = []
    for i in range(3):
        p = tmp_path / f"p{i}.pdf"
        p.write_bytes(f"%PDF-1.4 #{i}".encode())
        pdfs.append(p)

    class FakeProc:
        returncode = 0
        stdout = (b"a" * 89 + b"\n")  # 90 bytes each -> at most 2 fit in 200 bytes

    monkeypatch.setattr("subprocess.run", lambda argv, **kw: FakeProc())
    for p in pdfs:
        m.read(p, offset=1, limit=1)
    assert len(m._PDF_CACHE) == 2
    assert sum(len(v) for v in m._PDF_CACHE.values()) <= 200

