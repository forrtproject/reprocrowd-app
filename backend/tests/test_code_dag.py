"""Step-to-step edges read from a recreation's workflow code (code_dag.py), and the provenance graph built from them."""
import json
from pathlib import Path

import pytest
from reprocrowd import code_dag, provenance
from reprocrowd.code_dag import extract_snakemake_dag, extract_targets_dag
from reprocrowd.schemas.exports import AnalysisPlan, PlanStep

EXAMPLE = Path(__file__).parents[2] / "desktop" / "resources" / "examples" / "geers-lassiter-2003"


def _ids(*ids: str) -> set[str]:
    return set(ids)


# ---------- _targets.R ----------

# Modelled on a real recreation (10.1371/journal.pgph.0001995): A12 uses A03, A04 and A07, and produces T073.
NOMA = r'''
library(targets)
run_step <- function(id, needs = list(), code) code

list(
  tar_target(l01, run_step("L01", needs = list(), { read.csv("inputs/noma.csv") })),
  tar_target(a01, run_step("A01", needs = list(L01 = l01), { l01[l01$age > 0, ] })),
  tar_target(a02, run_step("A02", needs = list(A01 = a01), { a01 })),
  tar_target(a03, run_step("A03", needs = list(A02 = a02), { transform(a02, change = post - pre) })),
  tar_target(a04, run_step("A04", needs = list(A02 = a02, A03 = a03), { list(n = nrow(a03)) })),
  tar_target(a07, run_step("A07", needs = list(A03 = a03), { summary(a03$change) })),
  tar_target(a12, run_step("A12", needs = list(A03 = a03, A04 = a04, A07 = a07), {
    # ASSUMPTION [S027]: screen the five categorical determinants here (see a13 for the continuous ones)
    fit <- aov(change ~ sex, data = a03)
    list(est = c(T073 = summary(fit)[[1]][1, "F value"]), n = a04$n, spread = a07)
  })),
  tar_target(out, {
    write_reprocrowd_results(list(), steps = list(L01 = l01, A01 = a01, A02 = a02, A03 = a03, A04 = a04, A07 = a07, A12 = a12))
  }, format = "file")
)
'''
NOMA_IDS = _ids("L01", "A01", "A02", "A03", "A04", "A07", "A12", "A13", "OUT")


def test_targets_regression_noma_a12_uses_a03_a04_a07():
    dag = extract_targets_dag(NOMA, NOMA_IDS)
    assert dag["A12"] == ["A03", "A04", "A07"]
    assert dag == {"L01": [], "A01": ["L01"], "A02": ["A01"], "A03": ["A02"], "A04": ["A02", "A03"], "A07": ["A03"],
                   "A12": ["A03", "A04", "A07"], "OUT": ["A01", "A02", "A03", "A04", "A07", "A12", "L01"]}
    # a13 is named only in a comment: no step A13 in the code, and no edge to it


def _graph(plan: AnalysisPlan, edges: dict[str, list[str]], targets: dict[str, str]):
    """The provenance graph of ``plan`` alone (no paper, no passages): enough for the steps' layers and the traces."""
    rows = [provenance.TargetNode(t, t, "match", "match") for t in targets]
    return provenance.build(_manifest(), _NoPassages(), plan, rows, targets, {}, step_edges=edges)


class _NoPassages:
    def item(self, extraction, item):
        return None


def _manifest():
    """A manifest with no paper, full texts or extractions: only the plan's steps and targets reach the graph."""
    class M:
        title = None

        class reprocrowd:
            identifier = None

        @staticmethod
        def by_kind(kind):
            return []
    return M()


def test_targets_trace_of_t073_reaches_every_step_a12_uses():
    plan = AnalysisPlan(steps=[PlanStep(id=s, kind="analysis", summary=s, produces=["T073"] if s == "A12" else [])
                               for s in ("L01", "A01", "A02", "A03", "A04", "A07", "A12")])
    g = _graph(plan, extract_targets_dag(NOMA, NOMA_IDS), {"T073": "A12"})
    steps = [d["id"] for d in provenance.trace(g, "T073")["step"]]
    assert {"A03", "A04", "A07", "A12"} <= set(steps)
    assert steps == ["L01", "A01", "A02", "A03", "A04", "A07", "A12"]  # by depth: A04 and A07 one layer below A03
    depth = {d["id"]: d["depth"] for d in provenance.trace(g, "T073")["step"]}
    assert depth["A12"] == 6 and depth["A04"] == depth["A07"] == 5


