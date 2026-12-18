# Table parsing: corrections and remaining gaps (#3)

These are research notes, not policy. They check the [table-parsing survey in #3](https://github.com/forrtproject/reprocrowd-app/issues/3#issuecomment-6826690782) against the current code and the tools' own repositories. The survey's recommendation still holds: keep the direct JATS → lxml path, use Docling for PDF tables, and add no PDF-only table extractor. Several of its supporting facts are out of date or wrong.

## Corrections

| Survey statement | Current state | Evidence |
|---|---|---|
| JATS tables lack merged cells (`rowspan`/`colspan`), nested tables and multi-part `<table-wrap>` | Implemented. XHTML `colspan`/`rowspan`, OASIS/CALS `namest`/`nameend`/`spanname`/`morerows`, stacked `<tgroup>`s, nested tables kept in their cell, and `<alternatives>` (one table used, not doubled) | `backend/src/reprocrowd/formats/tables.py`; `backend/tests/test_tables.py` (span, CALS, nested and stacked tests); `backend/tests/fixtures/tables.jats.xml` |
| Camelot is AGPL-3.0 | MIT | [camelot-dev/camelot](https://github.com/camelot-dev/camelot) licence (GitHub API) |
| The app is `UNLICENSED`/proprietary | MIT | `LICENSE`, `package.json` |
| GROBID is Apache-2.0; Docling, Tabula, pdfplumber are MIT | Confirmed | [grobidOrg/grobid](https://github.com/grobidOrg/grobid), [docling-project/docling](https://github.com/docling-project/docling), [tabulapdf/tabula-java](https://github.com/tabulapdf/tabula-java), [jsvine/pdfplumber](https://github.com/jsvine/pdfplumber) |

With Camelot's licence corrected, licence is no longer a reason to exclude it. The other reasons still stand: it is PDF-only, cannot read JATS, adds further PDF-rendering and image-processing dependencies, and Docling already covers PDF tables.

## Gaps that remain in the JATS path

Each of these was confirmed by parsing a small synthetic JATS file with the current parser:

1. **Table footnotes are dropped.** `<table-wrap-foot>` text (e.g. "\* p < .05") appears neither in `rows` nor in the caption. A `<tfoot>` inside the `<table>` itself is kept as a row. This matters when a note defines a symbol or unit that a target depends on.
2. **Markup inside cells is flattened.** Inline MathML `R` with superscript `2` becomes `"R2"`; `η<sub>p</sub><sup>2</sup>` becomes `"ηp2"`; a footnote marker is joined to the value (`".05*"`, `"0.93a"`). Reviewers and models then see `R2` where the paper prints R², and a marker can look like part of a value.
3. **Image-only tables have no rows.** A `<table-wrap>` that holds only a `<graphic>` keeps its caption, and `rows` is `[]`. Extracting those cells would need OCR or a vision model.

Fixing 1 and 2 is a small change to `formats/jats.py`, `formats/tables.py` and `formats/xmlmap.py` (keep table-wrap footnotes as caption-like sentences; join sub/superscript and footnote markers with a separator). It would change the sentence and cell text of re-parsed papers, so it should be coordinated with #4 and with the `reprocrowd-paper-evidence/1` passage and table fingerprints.
