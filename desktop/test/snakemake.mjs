// The offline stand-in for Snakemake (backend/tests/fake_snakemake.py), installed as a `snakemake` command for the desktop
// checks: CI runners have Python, but neither Snakemake nor R. On macOS and Linux it is a script whose first line names
// Python, as pip installs Snakemake, so a run in the OS sandbox finds it the way it finds a real one; on Windows a .cmd
// beside a copy of the script.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SOURCE = fileURLToPath(new URL("../../backend/tests/fake_snakemake.py", import.meta.url));

/** Installs the stand-in in `dir`/bin and returns `env` with that folder first on its PATH. */
export function withSnakemake(env, dir) {
  const bin = path.join(dir, "bin");
  fs.mkdirSync(bin, { recursive: true });
  const code = fs.readFileSync(SOURCE, "utf8");
  if (process.platform === "win32") {
    fs.writeFileSync(path.join(bin, "fake_snakemake.py"), code);
    fs.writeFileSync(path.join(bin, "snakemake.cmd"), '@python "%~dp0fake_snakemake.py" %*\r\n');
  } else {
    fs.writeFileSync(path.join(bin, "snakemake"), `#!/usr/bin/env python3\n${code}`, { mode: 0o755 });
  }
  const key = Object.keys(env).find((k) => k.toUpperCase() === "PATH") ?? "PATH"; // Windows spells it Path
  return { ...env, [key]: [bin, env[key]].filter(Boolean).join(path.delimiter) };
}

/** A Snakefile whose one rule runs `code` (Python, indented by the caller's lines as given). */
export const snakefile = (code) => `rule all:\n    run:\n${code.trim().split("\n").map((line) => `        ${line}`).join("\n")}\n`;
