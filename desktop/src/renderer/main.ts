// Entry: Home / New reproduction run inside the persistent editorial shell (#app.rc-shell);
// paper dossiers (#paper=) and package workflows (#pkg=) transition into the shell in the next PRs.
import "@fontsource/source-sans-3/400.css";
import "@fontsource/source-sans-3/600.css";
import "@fontsource/source-sans-3/700.css";
import "@fontsource/domine/500.css";
import "@fontsource/domine/600.css";
import "@fontsource/domine/700.css";
import "@fontsource/jetbrains-mono/400.css";
import "./style.css";
import { host } from "./api";
import { installErrorCatcher } from "./errors";
import { renderHome } from "./home";
import { renderNewRepro } from "./new-repro";
import { mountShell } from "./shell";
import { startUpdateBanner, syncSandboxRibbon } from "./shell-chrome";
import { confirmDialog, showError } from "./util";

installErrorCatcher();

const params = new URLSearchParams(location.hash.slice(1));
const folder = params.get("paper");
const id = params.get("pkg");

const openPackageHash = (pkgId: string) => {
  location.hash = `pkg=${encodeURIComponent(pkgId)}`;
  location.reload();
};

const openPaperHash = (paperFolder: string) => {
  location.hash = new URLSearchParams({ paper: paperFolder }).toString();
  location.reload();
};

// The ReproCrowd mark in the header leads back to the library / Home.
document.addEventListener("click", (e) => {
  if (!(e.target as HTMLElement).closest("[data-brand]")) return;
  e.preventDefault();
  if (id || folder) document.querySelector<HTMLButtonElement>("#library-btn")?.click();
});

if (id) {
  document.body.classList.add("view-package");
  void import("./package").then((m) => m.start(id));
} else if (folder) {
  document.body.classList.add("view-library");
  void import("./paper-home").then((m) => m.start(folder));
} else {
  document.body.classList.add("view-library", "view-shell");
  const shell = mountShell({
    onHome: () => {
      location.hash = "";
    },
    onNew: () => {
      location.hash = "new";
    },
    onOpenPaper: openPaperHash,
    onOpenPackage: openPackageHash,
    onOpenFolder: async () => {
      try {
        const item = await host.adoptFolder();
        if (typeof item === "string") openPackageHash(item);
        else if (item) openPaperHash(item.paper);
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
        "<p>This project and its linked workspaces leave the list. Files stay on disk. Reopen the folder from the account menu with <b>Open a paper or package…</b>.</p>",
        "Remove",
      );
      if (!ok) return;
      for (const item of members) {
        await host.removePackage(item.id).catch((e) => showError("Removing the package", e));
      }
      await shell.sidebar.refreshPackages();
    },
    onConfigChanged: () => {
      void syncSandboxRibbon(shell.ribbon);
      void shell.sidebar.refreshAccount();
    },
  });

  void syncSandboxRibbon(shell.ribbon);
  startUpdateBanner(shell.updateBanner);

  let cleanupView: (() => void) | null = null;
  const route = () => {
    const raw = location.hash.slice(1);
    const p = new URLSearchParams(raw);
    if (p.get("pkg") || p.get("paper")) {
      location.reload();
      return;
    }
    cleanupView?.();
    cleanupView = null;
    shell.scroll.scrollTop = 0;
    if (raw === "new" || p.get("view") === "new") {
      cleanupView = renderNewRepro(shell, {
        initialDoi: p.get("doi") ?? undefined,
        initialMode: p.get("mode") === "file" ? "file" : undefined,
        onCancel: () => {
          location.hash = "";
        },
        onCreated: openPaperHash,
      });
    } else {
      cleanupView = renderHome(shell, () => void shell.sidebar.refreshAccount());
    }
  };
  window.addEventListener("hashchange", route);
  route();
}