def test_targets_comments_strings_and_accessors_make_no_edges():
    src = r'''
list(
  tar_target(a01, 1),
  tar_target(a07, 2),
  tar_target(a02, {
    # uses a07
    x <- "see a07"; y <- 'a07 too \' a07'; z <- r"(a07 "quoted" a07)"; w <- R"-[a07]-"
    df$a07 + obj@a07 + stats::a07 + a07(1) + f(a07 = 3) + a01
  })
)
'''
    assert extract_targets_dag(src, _ids("A01", "A02", "A07")) == {"A01": [], "A07": [], "A02": ["A01"]}


def test_targets_tar_target_in_comment_or_string_is_not_a_target():
    src = '''
# tar_target(a03, a01)
msg <- "tar_target(a03, a02)"
list(tar_target(a01, 1), tar_target(a02, a01))
'''
    assert extract_targets_dag(src, _ids("A01", "A02", "A03")) == {"A01": [], "A02": ["A01"]}


def test_targets_multiline_nested_extra_arguments_and_helper_targets():
    src = '''
list(
  tar_target(
    name = a02,
    command = {
      fit <- lm(y ~ x, data = clean_data)
      lapply(seq_len(3), function(i) {
        if (i > 1) { list(a = (fit$coef[[i]]), b = a01[["n"]]) } else NULL
      })
    },
    format = "rds",
    pattern = map(a01),
    packages = c("stats")
  ),
  tar_target(clean_data, subset(l01, ok)),   # not a step: A02 uses what it uses
  tar_target(l01, read.csv("inputs/x.csv")),
  tar_target(a01, run_step("A01", needs = list(L01 = l01), l01)),
  tar_target(report_file, "outputs/report.html", format = "file"),
  targets::tar_target(`a03`, a02 |> nrow())
)
'''
    assert extract_targets_dag(src, _ids("L01", "A01", "A02", "A03")) == {
        "A02": ["A01", "L01"], "L01": [], "A01": ["L01"], "A03": ["A02"]}


def test_targets_names_match_step_ids_case_insensitively_and_ignore_the_results_step():
    src = "list(tar_target(L01, 1), tar_target(a12, l01 + L01), tar_target(out, a12), tar_target(a13, out))"
    # R is case-sensitive: L01 is declared, l01 is no target; nothing depends on OUT
    assert extract_targets_dag(src, _ids("L01", "A12", "A13", "OUT")) == {"L01": [], "A12": ["L01"], "OUT": ["A12"], "A13": []}


def test_targets_cycle_and_self_reference():
    src = "list(tar_target(a01, a02 + a01), tar_target(a02, a01))"
    dag = extract_targets_dag(src, _ids("A01", "A02"))
    assert dag == {"A01": ["A02"], "A02": ["A01"]}
    plan = AnalysisPlan(steps=[PlanStep(id=s, kind="analysis", summary=s, produces=[f"T00{i}"]) for i, s in enumerate(("A01", "A02"), 1)])
    g = _graph(plan, dag, {"T001": "A01", "T002": "A02"})  # a cycle is cut where it closes, never recursed into
    assert sorted(d["id"] for d in provenance.trace(g, "T001")["step"]) == ["A01", "A02"]


@pytest.mark.parametrize("src", ['list(tar_target(a01, "unclosed))', "list(tar_target(a02, f(a01)", 'x <- r"(open', "", "not R at all ~~~ ((("])
def test_targets_unparseable_gives_no_edges(src):
    assert extract_targets_dag(src, _ids("A01", "A02")) == {}


