// The global AI provider selector and the account bar.
import { cliOf, host, type ProviderCatalog } from "./api";
import { cliStates, commonDefault, label, LOGIN, providerText, status, type Level, type Profile, type State } from "./llm-status";
import { esc, modal, showError } from "./util";

export async function loadProviders(refresh = false): Promise<State> {
  const models = await host.llmModels(refresh);
  // null when the backend can't list its profiles (e.g. still starting): the status then judges installs and logins only.
  const profiles = await Promise.all([host.service<Profile[]>("/v1/llm-profiles"), host.service<Profile[]>("/v1/agent-profiles")])
    .then(([llm, agent]) => [...llm.map((p) => ({ ...p, kind: "llm" as const })), ...agent.map((p) => ({ ...p, kind: "agent" as const }))]).catch(() => null);
  return { models, profiles };
}

const light = (level: Level) => `<span class="llm-light" data-level="${level}" aria-hidden="true"></span>`;
/** The header button. `changed` runs after the dialog closes if models or profiles were changed in it. `refresh`
 * checks again, e.g. after Settings saved a backend configuration that may define other profiles. */
export function llmButton(className: string, changed: () => void): { button: HTMLButtonElement; refresh: () => void } {
  const button = document.createElement("button");
  button.id = "llm-btn";
  button.type = "button";
  button.className = className;
  button.innerHTML = `${light("checking")} AI provider`;
  const show = (level: Level, text: string) => {
    button.querySelector<HTMLElement>(".llm-light")!.dataset.level = level;
    button.title = text;
    button.setAttribute("aria-label", `AI provider: ${text}`);
  };
  let latest = 0; // checks can overlap (e.g. one still running when the dialog closes): only the newest is shown
  const update = async (refresh = false) => {
    const mine = ++latest;
    show("checking", "Looking for coding CLIs…");
    try {
      const st = status(await loadProviders(refresh));
      if (mine === latest) show(st.level, st.text);
    } catch (e) {
      if (mine === latest) show("warn", `Could not check the coding CLIs: ${(e as Error).message}`);
    }
  };
  button.addEventListener("click", () => llmDialog((didChange) => { void update(); if (didChange) changed(); }));
  void update();
  return { button, refresh: () => void update() };
}

export interface LlmSummary { level: Level; label: string; detail: string }

/** Compact summary for the persistent bottom-left Account Bar (never blocks rendering). */
export async function loadLlmSummary(refresh = false): Promise<LlmSummary> {
  const s = await loadProviders(refresh);
  const st = status(s);
  const chosen = commonDefault(s.profiles);
  const ready = cliStates(s).filter((c) => c.installed && !c.problem);
  const isReadyProfile = (p: Profile) => p.available !== false && !!p.model && !!p.effort && ready.some((c) => c.cli === cliOf(p.argv));
  const defaults = s.profiles?.filter((p) => p.default) ?? [];
  if (chosen && defaults.every(isReadyProfile)) return { level: "ok", label: label(cliOf(chosen.argv)), detail: chosen.model! };
  if (st.level === "none") return { level: "none", label: "No AI provider", detail: "Install a supported CLI" };
  if (defaults.length === 2 && defaults.every(isReadyProfile)) return { level: "ok", label: "Custom defaults", detail: "Different task settings" };
  return { level: "warn", label: "AI needs attention", detail: chosen ? `Check ${label(cliOf(chosen.argv))}` : "Choose a default provider" };
}

type Preset = ProviderCatalog["presets"][number];
export function currentPreset(s: State, catalog: ProviderCatalog): Preset | undefined {
  const current = commonDefault(s.profiles);
  if (!current) return;
  return catalog.presets.find((p) => p.cli === cliOf(current.argv)
    && (!p.model || (current.model === p.model && current.effort === p.effort))
    && s.profiles!.filter((x) => x.default).every((x) => catalog[x.kind!][x.name] === p.preset));
}

