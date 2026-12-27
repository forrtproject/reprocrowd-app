// The only bridge between the UI and the main process: one call() into main/api.ts, word of changed files in the folder
// the page asked to watch, and the path of a dropped or
// chosen file (the backend runs on this computer, so files are added by path instead of being copied through IPC).
import { contextBridge, ipcRenderer, webUtils } from "electron";

contextBridge.exposeInMainWorld("reprocrowd", {
  call: (method: string, args: unknown[]) => ipcRenderer.invoke("call", method, args),
  onFilesChanged: (fn: (paths: string[] | null) => void) => {
    ipcRenderer.on("files-changed", (_e, paths: string[] | null) => fn(paths));
  },
  pathForFile: (file: File) => {
    try {
      return webUtils.getPathForFile(file) || null;
    } catch {
      return null;
    }
  },
});
