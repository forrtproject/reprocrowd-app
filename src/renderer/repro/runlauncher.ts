// The "Run claims" launcher: which claims to run, how (one after another, or N at a time in parallel), the script
// language and the coding agent's settings. It holds what the old Script and Code screens held. Its run action checks
// the study's data once, then hands the choices back; the caller creates the batch (claims.ts). Two side doors: preview the prompt the
// agent would get, or implement the claim in the user's own editor instead; "Skip the coding agent" then runs the user's
// own code without the agent touching it.
import { ApiError, host, pkg } from "../api";
import type { AcquireResult, AgentProfile, BatchOptions, Claim, ClaimStatus, ItemOrigin, PromptPreview, Resource, ScriptState } from "../types";
import { choose, confirmDialog, esc, modal, showError, showPrompt, trunc } from "../util";
import { pill } from "./claims";
import type { Wizard } from "./wizard";

export interface LaunchOptions {
  claims: string[];
  template: "python" | "r";
  profile: string;
  allowExec: boolean;
  instructions: string;
  /** Run the claims' code as it is (the user's own): no coding agent. */
  skipAgent: boolean;
  mode: "serial" | "parallel";
  /** How many claims run at once (1 for one after another). */
  concurrency: number;
}

/** A record's error text: the message, with the backend's problem code (e.g. job_running) when it has one. */
export function errorText(e: unknown): string {
  const msg = (e as Error)?.message ?? String(e);
  const code = e instanceof ApiError ? e.code : undefined;
  return code && !msg.includes(code) ? `${msg} (${code})` : msg;
}

/** PUT /script; an edited monolithic master script is kept (moved aside) or overwritten only if the user says so.
 *  False when the user cancelled. */
export async function writeScript(template: string): Promise<boolean> {
  const put = (on_modified: string) => pkg.put("/script", { template, on_modified });
  try {
    await put("refuse");
    return true;
  } catch (e) {
    if (!(e instanceof ApiError && e.code === "script_modified")) throw e;
    const files = (e.problem?.files as string[] | undefined) ?? [];
    const choice = await choose(
      "Files were edited",
      `<p>${esc(e.message)}</p>${files.length ? `<ul>${files.map((f) => `<li><code>${esc(f)}</code></li>`).join("")}</ul>` : ""}
       <p>Running claims replaces the master script with a runner. <b>Keep</b> moves the edited script aside (as <code>…pre-claims…</code>); <b>Overwrite</b> replaces it, and the edited version stays in the package's git history.</p>`,
      [["cancel", "Cancel"], ["overwrite", "Overwrite", "danger"], ["keep", "Keep edited files", "primary"]],
    );
    if (choice !== "keep" && choice !== "overwrite") return false;
    await put(choice);
    return true;
  }
}

/** The templates with a claims mode. */
const LANGUAGES: [LaunchOptions["template"], string][] = [["python", "Python"], ["r", "R"]];
const isLanguage = (t: unknown): t is LaunchOptions["template"] => t === "python" || t === "r";
const languageLabel = (t: string | null | undefined) => LANGUAGES.find(([v]) => v === t)?.[1] ?? t ?? "";

/** A claim can be run once it is reviewed (ticked) and testable. */
const runnable = (c: Claim, st?: ClaimStatus) => c.testable && c.checked && st?.state !== "running";

/**
 * Without the study's data the agent can only report every value as not computed: say so before the agent runs, and
 * offer the article's own supplementary files (often the data) in one click. False when the user cancelled.
 */
