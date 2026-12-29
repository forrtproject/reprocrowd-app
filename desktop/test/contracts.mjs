// Fast checks of model scoping and the local profile settings transaction. No Electron, processes or settings writes.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { build } from 'esbuild';
import { parse } from 'smol-toml';

async function load(file) {
  const bundled = await build({ entryPoints: [file], bundle: true, write: false, loader: { '.toml': 'text', '.gif': 'empty' }, format: 'esm', platform: 'node' });
  return import(`data:text/javascript;base64,${Buffer.from(bundled.outputFiles[0].text).toString('base64')}`);
}
async function loadMain(file, electron = {}) {
  const { createRequire } = await import('node:module');
  const bundled = await build({ entryPoints: [file], bundle: true, write: false, loader: { '.toml': 'text' }, format: 'cjs', platform: 'node', external: ['electron', 'electron-updater'] });
  const module = { exports: {} };
  const real = createRequire(import.meta.url);
  new Function('require', 'module', 'exports', bundled.outputFiles[0].text)((id) => id === 'electron' ? electron : id === 'electron-updater' ? {} : real(id), module, module.exports);
  return module.exports;
}
{
  const { changedCommands } = await loadMain('src/main/confirm.ts');
  const restrictions = '[agent.profiles.test]\nno_exec_argv = ["deny"]\nno_exec_env = { MODE = "safe" }';
  assert.deepEqual(changedCommands(restrictions, ''), [
    'agent.profiles.test.no_exec_argv = (removed)', 'agent.profiles.test.no_exec_env = (removed)',
  ]);
  assert.deepEqual(changedCommands(restrictions, restrictions), []);
  const off = '[run]\nenforce_sandbox = false';
  assert.deepEqual(changedCommands('run.enforce_sandbox = true', off), ['run.enforce_sandbox = false']);
  assert.deepEqual(changedCommands(off, ''), ['run.enforce_sandbox = (removed)']);
}
{
  const { packagePath } = await loadMain('src/main/api.ts', { app: { on() {} } });
  const check = sub => packagePath('/v1/packages/p', sub);
  for (const name of ["Figure 1 (main).png", "A!B'C*~.png", "Δ 10%.png"]) {
    assert.equal(check('/files/outputs/' + encodeURIComponent(name)), '/files/outputs/' + name);
  }
  for (const bad of ['../x', 'a/%2e%2E/x', '%2e/x', '.%2e/x', '%2F..%2Fx', 'x\\y', '%5c', '?x', '#x', '%00', '%0a', 'x\n', '%ff']) {
    assert.throws(() => check('/files/' + bad), /invalid package path/);
  }
  assert.equal(check('/%66ulltexts'), '/fulltexts');
  assert.equal(check(':preview'), ':preview');
}
{
  const { pilotPage, webPage } = await load('src/main/web-links.ts');
  for (const bad of ['file:///tmp/x', 'javascript:alert(1)', 'http://github.com/x', 'http://127.0.0.1.example/x', 'https://user@github.com/', 'invalid', null]) {
    assert.equal(webPage(bad), undefined);
  }
  for (const local of ['http://localhost:3000', 'http://127.0.0.1:8080', 'http://[::1]:8000']) {
    assert.equal(pilotPage(local + '/issue', local + '/api'), local + '/issue');
    assert.throws(() => pilotPage(local + '/issue'), /GitHub/);
    assert.throws(() => pilotPage(local + '/issue', 'http://localhost:1234'), /GitHub/);
  }
  assert.equal(pilotPage('https://github.com/o/r/issues/1#comment'), 'https://github.com/o/r/issues/1#comment');
  for (const api of ['https://api.git.example', 'https://git.example/api/v3']) {
    assert.equal(pilotPage('https://git.example/x', api), 'https://git.example/x');
    assert.throws(() => pilotPage('https://github.com/x', api), /GitHub/);
  }
  for (const bad of ['https://github.com.evil.test', 'https://github.com:8000', 'https://github.com@evil.test/', 'blob:https://github.com/x']) {
    assert.throws(() => pilotPage(bad), /GitHub/);
  }
}
{
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rc-settings-'));
  const settings = path.join(dir, 'settings.json');
  const secrets = path.join(dir, 'secrets.json');
  try {
    const { loadSettings, setSecret, getSecret, parseObject, writeJson, DEFAULTS } = await loadMain('src/main/settings.ts', {
      app: { getPath: () => dir },
      safeStorage: {
        isAsyncEncryptionAvailable: async () => true,
        encryptStringAsync: async s => Buffer.from(s),
        decryptStringAsync: async b => ({ result: b.toString() }),
      },
    });
    assert.deepEqual(loadSettings(), DEFAULTS);
    assert.deepEqual(fs.readdirSync(dir), []);
    for (const bad of ['null', '[]', '"a"', '{']) {
      assert.equal(parseObject(bad), null);
      fs.writeFileSync(settings, bad);
      assert.deepEqual(loadSettings(), DEFAULTS);
      assert.ok(fs.readdirSync(dir).some(f => f.startsWith('settings.json.corrupt-') && fs.readFileSync(path.join(dir, f), 'utf8') === bad));
    }
    const state = path.join(dir, 'ui-state', 'p.json');
    writeJson(state, { step: 1 });
    writeJson(state, { step: 2 });
    assert.throws(() => writeJson(state, { invalid: 1n }));
    assert.deepEqual(parseObject(fs.readFileSync(state, 'utf8')), { step: 2 });
    assert.deepEqual(fs.readdirSync(path.dirname(state)), ['p.json']);
    fs.writeFileSync(secrets, '{broken');
    await assert.rejects(setSecret('sandbox', 'first'), /corrupt/);
    const backup = fs.readdirSync(dir).find(f => f.startsWith('secrets.json.corrupt-'));
    assert.equal(fs.readFileSync(path.join(dir, backup), 'utf8'), '{broken');
    await Promise.all([setSecret('zenodo', 'prod'), setSecret('sandbox', 'test')]);
    assert.deepEqual(await Promise.all(['zenodo', 'sandbox'].map(getSecret)), ['prod', 'test']);
    await Promise.all([setSecret('sandbox', 'memory', { sessionOnly: true }), setSecret('zenodo', 'new')]);
    assert.equal(await getSecret('sandbox'), 'memory');
    assert.deepEqual(Object.keys(JSON.parse(fs.readFileSync(secrets, 'utf8'))), ['zenodo']);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
{
  const { windowsTerminalArgs } = await load('src/main/processes.ts');
  const exe = String.raw`C:\Program Files\GitHub CLI\gh.exe`;
  const args = windowsTerminalArgs([exe, 'auth', 'login']);
  assert.equal(args[args.indexOf('start') + 1], '""');
  assert.deepEqual(args.slice(-2), ['/k', `""${exe}" "auth" "login""`]);
}
globalThis.window = { reprocrowd: {} };
{
  const { notAsRecorded, skipped, watchFolder } = await load('src/main/watch.ts');
  assert.ok(skipped('recreation/.reprocrowd/libs/r/x') && skipped('inputs/renv/library/x') && skipped('.git'));
  assert.ok(!skipped('recreation/.reprocrowd/history/events.jsonl') && !skipped('inputs/libs/a.R') && !skipped('renv/activate.R'));
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'rc-watch-')));
  const write = (rel, text) => { fs.mkdirSync(path.dirname(path.join(root, rel)), { recursive: true }); fs.writeFileSync(path.join(root, rel), text); };
  write('inputs/a.csv', 'a');
  // What the package recorded while saving is the window's own change; other contents aren't.
  const sha = (text) => `sha256:${createHash('sha256').update(text).digest('hex')}`;
  write('own/datapackage.json', JSON.stringify({ resources: [{ path: 'targets.json', hash: sha('[1]'), bytes: 3 }, { path: 'actions.json', hash: sha('[1]'), bytes: 3 }, { path: 'gone.R', hash: sha(''), bytes: 0 }] }));
  write('own/targets.json', '[1]');
  write('own/actions.json', '[2]');
  assert.deepEqual(await notAsRecorded(path.join(root, 'own'), ['targets.json', 'actions.json', 'gone.R', 'new.R', 'datapackage.json', '.targets.json.ab12', '.reprocrowd/history/events.jsonl']), ['actions.json', 'gone.R', 'new.R']);
  assert.deepEqual(await notAsRecorded(root, ['inputs/a.csv']), ['inputs/a.csv'], 'without a manifest nothing is known');
  const saved = fs.statSync(path.join(root, 'own/targets.json')).mtimeMs;
  assert.deepEqual(await notAsRecorded(path.join(root, 'own'), ['targets.json'], saved), []);
  assert.deepEqual(await notAsRecorded(path.join(root, 'own'), ['targets.json'], Math.floor(saved)), [], 'saved within the same millisecond');
  assert.deepEqual(await notAsRecorded(path.join(root, 'own'), ['targets.json'], saved - 1), ['targets.json'], 'put back by somebody after the save');
  fs.rmSync(path.join(root, 'own'), { recursive: true });
  write('.reprocrowd/libs/r/pkg/x', '');
  const seen = new Set();
  let batches = 0;
  const until = async (rel) => {
    for (let i = 0; i < 100 && !seen.has(rel); i++) await new Promise((r) => setTimeout(r, 50));
    assert.ok(seen.has(rel), `no word of ${rel}`);
  };
  const stop = await watchFolder(root, (paths) => { batches++; paths.forEach((p) => seen.add(p)); }, { quietMs: 50, longestMs: 200 });
  assert.equal(typeof stop, 'function');
  write('inputs/a.csv', 'c');
  await until('inputs/a.csv');
  write('outputs/deep/b.txt', '1'); // a folder made while watching is watched too
  await until('outputs');
  await new Promise((r) => setTimeout(r, 300));
  write('outputs/deep/b.txt', '2');
  await until('outputs/deep/b.txt');
  write('.reprocrowd/libs/r/pkg/y', '');
  await new Promise((r) => setTimeout(r, 300));
  assert.ok(![...seen].some((p) => p.includes('libs/')));
  stop();
  await new Promise((r) => setTimeout(r, 100));
  const before = batches;
  write('inputs/a.csv', 'd');
  await new Promise((r) => setTimeout(r, 300));
  assert.equal(batches, before);
  assert.equal(await watchFolder(path.join(root, 'missing'), () => {}), false);
  // Simulate a watch that initially succeeded, then lost coverage. Even a subtree error must reach the page.
  const realWatch = fs.watch;
  const watchers = [];
  const notifications = [];
  try {
    fs.watch = (...args) => {
      const w = realWatch(...args);
      watchers.push(w);
      return w;
    };
    const close = await watchFolder(root, paths => notifications.push(paths));
    assert.equal(typeof close, 'function');
    watchers.at(-1).emit('error', new Error('lost watch'));
    close();
    assert.deepEqual(notifications, [null]);
  } finally {
    fs.watch = realWatch;
  }
  if (process.platform === 'linux') {
    // Delay the delete lookup until after a second rename signals that the directory is back.
    const realStat = fs.promises.lstat;
    const inputs = path.join(root, 'inputs');
    const opened = new Map();
    let release, stopWatching;
    try {
      fs.watch = (dir, ...args) => {
        const watcher = realWatch(dir, ...args);
        opened.set(dir, watcher);
        return watcher;
      };
      stopWatching = await watchFolder(root, () => {});
      const original = opened.get(inputs);
      let lookups = 0;
      fs.promises.lstat = async (file, ...args) => {
        if (file === inputs && ++lookups === 1) {
          await new Promise(resolve => { release = resolve; });
          throw Object.assign(new Error('gone'), { code: 'ENOENT' });
        }
        return realStat(file, ...args);
      };
      const tick = () => new Promise(resolve => setImmediate(resolve));
      opened.get(root).emit('change', 'rename', 'inputs');
      await tick();
      opened.get(root).emit('change', 'rename', 'inputs');
      await tick();
      assert.equal(lookups, 1, 'a previous lookup for this path is still pending');
      release();
      for (let i = 0; i < 100 && opened.get(inputs) === original; i++) await new Promise(r => setTimeout(r, 10));
      assert.notEqual(opened.get(inputs), original, 'the replacement has its own watch');
    } finally {
      release?.();
      stopWatching?.();
      fs.watch = realWatch;
      fs.promises.lstat = realStat;
    }
    const dir = path.join(root, 'package');
    fs.mkdirSync(dir);
    const events = [];
    const close = await watchFolder(dir, paths => events.push(paths));
    fs.renameSync(dir, dir + '-old');
    fs.mkdirSync(dir);
    for (let i = 0; i < 100 && !events.includes(null); i++) await new Promise(r => setTimeout(r, 50));
    close();
    assert.ok(events.includes(null), 'replacing the open folder must invalidate the old watch');
  }
  fs.rmSync(root, { recursive: true, force: true });
}
{
  const { host } = await load('src/renderer/api.ts');
  let notify, focus;
  const events = [];
  window.reprocrowd.onFilesChanged = fn => { notify = fn; };
  window.addEventListener = (name, fn) => { if (name === 'focus') focus = fn; };
  window.reprocrowd.call = async () => ({ ok: true });
  await host.watch(null, paths => events.push(paths));
  focus();
  notify(['Snakefile']);
  notify(null);
  focus();
  assert.deepEqual(events, [[], ['Snakefile'], null, null]);
  window.reprocrowd.call = async () => ({ ok: false });
  await host.watch(null, paths => events.push(paths));
  focus();
  assert.equal(events.at(-1), null);
  delete window.addEventListener;
  delete window.reprocrowd.onFilesChanged;
  delete window.reprocrowd.call;
}
{
  // Exercise the real refresh loop with a fixed manifest and no DOM. Only the file notification can
  // invalidate the script preview, even if a run starts and stops in the meantime.
  const { Wizard } = await load('src/renderer/repro/wizard.ts');
  const { forPackage } = await load('src/renderer/api.ts');
  let ai = { tasks: { extraction: { choice: null, source: 'default', outdated: [] }, coding: { choice: null, source: 'default', outdated: [] } } }, bars = 0;
  const wizard = new Wizard({ pkg: forPackage('p1'), stagesContainer: { addEventListener() {} }, autoContainer: {}, onStages() {}, summary: () => ({ track: 'recreation' }),
    refreshAi: async () => ai, onAi: () => bars++ });
  const drawn = [];
  const stage = index => ({
    index, open: true, loaded: true, running: new Set(), saves: 0,
    async render(quiet) { assert.ok(quiet); drawn.push(index); },
  });
  const stages = Array.from({ length: 7 }, (_, i) => stage(i));
  Object.assign(wizard, { stages, autoHost: stage(-1), auto: { active: false }, syncStages() {}, followingFiles: true });
  let reads = 0;
  const replies = {
    '/manifest': { resources: [{ path: 'Snakefile', hash: 'unchanged', reprocrowd: { kind: 'script' } }] },
    '/jobs': [], '/automation': null, '/targets': [], '/actions': [], '/provenance': null,
  };
  let saves = 0;
  window.reprocrowd.call = async (_method, [, method, , route]) => {
    if (method === 'saves') return { ok: saves };
    if (route === '/manifest') reads++;
    return { ok: { data: replies[route] } };
  };
  window.setTimeout = setTimeout;
  await wizard.refreshStates();
  assert.deepEqual(drawn, []);
  // Other AI settings redraw the provider line and what names the provider, once.
  ai = { tasks: { ...ai.tasks, coding: { choice: { profile: 'other', model: 'm', effort: 'high' }, source: 'fixed', outdated: [] } } };
  await wizard.refreshStates();
  await wizard.refreshStates();
  assert.deepEqual(drawn.splice(0).sort(), [-1, 0, 1, 2, 3, 4, 5, 6].sort());
  assert.equal(bars, 1);
  // A stage that was loading while the window saved something can't tell whether it shows it.
  saves = 1;
  stages[1].seen = undefined;
  await wizard.refreshStates();
  assert.deepEqual(drawn.splice(0), [1]);
  stages[1].saves = 1;
  await wizard.refreshStates();
  assert.deepEqual(drawn, []);
  await wizard.filesChanged(['Snakefile']);
  assert.deepEqual(drawn.splice(0), [-1, 3, 4, 5, 6]);
  wizard.auto.active = true;
  await wizard.filesChanged(['targets.json']);
  assert.deepEqual(drawn, []);
  wizard.auto.active = false;
  await wizard.refreshStates();
  assert.deepEqual(drawn.splice(0), [-1, 1, 2, 3, 4, 5, 6]);
  replies['/jobs'] = [{ id: 'one', type: 'run', status: 'running' }];
  await wizard.filesChanged(['jobs/one.json']);
  drawn.length = 0;
  await wizard.filesChanged(['_targets.R']);
  assert.deepEqual(drawn, []);
  replies['/jobs'][0].status = 'succeeded';
  await wizard.refreshStates(); // job poll, no more file events
  assert.deepEqual(drawn.splice(0), [-1, 3, 4, 5, 6]);
  await wizard.refreshStates();
  assert.deepEqual(drawn, []);
  stages[2].running.add('save');
  await wizard.filesChanged(['actions.json']);
  await wizard.filesChanged(['report.html']);
  assert.deepEqual(drawn, []);
  stages[2].running.clear();
  await wizard.refreshStates();
  assert.deepEqual(drawn.splice(0), [-1, 2, 3, 4, 5, 6]);

  // A burst during a slow redraw gets one trailing pass, starting with the earliest affected stage.
  const before = reads;
  const render = stages[6].render;
  stages[6].render = async quiet => {
    stages[6].render = render;
    await render(quiet);
    for (const file of ['outputs/results.json', 'Snakefile', 'verdict.json']) void wizard.filesChanged([file]);
    assert.equal(reads, before + 1);
  };
  await wizard.filesChanged(['report.html']);
  assert.equal(reads, before + 2);
  assert.deepEqual(drawn.splice(0), [-1, 6, -1, 3, 4, 5, 6]);
  stages[2].open = false;
  for (const paths of [null, ['unexpected.txt'], ['']]) {
    await wizard.filesChanged(paths);
    assert.deepEqual(drawn.splice(0), [-1, 0, 1, 3, 4, 5, 6]);
  }
  wizard.assessmentOnly = true;
  wizard.stages = [stages[0]];
  wizard.autoHost.open = false;
  await wizard.filesChanged(['descriptive.json']);
  assert.deepEqual(drawn, [0]);
  delete window.reprocrowd.call;
  delete window.setTimeout;
}
{
  const { AutomationPanel } = await load('src/renderer/repro/automation.ts');
  const { forPackage } = await load('src/renderer/api.ts');
  const pkg = forPackage('p1');
  const panel = new AutomationPanel({ originalCode: false, pkg, app: { pkg, state: {}, jats: () => null } });
  assert.match(panel.html(), /id="auto-revisions".*min="0" max="5".*value="2"/);
  panel.maxRevisions = 0;
  assert.equal(panel.request('start', true).max_revisions, 0);
  assert.equal(panel.request('resume', true).max_revisions, undefined);
  assert.equal(panel.request('start', true).targets_recipe, null);
  assert.equal(panel.request('start', true).select_passages, true);
  assert.match(panel.html(), /id="auto-passages" type="checkbox" checked/);
  panel.selectPassages = false;
  assert.equal(panel.request('start', true).select_passages, false);
  assert.match(panel.html(), /<summary>Optional searches<\/summary>/);
  panel.searchesOpen = true;
  assert.match(panel.html(), /<details id="auto-searches" open>/);
  for (const [field, option, id] of [
    ['linkSameResults', 'link_same_results', 'auto-same-results'],
    ['findStepSettings', 'find_step_settings', 'auto-step-settings'],
    ['findMainClaims', 'find_main_claims', 'auto-main-claims'],
  ]) {
    assert.equal(panel.request('start', true)[option], true);
    assert.ok(panel.html().includes(`id="${id}" type="checkbox" checked`));
    assert.ok(panel.html().includes(`aria-describedby="${id}-help"`));
    panel[field] = false;
    assert.equal(panel.request('start', true)[option], false);
    assert.equal(option in panel.request('resume', true), false);
    assert.ok(!panel.html().includes(`id="${id}" type="checkbox" checked`));
  }
  assert.equal(panel.request('start', true).compare_figures, false);  // off until asked for
  assert.match(panel.html(), /id="auto-figures" type="checkbox"  /);
  panel.compareFigures = true;
  assert.equal(panel.request('start', true).compare_figures, true);
  assert.match(panel.html(), /id="auto-figures" type="checkbox" checked/);
  assert.equal('select_passages' in panel.request('resume', true), false);
  assert.doesNotMatch(panel.html(), /id="auto-passages" type="checkbox" checked/);
  assert.equal('targets_recipe' in panel.request('resume', true), false);  // the pass keeps its choice
  const target = { task: 'targets', name: 'targets/example', description: 'One <result>', default: true };
  const action = { task: 'actions', name: 'actions/steps', description: 'Preparation', default: true };
  let registry = [target, { ...target, name: 'targets/second', default: false }, action];
  window.reprocrowd.call = async (method, args) => {
    if (method === 'service' && args[0] === '/v1/recipes') return { ok: registry };
    if (method === 'service' && args[0] === '/v1/templates') return { ok: [] };
    assert.deepEqual([method, ...args.splice(0, 2)], ['package', 'p1', 'pkg']);
    const data = { '/automation': null, '/script': { template: null }, '/provenance': { mode: 'not_run', components: Object.fromEntries(['inputs', 'extraction', 'code', 'run', 'report'].map(k => [k, { status: 'not_run' }])) } };
    assert.ok(args[1] in data);
    return { ok: { data: data[args[1]] } };
  };
  await panel.load();
  assert.match(panel.html(), /Automatic<\/option>/);
  assert.match(panel.html(), /One &lt;result&gt;/);
  assert.match(panel.html(), /value="targets\/second"/);
  assert.match(panel.html(), /Preparation/);
  panel.targetsRecipe = target.name;
  panel.actionsRecipe = action.name;
  assert.equal(panel.request('start', true).targets_recipe, target.name);
  assert.equal(panel.request('start', true).actions_recipe, action.name);
  assert.equal('actions_recipe' in panel.request('resume', true), false);
  assert.match(panel.html(), /<option value="targets\/[^"]+" selected>/);
  const original = new AutomationPanel({ originalCode: true, pkg, app: panel.w.app });
  await original.load();
  assert.doesNotMatch(original.html(), /actions\/steps/);
  assert.equal('actions_recipe' in original.request('start', true), false);
  const { definition, recipePicker } = await load('src/renderer/repro/recipes.ts');
  const manual = recipePicker(panel.recipes, 'actions', '');
  assert.doesNotMatch(manual, /Automatic|targets\//);
  assert.match(manual, /value="actions\/steps" selected/);
  const files = definition({ ...action, prompt: '<script>', schema_text: 'a & b', adapter_source: 'def convert()' });
  assert.match(files, /&lt;script&gt;/);
  assert.match(files, /a &amp; b/);
  assert.match(files, /def convert/);
  registry = [{ ...target, name: 'targets/replacement' }, { ...action, name: 'actions/other' }];
  await panel.load();
  assert.match(panel.html(), /targets\/replacement/);
  assert.doesNotMatch(panel.html(), /targets\/example|actions\/steps/);
  assert.equal(panel.request('start', true).targets_recipe, null);
  assert.equal(panel.request('start', true).actions_recipe, undefined);
  delete window.reprocrowd.call;
  assert.doesNotMatch(new AutomationPanel({ originalCode: true }).html(), /auto-revisions|auto-template|auto-same-results|auto-step-settings/);
  assert.match(new AutomationPanel({ originalCode: true }).html(), /id="auto-main-claims"/);
  // the form of the analysis code: the workflow's default is preselected, and a script the package has is kept
  const template = (id, label, usable, automatic) => ({ id, label, command: `${id}-program run`, usable, automatic });
  panel.templates = [template('snakemake', 'Python Snakemake pipeline', false, false), template('targets', 'R targets pipeline', true, true)];
  assert.match(panel.html(), /id="auto-template"[^>]*><option value="targets" selected >R targets pipeline<\/option>/);
  assert.match(panel.html(), /value="snakemake"  disabled>Python Snakemake pipeline \(snakemake-program not found\)/);
  assert.equal(panel.request('start', true).template, undefined);
  // without R, Snakemake is the default; targets stays listed first, as unavailable
  panel.templates = [template('snakemake', 'Python Snakemake pipeline', true, true), template('targets', 'R targets pipeline', false, false)];
  assert.match(panel.html(), /<option value="targets"  disabled>R targets pipeline \(targets-program not found\)<\/option><option value="snakemake" selected >/);
  panel.templates = [template('snakemake', 'Python Snakemake pipeline', true, false), template('targets', 'R targets pipeline', true, true)];
  panel.template = 'snakemake';
  assert.match(panel.html(), /value="snakemake" selected/);
  assert.equal(panel.request('start', true).template, 'snakemake');
  panel.scriptTemplate = 'targets';
  assert.match(panel.html(), /id="auto-template" disabled.*value="targets" selected.*already has an analysis script/s);
  assert.equal(panel.request('start', true).template, undefined);
  panel.state = { status: 'running', stage: 'revision' };
  assert.match(panel.html(), /id="auto-show" data-step="4">Show progress/);
  panel.state = { status: 'running', stage: 'correction' };
  assert.match(panel.html(), /id="auto-show" data-step="4">Show progress/);
}
{
  const { loadUiState } = await load('src/renderer/state.ts');
  const units = (compare) => loadUiState({ compare }).compare;
  assert.deepEqual(units({ rounding: 2, threshold: 1 }), { rounding: 2, partial_units: 5 });  // saved by an earlier version, which had a percentage
  assert.deepEqual([0, 3, '4', 12, -1, '', 'x', null].map((v) => units({ partial_units: v }).partial_units), [0, 3, 4, 9, 0, 5, 5, 5]);
  const { compareHtml, sortedRows, unitsText } = await load('src/renderer/repro/run.ts');
  const row = { type: 'number', status: 'partial', units_off: 1, quantum: -2, expected_text: '0.50' };
  assert.equal(unitsText(row, 'reported'), 'off by 1 in the last digit');
  assert.equal(unitsText({ ...row, status: 'rounding_match' }, 'reported'), 'off by 1 in the last digit');
  assert.equal(unitsText({ ...row, type: 'table', units_off: 4 }, 'reported'), 'off by up to 4 in the last digit');
  assert.equal(unitsText(row, 3), 'off by 1 in decimal 3');
  assert.equal(unitsText({ ...row, status: 'match', units_off: 0 }, 'reported'), '');
  const result = (target, absolute_error, relative_error, units_off) => ({ ...row, target, absolute_error, relative_error, units_off, refs: [], description: '', reproduced_text: '' });
  const rows = [result('T001', 0.01, 2, 1), result('T002', null, null, null), result('T003', 1234.5, 1, 9), result('T004', 0.02, null, 2)];
  const order = (key, dir) => sortedRows(rows, { key, dir }).map((r) => r.target).join(' ');
  assert.equal(order('absolute_error', 'descending'), 'T003 T004 T001 T002');
  assert.equal(order('absolute_error', 'ascending'), 'T001 T004 T003 T002');  // no error: last either way
  assert.equal(order('relative_error', 'descending'), 'T001 T003 T002 T004');
  assert.equal(order('id', 'descending'), 'T004 T003 T002 T001');
  assert.deepEqual(sortedRows([result('T1000'), result('T200')], { key: 'id', dir: 'ascending' }).map((r) => r.target), ['T200', 'T1000']);
  const table = compareHtml({ rows, settings: { rounding: 'reported', partial_units: 5 }, summary: {}, output_errors: [] }, [], undefined, [], { key: 'units_off', dir: 'descending' });
  assert.deepEqual([...table.matchAll(/<tbody data-row="(\w+)">/g)].map((m) => m[1]), ['T003', 'T004', 'T001', 'T002']);
  assert.match(table, /<th data-sort="units_off" aria-sort="descending"><button type="button"/);
  assert.ok(table.includes('<td class="num">1,235</td>'));  // as absolute_text() in the backend
  assert.ok(table.includes('<td class="num">0.02</td><td class="num">—</td>'));  // no % error when the paper prints 0
  assert.equal(table.match(/aria-sort/g).length, 1);
  assert.match(table, /<td class="num">1,235<\/td><td class="num">1.00%<\/td>/);
}
const { statusBadge } = await load('src/renderer/repro/jobs.ts');
const agent = { type: 'original_code_assist', status: 'succeeded', request: { model: 'sonnet' } };
assert.match(statusBadge({ ...agent, model_used: 'claude-sonnet-5-5' }), /claude-sonnet-5-5 \(requested sonnet\)/);
assert.match(statusBadge({ ...agent, type: 'codegen' }), /requested sonnet/);
assert.match(statusBadge({ ...agent, model_used: '<model>', request: {} }), /&lt;model&gt; \(requested CLI default\)/);
assert.doesNotMatch(statusBadge({ ...agent, type: 'run' }), /sonnet|model/);
// The backend decides vetted and mismatch; the badge only states them.
const opus = { list_version: '2026-12-19', requested: 'opus', reported: 'claude-opus-5-5', mismatch: false, vetted: true, entry: 'opus' };
assert.match(statusBadge({ ...agent, request: { model: 'opus' }, model_used: 'claude-opus-5-5', vetting: opus }), /vetted model \(list 2026-12-19\)/);
assert.match(statusBadge({ ...agent, model_used: 'claude-haiku-5-5', vetting: { ...opus, requested: 'sonnet', reported: 'claude-haiku-5-5', mismatch: true, vetted: false, entry: null } }),
  /not on the vetted-model list \(2026-12-19\); the CLI reported claude-haiku-5-5, not the requested sonnet/);
assert.match(statusBadge(agent), /not checked against the vetted-model list/);  // a job recorded before the list
for (const [status, label] of [["meets", "meets provisional benchmark"], ["below", "below benchmark"], ["unknown", "no comparable benchmark available"]]) {
  const vetting = { status, effort: "medium", list_version: "fixture", mismatch: true,
    benchmark: { source: 'fixture"<tag>', index_version: "1", extract_date: "2026-01-01", reference: "ref", reference_effort: "medium" } };
  const badge = statusBadge({ ...agent, vetting });
  assert.ok(badge.includes(`effort medium · ${label} (list fixture) · model mismatch`));
  const note = badge.match(/<button type="button" class="model-benchmark" popovertarget="([^"]+)" aria-describedby="\1">Advisory only<\/button>/);
  assert.ok(note && badge.includes(`id="${note[1]}" class="benchmark-note" popover>`));
  assert.match(badge, /All models remain usable.*no effect on the verdict.*unknown.*has not endorsed/s);
  assert.ok(!statusBadge({ ...agent, vetting }).includes(`id="${note[1]}"`));
  assert.ok(badge.includes("fixture&quot;&lt;tag&gt;") && !badge.includes("<tag>"));
}
{
  const { additionalFiles, mappingLabel } = await load('src/renderer/repro/mappings.ts');
  const cell = { row: "reading", col: "estimate", artifact_relpath: "report.html", table_index: 1 };
  const terms = [{ cell }, { cell: { ...cell, artifact_relpath: "means.csv" } }, { console: { pattern: "^x=(.+)$" } }];
  const mapping = { kind: "derived_value", artifact_relpath: "means.csv", selector: { terms } };
  assert.deepEqual(additionalFiles(mapping), ["report.html", "stdout.log"]);
  const conditions = [{ left: cell, op: ">", right: { terms } }];
  assert.equal(mappingLabel(mapping), "Linear combination");
  for (const [aggregate, label] of [["min", "Minimum"], ["max", "Maximum"], ["count", "Count of true conditions"]]) {
    const selector = aggregate === "count" ? { aggregate, conditions } : { aggregate, operands: [cell, terms[2]] };
    assert.deepEqual(additionalFiles({ ...mapping, selector }), ["report.html", "stdout.log"]);
    assert.equal(mappingLabel({ ...mapping, selector }), label);
  }
  assert.deepEqual(additionalFiles({ ...mapping, kind: "categorical_predicate", selector: { outcomes: [{ conditions }] } }),
    ["report.html", "stdout.log"]);
}
const { checkedCounts } = await load('src/renderer/repro/original-code.ts');
assert.equal(checkedCounts({verified: 2, verified_within_rounding: 1, failed_verification: 1, unverifiable_blocked: 1, different_specification: 1}),
  '3 of 4 checked results reproduced · 1 did not reproduce · 2 not checked');

