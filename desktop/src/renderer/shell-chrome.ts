// Shared persistent chrome helpers for shell-hosted views: Zenodo sandbox ribbon and update banner.
import { host, type UpdateInfo } from "./api";
import { esc, showError } from "./util";

const DISMISSED = "reprocrowd-update-dismissed";
let updateTimer: number | undefined;

/** Show the Zenodo sandbox ribbon from keychain-safe getSetup(). */
export async function syncSandboxRibbon(ribbonEl: HTMLElement): Promise<void> {
  const setup = await host.getSetup().catch(() => undefined);
  if (setup) ribbonEl.hidden = !setup.sandbox;
}

/** Render the non-intrusive update banner inside the shell canvas. Returns a cleanup function. */
export function startUpdateBanner(el: HTMLElement): () => void {
  let stopped = false;

  const tick = async () => {
    window.clearTimeout(updateTimer);
    if (stopped) return;
    let info: UpdateInfo;
    try {
      info = await host.updateInfo();
    } catch {
      return;
    }
    if (stopped) return;
    const s = info.status;
    if (info.pending || s.state === "checking" || s.state === "downloading") {
      updateTimer = window.setTimeout(() => void tick(), s.state === "downloading" ? 1000 : 2000);
    }
    const version = "version" in s ? s.version : "";
    const key = s.state === "error" ? `error:${version}:${s.message}` : (version || s.state);
    const shown =
      s.state === "available" ||
      s.state === "downloading" ||
      s.state === "ready" ||
      s.state === "manual" ||
      (s.state === "error" && s.during === "download");
    if (!shown || (s.state !== "error" && sessionStorage.getItem(DISMISSED) === key)) {
      el.hidden = true;
      return;
    }
    const btn = (act: string, label: string, cls = "") =>
      `<button type="button" data-upd="${act}" class="small-btn ${cls}">${label}</button>`;
    const notes = "url" in s && s.url
      ? btn("page", s.state === "manual" || s.state === "error" ? "Open the release page" : "Release notes")
      : "";
    let msg = "";
    const actions: string[] = [];
    if (s.state === "available") {
      msg = `ReproCrowd <b>${esc(s.version)}</b> is available (you have ${esc(s.current)}).`;
      actions.push(btn("download", "Download", "primary"), notes);
    } else if (s.state === "downloading") {
      msg = `Downloading ReproCrowd <b>${esc(s.version)}</b>… ${s.percent}%`;
      actions.push(notes);
    } else if (s.state === "ready") {
      msg = `ReproCrowd <b>${esc(s.version)}</b> is downloaded. Restart to install${info.installOnQuit ? " (or it installs when you quit)" : ""}.`;
      actions.push(btn("install", "Restart and install", "primary"), notes);
    } else if (s.state === "manual") {
      msg = `ReproCrowd <b>${esc(s.version)}</b> is available (you have ${esc(s.current)}). <span class="upd-how">${esc(s.howTo)}</span>`;
      actions.push(notes);
    } else if (s.state === "error") {
      msg = `<span class="warn-inline">${esc(s.message)}</span>`;
      actions.push(btn("retry", "Try again"), notes);
    }
    actions.push(btn("dismiss", s.state === "error" ? "Close" : "Later", "ghost"));
    el.innerHTML = `<span class="upd-msg">${msg}</span><span class="upd-actions">${actions.join("")}</span>`;
    el.hidden = false;
    el.querySelectorAll<HTMLButtonElement>("[data-upd]").forEach((b) =>
      b.addEventListener("click", async () => {
        const act = b.dataset.upd!;
        if (act === "page") {
          if ("url" in s && s.url) host.openUrl(s.url).catch((e) => showError("Opening the release page", e));
          return;
        }
        if (act === "dismiss") {
          if (s.state !== "error") sessionStorage.setItem(DISMISSED, key);
          window.clearTimeout(updateTimer);
          el.hidden = true;
          return;
        }
        el.querySelectorAll<HTMLButtonElement>("button").forEach((x) => (x.disabled = true));
        if (act === "download") await host.downloadUpdate().catch((e) => showError("Downloading the update", e));
        else if (act === "retry") await host.checkForUpdates().catch((e) => showError("Checking for updates", e));
        else if (act === "install") await host.installUpdate().catch((e) => showError("Installing the update", e));
        void tick();
      }),
    );
  };

  void tick();
  return () => {
    stopped = true;
    window.clearTimeout(updateTimer);
  };
}
