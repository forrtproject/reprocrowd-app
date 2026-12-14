"""Capture CLI completion for the fixed Quarto and Jupyter command lines."""
import subprocess
import sys
from pathlib import Path


if __name__ == "__main__":
    nonce, sentinel, *argv = sys.argv[1:]
    status = subprocess.run(argv, check=False).returncode
    if status != 0:
        sys.exit(status if status > 0 else 128 - status)
    Path(sentinel).write_text(nonce, encoding="ascii")
