"""Strict line-level technical-adaptation checks across R, Python, Stata, and Rmd/Qmd."""
import pytest

from reprocrowd.portability import NotMechanical, path_changes, verify_mechanical
from reprocrowd.schemas.original_code import LineEdit


def ed(old: list[str], new: list[str], start: int = 1) -> list[LineEdit]:
    return [LineEdit(start_line=start, end_line=start + len(old) - 1, expected_lines=old, replacement_lines=new)]


@pytest.mark.parametrize("category,suffix,old,new", [
    # R
    ("output_dir_creation", ".R", ["write.csv(x, 'out/a.csv')"], ['dir.create("out", recursive = TRUE, showWarnings = FALSE)', "write.csv(x, 'out/a.csv')"]),
    ("output_dir_creation", ".R", ["x <- 1"], ['fs::dir_create("results/tables")', "x <- 1"]),
    ("encoding", ".R", ['d <- read.csv("a.csv")'], ['d <- read.csv("a.csv", fileEncoding = "latin1")']),
    ("encoding", ".R", ['d <- readr::read_csv("a.csv", col_types = "d")'], ['d <- readr::read_csv("a.csv", encoding = "UTF-8", col_types = "d")']),
    ("non_interactive", ".R", ["View(d)"], []),
    ("non_interactive", ".R", ['readline("press enter")'], ['# readline("press enter")']),
    # Python
    ("output_dir_creation", ".py", ["df.to_csv('out/a.csv')"], ['os.makedirs("out", exist_ok=True)', "df.to_csv('out/a.csv')"]),
    ("output_dir_creation", ".py", ["df.to_csv('out/a.csv')"], ['Path("out/figs").mkdir(parents=True, exist_ok=True)', "df.to_csv('out/a.csv')"]),
    ("encoding", ".py", ['df = pd.read_csv("a.csv")'], ['df = pd.read_csv("a.csv", encoding="latin-1")']),
    ("encoding", ".py", ['f = open("a.csv", "r")'], ['f = open("a.csv", "r", encoding="utf-8")']),
    ("non_interactive", ".py", ['input("press enter")'], []),
    ("non_interactive", ".py", ["plt.show()"], ["# plt.show()"]),
    # Stata
    ("output_dir_creation", ".do", ["save out/a.dta"], ['cap mkdir "out"', "save out/a.dta"]),
    ("non_interactive", ".do", ["pause"], []),
    # Rmd / Qmd
    ("output_dir_creation", ".Rmd", ["```{r}", "x <- 1", "```"], ["```{r}", 'dir.create("out")', "x <- 1", "```"]),
])
def test_technical_adaptations_accepted(category, suffix, old, new):
    start = 2 if suffix == ".Rmd" else 1
    expected = old[1:2] if suffix == ".Rmd" else old
    replacement = new[1:3] if suffix == ".Rmd" else new
    verify_mechanical(category, "\n".join(old) + "\n", ed(expected, replacement, start=start), suffix)


@pytest.mark.parametrize("category,suffix,old,new", [
    ("output_dir_creation", ".R", ["x <- 1"], ['dir.create(system("evil"))', "x <- 1"]),
    ("output_dir_creation", ".R", ["x <- 1"], ['dir.create("../outside")', "x <- 1"]),
    ("output_dir_creation", ".py", ["x = 1"], ['os.makedirs("/tmp/evil", exist_ok=True)', "x = 1"]),
    ("output_dir_creation", ".py", ["x = 1"], ['os.makedirs("out"); x = 2', "x = 1"]),
    ("encoding", ".R", ['d <- read.csv("a.csv")'], ['d <- read.csv("a.csv", fileEncoding = "utf-7")']),
    ("encoding", ".py", ['f = open("out.txt", "w")'], ['f = open("out.txt", "w", encoding="utf-8")']),
    ("encoding", ".py", ['d = pd.read_csv("a.csv")'], ['d = pd.read_csv("b.csv", encoding="utf-8")']),
    ("non_interactive", ".R", ["ans <- readline('y/n')"], []),
    ("non_interactive", ".py", ["ans = input('y/n')"], []),
    ("non_interactive", ".py", ['input(open("marker", "w"))'], []),
    ("non_interactive", ".py", ['input("x")'], ["x = 1"]),
    ("output_dir_creation", ".R", ["x <- 1"], ['os.makedirs("out", exist_ok=True)', "x <- 1"]),
    ("encoding", ".py", ['df = pd.read_csv("a.csv")'], ['df = pd.read_csv("a.csv", fileEncoding="latin1")']),
    ("output_dir_creation", ".Rmd", ["Prose line", "```{r}", "x <- 1", "```"], ['dir.create("out")', "Prose line", "```{r}", "x <- 1", "```"]),
])
def test_unsafe_edits_rejected(category, suffix, old, new):
    with pytest.raises(NotMechanical):
        verify_mechanical(category, "\n".join(old) + "\n", ed(old[:1], new[:2] if len(new) > len(old) else new[:1]), suffix)


