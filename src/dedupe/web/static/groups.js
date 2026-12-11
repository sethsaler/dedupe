// The group review list: fetch, filter, sort, windowed rendering.

import { setListPosition } from "./list-scroll.js";
import { api } from "./api.js";
import { boardActive, renderBoard } from "./board.js";
import {
  groupComplete,
  groupNeedsAttention,
  groupReviewed,
  groupSelectedCount,
  isIndependentReview,
} from "./model.js";
import { scheduleRender } from "./render.js";
import {
  getRenderedMemberFilterSignature,
  renderMembers,
  restartMemberList,
  selectGroup,
} from "./members.js";
import { GROUP_RENDER_CHUNK, NATIVE_SHELL, state } from "./state.js";
import { $, basename, escapeHtml, formatBytes, toast, withMediaVersion } from "./util.js";

const GROUP_FETCH_PAGE = 250;
// At most this many sidebar rows live in the DOM; scrolling slides the window.
const GROUP_WINDOW_MAX = GROUP_RENDER_CHUNK * 5;

async function fetchAllGroups(token, read) {
  // Pages are only consistent within one groups_version; mid-scan the list
  // keeps growing (append-only), so restart when the version moves under us.
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const collected = [];
    let offset = 0;
    let total = 0;
    let version = null;
    let stale = false;
    for (;;) {
      const page = await api(`/api/groups?kind=all&offset=${offset}&limit=${GROUP_FETCH_PAGE}`);
      if (token !== state.groupsLoadToken || state.scanId !== read.scanId) return null;
      if (version === null) version = page.groups_version;
      else if (page.groups_version !== version) {
        stale = true;
        break;
      }
      const batch = page.groups || [];
      collected.push(...batch);
      total = Number.isFinite(Number(page.total)) ? Number(page.total) : collected.length;
      offset += batch.length;
      if (collected.length === batch.length && collected.length < total) {
        // Paint the first page immediately so streamed groups appear without delay.
        // Live events may update the visible page while pagination continues.
        state.allGroups = collected.map((group) => read.changes.get(group.id) || group);
        renderGroupList();
      }
      if (!batch.length || collected.length >= total) break;
    }
    if (!stale) {
      return { groups: collected, version };
    }
  }
  const fallback = await api(`/api/groups?kind=all`);
  if (token !== state.groupsLoadToken) return null;
  return { groups: fallback.groups || [], version: fallback.groups_version ?? null };
}

function renderTabCounts() {
  const counts = new Map([["all", state.allGroups.length]]);
  for (const group of state.allGroups) {
    const count = group.kind === "exact" || group.kind === "similar" || group.kind === "sets"
      ? 1 : (group.member_count || 0);
    counts.set(group.kind, (counts.get(group.kind) || 0) + count);
  }
  for (const tab of document.querySelectorAll(".filter-tabs .tab")) {
    const count = counts.get(tab.dataset.kind) || 0;
    tab.querySelector(".tab-count").textContent = count;
    tab.classList.toggle("empty", count === 0);
  }
  if (state.groups.length) {
    $("emptyState").hidden = true;
    $("results").hidden = false;
  }
}

// Empty categories stay clickable but recede.
function markEmptyTabs() {
  document.querySelectorAll(".filter-tabs .tab").forEach((tab) => {
    tab.classList.toggle("empty", tab.querySelector(".tab-count")?.textContent === "0");
  });
}

function setResultCategory(kind) {
  state.kind = kind;
  for (const tab of document.querySelectorAll(".filter-tabs .tab")) {
    const active = tab.dataset.kind === kind;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
  }
  if (NATIVE_SHELL) {
    $("macGroupsTitle").textContent = kind === "exact" || kind === "similar"
      ? "Duplicate groups" : "Results";
  }
}

function choosePopulatedNativeCategory() {
  if (!state.chooseNativeResultCategory || state.scanning || !state.allGroups.length) return;
  state.chooseNativeResultCategory = false;
  const categories = new Set(state.allGroups.map((group) => group.kind));
  if (categories.has(state.kind)) return;
  // Prefer discoveries. Leave the full gallery one click away when there are none.
  const category = ["exact", "similar", "crop", "sets", "low_resolution", "random_review",
    "no_humans", "faces"].find((kind) => categories.has(kind));
  if (category) setResultCategory(category);

}

