# Desktop app guide

For changes in `desktop/`. The [root guide](../AGENTS.md) applies too.

## Desktop UI conventions

Follow these in new desktop UI, and bring existing UI in line when you touch it.

- **A button that can't go ahead yet looks greyed out but stays pressable.** Mark it `aria-disabled="true"` (styled like a disabled button), not `disabled`. Pressing it shows a notice next to it that says why it can't go ahead and what to do, and the notice goes once that reason no longer applies. `createGate()` in `desktop/src/renderer/library.ts` (the New dialogs' Create) is the pattern. While an operation is running, its dialog may lock its fields if it shows progress and Cancel still works.
- **Show that a wait is a wait.** A status line for something that takes time, such as a network lookup or a check, carries a spinner while it runs (`busyLine()` and `.spinner`).
- **Grow downwards.** Dialogs and panels keep their top edge fixed (`dialog[open] { margin: 6vh auto auto; }` in `style.css`; never centre them vertically). Expanding, loading or changing content may move only what is below the element the person clicked.
- **Unexpected errors go in the banner** under the header (`reportProblem()` in `desktop/src/renderer/errors.ts`; `showError()` in `util.ts` sends a backend failure there), never in a pop-up or as raw text in the page.

## Checking the UI

- **`test/contracts.mjs` has no DOM.** Put logic in pure functions and test those there. Check that they are wired up in the built app.
- **To screenshot the app,** run `npm run build`, then `node test/shot.mjs <outdir>` for the library. For a chosen workflow step, write a temporary script modelled on `test/track-a.mjs`: it launches the app hidden (`REPROCROWD_HIDDEN=1`) with a temporary data folder, creates a reproduction, and opens step n with `win.locator("#route button").nth(n - 1).click()` before `win.screenshot()`.
