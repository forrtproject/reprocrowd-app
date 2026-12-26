"""Workflow templates (R targets, Snakemake): resolve the analysis plan and render a template into the package.

A template is a folder in templates/ with a template.toml (label, language, command, master, files) and
Jinja files; templates/_macros.j2 holds the shared step headers, templates/_README.md.j2 the README. To add
a template, add a folder: it is discovered automatically.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from importlib import resources
from typing import Any, Literal

from jinja2 import Environment, PackageLoader, StrictUndefined

from . import jobs, paper_export, recreation
from .curation import Curation, active_bundles, item_origins, load_frozen, paper_of, producer, refrozen, target_selection
from .errors import ApiError, conflict, invalid
from .extractions import Passages
from .package import Package, atomic_write, sha256_file, slug
from .schemas.common import now
from .schemas.curation import Target
from .schemas.exports import AnalysisPlan, PlanStep, ResultsSchema
from .schemas.jobs import TodoFile, TodoLine, TodoStatus
from .schemas.manifest import CONTROL_CHARS, OtherMeta, ScriptMeta

TODO_MARK = "TODO(LLM)"


@dataclass(frozen=True)
class Template:
    id: str
    label: str
    language: str
    command: str
    master: str
    files: list[dict[str, str]]
    agent_rule: str = ""  # template-specific instruction in AGENT_PROMPT.md


def templates() -> dict[str, Template]:
    out = {}
    for d in resources.files("reprocrowd.templates").iterdir():
        spec = d.joinpath("template.toml")
        if d.is_dir() and spec.is_file():
            data = tomllib.loads(spec.read_text(encoding="utf-8"))
            out[d.name] = Template(id=d.name, **data)
    return dict(sorted(out.items()))


def require_template(template_id: str) -> Template:
    tpls = templates()
    if (tpl := tpls.get(template_id)) is None:
        raise ApiError(400, "unknown_template", f"no template {template_id!r}; available: {', '.join(tpls)}")
    return tpl


def usable(tpl: Template) -> bool:
    """Whether this computer has the program that runs the template. The automated workflow installs the packages it needs before a run."""
    from .run import find_program  # avoid an import cycle

    return find_program(tpl.command.split()[0]) is not None


def default_template() -> str:
    """What the automated workflow writes when nobody chose: R's targets pipeline where R is installed, otherwise Snakemake."""
    return "targets" if usable(templates()["targets"]) else "snakemake"


