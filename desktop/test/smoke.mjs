// Offline check of a packaged build, for each operating system (CI runs it on Windows, macOS and Linux):
//   1. the app starts and its bundled backend answers (the library loads)
//   2. a reproduction is created from a local Markdown paper, which the backend parses (the only registered project)
//   3. targets and a plan are added and a small Snakemake pipeline runs as a job (snakemake is the offline stand-in from
//      backend/tests, which python3 runs: test/snakemake.mjs)
//   4. every workflow step renders; the report and the ZIP are built
//   5. a bundled example opens (the packaged resources are found and the backend adopts the copy); beside it, and with the
//      ZIP in archive/, the analysis runs again: confined by the OS sandbox, or (Windows) in a staged copy outside every project
//   6. quitting leaves no backend behind; no page errors throughout
// Nothing goes over the network; test/e2e.mjs covers DOI lookups, Zenodo and GitHub. Screenshots go to test-output/,
// named after the platform and SMOKE_LABEL (CI: "unpacked", then "installed" for the copy the installer put in place).
//
//   node test/smoke.mjs [path/to/executable]    (default: the unpacked build in dist/)
import { _electron as electron } from "playwright-core";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { snakefile, withSnakemake } from "./snakemake.mjs";

const APP = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const DIST = path.join(APP, "dist");
const OUT = path.join(APP, "test-output");
fs.mkdirSync(OUT, { recursive: true });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** The executable electron-builder leaves in dist/<platform>-unpacked (or the .app on macOS). */
function findExecutable() {
  const dirs = fs.existsSync(DIST) ? fs.readdirSync(DIST) : [];
  for (const d of dirs) {
    const full = path.join(DIST, d);
    if (process.platform === "darwin" && d.startsWith("mac")) {
      const app = fs.readdirSync(full).find((f) => f.endsWith(".app"));
      if (!app) continue;
      const macos = path.join(full, app, "Contents", "MacOS");
      return path.join(macos, fs.readdirSync(macos)[0]);
    }
    if (process.platform === "win32" && d === "win-unpacked") {
      const exe = fs.readdirSync(full).find((f) => f.endsWith(".exe") && !/uninstall/i.test(f));
      if (exe) return path.join(full, exe);
    }
    if (process.platform === "linux" && d === "linux-unpacked") {
      const exe = path.join(full, JSON.parse(fs.readFileSync(path.join(APP, "package.json"), "utf8")).name);
      if (fs.existsSync(exe)) return exe;
    }
  }
  console.error(`smoke test FAILED: no unpacked build for ${process.platform} in ${DIST} (found: ${dirs.join(", ") || "nothing"})`);
  process.exit(1);
}

const alive = (pid) => {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
};

const exe = path.resolve(process.argv[2] ?? findExecutable());
console.log(`launching ${exe}`);
const userData = fs.mkdtempSync(path.join(os.tmpdir(), "reprocrowd-smoke-"));
const packagesRoot = path.join(userData, "packages");
fs.writeFileSync(path.join(userData, "settings.json"), JSON.stringify({ packagesRoot, checkUpdates: false }));
const { ELECTRON_RUN_AS_NODE, ...env } = process.env;
const app = await electron.launch({
  executablePath: exe,
  args: [],
  env: { ...withSnakemake(env, userData), REPROCROWD_USER_DATA: userData, REPROCROWD_MULTI_INSTANCE: "1", REPROCROWD_HIDDEN: "1", REPROCROWD_UPDATES: "off" },
  timeout: 120_000,
});
const errors = [];
const win = await app.firstWindow();
win.on("pageerror", (e) => errors.push(e.message));
// The report preview is a sandboxed frame without scripts: its own scripts being blocked is expected.
win.on("console", (m) => m.type() === "error" && !/Failed to load resource|about:srcdoc|inline event handler/.test(m.text()) && errors.push(m.text()));
await win.setViewportSize({ width: 1440, height: 900 });
await win.emulateMedia({ reducedMotion: "reduce" });

