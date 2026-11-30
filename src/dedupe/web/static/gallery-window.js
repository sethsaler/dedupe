// One lightweight grid slot per batch gives the native scrollbar a full-length
// track from the first paint. Keep measured heights when recycling cards so
// crossing a batch boundary doesn't move the items under the pointer.
export function mountGallery(grid, total, renderBatch, unload) {
  const columns = () => Math.max(1, getComputedStyle(grid).gridTemplateColumns.split(' ').length);
  const initialColumns = columns();
  const batchSize = Math.ceil(24 / initialColumns) * initialColumns;
  const slots = [];
  const count = (i) => Math.min(batchSize, total - i * batchSize);
  const create = (i) => {
    const slot = document.createElement('div');
    slot.className = 'member-batch';
    slot.dataset.batch = i;
    return slot;
  };
  for (let i = 0; i * batchSize < total; i++) slots.push(create(i));
  grid.replaceChildren(...slots);

  function mount(i) {
    const slot = slots[i];
    if (!slot.firstElementChild) {
      slot.style.height = '';
      slot.append(renderBatch(i * batchSize, count(i)));
    }
    return slot;
  }
  function recycle(slot) {
    if (!slot.firstElementChild || slot.contains(document.activeElement)) return;
    const height = slot.getBoundingClientRect().height;
    if (!height) return;
    slot.style.height = `${height}px`;
    unload?.(slot);
    slot.replaceChildren();
  }
  mount(0);
  // On a tile-size or viewport change, offscreen estimates must follow the
  // new number of columns. Observe a mounted batch, not every placeholder.
  let sample = slots[0], layout = '';
  function estimate() {
    const n = columns();
    const key = `${grid.clientWidth}:${n}`;
    if (key === layout || !grid.clientWidth || !sample.firstElementChild) return;
    layout = key;
    const gap = parseFloat(getComputedStyle(grid).rowGap) || 0;
    const rows = Math.ceil(count(Number(sample.dataset.batch)) / n);
    const stride = (sample.getBoundingClientRect().height + gap) / rows;
    for (const [i, slot] of slots.entries()) {
      if (!slot.firstElementChild) slot.style.height = `${Math.max(1, Math.ceil(count(i) / n) * stride - gap)}px`;
    }
  }
  estimate();
  const resize = new ResizeObserver(estimate);
  resize.observe(grid);
  // A viewport root handles both the narrow scrolling document and desktop
  // panes, including switching between them while the gallery is open.
  const observer = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (entry.isIntersecting) sample = mount(Number(entry.target.dataset.batch));
      else recycle(entry.target);
    }
  }, { rootMargin: '800px 0px', scrollMargin: '800px 0px' });
  for (const slot of slots) observer.observe(slot);
  return {
    cardAt(index) {
      const i = Math.floor(index / batchSize);
      return slots[i] ? mount(i).children[index % batchSize] : null;
    },
    disconnect() { observer.disconnect(); resize.disconnect(); },
  };
}
