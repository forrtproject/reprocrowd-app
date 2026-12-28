# ReproCrowd CLI

A local FastAPI service and `rc` CLI for building computational-reproducibility packages for
scholarly papers (recreation and original-code tracks). It follows the workflow of the ReproCrowd
Zotero plugin without needing Zotero, and also runs behind the ReproCrowd desktop app.

- Design and status: [docs/design.md](docs/design.md)
- Package file schemas in [schemas/](schemas/)
- HTTP API docs at `/docs` (Swagger UI), `/redoc`, and `/openapi.json` while the service runs

## Quick start

Requires Python 3.13 or later ([which versions we support, and why](AGENTS.md#supported-python-versions)).
`uv sync` downloads a suitable Python if none is installed.

```sh
uv sync
cp config.example.toml ~/.config/reprocrowd/config.toml   # optional; the file says where the profiles and other defaults are
uv run rc serve                                            # http://127.0.0.1:8770/docs
```

Or install directly from Git without cloning (append `@v<version>` before `#subdirectory=backend` to pin a release):

```sh
uv tool install "git+https://github.com/forrtproject/reprocrowd-app.git#subdirectory=backend"
# include the `server` extra if you also want `rc serve`:
uv tool install "reprocrowd[server] @ git+https://github.com/forrtproject/reprocrowd-app.git#subdirectory=backend"
# or add to a Python project:
uv add "git+https://github.com/forrtproject/reprocrowd-app.git#subdirectory=backend"
```

In another terminal with the same environment activated, the commands below illustrate individual steps.
AI commands can send paper text or other project material to the configured provider. Check permission
before using them. Review the report and ZIP before submission. A local paper or supplement requires
a [sharing declaration](../docs/contracts.md#publication-responsible-submitter-and-paper-source)
for Zenodo, GitHub pilots and the package database. Local work needs no declaration. The standalone
service defaults to production Zenodo unless configured otherwise. Use `--sandbox` for tests.

```sh
rc package create ~/papers/phacking --id 10.1371/journal.pbio.1002106 --fetch
rc fulltext add phacking ~/Downloads/paper.pdf   # optional local paper, see sharing limits above
rc fulltext candidates phacking                  # URLs found through OpenAlex / Europe PMC
rc fulltext fetch phacking c-6226b070            # download one (integrity-checked)
rc fulltext convert phacking ft-paper-pdf --converter grobid   # PDF → TEI (or docling → Docling JSON)
rc fulltext add phacking ~/Downloads/S1_Text.pdf --role supplement   # article, supplement, codebook, preregistration, other (same sharing limits)
rc fulltext role phacking ft-paper-pdf article   # change it later (conversions follow); none clears it
rc extract parse phacking ft-europepmc-jats      # → ex-europepmc-jats (common document schema)
rc extract show phacking ex-europepmc-jats --outline
rc extract reconcile phacking ft-europepmc-jats ft-paper-pdf --profile claude   # only with both sources
rc input add phacking ~/Downloads/replication.zip
rc target generate phacking ex-europepmc-jats --section sec6
rc target add phacking -f type=number -f description="Mean RT" -f expected=512.4 --ref ex-europepmc-jats:sec3.p1.s2
rc target edit phacking T004 --set 'description="…"'      # LLM version kept; `rc target restore` undoes
rc action generate phacking ex-europepmc-jats --section sec5
rc script create phacking --template targets     # or snakemake; the default is targets where R is installed
rc codegen phacking                              # coding agent implements the TODO(LLM): markers, live progress
rc script status phacking                        # markers left
rc check phacking                                # run static code and portability checks
rc run phacking --runs 2                         # run the master script (repeat for repeatability check)
rc evidence phacking --json                      # local execution evidence, changed files, source refs
rc usage phacking --json                         # requested and reported models per call, Codex or OpenCode token totals including retries
rc compare phacking                              # reproduced vs. expected, per target
rc coordinates phacking                          # what each full text locates on the PDF
rc figures phacking                              # original figures: as published, cropped, or full page
rc report phacking --open                        # report.html with provenance of every target
rc interpret preview phacking --audience authors  # inspect the request without calling a model
rc interpret run phacking --audience authors      # optional assessment for authors (default readers, also reviewers)
rc archive phacking --download phacking.zip      # shareable ZIP with passage hashes and an annotated PDF when available and licensed
rc sharing show phacking                         # check the source, version and DOI match before sharing
# Only if local files need a declaration and you have permission, give the actual version, for example
# rc sharing declare phacking --permission --version "accepted manuscript"
rc pilot preview phacking                        # preview only. Use rc pilot submit for a public GitHub pilot
rc submit phacking                               # upload to the package database; confirm in the browser
REPROCROWD_ZENODO_TOKEN=… rc zenodo deposit phacking --sandbox --creator "Doe, Jane"   # or: a draft on Zenodo
rc validate phacking                             # validate package integrity, schemas, and references

# Track A (original-code verification)
rc package create ~/papers/orig --id <doi> --track original_code --fetch
rc original-code discover orig                   # inspect authors' scripts and dependencies
rc install-deps orig --from-discovery   # install missing R/Python packages
rc install-deps orig --r car@3.1-2 --r-forge carEx   # install an exact CRAN Archive version and an R-Forge package
rc repairs list orig                             # review proposed portability/code repairs
rc verdict orig                                  # deterministic Track A verdict; its second line names the run (JOB)
shasum -a 256 outputs/figures/T005.png           # the reproduced figure you reviewed (and targets/figures/T005.png, if there is a crop)
rc figures attest orig T005 --verdict match --by "Doe, Jane" --run JOB --reproduced-sha256 sha256:<hex> --paper   # or --original-sha256 for the crop
rc descriptive run orig                          # optional LLM-assisted descriptive reproducibility check (paper vs code)
```

For an uncertain source, check the file and version before proceeding. A mismatch needs an
explicit `--confirm-mismatch`. Without a DOI, use `rc metadata search --title "Paper title"` to look for one or give
`rc sharing declare` the confirmed `--title` and `--version` with `--permission`. Only Zenodo
accepts a reproduction without a paper DOI. To publish through ReproCrowd, Zenodo needs the
responsible submitter’s name and checksum-valid ORCID iD. The app records the iD as supplied.
Publication does not imply review of each output.

In Track B the first comparison reveal (including `rc compare` or creating the report) freezes the
first attempt. Rerun after changing code or analysis inputs. Before publishing, verify that the
report and ZIP reflect that run, that you can share the included material and that you disclosed
any interventions. See [execution evidence](../docs/contracts.md#execution-evidence).

### Automated workflow

On a package prepared as above (paper parsed, inputs added), `rc automation` runs the same steps in the service up to the
local report, and pauses where a person is needed:

```sh
rc automation start phacking --mode review-targets   # extract targets, then stop for review (exit 3 = paused)
rc target list phacking                              # review and edit them
rc automation resume phacking --allow-execution      # actions, script, editing-only codegen, two runs, report.html
rc automation status phacking                        # JSON state (null if none); exit 0 completed, 3 paused, 4 running, 1 otherwise
rc automation cancel phacking                        # request that a running pass stop
rc automation discard phacking                       # forget a stopped pass and keep its package files
```

`--mode full` proceeds through the workflow without a target-review pause. Analysis execution requires
`--allow-execution` or a yes to the `rc` prompt in a terminal. Each resume needs its own consent. The workflow
remembers the source, template and profiles, and accepts new choices on resume.

Computational starts with the paper and the authors' inputs. Self-contained scripts need no separate data file. It freezes the targets, scans the inputs and invokes the
editing-only assistant up to three times to configure scripts, repair or translate them, and fix mappings against
fresh outputs. The app runs each attempt twice and records automatic changes as applied by AI without human
review. Execution consent also covers installing packages required by repairs and translations outside
the sandbox. The workflow records their versions in `installed_packages`. Use manual setup for
review before execution. Interpretation, archives and deposits stay manual.

To use the same commands from an agent, copy or link the
[reprocrowd skill folder](../.agents/skills/reprocrowd/) into your agent's skills folder.
See the [workflow contract](../docs/contracts.md#automated-workflow).

### One paper, three checks

Start with the checks you have materials for. If only the article and scripts are available, you can
request the descriptive model assessment on its own. Add the data later to run an independent recreation.

Use `rc interpret preview` or `rc interpret run` with the package ID of either report
or the package containing a current Descriptive check. Each audience receives the
current results from both linked packages. A Descriptive check can be interpreted
before any code runs. In that case, `rc interpret show` presents the methods findings
and the app creates no execution report.
Choose checks explicitly with repeated `--check` options or save the selection with `paper select`.

```sh
rc paper create papers/smith-2020 --id 10.1234/abcd --check descriptive
rc paper fulltext papers/smith-2020 smith-2020.jats.xml      # into both packages, parsed in both (a PDF: --convert docling)
rc paper input papers/smith-2020 code/ --role code           # author workspace only
rc paper run papers/smith-2020 --check descriptive           # opts in to a model call
rc paper input papers/smith-2020 data.csv                    # into both packages
rc paper select papers/smith-2020 --check descriptive --check recreation
rc paper run papers/smith-2020 --check descriptive --check recreation
rc paper select papers/smith-2020 --check computational --check recreation --check descriptive
rc original-code discover smith-2020-original-code           # set up Track A as usual (rc original-code …)
rc paper run papers/* --allow-execution --descriptive        # Track A, Track B, descriptive check; one JSON entry per paper
rc paper show papers/smith-2020                              # both packages, and whether each recorded result is current
```

A bare `rc paper run PATH` uses the selected execution workflows (both by default). Opt in to descriptive
assessment per invocation with `--check descriptive` or add it to the workflows with `--descriptive`.
Execution needs separate consent. Run outcomes use the check keys `computational`, `descriptive` and
`recreation`. Package references still use `original_code` and `recreation`. Add mixed folders or ZIPs with
`--role code` and share only study data separately. The same operations are available in Python.

```python
from reprocrowd import Workspace

ws = Workspace()
root = "papers/second-study"
ws.create_paper(root, checks=["descriptive"])
ws.add_paper_fulltext(root, "article.md")
ws.add_paper_input(root, "analysis.py")
ws.select_checks(root, ["descriptive", "recreation"])
ws.add_paper_input(root, "data.csv")
print(ws.run_paper(root, checks=["descriptive", "recreation"]))  # calls models, pauses before execution
print(ws.paper(root).checks)
```

`rc paper run` skips a track whose result is current, and resumes a paused pass. It exits 0 when everything is
completed or current, 3 when something paused, and 1 when something failed. Without a working OS
sandbox, including on Windows, Computational and Recreation run in separate temporary copies.
Each copy excludes other projects, which remain readable elsewhere on disk. Recreation’s blinding is unverified.
See the [reproduction folder contract](../docs/contracts.md#one-paper-both-tracks-reproduction-folders).

`rc --help` lists all commands. `REPROCROWD_URL` and `REPROCROWD_TOKEN` point the client at another service; with a service on
another machine, `rc fulltext add … --upload` and `rc input add … --upload` send the file's content.

## Use from Python

The steps are also available as a library, without `rc serve`. It uses the same configuration file, package registry and locks,
so the app, `rc` and a script can work on the same packages.

```python
from reprocrowd import Workspace

ws = Workspace()
pkg = ws.create_package("~/papers/phacking", "10.1371/journal.pbio.1002106")   # or ws.package("phacking"), ws.open_package(folder)
paper = pkg.add_fulltext("paper.jats.xml")
text = pkg.parse_fulltext(paper.name)
pkg.add_input("data.csv")
pkg.extract_targets(text.name)          # calls the configured model, like the next one
pkg.extract_actions(text.name)
pkg.write_script("snakemake")           # or "targets"; the default is targets where R is installed
pkg.generate_code().wait()              # a job: .wait(), .events(), .cancel()
job = pkg.run(runs=2)
for event in job.events():
    print(event.text)
if job.wait().status == "succeeded":
    print(pkg.compare().summary)
    pkg.write_report()
```

Several configurations can be used in one process, for example to compare models:

```python
from reprocrowd import Workspace, load_settings

workspaces = [Workspace(load_settings(path)) for path in ("opus.toml", "codex.toml")]
```

To try a recipe without changing a package, extract from a parsed paper outside it. Only the call's record is written, to
`experiment/llm-calls/`; the result holds the answer, the items read from it and those rejected:

```python
result = ws.extract(pkg.path / text.path, "experiment", recipe="targets/inland-slate-thistle")   # or the default, targets/windy-russet-thicket
print(len(result.items), [r.errors for r in result.rejected])
```

Configurations with the same `registry` see the same packages. Failed steps raise `reprocrowd.ApiError`, whose `code` is the one the HTTP API reports;
a wait longer than its `timeout` raises `TimeoutError`.
A job that fails raises nothing; its record says so (`status`, `error`). Jobs run in the script's own process and are stopped when it ends, so
wait for them. Sharing (Zenodo, GitHub pilots, the package database) is left to the app and `rc`. The methods are described in
[library.py](src/reprocrowd/library.py).

The library needs only the package's own dependencies. `rc serve` also needs those of the `server` extra (`reprocrowd[server]`),
which `uv sync` includes in a checkout.

## Development

```sh
uv run pytest                 # tests (a fake LLM CLI stands in for real profiles; OpenAlex is mocked)
uv run reprocrowd-schemas export      # regenerate the tracked package JSON Schemas
uv run reprocrowd-schemas docs        # generate local docs/schemas.md and docs/openapi.json
```

The desktop, `rc` and benchmark/test clients share [these contracts](../docs/contracts.md).
`rc target add`/`edit` send `expected` exactly as typed, so printed precision is kept, e.g.
`rc target add phacking -f type=number -f description="Mean RT" -f expected=512.40 --ref ex-europepmc-jats:sec3.p1.s2`.
Dev-only paper and provider harness commands are documented there.
