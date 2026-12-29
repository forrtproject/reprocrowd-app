"""``rc``: command-line client of the ReproCrowd API (plus ``rc serve`` to run the service).

Every command is one HTTP request; output is the JSON response. Errors (RFC 9457 problem details) are
printed to stderr with exit code 1. Server: --url / $REPROCROWD_URL (default http://127.0.0.1:8770/v1);
token: --token / $REPROCROWD_TOKEN.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
import json
import os
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Optional

import httpx
import typer
import typer.core
from pydantic import ValidationError

from . import API_VERSION, __version__
from .providers import model_label
from .vetted_models import label as vetting_label
from .writer import HEADER as FRONT_END

app = typer.Typer(help="Client of the ReproCrowd API. Every command is one HTTP request and prints the JSON response; "
                  "errors go to stderr with exit code 1. Start the service with `rc serve`.",
                  no_args_is_help=True, pretty_exceptions_enable=False)
_state: dict[str, Any] = {}

LLM_TIMEOUT = None  # LLM calls can take many minutes; the service enforces the profile timeout


@app.callback()
def _main(
    url: str = typer.Option(os.environ.get("REPROCROWD_URL", "http://127.0.0.1:8770/v1"), help="API base URL ($REPROCROWD_URL)"),
    token: Optional[str] = typer.Option(os.environ.get("REPROCROWD_TOKEN"), help="bearer token ($REPROCROWD_TOKEN)"),
):
    _state["url"], _state["token"] = url.rstrip("/"), token


def call(method: str, path: str, body: Any = None, params: dict | None = None, timeout: float | None = 60, raw: bool = False,
         upload: Path | None = None) -> Any:
    """One request. With ``upload``, the file is sent as multipart/form-data and ``body`` as its form fields."""
    headers = {FRONT_END: f"rc/{__version__}"}
    if _state.get("token"):
        headers["Authorization"] = f"Bearer {_state['token']}"
    if method == "PATCH":
        headers["Content-Type"] = "application/merge-patch+json"
    try:
        if upload is not None:
            fields = {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in (body or {}).items() if v is not None}
            with upload.open("rb") as f:
                r = httpx.request(method, _state["url"] + path, data=fields, files={"file": (upload.name, f)}, params=params, headers=headers, timeout=timeout)
        else:
            r = httpx.request(method, _state["url"] + path, json=body, params=params, headers=headers, timeout=timeout)
    except httpx.HTTPError as e:
        raise _unreachable(e) from None
    _check_response(r)
    if r.status_code == 204:
        return None
    return r.text if raw else r.json()


def _unreachable(error: httpx.HTTPError) -> typer.Exit:
    typer.echo(f"cannot reach {_state['url']}: {error} (is `rc serve` running?)", err=True)
    return typer.Exit(2)


class ProblemExit(typer.Exit):
    """Exit code 1 after an error response, keeping its problem details for commands that carry on (rc paper run)."""

    def __init__(self, problem: dict[str, Any]):
        super().__init__(1)
        self.problem = problem


def _check_api(response: httpx.Response) -> None:
    """Stop if the service speaks another version of the API."""
    theirs = response.headers.get("X-API-Version", str(API_VERSION))  # an earlier service doesn't say
    if theirs != str(API_VERSION):
        typer.echo(f"The service at {_state['url']} has API version {theirs}, this rc needs {API_VERSION}. Use the rc of the service's "
                   "ReproCrowd version, or update the older of the two.", err=True)
        raise typer.Exit(2)


def _check_response(response: httpx.Response) -> None:
    _check_api(response)
    if response.is_success:
        return
    response.read()
    try:
        p = response.json()
        typer.echo(f"error {p.get('status')} {p.get('code')}: {p.get('detail')}", err=True)
        extra = {k: v for k, v in p.items() if k not in {"type", "title", "status", "detail", "instance", "code", "request_id"}}
        if extra:
            typer.echo(json.dumps(extra, indent=2, ensure_ascii=False), err=True)
        if p.get("code") in ("extraction_in_use", "ai_settings_in_use"):
            typer.echo("To change it anyway, repeat the command with --breaking.", err=True)
    except ValueError:
        typer.echo(f"error {response.status_code}: {response.text}", err=True)
        p = {"status": response.status_code, "detail": response.text}
    raise ProblemExit(p if isinstance(p, dict) else {"status": response.status_code, "detail": str(p)})


def out(data: Any) -> None:
    if data is None:
        return
    typer.echo(data if isinstance(data, str) else json.dumps(data, indent=2, ensure_ascii=False))


def abspath(p: str) -> str:
    return str(Path(p).expanduser().resolve())


def parse_value(v: str) -> Any:
    try:
        return json.loads(v)
    except ValueError:
        return v


# Printed numbers are sent as typed: JSON parsing "0.1700" would drop the trailing zeroes the server needs.
PRINTED_KEYS = {"expected", "printed"}


def key_values(pairs: list[str]) -> dict[str, Any]:
    outd = {}
    for kv in pairs:
        if "=" not in kv:
            raise typer.BadParameter(f"expected key=value, got {kv!r}")
        k, v = kv.split("=", 1)
        value = parse_value(v)
        outd[k] = v.strip() if k in PRINTED_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool) else value
    return outd


def read_text(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    return sys.stdin.read() if str(path) == "-" else path.read_text(encoding="utf-8")


# ---------- service ----------


@app.command()
def serve(host: Optional[str] = None, port: Optional[int] = None, reload: bool = False):
    """Run the API service (docs at /docs and /redoc)."""
    try:
        import fastapi  # noqa: F401
        import multipart  # noqa: F401
        import uvicorn
    except ImportError as e:
        typer.echo(f"rc serve needs packages that aren't installed ({e.name}). Install them with: pip install \"reprocrowd[server]\"", err=True)
        raise typer.Exit(1)

    from . import sandbox
    from .config import config_path, settings
    from .errors import pydantic_errors

    try:
        cfg = settings()
    except (ValueError, OSError) as e:  # pydantic's and tomllib's errors are ValueErrors
        why = "; ".join(pydantic_errors(e)) if isinstance(e, ValidationError) else str(e)
        typer.echo(f"The configuration in {config_path()} isn't valid: {why}", err=True)
        raise typer.Exit(1)
    sandbox.contain_service()  # Windows: the Desktop app's stop ends the service abruptly; its children end with it
    # On stop, requests still running (a PDF conversion, a job's event stream) get 2 s; then the shutdown hook stops
    # conversions and jobs, within the 10 s the Desktop app waits before killing the service.
    uvicorn.run("reprocrowd.api.app:app", host=host or cfg.host, port=port or cfg.port, reload=reload, timeout_graceful_shutdown=2)


@app.command()
def profiles():
    """Configured LLM profiles."""
    out(call("GET", "/llm-profiles"))


@app.command()
def validate(pkg: str):
    """Validate a whole package (integrity, schemas, references)."""
    report = call("GET", f"/packages/{pkg}/validation")
    out(report)
    raise typer.Exit(0 if report["valid"] else 1)


# ---------- AI settings ----------

ai = typer.Typer(help="The AI settings of a reproduction: one set for a paper and all its checks. They follow the service's defaults until something "
                      "runs, which fixes them.", no_args_is_help=True)
app.add_typer(ai, name="ai")
_TASK = typer.Argument(..., help="extraction, coding, interpretation or descriptive")


@ai.command("show")
def ai_show(pkg: str):
    """The profile, model and effort of each task, what was made with them, and what is out of date because they changed since."""
    out(call("GET", f"/packages/{pkg}/ai-settings"))


@ai.command("set")
def ai_set(pkg: str, task: str = _TASK, profile: Optional[str] = typer.Option(None, help="rc agents lists them for coding, rc profiles for the other tasks"),
           model: Optional[str] = typer.Option(None, help="override the profile's model"),
           breaking: bool = typer.Option(False, "--breaking", help="also when that puts results out of date")):
    """Choose the profile, the model or both for one task. Work under way keeps the settings it started with."""
    if not profile and not model:
        raise typer.BadParameter("name a --profile, a --model or both; rc ai reset takes the default")
    out(call("PATCH", f"/packages/{pkg}/ai-settings", {"tasks": {task: {"profile": profile, "model": model}}}, params=_meant(breaking)))


@ai.command("reset")
def ai_reset(pkg: str, task: str = _TASK, breaking: bool = typer.Option(False, "--breaking", help="also when that puts results out of date")):
    """Take the service's default for one task."""
    out(call("PATCH", f"/packages/{pkg}/ai-settings", {"tasks": {task: None}}, params=_meant(breaking)))


# ---------- packages ----------

package = typer.Typer(help="Create, list and inspect packages.", no_args_is_help=True)
app.add_typer(package, name="package")


@package.command("create")
def package_create(path: str, id: Optional[str] = typer.Option(None, "--id", help="DOI, OpenAlex W…, pmid:…, pmcid:…"),
                   fetch: bool = typer.Option(False, help="query OpenAlex now"), adopt: bool = typer.Option(False, help="register an existing package"),
                   track: Optional[str] = typer.Option(None, help="recreation (default) or original_code; an adopted package keeps its own"),
                   no_track: bool = typer.Option(False, "--no-track", help="neither track: to extract from the paper alone (rc extraction run)"),
                   starts_over: Optional[str] = typer.Option(None, "--starts-over", help="an earlier reproduction of the same paper (package id), recorded as related")):
    if track not in (None, "recreation", "original_code"):
        raise typer.BadParameter("track must be recreation or original_code")
    if no_track and (track or adopt):
        raise typer.BadParameter("--no-track can't be combined with --track or --adopt")
    body = {"path": abspath(path), "identifier": id, "fetch_metadata": fetch, "adopt": adopt}
    out(call("POST", "/packages", body | ({"track": track} if track or no_track else {}) | ({"starts_over": starts_over} if starts_over is not None else {})))


@package.command("list")
def package_list():
    out(call("GET", "/packages"))


@package.command("show")
def package_show(pkg: str, manifest: bool = typer.Option(False, help="print datapackage.json")):
    out(call("GET", f"/packages/{pkg}" + ("/manifest" if manifest else "")))


@package.command("rm")
def package_rm(pkg: str):
    """Unregister (files stay)."""
    out(call("DELETE", f"/packages/{pkg}"))


# ---------- metadata ----------

meta = typer.Typer(help="OpenAlex metadata.", no_args_is_help=True)
app.add_typer(meta, name="metadata")


@meta.command("fetch")
def metadata_fetch(pkg: str, id: Optional[str] = typer.Option(None, "--id"), overwrite: bool = typer.Option(False, help="replace existing metadata")):
    out(call("PUT" if overwrite else "POST", f"/packages/{pkg}/metadata", {"identifier": id}))


@meta.command("show")
def metadata_show(pkg: str):
    out(call("GET", f"/packages/{pkg}/metadata"))


@meta.command("search")
def metadata_search(title: str = typer.Option(..., "--title", help="sent to OpenAlex"),
                    year: Optional[int] = typer.Option(None, "--year", help="sent to OpenAlex"),
                    author: Optional[str] = typer.Option(None, "--author", help="not sent; only ranks the results")):
    """Look for a paper's DOI by its title (only the title and year are sent to OpenAlex). Use one with `metadata fetch --id DOI --overwrite`."""
    out(call("POST", "/works:search", {"title": title, "year": year, "author": author}))


sharing_cli = typer.Typer(help="Publishing a reproduction made from your own copy of the paper (a local file).", no_args_is_help=True)
app.add_typer(sharing_cli, name="sharing")


@sharing_cli.command("show")
def sharing_show(pkg: str):
    """Whether publishing needs a declaration, the file's check against its DOI, and the declaration."""
    out(call("GET", f"/packages/{pkg}/paper-sharing"))


@sharing_cli.command("declare")
def sharing_declare(pkg: str,
                    permission: bool = typer.Option(False, "--permission", help="I have permission to share this reproduction's results"),
                    confirm_mismatch: bool = typer.Option(False, "--confirm-mismatch", help="the file is the DOI's paper although the check disagrees"),
                    title: Optional[str] = typer.Option(None, "--title", help="no DOI: the paper's title"),
                    version: Optional[str] = typer.Option(None, "--version", help="which version of the paper the file is (e.g. accepted manuscript)"),
                    author: Optional[list[str]] = typer.Option(None, "--author", help="no DOI: an author (repeatable)"),
                    year: Optional[int] = typer.Option(None, "--year"), venue: Optional[str] = typer.Option(None, "--venue"),
                    url: Optional[str] = typer.Option(None, "--url", help="no DOI: where the paper is available")):
    """Declare that the reproduction's results may be shared (not the paper file, which is never uploaded)."""
    source = {"title": title, "version": version, "authors": author or [], "year": year, "venue": venue, "url": url} if any((title, author, year, venue, url)) else None
    out(call("PUT", f"/packages/{pkg}/paper-sharing", {"results_permission": permission, "mismatch_confirmed": confirm_mismatch, "source": source,
                                                       **({"version": version} if version and source is None else {})}))


@sharing_cli.command("withdraw")
def sharing_withdraw(pkg: str):
    call("DELETE", f"/packages/{pkg}/paper-sharing")


# ---------- full texts ----------

ft = typer.Typer(help="Full-text files.", no_args_is_help=True)
DOCUMENT_ROLE_HELP = "what the document is: article, supplement, codebook, preregistration or other"
app.add_typer(ft, name="fulltext")


@ft.command("add")
def fulltext_add(pkg: str, file: str, name: Optional[str] = None,
                 upload: bool = typer.Option(False, "--upload", help="send the file's content (for a service on another machine)"),
                 role: Optional[str] = typer.Option(None, "--role", help=DOCUMENT_ROLE_HELP)):
    """Add a PDF / TEI / JATS / Docling JSON file (integrity-checked)."""
    if upload:
        out(call("POST", f"/packages/{pkg}/fulltexts", {"name": name, "document_role": role}, upload=Path(file), timeout=None))
    else:
        out(call("POST", f"/packages/{pkg}/fulltexts", {"path": abspath(file), "name": name, "document_role": role}))


@ft.command("candidates")
def fulltext_candidates(pkg: str):
    """Download candidates found through OpenAlex."""
    out(call("GET", f"/packages/{pkg}/fulltexts/candidates"))


@ft.command("fetch")
def fulltext_fetch(pkg: str, candidate: str, name: Optional[str] = None,
                   role: Optional[str] = typer.Option(None, "--role", help=DOCUMENT_ROLE_HELP)):
    out(call("POST", f"/packages/{pkg}/fulltexts", {"candidate": candidate, "name": name, "document_role": role}, timeout=600))


@ft.command("convert")
def fulltext_convert(pkg: str, source: str, converter: str = typer.Option(..., help="grobid (→ TEI) or docling (→ Docling JSON)"), name: Optional[str] = None,
                     role: Optional[str] = typer.Option(None, "--role", help=DOCUMENT_ROLE_HELP + "; default: the source's")):
    """Convert a PDF full text with a converter configured in the service."""
    out(call("POST", f"/packages/{pkg}/fulltexts", {"source": source, "converter": converter, "name": name, "document_role": role}, timeout=None))


@ft.command("role")
def fulltext_role(pkg: str, name: str, role: str = typer.Argument(..., help=DOCUMENT_ROLE_HELP + ", or none to clear it")):
    """Say what a full text is (its conversions follow)."""
    out(call("PATCH", f"/packages/{pkg}/fulltexts/{name}", {"document_role": None if role == "none" else role}))


@app.command()
def converters():
    """PDF converters and whether the service has them configured."""
    out(call("GET", "/converters"))


@ft.command("list")
def fulltext_list(pkg: str):
    out(call("GET", f"/packages/{pkg}/fulltexts"))


@ft.command("rm")
def fulltext_rm(pkg: str, name: str):
    out(call("DELETE", f"/packages/{pkg}/fulltexts/{name}"))


# ---------- extractions ----------

ex = typer.Typer(help="Extractions in the common document schema.", no_args_is_help=True)
app.add_typer(ex, name="extract")


@ex.command("parse")
def extract_parse(pkg: str, fulltext: str, name: Optional[str] = None, replace: bool = typer.Option(False, help="replace an existing extraction")):
    body = {"method": "parse", "fulltext": fulltext}
    if replace:
        target = name or "ex-" + fulltext.removeprefix("ft-")
        out(call("PUT", f"/packages/{pkg}/extractions/{target}", body))
    else:
        out(call("POST", f"/packages/{pkg}/extractions", body | {"name": name}))


@ex.command("reconcile")
def extract_reconcile(pkg: str, sources: list[str], prompt_file: Optional[Path] = typer.Option(None, help="custom prompt template ('-' = stdin)"),
                      instructions: str = "", profile: Optional[str] = None, name: Optional[str] = None,
                      replace: bool = typer.Option(False, help="replace the extraction --name")):
    """Merge full texts with an LLM into one validated document."""
    body = {"method": "reconcile", "sources": sources, "prompt": read_text(prompt_file), "instructions": instructions, "profile": profile}
    if replace:
        if not name:
            raise typer.BadParameter("--replace needs --name")
        out(call("PUT", f"/packages/{pkg}/extractions/{name}", body, timeout=LLM_TIMEOUT))
    else:
        out(call("POST", f"/packages/{pkg}/extractions", body | {"name": name}, timeout=LLM_TIMEOUT))


