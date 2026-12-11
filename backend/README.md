# ReproCrowd CLI

A local FastAPI service and `rc` CLI for building computational-reproducibility packages for
scholarly papers (recreation and original-code tracks). It follows the workflow of the ReproCrowd
Zotero plugin without needing Zotero, and also runs behind the ReproCrowd desktop app.

- Design and status: [docs/design.md](docs/design.md)
- Schemas of every file in a package: [docs/schemas.md](docs/schemas.md) (generated), JSON Schemas in
  [schemas/](schemas/)
- HTTP API: interactive docs at `/docs` (Swagger UI) and `/redoc` while the service runs;
  [docs/openapi.json](docs/openapi.json) (generated)

## Quick start

```sh
uv sync
cp config.example.toml ~/.config/reprocrowd/config.toml   # optional: LLM profiles, OpenAlex key, …
uv run rc serve                                            # http://127.0.0.1:8770/docs
```

In another terminal:

```sh
rc package create ~/papers/phacking --id 10.1371/journal.pbio.1002106 --fetch
rc fulltext add phacking ~/Downloads/paper.pdf
rc fulltext candidates phacking                  # URLs found through OpenAlex / Europe PMC
rc fulltext fetch phacking c-6226b070            # download one (integrity-checked)
rc fulltext convert phacking ft-paper-pdf --converter grobid   # PDF → TEI (or docling → Docling JSON)
rc extract parse phacking ft-europepmc-jats      # → ex-europepmc-jats (common document schema)
rc extract show phacking ex-europepmc-jats --outline
rc extract reconcile phacking ft-europepmc-jats ft-paper-pdf --profile claude
rc input add phacking ~/Downloads/replication.zip
rc target generate phacking ex-europepmc-jats --section sec6
rc target add phacking -f type=number -f description="Mean RT" -f expected=512.4 --ref ex-europepmc-jats:sec3.p1.s2
rc target edit phacking T004 --set 'description="…"'      # LLM version kept; `rc target restore` undoes
rc action generate phacking ex-europepmc-jats --section sec5
rc script create phacking --template r
rc codegen phacking                              # coding agent implements the TODO(LLM): markers, live progress
rc script status phacking                        # markers left
rc check phacking                                # run static code and portability checks
rc run phacking --runs 2                         # run the master script (repeat for repeatability check)
rc evidence phacking --json                      # local execution evidence, changed files, source refs
rc compare phacking                              # reproduced vs. expected, per target
rc coordinates phacking                          # what each full text locates on the PDF
rc figures phacking                              # original figures: as published, cropped, or full page
rc report phacking --open                        # report.html with provenance of every target
rc interpret run phacking                        # optional LLM-assisted interpretive assessment
rc archive phacking --download phacking.zip      # shareable ZIP with passage hashes and an annotated PDF when available and licensed
rc pilot submit phacking                         # submit a public GitHub pilot
rc submit phacking                               # upload to the package database; confirm in the browser
REPROCROWD_ZENODO_TOKEN=… rc zenodo deposit phacking --sandbox --creator "Doe, Jane"   # or: a draft on Zenodo
rc validate phacking                             # validate package integrity, schemas, and references

# Track A (original-code verification)
rc package create ~/papers/orig --id <doi> --track original_code --fetch
rc original-code discover orig                   # inspect authors' scripts and dependencies
rc original-code install-deps orig --from-discovery   # install missing R/Python packages
rc original-code install-deps orig --r car@3.1-2 --r-forge carEx   # install an exact CRAN Archive version and an R-Forge package
rc repairs list orig                             # review proposed portability/code repairs
rc figures attest orig T005 --verdict match --by "Doe, Jane"   # record visual figure attestation
rc verdict orig                                  # deterministic Track A verdict
```

`rc --help` lists all commands. `REPROCROWD_URL` and `REPROCROWD_TOKEN` point the client at another service; with a service on
another machine, `rc fulltext add … --upload` and `rc input add … --upload` send the file's content.

## Development

```sh
uv run pytest                 # tests (a fake LLM CLI stands in for real profiles; OpenAlex is mocked)
uv run reprocrowd-schemas export      # regenerate schemas/, docs/schemas.md, docs/openapi.json after model/API changes
```

The desktop, `rc` and benchmark/test clients share [these contracts](../docs/contracts.md).
`rc target add`/`edit` send `expected` exactly as typed, so printed precision is kept, e.g.
`rc target add phacking -f type=number -f description="Mean RT" -f expected=512.40 --ref ex-europepmc-jats:sec3.p1.s2`.
Dev-only paper and provider harness commands are documented there.
