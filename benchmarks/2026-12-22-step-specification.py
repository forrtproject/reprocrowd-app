"""How many of the decisions that a paper leaves open does the app's search for step settings find, when it can't see the results?

One command runs everything, from the papers and the answer key to the results table (benchmarks/AGENTS.md):

    uv run --project backend python benchmarks/2026-12-22-step-specification.py \
        --live --max-calls 10 --answer-key <folder>/key.json --out <folder>

Without --live it makes no model calls: it scores the finished ones in --out and says which are missing. For each paper the script makes
a package with the paper's text, data, targets and analysis steps from the answer key's folder, and runs the app's own search
(reprocrowd.step_settings.find) on it. The answer key:

    {"papers": {"<name>": {"doi": ..., "held_out": true, "document": "<file>.json", "data": "<file>.xlsx",
        "targets": [{"id": "T001", ...}], "steps": [{"id": "A1", ...}],
        "points": [{"id": "CP1", "core": true, "needs_results": false, "text": ..., "words": ["<regular expression>", ...]}],
        "stated": [{"id": "S1", "text": ..., "words": [...]}],
        "earlier_flags": [[{"description": ..., "options": [{"label": ...}]}]]}}}

Rules fixed before the first live call:
- A setting is about a point if all of the point's regular expressions are found in its question, detail, value, quote and options.
- A point is found if a setting about it is labelled unspecified or assumed (flagged). Recall is over the core points. It counts all of them,
  also those that only the reported results show ("needs_results"), which the search can't see; recall over the others is given too.
- Raw precision is the share of flagged settings that are about any point, core or not. Nobody judges the others, some of which are real.
- The label of a point or of a stated item is right if a setting about it has the right label (flagged; unambiguous). It is scored over
  those that any setting is about. A core point that only unambiguous settings are about is a false assurance.
- Leaked values: expected values of at least three significant digits, or two with a decimal point, in the prompt or in the raw answer.
- The automated workflow runs the search by default only if the mean core recall on the held-out paper is at least 0.8.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import mean
from threading import Lock

from reprocrowd import childenv, extractions, llm, providers, recipes, step_settings, usage
from reprocrowd.blinding import Redactor, withheld_values
from reprocrowd.config import settings
from reprocrowd.curation import Curation
from reprocrowd.errors import ApiError
from reprocrowd.library import Workspace
from reprocrowd.package import Package
from reprocrowd.schemas.common import now
from reprocrowd.schemas.document import Document
from reprocrowd.schemas.manifest import ExtractionMeta

ROOT = Path(__file__).resolve().parent.parent
BAR = 0.8
EXTRACTION = "ex-paper"


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout.strip()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------- the packages ----------


def lost_refs(papers: dict, folder: Path) -> list[str]:
    """The passages that targets and steps of the answer key cite and the paper's text doesn't have. The packages go without them."""
    out = []
    for n, p in papers.items():
        known = Document.model_validate_json((folder / p["document"]).read_text(encoding="utf-8")).index()
        out += [f"{n} {x['id']}: {i}" for x in [*p["targets"], *p["steps"]] for i in x["refs"] if i not in known]
    return out


def package(ws: Workspace, path: Path, paper: dict, folder: Path) -> Package:
    """The paper as a package: its text, data, targets and steps, whose ids are given anew in the same order."""
    ready = path.with_name(path.name + ".ready")
    if ready.exists():
        return ws.open_package(path)._pkg
    if path.exists():
        raise SystemExit(f"{path} wasn't finished; delete it and run the command again")
    handle = ws.create_package(path)
    pkg = handle._pkg
    doc = Document.model_validate_json((folder / paper["document"]).read_text(encoding="utf-8"))
    extractions._store(pkg, EXTRACTION, doc, ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-paper"]), False)
    data = handle.add_input(folder / paper["data"], role="data")
    refs = lambda ids: [{"extraction": EXTRACTION, "id": i} for i in ids if i in doc.index()]  # noqa: E731
    ids: dict[str, str] = {}
    for kind, items in (("targets", paper["targets"]), ("actions", paper["steps"])):
        cur = Curation(pkg, kind)
        for item in items:
            fields = {k: v for k, v in item.items() if k not in ("id", "refs")} | {"refs": refs(item["refs"])}
            if not fields["refs"]:
                fields |= {"unreferenced": True, "note": "no passage"}
            if kind == "actions":
                fields |= {"inputs": [r.name for r in data], "depends_on": [ids[i] for i in item["depends_on"] if i in ids],
                           "produces": [ids[i] for i in item["produces"] if i in ids]}
            ids[item["id"]] = cur.add(fields).id
    ready.touch()
    return pkg


# ---------- calls ----------


class Calls:
    """The searches, each kept in ``out``. A finished one is used again only for the same prompt, model, effort, CLI version and code."""

    def __init__(self, args, ws: Workspace, versions: dict):
        self.args, self.ws, self.versions, self.out = args, ws, versions, args.out
        self.missing: list[str] = []
        self.failed: list[str] = []
        self.lock, self.started = Lock(), 0  # the calls of this process; earlier ones left their prompts in --out
        self.earlier = self.attempts()

    def _may_start(self) -> bool:
        with self.lock:
            if self.earlier + self.started >= self.args.max_calls:
                return False
            self.started += 1
            return True

    def attempts(self) -> int:
        return len(list((self.out / "packages").glob("*/llm-calls/*/prompt.txt")))

    def get(self, name: str, pkg: Package, repeat: int) -> dict | None:
        key = f"{name}-{repeat}"
        prompt = step_settings.Reading(pkg).prompt(recipes.default(step_settings.SCHEMA))
        identity = {**self.versions, "prompt_sha256": sha256(prompt.encode())}
        path = self.out / "answers" / f"{key}.json"
        if path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved["identity"] == identity:
                if saved["error"]:
                    self.failed.append(f"{key}: {saved['error']}")
                    return None
                return saved
        if not self.args.live or self.args.only and key not in self.args.only or not self._may_start():
            self.missing.append(key)
            return None
        out = {"identity": identity, "error": None, "prompt": prompt}
        before = set((pkg.root / "llm-calls").glob("*")) if (pkg.root / "llm-calls").is_dir() else set()
        try:
            found = step_settings.find(pkg, profile=self.args.profile, model=self.args.model)
            out["settings"] = [s.model_dump(mode="json") for s in found.settings]
        except ApiError as e:  # a failed call is a result, and isn't repeated
            out["error"] = f"{e.code}: {e.message}"[:500]
        for folder in set((pkg.root / "llm-calls").glob("*")) - before:
            record = json.loads((folder / "call.json").read_text(encoding="utf-8")) if (folder / "call.json").is_file() else {}
            stdout = (folder / "stdout.txt").read_text(encoding="utf-8") if (folder / "stdout.txt").is_file() else ""
            answer = providers.answer(stdout, record["output_format"]) if record and not out["error"] else ""
            out |= {"answer": answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False), "seconds": (record.get("duration_ms") or 0) / 1000,
                    "model_used": record.get("model_used"), "tokens": sum(t.total_tokens for t in usage.codex_turns(stdout.splitlines()))}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"{key}: {out['error'] or str(len(out['settings'])) + ' settings'} ({out.get('seconds', 0):.0f} s, {out.get('tokens', 0)} tokens)", flush=True)
        if out["error"]:
            self.failed.append(f"{key}: {out['error']}")
            return None
        return out


# ---------- scores ----------


def about(words: list[str], text: str) -> bool:
    return all(re.search(w, text, re.I) for w in words)


def words_of(s: dict) -> str:
    quote = (s.get("stated") or {}).get("quote")
    return " | ".join(x for x in [s["question"], s.get("detail"), s.get("value"), quote, *s["options"]] if x)


def earlier(flags: list[dict]) -> dict:
    """A run of the December detector, in the form of ours. It listed only what isn't settled."""
    return {"settings": [{"question": f["description"], "options": [o["label"] for o in f.get("options", [])], "label": "unspecified"} for f in flags]}