@pytest.mark.parametrize("src", [
    "list(tar_target(a01, 1), tar_target(a02, f(a01]))",     # ( closed by ]
    "list(tar_target(a01, 1), tar_target(a02, {a01)})",      # { closed by )
    "list(tar_target(a01, 1), tar_target(a02, a01)))",       # a stray ) after the calls
    "x <- c(1]\nlist(tar_target(a01, 1), tar_target(a02, a01))",  # mismatched outside any tar_target()
])
def test_targets_mismatched_brackets_give_no_edges(src):
    assert extract_targets_dag(src, _ids("A01", "A02")) == {}


def test_targets_local_names_are_no_targets():
    """A name a command binds itself (a formal, an assignment, a for variable) is local, as codetools counts it; an
    argument's name isn't read, its value is."""
    src = r"""
list(
  tar_target(a01, 1),
  tar_target(a02, 2),
  tar_target(a03, { f <- function(a01, k = 2) a01 + k; f(1) }),
  tar_target(a04, { g <- \(a01) a01; g(3) }),
  tar_target(a05, { for (a01 in 1:3) print(a01); a02 = 5; a02 }),
  tar_target(a06, { 1 -> a01; a01 + 1 }),
  tar_target(a07, run_step("A07", needs = list(A01 = a01), { f(a01 = 2, a02 = function(x, k = a02) x) })),
  tar_target(a08, { x <- a01$fit; x[a02 = 1] })
)
"""
    assert extract_targets_dag(src, _ids(*(f"A0{i}" for i in range(1, 9)))) == {
        "A01": [], "A02": [], "A03": [], "A04": [], "A05": [], "A06": [], "A07": ["A01", "A02"], "A08": ["A01"]}


def test_targets_locals_are_scoped_to_their_function():
    """A name a helper function binds (a formal, an assignment) is local to that function and the ones inside it, so it
    doesn't hide a read of the same name outside it; a name the argument binds is local in the functions inside it too."""
    src = r"""
list(
  tar_target(a01, 1),
  tar_target(a02, 2),
  tar_target(a03, { helper <- function(x) { a01 <- x * 2; a01 }; helper(a01) }),
  tar_target(a04, {
    g <- function(a02) a02
    a02 + g(1)
  }),
  tar_target(a05, { f <- function() { a01 <- 1; h <- function() a01; h() }; f() }),
  tar_target(a06, sapply(1:3, function(a01)
    a01 + 1)),
  tar_target(a07, { a01 <- 5; k <- function() a01 + a02; k() }),
  tar_target(a08, { m <- function(a01) a01 %>%
    a01; m(1) }),
  tar_target(a09, { n <- function(a01) a01
    a01 })
)
"""
    assert extract_targets_dag(src, _ids(*(f"A0{i}" for i in range(1, 10)))) == {
        "A01": [], "A02": [], "A03": ["A01"], "A04": ["A02"], "A05": [], "A06": [], "A07": ["A02"], "A08": [], "A09": ["A01"]}


def test_targets_bundled_example_gives_its_layers():
    plan = json.loads((EXAMPLE / "analysis_plan.json").read_text())
    dag = extract_targets_dag((EXAMPLE / "_targets.R").read_text(), {s["id"] for s in plan["steps"]})
    assert dag["A01"] == ["L01"] and dag["A02"] == dag["A03"] == dag["A04"] == dag["A06"] == ["A01"]
    assert dag["A05"] == dag["A07"] == ["A01", "A03"]
    depths = provenance.step_depths(versions_plan(plan).steps, dag)
    assert depths == {"L01": 1, "A01": 2, "A02": 3, "A03": 3, "A04": 3, "A06": 3, "A05": 4, "A07": 4, "OUT": 5}
    shown = (EXAMPLE / "report.html").read_text(encoding="utf-8")  # the bundled report shows that graph (OUT is pruned)
    assert 'data-from="s:A03" data-to="s:A07"' in shown and ">steps 4<" in shown and ">steps 5<" not in shown


def versions_plan(raw: dict) -> AnalysisPlan:
    from reprocrowd import versions

    return versions.read("analysis-plan", raw)


# ---------- Snakefile ----------

