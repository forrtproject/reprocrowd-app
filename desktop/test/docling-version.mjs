// Fast check that a `docling` command on the PATH older than the backend's command line needs isn't used (the app's
// own install is used instead, or offered). Electron is stubbed; fake `docling` commands report a version.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { build } from 'esbuild';

if (process.platform === 'win32') {
  console.log('docling-version: skipped on Windows (the fake commands are shell scripts)');
  process.exit(0);
}
const anything = new Proxy(function () {}, { get: (_, k) => (k === Symbol.toPrimitive ? () => '' : anything), apply: () => anything, construct: () => anything });
globalThis.__anything = anything;
const stubs = {
  name: 'stubs',
  setup(b) {
    b.onResolve({ filter: /^electron$/ }, () => ({ path: 'electron', namespace: 'stub' }));
    b.onLoad({ filter: /^electron$/, namespace: 'stub' }, () => ({ contents: 'module.exports = globalThis.__anything;', loader: 'js' }));
  },
};
const outfile = path.resolve('test-output', `docling-version-${process.pid}.mjs`);
await build({ entryPoints: [path.resolve('src/main/docling.ts')], bundle: true, loader: { '.toml': 'text' }, outfile, format: 'esm', platform: 'node', packages: 'external', plugins: [stubs], logLevel: 'error' });
let mod;
try {
  mod = await import(pathToFileURL(outfile).href);
} finally {
  fs.rmSync(outfile, { force: true });
}
const { olderThan, pathDocling } = mod;

assert.equal(olderThan('2.99.0', '2.156'), true); // numbers, not text
assert.equal(olderThan('2.141.3', '2.156'), true);
assert.equal(olderThan('2.156.0', '2.156'), false);
assert.equal(olderThan('2.157.0rc1', '2.156'), false);
assert.equal(olderThan('3.0', '2.156'), false);

/** A venv-like folder whose python reports `version` for docling, and a docling command started the way `how` says. */
function fakeDocling(version, how) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rc-docling-version-'));
  const bin = path.join(dir, 'bin');
  fs.mkdirSync(bin);
  const python = path.join(bin, 'python3');
  fs.writeFileSync(python, `#!/bin/sh\necho ${version}\n`, { mode: 0o755 });
  const head = {
    shebang: `#!${python}`,
    trampoline: `#!/bin/sh\n'''exec' '${python}' "$0" "$@"\n' '''`, // pip and uv for paths a shebang can't hold
    sibling: '#!/usr/bin/env python3', // only the python next to it says which
  }[how];
  fs.writeFileSync(path.join(bin, 'docling'), `${head}\nimport sys\n`, { mode: 0o755 });
  return { dir, bin };
}

const PATH = process.env.PATH;
const made = [];
try {
  for (const [version, how, tooOld] of [['2.40.0', 'trampoline', true], ['2.156.0', 'shebang', false], ['2.100.1', 'sibling', true], ['not a version', 'shebang', false]]) {
    const f = fakeDocling(version, how);
    made.push(f.dir);
    process.env.PATH = `${f.bin}${path.delimiter}${PATH}`;
    const found = pathDocling();
    assert.equal(found?.exe, path.join(f.bin, 'docling'), how);
    assert.equal(found.tooOld, tooOld, `${version} (${how})`);
    assert.equal(found.version, /^\d/.test(version) ? version : undefined); // unreadable: counts as recent enough
  }
} finally {
  process.env.PATH = PATH;
  for (const d of made) fs.rmSync(d, { recursive: true, force: true });
}
console.log('docling-version: ok');
