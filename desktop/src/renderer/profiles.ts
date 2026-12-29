// The AI provider line of a reproduction, with its Advanced panel. A paper and its checks have one set of settings, kept by the backend
// (GET /ai-settings): each task follows the app default until something runs, unless one was chosen. A later change puts what was made
// with the earlier settings out of date, so it asks first.
import { variantName, type AiChanges, type Task } from "../provider-types";
import { cliModel, cliOf, host, modelCompatible, type ProviderCatalog } from "./api";
import { loadProviders } from "./llm";
import { cliStates, label, providerText, type Profile, type State } from "./llm-status";
import { PURE_AI_VOIDING_LABEL } from "./pure-ai-guard";
import { modal } from "./panel";
import type { AiSection, AiSettings, Go } from "./types";
import { esc, showAllSuggestions } from "./util";

const titles = { extraction: "Extraction", coding: "Code generation", interpretation: "Interpretation", descriptive: "Descriptive check" };
const kindOf = (task: Task) => task === "coding" ? "agent" : "llm";

/** All previews and starts resolve the same choice. A missing explicit choice
 * must fail under its own name, never silently send data to another provider. */
export function taskProvider<T extends Profile>(profiles: T[], ai: AiSettings | null, task: Task) {
  const choice = ai?.tasks[task].choice; // none: the default names no model or effort
  const selected = profiles.find((p) => choice ? p.name === choice.profile : p.default);
  const model = choice?.model;
  const text = choice && !selected ? "Saved provider unavailable. Check Advanced." : providerText(selected, model);
  return { selected, text, request: { profile: choice?.profile ?? selected?.name, model } };
}

/** What a change puts out of date: made with the present settings of a task that gets others. */
export function madeWith(ai: AiSettings, changes: AiChanges): AiSection[] {
  return [...new Set((Object.keys(changes) as Task[]).flatMap((task) => ai.tasks[task].used_by))];
}

const CHECKS: Partial<Record<AiSection, string>> = { computational: "Computational", recreation: "Recreation", descriptive: "Descriptive" };
const list = (names: string[]) => names.length < 3 ? names.join(" and ") : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;

/** The question before a change of AI settings puts something out of date. */
export function aiChangeHtml(sections: AiSection[]): string {
  const checks = sections.flatMap((s) => CHECKS[s] ?? []);
  const names = [...(sections.includes("extraction") ? ["the extraction"] : []),
    ...(checks.length ? [`the ${list(checks)} ${checks.length === 1 ? "check" : "checks"}`] : []),
    ...(sections.includes("interpretation") ? ["the interpretation"] : [])];
  const one = sections.length === 1;
  return `<h3>This invalidates ${esc(list(names))}</h3>
    <p>${one ? "It was" : "They were"} made with the current AI settings. If you change them, ${one ? "it no longer counts until you run it" : "they no longer count until you run them"} again. Nothing is deleted, and changing the settings back undoes this.</p>
    <menu><button type="button" value="cancel">Cancel</button><button type="button" value="ok" class="primary">Change anyway</button></menu>`;
}