SNAKEFILE = '''
import os

rule all:
    input: "outputs/results.json"

# ==== L01 [load] ====
rule l01:
    input: "inputs/data.csv"
    output:
        clean="outputs/intermediate/clean.csv",
        marker=touch("outputs/.steps/L01.done")   # a comment naming outputs/.steps/A02.done
    run:
        rule_body = "input: outputs/intermediate/fit.csv"

rule a01:
    input:
        "outputs/intermediate//clean.csv",
        ancient("./inputs/data.csv"),
    output: temp("outputs/intermediate/a01.csv"), directory("outputs/intermediate/a01_figs")
    shell: "touch {output}"

rule A02:
    input: data=rules.a01.output[0], more=protected("outputs/intermediate/a01_figs")
    output: touch("outputs/.steps/A02.done")
    run:
        pass

rule helper:
    input: "outputs/.steps/A02.done"
    output: "outputs/intermediate/helper.csv"

rule a03:
    input: ["outputs/intermediate/helper.csv", lambda wildcards: f"outputs/{wildcards}.csv", rules.l01.output.clean]
    output: touch("outputs/.steps/A03.done")

rule out:
    input: ["outputs/.steps/L01.done", "outputs/.steps/A02.done", "outputs/.steps/A03.done"]
    output: "outputs/results.json"
'''
SNAKE_IDS = _ids("L01", "A01", "A02", "A03", "OUT")


def test_snakemake_paths_wrappers_named_inputs_and_rule_references():
    # a03's input function can't be read without running it: a03 is left out (unmatched names it), and out still uses it
    assert extract_snakemake_dag(SNAKEFILE, SNAKE_IDS) == {
        "L01": [], "A01": ["L01"], "A02": ["A01"], "OUT": ["A02", "A03", "L01"]}
    readable = SNAKEFILE.replace('lambda wildcards: f"outputs/{wildcards}.csv", ', "")
    assert extract_snakemake_dag(readable, SNAKE_IDS) == {
        "L01": [], "A01": ["L01"], "A02": ["A01"], "A03": ["A02", "L01"], "OUT": ["A02", "A03", "L01"]}


def test_snakemake_generated_template_with_inter_step_inputs():
    src = '''rule all:
    input: "outputs/results.json"

rule l01:
    input: "inputs/data.csv"
    output: touch("outputs/.steps/L01.done")
    run:
        pass

rule a01:
    input: "inputs/data.csv", "outputs/.steps/L01.done"
    output: touch("outputs/.steps/A01.done")
    run:
        pass

rule a02:
    input: "outputs/.steps/A01.done"
    output: touch("outputs/.steps/A02.done")
    run:
        pass

rule out:
    input: ["outputs/.steps/L01.done", "outputs/.steps/A01.done", "outputs/.steps/A02.done"]
    output: "outputs/results.json"
    run:
        pass
'''
    dag = extract_snakemake_dag(src, _ids("L01", "A01", "A02", "OUT"))
    assert dag == {"L01": [], "A01": ["L01"], "A02": ["A01"], "OUT": ["A01", "A02", "L01"]}  # rule all is no step


def test_snakemake_expand_multiext_and_nested_rules():
    src = '''
if True:
    rule a01:
        output: expand("outputs/intermediate/{part}.csv", part=["x", "y"]), multiext("outputs/fit", ".rds", ".txt")

rule a02:
    input: "outputs/intermediate/y.csv"
    output: "outputs/a02.csv"

rule a03:
    input: "outputs/fit.txt", "outputs/a02.csv"
'''
    assert extract_snakemake_dag(src, _ids("A01", "A02", "A03")) == {"A01": [], "A02": ["A01"], "A03": ["A01", "A02"]}


def test_snakemake_dynamic_values_leave_the_step_out_and_cycles_are_kept():
    src = '''
OUT_DIR = "outputs"
rule a01:
    input: "outputs/b.csv", f"{OUT_DIR}/x.csv", OUT_DIR + "/y.csv", unpack(lambda w: {})
    output: "outputs/a.csv"

rule a02:
    input: "outputs/a.csv"
    output: "outputs/b.csv"
'''
    assert extract_snakemake_dag(src, _ids("A01", "A02")) == {"A02": ["A01"]}  # what a01's input function names is unknown
    dag = extract_snakemake_dag(src.replace(", unpack(lambda w: {})", ""), _ids("A01", "A02"))
    assert dag == {"A01": ["A02"], "A02": ["A01"]}
    assert provenance.step_depths([PlanStep(id=s, kind="analysis", summary=s) for s in ("A01", "A02")], dag) in (
        {"A01": 2, "A02": 1}, {"A01": 1, "A02": 2})


