"""Source evidence distributed with a reproduction."""
from typing import Literal

from pydantic import ConfigDict, Field, model_validator

from .common import Model
from .curation import Ref


class PublishedPdf(Model):
    path: Literal["paper/annotated.pdf"] = "paper/annotated.pdf"
    source_url: str
    source_license: str
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_title: str | None = None
    source_authors: list[str] = Field(default_factory=list)

    @property
    def has_quote_attribution(self) -> bool:
        return bool((self.source_title or "").strip() and self.source_authors
                    and all(author.strip() for author in self.source_authors))


class PaperPassage(Ref):
    model_config = ConfigDict(json_schema_extra={
        "if": {"required": ["quote"], "properties": {"quote": {"type": "string"}}},
        "then": {"required": ["pdf_page"], "properties": {"pdf_page": {"type": "integer"}}},
    })

    kind: Literal["sentence", "figure", "table"]
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    targets: list[str]
    pdf_page: int | None = Field(default=None, ge=1, description="page of the unique text match in the annotated PDF")
    quote: str | None = Field(default=None, min_length=1, description="sentence or caption verified against the licensed PDF, "
                              "with Unicode and whitespace normalized. The PDF's source licence applies.")

    @model_validator(mode="after")
    def _quote_needs_pdf_page(self):
        if self.quote is not None and self.pdf_page is None:
            raise ValueError("a quote requires a location in the licensed PDF")
        return self


class PaperEvidence(Model):
    """Cited passages and the status of the article PDF in a shareable archive."""

    model_config = ConfigDict(json_schema_extra={
        "allOf": [{
            "if": {"properties": {"passages": {"contains": {
                "required": ["quote"], "properties": {"quote": {"type": "string"}},
            }}}},
            "then": {"required": ["pdf"], "properties": {"pdf": {
                "type": "object", "required": ["source_title", "source_authors"],
                "properties": {
                    "source_title": {"type": "string", "pattern": r"\S"},
                    "source_authors": {"minItems": 1, "items": {"pattern": r"\S"}},
                },
            }}},
        }],
        "if": {"properties": {"access": {"const": "open"}}},
        "then": {"required": ["pdf"], "properties": {"pdf": {"type": "object"}, "pdf_status": {"const": "annotated"}}},
        "else": {"properties": {
            "pdf": {"type": "null"},
            "pdf_status": {"not": {"const": "annotated"}},
            "passages": {"items": {"properties": {"pdf_page": {"type": "null"}}}},
        }},
    })

    schema_version: Literal["1.0"] = "1.0"
    policy: Literal["reprocrowd-paper-evidence/1"] = "reprocrowd-paper-evidence/1"
    access: Literal["open", "closed"]
    pdf: PublishedPdf | None = None
    pdf_status: Literal["annotated", "no_licensed_pdf", "pdf_unavailable"]
    passages: list[PaperPassage]

    @property
    def has_quotes(self) -> bool:
        return any(passage.quote is not None for passage in self.passages)

    @model_validator(mode="after")
    def _pdf_matches_access(self):
        if self.access == "open":
            if self.pdf_status != "annotated" or self.pdf is None:
                raise ValueError("open access requires an annotated PDF")
        elif self.pdf_status == "annotated" or self.pdf is not None or any(p.pdf_page for p in self.passages):
            raise ValueError("closed access cannot include an annotated PDF or page links")
        if self.has_quotes and (self.pdf is None or not self.pdf.has_quote_attribution):
            raise ValueError("quotes require the PDF source title and authors")
        return self
