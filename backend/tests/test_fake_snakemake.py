"""The offline Snakemake stand-in keeps Snakemake's rules for what it covers: shell() in run: blocks, directory() outputs."""
import subprocess
import sys

import pytest

import fake_snakemake


def snakemake(folder, text: str) -> subprocess.CompletedProcess:
    (folder / "Snakefile").write_text(text, encoding="utf-8")
    return subprocess.run([*fake_snakemake.argv(), "--cores", "1", "-d", str(folder)], capture_output=True, text=True, timeout=60)


@pytest.mark.skipif(sys.platform == "win32", reason="the command is for a POSIX shell")
def test_shell_in_a_run_block_fills_in_the_rule_names_and_fails_the_rule_on_error(tmp_path):
    (tmp_path / "in.txt").write_text("data\n")
    done = snakemake(tmp_path, '''COPY = "cp"

rule all:
    input: "in.txt"
    output: dest="out/copy.txt"
    run:
        shell("{COPY} {input} {output.dest}")
''')
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "out/copy.txt").read_text() == "data\n"
    failed = snakemake(tmp_path, '''rule all:
    output: "out/partial.txt"
    run:
        shell("echo part > {output}; exit 3")
''')
    assert failed.returncode == 1 and "exited with status 3" in failed.stderr
    assert not (tmp_path / "out/partial.txt").exists()


def test_a_directory_output_is_the_rule_s_to_make(tmp_path):
    missing = snakemake(tmp_path, '''rule all:
    output: directory("out/figures")
    run:
        pass
''')
    assert missing.returncode == 1 and "did not make its output: out/figures" in missing.stderr
    assert (tmp_path / "out").is_dir() and not (tmp_path / "out/figures").exists()
    made = snakemake(tmp_path, '''from pathlib import Path

rule all:
    output: directory("out/figures")
    run:
        Path(output[0]).mkdir()
        (Path(output[0]) / "a.txt").write_text("a")
''')
    assert made.returncode == 0, made.stderr
    assert (tmp_path / "out/figures/a.txt").is_file()


def test_a_failed_rule_removes_the_directories_it_made_and_no_others(tmp_path):
    failing = '''from pathlib import Path

rule all:
    output: directory("{folder}")
    run:
        Path(output[0]).mkdir(exist_ok=True)
        (Path(output[0]) / "half.txt").write_text("half")
        raise RuntimeError("stopped")
'''
    failed = snakemake(tmp_path, failing.replace("{folder}", "out/new"))
    assert failed.returncode == 1 and "Error in rule all" in failed.stderr
    assert not (tmp_path / "out/new").exists()
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept/earlier.txt").write_text("earlier")
    failed = snakemake(tmp_path, failing.replace("{folder}", "kept"))
    assert failed.returncode == 1 and (tmp_path / "kept/earlier.txt").read_text() == "earlier"