// The focused group survives a page reload: remembered in sessionStorage and
// restored on the first group-list load, if it still exists after the scan.
const FOCUS_KEY = "dedupe.focusedGroupId";
let focusRestorePending = (() => {
  try {
    return sessionStorage.getItem(FOCUS_KEY) || null;
  } catch {
    return null;
  }
})();

function rememberFocusedGroup(id) {
  try {
    if (id) sessionStorage.setItem(FOCUS_KEY, id);
    else sessionStorage.removeItem(FOCUS_KEY);
  } catch {
    /* ignore */
  }
}

async function loadGroups({ preserveSelection = false } = {}) {
  const token = ++state.groupsLoadToken;
  // Trash leaves groups_version unchanged. Keep the newer replies for this
  // read only, including duplicate groups whose pages haven't arrived yet.
  const read = { scanId: state.scanId, changes: new Map() };
  state.pendingGroupRead = read;
  let loaded;
  try {
    loaded = await fetchAllGroups(token, read);
  } finally {
    if (state.pendingGroupRead === read) state.pendingGroupRead = null;
  }
  if (!loaded || token !== state.groupsLoadToken || state.scanId !== read.scanId) return;
  const loadedVersion = Number(loaded.version);
  if (Number.isFinite(loadedVersion)) {
    state.loadedGroupsVersion = loadedVersion;
  }
  state.allGroups = read.changes.size
    ? loaded.groups.map((group) => read.changes.get(group.id) || group)
    : loaded.groups;
  choosePopulatedNativeCategory();
  applyResultControls({ fromRender: true });
  renderTabCounts();

  scheduleRender({ groupList: true, selection: true });
  if (state.currentId) {
    const still = state.groups.find((g) => g.id === state.currentId);
    if (still) {
      // Mid-scan: keep list fresh but don't thrash an open detail view
      // (member set for a group is fixed once published).
      if (!preserveSelection) {
        await selectGroup(state.currentId, { silent: true, preservePlayback: true, snapshot: still });
      }
    } else {
      // Empty categories leave the old DOM hidden rather than replacing it.
      $("members").querySelectorAll("video").forEach((video) => video.pause());
      state.currentId = null;
      $("detailBody").hidden = true;
      $("detailEmpty").hidden = false;
    }
  }
  if (!state.currentId && state.groups.length && !$("results").hidden) {
    // Auto-select when nothing is selected: the group the user was looking at
    // before a reload, if it still exists, otherwise the first group. This
    // includes category changes: do not leave a populated category blank.
    if (!$("detailEmpty").hidden) {
      let targetId = state.groups[0].id;
      if (focusRestorePending) {
        const wanted = focusRestorePending;
        focusRestorePending = null;
        if (state.groups.some((g) => g.id === wanted)) targetId = wanted;
      }
      const snapshot = state.groups.find((group) => group.id === targetId);
      await selectGroup(targetId, { silent: true, snapshot });
    }
  }
}

// Each full fetch installs a new array. Index that array on the first live
// event so replayed groups replace their original row in discovery order.
const streamedPositions = new WeakMap();

function addStreamedGroup(g) {
  if (!g || !g.id) return;
  const all = state.allGroups;
  let positions = streamedPositions.get(all);
  if (!positions) {
    positions = new Map(all.map((group, index) => [group.id, index]));
    streamedPositions.set(all, positions);
  }
  const index = positions.get(g.id);
  if (index === undefined) {
    positions.set(g.id, all.length);
    all.push(g);
  } else {
    all[index] = g;
  }
  scheduleRender({ streamedGroups: true, selection: true });
}

// Called after the list is filtered and sorted for this frame. Keep focus
// on the first matching arrival even if a later match sorts ahead of it.
function finishStreamedGroupRender() {
  renderTabCounts();
  if (state.currentId || $("detailEmpty").hidden || !state.groups.length) return;
  const visible = new Set(state.groups);
  const first = state.allGroups.find((group) => visible.has(group));
  selectGroup(first.id, { silent: true })
    .catch((e) => toast(e.message || String(e), "error"));
}

