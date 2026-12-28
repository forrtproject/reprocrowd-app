// The Advanced panel is local to one reproduction. Each task follows the default
// until explicitly overridden. Only references live in the package's UI state.
import { variantName } from "../provider-types";
import { cliModel, cliOf, host, modelCompatible, type ProviderCatalog } from "./api";
import { loadProviders } from "./llm";
import { cliStates, label, providerText, type Profile, type State } from "./llm-status";
import type { Task, TaskProviders } from "./state";
import { esc, showAllSuggestions } from "./util";

const titles = { extraction: "Extraction", coding: "Code generation", interpretation: "Interpretation", descriptive: "Descriptive check" };
const kindOf = (task: Task) => task === "coding" ? "agent" : "llm";

/** All previews and starts resolve the same choice. A missing explicit choice
 * must fail under its own name, never silently send data to another provider. */
export function taskProvider<T extends Profile>(profiles: T[], providers: TaskProviders, task: Task) {
  const saved = providers?.[task];
  const selected = profiles.find((p) => saved ? p.name === saved.profile : p.default);
  const model = saved?.model;
  const text = saved && !selected ? "Saved provider unavailable. Check Advanced." : providerText(selected, model);
  return { selected, text, request: { profile: saved?.profile ?? selected?.name, model } };
}

/** Never send a model through a different command after a settings edit. */
export function taskChoice(catalog: ProviderCatalog, task: Task, preset: string, model: string, effort: string) {
  const profile = variantName(preset, effort);
  if (!model.trim() || !effort.trim()) throw new Error(`Enter a model and effort for ${titles[task]}.`);
  if (catalog[kindOf(task)][profile] !== preset) throw new Error(`Choose an available effort for ${titles[task]}.`);
  return { profile, model: model.trim() };
}

function taskRow(row: HTMLElement, task: Task, state: State, catalog: ProviderCatalog, saved: TaskProviders) {
  const kind = kindOf(task);
  const profiles = state.profiles!.filter((p) => p.kind === kind);
  const def = profiles.find((p) => p.default);
  const current = taskProvider(profiles, saved, task);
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
  if (saved[task]) {
    const name = saved[task]!.profile;
    const value = Object.hasOwn(catalog[kind], name) ? catalog[kind][name]! : "custom/" + name;
    if (![...provider.options].some((o) => o.value === value)) provider.add(new Option("Saved provider unavailable", value));
    provider.value = value;
  }
  fill(true);
  showAllSuggestions(model);
  provider.onchange = () => fill();
  model.oninput = () => {
    const level = preset()?.cli === "agy" && model.value.match(/-(low|medium|high|xhigh)$/)?.[1];
    effort.disabled = !preset() || !!level;
    if (level) effort.value = level;
  };
  return {
    reset() { provider.value = ""; fill(); },
    read(next: TaskProviders) {
      delete next[task];
      if (!provider.value) return;
      const base = preset();
      if (!base) {
        const p = existing();
        if (!p) throw new Error(`Choose an available provider for ${titles[task]}.`);
        next[task] = saved[task]?.profile === p.name ? saved[task] : { profile: p.name };
        return;
      }
      next[task] = taskChoice(catalog, task, base.preset, model.value, effort.value);
    },
  };
}

export function mountProviders(root: HTMLElement, tasks: Task[], providers: TaskProviders, save: (next: TaskProviders) => Promise<void>) {
  root.innerHTML = `<div class="provider-bar"><b>AI provider</b><span class="provider-summary"></span>
    <button class="ghost small-btn" type="button" aria-expanded="false">Advanced…</button></div>
    <div class="provider-options" hidden></div>`;
  const summary = root.querySelector(".provider-summary")!;
  const button = root.querySelector("button")!;
  const body = root.querySelector<HTMLElement>(".provider-options")!;
  const hasOverrides = tasks.some((task) => providers[task]);
  summary.textContent = hasOverrides ? "Custom settings" : "App default";
  const loaded = loadProviders().then((s) => {
    if (s.profiles) {
      const names = tasks.map((task) => taskProvider(s.profiles!.filter((p) => p.kind === kindOf(task)), providers, task).text);
      if (new Set(names).size === 1) summary.textContent = names[0] + (hasOverrides ? "" : " (default)");
      else summary.textContent = hasOverrides ? "Custom settings" : "Custom app defaults";
    }
    return s;
  }).catch(() => null);
  const close = () => { body.hidden = true; button.setAttribute("aria-expanded", "false"); };
  button.onclick = async () => {
    if (!body.hidden) return close();
    button.setAttribute("aria-expanded", "true");
    body.hidden = false;
    body.innerHTML = '<span class="spinner"></span> Loading AI settings…';
    try {
      const [s, catalog] = await Promise.all([loaded, host.providerCatalog()]);
      if (!s?.profiles) throw new Error("Cannot read providers. Check the backend in Settings.");
      body.innerHTML = `<form><p class="hint">These choices apply only to this reproduction. Select a provider to change its model or effort.</p>
        ${tasks.map((task) => `<div class="provider-task" data-task="${task}"></div>`).join("")}
        <p role="status" class="provider-notice"></p>
        <div class="form-row"><button type="button" class="reset">Reset to defaults</button><span class="spacer"></span>
        <button type="button" class="cancel">Cancel</button><button type="submit" class="primary">Save for this reproduction</button></div></form>`;
      const rows = tasks.map((task) => taskRow(body.querySelector<HTMLElement>(`[data-task="${task}"]`)!, task, s, catalog, providers));
      const form = body.querySelector("form")!;
      const msg = body.querySelector(".provider-notice")!;
      form.querySelector<HTMLButtonElement>(".cancel")!.onclick = close;
      form.querySelector<HTMLButtonElement>(".reset")!.onclick = () => { rows.forEach((row) => row.reset()); msg.textContent = ""; };
      form.oninput = () => { msg.textContent = ""; };
      form.onsubmit = async (e) => {
        e.preventDefault();
        const next = { ...providers };
        try {
          rows.forEach((row) => row.read(next));
          form.inert = button.disabled = true;
          msg.innerHTML = '<span class="spinner"></span> Saving AI settings…';
          await save(next);
          mountProviders(root, tasks, next, save);
        } catch (error) { msg.textContent = (error as Error).message; }
        finally { form.inert = button.disabled = false; }
      };
    } catch (e) { body.textContent = (e as Error).message; }
  };
}
