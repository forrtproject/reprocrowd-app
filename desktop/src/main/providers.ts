// A provider is a pair of backend presets. The window can choose a model and effort,
// but never supplies a command, tool list, sandbox flag or environment variable.
import { variantName, type ProviderCatalog, type ProviderChange } from "../provider-types";
import { isDeepStrictEqual } from "node:util";
import { parse } from "smol-toml";
import { DEFAULT_USER_CONFIG } from "./defaults";
import { configuredProfiles, replaceProfile, setDefaultProfile, type Profile, type ProfileKind } from "./profiles";

const presets = configuredProfiles(DEFAULT_USER_CONFIG);
function template(kind: ProfileKind, preset: string) {
  if (!Object.hasOwn(presets[kind], preset)) throw new Error("Unknown provider.");
  return presets[kind][preset];
}

/** Identify the underlying preset even if a model or effort has been customised.
 * Check every other field, including less visible settings such as no_exec_env. */
function matches(p: Profile, base: Profile) {
  return isDeepStrictEqual({ ...p, no_exec_env: { ...p.no_exec_env } },
    { ...base, no_exec_env: { ...base.no_exec_env }, model: p.model, effort: p.effort });
}

/** Effort belongs to the backend profile, while model is already a per-call
 * option. Supply the available effort variants only to the private service.
 * No reproduction-specific choices are written to backend.toml. */
export function runtimeProviders(text: string) {
  const saved = configuredProfiles(text);
  const options = Object.entries(presets.llm).map(([preset, { argv, model, effort }]) => {
    const cli = argv[0];
    const levels = new Set(["low", "medium", "high", "xhigh"]);
    if (cli !== "agy") levels.add("max");
    // OpenCode's variants can be provider-specific. Include ones already configured.
    for (const kind of ["llm", "agent"] as const) {
      for (const p of Object.values(saved[kind])) {
        if (/^[a-zA-Z0-9_-]+$/.test(p.effort) && matches(p, presets[kind][preset])) levels.add(p.effort);
      }
    }
    return { preset, cli, model, effort, levels: [...levels] };
  });
  const catalog: ProviderCatalog = { presets: options, llm: Object.create(null), agent: Object.create(null) };
  const extra: Record<ProfileKind, Record<string, Profile>> = { llm: {}, agent: {} };
  for (const kind of ["llm", "agent"] as const) {
    for (const { preset, levels } of options) {
      const base = presets[kind][preset];
      for (const [name, p] of Object.entries(saved[kind])) {
        if (matches(p, base) && (!p.effort || levels.includes(p.effort))) catalog[kind][name] = preset;
      }
      for (const effort of levels) {
        const name = variantName(preset, effort);
        if (Object.hasOwn(saved[kind], name)) continue;
        extra[kind][name] = { ...base, effort };
        catalog[kind][name] = preset;
      }
    }
  }
  return { catalog, extra };
}

/** Select both task defaults in one transaction. Reuse an exact match, never
 * overwrite a customised command or a choice a paused workflow may reference. */
export function providerChange(text: string, change: ProviderChange) {
  for (const kind of ["llm", "agent"] as const) {
    const base = template(kind, change.preset);
    const model = base.model || change.model?.trim();
    const effort = base.effort || change.effort?.trim();
    if (!model || !effort) throw new Error("Choose a model and effort.");
    const saved = configuredProfiles(text)[kind];
    let name = Object.keys(saved).find((key) => /^[\w-]+$/.test(key) && saved[key].model === model &&
      saved[key].effort === effort && matches(saved[key], base));
    if (!name) {
      name = change.preset;
      for (let i = 2; Object.hasOwn(saved, name); i++) name = `${change.preset}-${i}`;
      text = replaceProfile(text, kind, name, { ...base, model, effort });
    }
    if ((parse(text)[kind] as Record<string, unknown>).default_profile !== name)
      text = setDefaultProfile(text, kind, name);
  }
  return text;
}
