// Paper dossier view inside the unified editorial shell (#paper=<folder>).
// Shows Paper-First header (with sticky mini-header), Materials, explicit Extraction stage, and Checks.
// The paper-scoped sidebar shows ONLY "← Home" + section outline (no repeated title, no mode toggle).
import { ApiError, host } from "./api";
import { groupProvenanceMode, libraryGroupKey } from "./library-list";
import { getRunIntent } from "./new-repro";
import { bindPaperHeader, extractMetaFields, paperHeaderHtml, type PaperHeaderInfo } from "./paper-header";
import { mountShell } from "./shell";
import { startUpdateBanner, syncSandboxRibbon } from "./shell-chrome";
import type { SidebarStage } from "./sidebar";
import type { Check, ExtractionStatus, Paper, ProvenanceMode } from "./types";
import { confirmDialog, esc, modal, showError } from "./util";

const checks: { key: Check; title: string; question: string; needs: string }[] = [
  { key: "computational", title: "Computational", question: "Do the authors’ scripts reproduce the results?", needs: "Scripts, required inputs and a suitable runtime. You approve execution separately." },
  { key: "descriptive", title: "Descriptive", question: "Do the scripts implement the methods described?", needs: "Paper and scripts only. An optional AI assessment that runs no study code." },
  { key: "recreation", title: "Recreation", question: "Can an independent analysis recover the results?", needs: "Paper and study data. The authors’ implementation stays separate." },
];

/** Statuses that ask the person to act (paused, failed and interrupted are the automated workflow's, named as its card names them). */
const WARN = new Set(["blocked", "stale", "paused", "failed", "interrupted"]);

/** Short digest suffix for display (e.g. "sha256:abcdef0123..." -> "abcdef01"). */
export function shortSha(sha?: string | null): string {
  if (!sha) return "";
  return sha.replace(/^sha256:/, "").slice(0, 8);
}

/** Display metadata for the paper-level extraction stage badge. */
export function extractionBadge(ext: ExtractionStatus): { label: string; cls: string } {
  const label = ext.status === "paused" ? "needs you" : ext.status.replaceAll("_", " ");
  const cls = WARN.has(ext.status) ? "warn-badge" : ext.status === "completed" ? "ok-badge" : ext.status === "running" ? "job-running" : "";
  return { label, cls };
}

/** Gate for the paper-level Take snapshot button (`aria-disabled`, never `disabled`). */
export function extractionSnapshotGate(ext: ExtractionStatus): { allowed: boolean; reason: string } {
  if (ext.status === "running") return { allowed: false, reason: "Wait for the running extraction to finish before taking a snapshot." };
  if (ext.target_count <= 0) return { allowed: false, reason: "Run extraction or add at least one target before taking a snapshot." };
  if (ext.latest_snapshot != null && !ext.has_unsnapshotted_changes) return { allowed: false, reason: "No changes since the latest snapshot. Edit or re-run extraction first." };
  return { allowed: true, reason: "" };
}

export function choices(selected: Check[]) {
  return `<fieldset class="track-choices"><legend>What would you like to check?</legend>
    ${checks.map(({ key, title, question, needs }) => `<label class="inline"><input name="check" type="checkbox" value="${key}" aria-describedby="hint-${key}" ${selected.includes(key) ? "checked" : ""} />
      <b>${title}</b> · ${question}</label><p class="hint" id="hint-${key}">${needs}</p>`).join("")}
    <p role="alert" class="empty-choice warn-inline">Choose at least one check.</p>
    <p class="hint">Choose one or more. You can change these later. Selecting checks starts no models or scripts.</p>
  </fieldset>`;
}

export const chosen = (el: HTMLElement) => Array.from(el.querySelectorAll<HTMLInputElement>("[name=check]:checked"), (x) => x.value as Check);

export function openPaper(folder: string) {
  location.hash = new URLSearchParams({ paper: folder }).toString();
  location.reload();
}

