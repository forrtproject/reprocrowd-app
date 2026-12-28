// The page of a package without a paper folder, such as an example (#pkg=<id>): its header and its workflow. A paper's
// checks are all on the paper's page (paper-home.ts).
import { host, isBackendDown } from "./api";
import { CheckView } from "./check-view";
import { watchConnection } from "./connection";
import { reportProblem } from "./errors";
import { libraryGroupKey } from "./library-list";
import { OpenPackage } from "./open-package";
import { Outline } from "./outline";
import { openPaper, rememberOpen } from "./paper-home";
import { bindPaperHeader, extractMetaFields, paperHeaderHtml, type PaperHeaderInfo } from "./paper-header";
import { BACKEND_CONFIG_SAVED } from "./settings";
import { mountShell } from "./shell";
import { startUpdateBanner, syncSandboxRibbon } from "./shell-chrome";
import { confirmDialog, showError } from "./util";

export async function start(id: string) {
  const data = OpenPackage.of(id);
  let leaving = false;

  const leave = async (hash: string) => {
    leaving = true;
    await OpenPackage.saveAll();
    await host.openLibrary().catch(() => {});
    location.hash = hash;
    location.reload();
  };
  const goHome = () => void leave("");
  const goPackage = (pkgId: string) => void leave(`pkg=${encodeURIComponent(pkgId)}`);
  const goPaper = (folder: string) => void leave(new URLSearchParams({ paper: folder }).toString());
  const reload = async () => {
    if (leaving) return;
    leaving = true;
    await OpenPackage.saveAll();
    location.reload();
  };

  const shell = mountShell({
    onHome: goHome,
    onOpenPaper: goPaper,
    onOpenPackage: goPackage,
    onOpenFolder: async () => {
      try {
        const item = await host.adoptFolder();
        if (typeof item === "string") goPackage(item);
        else if (item) goPaper(item.paper);
      } catch (e) {
        showError("Opening the folder", e);
      }
    },
    onOpenExample: async () => {
      try {
        const examples = await host.listExamples().catch(() => []);
        if (!examples.length) return showError("Opening the example", "No bundled examples are available.");
        goPackage(await host.openExample(examples[0].id));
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
    onConfigChanged: (reconnect, source) => {
      if (reconnect) return void reload();
      void syncSandboxRibbon(shell.ribbon);
      void shell.sidebar.refreshAccount();
      if (source === "llm") return void view.follow();
      if (data.summary?.track === "original_code" && data.writable) void view.render();
    },
  });
  void syncSandboxRibbon(shell.ribbon);
  startUpdateBanner(shell.updateBanner);
  window.addEventListener(BACKEND_CONFIG_SAVED, () => void reload());

  const known = (await host.listPackages().catch(() => [])).find((e) => e.id === id);
  if (known?.paper_path) {
    rememberOpen(known.paper_path, [known.track === "original_code" ? "computational" : known.track ? "recreation" : "extraction"]);
    return openPaper(known.paper_path);
  }

  shell.thread.innerHTML = `<div id="pkg-header"></div><div class="wf"></div>`;
  const headerEl = shell.thread.querySelector<HTMLElement>("#pkg-header")!;
  let disposeHeader: (() => void) | null = null;
  const drawHeader = () => {
    const { info, summary, meta, provenance } = data;
    disposeHeader?.();
    const title = meta?.title || summary?.title || info.title;
    info.title = title;
    document.title = `ReproCrowd — ${title}`;
    shell.mobileTitle.textContent = title;
    shell.mobileStatus.textContent = provenance?.mode === "pure_ai" ? "Full AI" : provenance?.mode === "edited_ai" ? "Edited AI" : "";
    const fields = extractMetaFields(meta);
    const headerInfo: PaperHeaderInfo = {
      title,
      authors: fields.authors,
      year: fields.year,
      venue: fields.venue,
      doi: fields.doi ?? summary.identifiers?.doi ?? (summary.identifier?.scheme === "doi" ? summary.identifier.value : null) ?? info.doi ?? null,
      openAccess: fields.openAccess,
      license: fields.license,
      path: summary.path ?? null,
      revealPackageId: info.key,
      track: summary.track,
      extraChipsHtml: summary.example ? `<span class="tag" title="This is a bundled example reproduction">Example</span>` : undefined,
      provenance: provenance?.mode ?? null,
    };
    headerEl.innerHTML = paperHeaderHtml(headerInfo);
    disposeHeader = bindPaperHeader(headerEl, shell.main, shell.scroll, headerInfo);
  };

  const outline = new Outline(shell.scroll, shell.sidebar);
  shell.sidebar.setScope({ groupKey: known ? libraryGroupKey(known) : id, stages: [], onStageClick: (stage) => outline.click(stage) });
  const view = new CheckView(shell.thread.querySelector<HTMLElement>(".wf")!, data, {
    kind: "workflow",
    scroller: shell.scroll,
    outline,
    prefix: "",
    inPaper: false,
    leave: { label: "← Home", go: goHome },
    onStages: () => outline.set(view.stages),
    onHeader: drawHeader,
  });
  watchConnection(shell, () => view.stages.length > 0, () => view.render());
  window.addEventListener("beforeunload", () => { if (!leaving) void OpenPackage.saveAll(); });

  await view.start("last");
  if (view.stages.length) void host.watch({ package: id }, (paths) => void view.filesChanged(paths)).then(() => view.filesChanged([])).catch((e) => { if (!isBackendDown(e)) reportProblem("Following the files", e); });
}
