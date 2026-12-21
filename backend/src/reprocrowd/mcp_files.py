"""A package file server for coding agents (MCP over stdio), confined to one folder.

When the analysis must not run, the app disables the Codex shell and supplies these tools instead:

    python -I -m reprocrowd.mcp_files [ROOT]   # ROOT defaults to the working directory (the package)

-I (isolated mode) keeps the package folder off sys.path, so files the agent writes there are never imported.
Tools: list_files, read_file, search. By default all tools are read-only. --edit-master adds a writer for the configured master and dependency file or for Computational setup files.
No tool runs a command or leaves ROOT (paths are resolved, so
symlinks out of ROOT are refused). The messages are MCP's newline-delimited JSON-RPC 2.0.
"""
from __future__ import annotations

from collections import OrderedDict
import io
import json
import os
import re
import sys
from pathlib import Path

MAX_BYTES = 200_000        # per read_file reply; longer files are read in parts with offset/limit
MAX_SEARCH_BYTES = 5_000_000  # files larger than this are not searched
MAX_ENTRIES = 500
MAX_PDF_TEXT_BYTES = 8 * 1024**2
_PDF_CACHE_MAX = 8
_PDF_CACHE_MAX_BYTES = 32 * 1024**2
_PDF_CACHE: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
SKIP = {".git", ".reprocrowd", "__pycache__", "node_modules", ".venv"}

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
TOOLS = [
    {"name": "list_files", "annotations": READ_ONLY, "description": "List the files under a folder of the package (recursive, relative paths).",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "description": "folder relative to the package; default '.'"}}}},
    {"name": "read_file", "annotations": READ_ONLY,
     "description": "Read a text file of the package, optionally a range of lines (1-based offset, limit). A reply holds at most "
                    f"{MAX_BYTES} bytes; it says so when a file is longer, so read the rest with offset.",
     "inputSchema": {"type": "object", "required": ["path"], "properties": {
         "path": {"type": "string"}, "offset": {"type": "integer", "minimum": 1}, "limit": {"type": "integer", "minimum": 1}}}},
    {"name": "search", "annotations": READ_ONLY, "description": "Search the package's text files for a regular expression; returns path:line: text.",
     "inputSchema": {"type": "object", "required": ["pattern"], "properties": {
         "pattern": {"type": "string"}, "path": {"type": "string", "description": "folder relative to the package; default '.'"}}}},
]


COMPUTATIONAL = "original_code.json"
MASTER_FILES = {"analysis.R", "_targets.R", "analysis.py", "Snakefile"}
WRITE_TOOL = {
    "name": "write_script", "description": "Save a complete analysis script or dependency file. Replaces the file without executing it.",
    "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["path", "content"]},
}
PATCH_TOOL = {
    "name": "patch_script",
    "description": "Replace one exact text snippet in an editable script or dependency file without rewriting the whole file. old_text must match exactly once.",
    "inputSchema": {
        "type": "object",
        "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}},
        "required": ["path", "old_text", "new_text"],
    },
}


def _editable_path(root: Path, master: str, path: str, *, create_ports: bool = False) -> Path:
    deps = "install.R" if master.endswith(".R") else "requirements.txt"
    if master == COMPUTATIONAL:
        if path not in (COMPUTATIONAL, "repairs.json"):
            if not re.fullmatch(r"ports/[A-Za-z0-9_-][A-Za-z0-9_.-]*[.](?i:r|py)", path) or (root / "ports").resolve() != root / "ports":
                raise Refused("only setup files and translations under ports/ are editable")
            if create_ports:
                (root / "ports").mkdir(exist_ok=True)
    elif master not in MASTER_FILES or path not in (master, deps):
        raise Refused("only the master script and dependency file are editable")
    dest = root / path
    if dest.is_symlink() or (dest.exists() and (not dest.is_file() or dest.stat().st_nlink != 1)):
        raise Refused("expected a regular file without links")
    return dest


def write_script(root: Path, master: str, path: str, content: str) -> str:
    dest = _editable_path(root, master, path, create_ports=True)
    if not isinstance(content, str) or not content.strip() or len(content.encode()) > 2_000_000:
        raise Refused("expected a non-empty script up to 2 MB")
    from .package import atomic_write
    atomic_write(dest, content.encode("utf-8"))
    return f"Saved {path}"


