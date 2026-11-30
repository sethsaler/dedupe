// A scrubber for the whole result set. The native scrollbar still handles wheel,
// touch and momentum. A renderer supplies its *filtered* total and mounted slice.
import { syncRangeInput } from "./theme.js";

const positions = new Map();
const clamp = (n) => Math.max(0, Math.min(1, n));

function scrollPort(pane) {
  return /^(auto|scroll)$/.test(getComputedStyle(pane).overflowY)
    ? pane : document.scrollingElement;
}

function bind(id) {
  const list = document.getElementById(id);
  const bar = document.getElementById(`${id}Position`);
  const slider = bar.querySelector('input');
  const label = bar.querySelector('.scroll-percent');
  const pane = list.closest('#main, #similarBoard') || list;
  let slice, frame = 0, seek = null;

  function geometry() {
    const port = scrollPort(pane);
    if (port === list) return { port, offset: port.scrollTop, travel: port.scrollHeight - port.clientHeight };
    const page = port === document.scrollingElement;
    const viewportTop = page ? 0 : port.getBoundingClientRect().top + port.clientTop;
    const rect = list.getBoundingClientRect();
    const viewHeight = page ? innerHeight : port.clientHeight;
    // Exclude sticky controls from the usable viewport; don't count scrolling
    // through the group header, or the rest of the mobile document, as files.
    const sticky = bar.closest('.board-toolbar') || bar;
    const inset = getComputedStyle(sticky).position === 'sticky' ? sticky.offsetHeight : 0;
    return { port, offset: viewportTop + inset - rect.top, travel: rect.height - viewHeight + inset };
  }

  function paint(percent) {
    const unchanged = slider.getAttribute('aria-valuetext') === `${percent}%`;
    if (unchanged && Number(slider.value) === percent) return;
    slider.value = percent;
    syncRangeInput(slider);
    const text = `${percent}%`;
    if (label.textContent !== text) label.textContent = text;
    slider.setAttribute('aria-valuetext', text);
  }
  function update() {
    frame = 0;
    if (!slice || slice.total < 2 || !list.getClientRects().length) return;
    const { offset, travel } = geometry();
    const { total, start, count } = slice;
    bar.hidden = count === total && travel <= 0;
    // DOMRects are fractional; scrollTop is quantized to a device pixel.
    const local = travel <= 0 ? Number(start > 0 && start + count === total)
      : offset >= travel - 1 ? 1 : clamp(offset / travel);
    const fraction = (start + Math.max(0, count - 1) * local) / (total - 1);
    // Reserve 100% for the actual end, not 99.5% of a long list.
    paint(fraction >= 1 - 1e-9 ? 100 : Math.min(99, Math.round(100 * fraction)));
  }
  function schedule() { if (!frame) frame = requestAnimationFrame(update); }
  pane.addEventListener('scroll', schedule, { passive: true });
  window.addEventListener('scroll', schedule, { passive: true });
  window.addEventListener('resize', schedule);
  // Images and newly mounted rows can acquire their final height *after*
  // a seek. Keep its requested position through that layout, but never fight
  // the next wheel, touch, scrollbar drag, keyboard move or new result set.
  function alignSeek() {
    if (seek == null || slice.count <= 1 || !list.getClientRects().length) return;
    const { port, offset, travel } = geometry();
    const local = clamp((seek - slice.start) / (slice.count - 1));
    const delta = local * Math.max(0, travel) - offset;
    if (Math.abs(delta) > 0.5) port.scrollBy({ top: delta, behavior: 'instant' });
  }
  function release() { seek = null; }
  for (const type of ['pointerdown', 'wheel', 'touchstart', 'keydown']) {
    document.addEventListener(type, release, { capture: true, passive: true });
  }
  const resize = new ResizeObserver(() => { alignSeek(); schedule(); });
  resize.observe(pane);
  if (list !== pane) resize.observe(list);

  // Preview a drag immediately, but materialize a distant page only on commit.
  slider.addEventListener('input', () => paint(Number(slider.value)));
  slider.addEventListener('change', () => {
    if (!slice) return;
    const index = Number(slider.value) / 100 * (slice.total - 1);
    slice.reveal?.(Math.round(index));
    seek = index;
    alignSeek();
    schedule();
  });
  return (total, start, count, reveal) => {
    release();
    slice = { total, start, count, reveal };
    if (total < 2) bar.hidden = true;
    else if (start || count < total) bar.hidden = false;
    schedule();
  };
}

export function setListPosition(id, total, start = 0, count = total, reveal = null) {
  if (!positions.has(id)) positions.set(id, bind(id));
  positions.get(id)(total, start, Math.min(count, total - start), reveal);
}
