# Modular per-track publishing, RO-Crate, and per-paper indexing

These are research and architecture notes for decoupling ReproCrowd's publishable units (standalone **Extraction** packages alongside **Computational** / Track A, **Recreation** / Track B, and **Descriptive** checks), evaluating **RO-Crate** against **Frictionless Data Packages**, surveying related scholarly infrastructure, and defining a **per-paper index** for decentralized collaboration.

## 1. Motivation: decentralized division of labor

Currently, ReproCrowd publishes a single monolithic archive (`archive/<slug>-reproduction.zip`, plus `-without-inputs.zip` when inputs exist) that requires:

- a completed run of the master script or authors' code,
- a current comparison/verdict and HTML report, and
- frozen extraction artifacts (`results_schema.json`, `analysis_plan.json`, `evidence/paper.json`) bundled inside that reproduction ZIP.

That coupling works for one researcher reproducing one paper end to end, but it blocks decentralized workflows where different teams contribute different stages:

- **High-throughput extraction teams** extract and curate targets, claims, analysis plans, and passage fingerprints across many papers without downloading large datasets or running R/Python pipelines.
- **Computational verification teams** (Track A) focus on obtaining original code/data, isolating environments, and verifying author scripts against already-published targets.
- **Blinded recreation teams** (Track B) consume published targets/plans or independent extractions to rebuild analyses from scratch on heavy compute.
- **Descriptive evaluators** assess paper-vs-code reporting fidelity independently of execution status.

Splitting publication along these boundaries turns each stage into a citable, immutable artifact with a persistent identifier (DOI) and explicit provenance edges back to its upstream inputs.

## 2. RO-Crate and its flavors vs. Frictionless Data Packages

### Summary comparison

| Criterion | Frictionless Data Package (`datapackage.json`) | RO-Crate 1.1 / 1.2 (`ro-crate-metadata.json`) |
| --- | --- | --- |
| Format | Plain JSON with ReproCrowd extension block (`reprocrowd`) | JSON-LD graph using Schema.org + community profiles |
| File integrity & validation | Strong: `bytes`, `sha256`, `jsonSchema`, offline `zip_inventory.py` checks | Weak out of the box: profiles validate graph structure, not per-file JSON Schemas |
| Tabular / schema ergonomics | ReproCrowd extension (`jsonSchema`) validated in a separate JSON-Schema stage; `frictionless validate` checks descriptor and file integrity | Delegates to external specs |
| Scholarly PID Graph alignment | Custom fields (`reprocrowd.identifiers`, `related`) | Native (`@id` DOIs, ORCIDs, RORs, `about`, `isBasedOn`, `citation`) |
| Execution & workflow provenance | Custom (`evidence/execution.json`, `analysis_plan.json`) | Standardized via Workflow Run RO-Crate profiles (`CreateAction`) |
| Restricted / omitted inputs | Custom (`excluded-files.json`, `-without-inputs.zip`) | Standardized pattern via Five Safes RO-Crate |
| Repository & harvester support | Good in data science tooling | Growing in Zenodo, WorkflowHub, EOSC, and FAIR Signposting clients |
| Migration cost | Zero (already live across schemas, CLI, `pilot_copy.py`) | High if replacing `datapackage.json`; low if emitted alongside it |

### Relevant RO-Crate profiles

- **RO-Crate 1.1 (base spec; 1.2 in adoption):** Lightweight JSON-LD descriptor (`ro-crate-metadata.json`) describing a root `Dataset` (`./`), its `hasPart` files, target `ScholarlyArticle`, `license` URLs, and publisher/software metadata.
- **Workflow Run RO-Crate collection:**
  - **Process Run Crate (`wfrun/process/0.1`):** Models a single execution as a Schema.org `CreateAction` linking `instrument` (software/scripts), `object` (inputs and target specs), and `result` (outputs, comparison, verdict, report). This maps cleanly onto ReproCrowd's `evidence/execution.json`.
  - **Workflow Run Crate (`wfrun/workflow/0.1`):** Extends Process Run Crate with `ComputationalWorkflow` describing declarative pipelines (`analysis_plan.json` + master script templates).
  - **Provenance Run Crate (`wfrun/provenance/0.1`):** Adds per-step execution traces. Defer until ReproCrowd captures uniform step-level runtime provenance across R, Python, and author scripts.