export function extractionSectionHtml(paper: Paper, opts: { running?: boolean; gateNotice?: string } = {}): string {
  const ext = paper.extraction;
  if (!ext) {
    return `<section class="ed-section extraction-card extraction-legacy" aria-label="Extraction">
      <div class="paper-header"><h2>Extraction</h2></div>
      <p class="small muted">This paper predates the shared extraction stage. Each workflow manages its own targets.</p>
    </section>`;
  }
  const running = opts.running || ext.status === "running";
  const badge = extractionBadge(running ? { ...ext, status: "running" } : ext);
  const gate = extractionSnapshotGate(running ? { ...ext, status: "running" } : ext);
  const counts = `${ext.target_count} targets · ${ext.bundle_count} bundles · ${ext.same_result_groups} same-result links · ${ext.main_claims_count} main claims`;
  const snapHtml = ext.latest_snapshot != null
    ? `Snapshot #${ext.latest_snapshot}${ext.latest_snapshot_sha256 ? ` · <code>${esc(shortSha(ext.latest_snapshot_sha256))}</code>` : ""}`
    : "No snapshot yet";
  const wait = running
    ? `<p class="small muted" role="status"><span class="spinner" aria-hidden="true"></span> ${esc(ext.stage ? `Running (${ext.stage.replaceAll("_", " ")})…` : "Running paper extraction…")}</p>`
    : "";
  const unsnap = !running && ext.has_unsnapshotted_changes && ext.latest_snapshot != null
    ? `<p class="small warn-inline">Unsnapshotted changes since snapshot #${ext.latest_snapshot}. Take a new snapshot before tracks run.</p>`
    : "";
  return `<section class="ed-section extraction-card" aria-label="Extraction">
    <div class="paper-header">
      <div><h2>Extraction</h2>
        <p class="small"><span class="badge ${badge.cls}">${esc(badge.label)}</span> · ${snapHtml}</p>
      </div>
      <div class="actions">
        ${running
          ? `<button id="ext-cancel">Cancel</button>`
          : `<button id="ext-run" class="primary llm-action">Run extraction</button>`}
        <button id="ext-open">Open extraction</button>
        <button id="ext-snapshot"${gate.allowed ? "" : ` aria-disabled="true"`}>Take snapshot</button>
      </div>
    </div>
    <p class="small muted">${esc(counts)}</p>
    ${ext.detail && !running ? `<p class="small">${esc(ext.detail)}</p>` : ""}
    ${wait}${unsnap}
    ${opts.gateNotice ? `<p class="small warn-inline" id="ext-gate-notice" role="alert">${esc(opts.gateNotice)}</p>` : `<p class="small warn-inline" id="ext-gate-notice" role="alert" hidden></p>`}
  </section>`;
}

function checkStateOf(status: Paper["checks"][Check]["status"]): SidebarStage["state"] {
  if (status === "running" || status === "in_progress") return "running";
  if (status === "completed" || status === "ready") return "done";
  if (status === "failed") return "bad";
  if (status === "blocked" || status === "paused" || status === "interrupted" || status === "stale" || status === "cancelled") return "need";
  return "todo";
}

function extractionStateOf(ext: ExtractionStatus | null | undefined, running: boolean): SidebarStage["state"] {
  if (!ext) return "done";
  if (running || ext.status === "running") return "running";
  if (ext.status === "completed") return "done";
  if (ext.status === "failed") return "bad";
  if (ext.status === "paused" || ext.status === "interrupted" || ext.status === "cancelled" || ext.has_unsnapshotted_changes) return "need";
  return "todo";
}

