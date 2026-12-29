// Pure helpers for deciding when Settings changes require a backend restart and what confirmation to show.

export interface RestartRelevantSettings {
  backendCmd: string;
  backendConfig: string;
  zenodo: { sandbox: boolean; community: string };
}

/** Matches the restart conditions in main/api.ts setConfig() plus raw backend config saves. */
export function settingsRequireRestart(before: RestartRelevantSettings, after: RestartRelevantSettings): boolean {
  return (
    before.backendCmd !== after.backendCmd ||
    before.zenodo.sandbox !== after.zenodo.sandbox ||
    before.zenodo.community !== after.zenodo.community ||
    before.backendConfig !== after.backendConfig
  );
}

export type RunningWorkProbe = { ok: true; work: string[] } | { ok: false };

/** Confirmation dialog details for restarting the backend, or null when idle. */
export function restartConfirmSpec(
  probe: RunningWorkProbe,
  busyConfirmLabel = "Stop it and save",
): { title: string; body: string; confirmLabel: string } | null {
  if (probe.ok) {
    if (!probe.work.length) return null;
    return {
      title: "Restart the backend?",
      body: "<p>Running work will stop and be recorded as interrupted.</p>",
      confirmLabel: busyConfirmLabel,
    };
  }
  return {
    title: "Restart the backend?",
    body: "<p>Could not check whether work is still running. Restarting the backend stops and interrupts any active work.</p>",
    confirmLabel: "Restart anyway",
  };
}
