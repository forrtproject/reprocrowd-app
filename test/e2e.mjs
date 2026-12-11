// End-to-end check of the built app (npm run build first): library, a new reproduction from a DOI (real OpenAlex
// lookup), every workflow step, and the Zenodo deposit (draft, then publish) against a fake Zenodo server in this
// process. The package is brought to "ran successfully" through the backend API, with the fixtures and the fake
// LLM of backend/tests. Screenshots go to test-output/.
//
//   node test/e2e.mjs
import { _electron as electron } from "playwright-core";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const APP = path.resolve(HERE, "..");
const CLI_TESTS = path.join(APP, "backend/tests");
const OUT = path.join(APP, "test-output");
const DOI = "10.1371/journal.pbio.1002106";
fs.mkdirSync(OUT, { recursive: true });

// ---------- a fake Zenodo ----------
const zenodo = { depositions: new Map(), files: new Map(), requests: [] };
const fake = http.createServer(async (req, res) => {
  const chunks = [];
  for await (const c of req) chunks.push(c);
  const body = Buffer.concat(chunks);
  const url = new URL(req.url, "http://x");
  const base = `http://127.0.0.1:${fake.address().port}`;
  zenodo.requests.push({ method: req.method, path: url.pathname, auth: req.headers.authorization });
  const send = (status, json) => {
    res.writeHead(status, { "content-type": "application/json" });
    res.end(json === undefined ? "" : JSON.stringify(json));
  };
  const authed = req.headers.authorization === "Bearer test-token";
  if (req.method === "GET" && url.pathname === "/api/records") return send(200, { hits: { hits: [] } });
  // ---------- and a fake GitHub release, for the update check (REPROCROWD_UPDATE_SERVER) ----------
  if (req.method === "GET" && url.pathname === "/releases/latest") return send(200, { tag_name: "v99.0.0", html_url: `${base}/releases/tag/v99.0.0` });
  if (url.pathname.startsWith("/api/deposit") || url.pathname.startsWith("/api/files")) {
    if (!authed) return send(401, { message: "The server could not verify that you are authorized" });
  }
  if (req.method === "GET" && url.pathname === "/api/deposit/depositions") return send(200, []);
  if (req.method === "POST" && url.pathname === "/api/deposit/depositions") {
    const id = 1000 + zenodo.depositions.size;
    const md = JSON.parse(body.toString()).metadata;
    const dep = { id, submitted: false, state: "unsubmitted", metadata: { ...md, prereserve_doi: { doi: `10.5072/zenodo.${id}`, recid: id } },
                  links: { bucket: `${base}/api/files/b${id}`, html: `${base}/deposit/${id}` } };
    zenodo.depositions.set(id, dep);
    return send(201, dep);
  }
  let m;
  if (req.method === "PUT" && (m = url.pathname.match(/^\/api\/files\/b(\d+)\/(.+)$/))) {
    zenodo.files.set(Number(m[1]), { name: decodeURIComponent(m[2]), bytes: body.length, head: body.subarray(0, 2).toString() });
    return send(201, { key: m[2], size: body.length });
  }
  if ((m = url.pathname.match(/^\/api\/deposit\/depositions\/(\d+)(\/actions\/publish)?$/))) {
    const dep = zenodo.depositions.get(Number(m[1]));
    if (!dep) return send(404, { message: "not found" });
    if (req.method === "GET") return send(200, dep);
    if (req.method === "DELETE") return zenodo.depositions.delete(dep.id), send(204);
    if (req.method === "POST" && m[2]) {
      Object.assign(dep, { submitted: true, state: "done", doi: `10.5072/zenodo.${dep.id}` });
      dep.links.record_html = `${base}/records/${dep.id}`;
      return send(202, dep);
    }
  }
  send(404, { message: `no route ${req.method} ${url.pathname}` });
});
await new Promise((r) => fake.listen(0, "127.0.0.1", r));
const ZURL = `http://127.0.0.1:${fake.address().port}`;

// ---------- the app, with its own data folder ----------
const userData = fs.mkdtempSync(path.join(os.tmpdir(), "rc-e2e-"));
const packagesRoot = path.join(userData, "packages");
// The fake LLM and agent need only the standard library: any Python will do.
const bundled = path.join(APP, "build/backend/python/bin/python3");
const py = fs.existsSync(bundled) ? bundled : "python3";
fs.writeFileSync(path.join(userData, "backend.toml"), `
[zenodo]
url = "${ZURL}"
sandbox_url = "${ZURL}"

[llm]
default_profile = "fake"

[llm.profiles.fake]
argv = ["${py}", "${path.join(CLI_TESTS, "fake_llm.py")}", "ok"]
model = "fake-1"

[agent]
default_profile = "fake"

[agent.profiles.fake]
argv = ["${py}", "${path.join(CLI_TESTS, "fake_agent.py")}", "ok", "--tools", "{tools}"]
model = "fake-agent-1"

[agent.profiles.steady]
argv = ["${py}", "${path.join(CLI_TESTS, "fake_agent.py")}", "steady", "--tools", "{tools}"]
model = "fake-agent-1"

[agent.profiles.slow]
argv = ["${py}", "${path.join(CLI_TESTS, "fake_agent.py")}", "slow", "--tools", "{tools}"]
model = "fake-agent-1"

[agent.profiles.limit]
argv = ["${py}", "${path.join(CLI_TESTS, "fake_agent.py")}", "limit", "--tools", "{tools}"]
model = "fake-agent-1"
usage_limit = [${String.raw`'usage limit reached\|(?P<epoch>\d{9,11})', 'usage limit reached'`}]
`);
// The limit agent reports the usage limit while this file exists, with a reset far away (it never resumes on its own).
const LIMIT_FILE = path.join(userData, "usage-limit-now");
fs.writeFileSync(path.join(userData, "settings.json"), JSON.stringify({ packagesRoot, checkUpdates: false, zenodo: { sandbox: true, creator: { name: "Doe, Jane", orcid: "0000-0002-1825-0097", affiliation: "" } } }));

const env = Object.fromEntries(Object.entries(process.env).filter(([k]) => k !== "ELECTRON_RUN_AS_NODE"));
// APP_EXECUTABLE: check a packaged build instead (e.g. dist/linux-unpacked/reprocrowd-app).
const exe = process.env.APP_EXECUTABLE;
const app = await electron.launch({
  ...(exe ? { executablePath: path.resolve(exe), args: [] } : { args: [APP] }),
  env: { ...env, REPROCROWD_USER_DATA: userData, REPROCROWD_MULTI_INSTANCE: "1", REPROCROWD_UPDATE_SERVER: ZURL, FAKE_LIMIT_FILE: LIMIT_FILE, FAKE_RESET: String(Math.floor(Date.now() / 1000) + 6 * 3600) },
});
let win = await app.firstWindow();
const errors = [];
const watch = (w) => {
  w.on("pageerror", (e) => errors.push(e.message));
  // The report preview is a sandboxed frame without scripts: its own scripts being blocked is expected.
  const expected = /Failed to load resource|about:srcdoc|inline event handler/;
  w.on("console", (m) => m.type() === "error" && !expected.test(m.text()) && errors.push(m.text()));
};
watch(win);
await win.setViewportSize({ width: 1440, height: 900 });
const shot = (name) => win.screenshot({ path: path.join(OUT, `${name}.png`) });
const call = (method, ...args) =>
  win.evaluate(async ([m, a]) => {
    const r = await window.reprocrowd.call(m, a);
    if (r.err !== undefined) throw new Error(`${m}: ${r.err} ${JSON.stringify(r.problem ?? {})}`);
    return r.ok;
  }, [method, args]);
const step = (msg) => console.log(`• ${msg}`);
/** Poll until fn() is true (the backend has caught up), or fail saying what was waited for. */
const until = async (what, fn, tries = 100) => {
  for (let i = 0; i < tries; i++) {
    if (await fn()) return;
    await new Promise((r) => setTimeout(r, 100));
  }
  assert.fail(`timed out waiting for ${what}`);
};
/** Hover `source` and wait for `target` to light up. The cards are positioned in a requestAnimationFrame, so a
 *  layout pass can move one out from under the cursor and clear the highlight again: re-hover on every try. */
const lights = (source, target, what) =>
  until(what, async () => {
    await win.locator(source).hover().catch(() => false);
    return win.locator(target).evaluate((e) => e.classList.contains("hot")).catch(() => false);
  }, 30);

