// Editorial Home view rendered inside the unified shell canvas (#scroll > #thread):
// Brand lockup + plain typographic News list with dynamic edge-Fade scroll + right Links column. Only the news scrolls.
// Setup shows what the Account Bar doesn't already say (Docling), and goes once that is installed.
// Primary actions live in the left sidebar ("+ New reproduction" and Account Bar menu) so nothing is duplicated here.
import logo from "../../resources/hex-sticker.gif";
import { type DoclingStatus, host } from "./api";
import { HOME_LINKS, HOME_NEWS } from "./news-data";
import type { AppShell } from "./shell";
import { esc, showError } from "./util";

/** Pure helper: compute dynamic fade mask classes from scroll geometry. */
export function newsFadeState(scrollTop: number, scrollHeight: number, clientHeight: number): { up: boolean; down: boolean } {
  const up = scrollTop > 2;
  const down = scrollTop + clientHeight < scrollHeight - 2;
  return { up, down };
}

/** Pure helper: what Setup says about Docling; "" once it is ready (or its state is unknown). */
export function doclingLine(d: Pick<DoclingStatus, "available" | "running"> | null): string {
  if (!d || d.available) return "";
  if (d.running) return `<span class="busy-line"><span class="spinner" aria-hidden="true"></span> Installing Docling…</span>`;
  return `Docling reads the tables in PDF papers. <span class="m">Optional: you can install it when you start a reproduction from a PDF.</span>`;
}

export function renderHome(shell: AppShell): () => void {
  document.title = "ReproCrowd";
  shell.mobileTitle.textContent = "ReproCrowd";
  shell.mobileStatus.textContent = "";
  shell.sidebar.setScope(null);

  shell.thread.innerHTML = `
    <div class="rc-home">
      <header class="home-brand">
        <img src="${logo}" alt="" class="home-logo" />
        <div class="home-brand-copy">
          <h1>ReproCrowd</h1>
          <p class="m">Crowdsourcing transparent, auditable AI reproductions of scientific papers.</p>
        </div>
      </header>
      <div class="home-grid">
        <section class="home-news-col" aria-labelledby="home-news-heading">
          <h2 id="home-news-heading">News</h2>
          <div class="nwrap" id="home-nwrap">
            <div class="news" id="home-news" tabindex="0" aria-label="ReproCrowd news">
              ${HOME_NEWS.map((item) => `
                <article class="news-item">
                  <div class="news-meta sm m">
                    <span class="num">${esc(item.date)}</span>
                    <span class="news-dot" aria-hidden="true">·</span>
                    <span>${esc(item.tag)}</span>
                  </div>
                  <h3>${esc(item.title)}</h3>
                  <p>${esc(item.body)}${item.url ? ` <a href="#" data-ext-url="${esc(item.url)}">Learn more →</a>` : ""}</p>
                </article>`).join("")}
            </div>
          </div>
        </section>
        <aside class="home-side-col" aria-label="Links and setup">
          <section class="home-links">
            <h2>Links</h2>
            <ul class="link-list">
              ${HOME_LINKS.map((l) => `<li>
                <a href="#" data-ext-url="${esc(l.url)}">
                  <b>${esc(l.label)}</b>
                  <span class="sm m">${esc(l.hint)}</span>
                </a>
              </li>`).join("")}
            </ul>
          </section>
          <section class="home-setup" id="home-setup" hidden>
            <h2>Setup</h2>
            <p class="sm" id="home-docling" role="status"></p>
          </section>
        </aside>
      </div>
    </div>`;

  // External links go through main process openUrl.
  shell.thread.querySelectorAll<HTMLAnchorElement>("[data-ext-url]").forEach((a) => {
    a.addEventListener("click", (e) => {
      e.preventDefault();
      host.openUrl(a.dataset.extUrl!).catch((err) => showError("Opening link", err));
    });
  });

  // Dynamic edge-Fade mask on the independently scrollable News column.
  const nwrap = shell.thread.querySelector<HTMLElement>("#home-nwrap")!;
  const news = shell.thread.querySelector<HTMLElement>("#home-news")!;
  const syncFade = () => {
    const { up, down } = newsFadeState(news.scrollTop, news.scrollHeight, news.clientHeight);
    nwrap.classList.toggle("up", up);
    nwrap.classList.toggle("down", down);
  };
  news.addEventListener("scroll", syncFade, { passive: true });
  const ro = new ResizeObserver(syncFade);
  ro.observe(news);
  requestAnimationFrame(syncFade);

  let disposed = false;
  let doclingTimer: number | undefined;
  const loadSetup = async () => {
    window.clearTimeout(doclingTimer);
    const docling = await host.doclingStatus().catch(() => null);
    if (disposed) return;
    const line = doclingLine(docling);
    shell.thread.querySelector<HTMLElement>("#home-setup")!.hidden = !line;
    shell.thread.querySelector<HTMLElement>("#home-docling")!.innerHTML = line;
    if (docling?.running) doclingTimer = window.setTimeout(() => void loadSetup(), 2000);
  };
  void loadSetup();

  return () => {
    disposed = true;
    window.clearTimeout(doclingTimer);
    ro.disconnect();
    news.removeEventListener("scroll", syncFade);
  };
}
