import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from reprocrowd import sandbox
from reprocrowd.drivers import build_driver, check_completion, check_pandoc, driver_path, find_stata_cli

NONCE = "unique-test-nonce"


@pytest.fixture
def rscript():
    if not (runtime := shutil.which("Rscript")):
        pytest.skip("Rscript is required")
    return [runtime]


@pytest.mark.parametrize("fail", [False, True])
def test_r_driver(rscript, tmp_path, fail):
    script = tmp_path / "analysis with spaces.R"
    script.write_text('stop("boom")' if fail else 'writeLines("ok", "analysis.txt")\nx <- 21 * 2\nx\n')
    sentinel = tmp_path / "completion"
    driver = build_driver("r_script", script, working_dir=tmp_path, nonce=NONCE,
                          sentinel_path=sentinel, runtime=rscript)
    result = subprocess.run(driver.argv, cwd=driver.cwd, env=dict(os.environ, **driver.env), capture_output=True, text=True, timeout=15)
    assert check_completion(driver, result.returncode).ok is not fail, result.stderr
    assert sentinel.exists() is not fail
    if not fail:
        assert sentinel.read_text().strip() == NONCE
        assert "[1] 42" in result.stdout


def test_r_driver_hides_nonce_from_command_args(rscript, tmp_path):
    script = tmp_path / "args.R"
    script.write_text('cat(paste(commandArgs(trailingOnly = TRUE), collapse=","))')
    driver = build_driver("r_script", script, working_dir=tmp_path, nonce=NONCE,
                          sentinel_path=tmp_path / "completion", runtime=rscript)
    assert NONCE not in driver.argv
    result = subprocess.run(driver.argv, cwd=driver.cwd, env=dict(os.environ, **driver.env), capture_output=True, text=True, timeout=15)
    assert check_completion(driver, result.returncode).ok, result.stderr
    assert result.stdout == ""


def test_stata_log_parser_handles_comments_and_long_lines(tmp_path):
    from reprocrowd.drivers.stata import check_stata_completion

    log = tmp_path / "run.log"
    marker = f"__REPROCROWD_STATA_COMPLETE__ {NONCE}\n"
    log.write_text(". * Note: subjects not licensed to drive are excluded\n" + marker)
    assert check_stata_completion(0, log, NONCE, True) == (None, None)

    # A 64 KiB line followed by r(198); must not trigger a false terminal error on chunk split.
    log.write_text(marker + ("x" * 65536) + "r(198);\n")
    assert check_stata_completion(0, log, NONCE, True) == (None, None)

    # Genuine license failure without clean completion is still reported.
    log.write_text("Stata license file not found\n")
    assert check_stata_completion(1, log, NONCE, False)[0] == "stata_license_failure"


def test_rmarkdown_driver_in_live_sandbox(rscript, tmp_path):
    fail = False
    if not check_pandoc():
        pytest.skip("Pandoc is required")
    deps = subprocess.run(
        [*rscript, "--vanilla", "-e",
         'stopifnot(requireNamespace("rmarkdown", quietly=TRUE)); cat(.libPaths(), sep="\\n")'],
        capture_output=True, text=True, timeout=10,
    )
    if deps.returncode:
        pytest.skip("rmarkdown is required")
    script = tmp_path / "analysis with spaces.Rmd"
    script.write_text(
        "---\ntitle: Driver test\noutput: html_document\n---\n\n"
        "\x60\x60\x60{r setup}\nknitr::opts_chunk$set(error = TRUE)\n\x60\x60\x60\n\n"
        "\x60\x60\x60{r analysis, error=TRUE}\n" + ('stop("boom")' if fail else "print(42)") + "\n\x60\x60\x60\n"
    )
    driver = build_driver("r_markdown", script, working_dir=tmp_path, nonce=NONCE,
                          sentinel_path=tmp_path / "completion", runtime=rscript)
    env = dict(os.environ, **driver.env, HOME=str(tmp_path), TMPDIR=str(tmp_path),
               R_LIBS=os.pathsep.join(deps.stdout.splitlines()))
    argv = driver.argv
    if sys.platform == "darwin":
        argv, isolation = sandbox.wrap_command(
            argv, scratch=tmp_path, read_allow=[*driver.read_allow, *map(Path, deps.stdout.splitlines())],
            read_deny=[],
        )
        assert isolation["confined"]
    result = subprocess.run(argv, cwd=driver.cwd, env=env, capture_output=True, text=True, timeout=25)
    assert check_completion(driver, result.returncode).ok is not fail, result.stderr
    assert driver.sentinel_path.exists() is not fail
    if fail:
        assert "boom" in result.stderr
    else:
        assert list(tmp_path.glob("*.html"))


