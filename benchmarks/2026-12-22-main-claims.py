"""How well does one model call find a paper's main claims and the estimates that directly support them?

One command runs everything, from the papers and the answer key to the results table (benchmarks/AGENTS.md):

    uv run --project backend python benchmarks/2026-12-22-main-claims.py --live --max-calls 10 --answer-key <key.json> --out <folder>

Without --live it makes no model calls: it scores the baselines and the finished calls in --out, and says which calls are missing.
The prompt, the reading of the answer and the recipe are the app's own (reprocrowd.main_claims). The answer key names, for each
paper, its document and targets (the app's formats, beside the key), the sections of its abstract and summary, and its claims:

    {"papers": {"<name>": {"doi": ..., "document": "<file>.json", "targets": "<file>.json", "abstract": ["sec1"], "withheld_targets": [],
        "claims": [{"claim": "...", "sentences": ["sec1.p1.s2"], "also": ["sec9.p1.s1"], "direct": [["T001", "T006[3,1]"]],
                    "either": ["T002", "T006[4,*]"], "missing": ["sec7.p1.s1"], "optional": false}]}}}

- sentences: where the abstract, summary or conclusion states the claim. also: other sentences that state it.
- direct: the estimates that the claim asserts, each as the list of targets and cells that print it. Empty: there is none.
- either: links that are defensible but not needed, such as the bound of an interval.
- missing: where the paper reports the direct estimate of a claim whose targets were withheld.
- optional: claims that are defensible but not needed.

Rules fixed before the first live call. A named claim and one in the key are matched if they share a sentence (of sentences or also).

- Sentences: precision = quoted sentences that are in "sentences" of a needed claim / quoted sentences, without those in "also" or in an
  optional claim. Recall = sentences of needed claims that are quoted / all of them.
- Claims: precision = named claims matched to a needed claim / named claims, without those matched to optional claims only. Recall =
  needed claims that are matched / all of them.
- Direct links: precision = links in "direct" of a matched claim / links, without those in its "either". All links of an unmatched
  claim are wrong. Recall = for each needed claim with direct estimates, the share of them that a matched claim links to (one printing
  is enough), averaged over these claims.
- No support: needed claims without any estimate for which a matched claim names none; and claims whose targets were withheld for which a
  matched claim says where the paper reports the estimate.
- Overlap between runs: shared / all quoted sentences, and shared / all direct links, averaged over papers and pairs of runs.
- A failed call counts as an answer without claims.

Claims are shown without a person asking for them (automatic mode's default) only if the means over the runs reach all of these: sentence
precision 0.80, claim recall 0.80, direct-link precision 0.90, direct-link recall 0.70, overlap of direct links 0.70.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from decimal import Decimal
from fnmatch import fnmatchcase
from itertools import combinations
from pathlib import Path
from statistics import mean

from pydantic import ValidationError

from reprocrowd import childenv, llm, main_claims, recipes, usage
from reprocrowd.errors import ApiError
from reprocrowd.printed_results import NUMBER, table_slots
from reprocrowd.numbers import parse_printed
from reprocrowd.schemas.curation import Target
from reprocrowd.schemas.document import Document
from reprocrowd.schemas.main_claims import MainClaimsLlmOutput

ROOT = Path(__file__).resolve().parent.parent
RECIPE = recipes.default("main-claims")
BAR = {"sentence precision": 0.80, "claim recall": 0.80, "direct-link precision": 0.90, "direct-link recall": 0.70, "overlap of direct links": 0.70}
NOT_RESULTS = re.compile(r"background|introduction|objective|aims?\b|method|registration|why was", re.I)


@dataclass
class Claim:
    """A claim that a method names."""

    quotes: list[str]
    direct: list[str] = field(default_factory=list)
    not_extracted: list[str] = field(default_factory=list)


@dataclass
class Known:
    """A claim of the answer key."""

    claim: str
    sentences: list[str]
    also: list[str]
    direct: list[list[str]]
    either: list[str]
    missing: list[str]
    optional: bool

    def states(self, quotes: list[str]) -> bool:
        return not {*self.sentences, *self.also}.isdisjoint(quotes)

    def allows(self, key: str) -> bool:
        return any(key == e or ("*" in e and fnmatchcase(key.replace("[", "("), e.replace("[", "("))) for e in self.either)


@dataclass
class Paper:
    name: str
    doc: Document
    targets: list[Target]
    abstract: list[str]
    claims: list[Known]

    def __post_init__(self):
        self.material = main_claims.Material({"paper": self.doc}, self.targets)
        self.needed = [c for c in self.claims if not c.optional]


@dataclass
class Run:
    claims: list[Claim]
    tokens: int = 0
    seconds: float = 0.0


def load(path: Path) -> list[Paper]:
    papers = []
    for name, p in json.loads(path.read_text(encoding="utf-8"))["papers"].items():
        doc = Document.model_validate_json((path.parent / p["document"]).read_text(encoding="utf-8"))
        targets = [Target.model_validate(t) for t in json.loads((path.parent / p["targets"]).read_text(encoding="utf-8"))]
        papers.append(Paper(name, doc, targets, p["abstract"], [Known(**c) for c in p["claims"]]))
    return papers


# ---------- baselines in code ----------


def _values(text: str) -> set[Decimal]:
    """The numbers that can tell results apart: decimals and numbers from 100, without years."""
    found = {Decimal(m[0].replace(",", "")) for m in NUMBER.finditer(text)}
    return {v for v in found if v != int(v) or (v >= 100 and not 1900 <= v < 2100)}


def by_abstract(paper: Paper, numbers_only: bool) -> list[Claim]:
    """Each sentence of the abstract and summary, outside parts on background and methods, is a claim. It is supported by the targets
    and cells that print one of its numbers."""
    prints: dict[Decimal, list[str]] = {}
    for t in paper.targets:
        slots = [(s.ref.key.split("#")[0], s.value.value) for s in table_slots(t)] if t.type == "table" else \
            [(t.id, parse_printed(t.printed or repr(t.expected)).value)] if t.type == "number" else []
        for key, value in slots:
            prints.setdefault(abs(value), []).append(key)
    out = []
    for s in paper.doc.sections:
        if s.id not in paper.abstract or NOT_RESULTS.search(s.title):
            continue
        for sentence in (x for p in s.paragraphs for x in p.sentences):
            if NUMBER.search(sentence.text) or not numbers_only:
                out.append(Claim([sentence.id], list(dict.fromkeys(k for v in sorted(_values(sentence.text)) for k in prints.get(v, [])))))
    return out


# ---------- scoring ----------


def ratio(a: float, b: float) -> float | None:
    return a / b if b else None


def score(papers: list[Paper], run: dict[str, Run]) -> dict[str, tuple[float, float]]:
    """Each measure as (right, all), summed over the papers."""
    out: dict[str, list[float]] = {}

    def add(name: str, a: float, b: float) -> None:
        total = out.setdefault(name, [0, 0])
        total[0] += a
        total[1] += b

    for p in papers:
        claims = run[p.name].claims
        core = {s for c in p.needed for s in c.sentences}
        left_out = {s for c in p.claims for s in (*c.also, *(c.sentences if c.optional else ()))} - core
        quoted = {q for c in claims for q in c.quotes}
        add("sentence precision", len(quoted & core), len(quoted - left_out))
        add("sentence recall", len(quoted & core), len(core))
        for c in claims:
            matched = [k for k in p.claims if k.states(c.quotes)]
            if any(not k.optional for k in matched) or not matched:
                add("claim precision", bool(matched), 1)
            for key in c.direct:
                right = any(key in group for k in matched for group in k.direct)
                if right or not any(k.allows(key) for k in matched):
                    add("direct-link precision", right, 1)
        for k in p.needed:
            matches = [c for c in claims if k.states(c.quotes)]
            add("claim recall", bool(matches), 1)
            if k.direct:
                linked = {key for c in matches for key in c.direct}
                add("direct-link recall", sum(not linked.isdisjoint(group) for group in k.direct) / len(k.direct), 1)
            elif k.missing:
                add("missing estimate found", any(not set(k.missing).isdisjoint(c.not_extracted) for c in matches), 1)
            else:
                add("left without support", any(not c.direct and not c.not_extracted for c in matches), 1)
    return {name: (a, b) for name, (a, b) in out.items()}


def overlaps(papers: list[Paper], runs: list[dict[str, Run]]) -> tuple[list[float], list[float]]:
    quotes, links = [], []
    for a, b in combinations(runs, 2):
        for p in papers:
            for values, of in ((quotes, lambda c: c.quotes), (links, lambda c: c.direct)):
                x, y = ({v for c in r[p.name].claims for v in of(c)} for r in (a, b))
                values.append(len(x & y) / len(x | y) if x | y else 1.0)
    return quotes, links


def cell(scores: list[dict], name: str) -> str:
    """One run: with its numbers. Several: the mean and the range."""
    pairs = [s.get(name, (0, 0)) for s in scores]
    ratios = [r for a, b in pairs if (r := ratio(a, b)) is not None]
    if not ratios:
        return "–"
    if len(pairs) == 1:
        return f"{ratios[0]:.2f} ({pairs[0][0]:.3g}/{pairs[0][1]:.0f})"
    return f"{mean(ratios):.2f} [{min(ratios):.2f}–{max(ratios):.2f}]"


MEASURES = ("sentence precision", "sentence recall", "claim precision", "claim recall", "direct-link precision", "direct-link recall",
            "left without support", "missing estimate found")


def table(papers: list[Paper], methods: dict[str, list[dict[str, Run]]]) -> str:
    lines = ["| Method | Runs | " + " | ".join(m.capitalize() for m in MEASURES) + " | Claims per paper | Overlap of sentences | Overlap of direct links | Tokens per paper | Seconds per paper |",
             "| --- | --- |" + " --- |" * (len(MEASURES) + 5)]
    for name, runs in methods.items():
        scores = [score(papers, r) for r in runs]
        all_ = [r[p.name] for r in runs for p in papers]
        spread = lambda v: f"{mean(v):.2f} [{min(v):.2f}–{max(v):.2f}]" if v else "–"  # noqa: E731
        quotes, links = overlaps(papers, runs)
        lines.append(f"| {name} | {len(runs)} | " + " | ".join(cell(scores, m) for m in MEASURES)
                     + f" | {mean(len(r.claims) for r in all_):.1f} | {spread(quotes)} | {spread(links)} | {mean(r.tokens for r in all_):.0f} | {mean(r.seconds for r in all_):.0f} |")
    return "\n".join(lines)


def by_paper(papers: list[Paper], runs: list[dict[str, Run]]) -> str:
    lines = ["| Paper | " + " | ".join(m.capitalize() for m in MEASURES) + " |", "| --- |" + " --- |" * len(MEASURES)]
    for p in papers:
        scores = [score([p], r) for r in runs]
        lines.append(f"| {p.name} | " + " | ".join(cell(scores, m) for m in MEASURES) + " |")
    return "\n".join(lines)


def verdict(papers: list[Paper], runs: list[dict[str, Run]]) -> str:
    scores = [score(papers, r) for r in runs]
    reached = {m: mean(s[m][0] / s[m][1] if m in s and s[m][1] else 0.0 for s in scores) for m in BAR if m != "overlap of direct links"}
    reached["overlap of direct links"] = mean(links) if (links := overlaps(papers, runs)[1]) else 0.0
    lines = [f"- {m}: {v:.2f}, needed {BAR[m]:.2f}: {'reached' if v >= BAR[m] else 'not reached'}" for m, v in reached.items()]
    return "\n".join([*lines, "", "Shown by default: " + ("yes" if all(v >= BAR[m] for m, v in reached.items()) else "no")])


# ---------- running ----------


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout.strip()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Calls:
    """The model calls, each kept in ``out``. A finished one is used again only for the same prompt, model, effort, CLI version and code."""

    def __init__(self, args, settings: dict):
        self.args, self.settings, self.out = args, settings, args.out
        self.missing: list[str] = []
        self.failed: list[str] = []

    def attempts(self) -> int:
        return len(list((self.out / "llm-calls").glob("*/prompt.txt")))

    def get(self, paper: Paper, repeat: int) -> Run | None:
        name = f"{paper.name}-{repeat}"
        prompt = paper.material.prompt(RECIPE.prompt)
        identity = {**self.settings, "prompt_sha256": sha256(prompt.encode())}
        path = self.out / "answers" / f"{name}.json"
        saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        if saved is None or saved["identity"] != identity:
            if not self.args.live or self.attempts() >= self.args.max_calls:
                self.missing.append(name)
                return None
            saved = {"identity": identity, "error": None, "model_used": None, "tokens": 0, "seconds": 0.0, "answer": None}
            try:
                call = llm.run_outside(self.out, "targets", prompt, profile_name=self.args.profile, instructions="", recipe=RECIPE.use(),
                                       schema=RECIPE.schema, model=self.args.model)
                saved |= {"seconds": call.duration_ms / 1000, "model_used": call.model_used,
                          "tokens": sum(t.total_tokens for t in usage.codex_turns(call.output.splitlines()))}
                saved["answer"] = MainClaimsLlmOutput.model_validate({"claims": RECIPE.adapter(llm.output_json(call)).items}).model_dump()
            except (ApiError, ValidationError, ValueError) as e:  # a failed call is a result, and isn't repeated
                saved["error"] = f"{type(e).__name__}: {e}"[:500]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(saved, indent=1, ensure_ascii=False), encoding="utf-8")
            print(f"{name}: {saved['error'] or 'done'} ({saved['seconds']:.0f} s, {saved['tokens']} tokens)", flush=True)
        if saved["error"]:
            self.failed.append(f"{name}: {saved['error']}")
            return Run([], saved["tokens"], saved["seconds"])
        claims = paper.material.claims(MainClaimsLlmOutput.model_validate(saved["answer"]))
        return Run([Claim([q.id for q in c.quotes], [e.key for e in c.direct], [r.id for r in c.not_extracted]) for c in claims],
                   saved["tokens"], saved["seconds"])


def errors(papers: list[Paper], runs: list[dict[str, Run]]) -> list[dict]:
    """What to look at: each run's claims, with what the key says of them."""
    return [{p.name: [{"quotes": c.quotes, "matched": [k.claim for k in p.claims if k.states(c.quotes)],
                       "direct": {key: ("right" if any(key in g for k in p.claims if k.states(c.quotes) for g in k.direct) else
                                        "either" if any(k.allows(key) for k in p.claims if k.states(c.quotes)) else "wrong") for key in c.direct},
                       "not_extracted": c.not_extracted} for c in r[p.name].claims] for p in papers} for r in runs]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--answer-key", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True, help="a folder outside Git, or under test-output/")
    ap.add_argument("--live", action="store_true", help="make the missing model calls (needs --max-calls)")
    ap.add_argument("--max-calls", type=int, help="most calls in all, those of earlier attempts in --out included")
    ap.add_argument("--profile", default="codex")
    ap.add_argument("--model")
    ap.add_argument("--repeats", type=int, default=2, help="runs per paper")
    args = ap.parse_args()
    args.out = args.out.resolve()
    if args.out.is_relative_to(ROOT) and subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", str(args.out)]).returncode:
        raise SystemExit("--out is inside the repository and not ignored by Git")
    papers = load(args.answer_key)
    os.environ["REPROCROWD_CONFIG"] = str(ROOT / "backend/src/reprocrowd/default-config.toml")  # not the settings of whoever runs it
    name, profile, argv, _ = llm.command(args.profile, model=args.model)
    if childenv.cli_name(argv) != "codex":
        raise SystemExit("this script reads token use and billing for the Codex CLI only")
    if args.live:
        if args.max_calls is None:
            raise SystemExit("--live needs --max-calls")
        if git("status", "--porcelain"):
            raise SystemExit("commit your changes first: a live run records the commit it ran from")
        if found := [v for v in ("OPENAI_API_KEY", "CODEX_API_KEY") if v in os.environ]:
            raise SystemExit(f"{', '.join(found)} would bill an API account instead of the subscription")
    cli = subprocess.run([*llm.resolve_argv([argv[0]]), "--version"], capture_output=True, text=True).stdout.strip()
    inputs = json.loads(args.answer_key.read_text(encoding="utf-8"))["papers"]
    settings = {"profile": name, "model": args.model or profile.model, "effort": profile.effort, "cli": cli, "recipe": RECIPE.name,
                "recipe_digest": RECIPE.digest(), "backend_tree": git("rev-parse", "HEAD:backend"), "script_sha256": sha256(Path(__file__).read_bytes()),
                "answer_key_sha256": sha256(args.answer_key.read_bytes()),
                "inputs_sha256": {n: {k: sha256((args.answer_key.parent / p[k]).read_bytes()) for k in ("document", "targets")} for n, p in inputs.items()}}
    calls = Calls(args, settings)
    model_runs = []
    for k in range(1, args.repeats + 1):
        run = {p.name: got for p in papers if (got := calls.get(p, k)) is not None}
        if len(run) == len(papers):
            model_runs.append(run)
    methods = {"Abstract sentences with a number": [{p.name: Run(by_abstract(p, True)) for p in papers}],
               "All abstract sentences but background and methods": [{p.name: Run(by_abstract(p, False)) for p in papers}]}
    if model_runs:
        methods["Model"] = model_runs
    sizes = ["| Paper | Sentences in the paper | Targets | Needed claims (optional) | Their sentences | Direct estimates | Without support | Targets withheld for |", "| --- |" + " --- |" * 7]
    for p in papers:
        n = p.needed
        sizes.append(f"| {p.name} | {sum(len(x.sentences) for s in p.doc.sections for x in s.paragraphs)} | {len(p.targets)} | {len(n)} ({len(p.claims) - len(n)}) | "
                     f"{len({s for c in n for s in c.sentences})} | {sum(len(c.direct) for c in n)} | {sum(not c.direct and not c.missing for c in n)} | {sum(bool(c.missing) for c in n)} |")
    parts = ["Answer key:\n\n" + "\n".join(sizes), "All papers:\n\n" + table(papers, methods)]
    if model_runs:
        parts += ["Model, by paper:\n\n" + by_paper(papers, model_runs), "The bar set beforehand:\n\n" + verdict(papers, model_runs)]
    parts += ["Failed calls: " + ("; ".join(calls.failed) or "none"), "Calls not made: " + (", ".join(calls.missing) or "none"),
              f"Calls made, failed ones included: {calls.attempts()}"]
    report = "\n\n".join(parts) + "\n"
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "claims.json").write_text(json.dumps(errors(papers, model_runs), indent=1), encoding="utf-8")
    (args.out / "versions.json").write_text(json.dumps({**settings, "app_commit": git("rev-parse", "HEAD")}, indent=1), encoding="utf-8")
    (args.out / "results.md").write_text(report, encoding="utf-8")
    print("\n" + report)


if __name__ == "__main__":
    main()
