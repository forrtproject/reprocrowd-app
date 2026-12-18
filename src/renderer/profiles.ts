import { CLI_LABELS, cliModel, cliOf, execRestriction, host, modelCompatible, type ConfiguredProfile, type LlmModels } from "./api";
import { confirmDialog, esc, modal, showAllSuggestions, showError } from "./util";

type Kind = "llm" | "agent";
/** Codex without its shell and sub-agents, reading through ReproCrowd's read-only file server ({python}: the backend's Python). */
export const CODEX_NO_EXEC = ["--disable", "shell_tool", "--disable", "unified_exec", "--disable", "multi_agent", "-c", "mcp_servers.rc_files.command='{python}'",
  "-c", 'mcp_servers.rc_files.args=["-I", "-m", "reprocrowd.mcp_files"]', "-c", 'mcp_servers.rc_files.default_tools_approval_mode="approve"'];
/** OpenCode without command tools: every tool denied except reading and editing (its --auto approves only what is not denied). */
export const OPENCODE_NO_EXEC = '{"*":"deny","read":"allow","edit":"allow","glob":"allow","grep":"allow","list":"allow","todowrite":"allow"}';
/** Antigravity's agy: stream-json in and out; per-run deny rules (backend: config.agy_settings) keep it from MCP servers
 * and URLs, and add commands (no-analysis mode, extraction) and writes (extraction). */
