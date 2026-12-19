// The app's activity log: one file in the user data folder (logs/reprocrowd.log) that keeps what happened across
// restarts, so an error can still be looked into after the window that showed it is closed. It records the app's
// start and end, errors in the main process and in windows, windows or helpers that crash, and every line the backend
// prints (with its Python tracebacks). Secrets are masked before anything is written. When the file passes MAX_BYTES
// it becomes reprocrowd.1.log (replacing the one before), so the log takes at most about twice that.
//
// A report on GitHub (issueUrl) also hides the home folder and keeps only the end of the log; the person sees the
// whole text in the browser and submits it there, or not.
import { app } from "electron";
import fs from "node:fs";
import path from "node:path";
import { formatEntry, issueUrl, type Source } from "./report-text";

const MAX_BYTES = 5 * 1024 * 1024;
export const logDir = () => path.join(app.getPath("userData"), "logs");
export const logFile = () => path.join(logDir(), "reprocrowd.log");
const oldLogFile = () => path.join(logDir(), "reprocrowd.1.log");

let size = -1;

export function write(source: Source, text: string) {
  try {
    const entry = formatEntry(source, text);
    if (size < 0) {
      fs.mkdirSync(logDir(), { recursive: true });
      size = fs.existsSync(logFile()) ? fs.statSync(logFile()).size : 0;
    }
    if (size + Buffer.byteLength(entry) > MAX_BYTES && size > 0) {
      fs.renameSync(logFile(), oldLogFile());
      size = 0;
    }
    fs.appendFileSync(logFile(), entry, { mode: 0o600 });
    size += Buffer.byteLength(entry);
  } catch {
    size = -1; // the log must never take the app down; try again from scratch next time
  }
}

/** The last `lines` lines of the log (the rotated file's end too, if the current one is shorter). */
export function tail(lines = 200): string {
  const read = (f: string) => (fs.existsSync(f) ? fs.readFileSync(f, "utf8") : "");
  try {
    // A file ends with a newline: its last, empty element isn't a line.
    const linesOf = (f: string) => read(f).split("\n").filter((l, i, a) => l || i < a.length - 1);
    let all = linesOf(logFile());
    if (all.length < lines) all = [...linesOf(oldLogFile()), ...all];
    return all.slice(-lines).join("\n");
  } catch {
    return "";
  }
}

let errorsThisMinute = 0;
let minute = 0;
/** An error a window reports; a window stuck in a loop of errors writes at most 60 a minute. */
export function windowError(text: string) {
  const now = Math.floor(Date.now() / 60_000);
  if (now !== minute) [minute, errorsThisMinute] = [now, 0];
  if (++errorsThisMinute > 60) return;
  write("window", errorsThisMinute === 60 ? `${text}\n(further window errors this minute are left out)` : text);
}

/** issueUrl with this app's environment and the end of its log; `backend` says which backend runs, and how. */
export function reportUrl(summary: string, details: string, backend: string) {
  const ctx = { version: app.getVersion(), platform: process.platform, arch: process.arch, electron: process.versions.electron, backend };
  return issueUrl(summary, details, ctx, tail(80));
}

/** Errors in the main process, and windows or helpers that end unexpectedly, go to the log. */
export function captureMainProcess() {
  write("app", `ReproCrowd ${app.getVersion()} started (${process.platform} ${process.arch}, Electron ${process.versions.electron})`);
  process.on("uncaughtException", (e) => write("app", `Uncaught exception: ${e?.stack ?? e}`));
  process.on("unhandledRejection", (e) => write("app", `Unhandled rejection: ${(e as Error)?.stack ?? e}`));
  app.on("render-process-gone", (_e, _wc, d) => write("app", `A window's renderer ended: ${d.reason} (exit code ${d.exitCode})`));
  app.on("child-process-gone", (_e, d) => d.reason !== "clean-exit" && write("app", `${d.type} process ended: ${d.reason} (exit code ${d.exitCode})`));
  app.on("will-quit", () => write("app", "ReproCrowd quit"));
}