@ex.command("list")
def extract_list(pkg: str):
    out(call("GET", f"/packages/{pkg}/extractions"))


@ex.command("show")
def extract_show(pkg: str, name: str, outline: bool = typer.Option(False, help="readable text with ids")):
    out(call("GET", f"/packages/{pkg}/extractions/{name}", params={"view": "outline" if outline else "document"}, raw=outline))


@ex.command("rm")
def extract_rm(pkg: str, name: str):
    out(call("DELETE", f"/packages/{pkg}/extractions/{name}"))


# ---------- inputs ----------

inp = typer.Typer(help="Input files (data / code / other).", no_args_is_help=True)
app.add_typer(inp, name="input")


@inp.command("add")
def input_add(pkg: str, file: str, role: Optional[str] = typer.Option(None, help="data, code or other (default: guessed)"),
              note: str = "", unpack: bool = typer.Option(True, help="unpack zip archives"),
              upload: bool = typer.Option(False, "--upload", help="send the file's content (for a service on another machine)")):
    """Add an input file, zip archive or directory (directories: not with --upload)."""
    body = {"role": role, "note": note, "unpack": unpack}
    if upload:
        out(call("POST", f"/packages/{pkg}/inputs", body, upload=Path(file), timeout=None))
    else:
        out(call("POST", f"/packages/{pkg}/inputs", body | {"path": abspath(file)}))


@inp.command("list")
def input_list(pkg: str):
    out(call("GET", f"/packages/{pkg}/inputs"))


@inp.command("edit")
def input_edit(pkg: str, name: str, role: Optional[str] = None, note: Optional[str] = None, used: Optional[bool] = typer.Option(None, "--used/--unused")):
    body = {k: v for k, v in {"role": role, "note": note, "used": used}.items() if v is not None}
    out(call("PATCH", f"/packages/{pkg}/inputs/{name}", body))


@inp.command("rm")
def input_rm(pkg: str, name: Optional[str] = typer.Argument(None),
             all_: bool = typer.Option(False, "--all", help="delete every input"),
             unused: bool = typer.Option(False, "--unused", help="delete the inputs marked unused (and archives with no used member)")):
    """Delete an input (an archive with its members), or several with --all / --unused (all or nothing)."""
    if sum((name is not None, all_, unused)) != 1:
        raise typer.BadParameter("give a NAME, --all or --unused")
    if name is not None:
        out(call("DELETE", f"/packages/{pkg}/inputs/{name}"))
    else:
        out(call("POST", f"/packages/{pkg}/inputs:delete", {"which": "all" if all_ else "unused"}))


# ---------- targets and actions ----------

_BREAKING_HELP = "change the paper's extraction although checks use it, which puts them out of date (rc extraction shared PKG lists them)"
_BREAKING = typer.Option(False, "--breaking", help=_BREAKING_HELP)
_AI_BREAKING = typer.Option(False, "--breaking", help="change the AI settings although results were made with them, which puts those out of date (rc ai show PKG lists them)")


def _meant(breaking: bool) -> dict[str, bool] | None:
    """The query of a request that may put checks out of date."""
    return {"breaking": True} if breaking else None



def curation_commands(kind: str) -> typer.Typer:
    noun = kind[:-1]
    breaking_ = typer.Option(False, "--breaking", help=_BREAKING_HELP, hidden=kind != "targets")
    runs_breaking = breaking_ if kind == "targets" else _AI_BREAKING
    t = typer.Typer(help=f"{kind.capitalize()}: manual, LLM-extracted, editable without losing the LLM version.", no_args_is_help=True)

    @t.command("list", help=f"Effective {kind} (manual + enabled LLM entries with edits), or the raw stored file.")
    def list_(pkg: str, raw: bool = typer.Option(False, help=f"the stored {kind}.json"), all: bool = typer.Option(False, "--all", help="include disabled")):
        out(call("GET", f"/packages/{pkg}/{kind}", params={"view": "raw" if raw else "effective", "include_disabled": all}))

    @t.command("show", help=f"One {noun} with its origin.")
    def show(pkg: str, item_id: str):
        out(call("GET", f"/packages/{pkg}/{kind}/{item_id}"))

    @t.command("verbatim", help="List fields with unverified copied wording.")
    def verbatim(pkg: str):
        out(call("GET", f"/packages/{pkg}/{kind}/verbatim"))

    if kind == "targets":
        @t.command("edit-bundle", help="Edit a finding's description, kind, measure or method.")
        def edit_bundle(pkg: str, bundle_id: str, set_: list[str] = typer.Option(..., "--set", help="field=value (JSON-parsed), repeatable"),
                        breaking: bool = breaking_):
            out(call("PATCH", f"/packages/{pkg}/target-bundles/{bundle_id}", key_values(set_), params=_meant(breaking)))

    @t.command("add", help=f"Add a {noun} by hand: --json body and/or --field/--ref options.")
    def add(pkg: str, json_file: Optional[Path] = typer.Option(None, "--json", help="full body as JSON ('-' = stdin)"),
            field: list[str] = typer.Option([], "--field", "-f", help="key=value (value parsed as JSON if possible)"),
            ref: list[str] = typer.Option([], "--ref", help="EXTRACTION:ID, repeatable"),
            unreferenced: bool = typer.Option(False, help="no refs; requires --note"), note: Optional[str] = None,
            breaking: bool = breaking_):
        body = json.loads(read_text(json_file)) if json_file else {}
        body |= key_values(field)
        if ref:
            body["refs"] = [dict(zip(("extraction", "id"), r.split(":", 1))) for r in ref]
        if unreferenced:
            body["unreferenced"] = True
        if note is not None:
            body["note"] = note
        out(call("POST", f"/packages/{pkg}/{kind}", body, params=_meant(breaking)))

    @t.command("generate", help=f"Extract {kind} with an LLM (the default recipe unless --recipe; its prompt unless --prompt-file).")
    def generate(pkg: str, extraction: str, section: list[str] = typer.Option([], help="section id, repeatable"),
                 item: list[str] = typer.Option([], help="sentence/figure/table id, repeatable"), instructions: str = "",
                 prompt_file: Optional[Path] = typer.Option(None, help="custom prompt template ('-' = stdin)"), profile: Optional[str] = None,
                 recipe: Optional[str] = typer.Option(None, help=f"a registered recipe, e.g. {'targets/inland-slate-thistle' if kind == 'targets' else 'actions/mossy-lantern'}"),
                 breaking: bool = runs_breaking):
        body = {"extraction": extraction, "scope": {"sections": section, "items": item}, "instructions": instructions,
                "prompt": read_text(prompt_file), "profile": profile} | ({"recipe": recipe} if recipe is not None else {})
        out(call("POST", f"/packages/{pkg}/{kind}/runs", body, params=_meant(breaking), timeout=LLM_TIMEOUT))

    @t.command("edit", help="Change fields (LLM entries keep their original; restore undoes) or disable/enable.")
    def edit(pkg: str, item_id: str, set_: list[str] = typer.Option([], "--set", help="field=value (JSON-parsed), repeatable"),
             disabled: Optional[bool] = typer.Option(None, "--disable/--enable", help="LLM entries only"),
             reason: Optional[str] = typer.Option(None, help="with --disable: why it is left out (shown in the report)"),
             breaking: bool = breaking_):
        body = key_values(set_)
        if reason is not None and disabled is False:
            raise typer.BadParameter("--reason goes with --disable")
        if disabled is not None:
            body["disabled"] = disabled
        if reason is not None:
            body["disabled_reason"] = reason
        out(call("PATCH", f"/packages/{pkg}/{kind}/{item_id}", body, params=_meant(breaking)))

    @t.command("restore")
    def restore(pkg: str, item_id: str, breaking: bool = breaking_):
        """Drop your edits of an LLM entry and re-enable it."""
        out(call("DELETE", f"/packages/{pkg}/{kind}/{item_id}/edit", params=_meant(breaking)))

    @t.command("rm")
    def rm(pkg: str, item_id: str, breaking: bool = breaking_):
        """Delete a manual item (LLM entries are disabled instead)."""
        out(call("DELETE", f"/packages/{pkg}/{kind}/{item_id}", params=_meant(breaking)))

    @t.command("runs")
    def runs(pkg: str, run: Optional[str] = typer.Argument(None), disabled: Optional[bool] = typer.Option(None, "--disable/--enable"),
             reason: Optional[str] = typer.Option(None, help="with --disable: why the run is left out (shown in the report)"),
             breaking: bool = breaking_):
        """List LLM runs, show one, or enable/disable a whole run."""
        if reason is not None and not (run and disabled):
            raise typer.BadParameter("--reason needs a RUN and --disable")
        if run and disabled is not None:
            out(call("PATCH", f"/packages/{pkg}/{kind}/runs/{run}", {"disabled": disabled, "disabled_reason": reason}, params=_meant(breaking)))
        else:
            out(call("GET", f"/packages/{pkg}/{kind}/runs" + (f"/{run}" if run else "")))

    return t


app.add_typer(curation_commands("targets"), name="target")
app.add_typer(curation_commands("actions"), name="action")

sr = typer.Typer(help="Which printed numbers report the same result, in the text and in tables. Name them by key: T001, 'T006[3,1]' for a table "
                      "cell (row and column counted from 0), 'T006[3,1]#1' for the second number in it. Quote keys with brackets.", no_args_is_help=True)
app.add_typer(sr, name="same-results")
_OTHERS = typer.Option([], "--from", help="only separate the keys from this number, repeatable")


def _decide(pkg: str, action: str, keys: list[str], others: list[str], breaking: bool) -> None:
    out(call("POST", f"/packages/{pkg}/same-results/decisions", {"action": action, "members": keys, "others": others}, params=_meant(breaking)))


@sr.command("show")
def same_results_show(pkg: str):
    """The linked and uncertain numbers, and whether their values agree."""
    out(call("GET", f"/packages/{pkg}/same-results"))


@sr.command("find")
def same_results_find(pkg: str, profile: Optional[str] = typer.Option(None, help="LLM profile"),
                      model: Optional[str] = typer.Option(None, help="override the profile's model"),
                      breaking: bool = _BREAKING):
    """Ask a model, with every value hidden from it. Keeps what you linked or separated."""
    out(call("POST", f"/packages/{pkg}/same-results", {"llm_profile": profile, "llm_model": model}, params=_meant(breaking), timeout=LLM_TIMEOUT))


@sr.command("link")
def same_results_link(pkg: str, keys: list[str], breaking: bool = _BREAKING):
    """These numbers all report the same result."""
    _decide(pkg, "same", keys, [], breaking)


@sr.command("separate")
def same_results_separate(pkg: str, keys: list[str], others: list[str] = _OTHERS, breaking: bool = _BREAKING):
    """These numbers report different results."""
    _decide(pkg, "different", keys, others, breaking)


@sr.command("undo")
def same_results_undo(pkg: str, keys: list[str], others: list[str] = _OTHERS, breaking: bool = _BREAKING):
    """Forget what you decided between these numbers; the last search counts again."""
    _decide(pkg, "undo", keys, others, breaking)


mc = typer.Typer(help="The paper's main claims, quoted, and the estimates that directly support each. Name sentences as EXTRACTION#ID "
                      "(ex-paper#sec1.p1.s2) and estimates by key: T001, 'T006[3,1]' for a table cell (row and column counted from 0).", no_args_is_help=True)
app.add_typer(mc, name="main-claims")
_DIRECT = typer.Option([], "--direct", help="an estimate that the claim asserts, repeatable")
_CONTEXT = typer.Option([], "--context", help="a related result that the claim doesn't assert, repeatable")
_NOT_EXTRACTED = typer.Option([], "--not-extracted", help="where the paper reports a direct estimate that isn't a target, repeatable")


def _passage(text: str) -> dict[str, str]:
    extraction, sep, item = text.partition("#")
    if not sep:
        raise typer.BadParameter(f"{text}: name a passage as EXTRACTION#ID, such as ex-paper#sec1.p1.s2")
    return {"extraction": extraction, "id": item}


def _claim(quotes: list[str], direct: list[str], context: list[str], not_extracted: list[str]) -> dict[str, Any]:
    return {"quotes": [_passage(q) for q in quotes], "direct": direct, "context": context, "not_extracted": [_passage(p) for p in not_extracted]}


@mc.command("show")
def main_claims_show(pkg: str):
    """The claims, what supports them, and what you removed."""
    out(call("GET", f"/packages/{pkg}/main-claims"))


@mc.command("find")
def main_claims_find(pkg: str, profile: Optional[str] = typer.Option(None, help="LLM profile"),
                     model: Optional[str] = typer.Option(None, help="override the profile's model"),
                     breaking: bool = _BREAKING):
    """Ask a model. Keeps what you added, corrected or removed."""
    out(call("POST", f"/packages/{pkg}/main-claims", {"llm_profile": profile, "llm_model": model}, params=_meant(breaking), timeout=LLM_TIMEOUT))


@mc.command("add")
def main_claims_add(pkg: str, quotes: list[str], direct: list[str] = _DIRECT, context: list[str] = _CONTEXT, not_extracted: list[str] = _NOT_EXTRACTED,
                    breaking: bool = _BREAKING):
    """Add a claim that these sentences state."""
    out(call("POST", f"/packages/{pkg}/main-claims/items", _claim(quotes, direct, context, not_extracted), params=_meant(breaking)))


@mc.command("correct")
def main_claims_correct(pkg: str, claim: str, quotes: list[str], direct: list[str] = _DIRECT, context: list[str] = _CONTEXT,
                        not_extracted: list[str] = _NOT_EXTRACTED, breaking: bool = _BREAKING):
    """Replace a claim's sentences and links."""
    out(call("PUT", f"/packages/{pkg}/main-claims/items/{claim}", _claim(quotes, direct, context, not_extracted), params=_meant(breaking)))


@mc.command("remove")
def main_claims_remove(pkg: str, claim: str, breaking: bool = _BREAKING):
    """This isn't a main claim."""
    out(call("POST", f"/packages/{pkg}/main-claims/items/{claim}/remove", params=_meant(breaking)))


@mc.command("restore")
def main_claims_restore(pkg: str, claim: str, breaking: bool = _BREAKING):
    """Undo a correction or a removal."""
    out(call("POST", f"/packages/{pkg}/main-claims/items/{claim}/restore", params=_meant(breaking)))


sts = typer.Typer(help="How well the paper specifies each analysis step. A setting is a decision that can change a number: unambiguous (the paper "
                       "states it), unspecified, or assumed (somebody chose a value).", no_args_is_help=True)
app.add_typer(sts, name="step-settings")


@sts.command("show")
def step_settings_show(pkg: str):
    """The settings of each step, and what the current code assumes."""
    out(call("GET", f"/packages/{pkg}/step-settings"))


@sts.command("find")
def step_settings_find(pkg: str, profile: Optional[str] = typer.Option(None, help="LLM profile"),
                       model: Optional[str] = typer.Option(None, help="override the profile's model"), breaking: bool = _AI_BREAKING):
    """Ask a model, with the paper's results hidden from it. Keeps what you decided."""
    out(call("POST", f"/packages/{pkg}/step-settings", {"llm_profile": profile, "llm_model": model}, params=_meant(breaking), timeout=LLM_TIMEOUT))


@sts.command("add")
def step_settings_add(pkg: str, question: str, step: list[str] = typer.Option(..., help="A01, repeatable"), aspect: str = typer.Option("other", help="what it is about"),
                      value: Optional[str] = typer.Option(None, help="the value to use"), option: list[str] = typer.Option([], help="a plausible choice, repeatable"),
                      target: list[str] = typer.Option([], help="a target it can change, repeatable"),
                      detail: Optional[str] = typer.Option(None, help="what the paper leaves open")):
    """Add a decision that the paper leaves open."""
    out(call("POST", f"/packages/{pkg}/step-settings/items", {"actions": step, "aspect": aspect, "question": question, "options": option, "targets": target,
                                                              "value": value, "detail": detail}))


@sts.command("choose")
def step_settings_choose(pkg: str, id: str, value: Optional[str] = typer.Argument(None, help="leave out to take the choice back")):
    """Say which value to use for a setting that the paper leaves open."""
    out(call("PATCH", f"/packages/{pkg}/step-settings/items/{id}", {"value": value}))


@sts.command("quote")
def step_settings_quote(pkg: str, id: str, passage: str = typer.Argument(..., help="the id of the passage, such as sec3.p2.s1"), quote: str = typer.Argument(..., help="its words that settle it"),
                        extraction: str = typer.Option("ex-jats", help="the extraction the passage is in"), value: Optional[str] = typer.Option(None, help="what the paper states")):
    """The paper does state it: give the words."""
    out(call("PATCH", f"/packages/{pkg}/step-settings/items/{id}", {"stated": {"ref": {"extraction": extraction, "id": passage}, "quote": quote}, "value": value}))


@sts.command("remove")
def step_settings_remove(pkg: str, id: str):
    """This isn't a setting of the analysis. A new search leaves it out too."""
    out(call("PATCH", f"/packages/{pkg}/step-settings/items/{id}", {"removed": True}))


@sts.command("reset")
def step_settings_reset(pkg: str, id: str):
    """Forget what you changed in a setting."""
    out(call("DELETE", f"/packages/{pkg}/step-settings/items/{id}/review"))


# ---------- script ----------

