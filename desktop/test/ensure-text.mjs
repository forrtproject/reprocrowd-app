// Fast check of ensureText's fallback between JATS sources (Europe PMC, then PLOS), against a scripted backend.
// Electron is stubbed and the backend's HTTP client replaced, so nothing is started. ./docling is stubbed too: its
// pathDocling looks for a `docling` command on the PATH and in ~/.local/bin (searchPath adds that even when the PATH
// doesn't have it), and one older than its MIN_VERSION would turn Docling off here (doclingAvailable in api.ts).
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { build } from 'esbuild';

const anything = new Proxy(function () {}, { get: (_, k) => (k === Symbol.toPrimitive ? () => '' : anything), apply: () => anything, construct: () => anything });
globalThis.__anything = anything;
const stubs = {
  name: 'stubs',
  setup(b) {
    b.onResolve({ filter: /^electron(-updater)?$/ }, () => ({ path: 'electron', namespace: 'stub' }));
    b.onResolve({ filter: /^\.\/service$/ }, () => ({ path: 'service', namespace: 'stub' }));
    b.onResolve({ filter: /^\.\/docling$/ }, () => ({ path: 'docling', namespace: 'stub' }));
    b.onLoad({ filter: /^electron$/, namespace: 'stub' }, () => ({ contents: 'module.exports = globalThis.__anything;', loader: 'js' }));
    b.onLoad({ filter: /^service$/, namespace: 'stub' }, () => ({
      loader: 'js',
      contents: `export class ServiceError extends Error { constructor(m, p) { super(m); this.problem = p; } }
        globalThis.__ServiceError = ServiceError;
        export const request = (method, p, opts = {}) => globalThis.__backend(method, p, opts);
        export const get = async (p, query) => (await request("GET", p, { query })).data;
        export const post = async (p, json) => (await request("POST", p, { json })).data;`,
    }));
    // globalThis.__docling: { path?: a `docling` command found (pathDocling's result), canInstall? }; none by default.
    b.onLoad({ filter: /^docling$/, namespace: 'stub' }, () => ({
      loader: 'js',
      contents: `export const pathDocling = () => globalThis.__docling?.path;
        export const status = () => ({ canInstall: !!globalThis.__docling?.canInstall, running: false, installed: false });
        export const converterArgv = () => undefined;
        export const install = async () => {};
        export const cancel = () => {};`,
    }));
  },
};
// Packages stay external, so the bundle goes where node_modules resolves (test-output/, not committed).
const outfile = path.resolve('test-output', `ensure-text-${process.pid}.mjs`);
await build({ entryPoints: [path.resolve('src/main/api.ts')], bundle: true, loader: { '.toml': 'text' }, outfile, format: 'esm', platform: 'node', packages: 'external', plugins: [stubs], logLevel: 'error' });
let mod;
try {
  mod = await import(pathToFileURL(outfile).href);
} finally {
  fs.rmSync(outfile, { force: true });
}
const { ensureText } = mod;
const ServiceError = globalThis.__ServiceError;

const EPMC = { id: 'c-epmc', label: 'Europe PMC JATS (PMC1)', format: 'jats' };
const PLOS = { id: 'c-plos', label: 'PLOS JATS', format: 'jats' };
const fail = (code) => { throw new ServiceError(`${code}!`, { status: 422, code }); };

/** Runs ensureText on a package with no full text, against `answers` (candidate id → what downloading and parsing do). */
async function run(answers) {
  const calls = [];
  let n = 0;
  globalThis.__backend = async (method, p, opts) => {
    calls.push(`${method} ${p.replace('/v1/packages/pkg', '')}${opts.json?.candidate ? ` ${opts.json.candidate}` : ''}`);
    if (method === 'GET' && /\/(fulltexts|extractions)$/.test(p)) return { data: [] };
    if (p.endsWith('/fulltexts/candidates')) return { data: { candidates: [EPMC, PLOS], notes: [] } };
    if (method === 'POST' && p.endsWith('/fulltexts')) {
      if (opts.json.document_role !== 'article') throw new Error(`the paper is added without document_role "article": ${JSON.stringify(opts.json)}`);
      const a = answers[opts.json.candidate];
      if (a.download) fail(a.download);
      return { data: { name: `ft-jats${n++ ? `-${n}` : ''}`, candidate: opts.json.candidate } };
    }
    if (method === 'POST' && p.endsWith('/extractions')) {
      const a = answers[calls.filter((c) => c.startsWith('POST /fulltexts')).at(-1).split(' ').at(-1)];
      if (a.parse) fail(a.parse);
      return { data: { name: 'ex-jats' } };
    }
    if (method === 'DELETE') return { data: null };
    throw new Error(`unexpected ${method} ${p}`);
  };
  try {
    return { name: await ensureText('pkg'), calls };
  } catch (e) {
    return { error: e, calls };
  }
}

