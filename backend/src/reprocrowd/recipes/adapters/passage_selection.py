"""What each extraction leaves out: one item per passage, with the extraction it is for in ``task``."""
from __future__ import annotations

import re
from typing import Any

from . import Converted

TASKS = ("targets", "actions")


def convert(answer: Any) -> Converted:
    if not isinstance(answer, dict) or not all(isinstance(answer.get(t), list) for t in TASKS):
        raise ValueError("expected an object with a 'targets' and an 'actions' list")
    items = []
    for task in TASKS:
        for item in answer[task]:
            if not (isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("reason"), str)):
                raise ValueError(f"{task}: expected objects with an 'id' and a 'reason'")
            items.append({"task": task, "id": re.sub(r"^\[(.*)\]$", r"\1", item["id"].strip()), "reason": item["reason"].strip()})
    return Converted(items)
