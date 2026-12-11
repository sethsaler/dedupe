// Status polling + SSE stream, scan progress, session banner, diagnostics.

import { api } from "./api.js";
import { undoAction, updateSelectionSummary } from "./actions.js";
import { addStreamedGroup, loadGroups, markEmptyTabs } from "./groups.js";
import {
  applyCapabilities,
  expandScanPanel,
  scanGoalShortLabel,
  syncCollapseButtonVisibility,
  updateWorkersUI,
  workersEl,
} from "./settings.js";
import { NATIVE_SHELL, state } from "./state.js";
import { syncRangeInput } from "./theme.js";
import { $, announceToast, basename, escapeHtml, formatDuration, toast } from "./util.js";

// —— Per-folder parallel scan streams ——
function renderStreams(streams, scanning) {
  const panel = $("streamProgress");
  if (!panel) return;
  if (!streams.length) {
    panel.hidden = true;
    panel.innerHTML = "";
    return;
  }
  panel.hidden = false;
  panel.innerHTML = streams
    .map((stream) => {
      const root = stream.root || "";
      const name = root.split("/").filter(Boolean).pop() || root;
      const total = stream.files_found || 0;
      const done = stream.files_processed || 0;
      let pct = total ? Math.min(100, Math.round((done / total) * 100)) : (stream.done ? 100 : 8);
      if (stream.done) pct = 100;
      const groups = stream.groups_found || 0;
      const state = stream.done ? "done" : (scanning ? "active" : "idle");
      const phase = stream.done ? "done" : (stream.phase || "");
      const detail = [phase, groups ? `${groups} group${groups === 1 ? "" : "s"}` : ""]
        .filter(Boolean)
        .join(" · ");
      return `
        <div class="stream-row ${state}" title="${escapeHtml(root)}">
          <div class="stream-head">
            <span class="stream-name">${escapeHtml(name)}</span>
            <span class="stream-detail">${escapeHtml(detail)}</span>
          </div>
          <progress class="stream-bar" max="100"${total > 0 || stream.done ? ` value="${Math.max(pct, 4)}"` : ""} aria-label="${escapeHtml(name)} scan progress"></progress>
        </div>`;
    })
    .join("");
}

// —— Status / groups ——
function summarizeDiagnostics(summary) {
  const diagnostics = summary?.diagnostics;
  const stages = Object.entries(diagnostics?.stages || {});
  const failed = stages.reduce((total, [, stage]) => total + (stage.failed || 0), 0);
  const warnings = [...(summary?.errors || [])];
  for (const [name, stage] of stages) {
    for (const warning of stage.warnings || []) {
      warnings.push(`${name.replaceAll("_", " ")}: ${warning}`);
    }
  }
  return { diagnostics, stages, failed, warnings };
}

function issueBadgeText(failed, warningCount) {
  const parts = [];
  if (failed > 0) parts.push(`${failed} failed`);
  if (warningCount > 0) parts.push(`${warningCount} warning${warningCount === 1 ? "" : "s"}`);
  return parts.join(" · ");
}

