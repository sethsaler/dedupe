// Mac window navigation around the shared scan and review controls.

import { dismissMacActionResult } from "./actions.js";
import { switchTab } from "./scan.js";
import { expandScanPanel } from "./settings.js";
import { state } from "./state.js";
import { $, basename, formatBytes, hideOverlay, isOverlayOpen, showOverlay, toast } from "./util.js";

const REVIEW_SCOPES = {
  exact: "exact",
  similar: "similar",
  low_resolution: "review",
  random_review: "review",
};
const SCOPE_BUTTONS = {
  exact: "btnTrashExact",
  similar: "btnTrashSimilar",
  review: "btnTrashReview",
};

function initMacShell() {
  const scanPanel = $("scanPanel");
  const results = $("results");
  const actionResult = $("macActionResult");
  const tools = $("macToolsPopover");
  const moreTools = $("macMoreTools");
  const preview = $("macPreviewTrash");
  const toolButtons = tools.querySelectorAll("[data-mac-kind]");
  let previewTarget;
  let selection;

  function syncView() {
    let view = "setup";
    if (state.scanning || state.pendingScanStart) {
      view = "progress";
    } else if (!actionResult.hidden) {
      view = "result";
    } else if (scanPanel.classList.contains("collapsed") && !results.hidden) {
      view = "review";
    }
    document.body.dataset.macView = view;
    document.querySelector(".skip-link").href = `#${{
      setup: "scanPanel", progress: "scanPanel", review: "main", result: "macActionResultTitle",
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
    const initialScope = REVIEW_SCOPES[state.kind];
    const scope = initialScope || (state.kind === "all"
      ? Object.keys(SCOPE_BUTTONS).find((key) => selection?.[key]?.count) || "exact"
      : null);
    const summary = scope && selection?.[scope];
    const count = summary?.count || 0;
    const noun = scope === "review" ? (count === 1 ? "file" : "files") : (count === 1 ? "copy" : "copies");
    const qualifier = scope === "review" ? "" : `${scope} `;
    $("macMarkedCount").textContent = count
      ? `${count} ${qualifier}${noun} marked for ${scope === "review" ? "Quarantine" : "Trash"}`
      : scope === "review" ? "No files marked" : "No copies marked";
    $("macMarkedSize").textContent = count ? `· ${formatBytes(summary.bytes)}` : "";
    $("macPreviewLabel").textContent = scope === "review" ? "Preview Quarantine…" : "Preview Trash…";
    previewTarget = scope ? $(SCOPE_BUTTONS[scope]) : null;
    preview.disabled = !count || !previewTarget || previewTarget.disabled
      || state.scanning || state.acting || state.actionBusy;
    $("macActionSummary").hidden = !scope;
    preview.hidden = !scope;
  }

  function openSetup({ options = false, focusId = "btnPickFolder" } = {}) {
    dismissMacActionResult();
    expandScanPanel();
    syncView();
    if (options) {
      const scanOptions = scanPanel.querySelector(".mac-scan-options");
      if (scanOptions) scanOptions.open = true;
    }
    $(focusId)?.focus();
  }

  $("macNewScan").addEventListener("click", () => openSetup());
  $("btnCollapseScan").addEventListener("click", () => {
    syncView();
    if (document.body.dataset.macView === "review") $("macNewScan").focus();
  });
  preview.addEventListener("click", () => previewTarget?.click());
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
      dismissMacActionResult();
      switchTab(button.dataset.macKind).catch((error) => toast(error.message, "error"));
    }
  }, { capture: true });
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
    toolStatus.hidden = monitoring.hidden;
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
  for (const id of ["btnTrashAllExact", ...Object.values(SCOPE_BUTTONS)]) {
    layoutObserver.observe($(id), { attributes: true, attributeFilter: ["disabled"] });
  }
  const toolsObserver = new MutationObserver(syncToolStatus);
  toolsObserver.observe($("btnMonitorStatus"), { childList: true, attributes: true, attributeFilter: ["hidden"] });
  toolsObserver.observe($("themeLabel"), { childList: true });
  window.addEventListener("dedupe:work-state", () => {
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
