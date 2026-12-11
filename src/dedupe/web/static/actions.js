// Selection rules, bulk selection, and the Trash action flow.

import { api } from "./api.js";
import * as boardModule from "./board.js";
import { flushPendingExactSelections } from "./exact.js";
import { applyResultControls, loadGroups, selectionFiltersActive, updateGroupListItem } from "./groups.js";
import { flushPendingListSelections, renderMembers, restartMemberList, selectGroup } from "./members.js";
import { confirmModal } from "./modal.js";
import { currentGroup, isIndependentReview, isPagedIndependentReview, markGroupTouched } from "./model.js";
import { scheduleRender } from "./render.js";
import { state } from "./state.js";
import { refreshStatus } from "./status.js";
import { $, basename, escapeHtml, formatBytes, toast } from "./util.js";

const SCOPE_KINDS = {
  duplicates: ["exact", "similar"],
  exact: ["exact"],
  similar: ["similar"],
  review_suggestions: ["low_resolution", "random_review"],
};

function scopeKinds(scope) {
  return SCOPE_KINDS[scope] || [scope];
}

function scopeLabelFor(scope) {
  if (scope === "exact") return "Exact matches";
  if (scope === "similar") return "Similar matches";
  return "Low-res + Random review files";
}

function protectedSelectionPaths(source) {
  const protectedPaths = new Set();
  for (const g of source) {
    for (const member of g.members || []) if (member.protected) protectedPaths.add(member.path);
    if (!isIndependentReview(g) || g.kind === "crop") continue;
    const selectedPaths = new Set(g.selected_for_removal || []);
    for (const path of g.reviewed_paths || []) {
      if (!selectedPaths.has(path)) protectedPaths.add(path);
    }
  }
  return protectedPaths;
}

function effectiveSelection(scope, vetoes) {
  const kinds = scopeKinds(scope);
  const source = state.allGroups.length ? state.allGroups : state.groups;
  const protectedPaths = vetoes || protectedSelectionPaths(source);
  const selected = new Map();
  for (const g of source) {
    if (!kinds.includes(g.kind)) continue;
    const sel = new Set(g.selected_for_removal || []);
    const reviewed = new Set(g.reviewed_paths || []);
    for (const m of g.members || []) {
      if (
        !protectedPaths.has(m.path)
        && sel.has(m.path)
        && (!isIndependentReview(g) || reviewed.has(m.path))
      ) {
        selected.set(m.path, m);
      }
    }
  }
  for (const g of source) {
    if (!kinds.includes(g.kind)) continue;
    if (isIndependentReview(g) || !(g.members || []).length) continue;
    if (g.members.every((m) => selected.has(m.path))) {
      const keeper = g.members.find((m) => m.path === g.suggested_keep) || g.members[0];
      selected.delete(keeper.path);
    }
  }
  return [...selected.values()];
}

// The footer only offers the batch actions that belong to the open tab:
// Exact, Similar, and Low-res + Random on All, one of them on their own tabs,
// and none on the one-click Non-Human, Faces, and Files reviews. The a / A / D
// shortcuts keep working on every tab.
const EXACT_ACTION_TABS = new Set(["all", "exact"]);
const SIMILAR_ACTION_TABS = new Set(["all", "similar"]);
const REVIEW_ACTION_TABS = new Set(["all", "low_resolution", "random_review"]);
const BULK_ACTIONABLE_KINDS = new Set(["exact", "similar", "low_resolution", "random_review"]);

function plural(count, one, many) {
  return count === 1 ? one : many;
}

