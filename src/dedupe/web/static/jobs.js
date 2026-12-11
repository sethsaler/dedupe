import { api } from "./api.js";
import { pendingMembers, setCropFilter } from "./crop.js";
import { loadGroups } from "./groups.js";
import { selectGroup } from "./members.js";
import { groupNeedsAttention } from "./model.js";
import { confirmModal } from "./modal.js";
import { collectScanSettings, startScan, switchTab } from "./scan.js";
import {
  applySettingsToForm,
  collapseScanPanel,
  expandScanPanel,
  scanGoalShortLabel,
} from "./settings.js";
import { state } from "./state.js";
import { refreshStatus } from "./status.js";
import { $, escapeHtml, toast } from "./util.js";

let jobs = [];
let lastCompletedScan = null;
let catalogRefresh = null;
let openingReview = false;
const changingMonitors = new Set();

function normalizedSettingValue(value) {
  if (Array.isArray(value)) return value.map((item) => String(item).trim());
  if (value === undefined) return null;
  return value;
}

function areJobSettingsDirty(savedSettings) {
  if (!savedSettings || typeof savedSettings !== "object") return false;
  const current = collectScanSettings();
  for (const [key, savedRaw] of Object.entries(savedSettings)) {
    if (key === "job_id" || key === "new_only" || key === "scan_id" || key === "retry") continue;
    const saved = normalizedSettingValue(savedRaw);
    const cur = normalizedSettingValue(current[key]);
    if (Array.isArray(saved) || Array.isArray(cur)) {
      const a = Array.isArray(saved) ? saved : [];
      const b = Array.isArray(cur) ? cur : [];
      if (a.length !== b.length || a.some((val, idx) => val !== b[idx])) return true;
    } else if (cur !== saved) {
      return true;
    }
  }
  return false;
}

function chosenJob() { return jobs.find((job) => job.id === $("cleanupJob").value); }

$("watchAfterScan").addEventListener("change", () => {
  $("watchName").hidden = !$("watchAfterScan").checked;
});

function syncJobButtons(busy = state.scanning || state.acting) {
  const job = chosenJob();
  busy ||= openingReview;
  $("quickWatch").hidden = Boolean(job);
  $("watchAfterScan").disabled = busy;
  $("btnSaveJob").disabled = busy;
  $("btnResumeJob").disabled = busy || !job?.last_scan_at;
  $("btnNewArrivals").disabled = busy || !job?.last_scan_at;
  $("btnMonitorJob").disabled = !job || changingMonitors.has(job.id)
    || (!job.monitor && (busy || !job.last_scan_at));
  $("btnMonitorJob").textContent = job?.monitor ? "Stop monitoring" : "Monitor folders";
  $("btnDeleteJob").disabled = busy || !job;
  for (const button of $("monitorJobsList").querySelectorAll('[data-action^="review-"]')) {
    button.disabled = busy;
  }
}