export const AGY_ARGV = ["agy", "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands", "--model", "{model}", "--effort", "{effort}"];
export const AGY_SETTINGS = { agent: '{"permissions":{"deny":["mcp(*)","read_url(*)","execute_url(*)"]}}', noExec: '{"permissions":{"deny":["mcp(*)","read_url(*)","execute_url(*)","command(*)"]}}', llm: '{"permissions":{"deny":["mcp(*)","read_url(*)","execute_url(*)","command(*)","write_file(*)"]}}' };
/** What the editor opens on: a saved profile (kind + name), or a new one from a preset (kind + preset + newName). */
export type EditorStart = { kind?: Kind; name?: string; preset?: "claude" | "codex" | "opencode" | "agy" | "text"; newName?: string };
export async function profileEditor(saved: (text: string) => void, start: EditorStart = {}) {
  let profiles: Record<Kind, Record<string, ConfiguredProfile>>;
  try { profiles = await host.profileConfig(); } catch (e) { return showError("Opening profiles", e); }
  const dlg = modal("dlg-profiles", `<form method="dialog">
    <h3>Coding and extraction profiles</h3>
    <p class="hint">A profile runs a CLI you installed and signed into. No model call runs while editing or saving. Commands use your account; do not put passwords or API keys in arguments.</p>
    <label>Operation <select name="kind"><option value="agent">Code generation</option><option value="llm">Extract targets / analysis steps</option></select></label>
    <div class="grid2"><label>Preset <select name="preset"><option value="claude">Claude Code</option><option value="codex">Codex CLI</option><option value="opencode">OpenCode</option><option value="agy">Antigravity</option><option value="text">Other CLI (plain text)</option></select></label><label>Name <input name="name" required pattern="[A-Za-z0-9_-]+" /></label></div>
    <label>Command <input name="command" required placeholder="claude" /></label>
    <p class="hint command-status" aria-live="polite"></p>
    <label>Arguments (one per line; spaces stay inside that argument)<textarea name="args" class="mono" rows="6"></textarea></label>
    <div class="grid3"><label title="Passed to the CLI as {model}. Runs never use a CLI's own default model, so every call records the model it asked for.">Model <input name="model" list="profile-models" required placeholder="required, e.g. claude-sonnet-5-5" /><datalist id="profile-models"></datalist></label><label title="Passed to the CLI as {effort} (Claude Code --effort, Codex model_reasoning_effort, OpenCode --variant, Antigravity --effort). Runs never use a CLI's own default effort.">Effort <input name="effort" required placeholder="required, e.g. medium" /></label><label>Timeout (seconds) <input name="timeout" type="number" min="1" required /></label></div>
    <label>Output protocol <select name="protocol"></select></label>
    <p class="hint capability"></p>
    <details><summary>Tool, no-analysis, and structured-output arguments</summary>
      <p class="hint">Unticking "Allow running the analysis" requires either a tool list (<code>{tools}</code> plus editing/execution tools below) or no-analysis settings that disable the CLI's command tools. Neither is an OS sandbox; without them, editing-only runs are refused before launch.</p>
      <label>Editing tools (one per line)<textarea name="tools" rows="2"></textarea></label>
      <label>Execution tools (one per line)<textarea name="exec" rows="2"></textarea></label>
      <label>No-analysis arguments (code generation; added when the analysis must not run; one per line)<textarea name="noexec" class="mono" rows="2"></textarea></label>
      <label>No-analysis environment (NAME=value per line; never credentials)<textarea name="noenv" class="mono" rows="2"></textarea></label>
      <label>Read-files arguments (extraction)<textarea name="read" rows="2"></textarea></label>
      <label>JSON Schema arguments (extraction; use {schema})<textarea name="schema" rows="2"></textarea></label>
      <label>More environment variables for the CLI (one name per line; PREFIX_* for a group)<textarea name="envpass" class="mono" rows="2"></textarea></label>
      <p class="hint">The CLI gets only what any program needs (paths, locale, proxies) and its own and its model providers' variables. Name others it needs here, such as a gateway's settings.</p>
    </details>
    <p class="hint">Saving backs up <code>backend.toml</code> once (as <code>backend.toml.bak</code>) and restarts the backend. Only this profile's section is rewritten; comments inside it are lost, and an unusual layout (dotted keys, inline table) rewrites the whole file without comments. Use the raw TOML editor for full control.</p>
    <p class="profile-status" aria-live="polite"></p>
    <menu><button type="button" class="cancel">Cancel</button><button value="save" class="primary">Save profile</button></menu>
  </form>`);
  const form = dlg.querySelector("form")!;
  showAllSuggestions(form.querySelector<HTMLInputElement>("[name=model]")!); // all of this CLI's models, not only the current one
  // Cancel is not a submit button, so Enter in a field saves instead of closing the dialog.
  dlg.querySelector<HTMLButtonElement>("button.cancel")!.addEventListener("click", () => dlg.close());
  const el = (name: string) => form.elements.namedItem(name) as HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement;
  const value = (name: string) => el(name).value;
  const kind = () => value("kind") as Kind;
  // A saved profile of the current operation; own keys only, since a name like "constructor" is a valid profile name.
  const existing = (name: string) => Object.hasOwn(profiles[kind()], name) ? profiles[kind()][name] : undefined;
  const lines = (name: string) => value(name).split(/\r?\n/).filter((s) => s.trim());
  // NAME=value lines; a line without "=" is ignored, so it cannot make a profile look restricted without a setting.
  const env = () => Object.fromEntries(lines("noenv").filter((l) => l.indexOf("=") > 0).map((l) => { const i = l.indexOf("="); return [l.slice(0, i).trim(), l.slice(i + 1)]; }));
  const set = (name: string, v: string | number | string[] | undefined) => { el(name).value = Array.isArray(v) ? v.join("\n") : String(v ?? ""); };
  const protocols = () => {
    const list = kind() === "agent" ? ["claude-stream-json", "codex-json", "opencode-json", "agy-stream-json", "text"] : ["claude-json", "codex-json", "opencode-json", "agy-stream-json", "text"];
    el("protocol").innerHTML = list.map((s) => `<option>${s}</option>`).join("");
  };
  const load = (name: string, p: ConfiguredProfile) => {
    const argv = Array.isArray(p.argv) ? p.argv : []; // a hand-edited profile without argv still opens, and the form asks for a command
    set("name", name); set("command", argv[0]); set("args", argv.slice(1));
    set("model", p.model); set("effort", p.effort); set("timeout", p.timeout_s);
    set("protocol", kind() === "agent" ? p.events : p.output);
    set("tools", p.tools); set("exec", p.exec_tools); set("read", p.read_files_argv); set("schema", p.json_schema_argv);
    set("noexec", p.no_exec_argv); set("noenv", Object.entries(p.no_exec_env ?? {}).map(([k, v]) => `${k}=${v}`));
    set("envpass", p.env_pass);
  };
  const preset = () => {
    const type = value("preset"), agent = kind() === "agent";
    const codex = ["codex", "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--disable", "apps", "--disable", "plugins", "-m", "{model}", "-c", "model_reasoning_effort={effort}", "-s", agent ? "workspace-write" : "read-only"];
    load(type, {
      argv: type === "claude" ? agent
        ? ["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits", "--model", "{model}", "--effort", "{effort}", "--allowedTools", "{tools}"]
        : ["claude", "-p", "--output-format", "json", "--model", "{model}", "--effort", "{effort}"]
        : type === "codex" ? codex
        : type === "opencode" ? ["opencode", "run", "--format", "json", "-m", "{model}", "--variant", "{effort}", ...(agent ? ["--auto"] : [])]
        : type === "agy" ? [...AGY_ARGV, ...(agent ? ["--dangerously-skip-permissions", "--settings", AGY_SETTINGS.agent] : ["--settings", AGY_SETTINGS.llm])] : ["your-cli", "--model", "{model}", "--effort", "{effort}"],
      // OpenCode's models and their variants depend on the user's providers: no preset, the user sets theirs.
      model: type === "claude" ? "claude-sonnet-5-5" : type === "codex" ? "gpt-6.2-sol" : type === "agy" ? "gemini-4-neon-high" : "", effort: type === "claude" ? "high" : type === "codex" || type === "agy" ? "high" : "", timeout_s: agent ? 7200 : 1800,
      ...(agent ? { events: type === "claude" ? "claude-stream-json" : type === "codex" ? "codex-json" : type === "opencode" ? "opencode-json" : type === "agy" ? "agy-stream-json" : "text", tools: type === "claude" ? ["Read", "Write", "Edit", "Glob", "Grep"] : [], exec_tools: type === "claude" ? ["Bash(Rscript:*)", "Bash(python:*)", "Bash(python3:*)"] : [],
          no_exec_argv: type === "claude" ? ["--disallowedTools", "Bash"] : type === "codex" ? CODEX_NO_EXEC : type === "agy" ? ["--settings", AGY_SETTINGS.noExec] : [],
          no_exec_env: type === "opencode" ? { OPENCODE_PERMISSION: OPENCODE_NO_EXEC } : {} }
        : { output: type === "claude" ? "claude-json" : type === "codex" ? "codex-json" : type === "opencode" ? "opencode-json" : type === "agy" ? "agy-stream-json" : "text",
          read_files_argv: type === "claude" ? ["--allowedTools", "Read"] : [], json_schema_argv: type === "claude" || type === "agy" ? ["--json-schema", "{schema}"] : [] })
    });
    status();
  };
  // What the current fields promise, derived like the backend does (providers.exec_restriction): no model call.
  let models: LlmModels | undefined;
  const status = async () => {
    const argv = [value("command").trim(), ...lines("args")];
    const cli = cliOf(argv), label = CLI_LABELS[cli] ?? cli;
    const mode = execRestriction({ argv, model: "", effort: "", timeout_s: 1, tools: lines("tools"), exec_tools: lines("exec"), no_exec_argv: lines("noexec"), no_exec_env: env() });
    const restriction = kind() !== "agent" ? "" : mode === "tool_allowlist" ? "No-analysis mode: partial. The tool allowlist restricts commands, but the CLI may still run read-only shell commands (e.g. ls, cat). Add no-analysis arguments to disable command tools (Claude Code: --disallowedTools Bash)."
      : mode === "cli_settings" ? "No-analysis mode: supported via CLI settings that disable command tools (not an OS sandbox). Only the shipped presets were checked live; the smoke test checks a changed profile."
      : "No-analysis mode: not supported. Runs with this profile require “Allow running the analysis”, letting the agent run commands in the package folder.";
    form.querySelector(".capability")!.textContent = restriction;
    const compatible = (models?.available ?? []).filter((m) => modelCompatible(m, argv));
    form.querySelector("#profile-models")!.innerHTML = compatible.map((m) => `<option value="${esc(cliModel(m.id))}">${esc(m.name)}</option>`).join("");
    const line = form.querySelector(".command-status")!;
    if (!argv[0]) { line.textContent = ""; return; }
    const found = await host.commandFound(argv[0]).catch(() => false);
    line.textContent = !found ? `“${argv[0]}” was not found on PATH. Install ${label} and sign in in a terminal; nothing runs while editing.`
      : models?.needsLogin?.includes(cli as never) ? `${label} is installed but not signed in. Sign in in a terminal before running.`
      : `${label} found${compatible.length ? ` (${compatible.length} model${compatible.length === 1 ? "" : "s"} available)` : ""}. Being found doesn't confirm its login or model access.`;
  };
  host.llmModels().then((m) => { models = m; status(); }, () => {});
  let current = ""; // the saved profile of this operation the form edits; "" while adding one
  // Switching the operation opens the other task's profile of the same name (the shipped Claude profiles serve both).
  // Without one, the form becomes a new profile for that task: same name, model and effort, the rest from the preset
  // of the CLI it runs. Another CLI keeps its command and arguments (the plain-text preset knows nothing of them).
  const switchKind = () => {
    protocols();
    const name = value("name");
    const own = existing(name);
    if (own) { current = name; load(name, own); status(); return; }
    const [model, effort, command, args] = [value("model"), value("effort"), value("command"), value("args")];
    const cli = cliOf([command]), known = ["claude", "codex", "opencode", "agy"].includes(cli);
    current = "";
    set("preset", known ? cli : "text"); // the dropdown isn't set when an existing profile is opened
    preset();
    if (!known) { set("command", command); set("args", args); status(); }
    set("name", name); set("model", model); set("effort", effort);
  };
  el("kind").addEventListener("change", switchKind); el("preset").addEventListener("change", preset);
  for (const name of ["command", "args", "tools", "exec", "noexec", "noenv"]) el(name).addEventListener("change", status);
  form.addEventListener("submit", async (e) => {
    if ((e.submitter as HTMLButtonElement)?.value !== "save") return;
    e.preventDefault();
    const button = e.submitter as HTMLButtonElement;
    // Model and effort reach the CLI only through {model} and {effort}; without them the CLI would pick its own defaults
    // (the backend refuses that). Checked before asking about replacing a profile, so a confirmed save isn't then refused.
    const missing = ["{model}", "{effort}"].filter((p) => ![value("command"), ...lines("args")].some((a) => a.includes(p)));
    if (missing.length) {
      dlg.querySelector(".profile-status")!.textContent = `Add the CLI's flag${missing.length > 1 ? "s" : ""} with ${missing.join(" and ")} to the arguments (e.g. --model and {model} on two lines): runs never use a CLI's default model or effort.`;
      return;
    }
    // A new profile under an existing name would replace that profile.
    if (current !== value("name") && existing(value("name"))
      && !(await confirmDialog("Replace the profile?", `<p>A profile named “${esc(value("name"))}” exists already. Saving replaces it.</p>`, "Replace it"))) return;
    button.disabled = true;
    try {
      // A backend that is down has no jobs to interrupt; the form must still be able to repair its profiles.
      if ((await host.runningJobs().catch(() => [])).length && !(await confirmDialog("Restart the backend?", "<p>Running jobs will stop and be recorded as interrupted.</p>", "Stop jobs and save"))) return;
      const p: ConfiguredProfile = { argv: [value("command").trim(), ...lines("args")], model: value("model"), effort: value("effort"), timeout_s: Number(value("timeout")),
        ...(lines("envpass").length ? { env_pass: lines("envpass").map((l) => l.trim()) } : {}),
        ...(kind() === "agent" ? { events: value("protocol"), tools: lines("tools"), exec_tools: lines("exec"), no_exec_argv: lines("noexec"), no_exec_env: env() } : { output: value("protocol"), read_files_argv: lines("read"), json_schema_argv: lines("schema") }) };
      const text = await host.saveProfile(kind(), value("name"), p);
      saved(text); dlg.close();
    } catch (err) { dlg.querySelector(".profile-status")!.textContent = (err as Error).message; }
    finally { button.disabled = false; }
  });
  if (start.kind) set("kind", start.kind);
  protocols();
  const opened = start.name ? existing(start.name) : undefined;
  if (start.name && opened) {
    current = start.name; load(start.name, opened); status();
  } else {
    set("preset", start.preset ?? "text"); preset();
    if (start.newName) set("name", start.newName);
  }
}