def test_python_driver(tmp_path):
    fail = False
    script = tmp_path / "analysis with spaces.py"
    (tmp_path / "helper.py").write_text("value = 42")
    script.write_text('raise RuntimeError("boom")' if fail else "from helper import value\nassert value == 42")
    driver = build_driver("python_script", script, working_dir=tmp_path, nonce=NONCE,
                          sentinel_path=tmp_path / "completion", runtime=[sys.executable])
    assert driver.argv[1:3] == ["-I", "-u"]
    assert driver.read_allow == [driver_path("run_py.py")]
    result = subprocess.run(driver.argv, cwd=driver.cwd, capture_output=True, text=True, timeout=10)
    assert check_completion(driver, result.returncode).ok is not fail, result.stderr
    assert driver.sentinel_path.exists() is not fail


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("ok", None), ("terminal", "stata_return_code"),
        ("license", "stata_license_failure"), ("missing", "missing_sentinel"),
    ],
)
def test_stata_fake_executable_and_completion(tmp_path, case, error):
    work = tmp_path / "workspace with spaces"
    work.mkdir()
    script = work / "author script.do"
    script.write_text("display 42\n")
    fake = tmp_path / "fake-stata.py"
    fake.write_text("""
import os
import sys
from pathlib import Path
batch, do, wrapper = sys.argv[1:]
assert batch in ('-b', '/e') and do == 'do'
assert 'capture noisily do' in Path(wrapper).read_text()
assert Path(os.environ['RC_STATA_TARGET']).name == 'author script.do'
assert 'author script.do' not in Path(wrapper).read_text()
case = os.environ['FAKE_STATA_CASE']
nonce = os.environ['RC_STATA_NONCE']
marker = f'__REPROCROWD_STATA_COMPLETE__ {nonce}\\n'
log = {
    'ok': marker, 'terminal': marker + 'r(198);\\n', 'capture': 'r(198);\\n' + marker,
    'license': marker + 'Stata license file not found\\n', 'truncated': marker.rstrip(),
    'missing': marker, 'nonzero': marker,
}[case]
Path(wrapper).with_suffix('.log').write_text(log)
if case != 'missing':
    Path(os.environ['RC_STATA_SENTINEL']).write_text(nonce + '\\n')
sys.exit(1 if case == 'nonzero' else 0)
""")
    driver = build_driver("stata_do", script, working_dir=work, nonce=NONCE,
                          sentinel_path=work / "status file", runtime=[sys.executable, str(fake)])
    result = subprocess.run(driver.argv, cwd=driver.cwd, env=dict(os.environ, **driver.env, FAKE_STATA_CASE=case),
                            capture_output=True, text=True, timeout=10)
    completion = check_completion(driver, result.returncode)
    assert completion.ok == (error is None)
    assert completion.error_code == error, result.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS names are case-sensitive for CLI discovery")
def test_stata_discovery_rejects_gui_alias(tmp_path, monkeypatch):
    gui = tmp_path / "StataMP"
    gui.touch()
    gui.chmod(0o700)
    (tmp_path / "stata-mp").symlink_to(gui)
    console = tmp_path / "stata-se"
    console.touch()
    console.chmod(0o700)
    monkeypatch.setattr(shutil, "which", lambda n: str(tmp_path / n) if (tmp_path / n).exists() else None)
    assert find_stata_cli() == [str(console)]
