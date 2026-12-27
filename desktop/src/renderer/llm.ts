// The LLM button in the header (start page and package view): a status light for the coding CLIs, and a dialog with
// everything about them: the status with the profiles text parsing and code generation use by default, which CLIs are
// installed and signed in, their logins, and, under each CLI, the profiles that run it and a button to add one.
import { cliModel, cliOf, host } from "./api";
import { cliStates, freeName, label, LIST_ONLY, LOGIN, profileRows, status, type Level, type Profile, type ProfileRow, type State } from "./llm-status";
import { profileEditor, type EditorStart } from "./profiles";
import { confirmDialog, esc, modal, showError } from "./util";

async function load(refresh = false): Promise<State> {
  const models = await host.llmModels(refresh);
  // null when the backend can't list its profiles (e.g. still starting): the status then judges installs and logins only.
  const profiles = await Promise.all([host.service<Profile[]>("/v1/llm-profiles"), host.service<Profile[]>("/v1/agent-profiles")])
    .then(([llm, agent]) => [...llm.map((p) => ({ ...p, kind: "llm" as const })), ...agent.map((p) => ({ ...p, kind: "agent" as const }))]).catch(() => null);
  return { models, profiles };
}

const light = (level: Level) => `<span class="llm-light" data-level="${level}" aria-hidden="true"></span>`;
const TASKS = { llm: "text parsing", agent: "code generation" } as const;
const PRESETS: Record<string, EditorStart["preset"]> = { claude: "claude", codex: "codex", opencode: "opencode", agy: "agy" };
/** The last table row: profiles whose command is none of the listed tools (the form's "Other CLI" preset). */
const OTHER = "other";

/** A CLI's profiles as rows of the tools table: name, then model · effort with Edit… on the same line; then a row with
 * + Add profile. */
function profileRowsHtml(rows: ProfileRow[], cli: string): string {
  const add = LIST_ONLY.has(cli)
    ? `<span class="muted">${esc(label(cli))} is listed for its models only: ReproCrowd has no preset for it and can't run it.</span>`
    : cli === OTHER ? `${rows.length ? "" : `<span class="muted">No profile runs another command-line tool.</span> `}<button type="button" class="ghost small-btn" data-add="${OTHER}">+ Add profile</button>`
    : `${rows.length ? "" : `<span class="muted">No profile runs ${esc(label(cli))} yet.</span> `}<button type="button" class="ghost small-btn" data-add="${esc(cli)}">+ Add profile</button>`;
  // Under Other CLIs, each profile names the command it runs.
  const command = (r: ProfileRow) => cli === OTHER ? ` <code class="muted">${esc(cliOf((r.llm ?? r.agent)?.argv) || "no command")}</code>` : "";
  return rows.map((r) => `<tr class="llm-profile">
      <td><span class="llm-profile-name">${esc(r.name)}</span>${command(r)}${(r.llm ?? r.agent)?.available === false ? ` <span class="warn-inline">command not found</span>` : ""}</td>
      <td><div class="llm-line"><span>${r.model ? `<code>${esc(cliModel(r.model))}</code>` : `<span class="muted">no model: set one (Edit…); runs are refused until then</span>`}${r.effort ? ` <span class="muted">· ${esc(r.effort)} effort</span>` : ` <span class="muted">· no effort: set one (Edit…); runs are refused until then</span>`}</span>
        <button type="button" class="ghost small-btn" data-edit="${esc(r.name)}" data-kind="${r.llm ? "llm" : "agent"}"${r.llm && r.agent ? ` title="Opens the text-parsing profile; switch Operation in the form for the code-generation one"` : ""}>Edit…</button></div></td>
    </tr>`).join("") + `<tr class="llm-profile llm-profile-add"><td colspan="2">${add}</td></tr>`;
}

/** A task's default-profile picker: every profile of that kind, grouped by the CLI it runs (the tools below, then any
 * other command), the current default selected. */