def patch_script(root: Path, master: str, path: str, old_text: str, new_text: str) -> str:
    dest = _editable_path(root, master, path, create_ports=False)
    if not dest.is_file():
        raise Refused(f"{path!r} does not exist; use write_script to create it")
    if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
        raise Refused("expected non-empty old_text and string new_text")
    with dest.open("r", encoding="utf-8", newline="") as f:
        current = f.read()
    nl = "\r\n" if "\r\n" in current else "\n" if "\n" in current else "\r" if "\r" in current else "\n"
    old_norm = old_text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", nl)
    new_norm = new_text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", nl)
    if current.count(old_norm) > 0:
        match_old, match_new = old_norm, new_norm
    else:
        match_old, match_new = old_text, new_text
    count = current.count(match_old)
    if count == 0:
        raise Refused(f"old_text was not found in {path}")
    if count > 1:
        raise Refused(f"old_text matched {count} places in {path}; include more context so it matches once")
    updated = current.replace(match_old, match_new, 1)
    if not updated.strip() or len(updated.encode("utf-8")) > 2_000_000:
        raise Refused("expected a non-empty script up to 2 MB")
    from .package import atomic_write
    atomic_write(dest, updated.encode("utf-8"))
    return f"Patched {path}"


class Refused(Exception):
    pass


def inside(root: Path, rel: str | None) -> Path:
    target = (root / (rel or ".")).resolve()
    if not target.is_relative_to(root) or SKIP & set(target.relative_to(root).parts):
        raise Refused(f"{rel!r} is outside the package or in an excluded folder")
    return target


def files(root: Path, base: Path):
    """Regular files under base, sorted, skipping excluded folders without walking into them and symlinks out of root.
    Pipes, sockets and broken symlinks are left out: opening a pipe would block a search forever."""
    for folder, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP)
        for name in sorted(names):
            p = Path(folder) / name
            if p.resolve().is_relative_to(root) and p.is_file():
                yield p, p.relative_to(root).as_posix()


