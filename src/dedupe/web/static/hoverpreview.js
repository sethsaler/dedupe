// Linger-to-preview: hovering a member-card image for two seconds
// shows a full-image quick-look overlay. It is purely visual — pointer-events
// pass through it and it never takes focus — so the lightbox (click or Enter)
// stays the interactive full view. Videos are excluded: their hover-to-play
// inline preview already answers "what is this?".

import { currentGroup } from "./model.js";
import { NATIVE_SHELL } from "./state.js";
import { $, withMediaVersion } from "./util.js";

// The hover must be uninterrupted for this long before the preview opens.
const LINGER_MS = 2000;
const MODIFIER_KEYS = new Set(["Shift", "Control", "Alt", "Meta", "CapsLock", "NumLock", "ScrollLock"]);

let pendingWrap = null;
let timer = null;

function mediaVersionFor(wrap) {
  if (wrap?.dataset?.mediaVersion) return wrap.dataset.mediaVersion;
  const path = wrap?.dataset?.path;
  if (!path) return undefined;
  return (currentGroup()?.members || []).find((m) => m.path === path)?.media_version;
}

// Only cards whose thumb is a still image (GIFs included) can preview; video
// cards play inline on hover, Board video tiles show a Video badge, and Trash
// placeholders have nothing to show.
function previewableImage(wrap) {
  // Focus/decision review already shows the full-size preview in place.
  if (wrap?.closest(".focus-card")) return null;
  if (wrap?.querySelector?.(".board-video-badge, video")) return null;
  return wrap?.querySelector?.(".thumb-image") || null;
}

function hidePreview() {
  clearTimeout(timer);
  timer = null;
  pendingWrap = null;
  const overlay = $("hoverPreview");
  if (!overlay || overlay.hidden) return;
  overlay.hidden = true;
  $("hoverPreviewImage")?.removeAttribute("src");
}

function showPreview(wrap) {
  timer = null;
  // A re-render may have swapped the card out from under the cursor.
  if (!wrap.isConnected || wrap !== pendingWrap) return;
  const thumb = previewableImage(wrap);
  if (!thumb) return;
  const path = wrap.dataset.path;
  const version = mediaVersionFor(wrap);
  // GIFs preview their animated original (the URL hover-play swaps in); still
  // images use the cached 2560px "preview" variant, same as the lightbox.
  const fullSrc = thumb.classList.contains("hover-gif")
    ? withMediaVersion(thumb.dataset.src, path, version)
    : withMediaVersion(`/api/thumbnail?path=${encodeURIComponent(path)}&variant=preview`, path, version);
  const image = $("hoverPreviewImage");
  // The card's thumbnail is already in the browser cache, so it paints
  // instantly; swap in the larger variant once it finishes loading.
  image.src = thumb.currentSrc || thumb.src;
  $("hoverPreview").hidden = false;
  const loader = new Image();
  loader.decoding = "async";
  loader.onload = () => {
    if (pendingWrap === wrap && !$("hoverPreview").hidden) image.src = fullSrc;
  };
  loader.src = fullSrc;
}

// Member cards and the Similar board's tiles share the same thumbnail markup.
for (const root of [$("members"), $("similarBoard")]) {
  if (!root) continue;
  // A native screen can replace setup with results under a stationary pointer.
  // Wait for actual movement before a card starts its linger timer.
  root.addEventListener(NATIVE_SHELL ? "pointermove" : "pointerover", (event) => {
    if (event.pointerType !== "mouse") return;
    const wrap = event.target.closest?.(".thumb-wrap");
    if (!wrap || wrap === pendingWrap || !previewableImage(wrap)) return;
    clearTimeout(timer);
    pendingWrap = wrap;
    timer = setTimeout(() => showPreview(wrap), LINGER_MS);
  });

  root.addEventListener("pointerout", (event) => {
    const wrap = event.target.closest?.(".thumb-wrap");
    // Moving between children of the same thumbnail keeps the linger going.
    if (!wrap || wrap.contains(event.relatedTarget)) return;
    if (wrap === pendingWrap) hidePreview();
  });

  // A click acts on the card (opens the lightbox, trashes a triage picture,
  // or toggles a board tile); the quick-look must not linger above it.
  root.addEventListener("pointerdown", hidePreview);
}

// Scrolling moves thumbnails under a stationary cursor; the preview would end
// up hovering over the wrong image. Only cancel when the cursor is no longer
// on the thumbnail — scrolls can also come from the browser scrolling the
// hovered card into view, which must not cancel the linger.
document.addEventListener("scroll", () => {
  if (pendingWrap && !pendingWrap.matches(":hover")) hidePreview();
}, true);

// Dismiss on any non-modifier keydown so j/k, Esc, shortcuts, etc. never leave a stuck preview.
document.addEventListener("keydown", (event) => {
  if (MODIFIER_KEYS.has(event.key)) return;
  hidePreview();
});

// Dismiss cleanly on interactive overlay opens, tab/group switches, or pane re-renders.
document.addEventListener(
  "toggle",
  (event) => {
    if (event.newState === "open" && event.target?.id !== "toast") hidePreview();
  },
  true,
);
window.addEventListener("blur", hidePreview);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) hidePreview();
});
$("groupList")?.addEventListener("click", hidePreview);
document.querySelector(".filter-tabs")?.addEventListener("click", hidePreview);

const dismissObserver = new MutationObserver(() => {
  if (pendingWrap && (!pendingWrap.isConnected || pendingWrap.closest("[hidden]"))) hidePreview();
});
for (const target of [$("members"), $("detailBody"), $("similarBoard")]) {
  if (target) dismissObserver.observe(target, { childList: true, attributes: true, attributeFilter: ["hidden"] });
}

document.addEventListener("pointermove", () => {
  // If a re-render removed the hovered card, no pointerout ever fires.
  if (pendingWrap && !pendingWrap.isConnected) hidePreview();
});

export { hidePreview };
