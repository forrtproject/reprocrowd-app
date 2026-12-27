/**
 * Handler for Electron's before-quit. The app quits once everything it started has stopped, so every attempt before
 * then is held back: quitting again (Cmd+Q twice, or closing the last window meanwhile) neither ends the app early
 * nor asks twice. `confirm` says whether to go ahead; if not, the app stays open and can be quit later.
 */
export function quitHandler(confirm: () => Promise<boolean>, stopAll: () => Promise<unknown>, quit: () => void) {
  let state: "open" | "quitting" | "stopped" = "open";
  return async (e: { preventDefault(): void }) => {
    if (state === "stopped") return;
    e.preventDefault();
    if (state === "quitting") return;
    state = "quitting";
    let go = false;
    try {
      go = await confirm();
    } finally {
      if (!go) state = "open";
    }
    if (!go) return;
    await stopAll().catch(() => {});
    state = "stopped";
    quit();
  };
}