sc = typer.Typer(help="Master-script templates.", no_args_is_help=True)
app.add_typer(sc, name="script")


@sc.command("templates")
def script_templates():
    out(call("GET", "/templates"))


@sc.command("create")
def script_create(pkg: str, template: str = typer.Option(..., help="template id (rc script templates)"),
                  on_modified: str = typer.Option("refuse", help="edited generated files (e.g. by the agent): refuse, keep (regenerate the rest), overwrite")):
    out(call("PUT", f"/packages/{pkg}/script", {"template": template, "on_modified": on_modified}))


@sc.command("show")
def script_show(pkg: str):
    """Template, remaining TODO(LLM): markers and generated files."""
    out(call("GET", f"/packages/{pkg}/script"))


@sc.command("status")
def script_status(pkg: str):
    """Remaining actionable TODO(LLM): markers, one line each."""
    st = call("GET", f"/packages/{pkg}/script")
    if not st["template"]:
        typer.echo("no master script yet")
        raise typer.Exit(1)
    typer.echo(f"{st['master']} ({st['template']}): {st['todo']['remaining']} TODO(LLM): marker(s) left")
    for f in st["todo"]["files"]:
        for line in f["lines"]:
            typer.echo(f"  {f['path']}:{line['line']}: {line['text']}")


# ---------- code generation and jobs ----------

ICONS = {"start": "▶", "text": "💬", "tool_use": "🔧", "tool_result": "  ↳", "result": "■", "log": " "}


_last_text: dict[str, str] = {}


def show_event(e: dict) -> None:
    text = e["text"] if e["kind"] in ("text", "result", "log") else e["text"].splitlines()[0][:200] if e["text"] else ""
    if e["kind"] == "text":
        _last_text["t"] = text
    if e["kind"] == "result" and text == _last_text.get("t"):
        text = "finished"  # Claude repeats its last message as the result
    mark = "✗" if e.get("is_error") else ICONS[e["kind"]]
    typer.echo(f"{mark} {text}")


def follow(pkg: str, jid: str, after: int = 0) -> dict:
    """Print the job's events live (Server-Sent Events) until it ends; returns the final job."""
    headers = {"Accept": "text/event-stream", "Last-Event-ID": str(after)}
    if _state.get("token"):
        headers["Authorization"] = f"Bearer {_state['token']}"
    final: dict = {}
    with httpx.stream("GET", f"{_state['url']}/packages/{pkg}/jobs/{jid}/events", headers=headers, timeout=None) as r:
        _check_response(r)
        event = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
                if event == "end":
                    final = data
                else:
                    show_event(data)
    return final


def summarize(job: dict) -> None:
    res = job.get("result") or {}
    typer.echo(f"\n{job['id']}: {job['status']} (exit {job.get('exit_code')}, {(job.get('duration_ms') or 0) / 1000:.0f} s)", err=True)
    if job.get("type") in ("codegen", "original_code_assist"):
        typer.echo(f"Model: {model_label(job['request'].get('model'), job.get('model_used'))} · {vetting_label(job.get('vetting'))}", err=True)
    if res.get("type") == "codegen":
        changed = "unknown" if res["changed_files"] is None else ", ".join(res["changed_files"]) or "—"
        typer.echo(f"TODO(LLM): markers left: {res['todo']['remaining']}; changed: {changed}", err=True)
        if res.get("violations"):
            typer.echo(f"undone: {'; '.join(res['violations'])}", err=True)
    elif res.get("type") == "install_deps":
        for lang, libs in res["installed"].items():
            for name, version in libs.items():
                typer.echo(f"installed ({lang}, {res['scope']}): {name} {version}", err=True)
        for lang, names in res["already_installed"].items():
            if names:
                typer.echo(f"already installed ({lang}): {', '.join(names)}", err=True)
        for u in res["unavailable"]:
            typer.echo(f"not installed ({u['language']}): {u['package']}: {u['reason']}", err=True)
    elif res.get("type") == "original_code_assist":
        typer.echo(f"changed: {', '.join(res['changed_files']) or '—'}", err=True)
        for label, key in (("translations to review", "ports_created"), ("repairs to review", "repairs_proposed"), ("not accepted", "rejected"), ("undone", "violations")):
            if res[key]:
                typer.echo(f"{label}: {'; '.join(res[key])}", err=True)
    if job.get("error"):
        typer.echo(f"error: {job['error']}", err=True)


def start_job(pkg: str, body: dict, follow_: bool, breaking: bool = False) -> None:
    """Start a job; print it, or follow it to its end (exit code 1 unless it succeeds)."""
    job = call("POST", f"/packages/{pkg}/jobs", body, params=_meant(breaking), timeout=300)
    if not follow_:
        out(job)
        return
    typer.echo(f"{job['id']} started; Ctrl+C detaches (it keeps running; `rc job cancel` stops it)", err=True)
    final = follow(pkg, job["id"]) or call("GET", f"/packages/{pkg}/jobs/{job['id']}")
    summarize(final)
    if final["status"] != "succeeded":
        raise typer.Exit(1)


@app.command()
def codegen(pkg: str, profile: Optional[str] = typer.Option(None, help="agent profile (rc agents)"),
            exec_: bool = typer.Option(True, "--exec/--no-exec", help="let the agent run the analysis"),
            instructions: str = "", follow_: bool = typer.Option(True, "--follow/--detach", help="print progress until the agent ends"),
            blind: bool = typer.Option(True, "--blind/--no-blind", help="first attempt: withhold the expected values from the agent "
                                       "(--no-blind is recorded as not blinded; revisions are never blinded)"), breaking: bool = _AI_BREAKING):
    """Let the coding agent implement the master script's TODO(LLM): markers (a job)."""
    job = call("POST", f"/packages/{pkg}/jobs", {"type": "codegen", "profile": profile, "allow_exec": exec_, "instructions": instructions,
                                                 "blind": blind}, params=_meant(breaking), timeout=300)
    if not follow_:
        out(job)
        return
    typer.echo(f"{job['id']} started; Ctrl+C detaches (the agent keeps running; `rc job cancel` stops it)", err=True)
    summarize(follow(pkg, job["id"]) or call("GET", f"/packages/{pkg}/jobs/{job['id']}"))


@app.command("run")
def run_cmd(pkg: str, follow_: bool = typer.Option(True, "--follow/--detach", help="print the run log until it ends"),
            runs: int = typer.Option(1, "--runs", min=1, max=2, help="1 (default) or 2 (run twice and check determinism)"),
            allow_unconfined: bool = typer.Option(False, "--allow-unconfined", help="Computational: allow a run without an OS sandbox and disclose it in the verdict")):
    """Run the master script with the template's command, or the authors' code (a job), then check outputs/results.json."""
    job = call("POST", f"/packages/{pkg}/jobs", {"type": "run", "runs": runs} | ({"allow_unconfined": True} if allow_unconfined else {}))
    if not follow_:
        out(job)
        return
    final = follow(pkg, job["id"]) or call("GET", f"/packages/{pkg}/jobs/{job['id']}")
    summarize(final)
    res = final.get("result") or {}
    for e in res.get("output_errors", []):
        typer.echo(f"results.json: {e}", err=True)
    if hints := res.get("failure_hints"):
        typer.echo("failure hints:", err=True)
        for h in hints:
            typer.echo(f"  [{h['kind']}] {h['detail']} -> {h['suggestion']}", err=True)
    for e in res.get("entrypoints", []):
        typer.echo(f"{e['id']} {e['staged_path']}: {e['status']}" + (f" ({e['blocker_code']})" if e.get("blocker_code") else ""), err=True)
    if det := res.get("determinism") or res.get("claim_determinism"):
        typer.echo(f"determinism ({det['runs']} runs): {det['status']} — {det['summary']}", err=True)
        for e in det.get("run1_output_errors") or []:
            typer.echo(f"  - run 1 results.json: {e}", err=True)
        for d in det.get("differences", []):
            loc = d.get("target") or d.get("path") or d["kind"]
            clock = " [looks like clock]" if d.get("looks_like_clock") else ""
            typer.echo(f"  - {loc}: {d['detail']}{clock}", err=True)
    if final["status"] != "succeeded":
        raise typer.Exit(1)


@app.command("check")
def check_cmd(pkg: str, json_: bool = typer.Option(False, "--json", help="machine-readable static code checks")):
    """Run static code and portability checks on the package's generated scripts."""
    data = call("GET", f"/packages/{pkg}/code-checks")
    if json_:
        out(data)
        return
    typer.echo(f"Checked: {', '.join(data['checked_files']) or '(no scripts)'}")
    for lang in ("r", "python"):
        det = data["detected_libraries"].get(lang) or []
        dec = data["declared_libraries"].get(lang) or []
        if det or dec:
            typer.echo(f"  {lang} libraries — detected: {', '.join(det) or 'none'} · declared: {', '.join(dec) or 'none'}")
    findings = data["findings"]
    if not findings:
        typer.echo("No static code warnings.")
        return
    typer.echo(f"{len(findings)} advisory warning(s):")
    for f in findings:
        loc = f"{f['file']}:{f['line']}" if f.get("file") and f.get("line") else (f.get("file") or "")
        where = f" ({loc})" if loc else ""
        typer.echo(f"  [{f['rule']}]{where} {f['message']}")
        if f.get("suggestion"):
            typer.echo(f"    -> {f['suggestion']}")


@app.command("usage")
def usage_cmd(pkg: str, json_: bool = typer.Option(False, "--json", help="per-call usage and measured totals")):
    """Show requested and reported models and count Codex, OpenCode and Antigravity tokens, including retries."""
    data = call("GET", f"/packages/{pkg}/usage")
    if json_:
        out(data)
        return

    def counts(u):
        if not u:
            return "unmeasured"
        cached = u["cached_input_tokens"]
        return (f"{u['total_tokens']:,} total ({u['input_tokens']:,} input, "
                f"{'unknown' if cached is None else format(cached, ',')} cached, {u['output_tokens']:,} output)")

    for row in data["calls"]:
        model = model_label(row["model"], row.get("model_used"))
        if row.get("vetting"):
            model += " · " + vetting_label(row["vetting"])
        typer.echo(f"{row['id']}  {row['stage']}  {row['profile']}  {model}  {row['status']}  {counts(row['usage'])}")
    typer.echo(f"Measured tokens  {counts(data['totals'])}  |  {data['unmeasured']} unmeasured calls")


class _ProvenanceGroup(typer.core.TyperGroup):
    def parse_args(self, ctx, args):
        # Keep the positional package shorthand without consuming a subcommand as a package ID.
        if args and args[0] not in self.commands and args[0] != "--help":
            args = ["show", *args]
        return super().parse_args(ctx, args)


provenance = typer.Typer(cls=_ProvenanceGroup, no_args_is_help=True)
app.add_typer(provenance, name="provenance")


@provenance.callback(invoke_without_command=True)
def provenance_group():
    """Inspect or restore workflow attribution. Use `rc provenance PKG [--json]` to show it."""


@provenance.command("show")
def provenance_cmd(pkg: str, json_: bool = typer.Option(False, "--json", help="Machine-readable package provenance")):
    """Show workflow attribution and whether the AI baseline can be restored."""
    _show_provenance(call("GET", f"/packages/{pkg}/provenance"), json_)


@provenance.command("diff")
def provenance_diff(pkg: str, json_: bool = typer.Option(False, "--json")):
    """List file changes since the Full AI baseline."""
    data = call("GET", f"/packages/{pkg}/provenance/diff")
    if json_:
        out(data)
        return
    typer.echo(f"Baseline: {data['baseline_id']} ({data['captured_at']})")
    for key in ("added", "modified", "deleted", "input_mismatches"):
        for path in data[key]:
            typer.echo(f"{key:18} {path}")
    _show_restore_status(data)


@provenance.command("restore")
def provenance_restore(pkg: str, json_: bool = typer.Option(False, "--json")):
    """Restore baseline files and remove later tracked additions."""
    _show_provenance(call("POST", f"/packages/{pkg}/provenance:restore-baseline"), json_)


def _show_restore_status(data):
    typer.echo("Can restore baseline: " + ("yes" if data["can_restore_baseline"] else "no"))
    for blocker in data["restore_blockers"]:
        typer.echo(f"  {blocker}")


def _show_provenance(data, json_):
    if json_:
        out(data)
        return
    typer.echo(f"Mode: {data['mode']}")
    baseline = data.get("baseline")
    typer.echo(f"Baseline: {baseline['id']} ({baseline['captured_at']})" if baseline else "Baseline: none")
    _show_restore_status(data)
    typer.echo("COMPONENT     STATUS      CHANGED FILES")
    for name, part in data["components"].items():
        typer.echo(f"{name:13} {part['status']:11} {', '.join(part['changed_files'])}")


@app.command("stages")
def package_stages(pkg: str):
    """Show where each stage of the workflow stands, and why one is out of date."""
    out(call("GET", f"/packages/{pkg}/stages"))


@app.command("history")
def history_cmd(pkg: str, component: Optional[str] = typer.Option(None, "--component"),
                limit: Optional[int] = typer.Option(None, "--limit", min=1),
                since_seq: Optional[int] = typer.Option(None, "--since-seq", min=0, help="Only events after this sequence number"),
                json_: bool = typer.Option(False, "--json", help="Machine-readable events and matching total")):
    """List local package history, oldest first."""
    filters = {"component": component, "limit": limit, "since_seq": since_seq}
    data = call("GET", f"/packages/{pkg}/history", params={k: v for k, v in filters.items() if v is not None})
    if json_:
        out(data)
        return
    typer.echo("  SEQ  TIME                  ACTOR       COMPONENT     ACTION")
    for e in data["events"]:
        typer.echo(f"{e['seq']:5}  {e['at'][:19]:19}   {e['actor']:10}  {e['component']:12}  {e['action']}")


@app.command("evidence")
def evidence_cmd(pkg: str, json_: bool = typer.Option(False, "--json", help="machine-readable process evidence")):
    data = call("GET", f"/packages/{pkg}/evidence")
    if json_:
        out(data)
    else:
        changed = "unknown (" + (data["stale_reason"] or "no run") + ")" if data["stale"] is None else ", ".join(data["stale"]) or "none"
        typer.echo(f"Track: {data['track'] or 'unspecified (older package)'}")
        typer.echo(f"Run: {(data['run'] or {}).get('status', 'none')}; changed since run: {changed}; results match run: {data['results_match_run']}")
        if det := data.get("determinism"):
            typer.echo(f"Determinism ({det['runs']} runs): {det['status']} — {det['summary']}")
        if iso := data.get("isolation"):
            net = "best-effort via proxy env vars" if iso["network_denied_by"] == "proxy" else f"denied via {iso['network_denied_by']}"
            typer.echo(f"Isolation: network {net}, TZ={iso['tz']}, locale={iso['locale']}, clean HOME={'yes' if iso['clean_home'] else 'no'}")
        typer.echo(f"Added since run: {', '.join(data['added_since_run']) or 'none'}; targets: {len(data['targets'])} (process-level evidence)")


_PARTIAL_HELP = "units of the last printed digit up to which a number that doesn't match counts as partial"


def _comparison_options(rounding: str, partial_units: int) -> dict:
    if rounding != "reported" and rounding not in {str(n) for n in range(11)}:
        raise typer.BadParameter('use "reported" or a number of decimals from 0 to 10', param_hint="--rounding")
    return {"rounding": rounding if rounding == "reported" else int(rounding), "partial_units": partial_units}


@app.command("compare")
def compare_cmd(pkg: str, rounding: str = typer.Option("reported", help='"reported" or 0–10 decimals'),
                partial_units: int = typer.Option(5, min=0, max=9, help=_PARTIAL_HELP), as_json: bool = typer.Option(False, "--json")):
    """Compare the reproduced results with the targets. For a recreation this reveals the comparison, which freezes the first
    attempt (rc attempts show)."""
    c = call("GET", f"/packages/{pkg}/comparison", params=_comparison_options(rounding, partial_units))
    if as_json:
        out(c)
        return
    from .schemas.comparison import CompareRow, CompareSettings, partial_rule, rounding_rule, units_text

    settings = CompareSettings.model_validate(c["settings"])
    labels = {"match": "✓", "rounding_match": "✓", "partial": "≈", "deviation": "✗", "missing": "∅", "figure": "🖼", "unparsable": "?"}
    for r in c["rows"]:
        dev = f"  ({r['relative_error']:.1f} %)" if r.get("relative_error") else ""
        dev += f"  {off}" if (off := units_text(CompareRow.model_validate(r), settings.rounding)) else ""
        typer.echo(f"{labels[r['status']]} {r['target']:6} expected {r['expected_text']:<18} got {r['reproduced_text']}{dev}  {r['description'][:50]}")
    typer.echo("  ".join(f"{k}: {v}" for k, v in c["summary"].items()))
    typer.echo(f"Policy {c['policy']}, rounding {c['rounding_mode']}; rounding match: {rounding_rule(settings)}, partial: {partial_rule(settings)}.")
    for e in c["output_errors"] + c["output_warnings"]:
        typer.echo(f"results.json: {e}", err=True)


class _FiguresGroup(typer.core.TyperGroup):
    """``rc figures PKG [TARGET]`` stays short for ``rc figures get PKG [TARGET]``."""

    def parse_args(self, ctx, args):
        return super().parse_args(ctx, ["get", *args] if args and args[0] not in self.commands and args[0] != "--help" else args)


