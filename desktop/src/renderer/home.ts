// Editorial Home view rendered inside the unified shell canvas (#scroll > #thread):
// Brand lockup + plain typographic News list with dynamic edge-Fade scroll + right Links & collapsible Setup column.
// Primary actions live in the left sidebar ("+ New reproduction" and Account Bar menu) so nothing is duplicated here.
import logo from "../../resources/hex-sticker.gif";
import { host } from "./api";
import { loadLlmSummary } from "./llm";
import { HOME_LINKS, HOME_NEWS } from "./news-data";
import { settingsDialog } from "./settings";
import { llmDialog } from "./llm";
import type { AppShell } from "./shell";
import { esc, showError } from "./util";

/** Pure helper: compute dynamic fade mask classes from scroll geometry. */
export function newsFadeState(scrollTop: number, scrollHeight: number, clientHeight: number): { up: boolean; down: boolean } {
  const up = scrollTop > 2;
  const down = scrollTop + clientHeight < scrollHeight - 2;
  return { up, down };
}

export function renderHome(shell: AppShell, onRefreshAccount: () => void): () => void {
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
          <div class="sep" id="home-news-heading">News</div>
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
            <div class="sep">Links</div>
            <ul class="link-list">
              ${HOME_LINKS.map((l) => `<li>
                <a href="#" data-ext-url="${esc(l.url)}">
                  <b>${esc(l.label)}</b>
                  <span class="sm m">${esc(l.hint)}</span>
                </a>
              </li>`).join("")}
            </ul>
          </section>
          <details class="home-setup" id="home-setup">
            <summary><span class="setup-summary-text">Setup</span><span class="tag" id="setup-badge">Checking…</span></summary>
            <ul class="setup-list" id="setup-list">
              <li class="sm m busy-line"><span class="spinner" aria-hidden="true"></span> Checking local environment…</li>
            </ul>
          </details>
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

  // Load collapsible Setup checklist using keychain-safe getSetup(), LLM summary, and Docling status.
  let disposed = false;
  let doclingTimer: number | undefined;
  const loadSetup = async () => {
    window.clearTimeout(doclingTimer);
    doclingTimer = undefined;
    const [setup, llm, docling] = await Promise.all([
      host.getSetup().catch(() => ({ sandbox: true, hasName: false, name: "", hasToken: false })),
      loadLlmSummary().catch(() => ({ level: "warn" as const, label: "AI unavailable", detail: "Could not check CLIs" })),
      host.doclingStatus().catch(() => null),
    ]);
    if (disposed) return;
    if (docling?.running) {
      doclingTimer = window.setTimeout(() => void loadSetup(), 2000);
    }
    const rows: { ok: boolean; label: string; detail: string; action?: string }[] = [
      { ok: llm.level === "ok", label: "AI provider", detail: llm.level === "ok" ? llm.label : llm.detail, action: "llm" },
      { ok: setup.hasName, label: "Creator name", detail: setup.hasName ? (setup.name || "Configured") : "Needed for Zenodo deposits", action: "zenodo" },
      { ok: setup.hasToken, label: setup.sandbox ? "Zenodo sandbox token" : "Zenodo token", detail: setup.hasToken ? "Connected" : "Optional unless depositing", action: "zenodo" },
      {
        ok: !!docling?.available,
        label: "Docling for PDFs",
        detail: docling?.available ? "Ready for PDF tables" : docling?.running ? "Installing…" : "Optional; keeps PDF table structure",
      },
    ];
    const readyCount = rows.filter((r) => r.ok).length;
    const badge = shell.thread.querySelector<HTMLElement>("#setup-badge");
    const list = shell.thread.querySelector<HTMLElement>("#setup-list");
    const details = shell.thread.querySelector<HTMLDetailsElement>("#home-setup");
    if (!badge || !list || !details) return;
    badge.textContent = readyCount === rows.length ? "Ready" : `${readyCount} / ${rows.length}`;
    badge.className = `tag ${readyCount === rows.length ? "done" : readyCount >= 2 ? "" : "need"}`;
    // Expand by default only when core AI setup still needs attention.
    if (llm.level !== "ok") details.open = true;
    list.innerHTML = rows.map((r) => `
      <li class="setup-row ${r.ok ? "ok" : "miss"}">
        <span class="setup-mark" aria-hidden="true">${r.ok ? "✓" : "○"}</span>
        <span class="setup-copy">
          <b>${esc(r.label)}</b>
          <span class="sm m">${esc(r.detail)}</span>
        </span>
        ${r.action ? `<button type="button" class="ghost small-btn" data-setup-act="${r.action}">${r.ok ? "Manage" : "Set up"}</button>` : ""}
      </li>`).join("");
    list.querySelectorAll<HTMLButtonElement>("[data-setup-act]").forEach((b) => {
      b.addEventListener("click", () => {
        if (b.dataset.setupAct === "llm") {
          llmDialog(() => {
            onRefreshAccount();
            void loadSetup();
          });
        } else {
          settingsDialog(() => {
            onRefreshAccount();
            void loadSetup();
          }, "zenodo");
        }
      });
    });
  };
  void loadSetup();

  return () => {
    disposed = true;
    window.clearTimeout(doclingTimer);
    ro.disconnect();
    news.removeEventListener("scroll", syncFade);
  };
}
