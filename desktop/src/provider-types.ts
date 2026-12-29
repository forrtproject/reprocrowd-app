/** Provider settings shared by the desktop and its local administration bridge. */
export type ProviderCatalog = {
  presets: { preset: string; cli: string; model: string; effort: string; levels: string[] }[];
  llm: Record<string, string | undefined>;
  agent: Record<string, string | undefined>;
};
export type ProviderChange = { preset: string; model?: string; effort?: string };

/** The model as its CLI takes it: Claude Code, Codex and Antigravity models are listed as `claude/<name>`, `codex/<slug>`
 * and `agy/<id>` (each its own family), but their --model/-m takes the bare name; OpenCode's ids (`provider/model`) are
 * used as they are. */
export const cliModel = (id: string) => id.replace(/^(claude|codex|agy)\//, "");

export const variantName = (preset: string, effort: string) => `rc-${preset}-${effort}`;

export type Task = "extraction" | "coding" | "interpretation" | "descriptive";
/** What a change of a reproduction's AI settings names. null: the app default. */
export type AiChanges = Partial<Record<Task, { profile: string; model?: string } | null>>;

/** The choices that windows kept on this computer before a reproduction had its own AI settings (`aiSettings` in main/api.ts hands them
 * over). The oldest shared the text choice with both assessments. */
export function savedProviders(raw: any): AiChanges {
  if (raw?.providers && typeof raw.providers === "object") return raw.providers;
  const text = raw?.llmProfile ? { profile: raw.llmProfile, model: raw.llmModel ? cliModel(raw.llmModel) : undefined } : undefined;
  const code = raw?.agentProfile ? { profile: raw.agentProfile, model: raw.agentModel ? cliModel(raw.agentModel) : undefined } : undefined;
  return { extraction: text, coding: code, interpretation: text, descriptive: text };
}
