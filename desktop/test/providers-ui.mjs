// Built app, isolated settings and fake provider discovery. No model or study code runs.
import { _electron as electron } from "playwright-core";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { parse } from "smol-toml";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../", import.meta.url));
const temp = fs.mkdtempSync(path.join(os.tmpdir(), "provider-ui-"));
const env = { ...process.env, PATH: temp + path.delimiter + process.env.PATH,
  REPROCROWD_USER_DATA: temp, REPROCROWD_MULTI_INSTANCE: "1", REPROCROWD_HIDDEN: "1", REPROCROWD_UPDATES: "off" };
delete env.ELECTRON_RUN_AS_NODE;
fs.writeFileSync(path.join(temp, "settings.json"), JSON.stringify({ packagesRoot: path.join(temp, "papers"), checkUpdates: false }));
const settings = () => fs.readFileSync(path.join(temp, "backend.toml"), "utf8");
for (const [cli, output] of Object.entries({
  claude: '{"loggedIn":true}', codex: "Logged in", agy: "gemini-4-neon-high", opencode: "vendor/model", t3code: "other/hidden",
})) {
  const win = process.platform === "win32";
  fs.writeFileSync(path.join(temp, cli + (win ? ".cmd" : "")), win ? `@echo ${output}\r\n` : `#!/bin/sh\necho '${output}'\n`, { mode: 0o755 });
}

const app = await electron.launch({ args: [root], env });
const win = await app.firstWindow();
const errors = [];
win.on("pageerror", (e) => errors.push(e.message));
const shot = (name) => win.screenshot({ path: path.join(root, "test-output", name + ".png") });
const saveTasks = async () => {
  await win.click(".provider-options .primary");
  await win.waitForSelector(".provider-options", { state: "hidden" });
  await win.reload();
};
const provider = (task, field) => `[data-task="${task}"] [name="${field}"]`;
try {
  await win.setViewportSize({ width: 1200, height: 840 });
  await win.click("#llm-btn", { timeout: 90000 });
  await win.waitForSelector(".provider-card");
  assert.equal(await win.locator(".provider-card").count(), 4);
  assert.equal(await win.locator(".provider-card input:checked").getAttribute("value"), "claude-opus");
  assert.equal(await win.locator(".provider-setup").isVisible(), false);
  await shot("providers");
  await win.check('.provider-card [value="opencode"]');
  assert.deepEqual(await win.locator(".provider-setup option").allTextContents(), ["Choose a model", "vendor/model"]);
  await win.check('.provider-card [value="codex"]');
  await win.click('.dlg-llm [value="save"]');
  await win.waitForSelector(".dlg-llm", { state: "detached" });
  const global = settings();
  assert.equal(parse(global).llm.default_profile, "codex");
  assert.equal(parse(global).agent.default_profile, "codex");
  await win.evaluate(async () => {
    const example = (await window.reprocrowd.call("listExamples", [])).ok[0];
    const pkg = (await window.reprocrowd.call("openExample", [example.id])).ok;
    location.hash = new URLSearchParams({ pkg }).toString();
    location.reload();
  });
  await win.click(".provider-bar button");
  await win.selectOption(provider("extraction", "provider"), "claude-opus");
  await win.selectOption(provider("extraction", "effort"), "medium");
  await win.selectOption(provider("interpretation", "provider"), "opencode");
  await win.fill(provider("interpretation", "model"), "vendor/model");
  await shot("providers-advanced");
  await saveTasks();
  await win.click(".provider-bar button");
  assert.equal(await win.inputValue(provider("extraction", "effort")), "medium");
  assert.equal(await win.inputValue(provider("interpretation", "model")), "vendor/model");
  // Kept in the reproduction by the backend, not in the window's own state. The task left alone has the default.
  const id = await win.evaluate(() => new URLSearchParams(location.hash.slice(1)).get("pkg"));
  const settingsOf = async () => (await win.evaluate(async (id) => (await window.reprocrowd.call("aiSettings", [id])).ok, id)).tasks;
  const saved = await settingsOf();
  assert.deepEqual([saved.coding.choice.profile, saved.interpretation.choice.model, saved.extraction.choice.effort], ["codex", "vendor/model", "medium"]);
  const state = await win.evaluate(async (id) => (await window.reprocrowd.call("package", [id, "loadState"])).ok, id);
  assert.equal(state?.providers, undefined);
  assert.equal(settings(), global);
  // One preview through the real backend checks the operation-specific template and effort.
  await win.selectOption(provider("coding", "provider"), "claude-opus");
  await win.selectOption(provider("coding", "effort"), "medium");
  await win.fill(provider("coding", "model"), "preview-model");
  await win.click(".provider-options .primary");
  await win.waitForSelector(".provider-options", { state: "hidden" });
  await win.click("#route [data-stage-id=stage-4]");
  await win.click("#rp-prompt");
  const preview = await win.locator("dialog .kv").innerText({ timeout: 5000 });
  assert.match(preview, /model preview-model · effort medium/);
  assert.match(preview, /stream-json/);
  await win.click("dialog button.primary");
  await win.click(".provider-bar button");
  await win.click(".provider-options .reset");
  await saveTasks();
  await win.click(".provider-bar button");
  assert.equal(await win.inputValue(provider("extraction", "effort")), "high");
  assert.deepEqual(Object.values(await settingsOf()).map((t) => t.choice.profile), Array(4).fill("codex"));
  assert.equal(settings(), global);
  assert.deepEqual(errors, []);
  console.log("Default provider, scoped overrides, reopening and reset passed.");
} catch (error) {
  console.error((await win.locator("body").innerText()).slice(0, 1300));
  throw error;
} finally {
  await app.close();
  fs.rmSync(temp, { recursive: true, force: true });
}