- **Five Safes RO-Crate:** Designed for Trusted Research Environments (TREs) where sensitive or non-redistributable inputs cannot travel inside the public crate. It represents omitted artifacts as metadata/external entities with governance and checksums rather than bundled bytes. This maps directly onto ReproCrowd's `-without-inputs.zip` (`excluded-files.json`) and closed-access paper fingerprints (`evidence/paper.json`).

### Decision: hybrid dual-manifest

Replacing `datapackage.json` with RO-Crate outright would discard strict JSON-Schema and byte-level integrity checks and break `zip_inventory.py`, `pilot_copy.py`, and existing consumers for little gain. Instead, ReproCrowd adopts a **hybrid dual-manifest**:

1. **Keep Frictionless `datapackage.json` (`reprocrowd.version: "1.1"`)** as the authoritative byte-verified file list and JSON-Schema index.
2. **Emit a companion `ro-crate-metadata.json`** inside every shareable ZIP (reproduction archives, `-without-inputs` copies, and standalone extraction archives), conforming to RO-Crate 1.1 with Process Run Crate `CreateAction` when execution evidence exists and Five Safes-inspired external entities for omitted inputs.

Both manifests are checked offline when building an archive. Neither changes `comparison.json` or `verdict.json`.

## 3. Prior endeavors and reference systems