function numericFilter(id) {
  const raw = ($(id)?.value || "").trim();
  if (!raw) return null;
  const value = Number(raw);
  return Number.isFinite(value) && value >= 0 ? value : null;
}

function pathMatcher() {
  const raw = ($("filterPathPattern")?.value || "").trim();
  if (!raw) return null;
  if (!/[*?]/.test(raw)) {
    const needle = raw.toLowerCase();
    return (path) => path.toLowerCase().includes(needle);
  }
  const expression = raw
    .replace(/[.+^${}()|[\]\\]/g, "\\$&")
    .replace(/\*/g, ".*")
    .replace(/\?/g, ".");
  let pattern;
  try {
    pattern = new RegExp(expression, "i");
  } catch {
    return null;
  }
  return (path) => pattern.test(path);
}

function advancedFilters() {
  const minMb = numericFilter("filterMinMb");
  const maxMb = numericFilter("filterMaxMb");
  const filters = {
    minSize: minMb == null ? null : minMb * 1024 * 1024,
    maxSize: maxMb == null ? null : maxMb * 1024 * 1024,
    minWidth: numericFilter("filterMinWidth"),
    minHeight: numericFilter("filterMinHeight"),
    matchPath: pathMatcher(),
    faces: $("filterFaces")?.value === "any" || !$("filterFaces") ? null : $("filterFaces").value,
  };
  filters.active =
    filters.minSize != null
    || filters.maxSize != null
    || filters.minWidth != null
    || filters.minHeight != null
    || !!filters.matchPath
    || filters.faces != null;
  return filters;
}

function activeMemberFilters() {
  const query = ($("resultSearch")?.value || "").trim().toLowerCase();
  const filters = advancedFilters();
  return {
    query,
    ...filters,
    anyActive: Boolean(query || filters.active),
  };
}

function memberFilterSignature() {
  return [
    ($("resultSearch")?.value || "").trim().toLowerCase(),
    ($("filterMinMb")?.value || "").trim(),
    ($("filterMaxMb")?.value || "").trim(),
    ($("filterMinWidth")?.value || "").trim(),
    ($("filterMinHeight")?.value || "").trim(),
    ($("filterPathPattern")?.value || "").trim(),
    $("filterFaces")?.value || "any",
  ].join("|");
}

function memberMatchesFilters(member, filters) {
  if (filters.minSize != null && (member.size || 0) < filters.minSize) return false;
  if (filters.maxSize != null && (member.size || 0) > filters.maxSize) return false;
  if (filters.minWidth != null && (member.width || 0) < filters.minWidth) return false;
  if (filters.minHeight != null && (member.height || 0) < filters.minHeight) return false;
  if (filters.matchPath && !filters.matchPath(member.path)) return false;
  if (filters.faces) {
    // Files without a trusted face count never match: "No faces" must mean
    // the counter actually ran and found zero, not "never analyzed".
    if (member.face_count == null) return false;
    if (filters.faces === "has" && member.face_count < 1) return false;
    // Male matching needs the genderage pass; scans predating it report no
    // male count and never match.
    if (filters.faces === "has_male" && (member.male_face_count || 0) < 1) return false;
    if (filters.faces === "none" && member.face_count !== 0) return false;
  }
  return true;
}

function memberMatchesSidebarFilters(member, filters = activeMemberFilters()) {
  if (!filters.anyActive) return true;
  if (filters.query && !(member.path || "").toLowerCase().includes(filters.query)) return false;
  return memberMatchesFilters(member, filters);
}

function groupMatchesSidebarFilters(g) {
  const selection = $("selectionFilter").value;
  const issuesOnly = $("issuesOnly").checked;
  const hideCompleted = $("hideCompleted").checked;
  const filters = activeMemberFilters();
  const selected = groupSelectedCount(g) > 0;
  if (selection === "selected" && !selected) return false;
  if (selection === "unselected" && selected) return false;
  if (issuesOnly && !groupNeedsAttention(g)) return false;
  if (hideCompleted && groupComplete(g)) return false;
  if (filters.anyActive && !(g.members || []).some((member) => memberMatchesSidebarFilters(member, filters))) {
    return false;
  }
  return true;
}

