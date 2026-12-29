// Pure guard helpers for publication destination checks and quit decisions (no Electron/Node imports).

export interface CreatorIdentity {
  name?: string | null;
  orcid?: string | null;
  affiliation?: string | null;
}

const trim = (value: string | null | undefined) => (value ?? "").trim();

const resolveRepo = (repo: string | undefined, defaultRepo: string) => trim(repo) || trim(defaultRepo);

/** True when the configured GitHub pilots repository no longer matches what the confirmation dialog showed. */
export function pilotRepoChanged(expectedRepo: string | undefined, configuredRepo: string, defaultRepo = ""): boolean {
  if (expectedRepo === undefined) return false;
  return resolveRepo(expectedRepo, defaultRepo) !== resolveRepo(configuredRepo, defaultRepo);
}

/** True when creator identity metadata (name, ORCID iD, or affiliation) differs after trimming whitespace. */
export function creatorIdentityChanged(
  expected: CreatorIdentity | undefined,
  actual: CreatorIdentity | undefined,
): boolean {
  return (
    trim(expected?.name) !== trim(actual?.name) ||
    trim(expected?.orcid) !== trim(actual?.orcid) ||
    trim(expected?.affiliation) !== trim(actual?.affiliation)
  );
}

/** True when the Zenodo upload destination (sandbox vs production) or creator differs from what was confirmed. */
export function zenodoUploadTargetChanged(
  expected: { sandbox?: boolean; creator?: CreatorIdentity },
  actual: { sandbox: boolean; creator?: CreatorIdentity },
): boolean {
  if (expected.sandbox !== undefined && expected.sandbox !== actual.sandbox) return true;
  if (expected.creator !== undefined && creatorIdentityChanged(expected.creator, actual.creator)) return true;
  return false;
}

/** True when the responsible submitter for publishing a Zenodo draft differs from what was confirmed. */
export function zenodoSubmitterChanged(
  expected: CreatorIdentity | undefined,
  actual: CreatorIdentity | undefined,
): boolean {
  if (expected === undefined) return false;
  return creatorIdentityChanged(expected, actual);
}

export type RunningWorkProbe = { ok: true; work: string[] } | { ok: false };
export type QuitDecision = "allow" | "warn_running" | "warn_unknown";

/** Decide whether quitting can proceed silently, warn about live work, or warn that the check failed. */
export function quitDecision(backendState: string, probe: RunningWorkProbe): QuitDecision {
  if (backendState !== "running") return "allow";
  if (!probe.ok) return "warn_unknown";
  return probe.work.length ? "warn_running" : "allow";
}
