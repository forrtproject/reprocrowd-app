// Step 5: code generation. Either in the user's own editor (the package folder plus AGENT_PROMPT.md), or by the
// backend's headless coding agent as a job: its messages and tool calls stream in while it works, the package's
// files are listed (most recently changed first) with the TODO(LLM) markers left.
import { stagedNote } from "../isolation";
import { PURE_AI_VOIDING_LABEL } from "../pure-ai-guard";
import { CLI_LABELS, cliModel, cliOf, host, modelCompatible, profileModelOption, RESTRICTION_LABELS } from "../api";
import type { LlmModel, LlmModels } from "../api";
import type { AgentProfile, AttemptsView, FileEntry, PromptPreview, ScriptState } from "../types";
import { commandLine, esc, panel, plural, showError, showPrompt, sizeText, tip, when } from "../util";
import { openRevisionDialog, stageHtml } from "./attempts";
import { appendEvents, JobFollower, statusBadge } from "./jobs";
import type { StageHost, Step } from "./wizard";

export function agentModelOptions(models: LlmModels | undefined, profile: AgentProfile | undefined) {
  const byProvider = new Map<string, LlmModel[]>();
  for (const model of models?.available ?? []) {
    if (!modelCompatible(model, profile?.argv)) continue;
    const group = byProvider.get(model.provider) ?? [];
    group.push(model);
    byProvider.set(model.provider, group);
  }
  return `${profileModelOption(profile?.model)}${[...byProvider].map(([provider, group]) =>
    `<optgroup label="${esc(provider)}">${group.map((model) => `<option value="${esc(model.id)}">${esc(model.name)}</option>`).join("")}</optgroup>`).join("")}`;
}

export class CodegenStep implements Step {
  title = "Code generation";
  private job = new JobFollower(() => this.w.pkg, "codegen");
  private profiles: AgentProfile[] = [];
  private models?: LlmModels;
  private files: FileEntry[] = [];
  private script?: ScriptState;
  private attempts?: AttemptsView;
  /** First attempt only: withhold the expected values from the agent (the default; turning it off is recorded). */
  private blind = true;

  constructor(private w: StageHost) {}

  async load() {
    if (!this.profiles.length) this.profiles = await host.service<AgentProfile[]>("/v1/agent-profiles").catch(() => []);
    this.models = await host.llmModels().catch(() => undefined);
    await Promise.all([this.job.load(), this.loadFiles(), this.loadAttempts()]);
  }

  private async loadAttempts() {
    this.attempts = await this.w.pkg.attempts().catch(() => this.attempts);  // keep the last known stage
  }

  private async loadFiles() {
    [this.files, this.script] = await Promise.all([this.w.pkg.get<FileEntry[]>("/files"), this.w.pkg.get<ScriptState>("/script")]);
  }

  pollMs = () => (this.job.running ? 1200 : 0);

  async poll() {
    const wasRunning = this.job.running;
    if (this.job.running) await this.job.poll();
    await this.loadFiles();
    if (wasRunning && !this.job.running) {
      await this.loadAttempts();
      return this.w.render(); // finished: show the result
    }
    this.drawLive();
  }

