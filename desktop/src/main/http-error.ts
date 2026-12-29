export interface ErrorProblem {
  type?: string;
  title?: string;
  status: number;
  detail?: string;
  code: string;
  [extra: string]: unknown;
}

/** Read a non-OK response body once so non-problem JSON responses retain their detail text. */
export async function readErrorProblem(r: Pick<Response, "status" | "text">, type: string): Promise<ErrorProblem> {
  const raw = await r.text().catch(() => "");
  let p: any;
  if (type.includes("json") && raw) {
    try {
      p = JSON.parse(raw);
    } catch {
      p = undefined;
    }
  }
  return p && typeof p.code === "string" ? { ...p, status: r.status } : { status: r.status, code: "backend_error", detail: raw.slice(0, 500) };
}
