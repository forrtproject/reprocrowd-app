"""Positive and negative fixtures for confidence-gated static code checks (reprocrowd.lint)."""
from __future__ import annotations

import ast
from pathlib import Path

from fake_snakemake import snakefile
from test_run import package_with_targets


def _setup_py(client, pkg, code: str, *, extra_files: dict[str, bytes | str] | None = None, template: str = "snakemake") -> Path:
    """A package whose workflow is ``code``: the run: block of a Snakefile, or R's _targets.R."""
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    if template != "snakemake":
        assert client.put(P + "/script", json={"template": template, "on_modified": "overwrite"}).status_code == 200
    if template == "snakemake":
        (root / "Snakefile").write_text(snakefile(code), encoding="utf-8")
    else:
        (root / "_targets.R").write_text(code, encoding="utf-8")
    for rel, content in (extra_files or {}).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")
    assert client.post(f"{P}:sync").status_code == 200
    return root


def _rules(client, pkg) -> list[dict]:
    r = client.get(f"/v1/packages/{pkg}/code-checks")
    assert r.status_code == 200, r.text
    return r.json()["findings"]


# ---------- 1. undeclared_dependency ----------

def test_undeclared_dependency_python_positive_and_negative(client, pkg):
    # Positive: imports pandas and sklearn with only pandas in requirements.txt
    _setup_py(
        client, pkg,
        "import json\nimport pandas as pd\nfrom sklearn.linear_model import LinearRegression\nimport helper_mod\n",
        extra_files={"requirements.txt": "pandas>=2.0\n", "helper_mod.py": "X = 1\n"},
    )
    cc = client.get(f"/v1/packages/{pkg}/code-checks").json()
    assert cc["detected_libraries"]["python"] == ["pandas", "sklearn"]
    assert cc["declared_libraries"]["python"] == ["pandas"]
    undeclared = [f for f in cc["findings"] if f["rule"] == "undeclared_dependency"]
    assert len(undeclared) == 1 and "sklearn" in undeclared[0]["message"] and "pandas" not in undeclared[0]["message"]

    # Negative: declaring scikit-learn (import alias for sklearn) clears it
    root = Path(client.get(f"/v1/packages/{pkg}").json()["path"])
    (root / "requirements.txt").write_text("pandas>=2.0\nscikit-learn==1.5.0\n", encoding="utf-8")
    assert not [f for f in _rules(client, pkg) if f["rule"] == "undeclared_dependency"]


def test_undeclared_dependency_r_positive_and_negative(client, pkg):
    _setup_py(
        client, pkg,
        "library(stats)\nlibrary(dplyr)\nlibrary(httpuv)\njsonlite::write_json(list(), 'outputs/results.json')\n# library(fake_in_comment)\n",
        extra_files={"install.R": 'install.packages(c("jsonlite", "httpuv"))\n'},
        template="targets",
    )
    cc = client.get(f"/v1/packages/{pkg}/code-checks").json()
    assert cc["detected_libraries"]["r"] == ["dplyr", "httpuv", "jsonlite"]  # stats is base R; comment ignored
    undeclared = [f for f in cc["findings"] if f["rule"] == "undeclared_dependency"]
    assert len(undeclared) == 1 and "dplyr" in undeclared[0]["message"] and "httpuv" not in undeclared[0]["message"]

    # Negative: adding dplyr to install.R clears it
    root = Path(client.get(f"/v1/packages/{pkg}").json()["path"])
    (root / "install.R").write_text('install.packages(c("jsonlite", "httpuv", "dplyr"))\n', encoding="utf-8")
    assert not [f for f in _rules(client, pkg) if f["rule"] == "undeclared_dependency"]


# ---------- 2. runtime_install ----------

def test_runtime_install_positive_and_negative(client, pkg):
    _setup_py(
        client, pkg,
        "import subprocess\nsubprocess.run(['pip', 'install', 'scipy'])\n",
    )
    assert any(f["rule"] == "runtime_install" for f in _rules(client, pkg))

    # Negative: subprocess running non-install command or comment mentioning pip install
    root = Path(client.get(f"/v1/packages/{pkg}").json()["path"])
    (root / "Snakefile").write_text(snakefile("# pip install scipy\nimport subprocess\nsubprocess.run(['echo', 'ok'])\n"))
    assert not [f for f in _rules(client, pkg) if f["rule"] == "runtime_install"]