const tag = [process.platform, process.env.SMOKE_LABEL].filter(Boolean).join("-");
const waitFrames = (n = 2) => win.evaluate((count) => new Promise((resolve) => {
  const step = (left) => left <= 0 ? resolve() : requestAnimationFrame(() => step(left - 1));
  step(count);
}), n).catch(() => {});
const shot = async (name) => {
  const out = path.join(OUT, `smoke-${tag}-${name}.png`);
  await waitFrames(2);
  try {
    await win.screenshot({ path: out, animations: "disabled", timeout: 25_000 });
  } catch (e) {
    if (!/Timeout/i.test(String(e))) throw e;
    console.log(`  retrying screenshot ${name} after timeout`);
    await waitFrames(1);
    await win.screenshot({ path: out, animations: "disabled", timeout: 25_000 });
  }
};
/** Requests about the package under test name it. */
let packageId;
/** The paper's extraction, whose targets all its checks use. */
let extractionId;
const inPackage = (method, ...args) => call("package", packageId, method, ...args);
const openRecreation = async () => {
  await win.click('[data-work="recreation"]');
  await win.waitForSelector("#route [data-stage-id=recreation-stage-6]", { timeout: 120_000 });
  const folder = new URLSearchParams((await win.evaluate(() => location.hash)).slice(1)).get("paper");
  const members = (await call("listPackages")).filter((p) => p.paper_path === folder);
  packageId = members.find((p) => p.track === "recreation").id;
  extractionId = members.find((p) => !p.track).id;
  await call("openPackage", extractionId);
};
const goStage = async (k) => {
  await win.click(`#route [data-stage-id=recreation-stage-${k}]`);
  await win.waitForSelector(`#route [data-stage-id=recreation-stage-${k}].on`);
};
const call = (method, ...args) =>
  win.evaluate(async ([m, a]) => {
    const r = await window.reprocrowd.call(m, a);
    if (r.err !== undefined) throw new Error(`${m}: ${r.err} ${JSON.stringify(r.problem ?? {})}`);
    return r.ok;
  }, [method, args]);
const P = (sub, method = "GET", body) => inPackage("pkg", method, sub, body);
const addTarget = (target) => call("package", extractionId, "pkg", "POST", "/targets", target);
let current = "";
const step = (msg) => console.log(`• ${(current = msg)}`);
const t0 = Date.now();

