// In-canvas New reproduction page (#new): unified DOI + local file form with OpenAlex lookup, JATS check,
// pilot/Zenodo notices, auto DOI detection, Docling panel, aria-disabled createGate(), Cancel, startOver,
// and upfront-only Step by step vs. Full AI run mode choice.
import { ApiError, host, JATS_ONLY, type DoclingStatus, type JatsAvailability, type PilotRecord, type Work, type ZenodoRecord } from "./api";
import type { EarlierReproduction } from "./library";
import { withProgress } from "./progress";
import type { AppShell } from "./shell";
import { choose, esc, pilotLabel, showError } from "./util";

export type RunIntent = "step" | "auto";
const RUN_INTENT_PREFIX = "reprocrowd.runIntent.";

/** Persist the upfront run mode choice for a newly created paper folder so the paper/workflow honours it on open. */
export function setRunIntent(folder: string, mode: RunIntent): void {
  try {
    localStorage.setItem(RUN_INTENT_PREFIX + folder, mode);
  } catch {
    /* ignore storage errors */
  }
}

export function getRunIntent(folder: string): RunIntent | null {
  try {
    const v = localStorage.getItem(RUN_INTENT_PREFIX + folder);
    return v === "auto" || v === "step" ? v : null;
  } catch {
    return null;
  }
}

export function clearRunIntent(folder: string): void {
  try {
    localStorage.removeItem(RUN_INTENT_PREFIX + folder);
  } catch {
    /* ignore */
  }
}

const busyLine = (text: string, cls = "muted") =>
  `<span class="${cls} busy-line"><span class="spinner" aria-hidden="true"></span> ${text}</span>`;

const startOverHint = (e: EarlierReproduction) =>
  `<p class="notice small">Nothing is carried over from “${esc(e.title)}”, which stays as it is: the paper is read again, and its targets, plan and analysis are made anew. The new reproduction records the earlier one.</p>`;

function createGate(form: HTMLElement, button: HTMLButtonElement, err: (msg: string) => void, blocker: () => string) {
  let shown = "";
  const recheck = () => {
    const reason = blocker();
    button.setAttribute("aria-disabled", String(!!reason));
    if (shown && reason !== shown) err((shown = ""));
  };
  form.addEventListener("input", recheck);
  form.addEventListener("change", recheck);
  recheck();
  return {
    recheck,
    stop(): string {
      shown = blocker();
      if (shown) err(shown);
      return shown;
    },
    fail(msg: string) {
      shown = "";
      err(msg);
    },
  };
}