# ---------- 3. network_read & 4. external_path ----------

def test_external_path_r_ignores_regex_and_comments(client, pkg):
    _setup_py(
        client, pkg,
        'setwd("/home/alice/proj")\nx <- read.csv(\n  "~/data.csv"\n)\ny <- read.csv(\n  "https://example.org/x.csv"\n)\n',
        template="targets",
    )
    rules = _rules(client, pkg)
    assert len([f for f in rules if f["rule"] == "external_path"]) == 2
    assert len([f for f in rules if f["rule"] == "network_read"]) == 1

    root = Path(client.get(f"/v1/packages/{pkg}").json()["path"])
    (root / "_targets.R").write_text('# setwd("/home/alice/proj")\nx <- read.csv("inputs/data.csv")\ny <- gsub("/Users/", "", "a")\nmessage("rnorm(10)")\n')
    assert not _rules(client, pkg)


# ---------- 5. unseeded_stochastic & 6. parallel_rng_hazard ----------

def test_unseeded_stochastic_python_positive_and_negative(client, pkg):
    # Unseeded draw
    _setup_py(client, pkg, "import random\nx = random.sample([1, 2, 3], 2)\n")
    assert any(f["rule"] == "unseeded_stochastic" for f in _rules(client, pkg))

    # Seed AFTER draw still fires
    root = Path(client.get(f"/v1/packages/{pkg}").json()["path"])
    (root / "Snakefile").write_text(snakefile("import random\nx = random.sample([1, 2, 3], 2)\nrandom.seed(42)\n"))
    assert any(f["rule"] == "unseeded_stochastic" for f in _rules(client, pkg))

    # random.seed() / random.seed(None) does not count as explicit seed
    (root / "Snakefile").write_text(snakefile("import random\nrandom.seed(None)\nx = random.sample([1, 2, 3], 2)\n"))
    assert any(f["rule"] == "unseeded_stochastic" for f in _rules(client, pkg))

    # Explicit seed BEFORE draw clears it
    (root / "Snakefile").write_text(snakefile("import random\nrandom.seed(42)\nx = random.sample([1, 2, 3], 2)\n"))
    assert not [f for f in _rules(client, pkg) if f["rule"] == "unseeded_stochastic"]


def test_r_stochastic_and_parallel_rng_positive_and_negative(client, pkg):
    # Seed and L'Ecuyer placed AFTER draws/mclapply still fire
    _setup_py(
        client, pkg,
        'library(parallel)\nx <- rnorm(10)\nres <- mclapply(1:4, function(i) mean(rnorm(5)))\nRNGkind("L\'Ecuyer-CMRG")\nset.seed(123)\n',
        template="targets",
    )
    rules = {f["rule"] for f in _rules(client, pkg)}
    assert {"unseeded_stochastic", "parallel_rng_hazard"} <= rules

    # set.seed(NULL) does not count as a reproducible seed
    root = Path(client.get(f"/v1/packages/{pkg}").json()["path"])
    (root / "_targets.R").write_text("set.seed(NULL)\nx <- rnorm(10)\n")
    assert any(f["rule"] == "unseeded_stochastic" for f in _rules(client, pkg))

    # Placed BEFORE draws/mclapply clears both
    (root / "_targets.R").write_text('library(parallel)\nRNGkind("L\'Ecuyer-CMRG")\nset.seed(123)\nres <- mclapply(1:4, function(i) mean(rnorm(5)))\n')
    rules = {f["rule"] for f in _rules(client, pkg)}
    assert not ({"unseeded_stochastic", "parallel_rng_hazard"} & rules)


# ---------- 7. non_utf8_input_encoding ----------