function updateSelectionSummary() {
  // On the Similar board the footer is the board's one commit: it names what
  // will move, and the unrelated Low-res + Random button steps aside.
  const board = boardModule.boardActive();
  const source = state.allGroups.length ? state.allGroups : state.groups;
  const bulkPanel = $("bulkPanel");
  if (bulkPanel) {
    const actionable = state.kind === "all"
      ? source.some((g) => BULK_ACTIONABLE_KINDS.has(g.kind))
      : BULK_ACTIONABLE_KINDS.has(state.kind);
    bulkPanel.hidden = !actionable;
  }
  // All four counts use the same protection and Keep decisions. Walk large
  // Files folders once per refresh, with no cached decisions across mutations.
  const vetoes = protectedSelectionPaths(source);
  const exact = effectiveSelection("exact", vetoes);
  const exactBytes = exact.reduce((sum, member) => sum + (member.size || 0), 0);
  const similar = effectiveSelection("similar", vetoes);
  const similarBytes = similar.reduce((sum, member) => sum + (member.size || 0), 0);
  const review = effectiveSelection("review_suggestions", vetoes);
  const reviewBytes = review.reduce((sum, member) => sum + (member.size || 0), 0);
  $("btnTrashExact").textContent = exact.length
    ? `Delete ${exact.length} exact ${plural(exact.length, "copy", "copies")} · ${formatBytes(exactBytes)}`
    : "No exact copies selected";
  $("btnTrashSimilar").textContent = board
    ? similar.length
      ? `Move ${similar.length} ${plural(similar.length, "copy", "copies")} to Trash · ${formatBytes(similarBytes)}`
      : "No copies marked for Trash"
    : similar.length
      ? `Delete ${similar.length} similar ${plural(similar.length, "match", "matches")} · ${formatBytes(similarBytes)}`
      : "No similar matches selected";
  $("btnTrashReview").textContent = review.length
    ? `Delete ${review.length} low-res + random ${plural(review.length, "file", "files")} · ${formatBytes(reviewBytes)}`
    : "No low-res or random files staged";
  $("btnTrashSimilar").classList.toggle("danger", board);
  $("btnTrashSimilar").classList.toggle("ghost", !board);
  $("btnTrashExact").hidden = board || !EXACT_ACTION_TABS.has(state.kind);
  $("btnTrashAllExact").hidden = $("btnTrashExact").hidden;
  $("btnTrashSimilar").hidden = !SIMILAR_ACTION_TABS.has(state.kind);
  $("btnTrashReview").hidden = board || !REVIEW_ACTION_TABS.has(state.kind);
  $("actionBar").classList.toggle(
    "no-actions",
    $("btnTrashExact").hidden && $("btnTrashSimilar").hidden && $("btnTrashReview").hidden,
  );
  $("boardKeysHint").hidden = !board;
  for (const [id, count, scope] of [
    ["btnTrashExact", exact.length, "exact"],
    ["btnTrashSimilar", similar.length, "similar"],
    ["btnTrashReview", review.length, "review_suggestions"],
  ]) {
    const button = $(id);
    button.disabled = state.actionBusy || count === 0;
    button.title = count
      ? `${count} selected ${scopeLabelFor(scope).toLowerCase()}`
      : `No ${scopeLabelFor(scope).toLowerCase()} selected`;
  }
  // The auto-delete button does not depend on the current selection: it acts
  // on every exact group, so it is enabled whenever exact groups exist.
  const exactGroups = source.filter(
    (g) => g.kind === "exact" && (g.members || []).length >= 2,
  ).length;
  const autoButton = $("btnTrashAllExact");
  autoButton.disabled = state.actionBusy || exactGroups === 0;
  autoButton.title = exactGroups
    ? `Trash every exact duplicate, keeping one copy per group (${exactGroups} group${exactGroups === 1 ? "" : "s"})`
    : "No exact duplicate groups";
  if (document.body.classList.contains("mac-app")) {
    const marked = effectiveSelection("duplicates", vetoes);
    const exactPaths = new Set(exact.map((member) => member.path));
    const markedExact = marked.filter((member) => exactPaths.has(member.path)).length;
    window.dispatchEvent(new CustomEvent("dedupe:selection-summary", { detail: {
      duplicates: {
        count: marked.length,
        bytes: marked.reduce((sum, member) => sum + (member.size || 0), 0),
        exact: markedExact,
        similar: marked.length - markedExact,
      },
      review: { count: review.length, bytes: reviewBytes },
    } }));
  }
}

async function applyRuleToCurrentGroup(rule, successMessage) {
  if (!state.currentId) return toast("Select a group first");
  try {
    const g = await api("/api/smart-select", {
      method: "POST",
      body: JSON.stringify({
        rule,
        group_id: state.currentId,
        scan_id: state.scanId,
      }),
    });
    const idx = state.groups.findIndex((x) => x.id === g.id);
    if (idx >= 0) state.groups[idx] = g;
    const aidx = state.allGroups.findIndex((x) => x.id === g.id);
    if (aidx >= 0) state.allGroups[aidx] = g;
    markGroupTouched(g.id);
    renderMembers(g);
    if (selectionFiltersActive() || !updateGroupListItem(g)) {
      scheduleRender({ groupList: true });
    } else {
      applyResultControls();
    }
    scheduleRender({ selection: true });
    toast(successMessage, "ok");
  } catch (e) {
    toast(e.message, "error");
  }
}