function renderDiagnostics(summary) {
  const { diagnostics, stages, failed, warnings } = summarizeDiagnostics(summary);
  const panel = $("scanQuality");
  const retryBtn = $("btnRetryAnalysis");
  const badge = $("scanQualityBadge");
  if (!diagnostics || !stages.length) {
    panel.hidden = true;
    panel.open = false;
    delete panel.dataset.autoOpened;
    if (badge) badge.hidden = true;
    if (retryBtn) retryBtn.hidden = true;
    return;
  }
  panel.hidden = false;
  const incomplete = failed > 0 || warnings.length > 0;
  const issueText = issueBadgeText(failed, warnings.length);
  if (badge) {
    badge.hidden = !incomplete;
    badge.textContent = issueText;
  }
  if (retryBtn) retryBtn.hidden = !incomplete;
  if (incomplete) {
    if (!panel.dataset.autoOpened) {
      panel.open = true;
      panel.dataset.autoOpened = "1";
    }
  } else {
    delete panel.dataset.autoOpened;
  }
  $("scanQualitySummary").textContent = [
    formatDuration(diagnostics.total_duration_seconds),
    `${diagnostics.cache_hits || 0} cache hits`,
    diagnostics.first_duplicate_seconds != null
      ? `first duplicate ${formatDuration(diagnostics.first_duplicate_seconds)}`
      : "",
    issueText,
  ].filter(Boolean).map((part) => `· ${part}`).join(" ");
  $("scanQualityGrid").innerHTML = stages.map(([name, stage]) => {
    // Stage warnings are capped server-side; say so instead of implying the
    // shown list is complete.
    const capped = (stage.failed || 0) > (stage.warnings || []).length;
    return `
    <div class="quality-stage">
      <strong>${escapeHtml(name.replaceAll("_", " "))}</strong><span>${formatDuration(stage.duration_seconds)}</span>
      <small>${stage.attempted || 0} attempted · ${stage.succeeded || 0} succeeded · ${stage.failed || 0} failed · ${stage.skipped || 0} skipped ${escapeHtml(stage.unit || "files")}${capped ? " · first warnings shown" : ""}</small>
    </div>`;
  }).join("");
  const shown = warnings.slice(0, 20);
  const errorsTotal = Number(summary.errors_total) || (summary.errors || []).length;
  const hiddenErrors = Math.max(0, errorsTotal - (summary.errors || []).length);
  const hiddenWarnings = Math.max(0, warnings.length - shown.length);
  const hiddenNote = hiddenErrors + hiddenWarnings > 0
    ? `<li class="muted">+ ${hiddenErrors + hiddenWarnings} more warning${hiddenErrors + hiddenWarnings === 1 ? "" : "s"} not shown</li>`
    : "";
  $("scanQualityWarnings").innerHTML =
    shown.map((warning) => `<li>${escapeHtml(warning)}</li>`).join("") + hiddenNote;
  $("scanQualityWarning").hidden = !incomplete;
  $("scanQualityWarning").textContent = incomplete
    ? `Analysis is incomplete: ${failed ? `${failed} item${failed === 1 ? "" : "s"} failed` : "scan warnings were reported"}. Review warnings before acting.`
    : "";
}

function prunedReasonSummary(metadata) {
  const reasons = metadata.pruned_reasons || {};
  const labels = metadata.pruned_reason_labels || {};
  return Object.entries(reasons)
    .map(([reason, count]) => `${count} ${labels[reason] || reason}`)
    .join(" · ");
}

function renderPrunedDetail(metadata) {
  const panel = $("sessionPruned");
  const samples = metadata?.pruned_samples || [];
  const total = Number(metadata?.pruned_files) || 0;
  panel.hidden = !total;
  if (!total) {
    $("sessionPrunedList").innerHTML = "";
    $("sessionPrunedMore").hidden = true;
    return;
  }
  const summary = prunedReasonSummary(metadata);
  $("sessionPrunedSummary").textContent = summary
    ? `What was dropped? (${summary})`
    : "What was dropped?";
  $("sessionPrunedList").innerHTML = samples
    .map(
      (sample) =>
        `<li><span class="pruned-path" title="${escapeHtml(sample.path)}">${escapeHtml(basename(sample.path))}</span><span class="muted small">${escapeHtml(sample.detail || sample.reason)}</span></li>`,
    )
    .join("");
  const hidden = total - samples.length;
  $("sessionPrunedMore").hidden = hidden <= 0;
  $("sessionPrunedMore").textContent = hidden > 0
    ? `…and ${hidden} more file${hidden === 1 ? "" : "s"} not listed.`
    : "";
}

// Identity of the banner the user dismissed; a changed session re-shows it.
function sessionBannerKey(metadata) {
  if (!metadata) return "";
  return [
    metadata.available,
    metadata.corrupt,
    metadata.saved_at,
    metadata.pruned_files,
    metadata.error,
  ].join("|");
}