function applyResultControls({ fromRender = false } = {}) {
  const previous = state.groups;
  const filters = activeMemberFilters();
  const selection = $("selectionFilter").value;
  const issuesOnly = $("issuesOnly").checked;
  const hideCompleted = $("hideCompleted").checked;
  $("advancedFilterFlag").hidden = !filters.active;
  let groups = state.allGroups.filter((g) => state.kind === "all" || g.kind === state.kind);
  const categoryCount = groups.length;
  groups = groups.filter((g) => {
    const selected = groupSelectedCount(g) > 0;
    if (selection === "selected" && !selected) return false;
    if (selection === "unselected" && selected) return false;
    if (issuesOnly && !groupNeedsAttention(g)) return false;
    if (hideCompleted && groupComplete(g)) return false;
    // Search & advanced filters keep a group when any one of its files qualifies.
    if (filters.anyActive && !(g.members || []).some((member) => memberMatchesSidebarFilters(member, filters))) {
      return false;
    }
    return true;
  });
  const sort = $("resultSort").value;
  // Compute each group's date once, not on every sort comparison. Avoid
  // spreading large inventories into Math.max (which exceeds argument limits).
  const newestDates = sort === "date" ? new Map(groups.map((g) => [
    g, (g.members || []).reduce((latest, m) => Math.max(latest, m.mtime || 0), 0),
  ])) : null;
  groups.sort((a, b) => {
    if (sort === "opportunity") return (b.cleanup?.score || 0) - (a.cleanup?.score || 0)
      || (b.reclaimable_bytes || 0) - (a.reclaimable_bytes || 0);
    if (sort === "size") return (b.member_count || 0) - (a.member_count || 0);
    if (sort === "date") return newestDates.get(b) - newestDates.get(a);
    if (sort === "media") return String(a.media_type).localeCompare(String(b.media_type));
    return (b.reclaimable_bytes || 0) - (a.reclaimable_bytes || 0);
  });
  state.groups = groups;
  updateNativeGroupNavigation();
  $("filteredCount").textContent = `${groups.length} of ${categoryCount} groups shown`;
  // Clear filters only appears when there is something to clear.
  $("btnClearFilters").hidden = !(filters.anyActive || selection !== "all"
    || issuesOnly || hideCompleted);

  if (!fromRender && (previous.length !== groups.length
    || groups.some((g, index) => g.id !== previous[index].id))) {
    scheduleRender({ groupList: true });
  }
}