$("btnSelectSuggested").addEventListener("click", async () => {
  const current = currentGroup();
  const rule = current?.kind === "no_humans" || current?.kind === "faces"
    ? "select_candidates"
    : "automatic";
  const message = current?.kind === "no_humans"
    ? "Reviewed non-human candidates selected"
    : current?.kind === "faces"
      ? "Reviewed face candidates selected"
      : "Suggested selection applied";
  await applyRuleToCurrentGroup(rule, message);
});

$("btnClearGroup").addEventListener("click", async () => {
  await applyRuleToCurrentGroup("deselect_all", "Group selection cleared");
});

$("btnSmartGroup").addEventListener("click", async () => {
  await applyRuleToCurrentGroup($("smartRule").value, "Selection rule applied to group");
});

$("btnSmartAll").addEventListener("click", async () => {
  try {
    await api("/api/smart-select", {
      method: "POST",
      body: JSON.stringify({ rule: $("smartRule").value, scan_id: state.scanId }),
    });
    state.allGroups.forEach((group) => markGroupTouched(group.id));
    await loadGroups();
    toast("Smart select applied to all groups", "ok");
  } catch (e) {
    toast(e.message, "error");
  }
});

// —— Bulk selection over the filtered view ——
async function runBulkSelection(operation, criteria = null, label = "") {
  const groupIds = state.groups.map((group) => group.id);
  if (!groupIds.length) return toast("No groups are shown in this filter");
  const independent = state.groups.filter(isIndependentReview).length;
  if (independent && operation !== "select_none") {
    const ok = await confirmModal({
      title: "Include independent review candidates?",
      confirmLabel: "Apply to all shown groups",
      danger: false,
      body: `<div class="review-sheet"><p><strong>${independent} independent review group${independent === 1 ? "" : "s"}</strong> ${independent === 1 ? "is" : "are"} in this view.</p><p>A bulk selection also marks those files reviewed, and every candidate can be selected. Nothing is deleted until you run and confirm an action.</p></div>`,
    });
    if (ok !== true) return;
  }
  try {
    const result = await api("/api/selection/bulk", {
      method: "POST",
      body: JSON.stringify({
        operation,
        group_ids: groupIds,
        criteria: criteria || {},
        scan_id: state.scanId,
      }),
    });
    groupIds.forEach(markGroupTouched);
    await loadGroups({ preserveSelection: true });
    if (state.currentId) await selectGroup(state.currentId, { silent: true });
    scheduleRender({ groupList: true, selection: true });
    const noun = result.changed_count === 1 ? "group" : "groups";
    toast(
      `${label || operation}: ${result.changed_count} ${noun} updated · ${result.selected_count} files selected`,
      "ok",
    );
  } catch (e) {
    toast(e.message, "error");
  }
}

$("btnBulkAll").addEventListener("click", () => runBulkSelection("select_all", null, "Select all"));
$("btnBulkNone").addEventListener("click", () => runBulkSelection("select_none", null, "Select none"));
$("btnBulkInvert").addEventListener("click", () => runBulkSelection("invert", null, "Invert"));

function syncBulkValueRow() {
  const rule = $("bulkCriteria").value;
  const needsValue = rule !== "smaller_than_keeper";
  $("bulkValueRow").hidden = !needsValue;
  $("bulkValue").placeholder = rule === "path_contains"
    ? "text or /folder/"
    : rule === "min_faces"
      ? "faces (e.g. 2)"
      : "MB";
  const ruleTitle = rule === "smaller_than_keeper"
    ? "Select copies whose file size (bytes) is smaller than the group's suggested keeper. Semantic look-alikes and video versions are skipped."
    : "Apply this rule to the groups currently shown. Suggested keepers are always protected (server-checked).";
  $("bulkCriteria").title = ruleTitle;
  $("btnBulkCriteria").title = ruleTitle;
}
$("bulkCriteria").addEventListener("change", syncBulkValueRow);
syncBulkValueRow();

$("btnBulkCriteria").addEventListener("click", () => {
  const rule = $("bulkCriteria").value;
  const raw = ($("bulkValue").value || "").trim();
  const criteria = {};
  if (rule === "smaller_than_keeper") {
    criteria.smaller_than_keeper = true;
  } else if (rule === "path_contains") {
    if (!raw) return toast("Enter the text a path must contain");
    criteria.path_contains = raw;
  } else if (rule === "min_faces") {
    const faces = Number(raw);
    if (!Number.isInteger(faces) || faces < 1) return toast("Enter a face count of 1 or more");
    criteria.min_faces = faces;
  } else {
    const megabytes = Number(raw);
    if (!Number.isFinite(megabytes) || megabytes < 0) return toast("Enter a size in MB");
    criteria[rule] = Math.round(megabytes * 1024 * 1024);
  }
  runBulkSelection("criteria", criteria, "Rule applied");
});

