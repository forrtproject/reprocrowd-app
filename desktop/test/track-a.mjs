// Offline Electron test of the built app. Requires Python 3, base R and an active OS sandbox.
import { _electron as electron } from "playwright-core";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../", import.meta.url));
const temp = fs.realpathSync.native(fs.mkdtempSync(path.join(os.tmpdir(), "track-a-")));
const packagesRoot = path.join(temp, "packages");
const project = path.join(packagesRoot, "paired");
const folder = path.join(project, "original_code");
const paper = path.join(temp, "paper.md");
const inputs = path.join(temp, "analysis");
const env = { ...process.env, REPROCROWD_USER_DATA: temp, REPROCROWD_MULTI_INSTANCE: "1", REPROCROWD_HIDDEN: "1" };
delete env.ELECTRON_RUN_AS_NODE;
fs.writeFileSync(path.join(temp, "settings.json"), JSON.stringify({ packagesRoot, checkUpdates: false }));
fs.writeFileSync(paper, "# Paired observations\n\n## Results\n\nFour participants improved by 3.00 points on average (SD 1.83).\n");
fs.mkdirSync(inputs);
fs.writeFileSync(path.join(inputs, "scores.csv"), "pre,post\n5,6\n3,5\n4,8\n2,7\n");
fs.writeFileSync(path.join(inputs, "mean.py"), `import csv, statistics
with open("scores.csv") as f:
    gains = [int(row["post"]) - int(row["pre"]) for row in csv.DictReader(f)]
with open("means.csv", "w") as f:
    csv.writer(f).writerows([["group", "estimate"], ["01", statistics.mean(gains)]])
`);
fs.writeFileSync(path.join(inputs, "spread.R"), `x <- read.csv("scores.csv")
write.csv(data.frame(stat = "sd", estimate = sd(x$post - x$pre)), "spread.csv", row.names = FALSE)
`);

