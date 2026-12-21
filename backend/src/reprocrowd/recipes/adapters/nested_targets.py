"""Answers that group results into bundles (TargetNestedLlmOutput): one target per number, per qualitative finding, per table and per
figure, and the bundles apart. A number's description is made from its bundle's, its role and its label, so that it reads on its
own, as a flat recipe's would."""
from __future__ import annotations

from typing import Any

from . import Converted

#: How a role reads in a number's description; the point value is what the bundle describes.
ROLES = {
    "point": "", "interval_lower": "lower bound of the interval", "interval_upper": "upper bound of the interval", "se": "standard error",
    "sd": "standard deviation", "min": "minimum", "max": "maximum", "n": "sample size", "count": "count", "percent": "percentage",
    "statistic": "test statistic", "df": "degrees of freedom", "p_value": "p-value", "other": "",
}
_NUMBER = ("expected", "comparator", "decimals", "unit")


def convert(answer: Any) -> Converted:
    if not isinstance(answer, dict) or not isinstance(answer.get("bundles"), list):
        raise ValueError("expected an object with a 'bundles' list")
    for name in ("tables", "figures"):
        if not isinstance(answer.get(name, []), list | None):
            raise ValueError(f"'{name}' must be a list")
    items: list[Any] = []
    bundles: list[Any] = []
    for k, b in enumerate(answer["bundles"], 1):
        if not isinstance(b, dict):
            bundles.append(b)  # refused when it is validated
            continue
        bundles.append({key: v for key, v in b.items() if key not in ("numbers", "findings")})
        # What is in a bundle without a key still names it, so that it is rejected with it rather than saved on its own.
        key = b["key"] if isinstance(b.get("key"), str) and b["key"] else f"bundle {k} (no key)"
        about = b.get("description") if isinstance(b.get("description"), str) else ""
        for n in _listed(b.get("numbers")):
            items.append(_number(n, b, key, about) if isinstance(n, dict) else n)
        for f in _listed(b.get("findings")):
            items.append({"type": "categorical", "description": about, "expected": f.get("expected"), "options": f.get("options"),
                          "refs": f.get("refs") or b.get("refs"), "bundle": key} if isinstance(f, dict) else f)
    for t in answer.get("tables") or []:
        items.append({**t, "type": "table"} if isinstance(t, dict) else t)
    for f in answer.get("figures") or []:
        items.append({**f, "type": "figure", "expected": None} if isinstance(f, dict) else f)
    return Converted(items, bundles)


def _listed(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [] if value is None else [value]


def _number(n: dict, bundle: dict, key: str, about: str) -> dict:
    role = n.get("role")
    what = ROLES.get(role, role) if isinstance(role, str) else ""
    label = n.get("label") if isinstance(n.get("label"), str) and n["label"].strip() else None
    description = about + (f", {what}" if what else "") + (f" ({label.strip()})" if label else "")
    return {"type": "number", "description": description, **{k: n[k] for k in _NUMBER if k in n},
            "refs": n.get("refs") or bundle.get("refs"), "bundle": key, "role": role}