fig = typer.Typer(help="Original figures, advisory comparisons and human reviews. `rc figures PKG [TARGET]` gets the originals.", cls=_FiguresGroup,
                  no_args_is_help=True)
app.add_typer(fig, name="figures")


@fig.command("compare")
def figures_compare(pkg: str, target: Optional[list[str]] = typer.Argument(None, help="figure target ids, by default all enabled figures"),
                    profile: Optional[str] = typer.Option(None, help="LLM profile that runs codex exec"),
                    model: Optional[str] = typer.Option(None, help="override the profile's model")):
    """Ask a model to compare reproduced figures with the originals. The advice stays local."""
    body = {"llm_profile": profile, "llm_model": model, "targets": target or None}
    out(call("POST", f"/packages/{pkg}/figures/comparison", body, timeout=LLM_TIMEOUT))


@fig.command("comparison")
def figures_comparison(pkg: str):
    """Show the saved figure comparisons and whether each is stale."""
    out(call("GET", f"/packages/{pkg}/figures/comparison"))


@fig.command("attest")
def figures_attest(pkg: str, target: str, verdict: str = typer.Option(..., help="match or mismatch"),
                   by: str = typer.Option(..., "--by", help="who compared the two figures"), note: str = "",
                   run: str = typer.Option(..., "--run", help="the run whose figure you reviewed (shown by `rc verdict`)"),
                   reproduced_sha256: str = typer.Option(..., help="the reproduced figure you reviewed: sha256:<hex> of outputs/figures/<TARGET>.* (as the comparison lists it)"),
                   original_sha256: Optional[str] = typer.Option(None, help="the original figure you reviewed: sha256:<hex> of targets/figures/<TARGET>.png"),
                   paper: bool = typer.Option(False, "--paper", help="there was no crop: you compared with the figure in the paper")):
    """Original code: record how the latest run's figure compares with the original.

    Name what you reviewed: the run, the reproduced figure, and either the crop or --paper. If any of them changed since, it is refused."""
    if paper == (original_sha256 is not None):
        raise typer.BadParameter("give either --original-sha256 (the crop you reviewed) or --paper (no crop, compared with the paper)")
    out(call("PUT", f"/packages/{pkg}/figures/{target}/attestation", {
        "verdict": verdict, "attested_by": by, "note": note, "expected_attempt_job_id": run,
        "expected_reproduced_figure_sha256": reproduced_sha256, "expected_original_figure_sha256": original_sha256}))


@fig.command("attestations")
def figures_attestations(pkg: str):
    """Original code: the figure attestations."""
    out(call("GET", f"/packages/{pkg}/figures/attestations"))


@fig.command("get")
def figures_cmd(pkg: str, target: Optional[str] = typer.Argument(None, help="one figure target; default: all"),
                pdf: Optional[str] = typer.Option(None, help="PDF full text to use (default: found by hash or provenance)"), scale: float = 2.0):
    """Get the original figures of figure targets: as published, cropped from the PDF, or its page (shown in the report)."""
    body = {"pdf": pdf, "scale": scale}
    out(call("PUT", f"/packages/{pkg}/figures" + (f"/{target}" if target else ""), body))


oc = typer.Typer(help="Original code (Track A): the authors' entrypoints, extraction mappings and blockers.", no_args_is_help=True)
app.add_typer(oc, name="original-code")


@app.command("install-deps")
def install_deps(pkg: str, r: str = typer.Option("", "--r", help="R packages from CRAN, or CRAN Archive pins (e.g. car@3.1-2), comma-separated"),
                 r_forge: str = typer.Option("", "--r-forge", help="R-Forge package names, comma-separated"),
                 r_github: str = typer.Option("", "--r-github", help="GitHub R packages pinned to a commit (owner/repo@<commit SHA>), comma-separated; needs --allow-github"),
                 allow_github: bool = typer.Option(False, "--allow-github", help="explicitly opt in to installing GitHub R packages after reviewing the repo"),
                 python: str = typer.Option("", "--python", help="Python packages, separated by commas (e.g. pandas,numpy==1.26.4)"),
                 from_discovery: bool = typer.Option(False, "--from-discovery", help="also what the scripts need and isn't installed (original code: a scan of the inputs; a recreation: its scripts, install.R and requirements.txt)"),
                 scope: Optional[str] = typer.Option(None, help="isolated (the package's own library) or global (your libraries); default: the service's setting"),
                 follow_: bool = typer.Option(True, "--follow/--detach", help="print the log until it ends")):
    """Install R and Python packages the scripts need (a job), outside the sandbox. Runs none of the scripts; reports packages that don't exist."""
    body: dict[str, Any] = {"from_discovery": from_discovery}
    for field, value in (("r", r), ("r_forge", r_forge), ("r_github", r_github), ("python", python)):
        if names := [n.strip() for n in value.split(",") if n.strip()]:
            body[field] = names
    if allow_github:
        body["allow_github"] = True
    if scope:
        body["scope"] = scope
    start_job(pkg, {"type": "install_deps", **body}, follow_)


@oc.command("discover")
def original_code_discover(pkg: str):
    """Scan the inputs for the authors' code, without running it."""
    out(call("POST", f"/packages/{pkg}/original-code:discover", timeout=300))


@oc.command("get")
def original_code_get(pkg: str):
    """Print original_code.json."""
    out(call("GET", f"/packages/{pkg}/original-code"))


@oc.command("set")
def original_code_set(pkg: str, json_file: Path = typer.Argument(..., help="original_code.json ('-' = stdin)")):
    """Create or replace original_code.json. Freezes the targets, and makes earlier runs out of date (unless only blockers change)."""
    out(call("PUT", f"/packages/{pkg}/original-code", json.loads(read_text(json_file))))


@oc.command("assist")
def original_code_assist(pkg: str, profile: Optional[str] = typer.Option(None, help="agent profile (rc agents)"), model: Optional[str] = typer.Option(None),
                         allow_install: bool = typer.Option(False, "--allow-install", help="let the agent run commands to install packages (outside the sandbox)"),
                         instructions: str = "", follow_: bool = typer.Option(True, "--follow/--detach", help="print progress until the agent ends"),
                         breaking: bool = _AI_BREAKING):
    """Let a coding agent find what stops the authors' code, and propose repairs and translations for you to review (a job)."""
    start_job(pkg, {"type": "original_code_assist", "profile": profile, "model": model, "allow_install": allow_install, "instructions": instructions}, follow_, breaking)


@oc.command("approve-port")
def original_code_approve_port(pkg: str, entrypoint: str, by: str = typer.Option(..., "--by", help="who takes responsibility"),
                               port_sha256: str = typer.Option(..., help="hash of the translation, as reviewed (sha256:…)"),
                               source_sha256: str = typer.Option(..., help="hash of the author script it translates, as reviewed (sha256:…)")):
    """Approve exactly the translated script you reviewed: any other file is refused."""
    out(call("POST", f"/packages/{pkg}/original-code/ports/{entrypoint}:approve",
             {"attested_by": by, "expected_port_sha256": port_sha256, "expected_source_sha256": source_sha256}))


def _blocker_line(i: int, b: dict[str, Any]) -> str:
    scope = ", ".join(b.get("target_ids") or []) or (b.get("entrypoint") or "the whole package")
    return f"[{i}] {b['code']} ({scope}): {b['detail']}"


@oc.command("suggested-blockers")
def original_code_suggested_blockers(pkg: str):
    """The assistant's suggested blockers, including those used for unmapped results."""
    review = call("GET", f"/packages/{pkg}/original-code/mappings")
    suggested = (review.get("spec") or {}).get("suggested_blockers") or []
    for i, b in enumerate(suggested):
        typer.echo(_blocker_line(i, b))
    typer.echo(f"{len(suggested)} suggested; original_code.json {review.get('spec_sha256')}")


def _decide_blocker(pkg: str, index: int, spec_sha256: str, action: str, body: dict[str, Any]) -> None:
    review = call("GET", f"/packages/{pkg}/original-code/mappings")
    suggested = (review.get("spec") or {}).get("suggested_blockers") or []
    if review.get("spec_sha256") == spec_sha256 and 0 <= index < len(suggested):
        typer.echo(f"{action}: {_blocker_line(index, suggested[index])}", err=True)
    # the server refuses (409 mapping_stale) unless original_code.json is still the one listed, so an index can't shift
    out(call("POST", f"/packages/{pkg}/original-code/suggested-blockers/{index}:{action}", {"expected_spec_sha256": spec_sha256, **body}))


@oc.command("accept-blocker")
def original_code_accept_blocker(pkg: str, index: int = typer.Argument(..., help="as listed by suggested-blockers, from 0"),
                                 by: str = typer.Option(..., "--by", help="who takes responsibility for declaring it"),
                                 spec_sha256: str = typer.Option(..., help="hash of original_code.json as listed by suggested-blockers")):
    """Accept a blocker the assistant suggested: it becomes a declared blocker, which stops the claims it covers."""
    _decide_blocker(pkg, index, spec_sha256, "accept", {"accepted_by": by})


@oc.command("dismiss-blocker")
def original_code_dismiss_blocker(pkg: str, index: int = typer.Argument(..., help="as listed by suggested-blockers, from 0"),
                                  spec_sha256: str = typer.Option(..., help="hash of original_code.json as listed by suggested-blockers")):
    """Dismiss a blocker the assistant suggested."""
    _decide_blocker(pkg, index, spec_sha256, "dismiss", {})


rp = typer.Typer(help="Original code: repairs, applied to copies of the authors' files.", no_args_is_help=True)
app.add_typer(rp, name="repairs")


@rp.command("list")
def repairs_list(pkg: str):
    """Repairs with their edits and the two fingerprints an approval names."""
    out(call("GET", f"/packages/{pkg}/repairs"))


@rp.command("propose")
def repairs_propose(pkg: str, json_file: Path = typer.Argument(..., help="target_file, edits, category, rationale, … as JSON ('-' = stdin)")):
    """Propose a repair."""
    out(call("POST", f"/packages/{pkg}/repairs", json.loads(read_text(json_file))))


@rp.command("approve")
def repairs_approve(pkg: str, patch: str, by: str = typer.Option(..., "--by", help="who takes responsibility"),
                    plan_fingerprint: str = typer.Option(..., help="plan_fingerprint, as reviewed (rc repairs list)"),
                    composed_plan_fingerprint: str = typer.Option(..., help="composed_plan_fingerprint, as reviewed")):
    """Approve exactly the repair you reviewed: anything that changed since is refused."""
    out(call("POST", f"/packages/{pkg}/repairs/{patch}:approve", {
        "attested_by": by, "expected_plan_fingerprint": plan_fingerprint, "expected_composed_plan_fingerprint": composed_plan_fingerprint}))


@rp.command("reject")
def repairs_reject(pkg: str, patch: str):
    """Reject a repair, or withdraw its approval."""
    out(call("POST", f"/packages/{pkg}/repairs/{patch}:reject"))


@rp.command("replay")
def repairs_replay(patch_file: Path = typer.Argument(..., help="repairs/patch.json from an unpacked reproduction ZIP"),
                   source: Optional[list[Path]] = typer.Option(None, "--source", help="folder with the original files (repeatable; default: "
                                                               "the unpacked ZIP above repairs/, with its inputs/)"),
                   out_dir: Optional[Path] = typer.Option(None, "--out", help="new, empty folder for the repaired files"),
                   check: bool = typer.Option(False, help="verify only; write nothing")):
    """Recreate the repaired scripts a published run executed, offline (no service needed): the same as python repairs/apply_patch.py."""
    from . import apply_patch

    sources = source or [patch_file.resolve().parent.parent]
    args = ["--patch", str(patch_file), *[a for s in sources for a in ("--source", str(s))]]
    args += ["--check"] if check else ["--out", str(out_dir)] if out_dir else []
    raise typer.Exit(apply_patch.main(args))


# ---------- automated workflow ----------

auto = typer.Typer(help="Full AI: the existing steps in order, up to the local report. It pauses where a person is needed "
                        "(target review, original-code set-up, mappings, consent to run). Sharing and deposits stay manual. Exit codes: 0 completed, "
                        "3 paused (see problem.code and problem.hint), 4 running (status only), 1 failed, cancelled, interrupted or none, 2 service unreachable. The final state "
                        "is printed as JSON on stdout.", no_args_is_help=True)
app.add_typer(auto, name="automation")
AUTO_EXIT = {"completed": 0, "paused": 3, "running": 4}


def _auto_wait(pkg: str, state: dict, *, stop: threading.Event | None = None) -> dict:
    """Print stage changes to stderr until the pass stops running."""
    seen = None
    try:
        while state and state["status"] == "running":
            if stop is not None and stop.is_set():
                raise KeyboardInterrupt
            mark = (state["stage"], state.get("job"))
            if mark != seen:
                seen = mark
                typer.echo(f"… {state['stage']}" + (f" (job {state['job']}: rc job events {pkg} {state['job']} --follow)" if state.get("job") else ""), err=True)
            if stop is not None:
                if stop.wait(1):
                    raise KeyboardInterrupt
            else:
                time.sleep(1)
            state = call("GET", f"/packages/{pkg}/automation")
    except KeyboardInterrupt:
        if stop is not None:
            raise
        typer.echo(f"\ndetached; the workflow keeps running in the service (rc automation status {pkg}; rc automation cancel {pkg})", err=True)
        raise typer.Exit(130)
    return state


def _auto_report(state: dict | None) -> None:
    """The state on stdout, a summary on stderr, and the exit code of its status."""
    typer.echo(json.dumps(state, indent=2, ensure_ascii=False))
    if state is None:
        typer.echo("Full AI has not run in this package", err=True)
    elif state["status"] == "running":
        typer.echo(f"running: {state['stage']}" + (f" (job {state['job']})" if state.get("job") else ""), err=True)
    elif (p := state.get("problem")):
        typer.echo(f"{state['status']} at {state['stage']}: [{p['code']}] {p['detail']}" + (f"\nnext: {p['hint']}" if p.get("hint") else ""), err=True)
    elif state["status"] == "completed" and state.get("mode") == "extraction":
        o = state["outcome"]
        typer.echo(f"Saved extraction snapshot {o['extraction_snapshot']} with {o['target_count']} targets.", err=True)
    elif state and state["status"] == "completed":
        o = state.get("outcome") or {}
        typer.echo(f"completed: {o.get('report')}" + (f"; {o['headline']}" if o.get("headline") else f"; {o.get('reproduced')} reproduced")
                   + (f"; figures awaiting visual attestation: {', '.join(o['figures_pending'])}" if o.get("figures_pending") else ""), err=True)
        if o.get("unmapped"):
            typer.echo(f"no mapping: {', '.join(o['unmapped'])}", err=True)
        for x in o.get("not_extracted") or []:
            typer.echo(f"not extracted: {x['target_id']} (expected {x.get('artifact_relpath') or 'output'} from {x.get('entrypoint') or 'the scripts'})", err=True)
        if o.get("hint"):
            typer.echo(f"next: {o['hint']}", err=True)
    raise typer.Exit(AUTO_EXIT.get(state["status"], 1) if state else 1)


_consent_lock = threading.Lock()


def _consent_asked(state: dict) -> bool:
    """In a terminal, a pause for consent asks; a yes is consent for this pass only (never stored)."""
    p = (state or {}).get("problem") or {}
    if not state or state["status"] != "paused" or p.get("code") != "execution_consent_required" or not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    with _consent_lock:
        typer.echo(p["detail"], err=True)
        return typer.confirm("Run it now?", default=False, err=True)


def _auto_drive(pkg: str, body: dict, state: dict | None = None, *, stop: threading.Event | None = None,
                breaking: bool = False) -> dict | None:
    """Submit a pass (or follow the running ``state``) until it stops, asking for consent in a terminal; the final state
    (None if its record was discarded meanwhile)."""
    body = {k: v for k, v in body.items() if v is not None}
    state = state or call("POST", f"/packages/{pkg}/automation", body, params=_meant(breaking))
    while _consent_asked(state := _auto_wait(pkg, state, stop=stop)):
        if stop is not None and stop.is_set():
            raise KeyboardInterrupt
        state = call("POST", f"/packages/{pkg}/automation",
                     body | {"action": "resume", "allow_execution": True, "expected_started_at": state["started_at"],
                             "expected_updated_at": state["updated_at"]},
                     params=_meant(breaking))
    return state


def _auto_submit(pkg: str, body: dict, follow_: bool, breaking: bool) -> None:
    if not follow_:
        out(call("POST", f"/packages/{pkg}/automation", {k: v for k, v in body.items() if v is not None}, params=_meant(breaking)))
        return
    _auto_report(_auto_drive(pkg, body, breaking=breaking))


def _auto_body(action: str, mode: Optional[str], allow_execution: bool, extraction, template, targets_recipe, actions_recipe,
               llm_profile, llm_model, agent_profile, agent_model, max_revisions,
               select_passages, link_same_results, find_step_settings, find_main_claims, compare_figures) -> dict:
    return {"action": action, "mode": mode, "allow_execution": allow_execution, "extraction": extraction, "template": template,
            "targets_recipe": targets_recipe, "actions_recipe": actions_recipe,
            "llm_profile": llm_profile, "llm_model": llm_model, "agent_profile": agent_profile, "agent_model": agent_model, "max_revisions": max_revisions,
            "select_passages": select_passages, "link_same_results": link_same_results, "find_step_settings": find_step_settings,
            "find_main_claims": find_main_claims, "compare_figures": compare_figures}


