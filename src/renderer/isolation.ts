import type { RunIsolationStatus } from "./types";

export function sandboxControls(status?: RunIsolationStatus) {
  const active = status?.active_on_platform === true;
  return {
    editable: active,
    checked: active && status.enforce_sandbox,
    allowUnconfined: active && !status.available && status.enforce_sandbox,
  };
}

export function sandboxPlatform(platform: string): string {
  return ({ darwin: "macOS", linux: "Linux", windows: "Windows" } as Record<string, string>)[platform] ?? platform;
}