function groupItemHtml(g) {
  const active = g.id === state.currentId ? "active" : "";
  const sel = groupSelectedCount(g);
  const badgeLabel = {
    no_humans: "non-human",
    low_resolution: "low-res",
    random_review: "random",
    faces: "faces",
    sets: "set",
    crop: "crop",
  }[g.kind] || (g.kind === "all_files" ? "all files" : g.kind);
  // All-Files groups are per scanned folder: name the folder so the sidebar
  // row doubles as the folder picker.
  const folderLabel = g.kind === "all_files" && g.root ? basename(g.root) : null;
  // The crop review is one list of unrelated images; its first file is not its name.
  const nameLabel = g.kind === "crop" ? "Crop suggestions" : g.members?.[0]?.path ? basename(g.members[0].path) : "";
  const reviewed = g.kind === "crop"
    ? new Set([...(g.reviewed_paths || []), ...(g.cropped_paths || [])]).size
    : (g.reviewed_paths || []).length;
  const groupSummary = isIndependentReview(g)
    ? `${reviewed}/${g.member_count} reviewed${sel ? ` · ${sel} delete` : ""}`
    : `${formatBytes(g.reclaimable_bytes)} reclaimable`;
  // Status is never colour-only: the glyph and its label carry the same meaning.
  const attention = groupNeedsAttention(g);
  // Duplicate groups arrive with the suggested selection already complete;
  // until the user changes it or marks it reviewed, say so rather than claim it was reviewed.
  const suggestedOnly = !attention && !isIndependentReview(g) && !groupReviewed(g);
  const stateLabel = attention ? "Needs review" : suggestedOnly ? "Suggested selection" : "Reviewed";
  const stateGlyph = attention ? "●" : suggestedOnly ? "◐" : "✔";
  if (NATIVE_SHELL && (g.kind === "exact" || g.kind === "similar")) {
    const name = basename(g.suggested_keep) || nameLabel;
    const copies = `${g.member_count} ${g.member_count === 1 ? "copy" : "copies"}`;
    const summary = `${copies} · ${formatBytes(g.reclaimable_bytes)}`;
    const selectionLabel = sel ? `, ${sel} marked for Trash` : "";
    const current = active ? "true" : "false";
    const glyph = sel ? "✓" : attention ? "•" : "";
    const cover = g.members.find((member) => member.path === g.suggested_keep) || g.members[0];
    let preview = "";
    // Avoid launching video decoders for groups that have not been opened.
    if (cover && cover.media_type !== "video" && !cover.error && !g.deleted_paths?.includes(cover.path)) {
      const url = withMediaVersion(`/api/thumbnail?path=${encodeURIComponent(cover.path)}&variant=grid`,
        cover.path, cover.media_version);
      preview = `<img loading="lazy" decoding="async" fetchpriority="low" width="40" height="40" alt="" src="${escapeHtml(url)}">`;
    }
    return `<button class="group-item mac-group-item ${active}" data-id="${g.id}" id="gopt-${g.id}" type="button" aria-current="${current}" aria-label="${escapeHtml(`${name}, ${summary} reclaimable, ${stateLabel}${selectionLabel}`)}">
      ${preview}<span class="mac-group-text"><span class="g-name">${escapeHtml(name)}</span><span class="mac-group-summary">${summary}</span></span>
      <span class="mac-group-state" aria-hidden="true">${glyph}</span>
    </button>`;
  }
  return `
        <button class="group-item ${active} ${attention ? "attention" : "done"}" data-id="${g.id}" id="gopt-${g.id}" type="button" aria-current="${active ? "true" : "false"}">
          ${!folderLabel && nameLabel ? `<div class="g-name">${escapeHtml(nameLabel)}</div>` : ""}
          <div class="g-top">
            <span>${folderLabel ? `${escapeHtml(folderLabel)} · ` : ""}${g.member_count} files${isIndependentReview(g) ? "" : ` · ${escapeHtml(g.media_type)}`}</span>
            <span class="badge ${g.kind}">${badgeLabel}</span>
          </div>
          ${g.kind === "similar" && g.cleanup ? `<div class="g-state" title="${escapeHtml(g.cleanup.reason)}">${escapeHtml(g.cleanup.label)}</div>` : ""}
          <div class="g-state"><span class="g-state-glyph" aria-hidden="true">${stateGlyph}</span>${stateLabel}</div>
          <div class="g-sub">
            <span>${groupSummary}</span>
            ${sel ? `<span class="sel-mark">${sel} selected</span>` : ""}
          </div>
        </button>
      `;
}

function groupMoreHtml() {
  const remaining = Math.max(
    0,
    state.groups.length - (state.groupListStart + state.groupListLimit),
  );
  if (!remaining) return "";
  return `
        <div class="group-more-wrap">
          <button class="btn ghost group-more" type="button">Show ${Math.min(remaining, GROUP_RENDER_CHUNK)} more (${remaining} hidden)</button>
        </div>`;
}

function groupEarlierHtml() {
  const earlier = state.groupListStart;
  if (!earlier) return "";
  return `
        <div class="group-more-wrap">
          <button class="btn ghost group-earlier" type="button">Show ${Math.min(earlier, GROUP_RENDER_CHUNK)} earlier (${earlier} above)</button>
        </div>`;
}

function syncEarlierSlot() {
  const slot = $("groupEarlier");
  if (slot) slot.innerHTML = groupEarlierHtml();
}

