// ReproCrowd desktop app: windows, the app:// protocol serving the UI, the IPC bridge to api.ts, and the backend's
// lifetime (it is stopped when the app quits; with jobs still running, the app asks first).
import { app, BrowserWindow, dialog, ipcMain, Menu, nativeTheme, net, protocol, shell, WebContents } from "electron";
import path from "node:path";
import { pathToFileURL } from "node:url";
import * as applog from "./applog";
import * as backend from "./backend";
import * as docling from "./docling";
import { Api, closePackages, makeApi, runningWork, unwatch } from "./api";
import { quitDecision, RunningWorkProbe } from "./publish-guard";
import { quitHandler } from "./quit";
import { initUpdater, promptUpdate } from "./updater";
import { applyTheme, loadSettings } from "./settings";

// DevTools give whoever can type into them the renderer's whole API (#91), so packaged builds have none unless
// REPROCROWD_DEBUG=1 is set; builds run from source keep them.
const devTools = !app.isPackaged || process.env.REPROCROWD_DEBUG === "1";

const SCHEME = "app";
const ORIGIN = `${SCHEME}://ui`;
const rendererDir = () => path.join(app.getAppPath(), "build", "renderer");
const icon = () => path.join(app.isPackaged ? process.resourcesPath : path.join(app.getAppPath(), "resources"), "hex-sticker.png");

if (process.env.REPROCROWD_USER_DATA) app.setPath("userData", path.resolve(process.env.REPROCROWD_USER_DATA));
app.setName("ReproCrowd");
applog.captureMainProcess();
// Automated runs (test/*.mjs): windows render and can be screenshotted but never appear, and on macOS the app gets no
// Dock icon and doesn't take focus, so tests can run while someone works.
const hidden = !!process.env.REPROCROWD_HIDDEN;
// On Linux (Wayland/X11) and Windows, a window that is never shown can starve frame production so Playwright's
// actionability checks or CDP screenshots time out. Offscreen rendering draws steadily at 60 FPS without a window.
const offscreen = hidden && process.platform !== "darwin";

protocol.registerSchemesAsPrivileged([{ scheme: SCHEME, privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true, stream: true } }]);

if (!app.requestSingleInstanceLock() && !process.env.REPROCROWD_MULTI_INSTANCE) {
  app.quit();
} else {
  app.whenReady().then(() => {
    applyTheme(loadSettings().theme);
    if (hidden) app.dock?.hide();
    serveUi();
    menu();
    initUpdater();
    createWindow();
    backend.ensure().catch(() => {}); // start early; the UI shows problems when it asks
    app.on("activate", () => BrowserWindow.getAllWindows().length === 0 && createWindow());
  });
}

const apis = new Map<number, Api>();

function apiFor(wc: WebContents): Api {
  let api = apis.get(wc.id);
  if (!api) {
    api = makeApi(wc);
    apis.set(wc.id, api);
    wc.once("destroyed", () => {
      apis.delete(wc.id);
      closePackages(wc);
      unwatch(wc);
    });
    // Every page of the app is a load of its own.
    wc.on("did-start-navigation", (e) => {
      if (e.isMainFrame && !e.isSameDocument) unwatch(wc);
    });
  }
  return api;
}

