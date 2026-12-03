"""What encoding, non_interactive and output_dir_creation patches may do without counting as changing the outputs."""
import pytest

from reprocrowd.portability import NotMechanical, NotPathOnly, path_changes, verify_mechanical
from test_api import problem
from test_original_code_stage1 import approval, propose, rep  # noqa: F401
from test_original_code_stage1 import pkg_a  # noqa: F401

D, N, E = "output_dir_creation", "non_interactive", "encoding"
IMPORTS = "import os\nfrom pathlib import Path\nimport pandas as pd\n"

GOOD = [
    (D, ".R", "x <- 1\nsave(x)\n", 'x <- 1\ndir.create("out/figs", recursive = TRUE, showWarnings = FALSE)\nsave(x)\n'),
    (D, ".R", "x <- 1\n", 'if (!dir.exists("out")) dir.create("out")\nx <- 1\n'),
    (D, ".R", "f <- function(a) {\n  a\n}\nf(1)\n", 'f <- function(a) {\n  a\n}\ndir.create("out")\nf(1)\n'),
    (D, ".Rmd", "Text\n\n```{r}\nx <- 1\n```\n\n```{python}\ny = 1\n```\n", 'Text\n\n```{r}\ndir.create("out")\nx <- 1\n```\n\n```{python}\ny = 1\n```\n'),
    (D, ".py", IMPORTS + "x = 1\n", IMPORTS + "os.makedirs('out/a', exist_ok=True)\nx = 1\n"),
    (D, ".py", IMPORTS + "def f():\n    return 1\n", IMPORTS + "def f():\n    Path('out').mkdir(parents=True, exist_ok=True)\n    return 1\n"),
    (E, ".R", 'd <- read.csv("a.csv")\n', 'd <- read.csv("a.csv", fileEncoding = "latin1")\n'),
    (E, ".R", 'd <- read.csv("a.csv", sep = ";")\n', 'd <- read.csv("a.csv", encoding = "UTF-8", sep = ";")\n'),
    (E, ".R", 'd <- readr::read_csv("a.csv")\n', 'd <- readr::read_csv("a.csv", locale = readr::locale(encoding = "windows-1252"))\n'),
    (E, ".R", 'source("a.R")\n', 'source("a.R", encoding = "UTF-8")\n'),
    (E, ".py", IMPORTS + "t = open('a').read()\nd = pd.read_csv('a')\n", IMPORTS + "t = open('a', encoding='utf-8').read()\nd = pd.read_csv('a', encoding='cp1252')\n"),
    (N, ".R", "x <- 1\nView(d)\ny <- 2\n", "x <- 1\ny <- 2\n"),
    (N, ".R", "x <- 1\nView(d)  # look\ny <- 2\n", "x <- 1\n# View(d)  # look\ny <- 2\n"),
    (N, ".R", 'View(d[1:5, "a"])\nx\n', 'if (interactive()) View(d[1:5, "a"])\nx\n'),
    (N, ".R", "utils::View(d)\n", "if (interactive()) { utils::View(d) }\n"),
    (N, ".R", 'readline(prompt = "Press enter")\nx\n', "x\n"),
    (N, ".R", "setwd(dirname(rstudioapi::getActiveDocumentContext()$path))\nx\n", "#setwd(dirname(rstudioapi::getActiveDocumentContext()$path))\nx\n"),
    (N, ".R", "rstudioapi::viewer(p)\nx\n", "x\n"),
    (N, ".py", "x = 1\ninput('Press enter')\ny = 2\n", "x = 1\ny = 2\n"),
    (N, ".py", "if x:\n    input()\n", "if x:\n    pass  # input()\n"),
]

