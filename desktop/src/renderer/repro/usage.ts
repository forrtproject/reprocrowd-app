import { pkg } from "../api";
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

function callList(title: string, calls: UsageReport["calls"]): string {
  if (!calls.length) return "";
  const items = calls.map((call) => {
    const model = call.status === "unreadable" ? "Unreadable record" : modelLabel(call.model, call.model_used);
    const count = call.usage ? ` · ${call.usage.total_tokens.toLocaleString()} tokens` : "";
    return `<li>${esc(call.stage)} · ${esc(model)}${count} · <code>${esc(call.id)}</code></li>`;
  });
  return `<details><summary>${title}</summary><ul>${items.join("")}</ul></details>`;
}

/** The backend reads each log to measure usage. Only request it when the user asks. */
export function bindUsage(panel: HTMLDetailsElement) {
  const output = panel.querySelector<HTMLElement>('[role="status"]')!;
  const refresh = panel.querySelector("button")!;
  const lists = panel.querySelector<HTMLElement>(".usage-calls")!;
  let request = 0;
  async function load() {
    const current = ++request;
    if (!panel.open) {
      refresh.removeAttribute("aria-busy");
      return;
    }
    refresh.setAttribute("aria-busy", "true");
    lists.replaceChildren();
    output.innerHTML = '<span class="spinner" aria-hidden="true"></span> Reading model usage…';
    try {
      const report = await pkg.get<UsageReport>("/usage");
      if (current !== request) return;
      output.textContent = usageText(report);
      lists.innerHTML = callList("Calls without token counts", report.calls.filter((c) => !c.usage))
        + callList("Measured calls", report.calls.filter((c) => c.usage));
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