function checkCard(paper: Paper, { key, title, question, needs }: typeof checks[number]) {
  const { status, detail, badge, attempts, evidence, coverage } = paper.checks[key];
  const selected = !!paper.selected?.includes(key);
  const pkg = paper.packages[key === "recreation" ? "recreation" : "original_code"];
  const action = key === "descriptive" ? evidence ? "Review assessment" : "Open assessment" : "Open workflow";
  const addScripts = key === "descriptive" && status === "blocked" && pkg && paper.checks[key].needs_scripts;
  const level = badge ? { earned: "Earned", partial: "Partial", not_earned: "Not earned", not_assessed: "Not assessed" }[badge.level] : "";
  return `<article class="check-row" data-check="${key}" id="section-check-${key}">
    <div class="check-copy">
      <h3>${title}</h3>
      <p>${question}</p>
      <p class="hint">${needs}</p>
    </div>
    <div class="check-result">
      <span class="badge ${WARN.has(status) ? "warn-badge" : status === "ready" || badge?.level === "earned" ? "ok-badge" : ""}">${status === "paused" ? "needs you" : status.replace("_", " ")}</span>
      ${level ? `<span class="small"> ${level}</span>` : ""}
      ${badge?.machine && key !== "computational" ? '<span class="small muted"> · Machine assessed</span>' : ""}
      ${badge ? `<p>${esc(badge.line)}</p>` : ""}
      ${detail && detail !== badge?.line ? `<p class="small">${esc(detail)}</p>` : ""}
      ${coverage ? `<p class="small">${esc(coverage)}</p>` : ""}
      ${attempts ? `<p class="small">${esc(attempts)}</p>` : ""}
    </div>
    <div class="actions">
      ${!selected ? `<button data-add="${key}">Add ${title}</button>` : ""}
      ${addScripts ? '<button data-input="code" class="primary">Add author scripts…</button>' :
        selected || (key === "descriptive" && evidence) ? `<button class="primary" data-work="${key}" aria-label="${action} · ${title}" ${pkg ? "" : "disabled"}>${action}</button>` : ""}
      ${evidence && key !== "descriptive" ? `<button data-report="${key}" aria-label="Report and coverage · ${title}">Report &amp; coverage</button>` : ""}
    </div></article>`;
}