/** Ask, in a pop-up, before a change of AI settings puts something out of date. Returns the change's query; null: cancelled. */
export async function confirmAiChange(sections: AiSection[]): Promise<Go | null> {
  if (!sections.length) return {};
  const dlg = modal("dlg-invalidates", aiChangeHtml(sections));
  dlg.querySelectorAll<HTMLButtonElement>("menu button").forEach((b) => b.addEventListener("click", () => dlg.close(b.value)));
  return new Promise((resolve) => dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok" ? { breaking: true } : null)));
}

/** Never send a model through a different command after a settings edit. */
export function taskChoice(catalog: ProviderCatalog, task: Task, preset: string, model: string, effort: string) {
  const profile = variantName(preset, effort);
  if (!model.trim() || !effort.trim()) throw new Error(`Enter a model and effort for ${titles[task]}.`);
  if (catalog[kindOf(task)][profile] !== preset) throw new Error(`Choose an available effort for ${titles[task]}.`);
  return { profile, model: model.trim() };
}

function taskRow(row: HTMLElement, task: Task, state: State, catalog: ProviderCatalog, ai: AiSettings) {
  const kind = kindOf(task);
  const profiles = state.profiles!.filter((p) => p.kind === kind);
  const def = profiles.find((p) => p.default);
  const current = taskProvider(profiles, ai, task);
  const { choice, source } = ai.tasks[task];
  const saved = source === "default" ? null : choice;
  const installed = cliStates(state).filter((c) => c.installed);
  const presets = catalog.presets.filter((p) => installed.some((c) => c.cli === p.cli) ||
    p.preset === catalog[kind][current.selected?.name ?? ""]);
  const custom = profiles.filter((p) => !Object.hasOwn(catalog[kind], p.name) && (p.model || p.effort));
  const listId = "models-" + crypto.randomUUID();
  row.innerHTML = `<strong>${titles[task]}</strong>
    <label>Provider<select name="provider">
      <option value="">App default${def ? ` · ${esc(label(cliOf(def.argv)))}` : ""}</option>
      ${presets.map((p) => `<option value="${esc(p.preset)}">${esc(label(p.cli))}</option>`).join("")}
      ${custom.map((p) => `<option value="custom/${esc(p.name)}">Custom · ${esc(p.name)}</option>`).join("")}
    </select></label>
    <label>Model<input name="model" list="${listId}" autocomplete="off" placeholder="Select or type a model"><datalist id="${listId}"></datalist></label>
    <label>Effort<select name="effort"></select></label>
    <span class="provider-warning hint warn-inline"></span>`;
  const provider = row.querySelector("select")!;
  const model = row.querySelector<HTMLInputElement>("[name=model]")!;
  const effort = row.querySelector<HTMLSelectElement>("[name=effort]")!;
  const preset = () => presets.find((p) => p.preset === provider.value);
  /** Settings that run the same as the present ones, maybe under another name, are no change. */
  const same = (name: string, to: { model?: string; effort?: string }) => !!saved && saved.model === to.model && saved.effort === to.effort
    && (name === saved.profile || (Object.hasOwn(catalog[kind], name) && catalog[kind][name] === catalog[kind][saved.profile]));
  const existing = () => custom.find((p) => "custom/" + p.name === provider.value);
  const fill = (initial = false) => {
    const base = preset();
    const p = initial ? current.selected : existing() ?? (base ? undefined : def);
    const open = base?.cli === "opencode" && def && catalog[kind][def.name] === base.preset ? def : undefined;
    const cli = base?.cli ?? cliOf(p?.argv);
    const status = installed.find((c) => c.cli === cli);
    const issue = status?.problem ?? (!status && base ? "not installed" : "");
    row.querySelector(".provider-warning")!.textContent = issue ? `${label(cli)} · ${issue}. Check the AI provider in the sidebar.` : "";
    const models = state.models.available.filter((m) => modelCompatible(m, [cli]));
    row.querySelector("datalist")!.innerHTML = models.map((m) =>
      `<option value="${esc(cli === "opencode" ? m.id : cliModel(m.id))}">${esc(m.name)}</option>`).join("");
    model.value = (initial && current.request.model) || p?.model || open?.model || base?.model || "";
    const level = p?.effort || open?.effort || base?.effort || (base ? "high" : "");
    effort.replaceChildren(...(base?.levels ?? [level]).map((v) => new Option(v, v)));
    effort.value = level;
    model.disabled = !base;
    effort.disabled = !base || (base.cli === "agy" && /-(low|medium|high|xhigh)$/.test(model.value));
  };
  if (saved) {
    const name = saved.profile;
    const value = Object.hasOwn(catalog[kind], name) ? catalog[kind][name]! : "custom/" + name;
    if (![...provider.options].some((o) => o.value === value)) provider.add(new Option("Saved provider unavailable", value));
    provider.value = value;
  }
  fill(true);
  showAllSuggestions(model);
  const shown = () => JSON.stringify([provider.value, model.value.trim(), effort.value]);
  const before = shown();
  provider.onchange = () => fill();
  model.oninput = () => {
    const level = preset()?.cli === "agy" && model.value.match(/-(low|medium|high|xhigh)$/)?.[1];
    effort.disabled = !preset() || !!level;
    if (level) effort.value = level;
  };
  return {
    reset() { provider.value = ""; fill(); },
    /** Adds what was changed here. */
    read(changes: AiChanges) {
      if (shown() === before) return;
      if (!provider.value) {
        if (!def || source !== "fixed" || !same(def.name, def)) changes[task] = null;
        return;
      }
      const base = preset();
      const p = existing();
      if (!base && !p) throw new Error(`Choose an available provider for ${titles[task]}.`);
      const next = base ? taskChoice(catalog, task, base.preset, model.value, effort.value) : { profile: p!.name, model: undefined };
      if (!same(next.profile, { model: next.model ?? p?.model, effort: effort.value })) changes[task] = next;
    },
  };
}

/** Draws the line and returns `update`, to draw it again from the present settings; an open Advanced panel is left alone. */
export function mountProviders(root: HTMLElement, tasks: Task[], ai: () => AiSettings | null,
  confirmPureAiEdit: (action: string) => Promise<Go | null>, save: (changes: AiChanges, go: Go) => Promise<void>) {
  root.innerHTML = `<div class="provider-bar"><b>AI provider</b><span class="provider-summary"></span>
    <button class="ghost small-btn" type="button" aria-expanded="false">Advanced…</button></div>
    <div class="provider-options" hidden></div>`;
  const summary = root.querySelector(".provider-summary")!;
  const button = root.querySelector("button")!;
  const body = root.querySelector<HTMLElement>(".provider-options")!;
  let latest = 0;
  const update = async () => {
    const mine = ++latest;
    const s = await loadProviders().catch(() => null);
    const settings = ai();
    if (mine !== latest || !s?.profiles || !settings) return;
    const following = tasks.every((task) => settings.tasks[task].source === "default");
    const names = tasks.map((task) => taskProvider(s.profiles!.filter((p) => p.kind === kindOf(task)), settings, task).text);
    summary.textContent = new Set(names).size > 1 ? (following ? "Custom app defaults" : "Custom settings") : names[0] + (following ? " (default)" : "");
  };
  const close = () => { body.hidden = true; button.setAttribute("aria-expanded", "false"); };
  button.onclick = async () => {
    if (!body.hidden) return close();
    if (!(await confirmPureAiEdit(PURE_AI_VOIDING_LABEL.providersEdit))) return;
    button.setAttribute("aria-expanded", "true");
    body.hidden = false;
    body.innerHTML = '<span class="spinner"></span> Loading AI settings…';
    try {
      const [s, catalog] = await Promise.all([loadProviders(), host.providerCatalog()]);
      const settings = ai();
      if (!s.profiles || !settings) throw new Error("Cannot read providers. Check the backend in Settings.");
      body.innerHTML = `<form><p class="hint">${settings.started
        ? "This reproduction keeps these settings, whatever the app default is. Changing one invalidates what was made with it."
        : "This reproduction follows the app default until something runs in it. From then on it keeps its settings."}</p>
        ${tasks.map((task) => `<div class="provider-task" data-task="${task}"></div>`).join("")}
        <p role="status" class="provider-notice"></p>
        <div class="form-row"><button type="button" class="reset">Use app default</button><span class="spacer"></span>
        <button type="button" class="cancel">Cancel</button><button type="submit" class="primary">Save for this reproduction</button></div></form>`;
      const rows = tasks.map((task) => taskRow(body.querySelector<HTMLElement>(`[data-task="${task}"]`)!, task, s, catalog, settings));
      const form = body.querySelector("form")!;
      const msg = body.querySelector(".provider-notice")!;
      form.querySelector<HTMLButtonElement>(".cancel")!.onclick = close;
      form.querySelector<HTMLButtonElement>(".reset")!.onclick = () => { rows.forEach((row) => row.reset()); msg.textContent = ""; };
      form.oninput = () => { msg.textContent = ""; };
      form.onsubmit = async (e) => {
        e.preventDefault();
        const changes: AiChanges = {};
        try {
          rows.forEach((row) => row.read(changes));
          if (!Object.keys(changes).length) return close();
          const go = await confirmAiChange(madeWith(ai() ?? settings, changes));
          if (!go) return;
          form.inert = button.disabled = true;
          msg.innerHTML = '<span class="spinner"></span> Saving AI settings…';
          await save(changes, go);
          close();
        } catch (error) { msg.textContent = (error as Error).message; }
        finally { form.inert = button.disabled = false; }
      };
    } catch (e) { body.textContent = (e as Error).message; }
  };
  void update();
  return update;
}