$("btnToggleDeleted").addEventListener("click", () => {
  const current = currentGroup();
  if (!isPagedIndependentReview(current)) return;
  state.showDeleted = !state.showDeleted;
  restartMemberList();
  renderMembers(current);
});

$("btnMarkRemainingHuman").addEventListener("click", async () => {
  const remaining = state.allGroups
    .filter((group) => group.kind === "no_humans")
    .reduce((count, group) => {
      const deleted = new Set(group.deleted_paths || []);
      return count + (group.members || []).filter((member) => !deleted.has(member.path)).length;
    }, 0);
  if (!remaining) return;
  const noun = remaining === 1 ? "file" : "files";
  const ok = await confirmModal({
    title: "Mark remaining as human?",
    body: `<div class="review-sheet"><p>Mark <strong>${remaining} remaining ${noun}</strong> as containing humans?</p><p>They will not appear in future Non-Human scans unless the files change.</p></div>`,
    confirmLabel: "Mark as human",
    danger: false,
  });
  if (ok !== true) return;
  try {
    const result = await api("/api/non-human/mark-remaining-human", {
      method: "POST",
      body: JSON.stringify({ scan_id: state.scanId }),
    });
    await loadGroups();
    toast(`${result.marked_count} ${noun} marked as human`, "ok");
  } catch (e) {
    toast(e.message, "error");
  }
});

$("btnMarkDistinct").addEventListener("click", async () => {
  const current = state.allGroups.find((group) => group.id === state.currentId);
  if (!current || current.kind !== "similar") return;
  // One click: the decision is undoable from the toast, so no confirm step.
  const groupId = current.id;
  try {
    await api("/api/similar/mark-distinct", {
      method: "POST",
      body: JSON.stringify({ group_id: groupId, scan_id: state.scanId, source: "list" }),
    });
    await loadGroups();
    toast("Marked as distinct — this group won't come back", "ok", {
      actionLabel: "Undo",
      onAction: () => undoMarkDistinct(groupId),
    });
  } catch (e) {
    toast(e.message, "error");
  }
});

async function undoMarkDistinct(groupId) {
  try {
    await api("/api/similar/restore-group", {
      method: "POST",
      body: JSON.stringify({ group_id: groupId, scan_id: state.scanId }),
    });
    await loadGroups();
    await selectGroup(groupId);
    toast("Back in review — these files can match again", "ok");
  } catch (e) {
    toast(e.message || "Could not undo", "error");
  }
}

// —— Actions ——
const MAX_PREVIEW_REFRESHES = 2;

function previewNoticeHtml(notice) {
  return notice ? `<p class="preview-notice">${escapeHtml(notice)}</p>` : "";
}

function verifiedActionBytes(items) {
  return (items || []).reduce((total, item) => total + (item.ok ? Number(item.size) || 0 : 0), 0);
}

let macActionReport = null;

function dismissMacActionResult({ offerUndo = true } = {}) {
  const result = $("macActionResult");
  if (!result || result.hidden) return;
  result.hidden = true;
  const report = macActionReport;
  macActionReport = null;
  if (offerUndo && report?.receipts.length) {
    toast(report.title, "ok", {
      actionLabel: "Undo",
      onAction: () => undoAction(report.receipts),
    });
  }
}

function showMacActionResult(res, receipts) {
  dismissMacActionResult();
  const count = res.success_count;
  const title = `${count} ${plural(count, "file", "files")} moved to Trash`;
  macActionReport = { title, receipts };
  $("macActionResultTitle").textContent = title;
  const size = formatBytes(verifiedActionBytes(res.items));
  $("macActionResultSize").textContent = res.fail_count ? `${size} · ${res.fail_count} skipped` : size;
  $("macActionUndo").hidden = !receipts.length;
  $("macActionResult").hidden = false;
}

// Disable the action bar and announce progress while a file action is in
// flight; preflight re-hashing and the synchronous execute can take minutes,
// and after the scan there is no polling to notice the server's acting flag.
function setActionBusy(busy, label = "") {
  state.actionBusy = busy;
  document.querySelectorAll("#actionBar button").forEach((button) => {
    button.disabled = busy;
  });
  if (!busy) updateSelectionSummary();
  $("actionBar").setAttribute("aria-busy", busy ? "true" : "false");
  const note = $("actionBusyNote");
  if (note) {
    note.hidden = !busy || !label;
    note.textContent = label;
  }
}

