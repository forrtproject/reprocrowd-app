// The banner shown when the backend stops answering while a page is open. It reconnects by itself.
import { host } from "./api";
import { TITLES } from "./backend";
import { settingsDialog } from "./settings";
import type { AppShell } from "./shell";
import { esc } from "./util";

/** `shown`: the page has something to keep on screen (an opening page says itself what is wrong). `back`: load it again. */
export function watchConnection(shell: AppShell, shown: () => boolean, back: () => unknown) {
  const el = shell.backendBanner;
  el.setAttribute("role", "alert");
  let poll: number | undefined;
  const reconnect = async () => {
    const c = await host.checkBackend().catch(() => undefined);
    if (!c?.ok) return;
    clearInterval(poll);
    el.hidden = true;
    await back();
  };
  window.addEventListener("reprocrowd-backend-down", (e) => {
    if (!shown()) return;
    const { code, message } = (e as CustomEvent).detail as { code: string; message: string };
    el.hidden = false;
    el.innerHTML = `<b>${esc(TITLES[code] ?? "Lost the connection to the ReproCrowd backend")}.</b> ${esc(message)}
      <span class="spacer"></span><span class="muted small">Reconnects automatically.</span><button id="banner-retry">Retry now</button><button id="banner-settings">Settings…</button>`;
    el.querySelector("#banner-retry")!.addEventListener("click", reconnect);
    el.querySelector("#banner-settings")!.addEventListener("click", () => settingsDialog(() => reconnect()));
    clearInterval(poll);
    poll = window.setInterval(reconnect, 5000);
  });
}