| Initiative | Relevant pattern for ReproCrowd |
| --- | --- |
| **CODECHECK** | Independent computational verification certificates deposited on Zenodo with a lightweight machine-readable register (`register.csv` / JSON) mapping papers to check records. Shows that a simple index over immutable Zenodo DOIs scales well. |
| **DocMaps** | JSON-LD / PROV-O framework modeling scholarly evaluation as an ordered sequence of typed steps/actions across decentralized services. Informative for modeling extraction → reproduction → descriptive stages. |
| **COAR Notify** | W3C Linked Data Notifications protocol for asynchronous announcements between repositories (e.g., "a reproduction derived from this extraction is now published"). Candidate future integration once repositories adopt it. |
| **Nanopublications** | Small, signed, independently citable RDF assertions separating assertion, provenance, and publication info. Relevant to claim-level reproduction (#18) and signed provenance (#19). |
| **Sciety** | Aggregates distributed evaluations and reviews into a single per-paper timeline without moving the underlying artifacts. Mirrors the proposed per-paper index. |
| **FORRT FLoRA** | Maps original study DOIs to replication/reproduction DOIs and coarse outcomes using DataCite/Crossref metadata (#13, #14, #81). ReproCrowd's per-paper index should stay export-compatible with FLoRA's paper-pair model. |
| **WorkflowHub & BioConnect Data Packages** | Demonstrate practical coexistence of RO-Crate, FAIR Signposting, and Frictionless Data Packages without forcing repositories to choose a single format. |
| **I4R & SSRP** | Coordinated multi-team reproduction workflows illustrating the value of separating protocol/extraction preparation from execution and reporting. |

## 4. Publishing workflow implications

### Standalone Extraction packages

An Extraction package (`archive/<slug>-extraction.zip`) bundles only what downstream teams need to inspect or execute targets, with **no requirement for an analysis run or HTML report**:

- `datapackage.json` and `ro-crate-metadata.json` (`package_kind: "extraction"`)
- `extraction-package.json` (`extraction-package` schema `1.0`: paper identity, target count, `target_set_sha256`, plan flag/count, paper access status, provenance mode, producer)
- `results_schema.json` (frozen enabled targets, bundles, selection, and origins)
- `analysis_plan.json` (optional; omitted when exporting targets only)
- `evidence/paper.json` (passage SHA-256 fingerprints; `reprocrowd-paper-evidence/1`)
- `paper/annotated.pdf` (only when OpenAlex confirms an eligible OA license, matching existing `paper_export.py` rules)
- `evidence/edit-provenance.json` (redacted provenance summary)
- `licenses.json` (`reprocrowd-licensing/1`) and bundled `schemas/*.schema.json`

### Copyright, redaction, and immutability invariants

- Standalone Extraction exports apply the exact same `VerbatimCheck` (12-word overlap limit), `refuse_replaced_extractions`, and `_LOCAL` exclusion rules as full reproduction ZIPs.
- Raw `fulltext/`, `extractions/`, `targets.json`, `actions.json`, `inputs/`, and `.reprocrowd/` are **never** included.
- `datapackage.json` stays at ReproCrowd manifest version `1.1` (`reprocrowd.version`) so existing packages, bundled examples, and `pilot_copy.py` continue to work without migration.
- When a downstream team imports an Extraction package, `evidence/upstream-extraction.json` records the upstream archive SHA-256, manifest SHA-256, `results_schema_sha256`, optional `analysis_plan_sha256`, `target_set_sha256`, and optional `source_doi` / `source_url`.

### DataCite / Zenodo `related_identifiers`

| Published artifact | `upload_type` | `related_identifiers` |
| --- | --- | --- |
| Extraction package | `dataset` | `isSupplementTo` → paper DOI (or source URL if no DOI) |
| Computational / Recreation reproduction | `publication` (`report`) | `reviews` → paper DOI; `isDerivedFrom` → upstream Extraction DOI/URL (when imported) |
| Future standalone Descriptive check | `publication` (`report`) | `reviews` → paper DOI; optional `isDerivedFrom` → upstream Track A / Extraction DOI |

## 5. Per-paper representation: the paper publication index

A single mutable "mega-ZIP" per paper breaks down under decentralized collaboration: teams publish independently on different schedules, Zenodo DOIs are immutable, and conflicting revisions cannot overwrite one archive.

Instead, the per-paper representation is a **synthesized index** (`paper-index.json`, schema `paper-index` `1.0`) built deterministically from any combination of:

- registered local packages,
- local archive ZIPs (extraction or reproduction),
- Zenodo search results (`metadata.related_identifiers` + keywords), and
- future ReproCrowd Database records (#13).

Each index records:

- `paper`: paper identity (`doi`, `title`, `identifiers`),
- `packages`: deduplicated list of entries tagged by `package_kind` (`extraction`, `original_code`, `recreation`, `descriptive`), `source`, DOI/URL, creators, hashes (`archive_sha256`, `target_set_sha256`), target count, verdict/match counts, badges, `provenance_mode`, and `derived_from`,
- `lineage`: directed edges (`isDerivedFrom`, `earlier_reproduction`) linking downstream reproductions to upstream extractions or prior attempts, and
- `summary`: aggregate counts by kind, unique target sets, and verdict statuses (aligned with #13, #14, and #81).

The same index also exports as a **paper-level RO-Crate 1.1 Collection** (`@type: ["Dataset", "Collection"]`) where `about` points to the paper DOI, `hasPart` lists each published package, and `isBasedOn` encodes lineage edges.

## 6. Phased implementation roadmap

1. **Companion RO-Crate 1.1 metadata export:** Add `ro_crate.py` and emit/validate `ro-crate-metadata.json` inside every shareable reproduction archive (including `-without-inputs.zip`).
2. **Standalone Extraction packages:** Add `extraction-package` and `upstream-extraction` schemas, `extraction_archive.py` (`export`, `inspect`, `import_into`), Zenodo `isDerivedFrom` / `isSupplementTo` metadata helpers, and API/CLI/library endpoints.
3. **Per-paper publication index:** Add `paper-index` schema, `paper_index.py` synthesizing across ZIPs, local registry, and Zenodo `related_identifiers`, paper-level RO-Crate Collection export, and API/CLI/library endpoints.