// —— Action undo (restore an executed Trash from its receipts) ——

async function undoAction(receipts, { attempt = 0 } = {}) {
  setActionBusy(true, "Verifying the restore against the files on disk…");
  let preview;
  try {
    preview = await api("/api/action/undo", {
      method: "POST",
      body: JSON.stringify({ receipts, scan_id: state.scanId, dry_run: true }),
    });
  } catch (e) {
    setActionBusy(false);
    toast(e.message || String(e), "error");
    return false;
  }
  setActionBusy(false);

  const restorable = (preview.items || []).filter((item) => !item.error);
  const blocked = (preview.items || []).filter((item) => item.error);
  const totalBytes = restorable.reduce((sum, item) => sum + (item.size || 0), 0);
  const blockedNote = blocked.length
    ? `<p><strong>${blocked.length} cannot be restored:</strong> ${escapeHtml(blocked[0].error)} (${escapeHtml(basename(blocked[0].destination || blocked[0].path))})${blocked.length > 1 ? ` · and ${blocked.length - 1} more` : ""}</p><p>Nothing restores while any file is blocked — resolve it, then press Undo again.</p>`
    : "";
  const fileNoun = plural(restorable.length, "file", "files");
  const returnVerb = restorable.length === 1 ? "returns to its original location" : "return to their original locations";
  const ok = await confirmModal({
    title: `Restore ${restorable.length} ${fileNoun}?`,
    body: `<div class="review-sheet"><p><strong>${restorable.length} ${fileNoun} · ${formatBytes(totalBytes)}</strong> ${returnVerb} on disk.</p>${blockedNote}<p>The current review is not re-populated — restored files reappear on the next scan.</p></div>`,
    confirmLabel: "Restore files",
    danger: false,
    validitySeconds: Number(preview.preview_expires_in) || null,
    confirmDisabled: blocked.length > 0,
    macAppearance: "restore",
  });
  if (ok === "expired") {
    if (attempt >= MAX_PREVIEW_REFRESHES) {
      toast("Undo preview keeps expiring — press Undo again when ready", "error");
      return false;
    }
    toast("Undo preview expired — re-checking the files…");
    return undoAction(receipts, { attempt: attempt + 1 });
  }
  if (!ok) return false;

  setActionBusy(true, "Restoring files…");
  try {
    const res = await api("/api/action/undo", {
      method: "POST",
      body: JSON.stringify({
        receipts,
        scan_id: state.scanId,
        dry_run: false,
        preview_token: preview.preview_token,
      }),
    });
    toast(
      res.fail_count
        ? `Restored ${res.success_count}, ${res.fail_count} failed`
        : `Restored ${res.success_count} ${plural(res.success_count, "file", "files")} to their original locations`,
      res.fail_count ? "error" : "ok",
    );
    await Promise.all([
      state.scanId ? loadGroups().catch(() => {}) : Promise.resolve(),
      refreshStatus().catch(() => {}),
    ]);
    setActionBusy(false);
    return !res.fail_count && res.success_count > 0;
  } catch (e) {
    const stale = e.data?.preview_stale
      || /preview expired|selection changed|fresh preview/i.test(e.message);
    if (stale && attempt < MAX_PREVIEW_REFRESHES) {
      // Never restore on a stale token: re-run the dry run and re-confirm.
      toast(`${e.message} — re-checking now…`);
      return undoAction(receipts, { attempt: attempt + 1 });
    }
    setActionBusy(false);
    toast(e.message || String(e), "error");
    return false;
  }
}

function requestTrash(scope, { dryRun, scanId = state.scanId, previewToken } = {}) {
  return api("/api/action", {
    method: "POST",
    body: JSON.stringify({
      action: "trash",
      dry_run: dryRun,
      scan_id: scanId,
      kinds: scope,
      preview_token: previewToken,
    }),
  });
}