_BREAKS = re.compile(r"\r\n?|[\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
_CONTROL = re.compile(f"[{CONTROL_CHARS}]")


def _nl(text: object) -> str:
    """Line breaks of every kind as \\n, other control characters as spaces: the templates split on \\n and prefix every
    line with the comment marker, so no other line break (Python and R also end lines at \\r) may slip through."""
    return _CONTROL.sub(lambda c: c.group() if c.group() == "\n" else " ", _BREAKS.sub("\n", str(text)))


def _oneline(text: object) -> str:
    """For one-line values in code comments (title, identifiers, file names): no line breaks at all."""
    return _CONTROL.sub(" ", _BREAKS.sub(" ", str(text)))


def _env() -> Environment:
    env = Environment(loader=PackageLoader("reprocrowd", "templates"), undefined=StrictUndefined,
                      keep_trailing_newline=True, trim_blocks=True, lstrip_blocks=True, autoescape=False)
    env.filters["nl"] = _nl
    env.filters["oneline"] = _oneline
    return env


def resolve_plan(pkg: Package) -> AnalysisPlan:
    """Data needed by the actions → enabled actions in order → the results step."""
    m = pkg.load()
    for r in m.by_kind("input"):
        if r.reprocrowd.used and not recreation.author_code(r) and not pkg.path(r.path).is_file():
            raise conflict("package_invalid", f"Restore the selected input {r.path} or deselect it before creating a plan.")
    used_inputs = [r for r in m.by_kind("input") if recreation.selected(pkg, r)]
    data = [r for r in used_inputs if r.reprocrowd.role == "data"]
    actions = _ordered([a for a, _ in Curation(pkg, "actions").effective()])
    named = {n for a in actions for n in a.inputs}
    sources = [r for r in data if r.name in named or len(data) == 1]
    choice = ("Inspect the selected inputs and start from the least processed data. Rebuild the paper's processing "
              "from raw observations. Use a processed file only for missing information and document why.")
    loads, load_of = [], {}
    for i, r in enumerate(sources, 1):
        load_of[r.name] = f"L{i:02d}"
        summary = f"Load {r.path}" if len(data) == 1 else f"Consider {r.path}. {choice}"
        loads.append(PlanStep(id=load_of[r.name], kind="load", summary=summary, inputs=[r.path]))
    # The planner can pick a processed copy before the agent sees the observations.
    other = [r.path for r in data if r.name not in load_of]
    if other:
        loads.append(PlanStep(id=f"L{len(loads) + 1:02d}", kind="load", inputs=other,
                              summary="Also supplied. No action names these files. " + choice))
    initial = list(load_of.values()) or [s.id for s in loads]
    path_of = {r.name: r.path for r in used_inputs}
    targets = {t.id for t, _ in Curation(pkg, "targets").effective()}
    enabled = {a.id for a in actions}
    mid: list[PlanStep] = []
    for i, a in enumerate(actions):
        deps = [d for d in a.depends_on if d in enabled] + [load_of[n] for n in a.inputs if n in load_of]
        if not deps:
            deps = initial if i == 0 else [actions[i - 1].id]
        mid.append(PlanStep(id=a.id, kind=a.kind, summary=a.summary, refs=a.refs, note=a.note,
                            inputs=[path_of[n] for n in a.inputs if n in path_of], depends_on=list(dict.fromkeys(deps)),
                            produces=[t for t in a.produces if t in targets]))
    used = {d for s in mid for d in s.depends_on}
    sinks = [s.id for s in mid if s.id not in used]
    out = PlanStep(id="OUT", kind="results",
                   summary="Collect all reproduced results and write outputs/results.json (format: schemas/results-output.schema.json); "
                           "save figures to outputs/figures/<target id>.png",
                   depends_on=sinks or initial, produces=sorted(targets))
    return AnalysisPlan(steps=[*loads, *mid, out])


def _ordered(actions: list) -> list:
    """Creation (id) order, with each action moved after the actions it depends on (stable topological sort)."""
    pending = sorted(actions, key=lambda a: int(a.id[1:]))
    ids = {a.id for a in pending}
    done: set[str] = set()
    out = []
    while pending:
        nxt = next((a for a in pending if all(d in done or d not in ids for d in a.depends_on)), pending[0])  # cycles are rejected earlier
        pending.remove(nxt)
        done.add(nxt.id)
        out.append(nxt)
    return out


OnModified = Literal["refuse", "keep", "overwrite"]


def write(pkg: Package, template_id: str, on_modified: OnModified = "refuse") -> dict[str, Any]:
    """Render the template, results_schema.json and analysis_plan.json.

    Files edited since they were generated (e.g. implemented by the agent): ``refuse`` (409), ``keep`` them and
    regenerate everything else (e.g. to update the exports after targets changed), or ``overwrite`` them."""
    if pkg.load().reprocrowd.track == "original_code":
        raise conflict("track_mismatch", "an original-code package runs the authors' own code; master scripts are for recreation packages")
    tpl = require_template(template_id)
    jobs.ensure_idle(pkg)
    with pkg.locked():
        targets = [t for t, _ in Curation(pkg, "targets").effective()]
        if not targets or not Curation(pkg, "actions").effective():
            raise invalid("nothing_to_script", "at least one enabled target and one enabled action are needed")
        m = pkg.load()
        plan = resolve_plan(pkg)
        paper = paper_of(m)
        selection, bundles = target_selection(pkg), active_bundles(pkg, targets)  # before any file is written
        paper_export.require_workflow_text(pkg, targets=targets, actions=plan.steps, bundles=bundles,
                                           inputs=(r for r in m.by_kind("input") if recreation.selected(pkg, r)),
                                           left_out=((t.id, t.description) for t in selection.left_out))
        try:
            before = load_frozen(pkg)
        except (OSError, ValueError):
            before = None
        from .run import load_plan  # avoid an import cycle

        before_plan = load_plan(pkg)
        dests = {f["dest"] for f in tpl.files} | {"README.md"}

        dests.add(AGENT_PROMPT)
        # Refuse to overwrite files changed since they were generated (e.g. implemented by the agent).
        modified = [r.path for r in m.by_kind("script") if pkg.path(r.path).exists() and _current_hash(pkg, r.path) != r.reprocrowd.generated_hash]
        modified += [d for d in dests if pkg.path(d).exists() and not m.get(f"script-{_rname(d)}")]
        modified = sorted(set(modified))
        if modified and on_modified == "refuse":
            raise conflict("script_modified", "these files changed since they were generated; keep them (on_modified=keep) or overwrite them",
                           {"files": modified})
        kept = modified if on_modified == "keep" else []

        env = _env()
        # While the first attempt is open, the script's source-text comments are what its agent reads of the article: passages
        # that report results are withheld and expected values replaced (blinding.py). Informed revisions get the full text.
        from . import attempts
        from . import blinding
        from .blinding import BlindView

        blind = attempts.stage(pkg) == "first"
        shown_paper, shown_plan = paper, plan
        if blind:  # step summaries, notes and the title too: a planner that read the results can echo them
            view = BlindView(pkg)  # the same targets as the blinded job: disabled ones are withheld too
            env.globals["passage_text"] = view.passage
            shown_paper = paper.model_copy(update={"title": view.redact(paper.title or "") or paper.title})
            shown_plan = plan.model_copy(update={"steps": [s.model_copy(update={"summary": view.redact(s.summary),
                                                                                "note": view.redact(s.note) if s.note else s.note})
                                                           for s in plan.steps]})
        else:
            env.globals["passage_text"] = Passages(pkg).text
        ctx = {"paper": shown_paper, "plan": shown_plan, "tpl": tpl, "marker": TODO_MARK, "steps_by_id": {s.id: s for s in shown_plan.steps}}
        with pkg.edit() as m:
            created = not m.by_kind("script")
            for r in m.by_kind("script"):  # files of a previously chosen template
                if r.path not in dests:
                    if r.path in kept:  # edited: stays, but is no longer a generated file
                        r.reprocrowd = OtherMeta(kind="code", added_at=r.reprocrowd.added_at)
                    else:
                        pkg.remove(m, r.name)
                elif r.path in kept:  # an edited shared file (README, agent prompt): now belongs to this template; its old hash
                    r.reprocrowd = r.reprocrowd.model_copy(update={"template": tpl.id})  # keeps it marked as edited
            rendered = {f["dest"]: env.get_template(f"{tpl.id}/{f['src']}").render(ctx) for f in tpl.files}
            rendered["README.md"] = env.get_template("_README.md.j2").render(ctx)
            rendered[AGENT_PROMPT] = agent_prompt(pkg, tpl, blind=blind, targets=targets)
            rendered = {d: t for d, t in rendered.items() if d not in kept}
            for dest, text in rendered.items():
                atomic_write(pkg.path(dest), text.encode())
                digest = _current_hash(pkg, dest)
                pkg.put(m, pkg.describe(f"script-{_rname(dest)}", dest, type="file", format=dest.rsplit(".", 1)[-1].lower() if "." in dest else "txt",
                                        mediatype="text/plain", meta=ScriptMeta(added_at=now(), template=tpl.id, generated_hash=digest)))
            meta = OtherMeta(kind="export", added_at=now())
            # Unchanged targets or steps keep their file, with the version and the origins recorded when they were first written:
            # a rewrite would make a recorded run stale and fill in origins from today's curation. Only a changed
            # selection or bundle is written into a kept file (as freeze_targets does): no run reads them.
            if before and before.paper == paper and before.results == targets:
                if (kept_schema := refrozen(before, selection, bundles)) is not before:
                    pkg.write_json(m, "results-schema", "results_schema.json", kept_schema, schema="results-schema", meta=meta)
            else:
                pkg.write_json(m, "results-schema", "results_schema.json", ResultsSchema(paper=paper, results=targets, bundles=bundles, selection=selection, producer=producer(),
                                                                      origins=item_origins(pkg, "targets", [t.id for t in targets])),
                               schema="results-schema", meta=meta)
            if not (before_plan and before_plan.steps == plan.steps):
                actions = [s.id for s in plan.steps if s.kind not in ("load", "results")]
                plan = plan.model_copy(update={"producer": producer(), "origins": item_origins(pkg, "actions", actions)})
                pkg.write_json(m, "analysis-plan", "analysis_plan.json", plan, schema="analysis-plan", meta=meta)
        if blind:
            blinding.write_files(pkg)  # what AGENT_PROMPT.md points an external editor's agent at
    return {"created": created, "template": tpl.id, "command": tpl.command, "master": tpl.master,
            "files": sorted(rendered) + ["analysis_plan.json", "results_schema.json"], "kept": kept}


def _rname(path: str) -> str:
    return slug(path)


def _current_hash(pkg: Package, rel: str) -> str:
    return f"sha256:{sha256_file(pkg.path(rel))}"


# ---------- state of the master script ----------

AGENT_PROMPT = "AGENT_PROMPT.md"
# An actionable marker is TODO(LLM) followed by a colon ("# TODO(LLM): implement A02"). The header line that
# explains the marker ("Every TODO(LLM) block must be implemented") has no colon and is not counted.
TODO_RE = re.compile(re.escape(TODO_MARK) + r":")


def current_template(pkg: Package) -> Template | None:
    """The template whose master script is registered. Shared files (README, agent prompt) kept across a template switch
    may still name the previous template in older packages, so they don't decide; without a registered master, the
    template is used only if all script files agree on it."""
    scripts = pkg.load().by_kind("script")
    tpls = templates()
    for r in scripts:
        tpl = tpls.get(r.reprocrowd.template)
        if tpl is not None and r.path == tpl.master:
            return tpl
    named = {r.reprocrowd.template for r in scripts}
    return tpls.get(named.pop()) if len(named) == 1 else None


def as_rendered(pkg: Package, code: dict[str, str]) -> bool:
    """Whether the template's files in the analysis code (``attempts.scripts`` of a snapshot) are all as rendered. Other files
    (a person's notes or helpers from before code generation) are what the agent works with, and part of its recorded output."""
    generated = {r.path: r.reprocrowd.generated_hash for r in pkg.load().by_kind("script")}
    return bool(generated) and all(code.get(path) == digest for path, digest in generated.items())


def todo_status(pkg: Package, tpl: Template) -> TodoStatus:
    files = []
    for f in tpl.files:
        p = pkg.path(f["dest"])
        if not p.exists():
            continue
        lines = [TodoLine(line=i, text=line.strip()) for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1)
                 if TODO_RE.search(line)]
        files.append(TodoFile(path=f["dest"], remaining=len(lines), lines=lines))
    return TodoStatus(remaining=sum(f.remaining for f in files), files=files)