_PASSAGES_HELP = ("Ask the model first which passages each extraction needs (default for new passes; a short paper is always read whole), "
                  "or let both read the whole paper.")
_SAME_RESULTS_HELP = "Extraction and recreation: link numbers that report the same result (default yes)."
_STEP_SETTINGS_HELP = "Recreation: find what the paper leaves open in each step (default yes; about five minutes per paper)."
_MAIN_CLAIMS_HELP = "Find the paper's main claims and the estimates behind them (default yes)."
_FIGURES_HELP = ("After the report, send each original figure and its reproduction to the LLM profile and ask what differs (default no). "
                 "Advice only. Needs a profile that runs codex exec.")
_REVISION_HELP = "Recreation only. Maximum informed revisions after the first attempt (default 2 for new passes, 0 to disable)."
_RECIPE_HELP = ("Recipe to extract the targets with, e.g. targets/inland-slate-thistle to group values by finding. "
                "Used only while the package has no targets. Shared targets are then reused only if this recipe made them. "
                "Without this option they are reused in any case, and the default recipe is used if there are none.")
_TEMPLATE_HELP = "Recreation only. Template for a new master script (rc script templates; default targets where R is installed, otherwise snakemake)."
_EXEC_HELP = ("Install missing R and Python packages outside the sandbox and run the analysis twice per attempt. "
              "Recreation may correct the script once before comparison, then revise it after seeing the results. "
              "Computational may apply unreviewed AI repairs and translations and install their dependencies. "
              "Without OS isolation, staged code can still access files on this computer.")


@auto.command("start")
def automation_start(pkg: str, mode: str = typer.Option("full", help="full (to the local report), review-targets (stop after the targets) or extraction (save a snapshot)"),
                     allow_execution: bool = typer.Option(False, "--allow-execution", help=_EXEC_HELP),
                     extraction: Optional[str] = typer.Option(None, help="extraction to extract targets and actions from, if there are several"),
                     template: Optional[str] = typer.Option(None, help=_TEMPLATE_HELP),
                     targets_recipe: Optional[str] = typer.Option(None, help=_RECIPE_HELP),
                     actions_recipe: Optional[str] = typer.Option(None, help="Recreation recipe for a new analysis plan. Existing steps are kept."),
                     max_revisions: Optional[int] = typer.Option(None, min=0, max=5, help=_REVISION_HELP),
                     select_passages: Optional[bool] = typer.Option(None, "--select-passages/--whole-paper", help=_PASSAGES_HELP),
                     link_same_results: Optional[bool] = typer.Option(None, "--link-same-results/--no-link-same-results", help=_SAME_RESULTS_HELP),
                     find_step_settings: Optional[bool] = typer.Option(None, "--find-step-settings/--no-find-step-settings", help=_STEP_SETTINGS_HELP),
                     find_main_claims: Optional[bool] = typer.Option(None, "--find-main-claims/--no-find-main-claims", help=_MAIN_CLAIMS_HELP),
                     compare_figures: Optional[bool] = typer.Option(None, "--compare-figures/--no-compare-figures", help=_FIGURES_HELP),
                     llm_profile: Optional[str] = None, llm_model: Optional[str] = None, agent_profile: Optional[str] = None, agent_model: Optional[str] = None,
                     breaking: bool = _BREAKING,
                     follow_: bool = typer.Option(True, "--follow/--detach", help="wait for it to stop (pause, completion, failure)")):
    """Start Full AI on a package that has its paper (parsed) and inputs."""
    if mode not in ("full", "review-targets", "extraction"):
        raise typer.BadParameter("mode is full, review-targets or extraction")
    body = _auto_body("start", mode.replace("-", "_"), allow_execution, extraction, template, targets_recipe, actions_recipe,
                      llm_profile, llm_model, agent_profile, agent_model, max_revisions,
                      select_passages, link_same_results, find_step_settings, find_main_claims, compare_figures)
    _auto_submit(pkg, body, follow_, breaking)


@auto.command("resume")
def automation_resume(pkg: str, allow_execution: bool = typer.Option(False, "--allow-execution", help=_EXEC_HELP),
                      extraction: Optional[str] = None, template: Optional[str] = typer.Option(None, help=_TEMPLATE_HELP), llm_profile: Optional[str] = None, llm_model: Optional[str] = None,
                      targets_recipe: Optional[str] = typer.Option(None, help=_RECIPE_HELP),
                      actions_recipe: Optional[str] = typer.Option(None, help="Recreation recipe for a new analysis plan. Existing steps are kept."),
                      max_revisions: Optional[int] = typer.Option(None, min=0, max=5, help=_REVISION_HELP),
                      select_passages: Optional[bool] = typer.Option(None, "--select-passages/--whole-paper", help=_PASSAGES_HELP),
                      link_same_results: Optional[bool] = typer.Option(None, "--link-same-results/--no-link-same-results", help=_SAME_RESULTS_HELP),
                      find_step_settings: Optional[bool] = typer.Option(None, "--find-step-settings/--no-find-step-settings", help=_STEP_SETTINGS_HELP),
                      find_main_claims: Optional[bool] = typer.Option(None, "--find-main-claims/--no-find-main-claims", help=_MAIN_CLAIMS_HELP),
                      compare_figures: Optional[bool] = typer.Option(None, "--compare-figures/--no-compare-figures", help=_FIGURES_HELP),
                      agent_profile: Optional[str] = None, agent_model: Optional[str] = None,
                      breaking: bool = _BREAKING,
                      follow_: bool = typer.Option(True, "--follow/--detach", help="wait for it to stop (pause, completion, failure)")):
    """Continue a paused, interrupted, failed or cancelled workflow, with the package as it is now (e.g. the reviewed targets)."""
    body = _auto_body("resume", None, allow_execution, extraction, template, targets_recipe, actions_recipe,
                      llm_profile, llm_model, agent_profile, agent_model, max_revisions,
                      select_passages, link_same_results, find_step_settings, find_main_claims, compare_figures)
    _auto_submit(pkg, body, follow_, breaking)


@auto.command("status")
def automation_status(pkg: str):
    """The workflow's state (JSON; null if it never ran), with the exit code of its status (0 completed, 3 paused, 4 running, 1 otherwise or none)."""
    _auto_report(call("GET", f"/packages/{pkg}/automation"))


@auto.command("cancel")
def automation_cancel(pkg: str):
    """Request cancellation of a running workflow and its active job."""
    typer.echo(json.dumps(call("POST", f"/packages/{pkg}/automation:cancel"), indent=2, ensure_ascii=False))


@auto.command("discard")
def automation_discard(pkg: str):
    """Forget a stopped workflow so a new one can start. Keep the package files."""
    call("DELETE", f"/packages/{pkg}/automation")


# ---------- papers: both tracks of one paper ----------

paper_app = typer.Typer(help="A reproduction folder links a paper extraction package and both tracks through "
                             "paper.json. Add the paper and inputs to both at once, and run both tracks (and the opt-in descriptive check) in one "
                             "command, also over many papers. Each package stays an ordinary package: every other rc command works on it by id.",
                        no_args_is_help=True)
app.add_typer(paper_app, name="paper")
PAPER_TRACKS = ("original_code", "recreation")


def _paper(path: str) -> dict:
    return call("GET", "/papers", params={"path": abspath(path)})


def _paper_text_ids(path: str) -> dict[str, str]:
    """Source first, then registered tracks. Version 1 uses the first track as its source."""
    tracks = PAPER_TRACKS
    paper = _paper(path)
    packages = paper["packages"]
    for track in tracks:
        if not packages.get(track):
            typer.echo(f"{abspath(path)}: no registered {track} package; skipped", err=True)
    ids = {t: packages[t]["id"] for t in tracks if packages.get(t)}
    if not ids:
        raise typer.Exit(1)
    if paper.get("extraction_folder"):
        if not paper.get("extraction"):
            typer.echo(f"{abspath(path)}: no registered extraction package", err=True)
            raise typer.Exit(1)
        return {"extraction": paper["extraction"]["package_id"], **ids}
    return ids


CHECK_HELP = "computational, descriptive or recreation (repeat for several)"


@paper_app.command("select")
def paper_select(path: str, check: list[str] = typer.Option(..., "--check", help=CHECK_HELP)):
    """Set the checks of interest. Does not run models or scripts."""
    out(call("PUT", "/papers/checks", {"path": abspath(path), "checks": check}))


@paper_app.command("create")
def paper_create(path: str, id: Optional[str] = typer.Option(None, "--id", help="DOI, OpenAlex W…, pmid:…, pmcid:…"),
                 check: Optional[list[str]] = typer.Option(None, "--check", help=CHECK_HELP),
                 fetch: bool = typer.Option(False, help="query OpenAlex now (for all three packages)")):
    """Create PATH/paper.json and the extraction, original_code and recreation packages."""
    out(call("POST", "/papers", {"path": abspath(path), "identifier": id, "fetch_metadata": fetch, "checks": check or None}))


@paper_app.command("show")
def paper_show(path: str):
    """Paper extraction status and per track whether its recorded result (comparison.json, verdict.json) is current and where it is."""
    out(_paper(path))


@paper_app.command("index")
def paper_index_cmd(
    doi: Optional[str] = typer.Argument(None, help="Paper DOI to index"),
    zip_path: Optional[list[Path]] = typer.Option(None, "--zip", help="Local extraction or reproduction ZIP to include"),
    local: bool = typer.Option(True, "--local/--no-local", help="Include registered local packages"),
    zenodo: bool = typer.Option(False, "--zenodo", help="Include published Zenodo records"),
    sandbox: Optional[bool] = typer.Option(None, "--sandbox/--production", help="Use Zenodo sandbox or production (default: config)"),
    ro_crate_out: bool = typer.Option(False, "--ro-crate", help="Emit a paper-level RO-Crate 1.1 Collection JSON-LD"),
):
    """Build a per-paper publication index across tracks and sources."""
    from pydantic import ValidationError

    from . import extraction_archive, paper_index
    from .errors import ApiError

    if zip_path:
        try:
            checked = [extraction_archive.resolve_import_path(p) for p in zip_path]
            inferred_doi = doi
            if not inferred_doi and (local or zenodo):
                found_dois = paper_index.zip_paper_dois(checked)
                if len(found_dois) == 1:
                    inferred_doi = next(iter(found_dois))
                elif not found_dois:
                    typer.echo("error invalid_identifier: pass a DOI when using --local or --zenodo with ZIPs that lack a paper DOI", err=True)
                    raise typer.Exit(1)
                else:
                    typer.echo("error invalid_identifier: ZIPs reference multiple paper DOIs; pass a DOI explicitly", err=True)
                    raise typer.Exit(1)
            idx = paper_index.build(inferred_doi, zip_paths=checked, include_local=local, include_zenodo=zenodo, sandbox=sandbox)
            out(paper_index.to_ro_crate(idx) if ro_crate_out else idx.model_dump(mode="json"))
        except ApiError as e:
            typer.echo(f"error {e.code}: {e.message}", err=True)
            raise typer.Exit(1) from None
        except ValidationError as e:
            typer.echo(f"error invalid_archive: {e}", err=True)
            raise typer.Exit(1) from None
        return
    if not doi:
        typer.echo("error invalid_identifier: pass a DOI or at least one --zip", err=True)
        raise typer.Exit(1)
    params: dict[str, Any] = {
        "doi": doi,
        "include_local": local,
        "include_zenodo": zenodo,
        "format": "ro-crate" if ro_crate_out else "json",
    }
    if sandbox is not None:
        params["sandbox"] = sandbox
    out(call("GET", "/papers/index", params=params, timeout=None))


@paper_app.command("extract")
def paper_extract(path: str, extraction: Optional[str] = typer.Option(None, help="the parsed text to read, when there are several"),
                   targets_recipe: Optional[str] = typer.Option(None, help="the recipe that extracts the targets"),
                   select_passages: bool = typer.Option(True, help="ask a model first which passages to read"),
                   link_same_results: bool = typer.Option(True, help="link the numbers that report the same result"),
                   find_main_claims: bool = typer.Option(True, help="find the paper's main claims"),
                   profile: Optional[str] = typer.Option(None, help="LLM profile"),
                   model: Optional[str] = typer.Option(None, help="override the profile's model"),
                   breaking: bool = _BREAKING):
    """Extract what is missing. Run it again to go on after a stop: finished parts are kept."""
    out(call("POST", "/papers/extraction", {
        "extraction": extraction, "targets_recipe": targets_recipe, "select_passages": select_passages, "link_same_results": link_same_results,
        "find_main_claims": find_main_claims, "llm_profile": profile, "llm_model": model}, params={"path": abspath(path)} | (_meant(breaking) or {}), timeout=LLM_TIMEOUT))


paper_extraction_cli = typer.Typer(help="Inspect, cancel or snapshot the paper's extraction.", no_args_is_help=True)
paper_app.add_typer(paper_extraction_cli, name="extraction")


@paper_extraction_cli.command("show")
def paper_extraction_show(path: str):
    """Show the current paper extraction without calling a model."""
    out(call("GET", "/papers/extraction", params={"path": abspath(path)}))


@paper_extraction_cli.command("cancel")
def paper_extraction_cancel(path: str):
    """Stop the current extraction and keep completed parts."""
    out(call("POST", "/papers/extraction:cancel", params={"path": abspath(path)}))


@paper_extraction_cli.command("snapshot")
def paper_extraction_snapshot(path: str, force: bool = typer.Option(False, "--force", help="Save a new snapshot even if unchanged.")):
    """Save a numbered snapshot of the current paper extraction."""
    out(call("POST", "/papers/extraction/snapshots", params={"path": abspath(path), "force": force}))


@paper_app.command("fulltext")
def paper_fulltext(path: str, file: str, name: Optional[str] = None, parse: bool = typer.Option(True, help="parse once and copy the document to both tracks"),
                   convert: Optional[str] = typer.Option(None, help="a PDF: convert it first with this converter (grobid or docling; rc converters)")):
    """Add the article, parse it once (PDF requires --convert) and return the copies by track."""
    done: dict[str, dict] = {}
    copied_names: list[str] | None = None
    final_is_pdf = False
    for idx, (track, pid) in enumerate(_paper_text_ids(path).items()):
        if idx == 0 or copied_names is None:
            r = call("POST", f"/packages/{pid}/fulltexts", {"path": abspath(file), "name": name, "document_role": "article"})
            copied_names = [r["name"]]
            entry = done[track] = {"package": pid, "fulltext": r["name"]}
            if r.get("format") == "pdf" and convert:
                r = call("POST", f"/packages/{pid}/fulltexts", {"source": r["name"], "converter": convert}, timeout=None)
                entry["converted"] = r["name"]
                copied_names.append(r["name"])
            final_is_pdf = r.get("format") == "pdf"
            if parse and not final_is_pdf:
                entry["extraction"] = call("POST", f"/packages/{pid}/extractions", {"method": "parse", "fulltext": r["name"]})["name"]
            elif parse:
                entry["extraction"] = None
                typer.echo(f"{pid}: a PDF is parsed after conversion (--convert grobid|docling)", err=True)
        else:
            copied = call("POST", f"/packages/{pid}/fulltexts:copy-sibling", {"fulltexts": copied_names, "extractions": parse})
            fts = copied["fulltexts"]
            exs = copied["extractions"]
            entry = done[track] = {"package": pid, "fulltext": fts[0]["name"]}
            if len(fts) > 1:
                entry["converted"] = fts[1]["name"]
            if parse and not final_is_pdf and exs:
                entry["extraction"] = exs[0]["name"]
            elif parse and final_is_pdf:
                entry["extraction"] = None
                typer.echo(f"{pid}: a PDF is parsed after conversion (--convert grobid|docling)", err=True)
    done.pop("extraction", None)
    out(done)


@paper_app.command("input")
def paper_input(path: str, file: str, role: Optional[str] = typer.Option(None, help="data, code or other (default: guessed)"),
                note: str = "", unpack: bool = typer.Option(True, help="unpack zip archives")):
    """Share study data. Scripts and --role code go only to the authors’ workspace. Add mixed projects with --role code."""
    body = {"role": role, "note": note, "unpack": unpack, "path": abspath(file)}
    added = call("POST", "/papers/inputs", body, params={"path": abspath(path)})
    from .inputs import guess_role

    authors = role == "code" or (Path(file).is_file() and guess_role(file) == "code")
    for track in ("original_code",) if authors else PAPER_TRACKS:
        if track not in added:
            typer.echo(f"{abspath(path)}: no registered {track} package; skipped", err=True)
    out(added)


_PAPER_EXIT = {"completed": 0, "current": 0, "paused": 3}