async function reportTrashResult(res, { reviewScope = false, inline = false } = {}) {
  const undoReceipts = res.log_paths?.length
    ? res.log_paths
    : (res.log_path ? [res.log_path] : []);
  const useInline = $("macActionResult") && inline && res.success_count > 0;
  if (useInline) showMacActionResult(res, undoReceipts);
  if (!useInline || res.fail_count) {
    let msg = res.fail_count > 0
      ? `Done: ${res.success_count} ok, ${res.fail_count} skipped`
      : `Done: ${res.success_count} ok — moved to ${reviewScope ? "Quarantine" : "Trash"}`;
    if (res.review_quarantine_count && !reviewScope) {
      msg += ` · ${res.review_quarantine_count} in _Dedupe Quarantine`;
    }
    if (res.log_path) msg += " · receipt saved";
    const failed = res.items?.find((item) => item.error);
    if (failed) msg += ` · ${basename(failed.path)}: ${failed.error}`;
    toast(msg, res.fail_count ? "" : "ok", !useInline && undoReceipts.length
      ? { actionLabel: "Undo", onAction: () => undoAction(undoReceipts) }
      : {});
  }
  try {
    await loadGroups();
    await refreshStatus();
  } catch (error) {
    toast(`Could not refresh the review: ${error.message}`, "error");
  }
}

function confirmMarkedTrash(preview, wantedPaths, notice) {
  const items = new Map((preview.items || []).map((item) => [item.path, item]));
  const blocked = [...wantedPaths].filter((path) => !items.get(path)?.ok);
  const selectionChanged = [...items.keys()].some((path) => !wantedPaths.has(path));
  const details = blocked.slice(0, 6).map((path) => `<li class="mac-preview-destination">
    <span title="${escapeHtml(path)}">${escapeHtml(basename(path))}</span>
    <strong>${escapeHtml(items.get(path)?.error || "No longer eligible")}</strong>
  </li>`).join("");
  const remaining = blocked.length - 6;
  const count = preview.success_count;
  let title = "Review the updated Trash selection";
  if (blocked.length) {
    title = `Review ${blocked.length} ${plural(blocked.length, "unavailable file", "unavailable files")}`;
  }
  if (selectionChanged) title = "Marked files changed";
  return confirmModal({
    title,
    macAppearance: "trash",
    macSubtitle: "No files were moved.",
    body: `<div class="review-sheet">
      ${previewNoticeHtml(notice)}
      ${details ? `<ul class="mac-preview-blocked">${details}</ul>` : ""}
      ${remaining > 0 ? `<p>${remaining} more unavailable</p>` : ""}
      ${selectionChanged ? "<p>Return to review to check the new selection.</p>"
        : `<p class="mac-preview-keeper">${count} verified ${plural(count, "file", "files")} · ${formatBytes(verifiedActionBytes(preview.items))}</p>`}
    </div>`,
    confirmLabel: `Move ${count} to Trash`,
    confirmDisabled: selectionChanged || count === 0,
    validitySeconds: Number(preview.preview_expires_in) || null,
  });
}

async function runMarkedTrash() {
  if (state.actionBusy || state.scanning || state.acting) return;
  const wantedPaths = new Set(effectiveSelection("duplicates").map((member) => member.path));
  if (!wantedPaths.size) return;
  const scanId = state.scanId;
  let notice = "";
  setActionBusy(true, "Verifying marked files…");
  try {
    await Promise.all([
      boardModule.flushPendingBoardSelections(),
      flushPendingExactSelections(),
      flushPendingListSelections(),
    ]);
    for (let attempt = 0; attempt <= MAX_PREVIEW_REFRESHES; attempt += 1) {
      setActionBusy(true, "Verifying marked files…");
      const preview = await requestTrash("duplicates", { dryRun: true, scanId });
      const unchanged = !preview.fail_count && preview.success_count === wantedPaths.size
        && preview.items.every((item) => item.ok && wantedPaths.has(item.path));
      if (!unchanged || notice) {
        setActionBusy(true);
        const choice = await confirmMarkedTrash(preview, wantedPaths, notice);
        if (choice === "expired") {
          notice = "The preview expired. Review the newly verified files.";
          continue;
        }
        if (!choice) return;
      }
      setActionBusy(true, "Moving files to Trash…");
      try {
        const result = await requestTrash("duplicates", {
          dryRun: false, scanId, previewToken: preview.preview_token,
        });
        await reportTrashResult(result, { inline: true });
        return;
      } catch (error) {
        if (!error.data?.preview_stale) throw error;
        notice = "The verified selection changed. Review the current files.";
      }
    }
    toast("The preview could not stay current. Try moving the marked files again.", "error");
  } catch (error) {
    toast(error.message, "error");
  } finally {
    setActionBusy(false);
  }
}

