import os
from pathlib import Path

from conformance.runner import run_conformance, write_report


def test_fake_transports_conform():
    result = run_conformance()
    if output := os.getenv("REPROCROWD_CONFORMANCE_DIR"):
        write_report(result, Path(output))
    assert result["passed"], [row for row in result["cases"] if not row["passed"]]