def _paper_track(pid: str, current: dict | None, body: dict, *, stop: threading.Event | None = None) -> dict:
    """One track's Full AI run: wait for a running pass, resume a stopped one, otherwise start one unless the
    recorded result is current."""
    try:
        state = call("GET", f"/packages/{pid}/automation")
        if state and state["status"] != "completed" and (
            (body.get("mode") == "extraction" and state["mode"] != "extraction")
            or (body.get("mode") != "extraction" and state["mode"] == "extraction")
        ):
            detail = ("Another workflow occupies the extraction package." if body.get("mode") == "extraction"
                      else "An extraction workflow occupies this track package.")
            return {"package": pid, "status": "error", "problem": {"code": "automation_paused", "detail": detail}}
        if state and state["status"] == "running":
            state = _auto_drive(pid, body | {"action": "resume", "mode": None}, state, stop=stop)
        elif body.get("mode") == "extraction" and call("GET", f"/packages/{pid}/extraction/shared")["used_by"]:
            return {"package": pid, "status": "current"}  # running it again could put the checks that use it out of date
        elif state and state["status"] in ("paused", "failed", "cancelled", "interrupted"):
            state = _auto_drive(pid, body | {"action": "resume", "mode": None}, stop=stop)
        elif current and current["current"]:
            return {"package": pid, "status": "current", "report": current["report"]}
        else:
            state = _auto_drive(pid, body | {"action": "start"}, stop=stop)
    except ProblemExit as e:
        return {"package": pid, "status": "error", "problem": e.problem}
    if state is None:
        return {"package": pid, "status": "discarded", "detail": "the workflow's record was discarded while it ran"}
    if body.get("mode") == "extraction":
        return {"package": pid} | state
    return {"package": pid} | {k: state.get(k) for k in ("status", "stage", "problem", "outcome", "warnings")}


def _paper_descriptive(pid: str, current: dict | None, profile: Optional[str], model: Optional[str]) -> dict:
    if current and current.get("descriptive"):
        return {"package": pid, "status": "current"}
    try:
        view = call("PUT", f"/packages/{pid}/descriptive", {"profile": profile, "model": model}, timeout=LLM_TIMEOUT)
    except ProblemExit as e:
        return {"package": pid, "status": "error", "problem": e.problem}
    return {"package": pid, "status": "completed", "in_report": view.get("in_report")}


def _paper_run(path: str, body: dict, tracks: tuple[str, ...] | None, descriptive: bool, profile: Optional[str], model: Optional[str]) -> dict:
    try:
        paper = _paper(path)
    except ProblemExit as e:
        return {"paper": abspath(path), "error": e.problem}
    out_: dict[str, Any] = {"paper": paper["path"]}
    if tracks is None:
        tracks = tuple("original_code" if k == "computational" else k for k in paper["selected"] or () if k != "descriptive")
    if not tracks and not descriptive and paper["selected"] is None:
        return out_ | {"error": {"code": "choose_checks", "detail": "Saved choices unreadable. Use paper select or pass --check."}}
    if not tracks and not descriptive and not paper["selected"]:
        return out_ | {"error": {"code": "choose_checks", "detail": "No checks chosen yet. Use paper select or pass --check."}}
    if not tracks and not descriptive:
        return out_ | {"error": {"code": "choose_checks", "detail": "Use --check descriptive to opt in to the model call."}}
    explicit = "extraction" in tracks
    tracks = tuple(t for t in tracks if t != "extraction")
    source = paper.get("extraction")
    if explicit or (source and source["latest_snapshot"] is None and set(tracks).intersection(paper["fresh_tracks"])):
        extraction = (_paper_track(source["package_id"], None, body | {"mode": "extraction", "allow_execution": False})
                      if source else {"status": "missing"})
        if extraction["status"] not in ("completed", "current"):
            return out_ | {"extraction": extraction}
        if explicit:
            out_["extraction"] = extraction
    track_a = [t for t in tracks if t == "original_code"]
    track_b = [t for t in tracks if t == "recreation"]

    def run_track_a(stop: threading.Event | None = None) -> dict[str, dict]:
        lane: dict[str, dict] = {}
        if track_a:
            current = paper["packages"].get("original_code")
            if current:
                lane["computational"] = _paper_track(current["id"], current, body, stop=stop) if stop is not None else _paper_track(current["id"], current, body)
            else:
                lane["computational"] = {"status": "missing", "detail": "no registered original_code package"}
        if descriptive and not (stop is not None and stop.is_set()):
            a = paper["packages"].get("original_code")
            lane["descriptive"] = _paper_descriptive(a["id"], a, profile, model) if a else {"status": "missing", "detail": "no registered original_code package"}
        return lane

    def run_track_b(stop: threading.Event | None = None) -> dict[str, dict]:
        if not track_b:
            return {}
        current = paper["packages"].get("recreation")
        if current:
            return {"recreation": _paper_track(current["id"], current, body, stop=stop) if stop is not None else _paper_track(current["id"], current, body)}
        return {"recreation": {"status": "missing", "detail": "no registered recreation package"}}

    has_a = bool(track_a or descriptive)
    has_b = bool(track_b)
    if has_a and has_b:
        stop = threading.Event()
        pool = ThreadPoolExecutor(max_workers=2)
        try:
            fa = pool.submit(run_track_a, stop)
            fb = pool.submit(run_track_b, stop)
            pending = {fa, fb}
            while pending:
                done, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                for fut in done:
                    if fut.exception() is not None:
                        stop.set()
                        fut.result()
            res_a, res_b = fa.result(), fb.result()
        except KeyboardInterrupt:
            stop.set()
            pool.shutdown(wait=False, cancel_futures=True)
            pids = [paper["packages"][t]["id"] for t in ("original_code", "recreation") if paper["packages"].get(t)]
            cmds = "; ".join(f"rc automation status {pid}" for pid in pids)
            typer.echo(f"\ndetached; workflows keep running in the service ({cmds})", err=True)
            raise typer.Exit(130)
        finally:
            pool.shutdown(wait=not stop.is_set(), cancel_futures=stop.is_set())
    else:
        res_a = run_track_a() if has_a else {}
        res_b = run_track_b() if has_b else {}

    for track in tracks:
        key = "computational" if track == "original_code" else track
        out_[key] = res_a[key] if key in res_a else res_b[key]
    if descriptive:
        out_["descriptive"] = res_a["descriptive"]
    return out_


def _paper_exit(result: dict) -> int:
    codes = [1] if "error" in result else [_PAPER_EXIT.get(v["status"], 1) for k, v in result.items() if isinstance(v, dict)]
    return 1 if 1 in codes else 3 if 3 in codes else 0


@paper_app.command("run")
def paper_run(paths: list[str] = typer.Argument(..., help="one or more reproduction folders"),
              allow_execution: bool = typer.Option(False, "--allow-execution", help=_EXEC_HELP),
              descriptive: bool = typer.Option(False, "--descriptive", help="also run the opt-in descriptive check (an LLM call) on Track A"),
              check: Optional[list[str]] = typer.Option(None, "--check", help=CHECK_HELP + " or extraction (save a snapshot; one that checks use stays as it is). Naming descriptive opts in to its model call."),
              only: Optional[str] = typer.Option(None, help="original_code or recreation: run one track"),
              mode: str = typer.Option("full", help="for a new pass: full (to the local report) or review-targets (stop after the targets)"),
              extraction: Optional[str] = None, template: Optional[str] = typer.Option(None, help=_TEMPLATE_HELP), llm_profile: Optional[str] = None, llm_model: Optional[str] = None,
              targets_recipe: Optional[str] = typer.Option(None, help=_RECIPE_HELP),
              actions_recipe: Optional[str] = typer.Option(None, help="Recreation recipe for a new analysis plan. Existing steps are kept."),
              max_revisions: Optional[int] = typer.Option(None, min=0, max=5, help=_REVISION_HELP),
              select_passages: Optional[bool] = typer.Option(None, "--select-passages/--whole-paper", help=_PASSAGES_HELP),
              link_same_results: Optional[bool] = typer.Option(None, "--link-same-results/--no-link-same-results", help=_SAME_RESULTS_HELP),
              find_step_settings: Optional[bool] = typer.Option(None, "--find-step-settings/--no-find-step-settings", help=_STEP_SETTINGS_HELP),
              find_main_claims: Optional[bool] = typer.Option(None, "--find-main-claims/--no-find-main-claims", help=_MAIN_CLAIMS_HELP),
              compare_figures: Optional[bool] = typer.Option(None, "--compare-figures/--no-compare-figures", help=_FIGURES_HELP),
              agent_profile: Optional[str] = None, agent_model: Optional[str] = None):
    """Run chosen checks or the saved execution workflows. Descriptive needs explicit opt-in on each invocation.
    Reuses current results: options for a pass, --compare-figures included, don't apply to them (rc figures compare does it alone). Exit 3 on pauses, 1 on failures, 2 if unreachable."""
    if check and (only or descriptive):
        raise typer.BadParameter("use --check on its own to name all checks")
    if only not in (None, *PAPER_TRACKS):
        raise typer.BadParameter("only is original_code or recreation")
    if check and set(check) - {"computational", "descriptive", "recreation", "extraction"}:
        raise typer.BadParameter(CHECK_HELP + " or extraction")
    if mode not in ("full", "review-targets"):
        raise typer.BadParameter("mode is full or review-targets")
    body = _auto_body("start", mode.replace("-", "_"), allow_execution, extraction, template, targets_recipe, actions_recipe,
                      llm_profile, llm_model, agent_profile, agent_model, max_revisions,
                      select_passages, link_same_results, find_step_settings, find_main_claims, compare_figures)
    tracks = (only,) if only else None
    if check:
        descriptive = "descriptive" in check
        tracks = tuple(t for k, t in (("extraction", "extraction"), ("computational", "original_code"), ("recreation", "recreation")) if k in check)
    results = []
    for path in paths:
        r = _paper_run(path, body, tracks, descriptive, llm_profile, llm_model)
        results.append(r)
        parts = [f"{k} {v['status']}" + (f" [{v['problem']['code']}]" if (v.get("problem") or {}).get("code") else "")
                 for k, v in r.items() if isinstance(v, dict) and "status" in v]
        typer.echo(f"{r['paper']}: " + ("; ".join(parts) or f"error {(r.get('error') or {}).get('code')}"), err=True)
    typer.echo(json.dumps(results, indent=2, ensure_ascii=False))
    codes = [_paper_exit(r) for r in results]
    raise typer.Exit(1 if 1 in codes else 3 if 3 in codes else 0)


attempts_cli = typer.Typer(help="Track B: the blinded first attempt and the informed revisions that follow (attempts.json).",
                           no_args_is_help=True)
app.add_typer(attempts_cli, name="attempts")


def _changes(change: list[str]) -> list[dict]:
    out = []
    for c in change:
        basis, _, rest = c.partition(":")
        targets, _, note = rest.partition(":")
        if basis not in ("ambiguity", "departure", "correction") or not note.strip():
            raise typer.BadParameter(f"--change BASIS:TARGETS:NOTE with BASIS ambiguity, departure or correction: {c!r}")
        out.append({"basis": basis, "targets": [t for t in targets.split(",") if t], "note": note.strip()})
    return out


_CHANGE_HELP = ("BASIS:TARGETS:NOTE, repeatable. BASIS: ambiguity (the paper leaves it open), departure (departs from a method the paper "
                "states) or correction (fixes a coding error); TARGETS: comma-separated ids, may be empty")


@attempts_cli.command("show")
def attempts_show(pkg: str, as_json: bool = typer.Option(False, "--json", help="the record and its summary")):
    """First-attempt and latest counts, per-target changes and each revision's rationale."""
    v = call("GET", f"/packages/{pkg}/attempts")
    if as_json:
        out(v)
        return
    s = v["summary"]
    if not s:
        typer.echo("No attempts recorded yet. A coding agent started now joins the "
                   + ("first attempt; the record will say whether it was blinded (earlier code generation or runs make it 'not recorded')."
                      if v["stage"] == "first" else "next revision."))
        return
    typer.echo(s["headline"])
    for b in s["attempts"]:
        label = "first attempt" if b["kind"] == "first" else f"revision {b['number'] - 1}"
        counts = f"{b['matched']} of {b['total']} matched" if b["matched"] is not None else (b["run_status"] or "no outcome yet")
        why = "" if b["kind"] == "first" else f" · {b['rationale'] or 'no rationale recorded'}"
        typer.echo(f"  {b['number']}. {label} ({b['blinding_status']}): {counts}{why}")
    for c in s["changes"]:
        if c["change"] != "unchanged" or c["lost_in"]:
            lost = ", ".join(str(n - 1) for n in c["lost_in"] if not (c["change"] == "lost" and n == c["changed_in"]))
            typer.echo(f"  {c['target']}: {c['first'] or '—'} → {c['latest'] or '—'} ({c['change']}"
                       f"{', revision ' + str(c['changed_in'] - 1) if c['changed_in'] else ''}"
                       f"{'; stopped matching in revision ' + lost if lost else ''})")


@attempts_cli.command("revise")
def attempts_revise(pkg: str, rationale: str = typer.Option(..., help="why this revision is made"),
                    change: list[str] = typer.Option([], help=_CHANGE_HELP)):
    """Open an informed revision with its rationale (freezes an open first attempt as it stands)."""
    out(call("POST", f"/packages/{pkg}/attempts", {"rationale": rationale, "changes": _changes(change)}))


@attempts_cli.command("rationale")
def attempts_rationale(pkg: str, number: int, rationale: str = typer.Option(..., help="why this revision was made"),
                       change: list[str] = typer.Option([], help=_CHANGE_HELP)):
    """Record (or replace) the rationale of revision NUMBER (the attempt number; the first attempt is 1)."""
    out(call("PUT", f"/packages/{pkg}/attempts/{number}/rationale", {"rationale": rationale, "changes": _changes(change)}))


@app.command("verdict")
def verdict_cmd(pkg: str, as_json: bool = typer.Option(False, "--json", help="the whole verdict")):
    """Computational verdict with attribution and coverage."""
    v = call("GET", f"/packages/{pkg}/verdict", timeout=300)
    if as_json:
        out(v)
        return
    from .schemas.original_code import PackageVerdict
    from .verdict import STATUS_LABEL, headline
    typer.echo(headline(PackageVerdict.model_validate(v)))
    typer.echo(v["reason"])
    if v["basis"].get("attempt_job_id"):
        typer.echo(f"run {v['basis']['attempt_job_id']}")
    typer.echo("  ".join(f"{STATUS_LABEL[k]} {n}/{v['total_targets']}" for k, n in v["counts"].items()))
    for c in v["claims"]:
        basis = f" [{c['match_basis']}]" if c.get("match_basis") else ""
        typer.echo(" · ".join(filter(None, [f"{c['target_id']:6} {STATUS_LABEL[c['status']]}{basis}", c.get("blocker_code"), c["reason"], c.get("repeat_note")])))
    for b in v["blockers"]:
        typer.echo(f"blocker {b['code']} ({b['origin']}): {b['detail']}")
    for b in v.get("suggested_blockers") or []:
        typer.echo(f"suggested, not accepted: {b['code']}: {b['detail']}")


@app.command("endorse-verdict")
def endorse_verdict(pkg: str, expected: Path = typer.Argument(..., help="Reviewed verdict.json or saved output of rc verdict --json"),
                    reviewed_by: str = typer.Option(..., help="Your name, included in the report and archive")):
    """Endorse the overall Computational assessment after reviewing the method and exceptions. Regenerate the report afterwards."""
    out(call("PUT", f"/packages/{pkg}/verdict/review", {"expected": json.loads(read_text(expected)), "reviewed_by": reviewed_by}, timeout=300))


@app.command("coordinates")
def coordinates_cmd(pkg: str):
    """What each full text locates on the PDF: real figures and tables, and whether the PDF is confirmed."""
    out(call("GET", f"/packages/{pkg}/coordinates"))


@app.command("report")
def report_cmd(pkg: str, rounding: str = typer.Option("reported", help='"reported" or 0–10 decimals'),
               partial_units: int = typer.Option(5, min=0, max=9, help=_PARTIAL_HELP),
               open_: bool = typer.Option(False, "--open", help="open report.html in the browser")):
    """Create the report (report.html, comparison.json; original code: also verdict.json)."""
    r = call("PUT", f"/packages/{pkg}/report", _comparison_options(rounding, partial_units))
    out(r)
    if open_:
        import webbrowser

        webbrowser.open(Path(call("GET", f"/packages/{pkg}")["path"], r["path"]).as_uri())


interp = typer.Typer(help="Opt-in LLM-assisted interpretive reporting pass (separate from comparison.json and verdict.json).", no_args_is_help=True)
app.add_typer(interp, name="interpret")


@interp.command("run")
def interpret_run(pkg: str, profile: Optional[str] = typer.Option(None, help="LLM profile (rc profiles)"),
                  model: Optional[str] = typer.Option(None, help="override the profile's model"),
                  audience: Optional[str] = typer.Option(None, help="readers (default), authors or reviewers. Omit with --prompt-file."),
                  instructions: str = "", prompt_file: Optional[Path] = typer.Option(None, help="custom prompt template ('-' = stdin)"),
                  breaking: bool = _AI_BREAKING):
    """Interpret this paper’s current checks together. A Descriptive check also works without a report."""
    body = {"audience": audience, "profile": profile, "model": model, "instructions": instructions, "prompt": read_text(prompt_file)}
    out(call("PUT", f"/packages/{pkg}/interpretation", body, params=_meant(breaking), timeout=LLM_TIMEOUT))