async function dataCheck(w: Wizard, claims: string[]): Promise<boolean> {
  if (await pkg.supplementsPending().catch(() => false)) {
    w.setStatus("⏳ Waiting for the article's supplementary files (being fetched in the background)…");
    await pkg.awaitSupplements().catch(() => {});
  }
  const dataFiles = () => pkg.get<Resource[]>("/inputs").then((rs) => rs.filter((r) => r.reprocrowd.kind === "input" && r.reprocrowd.used && r.reprocrowd.role === "data")).catch(() => undefined);
  const data = await dataFiles();
  if (!data || data.length) return true;
  const which = claims.length === 1 ? `claim <b>${esc(claims[0])}</b>'s values` : "the claims' values";
  const choice = await choose(
    "No data to analyse",
    `Step 2 (Inputs) has no data files in use, so the coding agent can't compute ${which}: they would all come back "not computed".<br><br>
     The article's own supplementary files (such as an "S1 Data" spreadsheet) often hold the data. You can also add files, or fetch linked repositories, in step 2.`,
    [["cancel", "Cancel"], ["anyway", "Run anyway"], ["fetch", "Fetch supplementary files", "primary"]],
  );
  if (choice === "anyway") return true;
  if (choice !== "fetch") return false;
  const r = await w.busy("fetch", "Fetching the article's supplementary files", () => pkg.post<AcquireResult>("/acquire", { repos: ["supplementary"] }));
  if (!r) return false;
  if (!(await dataFiles())?.length) {
    w.setStatus(r.links.length ? "The supplementary files hold no data file: add the study's data in step 2" : "The article lists no supplementary files: add the study's data in step 2", "error");
    return false;
  }
  w.setStatus(`Fetched ${r.resources.length} supplementary file(s)`);
  return true;
}

/** Asks before a language other than the package's: the backend then rewrites every claim's code. */
async function languageOk(current: string | null, next: LaunchOptions["template"]) {
  if (!current || current === next) return true;
  return confirmDialog(
    "Change the script language",
    `<p>This package's script is in ${esc(languageLabel(current))}. Switching to ${esc(languageLabel(next))} rewrites every claim's code in ${esc(languageLabel(next))}, and the coding agent implements each claim again.</p>`,
    `Switch to ${languageLabel(next)}`,
    true,
  );
}

/** Copy text to the clipboard; if that fails, show it selected. */
async function copy(title: string, text: string) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const dlg = modal("dlg-wide", `<h3>${esc(title)}</h3><p class="hint">Copying to the clipboard failed; the text is selected below, press Ctrl+C.</p><textarea class="mono big" readonly>${esc(text)}</textarea><form method="dialog"><menu><button class="primary">Close</button></menu></form>`);
    dlg.querySelector("textarea")!.select();
    return false;
  }
}