def test_non_utf8_input_encoding_positive_and_negative(client, pkg, tmp_path):
    latin_csv = tmp_path / "latin.csv"
    latin_csv.write_bytes("name,val\ncaf\xe9,1\n".encode("latin-1"))
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    assert client.post(P + "/inputs", json={"path": str(latin_csv)}).status_code == 201
    # Unrelated call with encoding= must NOT exempt the read of latin.csv
    (root / "Snakefile").write_text(snakefile('open("outputs/out.txt", "w", encoding="utf-8").write("hi")\nopen("inputs/latin.csv").read()\n'))
    assert any(f["rule"] == "non_utf8_input_encoding" for f in _rules(client, pkg))

    # Negative: explicit encoding= on the matching read clears the warning
    (root / "Snakefile").write_text(snakefile('open("inputs/latin.csv", encoding="latin-1").read()\n'))
    assert not [f for f in _rules(client, pkg) if f["rule"] == "non_utf8_input_encoding"]


# ---------- 9. runtime_startup_file & 10. case_collision ----------

def test_case_collision_and_author_code_ignored(client, pkg, tmp_path):
    # Author code in inputs/ must NEVER be linted
    author_script = tmp_path / "author.py"
    author_script.write_text('import random\nopen("/Users/author/x.csv")\ninput("hi")\n')
    root = _setup_py(client, pkg, "print('clean')\n")
    P = f"/v1/packages/{pkg}"
    assert client.post(P + "/inputs", json={"path": str(author_script), "role": "code"}).status_code == 201
    assert not _rules(client, pkg)

    # Validation surfaces code warnings under stage="code" without failing valid=True
    (root / "Snakefile").write_text(snakefile('open("/Users/alice/bad.csv")\n'))
    assert client.post(f"{P}:sync").status_code == 200
    val = client.get(P + "/validation").json()
    assert val["valid"]
    assert any(w["stage"] == "code" and "external_path" in w["message"] for w in val["warnings"])


def test_pruned_walks_skip_excluded_directories(client, pkg):
    from reprocrowd import blinding, files, lint
    from reprocrowd.package import Registry

    p = Registry().get(pkg)
    root = p.root
    for folder in (".git", ".reprocrowd", "jobs", "llm-calls", "archive"):
        d = root / folder / "nested"
        d.mkdir(parents=True, exist_ok=True)
        (d / "__init__.py").write_text("")
        (d / "secret.txt").write_text("x")
    (root / "helpers").mkdir(exist_ok=True)
    (root / "helpers" / "__init__.py").write_text("")
    # Nested package named 'archive' under src/ must NOT be pruned (only root-level archive/ is package bookkeeping).
    (root / "src" / "archive").mkdir(parents=True, exist_ok=True)
    (root / "src" / "archive" / "__init__.py").write_text("")
    (root / "analysis.py").write_text("import helpers\n")

    assert lint._local_py_modules(root, ["analysis.py"]) == {"helpers", "archive", "analysis"}
    disk = {q.relative_to(root).as_posix() for q in files.disk_files(p)}
    assert "analysis.py" in disk and "helpers/__init__.py" in disk
    assert not any(rel.startswith((".git/", ".reprocrowd/", "jobs/", "llm-calls/", "archive/")) for rel in disk)
    readable_paths, _ = blinding._readable(p, [])
    readable = {q.relative_to(root).as_posix() for q in readable_paths}
    assert "analysis.py" in readable
    assert not any(rel.startswith((".git/", ".reprocrowd/", "jobs/", "llm-calls/", "archive/")) for rel in readable)


# ---------- Snakefiles ----------

def test_a_snakefile_is_checked_as_the_python_it_holds(client, pkg):
    """Code outside rules and in run: blocks is Python; rules and their other directives aren't, and are passed over without
    moving any line."""
    from reprocrowd import lint

    text = '''import pandas as pd
DATA = "inputs/data.csv"

rule all:
    input: "outputs/results.json"

rule a01:
    input:
        DATA,
        extra="inputs/other.csv",
    output: touch("outputs/.steps/A01.done")
    params: k=3
    run:
        import random
        x = random.sample([1, 2, 3], 2)

rule out:
    input: "outputs/.steps/A01.done"
    output: "outputs/results.json"
    script: "scripts/out.py"

localrules: all
onsuccess:
    import scipy
'''
    python = lint.snakefile_python(text)
    assert len(python.splitlines()) == len(text.splitlines())
    assert python.splitlines()[13] == "        import random" and "rule" not in python and "touch(" not in python
    root = package_with_targets(client, pkg)
    (root / "Snakefile").write_text(text)
    (root / "requirements.txt").write_text("pandas\n")
    assert client.post(f"/v1/packages/{pkg}:sync").status_code == 200
    cc = client.get(f"/v1/packages/{pkg}/code-checks").json()
    assert "Snakefile" in cc["checked_files"] and cc["detected_libraries"]["python"] == ["pandas", "scipy"]
    unseeded, = [f for f in cc["findings"] if f["rule"] == "unseeded_stochastic"]
    assert (unseeded["file"], unseeded["line"]) == ("Snakefile", 15)


