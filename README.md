# ReproCrowd (desktop app)

> **Alpha software:** ReproCrowd is under active development. Review generated code, extracted targets, and reports carefully before relying on them or publishing. Use at your own risk.

A self-contained desktop app for AI-assisted computational reproductions of scholarly papers
([forrt.org/reprocrowd](https://forrt.org/reprocrowd/)). It bundles the ReproCrowd backend
(`backend/`, a local FastAPI service and `rc` CLI also usable standalone) with a step-by-step
desktop workflow supporting both **recreation from methods** and **original-code verification**.
Finished reproduction packages can be shared as **GitHub pilots** or **deposited on Zenodo**.

## Install

Download the latest installer from [GitHub Releases](https://github.com/forrtproject/reprocrowd-app/releases)
(Windows `.exe`, macOS Apple-silicon `.dmg`, or Linux `.AppImage`). Releases can lag behind `main`;
build from source for the newest features. See [Releases and updates](#releases-and-updates) for
unsigned/unnotarised first-run prompts on Windows and macOS.

To build from source on Linux or macOS, install [Node.js](https://nodejs.org) 20+ and
[uv](https://docs.astral.sh/uv/), then run:

```sh
git clone https://github.com/forrtproject/reprocrowd-app
reprocrowd-app/desktop/scripts/install.sh
```

This builds the app with a bundled Python backend and installs it to the Linux app menu
(`reprocrowd`) or `~/Applications` on macOS. Re-run after `git pull` to update, or pass
`--uninstall` to remove the app (your reproductions and settings stay).

For AI-assisted steps, install and sign in to at least one supported CLI:
[Claude Code](https://claude.com/claude-code) (`claude auth login`),
[Codex CLI](https://developers.openai.com/codex) (`codex login`),
[OpenCode](https://opencode.ai) (`opencode auth login`), or Antigravity's CLI (`agy login`).
ReproCrowd reuses that login and never asks for API keys. Claude Code and Codex use your
subscription unless `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `CODEX_API_KEY` is exported in the
launch environment (which bills the API key); API-key providers in OpenCode are billed per use.
On Linux, Antigravity keeps its sign-in in the system keyring (Secret Service over D-Bus), which
the OS sandbox doesn't expose: there sandboxed steps run only with `GEMINI_API_KEY` set (billed per
use), so pick another CLI on Linux for sandboxed steps. On macOS, Antigravity (like Claude Code)
reads its login keychain inside `sandbox-exec` without an API key. To run analyses, install the runtimes the paper
requires (R, Python, Stata, etc.).

### Choosing an AI tool

1. Start the app. The **LLM** button next to Settings shows a light: green when a CLI
   is installed, signed in and run by a profile (OpenCode must also list at least one
   model); yellow when CLIs are installed but none is usable yet (not signed in, sign-in
   not confirmed, no profile runs it), or when the backend couldn't list its profiles;
   red when none is installed. It opens a dialog: at the top the light again, with two
   dropdowns choosing the profile **text parsing** (extracting targets and analysis steps)
   and **code generation** use by default; below, each CLI's state, with a button that
   opens Claude Code's, Codex's or Antigravity's login. T3 Code is listed when installed,
   for its model list only: ReproCrowd has no preset for it, and its steps don't support it.
2. Open a CLI's row (▸) to see the profiles that run it, with their model and effort and
   an **Edit…** button. Out of the box Claude Code runs as `claude-opus` (Opus 5.5, high
   effort) for both text parsing and code generation; Codex uses GPT-6.2-Sol and
   Antigravity Gemini Neon, also at high effort. Claude Code's models are
   offered by version (Opus 5.5, Sonnet 5.5, Haiku 5.5, …), not as "opus"/"sonnet", so a
   run says which version it asked for; Fable models need usage credits on top of a
   subscription. With Claude Code on Amazon Bedrock or Google Vertex AI, set your provider's
   model IDs in the profiles instead. OpenCode offers its free models and the providers you signed in to.
3. **+ Add profile** (or **Edit…**) opens the profile form. Pick the operation (code
   generation or extraction), choose a preset (**Claude Code**, **Codex CLI**,
   **OpenCode**, **Antigravity** or another plain-text CLI) and save. Profiles for any other
   command-line tool are listed under **Other CLIs**, the table's last row. Saving restarts the backend and rolls back automatically
   if startup fails; no model is called while editing.
4. Inside a reproduction, pick a profile and model in steps 2–3 (extraction), step 4/5 (coding agent), and
   step 7 (optional interpretation). For **Descriptive**, choose a model in the assessment directly from the paper. **Show prompt** previews the exact command and prompt
   without running it. Unticking **Allow running the analysis** lets the agent read and edit files
   but not run code (Claude Code: `--disallowedTools Bash`; OpenCode: a permission setting; Codex:
   no shell, read-only file tools; Antigravity: a deny rule for commands). None of these is an OS sandbox; see
   [contracts](docs/contracts.md#providers-small-profiles-one-process-contract).

### Linux notes

The installer checks these and tells you what to do:

- **System libraries.** The app needs GTK 3, NSS, libgbm and ALSA. Desktop
  systems have them; on minimal systems install them with
  `sudo apt install libgtk-3-0 libnss3 libgbm1 libasound2` (`libasound2t64` on
  Ubuntu 24.04 and Debian 13).
- **Ubuntu 23.10 and later** only allow the app's (Chromium's) sandbox with an
  AppArmor profile. There the installer asks for your password once, after
  building, installs the app to `/opt/reprocrowd` (owned by root, so no other
  program can take the place of the binary the profile trusts) and adds
  `/etc/apparmor.d/reprocrowd`. Without the profile the app stops at start with
  "The SUID sandbox helper binary was found, but is not configured correctly".
- **`reprocrowd: command not found`**: the command is in `~/.local/bin`; add
  that folder to your `PATH`.

**In a container** (Docker, Podman), the app needs a display and can't use its
sandbox. Start an X server (e.g. Xvfb, with x11vnc/noVNC to see it) and run
`reprocrowd --no-sandbox`. Give the container more shared memory
(`--shm-size=1g`). Messages about D-Bus and dconf are harmless. Docker on
Apple silicon Macs runs ARM64 Linux, which works like any other Linux.

## Using it

- **Library & starting a reproduction**: your reproductions. **New from DOI** looks up a paper in
  OpenAlex, checks for existing Zenodo records and GitHub pilots, and fetches JATS XML from Europe
  PMC or PLOS. **New from file** starts from a local PDF, DOCX, or Markdown file without JATS XML
  (add the paper's DOI if it has one: it is checked against the file; publishing a local-file
  reproduction needs your declaration that you may share its results, and GitHub pilots need the
  DOI). **Open a package folder…** adds an existing package.
  Adding a DOI can fetch metadata from OpenAlex. AI features, including both automation modes,
  can send paper text and project material to your chosen provider before analysis execution.
  Check that you can share the material with that provider.
- **PDF conversion with Docling**: [Docling](https://github.com/docling-project/docling) preserves
  sections and table structure when reading PDFs (roughly 30 s and 4–6 GB RAM for a 40-page paper
  on Apple silicon). **New from file** offers one-click **Install Docling** (~1.7 GB download, 2 GB
  on disk under `tools/docling`; not available on Intel Macs). A pre-installed `docling` ≥ 2.156 on
  `PATH` is reused automatically; without Docling, PDFs fall back to plain text.
- **What would you like to check?** Choose any combination when you create the paper. Use **Change checks**
  to add or remove a choice later. These choices leave existing evidence and the selection of individual
  results untouched. Use **Add scripts** for author material and **Add data** for inputs both workflows
  should receive. Inside a workflow, step 1 edits that workspace alone. **← Paper** returns to the overview.
  The author workspace (Track A) holds Computational and Descriptive evidence. Recreation has its own workspace (Track B).
  - **Descriptive** compares the paper’s methods with the authors’ scripts, even without data or a working
    runtime. Open the assessment to review the prompt and choose whether to send it to a model.
    This advisory check runs no study code. Adding data leaves its findings current.
  - **Recreation** (default): rebuilds the analysis from the paper's reported methods and data;
    the app supplies selected inputs and excludes the authors' scripts. A working macOS or
    Linux sandbox enforces file restrictions. Without it, including on Windows, each step
    uses a temporary copy that omits the other projects and excluded files. The process can
    still read files elsewhere on the computer, so the report marks blinding as unverified.
    Other projects can stay registered. Recreation refuses to run if its folder contains or
    sits inside another registered package. External editors operate outside these controls.
  - **Computational** discovers the authors' scripts, installs missing R/Python packages outside
    the sandbox (into an isolated per-package library by default), runs scripts inside an OS sandbox
    on macOS and Linux, and discloses runs without one alongside the verdict. The grade counts
    only checked results and shows how many could not be checked. The report also records
    approved repairs and script translations.

  Computational and recreation each have seven steps, from inputs and target selection through execution,
  comparison and reporting. You approve execution separately. Each report explains what was left unchecked.
  The paper overview keeps their evidence separate, including the first recreation and any informed revisions.
  A standalone project with the same DOI stays separate.

  In step 1, **Fetch supplemental materials…** scans paper links (Zenodo, OSF, GitHub, GitLab,
  Figshare) and downloads chosen files. Nothing is downloaded until you choose all, some or none of the
  listed files; files larger than the warning threshold (50 MB, `warn_download_mb` under
  `[downloads]` in the backend configuration, adjustable per fetch) start unticked. A GitHub or GitLab link to a branch, tag, commit or folder
  (`/tree/<ref>/<folder>`, `/commit/<sha>`, `/releases/tag/<tag>`) fetches exactly that, at the
  commit shown in the dialog; a link that names no existing ref, could name several, or points to
  something that isn't repository files (a release asset, an archive) fetches nothing rather than the
  default branch. A link to the repository itself and links to its branches or folders are offered
  separately, and a file they share is downloaded once. Files
  already in the package are never overwritten: a fetched file with a taken name is saved under a
  free name, which the dialog shows before anything is downloaded.
- **Automated workflow** (step 1, below the input files) takes you to the local report. **Review targets first**
  pauses after extraction for your edits. Recreation generates a master script. Computational scans the
  authors' files, configures scripts and mappings, then uses the actual logs to fix failed extractions.
  With execution consent, the app can run unreviewed AI repairs and translations. Consent also covers installing
  missing R and Python packages outside the sandbox. The app uses the OS sandbox when available. Without it, scripts
  run in a temporary copy and can still access other files on this computer. Interpretation and sharing
  stay manual. The [CLI guide](backend/README.md#automated-workflow) and
  [agent skill](.agents/skills/reprocrowd/SKILL.md) use the same `rc automation` workflow.
- **Steps 2–3 (Reader & Table views)**: read the paper alongside extracted target or action cards
  linked to their source passages. Mark sentences, figures, or tables to extract from marked text
  only, or switch to **Table** view to inspect all fields grouped by LLM run. All extracted
  targets start selected. Leave out individual targets or a whole extraction run as needed.
  Follow **What was not checked** in the report to see exclusions and unresolved results.
- **Step 6 (Run & compare)**: in a recreation, the first reveal of a comparison freezes
  the first attempt. You can debug before revealing it. The history keeps unsuccessful
  runs, and the report distinguishes later revisions made with access to the comparison.
  For a Computational check, **Review verdict** lets you endorse the overall assessment after
  checking the method, discrepancies and unchecked results. Individual confirmations are
  optional. Figures still need a separate visual check. Regenerate the report after review.
- **Step 7 (Report, interpretive assessment & sharing)**:
  - **Report & archive**: builds a working `report.html` and a validated Frictionless ZIP.
    Keep the report alongside its linked files. Numerical comparisons go in `comparison.json`.
    The Computational verdict in `verdict.json` says **Judged by AI** when it relies on a
    model’s mapping, blocker, translation or result-affecting repair and the assessment
    remains unreviewed. Attribution appears once in the summary. Each result keeps its provenance in the underlying records.
    For an optional **Interpretive assessment**, choose an audience. **Readers** get the
    implications for the main claims, **Authors** learn whether anything needs
    clarification or correction, and **Reviewers** see how much weight the
    check carries for their assessment of the paper.
    The interpretation brings together the current Computational, Descriptive and Recreation
    findings for the same paper. You can also interpret a Descriptive check on its own,
    without running the code. **Methods only** explains how the scripts compare with
    the paper while leaving numerical reproduction open.
    **Show prompt** previews the request. Generating again replaces the interpretation
    in this package and leaves the checks unchanged.
    Open **Descriptive** directly from the paper or from the computational report to compare the
    reported methods with the authors' scripts in `inputs/`. When the paper has a structured extraction,
    parse supplements too so they enter the check. The local report shows the optional
    interpretation below the summary. **View prompt used** opens the actual request, which
    can include manuscript text, code and logs. The
    [shared template](backend/src/reprocrowd/prompts/interpretation.md) has placeholders
    for the audience instructions and evidence. The ZIP omits the interpretation and request. It can include the
    current descriptive check with paper quotes removed. Track A archives include
    `repairs/patch.json` and, for applied repairs, a replay tool. When originals are omitted,
    use the referenced source files with matching hashes.
  - **Before sharing**, check the paper and version, your permission to share the results
    and included files, and whether you have disclosed changes to the analysis. Rerun after
    editing code or analysis inputs, then regenerate the report and archive. Taking
    responsibility for a submission does not certify individual outputs as human-reviewed.
  - **Pilot on GitHub**: submits a public, **unreviewed** pre-release to
    [forrtproject/reprocrowd-pilots](https://github.com/forrtproject/reprocrowd-pilots) via `gh auth
    login`. Each reproduction gets one issue and each run gets an immutable, SHA-256-verified
    release (copied from your fork by GitHub Actions; retries resume safely). A numeric match is not
    a scientific certificate. See
    [the contract](docs/contracts.md#github-pilots-and-output-licences).
  - **Deposit on Zenodo**: uploads the ZIP as a **draft** with a reserved DOI, listing your
    name (and ORCID iD, if given) as creator metadata. Review the draft on Zenodo before
    publishing. Publishing needs your ORCID iD: you take responsibility for the record, which
    says you entered the iD, as the app does not authenticate it. Publishing registers the DOI
    and makes the record public and permanent: a published record can't be deleted. The ZIP omits the original
    paper files. It can include an annotated PDF from an eligible licensed location. Check the full
    input list before sharing, including unused files and author code. Excluding inputs removes
    their files and input notes. The upload preview shows retained references such as names
    and hashes. To deposit without a paper DOI, add the paper from a local file, confirm its
    title and version, and declare that you have permission to share the results. GitHub
    pilots and the package database require a paper DOI.
- **⚙ Settings**: creator identity (name, ORCID, affiliation), Zenodo server (sandbox by default)
  and keyring-encrypted tokens (`deposit:write`, `deposit:actions`), optional Zenodo community,
  GitHub pilots repository, packages folder, code editor, execution sandbox and package-install
  scope, and backend configuration (profiles, GROBID/Docling, OpenAlex key).

LLM calls and coding agents run the commands configured as profiles (Claude Code by default). The
**LLM** button lists them under each CLI, where **+ Add profile** and **Edit…** change them without
writing TOML. Selecting a model never switches profiles silently.
Master scripts and original code run using your installed R, Python, or Stata runtimes.

When something goes wrong unexpectedly, a banner under the header says so in one line. **Details**
shows the raw error and the end of the activity log, with **Report on GitHub…** (opens a prefilled
issue in your browser, with your home folder and common secrets masked; opening it hands the text to GitHub, but no
issue is created until you check it and submit it there),
**Copy**, and **Show the log file**. The activity log is `logs/reprocrowd.log` in the app's data
folder (see below): it keeps app starts and ends, errors, and the backend's output across restarts,
so an error can be looked into after the app was closed (Help → Show Activity Log). It rolls over to
`reprocrowd.1.log` at 5 MB.

See [docs/contracts.md](docs/contracts.md) for printed-precision comparison, recreation versus
original-code tracks, interpretive assessment, descriptive reproducibility checks, sandboxing, and provider contracts.

## How it fits together

```
backend/        ReproCrowd backend (FastAPI service + `rc` CLI); see backend/README.md
docs/           contracts and research notes shared by backend and desktop
desktop/        the Electron app (paths below are relative to it):
src/main/       Electron main process
  index.ts        windows, app:// protocol, IPC, quit guard for active jobs
  backend.ts      launches bundled or dev backend on a free port; manages backend.toml
  service.ts      backend HTTP client (RFC 9457 problem+json errors)
  api.ts          UI IPC handlers: library, settings, package actions, Zenodo, GitHub pilots
  defaults.ts     the starting configuration and profile fields, built in from backend/
  compat.ts       the backend API version this app needs
  settings.ts     settings.json and keyring-encrypted Zenodo tokens (safeStorage)
  profiles.ts     TOML profile and sandbox/install-scope edits with backup and rollback
  models.ts       detected CLI model discovery and login checks
  docling.ts      one-click Docling installer and version detection
  confirm.ts      pre-run confirmation dialogs and tool-config checks
  updater.ts      GitHub Releases update checks and notifications
src/preload/    sandboxed IPC bridge: call(method, args), pathForFile(file)
src/renderer/   Vite frontend (library.ts, package.ts, repro/*, settings.ts, profiles.ts)
resources/      app icon, logo, and bundled example packages
scripts/        build.mjs, bundle-backend.mjs, install.sh, sign-mac.sh
test/           contracts.mjs, e2e.mjs, quit-early.mjs, smoke.mjs
```

The test scripts set `REPROCROWD_HIDDEN=1`: the app's windows render (and can be
screenshotted) without appearing, and on macOS it gets no Dock icon or focus. On Linux they
render offscreen, because a window that is never shown gets too few frames for Playwright's clicks.

The backend is chosen at start: Settings → Backend (Advanced: start command); else the
bundled Python runtime (`desktop/build/backend`, or `resources/backend` when
packaged); else, in a development checkout, `uv run --project backend`. The app's data (settings, tokens, backend config, the
package registry, per-package UI state, the activity log) lives in Electron's userData folder
(`~/.config/ReproCrowd` on Linux; `REPROCROWD_USER_DATA` overrides).

## Build

Run these commands in `desktop/`. If you are updating a checkout from before the directory
move, reinstall dependencies here and rebuild any bundled backend you use. Run `uv` commands
that specify `--project backend` from the repository root.

```sh
npm ci
npm start                 # build and run (uses ../backend through uv if no bundled backend exists)
npm run bundle-backend    # build/backend: standalone Python with reprocrowd installed
npm run dist              # installers for this system in dist/ (with bundled backend)
npm run test:contracts    # fast unit and contract checks (no Electron)
npm run test:paper-checks # offline Electron paper workflow after build (python3 and OS sandbox)
npm run test:track-a      # offline Electron check after build on macOS/Linux only (python3, Rscript and OS sandbox)
node test/e2e.mjs         # end-to-end suite (after npm run build)
node test/quit-early.mjs  # early-quit check (or pass a packaged binary path)
node test/smoke.mjs       # offline check of packaged app in dist/ (after npm run dist)
npm run test:backend      # backend test suite (pytest)
npm run schemas           # regenerate tracked schemas in ../backend/schemas
```

## Checking Windows, macOS and Linux before merging

The test workflow runs on every pull request, on Linux only. To check that the
packaged app works on all three systems, add the label `build-all` to the pull
request. The Release workflow then builds the installers on each system and runs
`desktop/test/smoke.mjs` twice: on the unpacked app, and on the copy its installer puts in
place (NSIS installer, dmg, AppImage). The check starts the app, opens a bundled
example, creates a reproduction from a local paper, runs a small Python analysis,
builds the report and ZIP, and quits, all without network access. It runs again
after each later push and takes about 5 minutes.

Do this before merging changes to packaging, `desktop/package.json` or the lock files,
`desktop/src/main/`, `desktop/scripts/` or the backend's dependencies. You can also run the Release
workflow by hand on any branch from the Actions tab; that builds without releasing.

## Releases and updates

Bump `version` in desktop/package.json, commit, and push a tag `v<version>`. If `backend/` changed
since the previous tag, raise the backend's own version too (`backend/pyproject.toml`,
`backend/src/reprocrowd/__init__.py`, then `uv lock` in `backend/`): packages record which backend
wrote them, and the release fails if the version stayed the same. The Release
workflow builds the Windows installer, the Linux AppImage and the macOS dmg and
attaches them to a GitHub Release. Installed copies check that release a little
after start (Settings → Updates; Help → Check for Updates…):

- Windows (installer) and Linux (AppImage) download the new version and install it on restart.
- macOS and Linux installs from `desktop/scripts/install.sh` are told about the new version and where
  to get it. On macOS the updater always works this way (`desktop/src/main/updater.ts`); installing
  updates itself would need a Developer ID signature and a change to the updater.
- The Windows installer isn't code-signed, and the macOS app is signed but not notarised. On
  Windows, SmartScreen asks first ("More info → Run anyway"). On macOS (Apple silicon only), use
  System Settings → Privacy & Security → Open Anyway, or if macOS reports the app as "damaged", run
  `xattr -cr /Applications/ReproCrowd.app`.
- Released macOS builds are signed with an Apple Development certificate (`desktop/scripts/sign-mac.sh`)
  stored in the `mac-signing` environment (`MAC_SIGNING_P12_BASE64`, `MAC_SIGNING_P12_PASSWORD`,
  restricted to `main` and `v*` tags) so the Team ID stays stable and Keychain access ("ReproCrowd
  Safe Storage") persists across updates. Builds from other branches stay ad-hoc signed, and a tag
  release fails without the certificate. Renew before 20 November 2027 in Xcode (Settings → Accounts →
  Manage Certificates), export with Apple's WWDR G3 intermediate as `.p12`, and update both secrets.
- Development checkouts skip update checks. Set `REPROCROWD_UPDATES=off` to disable checks or
  `REPROCROWD_UPDATE_SERVER=<url>` to test against a local server (see `desktop/src/main/updater.ts`).

## Shared backend and interfaces

Make service and CLI changes in [backend/](backend/README.md) and Electron changes in
`desktop/`. Update the [contracts](docs/contracts.md), [tracked schemas](backend/schemas/),
CLI and affected clients in the same pull request.

The [monorepo plan](https://github.com/forrtproject/reprocrowd-app/issues/239) makes
`backend/` the shared source of truth. Routine changes here no longer require a
`git subtree` pull or push. The backend was imported with its history from the standalone
`reprocrowd-cli` repository used by the Zotero plugin. If a change also needs to reach
that separate checkout, coordinate with its maintainers and see the
[original sync commands](https://github.com/forrtproject/reprocrowd-app/blob/165951a666480e052aed64163dedb2c30d5d8950/README.md#L283-L289).

## License

The app's source code is MIT ([LICENSE](LICENSE)). Reproduction outputs are licensed separately and
recorded per file in `licenses.json`: metadata is CC0-1.0; reports, figures, and outputs are
CC-BY-4.0 for ReproCrowd's own contributions. Article quotations and original figures retain their
source terms. The shareable report identifies cited passages by hash. An annotated PDF is included
under its source licence when the app can obtain a readable PDF at an eligible OpenAlex location.
Outputs computed from third-party data remain subject to the data’s terms, and new analysis code uses `[licensing] code` (MIT by default). See the
[archive contract](docs/contracts.md#shareable-archives).
