/** Parse an external page once and open only its canonical address. Local test servers can use HTTP. */
export function webPage(raw: unknown): URL | undefined {
  if (typeof raw !== "string") return;
  let page: URL;
  try {
    page = new URL(raw);
  } catch {
    return;
  }
  if (page.username || page.password) return;
  const host = page.hostname;
  const local = host === "localhost" || host === "[::1]" || /^127(?:\.\d+){3}$/.test(host);
  if (page.protocol === "https:" || (local && page.protocol === "http:")) return page;
}

export function pilotPage(raw: string, apiUrl = "https://api.github.com"): string {
  const page = webPage(raw);
  const api = webPage(apiUrl);
  // Public GitHub uses api.github.com. Enterprise servers can serve /api/v3 on the web host itself.
  if (api?.protocol === "https:") api.hostname = api.hostname.replace(/^api\./, "");
  if (!page || !api || page.origin !== api.origin) throw new Error("The pilot link isn't on the configured GitHub server.");
  return page.href;
}
