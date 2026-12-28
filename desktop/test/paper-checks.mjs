// Built Electron app and its own service. Only the native file chooser and provider are substitutes.
import { _electron as electron } from "playwright-core";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { snakefile, withSnakemake } from "./snakemake.mjs";

const root = fileURLToPath(new URL("../", import.meta.url));
const temp = fs.realpathSync.native(fs.mkdtempSync(path.join(os.tmpdir(), "paper-checks-")));
const packagesRoot = path.join(temp, "papers");
const project = path.join(packagesRoot, "Paired observations");
const author = path.join(project, "original_code");
const recreation = path.join(project, "recreation");
const paper = path.join(temp, "article.md");
const script = path.join(temp, "means.py");
const data = path.join(temp, "scores.csv");
const shots = path.join(root, "test-output", "paper-checks");
fs.mkdirSync(shots, { recursive: true });
fs.writeFileSync(paper, "# Paired observations\n\n## Methods\n\nWe computed the average improvement for four participants.\n\n## Results\n\nMean improvement was 3.00 points.\n");
fs.writeFileSync(data, "pre,post\n5,6\n3,5\n4,8\n2,7\n");
fs.writeFileSync(script, "import statistics\nprint(statistics.mean([1, 2, 4, 5]))\nraise SystemExit(3)\n");
fs.writeFileSync(path.join(temp, "settings.json"), JSON.stringify({ packagesRoot, checkUpdates: false }));
fs.writeFileSync(path.join(temp, "backend.toml"), `
[llm]
default_profile = "offline"
[llm.profiles.offline]
argv = ["python3", ${JSON.stringify(path.resolve(root, "../backend/tests/fake_llm.py"))}, "ok", "--model", "{model}", "--effort", "{effort}"]
model = "fake-1"
effort = "low"
[llm.profiles.slow]
argv = ["python3", ${JSON.stringify(path.resolve(root, "../backend/tests/fake_llm.py"))}, "sleep", "--model", "{model}", "--effort", "{effort}"]
model = "fake-1"
effort = "low"
`);
const env = { ...withSnakemake(process.env, temp), REPROCROWD_USER_DATA: temp, REPROCROWD_MULTI_INSTANCE: "1", REPROCROWD_HIDDEN: "1", REPROCROWD_UPDATES: "off" };
delete env.ELECTRON_RUN_AS_NODE;
const errors = [];
let app, win;
async function launch() {
  app = await electron.launch({ args: [root], env });
  win = await app.firstWindow();
  win.on("pageerror", e => errors.push(e.message));
  // The sandboxed report frame blocks embedded scripts.
  const expected = /Failed to load resource|about:srcdoc|inline event handler/;
  win.on("console", m => m.type() === "error" && !expected.test(m.text()) && errors.push(m.text()));
  win.setDefaultTimeout(60000);
  await win.setViewportSize({ width: 1240, height: 820 });
  await win.waitForSelector("#home-news-heading", { timeout: 90000 });
  const deadline = Date.now() + 90_000;
  let ready;
  while (Date.now() < deadline) {
    const remaining = deadline - Date.now();
    if (remaining <= 0) break;
    let timer;
    ready = await Promise.race([
      win.evaluate(async () => (await window.reprocrowd.call("checkBackend", [])).ok).catch(() => undefined),
      new Promise((r) => { timer = setTimeout(() => r(undefined), remaining); }),
    ]).finally(() => clearTimeout(timer));
    if (ready?.ok) break;
    if (Date.now() >= deadline) break;
    await new Promise((r) => setTimeout(r, Math.min(250, Math.max(0, deadline - Date.now()))));
  }
  assert.equal(ready?.ok, true, `backend did not answer: ${JSON.stringify(ready)}`);
  if (process.argv.includes("--bundled")) {
    const status = await win.evaluate(async () => (await window.reprocrowd.call("backendStatus", [])).ok);
    assert.equal(status.kind, "bundled");
  }
}
async function shot(name) {
  await win.screenshot({ path: path.join(shots, name + ".png") });
  assert(await win.evaluate(() => document.body.scrollWidth <= innerWidth && document.querySelector("#app").scrollWidth <= innerWidth));
  console.log(name);
}
async function go(selector) {
  await Promise.all([win.waitForEvent("load"), win.click(selector)]);
}
async function create(folder, checks) {
  await win.click("#new");
  await win.click('[data-nr-tab="file"]');
  await win.fill("#nr-file-pane [name=file]", paper);
  await win.fill("#nr-form [name=folder]", folder);
  assert.equal(await win.locator("#nr-form [name=check]").count(), 0); // checks are chosen on the paper's page
  await win.getByText("No DOI detected", { exact: false }).waitFor();
  await win.locator("#nr-create").scrollIntoViewIfNeeded();
  await shot("create");
  await go("#nr-create");
  await win.locator("#paper-notice").filter({ hasText: "Add the checks you want" }).waitFor();
  assert.equal(await win.locator("[data-add]").count(), 3);
  for (const key of checks) {
    await win.click(`[data-add=${key}]`);
    await win.locator("#paper-notice").filter({ hasText: "Checks saved" }).waitFor();
    await win.waitForSelector(`[data-add=${key}]`, { state: "detached" });
  }
  await shot("checks-" + checks.join("-"));
}
async function pick(file) {
  await app.evaluate(({ dialog }, file) => {
    const original = dialog.showOpenDialog;
    dialog.showOpenDialog = async () => {
      dialog.showOpenDialog = original;
      return { canceled: false, filePaths: [file] };
    };
  }, file);
}
async function add(role, file) {
  await pick(file);
  await win.click(`[data-input=${role}]:not([data-directory])`);
  await win.locator("#paper-notice").filter({hasText: path.basename(file)}).waitFor();
}
const status = (check, text) => win.locator(`[data-check=${check}] .check-row .badge`).filter({hasText: text}).waitFor();
try {
  await launch();
  await create(project, ["descriptive"]);
  await status("descriptive", "blocked");
  await add("code", script);
  await status("descriptive", "ready");
  assert(!fs.existsSync(path.join(recreation, "inputs", "means.py")));
  await shot("scripts-only");
  await win.click("[data-work=descriptive]");
  await win.click("#rp-desc-run");
  assert.equal(await win.locator("dialog [name=profile]").count(), 0);
  assert.match(await win.locator("dialog[open]").innerText(), /fake-1/);
  await shot("model-consent");
  await win.click("dialog button[value=ok]");
  await win.waitForSelector("#rp-desc-show");
  await shot("assessment");
  // The first run fixed the AI settings. Another choice asks first, in a pop-up, and then puts the check out of date until it is undone.
  const providers = "[data-check=descriptive] .provider-options";
  const choose = async (profile) => {
    await win.click("[data-check=descriptive] .provider-bar button");
    await win.selectOption(`${providers} [name=provider]`, "custom/" + profile);
    await win.click(`${providers} .primary`);
  };
  const icon = (state) => win.waitForSelector(`#route [data-stage-id="section-check-descriptive"] .ic.${state}`);
  await choose("slow");
  await win.locator("dialog.dlg-invalidates:modal").getByText("This invalidates the Descriptive check").waitFor();
  await shot("ai-settings-in-use");
  await win.click(".dlg-invalidates button[value=cancel]");
  await icon("done");
  await win.click(`${providers} .primary`);
  await win.click(".dlg-invalidates button[value=ok]");
  await win.waitForSelector(providers, { state: "hidden" });
  await status("descriptive", "stale");
  await win.locator("[data-check=descriptive] .check-row").getByText("The AI settings for the descriptive check changed since this was made").waitFor();
  await icon("stale");
  await shot("ai-settings-changed");
  await choose("offline"); // back again, so nothing to ask
  await win.waitForSelector(providers, { state: "hidden" });
  await status("descriptive", "completed");
  await icon("done");
  await win.locator(".original-note details summary").first().click();
  await win.locator(".original-note blockquote").first().scrollIntoViewIfNeeded();
  await shot("citations");
  await win.waitForTimeout(3500); // the same contents right after the app saved them would be its own change
  await win.getByText("Only in the scripts", {exact: false}).click();
  const observation = win.getByText("Unreported sensitivity model");
  await observation.waitFor();
  // Even a redraw right after opening the details must leave the observation visible.
  const previous = await observation.elementHandle();
  const descriptive = path.join(author, "descriptive.json");
  fs.writeFileSync(descriptive, fs.readFileSync(descriptive));
  await win.waitForFunction(el => !el.isConnected, previous);
  await observation.waitFor();
  assert(!fs.existsSync(path.join(author, "verdict.json")));
  await win.click("[data-work=descriptive]"); // close it
  await status("descriptive", "completed");
  await win.click("[data-add=computational]");
  await status("computational", "blocked");
  await shot("blocked-computational");
  await app.close();
  await launch();
  await win.waitForSelector(".pk[data-group]");
  assert.equal(await win.locator(".pk[data-group]").count(), 1);
  await win.locator(".pk-tags").getByText("Incomplete", { exact: true }).waitFor();
  await shot("home-sidebar");
  await win.click(".pk-more");
  await win.click('[data-gm="remove"]');
  await win.getByRole("button", { name: "Remove", exact: true }).last().click();
  await win.waitForSelector(".pk[data-group]", { state: "detached" });
  await pick(project);
  await win.click("#settings-btn");
  await go("#adopt-btn");
  await status("descriptive", "completed");
  await win.click("#choose-checks");
  await win.uncheck("[name=check][value=computational]");
  await win.uncheck("[name=check][value=descriptive]");
  assert.equal(await win.getAttribute("#checks-panel [value=save]", "aria-disabled"), "true");
  await win.check("[name=check][value=computational]");
  await win.check("[name=check][value=descriptive]");
  await win.check("[name=check][value=recreation]");
  await win.click("#checks-panel [value=save]");
  await status("recreation", "blocked");
  const mixed = path.join(temp, "mixed");
  fs.mkdirSync(mixed);
  fs.copyFileSync(script, path.join(mixed, "means.py"));
  fs.copyFileSync(data, path.join(mixed, "study.csv"));
  await pick(mixed);
  await win.click("[data-input=data][data-directory]");
  await win.locator(".dlg-error").filter({hasText:"Author scripts"}).waitFor();
  await shot("error-recovery");
  await win.click(".dlg-error button");
  assert(!fs.existsSync(path.join(recreation, "inputs", "mixed")));
  await add("data", data);
  await status("recreation", "ready");
  await status("descriptive", "completed");
  for (const dir of [author, recreation]) assert(fs.existsSync(path.join(dir, "inputs", "scores.csv")));
  await shot("all-materials");
  await win.setViewportSize({ width: 960, height: 700 });
  await shot("compact");
  await win.click("[data-work=recreation]");
  await win.click("[data-run-mode=full]");
  await win.click("#auto-start");
  await win.getByText("Ask before running").waitFor();
  await shot("execution-consent");
  await win.getByRole("button", { name: "Cancel", exact: true }).click();
  // Prepare a synthetic hand-written implementation through the same local API as the packaged smoke test.
  const prepareIn = (folder) => (method, sub, body) => win.evaluate(async ([folder, ...args]) => {
    const { id } = (await window.reprocrowd.call("listPackages", [])).ok.find((p) => p.path === folder);
    await window.reprocrowd.call("openPackage", [id]);
    const reply = await window.reprocrowd.call("package", [id, "pkg", ...args]);
    if (reply.err) throw new Error(reply.err);
    return reply.ok.data;
  }, [folder, method, sub, body]);
  let prepare = prepareIn(recreation);
  const extraction = path.join(path.dirname(recreation), "extraction");
  const target = await prepareIn(extraction)("POST", "/targets", { type: "number", description: "Mean improvement", expected: "3.00", unreferenced: true, note: "Synthetic result" });
  await prepare("POST", "/actions", { kind: "analysis", summary: "Mean improvement", produces: [target.id], unreferenced: true, note: "Synthetic method" });
  await prepare("PUT", "/script", { template: "snakemake" });
  const master = path.join(recreation, "Snakefile");
  fs.writeFileSync(master, snakefile(`import csv, json, statistics, os
with open("inputs/scores.csv") as f:
    gain = statistics.mean(int(row["post"]) - int(row["pre"]) for row in csv.DictReader(f))
os.makedirs("outputs", exist_ok=True)
json.dump({"results": [{"id": "${target.id}", "value": gain}]}, open("outputs/results.json", "w"))`));
  const stage = (check, k) => win.click(`#route [data-stage-id=${check}-stage-${k}]`);
  await stage("recreation", 5);
  await win.click("#recreation-stage-5 #rp-run:enabled");
  await win.getByText("results file ✓", { exact: false }).first().waitFor();
  await win.waitForSelector("#rp-reveal-cmp:enabled");
  await shot("unrevealed");
  const history = path.join(recreation, "attempts.json");
  const before = fs.readFileSync(history, "utf8");
  assert.equal(JSON.parse(before).attempts[0].frozen, false);
  // Computational opens above Recreation, which stays open.
  await win.click("[data-work=computational]");
  await win.waitForSelector("[data-check=computational] .nb-auto [data-run-mode=full]");
  prepare = prepareIn(author);
  // Exercise an actual blocked computational run without changing the previously assessed source.
  await prepare("PUT", "/original-code", {
    source_bundle: { source_url: "https://example.org/study" }, author_root: "inputs",
    entrypoints: [{ id: "E01", path: "means.py", runner: "python_script" }],
    mappings: [{ target_id: target.id, entrypoint: "E01", artifact_relpath: "res.csv", kind: "csv_cell", selector: { row: 1, column: "n" } }],
  });
  await stage("computational", 5);
  await win.click("#computational-stage-5 #rp-run:enabled");
  await win.locator("#computational-stage-5 .original-verdict").getByText("Blocked", { exact: true }).waitFor({ timeout: 60000 });
  assert.equal((await prepare("GET", "/verdict")).package_status, "blocked");
  await stage("computational", 6);
  await win.click("#computational-stage-6 #rp-report");
  await win.waitForSelector("#computational-stage-6 #rp-report-show");
  await win.click("[data-work=computational]");
  await status("computational", "blocked");
  await status("descriptive", "completed");
  await shot("blocked-run");
  await win.click("[data-work=descriptive]");
  await win.waitForSelector("[data-check=descriptive] #rp-desc-show");
  await win.click("[data-work=descriptive]");
  await status("descriptive", "completed");
  assert.equal(fs.readFileSync(history, "utf8"), before);
  assert(!fs.existsSync(path.join(recreation, "comparison.json")));
  fs.appendFileSync(path.join(author, "inputs", "means.py"), "# changed\n");
  // The page follows the folder by itself.
  await status("descriptive", "stale");
  await status("recreation", "in progress");
  await shot("stale");
  // So does what is open: a description edited in the file, outside the app. Both checks used the extraction, so they are out
  // of date until it is as it was.
  await win.locator("#recreation-stage-1-body").getByText("Uses the paper’s extraction · 1 target").waitFor();
  await win.click("#recreation-stage-1-body #rp-open-extraction");
  await win.waitForSelector("#extraction-stage-1-body .li-row");
  const targetsFile = path.join(extraction, "targets.json");
  const targetsBefore = fs.readFileSync(targetsFile, "utf8");
  fs.writeFileSync(targetsFile, targetsBefore.replace(/"description": "/, '"description": "Edited outside '));
  await win.locator("#extraction-stage-1-body").getByText("Edited outside").first().waitFor();
  await win.waitForSelector("#recreation-stage-1-body #rp-use-extraction");
  await status("recreation", "stale");
  for (const id of ["section-check-recreation", ...[1, 2, 3, 5].map((k) => `recreation-stage-${k}`)]) await win.waitForSelector(`#route [data-stage-id="${id}"] .ic.stale`);
  await win.waitForSelector('#route [data-stage-id="recreation-stage-0"] .ic.done'); // the inputs don't come from it
  await shot("extraction-changed");
  fs.writeFileSync(targetsFile, targetsBefore);
  await win.locator("#extraction-stage-1-body").getByText("Edited outside").first().waitFor({ state: "detached" });
  await win.waitForSelector("#recreation-stage-1-body #rp-use-extraction", { state: "detached" });
  await status("recreation", "in progress");
  // Changing it here asks first, in a pop-up, and says which checks that puts out of date.
  await win.click("#targets-add");
  await win.locator("dialog.dlg-invalidates:modal").getByText("This invalidates the Computational and Recreation checks").waitFor();
  await shot("extraction-in-use");
  await win.click(".dlg-invalidates button[value=cancel]");
  assert.equal(await win.locator("dialog [name=description]").count(), 0);
  // The backend refuses it without a yes, and takes it with one.
  await assert.rejects(prepareIn(extraction)("POST", "/targets", { type: "number", unreferenced: true, note: "n", description: "d", expected: "1" }), /checks use this extraction[\s\S]*Nothing was changed/);
  await win.click("#targets-add");
  await win.click(".dlg-invalidates button[value=ok]");
  assert.equal(await win.locator("dialog:modal").count(), 0); // the form itself opens in the page
  await win.fill("dialog [name=description]", "Added in the app");
  await win.fill("dialog [name=expected]", "1");
  await win.fill("dialog [name=note]", "by hand");
  await win.check("dialog [name=unreferenced]");
  await win.click("dialog button[value=ok]");
  await win.waitForSelector("#recreation-stage-1-body #rp-use-extraction");
  const extra = JSON.parse(fs.readFileSync(targetsFile, "utf8")).manual.find((t) => t.description === "Added in the app");
  await prepareIn(extraction)("DELETE", `/targets/${extra.id}`); // both are out of date already, so it needs no yes
  await win.waitForSelector("#recreation-stage-1-body #rp-use-extraction", { state: "detached" });
  await status("recreation", "in progress");
  await win.click("#ext-open");
  await win.click("#rp-reveal-cmp");
  await win.waitForSelector("#rp-reveal-cmp", { state: "detached" });
  assert.equal(JSON.parse(fs.readFileSync(history, "utf8")).attempts[0].frozen, true);
  await stage("recreation", 6);
  await win.click("#recreation-stage-6 #rp-report");
  await win.waitForSelector("#recreation-stage-6 #rp-report-show");
  await win.click("[data-work=recreation]");
  await status("recreation", "completed");
  await status("descriptive", "stale");
  await shot("report-coverage");
  // A closed check catches up when it opens. Restoring the recorded bytes changes no manifest or job signature.
  const baseline = fs.readFileSync(master);
  const recorded = JSON.parse(fs.readFileSync(path.join(recreation, "datapackage.json"), "utf8")).resources.find(r => r.path === "Snakefile");
  assert.equal("sha256:" + createHash("sha256").update(baseline).digest("hex"), recorded.hash);
  fs.appendFileSync(master, "\n# already edited before opening\n");
  await win.click("[data-report=recreation]");
  await win.waitForSelector("#recreation-stage-6 #rp-report-show");
  const preview = win.locator("#rp-master pre code").filter({ hasText: "already edited before opening" });
  await preview.waitFor({ state: "attached" });
  fs.writeFileSync(master, baseline);
  await preview.waitFor({ state: "detached" });
  await win.locator("#rp-master pre code").waitFor({ state: "attached" });
  await go("#back");
  const second = path.join(packagesRoot, "Independent analysis");
  await create(second, ["computational", "descriptive", "recreation"]);
  await add("data", data);
  await status("descriptive", "blocked");
  await status("recreation", "ready");
  await win.emulateMedia({ colorScheme: "dark" });
  await shot("data-only");
  await win.click("[data-manage=recreation]");
  await win.waitForSelector("#recreation-stage-0-body #rp-add-dir");
  await shot("review-inputs");
  // Standalone extraction keeps running after leaving the paper. Stop it
  // from the service and verify Home picks up the transition without a reload.
  await win.evaluate((folder) => {
    void window.reprocrowd.call("runPaperExtraction", [folder, { llm_profile: "slow" }]);
  }, second);
  await win.waitForFunction(async (folder) =>
    (await window.reprocrowd.call("paper", [folder])).ok?.extraction?.status === "running", second);
  await go("#back");
  const card = win.locator(".pk").filter({ hasText: "Independent analysis" });
  await card.getByText("Running", { exact: true }).waitFor({ timeout: 10000 });
  await shot("extraction-running");
  // A new default is taken without a restart, so the extraction goes on, with the settings it started with.
  const call = (method, ...args) => win.evaluate(async ([method, args]) => {
    const reply = await window.reprocrowd.call(method, args);
    if (reply.err) throw new Error(reply.err);
    return reply.ok;
  }, [method, args]);
  const { pid } = await call("backendStatus");
  assert.deepEqual(await call("runningWork"), ["extraction"]);
  await app.evaluate(({ dialog }) => { dialog.showMessageBox = async () => ({ response: 1 }); }); // the codex command is new to this configuration
  await call("saveProviders", { preset: "codex" });
  assert.equal((await call("service", "/v1/llm-profiles")).find((p) => p.default).name, "codex");
  assert.deepEqual([(await call("backendStatus")).pid, await call("runningWork")], [pid, ["extraction"]]);
  const running = (await call("paper", second)).extraction.package_id;
  assert.equal((await call("aiSettings", running)).tasks.extraction.choice.profile, "slow");
  const cancelled = await win.evaluate((folder) => window.reprocrowd.call("cancelPaperExtraction", [folder]), second);
  assert.ok(cancelled.ok.cancelled);
  await card.getByText("Incomplete", { exact: true }).waitFor({ timeout: 10000 });
  await shot("extraction-cancelled");
  await win.click("#settings-btn");
  await go("#examples-btn");
  await win.waitForSelector("#route button");
  assert.equal(await win.locator(".paper-home").count(), 0);
  await shot("standalone");
  assert.deepEqual(errors, []);
  fs.rmSync(path.join(shots, "failure.png"), { force: true });
} catch (e) {
  console.error(e, errors, temp, await win?.locator("body").innerText().catch(() => ""));
  await win?.screenshot({ path: path.join(shots, "failure.png") }).catch(() => {});
  process.exitCode = 1;
} finally {
  // If a test fails mid-run, dismiss the native quit confirmation in this temporary profile.
  if (process.exitCode) await app?.evaluate(({ dialog }) => {
    dialog.showMessageBox = async () => ({ response: 0, checkboxChecked: false });
  }).catch(() => {});
  await app?.close();
  if (!process.exitCode) fs.rmSync(temp, { recursive: true, force: true });
}
