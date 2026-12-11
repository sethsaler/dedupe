// Mac window navigation around the shared scan and review controls.

import { dismissMacActionResult, runMarkedTrash } from "./actions.js";
import { switchTab } from "./scan.js";
import { expandScanPanel, setMacScanOptions } from "./settings.js";
import { state } from "./state.js";
import { $, basename, formatBytes, hideOverlay, isOverlayOpen, showOverlay, toast } from "./util.js";

const DUPLICATE_TABS = new Set(["all", "exact", "similar"]);
const QUARANTINE_TABS = new Set(["low_resolution", "random_review"]);

function initMacShell() {
  const scanPanel = $("scanPanel");
  const results = $("results");
  const actionResult = $("macActionResult");
  const tools = $("macToolsPopover");
  const moreTools = $("macMoreTools");
  const actionButton = $("macMoveToTrash");
  const toolButtons = tools.querySelectorAll("[data-mac-kind]");
  let selection;
  let reviewScanId = state.scanId;

  function syncView() {
    let view = "setup";
    if (state.scanning || state.pendingScanStart) {
      view = "progress";
    } else if (scanPanel.classList.contains("collapsed") && !results.hidden) {
      view = "review";
    }
    document.body.dataset.macView = view;
    document.querySelector(".skip-link").href = `#${{
      setup: "scanPanel", progress: "scanPanel", review: "main",
    }[view]}`;
  }

  function syncToolbar() {
    const roots = state.lastScanSettings?.paths || state.reviewSession?.roots || [];
    const source = $("macReviewSource");
    const names = roots.map((path) => basename(path.replace(/\/+$/, "")) || path);
    source.textContent = names.length > 1 ? `${names[0]} + ${names.length - 1}` : names[0] || "Review";
    source.title = roots.join("\n");
    const count = Number($("countExact").textContent) + Number($("countSimilar").textContent);
    $("macReviewGroups").textContent = count ? `· ${count} ${count === 1 ? "group" : "groups"}` : "";
    $("macScanDetails").hidden = $("scanQuality").hidden;
    $("macAllExact").hidden = Number($("countExact").textContent) === 0;
    $("macAllExact").disabled = $("btnTrashAllExact").disabled;
    for (const button of toolButtons) {
      button.setAttribute("aria-pressed", String(button.dataset.macKind === state.kind));
    }
  }

  function syncSelection() {
    const duplicates = DUPLICATE_TABS.has(state.kind);
    const quarantine = QUARANTINE_TABS.has(state.kind);
    const summary = selection?.[duplicates ? "duplicates" : "review"];
    const count = summary?.count || 0;
    const busy = state.scanning || state.acting || state.actionBusy;
    $("macMarkedCount").textContent = count
      ? `${count} marked for ${quarantine ? "Quarantine" : "Trash"}`
      : "No files marked";
    const breakdown = duplicates && [
      summary?.exact && `${summary.exact} exact`,
      summary?.similar && `${summary.similar} similar`,
    ].filter(Boolean).join(" + ");
    $("macMarkedSize").textContent = count
      ? [breakdown, formatBytes(summary.bytes)].filter(Boolean).join(" · ") : "";
    actionButton.textContent = quarantine ? "Preview Quarantine…"
      : count ? `Move ${count} to Trash` : "Move to Trash";
    actionButton.classList.toggle("mac-primary", quarantine);
    actionButton.classList.toggle("mac-trash-button", duplicates);
    actionButton.disabled = busy || !count;
    actionButton.hidden = $("macActionSummary").hidden = !(duplicates || quarantine)
      || (!count && !actionResult.hidden);
    $("macActionUndo").disabled = busy;
  }

  function openSetup({ options = false, focusId = "btnPickFolder" } = {}) {
    dismissMacActionResult();
    expandScanPanel();
    syncView();
    if (options) setMacScanOptions(true);
    $(focusId)?.focus();
  }

  $("macNewScan").addEventListener("click", () => openSetup());
  $("btnCollapseScan").addEventListener("click", () => {
    syncView();
    if (document.body.dataset.macView === "review") $("macNewScan").focus();
  });
  actionButton.addEventListener("click", () => {
    if (QUARANTINE_TABS.has(state.kind)) $("btnTrashReview").click();
    else runMarkedTrash();
  });
  function closeTools() {
    hideOverlay(tools);
    moreTools.setAttribute("aria-expanded", "false");
  }
  if (typeof tools.showPopover === "function") {
    tools.addEventListener("toggle", () => {
      moreTools.setAttribute("aria-expanded", String(isOverlayOpen(tools)));
    });
  } else {
    moreTools.addEventListener("click", () => {
      if (isOverlayOpen(tools)) closeTools();
      else {
        showOverlay(tools);
        moreTools.setAttribute("aria-expanded", "true");
      }
    });
    document.addEventListener("click", (event) => {
      if (isOverlayOpen(tools) && !tools.contains(event.target) && !moreTools.contains(event.target)) {
        closeTools();
      }
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !isOverlayOpen(tools)) return;
      event.preventDefault();
      closeTools();
      moreTools.focus();
    }, { capture: true });
  }
  tools.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button || button.id === "macTheme") return;
    closeTools();
    moreTools.focus();
    if (button.dataset.macKind) {
      switchTab(button.dataset.macKind).catch((error) => toast(error.message, "error"));
    }
  }, { capture: true });
  $("macMonitoring").addEventListener("click", () => {
    openSetup({ focusId: "monitorHeading" });
    $("monitorHeading").scrollIntoView({ block: "center" });
  });
  $("macMonitor").addEventListener("click", () => {
    openSetup({
      options: true,
      focusId: $("monitoredJobs").hidden ? "cleanupJob" : "monitorHeading",
    });
  });
  $("macScanDetails").addEventListener("click", () => {
    openSetup({ focusId: null });
    const quality = $("scanQuality");
    quality.open = true;
    quality.querySelector("summary")?.focus();
  });
  $("macAllExact").addEventListener("click", () => {
    dismissMacActionResult();
    $("btnTrashAllExact").click();
  });
  $("macHistory").addEventListener("click", () => $("btnHistory").click());
  $("macShortcuts").addEventListener("click", () => $("btnHelp").click());
  $("macTheme").addEventListener("click", () => $("btnTheme").click());

  function syncToolStatus() {
    const monitoring = $("btnMonitorStatus");
    const toolStatus = $("macMonitorStatus");
    const shortcut = $("macMonitoring");
    shortcut.hidden = toolStatus.hidden = monitoring.hidden;
    shortcut.textContent = monitoring.textContent;
    shortcut.title = monitoring.textContent;
    toolStatus.textContent = monitoring.hidden ? "" : monitoring.textContent;
    $("macThemeChoice").textContent = $("themeLabel").textContent;
  }

  const layoutObserver = new MutationObserver(() => {
    syncView();
    syncToolbar();
    syncSelection();
  });
  layoutObserver.observe(scanPanel, { attributes: true, attributeFilter: ["class"] });
  for (const element of [results, actionResult, $("progressWrap"), $("scanQuality")]) {
    layoutObserver.observe(element, { attributes: true, attributeFilter: ["hidden"] });
  }
  for (const id of ["countExact", "countSimilar"]) {
    layoutObserver.observe($(id), { childList: true });
  }
  for (const id of ["btnTrashAllExact", "btnTrashReview"]) {
    layoutObserver.observe($(id), { attributes: true, attributeFilter: ["disabled"] });
  }
  const toolsObserver = new MutationObserver(syncToolStatus);
  toolsObserver.observe($("btnMonitorStatus"), { childList: true, attributes: true, attributeFilter: ["hidden"] });
  toolsObserver.observe($("themeLabel"), { childList: true });
  window.addEventListener("dedupe:work-state", ({ detail }) => {
    if (reviewScanId && reviewScanId !== detail.scanId) dismissMacActionResult();
    reviewScanId = detail.scanId;
    syncView();
    syncToolbar();
    syncSelection();
  });
  window.addEventListener("dedupe:selection-summary", ({ detail }) => {
    selection = detail;
    syncToolbar();
    syncSelection();
  });
  syncView();
  syncToolbar();
  syncSelection();
  syncToolStatus();
}

export { initMacShell };
