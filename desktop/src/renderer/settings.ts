// Settings: you as the creator of Zenodo records, the Zenodo server and token, where packages go, the code editor,
// the app's backend (status, output, its configuration: LLM and agent profiles, OpenAlex), and updates.
import { Config, host, UpdateStatus } from "./api";
import { sandboxControls, sandboxPlatform } from "./isolation";
import { infoPopup } from "./repro/original-code";
import type { DependencyInstallScope, RunIsolationStatus } from "./types";
import { restartConfirmSpec, RunningWorkProbe, settingsRequireRestart } from "./settings-guard";
import { confirmDialog, esc, modal, orcidCanonical, orcidProblem, showError } from "./util";

const ZENODO = { zenodo: "https://zenodo.org", sandbox: "https://sandbox.zenodo.org" } as const;
const tokenPage = (server: keyof typeof ZENODO) => `${ZENODO[server]}/account/settings/applications/tokens/new/`;

/** Fired on window when the dialog closes after the backend's configuration was saved (it may define other profiles),
 * whichever way Settings was opened and however it was closed: the package view reloads, the start page rechecks. */
export const BACKEND_CONFIG_SAVED = "reprocrowd-backend-config-saved";

/** onSaved(reconnect): Save was pressed; reconnect when the backend command changed. */
export async function settingsDialog(onSaved: (reconnect: boolean) => void, focus?: "zenodo" | "backend" | "github") {
  let cfg: Config;
  let configSaved = false;
  // Reading the settings asks the system keyring and the backend; if that takes a moment, say so.
  let waiting: HTMLDialogElement | undefined;
  const slow = setTimeout(() => {
    waiting = modal("dlg-waiting", `<p class="waiting"><span class="spinner" aria-hidden="true"></span> Opening the settings…</p>
      <p class="hint">Reading your saved settings, the tokens in the system keyring, and the backend's status.</p>`);
    waiting.addEventListener("cancel", (e) => e.preventDefault());
  }, 250);
  try {
    cfg = await host.getConfig();
  } catch (e) {
    return showError("Opening the settings", e);
  } finally {
    clearTimeout(slow);
    waiting?.close();
  }
  const z = cfg.zenodo;
  const dlg = modal("dlg-settings", `<form method="dialog">
    <h3>Settings</h3>
    <fieldset id="set-you"><legend>Creator details (Zenodo)</legend>
      <p class="hint">Used as the creator metadata when depositing a record on Zenodo. You are the responsible submitter of the records you publish: publishing needs your ORCID iD (drafts and local work don't). ReproCrowd checks the iD's form and check digit, but can't confirm it is yours: there is no ORCID sign-in, so the record says you entered it.</p>
      <div class="grid3">
        <label>Name <input name="cr_name" value="${esc(z.creator.name)}" placeholder="Family, Given" /></label>
        <label>ORCID iD <span class="muted">(to publish)</span> <input name="cr_orcid" value="${esc(z.creator.orcid)}" placeholder="0000-0000-0000-0000" spellcheck="false" /></label>
        <label>Affiliation <input name="cr_affil" value="${esc(z.creator.affiliation)}" placeholder="optional" /></label>
      </div>
    </fieldset>
    <fieldset id="set-zenodo"><legend>Zenodo</legend>
      <div class="radio-row">
        <label class="inline"><input type="radio" name="zserver" value="sandbox" ${z.sandbox ? "checked" : ""} /> <b>Sandbox</b> (sandbox.zenodo.org; for testing, DOIs aren't registered)</label>
        <label class="inline"><input type="radio" name="zserver" value="zenodo" ${z.sandbox ? "" : "checked"} /> <b>Zenodo</b> (zenodo.org; published records and DOIs are permanent)</label>
      </div>
      <div class="token-row">
        <label>Personal access token for <span id="z-host"></span> <input name="ztoken" type="password" autocomplete="off" spellcheck="false" /></label>
        <button type="button" id="z-verify">Check</button><button type="button" id="z-remove">Remove</button>
      </div>
      <p class="hint"><a href="#" id="z-create">Create a token</a> on Zenodo with the scopes <code>deposit:write</code> and <code>deposit:actions</code>, and paste it here. zenodo.org and the sandbox have separate accounts, so each needs its own token. ${cfg.secretStorage === "secure" ? "Tokens are kept encrypted with your system's keyring." : cfg.secretStorage === "weak" ? `<span class="warn-inline">No system keyring was found: a token is kept for this session only, unless you choose to save it unprotected.</span>` : `<span class="warn-inline">This system offers no secure storage, so a token is kept for this session only.</span>`}</p>
      <p class="z-check small" aria-live="polite"></p>
      <label>Community <input name="zcommunity" value="${esc(z.community)}" placeholder="optional, e.g. reprocrowd" spellcheck="false" /></label>
      <p class="hint">Deposits are submitted to this Zenodo community, whose curators accept them.</p>
    </fieldset>
    <fieldset id="set-github"><legend>GitHub pilots</legend>
      <p class="hint">Public, unreviewed reproduction records on GitHub (one issue per reproduction, plus an immutable release per run). Files upload via your fork (or a draft release if you own the repo) and are copied by GitHub Actions.</p>
      <label>Repository <input name="ghrepo" value="${esc(cfg.github.repo)}" placeholder="owner/name" spellcheck="false" /></label>
      <p class="gh-login small"></p>
      <div class="actions"><button type="button" id="gh-verify">Check</button><button type="button" id="gh-login" class="primary" hidden>Log in with gh</button></div>
      <p class="gh-check small" aria-live="polite"></p>
      ${cfg.ghLogin === "missing" ? `<p class="hint">Install the <a href="#" id="gh-install">GitHub CLI</a> and run <code>gh auth login</code> in a terminal (choose GitHub.com, then log in with a web browser). ReproCrowd then uses that login; nothing to paste.</p>` : ""}
    </fieldset>
    <fieldset><legend>Packages</legend>
      <label>Folder for new reproductions <span class="row"><input name="root" value="${esc(cfg.packagesRoot)}" spellcheck="false" /><button type="button" id="root-choose">Choose…</button></span></label>
      <label>Code editor command <input name="editor" value="${esc(cfg.editorCmd)}" placeholder="auto: code, codium, cursor, zed, subl, xdg-open" spellcheck="false" /></label>
      <label class="inline"><input type="checkbox" name="warnVoidPureAi" ${cfg.warnVoidPureAi ? "checked" : ""} /> Warn before editing a Full AI run</label>
      <p class="hint">Shows a confirmation dialog before an edit or manual revision that voids the Full AI badge. Turn this back on here after ticking “Don’t show this again”.</p>
    </fieldset>
    <fieldset id="set-backend"><legend>Backend</legend>
      <p class="backend-line small"></p>
      <div class="actions"><button type="button" id="be-restart">Restart</button><button type="button" id="be-log">Show output</button></div>
      <pre class="log" id="be-log-text" hidden></pre>
      <p class="hint">Choose your default AI provider in the sidebar. Use Advanced in a reproduction for task settings.</p>
      <div class="sandbox-setting">
        <label class="inline"><input type="checkbox" id="be-enforce-sandbox" aria-describedby="be-isolation" disabled /> Enforce OS sandbox for original-code runs</label>
        <p id="be-isolation" class="hint" aria-live="polite">Checking sandbox status…</p>
        <label>Package install location
          <select id="be-dependency-install-scope" aria-describedby="be-dependency-install-hint" disabled>
            <option value="isolated">Per-package library (recommended)</option>
            <option value="global">Global R &amp; Python library</option>
          </select>
        </label>
        <p id="be-dependency-install-hint" class="hint" aria-live="polite"></p>
      </div>
      <details ${focus === "backend" ? "open" : ""}><summary>Raw backend configuration</summary>
        <p class="hint">TOML. <code>[server]</code> and <code>[database]</code> are managed by the app. LLM calls and the coding agent run the commands configured here.</p>
        <textarea class="mono big" name="becfg" spellcheck="false">${esc(cfg.backendConfig)}</textarea>
        <div class="actions"><button type="button" id="be-save" class="primary">Save configuration and restart</button><button type="button" id="be-reset">Reset to defaults</button></div>
      </details>
      <details><summary>Advanced: start command</summary>
        <label>Start the backend with <input name="becmd" value="${esc(cfg.backendCmd)}" placeholder="(the bundled backend)" spellcheck="false" /></label>
        <p class="hint">For example <code>uv run --project /path/to/backend python -m reprocrowd serve --host {host} --port {port}</code>. Empty: the backend that comes with the app.</p>
      </details>
    </fieldset>
    <fieldset id="set-updates"><legend>Updates</legend>
      <p class="hint" id="upd-explain"></p>
      <label class="inline"><input type="checkbox" name="checkupd" ${cfg.checkUpdates ? "checked" : ""} /> Check for a new version when ReproCrowd starts</label>
      <label class="inline" id="upd-auto-row" hidden><input type="checkbox" name="autoupd" ${cfg.autoUpdate ? "checked" : ""} /> Download new versions in the background, and install them when ReproCrowd restarts or quits</label>
      <div class="actions"><button type="button" id="upd-check">Check now</button><button type="button" id="upd-download" class="primary" hidden>Download</button><button type="button" id="upd-install" class="primary" hidden>Restart and install</button><button type="button" id="upd-page" hidden>Open the release page</button></div>
      <p class="upd-status small" id="upd-status" aria-live="polite"></p>
    </fieldset>
    <p class="save-error warn-inline" hidden></p>
    <menu><button value="cancel" formnovalidate>Cancel</button><button value="save" class="primary">Save</button></menu></form>`);
  const q = <T extends HTMLElement = HTMLInputElement>(sel: string) => dlg.querySelector<T>(sel)!;
  const server = () => (q<HTMLInputElement>("[name=zserver]:checked").value as "zenodo" | "sandbox");
  const saveError = q<HTMLElement>(".save-error");
  const check = q<HTMLElement>(".z-check");

  const showServer = () => {
    const s = server();
    q("#z-host").textContent = s === "sandbox" ? "the sandbox" : "zenodo.org";
    const has = cfg.tokens[s];
    q<HTMLInputElement>("[name=ztoken]").placeholder = has ? "(stored; paste a new one to replace it)" : "paste your token";
    q<HTMLButtonElement>("#z-remove").disabled = !has;
    check.innerHTML = has ? "" : `<span class="muted">No token for ${s === "sandbox" ? "the sandbox" : "zenodo.org"} yet.</span>`;
  };
  dlg.querySelectorAll("[name=zserver]").forEach((r) => r.addEventListener("change", showServer));
  showServer();

  q("#z-create").addEventListener("click", (e) => {
    e.preventDefault();
    host.openUrl(tokenPage(server()));
  });
  q("#z-verify").addEventListener("click", async () => {
    check.innerHTML = `<span class="muted">Checking with ${esc(ZENODO[server()])}…</span>`;
    try {
      await host.verifyZenodoToken(server() === "sandbox", q<HTMLInputElement>("[name=ztoken]").value || undefined);
      check.innerHTML = `<span class="ok">✓ Zenodo accepts the token for deposits.</span>`;
    } catch (e) {
      check.innerHTML = `<span class="warn-inline">${esc((e as Error).message)}</span>`;
    }
  });
  q("#z-remove").addEventListener("click", async () => {
    await host.setZenodoToken(server(), null).catch((e) => showError("Removing the token", e));
    cfg.tokens[server()] = false;
    showServer();
  });
  const ghCheck = q<HTMLElement>(".gh-check");
  const showGhLogin = () => {
    q<HTMLElement>(".gh-login").innerHTML = cfg.ghLogin === "ok"
        ? `<span class="ok">✓ Using your GitHub CLI login (<code>gh</code>).</span>`
        : cfg.ghLogin === "logged-out"
          ? `<span class="warn-inline">The GitHub CLI (<code>gh</code>) isn't logged in.</span>`
          : `<span class="warn-inline">The GitHub CLI (<code>gh</code>) isn't installed.</span>`;
    q<HTMLButtonElement>("#gh-login").hidden = cfg.ghLogin === "ok";
  };
  showGhLogin();
  q("#gh-verify").addEventListener("click", async () => {
    ghCheck.innerHTML = `<span class="muted">Checking with GitHub…</span>`;
    // A login finished in the terminal since the dialog opened: show the current gh state.
    await host.getConfig().then((c) => { cfg.ghLogin = c.ghLogin; showGhLogin(); }).catch(() => {});
    try {
      const r = await host.checkGithubToken(q<HTMLInputElement>("[name=ghrepo]").value);
      ghCheck.innerHTML = r.can_submit
        ? `<span class="ok">✓ ${esc(r.login)} can submit pilots to ${esc(r.repo)}; the files go to ${esc(r.files_in)}.</span>`
        : `<span class="warn-inline">${esc(r.repo)} is private or can't be forked; pilots need a public repository.</span>`;
    } catch (e) {
      ghCheck.innerHTML = `<span class="warn-inline">${esc((e as Error).message)}</span>`;
    }
  });
  dlg.querySelector("#gh-install")?.addEventListener("click", (e) => {
    e.preventDefault();
    host.openUrl("https://cli.github.com");
  });
  dlg.querySelector("#gh-login")?.addEventListener("click", async () => {
    try {
      ghCheck.innerHTML = `<span class="muted">${esc(await host.githubLogin())}</span>`;
    } catch (e) {
      ghCheck.innerHTML = `<span class="warn-inline">${esc((e as Error).message)}</span>`;
    }
  });
  q("#root-choose").addEventListener("click", async () => {
    const dir = await host.chooseFolder(q<HTMLInputElement>("[name=root]").value);
    if (dir) q<HTMLInputElement>("[name=root]").value = dir;
  });

  // ---------- backend ----------
  const rawConfig = q<HTMLTextAreaElement>("[name=becfg]");
  const enforce = q<HTMLInputElement>("#be-enforce-sandbox");
  const installScope = q<HTMLSelectElement>("#be-dependency-install-scope");
  const installHint = q<HTMLElement>("#be-dependency-install-hint");
  let isolation: RunIsolationStatus | undefined;
  let isolationError = "";
  let savingIsolation: "sandbox" | "scope" | undefined;
  let isolationChanged = false;
  let isolationSeq = 0;
  const savedConfigText = () => cfg.backendConfig.replace(/\r\n?/g, "\n");
  const rawConfigEdited = () => rawConfig.value !== savedConfigText();
  const showIsolation = () => {
    const controls = sandboxControls(isolation);
    if (savingIsolation !== "sandbox") enforce.checked = controls.checked;
    if (savingIsolation !== "scope") installScope.value = isolation?.dependency_install_scope ?? "isolated";
    enforce.disabled = !!savingIsolation || !controls.editable || rawConfigEdited();
    installScope.disabled = !!savingIsolation || !isolation?.dependency_install_scope || rawConfigEdited();
    installHint.innerHTML = !isolation ? esc(isolationError || "Checking backend settings…")
      : !isolation.dependency_install_scope ? "This backend does not support configuring the install location."
      : rawConfigEdited() ? "Save or undo edits in the raw configuration to change this setting."
      : `Used when installing missing R and Python packages for original-code runs. <a href="#" id="be-scope-info">How it works…</a>`;
    installHint.querySelector("#be-scope-info")?.addEventListener("click", (e) => {
      e.preventDefault();
      infoPopup("Package install location", `
        <p><b>Per-package library (recommended)</b> installs R and Python packages into <code>.reprocrowd/libs/</code> inside each package folder. Runs mount it read-only, your global libraries stay clean, and it is never included in published archives.</p>
        <p><b>Global R &amp; Python library</b> installs into your user library so packages can be reused across papers.</p>
        <p class="hint">Changing this setting saves it to the backend configuration and restarts the backend.</p>`);
    });
    const line = q("#be-isolation");
    if (!isolation) {
      line.textContent = isolationError || "Checking sandbox status…";
      return;
    }
    const platform = sandboxPlatform(isolation.platform);
    const capability = !controls.editable ? `Inactive on ${platform}`
      : !isolation.enforce_sandbox ? "Sandbox off"
      : isolation.available ? `Active on ${platform}` : "Sandbox unavailable";
    const active = controls.editable && isolation.available && isolation.enforce_sandbox;
    const badgeCls = active ? "ok-badge" : "warn-badge";
    const statusText = rawConfigEdited() && controls.editable
      ? "Save or undo raw configuration edits to change this."
      : active
        ? "Blocks writes outside the workspace, private folders, and network access."
        : !controls.editable
          ? "Original-code runs execute without an OS sandbox on this platform."
          : !isolation.enforce_sandbox
            ? "Enforcement is off; original-code runs execute without OS confinement."
            : "The OS sandbox is unavailable here; runs require explicit per-run confirmation.";
    line.innerHTML = `<span class="badge ${badgeCls}">${esc(capability)}</span>
      ${statusText}
      <a href="#" id="be-sandbox-info">Sandbox details…</a>`;
    line.querySelector("#be-sandbox-info")?.addEventListener("click", (e) => {
      e.preventDefault();
      const iso = isolation!;
      const risks = iso.residual_risks?.length
        ? `<h4>Limits</h4><ul class="original-findings">${iso.residual_risks.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>`
        : "";
      infoPopup("OS sandbox details", `
        <div class="kv">
          <span>Platform</span><span>${esc(platform)}</span>
          <span>Backend</span><code>${esc(iso.backend)}</code>
          <span>Enforcement</span><span>${!controls.editable ? `Inactive on ${esc(platform)}` : iso.enforce_sandbox ? "On" : "Off"}</span>
          <span>Status</span><span>${esc(iso.detail)}</span>
        </div>
        ${risks}
        <p class="hint">Changing the toggle saves it to the backend configuration and restarts the backend.</p>`);
    });
  };
  const refreshIsolation = async (running: boolean) => {
    const seq = ++isolationSeq;
    isolation = undefined;
    isolationError = "";
    showIsolation();
    const result = running ? await host.runIsolation().catch((e) => e as Error) : new Error("Start the backend to read these settings.");
    if (seq !== isolationSeq) return;
    if (result instanceof Error) isolationError = result.message;
    else isolation = result;
    showIsolation();
  };
  const showBackend = async () => {
    const st = await host.backendStatus().catch(() => cfg.backend);
    const where = { bundled: "bundled with the app", development: "development checkout", custom: "custom start command" } as const;
    q<HTMLElement>(".backend-line").innerHTML =
      st.state === "running"
        ? `<span class="ok">Running</span> (${esc(st.kind ? where[st.kind] : "")}) at ${esc(st.url)}${st.pid ? `, pid ${st.pid}` : ""}`
        : st.state === "starting"
          ? "Starting…"
          : `<span class="warn-inline">${st.state === "failed" ? "Couldn't start" : "Not running"}</span>${st.message ? `: ${esc(st.message.split("\n")[0])}` : ""}`;
    await refreshIsolation(st.state === "running");
  };
  showBackend();
  rawConfig.addEventListener("input", showIsolation);
  const confirmRestartIfBusy = async (busyConfirmLabel = "Stop it and save"): Promise<boolean> => {
    let probe: RunningWorkProbe;
    try {
      probe = { ok: true, work: await host.runningWork() };
    } catch {
      probe = { ok: false };
    }
    const spec = restartConfirmSpec(probe, busyConfirmLabel);
    if (!spec) return true;
    return confirmDialog(spec.title, spec.body, spec.confirmLabel);
  };
  const saveRunSetting = async (setting: "sandbox" | "scope", save: () => Promise<string>) => {
    if (savingIsolation || rawConfigEdited()) return showIsolation();
    savingIsolation = setting;
    showIsolation();
    try {
      if (!(await confirmRestartIfBusy())) return;
      if (!dlg.open || rawConfigEdited()) return;
      q(setting === "scope" ? "#be-dependency-install-hint" : "#be-isolation").textContent = "Saving and restarting…";
      const text = await save();
      if (!rawConfigEdited()) rawConfig.value = text;
      cfg.backendConfig = text;
      if (dlg.open) isolationChanged = true;
      else onSaved(false);
    } catch (e) {
      showError(setting === "scope" ? "Saving the package install location" : "Saving OS sandbox enforcement", e);
    } finally {
      savingIsolation = undefined;
      if (dlg.open) await showBackend();
    }
  };
  enforce.addEventListener("change", () => {
    if (!sandboxControls(isolation).editable) return showIsolation();
    const checked = enforce.checked;
    return saveRunSetting("sandbox", () => host.saveSandboxEnforcement(checked));
  });
  installScope.addEventListener("change", () => {
    if (!isolation?.dependency_install_scope) return showIsolation();
    const scope = installScope.value as DependencyInstallScope;
    return saveRunSetting("scope", () => host.saveDependencyInstallScope(scope));
  });
  q("#be-restart").addEventListener("click", async (e) => {
    const b = e.target as HTMLButtonElement;
    b.disabled = true;
    try {
      if (!(await confirmRestartIfBusy("Stop it and restart"))) return;
      q<HTMLElement>(".backend-line").textContent = "Restarting…";
      await host.restartBackend().catch(() => {});
    } finally {
      b.disabled = false;
      if (dlg.open) showBackend();
    }
  });
  q("#be-log").addEventListener("click", async () => {
    const pre = q<HTMLElement>("#be-log-text");
    pre.hidden = !pre.hidden;
    if (!pre.hidden) pre.textContent = (await host.backendLog().catch(() => "")) || "(no output)";
  });
  q("#be-reset").addEventListener("click", () => {
    q<HTMLTextAreaElement>("[name=becfg]").value = cfg.defaultBackendConfig;
    showIsolation();
  });
  q("#be-save").addEventListener("click", async (e) => {
    const b = e.target as HTMLButtonElement;
    b.disabled = true;
    try {
      const nextCfg = q<HTMLTextAreaElement>("[name=becfg]").value;
      if (!(await confirmRestartIfBusy())) return;
      q<HTMLElement>(".backend-line").textContent = "Saving and restarting…";
      await host.saveBackendConfig(nextCfg);
      cfg.backendConfig = nextCfg;
      configSaved = true;
      // Closed while the backend restarted: the close handler has run already, so say it here.
      if (!dlg.open) window.dispatchEvent(new Event(BACKEND_CONFIG_SAVED));
    } catch (err) {
      showError("Saving the backend configuration", err);
    } finally {
      b.disabled = false;
      if (dlg.open) showBackend();
    }
  });
  // ---------- updates ----------
  const upd = {
    status: q<HTMLElement>("#upd-status"),
    check: q<HTMLButtonElement>("#upd-check"),
    download: q<HTMLButtonElement>("#upd-download"),
    install: q<HTMLButtonElement>("#upd-install"),
    page: q<HTMLButtonElement>("#upd-page"),
  };
  let updUrl = "";
  let installOnQuit = false;
  let updPoll: number | undefined;
  const showUpdate = (s: UpdateStatus) => {
    const say = (cls: string, html: string) => (upd.status.innerHTML = `<span class="${cls}">${html}</span>`);
    upd.download.hidden = s.state !== "available";
    upd.download.disabled = false;
    upd.install.hidden = s.state !== "ready";
    upd.check.disabled = s.state === "checking" || s.state === "downloading";
    updUrl = "url" in s ? (s.url ?? "") : "";
    upd.page.hidden = !updUrl;
    upd.page.textContent = s.state === "manual" || s.state === "error" ? "Open the release page" : "Release notes";
    if (s.state === "idle") say("muted", `You have ReproCrowd ${esc(s.current)}.`);
    else if (s.state === "disabled") say("muted", esc(s.reason));
    else if (s.state === "checking") say("muted", "Checking…");
    else if (s.state === "not-available") say("muted", `You're up to date (${esc(s.current)}).${s.note ? ` ${esc(s.note)}` : ""}`);
    else if (s.state === "available") say("ok", `Version ${esc(s.version)} is available (you have ${esc(s.current)}).`);
    else if (s.state === "downloading") say("ok", `Downloading version ${esc(s.version)}… ${s.percent}%`);
    else if (s.state === "ready") say("ok", `✓ Version ${esc(s.version)} is ready. Restart to install${installOnQuit ? " (or it installs when you quit)" : ""}.`);
    else if (s.state === "manual") say("ok", `Version ${esc(s.version)} is available (you have ${esc(s.current)}). ${esc(s.howTo)}`);
    else if (s.state === "error") upd.status.innerHTML = `<span class="warn-inline">${esc(s.message)}</span>${s.detail ? `<br><span class="muted">${esc(s.detail)}</span>` : ""}`;
    // While downloading, follow the progress until the dialog closes.
    window.clearTimeout(updPoll);
    if ((s.state === "downloading" || s.state === "checking") && dlg.open) updPoll = window.setTimeout(refreshUpdate, 1000);
  };
  const refreshUpdate = async () => {
    try {
      const info = await host.updateInfo();
      q<HTMLElement>("#upd-explain").textContent = info.explain;
      upd.check.hidden = info.mode === "off";
      q<HTMLElement>("#upd-auto-row").hidden = info.mode !== "auto";
      installOnQuit = info.installOnQuit;
      showUpdate(info.status);
    } catch (err) {
      upd.status.innerHTML = `<span class="warn-inline">${esc((err as Error).message)}</span>`;
    }
  };
  void refreshUpdate();
  upd.check.addEventListener("click", async () => {
    showUpdate({ state: "checking", current: "" });
    try {
      showUpdate(await host.checkForUpdates());
    } catch (err) {
      upd.status.innerHTML = `<span class="warn-inline">${esc((err as Error).message)}</span>`;
      upd.check.disabled = false;
    }
  });
  upd.download.addEventListener("click", async () => {
    upd.download.disabled = true;
    try {
      showUpdate(await host.downloadUpdate());
    } catch (err) {
      showError("Downloading the update", err);
      void refreshUpdate();
    }
  });
  upd.install.addEventListener("click", () => host.installUpdate().catch((err) => showError("Installing the update", err)));
  upd.page.addEventListener("click", () => updUrl && host.openUrl(updUrl).catch((err) => showError("Opening the release page", err)));
  dlg.addEventListener("close", () => {
    window.clearTimeout(updPoll);
    if (isolationChanged && dlg.returnValue !== "save") onSaved(false);
    if (configSaved) window.dispatchEvent(new Event(BACKEND_CONFIG_SAVED));
  });

  if (focus) dlg.querySelector(`#set-${focus === "zenodo" ? "you" : focus}`)?.scrollIntoView();

  q<HTMLFormElement>("form").addEventListener("submit", async (e) => {
    if ((e.submitter as HTMLButtonElement | null)?.value !== "save") return;
    e.preventDefault();
    saveError.hidden = true;
    const rawOrcid = q<HTMLInputElement>("[name=cr_orcid]").value.trim();
    const orcidError = rawOrcid ? orcidProblem(rawOrcid) : null;
    if (orcidError) {
      saveError.textContent = orcidError;
      saveError.hidden = false;
      return;
    }
    const orcid = rawOrcid ? orcidCanonical(rawOrcid) : "";
    try {
      // Every check before the first write, so a refused Save changes nothing.
      const repo = q<HTMLInputElement>("[name=ghrepo]").value.trim();
      if (repo && !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo)) throw new Error(`“${repo}” isn't a GitHub repository (owner/name).`);
      const token = q<HTMLInputElement>("[name=ztoken]").value.trim();
      const becfg = rawConfig.value;
      const previous = savedConfigText();
      const commands = { editorCmd: q<HTMLInputElement>("[name=editor]").value.trim(), backendCmd: q<HTMLInputElement>("[name=becmd]").value.trim() };
      const nextSandbox = server() === "sandbox";
      const nextCommunity = q<HTMLInputElement>("[name=zcommunity]").value.trim();
      // New commands are confirmed for the whole save first: declining changes nothing.
      await host.confirmSettings(commands, becfg !== previous ? becfg : undefined);
      if (
        settingsRequireRestart(
          { backendCmd: cfg.backendCmd, backendConfig: previous, zenodo: { sandbox: cfg.zenodo.sandbox, community: cfg.zenodo.community } },
          { backendCmd: commands.backendCmd, backendConfig: becfg, zenodo: { sandbox: nextSandbox, community: nextCommunity } },
        ) &&
        !(await confirmRestartIfBusy())
      ) {
        return;
      }
      if (becfg !== previous) {
        await host.saveBackendConfig(becfg);
        cfg.backendConfig = becfg;
        configSaved = true;
      }
      if (token) await host.setZenodoToken(nextSandbox ? "sandbox" : "zenodo", token);
      const nextWarnVoidPureAi = q<HTMLInputElement>("[name=warnVoidPureAi]").checked;
      await host.setConfig({
        packagesRoot: q<HTMLInputElement>("[name=root]").value.trim(),
        ...commands,
        checkUpdates: q<HTMLInputElement>("[name=checkupd]").checked,
        autoUpdate: q<HTMLInputElement>("[name=autoupd]").checked,
        ...(nextWarnVoidPureAi !== cfg.warnVoidPureAi ? { warnVoidPureAi: nextWarnVoidPureAi } : {}),
        github: { repo },
        zenodo: {
          sandbox: nextSandbox,
          community: nextCommunity,
          creator: { name: q<HTMLInputElement>("[name=cr_name]").value.trim(), orcid, affiliation: q<HTMLInputElement>("[name=cr_affil]").value.trim() },
        },
      });
    } catch (err) {
      saveError.textContent = (err as Error).message;
      saveError.hidden = false;
      return;
    }
    dlg.close("save");
    onSaved(q<HTMLInputElement>("[name=becmd]").value.trim() !== cfg.backendCmd);
  });
}