async function runDelete(scope, options = {}) {
  const { attempt = 0, notice = "" } = options;
  if (attempt === 0) await boardModule.flushPendingBoardSelections?.();
  const scopeLabel = scopeLabelFor(scope);
  const count = effectiveSelection(scope).length;
  if (count === 0) {
    toast(`No ${scopeLabel.toLowerCase()} selected for removal`);
    return false;
  }

  setActionBusy(true, "Verifying the selection against the files on disk…");
  let preview;
  try {
    preview = await requestTrash(scope, { dryRun: true });
  } catch (error) {
    setActionBusy(false);
    toast(`Could not verify selection: ${error.message}`, "error");
    return false;
  }

  if (preview.success_count === 0) {
    toast(`No verified ${scopeLabel.toLowerCase()} are eligible for deletion`);
    try {
      await loadGroups();
    } catch (e) {
      toast(e.message || String(e), "error");
    }
    setActionBusy(false);
    return false;
  }

  const selectedMembers = effectiveSelection(scope);
  const totalBytes = selectedMembers.reduce((sum, member) => sum + (member.size || 0), 0);
  const skippedWarning = preview.fail_count
    ? `<p><strong>${preview.success_count} eligible</strong> · ${preview.fail_count} skipped (stale/unavailable)</p>`
    : "";
  const heuristicWarning = scope === "similar"
    ? '<p class="heuristic-warning"><strong>Review carefully:</strong> Similar matching is heuristic, not a guarantee.</p>'
    : "";
  // Low-res/Random review selections quarantine beside the scan root instead
  // of the system Trash — lead with that split so the destination is never a
  // surprise discovered after the fact.
  const reviewQuarantineCount = preview.review_quarantine_count || 0;
  const reviewQuarantineNote = reviewQuarantineCount
    ? `<p><strong>${reviewQuarantineCount} Low-res/Random review ${plural(reviewQuarantineCount, "file", "files")}</strong> will move to <code>${escapeHtml(preview.review_quarantine_dir)}</code> instead of system Trash.</p>`
    : "";
  const reviewScope = scope === "review_suggestions";
  const titleScope = scope === "exact"
    ? "exact matches"
    : scope === "similar"
      ? "similar matches"
      : "Low-res + Random review files";
  // Duplicate groups always retain a keeper; independent review candidates
  // can all be selected, and they quarantine instead of going to system Trash.
  const destinationNote = reviewScope
    ? "<p>Every selected file moves to the quarantine folder named above — not the system Trash. The saved receipt can restore them.</p>"
    : "<p>At least one file is always kept in every duplicate group. Selected files go to system Trash and can be restored there.</p>";
  const native = Boolean($("macModalSubtitle"));
  const verifiedCount = preview.success_count;
  const verifiedSize = formatBytes(verifiedActionBytes(preview.items));
  const nativeTitle = reviewScope
    ? `Move ${verifiedCount} ${plural(verifiedCount, "file", "files")} to Quarantine?`
    : `Move ${verifiedCount} ${plural(verifiedCount, "copy", "copies")} to Trash?`;
  const nativeSubtitle = reviewScope
    ? `${verifiedSize} total`
    : `${scope === "exact" ? "Exact duplicates" : "Similar matches"} · ${verifiedSize}`;
  const nativeDestination = reviewScope ? "Quarantine folder" : "macOS Trash";
  const nativeKeepNote = reviewScope
    ? ""
    : `<p class="mac-preview-keeper"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12 4 4 10-10"/></svg>At least one copy stays in each duplicate group.</p>`;
  if (native) setActionBusy(true);
  const ok = await confirmModal({
    title: native ? nativeTitle : `Delete all selected ${titleScope}?`,
    body: native
      ? `<div class="review-sheet">${previewNoticeHtml(notice)}<p class="mac-preview-destination"><span>Destination</span><strong>${nativeDestination}</strong></p>${reviewQuarantineNote}${nativeKeepNote}${skippedWarning}${heuristicWarning}</div>`
      : `<div class="review-sheet">${previewNoticeHtml(notice)}${reviewQuarantineNote}<p><strong>${preview.success_count} unique ${plural(preview.success_count, "file", "files")} · ${formatBytes(totalBytes)}</strong></p>${skippedWarning}${destinationNote}${heuristicWarning}</div>`,
    confirmLabel: reviewScope ? "Move to Quarantine" : native
      ? `Move ${verifiedCount} ${plural(verifiedCount, "Copy", "Copies")} to Trash`
      : "Move to Trash",
    danger: true,
    validitySeconds: Number(preview.preview_expires_in) || null,
    macAppearance: native ? (reviewScope ? "quarantine" : "trash") : "",
    macSubtitle: native ? nativeSubtitle : "",
  });
  if (ok === "expired") {
    if (attempt >= MAX_PREVIEW_REFRESHES) {
      setActionBusy(false);
      toast("Preview keeps expiring — try again when you are ready to confirm", "error");
      return false;
    }
    toast("Preview expired — re-checking the current selection…");
    return runDelete(scope, {
      attempt: attempt + 1,
      notice: "The previous preview expired. These numbers were just re-verified — confirm them again.",
    });
  }
  if (!ok) {
    setActionBusy(false);
    return false;
  }

  setActionBusy(true, reviewScope ? "Moving files to Quarantine…" : "Moving files to Trash…");
  try {
    const res = await requestTrash(scope, { dryRun: false, previewToken: preview.preview_token });
    await reportTrashResult(res, {
      reviewScope,
      inline: !reviewScope && !preview.fail_count && !res.fail_count && !res.review_quarantine_count,
    });
    setActionBusy(false);
    return true;
  } catch (e) {
    const stale = e.data?.preview_stale
      || /preview expired|selection changed|fresh preview/i.test(e.message);
    if (stale && attempt < MAX_PREVIEW_REFRESHES) {
      // Never execute on a stale token: re-run the dry run and re-confirm.
      toast(`${e.message} — re-checking now…`);
      return runDelete(scope, {
        attempt: attempt + 1,
        notice: `${e.message.charAt(0).toUpperCase()}${e.message.slice(1)}. These numbers were just re-verified — confirm them again.`,
      });
    }
    setActionBusy(false);
    toast(e.message, "error");
    return false;
  }
}