def test_path_changes_r_python_stata():
    assert [(c.old, c.new, c.kind) for c in path_changes('d <- read.csv("C:/a/x.csv")\n', ed(['d <- read.csv("C:/a/x.csv")'], ['d <- read.csv("data/x.csv")']), ".R").paths] == [("C:/a/x.csv", "data/x.csv", "file")]
    assert [(c.old, c.new, c.kind) for c in path_changes("df = pd.read_csv('/abs/x.csv')\n", ed(["df = pd.read_csv('/abs/x.csv')"], ["df = pd.read_csv('data/x.csv')"]), ".py").paths] == [("/abs/x.csv", "data/x.csv", "file")]
    assert [(c.old, c.new, c.kind) for c in path_changes('quietly use "C:/a/x.dta", clear\n', ed(['quietly use "C:/a/x.dta", clear'], ['quietly use "x.dta", clear']), ".do").paths] == [("C:/a/x.dta", "x.dta", "file")]
    cd = 'cap noi: cd "C:/a/data"'
    changed = path_changes(cd, ed([cd], ['cap noi: cd "data"']), ".do")
    assert changed.dir_changes == 1 and changed.paths[0].kind == "dir"
    with pytest.raises(NotMechanical):
        path_changes('f = open("out.txt", "w")\n', ed(['f = open("out.txt", "w")'], ['f = open("other.txt", "w")']), ".py")
    with pytest.raises(NotMechanical):
        verify_mechanical("output_dir_creation", "```{bash}\necho hi\n```\n", ed(["echo hi"], ['dir.create("out")', "echo hi"], start=2), ".Rmd")


def test_parent_directory_must_resolve_inside_the_author_workspace():
    for path in ("../plots", "../../plots"):
        edits = ed(["x <- 1"], [f'dir.create("{path}")', "x <- 1"])
        verify_mechanical("output_dir_creation", "x <- 1\n", edits, ".R", "src/code")
        with pytest.raises(NotMechanical):
            verify_mechanical("output_dir_creation", "x <- 1\n", edits, ".R", ".")
    with pytest.raises(NotMechanical):
        verify_mechanical("output_dir_creation", "x <- 1\n", edits, ".R", "code")


@pytest.mark.parametrize("suffix,change,create", [
    (".R", 'setwd("..")', 'dir.create("../plots")'),
    (".py", 'os.chdir("..")', 'os.mkdir("../plots")'),
    (".do", "cd ..", 'mkdir "../plots"'),
    (".R", 'withr::with_dir("..", x)', 'dir.create("../plots")'),
    (".R", 'withr::local_dir("..")', 'dir.create("../plots")'),
    *((".do", prefix + " cd ..", 'mkdir "../plots"') for prefix in
      ("quietly", "qui", "capture", "cap noisily", "noisily", "cap: noi:", "qui:cap noi", "capt nois quiet")),
])
def test_parent_directory_is_not_safe_after_changing_directory(suffix, change, create):
    edits = ed(["x"], [create, "x"], start=2)
    with pytest.raises(NotMechanical):
        verify_mechanical("output_dir_creation", change + "\nx\n", edits, suffix, "code")
    comment = "*" if suffix == ".do" else "#"
    verify_mechanical("output_dir_creation", comment + change + "\nx\n", edits, suffix, "code")

    read = {".R": 'd <- read.csv("x.csv")', ".do": 'use "x.csv"', ".py": 'd = open("x.csv")'}[suffix]
    paths = path_changes(change + "\n" + read, ed([read], [read.replace("x.csv", "data/x.csv")], start=2), suffix)
    assert paths.dir_changes == 1 and paths.paths[0].kind == "file"