// The OpenAlex abstract is part of the reader's text only where the paper's own text has none; saved view settings.
{
  const { readerDoc } = await load('src/renderer/paper.ts');
  const meta = { abstract_inverted_index: { We: [0], 'asked.': [1] } };
  const titles = (title) => readerDoc({ sections: [{ id: 's', title, level: 1, paragraphs: [] }], figures: [], tables: [] }, meta).sections.map((s) => s.title);
  assert.deepEqual(titles('Methods'), ['Abstract', 'Methods']);
  assert.deepEqual(titles('Abstract'), ['Abstract']);
  assert.deepEqual(readerDoc(undefined, meta).sections[0].paragraphs[0].sentences, [{ id: 'm-abs0', text: 'We asked.' }]); // also without a document
  const { loadUiState } = await load('src/renderer/state.ts');
  const text = (s) => Object.values(loadUiState(s).readerText);
  assert.deepEqual([undefined, { layout: 2, readerText: 'full' }, { layout: 3, readerText: { targets: 'full', actions: 'x' } }].map(text),
    [['focused', 'focused'], ['focused', 'focused'], ['full', 'focused']]);
  const views = (s) => Object.values(loadUiState(s).curationView);
  assert.deepEqual([{ layout: 2, curationView: 'table' }, { layout: 2, curationView: 'reader' }, { layout: 3, curationView: { targets: 'reader' } }].map(views), [['table', 'table'], ['list', 'list'], ['reader', 'list']]);
  assert.deepEqual([{}, { runMode: 'full' }, { runMode: 'x' }].map((s) => loadUiState(s).runMode), [null, 'full', null]);
}

// Focused view: every heading, the quoted passages with a sentence of context each side, and gaps for the rest.
{
  const { focusPlan, LOOSE } = await load('src/renderer/repro/focus.ts');
  const paragraph = (id, ...texts) => ({ id, sentences: texts.map((text, i) => ({ id: `${id}.s${i + 1}`, text })) });
  const full = (id, n) => paragraph(id, ...Array.from({ length: n }, (_, i) => `This is sentence ${i + 1}.`));
  const float = (id, label, section) => ({ id, label, section, caption: [{ id: `${id}.c1`, text: 'A caption.' }], rows: [] });
  const doc = {
    sections: [
      { id: 'intro', title: 'Introduction', level: 1, paragraphs: [full('i1', 2), full('i2', 3)] },
      { id: 'methods', title: 'Methods', level: 1, paragraphs: [] },
      { id: 'people', title: 'Participants', level: 2, paragraphs: [full('m1', 3), full('m2', 3)] },
      { id: 'results', title: 'Results', level: 1, paragraphs: [full('r1', 4)] },
    ],
    figures: [float('f1', 'Figure 1', 'results'), float('f9', '', null)],
    tables: [float('t1', 'Table 1', 'results'), float('t2', 'Table 2', 'results')],
  };
  // one line per element: "# heading", "quoted", "(context)", "[float]", the text of a gap ("v" once expanded)
  const show = (ids, expanded, d = doc) => focusPlan(d, ids, new Set(expanded)).map((n) =>
    n.type === 'heading' ? `# ${n.id}` : n.type === 'float' ? `[${n.id}]` : n.type === 'gap' ? `${n.expanded ? 'v ' : ''}${n.text}` : n.role === 'quoted' ? n.id : `(${n.id})`);
  const skippedIntro = ['# intro', '⋯ 5 sentences in 2 paragraphs'];
  const skippedPeople = ['# people', '⋯ 6 sentences in 2 paragraphs'];
  const skippedEnd = ['# results', '⋯ 4 sentences, Figure 1, Table 1, Table 2', `# ${LOOSE}`, '⋯ 1 figure'];

  // nothing quoted: all headings, also of sections without text
  assert.deepEqual(show([]), [...skippedIntro, '# methods', ...skippedPeople, ...skippedEnd]);
  // context crosses a paragraph, but no heading
  assert.deepEqual(show(['m1.s3']), [...skippedIntro, '# methods', '# people', '⋯ 1 sentence', '(m1.s2)', 'm1.s3', '(m2.s1)', '⋯ 2 sentences', ...skippedEnd]);
  assert.deepEqual(show(['m2.s3']), [...skippedIntro, '# methods', '# people', '⋯ 4 sentences in 2 paragraphs', '(m2.s2)', 'm2.s3', ...skippedEnd]);
  // windows merge, and a quoted sentence is never only context; ids not in the text are ignored
  assert.deepEqual(show(['i1.s1', 'i1.s2', 'i2.s2', 'elsewhere']).slice(0, 6), ['# intro', 'i1.s1', 'i1.s2', '(i2.s1)', 'i2.s2', '(i2.s3)']);
  // a quoted paragraph quotes its sentences; a quoted section only has its heading
  assert.deepEqual(show(['i1', 'people']).slice(0, 7), ['# intro', 'i1.s1', 'i1.s2', '(i2.s1)', '⋯ 2 sentences', '# methods', '# people']);
  // a table, or a caption, shows the whole table or figure and no neighbours
  assert.deepEqual(show(['t1', 'f9.c1']).slice(-6), ['# results', '⋯ 4 sentences, Figure 1', '[t1]', '⋯ Table 2', `# ${LOOSE}`, '[f9]']);
  // many figures and tables are counted
  assert.deepEqual(show([], [], { sections: [], figures: ['a', 'b', 'c'].map((x) => float(x, x, null)), tables: [float('d', 'd', null)] }), [`# ${LOOSE}`, '⋯ 3 figures, 1 table']);
  // an expanded gap lists what it holds, in reading order
  const gap = focusPlan(doc, [], new Set(['gap:r1.s1'])).find((n) => n.id === 'gap:r1.s1');
  assert.deepEqual([gap.expanded, gap.ids], [true, ['r1.s1', 'r1.s2', 'r1.s3', 'r1.s4', 'f1', 't1', 't2']]);
  assert.equal(show([], ['gap:i1.s1'])[1], 'v ⋯ 5 sentences in 2 paragraphs');
  // fragments get one sentence more on their open side, never more than two in all
  const cut = (...texts) => ({ sections: [{ id: 's', title: '', level: 1, paragraphs: [paragraph('p', ...texts)] }], figures: [], tables: [] });
  assert.deepEqual(show(['p.s4'], [], cut('One is here.', 'and used groups A,', 'and also group B.', 'Quoted.', 'It was (M', '= 2) and', 'then it ended.')),
    ['# s', '⋯ 1 sentence', '(p.s2)', '(p.s3)', 'p.s4', '(p.s5)', '(p.s6)', '⋯ 1 sentence']);
  assert.deepEqual(show(['p.s4'], [], cut('One is here.', 'It was high.', '(M = 2, SD = 1)', 'Quoted.')), ['# s', '⋯ 1 sentence', '(p.s2)', '(p.s3)', 'p.s4']);
}
// A model's advice on a figure is marked as such, says when it is out of date and is escaped.
const { adviceHtml } = await load('src/renderer/repro/run.ts');
assert.equal(adviceHtml(undefined), '');
const advice = adviceHtml({ target: 'T001', judgement: 'differs', differences: ['<b>Panel B</b> has fewer points'], confidence: 'low', summary: 'One panel differs.', model: 'm', stale: true });
for (const part of ['AI advice: differs', 'Out of date', '&lt;b&gt;Panel B', "doesn't count as a match"]) assert.ok(advice.includes(part), part);
assert.ok(!adviceHtml({ target: 'T001', judgement: 'looks_same', differences: [], confidence: 'high', summary: 'Same.', model: 'm', stale: false }).includes('Out of date'));
// How well the paper specifies the steps: a step's badge is its least certain decision, in words, and what people type is checked.
{
  const { flagsOf, settingsHtml, settingsSummary, formProblem, formBody } = await load('src/renderer/repro/step-settings.ts');
  const setting = (id, label, actions, more = {}) => ({ id, label, actions, aspect: 'test', question: `Which <i>${id}</i>?`, options: [], targets: [], reviewed: false, changed_steps: [], assumptions: [], ...more });
  const said = { text: 'blanks are zero', path: 'analysis.py', line: 7, action: 'A01' };
  const r = { settings: [setting('S001', 'unspecified', ['A01', 'A02'], { options: ['Welch', 'Student'] }), setting('S002', 'assumed', ['A01'], { value: 'x', chosen_by: 'agent', assumptions: [said] }),
      setting('S003', 'unambiguous', ['A03'], { value: 'paired', stated: { ref: { extraction: 'e', id: 'sec2.p1.s2' }, quote: 'a paired t-test' } })],
    removed: [setting('S004', 'unspecified', ['A01'])], steps: { A01: 'unspecified', A02: 'unspecified', A03: 'unambiguous' }, unpredicted: [{ ...said, text: 'rows are people' }], stale: true, changed_steps: ['A02'], search: { call: 'c', model: 'm', recipe: 'r', found_at: '' } };
  assert.deepEqual(['A01', 'A03', 'A09'].map((a) => flagsOf(r, a).map((f) => [f.key, f.label])), [[['unspecified', '1 unspecified']], [['unambiguous', 'unambiguous']], []]);
  assert.deepEqual(flagsOf(undefined, 'A01'), []);
  assert.equal(settingsSummary(r), '1 unspecified · 1 assumed · 1 unambiguous');
  const o = { open: true, busy: false, only: null, steps: ['A01', 'A02', 'A03'].map((id) => ({ id, summary: `Step ${id}` })) };
  const html = settingsHtml(r, o);
  for (const part of ['Which &lt;i&gt;S001', 'data-option="1"', 'The coding agent assumed: <b>blanks are zero</b>', '“a paired t-test”', '1 step new or changed since the search', 'rows are people', 'data-ss="restore"']) assert.ok(html.includes(part), part);
  const only = settingsHtml(r, { ...o, only: 'assumed' });
  assert.ok(only.includes('data-setting="S002"') && !only.includes('data-setting="S001"') && !only.includes('rows are people'));
  assert.equal(settingsHtml({ ...r, settings: [] }, { ...o, steps: [] }), '');
  const form = { actions: ['A01'], aspect: 'test', question: ' Which? ', settled: 'open', value: 'Welch', detail: '', quote: 'a paired', passage: ' s1 ' };
  assert.equal(formProblem(form), '');
  assert.deepEqual(formBody(form, 'e'), { actions: ['A01'], aspect: 'test', question: 'Which?', detail: null, value: null, stated: null });
  assert.deepEqual(formBody({ ...form, settled: 'stated' }, 'e').stated, { ref: { extraction: 'e', id: 's1' }, quote: 'a paired' });
  assert.ok(['question', 'value'].every((k) => formProblem({ ...form, settled: 'chosen', [k]: ' ' })) && formProblem({ ...form, actions: [] }) && formProblem({ ...form, settled: 'stated', passage: '' }));
}

// Same results: contradictions are shown first and named, uncertain groups can be decided, and the paper's words are escaped.
{
  const { sameResultsHtml, summaryText, alsoHtml, parseKeys, decisionOf } = await load('src/renderer/repro/same-results.ts');
  const number = (key, printed, more = {}) => ({ key, target: key.slice(0, 4), part: 0, printed, description: `About ${key}`, place: 'Results', ...more });
  const group = (agreement, quantity, ...members) => ({ members, quantity, by_person: false, agreement, conflicts: [] });
  const cell = number('T006[3,1]', '8.95', { row: 3, col: 1, place: 'Table 2' });
  const same = { linked: [group('rounded', '<b>Change</b>', number('T001', '8.9'), cell), group('conflict', 'Share', number('T002', '48.2'), number('T003', '8.2'), number('T004', '48.2'))],
    unsure: [group('same', null, number('T005', '0.01', { comparator: '<' }), number('T007', '0.01'))], separated: [['T001', 'T008']], stale: true, changed_targets: ['T009'], numbers: 9, search: { call: 'c', model: 'm', recipe: 'r', found_at: '' } };
  assert.equal(summaryText(same), '2 results printed more than once · 1 with values that differ · 1 uncertain');
  const html = sameResultsHtml(same, true, false);
  assert.ok(html.indexOf('Share') < html.indexOf('&lt;b&gt;Change') && html.indexOf('Uncertain') < html.indexOf('Share'));
  for (const part of ['values differ', '1 target new or changed since the search', '&lt; 0.01', 'data-list="linked" data-index="1"', 'Table 2, About T006[3,1]', 'T001 and T008']) assert.ok(html.includes(part), part);
  assert.equal(html.match(/data-sr="split"/g).length, 3);  // only where separating one number leaves a link
  assert.equal(sameResultsHtml({ ...same, separated: [], numbers: 1 }, true, false), '');
  assert.ok(alsoHtml(same, 'T001').includes('8.95') && alsoHtml(same, 'T002').includes('values differ') && alsoHtml(same, 'T005') === '' && alsoHtml(undefined, 'T001') === '');
  assert.deepEqual(parseKeys('t001, T006[3, 1] and T006 [3,1]#1; T001'), { keys: ['T001', 'T006[3,1]', 'T006[3,1]#1'], bad: [] });
  for (const typo of ['T001x', 'T01', 'T006[3,1]#', 'T006[3]', 'T006[3,1']) assert.ok(parseKeys(`${typo}, T002`).bad.length, typo);
  const button = (sr, list, index, data = {}) => ({ dataset: { sr, ...data }, closest: () => list && { dataset: { list, index } } });
  assert.deepEqual(decisionOf(same, button('split', 'linked', '1', { key: 'T003' })), { action: 'different', members: ['T003'], others: ['T002', 'T004'] });
  assert.deepEqual(decisionOf(same, button('same', 'unsure', '0')), { action: 'same', members: ['T005', 'T007'] });
  assert.deepEqual(decisionOf(same, button('unseparate', null, '', { key: 'T001', other: 'T008' })), { action: 'undo', members: ['T001', 'T008'] });
}
// Main claims: no support is said, support through a same-result link is marked, the paper's words are escaped, and what people type is checked.
{
  const { claimsSummary, mainClaimsHtml, claimItems, claimFlags, readClaim, passagesText } = await load('src/renderer/repro/main-claims.ts');
  const at = (id, extraction = 'e') => ({ extraction, id, text: `<i>${id}</i>`, place: 'Abstract' });
  const est = (key, more = {}) => ({ key, target: key.slice(0, 4), printed: '-0.6', description: `About ${key}`, place: 'Results', ...more });
  const claim = (id, quotes, more = {}) => ({ id, quotes, direct: [], context: [], not_extracted: [], by_person: false, corrected: false, ...more });
  const r = { claims: [claim('F1', [at('s1'), at('s9', 'other')], { direct: [est('T001'), est('T006[3,1]', { through: 'T001' })] }), claim('F2', [at('s2')]),
      claim('P1', [at('s3')], { by_person: true, corrected: true, not_extracted: [at('tab2')] })],
    removed: [{ id: 'R1', quotes: [at('s4')] }], stale: true, changed_targets: ['T009'], search: { call: 'c', model: 'm', recipe: 'r', found_at: '' } };
  assert.equal(claimsSummary(r), '3 claims · 2 without a supporting target');
  assert.equal(claimsSummary({ ...r, claims: [], removed: [] }), 'The model found none');
  const html = mainClaimsHtml(r, true, false);
  for (const part of ['&lt;i&gt;s1', 'via T001', 'No number in the paper was found', "isn't a target yet", '1 target new or changed since the search', 'data-claim="R1"']) assert.ok(html.includes(part), part);
  assert.ok(!html.includes('<i>') && html.match(/No number in the paper was found/g).length === 1);
  assert.deepEqual(claimItems(r, 'e').map((i) => [i.id, i.kind, i.anchors]), [['Claim 1', 'claim', ['s1']], ['Claim 2', 'claim', ['s2']], ['Claim 3', 'claim', ['s3']]]);
  assert.deepEqual(['T001', 'T006', 'T002'].map((t) => claimFlags(r, t).map((f) => f.label)), [['main claim'], ['main claim, via T001'], []]);
  assert.deepEqual(claimFlags(undefined, 'T001'), []);
  const form = { quotes: 's1, other#s9', direct: 't001 T006[3, 1]', context: '', not_extracted: 'tab2' };
  assert.deepEqual(readClaim(form, 'e'), { problem: '', body: { quotes: [{ extraction: 'e', id: 's1' }, { extraction: 'other', id: 's9' }], direct: ['T001', 'T006[3,1]'], context: [], not_extracted: [{ extraction: 'e', id: 'tab2' }] } });
  assert.equal(passagesText(readClaim(form, 'e').body.quotes, 'e'), form.quotes);
  for (const bad of [{ quotes: ' ' }, { direct: 'T1' }, { direct: 'T006[3,1]#1' }, { context: 'T001' }]) assert.ok(readClaim({ ...form, ...bad }, 'e').problem);
}
const { parseTableRows, parseOptions, shownHtml, verbatimNotice } = await load('src/renderer/repro/curation.ts');
assert.equal(verbatimNotice([]), "");
assert.match(verbatimNotice([], true), /copied wording check is unavailable/);
assert.match(verbatimNotice([{item: "T001", field: "description", location: "Target T001 description", normalized_span: [0, 60]}]),
  /Copied wording needs review.*Target T001 description/s);
