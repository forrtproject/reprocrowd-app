// End-to-end check of the built app (npm run build first): library, a new reproduction from a DOI (real OpenAlex
// lookup), every workflow step, and the Zenodo deposit (draft, then publish) against a fake Zenodo server in this
// process. The package is brought to "ran successfully" through the backend API, with the fixtures and the fake
// LLM of ../backend/tests. Screenshots go to test-output/.
//
//   node test/e2e.mjs
import { _electron as electron } from "playwright-core";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { snakefile, withSnakemake } from "./snakemake.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const APP = path.resolve(HERE, "..");
const CLI_TESTS = path.join(APP, "../backend/tests");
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
  // ---------- and GitHub's issue search, for pilots of the same paper ([github] api_url) ----------
  if (req.method === "GET" && url.pathname === "/search/issues") {
    const doi = (url.searchParams.get("q").match(/"([^"]+)"/) ?? [])[1];
    const items = doi === DOI.toLowerCase() ? [{
      number: 7, title: `Pilot reproduction: The Extent and Consequences of P-Hacking in Science (doi:${DOI})`, html_url: `${base}/issues/7`,
      state: "open", user: { login: "someone-else" }, created_at: "2026-11-01T10:00:00Z", labels: [{ name: "reprocrowd-pilot" }],
      body: `<!-- reprocrowd-pilot:repro-0123456789 -->\nPaper: https://doi.org/${DOI} · Status: **pilot, unreviewed**`,
    }] : [];
    return send(200, { total_count: items.length, items });
  }
  // the pilots repository's copied releases, which the runs are read from
  if (req.method === "GET" && url.pathname === "/repos/forrtproject/reprocrowd-pilots/releases") {
    const summary = { match: 3, within: 0, numeric: 3, threshold: 5, rounding: "reported", policy: "reprocrowd-compare/3", version: 2, run_key: "0123456789ab" };
    return send(200, [{ tag_name: "repro-0123456789-0123456789ab", name: "repro-0123456789 v2 (pilot, unreviewed)", draft: false,
      html_url: `${base}/releases/v2`, published_at: "2026-11-03T12:00:00Z",
      body: `<!-- reprocrowd-pilot-issue:7 -->\n<!-- reprocrowd-summary: ${JSON.stringify(summary)} -->` }]);
  }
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