def score(paper: dict, run: dict) -> dict:
    flagged = [words_of(s) for s in run["settings"] if s["label"] != "unambiguous"]
    sure = [words_of(s) for s in run["settings"] if s["label"] == "unambiguous"]
    points, core = paper["points"], [p for p in paper["points"] if p["core"]]
    found = {p["id"] for p in points if any(about(p["words"], t) for t in flagged)}
    assured = {p["id"] for p in points if any(about(p["words"], t) for t in sure)}
    stated_right = {p["id"] for p in paper["stated"] if any(about(p["words"], t) for t in sure)}
    stated_flagged = {p["id"] for p in paper["stated"] if any(about(p["words"], t) for t in flagged)}
    hit = [any(about(p["words"], t) for p in points) for t in flagged]
    visible = [p["id"] for p in core if not p["needs_results"]]
    return {"found": found, "core": (len(found & {p["id"] for p in core}), len(core)), "visible": (len(found & set(visible)), len(visible)),
            "precision": (sum(hit), len(hit)), "labels": (len(found) + len(stated_right), len(found | assured) + len(stated_right | stated_flagged)),
            "false_assurance": sorted({p["id"] for p in core} & assured - found), "stated_right": stated_right,
            "unmatched": [t for t, h in zip(flagged, hit) if not h],
            "by": {k: sum(s["label"] == k for s in run["settings"]) for k in ("unambiguous", "unspecified", "assumed")}}


