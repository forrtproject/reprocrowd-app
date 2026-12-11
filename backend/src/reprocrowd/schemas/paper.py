"""Source evidence distributed with a reproduction."""
from typing import Literal

from pydantic import Field

from .common import Model
from .curation import Ref


class PublishedPdf(Model):
    path: Literal["paper/annotated.pdf"] = "paper/annotated.pdf"
    source_url: str
    source_license: str
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class PaperPassage(Ref):
    kind: Literal["sentence", "figure", "table"]
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    targets: list[str]
    pdf_page: int | None = Field(default=None, ge=1, description="page of the unique text match in the annotated PDF")


class PaperEvidence(Model):
    """Cited passages and the status of the article PDF in a shareable archive."""

    policy: Literal["reprocrowd-paper-evidence/1"] = "reprocrowd-paper-evidence/1"
    access: Literal["open", "closed"]
    pdf: PublishedPdf | None = None
    pdf_status: Literal["annotated", "no_licensed_pdf", "pdf_unavailable"]
    passages: list[PaperPassage]
