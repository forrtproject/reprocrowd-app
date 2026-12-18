// Fast checks of model scoping and the local profile settings transaction. No Electron, processes or settings writes.
import assert from 'node:assert/strict';
import { build } from 'esbuild';
import { parse } from 'smol-toml';

async function load(file) {
  const bundled = await build({ entryPoints: [file], bundle: true, write: false, format: 'esm', platform: 'node' });
  return import(`data:text/javascript;base64,${Buffer.from(bundled.outputFiles[0].text).toString('base64')}`);
}
globalThis.window = { reprocrowd: {} };
const { statusBadge } = await load('src/renderer/repro/jobs.ts');
const agent = { type: 'original_code_assist', status: 'succeeded', request: { model: 'sonnet' } };
assert.match(statusBadge({ ...agent, model_used: 'claude-sonnet-5-5' }), /claude-sonnet-5-5 \(requested sonnet\)/);
assert.match(statusBadge({ ...agent, type: 'codegen' }), /requested sonnet/);
assert.match(statusBadge({ ...agent, model_used: '<model>', request: {} }), /&lt;model&gt; \(requested CLI default\)/);
assert.doesNotMatch(statusBadge({ ...agent, type: 'run' }), /sonnet|model/);
// the preliminary layer's texts: a verb that agrees with one claim, and the step where each kind of item is confirmed
const { claimsRest, machineCaveat } = await load('src/renderer/repro/original-code.ts');
assert.equal(claimsRest(1), '1 claim rests');
assert.equal(claimsRest(2), '2 claims rest');
const suggested = { code: 'not_computed_by_code', origin: 'assistant', detail: 'never computed', target_ids: ['T4'] };
assert.equal(machineCaveat({ machine_confirmed: 1, machine_mappings: [], machine_blockers: [suggested], official_status: 'inconclusive' }),
  "Machine-generated: 1 claim rests on a model's work no person has reviewed (1 suggested blocker counted as accepted). " +
  'Certified verdict until a person reviews it: inconclusive. To review, accept the suggested blocker in Original code if correct. Then regenerate the report.');
assert.equal(machineCaveat({ machine_confirmed: 3, machine_mappings: ['T1', 'T2'], machine_blockers: [suggested], official_status: 'partial_reproduction' }),
  "Machine-generated: 3 claims rest on a model's work no person has reviewed (2 model mappings counted as confirmed, 1 suggested blocker counted as accepted). " +
  'Certified verdict until a person reviews them: partially reproduced. To review, confirm the mappings in Lookup mappings and accept the suggested blocker in Original code if correct. Run the authors’ code again after confirming mappings. Then regenerate the report.');
assert.match(machineCaveat({ machine_confirmed: 1, machine_mappings: ['T1'], machine_blockers: [], official_status: 'inconclusive' }), /\(1 model mapping counted as confirmed\)\. Certified verdict until a person reviews it: inconclusive\. To review, confirm the mapping in Lookup mappings if correct\. Run the authors’ code again after confirming mappings\. Then regenerate the report\.$/);
const { parseTableRows, parseOptions } = await load('src/renderer/repro/curation.ts');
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

