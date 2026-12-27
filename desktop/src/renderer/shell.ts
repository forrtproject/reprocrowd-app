// Persistent editorial two-column shell: fixed left Sidebar + scrollable main canvas (#scroll > #thread),
// mobile drawer header (<= 820px), update/sandbox/backend/problem banners.
import { Sidebar, type SidebarCallbacks } from "./sidebar";

export interface AppShell {
  sidebar: Sidebar;
  main: HTMLElement;
  scroll: HTMLElement;
  thread: HTMLElement;
  mobileTitle: HTMLElement;
  mobileStatus: HTMLElement;
  ribbon: HTMLElement;
  updateBanner: HTMLElement;
  backendBanner: HTMLElement;
  offline: HTMLElement;
  closeDrawer: () => void;
}

let currentShell: AppShell | null = null;

/** Mount the shell once into #app (idempotent: returns the existing shell if already mounted). */
export function mountShell(cb: SidebarCallbacks): AppShell {
  if (currentShell) return currentShell;
  const root = document.querySelector<HTMLElement>("#app")!;
  document.body.classList.add("view-shell");
  root.className = "rc-shell";
  root.innerHTML = `
    <aside id="side" aria-label="Paper list"></aside>
    <main id="main">
      <div id="ribbon" class="ribbon" hidden>Zenodo sandbox</div>
      <div id="update-banner" class="update-banner" hidden></div>
      <div id="banner" class="banner" hidden></div>
      <header id="hd">
        <button type="button" class="rb" id="burger" aria-controls="side" aria-expanded="false" aria-label="Show sidebar">☰</button>
        <h1 id="ttl"></h1>
        <span id="hst"></span>
      </header>
      <div id="offline" class="offline" hidden></div>
      <div id="scroll" tabindex="-1"><div id="thread"></div></div>
    </main>
    <div id="side-backdrop" hidden></div>
    <div id="menu" hidden></div>`;

  const sideEl = root.querySelector<HTMLElement>("#side")!;
  const menuEl = root.querySelector<HTMLElement>("#menu")!;
  const burger = root.querySelector<HTMLButtonElement>("#burger")!;
  const backdrop = root.querySelector<HTMLElement>("#side-backdrop")!;

  const syncDrawer = (open: boolean) => {
    document.body.classList.toggle("nav", open);
    backdrop.hidden = !open;
    burger.setAttribute("aria-expanded", String(open));
    burger.setAttribute("aria-label", open ? "Hide sidebar" : "Show sidebar");
  };
  burger.addEventListener("click", () => syncDrawer(!document.body.classList.contains("nav")));
  backdrop.addEventListener("click", () => syncDrawer(false));
  const desktopMq = window.matchMedia?.("(min-width: 821px)");
  desktopMq?.addEventListener?.("change", (ev) => {
    if (ev.matches) syncDrawer(false);
  });

  const sidebar = new Sidebar(sideEl, menuEl, cb);
  currentShell = {
    sidebar,
    main: root.querySelector<HTMLElement>("#main")!,
    scroll: root.querySelector<HTMLElement>("#scroll")!,
    thread: root.querySelector<HTMLElement>("#thread")!,
    mobileTitle: root.querySelector<HTMLElement>("#ttl")!,
    mobileStatus: root.querySelector<HTMLElement>("#hst")!,
    ribbon: root.querySelector<HTMLElement>("#ribbon")!,
    updateBanner: root.querySelector<HTMLElement>("#update-banner")!,
    backendBanner: root.querySelector<HTMLElement>("#banner")!,
    offline: root.querySelector<HTMLElement>("#offline")!,
    closeDrawer: () => syncDrawer(false),
  };
  return currentShell;
}

export function getShell(): AppShell | null {
  return currentShell;
}
