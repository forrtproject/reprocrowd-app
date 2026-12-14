"""Run an author script inside the caller's isolated Python process."""
import json
import os
import runpy
import sys
from pathlib import Path


def main() -> None:
    script, working_dir, nonce, sentinel, *library_paths = sys.argv[1:]
    script = Path(script).resolve()
    sentinel = Path(sentinel).resolve()
    os.chdir(working_dir)
    sys.argv[:] = [str(script), *json.loads(os.environ.pop("RC_PYTHON_ARGS", "[]"))]
    # Restore script-relative imports and explicit libraries without loading .pth files.
    sys.path[:0] = [str(script.parent), *json.loads(os.environ.pop("RC_PYTHON_LIBS", "[]"))]
    sys.path.extend(library_paths)
    try:
        runpy.run_path(str(script), run_name="__main__")
    except SystemExit as error:
        if error.code not in (0, None):
            raise
    sentinel.write_text(nonce, encoding="ascii")


if __name__ == "__main__":
    main()