function mountDoclingPanel(p: HTMLElement, signal: AbortSignal) {
  let timer: number | undefined;
  const clock = (ms: number) => `${Math.floor(ms / 60000)}:${String(Math.floor(ms / 1000) % 60).padStart(2, "0")}`;
  const fill = (ms: number) => 0.05 + 0.9 * (1 - Math.exp(-ms / 150_000));
  const show = (st: DoclingStatus) => {
    if (signal.aborted) return;
    p.hidden = false;
    if (st.available && !st.running) {
      p.className = "nf-pdf ready";
      p.innerHTML = `<span class="ok-mark">✓</span> PDFs are read with Docling, which keeps sections and tables’ rows and columns.`;
    } else if (st.running) {
      p.className = "nf-pdf box";
      const segs = Array.from({ length: st.steps }, (_, i) =>
        i + 1 < st.stepNo ? `<span class="done"></span>`
          : i + 1 === st.stepNo ? `<span class="now" style="--pct: ${(fill(st.stepElapsed) * 100).toFixed(1)}%"></span>` : "<span></span>",
      ).join("");
      const pct = Math.round(((st.stepNo - 1 + fill(st.stepElapsed)) / st.steps) * 100);
      p.innerHTML = `<h4>Installing Docling</h4>
        <div class="progress"><div class="progress-bar" role="progressbar" aria-label="Installing Docling" aria-valuemin="0" aria-valuemax="100"
            aria-valuenow="${pct}" aria-valuetext="${esc(`Step ${st.stepNo} of ${st.steps}: ${st.step ?? ""}`)}">${segs}</div>
          <p class="progress-label"><span class="spinner"></span><span class="progress-name">${esc(st.step ?? "")}…</span>
            <span class="muted">step ${st.stepNo} of ${st.steps} · ${clock(st.elapsed)}</span></p></div>
        <p class="hint">You can carry on or leave this page; PDFs use Docling as soon as it’s ready.
          <button type="button" class="ghost" data-dl="cancel">Cancel</button></p>`;
    } else {
      p.className = "nf-pdf box";
      p.innerHTML = `<h4>Preserve PDF tables with Docling</h4>
        <p>Without Docling, PDFs are read as plain text and tables lose their structure (DOCX and Markdown don’t need it).</p>`
        + (st.oldCommand
          ? `<p class="hint">Found <code>docling</code> ${esc(st.oldCommand)}, which is older than ${esc(st.minVersion)}. Upgrade with <code>uv tool upgrade docling</code> and restart${st.canInstall ? ", or install Docling here" : ""}.</p>`
          : "")
        + (st.configured
          ? `<p class="hint">Your custom <code>[converters.docling] argv</code> in Settings → Backend cannot run. Fix or remove it there to install Docling here.</p>`
          : st.canInstall
          ? `<p class="row"><button type="button" class="primary" data-dl="install">Install Docling</button><span class="hint">~1.7 GB download · 5–10 min · no restart</span></p>`
          : st.oldCommand ? "" : `<p class="hint">Install with <code>uv tool install docling</code>, then restart ReproCrowd.</p>`)
        + (st.error ? `<details class="warn-inline"><summary>${/Connection refused|ProxyError|ConnectError|Name or service|nodename|timed out|getaddrinfo|Network is unreachable/i.test(st.error)
            ? "Download failed: check your internet connection or proxy and try again."
            : "Install didn’t finish. Try again or see the log."}</summary><pre class="mono">${esc(st.error.slice(-1500))}</pre></details>` : "");
    }
    window.clearTimeout(timer);
    if (st.running && !signal.aborted) timer = window.setTimeout(refresh, 1000);
  };
  let running = false;
  const refresh = () => host.doclingStatus()
    .then((st) => { running = st.running; show(st); })
    .catch(() => { window.clearTimeout(timer); if (running && !signal.aborted) timer = window.setTimeout(refresh, 2000); });
  p.addEventListener("click", async (e) => {
    const act = (e.target as HTMLElement).closest<HTMLButtonElement>("[data-dl]")?.dataset.dl;
    if (act === "install") await host.installDocling().catch((err) => showError("Installing Docling", err));
    else if (act === "cancel") await host.cancelDoclingInstall().catch(() => {});
    if (act) refresh();
  });
  signal.addEventListener("abort", () => window.clearTimeout(timer));
  refresh();
}

export interface NewReproOptions {
  earlier?: EarlierReproduction;
  initialMode?: "doi" | "file";
  initialDoi?: string;
  onCancel: () => void;
  onCreated: (folder: string) => void;
}