try {
  step("library");
  await win.waitForSelector(".lib-list h2", { timeout: 180_000 });
  await call("setZenodoToken", "sandbox", "test-token");
  assert.equal((await call("verifyZenodoToken", true)).ok, true);
  await win.reload();
  await win.waitForSelector(".lib-list h2");
  assert.ok(await win.locator("#setup-note").isHidden(), "name and token are set");
  await shot("01-library-empty");

  step("new reproduction: a paper without JATS XML is refused");
  await win.click("#new-btn");
  await win.fill(".dlg-new [name=doi]", "10.1038/nature14539");
  await win.click("#nd-lookup");
  await win.waitForSelector("#nd-jats .refusal", { timeout: 60_000 });
  assert.match(await win.locator("#nd-jats").innerText(), /Only articles with JATS XML/);
  assert.ok(await win.locator("#nd-create").isDisabled());
  await shot("02a-refused");

  step("new reproduction: DOI lookup, JATS available");
  await win.fill(".dlg-new [name=doi]", `https://doi.org/${DOI}`);
  await win.click("#nd-lookup");
  await win.waitForSelector("#nd-jats .ok", { timeout: 60_000 });
  assert.match(await win.locator("#nd-work b").innerText(), /p-hacking/i);
  assert.match(await win.locator("#nd-jats").innerText(), /PMC4359000/);
  assert.equal(await win.inputValue(".dlg-new [name=folder]"), path.join(packagesRoot, "10-1371-journal-pbio-1002106"));
  await shot("02-new-dialog");
  // Create downloads the JATS XML from Europe PMC, which alone can take 30 s; the app allows it 300 s (ensureJats).
  await Promise.all([win.waitForEvent("load", { timeout: 300_000 }), win.click("#nd-create:not([disabled])")]);
  await win.waitForSelector("#route button", { timeout: 120_000 });
  await win.waitForFunction(() => document.querySelector("#paper-title")?.textContent?.match(/p-hacking/i));
  const pkgId = new URLSearchParams((await win.evaluate(() => location.hash)).slice(1)).get("pkg");
  assert.ok(pkgId);

  step("the package has the JATS text; set it up to a successful run (backend API)");
  const P = (sub, method = "GET", body) => call("pkg", method, sub, body);
  const folder = (await call("info")).folder;
  const { jats } = await call("connect");
  const fts = (await P("/fulltexts")).data;
  assert.deepEqual(fts.map((f) => f.reprocrowd.flavor), ["jats"], "only the JATS XML, no PDF");
  const doc = (await P(`/extractions/${jats}`)).data;
  // Three sentences with numbers, from sections far apart, so the cards spread over the text.
  const sents = doc.sections.flatMap((sec) => sec.paragraphs.flatMap((pa) => pa.sentences.filter((x) => /\d/.test(x.text)).map((x) => x.id)));
  assert.ok(sents.length > 10, "the parsed JATS has sentences with numbers");
  const picks = [sents[Math.floor(sents.length * 0.2)], sents[Math.floor(sents.length * 0.5)], sents[Math.floor(sents.length * 0.8)]];
  const targets = [{ type: "number", description: "t", expected: 2.31, decimals: 2 }, { type: "categorical", description: "significant?", expected: "yes" },
                   { type: "table", description: "descriptives", expected: [["Group", "M"], ["A", "512.4"]] }];
  for (const [i, t] of targets.entries()) await P("/targets", "POST", { ...t, refs: [{ extraction: jats, id: picks[i] }] });
  await P("/targets", "POST", { type: "number", description: "a result without a passage", expected: 1, unreferenced: true, note: "from the supplement", refs: [] });
  await P("/actions", "POST", { kind: "analysis", summary: "everything", refs: [{ extraction: jats, id: picks[1] }], produces: ["T001", "T002", "T003"] });
  await P("/script", "PUT", { template: "python" });
  fs.writeFileSync(path.join(folder, "analysis.py"), `import json, os
os.makedirs("outputs", exist_ok=True)
json.dump({"results": [{"id": "T001", "value": 2.3149}, {"id": "T002", "value": "Yes"}, {"id": "T003", "table": [["A", 512.38]]}, {"id": "T004", "value": 1}]}, open("outputs/results.json", "w"))
`);
  const job = (await P("/jobs", "POST", { type: "run" })).data;
  for (let i = 0; i < 120; i++) {
    const j = (await P(`/jobs/${job.id}`)).data;
    if (j.status !== "running" && j.status !== "queued") {
      assert.equal(j.status, "succeeded", JSON.stringify(j));
      break;
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  await win.reload();
  await win.waitForSelector("#route button");

  step("every step renders, and there is no PDF pane");
  const steps = await win.locator("#route button").count();
  assert.equal(steps, 4);
  assert.deepEqual(await win.locator("#route button").allInnerTexts(), ["1. Paper", "2. Inputs", "3. Claims", "4. Report & deposit"]);
  assert.doesNotMatch(await win.locator("#route").innerText(), /Analysis plan/);
  assert.equal(await win.locator("#pdf, #pdf-pane, #sources-btn").count(), 0);
  for (let k = 0; k < steps; k++) {
    await win.locator("#route button").nth(k).click();
    await win.waitForFunction((n) => document.querySelectorAll("#route button")[n]?.classList.contains("on"), k);
    await win.waitForTimeout(800);
    await shot(`03-step-${k + 1}`);
  }

  step("paper: step 1 shows the extracted text, with sentence ids on request");
  await win.locator("#route button").nth(0).click();
  await win.waitForSelector(".tx-paper article.reader .sent[data-hid]");
  assert.match(await win.locator(".tx-paper").innerText(), /p-hacking/i);
  assert.equal(await win.locator(".tx-paper.tx-ids").count(), 0);
  await win.click("#tx-ids");
  await win.waitForSelector(".tx-paper.tx-ids");
  await shot("03a-paper-text");

  step("targets: the reader with the cards aligned (the targets table of step 3)");
  await win.locator("#route button").nth(2).click();
  await win.waitForSelector("#cl-targets");
  await win.click("#cl-targets");
  await win.waitForSelector(".al-cards .al-card");
  assert.equal(await win.locator(".al-cards .al-card").count(), 3);
  assert.equal(await win.locator(".al-unlinked .al-card").count(), 1, "T004 has no passage");
  // Each card is level with its passage, or below the card above it; never above its passage.
  const geo = await win.evaluate(() =>
    [...document.querySelectorAll(".al-cards .al-card")].map((c) => {
      const ref = document.querySelectorAll(".al-text .sent.ref");
      return { id: c.dataset.id, top: c.getBoundingClientRect().top };
    }),
  );
  const anchors = await win.evaluate((ids) => ids.map((id) => document.querySelector(`.al-text [data-hid="${CSS.escape(id)}"]`).getBoundingClientRect().top), picks);
  for (const [i, g] of geo.sort((a, b) => a.id.localeCompare(b.id)).entries()) assert.ok(g.top >= anchors[i] - 1 && g.top < anchors[i] + 200, `${g.id} at ${g.top}, its passage at ${anchors[i]}`);
  assert.equal(await win.locator(".al-lines path").count(), 3);
  await lights(`.al-cards .al-card[data-id="T002"]`, `.al-text [data-hid="${picks[1]}"]`, "hovering a card to light up its passage");
  await win.locator(`.al-cards .al-card[data-id="T002"]`).scrollIntoViewIfNeeded();
  await shot("04a-targets-reader");

  step("targets: mark a sentence and add a target from it");
  const free = sents.find((id) => !picks.includes(id));
  await win.locator(`.al-text .sent[data-hid="${free}"]`).scrollIntoViewIfNeeded();
  await win.locator(`.al-text .sent[data-hid="${free}"]`).click();
  await win.waitForSelector(".al-bar:not([hidden])");
  await shot("04b-marked");
  await win.click(".al-bar [data-act=add]");
  await win.waitForSelector(".dlg-wide [name=quote]");
  await win.waitForFunction(() => document.querySelector(".dlg-wide [name=quote]")?.value.length > 0);
  await win.fill(".dlg-wide [name=description]", "a result marked in the reader");
  await win.fill(".dlg-wide [name=expected]", "3");
  await win.click(".dlg-wide button[value=ok]");
  await win.waitForFunction(() => document.querySelectorAll(".al-cards .al-card").length === 4);
  const added = (await P("/targets")).data.find((x) => x.item.description === "a result marked in the reader").item;
  assert.deepEqual(added.refs, [{ extraction: jats, id: free }]);
  assert.ok(await win.locator(".al-bar").isHidden(), "the marks are cleared once used");

  step("targets: edit a card, and the table view");
  await win.click(`.al-card[data-id="${added.id}"] [data-act=edit]`);
  await win.waitForSelector(".dlg-edit textarea[data-f=description]");
  await win.fill(".dlg-edit textarea[data-f=description]", "a result marked in the reader, edited");
  await win.locator(".dlg-edit textarea[data-f=description]").blur();
  await win.waitForTimeout(500);
  await win.click(".dlg-edit button.primary");
  await win.waitForFunction((id) => document.querySelector(`.al-card[data-id="${id}"] .al-desc`)?.textContent?.includes("edited"), added.id);
  await win.click("#rp-view [data-view=table]");
  await win.waitForSelector(".rp-items tbody tr[data-id]");
  assert.equal(await win.locator(".rp-items tbody tr[data-id]").count(), 5);
  await win.click("#rp-view [data-view=reader]");
  await win.waitForSelector(".al-cards .al-card");
  await P(`/targets/${added.id}`, "DELETE");

  step("analysis steps table: the legacy plan screen from step 3");
  await win.locator("#route button").nth(2).click();
  if (await win.locator("#cl-back").count()) await win.click("#cl-back");
  await win.click("#cl-actions-table");
  await win.waitForSelector(".al-cards .al-card[data-id=A01]");
  await shot("04c-plan-reader");
  await win.click("#cl-back");
  await win.waitForSelector("#cl-extract");

  step("a package without claims: the old script, code and run screens from step 3");
  await win.waitForSelector("#cl-pipeline");
  assert.equal((await win.locator("#cl-pipeline").innerText()).trim(), "Script, code and run (packages without claims)");
  await win.click("#cl-pipeline");
  await win.waitForSelector("#cl-legacy-tabs [data-legacy=run]");
  assert.deepEqual(await win.locator("#cl-legacy-tabs button").allInnerTexts(), ["Script", "Code", "Run"]);
  await win.click("#cl-legacy-tabs [data-legacy=run]");
  await win.waitForSelector("#rp-run");
  await win.waitForSelector("#rp-compare .tbl-compare");
  {
    const all = (await P("/comparison")).data.rows.map((r) => r.target);
    assert.ok(all.length >= 3, "the package has several targets");
    assert.equal(await win.locator("#rp-compare #rp-crop").count(), 1, "Get original figures is on the legacy Run screen");
    assert.deepEqual(await win.locator("#rp-compare .tbl-compare tbody > tr > td:first-child > b").allInnerTexts(), all, "the legacy Run screen still shows every target");
  }
  await shot("04c-legacy-run");
  await win.click("#cl-legacy-tabs [data-legacy=script]");
  await win.waitForSelector("#cl-legacy-tabs [data-legacy=script].on");
  await win.click("#cl-back");
  await win.waitForSelector("#cl-extract");

  step("claims: extract, tick C1 and run it");
  await win.locator("#route button").nth(2).click();
  if (await win.locator("#cl-back").count()) await win.click("#cl-back");
  await win.waitForSelector("#cl-extract:not([disabled])");
  await win.click("#cl-extract");
  await win.click(".dlg-wide button[value=ok]");
  await win.waitForSelector(".cl-tree .cl-item", { timeout: 60_000 });
  assert.equal(await win.locator(".cl-tree .cl-item").count(), 3);
  assert.equal(await win.locator("#cl-pipeline").count(), 0, "a package with claims has no old pipeline screens");

  step("claims: the comparison settings are the package's stored ones");
  assert.equal(await win.inputValue("#cl-thr"), String((await P("/compare-settings")).data.threshold));
  await win.fill("#cl-thr", "10");
  await win.locator("#cl-thr").blur();
  await until("the stored tolerance", async () => (await P("/compare-settings")).data.threshold === 10);
  await win.waitForSelector("#cl-extract:not([disabled])");
  assert.equal(await win.inputValue("#cl-thr"), "10");

  step("claims reader: focus on one claim, its methods, and the cleanup controls");
  // The fixture: A01 manual analysis ("everything"), used by no claim; A02 the extraction's preparation step (P1);
  // A03 its method (M1), used by C1, C2.1 and C2.2; C3 untestable.
  await win.click("#cl-view [data-view=reader]");
  await win.waitForSelector(".al-card[data-id=C1]");
  // C1 is focused by default (Review's fallback): its method is an open card, the rest are dimmed chips
  assert.equal(await win.locator(".al-card.open[data-id=A03]").count(), 1);
  assert.match(await win.locator(".al-chip[data-id=A02]").innerText(), /preparation/);
  assert.match(await win.locator(".al-chip[data-id=A01]").innerText(), /not used by any claim/);
  assert.ok(await win.locator(".al-chip[data-id=A01]").evaluate((e) => e.classList.contains("dim")));
  assert.match(await win.locator(".al-card.open[data-id=A03]").innerText(), /C1/);
  assert.match(await win.locator(".al-card.open[data-id=A03]").innerText(), /C2\.1/);
  // highlight-only links, both ways; no extra lines
  await lights(".al-card[data-id=C1]", ".al-card[data-id=A03]", "hovering a claim to light up its method");
  await lights(".al-card[data-id=A03]", ".al-card[data-id=C2]", "hovering a method to light up the other claim using it");
  assert.equal(await win.locator(".al-lines path").count(), await win.locator(".al-cards > .al-card").count());
  await win.locator(".al-card[data-id=C1]").scrollIntoViewIfNeeded();
  await shot("04d-claims-reader");
  // Review Focus 1: selecting doesn't move the page
  await win.locator(".al-card[data-id=C2] .al-desc").scrollIntoViewIfNeeded();
  const y0 = await win.locator(".al-card[data-id=C2] .al-desc").evaluate((e) => e.getBoundingClientRect().top);
  await win.locator(".al-card[data-id=C2] .al-desc").click();
  const y1 = await win.locator(".al-card[data-id=C2] .al-desc").evaluate((e) => e.getBoundingClientRect().top);
  assert.ok(Math.abs(y1 - y0) < 40, `C2 moved ${y1 - y0}px`);
  // A method card of the focused claim belongs to that claim: clicking it must not hand the focus to another user
  // of the same step (A03 is C1's method too), and must not close the card either.
  assert.ok(await win.locator(".al-card[data-id=C2]").evaluate((e) => e.classList.contains("on")), "C2 is focused");
  await win.locator(".al-card[data-id=A03] .al-desc").click();
  assert.ok(await win.locator(".al-card[data-id=C2]").evaluate((e) => e.classList.contains("on")), "the focus stays on the claim whose method was clicked");
  assert.equal(await win.locator(".al-card.open[data-id=A03]").count(), 1, "the method card stays open");
  // deselect: clicking the focused claim again
  await win.locator(".al-card[data-id=C2] .al-desc").click();
  assert.equal(await win.locator(".al-card.open").count(), 0);
  // Review Focus 3: switch the preparation step off and on from its card
  await win.locator(".al-chip[data-id=A02]").click();
  assert.match(await win.locator(".al-card.open[data-id=A02]").innerText(), /preparation · used by all claims/);
  await win.click(".al-card.open[data-id=A02] [data-act=switch-off]");
  await win.waitForFunction(() => /switched off/.test(document.querySelector('.al-card[data-id="A02"]')?.textContent ?? ""));
  await win.click('.al-card[data-id="A02"] [data-act=switch-on]');
  await win.waitForFunction(() => !/switched off/.test(document.querySelector('.al-card[data-id="A02"]')?.textContent ?? ""));
  // a click on a field's label (the usual way to focus it) must not collapse the card back to a chip
  await win.locator(".al-card.open[data-id=A02] .al-fields label").first().click({ position: { x: 4, y: 4 } });
  assert.equal(await win.locator(".al-card.open[data-id=A02]").count(), 1, "a click on a label keeps the card open");
  // preparation is edited in place
  await win.fill(".al-card.open[data-id=A02] textarea[data-f=summary]", "Exclude incomplete records (edited)");
  const p0 = await win.locator(".al-card[data-id=A02]").evaluate((e) => e.getBoundingClientRect().top);
  await win.locator(".al-card.open[data-id=A02] textarea[data-f=summary]").blur();
  await until("the edited preparation summary", async () => (await P("/actions/A02")).data.item.summary === "Exclude incomplete records (edited)");
  await win.waitForSelector(".al-card.open[data-id=A02]"); // the open chip survives the reload
  const p1 = await win.locator(".al-card[data-id=A02]").evaluate((e) => e.getBoundingClientRect().top);
  assert.ok(Math.abs(p1 - p0) < 40, `an edit moved the page by ${p1 - p0}px`);
  // the unused manual method can be deleted, after confirming
  await win.locator(".al-chip[data-id=A01]").click();
  await win.click(".al-card.open[data-id=A01] [data-act=delete]");
  await win.waitForSelector(".dlg-confirm button[value=ok]");
  await win.click(".dlg-confirm button[value=ok]");
  await win.waitForFunction(() => !document.querySelector('.al-card[data-id="A01"]'));
  assert.ok(!(await P("/actions")).data.some((a) => a.item.id === "A01"));

  step("claims reader: mark a methods passage and attach it to C2.1");
  const free2 = sents.find((id) => !picks.includes(id) && id !== free); // a sentence no item cites
  // nothing focused (the step above ended deselected): the bar asks for a claim
  await win.locator(`.al-text .sent[data-hid="${free2}"]`).scrollIntoViewIfNeeded();
  await win.locator(`.al-text .sent[data-hid="${free2}"]`).click();
  await win.waitForSelector(".al-bar:not([hidden])");
  assert.match(await win.locator(".al-bar").innerText(), /Select a claim to attach a method/);
  // Review Focus 4: an untestable claim has no method to attach one to
  await win.locator(".al-card[data-id=C3] .al-desc").click();
  assert.match(await win.locator(".al-bar").innerText(), /C3 is not testable/);
  assert.equal(await win.locator(".al-bar [data-act=attach]").count(), 0);
  // focus C2: one button per sub-claim
  await win.locator(".al-card[data-id=C2] .al-desc").click();
  assert.equal(await win.locator(".al-bar [data-act=attach]").count(), 2);
  // Tick C2 first, so the unticking below is a real change: a new method means the claim needs reviewing again.
  await P("/claims/C2", "PATCH", { checked: true });
  assert.equal((await P("/claims/C2")).data.item.checked, true, "C2 is ticked before the attach");
  const before = (await P("/actions")).data.map((a) => a.item.id);
  await win.click(".al-bar [data-act=attach][data-leaf='C2.1']");
  await until("the marks to be used up", async () => await win.locator(".al-bar").isHidden());
  const created = (await P("/actions")).data.map((a) => a.item).find((a) => !before.includes(a.id));
  assert.ok(created, "a new analysis step was added");
  assert.deepEqual(created.refs, [{ extraction: jats, id: free2 }]);
  assert.equal(created.summary, created.quote);
  assert.ok(created.quote.length > 0);
  assert.deepEqual(created.depends_on, ["A02"], "it runs after the preparation steps");
  const c2 = (await P("/claims/C2")).data.item;
  assert.equal(c2.sub_claims.find((s) => s.id === "C2.1").method, created.id);
  assert.equal(c2.sub_claims.find((s) => s.id === "C2.2").method, "A03", "the other sub-claim keeps its method");
  assert.deepEqual(created.produces, c2.sub_claims.find((s) => s.id === "C2.1").evidence);
  assert.equal(c2.checked, false, "a new method unticks the claim");
  assert.ok((await P("/actions")).data.some((a) => a.item.id === "A03"), "the old method is kept");
  assert.match(await win.locator("#status").innerText(), new RegExp(`Attached ${created.id} to C2\\.1`));
  await win.waitForSelector(`.al-card.open[data-id="${created.id}"]`);
  // Review Focus 2: attaching again from a figure or table replaces the method, and the new step always has a summary
  // (refText renders a float as "<label>: <caption>", so a marked float never falls back to a generated summary).
  const fl = await win.locator(".al-text figure[data-hid]").first().getAttribute("data-hid").catch(() => null);
  if (fl) {
    await win.locator(`.al-text figure[data-hid="${fl}"]`).scrollIntoViewIfNeeded();
    await win.locator(`.al-text figure[data-hid="${fl}"]`).click();
    await win.waitForSelector(".al-bar:not([hidden])");
    await win.click(".al-bar [data-act=attach][data-leaf='C2.1']");
    await until("the marks to be used up", async () => await win.locator(".al-bar").isHidden());
    const m = (await P("/claims/C2")).data.item.sub_claims.find((s) => s.id === "C2.1").method;
    assert.notEqual(m, created.id, "C2.1 now uses the newer step");
    assert.ok((await P(`/actions/${m}`)).data.item.summary.length > 0, "the new step always has a summary");
  }
  await shot("04e-claims-attach");

  step("claims review: the method's full fields");
  // By now C2.1 has its own new method, so A03 is shared by C1 and C2.2 only: C1's pane warns about C2.
  await win.click("#cl-view [data-view=review]");
  await win.locator(".cl-tree .cl-item[data-id=C1]").click();
  const m3 = ".cl-detail .cl-method[data-action=A03]";
  await win.waitForSelector(`${m3} input[data-f=inputs]`);
  assert.equal(await win.locator(`${m3} textarea[data-f=quote]`).count(), 1);
  assert.equal(await win.locator(`${m3} input[data-f=depends_on]`).count(), 1);
  assert.equal(await win.locator(`${m3} .badge`).count(), 1);
  assert.equal((await win.locator(".cl-detail .cl-shared").innerText()).trim(), "Also used by C2: editing this unticks them too");
  // A03 already depends on A02 from the extraction, so edit its quote: a change only a real PATCH can produce.
  await win.fill(`${m3} textarea[data-f=quote]`, "Run the t-test (quote edited)");
  await win.locator(`${m3} textarea[data-f=quote]`).blur();
  await until("the edited method quote", async () => (await P("/actions/A03")).data.item.quote === "Run the t-test (quote edited)");
  await win.waitForSelector(`${m3} input[data-f=inputs]`);
  // The array-typed fields: depends_on goes to the backend as an array of real action ids. (The fixture has no input
  // resource to name in "inputs", so depends_on is the one covered here.) A03 depends on A02; add the other method.
  const other = (await P("/actions")).data.map((a) => a.item.id).find((id) => id !== "A02" && id !== "A03");
  assert.ok(other, "a second method exists to depend on");
  assert.deepEqual((await P("/actions/A03")).data.item.depends_on, ["A02"]);
  await win.fill(`${m3} input[data-f=depends_on]`, `A02, ${other}`);
  await win.locator(`${m3} input[data-f=depends_on]`).blur();
  await until("the edited depends_on", async () => (await P("/actions/A03")).data.item.depends_on.length === 2);
  const deps = (await P("/actions/A03")).data.item.depends_on;
  assert.ok(Array.isArray(deps));
  assert.deepEqual(deps, ["A02", other]);
  await win.waitForSelector(`${m3} input[data-f=depends_on]`);
  // A switched-off method is labelled in the Review pane, not shown as an ordinary one.
  assert.equal(await win.locator(`${m3} .badge`, { hasText: /^off$/ }).count(), 0, "A03 is in use: no off badge");
  await P("/actions/A03", "PATCH", { disabled: true });
  await win.locator("#route button").nth(0).click(); // leave the step and come back, so it loads the actions again
  await win.locator("#route button").nth(2).click();
  await win.click("#cl-view [data-view=review]");
  await win.locator(".cl-tree .cl-item[data-id=C1]").click();
  await win.waitForSelector(`${m3} .badge`);
  assert.equal(await win.locator(`${m3} .badge`, { hasText: /^off$/ }).count(), 1, "a switched-off method says so");
  // Review Focus 3, for a method (the round trip above it uses a preparation step): a switched-off method keeps its
  // card in the Reader, labelled, and the claim that points at it still links to it.
  await win.click("#cl-view [data-view=reader]");
  await win.waitForSelector(".al-card[data-id=A03]");
  assert.ok(await win.locator(".al-card[data-id=A03]").evaluate((e) => e.classList.contains("off")), "the switched-off method is faded");
  assert.match(await win.locator(".al-card[data-id=A03]").innerText(), /switched off/);
  await lights(".al-card[data-id=C1]", ".al-card[data-id=A03]", "C1 to still link to its switched-off method");
  await P("/actions/A03", "PATCH", { disabled: false });
  await win.locator("#route button").nth(0).click();
  await win.locator("#route button").nth(2).click();
  await win.click("#cl-view [data-view=review]");
  await win.locator(".cl-tree .cl-item[data-id=C1]").click();
  await win.waitForSelector(`${m3} input[data-f=depends_on]`);

  // Review saves a method's fields through the same compare-and-patch as the Reader: retyping the stored text with
  // a trailing space is not a change, and a stray PATCH would untick every claim using the method.
  await P("/claims/C1", "PATCH", { checked: true });
  assert.equal((await P("/claims/C1")).data.item.checked, true, "C1 is ticked before the no-op edit");
  const q3 = (await P("/actions/A03")).data.item.quote;
  await win.fill(`${m3} textarea[data-f=quote]`, `${q3}  `);
  await win.locator(`${m3} textarea[data-f=quote]`).blur();
  await win.waitForTimeout(1500); // a stray PATCH would land well within this
  assert.equal((await P("/actions/A03")).data.item.quote, q3, "retyping the same text with a trailing space saves nothing");
  assert.equal((await P("/claims/C1")).data.item.checked, true, "and so does not untick the claims using the method");

  // A bare click into a field whose stored text has stray whitespace must not save: the Reader compares the trimmed
  // value, and a stray PATCH would untick every claim using the method.
  const padded = "  Exclude incomplete records (padded)  ";
  await P("/actions/A02", "PATCH", { summary: padded });
  await P("/claims/C1", "PATCH", { checked: true });
  assert.equal((await P("/actions/A02")).data.item.summary, padded, "the backend keeps the padding");
  assert.equal((await P("/claims/C1")).data.item.checked, true);
  await win.locator("#route button").nth(0).click();
  await win.locator("#route button").nth(2).click();
  await win.click("#cl-view [data-view=reader]");
  await win.locator(".al-chip[data-id=A02]").click();
  const sum2 = ".al-card.open[data-id=A02] textarea[data-f=summary]";
  await win.waitForSelector(sum2);
  await win.locator(sum2).click();
  await win.locator(sum2).blur();
  await win.waitForTimeout(1500); // a stray PATCH would land well within this
  assert.equal((await P("/actions/A02")).data.item.summary, padded, "a click does not rewrite the field");
  assert.equal((await P("/claims/C1")).data.item.checked, true, "a click does not untick the claims using the method");

  step("claims reader: attach a method to a leaf that has none");
  // Review Focus 4's other half. Every leaf of the fixture has a method, so take C2.2's away first (the UI has no
  // way to do that; this is the setup, not what is under test). C2.2 is used rather than C1's, which is run below.
  const c2b = (await P("/claims/C2")).data.item;
  await P("/claims/C2", "PATCH", { sub_claims: c2b.sub_claims.map((s) => (s.id === "C2.2" ? { ...s, method: null } : s)) });
  assert.equal((await P("/claims/C2")).data.item.sub_claims.find((s) => s.id === "C2.2").method ?? null, null, "C2.2 has no method");
  await win.locator("#route button").nth(0).click(); // reload the step, so the reader sees it
  await win.locator("#route button").nth(2).click();
  await win.click("#cl-view [data-view=reader]");
  await win.waitForSelector(".al-card[data-id=C2]");
  await win.locator(".al-card[data-id=C2] .al-desc").click();
  const free3 = sents.find((id) => !picks.includes(id) && id !== free && id !== free2);
  await win.locator(`.al-text .sent[data-hid="${free3}"]`).scrollIntoViewIfNeeded();
  await win.locator(`.al-text .sent[data-hid="${free3}"]`).click();
  await win.waitForSelector(".al-bar:not([hidden])");
  const before3 = (await P("/actions")).data.map((a) => a.item.id);
  await win.click(".al-bar [data-act=attach][data-leaf='C2.2']");
  await until("the marks to be used up", async () => await win.locator(".al-bar").isHidden());
  const made = (await P("/actions")).data.map((a) => a.item).find((a) => !before3.includes(a.id));
  assert.ok(made, "attaching to a leaf with no method adds the step");
  assert.deepEqual(made.inputs, [], "there is no old method to carry inputs over from");
  assert.equal((await P("/claims/C2")).data.item.sub_claims.find((s) => s.id === "C2.2").method, made.id);

  await win.click("#cl-view [data-view=review]");
  await win.waitForSelector(".cl-tree .cl-item[data-id=C1]");

  await win.locator(".cl-tree .cl-item[data-id=C1]").click();
  await win.waitForSelector(".cl-detail input[data-claim=C1][data-f=checked]");
  await win.check(".cl-detail input[data-claim=C1][data-f=checked]");
  await win.waitForSelector(".cl-detail button[data-act=run][data-claim=C1]:not([disabled])");
  await shot("04d-claims-ticked");
  await win.click(".cl-detail button[data-act=run][data-claim=C1]");
  // The launcher opens with C1 ticked; In parallel is offered (the package is under git).
  await win.waitForSelector(".dlg-launch");
  assert.equal((await win.locator(".dlg-launch h3").innerText()).trim(), "Run claims");
  assert.ok(await win.locator(".dlg-launch input[data-claim=C1]").isChecked(), "the claim it was opened from is ticked");
  assert.ok(await win.locator(".dlg-launch [data-mode=parallel]").isEnabled(), "In parallel is enabled");
  assert.ok(!(await win.locator(".dlg-launch input[name=concurrency]").isVisible()), "How many at once is for In parallel only");
  await win.click(".dlg-launch [data-mode=parallel]");
  assert.match(await win.locator(".dlg-launch").innerText(), /How many at once/);
  assert.equal(await win.locator(".dlg-launch input[name=concurrency]").inputValue(), "3");
  await win.click(".dlg-launch [data-mode=serial]");
  assert.ok(!(await win.locator(".dlg-launch input[name=concurrency]").isVisible()), "One after another hides it again");
  assert.match(await win.locator(".dlg-launch").innerText(), /Chosen for this package on its first run\. Changing it later rewrites every claim's code\./);
  assert.deepEqual(await win.locator(".dlg-launch select[name=template] option").evaluateAll((os) => os.map((o) => o.value)), ["python", "r"]);
  assert.equal((await win.locator(".dlg-launch #rl-run").innerText()).trim(), "Run 1 claim");
  await shot("04d-launcher");
  await win.click(".dlg-launch #rl-run");
  // No data files in step 2 (the paper's supplementary file, fetched at creation, is a .docx): the app warns first and
  // offers the supplementary files; the fake agent records values anyway, so run anyway.
  await win.waitForSelector(".dlg-confirm button[value=anyway]", { timeout: 30_000 });
  assert.match(await win.locator(".dlg-confirm").innerText(), /No data to analyse/);
  assert.equal(await win.locator(".dlg-confirm button[value=fetch]").count(), 1);
  await win.click(".dlg-confirm button[value=anyway]");
  // The monolithic analysis.py written above was edited after it was generated: keep it (moved aside).
  await win.waitForSelector(".dlg-confirm button[value=keep]", { timeout: 30_000 });
  // asked before any claim run exists: a record waiting on the user would be reconciled to "interrupted"
  assert.deepEqual((await P("/claim-runs")).data, [], "no claim run is made while the edited files question is open");
  await win.click(".dlg-confirm button[value=keep]");
  // The run view shows the claim's tab; it ends green (a red tab fails at once, with its error).
  await win.waitForSelector("#rv-tabs .rv-tab[data-run] .rv-dot", { timeout: 30_000 });
  await win.waitForFunction(() => !!document.querySelector("#rv-tabs .rv-tab[data-run] .rv-dot:is(.d-ok, .d-bad)"), undefined, { timeout: 180_000 });
  assert.equal(await win.locator("#rv-tabs .rv-tab[data-run] .rv-dot.d-bad").count(), 0, (await win.locator(".rv-error").allInnerTexts()).join(" "));
  const c1Run = (await P("/claim-runs", "GET", undefined)).data.find((r) => r.claim === "C1");
  assert.equal(c1Run.status, "succeeded", JSON.stringify(c1Run));
  assert.ok(await win.locator(`#rv-tabs .rv-tab[data-run="${c1Run.id}"] .rv-dot.d-ok`).count(), "the C1 tab is green");
  await until("the run marked reported", async () => !!(await P(`/claim-runs/${c1Run.id}`)).data.reported_at, 600);
  await win.click("#cl-view [data-view=review]");
  const VERDICT = /^(Reproduced|Partly reproduced|Not reproduced)$/;
  await win.waitForFunction(() => /Reproduced|Partly reproduced|Not reproduced/.test(document.querySelector(".cl-tree .cl-item[data-id=C1] .pill")?.textContent ?? ""), undefined, { timeout: 30_000 });
  const verdict = await win.locator(".cl-tree .cl-item[data-id=C1] .pill").innerText();
  assert.match(verdict, VERDICT, verdict);
  console.log(`  C1: ${verdict}`);
  const st = (await P("/claims:status")).data;
  assert.ok(st.find((x) => x.claim === "C1").ran_at, "C1 has run");
  assert.ok(fs.existsSync(path.join(folder, "claims", "C1.py")) && fs.existsSync(path.join(folder, "analysis.pre-claims.py")));
  // Back in Review, View last run opens that run's tab.
  await win.locator(".cl-tree .cl-item[data-id=C1]").click();
  await win.click(".cl-detail button[data-act=last-run][data-claim=C1]");
  await win.waitForSelector(`#rv-tabs .rv-tab.on[data-run="${c1Run.id}"] .rv-dot.d-ok`);
  {
    // The finished tab compares the claim's own values only: its evidence, with its sub-claims' evidence.
    const c1 = (await P("/claims/C1")).data.item;
    const ev = new Set([...(c1.evidence ?? []), ...(c1.sub_claims ?? []).flatMap((s) => s.evidence ?? [])]);
    const allRows = (await P("/comparison")).data.rows.map((r) => r.target);
    const want = allRows.filter((t) => ev.has(t));
    assert.ok(want.length > 0, `C1 has evidence targets: ${JSON.stringify([...ev])}`);
    await win.waitForSelector("#rv-compare .tbl-compare");
    assert.deepEqual(await win.locator("#rv-compare .tbl-compare tbody > tr > td:first-child > b").allInnerTexts(), want, "the tab's comparison rows are exactly C1's evidence targets");
    assert.equal(await win.locator("#rv-compare #rp-crop").count(), 1, "the figure originals button is with the comparison");
    assert.equal(await win.locator("#rv-compare #rp-round").count(), 0, "the rounding control stays on the legacy screen");
  }
  await win.click("#cl-view [data-view=review]");
  await win.waitForSelector(".cl-tree .cl-item[data-id=C1]");
  await shot("04e-claim-ran");

  step("claims run view: a claim run's tab, its agent and code panels, its terminals and earlier runs");
  // These claim runs are made through the API, as the setup above makes its jobs.
  const settled = async (id) => {
    for (let i = 0; i < 360; i++) {
      const j = (await P(`/jobs/${id}`)).data;
      if (j.status !== "running" && j.status !== "queued") return j;
      await new Promise((r) => setTimeout(r, 500));
    }
    assert.fail(`job ${id} did not finish`);
  };
  const claimRun = async () => {
    const cr = (await P("/claim-runs", "POST", { claim: "C1", settings: { template: "python", profile: "", allow_exec: false, instructions: "" } })).data;
    await P("/script", "PUT", { template: "python" });
    const cg = (await P("/jobs", "POST", { type: "codegen", claim: "C1", allow_exec: false, claim_run: cr.id })).data;
    const cgDone = await settled(cg.id);
    assert.equal(cgDone.status, "succeeded", JSON.stringify(cgDone));
    const rj = (await P("/jobs", "POST", { type: "run", claim: "C1", claim_run: cr.id })).data;
    const rjDone = await settled(rj.id);
    assert.equal(rjDone.status, "succeeded", JSON.stringify(rjDone));
    const rec = (await P(`/claim-runs/${cr.id}`)).data;
    assert.equal(rec.status, "succeeded", JSON.stringify(rec));
    assert.ok(rec.commit, "the record has the commit its files are read at");
    return { rec, c1: fs.readFileSync(path.join(folder, "claims", "C1.py"), "utf8") };
  };
  const codeScroll = () => win.evaluate(() => document.querySelector("#rv-code")?.parentElement?.scrollTop ?? -1);
  const codeText = () => win.evaluate(() => [...document.querySelectorAll("#rv-code .ln")].map((e) => e.textContent).join("\n"));
  const first = await claimRun();
  await win.locator("#route button").nth(0).click(); // reload the claims step
  await win.locator("#route button").nth(2).click();
  await win.click("#cl-view [data-view=runs]");
  // hide the tabs the launcher opened: with none open, the view lists the package's runs
  while (await win.locator("#rv-tabs .rv-tab[data-run] .rv-x").count()) await win.locator("#rv-tabs .rv-tab[data-run] .rv-x").first().click();
  await win.click(`#rv-runs-list [data-open-run="${first.rec.id}"]`);
  await win.waitForSelector(`#rv-tabs .rv-tab.on[data-run="${first.rec.id}"] .rv-dot.d-ok`);
  assert.equal(await win.locator("#rv-tabs .rv-tab[data-run]").count(), 1);
  assert.equal((await win.locator("#rv-tabs .rv-new").innerText()).trim(), "+ Run claims…");
  assert.match(await win.locator(".rv-stages").innerText(), /Script[\s\S]*Coding agent[\s\S]*Run[\s\S]*Report/);
  await win.waitForFunction(() => document.querySelector("#rv-agent")?.textContent?.includes("I will implement the steps."));
  await win.waitForSelector('#rv-ftabs [data-path="claims/C1.py"].on');
  await until("claims/C1.py as committed, in the code panel", async () => (await codeText()).trimEnd() === first.c1.trimEnd());
  await win.waitForSelector("#rv-pipe-term");
  assert.equal(await win.locator("#rv-agent-term").count(), 0, "the fake agent ran no Bash command, so its terminal never appears");
  // a tool call's result is drawn only while the call is open
  assert.ok((await win.locator("#rv-agent details.rv-tool").count()) > 0, "the fake agent's tool calls are listed");
  assert.equal(await win.locator("#rv-agent details.rv-tool pre").count(), 0, "a closed call's result is not drawn");
  await win.locator("#rv-agent details.rv-tool.ok summary").first().click();
  await win.waitForSelector("#rv-agent details.rv-tool[open] pre");
  assert.ok((await win.locator("#rv-code .ln.chg").count()) > 0, "the lines the agent wrote are tinted");
  await shot("04f-run-view");

  // Review Focus 4: a second run of C1; the tab's Earlier runs menu lists all its records, and each shows its own files.
  const second = await claimRun();
  assert.notEqual(second.c1, first.c1, "the second run changed the claim's file again");
  await win.click("#rv-earlier summary");
  // C1's three runs: the two above, and the launcher's from the step before
  await win.waitForFunction(() => document.querySelectorAll("#rv-earlier [data-earlier]").length === 3);
  assert.deepEqual(await win.locator("#rv-earlier [data-earlier]").evaluateAll((els) => els.map((e) => e.dataset.earlier)), [second.rec.id, first.rec.id, c1Run.id], "newest first");
  // the first run's code, scrolled down: the second run opens at its own top, and the first comes back where it was
  const firstTop = await win.evaluate(() => {
    const el = document.querySelector("#rv-code").parentElement;
    el.scrollTop = el.scrollHeight;
    return el.scrollTop;
  });
  assert.ok(firstTop > 0, "the claim file is longer than its panel");
  await win.click(`#rv-earlier [data-earlier="${second.rec.id}"]`);
  await win.waitForSelector(`#rv-tabs .rv-tab.on[data-run="${second.rec.id}"] .rv-dot.d-ok`);
  await until("the second run's claims/C1.py", async () => (await codeText()).trimEnd() === second.c1.trimEnd());
  const scrolls = await win.evaluate(() => {
    const el = document.querySelector("#rv-code").parentElement;
    return el.scrollHeight - el.clientHeight;
  });
  assert.ok(scrolls >= firstTop, `the second run's claim file scrolls at least as far as the first was scrolled (${scrolls} vs ${firstTop}), so a carried-over position would show`);
  assert.equal(await codeScroll(), 0, "a tab does not take over another tab's scroll position");
  assert.ok((await win.locator("#rv-code .ln.chg").count()) > 0, "the second run's lines are tinted");
  await win.click("#rv-earlier summary");
  await win.click(`#rv-earlier [data-earlier="${first.rec.id}"]`);
  await win.waitForSelector(`#rv-tabs .rv-tab.on[data-run="${first.rec.id}"]`);
  await until("the first run's claims/C1.py, as it was when it ran", async () => (await codeText()).trimEnd() === first.c1.trimEnd());
  assert.ok(Math.abs((await codeScroll()) - firstTop) <= 2, `the first run is back at its own scroll position (${await codeScroll()} vs ${firstTop})`);
  // the comparison is today's, so an earlier run points at the claim's latest run rather than showing it
  await win.waitForSelector(`#rv-latest[data-run="${second.rec.id}"]`);
  assert.equal(await win.locator("#rv-compare").count(), 0, "an earlier run shows no comparison");

  step("the launcher: two claims, one after another");
  await P("/claims/C2", "PATCH", { checked: true });
  await win.locator("#route button").nth(0).click(); // reload the claims step (C2 is ticked now)
  await win.locator("#route button").nth(2).click();
  await win.click("#cl-view [data-view=runs]");
  await win.click("#rv-tabs .rv-new");
  await win.waitForSelector(".dlg-launch");
  await win.check(".dlg-launch input[data-claim=C1]");
  await win.check(".dlg-launch input[data-claim=C2]");
  assert.equal((await win.locator(".dlg-launch #rl-run").innerText()).trim(), "Run 2 claims");
  const beforeQ = new Set((await P("/claim-runs")).data.map((r) => r.id));
  await win.click(".dlg-launch #rl-run");
  await win.waitForSelector(".dlg-confirm button[value=anyway]", { timeout: 30_000 });
  await win.click(".dlg-confirm button[value=anyway]");
  // the batch's bar, and a tab for its first claim as it starts
  await win.waitForSelector("#rv-batch", { timeout: 30_000 });
  await win.waitForFunction(() => !!document.querySelector("#rv-tabs .rv-tab[data-run] .rv-dot"), undefined, { timeout: 30_000 });
  assert.equal(await win.locator("#rv-stop").count(), 0, "no Stop this claim in a live tab during a batch");
  await shot("04g-queue");
  const queueRuns = async () => (await P("/claim-runs")).data.filter((r) => !beforeQ.has(r.id));
  await until("both runs of the queue ended", async () => {
    const rs = await queueRuns();
    return rs.length === 2 && rs.every((r) => r.status !== "running");
  }, 1800);
  const [q2, q1] = await queueRuns(); // newest first
  assert.deepEqual([q1.claim, q2.claim], ["C1", "C2"]);
  assert.equal(q1.status, "succeeded", JSON.stringify(q1));
  assert.equal(q2.status, "succeeded", JSON.stringify(q2));
  const c1RunJob = (await P(`/jobs/${q1.run_job}`)).data;
  const c2Codegen = (await P(`/jobs/${q2.codegen_job}`)).data;
  assert.ok(new Date(c2Codegen.created_at) >= new Date(c1RunJob.finished_at), `C2's agent started (${c2Codegen.created_at}) after C1's run ended (${c1RunJob.finished_at})`);
  for (const r of [q1, q2]) await win.waitForSelector(`#rv-tabs .rv-tab[data-run="${r.id}"] .rv-dot.d-ok`, { timeout: 30_000 });
  await until("both runs marked reported", async () => (await queueRuns()).every((r) => r.reported_at), 600);
  {
    // the launcher made a serial batch, and it ended done
    const bs = (await P("/batches")).data;
    assert.equal(bs[0].mode, "serial", JSON.stringify(bs[0]));
    assert.equal(bs[0].concurrency, 1);
    assert.deepEqual(bs[0].claims.map((c) => c.claim), ["C1", "C2"]);
    await until("the batch is done", async () => (await P("/batches")).data[0].status === "done", 120);
    assert.deepEqual((await P("/batches")).data[0].claims.map((c) => c.outcome), ["succeeded", "succeeded"]);
  }

  step("the launcher: a claim waits while another job runs in the package; stopping the batch ends the wait");
  // Another claim's job is running in the package: the batch holds C1 back (no record, no failure) until it has ended.
  const busy = (await P("/jobs", "POST", { type: "codegen", claim: "C2", profile: "slow", allow_exec: false })).data;
  await win.click("#rv-tabs .rv-new");
  await win.waitForSelector(".dlg-launch");
  await win.check(".dlg-launch input[data-claim=C1]");
  assert.ok(await win.locator(".dlg-launch input[data-claim=C2]").isDisabled(), "a claim whose job is running can't be picked");
  const before5 = new Set((await P("/claim-runs")).data.map((r) => r.id));
  await win.click(".dlg-launch #rl-run");
  await win.waitForSelector(".dlg-confirm button[value=anyway]", { timeout: 30_000 });
  await win.click(".dlg-confirm button[value=anyway]");
  await until("the batch exists", async () => (await P("/batches")).data[0]?.status === "running" && (await P("/batches")).data[0].claims[0].claim === "C1" && (await P("/batches")).data[0].created_at > new Date(Date.now() - 120_000).toISOString());
  await new Promise((r) => setTimeout(r, 4000));
  assert.deepEqual((await P("/claim-runs")).data.filter((r) => !before5.has(r.id)), [], "C1 is held back while the other job runs");
  // the package is locked against edits (a job's cancel included) while the batch runs: stop it, then cancel the job
  const held = (await P("/batches")).data[0];
  assert.equal(held.claims[0].state, "waiting", JSON.stringify(held));
  await P(`/batches/${held.id}:stop`, "POST", {});
  await until("the batch is stopped", async () => (await P("/batches")).data[0].status === "stopped", 120);
  assert.deepEqual((await P("/claim-runs")).data.filter((r) => !before5.has(r.id)), [], "the stopped batch never started C1");
  await P(`/jobs/${busy.id}`, "DELETE");
  await settled(busy.id);

  step("a live tab during a batch: no Stop this claim; the batch bar's Stop stops the batch");
  await win.click("#rv-tabs .rv-new");
  await win.waitForSelector(".dlg-launch");
  await win.check(".dlg-launch input[data-claim=C1]");
  await win.selectOption(".dlg-launch select[name=profile]", "slow");
  const before7 = new Set((await P("/claim-runs")).data.map((r) => r.id));
  await win.click(".dlg-launch #rl-run");
  await win.waitForSelector(".dlg-confirm button[value=anyway]", { timeout: 30_000 });
  await win.click(".dlg-confirm button[value=anyway]");
  await win.waitForFunction(() => !!document.querySelector("#rv-tabs .rv-tab.on[data-run] .rv-dot.d-run") && !!document.querySelector("#rv-batch [data-batch-act=stop]"), undefined, { timeout: 60_000 });
  assert.equal(await win.locator("#rv-stop").count(), 0, "no Stop this claim in a live tab during a batch");
  assert.equal(await win.locator("#rv-stop-queue").count(), 0, "Stop queue is gone");
  await win.click("#rv-batch [data-batch-act=stop]");
  await until("the batch is stopped", async () => (await P("/batches")).data[0].status === "stopped", 180);
  await until("the claim's run ended", async () => (await P("/claim-runs")).data.some((r) => !before7.has(r.id) && r.status !== "running"), 180);

  step("the launcher: skip the coding agent and run the claim's own code");
  const ownC1 = fs.readFileSync(path.join(folder, "claims", "C1.py"), "utf8");
  await win.click("#rv-tabs .rv-new");
  await win.waitForSelector(".dlg-launch");
  await win.check(".dlg-launch input[data-claim=C1]");
  if (await win.locator(".dlg-launch input[data-claim=C2]").isChecked()) await win.uncheck(".dlg-launch input[data-claim=C2]");
  await win.check(".dlg-launch input[name=skipAgent]");
  assert.match(await win.locator(".dlg-launch").innerText(), /Skip the coding agent \(run my own code\)/);
  assert.ok(await win.locator(".dlg-launch select[name=profile]").isDisabled(), "the agent's settings don't apply");
  const before6 = new Set((await P("/claim-runs")).data.map((r) => r.id));
  await win.click(".dlg-launch #rl-run");
  await until("the own-code run ended", async () => (await P("/claim-runs")).data.some((r) => !before6.has(r.id) && r.status !== "running"), 600);
  const own = (await P("/claim-runs")).data.find((r) => !before6.has(r.id));
  assert.equal(own.status, "succeeded", JSON.stringify(own));
  assert.equal(own.codegen_job, null, "no coding agent ran");
  const ownRun = (await P(`/jobs/${own.run_job}`)).data;
  assert.ok(own.commit && own.commit === (ownRun.result.commit_after ?? own.commit), "the record's commit is the run's");
  assert.equal(fs.readFileSync(path.join(folder, "claims", "C1.py"), "utf8"), ownC1, "the claim's code is left as it was");
  await win.waitForSelector(`#rv-tabs .rv-tab.on[data-run="${own.id}"] .rv-dot.d-ok`, { timeout: 30_000 });
  assert.match(await win.locator(".rv-stages").innerText(), /Coding agent · skipped/);
  await win.waitForSelector('#rv-ftabs [data-path="claims/C1.py"]');
  await until("the claim's own code in the code panel", async () => (await codeText()).trimEnd() === ownC1.trimEnd());

  const LOCK = "A batch is in progress — stop it to edit.";
  const ID = /^C\d+(\.\d+)?$/;
  const labels = () => win.locator(".rv-tab .rv-label").allInnerTexts();
  /** Launch the ticked claims from the Runs view's + tab (the data check answered), with only `claims` ticked. */
  const launchFromTab = async (claims, setup) => {
    await win.waitForSelector("#rv-tabs .rv-new:not([disabled])", { timeout: 60_000 });
    await win.click("#rv-tabs .rv-new");
    await win.waitForSelector(".dlg-launch");
    for (const box of await win.locator(".dlg-launch input[data-claim]:checked").all()) await box.uncheck();
    for (const c of claims) await win.check(`.dlg-launch input[data-claim=${c}]`);
    await setup();
    await win.click(".dlg-launch #rl-run");
    await win.waitForSelector(".dlg-confirm button[value=anyway]", { timeout: 30_000 });
    await win.click(".dlg-confirm button[value=anyway]");
  };

  step("a parallel batch: 3 claims, 2 at a time, ID tabs, a waiting tab, the edit lock");
  {
    const c1 = (await P("/claims/C1")).data.item;
    const made = (await P("/claims", "POST", { text: "A third claim to run.", refs: c1.refs, method: c1.method, evidence: c1.evidence })).data;
    const third = (made.item ?? made).id;
    await P(`/claims/${third}`, "PATCH", { checked: true });
    await win.locator("#route button").nth(0).click(); // reload the claims step (the new claim is ticked)
    await win.locator("#route button").nth(2).click();
    await win.click("#cl-view [data-view=runs]");
    await launchFromTab(["C1", "C2", third], async () => {
      await win.click(".dlg-launch [data-mode=parallel]");
      await win.fill(".dlg-launch input[name=concurrency]", "2");
      // each agent works 2 s: the window polls a batch every 1.5 s, and with the instant fake agent the third claim's
      // whole run (about 0.5 s after Resume) could fall between two polls, its tab never drawn running
      await win.selectOption(".dlg-launch select[name=profile]", "steady");
    });
    const bar = await (await win.waitForFunction(() => document.querySelector("#rv-batch[data-status=running] .rv-batch-text")?.textContent, undefined, { timeout: 30_000 })).jsonValue();
    assert.match(bar, /^Running 3 claims · 2 at a time · \d+ done · \d+ running · \d+ waiting$/, bar);
    assert.equal((await win.locator("#rv-batch [data-batch-act]").allInnerTexts()).join(" · "), "Pause · Stop");
    // the lock: the banner, and an edit refused with the same words
    assert.equal((await win.locator("#rp-lock").innerText()).trim(), LOCK);
    await assert.rejects(P("/claims/C1", "PATCH", { notes: "edited during the batch" }), (e) => e.message.includes(LOCK) && e.message.includes("batch_running"));
    assert.ok(await win.locator("#rv-tabs .rv-new").isDisabled(), "Run claims… is disabled while the batch runs");
    // paused while two claims run, the third waits (deterministically): the waiting tab; Resume goes on
    const id = (await P("/batches")).data[0].id;
    await until("two claims running", async () => (await P(`/batches/${id}`)).data.claims.filter((c) => c.state === "running").length === 2, 1200);
    await P(`/batches/${id}:pause`, "POST", {});
    assert.equal((await P(`/batches/${id}`)).data.claims.filter((c) => c.state === "waiting").length, 1);
    await win.waitForSelector("#rv-batch[data-status=paused]", { timeout: 30_000 });
    assert.match(await win.locator("#rv-batch .rv-batch-text").innerText(), /^Paused · /);
    assert.equal((await win.locator("#rv-batch [data-batch-act]").allInnerTexts()).join(" · "), "Resume · Stop");
    await win.waitForFunction(() => document.querySelector("#rv-waiting summary")?.textContent?.trim() === "1 waiting ▾", undefined, { timeout: 30_000 });
    assert.ok((await win.locator("#rv-tabs .rv-tab[data-run] .rv-dot.d-run").count()) <= 2);
    await shot("04h-parallel-paused");
    await win.click("#rv-batch [data-batch-act=resume]");
    await until("the batch resumed", async () => (await P(`/batches/${id}`)).data.status !== "paused", 100);
    let maxRunning = 0;
    for (let i = 0; ; i++) {
      const running = await win.locator("#rv-tabs .rv-tab[data-run] .rv-dot.d-run").count();
      maxRunning = Math.max(maxRunning, running);
      assert.ok(running <= 2, `at most 2 tabs run at once (${running})`);
      for (const l of await labels()) assert.match(l.trim(), ID, `a tab is labelled by its claim's ID only: ${l}`);
      const b = (await P("/batches")).data[0];
      if (b.status === "done") break;
      assert.ok(i < 1500, `the parallel batch ended (${JSON.stringify(b)})`);
      await new Promise((r) => setTimeout(r, 150));
    }
    assert.ok(maxRunning >= 1, "the running tabs were seen");
    const b = (await P("/batches")).data[0];
    assert.equal(b.mode, "parallel");
    assert.equal(b.concurrency, 2);
    // in the claims' order (the claim added by hand comes first)
    assert.deepEqual(b.claims.map((c) => [c.claim, c.outcome]).sort(), [["C1", "succeeded"], ["C2", "succeeded"], [third, "succeeded"]].sort(), JSON.stringify(b));
    await win.waitForSelector("#rv-batch[data-status=done]", { timeout: 30_000 });
    await until("the lock banner gone", async () => (await win.locator("#rp-lock").count()) === 0, 100);
    assert.equal(await win.locator("#rv-waiting").count(), 0, "no claim waits");
    for (const c of b.claims) await win.waitForSelector(`#rv-tabs .rv-tab[data-run="${c.run}"] .rv-dot.d-ok`, { timeout: 30_000 });
    const ls = await labels();
    assert.ok(ls.length >= 3 && ls.every((l) => ID.test(l.trim())), `ID labels only: ${ls}`);
    assert.equal(await win.locator(`#rv-tabs .rv-tab[data-run="${b.claims.find((c) => c.claim === "C1").run}"]`).getAttribute("title"), c1.text, "the tooltip is the claim's text");
    await shot("04h-parallel-batch");
    // the claims view shows each claim's result
    await win.click("#cl-view [data-view=review]");
    for (const c of ["C1", "C2", third])
      await win.waitForFunction((id) => /^(Reproduced|Partly reproduced|Not reproduced)/.test(document.querySelector(`.cl-tree .cl-item[data-id="${id}"] .pill`)?.textContent ?? ""), c, { timeout: 30_000 });
    await win.click("#cl-view [data-view=runs]");
  }

  step("usage limit: the batch pauses until the reset; the lock on every step; Stop ends it");
  {
    fs.writeFileSync(LIMIT_FILE, "");
    await launchFromTab(["C1"], async () => {
      await win.click(".dlg-launch [data-mode=serial]");
      await win.selectOption(".dlg-launch select[name=profile]", "limit");
    });
    const bar = await (await win.waitForFunction(() => document.querySelector("#rv-batch[data-status=paused] .rv-batch-text")?.textContent, undefined, { timeout: 120_000 })).jsonValue();
    assert.match(bar, /^Paused: usage limit — resumes at \d{1,2}:\d{2} (AM|PM) · /, bar);
    assert.equal((await win.locator("#rv-batch [data-batch-act]").allInnerTexts()).join(" · "), "Resume now · Stop");
    const b = (await P("/batches")).data[0];
    assert.equal(b.pause_reason, "usage_limit", JSON.stringify(b));
    // C1's run was interrupted (never failed): its tab says it restarts; C1 waits again
    await win.waitForSelector(`#rv-tabs .rv-tab[data-run="${b.claims[0].run}"][title="Paused: will restart"] .rv-dot.d-pause`, { timeout: 30_000 });
    await win.click(`#rv-tabs .rv-tab[data-run="${b.claims[0].run}"] .rv-label`);
    await win.waitForSelector(`#rv-tabs .rv-tab.on[data-run="${b.claims[0].run}"]`);
    await win.waitForSelector(".rv-stages .stg.halt");
    assert.equal(await win.locator(".rv-stages .stg.fail").count(), 0, "the interrupted run is not shown failed");
    assert.equal((await win.locator("#rv-waiting summary").innerText()).trim(), "1 waiting ▾");
    await win.click("#rv-waiting summary");
    assert.equal((await win.locator("#rv-waiting [data-take]").allInnerTexts()).map((t) => t.trim()).join(), "Take out of the batch");
    await win.click("#rv-waiting summary");
    assert.equal(await win.locator("#rv-stop").count(), 0, "no Stop this claim while a batch is active");
    await shot("04i-usage-limit");
    // the lock: the banner on every step, the claim's controls disabled, and an edit that gets through refused
    await win.locator("#route button").nth(0).click();
    assert.equal((await win.waitForSelector("#rp-lock")) && (await win.locator("#rp-lock").innerText()).trim(), LOCK);
    await win.locator("#route button").nth(2).click();
    await win.click("#cl-view [data-view=review]");
    await win.locator(".cl-tree .cl-item[data-id=C1]").click();
    await win.waitForSelector(".cl-detail textarea[data-claim=C1][data-f=notes][disabled]");
    assert.equal((await win.locator("#rp-lock").innerText()).trim(), LOCK);
    assert.ok(await win.locator(".cl-detail input[data-claim=C1][data-f=checked]").isDisabled());
    assert.ok(await win.locator(".cl-detail button[data-act=run]").isDisabled());
    assert.ok(await win.locator("#cl-extract").isDisabled());
    // a window that had drawn the claim before the batch started: its edit is refused, saying why
    await win.evaluate(() => {
      const t = document.querySelector(".cl-detail textarea[data-claim=C1][data-f=notes]");
      t.disabled = false;
      t.value = "edited during the batch";
      t.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await win.waitForSelector(".dlg-error");
    assert.match(await win.locator(".dlg-error").innerText(), new RegExp(LOCK));
    await win.click(".dlg-error button.primary");
    assert.notEqual((await P("/claims/C1")).data.item.notes, "edited during the batch");
    await win.click("#cl-view [data-view=runs]");
    await win.click("#rv-batch [data-batch-act=stop]");
    await until("the batch is stopped", async () => (await P("/batches")).data[0].status === "stopped", 300);
    await win.waitForSelector("#rv-batch[data-status=stopped]", { timeout: 30_000 });
    await until("the lock banner gone", async () => (await win.locator("#rp-lock").count()) === 0, 100);
    assert.equal((await P(`/claim-runs/${b.claims[0].run}`)).data.status, "interrupted", "an interrupted run is never failed");
    fs.rmSync(LIMIT_FILE);
  }

  await win.click("#cl-view [data-view=review]");
  await win.waitForSelector(".cl-tree .cl-item[data-id=C1]");

  await win.locator("#route button").nth(3).click();
  await win.waitForSelector("#rp-report");
  step("report, ZIP and deposit (step 4)");
  assert.match(await win.locator(".cols-report .hint").first().innerText(), /tolerance 10 %, as set in step 3 \(Claims\)/);
  await win.click("#rp-report");
  // the batches built a report already, so its Show file is there: wait for this one to be written before the ZIP
  await win.waitForSelector("#rp-report:not([disabled])", { timeout: 60_000 });
  await win.waitForSelector("#rp-report-show", { timeout: 60_000 });
  await win.click("#rp-zip");
  await win.waitForSelector("#rp-zip-show", { timeout: 60_000 });
  await win.waitForSelector("#rp-deposit:not([disabled])", { timeout: 30_000 });
  const groups = await win.locator("[data-group]").evaluateAll((els) => els.map((e) => [e.dataset.group, e.checked]));
  assert.deepEqual(Object.fromEntries(groups), { paper: true }, "PLOS Biology is CC-BY, so the paper's material is included by default; no inputs");
  assert.match(await win.locator(".submit-card").innerText(), /C1\s+(Reproduced|Partly reproduced|Not reproduced)/, "the deposit lists the claims with their results");
  await win.fill("#rp-note", "Checked by the end-to-end test.");
  await shot("04-deposit-ready");
  await win.click("#rp-metadata");
  await win.waitForSelector(".dlg-wide textarea");
  const md = JSON.parse(await win.locator(".dlg-wide textarea").inputValue());
  assert.deepEqual(md.creators, [{ name: "Doe, Jane", orcid: "0000-0002-1825-0097" }]);
  assert.match(md.description, /end-to-end test/);
  assert.match(md.description, /C1/, "the description lists the claims");
  await win.click(".dlg-wide menu button");
  await win.click("#rp-deposit");
  await win.click(".dlg-confirm button[value=ok]");
  await win.waitForSelector(".dlg-confirm button[value=view]", { timeout: 60_000 });
  await shot("05-draft-uploaded");
  await win.click(".dlg-confirm button[value=close]");
  await win.waitForSelector(".deposit.draft");
  const [dep] = [...zenodo.depositions.values()];
  const file = zenodo.files.get(dep.id);
  assert.ok(file && file.head === "PK" && file.name.endsWith("-reproduction.zip"), JSON.stringify(file));
  assert.equal(dep.metadata.related_identifiers[0].identifier, DOI);
  assert.match(dep.metadata.description, /C1/, "the deposited description lists the claims");
  assert.ok(zenodo.requests.filter((r) => r.path.startsWith("/api/deposit")).every((r) => r.auth === "Bearer test-token"));
  assert.match(await win.locator(".deposit.draft").innerText(), /10\.5072\/zenodo\.1000/);

  step("publish");
  await win.click(".deposit.draft button[data-action=publish]");
  await win.click(".dlg-confirm button[value=ok]");
  await win.waitForSelector(".deposit.published", { timeout: 30_000 });
  assert.equal(zenodo.depositions.get(dep.id).submitted, true);
  assert.equal(await win.locator("#rp-deposit").innerText(), "Deposit new version", "a published package with claims gets new versions");
  await shot("06-published");

  step("settings and the library afterwards");
  await win.click("#settings-btn");
  await win.waitForSelector(".dlg-settings .backend-line .ok", { timeout: 20_000 });
  await shot("07-settings");
  const line = await win.locator(".dlg-settings .backend-line").innerText();
  if (exe) assert.match(line, /bundled with the app/);
  console.log(`  backend: ${line}`);
  // Updates: the fake release (99.0.0) is newer; this build can't install it itself, so it says where to get it.
  assert.equal(await win.locator("[name=checkupd]").isChecked(), false);
  await win.click("#upd-check");
  await win.waitForSelector("#upd-status .ok", { timeout: 20_000 });
  assert.match(await win.locator("#upd-status").innerText(), /Version 99\.0\.0 is available/);
  assert.equal(await win.locator("#upd-page").isVisible(), true);
  await win.check("[name=checkupd]");
  await win.click(".dlg-settings button[value=save]");
  const saved = () => JSON.parse(fs.readFileSync(path.join(userData, "settings.json"), "utf8")).checkUpdates;
  for (let i = 0; i < 50 && saved() !== true; i++) await new Promise((r) => setTimeout(r, 100));
  assert.equal(saved(), true, "the update setting is saved");
  await win.click("#settings-btn");
  await win.click(".dlg-settings button[value=cancel]");
  await Promise.all([win.waitForEvent("load"), win.click("#library-btn")]);
  await win.waitForSelector(".pkg-card .badge.st-published", { timeout: 20_000 });
  await shot("08-library");

  assert.deepEqual(errors, [], "no errors in the page");
  console.log("✓ end-to-end check passed");
} catch (e) {
  await shot("failure").catch(() => {});
  console.error(e);
  console.error("page errors:", errors);
  process.exitCode = 1;
} finally {
  await app.close();
  fake.close();
}