// Europe PMC's file can't be parsed: it is deleted, and PLOS's is used.
let r = await run({ 'c-epmc': { parse: 'parse_failed' }, 'c-plos': {} });
assert.equal(r.name, 'ex-jats');
assert.deepEqual(r.calls.slice(3), ['POST /fulltexts c-epmc', 'POST /extractions', 'DELETE /fulltexts/ft-jats', 'POST /fulltexts c-plos', 'POST /extractions']);
// Europe PMC's can't be downloaded: PLOS's is used, nothing to delete.
r = await run({ 'c-epmc': { download: 'download_failed' }, 'c-plos': {} });
assert.equal(r.name, 'ex-jats');
assert.ok(!r.calls.some((c) => c.startsWith('DELETE')));
// Neither works: refused, and no unparseable file is left behind.
r = await run({ 'c-epmc': { download: 'integrity_check_failed' }, 'c-plos': { parse: 'parse_failed' } });
assert.equal(r.error.problem.code, 'jats_unavailable');
assert.match(r.error.message, /PLOS JATS: parse_failed!/);
assert.equal(r.calls.at(-1), 'DELETE /fulltexts/ft-jats');
// Any other failure isn't the source's fault: it stops there.
r = await run({ 'c-epmc': { parse: 'backend_timeout' }, 'c-plos': {} });
assert.equal(r.error.problem.code, 'backend_timeout');
assert.ok(!r.calls.includes('POST /fulltexts c-plos'));

/** Runs ensureText on a package with a local PDF (ft-local) and nothing parsed; `docling`: whether it is installed,
 * `convert` / `parseDocling`: the error code converting / parsing its output gives, if any. */
async function runPdf({ docling, convert, parseDocling, emptyPages, leftover }) {
  const calls = [], notes = [];
  globalThis.__backend = async (method, p, opts) => {
    calls.push(`${method} ${p.replace('/v1/packages/pkg', '')}${opts.json?.converter ? ` ${opts.json.converter}` : ''}${opts.json?.fulltext ? ` ${opts.json.fulltext}` : ''}`);
    if (method === 'GET' && p.endsWith('/fulltexts')) return { data: [
      { name: 'ft-local', reprocrowd: { flavor: 'pdf', check: { notes: ['3 page(s)', ...(emptyPages ? [`no text layer on page(s) ${emptyPages} (scanned?)`] : [])] } } },
      ...(leftover ? [{ name: 'ft-docling', reprocrowd: { flavor: 'docling', origin: { type: 'conversion', source: 'ft-local', converter: 'docling' } } }] : [])] };
    if (method === 'GET' && p.endsWith('/extractions')) return { data: [] };
    if (method === 'GET' && p === '/v1/converters') return { data: [{ name: 'grobid', available: false }, { name: 'docling', available: docling }] };
    if (method === 'POST' && p.endsWith('/fulltexts')) {
      if (convert === 'duplicate_fulltext') throw new ServiceError('dup', { status: 409, code: convert, resource: 'ft-docling-1' });
      if (convert) fail(convert);
      return { data: { name: 'ft-docling' } };
    }
    if (method === 'POST' && p.endsWith('/extractions')) {
      if (opts.json.fulltext === 'ft-docling' && parseDocling) fail(parseDocling);
      return { data: { name: opts.json.fulltext.startsWith('ft-docling') ? 'ex-docling' : 'ex-local' } };
    }
    if (method === 'DELETE') return { data: null };
    throw new Error(`unexpected ${method} ${p}`);
  };
  try {
    return { name: await ensureText('pkg', undefined, (n) => notes.push(n)), calls, notes };
  } catch (e) {
    return { error: e, calls, notes };
  }
}

