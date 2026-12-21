// Whether a backend speaks the API this app was written for. The bundled one always does; a start command of the user's may not.

/** The API version this app needs (backend: reprocrowd.API_VERSION, which says when it changes; raise both together). */
export const BACKEND_API = 2;

export type Health = { version?: string; api_version?: number };

/** What to tell the user when the backend's API isn't this app's; null when it is. */
export function apiMismatch(health: Health, custom: boolean): string | null {
  if (health.api_version === BACKEND_API) return null;
  const theirs = health.api_version === undefined ? "doesn't state its API version" : `has API version ${health.api_version}`;
  return `The backend${health.version ? ` (version ${health.version})` : ""} ${theirs}; this app needs ${BACKEND_API}. `
    + (custom ? "Update the ReproCrowd your start command runs, or the app, or empty Settings → Backend → Advanced: start command to use the backend that comes with the app."
      : "Reinstall the app.");
}