def agent_prompt(pkg: Package, tpl: Template, instructions: str = "", *, allow_exec: bool = True, blind: bool = True,
                 inline_context: dict[str, Any] | None = None, targets: list[Target] | None = None, open_settings: bool = False) -> str:
    """The coding agent's prompt. ``blind``: the first attempt, which reads the blinded files in jobs/blind/ instead of the
    targets, plan and extractions (blinding.py). ``targets``: those about to be frozen, by default the frozen ones.
    ``open_settings``: list what the paper leaves open. AGENT_PROMPT.md goes without: the list can change until the job starts, and
    blinding searches a prompt file that isn't as generated for reported values, which its rule numbers would match."""
    from . import step_settings  # avoids an import cycle
    from .blinding import FILES

    m = pkg.load()
    used = [r for r in m.by_kind("input") if recreation.selected(pkg, r)]
    by_role = {role: [r for r in used if r.reprocrowd.role == role] for role in ("data", "code", "other")}
    text = _env().get_template("_AGENT_PROMPT.md.j2").render(tpl=tpl, inputs=by_role, marker=TODO_MARK, allow_exec=allow_exec,
                                                              blind=blind, blind_files=FILES, inline_context=inline_context, same_results=_same_results(pkg, targets),
                                                              open_settings=step_settings.for_agent(pkg, blind=blind) if open_settings else [])
    if instructions.strip():
        text += f"\nAdditional instructions:\n{instructions.strip()}\n"
    return text


def _same_results(pkg: Package, targets: list[Target] | None = None) -> list[str]:
    """One line per result that the paper reports in several places, naming the places only (same_results.computed_once)."""
    from . import same_results
    from .blinding import _output_targets

    return [" = ".join(m.place for m in g) for g in same_results.computed_once(pkg, _output_targets(pkg) if targets is None else targets)]


def agent_prompt_written(pkg: Package, instructions: str = "") -> str:
    """The parts of the coding agent's prompt that come from the package or the person: the inputs' paths and notes, and
    the instructions. The blinding search covers these, not ReproCrowd's own wording (blinding.prepare)."""
    used = [r for r in pkg.load().by_kind("input") if recreation.selected(pkg, r)]
    return "\n".join([*(f"{r.path}: {r.reprocrowd.note or ''}" for r in used), instructions.strip()])