function renderMonitors() {
  const watched = jobs.filter((job) => job.monitor);
  const issues = watched.filter((job) => job.monitor_error).length;
  const pendingCrops = watched.reduce((sum, job) => sum + (job.pending_crop_count || 0), 0);
  const shortcut = $("btnMonitorStatus");
  shortcut.hidden = !watched.length;
  shortcut.textContent = `Monitoring ${watched.length} job${watched.length === 1 ? "" : "s"}`
    + (pendingCrops ? ` · ${pendingCrops} crop${pendingCrops === 1 ? "" : "s"} to review` : "")
    + (issues ? ` · ${issues} issue${issues === 1 ? "" : "s"}` : "");
  $("monitoredJobs").hidden = !watched.length;

  const list = $("monitorJobsList");
  const watchedIds = new Set(watched.map((job) => job.id));
  for (const row of Array.from(list.children)) {
    if (!watchedIds.has(row.dataset.jobId)) row.remove();
  }
  for (const job of watched) {
    let row = $(`monitor-row-${job.id}`);
    if (!row) {
      row = document.createElement("li");
      row.id = `monitor-row-${job.id}`;
      row.dataset.jobId = job.id;
      row.innerHTML = '<div><strong></strong><p class="thresh-hint"></p></div>'
        + '<div class="monitor-actions">'
        + '<button type="button" class="btn primary-soft" data-action="review-duplicates"></button>'
        + '<button type="button" class="btn primary-soft" data-action="review-crops"></button>'
        + '<button type="button" class="btn ghost" data-action="stop">Stop</button></div>';
      list.append(row);
    }
    row.querySelector("strong").textContent = job.name;
    let status = job.monitor_error;
    if (!status) {
      if (job.monitor_pending) status = "Check queued";
      else status = job.monitor_active ? "Watching folders" : "Waiting for folders";
    }
    if (job.monitor_last_scan_at) {
      status += ` · Last checked ${new Date(job.monitor_last_scan_at).toLocaleString()}`;
    }
    row.querySelector("p").textContent = status;
    const matches = row.querySelector('[data-action="review-duplicates"]');
    const duplicates = job.duplicate_count;
    matches.hidden = duplicates === 0;
    matches.disabled = state.scanning || state.acting || openingReview;
    matches.textContent = duplicates == null ? "Check matches"
      : `Review ${duplicates} duplicate group${duplicates === 1 ? "" : "s"}`;
    matches.setAttribute("aria-label", `${matches.textContent} for ${job.name}`);
    const review = row.querySelector('[data-action="review-crops"]');
    const count = job.pending_crop_count || 0;
    review.hidden = count === 0;
    review.disabled = state.scanning || state.acting || openingReview;
    review.textContent = `Review ${count} crop${count === 1 ? "" : "s"}`;
    review.setAttribute("aria-label", `${review.textContent} for ${job.name}`);
    const stop = row.querySelector('[data-action="stop"]');
    stop.setAttribute("aria-label", `Stop monitoring ${job.name}`);
    stop.disabled = changingMonitors.has(job.id);
  }
}

$("btnMonitorStatus").addEventListener("click", () => {
  expandScanPanel({ focusId: "monitorHeading" });
  $("monitorHeading").scrollIntoView({ block: "center" });
});

function updateJobHint() {
  const hint = $("jobHint");
  if (!hint) return;
  const job = chosenJob();
  if (!job) {
    hint.textContent = "Save folders and settings together. Each job keeps its own review progress.";
    return;
  }
  if (areJobSettingsDirty(job.settings)) {
    hint.textContent =
      `Unsaved changes for "${job.name}" — click Save job or Scan to overwrite (or choose "New cleanup" to keep it unchanged).`;
    return;
  }
  if (job.monitor) {
    if (job.monitor_error) {
      hint.textContent = `Monitoring issue for "${job.name}": ${job.monitor_error}`;
    } else if (job.monitor_pending) {
      hint.textContent = `Monitoring "${job.name}" — an automatic new-arrivals scan is waiting or running.`;
    } else {
      hint.textContent = `Monitoring "${job.name}" while Dedupe is open. New or changed media is checked for crops alongside the job’s saved checks.`;
    }
    return;
  }
  hint.textContent = job.last_scan_at
    ? `Last scanned ${new Date(job.last_scan_at).toLocaleString()}. Resume your review, check new arrivals, or monitor its folders.`
    : `Saved job "${job.name}" — run Scan to build its baseline and review progress.`;
}

function restoreSettings(settings) {
  applySettingsToForm(settings);
  updateJobHint();
}

async function refreshJobs(selected) {
  const data = await api("/api/jobs");
  selected ??= $("cleanupJob").value;
  jobs = data.jobs;
  $("cleanupJob").innerHTML = '<option value="">New cleanup</option>' + jobs.map((job) =>
    `<option value="${job.id}">${escapeHtml(job.name)}</option>`).join("");
  $("cleanupJob").value = jobs.some((job) => job.id === selected) ? selected : "";
  const job = chosenJob();
  state.selectedJobId = job?.id || null;
  syncJobButtons();
  updateJobHint();
  renderMonitors();
}