export async function start(folder: string) {
  const openPackageHash = (pkgId: string) => {
    location.hash = `pkg=${encodeURIComponent(pkgId)}`;
    location.reload();
  };
  const goHome = () => {
    location.hash = "";
    location.reload();
  };

  const shell = mountShell({
    onHome: goHome,
    onNew: () => {
      location.hash = "new";
      location.reload();
    },
    onOpenPaper: openPaper,
    onOpenPackage: openPackageHash,
    onOpenFolder: async () => {
      try {
        const item = await host.adoptFolder();
        if (typeof item === "string") openPackageHash(item);
        else if (item) openPaper(item.paper);
      } catch (e) {
        showError("Opening the folder", e);
      }
    },
    onOpenExample: async () => {
      try {
        const examples = await host.listExamples().catch(() => []);
        if (!examples.length) return showError("Opening the example", "No bundled examples are available.");
        openPackageHash(await host.openExample(examples[0].id));
      } catch (e) {
        showError("Opening the example", e);
      }
    },
    onRevealPackage: (pkgId) => {
      void host.revealPackage(pkgId).catch((e) => showError("Showing the folder", e));
    },
    onRemoveGroup: async (members) => {
      const ok = await confirmDialog(
        "Remove from the list",
        "<p>This project and its linked workspaces leave the list. Files stay on disk.</p>",
        "Remove",
      );
      if (!ok) return;
      for (const item of members) await host.removePackage(item.id).catch((e) => showError("Removing the package", e));
      goHome();
    },
    onConfigChanged: (reconnect) => {
      if (reconnect) {
        location.reload();
        return;
      }
      void syncSandboxRibbon(shell.ribbon);
      void shell.sidebar.refreshAccount();
    },
  });

  void syncSandboxRibbon(shell.ribbon);
  startUpdateBanner(shell.updateBanner);

  shell.thread.innerHTML = `<p class="muted" role="status"><span class="spinner" aria-hidden="true"></span> Opening paper…</p>`;

  let busy = false;
  let extRunning = false;
  let pollTimer: number | undefined;
  let gateNotice = "";
  let disposeHeader: (() => void) | null = null;
  let sectionOrder: string[] = [];
  const runIntent = getRunIntent(folder);

  const stopPoll = () => {
    if (pollTimer !== undefined) {
      clearTimeout(pollTimer);
      pollTimer = undefined;
    }
  };

  const syncScrollSpy = () => {
    if (!sectionOrder.length) return;
    const top = shell.scroll.getBoundingClientRect().top + 96;
    let active = 0;
    sectionOrder.forEach((id, i) => {
      const el = shell.thread.querySelector<HTMLElement>(`#${id}`);
      if (el && el.getBoundingClientRect().top <= top) active = i;
    });
    shell.sidebar.setActiveStage(active);
  };
  shell.scroll.addEventListener("scroll", syncScrollSpy, { passive: true });

  const refresh = async (notice = "", focus?: Check) => {
    stopPoll();
    disposeHeader?.();
    disposeHeader = null;

    const [paper, allEntries] = await Promise.all([
      host.paper(folder),
      host.listPackages().catch(() => []),
    ]);
    const title = paper.title || folder.split(/[\\/]/).pop()!;
    document.title = `ReproCrowd — ${title}`;
    shell.mobileTitle.textContent = title;

    // Resolve group metadata (DOI, provenance, reveal target) from library entries & package metadata.
    const groupMembers = allEntries.filter((e) => libraryGroupKey(e) === folder || e.paper_path === folder);
    const provenance: ProvenanceMode | null = groupProvenanceMode(groupMembers);
    const anyPkg = paper.packages.original_code?.id ?? paper.packages.recreation?.id ?? paper.extraction?.package_id ?? groupMembers[0]?.id ?? null;
    const doiFromList = groupMembers.map((m) => m.identifiers?.doi ?? (m.identifier?.scheme === "doi" ? m.identifier.value : "")).find(Boolean) ?? null;

    // Opportunistically read bibliographic fields from the primary package's saved metadata.json.
    let metaFields: ReturnType<typeof extractMetaFields> = {};
    if (anyPkg) {
      try {
        const rawMeta = await host.packageMetadata(anyPkg);
        metaFields = extractMetaFields(rawMeta);
      } catch {
        /* metadata optional */
      }
    }

    const headerInfo: PaperHeaderInfo = {
      title,
      authors: metaFields.authors,
      year: metaFields.year,
      venue: metaFields.venue,
      doi: metaFields.doi ?? doiFromList,
      openAccess: metaFields.openAccess,
      license: metaFields.license,
      path: paper.path,
      revealPackageId: anyPkg,
      provenance,
      actionsHtml: `<button type="button" id="refresh-paper">Refresh</button>`,
    };

    const ext = paper.extraction;
    if (ext && extractionSnapshotGate(extRunning ? { ...ext, status: "running" } : ext).allowed) gateNotice = "";

    // Paper-scoped sidebar: "← Home" + section outline ONLY (no repeated paper title, no mode toggle).
    const stages: SidebarStage[] = [
      { id: "section-materials", label: "Paper & Materials", state: paper.scripts || paper.data_files ? "done" : "todo", detail: `${paper.scripts} scripts · ${paper.data_files} data` },
      { id: "section-extraction", label: "Extraction", state: extractionStateOf(ext, extRunning), detail: ext ? `${ext.target_count} targets` : "Legacy" },
      ...checks.map((c) => ({
        id: `section-check-${c.key}`,
        label: c.title,
        state: checkStateOf(paper.checks[c.key].status),
        detail: paper.selected?.includes(c.key) ? paper.checks[c.key].status.replace("_", " ") : "Not added",
      })),
    ];
    sectionOrder = stages.map((s) => s.id);
    shell.sidebar.setScope({
      groupKey: folder,
      stages,
      onStageClick: (id) => {
        const el = shell.thread.querySelector<HTMLElement>(`#${id}`);
        el?.scrollIntoView({ behavior: "smooth", block: "start" });
      },
    });
    shell.mobileStatus.textContent = provenance === "pure_ai" ? "Pure AI" : provenance === "edited_ai" ? "Edited AI" : "";

    const materials = (role: "code" | "data", label: string, help: string) => {
      const hasPkg = !!paper.packages[role === "code" ? "original_code" : "recreation"];
      return `<div class="mat-col">
        <strong>${label}</strong> <span class="small muted">· ${role === "code" ? paper.scripts + " marked as code" : paper.data_files + " eligible for recreation"}</span>
        <p class="hint">${help}</p>
        <div class="mat-actions">
          <button data-input="${role}">Add ${role === "code" ? "scripts" : "data"}…</button>
          <button data-input="${role}" data-directory aria-label="Add folder of ${label.toLowerCase()}">Add folder…</button>
          <button class="ghost" data-manage="${role === "code" ? "computational" : "recreation"}"${hasPkg ? "" : ` aria-disabled="true"`}>Review files</button>
        </div>
      </div>`;
    };

    const autoIntentNotice = runIntent === "auto"
      ? `<p class="notice small" id="run-intent-notice"><b>Full AI mode selected</b> when this reproduction was created. Add materials, select checks below, and open a workflow to approve and start the automated run.</p>`
      : "";

    shell.thread.innerHTML = `<div class="paper-home dossier">
      ${paperHeaderHtml(headerInfo)}
      <div class="sep" id="section-materials">Paper &amp; Materials</div>
      <section class="ed-section materials" aria-label="Materials">
        ${materials("code", "Author scripts", "For computational and descriptive checks only. Include mixed projects here.")}
        ${materials("data", "Study data", "Shared between workflows. Add only study data here.")}
      </section>
      <p class="small" role="status" id="paper-notice">${esc(notice || (!paper.selected ? "Saved choices could not be read. Choose checks again."
        : !paper.selected.length ? "Add the checks you want below. Adding one starts no models or scripts." : ""))}</p>
      <div class="sep" id="section-extraction">Extraction</div>
      ${extractionSectionHtml(paper, { running: extRunning, gateNotice })}
      <div class="sep" id="section-checks">Checks <button type="button" id="choose-checks" class="ghost small-btn sep-action">Change checks</button></div>
      ${autoIntentNotice}
      <section class="check-list">${checks.map((c) => checkCard(paper, c)).join("")}</section>
      <p class="hint">Choose individual results inside each workflow. See “What was not checked” in each report for omissions. Interpretation is a separate, optional assessment.</p>
    </div>`;

    disposeHeader = bindPaperHeader(shell.thread, shell.main, shell.scroll, headerInfo);
    syncScrollSpy();

    const main = shell.thread.querySelector<HTMLElement>(".paper-home")!;
    const work = (key: Check, report = false, inputs = false) => {
      const pkg = paper.packages[key === "recreation" ? "recreation" : "original_code"]!;
      const q = new URLSearchParams({
        paper: folder,
        pkg: pkg.id,
        check: key,
        ...(report ? { report: "1" } : inputs ? { inputs: "1" } : {}),
        ...(runIntent === "auto" && !report && !inputs ? { mode: "auto" } : {}),
      });
      location.hash = q.toString();
      location.reload();
    };
    const update = async (task: () => Promise<string>, focusKey?: Check) => {
      if (busy) return;
      busy = true;
      main.querySelectorAll("button").forEach((b) => (b.disabled = true));
      const noticeEl = main.querySelector<HTMLElement>("#paper-notice");
      if (noticeEl) noticeEl.textContent = "Updating paper…";
      try {
        await refresh(await task(), focusKey);
      } catch (e) {
        showError("Updating the paper", e);
        await refresh().catch(failed);
      } finally {
        busy = false;
      }
    };
    const select = (list: Check[], key?: Check) => update(async () => {
      await host.selectChecks(folder, list);
      return "Checks saved. Existing evidence is unchanged.";
    }, key);
    const schedulePoll = () => {
      stopPoll();
      pollTimer = window.setTimeout(() => {
        if (!extRunning && paper.extraction?.status !== "running") return;
        void refresh().catch(() => schedulePoll());
      }, 1500);
    };
    if (extRunning || paper.extraction?.status === "running") schedulePoll();

    main.querySelector<HTMLButtonElement>("#refresh-paper")?.addEventListener("click", () => void update(async () => "Status refreshed."));
    main.querySelector<HTMLButtonElement>("#ext-open")?.addEventListener("click", () => {
      if (!ext) return;
      stopPoll();
      location.hash = new URLSearchParams({ paper: folder, pkg: ext.package_id, stage: "extraction" }).toString();
      location.reload();
    });
    main.querySelector<HTMLButtonElement>("#ext-run")?.addEventListener("click", async () => {
      if (extRunning || !ext) return;
      extRunning = true;
      gateNotice = "";
      await refresh("Running paper extraction…").catch(() => {});
      try {
        const res = await host.runPaperExtraction(folder);
        extRunning = false;
        const msg = res.warnings.length ? `Extraction finished with warnings: ${res.warnings.join(" · ")}` : `Extraction complete (${res.result.targets.length} targets).`;
        await refresh(msg);
      } catch (e) {
        extRunning = false;
        if (e instanceof ApiError && e.code === "llm_call_cancelled") {
          await refresh("Extraction cancelled.").catch(failed);
          return;
        }
        showError("Running paper extraction", e);
        await refresh().catch(failed);
      }
    });
    main.querySelector<HTMLButtonElement>("#ext-cancel")?.addEventListener("click", async () => {
      try {
        await host.cancelPaperExtraction(folder);
        const noticeEl = main.querySelector<HTMLElement>("#paper-notice");
        if (noticeEl) noticeEl.textContent = "Cancellation requested…";
      } catch (e) {
        showError("Cancelling extraction", e);
      }
    });
    main.querySelector<HTMLButtonElement>("#ext-snapshot")?.addEventListener("click", () => {
      if (!ext) return;
      const gate = extractionSnapshotGate(extRunning ? { ...ext, status: "running" } : ext);
      if (!gate.allowed) {
        gateNotice = gate.reason;
        const noticeEl = main.querySelector<HTMLElement>("#ext-gate-notice");
        if (noticeEl) {
          noticeEl.textContent = gate.reason;
          noticeEl.hidden = false;
        }
        return;
      }
      void update(async () => {
        const snap = await host.takePaperSnapshot(folder, false);
        return `Saved extraction snapshot #${snap.number} (${snap.targets.length} targets).`;
      });
    });
    main.querySelector<HTMLButtonElement>("#choose-checks")?.addEventListener("click", () => {
      const dlg = modal("dlg-new", `<form method="dialog">${choices(paper.selected ?? [])}
        <menu><button value="cancel">Cancel</button><button class="primary" value="save">Save checks</button></menu></form>`);
      const save = dlg.querySelector<HTMLButtonElement>("[value=save]")!;
      const validate = () => { save.disabled = !chosen(dlg).length; };
      validate();
      dlg.addEventListener("change", validate);
      dlg.querySelector("form")!.onsubmit = (e) => {
        if ((e.submitter as HTMLButtonElement)?.value !== "save") return;
        const list = chosen(dlg);
        if (!list.length) e.preventDefault();
        else void select(list, list[0]);
      };
    });
    main.querySelectorAll<HTMLButtonElement>("[data-input]").forEach((b) => (b.onclick = () => void update(async () =>
      (await host.paperInputs(folder, b.dataset.input as "code" | "data", b.hasAttribute("data-directory"))).join(" · "))));
    main.querySelectorAll<HTMLButtonElement>("[data-manage]").forEach((b) => (b.onclick = () => {
      const key = b.dataset.manage as Check;
      const pkg = paper.packages[key === "recreation" ? "recreation" : "original_code"];
      if (!pkg) {
        const noticeEl = main.querySelector<HTMLElement>("#paper-notice");
        if (noticeEl) {
          noticeEl.textContent = `Add ${key === "recreation" ? "study data" : "author scripts"} first to create the workflow folder before reviewing files.`;
        }
        return;
      }
      work(key, false, true);
    }));
    main.querySelectorAll<HTMLButtonElement>("[data-add]").forEach((b) => (b.onclick = () => {
      const key = b.dataset.add as Check;
      void select([...paper.selected ?? [], key], key);
    }));
    main.querySelectorAll<HTMLButtonElement>("[data-work]").forEach((b) => (b.onclick = () => work(b.dataset.work as Check)));
    main.querySelectorAll<HTMLButtonElement>("[data-report]").forEach((b) => (b.onclick = () => work(b.dataset.report as Check, true)));
    if (focus) main.querySelector<HTMLButtonElement>(`[data-work="${focus}"]`)?.focus();
  };

  function failed(e: unknown) {
    stopPoll();
    showError("Opening the paper", e);
    shell.thread.innerHTML = `<div class="paper-home dossier"><p class="small muted" role="status">Couldn’t load this paper. See the details above or try again.</p><button type="button" id="paper-retry">Retry</button></div>`;
    shell.thread.querySelector("#paper-retry")?.addEventListener("click", () => void refresh().catch(failed));
  }

  await refresh().catch(failed);
}