const bundleNotice = verbatimNotice([{item: 'B001" onclick="bad', field: "method", location: "Bundle B001 <em>method</em>", normalized_span: [0, 60]}]);
assert.match(bundleNotice, /Bundle B001 &lt;em&gt;method&lt;\/em&gt;/);
assert.match(bundleNotice, /data-edit-bundle="B001&quot; onclick=&quot;bad"/);
assert.doesNotMatch(bundleNotice, /<em>|onclick="bad/);
// A run says what its call was shown and what was left out why; runs from before this was recorded say nothing.
assert.equal(shownHtml(undefined), '');
const shown = { selected_by: 'selection', passages: ['sec1.p1.s1', 'tab1'], characters: 1200, table_cells: false, sha256: 'sha256:0', chunk: { number: 1, of: 2 },
  selection: { call: 'targets-1', left_out: [{ id: 'sec2', title: '<b>Introduction</b>', reason: 'background' }], note: null } };
const shownText = shownHtml(shown);
for (const part of ['2 passages, 1,200 characters, tables by caption only', 'part 1 of 2', 'targets-1', '1 left out', '&lt;b&gt;Introduction&lt;/b&gt;: background']) assert.ok(shownText.includes(part), part);
assert.ok(!shownHtml({ ...shown, selected_by: 'request', selection: undefined }).includes('left out'));
assert.throws(() => parseTableRows('\t\n\t'), /non-blank cell/);
assert.deepEqual(parseTableRows('A\t1\n\t'), [['A', '1'], ['', '']]);
// a categorical target's answers: 2 to 8, as the backend accepts; an empty field means none
assert.deepEqual(parseOptions(' favors M1 | favors M2 |'), ['favors M1', 'favors M2']);
assert.equal(parseOptions(' | '), null);
assert.throws(() => parseOptions('favors M1'), /2 to 8 possible answers/);
assert.throws(() => parseOptions('a|b|c|d|e|f|g|h|i'), /2 to 8 possible answers separated by \| \(9 given\)/);
// options must differ as the backend's answer_key compares them: ignoring case and runs of whitespace
assert.throws(() => parseOptions('Favors  M1 | favors m1 | no difference'), /must differ.*"favors m1"/);
assert.deepEqual(parseOptions('favors M1 | favors M10'), ['favors M1', 'favors M10']);

// An abstract from OpenAlex is split into sentences without losing any of it.
{
  const { splitSentences } = await load('src/renderer/paper.ts');
  for (const [text, sentences] of [
    ['The mean was 3.5 units. It rose (p < .05). Done.', ['The mean was 3.5 units.', 'It rose (p < .05).', 'Done.']],
    ['Smith et al. (2020) differ, e.g. Fig. 2 vs. Table 1. Why? "We asked." 12 replied', ['Smith et al. (2020) differ, e.g. Fig. 2 vs. Table 1.', 'Why?', '"We asked."', '12 replied']],
    ['J. K. Lee found d = .4, i.e. small. ... and no more', ['J. K. Lee found d = .4, i.e. small. ... and no more']],
    ['The U.S. Department and J.R.R. Tolkien (e.g.) Agreed. Next', ['The U.S. Department and J.R.R. Tolkien (e.g.) Agreed.', 'Next']],
    ['', []],
  ]) {
    assert.deepEqual(splitSentences(text), sentences);
    assert.equal(sentences.join(' '), text);
  }
}

// Reader view: one legend filters the text, the cards and Previous/Next.
{
  const { legend, noFilter, shows, toggle } = await load('src/renderer/repro/filter.ts');
  const items = [['table', false], ['number', false], ['number', true], ['number', false], ['other', true]].map(([kind, unused]) => ({ kind, unused }));
  const kinds = ['number', 'categorical', 'table'];
  const f = noFilter();
  let focused = false;
  const line = () => legend(items, kinds, f, focused).map((e) => `${e.on ? '' : '-'}${e.label} ${e.count}`).join(', ');
  assert.equal(line(), 'number 2, table 1, other 0, not used 2'); // kinds there are, in the given order; unused ones apart
  toggle(f, 'number', focused);
  assert.equal(line(), '-number 2, table 1, other 0, not used 2');
  assert.deepEqual(items.map((i) => shows(f, i, focused)), [true, false, false, false, true]);
  toggle(f, null, focused);
  assert.deepEqual(items.map((i) => shows(f, i, focused)), [true, false, false, false, false]);
  toggle(f, 'number', focused);
  assert.deepEqual(items.map((i) => shows(f, i, focused)), [true, true, false, true, false]);
  assert.deepEqual(legend([], kinds, f, focused), []);
  // the focused view leaves out unused items until they are asked for; a choice then holds in both
  Object.assign(f, noFilter());
  focused = true;
  assert.equal(line(), 'number 2, table 1, other 0, -not used 2');
  assert.deepEqual(items.map((i) => shows(f, i, focused)), [true, true, false, true, false]);
  toggle(f, null, focused);
  assert.equal(line(), 'number 2, table 1, other 0, not used 2');
  assert.ok(items.every((i) => shows(f, i, focused)));
  toggle(f, null, focused);
  focused = false;
  assert.equal(line(), 'number 2, table 1, other 0, -not used 2');
}

// Reader view: chips for the passages, and the printed value in them only where it is certain.
{
  const { findingPaths, roleBadge, sharedLevels } = await load('src/renderer/repro/findings.ts');
  const inside = { B1: null, B2: 'B1', B3: 'B1', B4: null, B5: 'gone', B6: 'B6' };
  const bundles = Object.entries(inside).map(([id, parent]) => ({ id, parent, description: id, refs: [] }));
  const paths = (bundleOf) => Object.fromEntries([...findingPaths(Object.entries(bundleOf).map(([id, bundle]) => ({ id, bundle })), bundles)]
    .map(([id, path]) => [id, path.map((b) => b.id).join('>')]));
  // B3 and B4 hold one target each, so they get no heading; T7 is in no bundle.
  assert.deepEqual(paths({ T1: 'B1', T2: 'B2', T3: 'B2', T4: 'B3', T5: 'B4', T7: null }), { T1: 'B1', T2: 'B1>B2', T3: 'B1>B2', T4: 'B1' });
  assert.deepEqual(paths({ T1: 'B5', T2: 'B5', T3: 'B6', T4: 'B6', T5: 'none' }), { T1: 'B5', T2: 'B5', T3: 'B6', T4: 'B6' }); // broken parents end
  assert.deepEqual([[[], ['a', 'b']], [['a', 'b'], ['a', 'b']], [['a', 'b'], ['a']], [['a', 'b'], ['a', 'c']], [['b'], ['a', 'b']]].map(([x, y]) => sharedLevels(x, y)), [0, 2, 1, 1, 0]);
  assert.match(roleBadge({ role: 'interval_lower' }), />interval lower</);
  assert.match(roleBadge({ role: '<b>' }), /&lt;b&gt;/); // free text
  assert.equal(roleBadge({}), '');
}
{
  const { byPassage, chipNext, chipText, findPrinted, printedOf } = await load('src/renderer/repro/passages.ts');
  const at = (printed, ...texts) => {
    const hit = findPrinted(texts, printed);
    return hit && `${hit.index}:${texts[hit.index].slice(0, hit.start)}[${texts[hit.index].slice(hit.start, hit.end)}]`;
  };
  assert.equal(at('2.1', 'Means were 12.1, 2.15 and 2.1.'), '0:Means were 12.1, 2.15 and [2.1]');
  assert.deepEqual([at('0.05', 'with p < .05'), at('.05', 'with p < 0.05')], ['0:with p < [.05]', '0:with p < [0.05]']); // the same number
  assert.equal(at('.05', 'with p < .05, or 0.05'), null);
  assert.equal(at('-0.13', 'b = −.13'), '0:b = [−.13]');
  assert.equal(at('5', 'none in 1.5 or 5,000', 'but 5% here'), '1:but [5]');
  assert.equal(at('0.5', 'd = -0.5'), null); // another sign
  assert.equal(at('0.5', 'from 0.2–0.5'), '0:from 0.2–[0.5]'); // a range
  assert.equal(at('-0.5', 'd = −0.5'), '0:d = [−0.5]'); // hyphen or minus
  assert.equal(at('3', 'T3, 3rd and 3 × 10'), null);
  assert.equal(at('12', 'n = 12 of 12'), null); // twice: which one is meant is a guess
  assert.equal(at('12', 'n = 12', 'and 12'), null);
  assert.equal(at('yes', 'yes'), null);
  assert.deepEqual([at('3', '10^3'), at('-3', '10^-3')], [null, null]); // exponents
  assert.deepEqual([{ printed: '.50', expected: 0.5 }, { expected: 0.5, decimals: 2 }, { expected: 7 }, { expected: 'yes' }].map(printedOf), ['.50', '0.50', '7', undefined]);
  assert.ok(printedOf({ expected: 0.5, decimals: 200 }).startsWith('0.500')); // more than toFixed() takes
  assert.deepEqual([...byPassage([{ id: 'A', passages: ['p', 'q', 'p'] }, { id: 'B', passages: ['p'] }])], [['p', ['A', 'B']], ['q', ['A']]]);
  assert.deepEqual([chipText(['A'], null), chipText(['A', 'B', 'C'], null), chipText(['A', 'B', 'C'], 'B')], ['A', 'A +2', 'B +2']);
  assert.deepEqual([null, 'A', 'B', 'elsewhere'].map((active) => chipNext(['A', 'B'], active)), ['A', 'B', 'A', 'A']);
}

// Reader view: the active card stays level with its passage; the cards before it stack upward, not pushing it down.
{
  const { cardTops, commonest } = await load('src/renderer/repro/aligned.ts');
  assert.deepEqual(cardTops([{ anchor: 5, height: 18 }, { anchor: 5, height: 18 }], 0, -1, 2), [5, 25]); // chips, closer together
  assert.equal(commonest(['table', 'number', 'number']), 'number');
  assert.equal(commonest(['table', 'number']), 'table');
  const many = [0, 1, 2, 3].map(() => ({ anchor: 300, height: 50 })); // four comments on one sentence
  assert.deepEqual(cardTops(many, 0), [300, 358, 416, 474]); // no active card: pushed down, as before
  assert.deepEqual(cardTops(many, 0, 3), [126, 184, 242, 300]); // the last one active: level with its sentence
  assert.deepEqual(cardTops(many, 0, 1), [242, 300, 358, 416]);
  // too little room above: the stacked cards stop at the top and only then push the active card down
  assert.deepEqual(cardTops([{ anchor: 10, height: 50 }, { anchor: 20, height: 50 }], 0, 1), [0, 58]);
  // cards come in reading order, whose passages may sit out of order on screen: still stacked, none overlapping
  const inverted = [{ anchor: 200, height: 50 }, { anchor: 100, height: 50 }];
  assert.deepEqual(cardTops(inverted, 0), [200, 258]);
  assert.deepEqual(cardTops(inverted, 0, 1), [42, 100]); // the second active: level with its passage, the first above it
  console.log('Reader card layout passed.');
}
const { modelCompatible } = await load('src/renderer/api.ts');
const claude = { cli: 'claude', id: 'claude/claude-sonnet-5-5' };
const open = { cli: 'opencode', id: 'vendor/model' };
const t3 = { cli: 't3', id: 'vendor/model' };
assert(modelCompatible(claude, ['/usr/local/bin/claude']));
assert(modelCompatible(open, ['C:\\tools\\opencode.cmd']));
assert(!modelCompatible(t3, ['opencode']));
assert(!modelCompatible(open, ['claude']));
assert(!modelCompatible(claude, ['wrapper', 'claude'])); // no promise about an unrecognized wrapper
assert(modelCompatible(open, ['opencode']) && modelCompatible(open, ['/other/opencode'])); // preserve across compatible profile changes
const codex = { cli: 'codex', id: 'codex/gpt-x' };
assert(modelCompatible(codex, ['codex']) && !modelCompatible(codex, ['opencode']) && !modelCompatible(open, ['codex']));
const { cliModel } = await load('src/renderer/api.ts');
assert.equal(cliModel('codex/gpt-x'), 'gpt-x'); assert.equal(cliModel('agy/gemini-4-neon-low'), 'gemini-4-neon-low'); assert.equal(cliModel('claude/claude-opus-5-5'), 'claude-opus-5-5'); assert.equal(cliModel('deepseek/deepseek-v4-pro'), 'deepseek/deepseek-v4-pro');
const { status: llmStatus, cliStates } = await load('src/renderer/llm-status.ts');
{
  const models = (o) => ({ available: [], claudeNeedsLogin: false, needsLogin: [], installed: [], ...o });
  const claudeProfile = [{ name: 'claude', argv: ['claude', '-p'] }];
  assert.equal(llmStatus({ models: models({}), profiles: claudeProfile }).level, 'none'); // red: nothing installed
  assert.equal(llmStatus({ models: models({ installed: ['claude'], needsLogin: ['claude'] }), profiles: claudeProfile }).level, 'warn'); // yellow: not signed in
  assert.equal(llmStatus({ models: models({ installed: ['codex'] }), profiles: claudeProfile }).level, 'warn'); // yellow: signed in, no profile runs it
  assert.equal(llmStatus({ models: models({ installed: ['claude', 'codex'], needsLogin: ['codex'] }), profiles: claudeProfile }).level, 'ok'); // green: one is ready
  assert.equal(llmStatus({ models: models({ installed: ['opencode'] }), profiles: [{ name: 'oc', argv: ['opencode', 'run'] }] }).level, 'warn'); // OpenCode listing no models
  assert.equal(llmStatus({ models: models({ installed: ['claude'] }), profiles: null }).level, 'warn'); // backend down: no profile confirmed
  assert.match(llmStatus({ models: models({ installed: ['claude'] }), profiles: null }).text, /profiles not checked/);
  assert.equal(llmStatus({ models: models({ installed: ['claude'] }), profiles: [{ ...claudeProfile[0], available: false }] }).level, 'warn'); // its command is missing
  assert.equal(llmStatus({ models: models({ installed: ['claude'] }), profiles: [{ ...claudeProfile[0], available: true }] }).level, 'ok');
  assert.equal(llmStatus({ models: models({ installed: ['claude'], loginUnknown: ['claude'] }), profiles: claudeProfile }).level, 'warn'); // login probe couldn't tell
  assert.match(llmStatus({ models: models({ installed: ['claude'], loginUnknown: ['claude'] }), profiles: claudeProfile }).text, /sign-in not confirmed/);
  // An older main process reports no `installed`: CLIs are inferred from the models listed and the ones needing login.
  const legacy = { available: [{ cli: 'claude', provider: 'claude', id: 'claude/claude-sonnet-5-5', name: 'Sonnet 5.5' }], claudeNeedsLogin: false, needsLogin: ['codex'] };
  assert.equal(llmStatus({ models: legacy, profiles: claudeProfile }).level, 'ok');
  assert.deepEqual(cliStates({ models: legacy, profiles: claudeProfile }).filter((c) => c.installed).map((c) => [c.cli, c.problem]), [['claude', undefined], ['codex', 'not signed in']]);
  assert.equal(llmStatus({ models: { ...legacy, available: [] }, profiles: claudeProfile }).level, 'warn'); // only codex, not signed in
  assert.match(llmStatus({ models: models({ installed: ['claude'], needsLogin: ['claude'] }), profiles: claudeProfile }).text, /Claude Code: installed, not signed in/);
  assert.deepEqual(cliStates({ models: models({}), profiles: [] }).map((c) => [c.cli, c.problem]), [['claude', 'not installed'], ['codex', 'not installed'], ['opencode', 'not installed'], ['agy', 'not installed']]);
  // T3 Code: listed for its models only. Alone it is yellow (installed, but nothing can run it), never red or green;
  // it has no "not installed" row of its own, and a profile the user wrote for t3code by hand still counts.
  const t3only = { models: models({ installed: ['t3'], available: [{ cli: 't3', provider: 'vendor', id: 'vendor/m', name: 'M' }] }), profiles: claudeProfile };
  assert.equal(llmStatus(t3only).level, 'warn');
  assert.match(llmStatus(t3only).text, /T3 Code: installed, lists models only$/m);
  assert.deepEqual(cliStates(t3only).filter((c) => c.cli === 't3').map((c) => [c.installed, c.listOnly, c.models]), [[true, true, 1]]);
  assert(!cliStates({ models: models({}), profiles: [] }).some((c) => c.cli === 't3'));
  assert.equal(llmStatus({ models: models({ installed: ['claude', 't3'] }), profiles: claudeProfile }).level, 'ok'); // T3 doesn't spoil a ready CLI
  const own = { models: models({ installed: ['t3'] }), profiles: [{ name: 'mine', argv: ['/opt/bin/t3code', 'run'] }] };
  assert.equal(llmStatus(own).level, 'ok');
  assert.deepEqual(cliStates(own).find((c) => c.cli === 't3').profiles, ['mine']);
}
const { parseCodexModels, parseAgyModels, CLAUDE_MODELS } = await load('src/main/models.ts');
// Claude Code's models are offered by version, never as a tier alias, so a run records the version it asked for.
assert(CLAUDE_MODELS.length >= 3 && ['opus', 'sonnet', 'haiku'].every((t) => CLAUDE_MODELS.some(([m]) => m.startsWith(`claude-${t}-`))));
for (const [model, name] of CLAUDE_MODELS) {  // the name shown in the picker is the model's own
  const [, tier, major, minor] = model.match(/^claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d+))?$/) ?? assert.fail(model);
  assert.equal(name, `${tier[0].toUpperCase()}${tier.slice(1)} ${major}${minor ? `.${minor}` : ''}`);
}
assert.equal(new Set(CLAUDE_MODELS.map(([m]) => m)).size, CLAUDE_MODELS.length);
assert.deepEqual(parseCodexModels(JSON.stringify({ models: [{ slug: 'gpt-x', display_name: 'GPT X', visibility: 'list' }, { slug: 'hidden', visibility: 'hide' }] })),
  [{ cli: 'codex', provider: 'codex', id: 'codex/gpt-x', name: 'GPT X' }]);
assert.deepEqual(parseCodexModels('not json'), []);
// agy models: `id<TAB>name` lines; a bare id still counts (named by its id), but a line with spaces and no tab (a
// progress note) or a blank line is not a model
assert.deepEqual(parseAgyModels('gemini-4-neon-low\tGemini 4 Neon (Low)\r\nFetching models...\n\nclaude-opus-5-5-high\n'),
  [{ cli: 'agy', provider: 'antigravity', id: 'agy/gemini-4-neon-low', name: 'Gemini 4 Neon (Low)' },
   { cli: 'agy', provider: 'antigravity', id: 'agy/claude-opus-5-5-high', name: 'claude-opus-5-5-high' }]);