// Docling installed: the PDF is converted, and the conversion parsed.
r = await runPdf({ docling: true });
assert.equal(r.name, 'ex-docling');
assert.deepEqual(r.calls.slice(2), ['GET /v1/converters', 'POST /fulltexts docling', 'POST /extractions ft-docling']);
assert.deepEqual(r.notes, []);
// Not installed: the PDF's text layer (the dialog said so before).
r = await runPdf({ docling: false });
assert.equal(r.name, 'ex-local');
assert.ok(!r.calls.some((c) => c.includes('docling')));
assert.deepEqual(r.notes, []);
// Docling fails: the PDF's text layer all the same, and the user is told why.
r = await runPdf({ docling: true, convert: 'conversion_timeout' });
assert.equal(r.name, 'ex-local');
assert.match(r.notes[0], /Docling couldn't convert the PDF \(conversion_timeout!\)/);
assert.ok(!r.calls.some((c) => c.startsWith('DELETE')));
// Its output can't be parsed: removed (opening the package again would pick it), then the PDF's text layer.
r = await runPdf({ docling: true, parseDocling: 'parse_failed' });
assert.equal(r.name, 'ex-local');
assert.deepEqual(r.calls.slice(-2), ['DELETE /fulltexts/ft-docling', 'POST /extractions ft-local']);
// Anything else (the backend gone, cancelled) stops there.
r = await runPdf({ docling: true, convert: 'backend_timeout' });
assert.equal(r.error.problem.code, 'backend_timeout');
assert.ok(!r.calls.includes('POST /extractions ft-local'));
// Pages without a text layer, read as plain text: the user hears which pages are missing.
r = await runPdf({ docling: false, emptyPages: '2, 3' });
assert.equal(r.name, 'ex-local');
assert.match(r.notes[0], /no text on page\(s\) 2, 3 \(scanned images\?\)/);
// Another window converted the PDF meanwhile: its conversion is used.
r = await runPdf({ docling: true, convert: 'duplicate_fulltext' });
assert.equal(r.name, 'ex-docling');
assert.ok(r.calls.includes('POST /extractions ft-docling-1'));
// A conversion left by an attempt cut short: parsed; if it can't be, removed and the PDF converted again.
r = await runPdf({ docling: true, leftover: true });
assert.equal(r.name, 'ex-docling');
assert.ok(!r.calls.some((c) => c.includes('POST /fulltexts')));
r = await runPdf({ docling: false, leftover: true, parseDocling: 'parse_failed' });
assert.equal(r.name, 'ex-local');
assert.deepEqual(r.calls.slice(-3), ['DELETE /fulltexts/ft-docling', 'GET /v1/converters', 'POST /extractions ft-local']);
// … and with Docling installed, the PDF is converted again (here that conversion can't be parsed either: text layer).
r = await runPdf({ docling: true, leftover: true, parseDocling: 'parse_failed' });
assert.equal(r.name, 'ex-local');
assert.deepEqual(r.calls.slice(2), ['POST /extractions ft-docling', 'DELETE /fulltexts/ft-docling', 'GET /v1/converters', 'POST /fulltexts docling',
  'POST /extractions ft-docling', 'DELETE /fulltexts/ft-docling', 'POST /extractions ft-local']);
// A `docling` command too old for the backend's command line, and no way to install the app's own: not used, though
// the backend counts it as available (it would fail).
globalThis.__docling = { path: { exe: '/usr/bin/docling', version: '2.137.0', tooOld: true }, canInstall: false };
r = await runPdf({ docling: true });
assert.equal(r.name, 'ex-local');
assert.ok(!r.calls.some((c) => c.includes('docling') || c.includes('converters')));
// … if the app can install its own, the backend's converter (configured with that install) decides.
globalThis.__docling.canInstall = true;
r = await runPdf({ docling: true });
assert.equal(r.name, 'ex-docling');
globalThis.__docling = undefined;
console.log('ensureText falls back between JATS sources and cleans up after a parse failure.');
console.log('ensureText converts a local PDF with Docling when it is installed, and falls back to its text layer with a note, and skips a `docling` command too old to run.');