function defaultPicker(kind: "llm" | "agent", profiles: Profile[] | null, order: string[]): string {
  const attrs = `data-default="${kind}" aria-label="Default profile for ${TASKS[kind]}"`;
  if (!profiles) return `<select ${attrs} disabled><option>profiles unknown</option></select>`;
  const mine = profiles.filter((p) => p.kind === kind);
  if (!mine.length) return `<select ${attrs} disabled><option>no profile</option></select>`;
  const groups = new Map<string, Profile[]>();
  for (const p of mine) {
    const cli = cliOf(p.argv);
    groups.set(cli, [...(groups.get(cli) ?? []), p]);
  }
  const clis = [...groups.keys()].sort((a, b) => (order.indexOf(a) + 1 || 99) - (order.indexOf(b) + 1 || 99) || a.localeCompare(b));
  // The model only where the name doesn't already say it (claude-opus runs claude-opus-5-5).
  const model = (p: Profile) => p.model && !cliModel(p.model).includes(p.name) ? ` · ${cliModel(p.model)}` : "";
  const option = (p: Profile) => `<option value="${esc(p.name)}"${p.default ? " selected" : ""}>${esc(p.name + model(p))}${p.available === false ? " (command not found)" : ""}</option>`;
  return `<select ${attrs}>${mine.some((p) => p.default) ? "" : `<option value="" selected disabled>(not set)</option>`}${clis.map((cli) =>
    `<optgroup label="${esc(label(cli))}">${groups.get(cli)!.map(option).join("")}</optgroup>`).join("")}</select>`;
}

/** The header button. `changed` runs after the dialog closes if models or profiles were changed in it. `refresh`
 * checks again, e.g. after Settings saved a backend configuration that may define other profiles. */