function wireGroupList() {
  const list = $("groupList");
  if (list.dataset.wired !== "1") {
    list.dataset.wired = "1";
    list.addEventListener("click", (event) => {
      const btn = event.target.closest(".group-item[data-id]");
      if (btn) selectGroup(btn.dataset.id).catch((e) => toast(e.message || String(e), "error"));
    });
    list.addEventListener("scroll", () => {
      if (list.scrollTop + list.clientHeight >= list.scrollHeight - 240) growGroupList();
      // Scrolling back up slides the window too; otherwise a long list hits a
      // hard edge and only the "Show earlier" button could rescue it.
      if (list.scrollTop <= 120 && state.groupListStart > 0) shrinkGroupListWindow();
    });
    const more = $("groupMore");
    more.dataset.wired = "1";
    more.addEventListener("click", (event) => {
      if (event.target.closest(".group-more")) growGroupList();
    });
    $("groupEarlier").addEventListener("click", (event) => {
      if (event.target.closest(".group-earlier")) shrinkGroupListWindow();
    });
  }
  return list;
}

function resetGroupListWindow() {
  state.groupListStart = 0;
  state.groupListLimit = GROUP_RENDER_CHUNK;
  $("groupList").scrollTop = 0;
}

function syncGroupPosition() {
  setListPosition("groupList", state.groups.length, state.groupListStart, state.groupListLimit,
    (index) => ensureGroupVisible(state.groups[index]?.id));
}

function growGroupList() {
  if (state.groupListStart + state.groupListLimit >= state.groups.length) return;
  const list = wireGroupList();
  if (state.groupListLimit < GROUP_WINDOW_MAX) {
    const from = state.groupListStart + state.groupListLimit;
    const to = Math.min(state.groups.length, from + GROUP_RENDER_CHUNK);
    state.groupListLimit = to - state.groupListStart;
    list.insertAdjacentHTML("beforeend", state.groups.slice(from, to).map(groupItemHtml).join(""));
    $("groupMore").innerHTML = groupMoreHtml();
    syncGroupPosition();
    return;
  }
  // The window is full: slide it down, evicting the top chunk from the DOM.
  shiftGroupListWindow(state.groupListStart + GROUP_RENDER_CHUNK);
}

function shiftGroupListWindow(newStart) {
  const list = wireGroupList();
  const start = state.groupListStart;
  const size = state.groupListLimit;
  newStart = Math.max(0, Math.min(newStart, state.groups.length - size));
  const delta = newStart - start;
  if (!delta) return;
  // Retain overlapping nodes (including thumbnails and focus), and compensate
  // only for the geometry that actually moved, including fractional row gaps.
  const anchor = list.children[Math.max(0, delta)];
  const top = () => anchor.getBoundingClientRect().top - list.getBoundingClientRect().top;
  const before = top();
  for (let i = 0; i < Math.abs(delta); i++) {
    (delta > 0 ? list.firstElementChild : list.lastElementChild).remove();
  }
  const from = delta > 0 ? start + size : newStart;
  list.insertAdjacentHTML(delta > 0 ? "beforeend" : "afterbegin",
    state.groups.slice(from, from + Math.abs(delta)).map(groupItemHtml).join(""));
  state.groupListStart = newStart;
  $("groupMore").innerHTML = groupMoreHtml();
  syncEarlierSlot();
  list.scrollTop += top() - before;
  syncGroupPosition();
}

function shrinkGroupListWindow() {
  shiftGroupListWindow(state.groupListStart - GROUP_RENDER_CHUNK);
}

// Gallery clicks immediately move a file to Trash. A scan with no matches
// should explain the result and offer the gallery, never silently switch to it.
function updateEmptyDetail() {
  const next = $("macEmptyNext");
  if (!next) return;
  const available = new Set(state.allGroups.map((group) => group.kind));
  const labels = { exact: "exact copies", similar: "similar files", crop: "crop suggestions" };
  const label = labels[state.kind];
  const empty = !state.groups.length && !state.scanning && !available.has(state.kind);
  const settings = state.lastScanSettings;
  const disabled = settings && {
    exact: settings.exact === false,
    similar: settings.similar === false && !settings.semantic && !settings.video_versions,
    crop: settings.find_black_borders === false && !settings.new_only,
  }[state.kind];
  const target = empty && ["exact", "similar", "crop", "all_files"].find((key) => available.has(key));
  $("macEmptyTitle").textContent = !empty ? "Choose a group"
    : disabled ? "Check disabled" : label ? `No ${label} to review` : "No results in this category";
  $("macEmptyHint").textContent = !empty ? "Select a group in the sidebar to compare files."
    : disabled ? `Enable the check for ${label} in a new scan.`
    : target === "all_files" ? "In All files, click a picture to move it to Trash or use Enlarge to inspect it."
    : target ? "Continue with the other matches from this scan." : "Try another category or start a new scan.";
  next.hidden = !target;
  if (target) {
    next.textContent = target === "all_files" ? "Browse all files" : `Review ${labels[target]}`;
    next.dataset.target = target;
  }
}