/** The launcher. Resolves with the choices when the user runs, undefined when cancelled. */
export async function openLauncher(w: Wizard, preselect: string[]): Promise<LaunchOptions | undefined> {
  let claims: { item: Claim; origin: ItemOrigin }[];
  let status: ClaimStatus[];
  let script: ScriptState | undefined;
  let profiles: AgentProfile[];
  let batchOpts: BatchOptions;
  try {
    [claims, status, script, profiles, batchOpts] = await Promise.all([
      pkg.get<{ item: Claim; origin: ItemOrigin }[]>("/claims"),
      pkg.get<ClaimStatus[]>("/claims:status"),
      pkg.get<ScriptState>("/script").catch(() => undefined),
      host.service<AgentProfile[]>("/v1/agent-profiles").catch(() => [] as AgentProfile[]),
      pkg.get<BatchOptions>("/batches:options"),
    ]);
  } catch (e) {
    showError("Opening the launcher", e);
    return undefined;
  }
  const st = w.app.state;
  const { git, concurrency: cc } = batchOpts;
  const startMode: LaunchOptions["mode"] = git && st.batchMode === "parallel" ? "parallel" : "serial";
  const byClaim = new Map(status.map((s) => [s.claim, s]));
  const current = script?.template ?? null;
  const template = isLanguage(current) ? current : isLanguage(st.template) ? st.template : "python";
  const profile = profiles.find((p) => p.name === st.agentProfile) ?? profiles.find((p) => p.default) ?? profiles[0];
  // nothing asked for (the + tab): the claims that are ready, or changed since they ran
  const pre = new Set(preselect.length ? preselect : claims.filter(({ item: c }) => byClaim.get(c.id)?.state === "ready" || byClaim.get(c.id)?.stale).map(({ item: c }) => c.id));

  const rows = claims
    .map(({ item: c }) => {
      const s = byClaim.get(c.id);
      const ok = runnable(c, s);
      return `<label class="rl-claim ${ok ? "" : "off"}" title="${esc(c.text)}"><input type="checkbox" data-claim="${esc(c.id)}" ${ok && pre.has(c.id) ? "checked" : ""} ${ok ? "" : "disabled"} />
        <b>${esc(c.id)}</b><span class="rl-text">${esc(trunc(c.text, 90))}</span>${pill(s?.state, s?.stale)}</label>`;
    })
    .join("");

  const dlg = modal("dlg-launch", `<h3>Run claims</h3>
    <p class="hint">Each claim gets its code written by the coding agent, then run and compared with the paper.</p>
    <section class="rl-grp"><h4>Claims</h4>
      <div class="rl-claims">${rows || `<p class="muted small">No claims in use.</p>`}</div>
      <p class="muted small">Only reviewed (ticked) claims can be run.</p></section>
    <section class="rl-grp"><h4>How to run them</h4>
      <div class="seg rl-mode"><button type="button" data-mode="serial" class="${startMode === "serial" ? "on" : ""}">One after another<small>One agent at a time</small></button><button type="button" data-mode="parallel" class="${startMode === "parallel" ? "on" : ""}" ${git ? "" : "disabled"}>In parallel<small>A tab per claim, several at once</small></button></div>
      <label class="inline rl-conc" style="${startMode === "parallel" ? "" : "display:none"}">How many at once <input type="number" name="concurrency" min="${cc.min}" max="${cc.max}" step="1" value="${Math.max(cc.min, Math.min(cc.max, st.concurrency || cc.default))}" style="width:4em" /></label>
      ${git ? "" : `<p class="muted small">Running claims in parallel needs git, which was not found on this computer.</p>`}</section>
    <section class="rl-grp"><h4>Script language</h4>
      <select name="template">${LANGUAGES.map(([v, label]) => `<option value="${v}" ${v === template ? "selected" : ""}>${label}</option>`).join("")}</select>
      <p class="muted small">Chosen for this package on its first run. Changing it later rewrites every claim's code.</p></section>
    <section class="rl-grp"><h4>Coding agent</h4>
      <select name="profile">${profiles.map((p) => `<option value="${esc(p.name)}" ${p === profile ? "selected" : ""}>${esc(p.name)}${p.default ? " (default)" : ""}: ${esc(p.model || "default model")}${p.effort ? `, ${esc(p.effort)}` : ""}</option>`).join("")}</select>
      <label class="inline"><input type="checkbox" name="allowExec" ${st.allowExec ? "checked" : ""} /> Let it run the analysis (Python, R, Snakemake)</label>
      <textarea name="instructions" rows="2" placeholder="Extra instructions (optional)">${esc(st.agentInstructions)}</textarea>
      <label class="inline" title="Run each claim's code as it is now, for code you wrote yourself (e.g. after Use your own editor)"><input type="checkbox" name="skipAgent" /> Skip the coding agent (run my own code)</label>
      <p class="small rl-side"><button type="button" class="link" id="rl-preview">Preview the agent's instructions</button> · <button type="button" class="link" id="rl-editor">Use your own editor</button></p></section>
    <menu><button type="button" id="rl-cancel">Cancel</button><button type="button" class="primary" id="rl-run"></button></menu>`);

  const q = <T extends HTMLElement>(sel: string) => dlg.querySelector<T>(sel)!;
  const chosen = () => [...dlg.querySelectorAll<HTMLInputElement>("input[data-claim]:checked")].map((i) => i.dataset.claim!);
  const mode = () => (dlg.querySelector("[data-mode=parallel].on") ? "parallel" : "serial") as LaunchOptions["mode"];
  const opts = (): LaunchOptions => ({
    claims: chosen(),
    template: q<HTMLSelectElement>("[name=template]").value as LaunchOptions["template"],
    profile: q<HTMLSelectElement>("[name=profile]").value,
    allowExec: q<HTMLInputElement>("[name=allowExec]").checked,
    instructions: q<HTMLTextAreaElement>("[name=instructions]").value.trim(),
    skipAgent: q<HTMLInputElement>("[name=skipAgent]").checked,
    mode: mode(),
    concurrency: mode() === "parallel" ? Math.max(cc.min, Math.min(cc.max, Math.round(Number(q<HTMLInputElement>("[name=concurrency]").value)) || cc.default)) : 1,
  });
  /** The settings are the window's own defaults for next time. */
  const remember = (o: LaunchOptions) => {
    Object.assign(st, { template: o.template, agentProfile: o.profile, allowExec: o.allowExec, agentInstructions: o.instructions, batchMode: o.mode });
    // the count is remembered even while One after another is chosen
    st.concurrency = Math.max(cc.min, Math.min(cc.max, Math.round(Number(q<HTMLInputElement>("[name=concurrency]").value)) || cc.default));
    w.app.save();
  };
  let busy = false;
  const update = () => {
    const n = chosen().length;
    const run = q<HTMLButtonElement>("#rl-run");
    run.textContent = n === 1 ? "Run 1 claim" : `Run ${n} claims`;
    run.disabled = busy || n === 0;
    q<HTMLButtonElement>("#rl-preview").disabled = busy || n === 0;
    const ed = q<HTMLButtonElement>("#rl-editor");
    ed.disabled = busy || n !== 1;
    ed.title = n === 1 ? "Open the package folder in your editor and copy this claim's instructions for your own coding agent" : "Select one claim";
    // the agent's settings don't apply to a run without it
    const skip = q<HTMLInputElement>("[name=skipAgent]").checked;
    for (const sel of ["[name=profile]", "[name=allowExec]", "[name=instructions]"]) q<HTMLInputElement>(sel).disabled = busy || skip;
  };
  const during = async (fn: () => Promise<void>) => {
    busy = true;
    update();
    try {
      await fn();
    } finally {
      busy = false;
      if (dlg.open) update();
    }
  };
  update();
  dlg.addEventListener("change", update);
  for (const b of dlg.querySelectorAll<HTMLButtonElement>("[data-mode]"))
    b.addEventListener("click", () => {
      if (busy || b.disabled) return;
      for (const o of dlg.querySelectorAll("[data-mode]")) o.classList.toggle("on", o === b);
      q<HTMLElement>(".rl-conc").style.display = b.dataset.mode === "parallel" ? "" : "none";
    });
  // the dialog's own cancel (Escape) while a step runs would leave it half done
  dlg.addEventListener("cancel", (e) => busy && e.preventDefault());

  return new Promise((resolve) => {
    let result: LaunchOptions | undefined;
    dlg.addEventListener("close", () => resolve(result));
    q("#rl-cancel").addEventListener("click", () => dlg.close());

    q("#rl-preview").addEventListener("click", () => {
      const o = opts();
      if (!o.claims.length) return;
      showPrompt(`The coding agent's instructions for ${o.claims[0]}`, () =>
        pkg.post<PromptPreview>("/jobs:preview", { type: "codegen", claim: o.claims[0], profile: o.profile || undefined, allow_exec: o.allowExec, instructions: o.instructions }),
      );
    });

    // The claim in the user's own editor: its script files written (so its file is there to implement), the package
    // folder opened, and the instructions the agent would get copied for the user's own coding agent.
    q("#rl-editor").addEventListener("click", () =>
      during(async () => {
        const o = opts();
        if (o.claims.length !== 1) return;
        const claim = o.claims[0];
        if (!(await languageOk(current, o.template))) return;
        remember(o);
        try {
          if (!(await writeScript(o.template))) return;
          const editor = await host.openInEditor();
          const p = await pkg.post<PromptPreview>("/jobs:preview", { type: "codegen", claim, profile: o.profile || undefined, allow_exec: o.allowExec, instructions: o.instructions });
          const copied = await copy(`Instructions for ${claim}`, p.prompt);
          w.setStatus(
            `Opened the package in ${editor}${copied ? `; the instructions for ${claim} are copied: paste them into your coding agent` : ""}. When the code is written, run the claim with "Skip the coding agent (run my own code)".`,
          );
          dlg.close();
        } catch (e) {
          showError("Using your own editor", e);
        } finally {
          w.render();
        }
      }),
    );

    q("#rl-run").addEventListener("click", () =>
      during(async () => {
        const o = opts();
        if (!o.claims.length) return;
        if (!(await languageOk(current, o.template))) return;
        remember(o);
        // the data check warns about what the agent can't compute; the user's own code is theirs to judge
        if (!o.skipAgent && !(await dataCheck(w, o.claims))) return;
        result = o;
        dlg.close();
      }),
    );
  });
}