def _pdf_text(path: Path) -> bytes:
    """Extract PDF text in an isolated subprocess once and cache compact UTF-8 bytes by (resolved path, mtime_ns, size)."""
    st = path.stat()
    if st.st_size > 32 * 1024**2:
        raise Refused("PDF text extraction requires a file no larger than 32 MiB")
    if os.name != "posix":
        raise Refused("Direct PDF reading is disabled on this platform. Use the article text in extractions/ instead.")
    key = (str(path.resolve()), st.st_mtime_ns, st.st_size)
    if key in _PDF_CACHE:
        _PDF_CACHE.move_to_end(key)
        return _PDF_CACHE[key]
    import subprocess
    try:
        proc = subprocess.run([sys.executable, "-I", "-m", "reprocrowd.mcp_files", "--pdf", str(path)],
                              timeout=20, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Refused("PDF text extraction timed out") from None
    if proc.returncode:
        raise Refused("PDF could not be read within the extraction limits")
    data = proc.stdout
    if len(data) <= _PDF_CACHE_MAX_BYTES:
        _PDF_CACHE[key] = data
        _PDF_CACHE.move_to_end(key)
        total = sum(len(v) for v in _PDF_CACHE.values())
        while len(_PDF_CACHE) > _PDF_CACHE_MAX or total > _PDF_CACHE_MAX_BYTES:
            _, evicted = _PDF_CACHE.popitem(last=False)
            total -= len(evicted)
    return data


def read(path: Path, offset: int | None, limit: int | None) -> str:
    start = (offset or 1) - 1
    if path.suffix.lower() == ".pdf":
        with io.TextIOWrapper(io.BytesIO(_pdf_text(path)), encoding="utf-8", errors="replace", newline="\n") as f:
            return _bounded(f, start, limit)
    with path.open(encoding="utf-8", errors="replace") as f:
        return _bounded(f, start, limit)


def _pdf_lines(pages):
    for page in pages:
        # A page may end without a newline. Keep line offsets unambiguous.
        for line in page.extract_text().splitlines():
            yield line + "\n"


def _bounded(lines, start: int, limit: int | None) -> str:
    out, size = [], 0
    for n, line in enumerate(lines):
        if n < start:
            continue
        if limit is not None and n >= start + limit:
            return "".join(out)
        if size + len(line) > MAX_BYTES:
            out.append(f"\n[stopped at line {n} after {size} bytes; continue with offset={n + 1}]\n")
            return "".join(out)
        out.append(line)
        size += len(line)
    return "".join(out)


def call(root: Path, name: str, args: dict) -> str:
    if name == "list_files":
        found = [rel for _, rel in files(root, inside(root, args.get("path")))]
        more = f"\n… {len(found) - MAX_ENTRIES} more" if len(found) > MAX_ENTRIES else ""
        return "\n".join(found[:MAX_ENTRIES]) + more
    if name == "read_file":
        path = inside(root, args["path"])
        if not path.is_file():
            raise Refused(f"{args['path']!r} is not a file")
        return read(path, int(args["offset"]) if args.get("offset") else None, int(args["limit"]) if args.get("limit") else None)
    if name == "search":
        pattern = re.compile(args["pattern"])
        hits = []
        for p, rel in files(root, inside(root, args.get("path"))):
            try:
                if p.stat().st_size > MAX_SEARCH_BYTES:
                    continue
                with p.open(encoding="utf-8") as f:
                    for n, line in enumerate(f, 1):
                        if pattern.search(line):
                            hits.append(f"{rel}:{n}: {line.rstrip()[:300]}")
                            if len(hits) >= MAX_ENTRIES:
                                break
            except (UnicodeDecodeError, OSError):
                continue  # binary or unreadable
            if len(hits) >= MAX_ENTRIES:
                break
        return "\n".join(hits) or "no matches"
    raise Refused(f"unknown tool {name!r}")


def handle(root: Path, msg: dict, master: str = "") -> dict | None:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:  # a notification (e.g. notifications/initialized): no reply
        return None
    if method == "initialize":
        result = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "reprocrowd-files", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [*TOOLS, WRITE_TOOL, PATCH_TOOL] if master in MASTER_FILES | {COMPUTATIONAL} else TOOLS}
    elif method == "tools/call":
        params = msg.get("params") or {}
        try:
            args = params.get("arguments") or {}
            if master in MASTER_FILES | {COMPUTATIONAL} and params.get("name") == "write_script":
                text = write_script(root, master, args["path"], args["content"])
            elif master in MASTER_FILES | {COMPUTATIONAL} and params.get("name") == "patch_script":
                text = patch_script(root, master, args["path"], args["old_text"], args["new_text"])
            else:
                text = call(root, params.get("name", ""), args)
            result = {"content": [{"type": "text", "text": text}]}
        except Exception as e:  # any failure is a tool error for the agent, never the end of the server
            result = {"content": [{"type": "text", "text": f"refused: {e}" if isinstance(e, Refused) else f"error: {type(e).__name__}: {e}"}],
                      "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main() -> None:
    if len(sys.argv) in (3, 5) and sys.argv[1] == "--pdf":
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
        # Darwin rejects RLIMIT_AS. Cap decompression on both platforms.
        if sys.platform.startswith("linux"):
            resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
        from pypdf import PdfReader, filters
        filters.ZLIB_MAX_OUTPUT_LENGTH = 8 * 1024**2
        with Path(sys.argv[2]).open("rb") as source:
            lines = _pdf_lines(PdfReader(source).pages)
            if len(sys.argv) == 5:
                text = _bounded(lines, int(sys.argv[3]), int(sys.argv[4]) or None)
            else:
                out, size = [], 0
                for line in lines:
                    encoded_len = len(line.encode("utf-8"))
                    if size + encoded_len > MAX_PDF_TEXT_BYTES:
                        out.append(f"\n[PDF text capped at {MAX_PDF_TEXT_BYTES} bytes]\n")
                        break
                    out.append(line)
                    size += encoded_len
                text = "".join(out)
            sys.stdout.buffer.write(text.encode("utf-8"))
        return
    master = sys.argv[2] if len(sys.argv) == 3 and sys.argv[1] == "--edit-master" else ""
    root = Path(sys.argv[1] if len(sys.argv) > 1 and not master else ".").resolve()
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            if not isinstance(msg, dict):
                reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
            else:
                try:
                    reply = handle(root, msg, master)
                except Exception as e:  # a malformed request (e.g. non-object params) gets an error reply; the server keeps running
                    reply = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32602, "message": f"invalid params: {type(e).__name__}: {e}"}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
