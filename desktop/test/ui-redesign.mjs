// Offline Electron verification for the editorial UI redesign:
//   1. Home News layout (light + dark, responsive 1440x900 / 1024x768 / 760x700 drawer closed & open, zero overflow)
//   2. New reproduction dialog with source, folder and aria-disabled Create gate
//   3. Paper-First header + sticky mini-header + explicit Extraction stage
//   4. Paper-scoped sidebar (no repeated title, no other packages, no mode toggle) & real-activity home sorting
//   5. Full AI void-badge warning before a form opens (Cancel opens nothing, Continue + Don't show again persists
//      warnVoidPureAi: false, a later edit skips it, Settings -> Packages re-enables it)
//   6. Workflow page: forms open in the page and survive redraws, stages fold, the outline follows the page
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

const userData = fs.realpathSync.native(fs.mkdtempSync(path.join(os.tmpdir(), "rc-ui-redesign-")));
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
  // Setup lists what is there and what is missing, and unfolds by itself while the AI isn't ready.
  await win.waitForFunction(() => /^(Ready|\d \/ 4)$/.test(document.querySelector("#setup-badge")?.textContent ?? ""), undefined, { timeout: 60_000 });
  assert.equal(await win.locator("#setup-list .setup-row").count(), 4);
  assert.equal(await win.locator("#setup-list [data-setup-act]").count(), 3);
  if (await win.locator("#home-setup").getAttribute("open") === null) await win.click("#home-setup summary");
  assert.ok(await win.locator("#setup-list").isVisible());
  assert.ok(await win.evaluate(() => { const s = document.querySelector("#scroll"); return s.scrollHeight <= s.clientHeight; }), "Only the news scrolls on Home");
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
  assert.doesNotMatch(await win.locator(".paper-home").innerText(), /snapshot/i);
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
  // A check opens in place: the paper stays on the page, with the stages below the check's heading.
  await win.evaluate(() => { window.samePage = true; });
  await win.click('[data-work="recreation"]');
  await win.waitForSelector("#recreation-stage-6", { timeout: 60_000 });
  assert.ok(await win.evaluate(() => window.samePage), "Opening a check loads no other page");
  assert.ok(await win.locator("#paper-first .pf-title").count(), "The paper's header stays");
  assert.equal(await win.locator('[data-work="recreation"]').innerText(), "Close");
  await win.waitForSelector("#route [data-stage-id=recreation-stage-6]");
  assert.equal(await win.locator("#route li.sub").count(), 7, "Its stages are listed under it in the sidebar");
  // How the check runs is asked once, on top of the page, before any stage.
  await win.waitForSelector(".nb-auto [data-run-mode=full]");
  assert.equal(await win.locator(".nb-auto [data-run-mode]").count(), 2, "Full AI and Step by step are the two choices");
  assert.ok(await win.evaluate(() => document.querySelector(".nb-auto").getBoundingClientRect().top < document.querySelector(".nb-stages").getBoundingClientRect().top));
  assert.equal(await win.locator("#auto-intent-banner").count(), 0);
  assert.equal(await win.locator("#rp-foot").count(), 0, "Legacy #rp-foot Back/Next bar removed");
  assert.equal(await win.locator(".nb-stage").count(), 7, "All 7 workflow stages shown vertically in notebook");
  await checkNoOverflow("workflow-notebook-1440");
  await shot("07-workflow-notebook");
  // The extraction opens beside it; closing one leaves the other.
  await win.click("#ext-open");
  await win.waitForSelector("#extraction-stage-1", { timeout: 60_000 });
  assert.equal(await win.locator(".nb-stage").count(), 9);
  assert.deepEqual(await win.evaluate(() => [...document.querySelectorAll(".ph-place, .nb-stage, .ph-part[id]")].map((e) => e.id).filter((id, i, all) => all.indexOf(id) !== i)), [], "Places have ids of their own");
  await win.click("#ext-open");
  assert.equal(await win.locator("#extraction-stage-1").isVisible(), false);
  assert.ok(await win.locator("#recreation-stage-0").isVisible());
  assert.equal(await win.locator("#route li.sub").count(), 7);

  const usage = win.locator(".wf:has(#recreation-stage-0) .model-usage > summary");
  await usage.focus();
  await win.keyboard.press("Enter");
  await win.getByText("No model calls recorded in this package.").waitFor();
  const recEntries = await call("listPackages");
  const recA = recEntries.find((e) => e.paper_path === folderA && e.track === "recreation");
  assert.ok(recA, "Paper A recreation package exists");
  // Records of calls written while the panel is open show by themselves.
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
  const panel = win.locator(".wf:has(#recreation-stage-0) .model-usage");
  await panel.getByText("28 tokens (21 input, 7 output) across 1 measured call in this package. Counts unavailable for 1 other call.").waitFor();
  await panel.getByText("Calls without token counts").click();
  assert.deepEqual(await panel.locator("li:visible code").allTextContents(), ["missing"]);
  assert.match(await panel.locator("li:visible").innerText(), /interpretation.*example-missing/);
  await panel.getByText("Measured calls", { exact: true }).click();
  assert.match(await panel.locator("li").filter({ hasText: "example-measured" }).innerText(), /28 tokens/);
  await usage.focus();
  await win.keyboard.press("Enter");
  const stage = win.locator("#route [data-stage-id=recreation-stage-1]");
  await stage.focus();
  await win.keyboard.press("Enter");
  await win.waitForSelector("#recreation-stage-1.is-open");
  assert.equal(await stage.getAttribute("aria-current"), "step");
  assert.ok(await stage.evaluate((el) => el === document.activeElement), "Keyboard focus follows a stage redraw");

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
  const extA = recEntries.find((e) => e.paper_path === folderA && !e.track);
  const provPath = path.join(extA.path, ".reprocrowd", "history", "provenance.json");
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
  // A check's own address leads to its paper, with the check open.
  await win.waitForSelector("#recreation-stage-6", { timeout: 60_000 });
  assert.ok((await win.evaluate(() => location.hash)).startsWith("#paper="));
  // The check has no targets of its own: its stage leads to the paper's extraction, further up the same page.
  await win.click("#route [data-stage-id=recreation-stage-1]");
  await win.locator("#recreation-stage-1-body").getByText("no targets yet").waitFor();
  await shot("08-shared-targets");
  await win.click("#rp-open-extraction");
  await win.waitForSelector("#extraction-stage-1", { timeout: 60_000 });
  const targets = () => win.evaluate(async (id) => (await window.reprocrowd.call("package", [id, "pkg", "GET", "/targets"])).ok.data, extA.id);
  await win.waitForSelector("#targets-add", { timeout: 30_000 });
  // The warning comes before the form, not after it has been filled in; Cancel leaves the form closed.
  await win.click("#targets-add");
  await win.waitForSelector("dialog.dlg-pure-ai-warn:modal", { timeout: 10_000 });
  assert.equal(await win.locator("dialog [name=description]").count(), 0, "No form behind the warning");
  await shot("08-pure-ai-warning");
  await win.click('.dlg-pure-ai-warn button[value="cancel"]');
  await win.waitForSelector(".dlg-pure-ai-warn", { state: "detached" });
  await win.waitForTimeout(300);
  assert.equal(await win.locator("dialog [name=description]").count(), 0, "Cancelling the warning opens no form");
  assert.equal((await targets()).length, 0);

  // Again, with "Don't show this warning again" and Continue: the form opens in the page, below its button.
  await win.click("#targets-add");
  await win.waitForSelector(".dlg-pure-ai-warn", { timeout: 10_000 });
  await win.check('.dlg-pure-ai-warn [name="dontShowAgain"]');
  await win.click('.dlg-pure-ai-warn button[value="ok"]');
  const form = win.locator("#extraction-stage-1 dialog.inline-panel");
  const fill = async (description, expected) => {
    await form.locator("[name=description]").fill(description);
    await form.locator("[name=expected]").fill(expected);
    await form.locator("[name=unreferenced]").check();
    await form.locator("[name=note]").fill("Test note");
  };
  await form.locator("[name=description]").waitFor();
  assert.equal(await win.locator("dialog:modal").count(), 0, "The form is not a pop-up");
  assert.ok((await form.boundingBox()).y >= (await win.locator("#targets-add").boundingBox()).y, "The form opens below its button");
  await fill("Guard test target", "0.87");
  await shot("09-inline-form");
  await form.locator("button[value=ok]").click();
  await form.waitFor({ state: "detached", timeout: 10_000 });
  await win.waitForTimeout(300);
  const savedCfg = JSON.parse(fs.readFileSync(settingsPath, "utf8"));
  assert.equal(savedCfg.warnVoidPureAi, false, "Don't show again persists warnVoidPureAi: false");
  assert.equal((await targets()).length, 1, "Target saved after confirming the warning");
  // The new target is one line, which unfolds and folds.
  const line = win.locator("#extraction-stage-1 .li-open").first();
  await line.click();
  await win.waitForSelector("#extraction-stage-1 .li-more");
  await win.locator("#extraction-stage-1 .li-open").first().click();
  await win.waitForSelector("#extraction-stage-1 .li-more", { state: "detached" });

  // A second edit skips the warning. What is typed survives a redraw of the page and folding another stage.
  await win.click("#targets-add");
  await form.locator("[name=description]").waitFor();
  assert.equal(await win.locator(".dlg-pure-ai-warn").count(), 0, "Later edits skip the warning when disabled");
  await fill("Second target skips warning", "0.91");
  await win.click("#extraction-stage-0 [data-toggle]");
  await win.waitForTimeout(400);
  assert.equal(await win.locator("#extraction-stage-0-body").isVisible(), false, "A stage folds");
  assert.equal(await form.locator("[name=description]").inputValue(), "Second target skips warning");
  await form.locator("button[value=ok]").click();
  await form.waitFor({ state: "detached", timeout: 10_000 });
  assert.equal((await targets()).length, 2);

  // A press beside the controls of a stage is not an error.
  await win.evaluate(() => document.querySelector("#recreation-stage-1 .nb-stage-body").click());
  assert.deepEqual(errors, []);

  // What a control asked for opens below it, also when something else was pressed while it was loading.
  await win.click("#targets-llm:enabled");
  await form.locator(".tree-box input").first().waitFor();
  await win.evaluate(() => {
    document.querySelector("#extraction-stage-1 dialog .show-prompt").click();
    document.body.click();
  });
  const answer = win.locator("dialog").filter({ hasText: "Nothing has been run" }).last();
  await answer.waitFor({ timeout: 30_000 });
  assert.equal(await win.locator("dialog:modal").count(), 0, "The answer is not a pop-up");
  assert.equal(await win.locator("#extraction-stage-1 dialog dialog").count(), 1, "It opens inside the form it was asked from");
  await answer.getByRole("button", { name: "Close" }).click();
  await form.first().locator("button[value=cancel]").first().click();
  await form.waitFor({ state: "detached" });

  // The outline goes to a stage on the same page, and follows the page when it is scrolled.
  await win.evaluate(() => { window.samePage = true; });
  await win.click("#route [data-stage-id=recreation-stage-3]");
  await win.waitForSelector("#route [data-stage-id=recreation-stage-3].on");
  assert.ok(await win.evaluate(() => window.samePage));
  assert.ok(await win.locator("#recreation-stage-1-body").isVisible(), "The other stages stay on the page");
  await win.waitForTimeout(700);
  await win.evaluate(() => { const s = document.querySelector("#scroll"); s.dispatchEvent(new WheelEvent("wheel")); s.scrollTop = 0; });
  await win.waitForSelector("#route [data-stage-id=section-materials].on");

  // Closing a check keeps what is typed in it; leaving the paper and coming back finds it open again.
  await win.click("#targets-add");
  await form.locator("[name=description]").fill("Typed before closing");
  await win.click('#ext-open');
  assert.equal(await win.locator("#extraction-stage-1").isVisible(), false);
  assert.equal(await win.locator("#route li.sub").count(), 7);
  await win.click('[data-work="recreation"]');
  assert.equal(await win.locator("#recreation-stage-1").isVisible(), false);
  assert.equal(await win.locator("#route li.sub").count(), 0);
  await win.click('[data-work="recreation"]');
  await win.locator("#recreation-stage-1").waitFor();
  await win.click('#ext-open');
  assert.equal(await form.locator("[name=description]").inputValue(), "Typed before closing");
  await form.locator("button[value=cancel]").click();
  await Promise.all([win.waitForEvent("load"), win.click("#back")]);
  await win.waitForSelector(".pk[data-group]");
  await Promise.all([win.waitForEvent("load"), win.locator(".pk-main", { hasText: await win.evaluate((k) => document.querySelector(`[data-group="${CSS.escape(k)}"] b`).textContent, folderA) }).first().click()]);
  await win.waitForSelector("#recreation-stage-6", { timeout: 60_000 });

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