const { replaceProfile, configuredProfiles, applyProfileChange, replaceSandboxEnforcement, replaceDependencyInstallScope } = await load('src/main/profiles.ts');
const original = '# comment\n[openalex]\nmailto = "test@example.org"\n[llm]\ndefault_profile = "other"\n[llm.profiles.other]\nargv = ["other"]\noutput = "text"\n[agent.profiles.existing]\nargv = ["existing"]\nevents = "text"\n';
const profile = { argv: ['my-cli', '--model', '{model}'], model: '', effort: '', timeout_s: 10, output: 'text' };
const text = replaceProfile(original, 'llm', 'fixture', profile);
const before = parse(original), after = parse(text);
assert.deepEqual(after.openalex, before.openalex);
assert.deepEqual(after.agent, before.agent);
assert.deepEqual(after.llm.profiles.other, before.llm.profiles.other);
assert.equal(after.llm.default_profile, 'other');
assert.deepEqual({ ...configuredProfiles(text).llm.fixture }, { read_files_argv: [], json_schema_argv: [], env_pass: [], ...profile });
assert.equal(configuredProfiles(original).agent.existing.timeout_s, 7200);
assert.equal(configuredProfiles(original).llm.other.model, "");
const codexProfile = { argv: ['codex', 'exec', '--json', '-'], model: '', effort: '', timeout_s: 10, events: 'codex-json', tools: [], exec_tools: [] };
assert.equal(parse(replaceProfile(original, 'agent', 'codex', codexProfile)).agent.profiles.codex.events, 'codex-json');
const { DEFAULT_USER_CONFIG, shippedProfile } = await load('src/main/defaults.ts');
assert.equal(parse(DEFAULT_USER_CONFIG).run.enforce_sandbox, true);
assert.equal(parse(DEFAULT_USER_CONFIG).run.dependency_install_scope, 'isolated');
{
  const config = '# comment\r\n[run] # original-code settings\r\ntimeout_s = 7200 # seconds\r\nenforce_sandbox = true # keep this\r\n\r\n[llm]\r\ndefault_profile = "claude"\r\n';
  const edited = replaceSandboxEnforcement(config, false);
  assert.equal(edited, config.replace('true # keep this', 'false # keep this'));
  assert.equal(replaceSandboxEnforcement(edited, true), config);
  assert.equal(replaceSandboxEnforcement(edited, false), edited);
  for (const old of [
    '# user comment\n[ llm ]\ndefault_profile = "claude"\n',
    '# user comment\n[ "run" ] # comment\ntimeout_s = 7200\n',
    '# user comment\nrun.timeout_s = 7200\n',
    '# user comment\nrun = { timeout_s = 7200 } # inline\n',
    '# user comment\nrun = { "enforce_sandbox" = true, timeout_s = 7200 } # inline\n',
    '# user comment\n[ignored]\nenforce_sandbox = true\n\n[run]\nenforce_sandbox = true\n',
  ]) {
    const updated = replaceSandboxEnforcement(old, false);
    const expected = parse(old);
    expected.run ??= Object.create(null);
    expected.run.enforce_sandbox = false;
    assert.deepEqual(parse(updated), expected);
    assert(updated.includes('# user comment'));
    if (old.includes('# inline')) assert(updated.includes('# inline'));
  }
  assert.throws(() => replaceSandboxEnforcement(config, 'false'), /true or false/);
  assert.throws(() => replaceSandboxEnforcement('run = []\n', true), /run table/);
  const { sandboxControls, sandboxPlatform } = await load('src/renderer/isolation.ts');
  const windows = { platform: 'windows', backend: 'none', available: false, active_on_platform: false,
    enforce_sandbox: true, probe_verified: false, detail: '', residual_risks: [] };
  assert.equal(sandboxPlatform(windows.platform), 'Windows');
  assert.deepEqual(sandboxControls(windows), { editable: false, checked: false, allowUnconfined: false });
  assert.deepEqual(sandboxControls({ ...windows, enforce_sandbox: false }), sandboxControls(windows));
  assert.deepEqual(sandboxControls(undefined), sandboxControls(windows));
  for (const [platform, backend] of [['darwin', 'macos_sandbox_exec'], ['linux', 'linux_bwrap']]) {
    const active = { ...windows, platform, backend, active_on_platform: true };
    assert.deepEqual(sandboxControls(active), { editable: true, checked: true, allowUnconfined: true });
    assert.deepEqual(sandboxControls({ ...active, available: true }), { editable: true, checked: true, allowUnconfined: false });
    assert.deepEqual(sandboxControls({ ...active, enforce_sandbox: false }), { editable: true, checked: false, allowUnconfined: false });
  }
}
{
  const subject = 'package install location';
  const config = '# comment\r\n[run] # original-code settings\r\nenforce_sandbox = true\r\ndependency_install_scope = "isolated" # keep this\r\n';
  const edited = replaceDependencyInstallScope(config, 'global');
  assert.equal(edited, config.replace('"isolated" # keep this', '"global" # keep this'));
  assert.equal(replaceDependencyInstallScope(edited, 'isolated'), config);
  assert.equal(replaceDependencyInstallScope(edited, 'global'), edited);
  for (const old of [
    '# user comment\n[llm]\ndefault_profile = "claude"\n',
    '# user comment\n[ "run" ] # comment\ntimeout_s = 7200\n',
    '# user comment\nrun.timeout_s = 7200\n',
    '# user comment\nrun = { timeout_s = 7200 } # inline\n',
    '# user comment\nrun = { "dependency_install_scope" = \'isolated\', timeout_s = 7200 } # inline\n',
    '# dependency_install_scope = "isolated"\n[ignored]\ndependency_install_scope = "isolated"\n\n[run]\ndependency_install_scope = """isolated"""\n',
  ]) {
    const updated = replaceDependencyInstallScope(old, 'global');
    const expected = parse(old);
    expected.run ??= Object.create(null);
    expected.run.dependency_install_scope = 'global';
    assert.deepEqual(parse(updated), expected);
    for (const comment of old.match(/#[^\n]*/g) ?? []) assert(updated.includes(comment));
  }
  for (const bad of [false, null, '', 'system', 'GLOBAL']) assert.throws(() => replaceDependencyInstallScope(config, bad), /isolated.*global/);
  assert.throws(() => replaceDependencyInstallScope('run = []\n', 'global'), /run table/);
  for (const failure of ['write', 'restart', undefined]) {
    let file = config, backup, restarts = 0;
    const save = applyProfileChange(config, edited, {
      backup: (x) => { backup = x; },
      write: (x) => { file = x; if (x === edited && failure === 'write') throw new Error('partial write'); },
      restart: async () => { if (++restarts === 1 && failure === 'restart') throw new Error('start failed'); },
    }, subject);
    if (failure) await assert.rejects(save, /package install location was not saved.*previous configuration was restored/);
    else assert.equal(await save, edited);
    assert.equal(file, failure ? config : edited);
    assert.equal(backup, config);
    assert.equal(restarts, failure === 'restart' ? 2 : 1);
  }
}
for (const kind of ['llm', 'agent']) assert.equal(configuredProfiles(DEFAULT_USER_CONFIG)[kind].codex.argv[0], 'codex', `default ${kind} codex profile`);
const { execRestriction } = await load('src/renderer/api.ts');
const shipped = configuredProfiles(DEFAULT_USER_CONFIG).agent;
assert.deepEqual(Object.fromEntries(Object.entries(shipped).map(([n, p]) => [n, execRestriction(p)])),
  { 'claude-opus': 'cli_settings', opencode: 'cli_settings', codex: 'cli_settings', antigravity: 'cli_settings' });
assert.equal(execRestriction({ ...shipped['claude-opus'], no_exec_argv: [] }), 'tool_allowlist'); // an older Claude profile: allowlist only
// Out of the box: Claude Code with Opus 5.5 at high effort for both tasks; Codex and Antigravity at high effort too.
// OpenCode ships with no model or effort: its models depend on the user's providers, so the user sets both.
{
  const cfg = configuredProfiles(DEFAULT_USER_CONFIG), raw = parse(DEFAULT_USER_CONFIG);
  for (const kind of ['llm', 'agent']) {
    assert.deepEqual(Object.keys(cfg[kind]).filter((n) => n.startsWith('claude')), ['claude-opus']);
    assert.deepEqual([cfg[kind]['claude-opus'].model, cfg[kind].codex.model, cfg[kind].antigravity.model], ['claude-opus-5-5', 'gpt-6.2-sol', 'gemini-4-neon-high']);
    assert(['claude-opus', 'codex', 'antigravity'].every((n) => cfg[kind][n].effort === 'high'));
    assert.deepEqual([cfg[kind].opencode.model, cfg[kind].opencode.effort], ['', '']);
  }
  assert.deepEqual([raw.llm.default_profile, raw.agent.default_profile], ['claude-opus', 'claude-opus']);
}
// An earlier version's unedited Claude profiles become today's two; edited ones and everything else stay.
{
  const { upgradeShippedProfiles } = await load('src/main/profiles.ts');
  const llmArgv = '["claude", "-p", "--output-format", "json", "--model", "{model}", "--effort", "{effort}"]';
  const agentArgv = '["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits", "--model", "{model}", "--effort", "{effort}", "--allowedTools", "{tools}"]';
  const llmExtra = 'read_files_argv = ["--allowedTools", "Read"]\njson_schema_argv = ["--json-schema", "{schema}"]\n';
  const agentTools = 'tools = ["Read", "Write", "Edit", "Glob", "Grep"]\nexec_tools = ["Bash(Rscript:*)", "Bash(R:*)", "Bash(python:*)", "Bash(python3:*)", "Bash(snakemake:*)", "Bash(pip:*)", "Bash(ls:*)"]\n';
  const old = `# mine\n[openalex]\nmailto = "a@b.c"\n\n[llm]\ndefault_profile = "claude-fast"\n\n[llm.profiles.claude]\nargv = ${llmArgv}\n${llmExtra}output = "claude-json"\nmodel = "sonnet"\neffort = "medium"\ntimeout_s = 1800\n\n[llm.profiles.claude-fast]\nargv = ${llmArgv}\n${llmExtra}output = "claude-json"\nmodel = "haiku"\neffort = "low"\ntimeout_s = 600\n\n# agents\n[agent]\ndefault_profile = "claude"\n\n[agent.profiles.claude]\nargv = ${agentArgv}\nno_exec_argv = ["--disallowedTools", "Bash"]\n${agentTools}model = "sonnet"\neffort = "high"\ntimeout_s = 7200\nevents = "claude-stream-json"\n`;
  const up = upgradeShippedProfiles(old, DEFAULT_USER_CONFIG), cfg = parse(up);
  for (const kind of ['llm', 'agent']) assert.deepEqual(Object.keys(cfg[kind].profiles).sort(), ['claude-opus']);
  assert.deepEqual([cfg.llm.default_profile, cfg.agent.default_profile], ['claude-opus', 'claude-opus']);
  assert(up.includes('# mine') && up.includes('# agents') && cfg.openalex.mailto === 'a@b.c');
  assert.equal(upgradeShippedProfiles(up, DEFAULT_USER_CONFIG), null); // once is enough
  const edited = old.replace('effort = "medium"', 'effort = "max"'); // a changed profile is the user's: kept, and stays the default it was
  const kept = parse(upgradeShippedProfiles(edited, DEFAULT_USER_CONFIG));
  assert.equal(kept.llm.profiles.claude.effort, 'max'); assert(!kept.llm.profiles['claude-fast']); assert(kept.llm.profiles['claude-opus']);
  const chosen = parse(upgradeShippedProfiles(edited.replace('default_profile = "claude-fast"', 'default_profile = "claude"'), DEFAULT_USER_CONFIG));
  assert.equal(chosen.llm.default_profile, 'claude'); // the edited profile was the default: it stays the default
  assert.equal(upgradeShippedProfiles(DEFAULT_USER_CONFIG, DEFAULT_USER_CONFIG), null);
  // an edit outside command, model, effort and timeout is an edit too: the profile stays
  const tools = parse(upgradeShippedProfiles(old.replace('"Bash(pip:*)", ', ''), DEFAULT_USER_CONFIG));
  assert(tools.agent.profiles.claude && !tools.agent.profiles.claude.exec_tools.includes('Bash(pip:*)'));
  assert.equal(tools.agent.default_profile, 'claude');
  // the agent profile as shipped before its no-analysis setting existed is unedited as well
  assert(!parse(upgradeShippedProfiles(old.replace('no_exec_argv = ["--disallowedTools", "Bash"]\n', ''), DEFAULT_USER_CONFIG)).agent.profiles.claude);
  // the claude-sonnet profiles shipped until Opus became the default go too, and the text-parsing default moves to claude-opus
  const sonnet = (kind, body) => `\n[${kind}.profiles.claude-sonnet]\n${body}model = "claude-sonnet-5-5"\neffort = "high"\n`;
  const withSonnet = DEFAULT_USER_CONFIG.replace('default_profile = "claude-opus"', 'default_profile = "claude-sonnet"')
    + sonnet('llm', `argv = ${llmArgv}\n${llmExtra}output = "claude-json"\ntimeout_s = 1800\n`)
    + sonnet('agent', `argv = ${agentArgv}\nno_exec_argv = ["--disallowedTools", "Bash"]\n${agentTools}timeout_s = 7200\nevents = "claude-stream-json"\n`);
  const moved = parse(upgradeShippedProfiles(withSonnet, DEFAULT_USER_CONFIG));
  assert(!moved.llm.profiles['claude-sonnet'] && !moved.agent.profiles['claude-sonnet'] && moved.llm.default_profile === 'claude-opus');
}
// Setting a task's default changes only its default_profile line; comments and other tables stay.
{
  const { setDefaultProfile } = await load('src/main/profiles.ts');
  const cfg = '# top\n[llm]\n# which profile\ndefault_profile = "a" # note\n[llm.profiles.a]\nargv = ["a"]\n[llm.profiles.b]\nargv = ["b"]\n[agent.profiles.c]\nargv = ["c"]\n';
  const next = setDefaultProfile(cfg, 'llm', 'b');
  assert.equal(next, cfg.replace('default_profile = "a" # note', 'default_profile = "b"'));
  const added = setDefaultProfile(cfg, 'agent', 'c'); // no [agent] table yet: written correctly, if not in place
  assert.equal(parse(added).agent.default_profile, 'c'); assert.equal(parse(added).llm.default_profile, 'a');
  assert.throws(() => setDefaultProfile(cfg, 'agent', 'a'), /no code-generation profile named/);
  assert.equal(parse(setDefaultProfile(DEFAULT_USER_CONFIG, 'agent', 'codex')).agent.default_profile, 'codex');
  assert(setDefaultProfile(DEFAULT_USER_CONFIG, 'agent', 'codex').includes('# Code generation: the profile picked'));
}
{ // One default, both commands. Custom commands and unrelated configuration survive.
  const { runtimeProviders, providerChange } = await load('src/main/providers.ts');
  const { commonDefault } = await load('src/renderer/llm-status.ts');
  const { aiChangeHtml, madeWith, taskProvider, taskChoice } = await load('src/renderer/profiles.ts');
  const { savedProviders } = await load('src/provider-types.ts');
  const { AutomationPanel } = await load('src/renderer/repro/automation.ts');
  const recommended = JSON.parse((await import('node:fs')).readFileSync('../backend/src/reprocrowd/vetted-models.json')).recommendations.at(-1);
  const old = DEFAULT_USER_CONFIG.replace('argv = ["codex"', 'argv = ["my-wrapper"');
  const next = providerChange(old, { preset: 'codex', model: 'ignored', effort: 'low' });
  assert.equal(providerChange(next, { preset: 'codex' }), next);
  assert(next.includes('# Code generation: the profile picked'));
  const config = parse(next);
  assert.equal(config.llm.profiles.codex.argv[0], 'my-wrapper');
  const { catalog, extra } = runtimeProviders(next);
  const defaults = [];
  for (const kind of ['llm', 'agent']) {
    const name = config[kind].default_profile;
    const profile = config[kind].profiles[name];
    assert.deepEqual(configuredProfiles(next)[kind][name], configuredProfiles(DEFAULT_USER_CONFIG)[kind].codex);
    defaults.push({ ...profile, kind, name, default: true });
    assert.equal(catalog[kind][name], 'codex');
    for (const preset of catalog.presets.filter((p) => p.model)) {
      assert.equal(preset.effort, 'high');
      assert(recommended.decisions.some((d) => d.model === preset.model && d.effort === preset.effort && d.status === 'meets'));
    }
  }
  assert.equal(commonDefault(defaults).name, config.llm.default_profile);
  assert.equal(commonDefault([defaults[0], { ...defaults[1], effort: 'medium' }]), undefined);
  assert.throws(() => providerChange(next, { preset: 'constructor' }), /Unknown/);
  assert.throws(() => providerChange(next, { preset: 'opencode' }), /model/);
  const open = parse(providerChange(original, { preset: 'opencode', model: 'vendor/m', effort: 'custom' }));
  for (const kind of ['llm', 'agent']) {
    const p = open[kind].profiles[open[kind].default_profile];
    assert.deepEqual([p.model, p.effort], ['vendor/m', 'custom']);
  }
  assert.equal(open.llm.profiles.other.argv[0], 'other');
  const choices = {
    extraction: taskChoice(catalog, 'extraction', 'claude-opus', 'some-model', 'medium'),
    coding: taskChoice(catalog, 'coding', 'codex', 'code-model', 'high'),
    interpretation: taskChoice(catalog, 'interpretation', 'opencode', 'codex/model', 'low'),
  };
  assert.throws(() => taskChoice(catalog, 'coding', 'codex', 'test', 'nonsense'));
  assert.equal(extra.llm[choices.extraction.profile].effort, 'medium');
  assert.equal(extra.llm[choices.extraction.profile].output, 'claude-json');
  assert.deepEqual(extra.agent[choices.coding.profile].no_exec_argv, shippedProfile('agent', 'codex').no_exec_argv);
  // One set of settings per reproduction, from the backend. Only what was made with the present ones is put out of date.
  const task = (choice, used_by = [], outdated = []) => ({ choice: choice ?? null, source: choice ? 'fixed' : 'default', problem: null, used_by, outdated });
  const ai = { started: true, outdated: ['interpretation'], tasks: {
    extraction: task(choices.extraction, ['extraction', 'recreation']), coding: task(choices.coding, ['computational', 'recreation']),
    interpretation: task(choices.interpretation, [], ['interpretation']), descriptive: task(undefined) } };
  assert.equal(taskProvider([], ai, 'interpretation').request.model, 'codex/model');
  assert.equal(taskProvider(defaults, ai, 'descriptive').selected.name, defaults[0].name);
  assert.equal(taskProvider(defaults, ai, 'extraction').selected, undefined); // missing never silently falls back
  assert.equal(taskProvider(defaults, null, 'extraction').selected, defaults[0]);
  assert.deepEqual(madeWith(ai, { extraction: null, coding: choices.coding }), ['extraction', 'recreation', 'computational']);
  assert.deepEqual(madeWith(ai, { interpretation: null, descriptive: null }), []);
  assert.match(aiChangeHtml(['extraction', 'recreation', 'computational']), /This invalidates the extraction and the Recreation and Computational checks</);
  assert.match(aiChangeHtml(['descriptive']), /This invalidates the Descriptive check<[^]*It was made [^]*it no longer counts/);
  assert.match(aiChangeHtml(['extraction', 'computational', 'interpretation']), /the extraction, the Computational check and the interpretation</);
  const panel = new AutomationPanel({ originalCode: false, app: { state: {}, jats: () => null } });
  for (const action of ['start', 'resume']) assert(!Object.keys(panel.request(action, false)).some((k) => /profile|model/.test(k))); // the backend takes the settings
  assert.deepEqual(savedProviders({ llmProfile: 'old', llmModel: 'claude/opus' }).interpretation, { profile: 'old', model: 'opus' });
  assert.deepEqual(savedProviders({ providers: {}, llmProfile: 'old' }), {});
}
{ // The start page, the report step and the update check never use the keychain: macOS may ask for a password there, and an unanswered prompt keeps the app from quitting.
  const { mkdtempSync, readFileSync, rmSync, writeFileSync } = await import('node:fs');
  const { createRequire } = await import('node:module');
  const { tmpdir } = await import('node:os');
  const { join } = await import('node:path');
  const dir = mkdtempSync(join(tmpdir(), 'reprocrowd-setup-'));
  try {
    const used = [];
    const safeStorage = new Proxy({}, { get: (_, name) => () => { used.push(name); throw new Error('keychain used'); } });
    const requests = [];
    const net = { fetch: async (url, options) => { requests.push(options); return new Response('', { status: 404 }); } };
    const electron = { app: { getPath: () => dir, getVersion: () => '0.0.0', on() {} }, net, safeStorage };
    const api = (await loadMain('src/main/api.ts', electron)).makeApi({ id: 1 });
    assert.deepEqual(await api.getSetup(), { sandbox: true, hasName: false, name: '', hasToken: false, warnVoidPureAi: true });
    writeFileSync(join(dir, 'settings.json'), JSON.stringify({ zenodo: { sandbox: false, creator: { name: 'Doe, Jo' } }, warnVoidPureAi: false }));
    writeFileSync(join(dir, 'secrets.json'), JSON.stringify({ 'zenodo-token:zenodo': 'c2VhbGVk' }));
    assert.deepEqual(await api.getSetup(), { sandbox: false, hasName: true, name: 'Doe, Jo', hasToken: true, warnVoidPureAi: false });
    assert.equal((await api.zenodoAccount()).hasToken, true); // the report step
    delete process.env.REPROCROWD_UPDATES; // an inherited "off" would skip the check
    process.env.REPROCROWD_UPDATE_SERVER = 'http://127.0.0.1:9'; // the notify check on every system; net.fetch is replaced
    await api.checkForUpdates();
    assert.deepEqual(requests.map((o) => o.credentials), ['omit']); // cookies would open the encrypted cookie store
    net.fetch = async () => Response.json({ tag_name: 'v1.0.0', html_url: 'file:///tmp/installer' });
    assert.equal((await api.checkForUpdates()).url, 'http://127.0.0.1:9/releases');
    net.fetch = async () => Response.json({ tag_name: 'v1.0.0', html_url: 'https://github.com/o/r/releases/1' });
    assert.equal((await api.checkForUpdates()).url, 'https://github.com/o/r/releases/1');
    assert.deepEqual(used, []);
  } finally {
    delete process.env.REPROCROWD_UPDATE_SERVER;
    rmSync(dir, { recursive: true, force: true });
  }
  const library = readFileSync('src/renderer/library.ts', 'utf8');
  assert.match(library, /host\.getSetup\(\)/);
  assert.doesNotMatch(library, /getConfig/, 'the start page asks getSetup, which leaves the keychain alone');
  for (const file of ['src/renderer/shell-chrome.ts', 'src/renderer/sidebar.ts', 'src/renderer/pure-ai-guard.ts']) {
    const src = readFileSync(file, 'utf8');
    assert.match(src, /host\.getSetup\(\)/, `${file} should read lightweight settings via getSetup()`);
    assert.doesNotMatch(src, /getConfig/, `${file} must not call getConfig(), which can prompt the keychain on macOS`);
  }
}
{ // Once the app is quitting, nothing starts another backend, which would outlive the app.
  const bundled = await build({ entryPoints: ['src/main/backend.ts'], bundle: true, write: false, loader: { '.toml': 'text' }, format: 'cjs', platform: 'node', external: ['electron'] });
  const { createRequire } = await import('node:module');
  const real = createRequire(import.meta.url);
  const module = { exports: {} };
  const touched = [];
  const app = { on() {}, getPath: () => { touched.push('getPath'); throw new Error('a start was attempted'); } };
  new Function('require', 'module', 'exports', bundled.outputFiles[0].text)((id) => id === 'electron' ? { app } : real(id), module, module.exports);
  const { ownerGone } = module.exports;
  assert.equal(ownerGone(process.pid, true), false);
  assert.equal(ownerGone(process.pid, false), false);
  assert.equal(ownerGone(undefined, true), false);
  assert.equal(ownerGone(undefined, false), true);
  assert.equal(ownerGone(-1, true), false);
  await module.exports.shutdown();
  await assert.rejects(module.exports.ensure(), /quitting/);
  await assert.rejects(module.exports.restart(), /quitting/);
  assert.deepEqual(touched, []);
}
{ // Quitting again while the app is asking or stopping neither ends it early nor asks twice; "Keep running" leaves it quittable.
  const { quitHandler } = await load('src/main/quit.ts');
  const { readFileSync } = await import('node:fs');
  const settle = () => new Promise((r) => setTimeout(r, 0));
  const answers = [], events = [];
  let stopped;
  const handler = quitHandler(() => new Promise((r) => { events.push('ask'); answers.push(r); }), () => new Promise((r) => { events.push('stop'); stopped = r; }), () => events.push('quit'));
  const attempt = () => { let held = false; void handler({ preventDefault: () => { held = true; } }); return held; };
  assert.equal(attempt(), true);
  assert.equal(attempt(), true, 'held while asking');
  assert.deepEqual(events, ['ask']);
  answers[0](false); await settle();
  assert.equal(attempt(), true);
  answers[1](true); await settle();
  assert.equal(attempt(), true, 'held while stopping');
  assert.deepEqual(events, ['ask', 'ask', 'stop']);
  stopped(); await settle();
  assert.equal(attempt(), false, 'let through once everything has stopped');
  assert.deepEqual(events, ['ask', 'ask', 'stop', 'quit']);
  assert.match(readFileSync('src/main/index.ts', 'utf8'), /quitHandler\(confirmQuit, \(\) => Promise\.allSettled\(\[docling\.shutdown\(\), backend\.shutdown\(\)\]\)/);
}
{ // Quitting waits for every process: a backend a restart is already stopping, one still starting, and a Docling install.
  const { createRequire } = await import('node:module');
  const { mkdtempSync, readFileSync, writeFileSync, existsSync, rmSync } = await import('node:fs');
  const { join, delimiter } = await import('node:path');
  const { tmpdir } = await import('node:os');
  const { BACKEND_API } = await load('src/main/compat.ts');
  const real = createRequire(import.meta.url);
  const dir = mkdtempSync(join(tmpdir(), 'rc-quit-'));
  const started = join(dir, 'started');
  const electron = { app: { on() {}, isPackaged: false, getPath: () => dir, getAppPath: () => dir } };
  const fresh = async (file) => {
    const bundled = await build({ entryPoints: [file], bundle: true, write: false, loader: { '.toml': 'text' }, format: 'cjs', platform: 'node', external: ['electron'] });
    const module = { exports: {} };
    new Function('require', 'module', 'exports', bundled.outputFiles[0].text)((id) => (id === 'electron' ? electron : real(id)), module, module.exports);
    return module.exports;
  };
  const pids = () => (existsSync(started) ? readFileSync(started, 'utf8').split('\n').map(Number).filter((pid) => pid > 0) : []); // it may exist but still be empty
  const alive = (pid) => { try { process.kill(pid, 0); return true; } catch { return false; } };
  const until = async (ok, what) => { for (let i = 0; !ok(); i++) { assert.ok(i < 200, what); await new Promise((r) => setTimeout(r, 50)); } };
  const PATH = process.env.PATH;
  try {
    // A backend that takes a moment to stop, as with a running job; "mute" never answers, so it stays "starting".
    const fake = join(dir, 'fake.cjs');
    writeFileSync(fake, `const [port, mute] = process.argv.slice(2);
      process.on('SIGTERM', () => setTimeout(() => process.exit(0), 400));
      require('node:http').createServer((q, r) => { if (!mute) r.end(JSON.stringify({ api_version: ${JSON.stringify(BACKEND_API)} })); })
        .listen(Number(port), '127.0.0.1', () => require('node:fs').appendFileSync(${JSON.stringify(started)}, process.pid + '\\n'));`);
    const command = (mute) => writeFileSync(join(dir, 'settings.json'), JSON.stringify({ backendCmd: `'${process.execPath}' '${fake}' {port}${mute}` }));
    command('');
    const a = await fresh('src/main/backend.ts');
    await a.ensure();
    const restarting = assert.rejects(a.restart(), /quitting/);
    await a.shutdown();
    assert.deepEqual(pids().map(alive), [false], 'the backend a restart was stopping is gone, and no other was started');
    await restarting;
    rmSync(started);
    command(' mute');
    const b = await fresh('src/main/backend.ts');
    const starting = assert.rejects(b.ensure());
    await until(() => pids().length, 'the backend started');
    await b.shutdown();
    assert.deepEqual(pids().map(alive), [false], 'the backend that was starting is gone');
    await starting;
    rmSync(started);
    if (process.platform !== 'win32' && !(process.platform === 'darwin' && process.arch === 'x64')) { // uv is a shell script here
      writeFileSync(join(dir, 'uv'), `#!/bin/sh\n[ "$1" = python ] && { echo /usr/bin/true; exit; }\necho $$ >> '${started}'\nexec sleep 60\n`, { mode: 0o755 });
      process.env.PATH = `${dir}${delimiter}${PATH}`;
      const docling = await fresh('src/main/docling.ts');
      const early = assert.rejects(docling.install(), /Cancelled/);
      docling.cancel(); // before the first step has a process
      await early;
      assert.deepEqual(pids(), []);
      const install = assert.rejects(docling.install(), /Cancelled/);
      await until(() => pids().length, 'the install started');
      await docling.shutdown();
      assert.deepEqual(pids().map(alive), [false], 'the install is gone');
      await install;
      await assert.rejects(docling.install(), /quitting/);
    }
  } finally {
    process.env.PATH = PATH;
    for (const pid of pids()) if (alive(pid)) process.kill(pid, 'SIGKILL');
    rmSync(dir, { recursive: true, force: true });
  }
}
{ // a backend with another API is refused with a reason
  const { BACKEND_API, apiMismatch } = await load('src/main/compat.ts');
  const backend = (await import('node:fs')).readFileSync('../backend/src/reprocrowd/__init__.py', 'utf8');
  assert.equal(BACKEND_API, Number(backend.match(/^API_VERSION = (\d+)$/m)[1]), 'raise BACKEND_API with API_VERSION');
  assert.equal(apiMismatch({ version: '0.2.0', api_version: BACKEND_API }, true), null);
  assert.match(apiMismatch({ version: '9.0.0', api_version: 99 }, true), /version 9\.0\.0\) has API version 99; this app needs \d+\. .*start command/);
  assert.match(apiMismatch({ version: '0.1.0' }, false), /doesn't state its API version.*Reinstall the app/);
}
assert.equal(execRestriction({ argv: ['opencode', 'run'], model: '', effort: '', timeout_s: 1, tools: [], exec_tools: [], no_exec_argv: [], no_exec_env: {} }), 'unsupported');
const noExec = { ...codexProfile, no_exec_argv: ['--disable', 'shell_tool'], no_exec_env: { OPENCODE_PERMISSION: '{}' } };
assert.deepEqual({ ...parse(replaceProfile(original, 'agent', 'codex', noExec)).agent.profiles.codex.no_exec_env }, { OPENCODE_PERMISSION: '{}' });
assert.throws(() => replaceProfile(original, 'agent', 'codex', { ...noExec, no_exec_env: { OPENAI_API_KEY: 'x' } }), /credential/);
for (const name of ['ANTHROPIC_AUTH', 'GH_CREDENTIALS', 'SITE_COOKIE']) assert.throws(() => replaceProfile(original, 'agent', 'codex', { ...noExec, no_exec_env: { [name]: 'x' } }), /credential/);
assert.throws(() => replaceProfile(original, 'agent', 'codex', { ...noExec, no_exec_env: { 'BAD NAME': 'x' } }));
assert.throws(() => replaceProfile(original, 'llm', 'fixture', { ...profile, no_exec_argv: ['x'] })); // agent-only field
for (const bad of [{ argv: [] }, { timeout_s: 0 }, { timeout_s: NaN }, { output: 'invented' }, { tools: ['Edit'] }, { api_key: 'fake' }]) {
  assert.throws(() => replaceProfile(original, 'llm', 'fixture', { ...profile, ...bad }));
}
let writes = [], backups = [], restarts = 0;
await assert.rejects(applyProfileChange(original, text, {
  backup: (x) => backups.push(x), write: (x) => writes.push(x),
  restart: async () => { if (++restarts === 1) throw new Error('fixture backend start failed'); },
}), /previous configuration was restored/);
assert.deepEqual(writes, [text, original]);
assert.deepEqual(backups, [original]);
assert.equal(restarts, 2);
writes = [];
assert.equal(await applyProfileChange(original, text, { backup: () => {}, write: (x) => writes.push(x), restart: async () => {} }), text);
assert.deepEqual(writes, [text]);
await assert.rejects(applyProfileChange(original, text, { backup: () => {}, write: () => {}, restart: async () => { throw new Error('fixture down'); } }),
  /did not start with it either: fixture down/); // a failed rollback restart is reported, not hidden
writes = [];
await assert.rejects(applyProfileChange(original, text, { backup: () => {}, restart: async () => {},
  write: (x) => { writes.push(x); if (x === text) throw new Error('disk full'); } }), /not saved: disk full.*restored/);
assert.deepEqual(writes, [text, original]); // a failed (possibly partial) write is rolled back too
await assert.rejects(applyProfileChange(original, text, { backup: () => {}, write: () => { throw new Error('read-only'); }, restart: async () => {} }),
  /not saved: read-only\. Restoring the previous configuration failed too \(read-only\)/); // the original reason survives a failed restore
// Comments survive a profile edit; only the edited profile's section changes.
const commented = '# top comment\n[openalex]\nmailto = "test@example.org" # inline note\n\n[llm.profiles.other]\n# about other\nargv = ["other"]\noutput = "text"\n\n# agents below\n[agent.profiles.existing]\nargv = ["existing"]\nevents = "text"\n';
for (const name of ['other', 'fixture']) {
  const edited = replaceProfile(commented, 'llm', name, profile);
  for (const comment of ['# top comment', '# inline note', '# agents below']) assert(edited.includes(comment), `${name}: lost ${comment}`);
  assert.equal(edited.includes('# about other'), true);
  const expected = parse(commented); expected.llm.profiles[name] = profile;
  assert.deepEqual(JSON.parse(JSON.stringify(parse(edited))), JSON.parse(JSON.stringify(expected)));
}
// Whitespace inside a table header is valid TOML and still edits that section in place.
const spaced = replaceProfile('# keep\n[ llm . profiles . other ]\nargv = ["other"]\noutput = "text"\n', 'llm', 'other', profile);
assert(spaced.includes('# keep') && !spaced.includes('[llm.profiles.other]'));
// Agent profiles carry a nested table (no_exec_env); it is spliced with the profile, replacing the old sub-table.
const agentText = '# keep me\n[agent.profiles.oc]\nargv = ["opencode"]\nevents = "opencode-json"\n[agent.profiles.oc.no_exec_env]\nOLD = "1"\n\n# next\n[llm]\ndefault_profile = "x"\n';
for (const env of [{}, { OPENCODE_PERMISSION: '{"*":"deny"}' }]) {
  const agent = { argv: ['opencode'], model: '', effort: '', timeout_s: 10, events: 'opencode-json', tools: [], exec_tools: ['x'], no_exec_argv: [], no_exec_env: env };
  for (const name of ['oc', 'fresh']) {
    const edited = replaceProfile(agentText, 'agent', name, agent);
    assert(edited.includes('# keep me') && edited.includes('# next'), `agent ${name}: comments lost`);
    const want = parse(agentText); want.agent.profiles[name] = agent;
    assert.deepEqual(JSON.parse(JSON.stringify(parse(edited))), JSON.parse(JSON.stringify(want)));
  }
}
// A profile written as an inline table cannot be spliced; the whole file is rewritten, still correctly.
const inline = '# lost\n[llm.profiles]\nother = { argv = ["other"], output = "text" }\n';
assert.deepEqual({ ...parse(replaceProfile(inline, 'llm', 'other', profile)).llm.profiles.other }, profile);

// The route's step states come from the package's records; what isn't recorded shows no state.
{
  const { stepStates } = await load('src/renderer/repro/step-states.ts');
  const job = (type, status) => ({ type, status });
  const fresh = stepStates({ originalCode: false, resources: [], jobs: [], targets: 0, actions: 0 });
  assert.deepEqual(fresh, ['todo', 'todo', 'todo', 'todo', 'todo', 'todo', 'todo']);
  const ran = stepStates({ originalCode: false, resources: [{ path: 'inputs/a.csv', kind: 'input' }, { path: 'run.py', kind: 'script' }, { path: 'report.html', kind: 'report' }],
    jobs: [job('codegen', 'failed'), job('codegen', 'succeeded'), job('run', 'timeout')], targets: 3, actions: 2 });
  assert.deepEqual(ran, ['done', 'done', 'done', 'done', 'done', 'stopped', 'done']); // the latest job of each kind counts
  // code written by hand: no codegen job, but a run, so no state rather than "not started"
  assert.equal(stepStates({ originalCode: false, resources: [], jobs: [job('run', 'running')], targets: 1, actions: 1 })[4], undefined);
  // original code: no analysis plan or code generation states; unreadable targets show none
  const oc = stepStates({ originalCode: true, resources: [], jobs: [job('original_code_assist', 'failed')], targets: undefined });
  assert.deepEqual([oc[1], oc[2], oc[3], oc[4]], [undefined, undefined, 'failed', undefined]);
  console.log('Workflow step states passed.');
}

{
  const { usageText } = await load('src/renderer/repro/usage.ts');
  const { taskProgress } = await load('src/renderer/repro/wizard.ts');
  const { automationStep } = await load('src/renderer/repro/step-states.ts');
  const totals = { input_tokens: 21, output_tokens: 7, total_tokens: 28 };
  assert.match(usageText({ calls: [], unmeasured: 0, totals: null }), /No model calls/);
  assert.equal(usageText({ calls: [{}], unmeasured: 1, totals: null }), 'Token counts unavailable for 1 call.');
  assert.equal(usageText({ calls: [{}, {}], unmeasured: 1, totals }),
    '28 tokens (21 input, 7 output) across 1 measured call in this package. Counts unavailable for 1 other call.');
  assert.doesNotMatch(usageText({ calls: [{}], unmeasured: 0, totals }), /unavailable/);
  assert.match(taskProgress('Adding files', 0, 3), /<progress .*value="0" max="3"/);
  assert.match(taskProgress('Adding files', 2, 3), /2 of 3 complete/);
  assert.equal(taskProgress('Reading <paper>'), '<div>Reading &lt;paper&gt;…</div>');
  assert.match(statusBadge({ ...agent, status: 'running' }), /role="status".*class="spin".*running/);
  assert.equal(automationStep('dependencies', true), 3);
  assert.equal(automationStep('dependencies', false), 5);
  assert.equal(automationStep('main_claims', false), 1);
  assert.equal(automationStep('figures', false), 6);
  assert.equal(automationStep('figures', true), 6);
  assert.equal(automationStep('done', false), undefined);
}

// The package progress bar never moves backward: not within a step, across steps, or when a step is put in.
const { advanceProgress, stepFill, progressHtml } = await load('src/renderer/progress.ts');
assert(stepFill(0) > 0.05 && stepFill(1e9) < 0.93 && stepFill(-50) === stepFill(0));
{
  const snaps = [[1, 3, 0], [1, 3, 500], [1, 3, 400], [1, 3, 400], [1, 3, 9000], [1, 3, 8000], [2, 3, 0], [2, 3, 30000], [2, 3, 10],
    [3, 4, 0], [3, 4, 200], [3, 4, 100], [4, 4, 0], [4, 4, 60000]];
  let shown = null, lastOverall = -1, lastShownOverall = -1, lastFill = -1, lastKey = '';
  for (const [step, steps, elapsed] of snaps) {
    shown = advanceProgress(shown, { step, steps, elapsed, label: 'x', cancelling: false });
    const overall = (shown.step - 1 + shown.fill) / shown.steps;
    assert(overall >= lastOverall - 1e-12, `overall went backward at ${step}/${steps} after ${elapsed} ms`);
    assert(shown.overall >= lastShownOverall - 1e-12, `shown.overall went backward at ${step}/${steps} after ${elapsed} ms`);
    assert(shown.overall >= overall - 1e-12 && shown.overall < 1 && shown.fill <= 1 && shown.fill > 0);
    if (`${step}/${steps}` === lastKey) assert(shown.fill >= lastFill, 'fill went backward within a step');
    lastOverall = overall; lastShownOverall = shown.overall; lastFill = shown.fill; lastKey = `${step}/${steps}`;
  }
  assert(lastOverall < 1 && lastShownOverall < 1); // never full before the work is done
  const html = progressHtml({ step: 2, steps: 3, elapsed: 3000, label: 'a <b>', cancelling: false });
  assert.equal((html.match(/class="done"/g) || []).length, 1);
  assert.match(html, /class="now" style="--pct: \d+\.\d%"/);
  assert.equal((html.match(/a &lt;b&gt;/g) || []).length, 2);
  assert(html.includes('class="spinner"'));
}
console.log('Model scoping, LLM status light, profile validation, sandbox and dependency settings, failed-write/restart rollback and comment-preserving edits passed.');

// The library's status, sort and filter come only from the recorded activity; unknown facts are never guessed.
{
  const { stageOf, sortLib, filterLib } = await load('src/renderer/library-list.ts');
  const act = (o = {}) => ({ created_at: '2026-01-10T10:00:00Z', last_run: null, compared: null, verdict: null, report_at: null, deposit: null, ...o });
  assert.equal(stageOf(undefined), 'unknown');
  assert.equal(stageOf(act()), 'not-run');
  assert.equal(stageOf(act({ runs_unreadable: true })), 'unknown'); // an unreadable job record may be a run
  assert.equal(stageOf(act({ compared: { matched: 1, total: 2 } })), 'ran'); // results recorded without a run record
  assert.equal(stageOf(act({ last_run: { status: 'timeout', at: '2026-02-01T00:00:00Z' }, report_at: '2026-01-20T00:00:00Z' })), 'failed');
  assert.equal(stageOf(act({ outdated: true, last_run: { status: 'failed', at: '2026-02-01T00:00:00Z', outdated: true } })), 'outdated');
  assert.equal(stageOf(act({ outdated: true, last_run: { status: 'failed', at: '2026-02-01T00:00:00Z', outdated: false } })), 'failed');
  assert.equal(stageOf(act({ last_run: { status: 'succeeded', at: '2026-02-01T00:00:00Z' }, report_at: '2026-02-02T00:00:00Z' })), 'reported');
  assert.equal(stageOf(act({ deposit: { status: 'published', sandbox: true } })), 'sandbox'); // the sandbox isn't a record
  assert.equal(stageOf(act({ deposit: { status: 'draft', sandbox: false } })), 'draft');
  // a report older than a later successful run no longer describes it
  assert.equal(stageOf(act({ last_run: { status: 'succeeded', at: '2026-03-01T00:00:00Z' }, report_at: '2026-02-01T00:00:00Z' })), 'ran');
  assert.equal(stageOf(act({ deposit: { status: 'published', sandbox: false }, last_run: { status: 'failed', at: '2026-03-01T00:00:00Z' } })), 'published');
  const e = (id, a) => ({ id, path: `/x/${id}`, title: id, missing: !a, activity: a });
  const list = [
    e('a', act({ last_run: { status: 'succeeded', at: '2026-02-01T00:00:00Z' } })),
    e('b', act({ created_at: new Date(2026, 2, 5, 12).toISOString() })), // noon local time: the same day in every time zone
    e('c', act({ last_run: { status: 'failed', at: '2026-04-01T00:00:00Z' } })),
    e('gone', undefined),
  ];
  const ids = (l) => l.map((p) => p.id).join();
  assert.equal(ids(sortLib(list, 'newest')), 'b,a,c,gone'); // by the recorded date, not the list's (ID) order; ties keep it
  assert.equal(ids(sortLib(list, 'oldest')), 'a,c,b,gone'); // no date: last
  assert.equal(ids(sortLib(list, 'run-new')), 'c,a,b,gone'); // never run: last, either way
  assert.equal(ids(sortLib(list, 'run-old')), 'a,c,b,gone');
  assert.equal(ids(sortLib(list, 'status')), 'c,a,b,gone');
  const f = { query: '', hideMissing: false, stage: '', dateField: 'created', from: '', to: '' };
  assert.equal(ids(filterLib(list, { ...f, stage: 'failed' })), 'c');
  assert.equal(ids(filterLib(list, { ...f, hideMissing: true })), 'a,b,c');
  assert.equal(ids(filterLib(list, { ...f, from: '2026-03-05', to: '2026-03-05' })), 'b'); // inclusive days; no date: out
  assert.equal(ids(filterLib(list, { ...f, dateField: 'run', to: '2026-03-01' })), 'a');
  console.log('Library status, sort and filter passed.');
}

// Step 7 must qualify a positive assessment even before the first report.
const { ReportStep } = await load('src/renderer/repro/report.ts');
for (const paper_complete of [true, false]) {
  for (const omitted of [[], [{ path: 'inputs/model.R' }]]) {
    const step = new ReportStep({ running: new Set() });
    const complete = paper_complete && !omitted.length;
    step.descriptive = { in_report: false, stale: false, descriptive: {
      summary: 'One analysis.', counts: { consistent: 1 }, code_only: [],
      coverage: { paper_sources: ['extractions/<paper>.json'], paper_complete, complete, scripts: [{ path: 'inputs/main.R' }], omitted },
      basis: { code_quotes: 'withheld' },
      provenance: { profile: 'fixture', model: 'sonnet', model_used: 'claude-sonnet-5-5', generated_at: '2026-01-01' },
    } };
    const card = step.descriptiveCard();
    assert(card.includes('href="https://doi.org/10.31222/osf.io/5439n_v1"'));
    assert(card.includes('href="https://github.com/JamieCummins/codebot"'));
    assert(card.includes('claude-sonnet-5-5 (requested sonnet)'));
    assert(card.includes(`1 script inspected, ${omitted.length} omitted`));
    assert(card.includes('extractions/&lt;paper&gt;.json'));
    assert.equal(card.includes('Partial coverage'), !complete);
    assert.equal(card.includes('Only excerpts'), !paper_complete);
    assert.equal(card.includes('may be in an omitted script'), !!omitted.length);
    assert.equal(card.includes('ok-badge'), complete);
    assert.equal(card.includes('Reported analyses consistent'), complete);
    assert.equal(card.includes('Consistent in the material inspected'), !complete);
    assert(!card.includes('leaves a stated method unresolved'));
    step.descriptive.descriptive.coverage.omitted_citations = 1;
    step.descriptive.descriptive.reported_analyses = [{
      title: 'Eligibility by age', status: 'consistent', summary: 'Eligibility criteria match.',
      paper_evidence: [{ quote: 'Only adults', verbatim: false, extraction: 'ex-paper', passage: 'p1' }],
      code_evidence: [{ path: 'inputs/main.R', line_start: 9, line_end: 9, verbatim: true }], dimensions: [],
    }];
    step.descriptive.descriptive.data_corrections = [{
      question: 'Which dates were used?', description: 'The script replaces <dates>.',
      paper_disclosure: 'Not described in the supplied paper text.',
      code_evidence: [{ path: 'inputs/main.R', line_start: 4, line_end: 5, verbatim: true }],
    }];
    for (const direct of [true, false]) {
      step.assessmentOnly = direct;
      const questions = step.descriptiveCard();
      assert(questions.includes('Which dates were used?') && questions.includes('replaces &lt;dates&gt;'));
      assert(questions.includes('Not described in the supplied paper text.') && questions.includes('lines 4–5'));
      assert(questions.includes('Individual citations omitted · 1'));
      if (direct) {
        assert(questions.includes('Eligibility by age') && questions.includes('Eligibility criteria match.'));
        assert(questions.includes('Paraphrased') && questions.includes('lines 9–9'));
      }
      assert.equal(questions.includes('ok-badge'), complete);
    }
    step.descriptive.descriptive.code_only = [{ id: 'C01' }];
    const withExtra = step.descriptiveCard();
    assert(withExtra.includes('Additional observations from the scripts (1)'));
    assert.equal(withExtra.includes('Reported analyses consistent'), complete);
    assert.equal(withExtra.includes('Consistent in the material inspected'), !complete);
    step.descriptive.descriptive.counts.unclear = 1;
    assert(step.descriptiveCard().includes('leaves a stated method unresolved'));
    assert(step.descriptiveCard().includes('Unclear items need review'));
    step.descriptive.descriptive.counts.differs = 1;
    assert(step.descriptiveCard().includes('Reported analyses differ or were not found'));
    // One cause on several analyses is one discrepancy, and every affected analysis differs.
    const check = step.descriptive.descriptive, before = { counts: check.counts, shared: check.shared_differences, rows: check.reported_analyses, direct: step.assessmentOnly };
    step.assessmentOnly = true;
    check.policy = 'reprocrowd-descriptive/6';
    check.reported_analyses = ['D01', 'D02', 'D03'].map((id) => ({ id, title: `Analysis ${id}`, status: id === 'D03' ? 'consistent' : 'differs', summary: '', code_evidence: [], dimensions: [], shared_difference_ids: id === 'D03' ? [] : [1] }));
    check.code_only = [];
    check.shared_differences = [{ id: 1, dimension: 'test', paper_says: 'Mixed model', code_does: 'Linear model', affected_analyses: ['D01', 'D02'], code_evidence: [] }];
    check.counts = { ...before.counts, consistent: 1, differs: 2, unclear: 0 };
    assert(step.descriptiveCard().includes('1 discrepancy affecting 2 of 3 analyses (1 shared by several analyses, 0 specific to one analysis)'));
    assert(step.descriptiveCard().includes('<b>Affects</b> Analysis D01, Analysis D02</p>'));
    assert(step.descriptiveCard().includes('Analysis D01 · differs · shared difference 1'));
    check.reported_analyses[1].dimensions = [{ dimension: 'sample', status: 'differs', paper_says: 'Adults', code_does: 'Everyone', code_evidence: [] }];
    assert(step.descriptiveCard().includes('2 discrepancies affecting 2 of 3 analyses'));
    assert(step.descriptiveCard().includes('Analysis D02 · differs · also affected by shared difference 1'));
    check.policy = 'reprocrowd-descriptive/5';
    assert(step.descriptiveCard().includes('1 consistent on their own steps'));
    step.assessmentOnly = before.direct;
    check.counts = before.counts;
    check.shared_differences = before.shared;
    check.reported_analyses = before.rows;
  }
}

// A draft and record ID on the sandbox must not suppress the production upload or record, and vice versa.
for (const sandbox of [true, false]) {
  const step = new ReportStep({ running: new Set(), app: { state: { compare: {} }, summary: () => ({}) } });
  step.manifest = { reprocrowd: { archive: { sha256: 'abc', bytes: 1, created_at: '2026-01-01' }, identifiers: { doi: '10.1234/test' } } };
  step.account = { sandbox, hasToken: true, creator: { name: 'Creator' } };
  step.report = 'Ready';
  step.preview = { contents: { groups: {}, files: [] } };
  step.lastRun = { status: 'succeeded' };
  step.deposits = [{ deposition_id: 42, sandbox: !sandbox, status: 'draft', archive_sha256: 'abc', exclude: [], file: 'test.zip', created_at: '2026-01-02' }];
  step.records = [{ id: '42', creators: ['Other creator'], url: 'https://example.org' }];
  const body = { querySelector: () => ({ addEventListener() {} }), querySelectorAll: () => [] };
  step.draw(body);
  assert.match(body.innerHTML, /Other creator/);
  assert.doesNotMatch(body.innerHTML, /This ZIP is already/);
  assert.match(body.innerHTML, /id="rp-deposit"[^>]*class="primary big"\s*>/);
  step.deposits[0].sandbox = sandbox;
  step.draw(body);
  assert.doesNotMatch(body.innerHTML, /Other creator/);
  assert.match(body.innerHTML, /This ZIP is already/);
}
// Code or inputs changed since the last run (#116): the report and archive cards say to run again; the deposit and pilot cards
// don't repeat the refusal, and the ZIP isn't offered for showing.
{
  // one bundle, so the test's ApiError is the class report.ts checks for
  const { mkdtempSync, writeFileSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');
  const { join, resolve } = await import('node:path');
  const entry = join(mkdtempSync(join(tmpdir(), 'rc-run-stale-')), 'entry.ts');
  writeFileSync(entry, `export { refusal, explainedAbove, ReportStep } from ${JSON.stringify(resolve('src/renderer/repro/report.ts'))};\nexport { ApiError } from ${JSON.stringify(resolve('src/renderer/api.ts'))};\n`);
  const { refusal, explainedAbove, ReportStep, ApiError } = await load(entry);
  const problem = (code) => ({ code, status: 409, type: `/v1/problems/${code}`, title: code });
  const runStale = new ApiError('analysis code or inputs changed since the last run (Snakefile); run the analysis again, then refresh the report and archive', problem('run_stale'));
  const reportStale = new ApiError('results or targets changed; regenerate the report and archive', problem('report_stale'));
  assert.equal(refusal('run_stale', undefined, runStale), runStale);
  assert.equal(refusal('run_stale', reportStale, new Error('x')), undefined);
  assert.ok(explainedAbove(runStale) && explainedAbove(reportStale));
  assert.ok(!explainedAbove(new ApiError('stale', problem('archive_stale'))) && !explainedAbove(new Error('run_stale')));
  for (const pilot of [false, true]) {
    const step = new ReportStep({ running: new Set(), app: { state: { compare: {} }, summary: () => ({}) } });
    step.manifest = { reprocrowd: { archive: { sha256: 'abc', bytes: 1, created_at: '2026-01-01', paper_access: 'none' }, identifiers: { doi: '10.1234/test' } } };
    step.account = { sandbox: true, hasToken: true, creator: { name: 'Creator' } };
    step.report = 'Ready';
    step.lastRun = { status: 'succeeded' };
    step.deposits = [];
    step.records = [];
    if (pilot) step.pilotPreview = runStale; else step.preview = runStale;
    if (pilot) step.preview = { contents: { groups: {}, files: [] } };
    const body = { querySelector: () => ({ addEventListener() {} }), querySelectorAll: () => [] };
    step.draw(body);
    assert.match(body.innerHTML, /The analysis code or inputs changed since the last run \(analysis code or inputs changed since the last run \(Snakefile\)\)\. Run the analysis again \(step 6\)/);
    assert.match(body.innerHTML, /run it again, regenerate the report, then recreate the ZIP/);
    assert.match(body.innerHTML, /○ The last run used the current analysis code and inputs/);
    assert.doesNotMatch(body.innerHTML, /id="rp-zip-show"/);
    assert.doesNotMatch(body.innerHTML, /<p class="hint">analysis code or inputs changed/);  // no raw repeat in the deposit or pilot card
    assert.doesNotMatch(body.innerHTML, /The report is out of date/);
  }
}

// ORCID iDs: the renderer checks the check digit as the backend does (#184)
{
  const { orcidProblem, orcidCanonical } = await load('src/renderer/util.ts');
  assert.equal(orcidProblem('0000-0002-1825-0097'), null);
  assert.equal(orcidProblem('https://orcid.org/0000-0002-1694-233x'), null);
  assert.equal(orcidCanonical('https://orcid.org/0000-0002-1694-233x'), '0000-0002-1694-233X');
  assert.match(orcidProblem('0000-0002-1825-0098'), /check digit/);
  assert.match(orcidProblem('1234'), /isn't an ORCID iD/);
}

// The activity log and problem reports (src/main/report-text.ts): secrets masked in the log, the home folder hidden in a
// report, and a report link short enough for GitHub.
{
  const { maskSecrets, anonymise, formatEntry, issueUrl, ISSUES_URL } = await load('src/main/report-text.ts');
  assert.equal(maskSecrets('Authorization: Bearer abc.DEF-123_x'), 'Authorization: ***');
  assert.equal(maskSecrets('curl -H "x: Bearer abc.DEF"'), 'curl -H "x: Bearer ***"');
  assert.equal(maskSecrets('token = "s3cr3t"\napi_key=XYZ, next'), 'token = "***"\napi_key=***, next');
  assert.equal(maskSecrets('GET /deposit?access_token=abc&x=1'), 'GET /deposit?access_token=***&x=1');
  assert.equal(maskSecrets('the quote field is not permitted'), 'the quote field is not permitted');
  assert.equal(maskSecrets('AWS_SECRET_ACCESS_KEY=abc/DEF private_key: "k"'), 'AWS_SECRET_ACCESS_KEY=*** private_key: "***"');
  assert.equal(maskSecrets('$ tool serve --token abc --api-key XYZ --zenodo-token t1 --port 8000'),
    '$ tool serve --token *** --api-key *** --zenodo-token *** --port 8000');
  assert.equal(maskSecrets('input_tokens: 1234, max tokens 5'), 'input_tokens: 1234, max tokens 5');
  assert.equal(anonymise('/home/ann/ReproCrowd/pkg failed', '/home/ann'), '~/ReproCrowd/pkg failed');
  assert.equal(anonymise('C:\\Users\\ann\\x and C:/Users/ann/y', 'C:\\Users\\ann'), '~\\x and ~/y');
  assert.equal(formatEntry('backend', 'Traceback:\n  File "x"\n', new Date('2026-12-19T06:00:00Z')),
    '2026-12-19T06:00:00.000Z [backend] Traceback:\n      File "x"\n');
  const ctx = { version: '0.1.1', platform: 'linux', arch: 'x64', electron: '45.0.0', backend: 'bundled, running' };
  const { homedir } = await import('node:os');
  const small = issueUrl('ValidationError: 60 validation errors', `While: Loading step 2\nat ${homedir()}/x`, ctx, `line 1\nline 2 ${homedir()}/y`);
  assert.ok(small.url.startsWith(`${ISSUES_URL}?`));
  assert.equal(small.shortened, false);
  const q = new URL(small.url).searchParams;
  assert.equal(q.get('title'), 'ValidationError: 60 validation errors');
  assert.match(q.get('body'), /ReproCrowd 0\.1\.1 · linux x64 · Electron 45\.0\.0 · backend: bundled, running/);
  assert.match(q.get('body'), /line 1\nline 2/);
  assert.match(q.get('body'), /This issue is public/);
  // the home folder is hidden in the report itself, in the error and in the log
  assert.ok(!q.get('body').includes(homedir()), 'home folder in the report');
  assert.match(q.get('body'), /at ~\/x/);
  assert.match(q.get('body'), /line 2 ~\/y/);
  // a backtick fence in the error can't end the block it is quoted in
  assert.match(new URL(issueUrl('x', 'a ``` b', ctx, '').url).searchParams.get('body'), /````\nWhile|````\na ``` b\n````/);
  const huge = issueUrl('boom', 'x'.repeat(20000), ctx, Array.from({ length: 500 }, (_, i) => `log line ${i} ${'y'.repeat(40)}`).join('\n'));
  assert.ok(huge.url.length <= 7800, `report link too long: ${huge.url.length}`);
  assert.equal(huge.shortened, true);
  assert.match(new URL(huge.url).searchParams.get('body'), /Shortened to fit a link/);
  // a long error is cut first, so the end of the log (the backend's traceback) still fits
  assert.match(new URL(huge.url).searchParams.get('body'), /log line 499 /);
}

// The problem banner's texts (src/renderer/errors.ts): one line for the banner, everything for the details.
{
  // one bundle, so the test's ApiError is the class errors.ts checks for
  const { mkdtempSync, writeFileSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');
  const { join, resolve } = await import('node:path');
  const entry = join(mkdtempSync(join(tmpdir(), 'rc-errors-')), 'entry.ts');
  writeFileSync(entry, `export { summarise, describe } from ${JSON.stringify(resolve('src/renderer/errors.ts'))};\nexport { ApiError } from ${JSON.stringify(resolve('src/renderer/api.ts'))};\n`);
  const { summarise, describe, ApiError } = await load(entry);
  const validation = new ApiError('ValidationError: 60 validation errors for TargetsFile\nllm_runs.0.entries.0.base.quote\n  Extra inputs are not permitted',
    { status: 500, code: 'internal_error', title: 'Internal error', request_id: 'r1', type: '/v1/problems/internal_error', instance: '/v1/packages/p/targets' });
  assert.equal(summarise(validation), 'ValidationError: 60 validation errors for TargetsFile');
  assert.equal(summarise(new Error('x'.repeat(300))).length, 158);
  const d = describe('Loading step 2 (Targets)', validation);
  assert.match(d, /^While: Loading step 2 \(Targets\)\nValidationError: 60 validation errors/);
  assert.match(d, /Backend problem: internal_error \(HTTP 500\) · Internal error · request r1/);
  assert.match(d, /Extra inputs are not permitted/);
  assert.doesNotMatch(d, /\/v1\/problems/);
  assert.match(describe('', new TypeError('boom')), /TypeError: boom/);
  // a rejection with a value JSON can't hold is still described, not a second error
  assert.equal(describe('', 10n), '10');
  const loop = { a: 1 }; loop.self = loop;
  assert.equal(describe('', loop), '[object Object]');
}
console.log('Activity log, problem reports and banner texts passed.');

{
  const { OriginalCodeStep, scriptChoices } = await load('src/renderer/repro/script.ts');
  const choices = (failed_run, required = true, enabled = true, supplied_to = ['E02'], consumer = true) => scriptChoices({
    entrypoints: [{ id: 'E01', path: 'prepare.py', enabled, required }, { id: 'E02', path: 'analyse.py', enabled: consumer }],
    preparation: { E01: { failed_run, supplied_to } },
  }, '');
  assert.match(choices('run-1'), /Preparation failed\.\s+The analysis uses the supplied data\. This still counts as a failed required script\./);
  assert.match(choices(null), /An input needed for preparation is missing\.\s+The analysis uses the supplied data\. This still counts/);
  assert.doesNotMatch(choices('run-1', false), /failed required script/);
  assert.doesNotMatch(choices('run-1', true, false), /Preparation failed/);
  assert.doesNotMatch(choices(null, true, true, []), /supplied data/);
  assert.doesNotMatch(choices('run-1', true, true, ['E02'], false), /supplied data/);  // only disabled analyses used it

  const step = new OriginalCodeStep({});
  const port = { id: 'E01', path: 'ports/model.py', ported_from: 'inputs/model.sps', port_rationale: 'Equivalent calculation',
    port_approved_by: 'Applied by AI (unreviewed)', port_approved_at: 'today', port_sha256: 'translation', port_source_sha256: 'source' };
  step.portDigests = new Map([[port.path, port.port_sha256], [port.ported_from, port.port_source_sha256]]);
  const ai = step.portHtml(port, '');
  assert.match(ai, /warn-badge.*Applied by AI \(unreviewed\)/);
  assert.match(ai, /Approve translation/);
  const reviewed = step.portHtml({ ...port, port_approved_by: 'Reviewer' }, '');
  assert.match(reviewed, /ok-badge.*Approved by Reviewer/);
  assert.doesNotMatch(reviewed, /Approve translation/);
}

{
  const { provenanceHtml } = await load('src/renderer/repro/automation.ts');
  const comp = (component, status, reasons = [], changed_files = []) => ({ component, status, edited_at: null, reasons, changed_files, event_ids: [] });
  const base = {
    schema_version: '1.0', mode: 'edited_ai', started_at: null, baseline: null, edited_at: null, reasons: ['changed_by_person'],
    components: {
      inputs: comp('inputs', 'pure_ai'),
      extraction: comp('extraction', 'edited_ai', ['changed_by_person'], ['targets.json']),
      code: comp('code', 'pure_ai'),
      run: comp('run', 'pure_ai'),
      report: comp('report', 'not_run'),
    },
    can_restore_baseline: false, restore_blockers: ['inputs/data.csv changed'],
  };
  const blocked = provenanceHtml(base, { baseline_id: 'b1', captured_at: '2026-12-23T00:00:00Z', added: [], modified: ['targets.json'], deleted: [], input_mismatches: ['inputs/data.csv'], by_component: {}, events_since_baseline: [], can_restore_baseline: false, restore_blockers: ['inputs/data.csv changed'] }, { open: true, notice: 'Cannot restore yet: inputs/data.csv changed.' });
  assert.match(blocked, /warn-badge.*Edited AI/);
  for (const [label, status] of [['Inputs', 'Full AI'], ['Extraction', 'Edited AI'], ['Code', 'Full AI'], ['Run', 'Full AI'], ['Report', 'Not run']]) {
    assert.match(blocked, new RegExp(`<th scope="row">${label}</th><td><span class="badge[^"]*">${status}</span></td>`));
  }
  assert.match(blocked, /id="auto-restore-baseline" aria-disabled="true"/);
  assert.doesNotMatch(blocked, /id="auto-restore-baseline" disabled/);
  assert.match(blocked, /Cannot restore yet: inputs\/data\.csv changed\./);
  assert.match(blocked, /Changes since AI run:/);
  // diff can_restore_baseline=false overrides stale provenance can_restore_baseline=true
  const diffBlocked = provenanceHtml({ ...base, can_restore_baseline: true, restore_blockers: [] }, { baseline_id: 'b1', captured_at: '2026-12-23T00:00:00Z', added: [], modified: [], deleted: [], input_mismatches: [], by_component: {}, events_since_baseline: [], can_restore_baseline: false, restore_blockers: ['job running'] });
  assert.match(diffBlocked, /id="auto-restore-baseline" aria-disabled="true"/);
  const busy = provenanceHtml({ ...base, can_restore_baseline: true, restore_blockers: [] }, null, { busy: true });
  assert.match(busy, /class="spinner"/);
  assert.match(busy, /aria-busy="true"/);
  const pure = provenanceHtml({ ...base, mode: 'pure_ai', reasons: [] }, null);
  assert.match(pure, /ok-badge.*Full AI/);
  assert.doesNotMatch(pure, /auto-restore-baseline/);
  const custom = provenanceHtml({ ...base, mode: 'custom', reasons: [] }, null);
  assert.match(custom, /<span class="badge ">Custom<\/span>/);
  assert.doesNotMatch(custom, /auto-restore-baseline/);
  console.log('Provenance UI rendering and restore gating passed.');
}
{
  // Shared extraction stage helpers, grouping, view routing, automation mode, and what a check shows of the extraction.
  const { groupLibraryEntries } = await load('src/renderer/library-list.ts');
  const paperPath = '/tmp/papers/example';
  const grouped = groupLibraryEntries([
    { id: 'ext', path: `${paperPath}/extraction`, paper_path: paperPath, track: null, missing: false },
    { id: 'orig', path: `${paperPath}/original_code`, paper_path: paperPath, track: 'original_code', missing: false },
    { id: 'rec', path: `${paperPath}/recreation`, paper_path: paperPath, track: 'recreation', missing: false },
    { id: 'solo', path: '/tmp/solo', track: 'recreation', missing: false },
  ]);
  assert.equal(grouped.size, 2);
  assert.deepEqual(grouped.get(paperPath).map((e) => e.id), ['ext', 'orig', 'rec']);
  assert.deepEqual(grouped.get('solo').map((e) => e.id), ['solo']);

  const { extractionBadge, extractionCounts, checkStateOf, extractionSectionHtml } = await load('src/renderer/paper-home.ts');
  assert.equal(checkStateOf('ready'), 'todo', 'a check that is ready has not run: no tick');
  assert.equal(checkStateOf('in_progress'), 'part', 'nothing runs: no spinner');
  assert.equal(checkStateOf('completed'), 'done');
  assert.equal(checkStateOf('interrupted'), 'need');
  assert.equal(checkStateOf('stale'), 'stale', 'going out of date changes the icon, whatever it was');
  const baseExt = {
    package_id: 'ext',
    path: `${paperPath}/extraction`,
    status: 'not_started',
    detail: '',
    target_count: 0,
    bundle_count: 0,
    same_result_groups: 0,
    main_claims_count: 0,
  };
  assert.deepEqual(extractionBadge({ ...baseExt, status: 'paused' }), { label: 'needs you', cls: 'warn-badge' });
  assert.deepEqual(extractionBadge({ ...baseExt, status: 'completed' }), { label: 'completed', cls: 'ok-badge' });
  assert.equal(extractionCounts(baseExt), '');
  assert.equal(extractionCounts({ ...baseExt, target_count: 1, main_claims_count: 2 }), '1 target · 2 main claims');
  const v1Html = extractionSectionHtml({ path: paperPath, extraction: null });
  assert.match(v1Html, /Each check has its own targets/);
  const v2Running = extractionSectionHtml({ path: paperPath, extraction: { ...baseExt, status: 'running', stage: 'passages' } });
  assert.match(v2Running, /class="spinner"/);
  assert.match(v2Running, /id="ext-cancel"/);
  const v2Done = extractionSectionHtml({ path: paperPath, extraction: { ...baseExt, status: 'completed', target_count: 4 } });
  assert.match(v2Done, /4 targets/);
  assert.doesNotMatch(v2Done, /snapshot/i);

  // Open, its stages have the other buttons.
  const v2Open = extractionSectionHtml({ path: paperPath, extraction: { ...baseExt, status: 'completed', target_count: 4 } }, { open: true });
  assert.match(v2Open, /id="ext-open" aria-expanded="true">Close extraction/);
  assert.doesNotMatch(v2Open, /id="ext-run"/);

  const { packageOf } = await load('src/renderer/paper-home.ts');
  const packages = { packages: { original_code: { id: 'orig' }, recreation: null }, extraction: { package_id: 'ext' } };
  assert.deepEqual(['extraction', 'computational', 'descriptive', 'recreation'].map((p) => packageOf(packages, p)), ['ext', 'orig', 'orig', null]);

  const { changeWarningHtml, RUN_AGAIN, sharedStageHtml } = await load('src/renderer/shared-extraction.ts');
  const one = changeWarningHtml(['recreation'], 'edit targets');
  assert.match(one, /This invalidates the Recreation check</);
  assert.match(one, /If you edit targets, its results no longer count/);
  assert.doesNotMatch(one, /Full AI/);
  assert.match(changeWarningHtml(['recreation'], RUN_AGAIN), /This may invalidate the Recreation check</);
  const both = changeWarningHtml(['computational', 'recreation'], 'edit targets', true);
  assert.match(both, /the Computational and Recreation checks</);
  assert.match(both, /from <b>Full AI<\/b> to <b>Edited AI<\/b>/);
  const shared = { extraction: 'ext', use: 'current', target_count: 67, used_by: ['recreation'] };
  assert.match(sharedStageHtml(shared), /Uses the paper’s extraction · 67 targets/);
  assert.doesNotMatch(sharedStageHtml(shared), /rp-use-extraction/);
  assert.match(sharedStageHtml({ ...shared, use: 'outdated' }), /id="rp-use-extraction" class="primary">Bring up to date/);
  assert.match(sharedStageHtml({ ...shared, use: 'outdated' }, true), /id="rp-use-extraction" class="primary" aria-disabled="true" aria-busy="true">Updating/);
  assert.match(sharedStageHtml({ ...shared, use: 'unused', target_count: 0 }), /no targets yet/);
  assert.match(sharedStageHtml({ ...shared, use: 'own' }), /Use them for the whole paper/);
  const unavailableHtml = sharedStageHtml({ ...shared, extraction: null, use: 'unavailable', target_count: 0, used_by: [] });
  assert.match(unavailableHtml, /class="warn-soft"/);
  assert.match(unavailableHtml, /missing, unregistered, or unreadable/);
  assert.doesNotMatch(unavailableHtml, /rp-use-extraction/);

  const { AutomationPanel } = await load('src/renderer/repro/automation.ts');
  const extPanel = new AutomationPanel({ extractionOnly: true, originalCode: false, app: { state: {}, jats: () => 'ex1' } });
  assert.equal(extPanel.request('start', true).mode, 'extraction');
  assert.equal(extPanel.request('start', true).allow_execution, false);
  assert.equal('max_revisions' in extPanel.request('start', true), false);
  assert.equal('actions_recipe' in extPanel.request('start', true), false);
  const extHtml = extPanel.html();
  assert.match(extHtml, /Extraction/);
  assert.doesNotMatch(extHtml, /auto-revisions|auto-template|auto-step-settings|auto-figures/);

  const { trackBadge } = await load('src/renderer/util.ts');
  assert.doesNotMatch(trackBadge(null), /extraction/);
  assert.match(trackBadge(null), /no track/);

  const calls = [];
  window.reprocrowd.call = async (method, args) => {
    calls.push([method, ...args]);
    return { ok: { data: { number: 1, targets: [] } } };
  };
  const pkg = (await load('src/renderer/api.ts')).forPackage('ext');
  await pkg.sharedExtraction();
  await pkg.useExtraction();
  await pkg.exportExtractionArchive(false);
  await pkg.patch('/targets/T001', { disabled: true }, { breaking: true });
  await pkg.del('/targets/T001/edit', { breaking: true });
  delete window.reprocrowd.call;
  assert.deepEqual(calls, [
    ['package', 'ext', 'pkg', 'GET', '/extraction/shared', undefined, undefined],
    ['package', 'ext', 'pkg', 'POST', '/extraction:use', {}, undefined],
    ['package', 'ext', 'pkg', 'PUT', '/extraction-archive', {}, { include_plan: false }],
    ['package', 'ext', 'pkg', 'PATCH', '/targets/T001', { disabled: true }, { breaking: true }],
    ['package', 'ext', 'pkg', 'DELETE', '/targets/T001/edit', undefined, { breaking: true }],
  ]);
  console.log('Extraction stage desktop contracts passed.');
}
{
  const { lastActivityTime, groupActivityTime, groupNeedsAttention, groupProvenanceMode, sortGroupsByActivity } = await load('src/renderer/library-list.ts');
  const mk = (id, activity, track = 'recreation') => ({ id, path: `/p/${id}`, track, activity });
  const a1 = { created_at: '2026-01-01T00:00:00Z', last_run: null, compared: null, verdict: null, verdict_headline: null, report_at: null, deposit: null };
  assert.equal(lastActivityTime(mk('x', null)), NaN);
  assert.equal(lastActivityTime(mk('x', { ...a1, report_at: '2026-01-02T00:00:00Z' })), Date.parse('2026-01-02T00:00:00Z'));
  assert.equal(lastActivityTime(mk('x', { ...a1, report_at: '2026-01-02T00:00:00Z', last_run: { status: 'succeeded', at: '2026-01-03T00:00:00Z' } })), Date.parse('2026-01-03T00:00:00Z'));
  assert.equal(lastActivityTime(mk('x', { ...a1, last_activity_at: '2026-01-05T00:00:00Z', last_run: { status: 'succeeded', at: '2026-01-03T00:00:00Z' } })), Date.parse('2026-01-05T00:00:00Z'));

  assert.equal(groupActivityTime([mk('a', { ...a1, last_activity_at: '2026-01-02T00:00:00Z' }), mk('b', { ...a1, last_activity_at: '2026-01-04T00:00:00Z' })]), Date.parse('2026-01-04T00:00:00Z'));
  assert.ok(Number.isNaN(groupActivityTime([mk('a', null)])));

  assert.equal(groupNeedsAttention([mk('a', a1)]), false);
  assert.equal(groupNeedsAttention([mk('a', { ...a1, automation_status: 'paused' })]), true);
  assert.equal(groupNeedsAttention([mk('a', { ...a1, automation_status: 'failed' })]), true);
  assert.equal(groupNeedsAttention([mk('a', { ...a1, automation_status: 'interrupted' })]), true);
  assert.equal(groupNeedsAttention([mk('a', { ...a1, last_run: { status: 'timeout', at: '2026-01-02T00:00:00Z' } })]), true);
  assert.equal(groupNeedsAttention([mk('a', { ...a1, automation_status: 'running', last_run: { status: 'succeeded', at: '2026-01-02T00:00:00Z' } })]), false);

  assert.equal(groupProvenanceMode([mk('a', a1)]), null);
  assert.equal(groupProvenanceMode([mk('ext', { ...a1, provenance_mode: 'edited_ai' }, null), mk('rec', { ...a1, provenance_mode: 'pure_ai' }, 'recreation')]), 'pure_ai');
  assert.equal(groupProvenanceMode([mk('a', { ...a1, provenance_mode: 'pure_ai' }), mk('b', { ...a1, provenance_mode: 'edited_ai' })]), 'edited_ai');
  assert.equal(groupProvenanceMode([mk('ext', { ...a1, provenance_mode: 'custom' }, null)]), 'custom');

  const sorted = sortGroupsByActivity([
    { key: 'unknown-b', members: [mk('ub', null)] },
    { key: 'tie-b', members: [mk('tb', { ...a1, last_activity_at: '2026-02-01T00:00:00Z' })] },
    { key: 'newest', members: [mk('n', { ...a1, last_activity_at: '2026-03-01T00:00:00Z' })] },
    { key: 'tie-a', members: [mk('ta', { ...a1, last_activity_at: '2026-02-01T00:00:00Z' })] },
    { key: 'unknown-a', members: [mk('ua', null)] },
  ]);
  assert.deepEqual(sorted.map((g) => g.key), ['newest', 'tie-a', 'tie-b', 'unknown-a', 'unknown-b']);
  console.log('Activity sorting & provenance summary contracts passed.');
}
{
  const { shouldWarnVoidPureAi, PURE_AI_VOIDING_LABEL } = await load('src/renderer/pure-ai-guard.ts');
  assert.equal(shouldWarnVoidPureAi('pure_ai', true), true);
  assert.equal(shouldWarnVoidPureAi('pure_ai', false), false);
  assert.equal(shouldWarnVoidPureAi('edited_ai', true), false);
  assert.equal(shouldWarnVoidPureAi('custom', true), false);
  assert.equal(shouldWarnVoidPureAi(null, true), false);
  assert.ok(PURE_AI_VOIDING_LABEL.targetEdit && PURE_AI_VOIDING_LABEL.manualRevision);

  const { formatRelativeActivity, countOtherNeedsAttention, buildPaperGroups } = await load('src/renderer/sidebar.ts');
  const now = Date.parse('2026-12-27T12:00:00Z');
  assert.equal(formatRelativeActivity(NaN, now), 'No recorded activity');
  assert.equal(formatRelativeActivity(now - 10_000, now), 'Active just now');
  assert.equal(formatRelativeActivity(now - 5 * 60_000, now), 'Active 5 min ago');
  assert.equal(formatRelativeActivity(now - 3600_000, now), 'Active 1 hour ago');
  assert.equal(formatRelativeActivity(now - 3 * 86400_000, now), 'Active 3 days ago');

  assert.equal(countOtherNeedsAttention([
    { key: 'a', needsAttention: true },
    { key: 'b', needsAttention: true },
    { key: 'c', needsAttention: false },
  ], 'a'), 1);

  const base = { created_at: '2026-12-20T00:00:00Z', last_run: null, compared: null, verdict: null, verdict_headline: null, report_at: null, deposit: null };
  const groups = buildPaperGroups([
    { id: 'old', path: '/p/old', title: 'Old', track: 'recreation', missing: false, activity: { ...base, last_activity_at: '2026-12-21T00:00:00Z' } },
    { id: 'new-ext', path: '/p/new/extraction', paper_path: '/p/new', title: 'New', track: null, missing: false, activity: { ...base, last_activity_at: '2026-12-26T00:00:00Z', automation_status: 'paused' } },
    { id: 'new-rec', path: '/p/new/recreation', paper_path: '/p/new', title: 'New', track: 'recreation', missing: false, activity: { ...base, last_activity_at: '2026-12-25T00:00:00Z', provenance_mode: 'pure_ai' } },
  ]);
  assert.equal(groups.length, 2);
  assert.equal(groups[0].key, '/p/new');
  assert.equal(groups[0].needsAttention, true);
  assert.equal(groups[0].status, "Incomplete");
  assert.equal(groups[1].status, "Not run");

  const group = (...activities) => buildPaperGroups(activities.map((activity, i) => ({
    id: String(i), path: "/p/" + i, paper_path: "/p", track: i ? "recreation" : "original_code",
    missing: false, activity: { ...base, ...activity },
  })))[0];
  const status = (...activities) => group(...activities).status;
  const report = { report_at: "2026-12-25T00:00:00Z" };
  const job = (status, at = "2026-12-26T00:00:00Z") => ({ status, at });
  for (const field of ["extraction_status", "automation_status"]) {
    assert.equal(status({ [field]: "running" }, report), "Running");
    const failedGroup = group({ [field]: "failed" }, report);
    assert.equal(failedGroup.status, "Failed");
    assert.equal(failedGroup.needsAttention, true);
    assert.equal(status({ [field]: "paused" }), "Incomplete");
    for (const stopped of ["cancelled", "interrupted"]) {
      const stoppedGroup = group({ [field]: stopped }, report);
      assert.equal(stoppedGroup.status, "Incomplete");
      assert.equal(stoppedGroup.needsAttention, true);
    }
  }
  for (const field of ["last_job", "last_run"]) {
    assert.equal(status({ [field]: job("running") }, { automation_status: "failed" }), "Running");
    assert.equal(status({ [field]: job("succeeded") }), "Incomplete");
    assert.equal(status({ ...report, [field]: job("succeeded") }), "Incomplete");
    for (const stopped of ["failed", "timeout"]) {
      const failedGroup = group({ [field]: job(stopped) });
      assert.equal(failedGroup.status, "Failed");
      assert.equal(failedGroup.needsAttention, true);
      for (const at of ["2026-12-24T00:00:00Z", "2026-12-25T00:00:00Z"]) {
        const doneGroup = group({ ...report, automation_status: "completed", verdict: "failed_reproduction", [field]: job(stopped, at) });
        assert.equal(doneGroup.status, "Done");
        assert.equal(doneGroup.needsAttention, false);
        for (const verdict of ["blocked", "stale_or_invalid"]) {
          const unfinished = group({ ...report, automation_status: "completed", verdict, [field]: job(stopped, at) });
          assert.equal(unfinished.status, "Incomplete");
          assert.equal(unfinished.needsAttention, true);
        }
      }
      const afterReport = group({ ...report, [field]: job(stopped, "2026-12-26T00:00:00Z") });
      assert.equal(afterReport.status, "Failed");
      assert.equal(afterReport.needsAttention, true);
    }
    for (const stopped of ["cancelled", "interrupted"]) {
      const stoppedGroup = group({ [field]: job(stopped) });
      assert.equal(stoppedGroup.status, "Incomplete");
      assert.equal(stoppedGroup.needsAttention, true);
      const notSuperseded = group({ ...report, [field]: job(stopped, "2026-12-24T00:00:00Z") });
      assert.equal(notSuperseded.status, "Incomplete");
      assert.equal(notSuperseded.needsAttention, true);
    }
  }
  // A check that is out of date is unfinished, however it ended; a failure of what is current still counts.
  const superseded = { outdated: true, automation_status: "failed", automation_outdated: true, last_job: { ...job("failed"), outdated: true } };
  assert.equal(status(superseded), "Incomplete");
  assert.equal(group(superseded).needsAttention, false);
  assert.equal(status(superseded, report), "Incomplete");
  assert.equal(status(superseded, { last_job: job("failed") }), "Failed");
  assert.equal(status({ ...superseded, last_job: job("failed") }), "Failed");
  assert.equal(status({ ...superseded, last_job: job("running") }), "Running");
  assert.equal(status({ ...report, outdated: true, automation_status: "completed", automation_outdated: true }), "Incomplete");
  assert.equal(status({ compared: { matched: 1, total: 2 } }), "Incomplete");
  assert.equal(status({ has_target_history: true }), "Incomplete");
  assert.equal(status({ has_target_history: true }, report), "Done");
  assert.equal(status({ automation_status: "completed" }), "Done");
  for (const paper_path of [undefined, "/p"]) { // a finished extraction, on its own or in a paper, is only the first stage
    const [extraction] = buildPaperGroups([{ id: "ext", path: "/p/ext", paper_path, track: null, missing: false, activity: { ...base, automation_status: "completed" } }]);
    assert.equal(extraction.status, "Incomplete");
  }
  for (const known of [{}, report, { automation_status: "completed" }, { deposit: { status: "published" } }])
    assert.equal(status({ ...known, runs_unreadable: true }), "Incomplete");
  assert.equal(status({ runs_unreadable: true, last_job: job("running") }), "Running");
  assert.equal(status({ runs_unreadable: true, last_run: job("failed") }), "Failed");
  assert.equal(status({ deposit: { status: "published" } }), "Done");
  assert.equal(groups[0].provenance, 'pure_ai');
  console.log('Pure AI guard and sidebar pure contracts passed.');
}
{
  const { readFileSync } = await import('node:fs');
  const { newsFadeState } = await load('src/renderer/home.ts');
  assert.deepEqual(newsFadeState(0, 400, 400), { up: false, down: false });
  assert.deepEqual(newsFadeState(0, 800, 400), { up: false, down: true });
  assert.deepEqual(newsFadeState(120, 800, 400), { up: true, down: true });
  assert.deepEqual(newsFadeState(400, 800, 400), { up: true, down: false });

  const newsSrc = readFileSync('src/renderer/news-data.ts', 'utf8');
  assert.doesNotMatch(newsSrc, /sample text/i, 'News copy must not include placeholder sample labels');

  const homeSrc = readFileSync('src/renderer/home.ts', 'utf8');
  assert.match(homeSrc, /class="nwrap"/);
  assert.match(homeSrc, /class="news"/);

  const cssSrc = readFileSync('src/renderer/style.css', 'utf8');
  assert.match(cssSrc, /body\.nav\s+#side-backdrop\s*\{[^}]*pointer-events:\s*auto/);

  const sidebarSrc = readFileSync('src/renderer/sidebar.ts', 'utf8');
  assert.match(sidebarSrc, /if\s*\(!g\s*\|\|\s*g\.missing\)\s*return;/);
  assert.match(sidebarSrc, /\.then\(\(\)\s*=>\s*\{\s*this\.theme\s*=\s*next;/);

  const llmSrc = readFileSync('src/renderer/llm.ts', 'utf8');
  assert.match(llmSrc, /AI needs attention/);
  assert.match(llmSrc, /isReadyProfile/);

  const errSrc = readFileSync('src/renderer/errors.ts', 'utf8');
  assert.match(errSrc, /#app\.rc-shell #main/);

  const mainSrc = readFileSync('src/renderer/main.ts', 'utf8');
  assert.match(mainSrc, /mountShell\(/);

  const nrSrc = readFileSync('src/renderer/new-repro.ts', 'utf8');
  assert.doesNotMatch(nrSrc, /name="runMode"/);
  assert.match(nrSrc, /aria-disabled/);
  console.log('Home News, shell mounting, and PR 438 fix contracts passed.');
}
{
  const { readFileSync } = await import('node:fs');
  const { extractMetaFields, formatPaperMetaLine, provenancePillHtml, paperHeaderHtml } = await load('src/renderer/paper-header.ts');
  const fields = extractMetaFields({
    authorships: [{ author: { display_name: 'A. Smith' } }, { author: { display_name: 'B. Jones' } }],
    publication_year: 2024,
    primary_location: { source: { display_name: 'Nature Methods' }, license: 'cc-by' },
    doi: 'https://doi.org/10.1038/example',
    open_access: { is_oa: true },
  });
  assert.equal(fields.doi, '10.1038/example');
  assert.equal(fields.openAccess, true);
  assert.equal(fields.license, 'cc-by');
  assert.equal(formatPaperMetaLine(fields), 'A. Smith, B. Jones (2024) · Nature Methods');
  assert.match(provenancePillHtml('pure_ai'), /data-provenance-badge="pure_ai"/);
  assert.match(provenancePillHtml('edited_ai'), /Edited AI/);
  const hdr = paperHeaderHtml({ title: 'Study Title', ...fields, provenance: 'pure_ai' });
  assert.match(hdr, /<h1 class="pf-title">Study Title<\/h1>/);
  assert.match(hdr, /data-ph-doi="10\.1038\/example"/);
  assert.match(hdr, /Open access/);

  const phSrc = readFileSync('src/renderer/paper-home.ts', 'utf8');
  assert.match(phSrc, /mountShell\(/);
  assert.match(phSrc, /sidebar\.setScope\(/);
  assert.match(phSrc, /bindPaperHeader\(/);
  assert.match(phSrc, /host\.packageMetadata\(/);
  assert.match(phSrc, /status === "cancelled"/);
  const sidebarForToggle = readFileSync('src/renderer/sidebar.ts', 'utf8');
  assert.doesNotMatch(sidebarForToggle, /id="mode-toggle"|toggle-mode|data-mode-toggle|role="switch"/i, 'Sidebar must not contain a Full AI / Step by step toggle');
  console.log('Paper-first header and dossier shell contracts passed.');
}
{
  const { readFileSync } = await import('node:fs');
  const { stageReceiptText, toSidebarStageState } = await load('src/renderer/repro/wizard.ts');
  assert.equal(toSidebarStageState('done'), 'done');
  assert.equal(toSidebarStageState('running'), 'running');
  assert.equal(toSidebarStageState('failed'), 'bad');
  assert.equal(toSidebarStageState('stopped'), 'need');
  assert.equal(toSidebarStageState('outdated'), 'stale');
  const { withAiSettings, withExtraction } = await load('src/renderer/repro/step-states.ts');
  const ran = ['done', 'done', 'done', 'done', 'stopped', 'done', 'todo'];
  assert.deepEqual(withExtraction(ran, { use: 'outdated', rerun: false }), ['done', 'outdated', 'outdated', 'outdated', 'outdated', 'outdated', 'todo']);
  assert.deepEqual(withExtraction(ran, { use: 'unavailable', rerun: false }), ['done', 'outdated', 'outdated', 'outdated', 'outdated', 'outdated', 'todo']);
  // Nothing below a stage that is out of date still shows how it ended, in either check; what runs or never ran does.
  assert.deepEqual(withExtraction(['done', 'done', undefined, 'failed', undefined, 'failed', 'done'], { use: 'outdated', rerun: false }),
    ['done', 'outdated', undefined, 'outdated', undefined, 'outdated', 'outdated']);
  assert.deepEqual(withExtraction(['done', 'done', 'done', 'done', 'failed', 'running', 'todo'], { use: 'outdated', rerun: false }),
    ['done', 'outdated', 'outdated', 'outdated', 'outdated', 'running', 'todo']);
  // Once it took the change, only failures from before that are out of date.
  const failedRun = ['done', 'done', 'done', 'done', 'done', 'failed', 'done'], took = { use: 'current', rerun: true, taken_at: '2026-01-02T00:00:00Z' };
  const runAt = (created_at) => ({ type: 'run', created_at });
  assert.equal(withExtraction(failedRun, took, [runAt('2026-01-01T00:00:00Z')])[5], 'outdated');
  assert.deepEqual(withExtraction(failedRun, took, [runAt('2026-01-01T00:00:00Z'), runAt('2026-01-03T00:00:00Z')]).slice(5), ['failed', 'outdated']);
  assert.deepEqual(withExtraction(ran, { use: 'current', rerun: true }), ['done', 'done', 'done', 'done', 'stopped', 'outdated', 'todo']);
  assert.deepEqual(withExtraction(ran, { use: 'current', rerun: false }), ran);
  assert.deepEqual(withExtraction(ran), ran);
  const madeOtherwise = (extraction, coding) => ({ tasks: { extraction: { outdated: extraction }, coding: { outdated: coding } } });
  assert.deepEqual(withAiSettings(ran, madeOtherwise(['recreation'], []), 'recreation'), ['done', 'done', 'outdated', 'outdated', 'outdated', 'outdated', 'todo']);
  assert.deepEqual(withAiSettings(ran, madeOtherwise(['recreation'], []), 'recreation', true)[1], 'outdated'); // its own targets
  assert.deepEqual(withAiSettings(ran, madeOtherwise([], ['computational']), 'computational'), ['done', 'done', 'done', 'outdated', 'outdated', 'outdated', 'todo']);
  assert.deepEqual(withAiSettings(ran, madeOtherwise([], ['computational']), 'recreation'), ran); // another check's
  assert.deepEqual(withAiSettings(['done', 'done'], madeOtherwise(['extraction'], []), 'extraction'), ['done', 'outdated']);
  assert.deepEqual(withAiSettings(['done', 'failed'], madeOtherwise(['extraction'], []), 'extraction'), ['done', 'failed']); // nothing above it changed
  assert.deepEqual(withAiSettings(ran, null, 'recreation'), ran);
  assert.equal(toSidebarStageState('todo'), 'todo');

  const baseFacts = { originalCode: false, extractionOnly: false, inputCount: 3, targets: 12, actions: 4, hasReport: true, hasScript: true, runStatus: 'succeeded', codegenStatus: 'succeeded' };
  assert.equal(stageReceiptText(0, 'done', baseFacts), '3 input files');
  assert.equal(stageReceiptText(1, 'done', baseFacts), '12 targets');
  assert.equal(stageReceiptText(2, 'done', baseFacts), '4 analysis steps');
  assert.equal(stageReceiptText(5, 'running', baseFacts), 'Running…');
  assert.equal(stageReceiptText(5, 'failed', { ...baseFacts, runStatus: 'failed' }), 'Last run: failed');
  assert.equal(stageReceiptText(5, 'outdated', { ...baseFacts, runStatus: 'failed' }), 'Needs to run again');
  assert.equal(stageReceiptText(6, 'done', baseFacts), 'Report generated');
  assert.equal(stageReceiptText(1, 'done', { ...baseFacts, extractionOnly: true, targets: 1 }), '1 target extracted');

  const pkgSrc = readFileSync('src/renderer/package.ts', 'utf8');
  assert.match(pkgSrc, /mountShell\(/);
  assert.match(pkgSrc, /paperHeaderHtml\(/);
  assert.match(pkgSrc, /bindPaperHeader\(/);
  assert.doesNotMatch(pkgSrc, /rp-foot|rp-back|rp-next/, 'Legacy Back/Next footer bar must be removed');

  const wizSrc = readFileSync('src/renderer/repro/wizard.ts', 'utf8');
  assert.match(wizSrc, /async confirmPureAiEdit\(actionLabel: string\): Promise<Go \| null>/);
  assert.match(wizSrc, /confirmVoidPureAi\(/);
  assert.match(wizSrc, /\$\{this\.app\.prefix\}stage-\$\{k\}/);
  assert.doesNotMatch(wizSrc, /rp-foot|rp-back|rp-next/);

  console.log('Single-canvas workflow notebook contracts passed.');
}
{
  const { readFileSync } = await import('node:fs');
  const autoSrc = readFileSync('src/renderer/repro/automation.ts', 'utf8');
  assert.match(autoSrc, /Interrupt \/ Stop/);
  assert.doesNotMatch(autoSrc, /auto-intent-banner/);

  // Every Pure AI-voiding step module must gate mutations via confirmPureAiEdit.
  for (const rel of [
    'src/renderer/repro/inputs.ts',
    'src/renderer/repro/curation.ts',
    'src/renderer/repro/script.ts',
    'src/renderer/repro/codegen.ts',
    'src/renderer/repro/mappings.ts',
    'src/renderer/repro/run.ts',
  ]) {
    const src = readFileSync(rel, 'utf8');
    assert.match(src, /confirmPureAiEdit\(/, `${rel} must guard Pure AI-voiding actions`);
  }

  // Dependency installation preserves Pure AI provenance and must not trigger the void-badge warning.
  const scriptSrc = readFileSync('src/renderer/repro/script.ts', 'utf8');
  const runSrc = readFileSync('src/renderer/repro/run.ts', 'utf8');
  assert.doesNotMatch(readFileSync('src/renderer/pure-ai-guard.ts', 'utf8'), /installPackages/);
  assert.doesNotMatch(scriptSrc, /installPackages/);
  assert.doesNotMatch(runSrc, /installPackages/);
  assert.match(scriptSrc, /PURE_AI_VOIDING_LABEL\.originalCodeAssistant/);
  assert.match(runSrc, /PURE_AI_VOIDING_LABEL\.manualRun/);

  // The warning comes before the change starts. In the paper's extraction it says which checks the change invalidates.
  const curSrc = readFileSync('src/renderer/repro/curation.ts', 'utf8');
  assert.doesNotMatch(curSrc, /busy\("edit",[\s\S]{0,160}confirmPureAiEdit/, 'Guard must run before busy() so cancel is not reported as done');
  assert.match(readFileSync('src/renderer/repro/wizard.ts', 'utf8'), /confirmPureAiEdit[\s\S]*?this\.extractionOnly[\s\S]*?confirmExtractionChange[\s\S]*?await confirmVoidPureAi/);
  // The backend refuses such a change unless it says `breaking`, so each one sends what the person answered. A step's settings aren't in the extraction.
  const changes = curSrc.split('\n').filter((l) => /w\.pkg\.(post|put|patch|del)\b/.test(l) && !/step-settings|:preview|patch\(path,|\/review`/.test(l));
  assert.equal(changes.length, 18);
  for (const l of changes) assert.match(l, /, go\)/, l.trim());

  // Only the report with non-default comparison settings needs a badge warning.
  const { customComparison, loadUiState } = await load('src/renderer/state.ts');
  const defaults = loadUiState(null).compare;
  assert.equal(customComparison(defaults), false);
  assert.equal(customComparison({ ...defaults, rounding: 0 }), true);
  assert.equal(customComparison({ ...defaults, partial_units: 0 }), true);
  const { affectsPureAiCheck } = await load('src/renderer/paper-home.ts');
  const paper = { packages: { original_code: { id: 'a' }, recreation: { id: 'b' } } };
  const modes = new Map([['a', 'edited_ai'], ['b', 'pure_ai']]);
  assert.equal(affectsPureAiCheck(paper, 'data', modes), true);
  assert.equal(affectsPureAiCheck(paper, 'code', modes), false);
  modes.set('a', 'pure_ai');
  assert.equal(affectsPureAiCheck(paper, 'code', modes), true);
  assert.equal(affectsPureAiCheck(paper, 'data', new Map()), false);
  const providers = readFileSync('src/renderer/profiles.ts', 'utf8');
  assert.match(providers, /await confirmPureAiEdit\(PURE_AI_VOIDING_LABEL.providersEdit\)[\s\S]*?body.hidden = false/);
  const reportSrc = readFileSync('src/renderer/repro/report.ts', 'utf8');
  assert.match(reportSrc, /customComparison\(comparison\) && !\(await this.w.confirmPureAiEdit\(PURE_AI_VOIDING_LABEL.reportEdit\)/);
  assert.equal(reportSrc.match(/confirmPureAiEdit|confirmVoidPureAi/g).length, 1);

  // Tabular numerals applied to comparison numeric columns.
  assert.match(runSrc, /<td class="num">/);
  console.log('Pure AI guard wiring, and evidence polish contracts passed.');
}
{
  // One page: which stages are unfolded by themselves.
  const { openStages } = await load('src/renderer/repro/wizard.ts');
  const todo = Array(7).fill('todo');
  assert.deepEqual(openStages(todo), [true, false, false, false, false, false, false], 'a new check starts with its inputs');
  const reached = ['done', 'done', 'done', 'failed', 'todo', 'todo', 'todo'];
  assert.deepEqual(openStages(reached), [true, true, true, true, true, false, false], 'everything up to the next thing to do');
  assert.deepEqual(openStages(Array(7).fill('done')), Array(7).fill(true));
  assert.equal(openStages(Array(7).fill('done'), { originalCode: true })[2], false, "the original-code track doesn't use the analysis plan");
  const chosen = new Map([[0, false], [6, true]]);
  assert.deepEqual(openStages(reached, { chosen }), [false, true, true, true, true, false, true], 'what the person folds or unfolds wins');

  const { listCut, underHeading } = await load('src/renderer/repro/curation.ts');
  assert.equal(listCut(16), 0);
  assert.equal(listCut(17), 12);
  assert.equal(underHeading('Change in weight, p-value', 'Change in weight'), 'P-value');
  assert.equal(underHeading('Change in weight', 'Change in weight'), 'Change in weight');
  assert.equal(underHeading('Mean age', ''), 'Mean age');
  console.log('One-page workflow contracts passed.');
}
{
  // Publication destination guards (finding 3), quit probe decision (finding 11), and settings restart/capture (findings 11 & 17).
  const {
    pilotRepoChanged,
    zenodoUploadTargetChanged,
    zenodoSubmitterChanged,
    quitDecision,
  } = await load('src/main/publish-guard.ts');
  const { settingsRequireRestart, restartConfirmSpec } = await load('src/renderer/settings-guard.ts');

  // GitHub pilots repo drift
  assert.equal(pilotRepoChanged('forrtproject/reprocrowd-pilots', 'forrtproject/reprocrowd-pilots'), false);
  assert.equal(pilotRepoChanged('  forrtproject/reprocrowd-pilots ', 'forrtproject/reprocrowd-pilots'), false);
  assert.equal(pilotRepoChanged('forrtproject/reprocrowd-pilots', '', 'forrtproject/reprocrowd-pilots'), false);
  assert.equal(pilotRepoChanged('', 'forrtproject/reprocrowd-pilots', 'forrtproject/reprocrowd-pilots'), false);
  assert.equal(pilotRepoChanged('forrtproject/reprocrowd-pilots', 'other/repo'), true);
  assert.equal(pilotRepoChanged('', 'other/repo', 'forrtproject/reprocrowd-pilots'), true);
  assert.equal(pilotRepoChanged(undefined, 'other/repo'), false);

  // Zenodo upload target drift (sandbox + creator identity)
  const me = { name: 'Doe, Jane', orcid: '0000-0002-1694-233X', affiliation: 'Test U' };
  assert.equal(zenodoUploadTargetChanged({ sandbox: true, creator: me }, { sandbox: true, creator: { name: ' Doe, Jane ', orcid: '0000-0002-1694-233X', affiliation: 'Test U ' } }), false);
  assert.equal(zenodoUploadTargetChanged({ sandbox: true, creator: me }, { sandbox: false, creator: me }), true);
  assert.equal(zenodoUploadTargetChanged({ sandbox: true, creator: me }, { sandbox: true, creator: { ...me, name: 'Roe, John' } }), true);
  assert.equal(zenodoUploadTargetChanged({ sandbox: true, creator: me }, { sandbox: true, creator: { ...me, orcid: '0000-0001-2345-6789' } }), true);
  assert.equal(zenodoUploadTargetChanged({ sandbox: true, creator: me }, { sandbox: true, creator: { ...me, affiliation: 'Other U' } }), true);
  assert.equal(zenodoUploadTargetChanged({ sandbox: false, creator: me }, { sandbox: false, creator: undefined }), true);

  // Zenodo publish submitter drift
  assert.equal(zenodoSubmitterChanged(me, { name: 'Doe, Jane', orcid: '0000-0002-1694-233X', affiliation: ' Test U' }), false);
  assert.equal(zenodoSubmitterChanged(me, { ...me, orcid: '' }), true);
  assert.equal(zenodoSubmitterChanged(me, undefined), true);
  assert.equal(zenodoSubmitterChanged(undefined, me), false);

  // Quit confirmation decisions
  assert.equal(quitDecision('stopped', { ok: false }), 'allow');
  assert.equal(quitDecision('running', { ok: true, work: [] }), 'allow');
  assert.equal(quitDecision('running', { ok: true, work: ['Full AI'] }), 'warn_running');
  assert.equal(quitDecision('running', { ok: false }), 'warn_unknown');

  // Settings restart detection & prompt spec
  const baseCfg = { backendCmd: '', backendConfig: 'a = 1', zenodo: { sandbox: true, community: '' } };
  assert.equal(settingsRequireRestart(baseCfg, { ...baseCfg, zenodo: { ...baseCfg.zenodo } }), false);
  assert.equal(settingsRequireRestart(baseCfg, { ...baseCfg, backendCmd: 'custom' }), true);
  assert.equal(settingsRequireRestart(baseCfg, { ...baseCfg, backendConfig: 'a = 2' }), true);
  assert.equal(settingsRequireRestart(baseCfg, { ...baseCfg, zenodo: { sandbox: false, community: '' } }), true);
  assert.equal(settingsRequireRestart(baseCfg, { ...baseCfg, zenodo: { sandbox: true, community: 'reprocrowd' } }), true);

  assert.equal(restartConfirmSpec({ ok: true, work: [] }), null);
  assert.equal(restartConfirmSpec({ ok: true, work: ['codegen'] })?.confirmLabel, 'Stop it and save');
  assert.equal(restartConfirmSpec({ ok: true, work: ['codegen'] }, 'Stop it and restart')?.confirmLabel, 'Stop it and restart');
  assert.equal(restartConfirmSpec({ ok: false })?.confirmLabel, 'Restart anyway');

  // Wiring checks
  const read = (p) => fs.readFileSync(p, 'utf8');
  const reportSrc = read('src/renderer/repro/report.ts');
  assert.match(reportSrc, /const submission = \{[^}]*expectedRepo:\s*acct\.repo/);
  assert.match(reportSrc, /const draft = \{[^}]*expectedSandbox:\s*a\.sandbox[^}]*expectedCreator:\s*\{\s*\.\.\.a\.creator\s*\}/);
  assert.match(reportSrc, /depositAction\(id,\s*action,\s*action === "publish" \? \{ expectedSubmitter \} : undefined\)/);
  const mainApiSrc = read('src/main/api.ts');
  assert.match(mainApiSrc, /pilotRepoChanged\(/);
  assert.match(mainApiSrc, /zenodoUploadTargetChanged\(/);
  assert.match(mainApiSrc, /zenodoSubmitterChanged\(/);
  const mainIndexSrc = read('src/main/index.ts');
  assert.match(mainIndexSrc, /quitDecision\(/);
  const settingsSrc = read('src/renderer/settings.ts');
  assert.match(settingsSrc, /settingsRequireRestart\(/);
  assert.match(settingsSrc, /const previous = savedConfigText\(\);[\s\S]*?becfg !== previous[\s\S]*?backendConfig: previous/);
  assert.match(settingsSrc, /if \(becfg !== previous\) \{\s*await host\.saveBackendConfig\(becfg\);[\s\S]*?if \(token\) await host\.setZenodoToken/);
  assert.match(settingsSrc, /const nextCfg = q<HTMLTextAreaElement>\("\[name=becfg\]"\)\.value;[\s\S]*?await host\.saveBackendConfig\(nextCfg\);[\s\S]*?cfg\.backendConfig = nextCfg;/);
  console.log('Publication, shutdown, and settings safety contracts passed.');
}
{
  // Resume requests bind execution consent to the reviewed pass identity and updated_at timestamp.
  const { buildAutomationRequest, AutomationPanel } = await load('src/renderer/repro/automation.ts');
  const baseOpts = {
    allow: true,
    mode: 'full',
    extractionOnly: false,
    originalCode: false,
    template: '',
    scriptTemplate: null,
    targetsRecipe: '',
    actionsRecipe: '',
    selectPassages: true,
    linkSameResults: true,
    findStepSettings: true,
    findMainClaims: true,
    compareFigures: false,
    maxRevisions: 2,
    extraction: null,
  };
  const state = {
    started_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:01:00Z',
    problem: { code: 'execution_consent_required' },
  };
  const resumeBody = buildAutomationRequest({ ...baseOpts, action: 'resume', state });
  assert.equal(resumeBody.action, 'resume');
  assert.equal(resumeBody.allow_execution, true);
  assert.equal(resumeBody.expected_started_at, '2026-01-01T00:00:00Z');
  assert.equal(resumeBody.expected_updated_at, '2026-01-01T00:01:00Z');

  const startBody = buildAutomationRequest({ ...baseOpts, action: 'start', state: null });
  assert.equal(startBody.action, 'start');
  assert.equal(startBody.expected_started_at, undefined);
  assert.equal(startBody.expected_updated_at, undefined);
  const sent = [];
  const panel = new AutomationPanel({
    app: { jats: () => null }, pkg: { post: async (_, body) => sent.push(body) },
    confirmPureAiEdit: async () => ({}),
  });
  panel.act = async (_, fn) => fn();
  panel.w.confirmPureAiEdit = async () => null;
  await panel.submit('start');
  assert.deepEqual(sent, []);
  panel.state = state;
  panel.consent = async () => {
    panel.state = { ...state, updated_at: 'later' };
    panel.maxRevisions = 5;
    return true;
  };
  await panel.submit('resume');
  assert.equal(sent[0].expected_updated_at, state.updated_at);
  assert.equal(sent[0].allow_execution, true);
  panel.w.confirmPureAiEdit = async () => ({});
  panel.maxRevisions = 1;
  await panel.submit('start');
  assert.equal(sent[1].max_revisions, 1);
  const report = fs.readFileSync('src/renderer/repro/report.ts', 'utf8');
  for (const [method, request, send] of [['submitPilot', 'submission', 'pilotSubmit'], ['deposit', 'draft', 'deposit']]) {
    const body = report.split('private async ' + method + '()')[1].split('} catch')[0];
    const [before, after] = body.split('await confirmDialog(');
    assert.ok(before.includes('const ' + request + ' = { note: this.note.trim(), exclude: this.excludeList()'));
    assert.ok(after.includes('this.w.pkg.' + send + '(' + request + ')'));
  }
  console.log('Automation resume consent binding contracts passed.');
}
{
  // Finding 12: cancel before paper extraction registers on backend must abort launch,
  // and cancel after start retries briefly when the backend has not yet claimed the slot.
  const { ExtractionRunGuard } = await load('src/renderer/paper-home.ts');
  {
    const guard = new ExtractionRunGuard();
    const token = guard.begin();
    const messages = [];
    let backendCalls = 0;
    const outcome = await guard.requestCancel({
      cancelOnBackend: async () => { backendCalls++; return { cancelled: true }; },
      sleep: async () => {},
      say: (m) => messages.push(m),
    });
    assert.equal(outcome, 'aborted_before_start');
    assert.equal(backendCalls, 0);
    assert.deepEqual(messages, ['Cancelling before start…']);
    assert.equal(guard.shouldAbortBeforeStart(token), true);
    assert.equal(guard.markStartedOnBackend(token), false);
    assert.equal(guard.finish(token), true);
    assert.equal(guard.running, false);
  }
  {
    // Superseded token cannot finish or overwrite a newer run.
    const guard = new ExtractionRunGuard();
    const t1 = guard.begin();
    const t2 = guard.begin();
    assert.equal(guard.shouldAbortBeforeStart(t1), true);
    assert.equal(guard.markStartedOnBackend(t1), false);
    assert.equal(guard.finish(t1), false);
    assert.equal(guard.running, true);
    assert.equal(guard.isActive(t2), true);
    assert.equal(guard.markStartedOnBackend(t2), true);
    assert.equal(guard.finish(t2), true);
  }
  {
    // Cancel after start retries while backend returns cancelled: false and run is still active.
    const guard = new ExtractionRunGuard();
    const token = guard.begin();
    assert.equal(guard.markStartedOnBackend(token), true);
    const messages = [];
    let backendCalls = 0;
    let sleeps = 0;
    const outcome = await guard.requestCancel({
      cancelOnBackend: async () => {
        backendCalls++;
        return { cancelled: backendCalls >= 3 };
      },
      sleep: async () => { sleeps++; },
      say: (m) => messages.push(m),
    });
    assert.equal(outcome, 'cancelled');
    assert.equal(backendCalls, 3);
    assert.equal(sleeps, 2);
    assert.deepEqual(messages, ['Cancellation requested…']);
    assert.equal(guard.finish(token), true);
  }
  {
    // Retry stops immediately once the run finishes naturally while waiting.
    const guard = new ExtractionRunGuard();
    const token = guard.begin();
    assert.equal(guard.markStartedOnBackend(token), true);
    const messages = [];
    let backendCalls = 0;
    const outcome = await guard.requestCancel({
      cancelOnBackend: async () => {
        backendCalls++;
        return { cancelled: false };
      },
      sleep: async () => { guard.finish(token); },
      say: (m) => messages.push(m),
    });
    assert.equal(outcome, 'not_cancelled');
    assert.equal(backendCalls, 1);
    assert.deepEqual(messages, []);
  }
  {
    // External running extraction (not launched in this tab) dispatches cancel once without retrying.
    const guard = new ExtractionRunGuard();
    let backendCalls = 0;
    const messages = [];
    assert.equal(await guard.requestCancel({
      cancelOnBackend: async () => { backendCalls++; return { cancelled: true }; },
      sleep: async () => { throw new Error('should not sleep'); },
      say: (m) => messages.push(m),
    }), 'cancelled');
    assert.equal(backendCalls, 1);
    assert.deepEqual(messages, ['Cancellation requested…']);

    backendCalls = 0;
    messages.length = 0;
    assert.equal(await guard.requestCancel({
      cancelOnBackend: async () => { backendCalls++; return { cancelled: false }; },
      sleep: async () => { throw new Error('should not sleep'); },
      say: (m) => messages.push(m),
    }), 'not_cancelled');
    assert.equal(backendCalls, 1);
    assert.deepEqual(messages, []);
    assert.equal(guard.cancelRequested, false);
  }

  // Finding 18: descriptive-only stage progress reflects descriptive assessment state, never report.html.
  // One bundle so forPackage() and Wizard share the same ApiError class.
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'rc-desc-stage-'));
  const entry = path.join(tmpDir, 'entry.ts');
  fs.writeFileSync(entry, `export { descriptiveStageState, stageReceiptText, Wizard } from ${JSON.stringify(path.resolve('src/renderer/repro/wizard.ts'))};\nexport { forPackage } from ${JSON.stringify(path.resolve('src/renderer/api.ts'))};\n`);
  const { descriptiveStageState, stageReceiptText, Wizard, forPackage } = await load(entry);
  fs.rmSync(tmpDir, { recursive: true, force: true });
  const cases = [
    { hasReport: false, desc: undefined, expected: 'todo' },
    { hasReport: true, desc: undefined, expected: 'todo' },
    { hasReport: false, desc: { descriptive: { policy: 'p' }, stale: false }, expected: 'done' },
    { hasReport: true, desc: { descriptive: { policy: 'p' }, stale: false }, expected: 'done' },
    { hasReport: false, desc: { descriptive: { policy: 'p' }, stale: true }, expected: 'outdated' },
    { hasReport: true, desc: { descriptive: { policy: 'p' }, stale: true }, expected: 'outdated' },
    { hasReport: false, desc: 'invalid', expected: 'outdated' },
    { hasReport: true, desc: 'invalid', expected: 'outdated' },
  ];
  for (const c of cases) {
    assert.equal(descriptiveStageState(c.desc), c.expected, JSON.stringify(c));
  }
  const assessFacts = { originalCode: true, extractionOnly: false, assessmentOnly: true, inputCount: 2, hasReport: true, hasScript: false };
  assert.equal(stageReceiptText(0, 'todo', assessFacts), 'Not started');
  assert.equal(stageReceiptText(0, 'done', assessFacts), 'Assessment ready');
  assert.equal(stageReceiptText(0, 'outdated', assessFacts), 'Out of date');
  assert.equal(stageReceiptText(0, 'running', assessFacts), 'Running…');

  // Verify Wizard.readStates wires descriptive() into assessmentOnly state and signatures.
  {
    let navStages = [];
    const wizard = new Wizard({
      pkg: forPackage('p-desc'),
      stagesContainer: { addEventListener() {} },
      autoContainer: {},
      onStages(s) { navStages = s; },
      summary: () => ({ track: 'original_code' }),
      refreshAi: async () => ({ tasks: { extraction: { choice: null, source: 'default', outdated: [] }, coding: { choice: null, source: 'default', outdated: [] } } }),
    });
    const drawn = [];
    const stage0 = { index: 0, open: true, loaded: true, running: new Set(), saves: 0, part: { title: 'Descriptive' }, async render(q) { drawn.push(q); } };
    Object.assign(wizard, {
      assessmentOnly: true,
      stages: [stage0],
      autoHost: { index: -1, open: false, loaded: false, running: new Set(), saves: 0, async render() {} },
      auto: { active: false },
      syncStages() { this.drawNav(this.states); },
      followingFiles: true,
    });
    let descReply = { ok: { data: null } };
    let manifestReply = { resources: [{ path: 'report.html', hash: 'h1', reprocrowd: { kind: 'report' } }] };
    const prevCall = window.reprocrowd.call;
    const prevTimeout = window.setTimeout;
    window.setTimeout = setTimeout;
    window.reprocrowd.call = async (_method, [, method, , route]) => {
      if (method === 'saves') return { ok: 0 };
      if (route === '/descriptive') return descReply;
      if (route === '/manifest') return { ok: { data: manifestReply } };
      if (route === '/jobs') return { ok: { data: [] } };
      if (route === '/automation') return { ok: { data: null } };
      if (route === '/targets') return { ok: { data: [] } };
      if (route === '/provenance') return { ok: { data: null } };
      return { ok: { data: null } };
    };
    try {
      // report.html exists, descriptive absent -> todo
      await wizard.refreshStates();
      assert.equal(navStages[0].state, 'todo');
      assert.equal(navStages[0].detail, 'Not started');
      // descriptive becomes current (manifest unchanged) -> done and stage 0 reloads
      drawn.length = 0;
      descReply = { ok: { data: { descriptive: { policy: 'reprocrowd-descriptive/6' }, stale: false, stale_reason: null, in_report: false } } };
      await wizard.refreshStates();
      assert.equal(navStages[0].state, 'done');
      assert.equal(navStages[0].detail, 'Assessment ready');
      assert.deepEqual(drawn, [true]);
      // descriptive becomes stale (manifest unchanged) -> outdated and stage 0 reloads
      drawn.length = 0;
      descReply = { ok: { data: { descriptive: { policy: 'reprocrowd-descriptive/6' }, stale: true, stale_reason: 'code changed', in_report: false } } };
      await wizard.refreshStates();
      assert.equal(navStages[0].state, 'stale');
      assert.equal(navStages[0].detail, 'Out of date');
      assert.deepEqual(drawn, [true]);
      // descriptive becomes invalid -> outdated
      drawn.length = 0;
      descReply = { err: 'bad json', problem: { status: 422, code: 'descriptive_invalid', detail: 'bad json' } };
      await wizard.refreshStates();
      assert.equal(navStages[0].state, 'stale');
      assert.equal(navStages[0].detail, 'Out of date');
      assert.deepEqual(drawn, [true]);
    } finally {
      window.reprocrowd.call = prevCall;
      window.setTimeout = prevTimeout;
    }
  }

  // new-repro.ts: stale suggested folder resolution must not overwrite a newer suggestion, touched input, or aborted dialog.
  const { canApplySuggestedFolder } = await load('src/renderer/new-repro.ts');
  {
    let seq = 0;
    let folder = '';
    const sA = ++seq;
    const sB = ++seq;
    // B resolves first
    if (canApplySuggestedFolder({ touched: false, aborted: false, seq: sB, currentSeq: seq })) folder = 'paper-b';
    // A resolves later (stale)
    if (canApplySuggestedFolder({ touched: false, aborted: false, seq: sA, currentSeq: seq })) folder = 'paper-a';
    assert.equal(folder, 'paper-b');
    // User edits folder before C resolves
    const sC = ++seq;
    if (canApplySuggestedFolder({ touched: true, aborted: false, seq: sC, currentSeq: seq })) folder = 'paper-c';
    assert.equal(folder, 'paper-b');
    // Dialog aborted before D resolves
    const sD = ++seq;
    if (canApplySuggestedFolder({ touched: false, aborted: true, seq: sD, currentSeq: seq })) folder = 'paper-d';
    assert.equal(folder, 'paper-b');
    // Mode switch / clearLookupState bumps seq, invalidating pending request
    const sE = ++seq;
    seq++; // clearLookupState
    if (canApplySuggestedFolder({ touched: false, aborted: false, seq: sE, currentSeq: seq })) folder = 'paper-e';
    assert.equal(folder, 'paper-b');
  }
  console.log('Renderer state race & descriptive stage contracts passed.');
}
{
  const { readErrorProblem } = await load('src/main/http-error.ts');
  const problem = await readErrorProblem(
    new Response(JSON.stringify({ detail: [{ msg: 'field required' }] }), {
      status: 422,
      headers: { 'content-type': 'application/json' },
    }),
    'application/json',
  );
  assert.equal(problem.code, 'backend_error');
  assert.match(problem.detail, /field required/);

  const structured = await readErrorProblem(
    new Response(JSON.stringify({ code: 'job_running', detail: 'busy' }), {
      status: 409,
      headers: { 'content-type': 'application/problem+json' },
    }),
    'application/problem+json',
  );
  assert.equal(structured.code, 'job_running');
  assert.equal(structured.detail, 'busy');

  const { reportPreview } = await load('src/renderer/repro/report.ts');
  const prevDomParser = globalThis.DOMParser;
  globalThis.DOMParser = class {
    parseFromString() {
      return {
        images: [{ getAttribute: () => null }, { getAttribute: () => '' }],
        querySelector: () => null,
        querySelectorAll: () => [],
        createElement: () => ({ textContent: '' }),
        head: { append() {} },
        documentElement: { outerHTML: '<html></html>' },
      };
    }
  };
  try {
    const out = await reportPreview({}, '<img alt="placeholder">', 'hint');
    assert.match(out, /^<!doctype html>/);
  } finally {
    globalThis.DOMParser = prevDomParser;
  }
  console.log('Service error body & report preview missing-src contracts passed.');
}