function renderGroupList() {
  applyResultControls({ fromRender: true });
  if (NATIVE_SHELL) updateEmptyDetail();
  // On the Similar tab the board stands in for this list (board.js).
  renderBoard();
  const list = wireGroupList();
  if (!state.groups.length) {
    state.groupListStart = 0;
    const categoryHasGroups = state.allGroups.some((g) => state.kind === "all" || g.kind === state.kind);
    const title = categoryHasGroups ? "No matching groups" : state.scanning
      ? "Waiting for results" : state.allGroups.length ? "No groups in this category" : "No groups to review";
    const hint = categoryHasGroups
      ? "Try a different search or clear your filters. Your file selections will stay unchanged."
      : state.scanning ? "Results will appear here as the scan progresses."
      : state.allGroups.length ? "Choose another category to continue reviewing your files."
      : "Choose a folder and start a new scan to find files to review.";
    const emptyActions = categoryHasGroups
      ? '<div class="group-empty-actions"><button class="btn ghost" type="button" data-empty-action="clear">Clear filters</button></div>'
      : !state.scanning
        ? `<div class="group-empty-actions">${state.kind !== "all" && state.allGroups.length ? '<button class="btn ghost" type="button" data-empty-action="all">View all categories</button>' : ""}<button class="btn ghost" type="button" data-empty-action="setup">Change scan setup</button></div>`
        : "";
    list.innerHTML = `<div class="group-empty">
      <strong>${title}</strong>
      <p>${hint}</p>
      ${emptyActions}
    </div>`;
    $("groupMore").innerHTML = "";
    syncEarlierSlot();
  } else {
    // Only the window [groupListStart, groupListStart + groupListLimit) lives in
    // the DOM; the rest streams in on scroll / slides via the window controls.
    if (state.groupListStart >= state.groups.length) state.groupListStart = 0;
    state.groupListLimit = Math.max(
      GROUP_RENDER_CHUNK,
      Math.min(
        state.groupListLimit,
        GROUP_WINDOW_MAX,
        state.groups.length - state.groupListStart,
      ),
    );
    const scrollTop = list.scrollTop;
    // Replacing the rows would drop keyboard focus to <body>; hand it to the
    // same group's fresh row (streamed groups and refetches re-render often).
    const focusedId = document.activeElement?.closest?.("#groupList .group-item")?.dataset.id;
    list.innerHTML = state.groups
      .slice(state.groupListStart, state.groupListStart + state.groupListLimit)
      .map(groupItemHtml)
      .join("");
    $("groupMore").innerHTML = groupMoreHtml();
    syncEarlierSlot();
    list.scrollTop = Math.min(scrollTop, Math.max(0, list.scrollHeight - list.clientHeight));
    if (focusedId) {
      list.querySelector(`.group-item[data-id="${CSS.escape(focusedId)}"]`)
        ?.focus({ preventScroll: true });
    }
  }

  syncGroupPosition();

  // Re-filter the currently open single-group / independent review in place
  // whenever sidebar search or advanced filters change.
  const filterSig = memberFilterSignature();
  if (
    !boardActive()
    && !$("detailBody").hidden
    && state.currentId
    && filterSig !== getRenderedMemberFilterSignature()
  ) {
    const open = state.allGroups.find((g) => g.id === state.currentId)
      || state.groups.find((g) => g.id === state.currentId);
    if (open && isIndependentReview(open)) {
      restartMemberList();
      renderMembers(open);
    }
  }
}

