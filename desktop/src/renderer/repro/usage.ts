import type { Pkg } from "../api";
import { reportProblem } from "../errors";
import { esc, modelLabel, plural } from "../util";

interface UsageReport {
  calls: {
    id: string;
    stage: string;
    model: string;
    model_used?: string | null;
    status: string;
    usage: { total_tokens: number } | null;
  }[];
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

function callList(key: string, title: string, calls: UsageReport["calls"]): string {
  if (!calls.length) return "";
  const items = calls.map((call) => {
    const model = call.status === "unreadable" ? "Unreadable record" : modelLabel(call.model, call.model_used);
    const count = call.usage ? ` · ${call.usage.total_tokens.toLocaleString()} tokens` : "";
    return `<li>${esc(call.stage)} · ${esc(model)}${count} · <code>${esc(call.id)}</code></li>`;
  });
  return `<details data-calls="${key}"><summary>${title}</summary><ul>${items.join("")}</ul></details>`;
}

/** The backend reads each log to measure usage, so it is only asked while the panel is open. `follow`: calls may have been added. */
export function bindUsage(panel: HTMLDetailsElement, pkg: Pkg) {
  const output = panel.querySelector<HTMLElement>('[role="status"]')!;
  const lists = panel.querySelector<HTMLElement>(".usage-calls")!;
  let loading = false;
  let again = false;
  async function follow() {
    again = panel.open;
    if (loading || !again) return;
    loading = true;
    if (!output.textContent) output.innerHTML = '<span class="spinner" aria-hidden="true"></span> Reading model usage…';
    try {
      while (again) {
        again = false;
        const report = await pkg.get<UsageReport>("/usage");
        const text = usageText(report);
        if (output.textContent !== text) output.textContent = text;
        const open = [...lists.querySelectorAll("details")].filter((d) => d.open).map((d) => d.dataset.calls);
        lists.innerHTML = callList("missing", "Calls without token counts", report.calls.filter((c) => !c.usage))
          + callList("measured", "Measured calls", report.calls.filter((c) => c.usage));
        for (const d of lists.querySelectorAll("details")) d.open = open.includes(d.dataset.calls);
      }
    } catch (error) {
      output.textContent = "Couldn’t read model usage. Close and open this to try again.";
      reportProblem("Reading model usage", error);
    } finally {
      loading = false;
    }
  }
  panel.addEventListener("toggle", (e) => { if (e.target === panel) void follow(); });
  return { follow: () => void follow() };
}