export function renderNewRepro(shell: AppShell, opts: NewReproOptions): () => void {
  const earlier = opts.earlier;
  const ac = new AbortController();
  let mode: "doi" | "file" = opts.initialMode ?? (earlier && !earlier.doi ? "file" : "doi");
  let runIntent: RunIntent = "step";

  document.title = earlier ? "Start a new reproduction — ReproCrowd" : "New reproduction — ReproCrowd";
  shell.mobileTitle.textContent = earlier ? "Start over" : "New reproduction";
  shell.mobileStatus.textContent = "";
  shell.sidebar.setScope(null, { activeNew: true });

  shell.thread.innerHTML = `
    <div class="rc-new">
      <div class="new-head">
        <h1>${earlier ? "Start a new reproduction of this paper" : "New reproduction"}</h1>
        <p class="m">Start from a paper’s DOI (OpenAlex metadata and JATS XML) or a local PDF, DOCX, or Markdown file. Choose once how you want the workflow to run.</p>
      </div>
      ${earlier ? startOverHint(earlier) : ""}
      <form id="nr-form" class="nr-form" novalidate>
        <div class="sep">Paper source</div>
        <div class="nr-tabs" role="tablist" aria-label="Paper source">
          <button type="button" role="tab" data-nr-tab="doi" aria-selected="${mode === "doi"}">From DOI</button>
          <button type="button" role="tab" data-nr-tab="file" aria-selected="${mode === "file"}">From local file</button>
        </div>

        <div id="nr-doi-pane" ${mode === "doi" ? "" : "hidden"}>
          <label class="nr-field">Paper DOI
            <span class="row">
              <input name="doi" placeholder="10.1371/journal.pbio.1002106 or https://doi.org/…" spellcheck="false" autocomplete="off" />
              <button type="button" id="nr-lookup">Look up</button>
            </span>
          </label>
          <p class="hint">Looks up metadata in OpenAlex and checks Europe PMC / PLOS for JATS XML.</p>
        </div>

        <div id="nr-file-pane" ${mode === "file" ? "" : "hidden"}>
          <label class="nr-field">Paper file
            <span class="row">
              <input name="file" placeholder="paper.pdf, paper.docx, or paper.md" spellcheck="false" />
              <button type="button" id="nr-file">Choose…</button>
            </span>
          </label>
          <label class="nr-field"><span>Paper DOI <span class="m nr-opt">(optional; auto-detected when present)</span></span>
            <span class="row">
              <input name="file-doi" placeholder="10.1371/journal.pbio.1002106 or https://doi.org/…" spellcheck="false" autocomplete="off" />
              <button type="button" id="nr-file-lookup">Look up</button>
            </span>
          </label>
          <p id="nr-doi-note" class="hint" hidden></p>
          <div class="nf-pdf-wrap" hidden><div class="nf-pdf" hidden></div></div>
          <details class="small m nr-disclosure"><summary>About the DOI and sharing</summary>
            ReproCrowd checks the DOI against the file and links published reproductions to the paper. Publishing requires permission to share the results. The paper file stays out of deposits.
          </details>
        </div>

        <div id="nr-work" class="work-box" hidden></div>
        <div id="nr-jats" hidden></div>
        <div id="nr-records" hidden></div>

        <div class="sep">Folder</div>
        <label class="nr-field">Reproduction folder
          <span class="row">
            <input name="folder" spellcheck="false" />
            <button type="button" id="nr-folder">Choose…</button>
          </span>
        </label>
        <p class="hint">A new or empty folder that will hold this reproduction, its extracted snapshot, and its evidence.</p>

        <div class="sep">Run mode</div>
        <fieldset class="nr-mode-group">
          <legend class="sr-only">How should this reproduction run?</legend>
          <label class="nr-mode-card" data-mode-card="step">
            <input type="radio" name="runMode" value="step" checked />
            <span class="nr-mode-body">
              <b>Step by step</b>
              <span class="sm m">Inspect and review each stage yourself before moving on. You can adjust targets, plans, and scripts as you go.</span>
            </span>
          </label>
          <label class="nr-mode-card" data-mode-card="auto">
            <input type="radio" name="runMode" value="auto" />
            <span class="nr-mode-body">
              <b>Full AI</b>
              <span class="sm m">Run the workflow end-to-end once you select checks and approve execution. You can interrupt at any time; editing results afterwards voids the Pure AI badge.</span>
            </span>
          </label>
        </fieldset>
        <p class="hint">Chosen upfront for this reproduction. There is no mode toggle in the sidebar once it starts.</p>

        <div class="nd-progress" hidden></div>
        <p class="nd-error warn-inline" role="alert" hidden></p>
        <div class="nr-actions">
          <button type="button" id="nr-cancel">Cancel</button>
          <button type="submit" id="nr-create" class="primary">Create</button>
        </div>
      </form>
    </div>`;

  const form = shell.thread.querySelector<HTMLFormElement>("#nr-form")!;
  const q = <T extends HTMLElement = HTMLInputElement>(s: string) => form.querySelector<T>(s)!;
  const doiPane = q<HTMLElement>("#nr-doi-pane");
  const filePane = q<HTMLElement>("#nr-file-pane");
  const doiIn = q("[name=doi]");
  const fileIn = q("[name=file]");
  const fileDoiIn = q("[name=file-doi]");
  const folderIn = q("[name=folder]");
  const createBtn = q<HTMLButtonElement>("#nr-create");
  const cancelBtn = q<HTMLButtonElement>("#nr-cancel");
  const doiNote = q<HTMLElement>("#nr-doi-note");
  const workBox = q<HTMLElement>("#nr-work");
  const jatsBox = q<HTMLElement>("#nr-jats");
  const recBox = q<HTMLElement>("#nr-records");
  const progressBox = q<HTMLElement>(".nd-progress");

  let work: Work | undefined;
  let jats: JatsAvailability | undefined;
  let folderTouched = false;
  let doiTouched = false;
  let autoDetectedDoi = "";
  let lookedUpDoi = "";
  let seq = 0;
  let detectSeq = 0;
  let looking = false;
  let detecting = false;
  let busy = false;

  const activeDoiInput = () => (mode === "doi" ? doiIn : fileDoiIn);
  const err = (msg: string) => {
    const el = q<HTMLElement>(".nd-error");
    el.textContent = msg;
    el.hidden = !msg;
    if (msg) el.scrollIntoView({ block: "nearest" });
  };

  const gate = createGate(form, createBtn, err, () => {
    if (busy) return "Already creating this reproduction. Cancel stops it.";
    if (mode === "doi") {
      const raw = doiIn.value.trim();
      if (!raw) return "Enter the paper’s DOI first.";
      if (raw !== lookedUpDoi) return "Look up this DOI first (Look up, or Enter).";
      if (looking) return "Still looking up this DOI. Create works once its JATS XML is found.";
      if (!work) return "This DOI couldn’t be looked up (see above). Check it and look it up again.";
      if (!jats) return "Couldn’t check whether this paper has JATS XML (see above). Try again.";
      if (!jats.available) return "No JATS XML is available for this DOI. Switch to From local file to use a PDF, DOCX, or Markdown file.";
    } else {
      if (!fileIn.value.trim()) return "Choose the paper file first.";
      if (detecting) return "Still checking this file for a DOI. Create works once the check finishes.";
    }
    if (!folderIn.value.trim()) return "Choose a folder for the reproduction.";
    return "";
  });

  const syncModeCards = () => {
    form.querySelectorAll<HTMLElement>("[data-mode-card]").forEach((card) => {
      card.classList.toggle("selected", card.dataset.modeCard === runIntent);
    });
  };
  syncModeCards();
  form.querySelectorAll<HTMLInputElement>('input[name="runMode"]').forEach((r) => {
    r.addEventListener("change", () => {
      if (r.checked) {
        runIntent = r.value === "auto" ? "auto" : "step";
        syncModeCards();
      }
    });
  });

  const suggestFolder = async (seed?: string) => {
    if (folderTouched) return;
    const base = seed?.trim() || work?.doi || activeDoiInput().value.trim() || fileIn.value.trim().split(/[\\/]/).pop()?.replace(/\.[^.]+$/, "") || "paper";
    const suggested = await host.suggestFolder(base, earlier?.id).catch(() => folderIn.value);
    if (!folderTouched && !ac.signal.aborted) folderIn.value = suggested;
    gate.recheck();
  };

  const setDoiNote = (msg: string, working = false) => {
    doiNote.innerHTML = working ? busyLine(esc(msg), "") : esc(msg);
    doiNote.hidden = !msg;
  };

  const renderRecords = async (doi: string, n: number) => {
    const [records, pilots] = await Promise.all([
      host.zenodoRecords(doi).catch(() => [] as ZenodoRecord[]),
      host.pilotRecords(doi).catch(() => [] as PilotRecord[]),
    ]);
    if (ac.signal.aborted || n !== seq || !(records.length || pilots.length)) return;
    recBox.hidden = false;
    const zenodo = records.length
      ? `Already on Zenodo: ${records.length} ReproCrowd record${records.length > 1 ? "s" : ""} for this paper — ${records.map((r) => `<a href="#" data-url="${esc(r.url)}">${esc(r.creators.join("; ") || "record")}, ${esc(r.published ?? "")}</a>`).join(" · ")}.`
      : "";
    const github = pilots.length
      ? `Pilots on GitHub (unreviewed): ${pilots.length} reproduction${pilots.length > 1 ? "s" : ""} of this paper — ${pilots.map((p) => `<a href="#" data-url="${esc(p.url)}">${pilotLabel(p)}</a>`).join(" · ")}.`
      : "";
    recBox.innerHTML = `<p class="notice small">${[zenodo, github].filter(Boolean).join("<br>")} You can still make your own.</p>`;
    recBox.querySelectorAll<HTMLElement>("[data-url]").forEach((a) =>
      a.addEventListener("click", (e) => {
        e.preventDefault();
        host.openUrl(a.dataset.url!);
      }),
    );
  };

  const renderWorkCard = (w: Work) => {
    workBox.innerHTML = `<b class="serif">${esc(w.title ?? "(no title)")}</b><br><span class="small">${esc(w.authors.slice(0, 5).join(", "))}${w.authors.length > 5 ? " et al." : ""}${w.year ? ` (${w.year})` : ""}${w.venue ? ` · <i>${esc(w.venue)}</i>` : ""}</span>
      <br><span class="small muted">${w.open_access ? "Open access" : "Not open access"}${w.license ? ` · licence ${esc(w.license)}` : ""}</span>`;
  };

  const clearLookupState = () => {
    seq++;
    detectSeq++;
    looking = false;
    detecting = false;
    lookedUpDoi = "";
    work = jats = undefined;
    workBox.hidden = jatsBox.hidden = recBox.hidden = true;
    setDoiNote("");
  };

  const switchMode = (next: "doi" | "file", carryDoi?: string) => {
    clearLookupState();
    mode = next;
    doiPane.hidden = next !== "doi";
    filePane.hidden = next !== "file";
    form.querySelectorAll<HTMLButtonElement>("[data-nr-tab]").forEach((t) => {
      t.setAttribute("aria-selected", String(t.dataset.nrTab === next));
    });
    if (next === "file") {
      q(".nf-pdf-wrap").hidden = !/\.pdf$/i.test(fileIn.value.trim());
      if (carryDoi) {
        fileDoiIn.value = carryDoi;
        autoDetectedDoi = "";
        doiTouched = true;
        void lookupDoi();
      }
    } else if (doiIn.value.trim()) {
      void lookupDoi();
    }
    gate.recheck();
  };

  form.querySelectorAll<HTMLButtonElement>("[data-nr-tab]").forEach((tab) => {
    tab.addEventListener("click", () => {
      const next = tab.dataset.nrTab as "doi" | "file";
      if (next !== mode) switchMode(next);
    });
  });

  async function lookupDoi() {
    const raw = activeDoiInput().value.trim();
    if (!raw) {
      lookedUpDoi = "";
      work = jats = undefined;
      workBox.hidden = jatsBox.hidden = recBox.hidden = true;
      gate.recheck();
      return;
    }
    if (raw === lookedUpDoi) return;
    lookedUpDoi = raw;
    const n = ++seq;
    looking = true;
    work = jats = undefined;
    workBox.hidden = false;
    jatsBox.hidden = recBox.hidden = true;
    workBox.innerHTML = busyLine(`Looking up ${esc(raw)} in OpenAlex…`);
    gate.recheck();
    try {
      const resolved = await host.lookupDoi(raw);
      if (ac.signal.aborted || n !== seq) return;
      work = resolved;
      renderWorkCard(resolved);
      err("");
      void suggestFolder(resolved.doi);
      if (mode === "doi") {
        jatsBox.hidden = false;
        jatsBox.innerHTML = `<p>${busyLine("Checking for the article’s JATS XML…", "muted small")}</p>`;
        try {
          const avail = await host.jatsAvailability(resolved.doi);
          if (ac.signal.aborted || n !== seq) return;
          jats = avail;
          if (!avail.available) {
            jatsBox.innerHTML = `<div class="refusal"><b>No JATS XML available for this DOI.</b> ${esc(JATS_ONLY)}<br><span class="small">${esc(avail.reason ?? "")}</span>
              <p style="margin-top:8px"><button type="button" id="nr-use-file">Use a local PDF / file with this DOI…</button></p></div>`;
            jatsBox.querySelector("#nr-use-file")?.addEventListener("click", () => switchMode("file", resolved.doi));
            return;
          }
          jatsBox.innerHTML = `<p class="ok small">✓ JATS XML available from ${esc(avail.source ?? "Europe PMC")}${avail.pmcid ? ` (${esc(avail.pmcid)})` : ""}.</p>`;
          looking = false;
          gate.recheck();
        } catch (e) {
          if (ac.signal.aborted || n !== seq) return;
          jatsBox.innerHTML = `<p class="warn-soft small">Couldn’t check for JATS XML: ${esc((e as Error).message)} <a href="#" id="nr-retry">Try again</a></p>`;
          jatsBox.querySelector("#nr-retry")?.addEventListener("click", (ev) => {
            ev.preventDefault();
            lookedUpDoi = "";
            void lookupDoi();
          });
          return;
        }
      }
      void renderRecords(resolved.doi, n);
    } catch (e) {
      if (ac.signal.aborted || n !== seq) return;
      workBox.innerHTML = `<span class="warn-inline">${esc((e as Error).message)}</span>`;
      if (earlier && mode === "doi") {
        workBox.insertAdjacentHTML("beforeend", `<p style="margin-top:8px"><button type="button" id="nr-offer-file">Use a local PDF / file with this DOI…</button></p>`);
        workBox.querySelector("#nr-offer-file")?.addEventListener("click", () => switchMode("file", raw));
      }
    } finally {
      if (n === seq) looking = false;
      gate.recheck();
    }
  }

  const clearAutoDoi = () => {
    if (autoDetectedDoi && fileDoiIn.value.trim() === autoDetectedDoi) fileDoiIn.value = "";
    autoDetectedDoi = "";
    if (!doiTouched) {
      seq++;
      looking = false;
      lookedUpDoi = "";
      work = undefined;
      workBox.hidden = recBox.hidden = true;
    }
  };

  async function detectFromFile(filePath: string) {
    const p = filePath.trim();
    if (doiTouched) return;
    clearAutoDoi();
    const n = ++detectSeq;
    if (!p) {
      detecting = false;
      setDoiNote("");
      gate.recheck();
      return;
    }
    detecting = true;
    setDoiNote("Checking the file for a DOI…", true);
    gate.recheck();
    try {
      const res = await host.detectDoi(p);
      if (ac.signal.aborted || n !== detectSeq || doiTouched) return;
      if (res.doi) {
        autoDetectedDoi = res.doi;
        fileDoiIn.value = res.doi;
        setDoiNote(res.source === "pdf_metadata"
          ? "Detected from PDF metadata. Edit or clear if incorrect."
          : "Detected from the opening text. Edit or clear if incorrect.");
        lookedUpDoi = "";
        void lookupDoi();
      } else {
        autoDetectedDoi = "";
        setDoiNote("No DOI detected in this file. Add one above if this is a published paper, or leave blank for a draft.");
      }
    } catch {
      if (!ac.signal.aborted && n === detectSeq && !doiTouched) setDoiNote("");
    } finally {
      if (n === detectSeq) detecting = false;
      gate.recheck();
    }
  }

  q("#nr-lookup").addEventListener("click", () => { lookedUpDoi = ""; void lookupDoi(); });
  q("#nr-file-lookup").addEventListener("click", () => { lookedUpDoi = ""; void lookupDoi(); });
  for (const input of [doiIn, fileDoiIn]) {
    input.addEventListener("change", () => void lookupDoi());
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        void lookupDoi();
      }
    });
  }
  fileDoiIn.addEventListener("input", () => {
    doiTouched = true;
    autoDetectedDoi = "";
    setDoiNote("");
    if (fileDoiIn.value.trim() !== lookedUpDoi) {
      lookedUpDoi = "";
      seq++;
      work = undefined;
      if (!fileDoiIn.value.trim()) workBox.hidden = recBox.hidden = true;
    }
  });
  fileIn.addEventListener("input", () => {
    q(".nf-pdf-wrap").hidden = !/\.pdf$/i.test(fileIn.value.trim());
    gate.recheck();
  });
  fileIn.addEventListener("change", () => {
    const p = fileIn.value.trim();
    if (p) void detectFromFile(p);
  });
  q("#nr-file").addEventListener("click", async () => {
    const f = await host.chooseFile();
    if (!f || ac.signal.aborted) return;
    fileIn.value = f;
    q(".nf-pdf-wrap").hidden = !/\.pdf$/i.test(f);
    if (!fileDoiIn.value.trim() || fileDoiIn.value.trim() === autoDetectedDoi) {
      doiTouched = false;
      clearAutoDoi();
      detectSeq++;
      detecting = true;
      setDoiNote("Checking the file for a DOI…", true);
    }
    gate.recheck();
    await suggestFolder((doiTouched ? work?.doi : undefined) || f.split(/[\\/]/).pop()?.replace(/\.[^.]+$/, "") || "paper");
    gate.recheck();
    void detectFromFile(f);
  });
  folderIn.addEventListener("input", () => {
    folderTouched = true;
    gate.recheck();
  });
  q("#nr-folder").addEventListener("click", async () => {
    const dir = await host.chooseFolder(folderIn.value);
    if (dir && !ac.signal.aborted) {
      folderIn.value = dir;
      folderTouched = true;
      gate.recheck();
    }
  });

  mountDoclingPanel(q<HTMLElement>(".nf-pdf"), ac.signal);

  const prefillDoi = opts.initialDoi ?? earlier?.doi ?? "";
  if (prefillDoi) {
    doiIn.value = prefillDoi;
    fileDoiIn.value = prefillDoi;
    if (earlier) {
      doiIn.readOnly = true;
      fileDoiIn.readOnly = true;
    }
    doiTouched = true;
    void lookupDoi();
  }
  void suggestFolder(prefillDoi || undefined);

  cancelBtn.addEventListener("click", () => {
    if (busy) {
      cancelBtn.disabled = true;
      cancelBtn.textContent = "Cancelling…";
      void host.cancelText().catch(() => {});
      return;
    }
    opts.onCancel();
  });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (gate.stop()) return;
    busy = true;
    const locked = [...form.querySelectorAll<HTMLInputElement | HTMLButtonElement>("input, button[type=button]")].filter(
      (x) => x !== cancelBtn && !x.disabled,
    );
    locked.forEach((x) => (x.disabled = true));
    createBtn.textContent = "Creating…";
    gate.recheck();
    err("");
    try {
      const result = await withProgress(progressBox, mode === "doi"
        ? host.createPaper({ doi: work!.doi, folder: folderIn.value.trim(), startsOver: earlier?.id })
        : host.createPaper({ path: fileIn.value.trim(), folder: folderIn.value.trim(), doi: (work?.doi ?? fileDoiIn.value.trim()) || undefined, startsOver: earlier?.id }));
      setRunIntent(result.folder, runIntent);
      if (result.notes?.length) {
        await choose("The paper’s text", result.notes.map((n) => `<p>${esc(n)}</p>`).join(""), [["ok", "Open the paper", "primary"]]);
      }
      opts.onCreated(result.folder);
    } catch (e2) {
      if (e2 instanceof ApiError && e2.code === "cancelled") {
        opts.onCancel();
        return;
      }
      gate.fail((e2 as Error).message);
    } finally {
      busy = false;
      cancelBtn.disabled = false;
      cancelBtn.textContent = "Cancel";
      createBtn.textContent = "Create";
      locked.forEach((x) => (x.disabled = false));
      gate.recheck();
    }
  });

  if (!earlier) {
    (mode === "doi" ? doiIn : fileIn).focus();
  }

  return () => ac.abort();
}