function renderSession(metadata, resumed = false) {
  state.reviewSession = metadata || null;
  const available = !!metadata?.available;
  const corrupt = !!metadata?.corrupt;
  const dismissible = sessionBannerKey(metadata) === state.dismissedSessionKey
    && state.dismissedSessionKey !== "";
  $("sessionStatus").hidden = (!available && !corrupt) || dismissible;
  if (dismissible) return;
  const savedTitle = $("macSavedReviewTitle");
  const showSaved = Boolean(savedTitle && available && metadata.peeked && !corrupt);
  if (savedTitle) {
    savedTitle.hidden = $("macSavedReviewIcon").hidden = !showSaved;
    $("sessionFlag").hidden = showSaved;
  }
  $("sessionStatus").classList.toggle("warn", corrupt);
  if (!available && !corrupt) return;
  if (corrupt) {
    $("sessionFlag").textContent = "!";
    $("sessionStatusText").textContent =
      `The saved review could not be read (${metadata.error || "unreadable file"}). Scan again, or discard it to start clean.`;
    $("btnDiscardSession").textContent = "Discard unreadable review";
    $("btnResumeSession").hidden = true;
    renderPrunedDetail(null);
    return;
  }
  $("sessionFlag").textContent = "✔";
  $("btnDiscardSession").textContent = "Discard saved review";
  // The offer stands until the user takes it (or discards): a peeked session
  // has not been revalidated or installed, so keep the resume action visible.
  $("btnResumeSession").hidden = !metadata.peeked;
  const when = metadata.saved_at ? new Date(metadata.saved_at).toLocaleString() : "an earlier session";
  const pruned = metadata.pruned_files ? ` · ${metadata.pruned_files} stale file${metadata.pruned_files === 1 ? "" : "s"} pruned` : "";
  const savedText = $("sessionStatusText");
  const description = `${resumed ? "Resumed" : "Saved"} review from ${when}${pruned}`;
  savedText.textContent = description;
  if (showSaved) {
    const roots = metadata.roots || [];
    const place = roots.length > 1 ? `${roots.length} folders` : basename(roots[0] || "");
    const count = metadata.group_count || 0;
    savedText.textContent = [place, `${count} ${count === 1 ? "group" : "groups"} remaining`]
      .filter(Boolean).join(" · ");
    savedText.title = description;
  } else {
    savedText.removeAttribute("title");
  }
  renderPrunedDetail(metadata);
}

$("btnDismissSession").addEventListener("click", () => {
  state.dismissedSessionKey = sessionBannerKey(state.reviewSession);
  $("sessionStatus").hidden = true;
});

let statusSeq = 0;
let lastNativeBusy = null;

function notifyNativeBusyState(busy) {
  const normalized = Boolean(busy);
  if (normalized === lastNativeBusy) return;
  lastNativeBusy = normalized;
  try {
    window.webkit?.messageHandlers?.busyState?.postMessage({ busy: normalized });
  } catch {
    /* ignore when not running inside WKWebView */
  }
}

export function renderMacScanProgress({ paths = [], phase, total = 0, done = 0, percent, details = [] }) {
  const title = $("macScanProgressTitle");
  if (!title) return false;
  const folder = paths.length === 1 ? basename(paths[0].replace(/[\\/]+$/, "")) || paths[0] : "";
  title.textContent = folder ? `Scanning ${folder}` : paths.length > 1 ? `Scanning ${paths.length} locations` : "Scanning…";
  $("macScanProgressPhase").textContent = phase || "Comparing photos and videos…";
  $("progressMsg").textContent = total > 0
    ? `${done.toLocaleString()} of ${total.toLocaleString()} files checked`
    : "Checking for files…";
  $("macScanProgressPercent").textContent = percent == null ? "" : `${percent}%`;
  const detail = $("macScanProgressDetail");
  detail.textContent = details.filter(Boolean).join(" · ");
  detail.hidden = !detail.textContent;
  return true;
}

