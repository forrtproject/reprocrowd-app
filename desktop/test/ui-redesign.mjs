// Offline Electron verification for the editorial UI redesign:
//   1. Home News layout (light + dark, responsive 1440x900 / 1024x768 / 760x700 drawer closed & open, zero overflow)
//   2. New reproduction dialog with source, folder and aria-disabled Create gate
//   3. Paper-First header + sticky mini-header + explicit Extraction stage
//   4. Paper-scoped sidebar (no repeated title, no other packages, no mode toggle) & real-activity home sorting
//   5. Pure AI void-badge warning dialog (Cancel aborts, Continue + Don't show again persists warnVoidPureAi: false,
//      subsequent edit skips warning, Settings -> Packages re-enables it)
// Screenshots go to desktop/test-output/ui-redesign/ (never committed).
import { _electron as electron } from "playwright-core";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const APP = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const OUT = path.join(APP, "test-output", "ui-redesign");
fs.mkdirSync(OUT, { recursive: true });

const userData = fs.mkdtempSync(path.join(os.tmpdir(), "rc-ui-redesign-"));
const packagesRoot = path.join(userData, "packages");
fs.mkdirSync(packagesRoot, { recursive: true });
const settingsPath = path.join(userData, "settings.json");
fs.writeFileSync(settingsPath, JSON.stringify({ packagesRoot, checkUpdates: false }));

const paperA = path.join(userData, "paper-a.md");
const paperB = path.join(userData, "paper-b.md");
fs.writeFileSync(
  paperA,
  "# Cognitive Load in Scientific Review\n\n## Methods\n\nWe surveyed 84 researchers across six laboratories.\n\n## Results\n\nAverage review accuracy was 0.87 (SE 0.03).\n",
);
fs.writeFileSync(
  paperB,
  "# Replication Dynamics Across Fields\n\n## Methods\n\nWe analyzed 120 replications.\n\n## Results\n\nMedian effect ratio was 0.62.\n",
);

const env = {
  ...Object.fromEntries(Object.entries(process.env).filter(([k]) => k !== "ELECTRON_RUN_AS_NODE")),
  REPROCROWD_USER_DATA: userData,
  REPROCROWD_MULTI_INSTANCE: "1",
  REPROCROWD_HIDDEN: "1",
  REPROCROWD_UPDATES: "off",
};

const app = await electron.launch({ args: [APP], env });
const win = await app.firstWindow();
const errors = [];
win.on("pageerror", (e) => errors.push(e.message));
win.on("console", (m) => {
  if (m.type() === "error" && !/Failed to load resource|about:srcdoc|inline event handler/.test(m.text())) {
    errors.push(m.text());
  }
});

const shot = (name) => win.screenshot({ path: path.join(OUT, `${name}.png`) });
const checkNoOverflow = async (label) => {
  const { sw, iw, appSw } = await win.evaluate(() => ({
    sw: document.documentElement.scrollWidth,
    iw: window.innerWidth,
    appSw: document.querySelector("#app")?.scrollWidth ?? 0,
  }));
  assert.ok(sw <= iw + 1, `${label}: document scrollWidth ${sw} > innerWidth ${iw}`);
  assert.ok(appSw <= iw + 1, `${label}: #app scrollWidth ${appSw} > innerWidth ${iw}`);
};

const call = (method, ...args) =>
  win.evaluate(async ([m, a]) => {
    const r = await window.reprocrowd.call(m, a);
    if (r.err !== undefined) throw new Error(`${m}: ${r.err}`);
    return r.ok;
  }, [method, args]);