export function llmButton(className: string, changed: () => void): { button: HTMLButtonElement; refresh: () => void } {
  const button = document.createElement("button");
  button.id = "llm-btn";
  button.type = "button";
  button.className = className;
  button.innerHTML = `${light("checking")} LLM`;
  const show = (level: Level, text: string) => {
    button.querySelector<HTMLElement>(".llm-light")!.dataset.level = level;
    button.title = text;
    button.setAttribute("aria-label", `LLM: ${text}`);
  };
  let latest = 0; // checks can overlap (e.g. one still running when the dialog closes): only the newest is shown
  const update = async (refresh = false) => {
    const mine = ++latest;
    show("checking", "Looking for coding CLIs…");
    try {
      const st = status(await load(refresh));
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
  const s = await load(refresh);
  const st = status(s);
  if (st.level === "ok") {
    const readyClis = new Set(cliStates(s).filter((c) => c.installed && !c.problem).map((c) => c.cli));
    const isReadyProfile = (p: Profile) => p.available !== false && readyClis.has(cliOf(p.argv));
    const profiles = s.profiles ?? [];
    const chosen =
      profiles.find((p) => p.kind === "llm" && p.default && isReadyProfile(p)) ??
      profiles.find((p) => p.default && isReadyProfile(p)) ??
      profiles.find((p) => p.kind === "llm" && isReadyProfile(p)) ??
      profiles.find((p) => isReadyProfile(p));
    const cli = chosen ? label(cliOf(chosen.argv)) : "AI CLI";
    const model = chosen?.model ? cliModel(chosen.model) : chosen?.name ?? "Signed in";
    return { level: "ok", label: model, detail: `${cli}, signed in` };
  }
  if (st.level === "none") return { level: "none", label: "No AI CLI", detail: "Install a CLI to continue" };
  return { level: "warn", label: "AI needs attention", detail: st.text };
}

export async function llmDialog(closed: (changed: boolean) => void) {
  let changed = false; // profiles saved, or Detect again found other models: the package view reloads its pickers
  let first: string | undefined; // the models listed when the dialog opened
  const dlg = modal("dlg-llm", `<h3>LLM: coding CLIs and profiles</h3>
    <p class="hint">ReproCrowd runs its AI steps through command-line tools you install and sign into yourself; it never asks for API keys.
      Claude Code and Codex use your subscription unless an API key is set in the environment the app starts from.</p>
    <div class="llm-body"></div>
    <form method="dialog"><menu>
      <button type="button" class="llm-refresh">Detect again</button>
      <span class="spacer"></span><button class="primary">Close</button>
    </menu></form>`);
  let rendering: Promise<void> = Promise.resolve(); // the newest render: closing waits for it, as it may find other models
  dlg.addEventListener("close", () => void rendering.then(() => closed(changed)));
  const body = dlg.querySelector<HTMLElement>(".llm-body")!;

  const expanded = new Set<string>(); // the CLIs whose profiles are shown; kept across renders
  const saved = () => { changed = true; void rerender(); };
  let latest = 0; // renders can overlap (Detect again, a saved profile): only the newest fills the dialog
  const render = async (refresh = false) => {
    const mine = ++latest;
    // The placeholder only when opening or detecting again; after a save the dialog keeps its content (no collapse and
    // regrow) until the restarted backend's profiles arrive.
    if (refresh || !body.hasChildNodes()) body.innerHTML = `<p class="waiting muted"><span class="spinner" aria-hidden="true"></span> Looking for Antigravity, Claude Code, Codex, OpenCode, T3 Code and their models…</p>`;
    let s: State;
    try {
      s = await load(refresh);
    } catch (e) {
      if (mine === latest) body.innerHTML = `<p class="warn-inline">Could not check the coding CLIs: ${esc((e as Error).message)}</p>`;
      return;
    }
    if (mine !== latest) return;
    const listed = s.models.available.map((m) => m.id).join("\n");
    if (first === undefined) first = listed;
    else if (listed !== first) changed = true;
    paint(s);
  };

  /** Fill the dialog from a loaded state (expanding a tool repaints without detecting again). */
  const paint = (s: State) => {
    const clis = cliStates(s).sort((a, b) => label(a.cli).localeCompare(label(b.cli))); // by name, whatever is installed
    const st = status(s);
    const profiles = s.profiles ?? [];
    const listed = new Set(clis.map((c) => c.cli));
    const others = [...new Set(profiles.map((p) => cliOf(p.argv)).filter((cli) => !listed.has(cli)))].sort();
    const otherRows = others.flatMap((cli) => profileRows(profiles, cli));
    const otherOpen = expanded.has(OTHER);
    body.innerHTML = `
      <div class="llm-pane">
        <p class="llm-summary">${light(st.level)} ${esc(st.level === "ok" ? "Ready: at least one CLI is installed, signed in and run by a profile."
          : st.level === "none" ? "No coding CLI is installed."
          : !s.profiles ? "Not ready: the backend couldn't list its profiles, so nothing confirms that a profile runs a CLI."
          : "Not ready: no installed CLI is both signed in and run by a profile.")}</p>
        <div class="llm-picks" title="The profile each task uses unless a step picks another">
          <label class="llm-pick"><span>Text parsing</span> ${defaultPicker("llm", s.profiles, clis.map((c) => c.cli))}</label>
          <label class="llm-pick"><span>Code generation</span> ${defaultPicker("agent", s.profiles, clis.map((c) => c.cli))}</label>
        </div>
        <p class="hint llm-default-msg" aria-live="polite"></p>
      </div>
      <p class="hint">Open a tool to see the profiles that run it, edit them, or add one.</p>
      <table class="tbl-list small llm-clis"><thead><tr><th>Tool · profile</th><th>Status · model</th></tr></thead><tbody>${clis.map((c) => {
        const open = expanded.has(c.cli);
        return `<tr class="llm-cli${open ? " open" : ""}" data-cli="${esc(c.cli)}">
        <td><button type="button" class="llm-expand" data-expand="${esc(c.cli)}" aria-expanded="${open}" ${s.profiles ? "" : "disabled"} title="${open ? "Hide" : "Show"} its profiles" aria-label="${open ? "Hide" : "Show"} ${esc(label(c.cli))} profiles">${open ? "▾" : "▸"}</button>
          ${light(!c.installed ? "none" : c.problem ? "warn" : "ok")} <b>${esc(label(c.cli))}</b></td>
        <td><div class="llm-line"><span>${esc(!c.installed ? "not installed" : c.problem ? `installed, ${c.problem}` : "installed and signed in")}
${!s.profiles ? `<span class="muted"> · profiles unknown</span>` : c.profiles.length ? `<span class="muted"> · ${c.profiles.length} profile${c.profiles.length === 1 ? "" : "s"}</span>` : ""}${c.listOnly && c.installed ? `<span class="muted"> · ${c.models} model${c.models === 1 ? "" : "s"} listed</span>` : ""}</span>
          ${c.installed && (!c.signedIn || c.loginUnknown) && LOGIN.has(c.cli) ? `<button type="button" class="small-btn" data-login="${esc(c.cli)}">Log in…</button>` : ""}</div></td>
      </tr>${open ? profileRowsHtml(profileRows(profiles, c.cli), c.cli) : ""}`;
      }).join("")}
      <tr class="llm-cli llm-other${otherOpen ? " open" : ""}">
        <td><button type="button" class="llm-expand" data-expand="${OTHER}" aria-expanded="${otherOpen}" ${s.profiles ? "" : "disabled"} title="${otherOpen ? "Hide" : "Show"} their profiles" aria-label="${otherOpen ? "Hide" : "Show"} profiles for other CLIs">${otherOpen ? "▾" : "▸"}</button>
          <span class="llm-light-gap" aria-hidden="true"></span> <b>Other CLIs</b></td>
        <td><span class="muted">${!s.profiles ? "profiles unknown" : otherRows.length ? `${otherRows.length} profile${otherRows.length === 1 ? "" : "s"} for ${others.map((c) => esc(c || "no command")).join(", ")}` : "plain-text profiles for any other command-line tool"}</span></td>
      </tr>${otherOpen ? profileRowsHtml(otherRows, OTHER) : ""}</tbody></table>
      <p class="hint login-msg" aria-live="polite"></p>`;

    body.querySelectorAll<HTMLButtonElement>("[data-login]").forEach((b) => b.addEventListener("click", async () => {
      try {
        body.querySelector(".login-msg")!.textContent = `${await host.cliLogin(b.dataset.login!)} Then press Detect again.`;
      } catch (e) {
        showError("Logging in", e);
      }
    }));
    body.querySelectorAll<HTMLButtonElement>("[data-expand]").forEach((b) => b.addEventListener("click", () => {
      const cli = b.dataset.expand!;
      if (!expanded.delete(cli)) expanded.add(cli);
      paint(s);
    }));
    body.querySelectorAll<HTMLButtonElement>("[data-edit]").forEach((b) => b.addEventListener("click", () =>
      profileEditor(saved, { kind: b.dataset.kind as "llm" | "agent", name: b.dataset.edit })));
    body.querySelectorAll<HTMLButtonElement>("[data-add]").forEach((b) => b.addEventListener("click", () => {
      const cli = b.dataset.add!;
      profileEditor(saved, { kind: "agent", preset: PRESETS[cli] ?? "text", newName: freeName(profiles, cli === OTHER ? "custom" : cli) });
    }));
    body.querySelectorAll<HTMLSelectElement>("[data-default]").forEach((sel) => sel.addEventListener("change", async () => {
      const kind = sel.dataset.default as "llm" | "agent", name = sel.value;
      const before = profiles.find((p) => p.kind === kind && p.default)?.name ?? "";
      const msg = body.querySelector(".llm-default-msg")!;
      if ((await host.runningJobs().catch(() => [])).length && !(await confirmDialog("Restart the backend?", "<p>Changing a default restarts the backend. Running jobs will stop and be recorded as interrupted.</p>", "Stop jobs and change"))) {
        sel.value = before;
        return;
      }
      body.querySelectorAll<HTMLSelectElement>("[data-default]").forEach((x) => (x.disabled = true));
      msg.textContent = "Saving; the backend restarts…";
      try {
        await host.setDefaultProfile(kind, name);
        changed = true;
      } catch (e) {
        showError(`Making ${name} the default for ${TASKS[kind]}`, e);
      }
      void rerender();
    }));
  };

  const rerender = (refresh = false) => (rendering = render(refresh).catch(() => {}));
  dlg.querySelector(".llm-refresh")!.addEventListener("click", () => void rerender(true));
  await rerender();
}