@interp.command("preview")
def interpret_preview(pkg: str, profile: Optional[str] = typer.Option(None, help="LLM profile (rc profiles)"),
                      model: Optional[str] = typer.Option(None, help="override the profile's model"),
                      audience: Optional[str] = typer.Option(None, help="readers (default), authors or reviewers. Omit with --prompt-file."),
                      instructions: str = "", prompt_file: Optional[Path] = typer.Option(None, help="custom prompt template ('-' = stdin)")):
    """Show the prompt and command for the interpretive pass without calling an LLM."""
    body = {"audience": audience, "profile": profile, "model": model, "instructions": instructions, "prompt": read_text(prompt_file)}
    out(call("POST", f"/packages/{pkg}/interpretation:preview", body))


@interp.command("show")
def interpret_show(pkg: str, as_json: bool = typer.Option(False, "--json", help="full JSON response")):
    """Show the stored interpretive assessment."""
    data = call("GET", f"/packages/{pkg}/interpretation")
    if as_json:
        out(data)
        return
    it = data["interpretation"]
    if data.get("stale"):
        typer.echo(f"WARNING: STALE — {data.get('stale_reason')}", err=True)
    typer.echo(f"[{it['overall_assessment']}] (opt-in LLM-assisted · {it['provenance']['profile']} / {model_label(it['provenance']['model'], it['provenance'].get('model_used'))} · {vetting_label(it['provenance'].get('vetting'))})")
    typer.echo(it["executive_summary"])
    if it["claim_assessments"]:
        typer.echo("\nClaim assessments:")
        for c in it["claim_assessments"]:
            headline = " [HEADLINE]" if c["affects_headline_conclusion"] else ""
            typer.echo(f"  - {', '.join(c['target_ids'])} ({c['category']}, impact={c['impact']}{headline}): {c['title']}")
    if it["false_assurance_flags"]:
        typer.echo("\nFalse-assurance caveats:")
        for f in it["false_assurance_flags"]:
            typer.echo(f"  - {', '.join(f['target_ids'])} ({f['issue_type']}, impact={f['impact']}): {f['title']}")
    if it["paper_error_candidates"]:
        typer.echo("\nSuspected paper errors:")
        for e in it["paper_error_candidates"]:
            typer.echo(f"  - {', '.join(e['target_ids']) or 'paper'} (impact={e['impact']}): {e['title']}")
    if it["scope_and_limitations"]:
        typer.echo("\nScope and limitations:")
        for sc in it["scope_and_limitations"]:
            typer.echo(f"  - {sc['topic']} (impact={sc['impact']})\n    {sc['summary']}")


@interp.command("prompt")
def interpret_prompt(pkg: str, as_json: bool = typer.Option(False, "--json", help="full JSON response")):
    """Show the prompt the stored interpretive assessment was made with (saved locally with its LLM call)."""
    data = call("GET", f"/packages/{pkg}/interpretation/prompt")
    if as_json:
        out(data)
        return
    typer.echo(f"# {data['path']} · {data['template']} template{' with custom instructions' if data['instructions'] else ''}", err=True)
    typer.echo(data["prompt"])


@interp.command("rm")
def interpret_rm(pkg: str):
    """Remove interpretation.json and refresh report.html without it."""
    out(call("DELETE", f"/packages/{pkg}/interpretation"))


desc_cli = typer.Typer(
    help="Opt-in Descriptive reproducibility check (does the authors' code do what the paper says?).",
    no_args_is_help=True,
)
app.add_typer(desc_cli, name="descriptive")


_PAPER_BUDGET_HELP = "characters of paper text to send (default: paper_budget in the service config's descriptive table)"
_CODE_BUDGET_HELP = "characters of author scripts to send in total (default: code_budget in the service config's descriptive table)"


@desc_cli.command("run")
def descriptive_run(pkg: str, profile: Optional[str] = typer.Option(None, help="LLM profile (rc profiles)"),
                    model: Optional[str] = typer.Option(None, help="override the profile's model"),
                    instructions: str = "", prompt_file: Optional[Path] = typer.Option(None, help="custom prompt template ('-' = stdin)"),
                    paper_budget: Optional[int] = typer.Option(None, help=_PAPER_BUDGET_HELP),
                    code_budget: Optional[int] = typer.Option(None, help=_CODE_BUDGET_HELP), breaking: bool = _AI_BREAKING):
    """Run or replace the Descriptive reproducibility check (descriptive.json) and update report.html if current."""
    body = {"profile": profile, "model": model, "instructions": instructions, "prompt": read_text(prompt_file),
            "paper_budget": paper_budget, "code_budget": code_budget}
    out(call("PUT", f"/packages/{pkg}/descriptive", body, params=_meant(breaking), timeout=LLM_TIMEOUT))


@desc_cli.command("preview")
def descriptive_preview(pkg: str, profile: Optional[str] = typer.Option(None, help="LLM profile (rc profiles)"),
                        model: Optional[str] = typer.Option(None, help="override the profile's model"),
                        instructions: str = "", prompt_file: Optional[Path] = typer.Option(None, help="custom prompt template ('-' = stdin)"),
                        paper_budget: Optional[int] = typer.Option(None, help=_PAPER_BUDGET_HELP),
                        code_budget: Optional[int] = typer.Option(None, help=_CODE_BUDGET_HELP)):
    """Show the prompt and command for the descriptive reproducibility check without calling an LLM."""
    body = {"profile": profile, "model": model, "instructions": instructions, "prompt": read_text(prompt_file),
            "paper_budget": paper_budget, "code_budget": code_budget}
    out(call("POST", f"/packages/{pkg}/descriptive:preview", body))


@desc_cli.command("show")
def descriptive_show(pkg: str, as_json: bool = typer.Option(False, "--json", help="full JSON response")):
    """Show the stored Descriptive reproducibility check."""
    data = call("GET", f"/packages/{pkg}/descriptive")
    if as_json:
        out(data)
        return
    d = data["descriptive"]
    if data.get("stale"):
        typer.echo(f"WARNING: STALE — {data.get('stale_reason')}", err=True)
    if not data.get("in_report"):
        typer.echo("Note: not yet included in report.html (create or regenerate the report to include it).", err=True)
    coverage = d["coverage"]
    inspected, omitted = len(coverage["scripts"]), len(coverage["omitted"])
    label = "Full coverage of the selected sources" if coverage["complete"] else "Partial coverage"
    typer.echo(f"{label}. {inspected} script{'s' if inspected != 1 else ''} inspected, {omitted} omitted.")
    if coverage.get("paper_sources"):
        typer.echo("Paper sources: " + ", ".join(coverage["paper_sources"]))
    if not coverage["paper_complete"]:
        limit = f" (paper budget {coverage['budgets']['paper']:,} characters)" if coverage.get("budgets") else ""
        typer.echo(f"Only excerpts of the paper were inspected{limit}. Some reported analyses may be missing.")
    if omitted:
        typer.echo("An analysis marked “not found” may be in an omitted script.")
    for reason in coverage.get("dropped", []):
        typer.echo(reason)
    if coverage.get("omitted_citations"):
        typer.echo(f"Individual citations omitted · {coverage['omitted_citations']}")
    if coverage.get("repaired_citations"):
        typer.echo(f"Code citation ranges repaired · {coverage['repaired_citations']}")
    if coverage.get("dropped_questions"):
        typer.echo(f"Malformed or unverified questions omitted · {coverage['dropped_questions']}")
    from .schemas.descriptive import count_phrases

    shared = d.get("shared_differences", [])
    if d.get("policy") == "reprocrowd-descriptive/6":
        specific = sum(dim["status"] == "differs" for a in d["reported_analyses"] for dim in a["dimensions"])
        tally = "; ".join(count_phrases(d["counts"], len(shared), specific, material=" in the material inspected"))
    else:  # earlier checks counted analyses apart from the shared differences that affect them
        n = d["counts"]
        tally = (f"{n.get('consistent', 0)} consistent in the material inspected, {n.get('differs', 0)} {'differs' if n.get('differs') == 1 else 'differ'}, "
                 f"{n.get('not_found_in_code', 0)} not found in code, {n.get('unclear', 0)} unclear")
    typer.echo(
        f"Descriptive check ({d['provenance']['profile']} / {model_label(d['provenance']['model'], d['provenance'].get('model_used'))} · {vetting_label(d['provenance'].get('vetting'))} · code quotes {d['basis']['code_quotes']}): "
        f"{tally}"
    )
    typer.echo(d["summary"])
    if shared:
        typer.echo(f"Shared differences ({len(shared)})")
        for rule in shared:
            typer.echo(f"  Shared difference {rule['id']} · {rule['dimension']} · affects {', '.join(rule['affected_analyses'])}")
            typer.echo(f"    Paper · {rule['paper_says']}")
            typer.echo(f"    Code · {rule['code_does']}")
            for ev in rule["code_evidence"]:
                cell = f" (cell {ev['cell']})" if ev.get("cell") else ""
                typer.echo(f"    {ev['path']}{cell}:L{ev['line_start']}–L{ev['line_end']}")
    if d["reported_analyses"]:
        typer.echo("\nReported analyses:")
        for a in d["reported_analyses"]:
            dims = f" [{', '.join(a['differing_dimensions'])}]" if a["differing_dimensions"] else ""
            links = ", ".join(f"shared difference {k}" for k in a.get("shared_difference_ids", []))
            own = any(dim["status"] == "differs" for dim in a["dimensions"])
            suffix = (" apart from " if a["status"] == "consistent" else " · " if a["status"] == "differs" and not own
                      else " · also affected by ") + links if links else ""
            typer.echo(f"  - {a['id']} ({a['status']}{dims}{suffix}) · {a['title']}")
            for dim in a.get("shared_dimensions", []):
                typer.echo(f"    {dim['dimension']}: reported under shared difference {dim['shared_difference_id']}")
            if a.get("evidence_unverified"):
                typer.echo("    Analysis-level evidence unverified.")
            for dim in a["dimensions"]:
                if dim["status"] in ("unclear", "unverified"):
                    note = (dim.get("note") or "").strip() or "no note recorded"
                    typer.echo(f"    {dim['status'].capitalize()} ({dim['dimension']}): {note}")
    if d.get("data_corrections"):
        typer.echo("\nQuestions for the authors about the data (excluded from scoring)")
        for item in d["data_corrections"]:
            typer.echo(f"  - {item['question']} {item['description']} {item['paper_disclosure']}")
            for ev in item["code_evidence"]:
                cell = f" (cell {ev['cell']})" if ev.get("cell") else ""
                typer.echo(f"    {ev['path']}{cell}:L{ev['line_start']}–L{ev['line_end']}")
    if d["code_only"]:
        typer.echo(f"\nAdditional observations from the scripts ({len(d['code_only'])}, excluded from reported analysis counts):")
        for item in d["code_only"]:
            dim = f", {item['dimension']}" if item.get("dimension") else ""
            typer.echo(f"  - {item['id']} ({item['kind']}{dim}): {item['title']}")


@desc_cli.command("rm")
def descriptive_rm(pkg: str):
    """Remove descriptive.json and strip it from report.html."""
    out(call("DELETE", f"/packages/{pkg}/descriptive"))


@app.command("archive")
def archive_cmd(pkg: str, download: Optional[Path] = typer.Option(None, help="also save the ZIP here")):
    """Create the shareable ZIP with passage hashes and an eligible annotated PDF."""
    out(call("PUT", f"/packages/{pkg}/archive", timeout=None))
    if download:
        headers = {"Authorization": f"Bearer {_state['token']}"} if _state.get("token") else {}
        with ExitStack() as stack:
            try:
                r = stack.enter_context(httpx.stream("GET", f"{_state['url']}/packages/{pkg}/archive", headers=headers, timeout=None))
            except httpx.HTTPError as e:
                raise _unreachable(e) from None
            try:
                _check_response(r)
                with TemporaryDirectory(dir=download.parent, prefix=".reprocrowd-") as tmp:
                    partial = Path(tmp) / download.name
                    with partial.open("wb") as f:
                        for chunk in r.iter_bytes():
                            f.write(chunk)
                    partial.replace(download)
            except httpx.HTTPError as e:
                typer.echo(f"download interrupted: {e}", err=True)
                raise typer.Exit(1) from None
        typer.echo(f"saved {download}", err=True)


@app.command("check-zip")
def check_zip(path: Path):
    """Check a shareable ZIP offline: its datapackage.json, licenses.json, inputs.json and excluded-files.json describe exactly the
    files it holds, with their sizes and SHA-256. Needs no server."""
    from .zip_inventory import check
    problems = check(path)
    for p in problems:
        typer.echo(p, err=True)
    if problems:
        raise typer.Exit(1)
    typer.echo(f"{path}: the inventories match the files")


@app.command()
def submit(pkg: str, note: str = "", open_: bool = typer.Option(True, "--open/--no-open", help="open the confirmation page in the browser")):
    """Submit the archive to the package database; confirm it in the browser."""
    sub = call("POST", f"/packages/{pkg}/submissions", {"note": note}, timeout=None)
    out(sub)
    typer.echo(f"Confirm the submission at {sub['finish_url']} (until {sub['expires']}); `rc submission {pkg} {sub['id']}` checks it.", err=True)
    if open_:
        import webbrowser

        webbrowser.open(sub["finish_url"])


@app.command()
def submission(pkg: str, sub: Optional[str] = typer.Argument(None)):
    """List submissions, or refresh one's status from the database."""
    out(call("GET", f"/packages/{pkg}/submissions" + (f"/{sub}" if sub else "")))


@app.command()
def agents():
    """Configured coding-agent profiles."""
    out(call("GET", "/agent-profiles"))


agent_commands = typer.Typer(help="Inspect coding-agent calls without executing them.", no_args_is_help=True)
app.add_typer(agent_commands, name="agent")
llm_commands = typer.Typer(help="Inspect target/action extraction calls without executing them (default prompt, whole extraction; "
                                "scoped or custom-prompt runs differ).", no_args_is_help=True)
app.add_typer(llm_commands, name="llm")


@agent_commands.command("preview")
def agent_preview(pkg: str, profile: Optional[str] = None, model: Optional[str] = None,
                  exec_: bool = typer.Option(True, "--exec/--no-exec"), instructions: str = ""):
    out(call("POST", f"/packages/{pkg}/jobs:preview", {"type": "codegen", "profile": profile, "model": model,
             "allow_exec": exec_, "instructions": instructions}))


@llm_commands.command("preview")
def llm_preview(pkg: str, extraction: str, kind: str = typer.Option("targets", help="targets or actions"),
                profile: Optional[str] = None, model: Optional[str] = None, instructions: str = ""):
    if kind not in ("targets", "actions"):
        raise typer.BadParameter("kind must be targets or actions")
    out(call("POST", f"/packages/{pkg}/{kind}/runs:preview", {"extraction": extraction, "profile": profile,
             "model": model, "instructions": instructions}))


zen = typer.Typer(help="Deposits on Zenodo. The token comes from $REPROCROWD_ZENODO_TOKEN, else the service's [zenodo] token.",
                  no_args_is_help=True)
app.add_typer(zen, name="zenodo")


def _zauth(body: dict | None = None) -> dict:
    body = dict(body or {})
    if os.environ.get("REPROCROWD_ZENODO_TOKEN"):
        body["zenodo_token"] = os.environ["REPROCROWD_ZENODO_TOKEN"]
    return body


@zen.command("status")
def zen_status(sandbox: Optional[bool] = typer.Option(None, "--sandbox/--production")):
    """The Zenodo server deposits go to, and whether it is reachable."""
    out(call("GET", "/zenodo", params={} if sandbox is None else {"sandbox": sandbox}))


@zen.command("verify")
def zen_verify(sandbox: Optional[bool] = typer.Option(None, "--sandbox/--production")):
    """Check the Zenodo access token."""
    out(call("POST", "/zenodo:verify-token", _zauth({"sandbox": sandbox})))


@zen.command("records")
def zen_records(doi: str, sandbox: Optional[bool] = typer.Option(None, "--sandbox/--production")):
    """Published ReproCrowd records for a paper."""
    out(call("GET", "/zenodo/records", params={"doi": doi, **({} if sandbox is None else {"sandbox": sandbox})}))


def _deposit_options(note: str, exclude: Optional[list[str]], include_all: bool, creator: Optional[list[str]], orcid: Optional[list[str]],
                     affiliation: Optional[list[str]], community: Optional[str]) -> dict:
    body: dict[str, Any] = {"note": note}
    if include_all:
        body["exclude"] = []
    elif exclude:
        body["exclude"] = exclude
    if creator:
        body["creators"] = [{"name": n, **({"orcid": orcid[i]} if orcid and i < len(orcid) and orcid[i] else {}),
                             **({"affiliation": affiliation[i]} if affiliation and i < len(affiliation) and affiliation[i] else {})}
                            for i, n in enumerate(creator)]
    if community is not None:
        body["community"] = community
    return body


_EXCLUDE = typer.Option(None, "--exclude", help="leave out inputs; by default omitted if their licence restricts redistribution")
_ALL = typer.Option(False, "--include-all", help="upload every file in the shareable ZIP")
_CREATOR = typer.Option(None, "--creator", help='"Family, Given" (repeatable; default: [zenodo] creators)')
_ORCID = typer.Option(None, "--orcid", help="ORCID of the creator at the same position")
_AFFIL = typer.Option(None, "--affiliation", help="affiliation of the creator at the same position")