// Auto-delete: select every exact group's non-keeper members (the Automatic
// rule keeps each group's suggested keeper), then run the standard Trash flow
// — preview, confirm, execute, undo — over that fresh selection. If the user
// cancels before execution, restore any prior manual keeper selections.
async function runAutoDeleteExact() {
  if (state.actionBusy || state.scanning || state.acting) return;
  await boardModule.flushPendingBoardSelections?.();
  const source = state.allGroups.length ? state.allGroups : state.groups;
  const exactGroups = source.filter((g) => g.kind === "exact" && (g.members || []).length >= 2);
  const exactIds = exactGroups.map((g) => g.id);
  if (!exactIds.length) {
    toast("No exact duplicate groups", "error");
    return;
  }
  const previousSelections = exactGroups.map((g) => ({
    id: g.id,
    selected: [...(g.selected_for_removal || [])],
    touched: state.touchedGroups.has(g.id),
  }));
  try {
    await api("/api/smart-select", {
      method: "POST",
      body: JSON.stringify({
        rule: "automatic",
        group_ids: exactIds,
        scan_id: state.scanId,
      }),
    });
    exactIds.forEach(markGroupTouched);
    await loadGroups({ preserveSelection: true });
  } catch (e) {
    toast(e.message, "error");
    return;
  }
  const executed = await runDelete("exact");
  if (executed) return;

  const latestSource = state.allGroups.length ? state.allGroups : state.groups;
  const changed = previousSelections.filter((prev) => {
    const live = latestSource.find((g) => g.id === prev.id);
    if (!live) return false;
    return JSON.stringify(live.selected_for_removal || []) !== JSON.stringify(prev.selected);
  });
  if (changed.length) {
    try {
      await Promise.all(changed.map((prev) => api("/api/selection", {
        method: "POST",
        body: JSON.stringify({
          group_id: prev.id,
          selected: prev.selected,
          scan_id: state.scanId,
        }),
      })));
      for (const prev of previousSelections) {
        if (!prev.touched) state.touchedGroups.delete(prev.id);
      }
      await loadGroups({ preserveSelection: false });
      updateSelectionSummary();
    } catch (e) {
      toast(e.message || String(e), "error");
    }
  }
}

$("btnTrashAllExact").addEventListener("click", runAutoDeleteExact);
$("btnTrashExact").addEventListener("click", () => runDelete("exact"));
$("btnTrashSimilar").addEventListener("click", () => runDelete("similar"));
$("btnTrashReview").addEventListener("click", () => runDelete("review_suggestions"));

$("macActionUndo")?.addEventListener("click", async () => {
  const report = macActionReport;
  if (!report?.receipts.length || state.actionBusy || state.scanning || state.acting) return;
  const undo = $("macActionUndo");
  if (await undoAction(report.receipts) && macActionReport === report) {
    dismissMacActionResult({ offerUndo: false });
    $("main")?.focus();
  } else if (macActionReport === report) {
    undo.focus();
  }
});

export {
  applyRuleToCurrentGroup,
  dismissMacActionResult,
  effectiveSelection,
  runDelete,
  runMarkedTrash,
  undoAction,
  updateSelectionSummary,
};
