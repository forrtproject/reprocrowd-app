"""Printed numbers and reported-precision comparisons. Pure; no filesystem or provider code.

Expected tokens and reproduced values are both read as decimals: a JSON float is taken
as its shortest round-trip text (2.675, not its binary approximation 2.67499...).
At the printed precision a value matches if rounding it half-up or half-down gives the
printed number, so exact ties match either neighbour (2.675 -> 2.67 or 2.68). A value a few
units of the last printed digit away is partial; relative error decides nothing.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from typing import Any

from pydantic_core import PydanticCustomError


@dataclass(frozen=True)
class Printed:
    token: str
    value: Decimal
    quantum: int
    comparator: str | None = None


def parse_printed(raw: Any, comparator: str | None = None) -> Printed:
    if isinstance(raw, bool) or raw is None:
        raise ValueError("not a finite printed number")
    text = repr(raw) if isinstance(raw, float) else str(raw).strip()
    text = re.sub(r"[−–—]", "-", text)
    if re.search(r",\s", text):  # "1, 234" is a pair (degrees of freedom, an interval), never 1234
        raise ValueError(f"not a printed number (a comma followed by a space): {raw!r}")
    text = re.sub(r"[\s%*†‡§‖¶#ᵃ-ᶻ]", "", text)
    op = re.match(r"^(<=|>=|[<>=~≤≥≈])", text)
    found = op.group() if op else None
    found = {"≤": "<=", "≥": ">=", "≈": "~"}.get(found, found)
    if found and comparator and found != comparator:
        raise PydanticCustomError("target_contradiction", "printed and explicit comparators differ")
    if op:
        text = text[op.end():]
    # Only well-formed thousands grouping; a decimal comma ("0,512", "1,5") must never become an integer.
    if "," in text:
        if not re.fullmatch(r"[-+]?[1-9]\d{0,2}(?:,\d{3})+(?:\.\d*)?(?:[eE][-+]?\d+)?", text):
            raise ValueError(f"not a printed number (decimal comma or malformed thousands grouping): {raw!r}")
        text = text.replace(",", "")
    if not re.fullmatch(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", text):
        raise ValueError(f"not a printed number: {raw!r}")
    try:
        value = Decimal(text)
    except InvalidOperation as error:
        raise ValueError("not a representable printed number") from error
    if not value.is_finite() or not math.isfinite(float(value)) or (value != 0 and float(value) == 0):
        raise ValueError("not a finite representable number")
    return Printed(text, value, int(value.as_tuple().exponent), found or comparator)


def normalize_number(data: dict[str, Any]) -> dict[str, Any]:
    data = dict(data)
    printed, expected = data.get("printed"), data.get("expected")
    if data.get("type") != "number":
        if printed is not None:
            raise PydanticCustomError("target_contradiction", "printed is only valid for number targets")
        return data
    if printed is None and not isinstance(expected, str):
        if data.get("comparator") == "=":
            data["comparator"] = None
        return data  # legacy numeric values: precision may already have been lost
    parsed = parse_printed(printed if printed is not None else expected, data.get("comparator"))
    comparator = parsed.comparator
    if printed is not None and expected is not None:
        # An operator can be attached to either token. Reconcile both with the explicit field.
        supplied = parse_printed(expected, comparator)
        comparator = supplied.comparator
        # Numeric expected is a derived float in saved packages; compare its float
        # projection so a long printed decimal can be loaded without losing its token.
        differs = supplied.value != parsed.value if isinstance(expected, str) else float(supplied.value) != float(parsed.value)
        if differs:
            raise PydanticCustomError("target_contradiction", "printed and expected values differ")
        if isinstance(expected, str) and supplied.quantum != parsed.quantum:
            raise PydanticCustomError("target_contradiction", "printed and expected precision differ")
    decimals = -parsed.quantum if parsed.quantum <= 0 else None
    if data.get("decimals") is not None and data["decimals"] != decimals:
        raise PydanticCustomError("target_contradiction", "decimals contradict the printed precision")
    # Either input can carry the unit. Once normalized, neither numeric field retains the sign.
    unit = data.get("unit")
    if unit is None or (isinstance(unit, str) and not unit.strip()):
        if any(isinstance(token, str) and "%" in token for token in (expected, printed)):
            data["unit"] = "%"
    data.update(printed=parsed.token, expected=float(parsed.value), decimals=decimals,
                comparator=None if comparator == "=" else comparator)
    return data


def approximate_quantum(token: str, comparator: str | None, exponent: int) -> int:
    """An approximate integer ending in zero (``~80``) is read to the nearest 10, not the nearest unit.

    Applies only to ``~`` with a units-place token: ``~100`` is also read to the nearest 10, ``~0`` and
    decimals such as ``~2.60`` keep their printed precision."""
    if comparator == "~" and exponent == 0:
        try:
            value = Decimal(token.replace(",", ""))
        except InvalidOperation:
            return exponent
        if value != 0 and value.as_tuple().digits[-1] == 0:  # also "~80e0"; no modulo, which a large value would overflow
            return 1
    return exponent


def quantum(value: Any) -> int:
    return parse_printed(value).quantum


def reproduced_decimal(value: Any) -> Decimal:
    if isinstance(value, bool):
        raise ValueError("boolean is not a reproduced number")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite result")
        return Decimal(repr(value))  # the decimal the analysis wrote, not its binary approximation
    parsed = parse_printed(value)
    if parsed.comparator not in (None, "="):
        raise ValueError("a bound or approximation is not a measured value")
    return parsed.value


def implies_bound(expected: Printed, observed: Printed) -> bool:
    """Every value allowed by the output must satisfy the paper, including at the endpoint."""
    paper, code = expected.comparator, observed.comparator
    if paper not in {"<", "<=", ">", ">="} or code not in {"<", "<=", ">", ">="} or paper[0] != code[0]:
        return False
    if observed.value == expected.value:
        return paper == code or paper.endswith("=")
    return observed.value < expected.value if paper[0] == "<" else observed.value > expected.value


def round_to(value: Decimal, exponent: int, rounding: str = ROUND_HALF_EVEN) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = max(50, len(value.as_tuple().digits) + abs(exponent) + abs(value.adjusted()) + 10)
        return value.quantize(Decimal(1).scaleb(exponent), rounding=rounding)


def rounded_both(value: Decimal, exponent: int) -> tuple[Decimal, Decimal]:
    """The value rounded at a tie towards and away from zero; equal unless it is an exact tie."""
    return round_to(value, exponent, ROUND_HALF_DOWN), round_to(value, exponent, ROUND_HALF_UP)


@dataclass(frozen=True)
class Difference:
    """How far an output is from the printed value. None: not defined."""

    absolute: Decimal
    #: Units of the last digit compared, between the two rounded values.
    units: int
    #: In % of the printed value. Infinite for a nonzero output where the paper prints 0. Shown and sorted by, never decisive.
    relative: float


def difference(expected: Decimal, reproduced: Decimal, exponent: int) -> Difference:
    """At a rounding tie, the smaller number of units counts."""
    pairs = [(r, e) for r in rounded_both(reproduced, exponent) for e in rounded_both(expected, exponent)]
    with localcontext() as ctx:
        ctx.prec = max(_exact_digits(x, exponent) for x in (expected, reproduced)) * 2
        absolute = abs(reproduced - expected)
        units = min(int(abs(r - e).scaleb(-exponent)) for r, e in pairs)
        relative = float(absolute / abs(expected) * 100) if expected else (0.0 if not reproduced else math.inf)
    return Difference(absolute, units, relative)


def has_decimals(token: str) -> bool:
    """Whether a number is printed with decimals; in scientific notation, whether its mantissa is (1.2e3, not 12e2)."""
    return bool(re.search(r"\.\d", token))


def unit_limits(expected: Decimal, exponent: int, rounding_match: bool, partial_units: int) -> tuple[int, int]:
    """How many units off still count as a rounding match, and as partial. With one significant digit (0.05, 5) the last digit is
    also the leading one, and a printed zero (0.00) has none, so there only the neighbouring value counts as either."""
    digits = min(len(str(abs(int(e.scaleb(-exponent))))) for e in rounded_both(expected, exponent))
    return int(rounding_match), partial_units if digits > 1 else min(partial_units, 1)


def compare_num(expected: Decimal, reproduced: Decimal, comparator: str, exponent: int, rounding_match: bool, partial_units: int) -> tuple[str, Difference]:
    """``match``: the same value after rounding both at ``exponent``. ``rounding_match`` (one unit off; the caller says
    whether it counts, see ``has_decimals``) and ``partial``: ``=`` and ``~`` only, as far off as ``unit_limits`` allows, same sign. ``deviation``: anything else. A bound holds or it doesn't."""
    rounded, wanted = set(rounded_both(reproduced, exponent)), set(rounded_both(expected, exponent))
    diff = difference(expected, reproduced, exponent)
    # Either tie direction is accepted; strict bounds compare unrounded values.
    matches = {"<": reproduced < expected, ">": reproduced > expected,
               "<=": min(rounded) <= max(wanted), ">=": max(rounded) >= min(wanted)}.get(comparator, bool(rounded & wanted))
    if matches:
        return "match", diff
    if comparator in ("=", "~") and expected * reproduced >= 0:
        rounding, partial = unit_limits(expected, exponent, rounding_match, partial_units)
        if diff.units <= rounding:
            return "rounding_match", diff
        if diff.units <= partial:
            return "partial", diff
    return "deviation", diff