function updateGroupListItem(g) {
  const node = $("groupList").querySelector(`.group-item[data-id="${g.id}"]`);
  if (!node) return false;
  const holder = document.createElement("div");
  holder.innerHTML = groupItemHtml(g).trim();
  const fresh = holder.firstElementChild;
  if (!fresh) return false;
  node.className = fresh.className;
  node.setAttribute("aria-current", fresh.getAttribute("aria-current"));
  if (NATIVE_SHELL && fresh.hasAttribute("aria-label")) {
    node.setAttribute("aria-label", fresh.getAttribute("aria-label"));
  }
  node.innerHTML = fresh.innerHTML;
  return true;
}

function selectionFiltersActive() {
  return (
    $("selectionFilter").value !== "all"
    || $("issuesOnly").checked
    || $("hideCompleted").checked
  );
}

function markGroupListActive(id) {
  updateNativeGroupNavigation();
  const list = $("groupList");
  list.querySelectorAll(".group-item.active").forEach((node) => {
    node.classList.remove("active");
    node.setAttribute("aria-current", "false");
  });
  const node = list.querySelector(`.group-item[data-id="${id}"]`);
  if (node) {
    node.classList.add("active");
    node.setAttribute("aria-current", "true");
  }
  return node;
}

function updateNativeGroupNavigation() {
  if (!NATIVE_SHELL) return;
  const index = state.groups.findIndex((group) => group.id === state.currentId);
  const group = state.groups[index];
  const visible = group?.kind === "exact" || group?.kind === "similar";
  $("macGroupNav").hidden = !visible;
  if (!visible) return;
  const position = `${index + 1} of ${state.groups.length}`;
  if ($("macGroupPosition").textContent !== position) $("macGroupPosition").textContent = position;
  const singleGroup = state.groups.length === 1;
  $("macGroupPosition").hidden = singleGroup;
  $("macPreviousGroup").hidden = singleGroup;
  $("macNextGroup").hidden = singleGroup;
  $("macPreviousGroup").disabled = index === 0;
  $("macNextGroup").disabled = index >= state.groups.length - 1;
}

if (NATIVE_SHELL) {
  for (const [id, delta] of [["macPreviousGroup", -1], ["macNextGroup", 1]]) {
    $(id).addEventListener("click", async () => {
      const index = state.groups.findIndex((group) => group.id === state.currentId);
      const next = index >= 0 && state.groups[index + delta];
      if (!next) return;
      try {
        await selectGroup(next.id, { silent: true });
        $("groupList").querySelector(`.group-item[data-id="${CSS.escape(next.id)}"]`)
          ?.scrollIntoView({ block: "nearest" });
      } catch (error) {
        toast(error.message || String(error), "error");
      }
    });
  }
  $("macReviewOptions").addEventListener("click", () => {
    const open = $("detailBody").classList.toggle("mac-show-review-options");
    $("macReviewOptions").setAttribute("aria-expanded", String(open));
  });
}

function ensureGroupVisible(id) {
  const index = state.groups.findIndex((g) => g.id === id);
  if (index < 0) return;
  if (index >= state.groupListStart && index < state.groupListStart + state.groupListLimit) return;
  if (index < state.groupListStart) {
    state.groupListStart = Math.max(
      0,
      Math.floor(index / GROUP_RENDER_CHUNK) * GROUP_RENDER_CHUNK,
    );
  } else {
    let limit = Math.ceil((index + 1 - state.groupListStart) / GROUP_RENDER_CHUNK) * GROUP_RENDER_CHUNK;
    if (limit > GROUP_WINDOW_MAX) {
      state.groupListStart = Math.max(0, index + 1 - GROUP_WINDOW_MAX);
      limit = GROUP_WINDOW_MAX;
    }
    state.groupListLimit = Math.min(state.groups.length - state.groupListStart, limit);
  }
  renderGroupList();
}

export {
  loadGroups,
  addStreamedGroup,
  finishStreamedGroupRender,
  applyResultControls,
  renderGroupList,
  resetGroupListWindow,
  updateGroupListItem,
  selectionFiltersActive,
  markGroupListActive,
  ensureGroupVisible,
  renderTabCounts,
  markEmptyTabs,
  rememberFocusedGroup,
  activeMemberFilters,
  memberMatchesSidebarFilters,
  memberFilterSignature,
  groupMatchesSidebarFilters,
  setResultCategory,
};