@zen.command("preview")
def zen_preview(pkg: str, note: str = "", exclude: Optional[list[str]] = _EXCLUDE, include_all: bool = _ALL, creator: Optional[list[str]] = _CREATOR,
                orcid: Optional[list[str]] = _ORCID, affiliation: Optional[list[str]] = _AFFIL, community: Optional[str] = None):
    """Show the metadata and files a deposit would send."""
    out(call("POST", f"/packages/{pkg}/deposits:preview", _deposit_options(note, exclude, include_all, creator, orcid, affiliation, community), timeout=None))


@zen.command("deposit")
def zen_deposit(pkg: str, note: str = "", exclude: Optional[list[str]] = _EXCLUDE, include_all: bool = _ALL, creator: Optional[list[str]] = _CREATOR,
                orcid: Optional[list[str]] = _ORCID, affiliation: Optional[list[str]] = _AFFIL, community: Optional[str] = None,
                sandbox: Optional[bool] = typer.Option(None, "--sandbox/--production"),
                publish: bool = typer.Option(False, help="publish at once (registers the DOI for good)")):
    """Upload the package to Zenodo as a draft (or publish it with --publish)."""
    body = _zauth(_deposit_options(note, exclude, include_all, creator, orcid, affiliation, community)) | {"sandbox": sandbox, "publish": publish}
    d = call("POST", f"/packages/{pkg}/deposits", body, timeout=None)
    out(d)
    if d["status"] == "draft":
        typer.echo(f"Draft at {d['url']} (reserved DOI {d.get('doi')}); publish it there or with `rc zenodo publish {pkg} {d['id']}`.", err=True)


@zen.command("list")
def zen_list(pkg: str):
    """Deposits of a package."""
    out(call("GET", f"/packages/{pkg}/deposits"))


@zen.command("refresh")
def zen_refresh(pkg: str, dep: str):
    """Update a deposit's status from Zenodo."""
    out(call("POST", f"/packages/{pkg}/deposits/{dep}:refresh", _zauth()))


@zen.command("publish")
def zen_publish(pkg: str, dep: str, yes: bool = typer.Option(False, "--yes", help="don't ask"),
                creator: Optional[str] = typer.Option(None, "--creator", help='responsible submitter, "Family, Given" (default: the draft\'s first creator)'),
                orcid: Optional[str] = typer.Option(None, "--orcid", help="the responsible submitter's ORCID iD (required to publish)"),
                affiliation: Optional[str] = typer.Option(None, "--affiliation", help="the responsible submitter's affiliation")):
    """Publish a draft deposit (registers the DOI; it can't be deleted afterwards). The responsible submitter needs an ORCID iD."""
    d = call("GET", f"/packages/{pkg}/deposits/{dep}")
    first = (d.get("creators") or [{}])[0]
    if orcid and not creator and not first.get("name"):
        raise typer.BadParameter("name the responsible submitter with --creator")
    same = not creator or creator == first.get("name")  # the draft's first creator: keep what isn't given again
    base = {k: v for k, v in first.items() if k in ("orcid", "affiliation") and v} if same else {}
    sub = {**base, "name": creator or first.get("name"), **({"orcid": orcid} if orcid else {}),
           **({"affiliation": affiliation} if affiliation else {})} if orcid or creator or affiliation else None
    who = sub or first
    typer.echo(f"Record: {d.get('title')}\n  {d.get('url')} (reserved DOI {d.get('doi')})\n"
               f"Responsible submitter: {who.get('name')} (ORCID iD {who.get('orcid') or 'missing'}; entered by you, not confirmed by ORCID sign-in)", err=True)
    if not yes:
        typer.confirm("Publishing registers the DOI, and the record can't be deleted afterwards. Publish?", abort=True)
    out(call("POST", f"/packages/{pkg}/deposits/{dep}:publish", _zauth({"submitter": sub} if sub else None), timeout=None))


@zen.command("discard")
def zen_discard(pkg: str, dep: str):
    """Delete a draft deposit on Zenodo."""
    out(call("POST", f"/packages/{pkg}/deposits/{dep}:discard", _zauth()))


pilot = typer.Typer(help="GitHub pilot submissions (an issue per reproduction, a pre-release per run; unreviewed; any GitHub account). The token comes "
                         "from $REPROCROWD_GITHUB_TOKEN, else `gh auth token` (after `gh auth login`), else the service's [github] token.",
                    no_args_is_help=True)
app.add_typer(pilot, name="pilot")


def _github_token() -> str | None:
    """Read client-side and sent with the request; never printed or stored."""
    if os.environ.get("REPROCROWD_GITHUB_TOKEN"):
        return os.environ["REPROCROWD_GITHUB_TOKEN"]
    import shutil
    import subprocess

    if shutil.which("gh"):
        try:
            r = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"], capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired:
            return None
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    return None


def _pilot_body(repo: Optional[str], note: str = "", exclude: Optional[list[str]] = None, include_all: bool = False,
                synthetic: bool = False, token: bool = False) -> dict:
    body: dict[str, Any] = {"note": note, "synthetic": synthetic}
    if repo:
        body["repo"] = repo
    if include_all:
        body["exclude"] = []
    elif exclude:
        body["exclude"] = exclude
    if token and (t := _github_token()):
        body["github_token"] = t
    return body


_REPO = typer.Option(None, "--repo", help="owner/name; default: the service's [github] pilots_repo")
_SYNTH = typer.Option(False, "--synthetic", help="label it as a synthetic test fixture")


@pilot.command("status")
def pilot_status():
    """Where pilot submissions go, and the licence policy."""
    out(call("GET", "/github-pilots"))


@pilot.command("check")
def pilot_check(repo: Optional[str] = _REPO):
    """Check that your GitHub login can submit to the pilots repository, and where your files would go (writes nothing)."""
    body = {k: v for k, v in _pilot_body(repo, token=True).items() if k in ("repo", "github_token")}
    r = call("POST", "/github-pilots:check", body)
    out(r)
    if not r.get("can_submit"):
        raise typer.Exit(1)


@pilot.command("preview")
def pilot_preview(pkg: str, note: str = "", exclude: Optional[list[str]] = _EXCLUDE, include_all: bool = _ALL, repo: Optional[str] = _REPO,
                  synthetic: bool = _SYNTH):
    """Show what a submission would send (issue title, labels, files with hashes, licences); contacts no GitHub endpoint."""
    out(call("POST", f"/packages/{pkg}/pilots:preview", _pilot_body(repo, note, exclude, include_all, synthetic), timeout=None))


@pilot.command("submit")
def pilot_submit(pkg: str, note: str = "", exclude: Optional[list[str]] = _EXCLUDE, include_all: bool = _ALL, repo: Optional[str] = _REPO,
                 synthetic: bool = _SYNTH):
    """Submit the current archive as a pilot run. Safe to repeat: a retry resumes and creates nothing twice."""
    p = call("POST", f"/packages/{pkg}/pilots", _pilot_body(repo, note, exclude, include_all, synthetic, token=True), timeout=None)
    out(p)
    where = f"run v{p['version']}, {p['release_url']}" if p["status"] == "published" else f"files {p['files_url']}; the pilots repository copies them shortly"
    typer.echo(f"{p['reproduction_id']}: issue {p['issue_url']} · {where}", err=True)


@pilot.command("records")
def pilot_records(doi: str, repo: Optional[str] = _REPO):
    """Pilot issues for a paper in the pilots repository, by anyone (public search, no login)."""
    out(call("GET", "/github-pilots/records", params={"doi": doi, **({"repo": repo} if repo else {})}))


@pilot.command("list")
def pilot_list(pkg: str):
    """Pilot submissions of a package."""
    out(call("GET", f"/packages/{pkg}/pilots"))


job_app = typer.Typer(help="Jobs (code generation, runs, dependency installs, assistant): list, show, events, log, cancel.", no_args_is_help=True)
app.add_typer(job_app, name="job")


@job_app.command("list")
def job_list(pkg: str):
    for j in call("GET", f"/packages/{pkg}/jobs"):
        typer.echo(f"{j['id']}  {j['type']:8} {j['status']:11} {j['created_at']}")


@job_app.command("show")
def job_show(pkg: str, job: str):
    out(call("GET", f"/packages/{pkg}/jobs/{job}"))


@job_app.command("events")
def job_events(pkg: str, job: str, after: int = 0, follow_: bool = typer.Option(False, "--follow", "-f", help="keep printing until the job ends")):
    if follow_:
        summarize(follow(pkg, job, after) or call("GET", f"/packages/{pkg}/jobs/{job}"))
    else:
        for e in call("GET", f"/packages/{pkg}/jobs/{job}/events", params={"after": after}):
            show_event(e)


@job_app.command("log")
def job_log(pkg: str, job: str):
    """Raw stdout of the job."""
    out(call("GET", f"/packages/{pkg}/jobs/{job}/stdout", raw=True))


@job_app.command("cancel")
def job_cancel(pkg: str, job: str):
    out(call("DELETE", f"/packages/{pkg}/jobs/{job}"))


@app.command("files")
def files_cmd(pkg: str):
    """Files in the package folder, most recently modified first."""
    for f in call("GET", f"/packages/{pkg}/files"):
        typer.echo(f"{f['kind'] or 'untracked':10} {f['size']:>10}  {f['path']}")


@app.command()
def sync(pkg: str):
    """Register files created or changed outside the API (agents, manual edits)."""
    out(call("POST", f"/packages/{pkg}:sync"))


extraction_cli = typer.Typer(help="Run, show or cancel paper-only extraction. Export, inspect, import or deposit Extraction packages.", no_args_is_help=True)
app.add_typer(extraction_cli, name="extraction")


snapshot_cli = typer.Typer(help="Freeze and reuse local paper extractions.", no_args_is_help=True)
extraction_cli.add_typer(snapshot_cli, name="snapshot")


@snapshot_cli.command("take")
def snapshot_take(pkg: str, force: bool = typer.Option(False, "--force", help="Issue a new number even for unchanged content.")):
    out(call("POST", f"/packages/{pkg}/extraction/snapshots", params={"force": force}))


@snapshot_cli.command("list")
def snapshot_list(pkg: str):
    out(call("GET", f"/packages/{pkg}/extraction/snapshots"))


@snapshot_cli.command("show")
def snapshot_show(pkg: str, number: int):
    out(call("GET", f"/packages/{pkg}/extraction/snapshots/{number}"))


@snapshot_cli.command("apply")
def snapshot_apply(pkg: str, source_package: str, number: int,
                   overwrite: bool = typer.Option(False, "--overwrite", help="Replace existing targets and hand edits."),
                   breaking: bool = _BREAKING):
    """Apply snapshot NUMBER from SOURCE_PACKAGE to PKG. Not for a check of a paper: see `rc extraction use`."""
    out(call("POST", f"/packages/{pkg}/extraction/snapshots:apply",
             {"source_package": source_package, "number": number, "overwrite": overwrite}, params=_meant(breaking)))


@extraction_cli.command("run")
def extraction_run(pkg: str, extraction: Optional[str] = typer.Option(None, help="the parsed text to read, when there are several"),
                   targets_recipe: Optional[str] = typer.Option(None, help="the recipe that extracts the targets"),
                   select_passages: bool = typer.Option(True, help="ask a model first which passages to read"),
                   link_same_results: bool = typer.Option(True, help="link the numbers that report the same result"),
                   find_main_claims: bool = typer.Option(True, help="find the paper's main claims"),
                   profile: Optional[str] = typer.Option(None, help="LLM profile"),
                   model: Optional[str] = typer.Option(None, help="override the profile's model"),
                   breaking: bool = _BREAKING):
    """Extract what is missing. Run it again to go on after a stop: finished parts are kept."""
    out(call("POST", f"/packages/{pkg}/extraction", {
        "extraction": extraction, "targets_recipe": targets_recipe, "select_passages": select_passages, "link_same_results": link_same_results,
        "find_main_claims": find_main_claims, "llm_profile": profile, "llm_model": model}, params=_meant(breaking), timeout=LLM_TIMEOUT))


@extraction_cli.command("show")
def extraction_show(pkg: str):
    """What was extracted, as it holds now, with a hash of its content. Calls no model."""
    out(call("GET", f"/packages/{pkg}/extraction"))


@extraction_cli.command("shared")
def extraction_shared(pkg: str):
    """For a check, whether it uses the paper's extraction as it is now. For the extraction, which checks a change makes out of date."""
    out(call("GET", f"/packages/{pkg}/extraction/shared"))


@extraction_cli.command("use")
def extraction_use(pkg: str):
    """Bring a check up to date with the paper's extraction. Its earlier results stay, out of date until you run it again."""
    out(call("POST", f"/packages/{pkg}/extraction:use", timeout=LLM_TIMEOUT))


@extraction_cli.command("cancel")
def extraction_cancel(pkg: str):
    """Stop a running extraction. Finished parts stay."""
    out(call("POST", f"/packages/{pkg}/extraction:cancel"))


@extraction_cli.command("evaluate")
def extraction_evaluate(
    pkg: str,
    reference: Path = typer.Option(..., "--reference", help="path to an external extraction reference JSON"),
    snapshot: Optional[int] = typer.Option(None, "--snapshot", help="snapshot number to evaluate instead of live extraction"),
):
    """Score the live extraction or a snapshot deterministically against an external reference JSON."""
    given = reference.expanduser()
    if given.is_symlink():
        typer.echo("error reference_invalid: reference file must be a regular file (not a symlink)", err=True)
        raise typer.Exit(1)
    body: dict[str, Any] = {"reference_path": str(given.resolve())}
    if snapshot is not None:
        body["snapshot"] = snapshot
    out(call("POST", f"/packages/{pkg}/extraction:evaluate", body))


@extraction_cli.command("export")
def extraction_export(
    pkg: str,
    no_plan: bool = typer.Option(False, "--no-plan", help="Export targets only without analysis_plan.json"),
):
    """Export a standalone Extraction ZIP (no analysis run or report required)."""
    out(call("PUT", f"/packages/{pkg}/extraction-archive", params={"include_plan": not no_plan}, timeout=None))


@extraction_cli.command("inspect")
def extraction_inspect(zip_path: Path):
    """Validate and inspect a standalone Extraction ZIP offline."""
    from . import extraction_archive
    from .errors import ApiError

    given = zip_path.expanduser()
    if given.is_symlink():
        typer.echo("error extraction_archive_invalid: extraction archive must be a regular file (not a symlink)", err=True)
        raise typer.Exit(1)
    try:
        out(extraction_archive.inspect(given.resolve()))
    except ApiError as e:
        typer.echo(f"error {e.code}: {e.message}", err=True)
        raise typer.Exit(1) from None


@extraction_cli.command("import")
def extraction_import(
    pkg: str,
    zip_path: Path,
    doi: Optional[str] = typer.Option(None, "--doi", help="Upstream extraction package DOI"),
    url: Optional[str] = typer.Option(None, "--url", help="Upstream extraction package URL"),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace existing targets in the package"),
    note: str = typer.Option("", "--note", help="Optional import note"),
    breaking: bool = _BREAKING,
):
    """Import a standalone Extraction ZIP into a downstream package."""
    given = zip_path.expanduser()
    if given.is_symlink():
        typer.echo("error extraction_archive_invalid: extraction archive must be a regular file (not a symlink)", err=True)
        raise typer.Exit(1)
    body: dict[str, Any] = {"zip_path": str(given.resolve()), "overwrite": overwrite, "note": note}
    if doi:
        body["source_doi"] = doi
    if url:
        body["source_url"] = url
    out(call("POST", f"/packages/{pkg}/extraction:import", body, params=_meant(breaking), timeout=None))


@extraction_cli.command("zenodo-preview")
def extraction_zenodo_preview(
    pkg: str,
    note: str = typer.Option("", "--note", help="Optional deposit description note"),
    creator: Optional[list[str]] = _CREATOR,
    orcid: Optional[list[str]] = _ORCID,
    affiliation: Optional[list[str]] = _AFFIL,
    community: Optional[str] = typer.Option(None, "--community", help="Zenodo community slug"),
):
    """Preview a standalone Extraction deposit on Zenodo without contacting Zenodo."""
    body = _deposit_options(note, None, False, creator, orcid, affiliation, community)
    body.pop("exclude", None)
    out(call("POST", f"/packages/{pkg}/extraction-deposits:preview", body, timeout=None))


@extraction_cli.command("zenodo-deposit")
def extraction_zenodo_deposit(
    pkg: str,
    note: str = typer.Option("", "--note", help="Optional deposit description note"),
    creator: Optional[list[str]] = _CREATOR,
    orcid: Optional[list[str]] = _ORCID,
    affiliation: Optional[list[str]] = _AFFIL,
    community: Optional[str] = typer.Option(None, "--community", help="Zenodo community slug"),
    sandbox: Optional[bool] = typer.Option(None, "--sandbox/--production", help="Use Zenodo sandbox or production"),
    publish: bool = typer.Option(False, "--publish", help="Publish immediately (permanent DOI)"),
):
    """Deposit a standalone Extraction archive on Zenodo (draft by default)."""
    opts = _deposit_options(note, None, False, creator, orcid, affiliation, community)
    opts.pop("exclude", None)
    body = _zauth(opts) | {"sandbox": sandbox, "publish": publish}
    out(call("POST", f"/packages/{pkg}/extraction-deposits", body, timeout=None))


def main() -> None:
    app()


if __name__ == "__main__":
    main()
