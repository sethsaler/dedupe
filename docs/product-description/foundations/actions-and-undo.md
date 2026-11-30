# Actions and undo

## Summary

Actions are the durable step of the whole product: the moment selected files actually move. There are three — **Trash**, **Quarantine**, and **Isolate** — each safer than the one before in a different direction: Trash uses the system trash, Quarantine moves files into a folder Dedupe controls, Isolate makes copies laid out for comparison without touching the originals at all. Executed trash and quarantine actions can both be given back with undo. Every action is previewed first, every file is revalidated twice — once for the batch and once more immediately before its own move — and every executed trash or quarantine action writes a receipt. This document owns that safety model; the sheet where the user confirms is [Action sheet](../ui/action-sheet.md), the CLI commands are [`isolate`](../cli/isolate.md), [`undo`](../cli/undo.md), and [`receipts`](../cli/receipts.md).

## The three actions

**Trash.** Selected files go to the macOS Trash via the system mechanism. Recovery is whatever Finder's Trash offers until it is emptied, plus two programmatic paths Dedupe adds on top: individual review candidates trashed from the Non-Human, Faces, or Files categories can be restored from the UI, because Dedupe remembers where each one went; and a whole executed Trash action can be undone from its receipt (the result toast's Undo, or `dedupe undo`), because Dedupe records each file's Trash destination when it sends it there. A trashed file whose destination could not be determined — rare, and only off the macOS happy path — is recorded without one and can only come back through Finder.

**Quarantine.** Selected files move into a quarantine folder the user chooses. Files keep their names; collisions get a unique suffix. Nothing is deleted — quarantine is a move, fully reversible with `dedupe undo` against the receipt. Quarantining to another volume is refused by default; it can be explicitly allowed, in which case Dedupe copies, verifies the copy, and only then removes the original.

**Isolate.** Each duplicate group is laid out in its own subfolder under a `_Dedupe Review` directory placed inside the scanned source, with the suggested keeper prefixed `KEEP__` and a small JSON describing the group beside it. The default mode copies — originals are never touched; hardlink, symlink, and move modes exist for users who want them. Isolate is organized in timestamped sessions, so running it twice produces two session folders, never a merged mess.

## The safety model

Every destructive path through the product applies the same layers, in this order:

1. **The effective selection.** What the user selected is reduced by the veto rules in [Duplicate group](duplicate-group.md#what-actually-acts-the-effective-selection): Keep decisions, unreviewed candidates, and the last-survivor guarantee. The preview shows the effective selection's counts and bytes, so the numbers on screen are the numbers that will act.
2. **Batch preflight.** Before anything moves, every selected file is checked against the disk: it exists, is a regular file (symbolic links are refused outright), is still inside the scanned folders, and its size, device, inode, and modification time match the scan snapshot. For exact groups the files are additionally re-hashed: each must still match its scan hash and still be byte-identical to the group's keeper. Any file failing preflight is excluded with its reason; the others proceed.
3. **Keeper protection.** Each keep-one group's retained member is validated too. If it has only drifted in metadata (an mtime or inode change with identical size), Dedupe re-hashes it and accepts it when the content still matches — this tolerates filesystems and sync tools that touch metadata. If the keeper genuinely changed, the whole group is held back: removing duplicates of a file that is itself no longer what it was is exactly the mistake the product exists to prevent.
4. **Immediate revalidation.** In an executed action each file is checked *again*, alone, in the instant before its own move. The batch preflight can be seconds old by the time a large action reaches its last files; this check closes that window.
5. **The receipt and move journal.** Before execution, a durable receipt records the intended action. Each move records its content identity before starting and its outcome afterward. After execution, the receipt includes every file, its outcome and destination, and the time. Receipts live in `~/.cache/dedupe/logs/` and are what `dedupe receipts` reads and `dedupe undo` consumes.

Dry runs stop after step 2: the preview is a real preflight, not an estimate — a file that would fail to move says so in the preview.

## Undo

**Action undo** (`dedupe undo`, History → Restore files, or the Undo button on the UI's result toast after an executed action) reads the action's receipt and moves every successfully moved file back to its original path, in reverse order — from the quarantine folder for a quarantine action, from the recorded Trash destination for a trash action. The preflight is all-or-nothing: if any moved file is gone from its recorded destination, has no recorded destination, or its original path is now occupied, the entire undo is refused — nothing is partially restored. (In the UI, an executed action that wrote several receipts — a Trash that split into a quarantine part and a system-trash part — restores them together: the sheet previews every receipt and the execute preflights all of them again before moving anything.) Restores always may cross volumes, since a quarantine folder or the Trash may legitimately live on another disk. The undo itself writes a receipt. Restoring returns files to disk only: it does not resurrect their review groups — restored files reappear in the review on the next scan.

> Technical note: the UI restores only from receipts stored in Dedupe's own receipts folder; a reference to a file anywhere else is answered as "no receipt matching". A receipt names the files a restore moves, so one planted elsewhere could otherwise send any file the user can write to a place of its author's choosing. `dedupe undo` still accepts a path to a receipt file, because there the user names the file themselves.

**Per-candidate trash undo** is the narrower sibling: one Non-Human, Faces, or Files candidate moves back to its original path with the same occupied-path refusal, from its card or the toast, for as long as the app's trash map remembers the destination (it survives restarts; a new scan ends it).

## Preview tokens

The web UI adds one more layer: an action preview is confirmed against a short-lived server-side token. If the token lapses while the confirmation sheet stays open, the execute is never attempted with stale authority — the selection is re-verified, the numbers are refreshed, and the user confirms again. The countdown on the sheet is this token's lifetime made visible; see [Action sheet](../ui/action-sheet.md).

## Cancel and interrupt

| Event | Before execute | During execute |
| --- | --- | --- |
| The user aborts explicitly | Closing the sheet or letting the preview token lapse cancels; nothing moved. | There is no stop button once files begin moving; the action runs to completion of the file list. Ctrl+C against the server interrupts the batch. Files already moved stay moved; on restart, the move journal is reconciled without moving files. Confirmed moves can be restored from History; uncertain destinations are flagged for inspection. |
| The user does something else mid-way | Selection changes after the preview was taken are re-verified by the token check; a mismatch means confirming again. | File actions are locked while an action runs — other requests get a "file actions are locked" refusal rather than interleaving. |
| A clean complete happens elsewhere | A completed action writes its receipt and releases the lock; a second action then previews from the new state. | Same lock applies; nothing runs concurrently. |
| The environment fails | A preflight failure (disk full surfaced as an unreadable destination, permission denied) excludes the affected files with reasons shown in the result. | A per-file failure is recorded on that file's item; the remaining files still move. The receipt records both outcomes. |
| The page or process goes away | Preview state lives in the server; reloading the browser loses the sheet but not the scan. | The server-side action continues or dies with the process. On restart, Dedupe reconciles the durable move journal and displays interrupted cleanups in History. It does not guess an uncertain destination or automatically restore files. |
| Something else changes the target | That is what preflight and immediate revalidation catch: changed files are excluded with their reasons. | The immediate revalidation runs per file; a file that changes between its check and its move is a race too small to close entirely. |
| The input channel changes | No effect (UI); the CLI takes no stdin. | No effect. |
| A resumed review supersedes | A resumed session revalidates everything before the first preview, so resumed selections act under the same rules. | No effect during execution. |

After an interrupted or failed action, History and `dedupe receipts show` display confirmed outcomes and unresolved items. Recovery never moves files by itself.

## Interactions with other systems

**Files on disk.** Quarantine creates its destination folder; isolate creates its `_Dedupe Review/session-…` tree; every executed trash/quarantine writes a receipt; undo writes a receipt. Full list in [Files Dedupe writes](../cross-cutting/caches-and-files.md).

**Safety and undo.** (This document.)

**Review sessions.** Actions act on the current result, whether it came from a fresh scan or a [resumed session](review-session.md); selections for moved files are cleared from the saved session afterwards.

**Optional dependencies.** None directly; actions move bytes. Thumbnails of moved files drop out of the preview cache naturally.

**Concurrency and resource limits.** Executed actions run their per-file work on a bounded thread pool with results kept in input order; names in the quarantine folder are reserved up front so parallel workers never collide. File actions are serialized against scans — both hold the same lock and refuse to overlap.

**macOS specifics.** Trash goes through the system trash for the file's volume. iCloud-evicted files fail revalidation (they are not readable) and are excluded rather than moved.

**Configuration and defaults.** Receipts directory `~/.cache/dedupe/logs/` (overridable per command); quarantine directory is always user-supplied; isolate's `_Dedupe Review` default location derives from the scanned roots.

## Edge cases

- A selection that spans overlapping groups (one file in an exact and a similar group) acts once; the last-survivor guarantee is evaluated against *every* duplicate group, including ones the action's filter does not include.
- Quarantining two files with the same name produces two distinct destination names; undo returns both to their distinct originals.
- Undo against a dry-run receipt is refused ("only executed trash or quarantine receipts can be undone").
- Undo whose receipt was already undone reports each file as missing from its recorded destination and does nothing.
- Isolate in move mode is the only isolate mode that can lose data; it is refused across filesystem boundaries unless explicitly allowed.
- A file that became a symbolic link between scan and action is refused by name — acting on the link would silently act on its target.

The current working tree also enforces protected-library membership before selection or moves. Protected files remain available for comparison, but Trash, quarantine, and isolate-move cannot remove them. See [the current cleanup workflow](../../cleanup-workflow.md) for saved jobs, History, and recovery details.

## Open questions and verification

- Interrupted-move recovery is covered with disposable fixtures, including moves without recorded outcomes and changed destinations. Unknown Trash destinations remain unresolved when the original file cannot be identified safely.
- The preview-token lifetime is a number to be confirmed in [Action sheet](../ui/action-sheet.md).
- Trash recovery via Finder's "Put Back" is a macOS behavior Dedupe relies on but does not control; its reliability across macOS versions is outside the product.

Originally verified against dedupe commit `2a6cede`; the protection and recovery sections describe the current working tree.