def test_snakemake_string_constants_are_read_and_unreadable_values_named():
    """Paths built from the Snakefile's own string constants (as a coding agent writes ``INTER + "/x.json"``) are read
    without running it. A step whose input: can't be worked out, or that uses a file no rule is known to make while some
    rule's output: can't be worked out, is left out of the edges, so the report names it instead of showing it unwired."""
    src = '''
INTER = "outputs/intermediate"
MEANS = INTER + "/group_means.json"
rule l01:
    input: "inputs/data.csv"
    output: INTER + "/data_loaded.json"
rule a01:
    input: f"{INTER}/data_loaded.json"
    output: MEANS
rule a02:
    input: MEANS
    output: directory(INTER + "/figs")
rule out:
    input: means=MEANS, figs=INTER + "/figs"
    output: "outputs/results.json"
'''
    ids = _ids("L01", "A01", "A02", "OUT")
    assert extract_snakemake_dag(src, ids) == {"L01": [], "A01": ["L01"], "A02": ["A01"], "OUT": ["A01", "A02"]}
    # a name assigned twice, or that comes from the config, isn't a constant
    twice = src.replace('MEANS = INTER + "/group_means.json"\n', 'MEANS = INTER + "/group_means.json"\nMEANS = "elsewhere.json"\n')
    # MEANS unknown: a01's output may be any file, so l01 (whose input no rule is known to make) and the rules that read
    # MEANS are left out; a01 still uses what l01 makes
    assert extract_snakemake_dag(twice, ids) == {"A01": ["L01"]}
    config = src.replace('    output: INTER + "/data_loaded.json"', '    output: config["loaded"]')
    plan = AnalysisPlan(steps=[PlanStep(id=s, kind="analysis", summary=s) for s in ("L01", "A01", "A02", "OUT")])
    edges = extract_snakemake_dag(config, ids)
    assert edges == {"A02": ["A01"], "OUT": ["A01", "A02"]}  # inputs no rule is known to make may be what l01 makes
    assert code_dag.unmatched(plan, edges) == ["L01", "A01"]
    assert code_dag.snakefile_io(src) == ({"inputs/data.csv", "outputs/intermediate/data_loaded.json", "outputs/intermediate/group_means.json",
                                           "outputs/intermediate/figs"},
                                          {"outputs/intermediate/data_loaded.json", "outputs/intermediate/group_means.json",
                                           "outputs/intermediate/figs", "outputs/results.json"})


def test_snakemake_unpack_and_collect():
    src = '''
rule a01:
    output: "outputs/a.csv", "outputs/b.csv"

rule a02:
    input: unpack({"data": "outputs/a.csv"})
    output: collect("outputs/{x}.txt", x=["c", "d"])

rule a03:
    input: "outputs/d.txt"
'''
    assert extract_snakemake_dag(src, _ids("A01", "A02", "A03")) == {"A01": [], "A02": ["A01"], "A03": ["A02"]}


def test_snakemake_wildcard_outputs_make_every_file_that_fits():
    src = '''
SAMPLES = ["a", "b"]
rule a01:
    output: "results/{sample}.csv"

rule a02:
    input: expand("results/{sample}.csv", sample=SAMPLES)   # not literal: stays a wildcard that a01's output fits
    output: "plots/all.png"

rule a03:
    input: "results/b.csv", "results/b_x.csv"   # files a01's output fits
    output: "tables/{name,[a-z]+}.txt"

rule a04:
    input: "tables/{t,[a-z]+}.txt", expand("tables/{t}.txt", zip, t=["one"]), "tables/B1.txt"   # B1 doesn't fit [a-z]+
    output: "outputs/a04.txt"

rule a05:
    input: "inputs/{sample}.raw", expand("inputs/{sample}_{rep}.raw", sample=["a"], rep=REPS, allow_missing=True)
    output: "outputs/a05.txt"
'''
    assert extract_snakemake_dag(src, _ids("A01", "A02", "A03", "A04", "A05")) == {
        "A01": [], "A02": ["A01"], "A03": ["A01"], "A04": ["A03"], "A05": []}