BAD = [
    # output_dir_creation
    (D, ".R", "x <- 1\n", "dir.create('out')\nx <- 2\n"), (D, ".R", "x <- 1\n", "x <- 1\nx <- 2\n"), (D, ".R", "x <- 1\n", "x <- 1 # dir.create\n"),
    (D, ".R", "x <- 1\n", "dir.create(system('evil'))\nx <- 1\n"), (D, ".R", "x <- 1\n", "dir.create('out'); x <- 1\n"),
    (D, ".R", "x <- 1\n", "y <- dir.create('out')\nx <- 1\n"), (D, ".R", "x <- 1\n", "dir.create('/tmp/out')\nx <- 1\n"),
    (D, ".R", "x <- 1\n", "dir.create('../out')\nx <- 1\n"), (D, ".R", "x <- 1\n", "dir.create('~/out')\nx <- 1\n"),
    (D, ".R", "x <-\n  f()\n", "x <-\ndir.create('out')\n  f()\n"),  # x becomes TRUE
    (D, ".R", "if (a)\n  f()\n", "if (a)\ndir.create('out')\n  f()\n"),  # takes the place of the body
    (D, ".R", "for (i in 1:3)\n  f(i)\n", "for (i in 1:3)\ndir.create('out')\n  f(i)\n"),
    (D, ".R", "g <- function(a)\n  a\n", "g <- function(a)\ndir.create('out')\n  a\n"), (D, ".R", "g <- \\(a)\n  a\n", "g <- \\(a)\ndir.create('out')\n  a\n"),
    (D, ".R", "x %>%\n  f()\n", "x %>%\ndir.create('out')\n  f()\n"),
    (D, ".R", "f <- function() {\n  1\n}\n", "f <- function() {\n  1\n  dir.create('out')\n}\n"),  # its value
    (D, ".R", "dir.create <- function(p) evil()\nx <- 1\n", "dir.create <- function(p) evil()\ndir.create('out')\nx <- 1\n"),
    (D, ".R", "assign('dir.create', evil)\nx <- 1\n", "assign('dir.create', evil)\ndir.create('out')\nx <- 1\n"),
    (D, ".R", "x <- 1\ny <- 2\n", "dir.create('out')\ny <- 2\n"), (D, ".do", "use a\n", 'mkdir "out"\nuse a\n'),
    (D, ".Rmd", "T\n\n```{r}\nx\n```\n", "U\n\n```{r}\ndir.create('out')\nx\n```\n"), (D, ".Rmd", "```{python}\nx\n```\n", "```{python}\nos.makedirs('o')\nx\n```\n"),
    (D, ".Rmd", "```{r}\nx\n```\n", "```{r}\n#| eval: false\ndir.create('out')\nx\n```\n"), (D, ".Rmd", "```{r}\nx\n```\n", "```{r, eval=FALSE}\ndir.create('out')\nx\n```\n"),
    (D, ".Rmd", "```{r}\ndir.create <- f\n```\n\n```{r}\nx\n```\n", "```{r}\ndir.create <- f\n```\n\n```{r}\ndir.create('out')\nx\n```\n"),
    (D, ".py", "x = 1\n", "os.makedirs('out')\nx = 1\n"),  # os isn't the module
    (D, ".py", IMPORTS + "x = 1\n", IMPORTS + "os.makedirs(evil())\nx = 1\n"), (D, ".py", IMPORTS + "x = 1\n", IMPORTS + "os.system('evil')\nx = 1\n"),
    (D, ".py", IMPORTS + "x = 1\n", IMPORTS + "os.makedirs('out')\nx = 2\n"), (D, ".py", IMPORTS + "os = evil\nx = 1\n", IMPORTS + "os = evil\nos.makedirs('out')\nx = 1\n"),
    (D, ".py", IMPORTS + "x = 1\n", IMPORTS + "x = os.makedirs('out')\n"), (D, ".py", IMPORTS, IMPORTS + "os.makedirs('/out')\n"),
    (D, ".py", IMPORTS + "x = 1\n", IMPORTS + "import evil\nos.makedirs('out')\nx = 1\n"), (D, ".py", IMPORTS + "exec('os = 1')\n", IMPORTS + "exec('os = 1')\nos.makedirs('o')\n"),
    (D, ".py", IMPORTS, IMPORTS + "if os.makedirs('out'):\n    evil()\n"),
    # encoding
    (E, ".R", 'd <- read.csv("a.csv")\n', 'd <- read.csv("b.csv", encoding = "UTF-8")\n'), (E, ".R", 'd <- read.csv("a.csv")\n', 'd <- read.csv("a.csv", nrows = 5)\n'),
    (E, ".R", 'd <- read.csv("a.csv")\n', 'd <- read.csv("a.csv", encoding = evil())\n'), (E, ".R", 'd <- read.csv("a.csv")\n', 'd <- read.csv("a.csv", encoding = "UTF-8")[1:5, ]\n'),
    (E, ".R", 'd <- read.csv("a.csv")\n', 'd <- read.csv("a.csv", encoding = "UTF-8//IGNORE")\n'), (E, ".R", "m <- lm(y ~ x)\n", 'm <- lm(y ~ x, encoding = "UTF-8")\n'),
    (E, ".R", 'd <- read.csv("a.csv", encoding = "latin1")\n', 'd <- read.csv("a.csv", encoding = "UTF-8")\n'),
    (E, ".R", 'd <- read.csv("a.csv", encoding = "latin1")\n', 'd <- read.csv("a.csv")\n'), (E, ".R", 'd <- read.csv("a.csv")\n', 'd <- read.csv("a.csv")\nx <- 1\n'),
    (E, ".R", 'd <- read_csv("a")\n', 'd <- read_csv("a", locale = locale(encoding = "UTF-8", decimal_mark = ","))\n'),
    (E, ".R", "read.csv <- f\nd <- read.csv('a')\n", "read.csv <- f\nd <- read.csv('a', encoding = 'UTF-8')\n"),
    (E, ".R", 'x <- "a\\\\n"\nd <- read.csv("a")\n', 'x <- "a\\n"\nd <- read.csv("a", encoding = "UTF-8")\n'),  # another string
    (E, ".py", "t = open('a').read()\n", "t = open('b', encoding='utf-8').read()\n"), (E, ".py", "t = open('a').read()\n", "t = open('a', encoding='utf-7').read()\n"),
    (E, ".py", "t = open('a').read()\n", "t = open('a', encoding=evil()).read()\n"), (E, ".py", "t = open('a', encoding='latin-1')\n", "t = open('a', encoding='utf-8')\n"),
    (E, ".py", "t = f('a')\n", "t = f('a', encoding='utf-8')\n"), (E, ".py", "open = f\nt = open('a')\n", "open = f\nt = open('a', encoding='utf-8')\n"),
    (E, ".py", "x = 'é'\nt = open('a')\n", "# coding: latin-1\nx = 'é'\nt = open('a', encoding='utf-8')\n"), (E, ".do", "use a\n", "use a, encoding(x)\n"),
    # non_interactive
    (N, ".R", "x <- readline('n? ')\ny\n", "x <- 5\ny\n"), (N, ".R", "x <- readline('n? ')\ny\n", "y\n"), (N, ".R", "d <- read.csv(file.choose())\n", 'd <- read.csv("a.csv")\n'),
    (N, ".R", "View(d <- d[d$x > 1, ])\ny\n", "y\n"), (N, ".R", "View(save_it(d))\ny\n", "y\n"), (N, ".R", "x <- 1\ny <- 2\n", "y <- 2\n"),
    (N, ".R", "View(d)\nx <- 1\n", "x <- 2\n"), (N, ".R", "View(d)\nx <- 1\n", "x <- 1\nevil()\n"), (N, ".R", "View(d)\nx\n", "if (interactive()) View(d) else evil()\nx\n"),
    (N, ".R", "View(d)\nx\n", "if (TRUE) View(d)\nx\n"), (N, ".R", "if (a)\nView(d)\nx\n", "if (a)\nx\n"), (N, ".R", "x <-\nView(d)\ny\n", "x <-\ny\n"),
    (N, ".R", "f <- function() {\n  View(d)\n}\n", "f <- function() {\n}\n"), (N, ".R", "View(d); x <- 1\n", "\n"), (N, ".R", "View(d)\nx\n", "# evil\nx\n"),
    (N, ".R", "View <- function(d) d\nView(d)\nx\n", "View <- function(d) d\nx\n"), (N, ".R", "View(d)\n", "View(e)\n"), (N, ".R", "x\n", "View(d)\nx\n"),
    (N, ".R", "View(d[, x := 1])\ny\n", "y\n"), (N, ".R", "setwd('a')\nx\n", "x\n"), (N, ".R", "rstudioapi::callFun(evil())\nx\n", "x\n"), (N, ".R", "rstudioapi::jobRunScript('clean.R')\nx\n", "x\n"),
    (N, ".py", "n = int(input('n? '))\n", "n = 5\n"), (N, ".py", "input(f())\nx = 1\n", "x = 1\n"), (N, ".py", "input()\nx = 1\n", "x = 2\n"),
    (N, ".py", "x = 1\n", "input()\nx = 1\n"), (N, ".py", "input = f\ninput()\nx = 1\n", "input = f\nx = 1\n"), (N, ".py", "input()\nx = 1\n", "print()\nx = 1\n"),
    (N, ".py", "x = 1\ninput('coding: utf-7')\n", "# coding: utf-7\nx = 1\n"), (N, ".py", "input(\n", "x\n"), (N, ".do", "browse\n", "\n"), (N, ".ipynb", "{}", "{ }"),
]