let app, win;
const shot = name => win.screenshot({ path: path.join(root, "test-output", "track-a-" + name + ".png") });
const step = n => win.click(`#route [data-stage-id=computational-stage-${n - 1}]`);
let packageId;
const api = (method, sub, body) => win.evaluate(async args => {
  const r = await window.reprocrowd.call("package", args);
  if (r.err !== undefined) throw new Error(r.err + " " + JSON.stringify(r.problem));
  return r.ok.data;
}, [packageId, "pkg", method, sub, body]);
const errors = [];
try {
  app = await electron.launch({ args: [root], env });
  win = await app.firstWindow();
  win.on("pageerror", e => errors.push(e.message));
  await win.setViewportSize({ width: 1260, height: 840 });
  await win.click("#new", { timeout: 90000 });
  await win.click('[data-nr-tab="file"]');
  await win.fill("#nr-file-pane [name=file]", paper);
  await win.fill("#nr-form [name=folder]", project);
  await Promise.all([win.waitForEvent("load"), win.click("#nr-create")]);
  await win.click("[data-add=computational]", { timeout: 90000 });
  await win.click('[data-work="computational"]');
  await win.waitForSelector("#route [data-stage-id=computational-stage-6]", { timeout: 90000 });
  const idOf = (track) => win.evaluate(async (track) => (await window.reprocrowd.call("listPackages", [])).ok.find((p) => (p.track ?? null) === track).id, track);
  packageId = await idOf(null); // the paper's extraction
  await win.evaluate((id) => window.reprocrowd.call("openPackage", [id]), packageId);
  for (const [description, expected] of [["Mean improvement", "3.00"], ["Sample standard deviation of improvement", "1.83"]])
    await api("POST", "/targets", { type: "number", unreferenced: true, note: "Results paragraph", description, expected });
  packageId = await idOf("original_code");
  await api("POST", "/inputs", { path: inputs });

  await step(5);
  await win.getByText("Go to original code").waitFor();
  console.log("Discovering Python and R scripts");
  await step(4);
  await win.click("#oc-discover");
  await win.waitForSelector("#oc-prefill:enabled");
  const script = path.join(folder, "inputs", "analysis", "mean.py");
  const source = fs.readFileSync(script, "utf8");
  fs.writeFileSync(script, source.replace("statistics", "otherstats")); // external edit of the same length
  await win.click("#oc-prefill");
  await win.getByText(/Inputs changed/).waitFor({ timeout: 5000 });
  assert(await win.isDisabled("#oc-prefill"));
  await shot("changed-inputs");
  assert.equal(await win.locator("#oc-scripts [name=enabled]").count(), 0);
  fs.writeFileSync(script, source);
  await win.click("#oc-discover");
  await win.waitForSelector("#oc-prefill:enabled");
  const scores = path.join(folder, "inputs", "analysis", "scores.csv");
  const data = fs.readFileSync(scores);
  await step(5);
  await win.getByText("Go to original code").waitFor();
  fs.appendFileSync(scores, "1,7\n");
  await step(4);
  await win.getByText(/Inputs changed/).waitFor();
  assert(await win.isDisabled("#oc-prefill"));
  fs.writeFileSync(scores, data);
  await win.click("#oc-discover");
  await win.click("#oc-prefill:enabled");
  const firstScript = win.locator('#oc-scripts [name="enabled"]').first();
  await firstScript.uncheck();
  assert(await win.locator('#oc-scripts [name="required"]').first().isDisabled());
  await step(5);
  await win.getByText(/Save the unsaved configuration/).waitFor();
  await win.getByText("Go to original code").click();
  assert(!(await firstScript.isChecked()));
  await firstScript.check();
  await shot("setup");
  await win.click("#oc-save");
  await win.locator("#oc-state").getByText("Saved", { exact: true }).waitFor();
  const spec = await api("GET", "/original-code");
  assert.equal(spec.entrypoints.length, 2);
  // A configuration from the advanced editor may select an entire table for a scalar.
  await api("PUT", "/original-code", { ...spec, mappings: [{
    target_id: "T001", entrypoint: spec.entrypoints.find(e => e.path.endsWith("mean.py")).id,
    artifact_relpath: "means.csv", kind: "csv_table", selector: {}, confirmed_by: "Previous reviewer",
  }] });
  await step(5);
  await win.locator(".map-row").first().getByText(/incompatible output/i).waitFor(); // the stage was on the page: it reloads
  assert.match(await win.innerText("#computational-stage-4"), /0 of 2 ready to run/);
  assert.match(await win.locator(".map-row").first().innerText(), /incompatible output/i);
  assert.equal(await win.innerText('[data-map="0"]'), "Remap");
  assert.doesNotMatch(await win.innerText("#computational-stage-4-body"), /3\.00|1\.83/);
  const map = async (index, script, file, row, mode) => {
    await win.click(`[data-map="${index}"]`);
    const dlg = win.locator(".dlg-mapping");
    if (!index) {
      assert.equal(await dlg.locator("[name=kind]").inputValue(), "csv_cell");
      assert.equal(await dlg.locator("[name=reviewer]").inputValue(), "");
      await shot("incompatible");
    }
    await dlg.locator("[name=entrypoint]").selectOption(spec.entrypoints.find(e => e.path.endsWith(script)).id);
    await dlg.locator("[name=path]").fill(file);
    await dlg.locator("[name=rowMode]").selectOption(mode);
    await dlg.locator("[name=row]").fill(row);
    await dlg.locator("[name=col]").fill("estimate");
    await dlg.locator("[name=reviewer]").fill("Test reviewer");
    if (!index) await shot("editor");
    await dlg.locator("button.primary").click();
    await dlg.waitFor({ state: "detached" });
    await win.locator(".map-row").nth(index).getByText("Ready to run").waitFor();
  };
  await map(0, "mean.py", "means.csv", "01", "label");
  await map(1, "spread.R", "spread.csv", "1", "index");
  const saved = await api("GET", "/original-code");
  assert.deepEqual(saved.mappings.map(m => m.selector.row), ["01", 1]);
  await shot("mappings");
  // Exercise an unreviewed model mapping with the same deterministic selector.
  await api("PUT", "/original-code", { ...saved, mappings: saved.mappings.map((m, i) => i ? m :
    { ...m, author: "llm", confirmed_by: null, confirmed_at: null, mapping_fingerprint: null }) });
  console.log("Running twice under OS isolation");
  await step(6);
  await win.waitForSelector("#rp-run:enabled");
  assert(await win.isChecked("#rp-twice"));
  await win.click("#rp-run");
  await win.locator(".original-verdict").getByText("Identical in 2 runs").waitFor({ timeout: 60000 });
  const verdict = await api("GET", "/verdict");
  assert.equal(verdict.confined, true);
  assert.equal(verdict.package_status, "reproduced_original", JSON.stringify(verdict.claims));
  assert.equal(verdict.judged_by, "Judged by AI");
  const section = win.locator(".original-verdict");
  assert.equal((await section.innerText()).match(/Judged by AI/g)?.length, 1);
  assert.doesNotMatch(await section.locator("tbody").innerText(), /Judged by/);
  await shot("verdict");
  await win.click("#rp-review-verdict");
  await win.locator("dialog [name=reviewer]").fill("Example reviewer");
  await win.getByRole("button", { name: "Endorse verdict" }).click();
  await section.getByText("Judged by a person", { exact: true }).waitFor();
  const endorsed = await api("GET", "/verdict");
  assert.equal(endorsed.basis.attempt_job_id, verdict.basis.attempt_job_id);
  assert.deepEqual(endorsed.claims, verdict.claims);
  assert.equal((await api("GET", "/original-code")).mappings[0].confirmed_by, null);
  await shot("endorsed");

  console.log("Checking report, archive and stale evidence refusal");
  await step(7);
  await win.click("#rp-report");
  await win.click("#rp-zip:enabled");
  await win.waitForSelector("#rp-zip-show");
  await shot("report");
  const archive = path.join(folder, "archive");
  const zip = fs.readdirSync(archive).find(p => p.endsWith(".zip"));
  execFileSync("python3", ["-c", `import json, sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as z:
    paths = z.namelist()
    assert not any("jobs/" in p for p in paths)
    for name in ("report.html", "verdict.json", "evidence/execution.json"):
        assert any(p.endswith(name) for p in paths), paths
    v = json.loads(z.read(next(p for p in paths if p.endswith("verdict.json"))))
    assert v["package_status"] == "reproduced_original" and v["total_targets"] == 2
`, path.join(archive, zip)]);
  const first = path.join(folder, "jobs", verdict.basis.attempt_job_id, "artifacts/run1", saved.mappings[0].entrypoint, "means.csv");
  const original = fs.readFileSync(first);
  fs.appendFileSync(first, "tampered\n");
  assert.equal((await api("GET", "/verdict")).package_status, "stale_or_invalid");
  await assert.rejects(api("PUT", "/archive", {}), /report_stale/);
  fs.writeFileSync(first, original);

  console.log("Checking review after a run and an intentionally wrong selection");
  await step(5);
  await win.click('[data-map="0"]');
  const edit = win.locator(".dlg-mapping");
  assert(await edit.locator("[name=seen]").isChecked());
  assert(await edit.locator("[name=seen]").isDisabled());
  assert(await edit.locator('#map-files option[value="means.csv"]').count());
  await edit.locator("[name=col]").fill("group"); // yields 01 instead of 3
  await edit.locator("button.primary").click();
  await edit.waitFor({ state: "hidden" });
  await win.getByText("2 of 2 ready to run").waitFor();
  assert.equal((await api("GET", "/verdict")).package_status, "stale_or_invalid");
  await win.click('[data-map="0"]');
  await edit.locator("[name=reviewer]").fill("Test reviewer");
  await edit.locator("button.primary").click();
  await win.getByText("2 of 2 ready to run").waitFor();
  await step(6);
  // The stage was on the page all along: the changed mapping makes the verdict it showed out of date.
  await win.locator(".original-verdict").getByText("Identical in 2 runs").waitFor({ state: "detached" });
  await win.click("#rp-run:enabled");
  await win.locator(".original-verdict").getByText("Identical in 2 runs").waitFor({ timeout: 60000 });
  const failure = await api("GET", "/verdict");
  assert.equal(failure.package_status, "partial_reproduction");
  assert.equal(failure.judged_by, "Judged by a person");
  assert.equal(failure.counts.failed_verification, 1);
  await shot("mismatch");
  await step(5);
  await win.click('[data-remove="0"]');
  await win.click('.dlg-confirm button[value="ok"]');
  await win.getByText("Unmapped", { exact: true }).waitFor();
  assert.deepEqual((await api("GET", "/original-code")).mappings.map(m => m.target_id), ["T002"]);
  assert.deepEqual(errors, []);
  console.log("Computational check passed");
} catch (error) {
  if (win && !win.isClosed()) {
    await shot("failure");
    console.error((await win.innerText("body")).slice(-1100), errors);
  }
  throw error;
} finally {
  await app?.close();
  fs.rmSync(temp, { recursive: true, force: true });
}