_PRECISE = 200  # interval arithmetic: exact for any printed or derived decimal of ordinary size


def _exact_digits(value: Decimal, exponent: int) -> int:
    """A context precision that keeps value ± half a unit at ``exponent`` exact, however long or large the value."""
    return max(_PRECISE, len(value.as_tuple().digits) + abs(value.adjusted()) + abs(exponent) + 10)


def printed_interval(value: Decimal, exponent: int) -> tuple[Decimal, Decimal]:
    """Every value a number printed at ``exponent`` may stand for: ±half a unit of its last digit, ties included."""
    with localcontext() as ctx:
        ctx.prec = _exact_digits(value, exponent)
        half = Decimal(5).scaleb(exponent - 1)
        return value - half, value + half


def accepted_range(expected: Decimal, comparator: str, exponent: int) -> tuple[Decimal, Decimal, bool, bool]:
    """The values ``compare_num`` matches with the printed value, as (low, high, low open, high open); ends may be infinite."""
    inf = Decimal("Infinity")
    if comparator == "<":
        return -inf, expected, True, True
    if comparator == ">":
        return expected, inf, True, True
    wanted = rounded_both(expected, exponent)
    with localcontext() as ctx:
        ctx.prec = max(_exact_digits(w, exponent) for w in wanted)
        half = Decimal(5).scaleb(exponent - 1)
        low, high = min(wanted) - half, max(wanted) + half  # a tie rounds either way, so both ends are accepted
    if comparator == "<=":
        return -inf, high, True, False
    if comparator == ">=":
        return low, inf, False, True
    return low, high, False, False