let failed;
let pid;
try {
  step("the app starts and the backend answers");
  // The Home News view confirms the shell mounted; checkBackend confirms the bundled backend answered.
  await win.waitForSelector("#home-news-heading", { timeout: 180_000 });
  let ready;
  const deadline = t0 + 180_000;
  while (Date.now() < deadline) {
    const remaining = deadline - Date.now();
    if (remaining <= 0) break;
    let timer;
    ready = await Promise.race([
      call("checkBackend").catch(() => undefined),
      new Promise((r) => { timer = setTimeout(() => r(undefined), remaining); }),
    ]).finally(() => clearTimeout(timer));
    if (ready?.ok) break;
    if (Date.now() >= deadline) break;
    await sleep(Math.min(250, Math.max(0, deadline - Date.now())));
  }
  assert.equal(ready?.ok, true, `backend did not answer: ${JSON.stringify(ready)}`);
  console.log(`  home loaded after ${((Date.now() - t0) / 1000).toFixed(1)} s`);
  const pidFile = path.join(userData, "backend", "pid");
  pid = fs.existsSync(pidFile) ? Number(fs.readFileSync(pidFile, "utf8")) : undefined;
  await shot("1-home");

  step("new from file: a local Markdown paper is parsed");
  const paperMd = path.join(userData, "local-paper.md");
  fs.writeFileSync(paperMd, "# A Local Manuscript\n\n## Methods\n\nWe ran a t-test on 40 participants.\n\n## Results\n\nThe effect was 2.31, and it was significant.\n\nGroup A had a mean RT of 512.4 ms.\n");
  await win.click("#new");
  await win.click('[data-nr-tab="file"]');
  await win.fill("#nr-file-pane [name=file]", paperMd);
  await win.fill("#nr-form [name=folder]", path.join(packagesRoot, "local-paper"));
  await Promise.all([win.waitForEvent("load"), win.click("#nr-create")]);
  await win.click('[data-add="recreation"]', { timeout: 90_000 }); // a new paper starts with no checks
  await openRecreation();
  const { jats: local } = await inPackage("connect");
  const doc = (await P(`/extractions/${local}`)).data;
  assert.deepEqual(doc.sections.map((s) => s.title), ["Methods", "Results"]);

  step("targets, a plan and a Snakemake pipeline that runs as a job");
  const sents = doc.sections.flatMap((sec) => sec.paragraphs.flatMap((pa) => pa.sentences.map((x) => x.id)));
  const targets = [{ type: "number", description: "t", expected: "2.31" }, { type: "categorical", description: "significant?", expected: "yes" },
                   { type: "table", description: "descriptives", expected: [["Group", "M"], ["A", "512.4"]] }];
  for (const [i, t] of targets.entries()) await addTarget({ ...t, refs: [{ extraction: local, id: sents[Math.min(i + 1, sents.length - 1)] }] });
  await P("/actions", "POST", { kind: "analysis", summary: "everything", refs: [{ extraction: local, id: sents[1] }], produces: ["T001", "T002", "T003"] });
  await P("/script", "PUT", { template: "snakemake" });
  const folder = (await inPackage("info")).folder;
  fs.writeFileSync(path.join(folder, "Snakefile"), snakefile(`import json, os
os.makedirs("outputs", exist_ok=True)
json.dump({"results": [{"id": "T001", "value": 2.3149}, {"id": "T002", "value": "Yes"}, {"id": "T003", "table": [["A", 512.38]]}]}, open("outputs/results.json", "w"))
open("outputs/summary.txt", "w").write("an extra output, kept between runs")
print("analysis ran")`));
  const job = (await P("/jobs", "POST", { type: "run" })).data;
  let j;
  for (let i = 0; i < 240; i++) {
    j = (await P(`/jobs/${job.id}`)).data;
    if (j.status !== "running" && j.status !== "queued") break;
    await sleep(500);
  }
  assert.equal(j.status, "succeeded", `the run job: ${JSON.stringify(j, null, 2)}`);
  await win.reload();
  await win.waitForSelector("#route [data-stage-id=recreation-stage-6]");

  step("every workflow step renders");
  const steps = await win.locator("#route li.sub").count();
  for (let k = 0; k < steps; k++) {
    await goStage(k);
    await win.waitForFunction((n) => { const body = document.querySelector(`#recreation-stage-${n}-body`); return body && !body.hidden && body.children.length && !body.querySelector(":scope > p.muted .spinner"); }, k, { timeout: 30_000 });
    await win.waitForTimeout(300);
    await shot(`2-step-${k + 1}`);
  }

  step("the report and the ZIP are built");
  await win.click("#rp-report");
  await win.waitForSelector("#rp-report-show", { timeout: 60_000 });
  await win.click("#rp-zip");
  await win.waitForSelector("#rp-zip-show", { timeout: 60_000 });
  assert.match(await win.locator("body").innerText(), /3 of 3 match/, "the comparison found the three results");
  await shot("3-report");

  step("a bundled example opens");
  const examples = await call("listExamples");
  assert.ok(examples.length >= 1, "the packaged app finds its bundled examples");
  const exId = await call("openExample", examples[0].id);
  assert.ok(exId, `opening example ${examples[0].id} returns a package id`);
  const listed = await win.evaluate(async () => (await window.reprocrowd.call("listPackages")).ok);
  const previous = listed.find((p) => p.id === exId);
  assert.ok(previous, "the backend lists the opened example");
  // A pre-revision copy may contain local edits. Upgrade alongside it, once.
  fs.writeFileSync(path.join(previous.path, ".reprocrowd-example"), examples[0].id);
  const edit = path.join(previous.path, "local-note.txt");
  fs.writeFileSync(edit, "preserve");
  const upgraded = await call("openExample", examples[0].id);
  assert.notEqual(upgraded, exId);
  assert.equal(await call("openExample", examples[0].id), upgraded);
  assert.equal(fs.readFileSync(edit, "utf8"), "preserve");

  step("beside other projects and an archived ZIP, the analysis runs again: confined, or in a staged copy");
  // The example (and its edited earlier copy) are other registered projects, and the ZIP built above sits in this project's
  // archive/. An OS sandbox hides them (macOS, Linux). Without one (Windows) the run works in a staged copy outside every
  // project that holds only this project's permitted files, and records that it was staged, not isolated.
  const isolation = await call("service", "/v1/run-isolation");
  assert.equal(typeof isolation.available, "boolean", `the sandbox status: ${JSON.stringify(isolation)}`);
  assert.ok(process.platform !== "win32" || !isolation.available, "Windows never reports an OS sandbox");
  assert.ok(process.platform !== "darwin" || isolation.available, `macOS has its OS sandbox: ${JSON.stringify(isolation)}`);
  console.log(`  OS sandbox: ${isolation.available ? isolation.backend : "none (staged workspace)"}`);
  const stagedBefore = new Set(fs.readdirSync(os.tmpdir()).filter((name) => name.startsWith("reprocrowd-stage-")));
  // A second run replaces outputs/summary.txt from the first one: allowed, it is the run's own output.
  const again = await win.evaluate(async (id) => window.reprocrowd.call("package", [id, "pkg", "POST", "/jobs", { type: "run" }]), packageId);
  assert.equal(again.err, undefined, `the run job beside other projects: ${JSON.stringify(again)}`);
  let k;
  for (let i = 0; i < 240; i++) {
    k = (await P(`/jobs/${again.ok.data.id}`)).data;
    if (k.status !== "running" && k.status !== "queued") break;
    await sleep(500);
  }
  assert.equal(k.status, "succeeded", `the run job beside other projects: ${JSON.stringify(k, null, 2)}`);
  assert.equal(k.request.code_context, isolation.available ? isolation.backend : "staged", `how the run was isolated: ${JSON.stringify(k.request)}`);
  const left = fs.readdirSync(os.tmpdir()).filter((name) => name.startsWith("reprocrowd-stage-") && !stagedBefore.has(name));
  assert.deepEqual(left, [], "the staged workspace was removed");
  const results = JSON.parse(fs.readFileSync(path.join(folder, "outputs", "results.json"), "utf8"));
  assert.equal(results.results.length, 3, "the run's outputs came back into the project");
} catch (e) {
  failed = e;
  await shot("failed").catch(() => {});
  const log = await win.evaluate(() => window.reprocrowd.call("backendLog")).catch((e) => ({ err: String(e) }));
  const page = await win.locator("body").innerText().catch(() => "(no page)");
  console.error(`\nFAILED at "${current}":\n${e.stack ?? e}\n\npage:\n${page.slice(0, 3000)}\n\nbackend log:\n${log.ok ?? log.err ?? JSON.stringify(log)}`);
}

step("quitting stops the backend");
const closed = await Promise.race([app.close().then(() => true), sleep(20_000).then(() => false)]);
await sleep(1000);
if (!closed) {
  app.process().kill("SIGKILL");
  errors.push("the app didn't close within 20 s (on macOS, an unanswered keychain password prompt does this)");
}
const kill = (p) => { try { process.kill(p, "SIGKILL"); } catch { /* it has just exited */ } };
if (pid !== undefined && alive(pid)) {
  kill(pid);
  errors.push(`the backend (pid ${pid}) was still running after the app quit`);
}
// A window still open while the backend stops must not start another one.
let second;
try {
  second = Number(fs.readFileSync(path.join(userData, "backend", "pid"), "utf8"));
} catch { /* removed when the backend exits */ }
if (second && second !== pid && alive(second)) {
  kill(second);
  errors.push(`a second backend (pid ${second}) was started while the app quit`);
}
fs.rmSync(userData, { recursive: true, force: true });
if (errors.length) console.error(`\nerrors:\n${errors.join("\n")}`);
if (failed || errors.length) process.exit(1);
console.log(`smoke test ok (${((Date.now() - t0) / 1000).toFixed(0)} s)`);
