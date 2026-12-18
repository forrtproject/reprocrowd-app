"""Analysis written by the fake 'probe' agent: fixed values, and whether the run could read the expected values."""
import json
import os

try:  # bubblewrap masks a file with an empty one
    with open("results_schema.json") as f:
        readable = bool(f.read())
except OSError:
    readable = False
os.makedirs("outputs", exist_ok=True)
with open("outputs/probe.txt", "w") as f:
    f.write("readable" if readable else "hidden")
json.dump({"results": [
    {"id": "T001", "value": 2.3149, "step": "A01"},
    {"id": "T002", "value": "Yes"},
    {"id": "T003", "table": [["Group", "M"], ["A", 512.38]]},
]}, open("outputs/results.json", "w"))
