"""Maintainer tool, never imported by the app. See docs/model-benchmark.md."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
from pydantic import Field

from reprocrowd.schemas.common import BenchmarkSource, Model
from reprocrowd import vetted_models
from reprocrowd.vetted_models import Decision, LEGACY, ListVersion, RecommendationList

URL = "https://artificialanalysis.ai/api/v2/language/models/free"
INDEX = "artificial_analysis_intelligence_index"


class Mapping(Model):
    """Match the reviewed AA identity exactly. No inferred family or effort aliases."""

    id: str
    name: str
    slug: str
    creator: str
    model: str
    effort: str
    aliases: list[str] = Field(default_factory=list)


class Review(Model):
    extract_sha256: str
    row_count: int
    list_version: ListVersion
    configurations: list[Mapping]
    unresolved: dict[str, str] = Field(default_factory=dict)


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def parse(raw: bytes) -> dict:
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate JSON key")
        return result

    return json.loads(raw, parse_float=Decimal, object_pairs_hook=unique)


def number(value) -> Decimal:
    require(type(value) in (int, Decimal) and Decimal(value).is_finite(), "invalid index field")
    return Decimal(value)


def extract(raw: bytes):
    data = parse(raw)
    pages = data["pages"]
    require(data["source"] == URL and isinstance(pages, list) and pages, "missing source or pages")
    require(isinstance(data["extract_date"], str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", data["extract_date"]) is not None,
            "expected a dated extract")
    version = number(pages[0]["intelligence_index_version"])
    size = pages[0]["pagination"]["page_size"]
    require(type(size) is int and size > 0 and version > 0, "invalid metadata")
    rows = {}
    slugs = set()
    for i, page in enumerate(pages, 1):
        p = page["pagination"]
        require(number(page["intelligence_index_version"]) == version, "mixed index versions")
        require(all(type(p[k]) is int for k in ("page", "total_pages", "page_size"))
                and p["page"] == i and p["total_pages"] == len(pages) and p["page_size"] == size
                and p["has_more"] is (i < len(pages)), "inconsistent pagination")
        require(isinstance(page["data"], list) and 0 < len(page["data"]) <= size
                and (i == len(pages) or len(page["data"]) == size), "incomplete page")
        for row in page["data"]:
            require(all(isinstance(x, str) and x.strip() for x in
                        (row["id"], row["slug"], row["name"], row["model_creator"]["name"])), "invalid identity")
            require(row["id"] not in rows and row["slug"] not in slugs, "duplicate model")
            slugs.add(row["slug"])
            rows[row["id"]] = row
            require(isinstance(row.get("evaluations"), dict), "invalid evaluations")
            if (score := row["evaluations"].get(INDEX)) is not None:
                number(score)
    source = BenchmarkSource(source="Artificial Analysis Intelligence Index", index_version=str(version),
                             extract_date=data["extract_date"], reference="gpt-6.2-sol", reference_effort="medium")
    require(source.extract_date <= datetime.now(UTC).date(), "future extract date")
    return source, rows


def candidate(raw: bytes, review: Review) -> RecommendationList:
    source, rows = extract(raw)
    require(hashlib.sha256(raw).hexdigest() == review.extract_sha256 and len(rows) == review.row_count,
            "review does not cover this extract")
    require(review.list_version not in {LEGACY, *(x.list_version for x in vetted_models.PUBLISHED)}, "list version already used")
    require(all(reason.strip() for reason in review.unresolved.values()), "missing reason for unresolved row")
    mapped = {}
    reference = None
    for m in review.configurations:
        require(m.id in rows and m.id not in review.unresolved, "unverified source row")
        row = rows[m.id]
        require((row["slug"], row["name"], row["model_creator"]["name"]) == (m.slug, m.name, m.creator),
                "reviewed identity changed")
        require(m.id not in mapped, "one source row mapped to multiple configurations")
        score = row["evaluations"].get(INDEX)
        if (m.model, m.effort) == (source.reference, source.reference_effort):
            tokens = re.findall(r"[a-z]+|[0-9]+", m.name.lower())
            require(m.creator == "OpenAI" and tokens == ["gpt", "6", "2", "sol", "medium"], "verify reference identity")
            reference = score
        mapped[m.id] = (m, score)
    require(set(mapped) | set(review.unresolved) == set(rows), "review must account for every source row")
    require(reference is not None, "missing reference score")
    # Validate even the identities whose scores are missing, then omit them (unknown).
    decisions = [Decision(model=m.model, effort=m.effort, aliases=m.aliases,
                          status="meets" if score is not None and score >= reference else "below")
                 for m, score in mapped.values()]
    result = RecommendationList(list_version=review.list_version, benchmark=source, decisions=decisions)
    result.decisions = [d for d, (_, score) in zip(decisions, mapped.values(), strict=True) if score is not None]
    result.decisions.sort(key=lambda d: (d.model, d.effort))
    return result


def fetch(key_file: Path) -> bytes:
    day = datetime.now(UTC).date()
    pages = []
    key = key_file.read_text().strip()
    require(bool(key), "empty key")
    with httpx.Client(headers={"x-api-key": key}, timeout=45, trust_env=False) as client:
        while True:
            response = client.get(URL, params={"page": len(pages) + 1})
            response.raise_for_status()
            raw = response.content.removeprefix(b"\xef\xbb\xbf")
            p = parse(raw)["pagination"]
            pages.append(raw)
            require(type(p["page"]) is int and type(p["total_pages"]) is int
                    and p["page"] == len(pages) <= p["total_pages"]
                    and p["has_more"] is (len(pages) < p["total_pages"]), "unexpected page")
            if not p["has_more"]:
                break
    require(day == datetime.now(UTC).date(), "retry on a single UTC date")
    # Preserve the API's numeric precision byte for byte.
    return (json.dumps({"source": URL, "extract_date": day.isoformat()})[:-1].encode()
            + b', "pages":[' + b','.join(pages) + b']}')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("extract", type=Path)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--key-file", type=Path)
    actions.add_argument("--review", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        for path in (args.extract, args.key_file, args.review):
            if path:
                require(not any((d / ".git").exists() for d in path.resolve().parents), "use private files outside Git")
        require(not args.key_file or not args.extract.exists(), "extract already exists")
        raw = fetch(args.key_file) if args.key_file else args.extract.read_bytes()
        source, rows = extract(raw)
        if args.key_file:
            with args.extract.open("xb") as file:
                file.write(raw)
        if args.review:
            result = candidate(raw, Review.model_validate_json(args.review.read_bytes()))
            with args.extract.with_suffix(".candidate.json").open("x", encoding="utf-8") as file:
                file.write(result.model_dump_json(indent=2) + "\n")
            print("Private candidate ready for review. Published lists unchanged.")
        else:
            print(source.extract_date, "index version", source.index_version, "rows", len(rows), "sha256", hashlib.sha256(raw).hexdigest())
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, OSError, httpx.HTTPError):
        # Validation and transport errors may contain private inputs.
        raise SystemExit("Review required. Check access, private paths, pagination, index version, mappings and reference. No list changed.") from None


if __name__ == "__main__":
    main()