export async function llmDialog(closed: (changed: boolean) => void) {
  let changed = false;
  const dlg = modal("dlg-llm", `<form method="dialog">
    <h3>Default AI provider</h3>
    <p class="hint">Used for all tasks unless you choose otherwise in a reproduction.</p>
    <div class="llm-body"></div>
    <p class="hint">ReproCrowd uses your CLI login. Claude Code and Codex may bill an API key set in your environment.</p>
    <p role="status" class="provider-notice"></p>
    <menu><button type="button" class="llm-refresh">Detect again</button><span class="spacer"></span>
      <button value="cancel" formnovalidate>Cancel</button><button value="save" class="primary">Save default</button></menu>
    </form>`);
  const body = dlg.querySelector<HTMLElement>(".llm-body")!;
  const notice = dlg.querySelector<HTMLElement>(".provider-notice")!;
  const save = dlg.querySelector<HTMLButtonElement>('[value="save"]')!;
  const refresh = dlg.querySelector<HTMLButtonElement>(".llm-refresh")!;
  let selected: Preset | undefined;
  let saving = false;
  let generation = 0;
  dlg.addEventListener("close", () => closed(changed));
  dlg.addEventListener("cancel", (e) => { if (saving) e.preventDefault(); });

  async function render(again = false) {
    const mine = ++generation;
    selected = undefined;
    save.setAttribute("aria-disabled", "true");
    notice.textContent = "";
    body.innerHTML = '<p class="waiting"><span class="spinner"></span> Detecting providers…</p>';
    try {
      const [s, catalog] = await Promise.all([loadProviders(again), host.providerCatalog()]);
      if (mine !== generation || !dlg.open) return;
      if (!s.profiles) throw new Error("Cannot read the current provider. Check the backend in Settings.");
      if (again) changed = true;
      const current = currentPreset(s, catalog);
      const clis = cliStates(s);
      const providers = catalog.presets.filter((p) => clis.some((c) => c.cli === p.cli && c.installed))
        .sort((a, b) => label(a.cli).localeCompare(label(b.cli)));
      const defaults = s.profiles.filter((p) => p.default);
      const existing = defaults.map((p) => `${p.kind === "agent" ? "Code" : "Text"} · ${esc(providerText(p))}`).join("<br>");
      const models = s.models.available.filter((m) => m.cli === "opencode");
      const open = defaults.find((p) => cliOf(p.argv) === "opencode");
      body.innerHTML = `${existing && (!current || !providers.includes(current)) ? `<p class="hint">Current settings<br>${existing}</p>` : ""}
        ${providers.length ? "" : '<p>Install Claude Code, Codex, Antigravity or OpenCode and sign in, then choose Detect again.</p>'}
        ${providers.map((p) => {
          const c = clis.find((x) => x.cli === p.cli)!;
          const problem = c.problem;
          const login = LOGIN.has(p.cli) && (!c.signedIn || c.loginUnknown);
          const blocked = !!problem && !c.loginUnknown;
          return `<div class="provider-card">
            <div class="provider-line"><label><input type="radio" name="provider" value="${esc(p.preset)}"
              ${current === p ? "checked" : ""} ${blocked ? "disabled" : ""}>
              <span><b>${esc(label(p.cli))}</b><small>${p.model ? `${esc(p.model)} · ${esc(p.effort)} effort` : "Choose a model and variant"}</small></span></label>
              <span class="provider-connection">${light(problem ? "warn" : "ok")} ${esc(problem || "Connected")}</span>
              ${login ? `<button type="button" data-login="${p.cli}">Log in…</button>` : ""}</div>
            ${p.cli === "opencode" ? `<div class="provider-setup">
              <label>Model<select name="model"><option value="">Choose a model</option>${models.map((m) =>
                `<option value="${esc(m.id)}" ${m.id === open?.model ? "selected" : ""}>${esc(m.id)}</option>`).join("")}</select></label>
              <label>Variant<input name="effort" value="${esc(open?.effort || "high")}"></label></div>` : ""}
          </div>`;
        }).join("")}`;
      const sync = () => {
        selected = providers.find((p) => p.preset === body.querySelector<HTMLInputElement>("input:checked:enabled")?.value);
        const incomplete = selected?.cli === "opencode" && (!body.querySelector<HTMLSelectElement>("[name=model]")?.value ||
          !body.querySelector<HTMLInputElement>("[name=effort]")?.value.trim());
        save.setAttribute("aria-disabled", String(!selected || incomplete));
        notice.textContent = "";
      };
      body.oninput = sync;
      sync();
      body.querySelectorAll<HTMLButtonElement>("[data-login]").forEach((b) => b.onclick = async () => {
        try { notice.textContent = `${await host.cliLogin(b.dataset.login!)} Then press Detect again.`; }
        catch (e) { showError("Logging in", e); }
      });
    } catch (e) {
      if (mine === generation) body.textContent = (e as Error).message;
    }
  }

  refresh.onclick = () => { void render(true); };
  dlg.querySelector("form")!.onsubmit = async (e) => {
    if ((e.submitter as HTMLButtonElement)?.value !== "save") return;
    e.preventDefault();
    if (saving) return;
    if (!selected) { notice.textContent = "Select a connected provider first."; return; }
    const model = body.querySelector<HTMLSelectElement>("[name=model]")?.value;
    const effort = body.querySelector<HTMLInputElement>("[name=effort]")?.value.trim();
    if (!selected.model && (!model || !effort)) { notice.textContent = "Choose an OpenCode model and enter its variant."; return; }
    saving = true;
    dlg.querySelector("form")!.inert = true;
    notice.innerHTML = '<span class="spinner"></span> Saving default…';
    try {
      await host.saveProviders({ preset: selected.preset, model, effort });
      changed = true;
      dlg.close();
    } catch (err) {
      notice.textContent = (err as Error).message;
    } finally { saving = false; dlg.querySelector("form")!.inert = false; }
  };
  await render();
}