def decide_interval(expected: Decimal, comparator: str, exponent: int, lo: Decimal, hi: Decimal) -> bool | None:
    """Whether every value in [lo, hi] matches the printed value (True), none does (False), or the interval can't decide (None).

    The values that match are those ``compare_num`` matches: for ``=`` and ``~`` those that round to the printed value at
    ``exponent`` (either way at a tie), for a bound those that satisfy it. A zero-width interval gives ``compare_num``'s answer."""
    low, high, low_open, high_open = accepted_range(expected, comparator, exponent)

    def inside(x: Decimal) -> bool:
        return (x > low if low_open else x >= low) and (x < high if high_open else x <= high)

    if inside(lo) and inside(hi):  # the accepted values form one interval
        return True
    if hi < low or (hi == low and low_open) or lo > high or (lo == high and high_open):
        return False
    return None


def share_within(expected: Decimal, comparator: str, exponent: int, limit: int, lo: Decimal, hi: Decimal) -> str:
    """How many of the values in [lo, hi] are at most ``limit`` units off, as ``compare_num`` counts them: "all", "some" or "none".
    Only ``=`` and ``~`` have such values. An interval that only touches them at a rounding tie has none; one that touches them at zero, which has no
    sign to differ in, has some."""
    if not limit or comparator not in ("=", "~"):
        return "none"
    low, high, _, _ = accepted_range(expected, comparator, exponent)
    with localcontext() as ctx:
        ctx.prec = max(_exact_digits(x, exponent) for x in (low, high))
        reach = Decimal(limit).scaleb(exponent)
        low, high = low - reach, high + reach
    zero = low < 0 < high  # within reach, so the opposite sign is cut off there
    if expected > 0:
        low = max(low, Decimal(0))
    elif expected < 0:
        high = min(high, Decimal(0))
    if low <= lo and hi <= high:
        return "all"
    if zero and lo <= 0 <= hi:
        return "some"
    return "none" if hi <= low or lo >= high else "some"