// Reader view: the active card stays level with its passage; the cards before it stack upward, not pushing it down.
{
  const { cardTops } = await load('src/renderer/repro/aligned.ts');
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
const claude = { cli: 'claude', id: 'claude/sonnet' };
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
assert.equal(cliModel('codex/gpt-x'), 'gpt-x'); assert.equal(cliModel('claude/opus'), 'opus'); assert.equal(cliModel('deepseek/deepseek-v4-pro'), 'deepseek/deepseek-v4-pro');
const { parseCodexModels } = await load('src/main/models.ts');
assert.deepEqual(parseCodexModels(JSON.stringify({ models: [{ slug: 'gpt-x', display_name: 'GPT X', visibility: 'list' }, { slug: 'hidden', visibility: 'hide' }] })),
  [{ cli: 'codex', provider: 'codex', id: 'codex/gpt-x', name: 'GPT X' }]);
assert.deepEqual(parseCodexModels('not json'), []);
const { replaceProfile, configuredProfiles, applyProfileChange, replaceSandboxEnforcement, replaceDependencyInstallScope } = await load('src/main/profiles.ts');
const original = '# comment\n[openalex]\nmailto = "test@example.org"\n[llm]\ndefault_profile = "other"\n[llm.profiles.other]\nargv = ["other"]\noutput = "text"\n[agent.profiles.existing]\nargv = ["existing"]\nevents = "text"\n';
const profile = { argv: ['my-cli', '--model', '{model}'], model: '', effort: '', timeout_s: 10, output: 'text' };
const text = replaceProfile(original, 'llm', 'fixture', profile);
const before = parse(original), after = parse(text);
assert.deepEqual(after.openalex, before.openalex);
assert.deepEqual(after.agent, before.agent);
assert.deepEqual(after.llm.profiles.other, before.llm.profiles.other);
assert.equal(after.llm.default_profile, 'other');
assert.deepEqual({ ...configuredProfiles(text).llm.fixture }, { read_files_argv: [], json_schema_argv: [], ...profile });
assert.equal(configuredProfiles(original).agent.existing.timeout_s, 7200);
assert.equal(configuredProfiles(original).llm.other.model, "");
const codexProfile = { argv: ['codex', 'exec', '--json', '-'], model: '', effort: '', timeout_s: 10, events: 'codex-json', tools: [], exec_tools: [] };
assert.equal(parse(replaceProfile(original, 'agent', 'codex', codexProfile)).agent.profiles.codex.events, 'codex-json');
// backend.ts imports Electron, so its default configuration is read from the source text.
const DEFAULT_USER_CONFIG = (await import('node:fs')).readFileSync('src/main/backend.ts', 'utf8').match(/DEFAULT_USER_CONFIG = `([^`]*)`/)[1];
const backendExample = (await import('node:fs')).readFileSync('backend/config.example.toml', 'utf8');
assert.deepEqual(parse(DEFAULT_USER_CONFIG).run, parse(backendExample).run);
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
  { claude: 'cli_settings', opencode: 'cli_settings', codex: 'cli_settings' });
assert.equal(execRestriction({ ...shipped.claude, no_exec_argv: [] }), 'tool_allowlist'); // an older Claude profile: allowlist only
const presets = await load('src/renderer/profiles.ts'); // the Settings presets agree with the shipped defaults
assert.deepEqual([...shipped.codex.no_exec_argv], presets.CODEX_NO_EXEC);
assert.equal(shipped.opencode.no_exec_env.OPENCODE_PERMISSION, presets.OPENCODE_NO_EXEC);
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
console.log('Model scoping, profile validation, sandbox and dependency settings, failed-write/restart rollback and comment-preserving edits passed.');

// The library's status, sort and filter come only from the recorded activity; unknown facts are never guessed.
{
  const { stageOf, sortLib, filterLib } = await load('src/renderer/library-list.ts');
  const act = (o = {}) => ({ created_at: '2026-01-10T10:00:00Z', last_run: null, compared: null, verdict: null, report_at: null, deposit: null, ...o });
  assert.equal(stageOf(undefined), 'unknown');
  assert.equal(stageOf(act()), 'not-run');
  assert.equal(stageOf(act({ runs_unreadable: true })), 'unknown'); // an unreadable job record may be a run
  assert.equal(stageOf(act({ compared: { matched: 1, total: 2 } })), 'ran'); // results recorded without a run record
  assert.equal(stageOf(act({ last_run: { status: 'timeout', at: '2026-02-01T00:00:00Z' }, report_at: '2026-01-20T00:00:00Z' })), 'failed');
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
// ORCID iDs: the renderer checks the check digit as the backend does (#184)
{
  const { orcidProblem, orcidCanonical } = await load('src/renderer/util.ts');
  assert.equal(orcidProblem('0000-0002-1825-0097'), null);
  assert.equal(orcidProblem('https://orcid.org/0000-0002-1694-233x'), null);
  assert.equal(orcidCanonical('https://orcid.org/0000-0002-1694-233x'), '0000-0002-1694-233X');
  assert.match(orcidProblem('0000-0002-1825-0098'), /check digit/);
  assert.match(orcidProblem('1234'), /isn't an ORCID iD/);
}