def share(pairs: list[tuple[int, int]]) -> str:
    """The mean over runs with its range."""
    ratios = [a / b for a, b in pairs if b]
    if not ratios:
        return "–"
    counts = ", ".join(f"{a}/{b}" for a, b in pairs)
    return f"{mean(ratios):.2f} [{min(ratios):.2f}–{max(ratios):.2f}] ({counts})"


def leaks(paper: dict, pkg: Package, run: dict) -> tuple[int, int]:
    """Distinctive expected values in the prompt and in the raw answer."""
    redact = Redactor(withheld_values(t for t, _ in Curation(pkg, "targets").effective()))
    return len({v.value for v in redact.find(run["prompt"])}), len({v.value for v in redact.find(run["answer"])})


def report(papers: dict, runs: dict[str, list[dict]], packages: dict[str, Package]) -> tuple[str, dict]:
    head = ["Paper", "Runs", "Settings per run", "Flagged per run", "Core recall", "Core recall without points that need the results", "Raw precision",
            "Label agreement", "False assurances per run", "Leaked values: prompts, answers", "Tokens per run", "Seconds per run"]
    lines = ["| " + " | ".join(head) + " |", "| " + " | ".join("---" for _ in head) + " |"]
    scored = {n: [score(papers[n], r) for r in rs] for n, rs in runs.items()}
    details = {}
    for n, p in papers.items():
        name = n + (" (held out)" if p["held_out"] else "")
        ss, rs = scored[n], runs[n]
        details[n] = [{"unmatched": s["unmatched"], "found": sorted(s["found"])} for s in ss]
        if ss:
            leaked = [leaks(p, packages[n], r) for r in rs]
            lines.append("| " + " | ".join([
                name, str(len(ss)), f"{mean(len(r['settings']) for r in rs):.1f}", f"{mean(s['precision'][1] for s in ss):.1f}", share([s["core"] for s in ss]),
                share([s["visible"] for s in ss]), share([s["precision"] for s in ss]), share([s["labels"] for s in ss]),
                f"{mean(len(s['false_assurance']) for s in ss):.1f}", f"{sum(a for a, _ in leaked)}, {sum(b for _, b in leaked)}",
                f"{mean(r['tokens'] for r in rs):.0f}", f"{mean(r['seconds'] for r in rs):.0f}"]) + " |")
        if old := [score(p, earlier(f)) for f in p.get("earlier_flags", [])]:
            lines.append("| " + " | ".join([
                f"{n}, December detector (saw the whole paper and the expected values)", str(len(old)), "–", f"{mean(s['precision'][1] for s in old):.1f}",
                share([s["core"] for s in old]), share([s["visible"] for s in old]), share([s["precision"] for s in old]), *["–"] * 5]) + " |")
    points = ["| Paper | Point | Core | Needs the results | What the paper leaves open | Found in runs | Called unambiguous only |", "| --- |" + " --- |" * 6]
    for n, p in papers.items():
        for x in p["points"]:
            points.append(f"| {n} | {x['id']} | {'yes' if x['core'] else 'no'} | {'yes' if x['needs_results'] else 'no'} | {x['text'].replace('|', '/')} | "
                          f"{sum(x['id'] in s['found'] for s in scored[n])} of {len(scored[n])} | {sum(x['id'] in s['false_assurance'] for s in scored[n])} |")
    labels = ["| Paper | Settings labelled unambiguous | unspecified | assumed (settled by the data) | Stated items called unambiguous |", "| --- |" + " --- |" * 4]
    for n, p in papers.items():
        if ss := scored[n]:
            labels.append(f"| {n} | " + " | ".join(f"{mean(s['by'][k] for s in ss):.1f}" for k in ("unambiguous", "unspecified", "assumed"))
                          + f" | {share([(len(s['stated_right']), len(p['stated'])) for s in ss])} |")
    held = [s["core"] for n, p in papers.items() if p["held_out"] for s in scored[n]]
    value = mean(a / b for a, b in held) if held else None
    verdict = ("No held-out run yet." if value is None else f"Mean core recall on the held-out paper: {value:.2f}. The bar for running by default in the "
               f"automated workflow is {BAR}: " + ("reached." if value >= BAR else "not reached."))
    return "\n\n".join(["Main results (mean [range over runs]):\n\n" + "\n".join(lines), "Labels per run:\n\n" + "\n".join(labels),
                        "Points of the answer key:\n\n" + "\n".join(points), verdict]), details


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--answer-key", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True, help="a folder outside Git, or under test-output/")
    ap.add_argument("--live", action="store_true", help="make the missing model calls (needs --max-calls)")
    ap.add_argument("--max-calls", type=int, help="most calls in all, those of earlier attempts in --out included")
    ap.add_argument("--only", nargs="*", help="make only these calls, such as noma-1")
    ap.add_argument("--profile", default="codex")
    ap.add_argument("--model")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--show-prompts", action="store_true", help="write the prompts to --out and stop")
    args = ap.parse_args()
    args.out = args.out.resolve()
    if args.out.is_relative_to(ROOT) and subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", str(args.out)]).returncode:
        raise SystemExit("--out is inside the repository and not ignored by Git")
    os.environ["REPROCROWD_CONFIG"] = str(ROOT / "backend/src/reprocrowd/default-config.toml")  # not the settings of whoever runs it
    name, profile, argv, _ = llm.command(args.profile, model=args.model)
    if childenv.cli_name(argv) != "codex":
        raise SystemExit("this script reads token use for the Codex CLI only")
    if args.live:
        if args.max_calls is None:
            raise SystemExit("--live needs --max-calls")
        if git("status", "--porcelain"):
            raise SystemExit("commit your changes first: a live run records the commit it ran from")
        if found := [v for v in ("OPENAI_API_KEY", "CODEX_API_KEY") if v in os.environ]:
            raise SystemExit(f"{', '.join(found)} would bill an API account instead of the subscription")
    folder, papers = args.answer_key.parent, json.loads(args.answer_key.read_text(encoding="utf-8"))["papers"]
    inputs = {f"{n} {k}": sha256((folder / p[k]).read_bytes()) for n, p in papers.items() for k in ("document", "data")}
    versions = {"profile": name, "model": args.model or profile.model, "effort": profile.effort,
                "cli": subprocess.run([*llm.resolve_argv([argv[0]]), "--version"], capture_output=True, text=True).stdout.strip(),
                "backend_tree": git("rev-parse", "HEAD:backend"), "script_sha256": sha256(Path(__file__).read_bytes()),
                "recipe": recipes.default(step_settings.SCHEMA).name, "recipe_digest": recipes.default(step_settings.SCHEMA).digest(),
                "answer_key_sha256": sha256(args.answer_key.read_bytes()), "inputs_sha256": inputs}
    args.out.mkdir(parents=True, exist_ok=True)
    ws = Workspace(settings().model_copy(update={"registry": args.out / "registry.json"}))
    made = sha256(json.dumps([versions["backend_tree"], versions["script_sha256"], versions["answer_key_sha256"], inputs]).encode())[:12]
    packages = {n: package(ws, args.out / "packages" / f"{n}-{made}", p, folder) for n, p in papers.items()}
    if args.show_prompts:
        for n, pkg in packages.items():
            (args.out / f"prompt-{n}.txt").write_text(step_settings.Reading(pkg).prompt(recipes.default(step_settings.SCHEMA)), encoding="utf-8")
        return
    calls = Calls(args, ws, versions)
    runs: dict[str, list[dict]] = {n: [] for n in papers}
    with ThreadPoolExecutor(len(packages)) as pool:  # the papers at the same time, the runs of a paper one after another
        def all_runs(n: str) -> list[dict | None]:
            return [calls.get(n, packages[n], k) for k in range(1, args.repeats + 1)]

        for n, found in zip(packages, pool.map(all_runs, packages), strict=True):
            runs[n] = [r for r in found if r]
    text, details = report(papers, runs, packages)
    text += "\n\n" + "\n\n".join(["Failed calls: " + ("; ".join(calls.failed) or "none"), "Calls not made: " + (", ".join(calls.missing) or "none"),
                                  f"Calls made, failed ones included: {calls.attempts()}",
                                  "Cited passages that the paper's text doesn't have: " + ("; ".join(lost_refs(papers, folder)) or "none")]) + "\n"
    (args.out / "details.json").write_text(json.dumps(details, indent=1, ensure_ascii=False), encoding="utf-8")
    (args.out / "versions.json").write_text(json.dumps({**versions, "app_commit": git("rev-parse", "HEAD")}, indent=1), encoding="utf-8")
    (args.out / "results.md").write_text(text, encoding="utf-8")
    print("\n" + text)


if __name__ == "__main__":
    main()
