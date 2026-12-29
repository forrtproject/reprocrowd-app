"""Minimal stdlib-only subprocess worker for evaluating log regexes under a deadline.

Invoked as ``python -I -m reprocrowd._regex_worker`` so startup avoids importing
heavy dependencies (pydantic, lxml, etc.) while preserving full ReDoS process isolation.
"""
from __future__ import annotations

import json
import re
import sys
from typing import Any

_MISSING = object()


def _anchored_line_regex(pattern: str) -> str:
    body = re.sub(r"^(?:\(\?[aiLmsux]+(?:-[imsux]+)?\))+", "", pattern)
    backslashes = len(body[:-1]) - len(body[:-1].rstrip("\\"))
    anchored_end = (body.endswith("$") and backslashes % 2 == 0) or (body.endswith(("Z", "z")) and backslashes % 2 == 1)
    if len(pattern) > 4096 or not body.startswith(("^", r"\A")) or not anchored_end:
        raise ValueError("a log regex must be anchored at both ends (^…$)")
    return pattern


def _eval_one(selector: Any, lines: list[str], anchor_cache: dict[str, list[int]]) -> dict[str, Any]:
    if not isinstance(selector, dict):
        return {"error_code": "invalid_selector", "error_detail": "An extraction selector must be an object."}
    pattern = selector.get("pattern") if "pattern" in selector else selector.get("regex")
    if not isinstance(pattern, str):
        return {"error_code": "invalid_selector", "error_detail": "a log regex requires a string pattern"}
    try:
        _anchored_line_regex(pattern)
        compiled = re.compile(pattern)
    except (ValueError, re.error) as error:
        return {"error_code": "invalid_selector", "error_detail": str(error)}
    if "value" not in compiled.groupindex and compiled.groups != 1:
        return {"error_code": "invalid_selector", "error_detail": "a log regex must have one capture group or a group named 'value'"}
    group: str | int = "value" if "value" in compiled.groupindex else 1

    after = selector.get("after")
    within_lines = selector.get("within_lines")
    if within_lines is not None:
        if after is None:
            return {"error_code": "invalid_selector", "error_detail": "within_lines needs an after anchor"}
        if type(within_lines) is not int or within_lines < 1:
            return {"error_code": "invalid_selector", "error_detail": "within_lines must be a positive integer"}

    start, end = 0, len(lines)
    if after is not None:
        if not isinstance(after, dict) or not isinstance(after.get("pattern"), str):
            return {"error_code": "invalid_selector", "error_detail": "after anchor must have a string pattern"}
        occurrence = after.get("occurrence")
        if occurrence is not None and (type(occurrence) is not int or occurrence < 1):
            return {"error_code": "invalid_selector", "error_detail": "anchor occurrence must be a positive integer"}
        anchor_pat = after["pattern"]
        if anchor_pat not in anchor_cache:
            try:
                _anchored_line_regex(anchor_pat)
                anchor = re.compile(anchor_pat)
            except (ValueError, re.error) as error:
                return {"error_code": "invalid_selector", "error_detail": str(error)}
            anchor_cache[anchor_pat] = [i for i, line in enumerate(lines) if anchor.fullmatch(line)]
        hits = anchor_cache[anchor_pat]
        if not hits:
            return {"error_code": "missing_match", "error_detail": "The anchor regex matched no line."}
        if occurrence is None and len(hits) > 1:
            return {"error_code": "ambiguous_match", "error_detail": f"The anchor regex matched {len(hits)} lines; give its occurrence."}
        occ = occurrence or 1
        if occ > len(hits):
            return {"error_code": "missing_match", "error_detail": f"The anchor regex matched only {len(hits)} lines."}
        start = hits[occ - 1] + 1
        if within_lines is not None:
            end = min(end, start + within_lines)

    token: Any = _MISSING
    for line in lines[start:end]:
        match = compiled.fullmatch(line)
        if match and match[group] is not None:
            if token is not _MISSING:
                return {"error_code": "ambiguous_match", "error_detail": "The log regex matched more than one line."}
            token = match[group]
            if after is not None:
                break  # the first match after the anchor
    if token is _MISSING or token is None:
        return {
            "error_code": "missing_match",
            "error_detail": "The log regex did not capture a value." if after is None
            else "No line after the anchor matched the log regex.",
        }
    return {"raw_token": token}


def evaluate_batch(specs: list[Any], log: str) -> dict[str, list[dict[str, Any]]]:
    lines = log.splitlines()
    anchor_cache: dict[str, list[int]] = {}
    return {"results": [_eval_one(spec, lines, anchor_cache) for spec in specs]}


def main() -> None:
    payload = json.load(sys.stdin)
    json.dump(evaluate_batch(payload["specs"], payload["log"]), sys.stdout)


if __name__ == "__main__":
    main()
