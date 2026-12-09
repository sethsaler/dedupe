# Scan setup

## Summary

Scan setup is where every session begins: the user names one or more folders, optionally narrows what gets scanned, and starts the scan whose results fill the rest of the UI. It is the top of the single page served at `http://127.0.0.1:8765`, and it is also where a saved session announces itself with its resume offer. Starting a scan replaces whatever results were loaded; the scan itself, stage by stage, is owned by [The scan pipeline](../foundations/scan-pipeline.md).

## The simple case

The user pastes a folder path — or clicks **Folders…** and picks one with the native macOS folder picker — and presses **Scan**. The setup form folds into a slim bar — a chevron, "Scan setup", and the scanned paths — so the results below get the screen; clicking the bar re-opens the form. A progress panel appears; the sidebar begins filling with groups as they are found. When the scan finishes, the progress line reports the totals ("Done — N exact, N similar groups, …"), the results are saved as the [review session](../foundations/review-session.md), and the user is looking at the [group list](group-list.md).

## The interaction, event by event

```mermaid
stateDiagram-v2
    [*] --> configuring : page loaded
    configuring --> configuring : paths, exclusions, options changed
    configuring --> scanning : Scan pressed
    scanning --> scanning : groups stream in
    scanning --> results : scan completes
    scanning --> configuring : Cancel (previous results restored)
    results --> configuring : new Scan pressed
```

### Start

The page loads with whatever the server already holds: nothing (the setup form prominent, plus the [resume banner](session-resume.md) when a saved review exists), a completed result (the group list, with the setup form collapsed to its slim bar above it — no paths summary, since the server does not report what was scanned), or a resumed session (same, plus the banner now reporting what resume pruned). A page reload during a scan also collapses the form, leaving the live progress panel visible. The path field accepts one or more paths, comma-separated (a drag-and-drop or the native picker appends to the list); `~` is expanded by the server. Around it:

- **Folders…** opens the native folder picker; **Files…** opens a file picker for scanning specific files. Picked paths are appended to the field, deduplicated. Dragging text or a URI onto the field appends it the same way; dropping actual files or folders whose drag carries no text gets an error toast — "The browser can't read a dropped folder's location — use Folders… to pick it" — because the browser never exposes a dropped item's absolute path.
- **Recent folders** appear as chips below the field; clicking one appends its path to the field (deduplicated), exactly like the native picker. Recent paths are remembered in the browser's local storage.
- Multiple folders are compared together by default. When the field holds two or more comma-separated paths and **Scan folders separately** is on, a hint under the field warns that duplicates *across* folders are not found and suggests turning that option off. It appears and hides live as the paths are edited or the toggle changes.
- **Exclusions** — glob patterns, comma-separated — remove matching paths from the scan. A **Check** button beside the field walks the entered folders read-only with the real scan rules (hidden files skipped, excluded directories pruned, built-in patterns always applied), bounded at 100,000 visited entries, and reports each glob under the field as "✓ pattern — N matches" or "⚠ pattern — matches nothing (typo?)"; when the walk stops early the line says so and the counts are lower bounds. With an empty path field, Check asks for the folders first; with no globs entered it answers "No exclusion globs to check."
- **Scan options** (collapsible): exact and similar detection on/off; no-person review, which reveals a person-detector dropdown (`opencv`, `photon`, `ensemble`); faces counting; crops, which reveals a crop-aggressiveness dropdown (`conservative`, `balanced`, `aggressive`) choosing which suggestions become Crop candidates (each file's level can still be switched in the Crop review); low-resolution review with per-type pixel bounds; random review count; images/GIFs/videos toggles; hidden files; similarity thresholds (image default 6, video default 8); worker count; cache on/off. When the raw threshold slider sits between preset values, the Similarity preset select shows a disabled "Custom (raw slider)" entry instead of going blank. Every page load selects **Find duplicates quickly**, enabling exact and similar detection and disabling Sets, Decider, person/face analysis, low-resolution review, Random 50, and separate-folder scans. This also overrides those toggles from earlier saved custom or Sets scans. Keeper preferences, exclusions, media types, thresholds, worker count, and *Embed at full speed (warmer)* are restored from browser storage. The panel explains: "Each launch starts with Find duplicates quickly. Other scan preferences and recent folders are remembered in this browser only." Extra analysis remains available by explicitly changing the preset or options for the current page. The **Scan goal** select groups its goals: *Duplicates* (Find duplicates quickly; Find duplicates and edited copies), *Review* (Find images & videos to crop; Find photos with faces; Find photos without people; Find low-resolution media; Spot-check 50 random files), and *Everything* (Full library checkup). A review goal turns on only its own detector — duplicate hashing is skipped — and the results open on that goal's tab as soon as the scan starts; the completion message counts only the checks that ran ("Done — 4 to crop"). Goals whose detector is not installed are listed disabled with the reason; the full checkup runs whatever is available and says what is missing. Changing any option afterwards switches the select to **Custom settings**.
- **Dependency-gated options**: on page load, the server's startup dependency probe (answered from presence checks at launch and confirmed by import in the background, reported in the status payload as `capabilities`) disables what cannot run, with the reason as a tooltip on the chip — Non-Human needs OpenCV with the bundled YuNet model or Photon, Count faces needs OpenCV. The person-detector dropdown disables its unavailable backends (`opencv` needs OpenCV and the YuNet model, `photon` the Moondream SDK, `ensemble` both) and switches to an available one when the saved choice is unavailable. A "Not installed: …" line inside the Detect group lists what is missing — including ffmpeg, which limits video similarity and thumbnails without disabling the Videos checkbox — and points to `dedupe doctor`.

Pressing Scan with an empty path list does nothing server-side: the request is rejected with "paths required".

### End without changing anything

Leaving the page without scanning records nothing. The server's auto-shutdown (closing the last tab stops the server) applies; see [`ui`](../cli/ui-command.md). A saved session that the user never resumes stays saved exactly as it was.

### Become extended

The scan becomes real the moment the server accepts it: a new scan id is issued, any previous preview tokens are voided, the previous result is held in reserve, and an empty result is installed so groups can stream into it. If a scan or an action is already running, the request is refused ("scan already running" / "file action already running") — one scan at a time.

Several folders default to one combined scan, finding matches both within and across the selected folders. **Scan folders separately** opts into independent concurrent streams, with a progress bar for each folder and no cross-folder matching ([Scan pipeline](../foundations/scan-pipeline.md#one-pool-vs-parallel-streams)). Each page load returns to combined scanning; an explicit separate-folder choice applies to subsequent scans on the current page.

### While extended

The progress panel shows the current phase and message — walking folders, cache hits, then the merged hashing progress with per-stage text ("Exact hash 12/340 · Images hashing: 5/200 · Videos hashing: 1/40"), then low-resolution probes, person and face detection if enabled. Counts, elapsed time, and an ETA update live. In parallel-streams mode, each folder shows its own line and fill bar plus one aggregate line. Once results exist the setup form folds into a slim scan bar (the scanned paths and a **Scan setup** toggle that reopens the form); while the scan runs the bar keeps the full progress bar and per-folder lines.

Groups stream into the sidebar as they are finalized, kept sorted most-reclaimable-first. The user can already browse and open groups while the scan runs, but selections and actions are locked: selection changes and action requests get a "locked during active work" refusal.

### Complete

The progress line becomes the final summary — the folded scan bar drops the finished progress bar and per-folder lines and keeps just that one line, next to the saved-review banner and the scan-quality summary; the result — files, groups, diagnostics — is installed and saved to the review session file at once. The action bar appears with its buttons enabled, keyed to the selection and to the open tab ([Group list](group-list.md#start)) — except **Delete All Exact Duplicates**, which is keyed to the presence of exact groups ([The action sheet](action-sheet.md)). If the scan found zero valid folders, the error message is shown instead and the *previous* results (if any) are restored unchanged.

## Modifiers

| Modifier | Set at the start | Changed while extended |
| --- | --- | --- |
| Scan options (thresholds, backends, toggles) | Define what this scan detects; defaults per [Scan pipeline](../foundations/scan-pipeline.md). Non-detection preferences are remembered; every page load resets detection to Find duplicates quickly. | Options cannot change mid-scan; the next scan picks them up. |
| Exclusion globs | Remove matching paths before anything is read. | Same: fixed for the run. |
| Scan folders separately vs combined scan | Decided at start (default: combined). Cross-folder duplicates only exist in combined mode. | Fixed for the run. |
| Saved review session present | A prior session is offered through the banner, not auto-loaded; a scan replaces it and saves the new one when complete. | No effect on the running scan. |

## Cancel and interrupt

| Event | Before Scan | During the scan |
| --- | --- | --- |
| The user aborts explicitly | Nothing to cancel. | **Cancel** sets the cooperative stop; the message becomes "Cancelling after current work item…" and the scan halts at the next checkpoint. The previous results (if any) are restored, and the cancelled scan leaves nothing behind — its partial groups are discarded, not saved. |
| The user does something else mid-way | Editing paths/options is the normal state. | Browsing streamed groups works; selection and action requests are refused until the scan ends. Starting another scan is refused. |
| A clean complete happens elsewhere | No effect. | No effect — there is exactly one scan at a time. |
| The environment fails | A Photos.app library root is refused with an export message; a missing folder is reported and skipped ([Scan pipeline](../foundations/scan-pipeline.md)). | Corrupt media files never abort the scan; they appear in the diagnostics. If the whole scan raises, the error is shown, previous results restored, and preview tokens voided. |
| The page or process goes away | No effect. | The scan runs server-side and continues through a browser reload — the page re-attaches to the running scan via its event stream (a server-sent-events channel, with a 350 ms status poll as fallback). Closing the last tab schedules server shutdown (1.5 s grace); a reload in time cancels it. Killing the server process loses the in-progress scan and whatever groups had streamed. |
| Something else changes the target | No effect until files are read. | Files are read as the scan reaches them; changes after reading are not noticed until revalidation at action time ([Actions and undo](../foundations/actions-and-undo.md#the-safety-model)). |
| The input channel changes | No effect. | No effect. |
| A resumed review supersedes | The resume offer stands in the banner; starting a scan replaces the saved session once it completes. | Resume/discard requests are locked out while scanning. |

## Interactions with other systems

**Files on disk.** A completed scan rewrites the review session file and updates the hash cache; an in-progress scan writes nothing but the cache at the end. Settings and recent folders live in browser local storage, not on the server.

**Safety and undo.** No files move during a scan; the scan's output is proposals.

**Review sessions.** The completed result is saved immediately; a previous session is superseded the moment the new scan completes.

**Optional dependencies.** The options panel gates itself on the server's startup dependency probe: options that need a missing dependency are disabled with the reason as a tooltip, and a "Not installed: …" line in the Detect group lists the gaps — including ffmpeg, which limits video similarity and thumbnails without disabling the Videos checkbox — and points to [`doctor`](../cli/doctor.md). Behind the gating, the scan-time fallbacks still apply: missing ffmpeg disables video similarity (with a diagnostic warning); missing OpenCV makes the no-person and faces options fail closed or refuse.

**Concurrency and resource limits.** The worker-count option defaults to auto (one fewer core than the machine has, capped at 8) and the UI shows the auto value and cap next to the slider.

**macOS specifics.** The native pickers (Folders…, Files…) use the macOS folder/file panels. Drag-and-drop accepts text and URI drops; a drop of files or folders that carries no text is answered with the "use Folders…" error toast instead of being silently ignored.

**Configuration and defaults.** Launch defaults: exact on, similar on, Sets off, Decider off, full-speed embedding off (DigUp runs at background priority), low-resolution off (bounds remain 1 MP per type), Random 50 off, no-person off, faces off, combined folders, hidden files off, cache on, thresholds 6/8. Non-detection preferences are remembered per browser; detection and folder mode return to Find duplicates quickly on every page load.

## Edge cases

- Scanning while results exist: the old results stay browsable only as a streaming placeholder — the empty result replaces them at scan start, and a failed scan restores them.
- Identical resolved paths share one stream. Overlapping streams may examine the same file, but their combined inventory and identical review groups are shown only once.
- A scan of a folder that yields zero media files completes normally with an empty group list.
- Exclusion patterns are strings, still not validated at scan time — a typo simply matches nothing. The **Check** button beside the field is how a dead glob is caught before the scan starts.
- Changing the similarity threshold regroups cached fingerprints on the next scan; unchanged files do not need to be fingerprinted again, but candidate pairs still undergo the current local-detail checks. After a matching update, use a new scan to reassess earlier groups; **Resume saved review** restores the earlier groups without rerunning similarity classification.

## Saved jobs and protected libraries

The setup includes Saved cleanup jobs and Compare against a protected library. Protected folders join the comparison but never supply removal candidates, even with bulk rules. The folder protection survives saved reviews and rescans. After a completed scan, a job can opt into **Monitor folders**: while Dedupe is open, debounced filesystem events in scan and protected folders start incremental new-arrivals scans that reuse cached analysis. Video clips & versions adds manual review of matched video sections and sampled audio. See [the current cleanup workflow](../../cleanup-workflow.md) for the controls and limitations.

## Open questions and verification

- The exact behavior of the workers slider at the cap (label text, enforcement) was read from `updateWorkersUI` in `settings.js`, not watched by hand.
- The dependency gating (disabled chips, tooltips, the "Not installed: …" line) was read from `applyCapabilities` in `settings.js` and `detect_capabilities` in `app.py`; the drafting machine has every optional dependency installed, so the disabled state was not watched live. The cross-folder hint and the exclusion check are covered in a real browser by the e2e test `test_scan_setup_hints_and_exclusion_check`.

Verified against the post-improvement working tree (2026-09 UX phase + the Delete All Exact Duplicates button, commit `a3f94a8`; pinned at `2a6cede` plus later improvement commits).
Quick-cleanup launch defaults, overriding saved Sets/custom detection, combined-folder matching, and retained non-detection preferences are covered by browser regressions in the 2026-11-05 working tree.
Rescan guidance updated for fine-detail verification in the 2026-11-06 working tree; no new hand-verification pass was performed.