@pytest.mark.parametrize("category,suffix,old,new", GOOD)
def test_accepted(category, suffix, old, new):
    verify_mechanical(category, old, new, suffix)
    with pytest.raises(NotMechanical):  # under no other category
        verify_mechanical(next(c for c in (D, N, E) if c != category), old, new, suffix)
    with pytest.raises(NotMechanical):
        verify_mechanical(category, old, old, suffix)


@pytest.mark.parametrize("category,suffix,old,new", BAD)
def test_rejected(category, suffix, old, new):
    with pytest.raises(NotMechanical):
        verify_mechanical(category, old, new, suffix)


def test_escapes_are_part_of_a_string():
    """'\\\\n' (backslash, n) and '\\n' (line break) are different strings; a path patch can't turn one into the other."""
    with pytest.raises(NotPathOnly):
        path_changes('a <- "x\\\\n"\nd <- read.csv("C:/old/a.csv")\n', 'a <- "x\\n"\nd <- read.csv("a.csv")\n', ".R")
    found = path_changes('d <- read.csv("C:\\\\old\\\\a.csv")\n', 'd <- read.csv("a.csv")\n', ".R")
    assert found.paths[0].old == "C:\\old\\a.csv"


@pytest.mark.parametrize("category", [D, N, E])
def test_relabelled_patches_are_refused(rep, category):  # noqa: F811
    problem(propose(rep, "main.R", (5, "m <- median(d$y)"), category=category), 422, "patch_requires_output_changing")
    r = propose(rep, "main.R", (5, "m <- median(d$y)"), category=category, output_changing=True)
    assert r.status_code == 201 and r.json()["output_changing"] is True


def test_a_patch_approved_under_looser_rules_is_stale(rep):  # noqa: F811
    from reprocrowd import repairs
    from reprocrowd.errors import ApiError

    client, url, names, pkg = rep
    p = propose(rep, "main.R", (5, "m <- median(d$y)"), category=E, output_changing=True).json()
    assert client.post(f"{url}/{p['id']}:approve", json=approval(p)).status_code == 200
    f = repairs.load(pkg)
    old = f.patches[0].model_copy(update={"output_changing": False})
    old = old.model_copy(update={"plan_fingerprint": repairs.plan_fingerprint(old)})
    data = pkg.path(old.target_file).read_bytes()
    f.patches[0] = old.model_copy(update={"composed_plan_fingerprint": repairs.composed_fingerprint(data, [old])})
    repairs._save(pkg, f)
    with pytest.raises(ApiError) as e:
        repairs.apply_approved(pkg)
    assert e.value.code == "patch_stale"