SNAKEMAKE_STATEMENTS = '''import random
from pathlib import Path

subworkflow other:
    workdir: "other"
    snakefile: "other/Snakefile"

pathvars:
    results="outputs"

module shared:
    snakefile: "shared/Snakefile"
    config: config

storage http:
    provider="http"

use rule * from shared as shared_*

use rule fit from shared as refit with:
    input: "inputs/other.csv"
    output: "outputs/refit.json"

resource_scopes:
    gpus="global"

rows = Path("inputs/data.csv").read_text()
x = random.random()
'''


def test_snakefile_rules_inside_python_blocks_keep_the_block(tmp_path):
    """A rule, a keyword or a run: block inside an if or a loop is recognized at its indentation, and the Python block
    around it stays valid (an if whose only statement is a rule gets a pass), so the Snakefile's checks still run."""
    from reprocrowd import lint

    text = '''import random
DEBUG = True
if DEBUG:
    rule debug:
        input: "inputs/data.csv"
        output: "outputs/debug.txt"
        shell: "head {input} > {output}"
else:
    rule a01:
        input:
            "inputs/data.csv",
        output: "outputs/a01.txt"
        run:
            x = random.random()
    localrules: a01
for name in ["b", "c"]:
    rule:
        name: f"r_{name}"
        output: f"outputs/{name}.txt"
        shell: "touch {output}"
    wildcard_constraints:
        sample="[a-z]+"
y = random.random()
'''
    python = lint.snakefile_python(text)
    assert len(python.splitlines()) == len(text.splitlines())
    tree = ast.parse(python)
    assert sorted(n.lineno for n in ast.walk(tree) if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) in ("x", "y")) == [14, 23]
    assert "rule" not in python and "shell" not in python and "localrules" not in python
    assert python.splitlines()[2:5] == ["if DEBUG:", "    if True:", "        pass"]
    assert python.splitlines()[13] == "            x = random.random()" and python.splitlines()[14] == "    pass"
    findings: list = []
    lint._check_python_file("Snakefile", python, tmp_path, [], set(), findings)
    assert [f.line for f in findings if f.rule == "unseeded_stochastic"] == [14]  # the first draw


def test_snakemake_statements_with_names_or_blocks_are_passed_over(client, pkg):
    """subworkflow, module and storage blocks with their names, pathvars and other top-level keywords, and use rule
    statements on one line or with a block are Snakemake's, not Python: the code around them is still read."""
    from reprocrowd import discovery, lint
    from reprocrowd.package import Registry

    python = lint.snakefile_python(SNAKEMAKE_STATEMENTS)
    assert len(python.splitlines()) == len(SNAKEMAKE_STATEMENTS.splitlines())
    compile(python, "Snakefile", "exec")
    for word in ("subworkflow", "pathvars", "module", "storage", "use rule", "resource_scopes"):
        assert word not in python
    assert discovery.data_paths(Registry().get(pkg), "Snakefile", ".", SNAKEMAKE_STATEMENTS.encode())[0] == {"inputs/data.csv"}
    root = package_with_targets(client, pkg)
    (root / "Snakefile").write_text(SNAKEMAKE_STATEMENTS)
    assert client.post(f"/v1/packages/{pkg}:sync").status_code == 200
    cc = client.get(f"/v1/packages/{pkg}/code-checks").json()
    unseeded, = [f for f in cc["findings"] if f["rule"] == "unseeded_stochastic"]
    assert (unseeded["file"], unseeded["line"]) == ("Snakefile", 28)
