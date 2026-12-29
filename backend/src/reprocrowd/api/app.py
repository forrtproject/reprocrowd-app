"""The HTTP API. Run with ``rc serve``; interactive docs at /docs (Swagger UI) and /redoc.

Conventions: versioned under /v1; JSON bodies; errors are RFC 9457 problem details; POST creates (201 +
Location), PUT replaces explicitly, PATCH is a JSON merge patch, DELETE returns 204; every package-scoped
response carries the package's ETag, and unsafe requests may send If-Match (412 on mismatch).
"""

import asyncio
from contextlib import asynccontextmanager
from ipaddress import ip_address
import logging
import os
import re
import secrets
import uuid
from urllib.parse import urlencode
from dataclasses import asdict
from pathlib import Path as FsPath
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, FastAPI, Header, Path, Query, Request, Response, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import TypeAdapter, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..schemas.attempts import Attempt
from ..schemas.evidence import ExecutionEvidence
from ..schemas.history import HistoryComponent, HistoryList
from .. import history, package_provenance, recipes
from ..schemas.package_provenance import BaselineDiff, PackageProvenance
from ..schemas.exports import ResultsSchema
from ..schemas.extraction_package import ExtractionArchiveInfo, UpstreamExtraction
from ..schemas.paper_index import PaperIndex
from ..schemas.original_code import AttestationsFile, DiscoveryReport, EntrypointSpec, FigureAttestation, OriginalCodeSpec, PackageVerdict, RepairPatch, RepairsFile, VerdictReview
from .. import ai_settings, attempts, attestations, automation, evidence, extraction_archive, extraction_eval, extraction_stage, extractor, figure_check, lifecycle, lint, paper_index, providers, sandbox, shared_extraction, stages, usage, verdict, versions, writer
from .. import API_VERSION, __version__, acquire, papers, openalex, paper_export, paper_sharing, pilots, zenodo, codegen, coordinates, curation, database, deps, descriptive, discovery, figures, interpretation, report, run, extractions, files, fulltexts, inputs, jobs, llm, main_claims, metadata, original_code, original_code_agent, repairs, same_results, scripts, step_settings
from .. import config
from ..config import resolve_effort, resolve_model, settings
from ..activity import activity as package_activity
from ..errors import ApiError, conflict, not_found, request_errors
from ..extractions import Scope
from ..identifiers import parse_identifier
from ..library import Workspace
from ..package import MANIFEST, Package, Registry
from ..events import read_events
from ..schemas.descriptive import DescriptiveBudgets
from ..schemas.document import Document
from ..schemas.comparison import Comparison, CompareSettings
from ..schemas.jobs import Job, JobEvent
from ..schemas.manifest import RESOURCE_NAME, ArchiveInfo, GithubPilot, PaperSharing, Resource, Submission, ZenodoDeposit
from ..validation import ValidationReport, validate_package
from . import models as M
from .problems import CATALOG, STATUS_CODES, Problem, ProblemType, problem_types

log = logging.getLogger("reprocrowd")

TAGS = [
    {"name": "service", "description": "Health, configured LLM profiles, script templates, problem types."},
    {"name": "packages", "description": "Create, list and validate packages. A package is a folder with a Frictionless `datapackage.json`."},
    {"name": "papers", "description": "A reproduction folder: one paper's Track A and Track B packages side by side, linked by `paper.json`."},
    {"name": "metadata", "description": "OpenAlex metadata of the package's work."},
    {"name": "fulltexts", "description": "Full-text files (PDF, TEI, JATS, Docling JSON), accepted after an integrity check."},
    {"name": "extractions", "description": "Full texts in the common document schema: parsed, or reconciled by an LLM."},
    {"name": "inputs", "description": "Input files of the reproduction (data / code / other)."},
    {"name": "targets", "description": "Results to reproduce: added by hand or extracted by an LLM, with non-destructive edits."},
    {"name": "original-code", "description": "Track A: the authors' own code. Static discovery, entrypoints and extraction mappings, and repairs."},
    {"name": "actions", "description": "Analysis steps described in the paper (the former analysis plan)."},
    {"name": "script", "description": "Master-script templates rendered from targets and actions."},
    {"name": "jobs", "description": "Long-running work (coding agent, pipeline run) followed asynchronously, with live progress events."},
    {"name": "automation", "description": "Full AI: the existing steps in order, up to the local report, pausing where a person is needed."},
    {"name": "comparison", "description": "Reproduced results compared with the targets."},
    {"name": "report", "description": "The reproduction report and the ZIP of the package."},
    {"name": "database", "description": "Submission to the package database (optional)."},
    {"name": "zenodo", "description": "Deposits on Zenodo: a draft with the package ZIP and a reserved DOI, published in a separate step."},
    {"name": "pilots", "description": "GitHub pilot submissions: an issue per reproduction, a pre-release with the files per run, open to any GitHub account. Unreviewed."},
]

@asynccontextmanager
async def lifespan(_app: FastAPI):
    from .. import staging

    await run_in_threadpool(staging.sweep)  # staged Track B workspaces a stopped service left behind
    lifecycle.start_accepting()
    try:
        yield
    finally:
        await run_in_threadpool(lifecycle.stop_all)  # no workflow, conversion or job outlives the service


app = FastAPI(
    lifespan=lifespan,
    title="ReproCrowd API",
    version=__version__,
    summary="Build computational-reproducibility packages for scholarly papers.",
    description=__doc__,
    openapi_tags=TAGS,
)


# ---------- errors (RFC 9457) ----------


def problem(request: Request, status: int, code: str, detail: str, extra: Any = None) -> JSONResponse:
    body: dict[str, Any] = {
        "type": f"/v1/problems/{code}",
        "title": CATALOG.get(code, (status, code))[1],
        "status": status,
        "detail": detail,
        "instance": request.scope["path"],
        "code": code,
        "request_id": getattr(request.state, "request_id", None),
    }
    if isinstance(extra, dict):
        body |= {k: v for k, v in extra.items() if k not in body}
    elif extra is not None:
        body["details"] = extra
    return JSONResponse(body, status_code=status, media_type="application/problem+json")


@app.exception_handler(ApiError)
async def _api_error(request: Request, e: ApiError):
    return problem(request, e.status, e.code, e.message, e.details)


@app.exception_handler(RequestValidationError)
async def _request_invalid(request: Request, e: RequestValidationError):
    errors = request_errors(e)
    return problem(request, 422, "target_contradiction" if any(e["type"] == "target_contradiction" for e in errors) else "request_invalid", "the request doesn't match the API schema", {"errors": errors})


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, e: StarletteHTTPException):
    return problem(request, e.status_code, STATUS_CODES.get(e.status_code, "not_found" if e.status_code == 404 else "request_invalid"), str(e.detail))


@app.exception_handler(Exception)
async def _unexpected(request: Request, e: Exception):
    log.exception("unhandled error")
    return problem(request, 500, "internal_error", f"{type(e).__name__}: {e}")


def errors(*codes: str) -> dict[int | str, dict[str, Any]]:
    """OpenAPI documentation of the problem responses an endpoint can return."""
    out: dict[int | str, dict[str, Any]] = {}
    for code in codes:
        status, title = CATALOG[code]
        entry = out.setdefault(status, {"model": Problem, "content": {"application/problem+json": {}}, "description": ""})
        entry["description"] = "; ".join(filter(None, [entry["description"], f"`{code}`: {title}"]))
    return out


# ---------- request id, ETag, auth ----------

PKG_PATH = re.compile(r"^/v1/packages/([^/:]+)")


# Successful package writes count by default. Jobs, reports, sync and automation
# decide at their call sites, where the validated options and outcome are known.
PACKAGE_ROUTE = "/v1/packages/{pkg}"
KEEPS_PURE_AI = {
    ("POST", "/provenance:restore-baseline"),
    ("DELETE", ""), ("POST", "/metadata"), ("PUT", "/metadata"), ("PUT", "/paper-sharing"), ("DELETE", "/paper-sharing"),
    ("POST", "/original-code:discover"), ("POST", "/targets:freeze"), ("DELETE", "/jobs/{job}"),
    ("POST", "/automation"), ("POST", "/automation:cancel"), ("DELETE", "/automation"),
    ("POST", "/jobs"), ("PUT", "/report"), ("POST", ":sync"),
    ("PUT", "/verdict/review"), ("PUT", "/figures/{target}/attestation"),
    ("POST", "/figures/comparison"), ("PUT", "/figures/{target}"), ("PUT", "/figures"),
    ("PUT", "/interpretation"), ("DELETE", "/interpretation"), ("PUT", "/descriptive"), ("DELETE", "/descriptive"),
    ("PUT", "/archive"), ("POST", "/submissions"), ("POST", "/deposits"), ("POST", "/deposits/{dep}:refresh"),
    ("POST", "/deposits/{dep}:publish"), ("POST", "/deposits/{dep}:discard"), ("POST", "/pilots"),
    ("POST", "/extraction/snapshots"), ("POST", "/extraction/snapshots:apply"), ("POST", "/extraction:use"),
    ("POST", "/extraction"), ("POST", "/extraction:cancel"), ("POST", "/extraction:evaluate"),
    ("PUT", "/extraction-archive"), ("POST", "/extraction-deposits:preview"), ("POST", "/extraction-deposits"),
}


def _record_person(request: Request) -> None:
    route = getattr(request.scope.get("route"), "path", "")
    if not route.startswith(PACKAGE_ROUTE) or route.endswith(":preview"):
        return
    path = route.removeprefix(PACKAGE_ROUTE)
    if (request.method, path) in KEEPS_PURE_AI:
        return
    pkg = request.state.package
    area = re.split("[/:]", path.lstrip("/"), maxsplit=1)[0]
    if area in {"fulltexts", "extractions", "inputs", "acquire"}:
        if pkg.resources_changed:
            package_provenance.record_person_change(pkg, "inputs", "inputs_changed")
    elif area in {"targets", "actions", "attempts", "original-code", "script"} and request.method in {"PATCH", "PUT"} and not pkg.resources_changed:
        return
    elif area in {"script", "original-code", "repairs"}:
        package_provenance.record_person_change(pkg, "code", "changed_by_person")
    elif area in {"attempts", "figures", "verdict"}:
        package_provenance.record_person_change(pkg, "run", "changed_by_person")
    elif area == "report":
        package_provenance.record_person_change(pkg, "report", "changed_by_person")
    else:
        rerun = request.method == "POST" and (path.endswith("/runs") or path in ("/same-results", "/main-claims", "/step-settings"))
        package_provenance.record_person_change(pkg, "extraction", "rerun_by_person" if rerun else "changed_by_person")


_LOCAL = r"(?:127\.0\.0\.1|localhost|\[::1\])"
_LOCAL_HOST = re.compile(rf"(?:{_LOCAL}|testserver)(?::[0-9]+)?", re.I | re.ASCII)
_LOCAL_ORIGIN = re.compile(rf"https?://{_LOCAL}(?::[0-9]+)?", re.I | re.ASCII)


def _loopback(request: Request) -> bool:
    # Uvicorn's local socket reflects --host even when it overrides server.host.
    server = request.scope.get("server")
    if server:
        try:
            return ip_address(server[0]).is_loopback
        except ValueError:  # in-process transport, e.g. TestClient
            pass
    host = settings().host
    try:
        return ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def _reject_request(request: Request) -> JSONResponse | None:
    hosts = request.headers.getlist("host")
    if _loopback(request) and (len(hosts) != 1 or not _LOCAL_HOST.fullmatch(hosts[0])):
        return problem(request, 400, "invalid_host", "The local service requires a loopback Host.")
    if request.method not in SAFE:
        origins = request.headers.getlist("origin")
        if (any(site.lower() == "cross-site" for site in request.headers.getlist("sec-fetch-site"))
                or len(origins) > 1 or any(not _LOCAL_ORIGIN.fullmatch(origin) for origin in origins)):
            return problem(request, 403, "invalid_origin", "Cross-site writes to the service are forbidden.")
    return None


@app.middleware("http")
async def _headers(request: Request, call_next):
    rid = request.headers.get("x-request-id") or uuid.uuid4().hex
    request.state.request_id = rid
    try:
        response = _reject_request(request) or await call_next(request)
    finally:
        # A background job may keep this handle beyond the lifetime of the request.
        if pkg := getattr(request.state, "package", None):
            pkg.if_match = None
    response.headers["X-Request-ID"] = rid
    response.headers["X-API-Version"] = str(API_VERSION)
    if request.method not in SAFE and 200 <= response.status_code < 300:
        await run_in_threadpool(_record_person, request)
    m = PKG_PATH.match(request.scope["path"])
    if m and response.status_code < 400:
        try:  # fails after the package itself was unregistered: no ETag then
            response.headers["ETag"] = Registry().get(m[1]).etag()
        except (ApiError, OSError):
            pass
    return response


bearer = HTTPBearer(auto_error=False, description="Required only if the service config sets a token.")


def auth(creds: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)]) -> None:
    token = settings().token
    if token and not (creds and secrets.compare_digest(creds.credentials, token)):
        raise ApiError(401, "unauthorized", "missing or wrong bearer token")


SAFE = {"GET", "HEAD", "OPTIONS"}


def get_any_pkg(request: Request, pkg: Annotated[str, Path(description="package id")]) -> Package:
    """The package, whatever the versions of its files: for the few endpoints that say what they are (summary, manifest,
    validation) or only unregister it."""
    p = Registry().get(pkg)
    request.state.package = p  # fresh handle for this request, including its committed edits
    if request.method not in SAFE and (match := request.headers.get("if-match")):
        if match.strip() != "*":
            p.if_match = {x.strip() for x in match.split(",")}
            p.check_precondition()  # fast failure; checked again under the package lock
    return p


def get_pkg(request: Request, p: Annotated[Package, Depends(get_any_pkg)]) -> Package:
    """The package, if this backend can work with the versions of its files (issue #245): an older version without a reader,
    or a newer one, is refused on every request; a read-only package (an older version with a reader) on every unsafe one."""
    versions.ensure_access(p.root, write=request.method not in SAFE)
    return p


AnyPkg = Annotated[Package, Depends(get_any_pkg)]
Pkg = Annotated[Package, Depends(get_pkg)]
Breaking = Annotated[bool, Query(description="Go ahead with a change that puts results out of date: of the paper's extraction while checks use it "
                                             "(refused as `extraction_in_use` without this), or of AI settings that results were made with (`ai_settings_in_use`), "
                                             "which naming another profile or model also is.")]
AI_ERRORS = ("ai_settings_in_use", "ai_settings_invalid", "ai_profile_changed")


def _ai(body: Any, choice: tuple[str | None, str | None]) -> Any:
    """The request with the profile and model of the reproduction's AI settings (``ai_settings.use`` or ``peek``)."""
    prefix = "llm_" if "llm_profile" in type(body).model_fields else ""
    return body.model_copy(update={f"{prefix}profile": choice[0], f"{prefix}model": choice[1]})


def get_extraction_pkg(p: Pkg, breaking: Breaking = False) -> Package:
    """For requests that change what was extracted from the paper, or have a model do it."""
    shared_extraction.allow_change(p, breaking)
    return p


ExtractionPkg = Annotated[Package, Depends(get_extraction_pkg)]


# ---------- request bodies: JSON or a multipart upload ----------

EXTRA_SCHEMAS: dict[str, tuple[Any, bool]] = {}  # name → (type, is a multipart form with a file part); merged into components


def json_or_multipart(json_name: str, json_type: Any, form_model: type) -> dict[str, Any]:
    """OpenAPI: the endpoint takes either a JSON body or a multipart form with a `file`."""
    EXTRA_SCHEMAS[json_name] = (json_type, False)
    EXTRA_SCHEMAS[form_model.__name__] = (form_model, True)
    return {"requestBody": {"required": True, "content": {
        "application/json": {"schema": {"$ref": f"#/components/schemas/{json_name}"}},
        "multipart/form-data": {"schema": {"$ref": f"#/components/schemas/{form_model.__name__}"}}}}}


async def json_or_upload(request: Request, json_type: Any, form_model: type):
    """(validated JSON body, None) or (None, (upload, validated form fields)); invalid input → request_invalid."""
    if request.headers.get("content-type", "").startswith("multipart/form-data"):
        form = await request.form(max_files=1, max_fields=20)
        upload = form.get("file")
        if not isinstance(upload, StarletteUploadFile):
            raise RequestValidationError([{"loc": ("body", "file"), "msg": "a file is required", "type": "missing"}])
        try:
            fields = form_model.model_validate({k: v for k, v in form.items() if k != "file"})
        except ValidationError as e:
            raise RequestValidationError(e.errors())
        return None, (upload, fields)
    try:
        data = await request.json()
    except ValueError:
        raise RequestValidationError([{"loc": ("body",), "msg": "not valid JSON", "type": "json_invalid"}])
    try:
        return TypeAdapter(json_type).validate_python(data), None
    except ValidationError as e:
        raise RequestValidationError(e.errors())


def _openapi() -> dict[str, Any]:
    if app.openapi_schema:
        return app.openapi_schema
    spec = FastAPI.openapi(app)
    comps = spec.setdefault("components", {}).setdefault("schemas", {})
    for name, (tp, upload) in EXTRA_SCHEMAS.items():
        schema = TypeAdapter(tp).json_schema(ref_template="#/components/schemas/{model}")
        for k, v in schema.pop("$defs", {}).items():
            comps.setdefault(k, v)
        if upload:
            schema["properties"] = {"file": {"type": "string", "format": "binary", "description": "the file"}, **schema.get("properties", {})}
            schema["required"] = ["file", *schema.get("required", [])]
        comps[name] = schema
    return spec


app.openapi = _openapi


# ---------- pagination (opt-in) ----------


