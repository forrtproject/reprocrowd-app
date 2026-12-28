# Desktop app guide

For changes in `desktop/`. The [root guide](../AGENTS.md) applies too.

## Desktop UI conventions

Follow these in new desktop UI, and bring existing UI in line when you touch it.

- **A button that can't go ahead yet looks greyed out but stays pressable.** Mark it `aria-disabled="true"` (styled like a disabled button), not `disabled`. Pressing it shows a notice next to it that says why it can't go ahead and what to do, and the notice goes once that reason no longer applies. `createGate()` in `desktop/src/renderer/library.ts` (the New dialogs' Create) is the pattern. While an operation is running, its dialog may lock its fields if it shows progress and Cancel still works.
- **Show that a wait is a wait.** A status line for something that takes time, such as a network lookup or a check, carries a spinner while it runs (`busyLine()` and `.spinner`).
- **Grow downwards.** Dialogs and panels keep their top edge fixed (`dialog[open] { margin: 6vh auto auto; }` in `style.css`; never centre them vertically). Expanding, loading or changing content may move only what is below the element the person clicked.
- **No pop-ups in the workflow.** Open a form, question or preview with `panel()` (`desktop/src/renderer/panel.ts`): inside a stage it opens in the page, below the control that was pressed, and outside the workflow it falls back to a dialog. Only the two warnings before an edit are a `modal()` there: that it ends the Full AI badge (`pure-ai-guard.ts`), and that it invalidates checks (`shared-extraction.ts`). Call `confirmPureAiEdit()` before opening a form, not after it was filled in.
- **Keep explanations off the page.** A control's explanation goes in a `tip()` beside it or in its `title`. Leave text on the page only if someone needs it to decide what to press.
- **A paper is one page.** Its checks and the extraction open in place (`paper-home.ts`, `check-view.ts`), several at once, so never load another page for them. Query within the stage (`this.w.body`), never the document: the same `id` can occur in each open check. Requests about a package go through `this.w.pkg`, which names it. After a change outside `busy()` that later stages build on, call `this.w.changed()`; after saving something the stage already shows, `this.w.upToDate()`.
- **All checks of a paper use its one extraction.** A check never edits targets; its Targets stage only says what it uses (`shared-extraction.ts`). Every action that changes the extraction asks first when a check uses it: call `confirmPureAiEdit()` in the extraction's stages, which asks that instead of the badge warning, or `confirmExtractionChange()` elsewhere. Both return what to send along with the request as its query (`Go`), or null when cancelled: pass it on, as the backend refuses such a change without `breaking`, and never set `breaking` without having asked. Snapshots are saved in the background, so don't show them.
- **Pages follow the files, so they have no Refresh button.** `src/main/watch.ts` watches the open paper's or package's folder until the page is left. It leaves out what the window itself is saving (`withoutOwn()` in `src/main/api.ts`): add a new method that writes to a package to `SAVES` there. A redraw nobody asked for must keep typed text, open forms and the scroll position, and reading a package must never write to it, or the page would reload forever.
- **Unexpected errors go in the banner** under the header (`reportProblem()` in `desktop/src/renderer/errors.ts`; `showError()` in `util.ts` sends a backend failure there), never in a pop-up or as raw text in the page.

## Checking the UI

- **`test/contracts.mjs` has no DOM.** Put logic in pure functions and test those there. Check that they are wired up in the built app.
- **To screenshot the app,** run `npm run build`, then `node test/shot.mjs <outdir>` for the library. For a chosen workflow step, write a temporary script modelled on `test/track-a.mjs`: it launches the app hidden (`REPROCROWD_HIDDEN=1`) with a temporary data folder, creates a reproduction, and goes to stage n (`#<check>-stage-<n - 1>`, e.g. `#recreation-stage-0`; without a paper `#stage-<n - 1>`) with ``win.click(`#route [data-stage-id=recreation-stage-${n - 1}]`)`` before `win.screenshot()`.