async function refreshStatus(payload = null, { handleGroups = true } = {}) {
  // With no payload this is the polling path; SSE status events pass theirs
  // in and stream groups separately (group/reset events) instead of refetching.
  const seq = ++statusSeq;
  const s = payload || (await api("/api/status"));
  if (!payload && seq !== statusSeq) return s;
  const statusEl = $("scanStatus");
  const wrap = $("progressWrap");
  const bar = $("progressBar");
  const msg = $("progressMsg");
  const top = $("topStats");
  const completedPendingStart =
    state.pendingScanStart
    && !s.scanning
    && Boolean(s.progress?.done)
    && Boolean(s.scan_id)
    && s.scan_id !== state.pendingScanPriorId;
  const scanCompleted = (state.scanning || completedPendingStart) && !s.scanning && s.progress?.done;
  if (completedPendingStart) state.pendingScanStart = false;
  if (s.scan_id) {
    if (!s.scanning && s.progress?.done) {
      state.completedScanId = s.scan_id;
    } else if (s.scanning && state.completedScanId === s.scan_id) {
      state.completedScanId = null;
    }
  }

  // A new scan ends in-app undo for files trashed from the earlier review;
  // say so once instead of letting the restore control silently vanish.
  if (s.scanning && !state.trashUndoClearedNotified && (s.trash_undo_cleared || 0) > 0) {
    state.trashUndoClearedNotified = true;
    const count = s.trash_undo_cleared;
    toast(
      `${count} file${count === 1 ? "" : "s"} trashed earlier can still be restored from the Trash — the new scan ends in-app undo for ${count === 1 ? "it" : "them"}`,
    );
  }
  if (!s.scanning && !(s.trash_undo_cleared > 0)) state.trashUndoClearedNotified = false;

  state.scanning = !!s.scanning;
  state.acting = !!s.acting;
  notifyNativeBusyState(state.scanning || state.acting);
  // The folded scan bar shows the full progress bar and per-folder streams
  // only while a scan runs; afterwards the one-line summary is enough.
  $("scanPanel").classList.toggle("scanning", state.scanning);
  state.scanId = s.scan_id || state.scanId;
  $("btnHistory").textContent = s.recovered_actions ? `History · ${s.recovered_actions} recovered` : "History";
  if (s.scan_settings?.paths?.length) state.lastScanSettings = s.scan_settings;
  $("btnRetryAnalysis").disabled = state.scanning || state.acting || !state.lastScanSettings;
  window.dispatchEvent(new CustomEvent("dedupe:work-state", { detail: {
    busy: state.scanning || state.acting,
    scanId: state.scanId,
    done: s.progress?.done,
    monitors: s.monitors || {},
  } }));
  renderSession(s.review_session, s.progress?.message === "Resumed saved review");
  if (state.scanning || state.acting) {
    document.querySelectorAll("#actionBar button, #actionBar input").forEach((element) => {
      element.disabled = true;
    });
  } else {
    updateSelectionSummary();
  }

  // Gate dependency-bound scan options (OpenCV/Photon/ffmpeg) once known.
  if (s.capabilities && JSON.stringify(s.capabilities) !== JSON.stringify(state.capabilities)) {
    state.capabilities = s.capabilities;
    applyCapabilities(s.capabilities);
  }

  // A durable keep-decisions write failure must not pass silently: surface it
  // once per distinct error instead of swallowing it server-side.
  if (s.keep_decisions_error && s.keep_decisions_error !== state.keepDecisionsError) {
    toast(
      `Could not remember Keep decisions (${s.keep_decisions_error}) — these files may resurface in future scans`,
      "error",
    );
  }
  state.keepDecisionsError = s.keep_decisions_error || null;

  if (s.decision_log_error && s.decision_log_error !== state.decisionLogError) {
    toast(
      `Review decisions are not being logged (${s.decision_log_error}) — decisions still apply`,
      "error",
    );
  }
  state.decisionLogError = s.decision_log_error || null;

  // Configure workers slider from server CPU info (once)
  if (s.system) {
    const cpu = Number(s.system.cpu_count) || 0;
    const auto = Number(s.system.auto_workers) || 0;
    const maxW = Number(s.system.max_workers) || Math.max(cpu, 16);
    if (cpu && cpu !== state.cpuCount) {
      state.cpuCount = cpu;
      state.autoWorkers = auto;
      workersEl.max = String(Math.max(8, Math.min(32, maxW)));
      updateWorkersUI();
      syncRangeInput(workersEl);
    }
  }

  if (s.scanning) {
    wrap.hidden = false;
    statusEl.textContent = "Scanning…";
    statusEl.classList.remove("error");
    $("btnScan").disabled = true;
    $("btnCancelScan").hidden = false;
    $("btnCancelScanProgress").hidden = false;
    $("btnScan").querySelector(".btn-label").textContent = "Scanning…";
    const p = s.progress || {};
    const total = p.files_found || 0;
    const done = p.files_processed || 0;
    const groupsSoFar = p.groups_found || 0;
    const newOnly = Boolean(s.scan_settings?.new_only || state.lastScanSettings?.new_only);
    if (p.done) {
      bar.value = 100;
    } else if (total > 0) {
      bar.value = Math.max(2, Math.min(99, Math.round((done / total) * 100)));
    } else {
      bar.removeAttribute("value");
    }
    const rawMsg = p.message || p.phase || "";
    const baseMsg = newOnly
      ? (rawMsg && p.phase !== "starting"
        ? `Checking new arrivals against baseline… (${rawMsg})`
        : "Checking new arrivals against baseline…")
      : rawMsg;
    const elapsedText = Number(p.elapsed_seconds) >= 1
      ? `${formatDuration(p.elapsed_seconds)} elapsed`
      : "";
    const details = [
      groupsSoFar > 0
        ? `${groupsSoFar} group${groupsSoFar === 1 ? "" : "s"} so far`
        : "",
      elapsedText,
      p.eta_seconds > 0 ? `about ${formatDuration(p.eta_seconds)} left` : "",
    ];
    if (!renderMacScanProgress({
      paths: s.scan_settings?.paths || state.lastScanSettings?.paths,
      phase: baseMsg,
      total,
      done,
      percent: bar.hasAttribute("value") ? bar.value : undefined,
      details,
    })) {
      msg.textContent = [total > 0 ? `${done}/${total}` : "", baseMsg, ...details].filter(Boolean).join(" · ");
    }
  } else {
    $("btnScan").disabled = false;
    $("btnCancelScan").hidden = true;
    $("btnCancelScan").disabled = false;
    $("btnCancelScan").textContent = "Cancel";
    $("btnCancelScanProgress").hidden = true;
    $("btnCancelScanProgress").disabled = false;
    $("btnCancelScanProgress").textContent = $("btnCancelScanProgress").dataset.idleLabel;
    $("btnScan").querySelector(".btn-label").textContent = $("btnScan").dataset.idleLabel;
    if ($("macScanProgressTitle") && !state.pendingScanStart) wrap.hidden = true;
    if (s.progress?.done) {
      bar.value = 100;
      msg.textContent = s.progress.message || "Done";
      statusEl.textContent = s.error ? `Error` : "Ready";
      if (s.error) statusEl.classList.add("error");
      else statusEl.classList.remove("error");
    }
  }

  renderStreams(s.streams || [], !!s.scanning);

  if (s.summary) {
    renderDiagnostics(s.summary);
    const { failed, warnings } = summarizeDiagnostics(s.summary);
    const issueLabel = issueBadgeText(failed, warnings.length);
    const scanningNote = s.scanning ? " · live" : "";
    const reviewCount = s.summary.group_count;
    // One compact chip: the per-category counts live on the tabs below.
    top.innerHTML = `
      <span class="stat-chip"><span class="dot"></span><strong>${reviewCount}</strong> groups${scanningNote}<span class="stat-sep" aria-hidden="true">·</span><span class="reclaim-dot dot"></span><strong>${s.summary.reclaimable_human}</strong> reclaimable</span>
      ${issueLabel ? `<span class="stat-chip muted-chip">${escapeHtml(issueLabel)}</span>` : ""}
    `;
    // Show results as soon as we have a result shell (even 0 groups) while scanning,
    // or whenever summary is present after scan.
    if (s.scanning || s.summary.group_count > 0) {
      $("emptyState").hidden = true;
      $("results").hidden = false;
      // Actions only when scan finished (groups still changing mid-scan)
      $("actionBar").hidden = !!s.scanning;
    }
    $("countAll").textContent = s.summary.group_count;
    $("countExact").textContent = s.summary.exact_groups;
    $("countSimilar").textContent = s.summary.similar_groups;
    if ($("countSets")) $("countSets").textContent = s.summary.sets_groups || 0;
    $("countLowResolution").textContent = s.summary.low_resolution_files || 0;
    $("countRandomReview").textContent = s.summary.random_review_files || 0;
    $("countNoHumans").textContent = s.summary.no_human_files || 0;
    $("countFaces").textContent = s.summary.faces_files || 0;
    $("countCrop").textContent = s.summary.crop_files || 0;
    // All-Files groups hold every scanned file; file_count is the same number.
    $("countAllFiles").textContent = s.summary.file_count || 0;
    markEmptyTabs();
  } else {
    $("scanQuality").hidden = true;
    $("scanQuality").open = false;
    delete $("scanQuality").dataset.autoOpened;
    if ($("scanQualityBadge")) $("scanQualityBadge").hidden = true;
    if ($("btnRetryAnalysis")) $("btnRetryAnalysis").hidden = true;
    top.innerHTML = s.error
      ? `<span class="stat-chip muted-chip">Error: ${escapeHtml(s.error)}</span>`
      : `<span class="stat-chip muted-chip">No scan yet</span>`;
    if (!s.scanning) {
      $("emptyState").hidden = false;
      $("results").hidden = true;
      $("actionBar").hidden = true;
    }
  }

  // Stream groups while scanning whenever the server version advances;
  // also load once when scan finishes. (SSE clients skip this — group and
  // reset events carry the changes.)
  const version = Number(s.groups_version);
  const versionChanged =
    Number.isFinite(version) && version !== state.groupsVersion;
  if (versionChanged) state.groupsVersion = version;
  const needsFinalLoad =
    !s.scanning
    && Boolean(s.progress?.done)
    && (scanCompleted || !Number.isFinite(version) || state.loadedGroupsVersion !== version);
  if (handleGroups && !(NATIVE_SHELL && s.scanning) && s.has_result && (versionChanged || needsFinalLoad)) {
    await loadGroups({ preserveSelection: s.scanning });
  }
  syncCollapseButtonVisibility();
  if (s.scanning || s.summary?.group_count > 0 || !$("results").hidden) {
    if (scanCompleted || !$("scanCollapsePaths").textContent) {
      const paths = (s.scan_settings?.paths || s.review_session?.roots || []).join(", ");
      if (paths) $("scanCollapsePaths").textContent = paths;
    }
    if ((scanCompleted || $("scanCollapseGoal").hidden) && s.scan_settings) {
      $("scanCollapseGoal").textContent = scanGoalShortLabel(s.scan_settings);
      $("scanCollapseGoal").hidden = false;
    }
  }
  if (!s.scanning && state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  if (scanCompleted) {
    if (s.error) toast(s.error, "error");
    else if (NATIVE_SHELL && s.progress.phase === "done" && s.has_result) {
      // Counts are already visible beside the results. Keep the actions clear.
      announceToast(s.progress.message || "Scan complete");
    } else toast(s.progress.message || "Scan complete", "ok");
    if ((s.error || s.progress?.phase === "cancelled" || s.progress?.phase === "error") && !s?.summary?.group_count) {
      expandScanPanel();
    }
  }
  // A resumed session whose files all pruned away loads as a baffling empty
  // review; explain it once and point at a fresh scan.
  if (
    !state.emptyResumeNotified
    && !s.scanning
    && s.review_session?.available
    && s.summary
    && Number(s.summary.group_count) === 0
    && s.progress?.message === "Resumed saved review"
  ) {
    state.emptyResumeNotified = true;
    toast(
      "The saved review's files all changed or moved — nothing is left to review. Scan again for a fresh look.",
    );
  }
  return s;
}

// —— Server-sent events (with a 350 ms polling fallback) ——
function startStatusPolling() {
  if (state.pollTimer) return;
  state.pollFailures = 0;
  state.pollTimer = setInterval(async () => {
    try {
      await refreshStatus();
      state.pollFailures = 0;
    } catch {
      state.pollFailures += 1;
      if (state.pollFailures >= 5) {
        // The server is gone; polling on just looks like a hung scan.
        stopStatusPolling();
        toast(
          "Lost connection to the Dedupe server — restart it and reload this page.",
          "error",
          { duration: 3600000 },
        );
      }
    }
  }, 350);
}

function stopStatusPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

function openEventStream() {
  if (typeof EventSource !== "function") return; // polling covers old browsers
  const source = new EventSource(NATIVE_SHELL ? "/api/events?groups=0" : "/api/events");
  state.eventSource = source;
  source.onopen = () => {
    state.eventFailures = 0;
    // The stream is healthy again; the fallback can stand down.
    state.pollFailures = 0;
    stopStatusPolling();
  };
  source.addEventListener("status", (event) => {
    state.eventFailures = 0;
    stopStatusPolling();
    let s;
    try {
      s = JSON.parse(event.data);
    } catch {
      return;
    }
    refreshStatus(s, { handleGroups: false })
      .catch((e) => toast(e.message || String(e), "error"));
  });
  source.addEventListener("group", (event) => {
    try {
      addStreamedGroup(JSON.parse(event.data));
    } catch {
      /* malformed event; the next reset resyncs */
    }
  });
  source.addEventListener("reset", (event) => {
    let resetPayload = null;
    try {
      resetPayload = JSON.parse(event.data || "{}");
    } catch {
      resetPayload = null;
    }
    if (resetPayload?.scan_id) {
      state.scanId = resetPayload.scan_id;
    }
    if (resetPayload?.scanning) {
      state.groupsVersion = -1;
      state.loadedGroupsVersion = -1;
      return;
    }
    const resetVersion = Number(resetPayload?.groups_version);
    state.groupsVersion = Number.isFinite(resetVersion) ? resetVersion : -1;
    loadGroups().catch((e) => toast(e.message || String(e), "error"));
  });
  source.onerror = () => {
    // EventSource retries on its own; poll as a fallback so progress keeps
    // moving (and the dead-server toast still fires) while it is down.
    state.eventFailures += 1;
    if (state.eventFailures >= 3) startStatusPolling();
  };
}

export { refreshStatus, renderSession, startStatusPolling, openEventStream };