try {
  // 1. Home News layout: light + dark, responsive widths + drawer.
  await win.setViewportSize({ width: 1440, height: 900 });
  await win.waitForSelector("#home-news-heading", { timeout: 120_000 });
  await win.waitForTimeout(400);

  const homeText = await win.locator("#thread").innerText();
  assert.doesNotMatch(homeText, /sample text/i, "No placeholder sample text on Home");
  assert.equal(await win.locator("#thread #new, #thread #new-btn, #thread #examples-btn").count(), 0, "No duplicated New/Example hero buttons in canvas");
  assert.equal(await win.locator(".home-news-col .nwrap .news").count(), 1, "News uses .nwrap > .news fade scroll container");
  assert.equal(await win.locator("#home-setup").count(), 1, "Collapsible Setup checklist present");
  assert.equal(await win.locator('.home-links [data-ext-url="https://forrt.org/"]').count(), 0);
  assert.equal(await win.locator('.home-links [data-ext-url="https://forrt.org/reprocrowd/"]').count(), 1);
  await checkNoOverflow("home-light-1440");
  await shot("01-home-light-1440");

  await win.emulateMedia({ colorScheme: "dark" });
  await win.waitForTimeout(200);
  await checkNoOverflow("home-dark-1440");
  await shot("02-home-dark-1440");

  await win.setViewportSize({ width: 1024, height: 768 });
  await win.waitForTimeout(150);
  await checkNoOverflow("home-dark-1024");

  await win.emulateMedia({ colorScheme: "light" });
  await win.setViewportSize({ width: 760, height: 700 });
  await win.waitForTimeout(200);
  await checkNoOverflow("home-light-760-closed");
  await shot("03-home-narrow-760-closed");

  await win.click("#burger");
  await win.waitForTimeout(250);
  assert.ok(await win.evaluate(() => document.body.classList.contains("nav")), "Mobile drawer opens");
  await checkNoOverflow("home-light-760-open");
  await shot("04-home-narrow-760-drawer");

  // Close drawer via backdrop and confirm backdrop is no longer blocking pointer events.
  await win.click("#side-backdrop", { position: { x: 600, y: 300 } });
  await win.waitForTimeout(200);
  assert.ok(!(await win.evaluate(() => document.body.classList.contains("nav"))), "Backdrop closes mobile drawer");

  // 2. New reproduction stays over Home and can be dismissed without losing Home state.
  await win.click("#burger");
  await win.click("#new");
  await win.waitForSelector("dialog:modal #nr-form");
  assert.ok(await win.locator("#home-news-heading").isVisible());
  assert.equal(await win.locator("#nr-form input[name=runMode]").count(), 0);
  assert.ok(await win.locator("#nr-doi-pane input").evaluate((el) => document.activeElement === el));
  await shot("05-new-repro-narrow");
  await win.keyboard.press("Escape");
  await win.waitForSelector("#nr-form", { state: "detached" });
  await win.setViewportSize({ width: 1440, height: 900 });
  await win.click("#new");
  await win.waitForSelector("dialog:modal #nr-form");
  await win.click("#nr-cancel");
  await win.waitForSelector("#nr-form", { state: "detached" });
  assert.equal(await win.evaluate(() => location.hash), "");
  await win.click("#new");
  assert.equal(await win.locator("#nr-create").getAttribute("aria-disabled"), "true");
  await win.click("#nr-create", { force: true });
  assert.match(await win.locator("#nr-form .nd-error").innerText(), /DOI|file/i);
  await win.click('[data-nr-tab="file"]');
  await win.fill("#nr-file-pane [name=file]", paperA);
  const folderA = path.join(packagesRoot, "paper-a");
  await win.fill("#nr-form [name=folder]", folderA);
  await win.getByText("No DOI detected", { exact: false }).waitFor();
  await checkNoOverflow("new-repro-1440");
  await shot("05-new-repro-file");

  await Promise.all([win.waitForEvent("load"), win.click("#nr-create")]);
  await win.waitForSelector("#paper-first", { timeout: 60_000 });
  assert.equal(await win.locator("#run-intent-notice").count(), 0);

  // 3. Paper-First header, Extraction stage, paper-scoped sidebar (no repeated title, no mode toggle).
  const sideHtml = await win.locator("#side").innerHTML();
  assert.match(sideHtml, /Home/);
  assert.doesNotMatch(sideHtml, /id="mode-toggle"|data-mode-toggle|role="switch"/i, "No mode toggle in sidebar");
  assert.doesNotMatch(await win.locator("#side #pk").innerText(), /Replication Dynamics/, "Paper-scoped sidebar hides other papers");
  assert.equal(await win.locator("#ext-snapshot").getAttribute("aria-disabled"), "true", "Take snapshot is aria-disabled when 0 targets");
  await checkNoOverflow("paper-dossier-1440");
  await shot("06-paper-dossier");

  // Sticky mini-header appears when scrolling past h1.pf-title.
  await win.evaluate(() => {
    const scroll = document.querySelector("#scroll");
    const spacer = document.createElement("div");
    spacer.style.height = "1200px";
    document.querySelector("#thread")?.append(spacer);
    scroll.scrollTop = 700;
  });
  await win.waitForTimeout(250);
  assert.ok(!(await win.locator("#paper-mini-hd").isHidden()), "Sticky mini-header appears once h1 scrolls out of view");

  // Add Recreation check and open workflow notebook; verify automation options remain available in the workflow.
  await win.evaluate(() => { document.querySelector("#scroll").scrollTop = 0; });
  await win.click('[data-add="recreation"]');
  await win.waitForSelector('[data-work="recreation"]');
  await Promise.all([win.waitForEvent("load"), win.click('[data-work="recreation"]')]);
  await win.waitForSelector("#nb-stages", { timeout: 60_000 });
  await win.waitForSelector("#auto-card input[name=auto-mode]", { state: "attached" });
  assert.equal(await win.locator("#auto-intent-banner").count(), 0);
  assert.equal(await win.locator("#rp-foot").count(), 0, "Legacy #rp-foot Back/Next bar removed");
  assert.equal(await win.locator(".nb-stage").count(), 7, "All 7 workflow stages shown vertically in notebook");
  await checkNoOverflow("workflow-notebook-1440");
  await shot("07-workflow-notebook");

  const usage = win.locator(".model-usage > summary");
  await usage.focus();
  await win.keyboard.press("Enter");
  await win.getByText("No model calls recorded in this package.").waitFor();
  const recEntries = await call("listPackages");
  const recA = recEntries.find((e) => e.paper_path === folderA && e.track === "recreation");
  assert.ok(recA, "Paper A recreation package exists");
  // Write local call records after opening the panel, so only Refresh can pick them up.
  for (const id of ["measured", "missing"]) {
    const dir = path.join(recA.path, "llm-calls", id);
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, "call.json"), JSON.stringify({
      schema_version: "1.3", id, task: "interpretation", template: "default", profile: "test", model: "example-" + id,
      argv: [], prompt: "", output: "", output_format: "codex-json", effort: "high",
      started_at: "2026-12-27T00:00:00Z", duration_ms: 100, exit_code: 0,
    }));
    if (id === "measured") fs.writeFileSync(path.join(dir, "stdout.txt"), JSON.stringify({
      type: "turn.completed", usage: { input_tokens: 21, output_tokens: 7 },
    }));
  }
  const panel = win.locator(".model-usage");
  await panel.getByRole("button", { name: "Refresh" }).click();
  await panel.getByText("28 tokens (21 input, 7 output) across 1 measured call in this package. Counts unavailable for 1 other call.").waitFor();
  await panel.getByText("Calls without token counts").click();
  assert.deepEqual(await panel.locator("li:visible code").allTextContents(), ["missing"]);
  assert.match(await panel.locator("li:visible").innerText(), /interpretation.*example-missing/);
  await panel.getByText("Measured calls", { exact: true }).click();
  assert.match(await panel.locator("li").filter({ hasText: "example-measured" }).innerText(), /28 tokens/);
  await usage.focus();
  await win.keyboard.press("Enter");
  const targets = win.locator("#route button").nth(1);
  await targets.focus();
  await win.keyboard.press("Enter");
  await win.waitForSelector("#rp-llm");
  assert.equal(await targets.getAttribute("aria-current"), "step");
  assert.ok(await targets.evaluate((el) => el === document.activeElement), "Keyboard focus follows a stage redraw");

  // 4. Create second paper and verify Home sidebar lists both papers (activity-sorted).
  await Promise.all([win.waitForEvent("load"), win.click("#back")]);
  await win.waitForSelector(".pk[data-group]", { timeout: 30_000 });
  await win.click("#new");
  await win.click('[data-nr-tab="file"]');
  await win.fill("#nr-file-pane [name=file]", paperB);
  const folderB = path.join(packagesRoot, "paper-b");
  await win.fill("#nr-form [name=folder]", folderB);
  await Promise.all([win.waitForEvent("load"), win.click("#nr-create")]);
  await win.waitForSelector("#paper-first", { timeout: 60_000 });
  await Promise.all([win.waitForEvent("load"), win.click("#back")]);
  await win.waitForSelector(".pk[data-group]", { timeout: 30_000 });
  assert.equal(await win.locator(".pk[data-group]").count(), 2, "Both papers listed in Home sidebar");
  assert.deepEqual(await win.locator(".pk-tags .tag:first-child").allInnerTexts(), ["Not run", "Not run"]);
  const initialOrder = await win.locator(".pk[data-group] b").allInnerTexts();
  // Opening the second paper without mutating it must NOT reorder the sidebar.
  await Promise.all([win.waitForEvent("load"), win.locator(".pk[data-group] .pk-main").nth(1).click()]);
  await win.waitForSelector("#paper-first");
  await Promise.all([win.waitForEvent("load"), win.click("#back")]);
  await win.waitForSelector(".pk[data-group]");
  assert.deepEqual(await win.locator(".pk[data-group] b").allInnerTexts(), initialOrder, "Opening a paper never changes activity order");

  // 5. Pure AI void-badge warning dialog (Cancel aborts, Continue + Don't show again persists, Settings re-enables).
  const provPath = path.join(recA.path, ".reprocrowd", "history", "provenance.json");
  fs.mkdirSync(path.dirname(provPath), { recursive: true });
  const emptyComp = (component) => ({
    component, status: "pure_ai", edited_at: null, reasons: [], changed_files: [], event_ids: [],
  });
  fs.writeFileSync(provPath, JSON.stringify({
    schema_version: "1.0",
    mode: "pure_ai",
    started_at: "2026-12-27T00:00:00Z",
    baseline: null,
    edited_at: null,
    reasons: [],
    components: {
      inputs: emptyComp("inputs"),
      extraction: emptyComp("extraction"),
      code: emptyComp("code"),
      run: emptyComp("run"),
      report: emptyComp("report"),
    },
    can_restore_baseline: false,
    restore_blockers: [],
  }));

  await Promise.all([win.waitForEvent("load"), win.evaluate((id) => { location.hash = `pkg=${encodeURIComponent(id)}`; location.reload(); }, recA.id)]);
  await win.waitForSelector("#nb-stages", { timeout: 60_000 });
  await win.locator("#route button").nth(1).click();
  await win.waitForSelector("#rp-add", { timeout: 30_000 });
  await win.click("#rp-add");
  await win.waitForSelector(".dlg-wide [name=description]");
  await win.fill(".dlg-wide [name=description]", "Guard test target");
  await win.fill(".dlg-wide [name=expected]", "0.87");
  await win.check(".dlg-wide [name=unreferenced]");
  await win.fill(".dlg-wide [name=note]", "Test note");
  await win.click(".dlg-wide button[value=ok]");
  await win.waitForSelector(".dlg-pure-ai-warn", { timeout: 10_000 });
  await shot("08-pure-ai-warning");
  // Cancel aborts mutation.
  await win.click('.dlg-pure-ai-warn button[value="cancel"]');
  await win.waitForSelector(".dlg-pure-ai-warn", { state: "detached" });
  const afterCancel = await win.evaluate(async () => (await window.reprocrowd.call("pkg", ["GET", "/targets"])).ok.data);
  assert.equal(afterCancel.length, 0, "Cancelling Pure AI warning aborts mutation");

  // Trigger again, tick "Don't show this warning again", click Continue.
  await win.click(".dlg-wide button[value=ok]");
  await win.waitForSelector(".dlg-pure-ai-warn", { timeout: 10_000 });
  await win.check('.dlg-pure-ai-warn [name="dontShowAgain"]');
  await win.click('.dlg-pure-ai-warn button[value="ok"]');
  await win.waitForSelector(".dlg-wide", { state: "detached", timeout: 10_000 });
  await win.waitForTimeout(300);
  const savedCfg = JSON.parse(fs.readFileSync(settingsPath, "utf8"));
  assert.equal(savedCfg.warnVoidPureAi, false, "Don't show again persists warnVoidPureAi: false");
  const afterAdd = await win.evaluate(async () => (await window.reprocrowd.call("pkg", ["GET", "/targets"])).ok.data);
  assert.equal(afterAdd.length, 1, "Target saved after confirming Pure AI warning");

  // Subsequent edit skips the warning dialog because warnVoidPureAi is false.
  await win.click("#rp-add");
  await win.waitForSelector(".dlg-wide [name=description]");
  await win.fill(".dlg-wide [name=description]", "Second target skips warning");
  await win.fill(".dlg-wide [name=expected]", "0.91");
  await win.check(".dlg-wide [name=unreferenced]");
  await win.fill(".dlg-wide [name=note]", "Second test note");
  await win.click(".dlg-wide button[value=ok]");
  await win.waitForSelector(".dlg-wide", { state: "detached", timeout: 10_000 });
  assert.equal(await win.locator(".dlg-pure-ai-warn").count(), 0, "Subsequent edit skips warning when disabled");

  // Open Settings -> Packages and verify the checkbox reflects false and can re-enable it.
  await win.click("#settings-btn");
  await win.click("#menu-settings");
  await win.waitForSelector('.dlg-settings [name="warnVoidPureAi"]', { timeout: 15_000 });
  assert.equal(await win.locator('.dlg-settings [name="warnVoidPureAi"]').isChecked(), false);
  await win.check('.dlg-settings [name="warnVoidPureAi"]');
  await win.click('.dlg-settings button[value="save"]');
  await win.waitForSelector(".dlg-settings", { state: "detached" });
  assert.equal(JSON.parse(fs.readFileSync(settingsPath, "utf8")).warnVoidPureAi, true, "Settings re-enables warnVoidPureAi");

  assert.deepEqual(errors, [], `Unexpected page errors: ${errors.join("; ")}`);
  console.log("ui-redesign Playwright test passed.");
} catch (e) {
  await shot("failure").catch(() => {});
  console.error(e);
  console.error("page errors:", errors);
  process.exitCode = 1;
} finally {
  await app?.close();
  if (!process.exitCode) fs.rmSync(userData, { recursive: true, force: true });
}