@pytest.mark.parametrize("src", [
    # two rules could make results/b.csv: Snakemake would need a ruleorder
    'rule a01:\n    output: "results/{s}.csv"\nrule a02:\n    output: "results/b.csv"\nrule a03:\n    input: "results/b.csv"\n',
    # a02's output makes only some of the files a03 wants
    'rule a01:\n    output: "x.txt"\nrule a02:\n    output: "results/{s}_x.csv"\nrule a03:\n    input: "results/{s}.csv"\n',
    # a literal output that a wildcard input may or may not mean
    'rule a02:\n    output: "results/b.csv"\nrule a03:\n    input: expand("results/{s}.csv", s=SAMPLES)\n',
    # a wildcard constraint that isn't a regex
    'rule a01:\n    output: "results/{s,[a-}.csv"\nrule a03:\n    input: "results/b.csv"\n',
    # disjoint constraints: a01 makes no file a03 wants, which this scan doesn't try to prove
    'rule a01:\n    output: "results/{x,[0-9]+}.csv"\nrule a03:\n    input: "results/{x,[a-z]+}.csv"\n',
    # a constrained output may not make every file an unconstrained input stands for
    'rule a01:\n    output: "results/{x,[0-9]+}.csv"\nrule a03:\n    input: "results/{x}.csv"\n',
    # constraints from wildcard_constraints:, in the rule or for the whole workflow
    'rule a01:\n    output: "results/{x}.csv"\n    wildcard_constraints:\n        x="[0-9]+"\nrule a03:\n    input: "results/b.csv"\n',
    'wildcard_constraints:\n    x="[0-9]+"\n\nrule a01:\n    output: "results/{x}.csv"\nrule a03:\n    input: "results/{y}.csv"\n',
])
def test_snakemake_unsettled_producers_give_unknown_wiring(src):
    assert extract_snakemake_dag(src, _ids("A01", "A02", "A03")) == {}


def test_snakemake_wildcard_constraints_cover_only_when_settled():
    """Identical constraints in the same places, or none on the output, settle that the output makes every file a wildcard
    input stands for; a literal output outside an input's constraint makes none of its files."""
    src = '''
rule a01:
    output: "results/{x,[0-9]+}.csv"
rule a02:
    input: "results/{y,[0-9]+}.csv"
    output: "plots/{y}.png"
rule a03:
    input: "plots/{z,[0-9]+}.png", "results/7.csv"
rule a04:
    output: "tables/b1.txt"
rule a05:
    input: "tables/{t,[0-9]+}.txt"
'''
    assert extract_snakemake_dag(src, _ids("A01", "A02", "A03", "A04", "A05")) == {
        "A01": [], "A02": ["A01"], "A03": ["A01", "A02"], "A04": [], "A05": []}


@pytest.mark.parametrize("directive", ["input", "output"])
def test_snakemake_input_or_output_that_isnt_python_gives_unknown_wiring(directive):
    bad = 'input: "outputs/a.csv" +* 2' if directive == "input" else 'output: "outputs/b.csv",, "c"'
    src = f'rule a01:\n    output: "outputs/a.csv"\n\nrule a02:\n    {bad}\n'
    assert extract_snakemake_dag(src, _ids("A01", "A02")) == {}
    assert extract_snakemake_dag(src.replace(bad, 'input: "outputs/a.csv"'), _ids("A01", "A02")) == {"A01": [], "A02": ["A01"]}


@pytest.mark.parametrize("src", ['rule a01:\n    input: "unclosed\n', "rule a01:\n    input: [\n", "rule a01:\n  input: 'x'\n bad: 1\n", ""])
def test_snakemake_unparseable_gives_no_edges(src):
    assert extract_snakemake_dag(src, _ids("A01")) in ({}, {"A01": []})