  draw(body: HTMLElement) {
    const st = this.w.app.state;
    const s = this.script;
    const j = this.job.job;
    const running = this.job.running;
    const ready = !!s?.template;
    const profile = this.profiles.find((p) => p.name === st.agentProfile) ?? this.profiles.find((p) => p.default) ?? this.profiles[0];
    const unsupported = profile?.exec_restriction === "unsupported";
    const res = j?.result?.type === "codegen" ? j.result : undefined;
    body.innerHTML = `
      <section class="card col-flex">
        ${ready ? "" : `<p class="warn">Create the master script above first.</p>`}
        <div class="gen-row">
          <div><div><b>Your own editor</b> ${tip("External editors can read the whole folder, including author scripts. Use a data-only package for independent work outside ReproCrowd.")}</div></div>
          <button id="rp-code-editor" ${ready ? "" : "disabled"}>Open in editor</button>
          <button id="rp-copy" ${ready ? "" : "disabled"}>Copy agent prompt</button>
        </div>
        <div class="gen-row gen-agent">
          <div><div><b>Coding agent</b> ${tip("Implements the script using the selected data and supporting files. Author scripts and archive containers are excluded even when execution is enabled.")}</div>
            <div class="form-row">
              <label>Profile <select id="rp-profile" ${running ? "disabled" : ""}>${this.profiles.map((p) => `<option value="${esc(p.name)}" ${p === profile ? "selected" : ""}>${esc(p.name)}: ${esc(p.model || "no model")}${p.effort ? `, ${esc(p.effort)}` : ", no effort"}</option>`).join("")}</select></label>
              <label>Model <select id="rp-model" ${running ? "disabled" : ""}>${profileModelOption(profile?.model)}</select></label>
              <label class="inline" title="${esc(profile?.exec_tools.join(", ") ?? "")}"><input type="checkbox" id="rp-exec" ${st.allowExec ? "checked" : ""} ${running || unsupported ? "disabled" : ""} /> Allow running the analysis (R, Python, Snakemake)</label>${profile && !unsupported ? tip(`When unticked: ${RESTRICTION_LABELS[profile.exec_restriction] ?? profile.exec_restriction}.`) : ""}
            </div>
            ${unsupported || profile?.available === false ? `<p class="hint">${unsupported ? "This profile does not support editing-only mode; if it is an older profile, re-apply its preset (LLM button → its CLI's row → Edit…). With execution enabled, the agent can edit files and run commands." : ""}${profile?.available === false ? " Executable not found; install it or update the command (LLM button → its CLI's row → Edit…)." : ""}</p>` : ""}
            ${stageHtml(this.attempts)}
            ${!this.attempts ? "" : this.attempts.stage === "first" ? `<label class="inline" title="Turning blinding off lets the agent read the expected values; the attempt is then recorded as not blinded."><input type="checkbox" id="rp-blind" ${this.blind ? "checked" : ""} ${running ? "disabled" : ""} /> Withhold the expected values (blinded first attempt)</label>` : `<div class="form-row"><button id="rp-revision" type="button" ${running ? "disabled" : ""}>Record revision rationale…</button></div>`}
            ${this.models?.needsLogin?.includes(cliOf(profile?.argv) as LlmModel["cli"]) ? `<p class="hint warn-inline">${esc(CLI_LABELS[cliOf(profile?.argv)] ?? cliOf(profile?.argv))} is installed but not signed in. <button id="rp-login" type="button">Log in…</button> <button id="rp-login-check" type="button">Check again</button></p>` : ""}
            ${unsupported && !st.allowExec ? `<button id="rp-allow-exec" type="button">Allow running the analysis</button>` : ""}
            <div class="form-row"><button id="rp-prompt" ${ready ? "" : "disabled"}>Show prompt</button></div>
            <label>Extra instructions <textarea id="rp-instr" rows="2" ${running ? "disabled" : ""} placeholder="optional">${esc(st.agentInstructions)}</textarea></label>
          </div>
          <button id="rp-gen" class="primary llm-action" ${running ? `aria-busy="true"` : ""} ${running || !ready || (unsupported && !st.allowExec) ? "disabled" : ""}>${running ? "Working…" : "Run agent…"}</button>
          <button id="rp-codegen-stop" ${running ? "" : "disabled"}>Stop</button>
        </div>
        ${j ? `<p class="small">${statusBadge(j)} <span class="muted">started ${esc(when(j.created_at))}</span></p>` : ""}${stagedNote(j, "agent")}
        ${res ? `<p class="small">${res.todo.remaining ? `<span class="warn-inline">${res.todo.remaining} TODO(LLM) ${res.todo.remaining === 1 ? "marker" : "markers"} left</span>` : `<span class="ok">✓ all TODO(LLM) markers implemented</span>`} · ${res.changed_files === null ? "changed files unknown" : `${res.changed_files.length} ${res.changed_files.length === 1 ? "file" : "files"} changed`}</p>` : ""}
        ${j?.error ? `<p class="warn">${esc(j.error)}</p>` : ""}
        <p id="rp-todo" ${res && !running ? "hidden" : ""}></p>
        ${j ? `<details id="rp-activity" ${this.activityOpen ?? running ? "open" : ""}><summary>Agent activity</summary><ul id="rp-events" class="events"></ul></details>` : ""}
        <details id="rp-folder" ${this.folderOpen ? "open" : ""}><summary>Package folder <span class="muted">${plural(this.files.length, "file")}</span></summary>
          <div class="actions">${running ? `<span class="muted small" title="Refreshed while the agent is running">● watching</span>` : `<button id="rp-refresh" type="button" title="Refresh the package folder file list">Refresh</button>`}<button id="rp-code-reveal">Show folder</button></div>
          <div id="rp-files" class="scroll"></div></details>
      </section>`;
    const activity = body.querySelector<HTMLDetailsElement>("#rp-activity");
    activity?.querySelector("summary")!.addEventListener("click", () => (this.activityOpen = !activity.open));
    const folder = body.querySelector<HTMLDetailsElement>("#rp-folder")!;
    folder.addEventListener("toggle", () => (this.folderOpen = folder.open));
    this.drawLive();
    const prof = body.querySelector<HTMLSelectElement>("#rp-profile")!;
    const modelSel = body.querySelector<HTMLSelectElement>("#rp-model")!;
    prof.addEventListener("change", () => {
      st.agentProfile = prof.value;
      fillModels();
      this.w.app.save();
      this.w.render();
    });
    // Offer detected models only for the selected command-line tool.
    const fillModels = () => {
      const m = this.models;
      if (!m) return;
      modelSel.innerHTML = agentModelOptions(m, this.profiles.find((p) => p.name === prof.value));
      if (st.agentModel && [...modelSel.options].some((x) => x.value === st.agentModel)) modelSel.value = st.agentModel;
      else if (st.agentModel) {
        st.agentModel = "";
        this.w.setStatus("The saved model was cleared: this profile's CLI doesn't offer it.");
      }
    };
    fillModels();
    modelSel.addEventListener("change", () => {
      st.agentModel = modelSel.value;
      this.w.app.save();
    });
    body.querySelector("#rp-login-check")?.addEventListener("click", async () => { this.models = await host.llmModels(true).catch(() => this.models); this.w.render(); });
    body.querySelector("#rp-login")?.addEventListener("click", () => host.cliLogin(cliOf(this.profiles.find((p) => p.name === prof.value)?.argv)).then((m) => this.w.setStatus(m), (e) => this.w.setStatus((e as Error).message, "error")));
    body.querySelector<HTMLInputElement>("#rp-blind")?.addEventListener("change", (e) => { this.blind = (e.target as HTMLInputElement).checked; });
    body.querySelector("#rp-revision")?.addEventListener("click", async () => {
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.manualRevision))) return;
      if (await openRevisionDialog(this.w.pkg, this.attempts)) {
        await this.loadAttempts();
        this.w.render();
      }
    });
    body.querySelector("#rp-allow-exec")?.addEventListener("click", () => { st.allowExec = true; this.w.app.save(); this.w.render(); });
    body.querySelector<HTMLInputElement>("#rp-exec")!.addEventListener("change", (e) => {
      st.allowExec = (e.target as HTMLInputElement).checked;
      this.w.app.save();
    });
    body.querySelector<HTMLTextAreaElement>("#rp-instr")!.addEventListener("change", (e) => {
      st.agentInstructions = (e.target as HTMLTextAreaElement).value.trim();
      this.w.app.save();
    });
    body.querySelector("#rp-code-editor")!.addEventListener("click", () => this.w.pkg.openInEditor().then((n) => this.w.setStatus(`Opened the package in ${n}`), (e) => this.w.setStatus((e as Error).message, "error")));
    body.querySelector("#rp-code-reveal")!.addEventListener("click", () => this.w.pkg.reveal());
    body.querySelector("#rp-refresh")?.addEventListener("click", () => this.loadFiles().then(() => this.drawLive()).catch((e) => this.w.setStatus((e as Error).message, "error")));
    body.querySelector("#rp-copy")!.addEventListener("click", () => this.copyPrompt());
    body.querySelector("#rp-prompt")!.addEventListener("click", () =>
      showPrompt("Prompt for the coding agent", () =>
        this.w.pkg.post<PromptPreview>("/jobs:preview", {
          type: "codegen",
          profile: prof.value || undefined,
          allow_exec: st.allowExec,
          instructions: body.querySelector<HTMLTextAreaElement>("#rp-instr")!.value.trim(),
          model: st.agentModel ? cliModel(st.agentModel) : undefined,
          blind: this.blind,
        }),
        st.allowExec ? "none: the agent may run the analysis" : undefined,
      ),
    );
    body.querySelector("#rp-gen")!.addEventListener("click", () => this.start());
    body.querySelector("#rp-codegen-stop")!.addEventListener("click", () => this.w.busy("stop", "Stopping the agent", () => this.job.cancel()));
  }

  /** Parts that change while the step is open: events, TODO count, files. */
  private drawLive() {
    const ev = this.w.body.querySelector<HTMLElement>("#rp-events");
    if (ev) appendEvents(ev, this.job.events, false);
    const todo = this.w.body.querySelector("#rp-todo");
    const s = this.script;
    if (todo) todo.innerHTML = s?.todo ? `<b>${esc(s.master ?? "")}</b>: ${s.todo.remaining ? `<span class="warn-inline">${s.todo.remaining} × TODO(LLM) left</span>` : `<span class="ok">✓ no TODO(LLM) markers left</span>`}${this.job.running ? ` · <span class="pulse">the agent is working…</span>` : ""}` : `<span class="muted">No master script yet.</span>`;
    const filesEl = this.w.body.querySelector("#rp-files");
    if (!filesEl) return;
    const now = Date.now() / 1000;
    const age = (t: number) => {
      const s = now - t;
      return s < 60 ? `${Math.max(0, Math.round(s))} s ago` : s < 3600 ? `${Math.round(s / 60)} min ago` : when(t * 1000);
    };
    filesEl.innerHTML = `<table class="tbl-list small"><thead><tr><th>Path <span class="muted">(most recently changed first)</span></th><th>Kind</th><th>Size</th><th>Changed</th></tr></thead><tbody>${this.files
      .map((f) => `<tr class="${now - f.modified < 60 ? "fresh" : ""}"><td><code>${esc(f.path)}</code></td><td>${esc(f.kind ?? "new")}</td><td class="nowrap">${sizeText(f.size)}</td><td class="nowrap">${age(f.modified)}</td></tr>`)
      .join("")}</tbody></table>`;
  }

  private async copyPrompt() {
    const path = this.script?.agent_prompt ?? "AGENT_PROMPT.md";
    const prompt = await this.w.pkg.text(`/files/${encodeURIComponent(path)}`).catch((e) => `(could not read ${path}: ${(e as Error).message})`);
    try {
      await navigator.clipboard.writeText(prompt);
      this.w.setStatus("Agent prompt copied; paste it into the coding agent in your editor.");
    } catch {
      const dlg = panel("dlg-wide", `<h3>Agent prompt</h3><p class="hint">Could not copy automatically. The prompt is selected below: press Ctrl+C (⌘C on macOS).</p><textarea class="mono big" readonly>${esc(prompt)}</textarea><form method="dialog"><menu><button class="primary">Close</button></menu></form>`);
      dlg.querySelector("textarea")!.select();
    }
  }

  private starting = false;
  /** Whether the agent's log and the file list are unfolded; the log is by itself while the agent works. */
  private activityOpen?: boolean;
  private folderOpen = false;

  private async start() {
    if (this.starting) return; // a second click while the preview or confirmation is open
    this.starting = true;
    try {
      await this.confirmAndStart();
    } finally {
      this.starting = false;
    }
  }

  private async confirmAndStart() {
    const st = this.w.app.state;
    const profile = this.profiles.find((p) => p.name === (this.w.body.querySelector<HTMLSelectElement>("#rp-profile")?.value ?? ""));
    const model = this.w.body.querySelector<HTMLSelectElement>("#rp-model")?.value || "";
    st.agentModel = model;
    const cli = model ? cliModel(model) : "";
    st.agentInstructions = this.w.body.querySelector<HTMLTextAreaElement>("#rp-instr")?.value.trim() ?? "";
    if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.manualCodegen))) return;
    // One snapshot for the preview, the confirmation and the start, so a toggle meanwhile can't change what runs.
    const allowExec = st.allowExec;
    // The exact command, added environment and restriction come from the backend's preview (the same as Show prompt).
    const request = { profile: profile?.name, allow_exec: allowExec, instructions: st.agentInstructions, model: cli || undefined, blind: this.blind };
    let pv: PromptPreview;
    try { pv = await this.w.pkg.post<PromptPreview>("/jobs:preview", { type: "codegen", ...request }); } catch (e) { return showError("Preparing the coding agent", e); }
    const env = Object.entries(pv.env ?? {}).map(([k, v]) => `${k}=${v}`).join(" ");
    const ok = await new Promise<boolean>((resolve) => {
      const dlg = panel("dlg-wide", `<h3>Run the coding agent?</h3>
        <p>The agent works in <code>${esc(this.w.app.summary().path)}</code> and may take minutes to hours. It can read and write files there${allowExec ? " and run the analysis" : ""}.</p>
        <div class="kv"><span>Profile</span><span>${esc(pv.profile)} · model ${esc(pv.model || "none")} · effort ${esc(pv.effort || "none")} · timeout ${Math.round(pv.timeout_s / 60)} min</span>
          <span>Command</span><code>${esc(commandLine(pv.argv))}</code>
          ${env ? `<span>Environment</span><code>${esc(env)}</code>` : ""}
          <span>Execution restriction</span><span>${esc(allowExec ? "none: the agent may run the analysis" : RESTRICTION_LABELS[pv.exec_restriction] ?? pv.exec_restriction)}</span>
          <span>Attempt</span><span>${!this.attempts ? "unknown: the record of attempts could not be read" : this.attempts.stage === "first" ? (this.blind ? "first attempt, expected values withheld (the record says whether the blinding was verified)" : "first attempt, not blinded (recorded)") : "informed revision: the first attempt is frozen"}</span></div>
        <form method="dialog"><menu><button value="cancel" formnovalidate>Cancel</button><button value="ok" class="primary llm-action">Run</button></menu></form>`);
      dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok"));
    });
    if (!ok) return;
    this.w.app.save();
    await this.w.busy("codegen-start", "Starting the coding agent", () => this.job.start(request));
    this.w.repoll();
  }
}
