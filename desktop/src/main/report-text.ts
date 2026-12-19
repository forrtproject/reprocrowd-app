// Text for the activity log and problem reports, without Electron (so the contract tests can load it): secrets
// masked, the home folder hidden, log entries formatted, and the link of a prefilled GitHub issue.
import os from "node:os";

export type Source = "app" | "window" | "backend";

export const ISSUES_URL = "https://github.com/forrtproject/reprocrowd-app/issues/new";
/** GitHub refuses longer addresses; the body is shortened to fit. */
const MAX_URL = 7800;
/** How much of the error a report keeps before it starts leaving out log lines. */
const DETAILS_FIRST = 2500;

/** Authorization values (whatever their scheme), bearer tokens, values of keys that name a token, key, password or
 * secret (also compound names such as AWS_SECRET_ACCESS_KEY), and the same as command-line options (`--token abc`). */
export function maskSecrets(text: string): string {
  return text
    .replace(/(authorization["']?\s*[:=]\s*["']?)[^\n"']+/gi, "$1***")
    .replace(/(Bearer\s+)[A-Za-z0-9._~+/=-]+/gi, "$1***")
    .replace(/((?:token|api[_-]?key|(?:access|secret|private)[_-]?key|password|secret)["']?\s*[:=]\s*["']?)[^\s"'&,;}]+/gi, "$1***")
    .replace(/(\s--?(?:[\w-]*[_-])?(?:token|api[_-]?key|(?:access|secret|private)[_-]?key|password|secret)\s+)[^\s"'&,;}]+/gi, "$1***")
    .replace(/([?&](?:access_token|token|key)=)[^&\s]+/gi, "$1***");
}

/** maskSecrets, and the home folder as ~ (it usually holds the person's name). */
export function anonymise(text: string, home = os.homedir()): string {
  let out = maskSecrets(text);
  if (home && home.length > 1) {
    for (const h of new Set([home, home.replaceAll("\\", "/"), home.replaceAll("/", "\\")])) out = out.split(h).join("~");
  }
  return out;
}

/** One entry: an ISO time, where it comes from, and the text; continuation lines are indented. */
export function formatEntry(source: Source, text: string, at = new Date()): string {
  const [first, ...rest] = maskSecrets(text).replace(/\s+$/, "").split(/\r?\n/);
  return [`${at.toISOString()} [${source}] ${first}`, ...rest.map((l) => `    ${l}`)].join("\n") + "\n";
}

export interface IssueContext { version: string; platform: string; arch: string; electron: string; backend: string }

/** A link that opens a new GitHub issue filled in with the error, the environment and the end of the log. */
export function issueUrl(summary: string, details: string, ctx: IssueContext, log: string): { url: string; shortened: boolean } {
  const title = anonymise(summary).replace(/\s+/g, " ").slice(0, 120);
  // A fence longer than any run of backticks in the text, so the text can't end it.
  const fence = (s: string) => {
    const ticks = "`".repeat(Math.max(3, ...Array.from(s.matchAll(/`+/g), (m) => m[0].length + 1)));
    return `${ticks}\n${s}\n${ticks}`;
  };
  const body = (det: string, logLines: string[], cut: boolean) =>
    [
      "### What happened",
      "<!-- What were you doing when this appeared? -->",
      "",
      "### Error",
      fence(anonymise(det)),
      "",
      "### Environment",
      `ReproCrowd ${ctx.version} · ${ctx.platform} ${ctx.arch} · Electron ${ctx.electron} · backend: ${ctx.backend}`,
      "",
      ...(logLines.length
        ? ["<details><summary>End of the activity log</summary>", "", fence(logLines.join("\n")), "", "</details>", ""]
        : []),
      cut ? "_Shortened to fit a link. The full log is `logs/reprocrowd.log` in the app's data folder; attach it if you can._\n" : "",
      "> This issue is public. Before submitting, remove anything you don't want to share, such as passages of a paper or file names.",
    ].join("\n");
  const build = (b: string) => `${ISSUES_URL}?${new URLSearchParams({ title, body: b })}`;
  const logLines = anonymise(log).split("\n");
  // The error's start says what it is; the log's end holds the backend's traceback. Both get room: the error is cut
  // to DETAILS_FIRST before any log line goes, and shortened further only once the log is gone.
  let det = details.length > DETAILS_FIRST ? `${details.slice(0, DETAILS_FIRST)}\n…` : details;
  let n = logLines.length;
  let url = build(body(det, logLines, det !== details));
  while (url.length > MAX_URL && n > 0) {
    n = Math.max(0, n - Math.max(5, Math.ceil(n / 4)));
    url = build(body(det, logLines.slice(logLines.length - n), true));
  }
  while (url.length > MAX_URL && det.length > 200) {
    det = det.slice(0, Math.floor(det.length * 0.75)) + "\n…";
    url = build(body(det, [], true));
  }
  return { url, shortened: n < logLines.length || det !== details };
}
