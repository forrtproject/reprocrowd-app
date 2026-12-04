"""Stand-in for docling: fake_docling.py --to json --output OUTDIR INPUT → OUTDIR/<stem>.json (the fixture)."""
import shutil
import sys
from pathlib import Path

args = sys.argv[1:]
out, inp = Path(args[args.index("--output") + 1]), Path(args[-1])
if "--pretend-old" in args and "--fail-on" in args:  # a Docling older than 2.142 (typer's error box)
    sys.exit("Usage: docling [OPTIONS] source\n+- Error -------------------------+\n| No such option: --fail-on       |\n+---------------------------------+")
if "broken" in inp.name:
    sys.exit("docling: cannot read input")
shutil.copy(Path(__file__).parent / "fixtures" / "paper.docling.json", out / f"{inp.stem}.json")