export function createWindow(hash = "") {
  const win = new BrowserWindow({
    width: 1440,
    height: 920,
    minWidth: 900,
    minHeight: 600,
    title: "ReproCrowd",
    icon: icon(),
    backgroundColor: nativeTheme.shouldUseDarkColors ? "#1c191e" : "#fbfaf8", // the page's --bg, shown before it loads
    show: false,
    webPreferences: {
      preload: path.join(app.getAppPath(), "build", "preload", "index.js"),
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      spellcheck: true,
      devTools,
      backgroundThrottling: !hidden, // a never-shown window would otherwise pause its timers and animations
      offscreen,
    },
  });
  // No menu bar in the window (Windows/Linux): everything it offered is in the UI. The application menu stays set,
  // so its shortcuts (reload, zoom, new window, and dev tools where they are enabled) still work; on macOS the menu
  // lives in the system bar.
  win.setMenuBarVisibility(false);
  if (!hidden) win.once("ready-to-show", () => win.show());
  const wc = win.webContents;
  // Links leave the app for the browser; the app itself never navigates elsewhere.
  wc.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//i.test(url)) shell.openExternal(url);
    return { action: "deny" };
  });
  wc.on("will-navigate", (e, url) => {
    if (!url.startsWith(ORIGIN + "/")) {
      e.preventDefault();
      if (/^https?:\/\//i.test(url)) shell.openExternal(url);
    }
  });
  // The report preview's frame stays on the report it shows (about:srcdoc, and its in-page links); a link to another
  // file would resolve to the app's own address. Its web links open a new window (target=_blank), which the window-open
  // handler sends to the browser; a frame navigation never does, so an embedded frame can't open anything.
  wc.on("will-frame-navigate", (e) => {
    if (e.isMainFrame || /^about:(srcdoc|blank)(#|$)/.test(e.url)) return;
    e.preventDefault();
  });
  win.loadURL(`${ORIGIN}/index.html${hash}`);
  return win;
}

function serveUi() {
  const root = rendererDir();
  protocol.handle(SCHEME, (req) => {
    const u = new URL(req.url);
    if (u.host !== "ui") return new Response("not found", { status: 404 });
    const rel = decodeURIComponent(u.pathname).replace(/^\/+/, "") || "index.html";
    const file = path.resolve(root, rel);
    if (!file.startsWith(root + path.sep)) return new Response("forbidden", { status: 403 });
    return net.fetch(pathToFileURL(file).toString());
  });
}

ipcMain.handle("call", async (e, method: string, args: unknown[]) => {
  if (!e.senderFrame?.url.startsWith(ORIGIN + "/")) return { err: "not allowed" };
  const api = apiFor(e.sender) as unknown as Record<string, (...a: unknown[]) => Promise<unknown>>;
  try {
    const fn = Object.hasOwn(api, method) ? api[method] : undefined;
    if (typeof fn !== "function") throw new Error(`unknown method ${method}`);
    return { ok: (await fn(...(Array.isArray(args) ? args : []))) ?? null };
  } catch (err) {
    const problem = (err as any)?.problem;
    return { err: (err as Error)?.message ?? String(err), problem: problem ? JSON.parse(JSON.stringify(problem)) : undefined };
  }
});

const backendLabel = () => `${backend.status().kind ?? "none"}, ${backend.status().state}`;

function menu() {
  const isMac = process.platform === "darwin";
  Menu.setApplicationMenu(
    Menu.buildFromTemplate([
      ...(isMac ? [{ role: "appMenu" as const }] : []),
      { label: "File", submenu: [{ label: "New Window", accelerator: "CmdOrCtrl+Shift+N", click: () => createWindow() }, { type: "separator" }, isMac ? { role: "close" } : { role: "quit" }] },
      { role: "editMenu" },
      { label: "View", submenu: [{ role: "reload" }, ...(devTools ? [{ role: "toggleDevTools" as const }] : []), { type: "separator" }, { role: "resetZoom" }, { role: "zoomIn" }, { role: "zoomOut" }, { type: "separator" }, { role: "togglefullscreen" }] },
      { role: "windowMenu" },
      {
        role: "help",
        submenu: [
          { label: "Check for Updates…", click: () => promptUpdate() },
          { label: "About ReproCrowd (forrt.org)", click: () => shell.openExternal("https://forrt.org/reprocrowd/") },
          { label: "Backend log", click: () => dialog.showMessageBox({ type: "info", title: "Backend log", message: "The last lines the backend printed", detail: backend.logTail(60) || "(nothing yet)" }) },
          { label: "Show Activity Log", click: () => { applog.write("app", "Activity log shown"); shell.showItemInFolder(applog.logFile()); } },
          { label: "Report a Problem…", click: () => shell.openExternal(applog.reportUrl("", "(describe the problem)", backendLabel()).url) },
        ],
      },
    ]),
  );
}

// ---------- quitting ----------

/** With work still running (or if checking fails), ask first. */
async function confirmQuit(): Promise<boolean> {
  if (backend.status().state !== "running") return true;
  let probe: RunningWorkProbe;
  try {
    probe = { ok: true, work: await runningWork(3000) };
  } catch {
    probe = { ok: false };
  }
  const decision = quitDecision(backend.status().state, probe);
  if (decision === "allow") return true;
  const { response } = await dialog.showMessageBox(
    decision === "warn_unknown"
      ? {
          type: "warning",
          buttons: ["Quit anyway", "Keep running"],
          defaultId: 1,
          cancelId: 1,
          title: "Could not check running work",
          message: "Could not check whether work is still running.",
          detail: "Quitting stops the backend and interrupts any active work.",
        }
      : {
          type: "warning",
          buttons: ["Quit anyway", "Keep running"],
          defaultId: 1,
          cancelId: 1,
          title: "Work is still running",
          message: `Still running: ${(probe as { ok: true; work: string[] }).work.join(", ")}.`,
          detail: "Quitting stops the backend; what is running is ended and recorded as interrupted.",
        },
  );
  return response === 0;
}
app.on("before-quit", quitHandler(confirmQuit, () => Promise.allSettled([docling.shutdown(), backend.shutdown()]), () => app.quit()));

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});

app.on("second-instance", () => {
  const w = BrowserWindow.getAllWindows()[0];
  if (w) {
    if (w.isMinimized()) w.restore();
    w.focus();
  } else createWindow();
});