$("cleanupJob").addEventListener("change", () => {
  const job = chosenJob();
  state.selectedJobId = job?.id || null;
  $("cleanupJobName").value = job?.name || "";
  $("watchAfterScan").checked = false;
  $("watchName").hidden = true;
  if (job) restoreSettings(job.settings);
  else updateJobHint();
  syncJobButtons();
});

const onJobFormChange = (event) => {
  const id = event.target?.id;
  if (id === "cleanupJob" || id === "cleanupJobName") return;
  updateJobHint();
};
$("scanMain")?.addEventListener("input", onJobFormChange);
$("scanMain")?.addEventListener("change", onJobFormChange);

$("btnSaveJob").addEventListener("click", async () => {
  try {
    const settings = collectScanSettings();
    if (!settings.paths.length) throw new Error("Enter a cleanup folder first");
    const job = await api("/api/jobs", { method: "POST", body: JSON.stringify({
      id: state.selectedJobId, name: $("cleanupJobName").value, settings,
    }) });
    await refreshJobs(job.id);
    toast(`Saved ${job.name}`, "ok");
  } catch (error) { toast(error.message, "error"); }
});

async function openJobReview(job, { targetKind = null } = {}) {
  if (!job || openingReview || state.scanning || state.acting) return;
  openingReview = true;
  syncJobButtons();
  const resume = $("btnResumeJob");
  const originalLabel = resume.textContent;
  if (!targetKind) {
    resume.setAttribute("aria-busy", "true");
    resume.textContent = "Resuming…";
  }
  try {
    let status = targetKind ? await refreshStatus() : null;
    if (status?.scanning || status?.acting) throw new Error("Wait for the current work to finish.");
    if (status?.result_job_id !== job.id) {
      const resumed = await api("/api/review-session/resume", {
        method: "POST",
        body: JSON.stringify({ job_id: job.id }),
      });
      state.scanId = resumed.scan_id || state.scanId;
      status = await refreshStatus();
    }
    if (targetKind && (status.scanning || status.acting || status.result_job_id !== job.id)) {
      throw new Error("The active review changed. Open the review again.");
    }
    const settings = !targetKind && status?.scan_settings && Object.keys(status.scan_settings).length
      ? status.scan_settings
      : job.settings;
    if (!targetKind) {
      applySettingsToForm(settings);
      updateJobHint();
    }
    collapseScanPanel(
      (settings?.paths || job.settings?.paths || []).join(", "),
      scanGoalShortLabel(settings),
    );
    if (state.allGroups.length > 0 || status?.summary?.group_count > 0) {
      $("emptyState").hidden = true;
      $("results").hidden = false;
      if (targetKind) {
        if (state.loadedGroupsVersion !== status.groups_version) await loadGroups();
        $("btnClearFilters").click();
        if (state.scanId !== status.scan_id || state.scanning) {
          throw new Error("A new scan started while opening the review.");
        }
        if (targetKind === "duplicates") {
          const kind = ["exact", "similar"].find((k) => state.allGroups.some((g) => g.kind === k));
          if (!kind) return toast(`No duplicate groups remain in ${job.name}.`);
          await switchTab(kind);
          document.querySelector(`.tab[data-kind="${kind}"]`).focus();
          return;
        }
        await switchTab("crop");
        const target = state.groups.find((group) => pendingMembers(group).length);
        if (target && (target.id !== state.currentId || $("members").dataset.cropGroup !== target.id)) {
          await selectGroup(target.id, { silent: true });
        }
        if (state.scanId !== status.scan_id || state.scanning) {
          throw new Error("A new scan started while opening the crop suggestions.");
        }
        setCropFilter("pending");
        document.querySelector('.tab[data-kind="crop"]').focus();
        if (!target) toast(`No crops are waiting for review in ${job.name}.`);
      } else if (state.groups.length === 0 && state.allGroups.length > 0) {
        await switchTab("all");
      }
    } else if (targetKind) {
      toast(`No results remain in ${job.name}.`);
    }
  } catch (error) {
    toast(error.message, "error");
  } finally {
    openingReview = false;
    resume.removeAttribute("aria-busy");
    resume.textContent = originalLabel;
    syncJobButtons();
  }
}

$("btnResumeJob").addEventListener("click", () => openJobReview(chosenJob()));