class Page:
    """?limit=&offset= on list endpoints. Bodies stay plain arrays; X-Total-Count and RFC 8288 Link headers
    (first, prev, next, last) describe the pages. Without limit, the whole list is returned."""

    def __init__(self, request: Request, response: Response,
                 limit: Annotated[int | None, Query(ge=1, le=1000, description="page size; omit for the whole list")] = None,
                 offset: Annotated[int, Query(ge=0, description="items to skip")] = 0):
        self.request, self.response, self.limit, self.offset = request, response, limit, offset

    def __call__(self, items: list) -> list:
        total = len(items)
        self.response.headers["X-Total-Count"] = str(total)
        if self.limit is None:
            return items[self.offset:]
        lim, off = self.limit, self.offset
        url = lambda o: str(self.request.url.include_query_params(limit=lim, offset=o))  # noqa: E731
        links = {"first": 0, "last": max(0, (total - 1) // lim * lim)}
        if off + lim < total:
            links["next"] = off + lim
        if off > 0:
            links["prev"] = max(0, off - lim)
        self.response.headers["Link"] = ", ".join(f'<{url(o)}>; rel="{rel}"' for rel, o in links.items())
        return items[off:off + lim]


Paged = Annotated[Page, Depends()]


def created(response: Response, location: str) -> None:
    response.status_code = 201
    response.headers["Location"] = location


# ---------- service ----------

service = APIRouter(prefix="/v1", tags=["service"])


@service.get("/health", response_model=M.Health, summary="Service health")
def health():
    return M.Health(version=__version__, api_version=API_VERSION)


@service.get("/problems", response_model=list[ProblemType], summary="Problem types returned by this API")
def list_problems(page: Paged):
    return page(problem_types())


@service.get("/problems/{code}", response_model=ProblemType, summary="One problem type", responses=errors("not_found"))
def get_problem(code: str):
    pt = next((p for p in problem_types() if p.code == code), None)
    if pt is None:
        raise not_found("problem type", code)
    return pt


async def front_end(reprocrowd_front_end: Annotated[str | None, Header(alias=writer.HEADER, description="The program making the request, as `name` or "
                    "`name/version`. A package records it as the front end of its last write.")] = None) -> None:
    writer.set_front_end(reprocrowd_front_end)  # async: what a dependency run in a thread sets wouldn't reach the endpoint


api = APIRouter(prefix="/v1", dependencies=[Security(auth), Depends(front_end)], responses=errors("unauthorized", "request_invalid"))


@api.get("/llm-profiles", tags=["service"], response_model=list[M.LlmProfileView], summary="Configured LLM profiles")
def llm_profiles():
    cfg = settings()
    return [M.LlmProfileView(name=n, default=n == cfg.llm_default_profile, argv=p.argv, model=p.model, effort=p.effort, timeout_s=p.timeout_s, output=p.output, available=providers.available(p.argv))
            for n, p in cfg.llm_profiles.items()]


@api.post("/profiles:reload", tags=["service"], status_code=204, summary="Read the profiles in the configuration file again",
          description="For a client that edited the configuration file: takes its LLM and agent profiles and their defaults without a restart. Other "
                      "settings keep the values the service started with. Running work goes on with the profile it started with.",
          responses=errors("profiles_removed", "config_invalid"))
def reload_profiles():
    try:
        config.reload_profiles()
    except ValueError as e:
        raise conflict("config_invalid", f"The configuration can't be used: {e}") from e


@api.get("/packages/{pkg}/ai-settings", tags=["packages"], response_model=ai_settings.AiSettings, summary="The AI settings of the reproduction",
         description="One set for a paper and all its checks, whichever of its packages is asked. Until something runs it follows the service's "
                     "default profiles, except for tasks someone chose a profile for. The first run fixes it.",
         responses=errors("ai_settings_invalid"))
def get_ai_settings(pkg: Pkg):
    return ai_settings.view(pkg)


@api.patch("/packages/{pkg}/ai-settings", tags=["packages"], response_model=ai_settings.AiSettings, summary="Change the AI settings of the reproduction",
           description="Only the tasks named. `null` takes the service's default. What was made with other settings is out of date until it is made "
                       "again, or the settings are changed back. Work under way keeps the settings it started with.",
           responses=errors(*AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed"))
def patch_ai_settings(pkg: Pkg, body: M.AiSettingsPatch, breaking: Breaking = False):
    return ai_settings.change(pkg, {task: (c.profile, c.model) if c else None for task, c in body.tasks.items()}, breaking=breaking)


@api.get("/converters", tags=["service"], response_model=list[M.ConverterView], summary="PDF converters and whether they are configured")
def list_converters():
    from ..converters import CONVERTERS

    return [M.ConverterView(name=c.name, configured=c.configured(), available=c.available(), output=c.output, detail=c.detail()) for c in CONVERTERS.values()]


@api.get("/recipes", tags=["service"], response_model=list[M.RecipeView], summary="Registered recipes and their full definitions")
def list_recipes():
    return [M.RecipeView(name=r.name, task=r.task, description=r.description, default=r is recipes.default(r.task),
                         prompt=r.prompt, schema_name=r.schema, schema_text=r.schema_text,
                         adapter_name=f"{r.adapter.__module__}.{r.adapter.__name__}", adapter_source=r.adapter_source,
                         derived_from=r.derived_from, digest=r.digest()) for r in recipes.RECIPES.values()]


@api.get("/templates", tags=["service"], response_model=list[M.TemplateView], summary="Master-script templates")
def list_templates():
    default = scripts.default_template()
    return [M.TemplateView(id=t.id, label=t.label, language=t.language, command=t.command, master=t.master, usable=scripts.usable(t), automatic=t.id == default)
            for t in scripts.templates().values()]


# ---------- packages ----------


@api.post("/packages", tags=["packages"], status_code=201, response_model=M.PackageSummary, summary="Create a package",
          description="Creates the folder with a minimal `datapackage.json`, schema copies and empty targets/actions, "
                      "and registers it. `track`: `recreation` (Track B, the default), `original_code` (Track A) or null for paper-only extraction. `starts_over` names an earlier "
                      "reproduction of the same paper, such as one at a version that can't be changed any more. With `fetch_metadata`, OpenAlex is queried with the identifier.",
          responses=errors("track_mismatch", "package_exists", "folder_not_empty", "path_not_allowed", "invalid_identifier", "not_found", "package_missing", "not_a_file", "openalex_not_found", "openalex_failed"))
def create_package(body: M.PackageCreate, response: Response):
    pkg = Workspace().create_package(body.path, body.identifier, adopt=body.adopt, track=body.track if "track" in body.model_fields_set or not body.adopt else None,
                                     starts_over=body.starts_over, fetch_metadata=body.fetch_metadata)
    created(response, f"/v1/packages/{pkg.id}")
    return Registry().get(pkg.id).summary()


@api.post("/papers", tags=["papers"], status_code=201, response_model=papers.PaperSummary, summary="Create a reproduction folder with both tracks",
          description="Creates `<path>/paper.json` and three registered packages, `<path>/extraction` (trackless), `<path>/original_code` (Track A, id `<slug>-original-code`) and "
                      "`<path>/recreation` (Track B, id `<slug>-recreation`), `<slug>` being the folder's name as a package id (at most 34 characters), for the same paper. Each stays an ordinary package; `paper.json` "
                      "links them (see `GET …/other-track`). With `fetch_metadata`, OpenAlex is queried for all three.",
          responses=errors("paper_exists", "package_exists", "folder_not_empty", "path_not_allowed", "invalid_identifier", "no_identifier",
                           "openalex_not_found", "openalex_failed"))
def create_paper(body: M.PaperCreate, response: Response):
    out = Workspace().create_paper(body.path, body.identifier, fetch_metadata=body.fetch_metadata, checks=body.checks, starts_over=body.starts_over)
    created(response, "/v1/papers?" + urlencode({"path": out.path}))
    return out


@api.put("/papers/checks", tags=["papers"], response_model=papers.PaperSummary, summary="Choose checks without starting them",
         responses=errors("not_found", "paper_invalid", "path_not_allowed"))
def select_checks(body: M.PaperChecks):
    return Workspace().select_checks(body.path, body.checks)


@api.post("/papers/inputs", tags=["papers"], status_code=201, response_model=dict[str, list[Resource]],
          summary="Add study inputs to both packages or scripts to original code only",
          responses=errors("not_found", "paper_invalid", "path_not_allowed", "invalid_path", "not_a_file", "invalid_archive",
                           "archive_too_large", "directory_too_large", "directory_empty", "invalid_filename", "request_invalid",
                           "job_running", "package_read_only"))
def paper_input(path: Annotated[str, Query(min_length=1)], body: M.InputCreate):
    return Workspace().add_paper_input(path, body.path, role=body.role, note=body.note, unpack=body.unpack)


@api.get("/papers", tags=["papers"], response_model=papers.PaperSummary, summary="A reproduction folder and the result of each track",
         description="Reads `<path>/paper.json`. Per track: the registered package and whether its recorded result is current "
                     "(null when the folder holds no registered package of that track).", responses=errors("not_found", "paper_invalid", "path_not_allowed"))
def get_paper(path: Annotated[str, Query(min_length=1, description="reproduction folder on the service's machine")]):
    return papers.summary(FsPath(path))


@api.post("/papers/extraction", tags=["papers"], response_model=extraction_stage.ExtractionRun,
          responses=errors("extraction_in_use", "not_found", "path_not_allowed", "paper_invalid", "source_missing", "source_ambiguous", "targets_empty",
                           "verbatim_overlap", "paper_scan_failed", "unknown_recipe", "automation_running", "automation_stopping",
                           "job_running", "extraction_changed", *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing",
                           "effort_not_passed", "llm_call_failed", "llm_timeout", "llm_call_cancelled", "llm_output_invalid",
                           "package_read_only", "package_invalid", "package_version_unsupported", "package_version_newer"))
def extract_paper(path: Annotated[str, Query(min_length=1)], body: M.ExtractionRunRequest = Body(default_factory=M.ExtractionRunRequest),
                  breaking: Breaking = False):
    return Workspace().extract_paper(path, breaking=breaking, extraction=body.extraction, targets_recipe=body.targets_recipe,
                                     select_passages=body.select_passages, link_same_results=body.link_same_results,
                                     find_main_claims=body.find_main_claims, profile=body.llm_profile, model=body.llm_model)


@api.get("/papers/extraction", tags=["papers"], response_model=extraction_stage.PaperExtraction,
         responses=errors("not_found", "path_not_allowed", "paper_invalid", "package_invalid", "package_version_unsupported", "package_version_newer"))
def paper_extraction(path: Annotated[str, Query(min_length=1)]):
    return Workspace().paper_extraction(path)


@api.post("/papers/extraction:cancel", tags=["papers"], response_model=M.ExtractionCancelled,
          responses=errors("not_found", "path_not_allowed", "paper_invalid", "package_version_unsupported", "package_version_newer"))
def cancel_folder_extraction(path: Annotated[str, Query(min_length=1)]):
    return M.ExtractionCancelled(cancelled=Workspace().cancel_paper_extraction(path))


@api.post("/papers/extraction/snapshots", tags=["papers"], response_model=extraction_stage.ExtractionSnapshot,
          responses=errors("not_found", "path_not_allowed", "paper_invalid", "targets_empty", "extraction_replaced", "snapshot_exists",
                           "job_running", "package_read_only", "package_invalid", "package_version_unsupported", "package_version_newer"))
def take_paper_snapshot(path: Annotated[str, Query(min_length=1)], force: bool = False):
    return Workspace().take_paper_snapshot(path, force=force)


@api.get("/papers/index", tags=["papers"], response_model=PaperIndex | dict[str, Any],
         summary="Build a per-paper publication index",
         description="Aggregates extraction, computational, recreation, and descriptive packages for a paper DOI "
                     "from local packages and optionally Zenodo public records. Pass `format=ro-crate` for an RO-Crate 1.1 Collection.",
         responses=errors("invalid_identifier", "zenodo_unreachable", "zenodo_error", "zenodo_rejected"))
def get_paper_index(
    doi: str = Query(..., description="Paper DOI to index"),
    include_local: bool = Query(True, description="Include registered local packages matching this DOI"),
    include_zenodo: bool = Query(False, description="Also query Zenodo public records"),
    sandbox: bool | None = Query(None, description="Query Zenodo sandbox when include_zenodo is true"),
    format: Literal["json", "ro-crate"] = Query("json", description="Output format: json or ro-crate"),
):
    idx = paper_index.build(doi, include_local=include_local, include_zenodo=include_zenodo, sandbox=sandbox)
    if format == "ro-crate":
        return JSONResponse(paper_index.to_ro_crate(idx), media_type="application/ld+json")
    return idx


@api.get("/packages/{pkg}/other-track", tags=["papers"], response_model=papers.TrackResult | None,
         summary="The other track's package for the same paper",
         description="For a package in a reproduction folder: the package of the other track (Track B for Track A and vice versa), with "
                     "whether its recorded `comparison.json` / `verdict.json` are current and where they are. `null` when the package isn't "
                     "in a reproduction folder or the paper has no registered package of the other track. Changes nothing.")
def get_other_track(pkg: Pkg):
    return papers.other_track(pkg)


@api.get("/packages", tags=["packages"], response_model=list[M.PackageSummary], summary="List packages")
def list_packages(page: Paged):
    """Each package with its `activity` (last run, recorded comparison and verdict, report, latest Zenodo deposit), for sorting and filtering the list."""
    out = []
    for p in Registry().list():
        try:
            out.append((p, p.summary()))
        except ApiError:
            continue  # folder gone; still registered
    listed = []
    for p, summary in page(out):  # only the requested page reads its records
        summary["paper_path"] = papers.linked_root(p, summary["track"])
        if summary["version"].access in ("unsupported", "newer"):  # its records may not be readable
            listed.append(summary)
            continue
        try:
            listed.append({**summary, "activity": package_activity(p)})
        except ApiError:
            continue  # gone since its summary was read
    return listed


@api.get("/packages/{pkg}", tags=["packages"], response_model=M.PackageSummary, summary="Get a package", responses=errors("not_found", "package_missing"))
def get_package(pkg: AnyPkg):
    summary = pkg.summary()
    return {**summary, "paper_path": papers.linked_root(pkg, summary["track"])}


@api.get("/packages/{pkg}/stages", tags=["packages"], response_model=list[stages.StageState], summary="Where each stage of the workflow stands",
         description="In the order of the workflow, worked out from what the package records. A stage is out of date when the paper's extraction or "
                     "the AI settings it was made with changed since, and so is every stage below it, however those ended. Changes nothing.",
         responses=errors("package_invalid", "package_version_unsupported", "package_version_newer"))
def get_stages(pkg: Pkg):
    return stages.stages(pkg)


@api.get("/packages/{pkg}/manifest", tags=["packages"], summary="The package's datapackage.json", response_model=dict[str, Any])
def get_manifest(pkg: AnyPkg):
    return pkg.read_json(MANIFEST)


@api.delete("/packages/{pkg}", tags=["packages"], status_code=204, summary="Unregister a package (files stay on disk)", responses=errors("not_found"))
def delete_package(pkg: AnyPkg):
    Registry().remove(pkg.id)


@api.get("/packages/{pkg}/validation", tags=["packages"], response_model=ValidationReport, summary="Validate the whole package",
         description="Manifest model, Frictionless integrity (bytes, sha256), JSON Schema and model validation of every JSON "
                     "resource, semantic checks (references, inputs, dependency cycles, untracked files), and advisory static code checks.")
def validate(pkg: AnyPkg):
    return validate_package(pkg)


@api.get("/packages/{pkg}/code-checks", tags=["script"], response_model=lint.CodeCheckReport, summary="Static code and portability checks",
         description="Confidence-gated static checks on the package's generated R/Python scripts and archive hygiene "
                     "(undeclared dependencies, external paths, network reads, runtime installs, unseeded stochasticity, "
                     "forked parallel RNG hazards, non-UTF-8 input encoding, interactive calls, startup files, case collisions). "
                     "Never runs code and never scans original author code in `inputs/`.")
def get_code_checks(pkg: Pkg):
    return lint.check_package(pkg)


# ---------- metadata ----------


@api.get("/packages/{pkg}/metadata", tags=["metadata"], response_model=dict[str, Any], summary="The OpenAlex work record", responses=errors("not_found"))
def get_metadata(pkg: Pkg):
    return metadata.load(pkg)


@api.post("/packages/{pkg}/metadata", tags=["metadata"], status_code=201, response_model=M.MetadataSummary, summary="Retrieve metadata from OpenAlex",
          responses=errors("metadata_exists", "identifier_conflict", "no_identifier", "invalid_identifier", "openalex_not_found", "openalex_failed"))
def post_metadata(pkg: Pkg, response: Response, body: M.MetadataRequest = Body(default_factory=M.MetadataRequest)):
    out = metadata.fetch(pkg, body.identifier, overwrite=False)
    created(response, f"/v1/packages/{pkg.id}/metadata")
    return out


@api.put("/packages/{pkg}/metadata", tags=["metadata"], response_model=M.MetadataSummary, summary="Retrieve metadata again, replacing it",
         description="The explicit overwrite: replaces existing metadata and, if given, the package identifier.",
         responses=errors("no_identifier", "invalid_identifier", "openalex_not_found", "openalex_failed"))
def put_metadata(pkg: Pkg, body: M.MetadataRequest = Body(default_factory=M.MetadataRequest)):
    return metadata.fetch(pkg, body.identifier, overwrite=True)


# ---------- sharing a reproduction made from a local paper file ----------


@api.get("/packages/{pkg}/paper-sharing", tags=["metadata"], response_model=M.PaperSharingStatus,
         summary="Whether publishing needs a declaration for the paper file, and the file's DOI check")
def get_paper_sharing(pkg: Pkg):
    return paper_sharing.status(pkg)


@api.put("/packages/{pkg}/paper-sharing", tags=["metadata"], response_model=PaperSharing, summary="Declare that the results may be shared",
         description="For a paper whose text came from a local file: the submitter declares permission to share the reproduction's results "
                     "(not the paper file, which is never uploaded, nor the inputs, which keep their licences). With a DOI, the file is "
                     "checked against the DOI's OpenAlex record first; a mismatch needs `mismatch_confirmed`. Without a DOI, `source` names "
                     "the paper and the version of the file; such a paper can be deposited on Zenodo only. With a DOI, `version` says which version "
                     "of the paper the file is. Both are shown on the published record.",
         responses=errors("results_permission_missing", "paper_not_local", "paper_source_with_doi", "paper_source_missing", "paper_version_missing", "paper_version_without_doi",
                          "openalex_record_missing", "paper_doi_mismatch", "paper_sharing_stale"))
def put_paper_sharing(pkg: Pkg, body: M.PaperSharingDeclare):
    return paper_sharing.declare(pkg, results_permission=body.results_permission, mismatch_confirmed=body.mismatch_confirmed, source=body.source,
                                 version=body.version)


@api.delete("/packages/{pkg}/paper-sharing", tags=["metadata"], status_code=204, summary="Withdraw the declaration")
def delete_paper_sharing(pkg: Pkg):
    paper_sharing.withdraw(pkg)
    return Response(status_code=204)


@api.post("/works:search", tags=["metadata"], response_model=list[M.WorkCandidate], summary="Look for a paper's DOI by its title",
          description="Sends only the title, and the year if given, to OpenAlex; the author only ranks the results. Up to five works with a DOI.",
          responses=errors("title_too_short", "openalex_failed"))
def search_works(body: M.WorkSearch):
    return paper_sharing.search(body.title, body.year, body.author)


# ---------- full texts ----------


@api.get("/packages/{pkg}/fulltexts", tags=["fulltexts"], response_model=list[Resource], summary="List full texts")
def list_fulltexts(pkg: Pkg, page: Paged):
    return page(pkg.load().by_kind("fulltext"))


@api.get("/jats", tags=["fulltexts"], response_model=M.JatsAvailability, summary="Is the paper's JATS XML available?",
         description="Looks the DOI up in OpenAlex and Europe PMC and fetches the start of Europe PMC's full-text XML, before "
                     "any package exists. Only papers in the open-access subset of PubMed Central have it; for PLOS articles, "
                     "the publisher's JATS XML is tried next.",
         responses=errors("openalex_not_found", "openalex_failed", "jats_check_failed"))
def jats_availability(doi: Annotated[str, Query(min_length=3)]):
    ident = parse_identifier(doi)
    if ident.scheme != "doi":
        raise ApiError(400, "invalid_identifier", f"not a DOI: {doi}")
    return openalex.jats_availability(ident.value)


@api.post("/fulltexts:detect-doi", tags=["fulltexts"], response_model=M.DetectDoiResponse, summary="Detect a DOI in a local paper file",
          description="Inspects a local PDF (metadata and first two pages), DOCX, or text/Markdown file for a DOI, "
                      "without creating a package or running Docling.",
          responses=errors("not_a_file", "path_not_allowed"))
async def detect_fulltext_doi(body: M.DetectDoiRequest):
    from ..identifiers import detect_doi

    src = FsPath(body.path).expanduser().resolve()
    if not settings().path_allowed(src):
        raise ApiError(403, "path_not_allowed", f"{src} is outside the configured allowed_roots")
    if not src.is_file():
        raise ApiError(400, "not_a_file", f"{src} is not a readable file")
    try:
        with src.open("rb"):
            pass
    except OSError:
        raise ApiError(400, "not_a_file", f"{src} is not a readable file")
    found, source = await run_in_threadpool(detect_doi, src)
    return M.DetectDoiResponse(doi=found, source=source)


@api.get("/packages/{pkg}/fulltexts/candidates", tags=["fulltexts"], response_model=M.CandidateList, summary="Download candidates from OpenAlex",
         description="URLs named in the OpenAlex record (PDF locations, OpenAlex cached content if an API key is configured) "
                     "Europe PMC JATS when a PMCID is known, and PLOS JATS for PLOS DOIs.", responses=errors("metadata_missing"))
def candidates(pkg: Pkg):
    return fulltexts.list_candidates(pkg)


@api.post("/packages/{pkg}/fulltexts", tags=["fulltexts"], status_code=201, response_model=Resource, summary="Add a full text",
          description="JSON: from a local `path` (on the service's machine), by downloading a `candidate`, or by converting a "
                      "PDF full text (`source` + `converter`). multipart/form-data: an uploaded `file`. The file is accepted "
                      "only if it passes its format's integrity check.",
          openapi_extra=json_or_multipart("FulltextCreate", M.FulltextCreate, M.FulltextUploadForm),
          responses=errors("integrity_check_failed", "duplicate_fulltext", "not_a_file", "path_not_allowed", "metadata_missing", "download_failed",
                           "not_found", "unknown_converter", "converter_not_configured", "not_convertible", "conversion_failed", "conversion_timeout",
                           "invalid_filename", "upload_too_large"))
async def add_fulltext(pkg: Pkg, request: Request, response: Response):
    body, form = await json_or_upload(request, M.FulltextCreate, M.FulltextUploadForm)
    if form is not None:
        upload, fields = form
        r = await run_in_threadpool(fulltexts.add_upload, pkg, upload.filename, upload.file, fields.name, fields.document_role)
    elif isinstance(body, M.FulltextFromPath):
        r = await run_in_threadpool(fulltexts.add_local, pkg, body.path, body.name, body.document_role)
    elif isinstance(body, M.FulltextFromConversion):
        r = await run_in_threadpool(fulltexts.convert, pkg, body.source, body.converter, body.name, body.document_role)
    else:
        r = await run_in_threadpool(fulltexts.add_candidate, pkg, body.candidate, body.name, body.document_role)
    created(response, f"/v1/packages/{pkg.id}/fulltexts/{r.name}")
    return r


@api.post("/packages/{pkg}/fulltexts:copy-sibling", tags=["fulltexts"], status_code=201, response_model=M.SiblingTextCopy,
          summary="Copy checked/converted full texts and parsed extractions from the paper extraction package or the other track",
          responses=errors("not_found", "package_invalid", "package_read_only", "job_running"))
def copy_sibling_fulltexts(pkg: Pkg, body: M.SiblingTextCopyRequest = Body(default_factory=M.SiblingTextCopyRequest)):
    fts, exs = papers.copy_sibling_text(pkg, fulltext_names=body.fulltexts, copy_extractions=body.extractions)
    return M.SiblingTextCopy(fulltexts=fts, extractions=exs)


@api.get("/packages/{pkg}/fulltexts/{name}", tags=["fulltexts"], response_model=Resource, summary="Get a full text's resource", responses=errors("not_found"))
def get_fulltext(pkg: Pkg, name: str):
    return fulltexts.get(pkg, name)


@api.patch("/packages/{pkg}/fulltexts/{name}", tags=["fulltexts"], response_model=Resource, summary="Say what a full text is",
           description="Sets `document_role` (article, supplement, codebook, preregistration, other; null clears it). Conversions of "
                       "the full text that had its role follow; one given a role of its own keeps it.", responses=errors("not_found"))
def patch_fulltext(pkg: Pkg, name: str, body: M.FulltextPatch):
    if "document_role" not in body.model_fields_set:
        return fulltexts.get(pkg, name)
    return fulltexts.set_role(pkg, name, body.document_role)


@api.get("/packages/{pkg}/fulltexts/{name}/content", tags=["fulltexts"], summary="Download the file", response_class=FileResponse, responses=errors("not_found"))
def fulltext_content(pkg: Pkg, name: str):
    r = fulltexts.get(pkg, name)
    return FileResponse(pkg.path(r.path), media_type=r.mediatype, filename=r.path.rsplit("/", 1)[-1])


@api.delete("/packages/{pkg}/fulltexts/{name}", tags=["fulltexts"], status_code=204, summary="Delete a full text", responses=errors("not_found", "in_use"))
def delete_fulltext(pkg: Pkg, name: str):
    fulltexts.delete(pkg, name)


# ---------- extractions ----------

EXTRACTION_ERRORS = errors("not_found", "not_parseable", "parse_failed", "extraction_exists", "in_use", "no_sources", *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed",
                           "llm_call_failed", "llm_timeout", "llm_output_invalid")


def _llm_preview(prompt: str, profile: str | None, *, read_files: bool = False, schema: str, model: str | None = None) -> M.PromptPreview:
    name, p, argv, structured = llm.command(profile, read_files=read_files, schema=schema, model=model)
    return M.PromptPreview(prompt=prompt, argv=argv, profile=name, model=resolve_model(name, p, model), effort=resolve_effort(name, p), output_schema=structured, **providers.preview(p, argv))


def _make_extraction(pkg: Package, body, name: str | None, replace: bool) -> Resource:
    if isinstance(body, M.ExtractionParse):
        return extractions.parse(pkg, body.fulltext, name, replace)
    with ai_settings.use(pkg, "extraction", body.profile, body.model, remakes=False) as choice:
        body = _ai(body, choice)
        return extractions.reconcile(pkg, body.sources, prompt=body.prompt, instructions=body.instructions, profile=body.profile, name=name, replace=replace, model=body.model)


@api.get("/packages/{pkg}/extractions", tags=["extractions"], response_model=list[Resource], summary="List extractions")
def list_extractions(pkg: Pkg, page: Paged):
    return page(pkg.load().by_kind("extraction"))


@api.post("/packages/{pkg}/extractions", tags=["extractions"], status_code=201, response_model=Resource, summary="Create an extraction",
          description="`method: parse` converts a TEI/JATS/Docling full text. `method: reconcile` asks an LLM (configured profile) "
                      "to merge several full texts; its output must validate against the document schema. LLM failures are "
                      "`llm_call_failed`/`llm_timeout`; unusable output is `llm_output_invalid` with the failing `stage`.",
          responses=EXTRACTION_ERRORS)
def create_extraction(pkg: Pkg, body: Annotated[M.ExtractionCreate, Body()], response: Response):
    r = _make_extraction(pkg, body, body.name, replace=False)
    created(response, f"/v1/packages/{pkg.id}/extractions/{r.name}")
    return r


@api.post("/packages/{pkg}/extractions:preview", tags=["extractions"], response_model=M.PromptPreview, summary="Show the prompt of a reconcile call",
          description="Takes the body of `POST …/extractions` with `method: reconcile` and returns what would be sent. Runs nothing and stores nothing.",
          responses=errors("not_found", "no_sources", *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed"))
def preview_reconcile(pkg: Pkg, body: M.ExtractionReconcile):
    _, text = extractions.reconcile_prompt(pkg, body.sources, prompt=body.prompt, instructions=body.instructions)
    body = _ai(body, ai_settings.peek(pkg, "extraction", body.profile, body.model))
    return _llm_preview(text, body.profile, read_files=True, schema=extractions.RECONCILE_SCHEMA, model=body.model)


@api.put("/packages/{pkg}/extractions/{name}", tags=["extractions"], response_model=Resource, summary="Create or replace an extraction",
         responses=EXTRACTION_ERRORS)
def put_extraction(pkg: Pkg, name: Annotated[str, Path(pattern=RESOURCE_NAME)], body: Annotated[M.ExtractionCreate, Body()]):
    return _make_extraction(pkg, body, name, replace=True)


@api.get("/packages/{pkg}/extractions/{name}", tags=["extractions"], response_model=Document, summary="Get an extraction",
         description="`view=document` (default): the document JSON. `view=outline`: plain text with every id in brackets.",
         responses={**errors("not_found"), 200: {"content": {"application/json": {}, "text/plain": {}}}})
def get_extraction(pkg: Pkg, name: str, view: Literal["document", "outline"] = "document"):
    _, doc = extractions.get(pkg, name)
    if view == "outline":
        return PlainTextResponse(extractions.listing(doc))
    return doc


@api.delete("/packages/{pkg}/extractions/{name}", tags=["extractions"], status_code=204, summary="Delete an extraction", responses=errors("not_found", "in_use"))
def delete_extraction(pkg: Pkg, name: str):
    extractions.delete(pkg, name)


# ---------- inputs ----------


@api.get("/packages/{pkg}/inputs", tags=["inputs"], response_model=list[Resource], summary="List inputs")
def list_inputs(pkg: Pkg, page: Paged):
    return page(pkg.load().by_kind("input"))


@api.post("/packages/{pkg}/inputs", tags=["inputs"], status_code=201, response_model=list[Resource], summary="Add input files",
          description="JSON: a local `path` (on the service's machine): a file, or a directory (every regular file in it; hidden "
                      "files, except `.here`, and symlinks skipped). multipart/form-data: an uploaded `file`. Files go into `inputs/`; zip archives "
                      "are unpacked, the archive and every member become resources.",
          openapi_extra=json_or_multipart("InputCreate", M.InputCreate, M.InputUploadForm),
          responses=errors("not_a_file", "path_not_allowed", "invalid_archive", "archive_too_large", "directory_too_large", "directory_empty", "invalid_filename", "upload_too_large"))
async def add_input(pkg: Pkg, request: Request, response: Response):
    body, form = await json_or_upload(request, M.InputCreate, M.InputUploadForm)
    if form is not None:
        upload, f = form
        rs = await run_in_threadpool(inputs.add_upload, pkg, upload.filename, upload.file, f.role, f.note, f.unpack)
    else:
        rs = await run_in_threadpool(inputs.add, pkg, body.path, body.role, body.note, body.unpack)
    created(response, f"/v1/packages/{pkg.id}/inputs/{rs[0].name}")
    return rs


@api.get("/packages/{pkg}/inputs/{name}", tags=["inputs"], response_model=Resource, summary="Get an input", responses=errors("not_found"))
def get_input(pkg: Pkg, name: str):
    return inputs.get(pkg.load(), name)


@api.patch("/packages/{pkg}/inputs/{name}", tags=["inputs"], response_model=Resource, summary="Change role, note or used",
           responses=errors("not_found", "schema_invalid"))
def patch_input(pkg: Pkg, name: str, body: M.InputPatch):
    return inputs.patch(pkg, name, body.model_dump(exclude_unset=True))


@api.delete("/packages/{pkg}/inputs/{name}", tags=["inputs"], status_code=204, summary="Delete an input (an archive with its members)",
            responses=errors("not_found", "archive_member", "in_use"))
def delete_input(pkg: Pkg, name: str):
    inputs.delete(pkg, name)


@api.post("/packages/{pkg}/inputs:delete", tags=["inputs"], response_model=M.InputsDeleted, summary="Delete several inputs",
          description="`which=all` deletes every input; `which=unused` the files marked unused and the archives none of whose members "
                      "is used (a partly used archive stays, with its unused members). All or nothing: if an action uses any of "
                      "them, nothing is deleted (`in_use`, with `inputs`: the inputs concerned, `used_by`: the actions using them, "
                      "and `by_input`: input name → actions).",
          responses=errors("in_use"))
def delete_inputs(pkg: Pkg, body: M.InputsDelete):
    return {"deleted": inputs.delete_many(pkg, body.which)}


@api.post("/packages/{pkg}/acquire", tags=["inputs"], response_model=M.AcquireResult, summary="Fetch data & code from the manuscript",
          description="Scans a full text for links to data/code repositories (Zenodo, OSF, GitHub, GitLab, Figshare) and downloads "
                      "the files as inputs, so users don't have to upload anything by hand (metacheck-style). "
                      "`selected` restricts the download to those file keys (`repo:source:path`) and `commits` pins git links to the "
                      "commits the preview showed; use `…/acquire:preview` first to see sizes.",
          responses=errors("no_fulltext", "acquire_failed", "acquire_not_found", "acquire_too_large"))
def acquire_inputs(pkg: Pkg, body: M.AcquireCreate):
    return acquire.acquire(pkg, body.fulltext, body.role, body.note, body.unpack, body.repos, body.selected, body.commits)


@api.post("/packages/{pkg}/acquire:preview", tags=["inputs"], response_model=M.AcquirePreview, summary="Preview data & code fetching",
          description="Scans a full text for links and returns the files that would be downloaded (with their sizes) and the total, "
                      "without downloading anything. Use it to warn the user about the download size before `POST …/acquire`.",
          responses=errors("no_fulltext", "acquire_failed", "acquire_not_found"))
def acquire_preview(pkg: Pkg, body: M.AcquireCreate):
    return acquire.preview(pkg, body.fulltext, body.repos)


# ---------- targets and actions (same routes, different models) ----------


def curation_routes(kind: str, fields: type, view: type, patch_model: type, blinded_view: type | None = None) -> None:
    noun = kind[:-1]
    base = f"/packages/{{pkg}}/{kind}"
    EditPkg, in_use = (ExtractionPkg, ("extraction_in_use", "extraction_shared")) if kind == "targets" else (Pkg, ())

    def read(pkg: Package) -> curation.Curation:
        """A check that hasn't built on its paper's extraction yet shows the targets there."""
        return curation.Curation(shared_extraction.targets_of(pkg) if kind == "targets" else pkg, kind)

    def edit(pkg: Package) -> curation.Curation:
        # Only a validated action write takes the paper's extraction.
        if kind == "actions":
            shared_extraction.use(pkg)
        return curation.Curation(pkg, kind)

    run_errors = errors(*in_use, "verbatim_overlap", "paper_scan_failed", "not_found", "unknown_ids", "unknown_recipe", *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed", "llm_call_failed", "llm_timeout", "llm_output_invalid", "extraction_changed")
    LlmRunModel = curation.LlmRun[curation.CURATIONS[kind].item]
    GeneratedRunModel = curation.GeneratedRun[curation.CURATIONS[kind].item]
    FileModel = curation.CURATIONS[kind].file_model
    Views = Literal["effective", "raw", "blinded"] if blinded_view else Literal["effective", "raw"]
    Listing = list[view] | list[blinded_view] | FileModel if blinded_view else list[view] | FileModel  # type: ignore[valid-type]

    @api.get(base, tags=[kind], response_model=Listing, summary=f"List {kind}",
             description=f"`view=effective` (default): manual {kind} and enabled LLM entries with edits applied, with their origin. "
                         f"`view=raw`: the stored {kind}.json (LLM versions, edits, runs)."
                         + (" `view=blinded`: effective targets without reported values and notes. A check that hasn't built on its paper's "
                            "extraction yet lists the targets there." if blinded_view else ""))
    def list_items(pkg: Pkg, page: Paged, view_: Annotated[Views, Query(alias="view")] = "effective", include_disabled: bool = False):
        cur = read(pkg)
        if view_ == "raw":
            return cur.load()
        if view_ == "blinded":
            return page([{"item": curation.blinded(i), "origin": o} for i, o in cur.effective(include_disabled)])
        return page([{"item": i, "origin": o} for i, o in cur.effective(include_disabled)])

    @api.post(base, tags=[kind], status_code=201, response_model=curation.CURATIONS[kind].item, summary=f"Add a {noun} by hand",
              description="Needs `refs` into an extraction, or `unreferenced: true` with a `note`.",
              responses=errors(*in_use, "schema_invalid", "target_contradiction", "invalid_reference"))
    def add_item(pkg: EditPkg, body: fields, response: Response):  # type: ignore[valid-type]
        item = edit(pkg).add(body.model_dump(exclude_unset=True))
        created(response, f"/v1/packages/{pkg.id}/{kind}/{item.id}")
        return item

    @api.get(base + "/runs", tags=[kind], response_model=list[LlmRunModel], summary="List LLM runs")
    def list_runs(pkg: Pkg, page: Paged):
        return page(read(pkg).load().llm_runs)

    @api.get(base + "/verbatim", tags=[kind], response_model=list[paper_export.VerbatimFinding],
             summary=f"Find {kind} with unverified copied wording", responses=errors("paper_scan_failed"))
    def verbatim_findings(pkg: Pkg):
        return read(pkg).verbatim_findings()

    @api.post(base + "/runs", tags=[kind], status_code=201, response_model=GeneratedRunModel, summary=f"Extract {kind} with an LLM",
              description="Runs a recipe's prompt (the task's default recipe unless `recipe` names another), or a custom one, over the extraction (or a scope of it) with a configured profile. "
                          "Items that fail validation are kept in the run's `rejected` list; the call itself fails only if the "
                          "output has no usable JSON (`llm_output_invalid`). Accepted items with unverified copied wording stay editable and "
                          "are identified in `verbatim_findings`.", responses=run_errors)
    def create_run(pkg: EditPkg, body: M.RunCreate, response: Response, breaking: Breaking = False):
        cur = edit(pkg)
        with ai_settings.use(pkg, "extraction", body.profile, body.model, breaking=breaking) as choice:
            body = _ai(body, choice)
            run = cur.generate(body.extraction, Scope(body.scope.sections, body.scope.items),
                               instructions=body.instructions, prompt=body.prompt, profile=body.profile, model=body.model,
                               recipe=body.recipe)
            created(response, f"/v1/packages/{pkg.id}/{kind}/runs/{run.id}")
            return run

    @api.post(base + "/runs:preview", tags=[kind], response_model=M.PromptPreview, summary=f"Show the prompt of a {noun} extraction",
              description=f"Takes the body of `POST …/{kind}/runs` and returns what would be sent. Runs nothing and stores nothing.",
              responses=errors("not_found", "unknown_ids", "unknown_recipe", *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed"))
    def preview_run(pkg: Pkg, body: M.RunCreate):
        body = _ai(body, ai_settings.peek(pkg, "extraction", body.profile, body.model))
        c = read(pkg)
        text = c.render_prompt(body.extraction, Scope(body.scope.sections, body.scope.items), instructions=body.instructions, prompt=body.prompt,
                               recipe=body.recipe)
        return _llm_preview(text, body.profile, schema=c.recipe(body.recipe).schema, model=body.model)

    @api.get(base + "/runs/{run}", tags=[kind], response_model=LlmRunModel, summary="Get an LLM run", responses=errors("not_found"))
    def get_run(pkg: Pkg, run: str):
        return read(pkg).get_run(run)

    @api.patch(base + "/runs/{run}", tags=[kind], response_model=LlmRunModel, summary="Enable or disable a whole run",
               responses=errors(*in_use, "not_found", "invalid_reference", "reason_without_disable"))
    def patch_run(pkg: EditPkg, run: str, body: M.RunPatch):
        return edit(pkg).patch_run(run, body.disabled, body.disabled_reason)

    @api.delete(base + "/runs/{run}", tags=[kind], status_code=204, summary=f"Delete an LLM run and its {noun}s",
                responses=errors(*in_use, "not_found", "in_use"))
    def delete_run(pkg: EditPkg, run: str):
        edit(pkg).delete_run(run)

    @api.get(base + "/{item_id}", tags=[kind], response_model=view, summary=f"Get a {noun}", responses=errors("not_found"))
    def get_item(pkg: Pkg, item_id: str):
        for i, o in read(pkg).effective(include_disabled=True):
            if i.id == item_id:
                return {"item": i, "origin": o}
        raise not_found(noun, item_id)

    @api.patch(base + "/{item_id}", tags=[kind], response_model=view, summary=f"Edit or disable a {noun} (JSON merge patch)",
               description="Manual items are changed in place. LLM entries keep the LLM's version; the change is stored as an "
                           "edit on top of it (restore with `DELETE …/edit`). `disabled` applies to LLM entries only.",
               responses=errors(*in_use, "not_found", "schema_invalid", "target_contradiction", "invalid_reference", "manual_item", "reason_without_disable"))
    def patch_item(pkg: EditPkg, item_id: str, body: patch_model):  # type: ignore[valid-type]
        i, o = edit(pkg).patch(item_id, body.model_dump(exclude_unset=True))
        return {"item": i, "origin": o}

    @api.delete(base + "/{item_id}/edit", tags=[kind], response_model=curation.CURATIONS[kind].item,
                summary="Restore an LLM entry (drop the user's edit, re-enable)", responses=errors(*in_use, "not_found", "manual_item", "invalid_reference"))
    def drop_edit(pkg: EditPkg, item_id: str):
        return edit(pkg).drop_overlay(item_id)

    @api.delete(base + "/{item_id}", tags=[kind], status_code=204, summary=f"Delete a manual {noun}",
                responses=errors(*in_use, "not_found", "llm_entry", "in_use"))
    def delete_item(pkg: EditPkg, item_id: str):
        edit(pkg).delete(item_id)


curation_routes("targets", curation.TargetFields, M.TargetView, M.TargetPatch, M.BlindedTargetView)


@api.patch("/packages/{pkg}/target-bundles/{bid}", tags=["targets"], response_model=curation.TargetBundle,
           summary="Edit the wording of a finding", responses=errors("extraction_in_use", "extraction_shared", "not_found", "request_invalid"))
def edit_target_bundle(pkg: ExtractionPkg, bid: str, body: M.BundleWordingPatch):
    return curation.Curation(pkg, "targets").edit_bundle(bid, body.model_dump(exclude_unset=True))
curation_routes("actions", curation.ActionFields, M.ActionView, M.ActionPatch)


@api.post("/packages/{pkg}/targets:import", tags=["targets"], response_model=M.TargetsImported, summary="Import targets that have ids elsewhere",
          description="All or nothing. Importing the same items again changes nothing; an external id that is repeated, or already "
                      "stands for different content, is refused.",
          responses=errors("extraction_in_use", "extraction_shared", "duplicate_external_id", "schema_invalid", "target_contradiction"))
def import_targets(pkg: ExtractionPkg, body: M.TargetsImport):
    return curation.import_targets(pkg, [i.model_dump(exclude_unset=True) for i in body.items], body.source_namespace)


@api.get("/packages/{pkg}/same-results", tags=["targets"], response_model=same_results.SameResults, summary="Which printed numbers report the same result",
         description="For the current targets and table cells: groups that are linked, groups that may be the same result, and whether the "
                     "values in each agree. No comparison or verdict depends on it.", responses=errors("package_invalid"))
def get_same_results(pkg: Pkg):
    return same_results.load(shared_extraction.targets_of(pkg))


@api.post("/packages/{pkg}/same-results", tags=["targets"], response_model=same_results.SameResults, summary="Ask a model which numbers report the same result",
          description="One call, with every value hidden from the model. Replaces the last search and keeps what a person decided.",
          responses=errors("extraction_in_use", "extraction_shared", "verbatim_overlap", "paper_scan_failed", "nothing_to_link", *AI_ERRORS, "unknown_profile", "llm_call_failed", "llm_timeout", "llm_call_cancelled", "llm_output_invalid", "package_invalid"))
def post_same_results(pkg: ExtractionPkg, body: M.SameResultsFind = Body(default_factory=M.SameResultsFind), breaking: Breaking = False):
    with ai_settings.use(pkg, "extraction", body.llm_profile, body.llm_model, breaking=breaking, remakes=False) as choice:
        body = _ai(body, choice)
        return same_results.find(pkg, profile=body.llm_profile, model=body.llm_model)


@api.post("/packages/{pkg}/same-results/decisions", tags=["targets"], response_model=same_results.SameResults, summary="Link or separate numbers, or undo that",
          responses=errors("extraction_in_use", "extraction_shared", "not_found", "links_contradict", "package_invalid"))
def post_same_results_decision(pkg: ExtractionPkg, body: M.SameResultsDecision):
    return same_results.decide(pkg, body.action, body.members, body.others)


@api.post("/packages/{pkg}/extraction/snapshots", tags=["targets"], response_model=extraction_stage.ExtractionSnapshot,
          responses=errors("targets_empty", "extraction_replaced", "snapshot_exists", "job_running", "package_read_only", "package_invalid"))
def take_snapshot(pkg: Pkg, force: bool = False):
    """Freeze the current extraction, reusing an unchanged snapshot unless forced."""
    return extraction_stage.take_snapshot(pkg, force=force)


@api.get("/packages/{pkg}/extraction/snapshots", tags=["targets"], response_model=list[extraction_stage.ExtractionSnapshotSummary],
         responses=errors("package_invalid"))
def list_snapshots(pkg: Pkg):
    """List local extraction snapshots in number order."""
    return extraction_stage.list_snapshots(pkg)


@api.get("/packages/{pkg}/extraction/snapshots/{number}", tags=["targets"], response_model=extraction_stage.ExtractionSnapshot,
         responses=errors("invalid_number", "not_found", "package_invalid", "package_version_unsupported", "package_version_newer"))
def get_snapshot(pkg: Pkg, number: int):
    """Read one immutable extraction."""
    return extraction_stage.get_snapshot(pkg, number)


@api.post("/packages/{pkg}/extraction/snapshots:apply", tags=["targets"], response_model=extraction_stage.ExtractionSnapshotRef,
          responses=errors("extraction_in_use", "extraction_shared", "invalid_number", "not_found", "targets_exist", "extraction_changed", "in_use", "name_taken", "job_running",
                           "package_read_only", "package_invalid", "package_version_unsupported", "package_version_newer"))
def apply_snapshot(pkg: ExtractionPkg, body: M.ApplySnapshotRequest):
    """Copy a registered package's snapshot into this package."""
    shared_extraction.refuse_own(pkg)
    src = Registry().get(body.source_package)
    versions.ensure_readable(src.root)
    return extraction_stage.apply_snapshot(pkg, extraction_stage.get_snapshot(src, body.number), src_pkg=src, overwrite=body.overwrite)


@api.get("/packages/{pkg}/extraction/shared", tags=["targets"], response_model=shared_extraction.SharedExtraction,
         summary="Which checks use the paper's extraction",
         description="All checks of a paper use its extraction. For a check: whether it uses the extraction as it is now. For the extraction: which "
                     "checks a change would make out of date.",
         responses=errors("package_invalid", "package_version_unsupported", "package_version_newer"))
def shared_extraction_status(pkg: Pkg):
    return shared_extraction.status(pkg)


@api.post("/packages/{pkg}/extraction:use", tags=["targets"], response_model=extraction_stage.ExtractionSnapshotRef | None,
          summary="Bring a check up to date with the paper's extraction",
          description="Replaces the check's targets, links and main claims by the extraction's as they are now, and records which. What the check "
                      "made from an earlier version is kept, and is out of date until it is made again. Null if there is nothing to take.",
          responses=errors("extraction_unavailable", "automation_running", "job_running", "targets_empty", "in_use", "name_taken", "extraction_replaced",
                           "package_read_only", "package_invalid", "package_version_unsupported", "package_version_newer"))
def use_extraction(pkg: Pkg):
    return shared_extraction.use(pkg, update=True)


@api.get("/packages/{pkg}/extraction/snapshot-ref", tags=["targets"], response_model=extraction_stage.ExtractionSnapshotRef | None,
         responses=errors("package_invalid", "package_version_unsupported", "package_version_newer"))
def snapshot_ref(pkg: Pkg):
    """Which snapshot was last applied, if any."""
    return extraction_stage.snapshot_ref(pkg)


@api.post("/packages/{pkg}/extraction:evaluate", tags=["targets"], response_model=extraction_eval.ExtractionEvaluation,
          summary="Evaluate an extraction stage against an external reference JSON",
          responses=errors("reference_invalid", "path_not_allowed", "invalid_number", "not_found",
                           "package_invalid", "package_version_unsupported", "package_version_newer"))
def evaluate_extraction(pkg: AnyPkg, body: M.EvaluateExtractionRequest):
    """Score the live extraction or an immutable snapshot deterministically against an external reference."""
    versions.ensure_readable(pkg.root)
    return extraction_eval.evaluate_package(pkg, body.reference_path, snapshot=body.snapshot)


@api.get("/packages/{pkg}/extraction", tags=["targets"], response_model=extraction_stage.PaperExtraction, summary="Everything extracted from the paper",
         description="The targets, the numbers that report the same result, the main claims and what the model was shown, as they hold now, with a "
                     "hash of the content. Needs no track. Calls no model.", responses=errors("package_invalid"))
def get_paper_extraction(pkg: Pkg):
    return extraction_stage.load(shared_extraction.targets_of(pkg))


@api.post("/packages/{pkg}/extraction", tags=["targets"], response_model=extraction_stage.ExtractionRun, summary="Extract everything the paper alone determines",
          description="Selects the passages to read, extracts the targets, links the numbers that report the same result and finds the main claims. It needs the "
                      "paper's parsed text, but no track, data or code. Answers when it is done. Each part is saved when it is "
                      "finished, and one that still fits is kept, so the same request resumes a run that stopped.",
          responses=errors("extraction_in_use", "extraction_shared", "source_missing", "source_ambiguous", "targets_empty", "verbatim_overlap", "paper_scan_failed", "unknown_recipe", "automation_running", "automation_stopping", "job_running", "extraction_changed",
                           *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed", "llm_call_failed", "llm_timeout",
                           "llm_call_cancelled", "llm_output_invalid", "package_invalid"))
def post_paper_extraction(pkg: ExtractionPkg, body: M.ExtractionRunRequest = Body(default_factory=M.ExtractionRunRequest), breaking: Breaking = False):
    with ai_settings.use(pkg, "extraction", body.llm_profile, body.llm_model, breaking=breaking) as choice:
        body = _ai(body, choice)
        return extraction_stage.run(pkg, body)


@api.post("/packages/{pkg}/extraction:cancel", tags=["targets"], response_model=M.ExtractionCancelled, summary="Stop a running extraction",
          description="Stops the current model call. The parts that are finished stay. Only for an extraction that this service runs.")
def cancel_paper_extraction(pkg: Pkg):
    return M.ExtractionCancelled(cancelled=extraction_stage.cancel(pkg))


@api.get("/packages/{pkg}/main-claims", tags=["targets"], response_model=main_claims.MainClaims, summary="The paper's main claims and the estimates behind them",
         description="Each claim is quoted from the paper, with the targets and table cells that directly support it; none is an answer too. "
                     "Advisory: no comparison, verdict or attestation depends on it.", responses=errors("package_invalid"))
def get_main_claims(pkg: Pkg):
    return main_claims.load(shared_extraction.targets_of(pkg))


@api.post("/packages/{pkg}/main-claims", tags=["targets"], response_model=main_claims.MainClaims, summary="Ask a model for the paper's main claims",
          description="One call. Replaces the last search and keeps what a person added, corrected or removed.",
          responses=errors("extraction_in_use", "extraction_shared", "verbatim_overlap", "paper_scan_failed", "no_cited_targets", *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed", "llm_call_failed", "llm_timeout", "llm_call_cancelled", "llm_output_invalid", "package_invalid"))
def post_main_claims(pkg: ExtractionPkg, body: M.MainClaimsFind = Body(default_factory=M.MainClaimsFind), breaking: Breaking = False):
    with ai_settings.use(pkg, "extraction", body.llm_profile, body.llm_model, breaking=breaking, remakes=False) as choice:
        body = _ai(body, choice)
        return main_claims.find(pkg, profile=body.llm_profile, model=body.llm_model)


@api.post("/packages/{pkg}/main-claims/items", tags=["targets"], response_model=main_claims.MainClaims, summary="Add a main claim by hand", status_code=201,
          responses=errors("extraction_in_use", "extraction_shared", "not_found", "request_invalid", "package_invalid"))
def post_main_claim(pkg: ExtractionPkg, body: M.MainClaimContent, response: Response):
    created(response, f"/v1/packages/{pkg.id}/main-claims")  # the new one is among them; there is no resource for a single claim
    return main_claims.add(pkg, body.quotes, body.direct, body.context, body.not_extracted)


@api.put("/packages/{pkg}/main-claims/items/{claim}", tags=["targets"], response_model=main_claims.MainClaims, summary="Correct a main claim",
         description="Replaces its sentences and links. The model's version is kept to go back to.",
         responses=errors("extraction_in_use", "extraction_shared", "not_found", "request_invalid", "package_invalid"))
def put_main_claim(pkg: ExtractionPkg, claim: str, body: M.MainClaimContent):
    return main_claims.correct(pkg, claim, body.quotes, body.direct, body.context, body.not_extracted)


@api.post("/packages/{pkg}/main-claims/items/{claim}/remove", tags=["targets"], response_model=main_claims.MainClaims, summary="Say that this isn't a main claim",
          description="A claim added by hand is deleted. One of the model's stays away after a new search too, and can be restored.",
          responses=errors("extraction_in_use", "extraction_shared", "not_found", "package_invalid"))
def remove_main_claim(pkg: ExtractionPkg, claim: str):
    return main_claims.remove(pkg, claim)


@api.post("/packages/{pkg}/main-claims/items/{claim}/restore", tags=["targets"], response_model=main_claims.MainClaims, summary="Undo a correction or a removal",
          responses=errors("extraction_in_use", "extraction_shared", "not_found", "package_invalid"))
def restore_main_claim(pkg: ExtractionPkg, claim: str):
    return main_claims.restore(pkg, claim)


@api.get("/packages/{pkg}/step-settings", tags=["actions"], response_model=step_settings.StepSettings, summary="How well the paper specifies each analysis step",
         description="The decisions (settings) in each step: unambiguous (the paper states it), unspecified, or assumed (a person, the data or the coding "
                     "agent chose a value), and what the current code assumes. No comparison or verdict depends on it.", responses=errors("package_invalid"))
def get_step_settings(pkg: Pkg):
    return step_settings.load(pkg)


@api.post("/packages/{pkg}/step-settings", tags=["actions"], response_model=step_settings.StepSettings, summary="Ask a model for the settings of each analysis step",
          description="One call, with the paper's results and the expected values hidden from the model. Replaces the last search and keeps what a person decided.",
          responses=errors("verbatim_overlap", "paper_scan_failed", "no_steps", *AI_ERRORS, "unknown_profile", "llm_call_failed", "llm_timeout", "llm_call_cancelled", "llm_output_invalid", "package_invalid"))
def post_step_settings(pkg: Pkg, body: M.StepSettingsFind = Body(default_factory=M.StepSettingsFind), breaking: Breaking = False):
    shared_extraction.use(pkg)
    with ai_settings.use(pkg, "extraction", body.llm_profile, body.llm_model, breaking=breaking, remakes=False) as choice:
        body = _ai(body, choice)
        return step_settings.find(pkg, profile=body.llm_profile, model=body.llm_model)


@api.post("/packages/{pkg}/step-settings/items", tags=["actions"], response_model=step_settings.StepSettings, summary="Add a setting", status_code=201,
          responses=errors("not_found", "quote_not_found", "request_invalid", "package_invalid"))
def add_step_setting(pkg: Pkg, body: M.StepSettingAdd, response: Response):
    shared_extraction.use(pkg)
    created(response, f"/v1/packages/{pkg.id}/step-settings")  # the new one is among them; there is no resource for a single setting
    return step_settings.add(pkg, body.model_dump(exclude_unset=True))


@api.patch("/packages/{pkg}/step-settings/items/{id}", tags=["actions"], response_model=step_settings.StepSettings, summary="Correct, settle or remove a setting",
           responses=errors("not_found", "quote_not_found", "request_invalid", "package_invalid"))
def patch_step_setting(pkg: Pkg, id: str, body: M.StepSettingPatch):
    shared_extraction.use(pkg)
    changes = body.model_dump(exclude_unset=True)
    return step_settings.edit(pkg, id, changes, removed=changes.pop("removed", None))


@api.delete("/packages/{pkg}/step-settings/items/{id}/review", tags=["actions"], response_model=step_settings.StepSettings,
            summary="Forget what a person changed in a setting", description="The model's setting counts again; one that a person added is deleted.",
            responses=errors("not_found", "package_invalid"))
def reset_step_setting(pkg: Pkg, id: str):
    shared_extraction.use(pkg)
    return step_settings.reset(pkg, id)


@api.post("/packages/{pkg}/targets:freeze", tags=["targets"], response_model=ResultsSchema, summary="Freeze the enabled targets",
          description="Writes `results_schema.json` from the enabled targets, without actions or a master script. In an original-code "
                      "package, confirmations of extraction mappings that were given for other targets are cleared.",
          responses=errors("verbatim_overlap", "paper_scan_failed", "job_running", "invalid_reference"))
def freeze_targets(pkg: Pkg):
    shared_extraction.use(pkg)
    return curation.freeze_targets(pkg)


# ---------- original code (Track A) ----------


@api.get("/packages/{pkg}/original-code/bundle-fingerprint", tags=["original-code"], response_model=str,
         summary="Hash the paths and live contents of the used inputs for comparison with a discovery scan",
         responses=errors("track_mismatch"))
def original_code_fingerprint(pkg: Pkg):
    original_code.require_track(pkg)
    return original_code.bundle_fingerprint(pkg)


@api.post("/packages/{pkg}/original-code:discover", tags=["original-code"], response_model=DiscoveryReport, summary="Scan the inputs for the authors' code",
          description="Static and read-only: scripts, what they call, read and write, shipped outputs, packages, runtimes on this machine, hazards "
                      "and suggested blockers. Runs no author code and stores nothing.")
def discover_original_code(pkg: Pkg):
    return discovery.discover(pkg)


@api.get("/packages/{pkg}/original-code", tags=["original-code"], response_model=OriginalCodeSpec, summary="Entrypoints, extraction mappings and blockers",
         responses=errors("not_found"))
def get_original_code(pkg: Pkg):
    return original_code.get_spec(pkg)


@api.put("/packages/{pkg}/original-code", tags=["original-code"], response_model=OriginalCodeSpec, summary="Create or replace original_code.json",
         description="Fingerprints are computed by the server. The targets are frozen if they weren't. A mapping whose content changed loses its "
                     "confirmation, unless it comes with a new one: `confirmed_by` alone, or with the `mapping_fingerprint` of the new content. "
                     "The approval of a ported script is kept while the translation, the original and the rationale are the approved ones, and is "
                     "cleared otherwise; approval fields in the body are ignored (use `…/original-code/ports/{entrypoint}:approve`). "
                     "201 the first time, 200 when replacing.",
         responses={201: {"model": OriginalCodeSpec, "description": "created"}, **errors("track_mismatch", "invalid_reference", "staging_collision", "job_running")})
def put_original_code(pkg: Pkg, body: OriginalCodeSpec, response: Response):
    shared_extraction.use(pkg)
    first = original_code.load_spec(pkg) is None
    out = original_code.save_spec(pkg, body)
    if first:
        created(response, f"/v1/packages/{pkg.id}/original-code")
    return out


@api.get("/packages/{pkg}/original-code/mappings", tags=["original-code"], response_model=M.MappingReview,
         summary="Review output mappings against frozen target types without reported values", responses=errors("track_mismatch"))
def get_mappings(pkg: Pkg):
    original_code.require_track(pkg)
    with pkg.locked():
        spec, frozen = original_code.load_spec(pkg), curation.load_frozen(pkg)
        mappings = {m.target_id: m for m in spec.mappings} if spec else {}
        passages = extractions.Passages(pkg)
        return M.MappingReview(
            spec=spec, spec_sha256=original_code.file_digest(pkg, original_code.FILE),
            target_set_sha256=curation.target_set_sha256(frozen.results) if frozen else None,
            targets=[M.MappingTarget(id=t.id, type=t.type, description=t.description,
                                     incompatible=t.id in mappings and (not extractor.compatible(t, mappings[t.id], passages) or
                                                                        bool(original_code.option_errors(mappings[t.id], t.options))))
                     for t in frozen.results] if frozen else [])


@api.put("/packages/{pkg}/original-code/mappings/{target}", tags=["original-code"], response_model=OriginalCodeSpec,
         summary="Set or remove one mapping against the reviewed configuration and frozen targets",
         responses=errors("track_mismatch", "not_found", "invalid_reference", "mapping_stale", "staging_collision", "job_running"))
def put_mapping(pkg: Pkg, target: str, body: M.MappingUpdate):
    shared_extraction.use(pkg)
    change = body.mapping.reviewer if isinstance(body.mapping, M.MappingConfirmation) else body.mapping
    return original_code.save_mapping(pkg, target, change, body.expected_spec_sha256, body.expected_target_set_sha256)


@api.post("/packages/{pkg}/original-code/ports/{entrypoint}:approve", tags=["original-code"], response_model=EntrypointSpec, summary="Approve a ported script",
          description="Takes the hashes of the translation and of the original as the person reviewed them; refused if either file is another one. "
                      "Until then, and after any change to either file, runs are refused. Updates `REPRODUCTION-NOTES.txt`.",
          responses=errors("track_mismatch", "not_found", "invalid_reference", "schema_invalid", "port_stale", "job_running"))
def approve_port(pkg: Pkg, entrypoint: str, body: M.PortApproval):
    shared_extraction.use(pkg)
    return original_code.approve_port(pkg, entrypoint, **body.model_dump())


@api.post("/packages/{pkg}/original-code/suggested-blockers/{index}:accept", tags=["original-code"], response_model=OriginalCodeSpec,
          summary="Accept a blocker the assistant suggested",
          description="Moves `suggested_blockers[index]` (counted from 0) to `blockers`, as declared by `accepted_by`. A declared blocker "
                      "stops the claims it covers at tier 2 of the verdict; only a code a person may declare can be accepted (422 `blocker_not_declarable`). "
                      "Blockers change no run: the latest run stays current (unless an earlier version recorded it with the hash of the "
                      "file's bytes), but the report made before is out of date; create it again with `PUT …/report`. "
                      "Refused with 409 `mapping_stale` if original_code.json is no "
                      "longer the one reviewed (`expected_spec_sha256`).",
          responses=errors("track_mismatch", "not_found", "schema_invalid", "mapping_stale", "blocker_not_declarable", "job_running"))
def accept_suggested_blocker(pkg: Pkg, index: int, body: M.BlockerAcceptance):
    shared_extraction.use(pkg)
    return original_code.decide_suggested_blocker(pkg, index, expected_spec_sha256=body.expected_spec_sha256, accepted_by=body.accepted_by)


@api.post("/packages/{pkg}/original-code/suggested-blockers/{index}:dismiss", tags=["original-code"], response_model=OriginalCodeSpec,
          summary="Dismiss a blocker the assistant suggested",
          description="Removes `suggested_blockers[index]` (counted from 0). Refused with 409 `mapping_stale` if original_code.json is no "
                      "longer the one reviewed (`expected_spec_sha256`).",
          responses=errors("track_mismatch", "not_found", "mapping_stale", "job_running"))
def dismiss_suggested_blocker(pkg: Pkg, index: int, body: M.BlockerDismissal):
    shared_extraction.use(pkg)
    return original_code.decide_suggested_blocker(pkg, index, expected_spec_sha256=body.expected_spec_sha256, accepted_by=None)


@api.get("/packages/{pkg}/repairs", tags=["original-code"], response_model=RepairsFile, summary="Repairs of author code",
         description="Local to this machine: repairs quote the authors' code and are never archived. Open proposals carry the composed "
                     "fingerprint as it is now.",
         responses=errors("track_mismatch"))
def list_repairs(pkg: Pkg):
    original_code.require_track(pkg)
    return repairs.list_repairs(pkg)


@api.post("/packages/{pkg}/repairs", tags=["original-code"], status_code=201, response_model=RepairPatch, summary="Propose a repair",
          description="Nothing in `inputs/` is changed. `path_portability` counts as not changing outputs only if nothing but paths of reading "
                      "calls changes and each names the same file, now as a used input.",
          responses=errors("track_mismatch", "invalid_reference", "schema_invalid", "patch_apply_failed", "patch_requires_output_changing", "staging_collision"))
def propose_repair(pkg: Pkg, body: M.RepairCreate, response: Response):
    p = repairs.propose_repair(pkg, body.model_dump())
    created(response, f"/v1/packages/{pkg.id}/repairs")
    return p


@api.post("/packages/{pkg}/repairs/{patch_id}:approve", tags=["original-code"], response_model=RepairPatch, summary="Approve a repair",
          description="Takes the fingerprints the person saw; refused if the file, the inputs, the patch or the other approved patches to the file "
                      "changed since. Updates `REPRODUCTION-NOTES.txt`.",
          responses=errors("track_mismatch", "not_found", "patch_stale", "patch_apply_failed", "patch_requires_output_changing", "staging_collision", "job_running"))
def approve_repair(pkg: Pkg, patch_id: str, body: M.RepairApproval):
    return repairs.approve_repair(pkg, patch_id, **body.model_dump())


@api.post("/packages/{pkg}/repairs/{patch_id}:reject", tags=["original-code"], response_model=RepairPatch, summary="Reject a repair, or withdraw its approval",
          responses=errors("track_mismatch", "not_found", "patch_stale", "job_running"))
def reject_repair(pkg: Pkg, patch_id: str):
    return repairs.reject_repair(pkg, patch_id)


# ---------- script ----------


@api.get("/packages/{pkg}/script", tags=["script"], response_model=M.ScriptState, summary="The master script and its remaining TODO(LLM): markers")
def get_script(pkg: Pkg):
    m = pkg.load()
    tpl = scripts.current_template(pkg)
    return M.ScriptState(template=tpl.id if tpl else None, command=tpl.command if tpl else None, master=tpl.master if tpl else None,
                         agent_prompt=scripts.AGENT_PROMPT if tpl else None, todo=scripts.todo_status(pkg, tpl) if tpl else None,
                         files=m.by_kind("script") + m.by_kind("export"))


@api.put("/packages/{pkg}/script", tags=["script"], response_model=M.ScriptResult, summary="Create or replace the master script",
         description="Resolves the plan (load steps for used data inputs → enabled actions → results step), writes "
                     "`analysis_plan.json`, `results_schema.json`, the template's files and README.md. Returns 201 the first "
                     "time, 200 when replacing. Files edited since they were generated (e.g. by the agent) are "
                     "protected: `on_modified` = refuse (409), keep (regenerate the rest) or overwrite.",
         responses={201: {"model": M.ScriptResult, "description": "created"}, **errors("verbatim_overlap", "paper_scan_failed", "track_mismatch", "unknown_template", "nothing_to_script", "script_modified", "invalid_reference")})
def put_script(pkg: Pkg, body: M.ScriptRequest, response: Response):
    shared_extraction.use(pkg)
    out = scripts.write(pkg, body.template, body.on_modified)
    if out["created"]:
        created(response, f"/v1/packages/{pkg.id}/script")
    return out


# ---------- jobs ----------

JOB_ERRORS = errors("not_found")


@api.get("/agent-profiles", tags=["service"], response_model=list[M.AgentProfileView], summary="Configured coding-agent profiles")
def agent_profiles():
    cfg = settings()
    return [M.AgentProfileView(name=n, default=n == cfg.agent_default_profile, argv=p.argv, tools=p.tools, exec_tools=p.exec_tools,
                               no_exec_argv=p.no_exec_argv, no_exec_env=p.no_exec_env, model=p.model, effort=p.effort, timeout_s=p.timeout_s, events=p.events, available=providers.available(p.argv), exec_restriction=providers.exec_restriction(p)) for n, p in cfg.agent_profiles.items()]


@api.get("/run-isolation", tags=["service"], response_model=M.RunIsolationStatus, summary="Original-code sandbox status")
def run_isolation():
    return M.RunIsolationStatus(**asdict(sandbox.probe_sandbox()), enforce_sandbox=settings().run_enforce_sandbox,
                                dependency_install_scope=settings().run_dependency_install_scope)


@api.post("/packages/{pkg}/jobs", tags=["jobs"], status_code=202, response_model=Job, summary="Start a job",
          description="`type: codegen` runs the configured coding agent in the package folder to implement the master script's "
                      "`TODO(LLM):` markers. `type: run` runs the package's master script or staged original-code entrypoints "
                      "(output and errors as `log` events), then checks `outputs/results.json`. A coding agent's job lists the files "
                      "it changed and undoes changes to files it may not change. `type: install_deps` (either track) installs R and Python packages, outside the sandbox and without starting "
                      "any of the package's scripts; packages that don't exist are listed in the result and don't make it fail. `type: original_code_assist` "
                      "runs a coding agent that proposes repairs and translated scripts; whatever it may not change is undone and makes the "
                      "job fail, and nothing it proposes is approved. Returns 202 at once; follow the job at its `Location`, its progress at `…/events`.",
          responses=errors("verbatim_overlap", "paper_scan_failed", "script_missing", "track_exec_disallowed", "job_running", *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed", "exec_restriction_unsupported",
                           "job_start_failed", "program_not_found", "original_code_blocked", "isolation_unavailable", "staging_collision", "patch_stale",
                           "port_unapproved", "port_stale", "track_mismatch", "library_unusable", "schema_invalid"))
def create_job(pkg: Pkg, body: Annotated[M.JobCreate, Body()], response: Response, breaking: Breaking = False):
    if not isinstance(body, M.InstallDepsJobCreate):
        shared_extraction.use(pkg)
    agent = isinstance(body, (M.CodegenJobCreate, M.OriginalCodeAssistJobCreate))
    with ai_settings.use(pkg, "coding", body.profile, body.model, breaking=breaking) if agent else ai_settings.use(pkg) as choice:
        if agent:
            body = _ai(body, choice)
        if isinstance(body, M.RunJobCreate):
            job = run.start(pkg, runs=body.runs, allow_unconfined=body.allow_unconfined)
        elif isinstance(body, M.InstallDepsJobCreate):
            job = deps.start(pkg, r=body.r, r_forge=body.r_forge, r_github=body.r_github, allow_github=body.allow_github,
                             python=body.python, scope=body.scope, from_discovery=body.from_discovery)
        elif isinstance(body, M.OriginalCodeAssistJobCreate):
            job = original_code_agent.start(pkg, **body.model_dump(exclude={"type"}))
        else:
            job = codegen.start(pkg, profile=body.profile, allow_exec=body.allow_exec, instructions=body.instructions, model=body.model, blind=body.blind)
    package_provenance.manual_job(pkg, job.type)
    response.headers["Location"] = f"/v1/packages/{pkg.id}/jobs/{job.id}"
    return job


@api.get("/jobs", tags=["jobs"], response_model=list[M.RunningJob], summary="Jobs running now, in all packages",
         description="Only jobs that are running in this service, oldest first (finished jobs are listed per package). "
                     "Clients use it to warn before stopping the service, which ends them as `interrupted`.")
def running_jobs(page: Paged):
    ids = {p.root.resolve(): p.id for p in Registry().list()}
    out = []
    for root, jid in jobs.running():
        pid = ids.get(root.resolve())
        if pid is None:
            continue  # the package was unregistered while its job runs
        job = jobs.load(Package(pid, root), jid)
        if job.status == "running":
            out.append(M.RunningJob(package=pid, job=job))
    return page(sorted(out, key=lambda r: r.job.created_at))


@api.get("/running", tags=["jobs"], response_model=list[M.RunningWork], summary="What stopping the service would interrupt, in all packages",
         description="Full AI runs, extractions and jobs running in this service, one per package: a pass stands for the job it waits for. "
                     "Clients ask before they stop or restart the service, which ends all of it as `interrupted`.")
def running_work(page: Paged):
    ids = {p.root.resolve(): p.id for p in Registry().list()}
    return page([M.RunningWork(package=ids.get(root.resolve()) or f"(unregistered) {root.name}", kind=kind)
                 for root, kind in lifecycle.running()])


@api.post("/packages/{pkg}/jobs:preview", tags=["jobs"], response_model=M.PromptPreview, summary="Show the prompt of a coding agent's job",
          description="Takes the body of `POST …/jobs` with `type: codegen` or `type: original_code_assist` and returns what would be sent. Starts no "
                      "agent and stores nothing.",
          responses=errors("script_missing", "track_exec_disallowed", "track_mismatch", *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed", "exec_restriction_unsupported"))
def preview_job(pkg: Pkg, body: Annotated[M.AgentJobCreate, Body()]):
    body = _ai(body, ai_settings.peek(pkg, "coding", body.profile, body.model))
    if isinstance(body, M.OriginalCodeAssistJobCreate):
        p = original_code_agent.plan(pkg, **body.model_dump(exclude={"type"}))
    else:
        p = codegen.plan(pkg, profile=body.profile, allow_exec=body.allow_exec, instructions=body.instructions, model=body.model, blind=body.blind)
    return M.PromptPreview(prompt=p.prompt, argv=p.argv, profile=p.name, model=resolve_model(p.name, p.profile, body.model), effort=resolve_effort(p.name, p.profile), env=p.env,
                           **providers.preview(p.profile, p.argv))


@api.get("/packages/{pkg}/provenance", tags=["packages"], response_model=PackageProvenance, summary="Local workflow attribution and baseline")
def get_provenance(pkg: Pkg):
    return package_provenance.get(pkg)


@api.get("/packages/{pkg}/provenance/diff", tags=["packages"], response_model=BaselineDiff,
         summary="Compare current files with the Full AI baseline", responses=errors("baseline_missing", "baseline_corrupt"))
def provenance_diff(pkg: Pkg):
    return package_provenance.diff_from_baseline(pkg)


@api.post("/packages/{pkg}/provenance:restore-baseline", tags=["packages"], response_model=PackageProvenance,
          summary="Restore tracked products from the Full AI baseline",
          responses=errors("baseline_missing", "baseline_corrupt", "baseline_inputs_changed", "automation_running", "job_running"))
def restore_baseline(pkg: Pkg):
    return package_provenance.restore_baseline(pkg)


@api.get("/packages/{pkg}/history", tags=["packages"], response_model=HistoryList, summary="Local package history, oldest first")
def get_history(pkg: Pkg, component: HistoryComponent | None = None,
                limit: Annotated[int | None, Query(ge=1)] = None, since_seq: Annotated[int | None, Query(ge=0)] = None):
    """Return events after since_seq. The total counts matching events before applying the limit."""
    return history.read_events(pkg, component=component, limit=limit, since_seq=since_seq)


@api.get("/packages/{pkg}/jobs", tags=["jobs"], response_model=list[Job], summary="List jobs (oldest first)")
def list_jobs(pkg: Pkg, page: Paged):
    return page(jobs.list_jobs(pkg))


@api.get("/packages/{pkg}/jobs/{job}", tags=["jobs"], response_model=Job, summary="Get a job", responses=JOB_ERRORS)
def get_job(pkg: Pkg, job: str):
    return jobs.load(pkg, job)


@api.delete("/packages/{pkg}/jobs/{job}", tags=["jobs"], status_code=202, response_model=Job, summary="Cancel a running job",
            description="Stops the whole process group (SIGTERM, then SIGKILL). The job then ends with status `cancelled`; "
                        "the record is kept. A job another process runs (the app's service, `rc`, a script) is cancelled "
                        "there: `job_elsewhere` names its process.", responses=errors("not_found", "job_finished", "job_elsewhere"))
def cancel_job(pkg: Pkg, job: str):
    return jobs.cancel(pkg, job)


@api.get("/packages/{pkg}/jobs/{job}/events", tags=["jobs"], response_model=list[JobEvent], summary="Progress events",
         description="The agent's messages, tool calls and tool results, parsed from its output. JSON (`?after=N` returns "
                     "events with seq > N), or with `Accept: text/event-stream` a Server-Sent Events stream that follows the "
                     "job live and ends with an `end` event carrying the final job record (`Last-Event-ID` resumes).",
         responses={**JOB_ERRORS, 200: {"content": {"application/json": {}, "text/event-stream": {}}}})
def job_events(pkg: Pkg, job: str, request: Request, after: Annotated[int, Query(ge=0)] = 0):
    last = after
    if (value := request.headers.get("last-event-id")) is not None:
        try:
            if not value.isascii() or not value.isdecimal():
                raise ValueError
            last = int(value)
        except ValueError:
            raise ApiError(422, "request_invalid", "Last-Event-ID must be a non-negative integer")
    j = jobs.load(pkg, job)
    path = pkg.path(j.stdout)
    if "text/event-stream" not in request.headers.get("accept", ""):
        return read_events(path, j.events_format, after, final=j.status != "running")
    return StreamingResponse(_sse(jobs.Progress(pkg, job, after=last)), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def _sse(progress: jobs.Progress):
    idle = 0.0
    while True:
        for e in await run_in_threadpool(progress.poll):
            yield f"id: {e.seq}\nevent: {e.kind}\ndata: {e.model_dump_json(exclude_none=True)}\n\n"
            idle = 0.0
        if progress.final:
            yield f"event: end\ndata: {progress.final.model_dump_json(exclude_none=True)}\n\n"
            return
        await asyncio.sleep(0.3)
        idle += 0.3
        if idle >= 15:
            yield ": keep-alive\n\n"
            idle = 0.0


@api.get("/packages/{pkg}/jobs/{job}/stdout", tags=["jobs"], response_class=PlainTextResponse, summary="Raw stdout of the job", responses=JOB_ERRORS)
def job_stdout(pkg: Pkg, job: str):
    j = jobs.load(pkg, job)
    p = pkg.path(j.stdout)
    return PlainTextResponse(p.read_text(encoding="utf-8", errors="replace") if p.exists() else "")


# ---------- automated workflow ----------

AUTOMATION_PAUSES = ("source_missing", "source_ambiguous", "inputs_missing", "targets_empty", "actions_empty", "targets_review", "script_stale", "codegen_failed",
                     "todo_remaining", "execution_consent_required", "run_failed", "outputs_invalid", "run_stopped", "dependency_install_failed", "original_code_setup_required",
                     "mapping_review_required", "isolation_unavailable", "exec_restriction_unsupported", "automation_interrupted", "automation_cancelled")


@api.get("/packages/{pkg}/automation", tags=["automation"], response_model=automation.AutomationState | None, summary="The Full AI run's state",
         description="null if it never ran here. `status` running, paused (a person must act: see `problem`, with `place` and `hint`), completed "
                     "(`outcome`: the report and, for original code, the verdict), failed, cancelled, or interrupted (its process stopped while it ran). "
                     "Example pause and failure codes: " + ", ".join(f"`{c}`" for c in AUTOMATION_PAUSES) +
                     ". A called step can report additional problem codes.")
def get_automation(pkg: Pkg):
    return automation.status(pkg)


@api.post("/packages/{pkg}/automation", tags=["automation"], status_code=202, response_model=automation.AutomationState, summary="Start or resume Full AI",
          description="Runs the existing steps in order in the service, up to the local report: target (and action) extraction with the LLM profile, "
                      "for Recreation the master script, editing-only code generation and up to `max_revisions` informed revisions "
                      "after the first attempt, even if it failed (default 2, 0 to disable), for Computational the setup assistant, automatic repairs "
                      "and translations, and bounded retries with run logs. Runs use the OS sandbox when available and staged copies otherwise. "
                      "`allow_execution` includes installing dependencies outside the sandbox, including after setup. The workflow ends with the report. Targets and actions are extracted only in a package that never had any. `mode: "
                      "review_targets` stops after the targets for review. `mode: extraction` saves a snapshot without running an analysis. Nothing is run without `allow_execution: true` in this request (never "
                      "stored). Returns 202 at once; follow `GET …/automation`, and the job it waits for at `…/jobs/{job}/events`.",
          responses=errors("extraction_in_use", "extraction_shared", "automation_running", "automation_paused", "automation_not_resumable", "automation_stale", "automation_stopping", "job_running", "unknown_template"))
def post_automation(pkg: ExtractionPkg, body: automation.AutomationRequest, breaking: Breaking = False):
    return automation.submit(pkg, body, breaking=breaking)


@api.post("/packages/{pkg}/automation:cancel", tags=["automation"], response_model=automation.AutomationState | None,
          summary="Cancel the Full AI run",
          description="Request cancellation of a running pass, including its current extraction call or job. If the pass has already stopped, "
                      "returns its recorded state. A pass in another process can only be cancelled there (`automation_elsewhere`).",
          responses=errors("automation_elsewhere"))
def cancel_automation(pkg: Pkg):
    return automation.cancel(pkg)


@api.delete("/packages/{pkg}/automation", tags=["automation"], status_code=204, summary="Discard the stopped workflow's record",
            description="A stopped pass's record is discarded, so a new one can start. The package's files are kept.",
            responses=errors("automation_running"))
def delete_automation(pkg: Pkg):
    automation.discard(pkg)
    return Response(status_code=204)


# ---------- comparison ----------


@api.get("/packages/{pkg}/comparison", tags=["comparison"], response_model=Comparison, summary="Compare reproduced results with the targets",
         description="Reads `outputs/results.json` and compares it with the targets of `results_schema.json` (the ones the code "
                     "was written against). Numbers are rounded to the reported decimals (`rounding=reported`) or to a fixed "
                     "number; one that then differs by 1 unit of its last decimal is a rounding match, which counts as a match, and any other that differs by at most `partial_units` units of the last digit is partial (by 1 if the paper prints a single significant digit); tables are compared cell by cell.",
         responses=errors("script_missing", "results_missing", "run_required", "job_running", "verbatim_overlap", "paper_scan_failed"))
def get_comparison(pkg: Pkg, rounding: Annotated[str, Query(pattern=r"^(reported|[0-9]|10)$")] = "reported",
                   partial_units: Annotated[int, Query(ge=0, le=9)] = 5):
    st = CompareSettings(rounding="reported" if rounding == "reported" else int(rounding), partial_units=partial_units)
    return run.comparison(pkg, st)


@api.get("/packages/{pkg}/attempts", tags=["comparison"], response_model=M.AttemptsView, summary="The first attempt and the informed revisions",
         description="Track B: `attempts.json` and a summary (first-attempt and latest counts, per-target changes, scope changes). The first "
                     "attempt is frozen when the comparison is revealed (`GET …/comparison`, the report) or a revision is opened.",
         responses=errors("track_mismatch"))
def get_attempts(pkg: Pkg):
    if not attempts.applies(pkg):
        raise conflict("track_mismatch", "attempts are recorded for recreation packages")
    rec = attempts.load(pkg)
    return M.AttemptsView(record=rec, summary=attempts.summarize(pkg, rec) if rec else None, stage=attempts.stage(pkg))


@api.post("/packages/{pkg}/attempts", tags=["comparison"], status_code=201, response_model=Attempt, summary="Open an informed revision",
          description="Records why the next attempt is made and the basis of each change (`ambiguity`: the paper leaves it open; `departure`: "
                      "departs from a method the paper states; `correction`: fixes a coding error). Freezes an open first attempt as it "
                      "stands. Revisions also open by themselves when changed code is run; their rationale can be added later.",
          responses=errors("track_mismatch", "job_running", "invalid_reference"))
def post_attempt(pkg: Pkg, body: M.RevisionCreate, response: Response):
    a = attempts.open_revision(pkg, body.rationale, body.changes)
    created(response, f"/v1/packages/{pkg.id}/attempts")
    return a


@api.put("/packages/{pkg}/attempts/{number}/rationale", tags=["comparison"], response_model=Attempt, summary="Record a revision's rationale",
         responses=errors("not_found", "first_attempt", "invalid_reference", "track_mismatch"))
def put_rationale(pkg: Pkg, number: int, body: M.RevisionCreate):
    return attempts.set_rationale(pkg, number, body.rationale, body.changes)


@api.get("/packages/{pkg}/usage", tags=["jobs"], response_model=usage.UsageReport,
         summary="Model token usage from retained CLI logs, including retries",
         description="Each invocation lists the requested model and model_used when identifiable, even without token counts. "
                     "Counts cover completed Codex turns, OpenCode steps and Antigravity results. Cached tokens are included in input, reasoning in output. "
                     "Missing or unsupported usage is unmeasured. Totals sum the measured calls.")
def get_usage(pkg: Pkg):
    return usage.report(pkg)


@api.get("/packages/{pkg}/evidence", tags=["comparison"], response_model=ExecutionEvidence,
         summary="Recorded process evidence and changes since the latest run")
def get_evidence(pkg: Pkg):
    return evidence.get(pkg)


@api.get("/packages/{pkg}/verdict", tags=["original-code"], response_model=PackageVerdict, summary="The verdict on an original-code package, as it is now",
         description="Policy `reprocrowd-verdict/4`: every target's status from the latest run of the authors' code, and the package's. Always "
                     "compares strictly (reported rounding, no tolerance). `PUT …/report` writes it to `verdict.json`. "
                     "For older setups or verdicts, consult the saved report instead.",
         responses=errors("track_mismatch", "package_read_only"))
def get_verdict(pkg: Pkg):
    original_code.require_track(pkg)
    return verdict.evaluate(pkg)


@api.put("/packages/{pkg}/verdict/review", tags=["original-code"], response_model=VerdictReview,
         summary="Endorse the current Computational verdict after reviewing its method and exceptions",
         description="Changes package attribution only. Regenerate the report to include the review. A newer run or changed assessment invalidates it.",
         responses=errors("track_mismatch", "review_stale", "schema_invalid", "job_running"))
def put_verdict_review(pkg: Pkg, body: M.VerdictReviewCreate):
    return attestations.endorse(pkg, expected=body.expected, reviewed_by=body.reviewed_by)


# ---------- figure comparisons and attestations (before the routes that take a target id) ----------


@api.get("/packages/{pkg}/figures/comparison", tags=["report"], response_model=figure_check.FigureComparisons,
         summary="Read the saved advisory figure comparisons",
         description="Marks each result stale if the target or either image is gone, either image changed, or the prompt or answer format changed.", responses=errors("package_invalid"))
def get_figure_comparison(pkg: Pkg):
    return figure_check.load(pkg)


@api.post("/packages/{pkg}/figures/comparison", tags=["report"], response_model=figure_check.FigureComparisons,
          summary="Ask a model to compare reproduced figures with the originals",
          description="Sends one pair of images per enabled figure that needs a check. Requires a profile that runs `codex exec`, so naming one here doesn't change the AI settings. "
                      "Returns saved results and reasons for skipped figures. The advice stays local and changes no attestation, verdict or report.",
          responses=errors("comparison_missing", *AI_ERRORS, "unknown_profile", "images_unsupported", "job_running", "automation_running",
                           "llm_call_cancelled", "package_invalid"))
def post_figure_comparison(pkg: Pkg, body: M.FigureComparisonRequest = Body(default_factory=M.FigureComparisonRequest)):
    with ai_settings.use_once(pkg, "extraction", body.llm_profile, body.llm_model) as choice:
        body = _ai(body, choice)
        return figure_check.compare(pkg, profile=body.llm_profile, model=body.llm_model, only=body.targets)


@api.get("/packages/{pkg}/figures/attestations", tags=["original-code"], response_model=AttestationsFile, summary="Reviews of the Computational verdict and individual figures",
         description="Including attestations of earlier runs and figures, which no longer count.", responses=errors("track_mismatch"))
def get_attestations(pkg: Pkg):
    return attestations.get(pkg)


@api.put("/packages/{pkg}/figures/{target}/attestation", tags=["original-code"], response_model=FigureAttestation, summary="Attest how a reproduced figure compares",
         description="Bound to the latest run, its reproduced figure and the original in `targets/figures/` (if there is one); replaces the target's "
                     "earlier attestation. The request names the run and both figures the person reviewed (`expected_original_figure_sha256: null` when "
                     "they compared with the paper, there being no crop); if any of them differs when saving, even a newer run with identical "
                     "bytes, it is refused with `attestation_stale`. The run stays current, but the report has to be created again.",
         responses=errors("track_mismatch", "not_found", "not_a_figure_target", "figure_not_reproduced", "attestation_stale", "schema_invalid", "job_running"))
def put_attestation(pkg: Pkg, target: str, body: M.AttestationCreate):
    return attestations.attest(pkg, target, **body.model_dump())


# ---------- figure crops ----------

CROP_ERRORS = errors("not_found", "not_a_figure_target", "no_figure_reference", "no_coordinates", "pdf_unknown", "not_convertible")


@api.get("/packages/{pkg}/coordinates", tags=["report"], response_model=list[M.CoordinateReport], summary="What each full text locates on the PDF",
         description="Read from the full-text files: which can carry coordinates, how many real figures and tables they locate, "
                     "and on which PDF, confirmed by the hash GROBID and Docling record where possible.")
def get_coordinates(pkg: Pkg):
    return coordinates.report(pkg)


@api.put("/packages/{pkg}/figures/{target}", tags=["report"], response_model=M.CropResult, summary="Get the original figure of a figure target",
         description="Writes `targets/figures/<target>.png`, best first: the image as published, when a JATS full text names it and Europe PMC "
                     "(or PLOS, for its own JATS) has it; the figure's area, from a full text that locates it (matched by caption when the target refers to an extraction "
                     "without coordinates, such as JATS or a reconciled one); the whole page with the figure's caption. `method` says which, and "
                     "`note` why the published image wasn't available if that failed. Naming a `pdf` skips the published image. "
                     "The report shows the original next to the reproduced figure. "
                     "201 the first time, 200 when replacing.",
         responses={201: {"model": M.CropResult, "description": "created"}, **CROP_ERRORS})
def put_figure(pkg: Pkg, target: str, response: Response, body: M.CropRequest = Body(default_factory=M.CropRequest)):
    first = pkg.load().get(f"figure-{target.lower()}") is None
    out = figures.crop(pkg, target, body.pdf, body.scale)
    if first:
        created(response, f"/v1/packages/{pkg.id}/figures/{target}")
    return out


@api.put("/packages/{pkg}/figures", tags=["report"], response_model=list[M.CropOutcome], summary="Get the original figures of all figure targets",
         description="Like `PUT …/figures/{target}` for every enabled figure target; problems are reported per target.")
def put_figures(pkg: Pkg, body: M.CropRequest = Body(default_factory=M.CropRequest)):
    return figures.crop_all(pkg, body.pdf, body.scale)


@api.get("/packages/{pkg}/figures", tags=["report"], response_model=list[M.FigureOriginal], summary="The originals made so far")
def list_figures(pkg: Pkg):
    return figures.listing(pkg)


@api.get("/packages/{pkg}/figures/{target}", tags=["report"], response_class=FileResponse, summary="The crop (PNG)", responses=errors("not_found"))
def get_figure(pkg: Pkg, target: str):
    r = pkg.load().get(f"figure-{target.lower()}")
    if r is None or not pkg.path(r.path).is_file():
        raise not_found("figure crop", target)
    return FileResponse(pkg.path(r.path), media_type="image/png")


# ---------- report and archive ----------


@api.put("/packages/{pkg}/report", tags=["report"], response_model=M.ReportResult, summary="Create or replace the report",
         description="Writes `report.html` (results comparison, provenance diagram, sources and LLM provenance, inputs, plan, "
                     "every file with its hash) and `comparison.json`. In an original-code package also `verdict.json`; a blocked one "
                     "gets a report without results and comparison. 201 the first time, 200 when replacing.",
         responses={201: {"model": M.ReportResult, "description": "created"}, **errors("verbatim_overlap", "paper_scan_failed", "script_missing", "results_missing", "package_invalid", "job_running", "checks_busy")})
def put_report(pkg: Pkg, body: CompareSettings, response: Response):
    first = pkg.load().get("report") is None
    out = report.write_report(pkg, body)
    if body != CompareSettings():
        package_provenance.record_person_change(pkg, "report", "changed_by_person")
    if first:
        created(response, f"/v1/packages/{pkg.id}/report")
    return out


@api.get("/packages/{pkg}/report", tags=["report"], response_class=HTMLResponse, summary="The report (HTML)",
         description="report.html; an interpretive assessment that was removed or no longer matches the package is left out of the response.",
         responses=errors("report_missing", "checks_busy"))
def get_report(pkg: Pkg):
    if not pkg.load().get("report"):
        raise ApiError(409, "report_missing", "create the report first (PUT …/report)")
    return HTMLResponse(report.served_html(pkg))


@api.get("/packages/{pkg}/interpretation", tags=["report"], response_model=M.InterpretationView,
         summary="Get the stored opt-in interpretive assessment",
         description="Returns `interpretation.json` together with whether it still matches the available checks of this paper.",
         responses=errors("not_found", "interpretation_invalid", "checks_busy"))
def get_interpretation(pkg: Pkg):
    saved = interpretation.get(pkg)
    stale, reason = interpretation.status(pkg, saved)
    return M.InterpretationView(interpretation=saved, stale=stale, stale_reason=reason)


@api.get("/packages/{pkg}/interpretation/prompt", tags=["report"], response_model=M.InterpretationPrompt,
         summary="Show the prompt the stored interpretive assessment was made with",
         description="Returns the prompt saved with the assessment's own LLM call (`llm-calls/<id>/prompt.txt`), custom instructions included. "
                     "Refuses rather than fall back to another prompt when it is missing or no longer matches the assessment. Local only: "
                     "`llm-calls/` is never archived.",
         responses=errors("not_found", "interpretation_invalid", "interpretation_prompt_unavailable"))
def get_interpretation_prompt(pkg: Pkg):
    saved, call = interpretation.require_saved_prompt(pkg)
    return M.InterpretationPrompt(call_id=call.id, path=interpretation.prompt_path(saved), template=call.template, instructions=call.instructions,
                                  profile=call.profile, model=call.model, effort=call.effort, argv=call.argv, started_at=call.started_at, prompt=call.prompt)


@api.post("/packages/{pkg}/interpretation:preview", tags=["report"], response_model=M.PromptPreview,
          summary="Show the prompt of the opt-in interpretive reporting pass",
          description="Builds the grounded interpretive prompt (paper, local and linked results, current Descriptive findings) without calling an LLM or writing files.",
          responses=errors("report_missing", "report_stale", "checks_busy", *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed"))
def preview_interpretation(pkg: Pkg, body: M.InterpretationRequest = Body(default_factory=M.InterpretationRequest)):
    body = _ai(body, ai_settings.peek(pkg, "interpretation", body.profile, body.model))
    text, _, name, prof, argv, structured = interpretation.preview(
        pkg, audience=body.audience, instructions=body.instructions, prompt=body.prompt, profile=body.profile, model=body.model
    )
    return M.PromptPreview(
        prompt=text, argv=argv, profile=name, model=resolve_model(name, prof, body.model),
        effort=resolve_effort(name, prof), output_schema=structured, **providers.preview(prof, argv)
    )


@api.put("/packages/{pkg}/interpretation", tags=["report"], response_model=M.InterpretationView,
         summary="Generate or replace the opt-in LLM-assisted interpretive assessment",
         description="Interprets current Computational, Descriptive and Recreation evidence together. A current Descriptive check also works alone. "
                     "Saves `interpretation.json` locally and updates the report if present. Leaves all checks unchanged. "
                     "201 the first time, 200 when replacing.",
         responses={201: {"model": M.InterpretationView, "description": "created"},
                    **errors("verbatim_overlap", "paper_scan_failed", "report_missing", "report_stale", "checks_busy", "interpretation_changed", "job_running", *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed", "llm_call_failed", "llm_timeout", "llm_output_invalid")})
def put_interpretation(pkg: Pkg, response: Response, body: M.InterpretationRequest = Body(default_factory=M.InterpretationRequest), breaking: Breaking = False):
    with ai_settings.use(pkg, "interpretation", body.profile, body.model, breaking=breaking) as choice:
        body = _ai(body, choice)
        saved, first = interpretation.generate(
            pkg, audience=body.audience, instructions=body.instructions, prompt=body.prompt, profile=body.profile, model=body.model
        )
        if first:
            created(response, f"/v1/packages/{pkg.id}/interpretation")
        return M.InterpretationView(interpretation=saved, stale=False, stale_reason=None)


@api.delete("/packages/{pkg}/interpretation", tags=["report"], status_code=204,
            summary="Remove the opt-in interpretive assessment",
            description="Deletes `interpretation.json` and takes the assessment out of `report.html`, also when the report itself is out of date. "
                        "Never alters `comparison.json` or `verdict.json`.",
            responses=errors("not_found", "job_running"))
def delete_interpretation(pkg: Pkg):
    interpretation.delete(pkg)


@api.get("/packages/{pkg}/descriptive", tags=["report"], response_model=M.DescriptiveView,
         summary="Get the stored opt-in Track A descriptive reproducibility check",
         description="Returns `descriptive.json` together with whether it still matches the current paper, author scripts, and quote policy, "
                     "and whether `report.html` currently shows it.",
         responses=errors("track_mismatch", "not_found", "descriptive_invalid"))
def get_descriptive(pkg: Pkg):
    saved = descriptive.get(pkg)
    stale, reason, in_report = descriptive.status(pkg, saved)
    return M.DescriptiveView(descriptive=saved, stale=stale, stale_reason=reason, in_report=in_report)


@api.get("/descriptive-budgets", tags=["service"], response_model=DescriptiveBudgets,
         summary="Default prompt budgets of the descriptive check",
         description="The character budgets a descriptive check uses unless the request sets `paper_budget` or `code_budget` "
                     "(service config `[descriptive]`).")
def descriptive_budgets():
    return descriptive.budgets()


@api.post("/packages/{pkg}/descriptive:preview", tags=["report"], response_model=M.PromptPreview,
          summary="Show the prompt of the opt-in Track A descriptive reproducibility check",
          description="Builds the grounded descriptive-check prompt (paper excerpts and author scripts in `inputs/`) without calling an LLM or writing files.",
          responses=errors("track_mismatch", "descriptive_inputs_missing", *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed"))
def preview_descriptive(pkg: Pkg, body: M.DescriptiveRequest = Body(default_factory=M.DescriptiveRequest)):
    body = _ai(body, ai_settings.peek(pkg, "descriptive", body.profile, body.model))
    text, _, name, prof, argv, structured = descriptive.preview(
        pkg, instructions=body.instructions, prompt=body.prompt, profile=body.profile, model=body.model,
        paper_budget=body.paper_budget, code_budget=body.code_budget,
    )
    return M.PromptPreview(
        prompt=text, argv=argv, profile=name, model=resolve_model(name, prof, body.model),
        effort=resolve_effort(name, prof), output_schema=structured, **providers.preview(prof, argv)
    )


@api.put("/packages/{pkg}/descriptive", tags=["report"], response_model=M.DescriptiveView,
         summary="Generate or replace the opt-in Track A descriptive reproducibility check",
         description="Reads the paper extractions (or readable text fulltexts) and the authors' scripts in `inputs/`; runs an LLM call to compare "
                     "reported methods against implemented code across the seven Cummins, Elson & DeVito (2026) dimensions (`descriptive.json`) "
                     "and updates `report.html` when a current report exists. Never alters `comparison.json`, `verdict.json`, or `interpretation.json`. "
                     "201 the first time, 200 when replacing.",
         responses={201: {"model": M.DescriptiveView, "description": "created"},
                    **errors("track_mismatch", "descriptive_inputs_missing", "descriptive_changed", "report_stale", "checks_busy", "job_running",
                             *AI_ERRORS, "unknown_profile", "model_missing", "model_not_passed", "effort_missing", "effort_not_passed", "llm_call_failed", "llm_timeout", "llm_output_invalid")})
def put_descriptive(pkg: Pkg, response: Response, body: M.DescriptiveRequest = Body(default_factory=M.DescriptiveRequest), breaking: Breaking = False):
    with ai_settings.use(pkg, "descriptive", body.profile, body.model, breaking=breaking) as choice:
        body = _ai(body, choice)
        saved, first, in_report = descriptive.generate(
            pkg, instructions=body.instructions, prompt=body.prompt, profile=body.profile, model=body.model,
            paper_budget=body.paper_budget, code_budget=body.code_budget,
        )
        if first:
            created(response, f"/v1/packages/{pkg.id}/descriptive")
        return M.DescriptiveView(descriptive=saved, stale=False, stale_reason=None, in_report=in_report)


@api.delete("/packages/{pkg}/descriptive", tags=["report"], status_code=204,
            summary="Remove the opt-in Track A descriptive reproducibility check",
            description="Deletes `descriptive.json` and takes the section out of `report.html`, also when the report itself is out of date. "
                        "Never alters `comparison.json`, `verdict.json`, or `interpretation.json`.",
            responses=errors("track_mismatch", "not_found", "job_running", "checks_busy"))
def delete_descriptive(pkg: Pkg):
    descriptive.delete(pkg)


@api.put("/packages/{pkg}/archive", tags=["report"], response_model=ArchiveInfo, summary="Create or replace the ZIP of the package",
         description="Builds the shareable Frictionless ZIP from a validated working package and current report. Refuses analysis code or "
                     "inputs changed, added or removed since the latest run (`run_stale`, even after the report is regenerated): run the "
                     "analysis again first; the earlier ZIP is left as it was. Includes paper "
                     "passage hashes and, when the exact PDF source licence permits it, an annotated PDF. An original-code ZIP holds "
                     "`repairs/patch.json`: the approved repairs as a patch, replayed before the ZIP is written.",
         responses={201: {"model": ArchiveInfo, "description": "created"}, **errors("package_invalid", "report_missing", "report_stale", "checks_busy", "run_stale", "extraction_replaced", "extraction_outdated", "extraction_unavailable", "ai_settings_changed",
                     "descriptive_invalid", "job_running", "verbatim_overlap", "paper_scan_failed", "repair_patch_unavailable", "archive_inventory_mismatch",
                     "ro_crate_invalid", "results_missing")})
def put_archive(pkg: Pkg, response: Response):
    first = pkg.load().reprocrowd.archive is None
    info = report.write_archive(pkg)
    if first:
        created(response, f"/v1/packages/{pkg.id}/archive")
    return info


@api.get("/packages/{pkg}/archive", tags=["report"], response_class=FileResponse, summary="Download the ZIP",
         description="Downloads the current shareable archive. The service refuses a stale report or opt-in assessment (`report_stale`) and "
                     "a ZIP that differs from the current working package or predates the paper access policy (`archive_stale`), "
                     "and analysis code or inputs changed since the latest run (`run_stale`).",
         responses=errors("archive_missing", "archive_stale", "extraction_replaced", "extraction_outdated", "extraction_unavailable", "ai_settings_changed", "report_stale", "checks_busy", "run_stale", "interpretation_invalid", "descriptive_invalid"))
def get_archive(pkg: Pkg):
    shared_extraction.require_current(pkg)  # outside pkg.locked(): reads the paper's extraction package
    with pkg.locked():
        return _stream_archive(report.require_archive_matches(pkg, _shared_checked=True))


def _stream_archive(path: FsPath) -> StreamingResponse:
    checked = path.stat()  # still under the package lock

    async def chunks():
        with path.open("rb") as f:
            # Never stream an unchecked replacement if a rebuild won the race to open.
            opened = os.fstat(f.fileno())
            if not os.path.samestat(checked, opened) or (checked.st_size, checked.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns):
                raise OSError("archive changed before download")
            while data := await run_in_threadpool(f.read, 1 << 20):
                yield data

    return StreamingResponse(chunks(), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{path.name}"'})


@api.put("/packages/{pkg}/extraction-archive", tags=["report"], response_model=ExtractionArchiveInfo,
         summary="Export a standalone Extraction package ZIP",
         description="Builds archive/<stem>-extraction.zip with frozen targets, optional analysis plan, passage fingerprints, "
                     "redacted edit provenance, RO-Crate 1.1 metadata, and licenses — without requiring a run or report.",
         responses=errors("job_running", "targets_not_frozen", "extraction_replaced", "verbatim_overlap", "paper_scan_failed",
                          "archive_inventory_mismatch", "ro_crate_invalid"))
def put_extraction_archive(pkg: Pkg, include_plan: bool = Query(True, description="Include analysis_plan.json if present")):
    return extraction_archive.export(pkg, include_plan=include_plan)


@api.get("/packages/{pkg}/extraction-archive", tags=["report"], response_class=FileResponse,
         summary="Download the standalone Extraction package ZIP",
         responses=errors("extraction_archive_missing"))
def get_extraction_archive(pkg: Pkg):
    with pkg.locked():
        return _stream_archive(extraction_archive.archive_path(pkg))


class ExtractionImportBody(M.Req):
    zip_path: str
    source_doi: str | None = None
    source_url: str | None = None
    overwrite: bool = False
    note: str = ""


@api.post("/packages/{pkg}/extraction:import", tags=["report"], response_model=UpstreamExtraction,
          summary="Import a standalone Extraction package ZIP",
          description="Validates an extraction ZIP offline (inventory, RO-Crate, size bounds, symlinks, target_set_sha256), "
                      "writes targets/plan, stores quote-stripped passage fingerprints locally at evidence/upstream-paper.json, "
                      "and records upstream lineage in evidence/upstream-extraction.json.",
          responses=errors("extraction_in_use", "extraction_shared", "request_invalid", "invalid_identifier", "extraction_archive_invalid", "path_not_allowed", "paper_doi_mismatch",
                           "targets_exist", "job_running"))
def import_extraction(
    pkg: ExtractionPkg,
    body: ExtractionImportBody,
):
    if not body.zip_path.strip():
        raise ApiError(422, "request_invalid", "zip_path is required")
    zip_path = extraction_archive.resolve_import_path(body.zip_path)
    try:
        return extraction_archive.import_into(
            pkg,
            zip_path,
            source_doi=body.source_doi,
            source_url=body.source_url,
            overwrite=body.overwrite,
            note=body.note,
        )
    except ValidationError as exc:
        raise ApiError(422, "request_invalid", str(exc)) from exc


@api.get("/packages/{pkg}/archive/status", tags=["report"], response_model=ArchiveInfo, summary="Check the ZIP before revealing it on disk",
         responses=errors("archive_missing", "archive_stale", "extraction_replaced", "extraction_outdated", "extraction_unavailable", "ai_settings_changed", "report_stale", "checks_busy", "run_stale", "interpretation_invalid", "descriptive_invalid"))
def check_archive(pkg: Pkg):
    shared_extraction.require_current(pkg)  # outside pkg.locked(): reads the paper's extraction package
    with pkg.locked():
        report.require_archive_matches(pkg, _shared_checked=True)
        return pkg.load().reprocrowd.archive


# ---------- package database ----------


@api.get("/database", tags=["database"], response_model=M.DatabaseStatus, summary="The configured package database and whether it is reachable")
def database_status():
    return database.status()


@api.get("/database/packages", tags=["database"], response_model=list[dict[str, Any]], summary="Packages in the database for a DOI",
         responses=errors("database_not_configured", "database_unreachable", "database_error"))
def database_packages(doi: Annotated[str, Query(min_length=3)]):
    return database.find(doi)


@api.post("/packages/{pkg}/submissions", tags=["database"], status_code=201, response_model=Submission, summary="Submit the archive to the package database",
          description="Uploads the archive with bibliographic metadata looked up in OpenAlex by DOI now. Needs a DOI, a last "
                      "run that succeeded with the current analysis code and inputs (`run_stale` otherwise) and an up-to-date archive, whose inputs may be redistributed. With `database_token` (the user's token for the database) "
                      "the package is published at once (`status: submitted`). Without it, the submission waits for the user "
                      "to sign in and confirm at `finish_url`; `GET …/submissions/{id}` reports whether that happened.",
          responses=errors("database_not_configured", "no_doi", "paper_sharing_undeclared", "paper_sharing_stale", "run_not_succeeded", "run_stale", "archive_missing", "archive_stale", "extraction_replaced", "extraction_outdated", "report_stale", "checks_busy", "openalex_record_missing",
                           "redistribution_restricted", "paper_access_changed", "paper_scan_failed", "verbatim_overlap", "doi_changed", "duplicate_submission", "submission_rejected", "database_token_invalid", "database_forbidden",
                           "database_unreachable", "database_error", "job_running"))
def submit(pkg: Pkg, response: Response, body: M.SubmissionCreate = Body(default_factory=M.SubmissionCreate)):
    sub = database.submit(pkg, body.note, body.database_token.get_secret_value() if body.database_token else None)
    created(response, f"/v1/packages/{pkg.id}/submissions/{sub.id}")
    return sub


@api.get("/packages/{pkg}/submissions", tags=["database"], response_model=list[Submission], summary="Submissions of this package")
def list_submissions(pkg: Pkg, page: Paged):
    return page(pkg.load().reprocrowd.submissions)


@api.get("/packages/{pkg}/submissions/{sub}", tags=["database"], response_model=Submission, summary="A submission, with its status refreshed from the database",
         responses=errors("not_found", "database_unreachable", "database_error"))
def get_submission(pkg: Pkg, sub: str):
    return database.refresh(pkg, sub)


# ---------- Zenodo ----------

DEPOSIT_PRECONDITIONS = ("paper_sharing_undeclared", "paper_sharing_stale", "no_doi", "run_not_succeeded", "run_stale", "archive_missing", "archive_stale", "extraction_replaced", "extraction_outdated", "report_stale", "checks_busy", "openalex_record_missing", "job_running",
                         "redistribution_restricted", "paper_access_changed", "paper_scan_failed", "verbatim_overlap", "repair_patch_unusable")


def _tok(body: M.ZenodoAuth) -> str | None:
    return body.zenodo_token.get_secret_value() if body.zenodo_token else None


@api.get("/zenodo", tags=["zenodo"], response_model=M.ZenodoStatus, summary="The Zenodo server deposits go to, and whether it is reachable")
def zenodo_status(sandbox: bool | None = None, probe: bool = Query(True, description="false: only the configured server, without contacting it")):
    return zenodo.status(sandbox, probe)


@api.post("/zenodo:verify-token", tags=["zenodo"], response_model=M.ZenodoTokenResult, summary="Check a Zenodo access token",
          responses=errors("zenodo_token_missing", "zenodo_token_invalid", "zenodo_unreachable", "zenodo_error"))
def zenodo_verify(body: M.ZenodoTokenCheck = Body(default_factory=M.ZenodoTokenCheck)):
    return zenodo.verify_token(_tok(body), body.sandbox)


@api.get("/zenodo/records", tags=["zenodo"], response_model=list[M.ZenodoRecord], summary="Published ReproCrowd records for a paper",
         description="Public records on Zenodo with the keyword ReproCrowd that relate to the DOI.", responses=errors("invalid_identifier", "zenodo_unreachable", "zenodo_error"))
def zenodo_records(doi: Annotated[str, Query(min_length=3)], sandbox: bool | None = None):
    return zenodo.find(doi, sandbox)


@api.get("/packages/{pkg}/deposits", tags=["zenodo"], response_model=list[ZenodoDeposit], summary="Zenodo deposits of this package")
def list_deposits(pkg: Pkg, page: Paged):
    return page(pkg.load().reprocrowd.deposits)


@api.post("/packages/{pkg}/deposits:preview", tags=["zenodo"], response_model=M.DepositPreview, summary="Show what a deposit would send",
          description="The metadata and the groups of files, without contacting Zenodo.", responses=errors(*DEPOSIT_PRECONDITIONS))
def preview_deposit(pkg: Pkg, body: M.DepositOptions = Body(default_factory=M.DepositOptions)):
    return zenodo.preview(pkg, body.exclude, body.note, body.creators, body.community)


@api.post("/packages/{pkg}/deposits", tags=["zenodo"], status_code=201, response_model=ZenodoDeposit, summary="Deposit the package on Zenodo",
          description="Creates a draft on Zenodo with the metadata (from OpenAlex, looked up now) and the package ZIP, without the excluded "
                      "groups of files, and reserves a DOI. With `publish: true` it is published at once; otherwise publish it on Zenodo "
                      "or with `…/deposits/{id}:publish`. Same preconditions as a database submission; a paper whose text came from a local "
                      "file also needs the submitter's declaration (`PUT …/paper-sharing`, else `paper_sharing_undeclared`).",
          responses=errors(*DEPOSIT_PRECONDITIONS, "doi_changed", "duplicate_submission", "zenodo_token_missing", "zenodo_token_invalid",
                           "zenodo_creators_missing", "submitter_orcid_missing", "orcid_invalid", "zenodo_rejected", "zenodo_unreachable", "zenodo_error"))
def create_deposit(pkg: Pkg, response: Response, body: M.DepositCreate = Body(default_factory=M.DepositCreate)):
    d = zenodo.create(pkg, token=_tok(body), sandbox=body.sandbox, exclude=body.exclude, note=body.note, creators=body.creators,
                      community=body.community, publish=body.publish)
    created(response, f"/v1/packages/{pkg.id}/deposits/{d.id}")
    return d


EXTRACTION_DEPOSIT_PRECONDITIONS = ("paper_sharing_undeclared", "paper_sharing_stale", "no_doi", "invalid_identifier", "extraction_archive_missing",
                                    "extraction_archive_invalid", "paper_scan_failed", "verbatim_overlap")


@api.post("/packages/{pkg}/extraction-deposits:preview", tags=["zenodo"], response_model=M.ExtractionDepositPreview,
          summary="Show what a standalone extraction deposit would send",
          description="The Zenodo metadata (related to the paper with `isSupplementTo`) and the files of the extraction ZIP "
                      "(`PUT …/extraction-archive`), without contacting Zenodo.",
          responses=errors(*EXTRACTION_DEPOSIT_PRECONDITIONS))
def preview_extraction_deposit(pkg: Pkg, body: M.ExtractionDepositOptions = Body(default_factory=M.ExtractionDepositOptions)):
    return zenodo.preview_extraction(pkg, body.note, body.creators, body.community)


@api.post("/packages/{pkg}/extraction-deposits", tags=["zenodo"], status_code=201, response_model=M.ExtractionDeposit,
          summary="Deposit the standalone extraction package on Zenodo",
          description="Creates a Zenodo draft (upload type dataset, CC0) with a snapshot of the checked extraction ZIP and reserves a DOI. "
                      "With `publish: true` it is published at once. The deposit is returned, not recorded in the package.",
          responses=errors(*EXTRACTION_DEPOSIT_PRECONDITIONS, "duplicate_submission", "zenodo_token_missing", "zenodo_token_invalid",
                           "zenodo_creators_missing", "submitter_orcid_missing", "orcid_invalid", "zenodo_rejected", "zenodo_unreachable",
                           "zenodo_error"))
def create_extraction_deposit(pkg: Pkg, response: Response, body: M.ExtractionDepositCreate = Body(default_factory=M.ExtractionDepositCreate)):
    d = zenodo.create_extraction(pkg, token=_tok(body), sandbox=body.sandbox, note=body.note, creators=body.creators,
                                 community=body.community, publish=body.publish)
    response.headers["Location"] = d["url"]
    return d


@api.get("/packages/{pkg}/deposits/{dep}", tags=["zenodo"], response_model=ZenodoDeposit, summary="A deposit, as recorded",
         responses=errors("not_found"))
def get_deposit(pkg: Pkg, dep: str):
    return zenodo._find(pkg, dep)


@api.post("/packages/{pkg}/deposits/{dep}:refresh", tags=["zenodo"], response_model=ZenodoDeposit, summary="Update a deposit's status from Zenodo",
          description="A draft may have been published or deleted on the website.",
          responses=errors("not_found", "deposit_server_unknown", "zenodo_token_missing", "zenodo_token_invalid", "zenodo_unreachable",
                           "zenodo_error"))
def refresh_deposit(pkg: Pkg, dep: str, body: M.ZenodoAuth = Body(default_factory=M.ZenodoAuth)):
    return zenodo.refresh(pkg, dep, _tok(body))


@api.post("/packages/{pkg}/deposits/{dep}:publish", tags=["zenodo"], response_model=ZenodoDeposit, summary="Publish a draft deposit",
          description="Registers the DOI for a draft of the current shareable ZIP. Refuses analysis code or inputs changed since the latest run "
                      "(`run_stale`). Rechecks the source licence of an included annotated PDF. "
                      "The responsible submitter (`submitter`, else the draft's first creator) needs an ORCID iD with a valid check digit; "
                      "they become the record's first creator and are named in its description as having supplied the iD themselves.",
          responses=errors("not_found", "deposit_not_draft", "deposit_server_unknown", "archive_missing", "archive_stale", "extraction_replaced", "extraction_outdated", "report_stale", "checks_busy",
                           "paper_sharing_undeclared", "paper_sharing_stale", "paper_sharing_changed",
                           "paper_access_changed", "job_running", "no_doi", "run_not_succeeded", "run_stale", "doi_changed", "interpretation_invalid",
                           "openalex_record_missing", "zenodo_token_missing", "zenodo_token_invalid", "submitter_orcid_missing", "orcid_invalid",
                           "zenodo_rejected", "zenodo_unreachable", "zenodo_error"))
def publish_deposit(pkg: Pkg, dep: str, body: M.DepositPublish = Body(default_factory=M.DepositPublish)):
    return zenodo.publish_deposit(pkg, dep, _tok(body), body.submitter)


@api.post("/packages/{pkg}/deposits/{dep}:discard", tags=["zenodo"], response_model=ZenodoDeposit, summary="Delete a draft deposit on Zenodo",
          responses=errors("not_found", "deposit_not_draft", "deposit_server_unknown", "zenodo_token_missing", "zenodo_token_invalid",
                           "zenodo_unreachable", "zenodo_error"))
def discard_deposit(pkg: Pkg, dep: str, body: M.ZenodoAuth = Body(default_factory=M.ZenodoAuth)):
    return zenodo.discard(pkg, dep, _tok(body))


# ---------- GitHub pilots ----------

PILOT_PRECONDITIONS = DEPOSIT_PRECONDITIONS + ("pilot_asset_too_large",)
GITHUB_ERRORS = ("github_token_missing", "github_token_invalid", "github_forbidden", "github_rejected", "github_rate_limited",
                 "github_unreachable", "github_error")


def _gh(body: M.GithubAuth | M.PilotCreate) -> str | None:
    return body.github_token.get_secret_value() if body.github_token else None


@api.get("/github-pilots", tags=["pilots"], response_model=M.GithubPilotStatus, summary="Where pilot submissions go, and the licence policy")
def github_pilot_status():
    return pilots.status()


@api.get("/github-pilots/records", tags=["pilots"], response_model=list[M.PilotRecord], summary="Pilot issues for a paper",
         description="Issues in the pilots repository (default: [github] pilots_repo) with a pilot's marker whose title contains "
                     "`(doi:<doi>)` or whose description links `https://doi.org/<doi>` (titles are cut at 240 characters). Their runs "
                     "come from the repository's releases, which only its Action writes. Independent reproductions of the paper each "
                     "have their own issue. Public reads without a token; results are kept for a minute.",
         responses=errors("invalid_identifier", "github_rate_limited", "github_unreachable", "github_error"))
def github_pilot_records(doi: Annotated[str, Query(min_length=3)],
                         repo: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")] = None):
    return pilots.find(doi, repo)


@api.post("/github-pilots:check", tags=["pilots"], response_model=M.GithubCheck, summary="Check a GitHub login against the pilots repository",
          description="Reads the repository and the account; reports whether it can submit and where its run files would go. Writes nothing.", responses=errors(*GITHUB_ERRORS))
def github_pilot_check(body: M.GithubAuth = Body(default_factory=M.GithubAuth)):
    return pilots.check(_gh(body), body.repo)


@api.get("/packages/{pkg}/pilots", tags=["pilots"], response_model=list[GithubPilot], summary="GitHub pilot submissions of this package",
         description="A `submitted` run is marked `published` here once the pilots repository has copied it (a public read of its release). "
                     "Read-only packages keep their records as they are without refreshing.")
def list_pilots(pkg: Pkg, page: Paged):
    return page(pilots.refresh(pkg))


@api.post("/packages/{pkg}/pilots:preview", tags=["pilots"], response_model=M.PilotPreview, summary="Show what a pilot submission would send",
          description="The issue title, files with hashes, left-out groups and licences, without contacting GitHub.",
          responses=errors(*PILOT_PRECONDITIONS))
def preview_pilot(pkg: Pkg, body: M.PilotOptions = Body(default_factory=M.PilotOptions)):
    return pilots.preview(pkg, body.repo, body.exclude, body.note, body.synthetic)


@api.post("/packages/{pkg}/pilots", tags=["pilots"], response_model=GithubPilot, summary="Submit this run as a GitHub pilot",
          description="Needs no write access to the pilots repository. Uploads the files to a pre-release in the submitter's fork "
                      "(created if needed; verified by SHA-256), finds or opens the reproduction's issue and posts the run's comment. The "
                      "pilots repository's Action then copies the files into its own immutable release; the record is `submitted` until "
                      "then. Idempotent per run key (archive hash "
                      "and left-out groups): a retry resumes a `partial` record and creates nothing twice, so it always answers 200 with "
                      "the run's record. Same preconditions as a "
                      "Zenodo deposit; a stale report is refused (`report_stale`), and code or inputs changed since the latest run (`run_stale`). A pilot is unreviewed, not a certificate.",
          responses=errors(*PILOT_PRECONDITIONS, "doi_changed", *GITHUB_ERRORS, "pilot_release_mismatch", "pilot_other_login"))
def submit_pilot(pkg: Pkg, body: M.PilotCreate = Body(default_factory=M.PilotCreate)):
    return pilots.submit(pkg, token=_gh(body), repo=body.repo, exclude=body.exclude, note=body.note, synthetic=body.synthetic)


# ---------- files ----------


@api.get("/packages/{pkg}/files", tags=["packages"], response_model=list[M.FileEntry], summary="Files on disk (most recent first)",
         description="Everything in the package folder except bookkeeping (jobs/, llm-calls/, hidden files), with the resource "
                     "each file belongs to. Useful to watch an agent at work.")
def list_files(pkg: Pkg, page: Paged):
    return page(files.listing(pkg))


@api.get("/packages/{pkg}/files/{path:path}", tags=["packages"], response_class=FileResponse, summary="Download one file of the package",
         description="Any file `GET …/files` lists (not bookkeeping such as jobs/, llm-calls/ or hidden files), e.g. the master "
                     "script, `AGENT_PROMPT.md`, the run log or a reproduced figure.", responses=errors("not_found", "checks_busy"))
def get_file(pkg: Pkg, path: str):
    p = files.file_path(pkg, path)
    if p is None:
        raise not_found("file", path)
    if p.is_file() and pkg.path(report.REPORT).is_file() and os.path.samefile(p, pkg.path(report.REPORT)):
        return HTMLResponse(report.served_html(pkg))  # however it is named: as GET …/report, without a stale or removed assessment
    return FileResponse(p, media_type=files.mediatype(path))


@api.post("/packages/{pkg}:sync", tags=["packages"], response_model=M.SyncReport, summary="Register files changed outside the API",
          description="Refreshes hashes of script, code and output resources and registers new files (outputs/ → output, "
                      "elsewhere → code). Inputs, full texts and extractions are never refreshed: changes to them stay "
                      "visible as integrity errors. Jobs do this automatically when they finish.", responses=errors("job_running"))
def sync_files(pkg: Pkg):
    with pkg.locked():
        jobs.ensure_idle(pkg)
        found = files.sync(pkg)
        package_provenance.check_sync(pkg, found)
    return found


app.include_router(service)
app.include_router(api)
