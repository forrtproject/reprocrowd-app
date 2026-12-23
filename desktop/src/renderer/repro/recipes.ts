import { ApiError, host } from "../api";
import { esc, modal } from "../util";

export interface Recipe {
  name: string;
  task: string;
  description: string;
  default: boolean;
  prompt: string;
  schema_name: string;
  schema_text: string;
  adapter_name: string;
  adapter_source: string;
  derived_from: string | null;
  digest: string;
}

// Definitions are fixed for the lifetime of the backend. Retry a failed load.
let catalog: Recipe[] | undefined;
export async function loadRecipes() {
  try {
    return catalog ??= await host.service<Recipe[]>("/v1/recipes");
  } catch (e) {
    // A custom backend can speak this API version but predate recipe discovery.
    if (e instanceof ApiError && e.problem?.status === 404) return [];
    throw e;
  }
}

type Task = "targets" | "actions";

function selected(list: Recipe[], task: Task, name: string) {
  return list.find((r) => r.task === task && (name ? r.name === name : r.default));
}

function description(r: Recipe, automatic: boolean) {
  return (automatic ? "For new targets, the default recipe is " + r.name.split("/")[1] + ". " : "") + r.description;
}

export function recipePicker(list: Recipe[], task: Task, name: string, automatic = false, off = "") {
  const active = selected(list, task, name);
  if (!active) return '<p class="hint">Update the backend to browse recipes. The workflow will use its usual defaults.</p>';
  const id = "recipe-" + task;
  const options = list.filter((r) => r.task === task).map((r) =>
    `<option value="${esc(r.name)}" ${r === active && (name || !automatic) ? "selected" : ""}>${esc(r.name.split("/")[1])}${r.default ? " (default)" : ""}</option>`).join("");
  return `<div class="recipe-picker" data-task="${task}">
    <div class="auto-actions"><label for="${id}">${task === "targets" ? "Targets" : "Analysis plan"} recipe</label>
      <select id="${id}" aria-describedby="${id}-description" ${off}>${automatic ? '<option value="">Automatic</option>' : ""}${options}</select>
      <button type="button" class="view-recipe">View definition</button></div>
    <p class="hint" aria-live="polite" id="${id}-description">${esc(description(active, automatic && !name))}</p></div>`;
}

export function bindRecipe(body: HTMLElement, list: Recipe[], task: Task, change: (name: string) => void) {
  const root = body.querySelector<HTMLElement>(`.recipe-picker[data-task="${task}"]`);
  if (!root) return;
  const select = root.querySelector("select")!;
  select.addEventListener("change", () => {
    change(select.value);
    root.querySelector("p")!.textContent = description(selected(list, task, select.value)!, !select.value);
  });
  root.querySelector("button")!.addEventListener("click", () => {
    const current = selected(list, task, select.value)!;
    const dlg = modal("dlg-wide", `<form method="dialog"><h3>Recipe definitions</h3>
      <label>Inspect recipe <select>${list.map((r) => `<option ${r === current ? "selected" : ""}>${esc(r.name)}</option>`).join("")}</select></label>
      <p class="hint">Browsing here leaves your workflow choices unchanged.</p>
      <div class="recipe-files"></div><menu><button>Close</button></menu></form>`);
    const browse = dlg.querySelector("select")!;
    const render = () => { dlg.querySelector(".recipe-files")!.innerHTML = definition(list[browse.selectedIndex]); };
    browse.addEventListener("change", render);
    render();
  });
}

export function definition(r: Recipe) {
  const file = (label: string, text: string, open = false) =>
    `<details ${open ? "open" : ""}><summary>${esc(label)}</summary><pre class="log" tabindex="0">${esc(text)}</pre></details>`;
  return `<p>${esc(r.description)}</p>
    ${file("Prompt template", r.prompt, true)}
    ${file("Answer schema · " + r.schema_name, r.schema_text)}
    ${file("Adapter · " + r.adapter_name, r.adapter_source)}
    <p class="hint">${r.default ? "Default for " + esc(r.task) + ". " : ""}${r.derived_from ? "Derived from " + esc(r.derived_from) + ". " : ""}<code>${esc(r.digest)}</code></p>`;
}