[github]
api_url = "${ZURL}"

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
`);
fs.writeFileSync(path.join(userData, "settings.json"), JSON.stringify({ packagesRoot, checkUpdates: false, zenodo: { sandbox: true, creator: { name: "Doe, Jane", orcid: "0000-0002-1825-0097", affiliation: "" } } }));

const env = Object.fromEntries(Object.entries(process.env).filter(([k]) => k !== "ELECTRON_RUN_AS_NODE"));
// APP_EXECUTABLE: check a packaged build instead (e.g. dist/linux-unpacked/reprocrowd-app).
const exe = process.env.APP_EXECUTABLE;
const app = await electron.launch({ ...(exe ? { executablePath: path.resolve(exe), args: [] } : { args: [APP] }), env: { ...withSnakemake(env, userData), REPROCROWD_USER_DATA: userData, REPROCROWD_MULTI_INSTANCE: "1", REPROCROWD_HIDDEN: "1", REPROCROWD_UPDATE_SERVER: ZURL } });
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

try {
  step("library");
  await win.waitForSelector(".lib-list h2", { timeout: 180_000 });
  // Without a keyring (CI) saving a token asks how to keep it: for this session.
  await app.evaluate(({ dialog }) => {
    globalThis.realShowMessageBox = dialog.showMessageBox;
    dialog.showMessageBox = async () => ({ response: 1, checkboxChecked: false });
  });
  await call("setZenodoToken", "sandbox", "test-token");
  await app.evaluate(({ dialog }) => { dialog.showMessageBox = globalThis.realShowMessageBox; });
  assert.equal((await call("verifyZenodoToken", true)).ok, true);
  await win.reload();
  await win.waitForSelector(".lib-list h2");
  assert.ok(await win.locator("#setup-note").isHidden(), "name and token are set");
  // checkUpdates is off: no update check at start, and so no update banner.
  assert.equal((await call("updateInfo")).status.state, "idle", "no update check with checkUpdates off");
  assert.ok(await win.locator("#update-banner").isHidden());
  await shot("01-library-empty");

  step("new reproduction: a paper without JATS XML is refused");
  await win.click("#new-btn");
  await win.fill(".dlg-new [name=doi]", "10.1038/nature14539");
  await win.click("#nd-lookup");
  await win.waitForSelector("#nd-jats .refusal", { timeout: 60_000 });
  assert.match(await win.locator("#nd-jats").innerText(), /Starting from a DOI requires JATS XML/);
  await win.click("#nd-create", { force: true }); // greyed out but pressable: says why
  assert.match(await win.locator(".dlg-new .nd-error").innerText(), /No JATS XML is available for this DOI/);
  await shot("02a-refused");

  step("new reproduction: a PLOS paper outside PubMed Central has JATS XML from PLOS");
  await win.fill(".dlg-new [name=doi]", "10.1371/journal.pcsy.0000125");
  await win.click("#nd-lookup");
  await win.waitForSelector("#nd-jats .ok", { timeout: 60_000 });
  assert.match(await win.locator("#nd-jats").innerText(), /available from PLOS\./);
  assert.ok(await win.locator(".dlg-new .nd-error").isHidden(), "the reason goes once it no longer applies");

  step("new reproduction: DOI lookup, JATS available");
  await win.fill(".dlg-new [name=doi]", `https://doi.org/${DOI}`);
  await win.click("#nd-lookup");
  await win.waitForSelector("#nd-jats .ok", { timeout: 60_000 });
  assert.match(await win.locator("#nd-work b").innerText(), /p-hacking/i);
  // Europe PMC first; when it is slow or down the app falls back to PLOS, which is also correct.
  assert.match(await win.locator("#nd-jats").innerText(), /available from (Europe PMC \(PMC4359000\)|PLOS)\./);
  assert.equal(await win.inputValue(".dlg-new [name=folder]"), path.join(packagesRoot, "10-1371-journal-pbio-1002106"));
  await win.waitForSelector("#nd-records:not([hidden])", { timeout: 30_000 });
  assert.match(await win.locator("#nd-records").innerText(), /Pilots on GitHub \(unreviewed\): 1 reproduction of this paper — #7 by someone-else \(v2, 2026-11-03\)/);
  await shot("02-new-dialog");

  step("new reproduction: cancelling the creation undoes it");
  const cancelledFolder = await win.inputValue(".dlg-new [name=folder]");
  await win.click("#nd-create");
  await win.click(".dlg-new button[value=cancel]");
  await win.waitForSelector(".dlg-new", { state: "detached", timeout: 120_000 });
  assert.equal((await call("listPackages")).length, 0, "no package after cancelling");
  assert.ok(!fs.existsSync(cancelledFolder), "the cancelled package's folder is removed");
  assert.equal(await win.evaluate(() => location.hash), "", "still in the library");

  step("new reproduction: created");
  await win.click("#new-btn");
  await win.fill(".dlg-new [name=doi]", DOI);
  await win.click("#nd-lookup");
  await win.waitForSelector("#nd-jats .ok", { timeout: 60_000 });
  // Creating downloads the paper; Europe PMC sometimes takes most of a minute to send it.
  await Promise.all([win.waitForEvent("load", { timeout: 120_000 }), win.click("#nd-create")]);
  await win.click('[data-add="recreation"]', { timeout: 90_000 }); // a new paper starts with no checks
  await Promise.all([win.waitForEvent("load"), win.click('[data-work="recreation"]')]);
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
  await P("/script", "PUT", { template: "snakemake" });
  fs.writeFileSync(path.join(folder, "Snakefile"), snakefile(`import json, os
os.makedirs("outputs", exist_ok=True)
json.dump({"results": [{"id": "T001", "value": 2.3149}, {"id": "T002", "value": "Yes"}, {"id": "T003", "table": [["A", 512.38]]}, {"id": "T004", "value": 1}]}, open("outputs/results.json", "w"))`));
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
  assert.equal(steps, 7);
  assert.equal(await win.locator("#pdf, #pdf-pane, #sources-btn").count(), 0);
  for (let k = 0; k < steps; k++) {
    await win.locator("#route button").nth(k).click();
    await win.waitForFunction((n) => document.querySelectorAll("#route button")[n]?.classList.contains("on"), k);
    await win.waitForTimeout(800);
    await shot(`03-step-${k + 1}`);
  }

  step("targets: the reader with the cards aligned");
  await win.locator("#route button").nth(1).click();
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
  assert.equal(await win.locator(".al-lines path").count(), 0, "only the active or hovered card has a line");
  await win.locator(`.al-cards .al-card[data-id="T002"]`).hover();
  assert.ok(await win.locator(`.al-text [data-hid="${picks[1]}"]`).evaluate((e) => e.classList.contains("hot")), "hovering a card lights up its passage");
  assert.equal(await win.locator(".al-lines path").count(), 1);
  await win.locator(`.al-cards .al-card[data-id="T002"]`).scrollIntoViewIfNeeded();
  await shot("04a-targets-reader");

  step("targets: mark a sentence and add a target from it");
  const free = sents.find((id) => !picks.includes(id));
  await win.locator(`.al-text .sent[data-hid="${free}"]`).scrollIntoViewIfNeeded();
  await win.locator(`.al-text .sent[data-hid="${free}"]`).click();
  await win.waitForSelector(".al-bar:not([hidden])");
  await shot("04b-marked");
  // Cancel must close the dialog even while the required description is still empty.
  await win.click(".al-bar [data-act=add]");
  await win.waitForSelector(".dlg-wide [name=description]");
  await win.click(".dlg-wide button[value=cancel]");
  await win.waitForSelector(".dlg-wide", { state: "detached", timeout: 5000 });
  await win.click(".al-bar [data-act=add]");
  await win.waitForSelector(`.dlg-wide .picker input[data-node="${free}"]:checked`, { state: "attached" });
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

  step("analysis plan: the reader too");
  await win.locator("#route button").nth(2).click();
  await win.waitForSelector(".al-cards .al-card[data-id=A01]");
  await shot("04c-plan-reader");

  await win.locator("#route button").nth(6).click();
  await win.waitForSelector("#rp-report");
  step("report, ZIP and deposit (step 7)");
  await win.click("#rp-report");
  await win.waitForSelector("#rp-report-show", { timeout: 60_000 });
  await win.click("#rp-zip");
  await win.waitForSelector("#rp-zip-show", { timeout: 60_000 });
  await win.waitForSelector("#rp-deposit:not([disabled])", { timeout: 30_000 });
  const pilotCard = win.locator(".submit-card", { hasText: "Other pilots of this paper" });
  assert.match(await pilotCard.innerText(), /#7 by someone-else \(v2, 2026-11-03\) · 3 of 3 match/);
  await pilotCard.screenshot({ path: path.join(OUT, "04b-pilot-card.png") });
  const groups = await win.locator("[data-group]").evaluateAll((els) => els.map((e) => [e.dataset.group, e.checked]));
  assert.deepEqual(Object.fromEntries(groups), {}, "Paper sharing is decided when the archive is built; there are no inputs");
  const archiveCard = win.locator(".card", { hasText: "Package archive" });
  assert.match(await archiveCard.innerText(), /Open-access package/);
  await archiveCard.screenshot({ path: path.join(OUT, "04a-archive-access.png") });
  await win.fill("#rp-note", "Checked by the end-to-end test.");
  await shot("04-deposit-ready");
  await win.click("#rp-metadata");
  await win.waitForSelector(".dlg-wide textarea");
  const md = JSON.parse(await win.locator(".dlg-wide textarea").inputValue());
  assert.deepEqual(md.creators, [{ name: "Doe, Jane", orcid: "0000-0002-1825-0097" }]);
  assert.match(md.description, /end-to-end test/);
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
  assert.ok(zenodo.requests.filter((r) => r.path.startsWith("/api/deposit")).every((r) => r.auth === "Bearer test-token"));
  assert.match(await win.locator(".deposit.draft").innerText(), /10\.5072\/zenodo\.1000/);

  step("publish");
  await win.click(".deposit.draft button[data-action=publish]");
  await win.click(".dlg-confirm button[value=ok]");
  await win.waitForSelector(".deposit.published", { timeout: 30_000 });
  assert.equal(zenodo.depositions.get(dep.id).submitted, true);
  await shot("06-published");
  // Package files come with the media type they are served as (an SVG figure shows only as image/svg+xml).
  assert.match((await call("pkgFile", "/files/report.html")).type, /^text\/html/);

  step("an input added after the report: the report is stale; a pilot over 200 MiB passes without the inputs");
  // Incompressible (a random MiB, repeated), so the ZIP and the pilot's files really are over GitHub's 200 MiB.
  // Track B includes .dat in the execution evidence. Unknown extensions only invalidate the ZIP.
  const big = path.join(userData, "big-input.dat");
  const chunk = crypto.randomBytes(1024 ** 2);
  const fd = fs.openSync(big, "w");
  for (let i = 0; i < 205; i++) fs.writeSync(fd, chunk);
  fs.closeSync(fd);
  await call("upload", "inputs", { name: "big-input.dat", path: big });
  fs.rmSync(big);
  await win.reload();
  await win.waitForSelector("#rp-report");
  await win.waitForSelector("text=changed since this report was generated", { timeout: 60_000 });
  assert.match(await win.locator(".card", { hasText: "Package archive" }).innerText(), /regenerate it first, then recreate the ZIP/);
  await shot("06a-report-stale");
  await win.click("#rp-report");
  await win.waitForSelector("text=The package changed since the ZIP was made", { timeout: 60_000 });
  await win.click("#rp-zip");
  const pilot = win.locator(".submit-card", { hasText: "Pilot on GitHub" });
  const tooLarge = /must total at most 200 MiB/;
  await pilot.getByText(tooLarge).waitFor({ timeout: 180_000 });
  assert.ok(await win.locator("#rp-pilot").isDisabled());
  assert.equal(await win.locator("[data-group=inputs]").isChecked(), true, "the inputs are in by default");
  // Until the preview for the new choice is back, the card says so (and #rp-pilot waits): same task as the click.
  const pendingShown = await win.evaluate(() => {
    document.querySelector("[data-group=inputs]").click();
    return [...document.querySelectorAll(".submit-card")].some((c) => c.textContent.includes("Checking the files for this choice"));
  });
  assert.ok(pendingShown, "the pilot card waits for the preview of the new choice");
  assert.equal(await win.locator("[data-group=inputs]").isChecked(), false);
  await pilot.getByText("Licences: metadata").waitFor({ timeout: 120_000 });
  assert.doesNotMatch(await pilot.innerText(), tooLarge, "without the inputs the run is under the limit");
  await shot("06b-pilot-without-inputs");
  await win.locator("[data-group=inputs]").check();
  await pilot.getByText(tooLarge).waitFor({ timeout: 180_000 });
  assert.ok(await win.locator("#rp-pilot").isDisabled());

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
  // The check in the settings found 99.0.0: the starting screen says so, with the release page (no installing here).
  await win.waitForSelector("#update-banner:not([hidden])", { timeout: 10_000 });
  assert.match(await win.locator("#update-banner").innerText(), /ReproCrowd 99\.0\.0 is available/);
  assert.equal(await win.locator("#update-banner [data-upd=page]").isVisible(), true);
  await shot("08-library");
  await win.click("#update-banner [data-upd=dismiss]");
  assert.ok(await win.locator("#update-banner").isHidden(), "Later hides the update banner");

  step("new from file: a local Markdown paper is parsed, and needs a declaration before it is published");
  const paperMd = path.join(userData, "local-paper.md");
  fs.writeFileSync(paperMd, "# A Local Manuscript\n\n## Methods\n\nWe ran a t-test on 40 participants. Data are at https://osf.io/abcde/.\n\n## Results\n\nThe effect was 2.31.\n");
  await win.click("#file-btn");
  assert.match(await win.locator(".dlg-new").innerText(), /declare that you may share its results/);
  await win.fill(".dlg-new [name=file]", paperMd);
  await win.fill(".dlg-new [name=folder]", path.join(packagesRoot, "local-paper"));
  await Promise.all([win.waitForEvent("load"), win.click("#nf-create")]);
  await win.click('[data-add="recreation"]', { timeout: 90_000 }); // a new paper starts with no checks
  await Promise.all([win.waitForEvent("load"), win.click('[data-work="recreation"]')]);
  await win.waitForSelector("#route button", { timeout: 120_000 });
  const local = (await call("connect")).jats;
  assert.deepEqual((await P("/fulltexts")).data.map((f) => [f.reprocrowd.flavor, f.reprocrowd.origin.type]), [["md", "local"]]);
  assert.deepEqual((await P(`/extractions/${local}`)).data.sections.map((s) => s.title), ["Methods", "Results"]);
  await win.locator("#route button").nth(6).click();
  await win.waitForSelector("#rp-report");
  // both the Zenodo and the GitHub pilot card wait for the declaration for a paper from a local file
  const checklists = await win.locator(".checklist").allInnerTexts();
  assert.equal(checklists.length, 2, "the Zenodo and the GitHub pilot checklists");
  for (const t of checklists) assert.match(t, /Your declaration for the paper file/);
  assert.match(await win.locator(".submit-card", { hasText: "Paper source" }).innerText(), /permission to share this reproduction's results/);
  assert.equal(await win.locator("#rp-deposit:not([disabled]), #rp-pilot").count(), 0);
  await assert.rejects(call("depositPreview", { note: "" }), /paper_sharing_undeclared/);
  await shot("09-local-file-needs-declaration");

  step("library: sort and filter");
  await Promise.all([win.waitForEvent("load"), win.click("#library-btn")]);
  await win.waitForSelector("[data-lib=sort]");
  await win.selectOption("[data-lib=sort]", "name-desc");
  assert.equal(await win.locator("[data-lib=sort]").inputValue(), "name-desc", "the sort select shows the choice");
  await win.click("[data-lib=query]");
  await win.keyboard.type("zzz-no-such-package", { delay: 60 });
  await win.waitForSelector("#lib-count >> text=No reproductions match your filter");
  assert.equal(await win.evaluate(() => document.activeElement?.getAttribute("data-lib")), "query", "the filter box keeps focus while typing");
  assert.equal(await win.locator("[data-lib=query]").inputValue(), "zzz-no-such-package");
  await win.fill("[data-lib=query]", "");
  await win.waitForSelector(".pkg-card .badge.st-published", { timeout: 5_000 }); // the deposit badge survives a redraw
  await win.fill("[data-lib=query]", "hacking");
  await win.waitForSelector(".pkg-card");
  await Promise.all([win.waitForEvent("load"), win.evaluate(() => location.reload())]);
  await win.waitForSelector(".pkg-card", { timeout: 20_000 });
  assert.equal(await win.locator("[data-lib=query]").inputValue(), "hacking", "the filter text survives a reload in the same session");
  assert.equal(await win.locator("[data-lib=sort]").inputValue(), "name-desc", "the sort survives a reload");
  assert.equal(await win.evaluate(() => localStorage.getItem("reprocrowd.lib.prefs")?.includes("hacking")), false, "the filter text is not kept across launches");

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
  // The packages hold a few hundred MB (the large input): kept only when the check failed, to look into.
  if (!process.exitCode) fs.rmSync(userData, { recursive: true, force: true });
}
