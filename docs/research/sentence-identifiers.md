# Standards for identifying sentences in JATS-based text (#6)

These are research notes and a recommendation, not policy. #4 (sentence-level parsing) owns the decision on ReproCrowd's sentence ID scheme.

## The question

Does any standard give sentences stable, citable identifiers in JATS as publishers actually deliver it, or does it only permit them? ReproCrowd currently assigns positional IDs (`sec3.p2.s1`, `fig1.s1`, `tab2.s1`; `formats/builder.py`) after its own segmentation (`formats/segment.py`). Only GROBID TEI arrives already split into sentences (`<s>`). Targets, actions and evidence passages refer to these IDs. `evidence/paper.json` also fingerprints each passage by SHA-256 (`reprocrowd-paper-evidence/1`, `contracts.md`): sentences by their normalised text, figures by normalised label and caption, and tables by a compact JSON array of normalised label, caption and cells (`paper_export.py`).

## What delivered JATS contains

In the JATS files fetched while screening #2 candidates (21 from PLOS, including one screened paper not listed in the candidate notes, and 6 from Europe PMC), every `<sec>`, `<fig>` and `<table-wrap>` had an `id`. None of the 1,687 body `<p>` elements had one, and nothing marks sentences.

So publisher identifiers reach down to sections and floats, not to paragraphs or sentences. The same article can also differ between sources: PMC10321650 has 30 sections in Europe PMC's XML but 24 in PLOS's. Positional IDs computed from the two copies therefore differ.

## Standards compared

| Standard | Sentence unit? | Identifier | In delivered content? | Fit |
|---|---|---|---|---|
| [JATS 1.4](https://jats.nlm.nih.gov/archiving/tag-library/1.4/) (and BITS, NISO STS, which share its element model) | No sentence element | Optional `@id` on `<p>`, `<sec>`, floats; `<named-content>`/`<styled-content>` with `@id` could wrap a sentence | Section and float IDs yes; paragraph IDs no (above) | Use publisher section/float IDs as anchors; adding sentence wrappers would be ReproCrowd's own markup, not a standard |
| [JATS4R recommendations](https://jats4r.niso.org/recommendations/) | No | None for paragraphs or sentences (recommendations cover abstracts, data availability, display objects, math, etc.) | — | Nothing to adopt |
| [TEI P5 `<s>`](https://tei-c.org/release/doc/tei-p5-doc/en/html/ref-s.html) | Yes (s-unit) | Optional `@xml:id` | GROBID emits `<s>` with `coords` but no `xml:id` | Already parsed (`formats/tei.py`); gives segmentation, not stable IDs |
| [BioC](https://doi.org/10.1093/database/bat064) and NCBI's BioC-PMC service | Optional `sentences` in each passage | Character `offset` per passage/sentence | The [BioC-PMC](https://www.ncbi.nlm.nih.gov/research/bionlp/APIs/BioC-PMC/) JSON for PMC10321650 has passage offsets and `"sentences": []` | Offsets, not IDs, and the sentence layer is empty |
| [W3C Web Annotation Data Model](https://www.w3.org/TR/annotation-model/) | Any span | Selectors: `TextQuoteSelector` (exact, prefix, suffix), `TextPositionSelector`, `XPathSelector`, `RangeSelector`, refinement | Used by annotation services, e.g. the [Europe PMC Annotations API](https://europepmc.org/AnnotationsApi), which anchors text-mined terms by prefix, exact, postfix and section | Robust re-anchoring without modifying the source |

## Recommendation (for #4 to weigh)

No standard provides stable sentence IDs that publishers fill in, so adopting one would not make ReproCrowd's IDs portable. A practical approach that builds on the present code:

1. Keep positional IDs as the internal handle. They are readable, already referenced across schemas, and stable for a given parse of a given file.
2. Store a re-anchoring record next to each referenced sentence. It would combine the publisher `@id` of the enclosing `<sec>` or float where one exists, the existing normalised-text SHA-256, and a Web Annotation `TextQuoteSelector` (exact text with a short prefix and suffix). A changed segmenter or source copy can then remap old references by quote and fingerprint instead of breaking them. Character offsets (#5's optional field) would add a `TextPositionSelector`, but offsets depend on the source copy and its whitespace, so they are a hint, not an identity.
3. Do not add sentence markup to JATS files. Sentence wrappers would make ReproCrowd's copy diverge from the publisher's and would still not be a shared standard.

Open for the team: whether re-anchoring belongs in the `document` schema (`extractions/<name>.json`) or only in the references that use sentences (targets, evidence). It also overlaps with deep links (#82) and #4's segmentation comparison.