$("btnNewArrivals").addEventListener("click", async () => {
  const job = chosenJob();
  if (!job) return;
  const hasOpenUnfinished = state.allGroups.some(groupNeedsAttention);
  const hasUnloadedSaved = Boolean(job.last_scan_at && state.lastScanSettings?.job_id !== job.id);
  if (hasOpenUnfinished || hasUnloadedSaved) {
    const ok = await confirmModal({
      title: `Check new arrivals for ${job.name}?`,
      body: "<p>Checking new arrivals scans only for new or changed files against the job's baseline. If 0 new files are found, the saved review snapshot for this job is cleared — resume your review first if you still have unfinished items.</p>",
      confirmLabel: "Check new arrivals",
    });
    if (!ok) return;
  }
  startScan({ ...job.settings, job_id: job.id, new_only: true });
});

async function setMonitor(job, enabled) {
  if (!job || changingMonitors.has(job.id)) return;
  changingMonitors.add(job.id);
  syncJobButtons();
  renderMonitors();
  try {
    const updated = await api("/api/jobs/monitor", {
      method: "POST",
      body: JSON.stringify({ id: job.id, enabled }),
    });
    await refreshJobs();
    toast(enabled
      ? `Monitoring ${updated.name} while Dedupe is open`
      : `Stopped monitoring ${updated.name}`, "ok");
  } catch (error) { toast(error.message, "error"); }
  finally {
    changingMonitors.delete(job.id);
    syncJobButtons();
    renderMonitors();
  }
}

$("btnMonitorJob").addEventListener("click", () => {
  const job = chosenJob();
  if (job) setMonitor(job, !job.monitor);
});

$("monitorJobsList").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  const job = jobs.find((job) => job.id === button.closest("li").dataset.jobId);
  if (button.dataset.action === "review-crops") openJobReview(job, { targetKind: "crop" });
  else if (button.dataset.action === "review-duplicates") openJobReview(job, { targetKind: "duplicates" });
  else if (button.dataset.action === "stop") setMonitor(job, false);
});

$("btnDeleteJob").addEventListener("click", async () => {
  const job = chosenJob();
  if (!job) return;
  const ok = await confirmModal({ title: `Delete ${job.name}?`,
    body: "<p>This removes the saved job and its review progress. Your media files stay where they are.</p>",
    confirmLabel: "Delete job" });
  if (!ok) return;
  try {
    await api("/api/jobs/delete", { method: "POST", body: JSON.stringify({ id: job.id }) });
    await refreshJobs("");
    $("cleanupJobName").value = "";
  } catch (error) { toast(error.message, "error"); }
});

function refreshJobCatalog() {
  if (!catalogRefresh) {
    catalogRefresh = refreshJobs()
      .catch((error) => toast(error.message, "error"))
      .finally(() => { catalogRefresh = null; });
  }
}

refreshJobCatalog();

window.addEventListener("dedupe:work-state", (event) => {
  const { busy, scanId, done, monitors } = event.detail;
  let changed = false;
  let knownMonitorCount = 0;
  for (const job of jobs) {
    const runtime = monitors?.[job.id];
    if (runtime) knownMonitorCount++;
    const fields = {
      monitor: Boolean(runtime),
      monitor_active: Boolean(runtime?.active),
      monitor_pending: Boolean(runtime?.pending),
      monitor_error: runtime?.error || null,
      monitor_last_scan_at: runtime?.last_scan_at || null,
      pending_crop_count: runtime?.pending_crop_count || 0,
      duplicate_count: runtime?.duplicate_count ?? null,
    };
    for (const [key, value] of Object.entries(fields)) {
      if (job[key] === value) continue;
      job[key] = value;
      changed = true;
    }
  }
  if (changed) {
    updateJobHint();
    renderMonitors();
  }
  syncJobButtons(busy);
  const completed = !busy && done && scanId !== lastCompletedScan;
  if (completed) lastCompletedScan = scanId;
  // Another window can enable a job created since this page loaded.
  if (completed || Object.keys(monitors || {}).length > knownMonitorCount) refreshJobCatalog();
});
