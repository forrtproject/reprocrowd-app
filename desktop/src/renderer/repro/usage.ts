import { pkg } from "../api";
import { reportProblem } from "../errors";
import { plural } from "../util";

interface UsageReport {
  calls: unknown[];
  unmeasured: number;
  totals: { input_tokens: number; output_tokens: number; total_tokens: number } | null;
}

export function usageText({ calls, unmeasured, totals }: UsageReport): string {
  if (!calls.length) return "No model calls recorded in this package.";
  if (!totals) return `Token counts unavailable for ${plural(calls.length, "call")}.`;
  const n = (v: number) => v.toLocaleString();
  const counts = `${n(totals.total_tokens)} tokens (${n(totals.input_tokens)} input, ${n(totals.output_tokens)} output)`;
  const missing = unmeasured ? ` Counts unavailable for ${plural(unmeasured, "other call")}.` : "";
  return `${counts} across ${plural(calls.length - unmeasured, "measured call")} in this package.${missing}`;
}

/** The backend reads each log to measure usage. Only request it when the user asks. */
export function bindUsage(panel: HTMLDetailsElement) {
  const output = panel.querySelector<HTMLElement>('[role="status"]')!;
  const refresh = panel.querySelector("button")!;
  let request = 0;
  async function load() {
    const current = ++request;
    if (!panel.open) {
      refresh.removeAttribute("aria-busy");
      return;
    }
    refresh.setAttribute("aria-busy", "true");
    output.innerHTML = '<span class="spinner" aria-hidden="true"></span> Reading model usage…';
    try {
      const report = await pkg.get<UsageReport>("/usage");
      if (current === request) output.textContent = usageText(report);
    } catch (error) {
      if (current !== request) return;
      output.textContent = "Couldn’t read model usage. Try refreshing.";
      reportProblem("Reading model usage", error);
    } finally {
      if (current === request) refresh.removeAttribute("aria-busy");
    }
  }
  panel.addEventListener("toggle", load);
  refresh.addEventListener("click", () => {
    if (!refresh.hasAttribute("aria-busy")) void load();
  });
}
