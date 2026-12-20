// What the backend defines and the app needs before any backend runs: built into the app from the backend's own files.
import { parse } from "smol-toml";
import text from "../../../backend/src/reprocrowd/default-config.toml";
import schemas from "../../../backend/schemas/config-profiles.json";

type Kind = "llm" | "agent";
/** The part of JSON Schema that the profile fields use. */
export type FieldSchema = { type?: string; enum?: string[]; items?: { type?: string }; default?: unknown; minItems?: number; exclusiveMinimum?: number };

/** The configuration a new installation starts with: its user's backend.toml. */
export const DEFAULT_USER_CONFIG = text;

/** The fields a profile may have (reprocrowd/config.py: LlmProfile, AgentProfile), exported by reprocrowd-schemas. */
export const profileFields = (kind: Kind): Record<string, FieldSchema> => schemas[kind].properties;

/** The fields that a profile leaves out, as the backend fills them in. */
export const profileDefaults = (kind: Kind): Record<string, unknown> => Object.fromEntries(
  Object.entries(profileFields(kind)).filter(([, field]) => field.default !== undefined).map(([name, field]) => [name, structuredClone(field.default)]));

const shipped = (kind: Kind): Record<string, Record<string, unknown>> => (parse(text) as any)[kind].profiles;

/** A profile of the starting configuration, as a new object. */
export const shippedProfile = (kind: Kind, name: string) => shipped(kind)[name];

/** For the profile form: the starting configuration's profiles (its presets), the values of an empty profile, and the output
 * protocols the backend reads. */
const form = (kind: Kind) => ({
  profiles: Object.fromEntries(Object.entries(shipped(kind)).map(([name, p]) => [name, { ...profileDefaults(kind), ...p }])),
  empty: profileDefaults(kind),
  protocols: profileFields(kind)[kind === "llm" ? "output" : "events"].enum!,
});
export const profilePresets = () => ({ llm: form("llm"), agent: form("agent") });