# ---------- extract(): the package's file ----------

class _Pkg:
    """Just what extract() reads: files in a folder, and a manifest that can't be loaded (no template known)."""
    id = "stub"

    def __init__(self, root: Path):
        self.root = root

    def path(self, rel: str) -> Path:
        return self.root / rel

    def load(self):
        raise ValueError("no manifest")


PLAN = AnalysisPlan(steps=[PlanStep(id=s, kind="analysis", summary=s) for s in ("A01", "A02")])


def test_extract_reads_targets_then_snakefile(tmp_path):
    pkg = _Pkg(tmp_path)
    assert code_dag.read(pkg, PLAN) == ({}, None)  # no workflow file
    (tmp_path / "Snakefile").write_text('rule a01:\n    output: "a"\nrule a02:\n    input: "a"\n')
    assert code_dag.read(pkg, PLAN) == ({"A01": [], "A02": ["A01"]}, "Snakefile")
    (tmp_path / "_targets.R").write_text("list(tar_target(a02, 1), tar_target(a01, a02))")
    assert code_dag.extract(pkg, PLAN) == {"A02": [], "A01": ["A02"]}


def test_unmatched_lists_the_steps_the_code_has_no_target_or_rule_for(tmp_path):
    """A workflow file that names only some of the plan's steps gives edges for those alone: ``unmatched`` names the others,
    in plan order, so the report doesn't claim that all the wiring was read from the code."""
    plan = AnalysisPlan(steps=[PlanStep(id=s, kind="analysis", summary=s) for s in ("L01", "A01", "A02", "A03", "OUT")])
    (tmp_path / "Snakefile").write_text('rule a01:\n    output: "a"\nrule a03:\n    input: "a"\n')
    edges, source = code_dag.read(_Pkg(tmp_path), plan)
    assert (edges, source) == ({"A01": [], "A03": ["A01"]}, "Snakefile")
    assert code_dag.unmatched(plan, edges) == ["L01", "A02", "OUT"]
    full = {s.id: [] for s in plan.steps}
    assert code_dag.unmatched(plan, full) == []


def test_extract_survives_legacy_unreadable_and_unparseable_files(tmp_path):
    pkg = _Pkg(tmp_path)
    (tmp_path / "analysis.py").write_text("# A02 uses A01\n")
    assert code_dag.extract(pkg, PLAN) == {}
    (tmp_path / "_targets.R").write_bytes(b"\xff\xfe not utf-8 (")
    (tmp_path / "Snakefile").write_text('rule a01:\n    input: "\n')
    assert code_dag.read(pkg, PLAN) == ({}, None)
    assert code_dag.extract(pkg, AnalysisPlan(steps=[])) == {}


def test_extract_prefers_the_registered_template(client, pkg):
    from reprocrowd.package import Registry
    from test_run import package_with_targets

    root = package_with_targets(client, pkg)  # snakemake template
    package = Registry().get(pkg)
    plan = versions_plan(json.loads((root / "analysis_plan.json").read_text()))
    (root / "_targets.R").write_text("list(tar_target(a01, 1), tar_target(out, a01))")  # a leftover file
    edges, source = code_dag.read(package, plan)
    assert source == "Snakefile" and edges["OUT"] == ["A01"]


def test_snakemake_odd_line_breaks_keep_values_in_place():
    src = 'rule a01:\n    output: "outputs/a.csv"  # \x0c form feed \x1c\n\nrule a02:\n    input: "outputs/a.csv"\n'
    assert extract_snakemake_dag(src, _ids("A01", "A02")) == {"A01": [], "A02": ["A01"]}


def test_snakemake_indented_continuation_keeps_all_edges():
    src = (
        'rule a01:\n    output: "outputs/a01.csv"\n'
        'rule a03:\n    output: "outputs/a03.csv"\n'
        'rule a02:\n    input: "outputs/a01.csv",\n           "outputs/a03.csv"\n    output: "outputs/a02.csv"\n'
    )
    assert extract_snakemake_dag(src, _ids("A01", "A02", "A03")) == {"A01": [], "A02": ["A01", "A03"], "A03": []}
