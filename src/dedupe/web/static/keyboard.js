// Global keyboard map.

import { boardActive, handleBoardKey } from "./board.js";
import { handleCropKey } from "./crop.js";
import { cropEditorOpen, handleCropEditorKey } from "./cropeditor.js";
import { openHelp } from "./help.js";
import { closeLightbox, lightboxOpen, openLightbox, setFlicker, stepLightbox } from "./lightbox.js";
import {
  changeMemberPage, focusedMemberCard, galleryCardAt, reviewCandidate, selectGroup,
  stepGallery, trashFocusedCandidate,
} from "./members.js";
import { currentGroup, groupNeedsAttention, isDecisionReview, isPagedIndependentReview } from "./model.js";
import { collapseScanPanel } from "./settings.js";
import { NATIVE_SHELL, state } from "./state.js";
import { decideSwipe, skipSwipe, swipeActive, undoSwipe } from "./swipe.js";
import { $, isOverlayOpen, toast, trapTabKey } from "./util.js";

function triggerActionButton(id) {
  const btn = $(id);
  if (!btn || btn.hidden || btn.disabled) return false;
  btn.click();
  return true;
}

// —— Keyboard ——
document.addEventListener("keydown", async (e) => {
  if (e.defaultPrevented || isOverlayOpen($("macToolsPopover"))) return;
  const tag = (e.target && e.target.tagName) || "";
  const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || e.target?.isContentEditable;
  const modalOpen = isOverlayOpen($("modalBackdrop")) || isOverlayOpen($("helpBackdrop")) || isOverlayOpen($("historyPanel"));
  const undoShortcut = (e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey
    && e.key.toLowerCase() === "z" && !typing;

  if (undoShortcut && $("macActionResult")?.hidden === false && !modalOpen
    && triggerActionButton("macActionUndo")) {
    e.preventDefault();
    return;
  }

  if (e.key === "Escape") {
    if (lightboxOpen()) {
      closeLightbox();
      e.preventDefault();
      return;
    }
    if (cropEditorOpen() && handleCropEditorKey(e)) return;
    if (modalOpen) return; // handled natively by modal <dialog>
    if (
      !$("results").hidden
      && !$("scanPanel").classList.contains("collapsed")
      && !state.scanning
      && ![...document.querySelectorAll('[popover="auto"], #macToolsPopover')].some(isOverlayOpen)
    ) {
      collapseScanPanel();
      if (NATIVE_SHELL) requestAnimationFrame(() => $("macNewScan").focus());
      else $("scanCollapse").focus();
      e.preventDefault();
      return;
    }
  }

  if (modalOpen) return;

  // The crop editor is a top-layer popover: every key is its to take.
  if (!lightboxOpen() && handleCropEditorKey(e)) return;

  // Global Undo (⌘Z / Ctrl+Z): acts on the latest active Undo toast or swipe stack.
  if (undoShortcut) {
    if (lightboxOpen() && swipeActive()) {
      undoSwipe();
      e.preventDefault();
      return;
    }
    const toastAction = $("toastAction");
    if (toastAction && !toastAction.hidden && isOverlayOpen($("toast"))) {
      toastAction.click();
      e.preventDefault();
      return;
    }
    if (swipeActive() && !lightboxOpen()) {
      undoSwipe();
      e.preventDefault();
      return;
    }
  }

  if (!typing && (e.key === "?" || (e.shiftKey && e.key === "/"))) {
    openHelp();
    e.preventDefault();
    return;
  }

  if (NATIVE_SHELL && document.body.dataset.macView !== "review") return;

  // Moving to the next file is immediate. Holding one destructive shortcut
  // must never commit a second decision, including in the lightbox.
  if (e.repeat && !typing && !e.metaKey && !e.ctrlKey && !e.altKey
    && isPagedIndependentReview(currentGroup())
    && ((e.key.toLowerCase() === "d" && !e.shiftKey) || ["Delete", "Backspace", " "].includes(e.key)
      || (e.key === "Enter" && e.target?.matches("#lbDelete, .delete-candidate")))) {
    e.preventDefault();
    return;
  }

  if (lightboxOpen()) {
    if (e.key === "Tab") {
      // Trap focus when the overlay has no focusable controls; otherwise let
      // util.js:trapTabKey cycle cleanly through interior controls.
      if (!trapTabKey($("lightbox"), e)) e.preventDefault();
      return;
    }
    if (typing || e.target === $("lbVideo")) return;
    if (e.target === $("lbSplitHandle") && ["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) {
      return;
    }
    if (e.metaKey || e.ctrlKey || e.altKey) return;

    const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    if (key === "f") {
      if (!$("lbCompareTools").hidden) {
        if (!e.repeat) setFlicker(true);
        e.preventDefault();
      }
      return;
    }
    if (isDecisionReview(currentGroup()) && ["ArrowLeft", "ArrowRight"].includes(e.key)) {
      $(e.key === "ArrowLeft" ? "lbStageDelete" : "lbKeep").click();
      e.preventDefault();
      return;
    }
    // A focused button handles Space/Enter natively (e.g. hold-to-flicker).
    const onButton = e.target?.tagName === "BUTTON";
    if (swipeActive()) {
      // In swipe review the lightbox keeps the ←/→ decide grammar and uses
      // [ / ] to step between the reference and queued candidates.
      const itemPath = state.lightboxItems[state.lightboxIndex]?.path;
      if (e.key === "ArrowLeft" || (key === "d" && !e.shiftKey) || e.key === "Delete") {
        decideSwipe("same", itemPath);
        e.preventDefault();
        return;
      }
      if (e.key === "ArrowRight") {
        decideSwipe("distinct", itemPath);
        e.preventDefault();
        return;
      }
      if (e.key === "Backspace") {
        undoSwipe();
        e.preventDefault();
        return;
      }
      if (e.key === "[") {
        stepLightbox(-1);
        e.preventDefault();
        return;
      }
      if (e.key === "]") {
        stepLightbox(1);
        e.preventDefault();
        return;
      }
    }
    if (e.key === "ArrowLeft") {
      $("lbPrev").click();
      e.preventDefault();
    } else if (e.key === "ArrowRight") {
      $("lbNext").click();
      e.preventDefault();
    } else if (key === "z") {
      if (!$("lbStageTools").hidden) $("lbZoom").click();
      e.preventDefault();
    } else if (key === "r") {
      $("lbReveal").click();
      e.preventDefault();
    } else if (e.key === "K" || (e.shiftKey && key === "k")) {
      if (!$("lbPairActions")?.hidden && !$("lbKeepOnly")?.hidden && !$("lbKeepOnly")?.disabled) {
        $("lbKeepOnly").click();
      }
      e.preventDefault();
    } else if (key === "n" && !e.shiftKey) {
      if (!$("lbPairActions")?.hidden && !$("lbNotDup")?.hidden && !$("lbNotDup")?.disabled) {
        $("lbNotDup").click();
      }
      e.preventDefault();
    } else if (currentGroup()?.kind === "crop" && !$("lbCropActions")?.hidden) {
      if (key === "c" && !$("lbCropApply")?.disabled) {
        $("lbCropApply").click();
        e.preventDefault();
      } else if (key === "x" && !$("lbCropSkip")?.disabled) {
        $("lbCropSkip").click();
        e.preventDefault();
      } else if (key === "e" && !$("lbCropAdjust")?.disabled) {
        $("lbCropAdjust").click();
        e.preventDefault();
      }
    } else if (e.key === " " && !onButton) {
      if (!$("lbSelectWrap").hidden && !$("lbSelect").disabled) $("lbSelect").click();
      e.preventDefault();
    } else if ((key === "d" && !e.shiftKey) || e.key === "Delete" || e.key === "Backspace") {
      // Triage reviews trash in one click; duplicate groups toggle removal on d/Delete.
      if (!$("lbActions").hidden && !$("lbDelete").disabled) {
        $("lbDelete").click();
        e.preventDefault();
      } else if (
        (key === "d" || e.key === "Delete")
        && !$("lbSelectWrap").hidden
        && !$("lbSelect").disabled
      ) {
        $("lbSelect").click();
        e.preventDefault();
      }
    }
    return;
  }

  if (typing || tag === "VIDEO" || $("results").hidden) return;

  if (e.metaKey || e.ctrlKey || e.altKey) return;

  if (e.key === "/" && !e.shiftKey) {
    const board = boardActive();
    const search = board ? $("boardSearch") : $("resultSearch");
    if (search) {
      if (NATIVE_SHELL && !board) $("macResultFilters").open = true;
      search.focus();
      e.preventDefault();
      return;
    }
  }

  if (boardActive()) {
    // Space/Enter on the board's other buttons activate them natively; on a
    // tile they mean toggle / compare and are handled by the board.
    const onButton = e.target?.tagName === "BUTTON" && !e.target.classList.contains("board-thumb");
    if ((e.key === " " || e.key === "Enter") && onButton) return;
    if (e.key === "A" || (e.shiftKey && e.key.toLowerCase() === "a")) {
      if (triggerActionButton("btnTrashSimilar")) e.preventDefault();
    } else if (handleBoardKey(e)) {
      e.preventDefault();
    }
    return;
  }

  // Enter/Space on a focused button activate it natively; don't also run the
  // global meaning. Member thumbnails are the exception: Space/Enter there
  // mean toggle-remove / open-lightbox and are handled (preventDefault) below.
  const onMemberThumb = Boolean(e.target?.closest?.("#members .thumb-wrap"));
  if (
    (e.key === " " || e.key === "Enter")
    && e.target?.tagName === "BUTTON"
    && !onMemberThumb
  ) return;

  if (handleCropKey(e)) {
    e.preventDefault();
    return;
  }

  const lower = e.key.length === 1 ? e.key.toLowerCase() : e.key;

  if (e.key === "j" || e.key === "ArrowDown") {
    // In a decision review, ↓ steps to the next candidate without deciding;
    // in the swipe deck it sends the card to the back ("decide later").
    // j always moves between groups.
    if (e.key === "ArrowDown" && isDecisionReview(currentGroup())) changeMemberPage(1);
    else if (e.key === "ArrowDown" && swipeActive()) skipSwipe();
    else navGroup(1);
    e.preventDefault();
  } else if (e.key === "k" || e.key === "ArrowUp") {
    // ↑ goes back to the previous candidate in a decision review (its
    // decision stays as made; the opposite arrow key revises it).
    if (e.key === "ArrowUp" && isDecisionReview(currentGroup())) changeMemberPage(-1);
    else navGroup(-1);
    e.preventDefault();
  } else if (e.key === "]") {
    navAttention(1);
    e.preventDefault();
  } else if (e.key === "[") {
    navAttention(-1);
    e.preventDefault();
  } else if (lower === "u" && !e.shiftKey && state.currentId && !swipeActive()) {
    $("btnSelectSuggested").click();
    e.preventDefault();
  } else if (lower === "s" && !e.shiftKey && state.currentId && !swipeActive()) {
    $("btnSmartGroup").click();
    e.preventDefault();
  } else if (lower === "a" && !e.shiftKey) {
    if (triggerActionButton("btnTrashExact")) e.preventDefault();
  } else if (e.key === "A" || (e.shiftKey && lower === "a")) {
    if (triggerActionButton("btnTrashSimilar")) e.preventDefault();
  } else if (e.key === "D" && e.shiftKey) {
    if (triggerActionButton("btnTrashReview")) e.preventDefault();
  } else if (e.key === "Enter" && state.currentId) {
    if (swipeActive()) {
      // The deck's lightbox order is reference first, then candidates.
      openLightbox(state.lightboxItems.length > 1 ? 1 : 0);
      e.preventDefault();
      return;
    }
    const focused = focusedMemberCard(true)?.querySelector(".thumb-wrap");
    if (!focused) return;
    const index = Number(focused?.dataset.index ?? state.memberFocus ?? 0);
    openLightbox(Number.isFinite(index) ? index : 0);
    e.preventDefault();
  } else if (((lower === "d" && !e.shiftKey) || e.key === "Delete" || e.key === "Backspace") && state.currentId) {
    if (swipeActive()) {
      // Same grammar as the deck buttons: d/Delete calls it the same photo
      // (Trash); ⌫ undoes the last swipe decision.
      if (e.key === "Backspace") undoSwipe();
      else decideSwipe("same");
      e.preventDefault();
      return;
    }
    const group = currentGroup();
    if (!isPagedIndependentReview(group)) return;
    trashFocusedCandidate();
    e.preventDefault();
  } else if (lower === "r" && state.currentId) {
    if (swipeActive()) {
      const reveal = document.querySelector("#members .swipe-top .reveal");
      if (reveal) {
        reveal.click();
        e.preventDefault();
      }
      return;
    }
    // Same Reveal as the card's button (and the lightbox's r): works in every
    // kind of group; decision-review cards have no Reveal control, so no-op.
    const card = focusedMemberCard(true);
    const reveal = card?.querySelector(".reveal");
    if (reveal) {
      reveal.click();
      e.preventDefault();
    }
  } else if (e.key === " " && state.currentId) {
    const card = focusedMemberCard();
    if (card) {
      const cb = card.querySelector(".sel-cb");
      if (cb) {
        cb.checked = !cb.checked;
        cb.dispatchEvent(new Event("change"));
      } else if (card.querySelector(".thumb-wrap")?.dataset.clickTrash && card.dataset.path) {
        // Space runs a triage picture's click (Trash); Enter still enlarges.
        trashFocusedCandidate();
      }
    }
    e.preventDefault();
  } else if ((e.key === "ArrowLeft" || e.key === "ArrowRight") && state.currentId) {
    const current = currentGroup();
    if (swipeActive()) {
      decideSwipe(e.key === "ArrowLeft" ? "same" : "distinct");
      e.preventDefault();
      return;
    }
    if (isDecisionReview(current)) {
      const member = (current.members || [])[state.memberFocus];
      if (member) await reviewCandidate(current, member.path, e.key === "ArrowLeft");
      e.preventDefault();
      return;
    }
    if (isPagedIndependentReview(current)) {
      const delta = e.key === "ArrowLeft" ? -1 : 1;
      if (state.reviewView === "focus") changeMemberPage(delta);
      else stepGallery(delta);
      e.preventDefault();
      return;
    }
    const cards = document.querySelectorAll("#members .card");
    if (!cards.length) return;
    const origin = document.querySelector("#members .card.focused") || cards[0];
    const next = Math.max(0, Number(origin.dataset.index) + (e.key === "ArrowRight" ? 1 : -1));
    const target = galleryCardAt(next) || galleryCardAt(Number(origin.dataset.index))
      || cards[Math.min(cards.length - 1, next)];
    state.memberFocus = Number(target.dataset.index);
    cards.forEach((c) => c.classList.remove("focused"));
    target.classList.add("focused");
    target.scrollIntoView({ block: "nearest" });
    // Focus follows the card: screen readers announce it, and Space/Enter keep
    // working through the thumb button's handlers.
    target
      .querySelector(".thumb-wrap")
      ?.focus({ preventScroll: true });
    e.preventDefault();
  }
});

document.addEventListener("keyup", (e) => {
  if (e.key === "f" || e.key === "F") setFlicker(false);
});
window.addEventListener("blur", () => setFlicker(false));

function navGroup(delta) {
  if (!state.groups.length) return;
  let idx = state.groups.findIndex((g) => g.id === state.currentId);
  if (idx < 0) idx = delta > 0 ? -1 : 0;
  idx = Math.max(0, Math.min(state.groups.length - 1, idx + delta));
  selectGroup(state.groups[idx].id).catch((e) => toast(e.message || String(e), "error"));
}

function navAttention(delta) {
  const candidates = state.groups.filter(groupNeedsAttention);
  if (!candidates.length) return toast("No shown groups need attention", "ok");
  const current = candidates.findIndex((group) => group.id === state.currentId);
  const next = current < 0
    ? (delta > 0 ? 0 : candidates.length - 1)
    : (current + delta + candidates.length) % candidates.length;
  selectGroup(candidates[next].id).catch((e) => toast(e.message || String(e), "error"));
}
