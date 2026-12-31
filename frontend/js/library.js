/**
 * NoFrame Studio — Library tab (Gallery with date groups & Crop/Fit, Tabbed Inspector,
 * 6-stage switcher, single-row actions + More menu, Select range & batch actions, Compare Pick-2).
 */
import { apiFetch } from './api.js';
import { closeAllDropdowns, esc, showToast, showConfirmModal, formatDuration, copyImageUrlToClipboard, lockPageScroll, unlockPageScroll } from './dom.js';
import { state } from './state.js';
import { openLightbox, openPairCompare, closeViewer, updateViewerDetail, isViewerOpen, getViewerMode, getViewerStage } from './viewer.js';
import { sendImageToCanvas, sendMaskToCanvas, sendPromptToEditor, sendRef2ToEditor, loadRecordInEditor } from './edit.js';
import { ensureComfyBackendOrPrompt } from './settings.js';
import { STAGE_META, formatLibraryModelLabel, groupDateBucket, extractDetailSpecs } from './library_helpers.js';

const STORAGE_COLS_KEY = 'fs_lib_cols';
const STORAGE_VIEW_KEY = 'fs_lib_view';
const STORAGE_FIT_KEY = 'fs_lib_fit';
const STORAGE_PARAMS_KEY = 'fs_lib_params_open';

let items = [];
let totalFiltered = 0;
let totalAll = 0;
let bookmarkedCount = 0;
let modelsList = [];
let lorasList = [];

let loadingPage = false;
const PAGE_SIZE = 40;

let filterBookmarked = false;
let filterModel = 'all';
let filterLora = 'all';
let filterQuery = '';
let searchDebounceTimer = null;
let gridCols = 4;
let viewMode = 'grid'; // 'grid' | 'date' | 'list'
let fitMode = 'crop'; // 'crop' | 'fit'

let activeId = null;
let activeDetail = null;
let activeStage = 'out';
let paramsOpen = false;
let promptViewMode = 'final'; // 'final' | 'raw'

let selectMode = false;
const selectedIds = new Set();
let lastSelectedAnchorId = null;

let cmpPickMode = false;
let cmpPickedIds = [];
let cmpPickTimer = null;

function clearCmpPickTimer() {
  if (cmpPickTimer) {
    clearTimeout(cmpPickTimer);
    cmpPickTimer = null;
  }
}

export function onLeaveLibraryTab() {
  clearCmpPickTimer();
}

let deleteModalOpen = false;
let pendingDeleteIds = [];

let sentinelObserver = null;

function isAnyFilterActive() {
  return filterBookmarked || filterModel !== 'all' || filterLora !== 'all' || Boolean(filterQuery.trim());
}

function updateFilterUI() {
  const allBtn = document.getElementById('lib-filter-all');
  const favBtn = document.getElementById('lib-filter-fav');
  const resetBtn = document.getElementById('btn-lib-reset-filters');
  const countAllEl = document.getElementById('lib-count-all');
  const countFavEl = document.getElementById('lib-count-fav');

  if (countAllEl) countAllEl.textContent = String(totalAll);
  if (countFavEl) countFavEl.textContent = String(bookmarkedCount);

  if (allBtn) allBtn.classList.toggle('is-active', !filterBookmarked);
  if (favBtn) {
    favBtn.classList.toggle('is-fav-active', filterBookmarked);
    favBtn.setAttribute('aria-label', `Bookmarked (${bookmarkedCount})`);
  }
  if (resetBtn) resetBtn.classList.toggle('is-hidden', !isAnyFilterActive());

  const mMenu = document.getElementById('select-lib-model-menu');
  const mTxt = document.getElementById('selected-lib-model-text');
  if (mTxt) {
    mTxt.textContent = filterModel === 'all' ? 'All models' : formatLibraryModelLabel(filterModel);
    mTxt.title = filterModel === 'all' ? 'All models' : filterModel;
  }
  if (mMenu) {
    const opts = [
      { v: 'all', l: 'All models', t: 'All models' },
      ...modelsList.map((m) => ({ v: m, l: formatLibraryModelLabel(m), t: m })),
    ];
    mMenu.innerHTML = opts
      .map(
        (o) =>
          `<div class="select-opt ${filterModel === o.v ? 'selected' : ''}" data-action="lib-filter-model" data-value="${esc(o.v)}" title="${esc(o.t)}">${esc(o.l)}</div>`,
      )
      .join('');
  }

  const lMenu = document.getElementById('select-lib-lora-menu');
  const lTxt = document.getElementById('selected-lib-lora-text');
  if (lTxt) {
    lTxt.textContent =
      filterLora === 'all' ? 'All LoRAs' : filterLora === '__none__' ? '(No LoRA)' : filterLora;
  }
  if (lMenu) {
    const opts = [
      { v: 'all', l: 'All LoRAs' },
      { v: '__none__', l: '(No LoRA)' },
      ...lorasList.map((lr) => ({ v: lr, l: lr })),
    ];
    lMenu.innerHTML = opts
      .map(
        (o) =>
          `<div class="select-opt ${filterLora === o.v ? 'selected' : ''}" data-action="lib-filter-lora" data-value="${esc(o.v)}">${esc(o.l)}</div>`,
      )
      .join('');
  }
}

function setGridDensity(cols, { persist = true } = {}) {
  const nextCols = [4, 6, 8].includes(Number(cols)) ? Number(cols) : 4;
  const changed = nextCols !== gridCols;
  gridCols = nextCols;
  const grid = document.getElementById('lib-gallery-grid');
  if (grid) {
    grid.classList.remove('grid-cols-4', 'grid-cols-6', 'grid-cols-8');
    grid.classList.add(`grid-cols-${gridCols}`);
    if (changed) {
      grid.classList.remove('lib-fade-in');
      void grid.offsetWidth;
      grid.classList.add('lib-fade-in');
    }
  }
  for (const c of [4, 6, 8]) {
    document.getElementById(`grid-btn-${c}`)?.classList.toggle('active', c === gridCols);
  }
  if (persist) {
    try {
      localStorage.setItem(STORAGE_COLS_KEY, String(gridCols));
    } catch {
      /* ignore */
    }
  }
  if (changed) maybeLoadMoreIfUnderfilled();
}

function setViewMode(mode, { persist = true, rerender = true } = {}) {
  const next = mode === 'date' || mode === 'list' ? mode : 'grid';
  const changed = next !== viewMode;
  viewMode = next;
  const grid = document.getElementById('lib-gallery-grid');
  if (grid) {
    grid.classList.toggle('is-list-mode', viewMode === 'list');
    if (changed && rerender) {
      grid.classList.remove('lib-fade-in');
      void grid.offsetWidth;
      grid.classList.add('lib-fade-in');
    }
  }
  for (const m of ['grid', 'date', 'list']) {
    document.getElementById(`lib-view-${m}`)?.classList.toggle('active', m === viewMode);
  }
  const isList = viewMode === 'list';
  document.getElementById('lib-density-bar')?.classList.toggle('is-disabled', isList);
  document.querySelector('.fs-lib-cols-label')?.classList.toggle('is-disabled', isList);
  for (const c of [4, 6, 8]) {
    const btn = document.getElementById(`grid-btn-${c}`);
    if (btn) btn.disabled = isList;
  }
  if (persist) {
    try {
      localStorage.setItem(STORAGE_VIEW_KEY, viewMode);
    } catch {
      /* ignore */
    }
  }
  if (rerender && changed) {
    renderGalleryGrid();
    document.querySelector('#lib-gallery-grid .lib-card.active')?.scrollIntoView({ block: 'nearest' });
  }
}

function setFitMode(mode, { persist = true } = {}) {
  const next = mode === 'fit' ? 'fit' : 'crop';
  fitMode = next;
  const grid = document.getElementById('lib-gallery-grid');
  if (grid) grid.classList.toggle('is-fit-mode', fitMode === 'fit');
  document.getElementById('lib-fit-crop')?.classList.toggle('active', fitMode === 'crop');
  document.getElementById('lib-fit-fit')?.classList.toggle('active', fitMode === 'fit');
  if (persist) {
    try {
      localStorage.setItem(STORAGE_FIT_KEY, fitMode);
    } catch {
      /* ignore */
    }
  }
}

function setParamsOpen(open, { persist = true } = {}) {
  paramsOpen = Boolean(open);
  const isOpen = paramsOpen && Boolean(activeDetail);
  const box = document.getElementById('hist-params-detailed');
  const drawer = document.getElementById('hud-drawer');
  const chev = document.getElementById('hud-chevron');
  if (drawer) drawer.classList.toggle('is-collapsed', !isOpen);
  if (box) {
    box.classList.toggle('open', isOpen);
    box.querySelector('.hud-strip')?.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
  }
  if (chev) chev.style.transform = isOpen ? 'rotate(180deg)' : '';
  if (persist) {
    try {
      localStorage.setItem(STORAGE_PARAMS_KEY, paramsOpen ? '1' : '0');
    } catch {
      /* ignore */
    }
  }
}

function maybeLoadMoreIfUnderfilled() {
  requestAnimationFrame(() => {
    const grid = document.getElementById('lib-gallery-grid');
    if (!grid || loadingPage || items.length === 0 || items.length >= totalFiltered) return;
    if (grid.scrollHeight <= grid.clientHeight + 160) {
      fetchLibraryPage(false);
    }
  });
}

function areAllSelectedBookmarked() {
  if (!selectedIds.size) return false;
  for (const id of selectedIds) {
    const it = items.find((x) => x.id === id);
    if (!it || !it.bookmarked) return false;
  }
  return true;
}

function updateModeButtons() {
  const grid = document.getElementById('lib-gallery-grid');
  if (grid) {
    grid.classList.toggle('is-select-mode', selectMode);
    grid.classList.toggle('is-cmp-pick-mode', cmpPickMode);
  }

  document.getElementById('lib-footer-normal')?.classList.toggle('hidden', selectMode);
  document.getElementById('lib-footer-select')?.classList.toggle('hidden', !selectMode);

  const count = selectedIds.size;
  const selTxt = document.getElementById('btn-lib-select-text');
  if (selTxt) selTxt.textContent = selectMode ? `Done (${count})` : 'Select';

  const delTxt = document.getElementById('btn-batch-delete-text');
  if (delTxt) delTxt.textContent = selectMode && count > 0 ? `Delete (${count})` : 'Delete';

  const selBmBtn = document.getElementById('btn-lib-sel-bookmark');
  if (selBmBtn) {
    const allBm = areAllSelectedBookmarked();
    selBmBtn.disabled = count === 0;
    selBmBtn.textContent = allBm && count > 0 ? `Unbookmark (${count})` : `Bookmark (${count})`;
  }
  const selDelBtn = document.getElementById('btn-lib-sel-delete');
  if (selDelBtn) {
    selDelBtn.disabled = count === 0;
    selDelBtn.textContent = `Delete (${count})`;
  }
  const selAllBtn = document.getElementById('btn-lib-sel-all');
  if (selAllBtn) {
    selAllBtn.title =
      items.length < totalFiltered
        ? `Select all loaded (${items.length} of ${totalFiltered})`
        : `Select all (${items.length})`;
  }

  const cmpBtn = document.getElementById('btn-lib-cmp2');
  const cmpTxt = document.getElementById('btn-lib-cmp2-text');
  if (cmpBtn) cmpBtn.classList.toggle('is-active', cmpPickMode);
  if (cmpTxt) {
    if (!cmpPickMode) cmpTxt.textContent = 'Compare (Pick 2)';
    else if (cmpPickedIds.length >= 2) cmpTxt.textContent = 'Opening…';
    else cmpTxt.textContent = `Cancel Pick (${cmpPickedIds.length}/2)`;
  }

  const hintBar = document.getElementById('lib-cmp-hint-bar');
  const hintTxt = document.getElementById('lib-cmp-hint-text');
  if (hintBar) hintBar.classList.toggle('is-visible', cmpPickMode);
  if (hintTxt) {
    if (cmpPickedIds.length === 1) {
      const a = items.find((x) => x.id === cmpPickedIds[0]);
      hintTxt.textContent = a
        ? `Picked 1 of 2: GEN #${a.seq} — click a second thumbnail to compare`
        : 'Pick 2 to compare (1/2)';
    } else if (cmpPickedIds.length >= 2) {
      const a = items.find((x) => x.id === cmpPickedIds[0]);
      const b = items.find((x) => x.id === cmpPickedIds[1]);
      hintTxt.textContent = a && b ? `Comparing GEN #${a.seq} vs GEN #${b.seq}…` : 'Opening compare…';
    } else {
      hintTxt.textContent = 'Pick 2 to compare (0/2) — click any thumbnail';
    }
  }
}

const CHECK_ICON_SVG =
  '<svg class="lib-check-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12l5 5l10 -10"/></svg>';

function renderCardHTML(it) {
  const isActive = it.id === activeId;
  const isSelected = selectedIds.has(it.id);
  const pickIdx = cmpPickedIds.indexOf(it.id);
  const checkContent = pickIdx === 0 ? 'A' : pickIdx === 1 ? 'B' : CHECK_ICON_SVG;
  const cls = [
    'lib-card group relative aspect-square rounded-lg overflow-hidden cursor-pointer transition-all bg-[var(--fs-card-2)]',
    isActive ? 'active' : '',
    it.bookmarked ? 'is-fav' : '',
    isSelected ? 'is-selected' : '',
    pickIdx === 0 ? 'cmp-pick-a' : pickIdx === 1 ? 'cmp-pick-b' : '',
  ]
    .filter(Boolean)
    .join(' ');

  const tag = it.has_mask ? 'Mask' : !it.has_ref ? 'T2I' : '';
  const tagHtml = tag ? `<span class="lib-card-tag">${esc(tag)}</span>` : '';

  return `
    <div class="${cls}" tabindex="0" data-action="lib-card-click" data-id="${esc(it.id)}">
      <button type="button" data-action="lib-card-fav" data-id="${esc(it.id)}" class="lib-fav-btn" title="Toggle bookmark" aria-label="Toggle bookmark">
        <svg class="ico-bm-outline w-3 h-3 pointer-events-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"></path></svg>
        <svg class="ico-bm-filled w-3 h-3 pointer-events-none" viewBox="0 0 24 24" fill="currentColor"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"></path></svg>
      </button>
      <img src="${esc(it.thumb_url)}" loading="lazy" decoding="async" alt="GEN #${esc(it.seq)}" class="w-full h-full object-cover">
      <div class="lib-card-meta" aria-hidden="true">
        <span class="lib-card-seq">#${esc(it.seq)}</span>
        ${tagHtml}
      </div>
      <span class="lib-check" aria-hidden="true">${checkContent}</span>
    </div>
  `;
}

function formatShortTs(ts) {
  const m = String(ts || '').trim().match(/^\d{4}-(\d{2}-\d{2})\s+(\d{2}:\d{2})/);
  return m ? `${m[1]} ${m[2]}` : String(ts || '');
}

function renderListRowHTML(it) {
  const isActive = it.id === activeId;
  const isSelected = selectedIds.has(it.id);
  const pickIdx = cmpPickedIds.indexOf(it.id);
  const checkContent = pickIdx === 0 ? 'A' : pickIdx === 1 ? 'B' : CHECK_ICON_SVG;
  const cls = [
    'lib-card lib-list-row group cursor-pointer transition-all',
    isActive ? 'active' : '',
    it.bookmarked ? 'is-fav' : '',
    isSelected ? 'is-selected' : '',
    pickIdx === 0 ? 'cmp-pick-a' : pickIdx === 1 ? 'cmp-pick-b' : '',
  ]
    .filter(Boolean)
    .join(' ');
  const tag = it.has_mask ? 'Mask' : !it.has_ref ? 'T2I' : '';
  const tagHtml = tag ? `<span class="lib-list-tag">${esc(tag)}</span>` : '';
  const promptText = String(it.prompt_raw || '').trim() || '(No prompt)';
  const modelLabel = formatLibraryModelLabel(it.model);

  return `
    <div class="${cls}" tabindex="0" data-action="lib-card-click" data-id="${esc(it.id)}">
      <div class="lib-list-thumb">
        <img src="${esc(it.thumb_url)}" loading="lazy" decoding="async" alt="GEN #${esc(it.seq)}">
        <span class="lib-check" aria-hidden="true">${checkContent}</span>
      </div>
      <div class="lib-list-body">
        <div class="lib-list-top">
          <span class="lib-list-seq">#${esc(it.seq)}</span>
          <span class="lib-list-time">${esc(formatShortTs(it.ts))}</span>
          <span class="lib-list-model" title="${esc(it.model || '')}">${esc(modelLabel)}</span>
          ${tagHtml}
        </div>
        <div class="lib-list-prompt">${esc(promptText)}</div>
      </div>
      <button type="button" data-action="lib-card-fav" data-id="${esc(it.id)}" class="lib-fav-btn lib-list-fav" title="Toggle bookmark" aria-label="Toggle bookmark">
        <svg class="ico-bm-outline w-3 h-3 pointer-events-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"></path></svg>
        <svg class="ico-bm-filled w-3 h-3 pointer-events-none" viewBox="0 0 24 24" fill="currentColor"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"></path></svg>
      </button>
    </div>
  `;
}

function renderGalleryGrid() {
  const grid = document.getElementById('lib-gallery-grid');
  const emptyEl = document.getElementById('lib-empty-favs');
  const endEl = document.getElementById('lib-end-of-history');
  const spinEl = document.getElementById('lib-loading-spinner');
  const sentinel = document.getElementById('lib-scroll-sentinel');
  if (!grid) return;

  grid.querySelectorAll('.lib-card, .lib-date-sep').forEach((n) => n.remove());

  if (items.length === 0) {
    if (emptyEl) {
      emptyEl.classList.remove('hidden');
      emptyEl.style.display = 'flex';
      const titleEl = document.getElementById('lib-empty-title');
      const descEl = document.getElementById('lib-empty-desc');
      const resetBtn = document.getElementById('lib-empty-reset-btn');
      const hasAnyFilter = isAnyFilterActive();
      if (totalAll === 0 && !hasAnyFilter) {
        if (titleEl) titleEl.textContent = 'No generations yet';
        if (descEl) descEl.textContent = 'Generate an image in Edit to start building your Library';
        if (resetBtn) resetBtn.style.display = 'none';
      } else {
        if (titleEl) titleEl.textContent = 'No matching generations';
        if (descEl) descEl.textContent = 'Try adjusting or resetting your active filters';
        if (resetBtn) resetBtn.style.display = 'inline-flex';
      }
    }
    if (endEl) endEl.classList.add('hidden');
  } else {
    if (emptyEl) {
      emptyEl.classList.add('hidden');
      emptyEl.style.display = 'none';
    }
    let html = '';
    if (viewMode === 'list') {
      html = items.map(renderListRowHTML).join('');
    } else if (viewMode === 'grid') {
      html = items.map(renderCardHTML).join('');
    } else {
      const groups = [];
      const now = new Date();
      for (const it of items) {
        const bucket = groupDateBucket(it.ts, now);
        const last = groups[groups.length - 1];
        if (!last || last.key !== bucket.key) {
          groups.push({ key: bucket.key, label: bucket.label, cards: [it] });
        } else {
          last.cards.push(it);
        }
      }
      const hasMore = items.length < totalFiltered;
      html = groups
        .map((g, idx) => {
          const isPartialLast = hasMore && idx === groups.length - 1;
          const countLabel = isPartialLast ? `${g.cards.length}+` : String(g.cards.length);
          const countTitle = isPartialLast ? ' title="Showing loaded items — scroll down to load more"' : '';
          return (
            `<div class="lib-date-sep" data-date-key="${esc(g.key)}"><span class="lib-date-sep-label">${esc(g.label)}</span><span class="lib-date-sep-line"></span><span class="lib-date-sep-count"${countTitle}>${countLabel}</span></div>` +
            g.cards.map(renderCardHTML).join('')
          );
        })
        .join('');
    }
    const frag = document.createRange().createContextualFragment(html);
    grid.insertBefore(frag, emptyEl || sentinel);

    const allLoaded = items.length >= totalFiltered;
    if (endEl) {
      endEl.textContent = `All ${totalFiltered} generations loaded`;
      endEl.classList.toggle('hidden', !allLoaded);
    }
  }
  if (spinEl) {
    spinEl.classList.toggle('hidden', !loadingPage);
    spinEl.classList.toggle('flex', loadingPage);
  }
  updateModeButtons();
  maybeLoadMoreIfUnderfilled();
}

function syncCardSelectionStates() {
  const grid = document.getElementById('lib-gallery-grid');
  if (grid) {
    grid.querySelectorAll('.lib-card').forEach((card) => {
      const cid = card.dataset.id;
      const isSelected = selectedIds.has(cid);
      const pickIdx = cmpPickedIds.indexOf(cid);
      card.classList.toggle('is-selected', isSelected);
      card.classList.toggle('cmp-pick-a', pickIdx === 0);
      card.classList.toggle('cmp-pick-b', pickIdx === 1);
      const chk = card.querySelector('.lib-check');
      if (chk) {
        if (pickIdx === 0) chk.textContent = 'A';
        else if (pickIdx === 1) chk.textContent = 'B';
        else chk.innerHTML = CHECK_ICON_SVG;
      }
    });
  }
  updateModeButtons();
}

function setInspectorButtonsDisabled(disabled, detail = null) {
  const urls = detail?.urls || {};
  const canCompare = Boolean(urls.ref || urls.raw);
  const hasPrompt = Boolean((detail?.prompt || detail?.prompt_raw || '').trim());
  const activeUrl = urls[activeStage] || urls.out || null;

  document.querySelectorAll('#page-library .fs-hist-actions button, #hist-download-btn, #hist-copy-img-btn, #hist-reveal-btn, [data-action="lib-copy-prompt"]').forEach((btn) => {
    const act = btn.dataset.action;
    if (disabled) {
      btn.disabled = true;
    } else if (act === 'lib-send-ref') {
      btn.disabled = !urls.ref;
    } else if (act === 'lib-send-out') {
      btn.disabled = !urls.out;
    } else if (act === 'lib-open-compare') {
      btn.disabled = !canCompare;
    } else if (act === 'lib-send-mask') {
      btn.disabled = !urls.mask;
    } else if (act === 'lib-send-prompt' || act === 'lib-copy-prompt') {
      btn.disabled = !hasPrompt;
    } else if (act === 'lib-send-ref2' || act === 'lib-download' || act === 'lib-copy-img' || act === 'lib-reveal') {
      btn.disabled = !activeUrl;
    } else {
      btn.disabled = false;
    }
  });
}

function renderInspector(detail) {
  const prevDetailId = activeDetail?.id || null;
  activeDetail = detail;
  const timeEl = document.getElementById('hist-meta-time');
  const modelEl = document.getElementById('hist-meta-model');
  const genEl = document.getElementById('hist-meta-gen');
  const favBtn = document.getElementById('hist-fav-toggle-btn');
  const copyImgBtn = document.getElementById('hist-copy-img-btn');
  const dlBtn = document.getElementById('hist-download-btn');
  const revealBtn = document.getElementById('hist-reveal-btn');
  const stageWrap = document.getElementById('hist-side-container');
  const stageCol = document.getElementById('hist-stage-col');
  const hudBox = document.getElementById('hist-params-detailed');

  if (!detail) {
    activeId = null;
    if (timeEl) timeEl.textContent = 'No selection';
    if (modelEl) {
      modelEl.textContent = '—';
      modelEl.removeAttribute('title');
    }
    if (genEl) genEl.textContent = '—';
    if (favBtn) favBtn.disabled = true;
    if (copyImgBtn) copyImgBtn.disabled = true;
    if (dlBtn) {
      dlBtn.disabled = true;
      dlBtn.title = 'Download active stage file';
    }
    if (revealBtn) revealBtn.disabled = true;
    const hero = document.getElementById('hist-hero-img');
    if (hero) hero.removeAttribute('src');
    if (stageWrap) stageWrap.classList.remove('has-stages');
    if (stageCol) stageCol.classList.add('hidden');
    const stRef2 = document.getElementById('lib-send-ref2-stage');
    if (stRef2) stRef2.textContent = 'Result';
    for (const s of STAGE_META) {
      const fig = document.getElementById(`hist-fig-${s.key}`);
      if (fig) fig.style.display = 'none';
    }
    if (hudBox) {
      hudBox.classList.remove('open');
      hudBox.innerHTML = `<div class="hud-strip justify-between text-[var(--fs-mut)]"><span>No generation selected</span></div><div id="hud-drawer" class="is-collapsed overflow-y-auto p-3 pr-2 text-xs font-mono text-[var(--fs-mut)] space-y-2 select-text"></div>`;
    }
    const promptTxt = document.getElementById('hist-prompt-text');
    if (promptTxt) promptTxt.value = '';
    setInspectorButtonsDisabled(true, null);
    return;
  }

  if (favBtn) favBtn.disabled = false;
  if (copyImgBtn) copyImgBtn.disabled = false;
  if (dlBtn) dlBtn.disabled = false;
  if (revealBtn) revealBtn.disabled = false;

  const specs = extractDetailSpecs(detail);
  if (timeEl) timeEl.textContent = detail.ts || '—';
  if (modelEl) {
    modelEl.textContent = formatLibraryModelLabel(specs.rawModel);
    modelEl.title = specs.rawModel;
  }
  if (genEl) genEl.textContent = `GEN #${detail.seq || '—'}`;

  if (favBtn) {
    const bm = Boolean(detail.bookmarked);
    favBtn.classList.toggle('is-fav-active', bm);
    favBtn.querySelector('.ico-bm-outline')?.classList.toggle('hidden', bm);
    favBtn.querySelector('.ico-bm-filled')?.classList.toggle('hidden', !bm);
  }

  // Full 6-stage floating pill (hide when only Result exists)
  const urls = detail.urls || {};
  let availableCount = 0;
  for (const s of STAGE_META) {
    const url = urls[s.key];
    if (url) availableCount += 1;
    const fig = document.getElementById(`hist-fig-${s.key}`);
    if (fig) fig.style.display = url ? '' : 'none';
  }
  const hasMultipleStages = availableCount > 1;
  if (stageCol) stageCol.classList.toggle('hidden', !hasMultipleStages);
  if (stageWrap) stageWrap.classList.toggle('has-stages', hasMultipleStages);

  if (!urls[activeStage]) activeStage = 'out';
  setActiveStage(activeStage);
  setInspectorButtonsDisabled(false, detail);

  // HUD Spec Strip & Accordion Drawer
  if (hudBox) {
    const p = detail.params || {};
    const regenHtml =
      detail.source_gen_id && detail.source_gen_seq
        ? `<div class="flex justify-between items-start gap-2"><span class="shrink-0">Regenerated From:</span> <button type="button" data-action="lib-jump-gen" data-id="${esc(detail.source_gen_id)}" class="fs-hud-acc hover:underline cursor-pointer text-right">GEN #${esc(detail.source_gen_seq)}</button></div>`
        : '';

    const pillsHtml = specs.pillsArr.length
      ? `
        <div class="pt-2 border-t border-[var(--fs-line-0)]">
          <div class="flex items-center justify-between text-[11px] font-semibold text-[var(--fs-text-hi)] mb-1.5">
            <span>Applied Prompt Pills</span>
            <span class="text-[10px] text-[var(--fs-mut)]">${specs.pillsArr.length} active</span>
          </div>
          <div class="flex flex-wrap gap-1.5">
            ${specs.pillsArr.map((x) => `<span class="fs-hud-chip fs-hud-acc">${esc(x)}</span>`).join('')}
          </div>
        </div>`
      : '';

    const slidersHtml = specs.sliderItems.length
      ? `
        <div class="pt-2 border-t border-[var(--fs-line-0)]">
          <div class="flex items-center justify-between text-[11px] font-semibold text-[var(--fs-text-hi)] mb-1.5">
            <span>Applied Sliders</span>
            <span class="text-[10px] text-[var(--fs-mut)]">${specs.sliderItems.length} tuned</span>
          </div>
          <div class="flex flex-wrap gap-1.5">
            ${specs.sliderItems
              .map(
                (sl) => `
              <span class="fs-hud-chip flex items-center gap-1.5">
                <span class="text-[var(--fs-text)]">${esc(sl.label)}:</span>
                <span class="fs-hud-acc font-bold">${esc(sl.value)}</span>
              </span>`,
              )
              .join('')}
          </div>
        </div>`
      : '';

    const timePart =
      specs.genTimeNum != null
        ? `<span class="hud-sep"></span><span class="text-[var(--fs-text-hi)] font-medium shrink-0">${esc(formatDuration(specs.genTimeNum))}</span>`
        : '';

    hudBox.innerHTML = `
      <div class="hud-strip justify-between cursor-pointer" role="button" tabindex="0" aria-expanded="${paramsOpen ? 'true' : 'false'}" data-action="lib-toggle-hud">
        <button type="button" data-action="lib-copy-seed" data-seed="${esc(specs.seed)}" class="hud-seed-btn flex items-center gap-1 cursor-pointer group shrink-0" title="Click to copy seed">
          <span class="text-[var(--fs-mut)] text-[9.5px] pointer-events-none select-none">SEED</span>
          <span class="font-bold fs-hud-seed-val group-hover:underline underline-offset-2 transition-colors">${esc(specs.seed)}</span>
        </button>
        <span class="hud-sep"></span>
        <div class="flex items-center gap-0.5 text-[var(--fs-text-hi)] shrink-0">
          <span class="font-bold">${esc(specs.steps)}</span><span class="text-[var(--fs-mut)] text-[9.5px]">st</span>
          <span class="text-[var(--fs-mut)] mx-0.5">·</span>
          <span class="font-bold">${esc(specs.denoise)}</span><span class="text-[var(--fs-mut)] text-[9.5px]">den</span>
          <span class="text-[var(--fs-mut)] mx-0.5">·</span>
          <span class="font-bold ${specs.hasCustomCfg ? 'fs-hud-acc' : ''}">${esc(specs.cfg)}</span><span class="text-[var(--fs-mut)] text-[9.5px]">cfg</span>
        </div>
        ${timePart}
        <svg id="hud-chevron" class="w-3.5 h-3.5 hud-chevron flex-none ml-auto text-[var(--fs-mut)] pointer-events-none transition-transform" style="${paramsOpen ? 'transform:rotate(180deg)' : ''}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>
      </div>
      <div id="hud-drawer" class="${paramsOpen ? '' : 'is-collapsed'} overflow-y-auto p-3 pr-2 text-xs font-mono text-[var(--fs-mut)] space-y-2 select-text">
        <div class="space-y-1.5">
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Output Size:</span> <span class="${specs.outputSizeStr === '—' ? 'fs-hud-v-mut' : 'fs-hud-v'}">${esc(specs.outputSizeStr)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Target Preset:</span> <span class="${specs.targetPresetStr === '—' ? 'fs-hud-v-mut' : 'fs-hud-v'}">${esc(specs.targetPresetStr)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Upscaler:</span> <span class="${p.upscale ? 'fs-hud-v' : 'fs-hud-v-mut'}">${esc(specs.upscalerStr)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">LoRA:</span> <span class="${p.lora ? 'fs-hud-v-acc break-all' : 'fs-hud-v-mut'}">${esc(specs.loraStr)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Prompt Enhance:</span> <span class="${specs.enhanceStr === '—' || specs.enhanceStr === 'Off' ? 'fs-hud-v-mut' : 'fs-hud-v'}">${esc(specs.enhanceStr)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Inpaint Mask:</span> <span class="${specs.hasMask ? 'fs-hud-v' : 'fs-hud-v-mut'}">${esc(specs.maskStr)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Extra Refs:</span> <span class="${specs.refsCount ? 'fs-hud-v' : 'fs-hud-v-mut'}">${specs.refsCount}</span></div>
          ${regenHtml}
        </div>
        ${pillsHtml}
        ${slidersHtml}
      </div>
    `;
    hudBox.classList.toggle('open', paramsOpen);
    setParamsOpen(paramsOpen, { persist: false });
    if (detail.id !== prevDetailId) {
      hudBox.classList.remove('studio-anim-in');
      void hudBox.offsetWidth;
      hudBox.classList.add('studio-anim-in');
    }
  }

  renderPromptBox();
  if (detail.id !== prevDetailId) {
    const body = document.getElementById('hist-inspector-box');
    if (body) {
      body.classList.remove('studio-anim-in');
      void body.offsetWidth;
      body.classList.add('studio-anim-in');
    }
  }
}

function setActiveStage(stage) {
  activeStage = stage;
  const hero = document.getElementById('hist-hero-img');
  const url = activeDetail?.urls?.[stage] || activeDetail?.urls?.out || '';
  if (hero) {
    hero.src = url;
    hero.classList.remove('hero-swap-anim');
    void hero.offsetWidth;
    hero.classList.add('hero-swap-anim');
  }
  for (const s of STAGE_META) {
    document.getElementById(`hist-fig-${s.key}`)?.classList.toggle('active', s.key === stage);
  }
  const meta = STAGE_META.find((s) => s.key === stage) || STAGE_META[0];
  const stRef2 = document.getElementById('lib-send-ref2-stage');
  if (stRef2) stRef2.textContent = meta.shortLabel;
  const dlBtn = document.getElementById('hist-download-btn');
  if (dlBtn) dlBtn.title = `Download ${meta.shortLabel} file`;
  const copyBtn = document.getElementById('hist-copy-img-btn');
  if (copyBtn) copyBtn.title = `Copy ${meta.shortLabel} image to clipboard`;
}

function renderPromptBox() {
  const txt = document.getElementById('hist-prompt-text');
  const btnFinal = document.getElementById('tab-prompt-final');
  const btnRaw = document.getElementById('tab-prompt-raw');
  if (btnFinal) btnFinal.classList.toggle('active', promptViewMode === 'final');
  if (btnRaw) btnRaw.classList.toggle('active', promptViewMode === 'raw');
  if (txt) {
    txt.value = activeDetail
      ? promptViewMode === 'raw'
        ? activeDetail.prompt_raw || activeDetail.prompt || ''
        : activeDetail.prompt || ''
      : '';
  }
  const copyPromptBtn = document.querySelector('#page-library [data-action="lib-copy-prompt"]');
  if (copyPromptBtn) {
    copyPromptBtn.disabled = !Boolean(txt?.value?.trim());
  }
}

function getViewerCallbacks() {
  return {
    onNav: navigateDelta,
    getNavBounds: () => {
      const idx = items.findIndex((x) => x.id === activeId);
      return {
        hasPrev: idx > 0,
        hasNext: idx >= 0 && (idx < items.length - 1 || items.length < totalFiltered),
      };
    },
    onToggleFav: () => {
      if (activeId) toggleBookmarkById(activeId);
    },
    onDelete: () => {
      if (activeId) openDeleteModal([activeId]);
    },
    onLoadEditor: () => {
      if (activeDetail) loadRecordInEditor(activeDetail);
    },
    onCopyImg: (stage) => copyStageImage(stage),
  };
}

async function copyStageImage(stage = activeStage) {
  const url = activeDetail?.urls?.[stage] || activeDetail?.urls?.out;
  if (!url) {
    showToast('No image available to copy', 'warn', 2000);
    return;
  }
  try {
    await copyImageUrlToClipboard(url);
    showToast('Image copied to clipboard', 'ok', 1800);
  } catch (err) {
    showToast(`Copy failed: ${err.message}`, 'err', 2600);
  }
}

async function openPairCompareWithDetails(itemA, itemB) {
  if (!itemA || !itemB) return;
  const fetchDetail = async (item) => {
    if (activeDetail && activeDetail.id === item.id) return activeDetail;
    try {
      return await apiFetch(`/api/library/${encodeURIComponent(item.id)}`);
    } catch {
      return null;
    }
  };
  const [detailA, detailB] = await Promise.all([fetchDetail(itemA), fetchDetail(itemB)]);
  openPairCompare(
    detailA?.urls?.out || itemA.out_url,
    `GEN #${itemA.seq}`,
    detailB?.urls?.out || itemB.out_url,
    `GEN #${itemB.seq}`,
    { detailA, detailB },
  );
}

let selectSeq = 0;

async function selectRecord(genId, { skipViewerSync = false, scrollIntoView = false } = {}) {
  if (!genId) {
    selectSeq++;
    activeId = null;
    renderInspector(null);
    return;
  }
  const mySeq = ++selectSeq;
  activeId = genId;
  if (!selectMode) {
    lastSelectedAnchorId = genId;
  }
  let activeCardEl = null;
  document.querySelectorAll('#lib-gallery-grid .lib-card').forEach((card) => {
    const isMatch = card.dataset.id === genId;
    card.classList.toggle('active', isMatch);
    if (isMatch) activeCardEl = card;
  });
  if (scrollIntoView && activeCardEl) {
    activeCardEl.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }
  try {
    const detail = await apiFetch(`/api/library/${encodeURIComponent(genId)}`);
    if (mySeq === selectSeq && activeId === genId) {
      renderInspector(detail);
      if (!skipViewerSync && isViewerOpen()) {
        const keepMode =
          getViewerMode() === 'compare' && (detail?.urls?.ref || detail?.urls?.raw) ? 'compare' : 'view';
        const keepStage = getViewerStage() || 'out';
        openLightbox(detail, keepStage, keepMode, getViewerCallbacks());
      }
    }
  } catch (err) {
    console.error('[library detail]', err);
    if (mySeq === selectSeq && activeId === genId) {
      activeId = activeDetail?.id || null;
      document.querySelectorAll('#lib-gallery-grid .lib-card').forEach((card) => {
        card.classList.toggle('active', card.dataset.id === activeId);
      });
      showToast('Failed to load generation details', 'err', 2500);
    }
  }
}

async function navigateDelta(delta, { scrollIntoView = false } = {}) {
  if (!items.length) return;
  const idx = items.findIndex((x) => x.id === activeId);
  let targetIdx = idx < 0 ? 0 : idx + delta;
  if (targetIdx >= items.length && items.length < totalFiltered && !loadingPage) {
    await fetchLibraryPage(false);
  }
  targetIdx = Math.max(0, Math.min(items.length - 1, targetIdx));
  if (items[targetIdx] && items[targetIdx].id !== activeId) {
    await selectRecord(items[targetIdx].id, { scrollIntoView });
  }
}

function navigateRow(dir) {
  if (!items.length) return;
  const cards = Array.from(document.querySelectorAll('#lib-gallery-grid .lib-card'));
  if (!cards.length) {
    navigateDelta(dir * gridCols, { scrollIntoView: true });
    return;
  }
  const curIdx = cards.findIndex((c) => c.dataset.id === activeId);
  if (curIdx < 0) {
    selectRecord(cards[0].dataset.id, { scrollIntoView: true });
    return;
  }
  const curRect = cards[curIdx].getBoundingClientRect();
  if (!curRect.width || !curRect.height) {
    navigateDelta(dir * gridCols, { scrollIntoView: true });
    return;
  }
  const curCX = curRect.left + curRect.width / 2;
  const curCY = curRect.top + curRect.height / 2;
  const rowTol = Math.max(12, curRect.height * 0.45);

  const candidates = [];
  for (let i = 0; i < cards.length; i++) {
    const r = cards[i].getBoundingClientRect();
    const cy = r.top + r.height / 2;
    const dy = dir > 0 ? cy - curCY : curCY - cy;
    if (dy > rowTol) {
      candidates.push({ card: cards[i], dy, dx: Math.abs(r.left + r.width / 2 - curCX) });
    }
  }
  if (!candidates.length) return;
  const minDy = Math.min(...candidates.map((c) => c.dy));
  const rowBand = candidates.filter((c) => c.dy <= minDy + rowTol);
  rowBand.sort((a, b) => a.dx - b.dx);
  const targetId = rowBand[0].card.dataset.id;
  if (targetId && targetId !== activeId) {
    selectRecord(targetId, { scrollIntoView: true });
  }
}

let fetchSeq = 0;

async function fetchLibraryPage(
  reset = false,
  { background = false, preferredActiveId = null, preserveLoadedCount = false, _retriedStale = false } = {},
) {
  if (!reset && loadingPage) return;
  if (!reset && items.length >= totalFiltered && totalFiltered > 0) return;

  if (reset && !background) {
    clearCmpPickTimer();
    selectedIds.clear();
    cmpPickedIds = [];
    selectMode = false;
    cmpPickMode = false;
    lastSelectedAnchorId = null;
  }

  const gridElForScroll = document.getElementById('lib-gallery-grid');
  const prevScrollTop = reset && preserveLoadedCount ? gridElForScroll?.scrollTop ?? 0 : 0;

  const mySeq = ++fetchSeq;
  loadingPage = true;
  const spinEl = document.getElementById('lib-loading-spinner');
  if (spinEl) {
    spinEl.classList.remove('hidden');
    spinEl.classList.add('flex');
  }

  const targetLimit =
    reset && (background || preserveLoadedCount) ? Math.max(PAGE_SIZE, items.length) : PAGE_SIZE;
  const buildQs = (offset, limit) => {
    const qs = new URLSearchParams({
      offset: String(offset),
      limit: String(limit),
      bookmarked: filterBookmarked ? '1' : '0',
      model: filterModel,
      lora: filterLora,
    });
    if (filterQuery.trim()) qs.set('q', filterQuery.trim());
    return qs;
  };

  try {
    const firstLimit = Math.min(200, targetLimit);
    const firstOffset = reset ? 0 : items.length;
    const res = await apiFetch(`/api/library?${buildQs(firstOffset, firstLimit).toString()}`);
    if (mySeq !== fetchSeq) return;
    totalFiltered = res.total || 0;
    totalAll = res.total_all || 0;
    bookmarkedCount = res.bookmarked_count || 0;
    modelsList = res.models || [];
    lorasList = res.loras || [];

    if (reset && !_retriedStale) {
      let staleCleared = false;
      if (filterModel !== 'all' && modelsList.length > 0 && !modelsList.includes(filterModel)) {
        filterModel = 'all';
        staleCleared = true;
      }
      if (filterLora !== 'all' && filterLora !== '__none__' && !lorasList.includes(filterLora)) {
        filterLora = 'all';
        staleCleared = true;
      }
      if (staleCleared) {
        loadingPage = false;
        return fetchLibraryPage(true, { background, preferredActiveId, preserveLoadedCount, _retriedStale: true });
      }
    }

    if (reset) {
      const fetched = [...(res.items || [])];
      while (fetched.length < totalFiltered && fetched.length < targetLimit) {
        const chunkLimit = Math.min(200, targetLimit - fetched.length);
        const nextRes = await apiFetch(`/api/library?${buildQs(fetched.length, chunkLimit).toString()}`);
        if (mySeq !== fetchSeq) return;
        const batch = nextRes.items || [];
        if (!batch.length) break;
        const seen = new Set(fetched.map((x) => x.id));
        for (const it of batch) {
          if (!seen.has(it.id)) fetched.push(it);
        }
      }
      items = fetched;
    } else {
      const existing = new Set(items.map((x) => x.id));
      for (const it of res.items || []) {
        if (!existing.has(it.id)) items.push(it);
      }
    }

    updateFilterUI();
    renderGalleryGrid();
    if (reset) {
      const grid = document.getElementById('lib-gallery-grid');
      if (grid) {
        if (preserveLoadedCount) {
          grid.scrollTop = prevScrollTop;
        }
        grid.classList.remove('lib-fade-in');
        void grid.offsetWidth;
        grid.classList.add('lib-fade-in');
      }
    }

    if (reset) {
      const targetId =
        preferredActiveId && items.some((x) => x.id === preferredActiveId)
          ? preferredActiveId
          : activeId && items.some((x) => x.id === activeId)
            ? activeId
            : null;
      if (!targetId) {
        if (background && activeId) {
          /* keep current Inspector selection */
        } else if (items[0]) {
          await selectRecord(items[0].id, { skipViewerSync: background, scrollIntoView: false });
        } else {
          renderInspector(null);
          if (isViewerOpen()) closeViewer();
        }
      } else {
        await selectRecord(targetId, { skipViewerSync: background, scrollIntoView: false });
      }
    }
  } catch (err) {
    console.error('[library fetch]', err);
  } finally {
    if (mySeq === fetchSeq) {
      loadingPage = false;
      if (spinEl) {
        spinEl.classList.add('hidden');
        spinEl.classList.remove('flex');
      }
    }
  }
}

const bookmarkInFlight = new Set();

async function toggleBookmarkById(genId) {
  if (!genId || bookmarkInFlight.has(genId)) return;
  bookmarkInFlight.add(genId);
  try {
    const item = items.find((x) => x.id === genId);
    const prevBookmarked = Boolean(item ? item.bookmarked : activeDetail?.id === genId ? activeDetail.bookmarked : false);
    const res = await apiFetch(`/api/library/${encodeURIComponent(genId)}/bookmark`, { method: 'POST' });
    const nextBookmarked = Boolean(res.bookmarked);
    if (item) item.bookmarked = nextBookmarked;
    if (prevBookmarked !== nextBookmarked) {
      bookmarkedCount += nextBookmarked ? 1 : -1;
      if (bookmarkedCount < 0) bookmarkedCount = 0;
    }

    if (filterBookmarked && !nextBookmarked) {
      const idx = items.findIndex((x) => x.id === genId);
      const neighbor = idx >= 0 ? items[idx + 1] || items[idx - 1] || null : null;
      if (idx >= 0) {
        items = items.filter((x) => x.id !== genId);
        totalFiltered = Math.max(0, totalFiltered - 1);
      }
      selectedIds.delete(genId);
      cmpPickedIds = cmpPickedIds.filter((x) => x !== genId);
      if (activeId === genId) {
        if (neighbor) await selectRecord(neighbor.id);
        else {
          renderInspector(null);
          if (isViewerOpen()) closeViewer();
        }
      }
      updateFilterUI();
      renderGalleryGrid();
    } else {
      if (activeDetail && activeDetail.id === genId) {
        activeDetail.bookmarked = nextBookmarked;
        renderInspector(activeDetail);
        if (isViewerOpen()) updateViewerDetail(activeDetail);
      }
      const card = document.querySelector(`#lib-gallery-grid .lib-card[data-id="${CSS.escape(genId)}"]`);
      if (card) card.classList.toggle('is-fav', nextBookmarked);
      updateFilterUI();
      updateModeButtons();
    }
  } catch (err) {
    showToast(`Bookmark failed: ${err.message}`, 'err', 3000);
  } finally {
    bookmarkInFlight.delete(genId);
  }
}

async function batchBookmarkSelected() {
  const ids = Array.from(selectedIds);
  if (!ids.length) return;
  const targetState = !areAllSelectedBookmarked();
  try {
    await apiFetch('/api/library/bookmark', {
      method: 'POST',
      json: { ids, bookmarked: targetState },
    });
    let delta = 0;
    const idSet = new Set(ids);
    for (const it of items) {
      if (idSet.has(it.id) && Boolean(it.bookmarked) !== targetState) {
        it.bookmarked = targetState;
        delta += targetState ? 1 : -1;
      }
    }
    bookmarkedCount = Math.max(0, bookmarkedCount + delta);
    if (activeDetail && idSet.has(activeDetail.id)) {
      activeDetail.bookmarked = targetState;
      renderInspector(activeDetail);
      if (isViewerOpen()) updateViewerDetail(activeDetail);
    }
    if (filterBookmarked && !targetState) {
      items = items.filter((x) => !idSet.has(x.id));
      totalFiltered = Math.max(0, totalFiltered - ids.length);
      selectedIds.clear();
      selectMode = false;
      if (!items.some((x) => x.id === activeId)) {
        if (items[0]) await selectRecord(items[0].id);
        else renderInspector(null);
      }
    }
    updateFilterUI();
    renderGalleryGrid();
    showToast(
      targetState ? `Bookmarked ${ids.length} generation(s)` : `Removed bookmark from ${ids.length} generation(s)`,
      'ok',
      2200,
    );
  } catch (err) {
    showToast(`Bookmark update failed: ${err.message}`, 'err', 3200);
  }
}

let deleteModalPrevFocus = null;

function openDeleteModal(ids) {
  if (!ids.length) return;
  const wasOpen = deleteModalOpen;
  if (!wasOpen) {
    deleteModalPrevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  pendingDeleteIds = [...ids];
  deleteModalOpen = true;
  if (!wasOpen) lockPageScroll();
  const modal = document.getElementById('delete-confirm-modal');
  const badge = document.getElementById('del-modal-badge');
  const title = document.getElementById('del-modal-title');
  const desc = document.getElementById('del-modal-desc');
  const btn = document.getElementById('del-modal-confirm-btn');

  if (ids.length === 1) {
    const it = items.find((x) => x.id === ids[0]);
    if (badge) badge.textContent = `GEN #${it?.seq || '—'}`;
    if (title) title.textContent = 'Remove this generation?';
    if (desc) desc.textContent = 'The rendered image and its saved parameters will be permanently deleted from Library.';
    if (btn) btn.textContent = 'Delete Record';
  } else {
    if (badge) badge.textContent = `${ids.length} SELECTED`;
    if (title) title.textContent = `Remove ${ids.length} generations?`;
    if (desc) desc.textContent = 'Selected renders and their metadata will be permanently deleted (original reference files are preserved).';
    if (btn) btn.textContent = `Delete ${ids.length} Records`;
  }
  modal?.classList.add('is-open');
  setTimeout(() => document.querySelector('#delete-confirm-modal [data-action="lib-delete-cancel"]')?.focus(), 20);
}

function closeDeleteModal() {
  const wasOpen = deleteModalOpen;
  deleteModalOpen = false;
  pendingDeleteIds = [];
  document.getElementById('delete-confirm-modal')?.classList.remove('is-open');
  if (wasOpen) unlockPageScroll();
  const prev = deleteModalPrevFocus;
  deleteModalPrevFocus = null;
  if (prev?.isConnected) {
    try {
      prev.focus({ preventScroll: true });
    } catch (_) {}
  }
}

async function confirmDelete() {
  if (!pendingDeleteIds.length) return;
  const ids = [...pendingDeleteIds];
  const idSet = new Set(ids);
  const viewerWasOpen = isViewerOpen();
  let preferredNeighborId = null;

  if (activeId && idSet.has(activeId)) {
    const idx = items.findIndex((x) => x.id === activeId);
    if (idx >= 0) {
      for (let i = idx + 1; i < items.length; i++) {
        if (!idSet.has(items[i].id)) {
          preferredNeighborId = items[i].id;
          break;
        }
      }
      if (!preferredNeighborId) {
        for (let i = idx - 1; i >= 0; i--) {
          if (!idSet.has(items[i].id)) {
            preferredNeighborId = items[i].id;
            break;
          }
        }
      }
    }
  }

  closeDeleteModal();
  try {
    const res = await apiFetch('/api/library/delete', { method: 'POST', json: { ids } });
    ids.forEach((id) => selectedIds.delete(id));
    if (selectMode && selectedIds.size === 0) selectMode = false;
    showToast(`Deleted ${res.deleted} record(s)`, 'ok', 2500);
    await fetchLibraryPage(true, { preferredActiveId: preferredNeighborId, preserveLoadedCount: true });
    if (viewerWasOpen && items.length === 0) {
      closeViewer();
    }
  } catch (err) {
    showToast(`Delete failed: ${err.message}`, 'err', 3500);
  }
}

async function jumpToGeneration(targetId) {
  if (!targetId) return;
  let attempts = 0;
  while (!items.some((x) => x.id === targetId) && items.length < totalFiltered && attempts < 15) {
    attempts += 1;
    const prevLen = items.length;
    await fetchLibraryPage(false);
    if (items.length <= prevLen) break;
  }
  if (items.some((x) => x.id === targetId)) {
    await selectRecord(targetId, { scrollIntoView: true });
    return;
  }
  await selectRecord(targetId);
  if (isAnyFilterActive()) {
    showToast('Opened in Inspector (hidden by active gallery filters)', 'info', 3000);
  }
}

export function loadLibraryData({ background = false } = {}) {
  fetchLibraryPage(true, { background });
}

export async function handleLibraryAction(action, el, ev) {
  switch (action) {
    case 'lib-refresh': {
      el?.classList.remove('is-spinning');
      void el?.offsetWidth;
      el?.classList.add('is-spinning');
      setTimeout(() => el?.classList.remove('is-spinning'), 520);
      await fetchLibraryPage(true);
      showToast(`Library refreshed (${totalFiltered} records)`, 'info', 1600);
      return;
    }

    case 'lib-density':
      setGridDensity(el.dataset.cols);
      return;

    case 'lib-view-mode':
      setViewMode(el.dataset.view);
      return;

    case 'lib-fit-mode':
      setFitMode(el.dataset.fit);
      return;

    case 'lib-toggle-hud': {
      if (ev?.target?.closest('[data-action="lib-copy-seed"]')) return;
      if (!activeDetail) return;
      setParamsOpen(!paramsOpen);
      return;
    }

    case 'lib-filter-all':
      filterBookmarked = false;
      return fetchLibraryPage(true);

    case 'lib-filter-fav':
      filterBookmarked = !filterBookmarked;
      return fetchLibraryPage(true);

    case 'lib-filter-model':
      filterModel = el.dataset.value || 'all';
      closeAllDropdowns();
      return fetchLibraryPage(true);

    case 'lib-filter-lora':
      filterLora = el.dataset.value || 'all';
      closeAllDropdowns();
      return fetchLibraryPage(true);

    case 'lib-reset-filters':
      filterBookmarked = false;
      filterModel = 'all';
      filterLora = 'all';
      filterQuery = '';
      {
        const sIn = document.getElementById('lib-search-input');
        if (sIn) sIn.value = '';
      }
      return fetchLibraryPage(true);

    case 'lib-card-fav':
      ev?.stopPropagation();
      return toggleBookmarkById(el.dataset.id);

    case 'lib-card-click': {
      const id = el.dataset.id;
      if (!id) return;

      if (cmpPickMode) {
        const idx = cmpPickedIds.indexOf(id);
        if (idx >= 0) {
          if (cmpPickedIds.length >= 2) return;
          cmpPickedIds.splice(idx, 1);
          syncCardSelectionStates();
          return;
        }
        if (cmpPickedIds.length >= 2) return;
        cmpPickedIds.push(id);
        syncCardSelectionStates();
        if (cmpPickedIds.length === 2) {
          const [idA, idB] = cmpPickedIds;
          const a = items.find((x) => x.id === idA);
          const b = items.find((x) => x.id === idB);
          clearCmpPickTimer();
          cmpPickTimer = setTimeout(() => {
            cmpPickTimer = null;
            cmpPickMode = false;
            cmpPickedIds = [];
            syncCardSelectionStates();
            if (state.activeTab === 'library' && a && b) {
              openPairCompareWithDetails(a, b);
            }
          }, 220);
        }
        return;
      }

      if (ev?.shiftKey) {
        if (!selectMode) selectMode = true;
        const anchorId = lastSelectedAnchorId || activeId || id;
        const aIdx = items.findIndex((x) => x.id === anchorId);
        const bIdx = items.findIndex((x) => x.id === id);
        if (aIdx >= 0 && bIdx >= 0) {
          const start = Math.min(aIdx, bIdx);
          const end = Math.max(aIdx, bIdx);
          for (let i = start; i <= end; i++) {
            selectedIds.add(items[i].id);
          }
        } else {
          selectedIds.add(id);
        }
        lastSelectedAnchorId = id;
        syncCardSelectionStates();
        return;
      }

      if (selectMode) {
        if (selectedIds.has(id)) selectedIds.delete(id);
        else selectedIds.add(id);
        lastSelectedAnchorId = id;
        syncCardSelectionStates();
        return;
      }

      // Ctrl+Click instant compare against currently active card
      if (ev?.ctrlKey && activeDetail && activeDetail.id !== id) {
        const curItem = items.find((x) => x.id === activeDetail.id) || { id: activeDetail.id, seq: activeDetail.seq, out_url: activeDetail.urls?.out };
        const other = items.find((x) => x.id === id);
        if (other) {
          await openPairCompareWithDetails(curItem, other);
          return;
        }
      }

      el.focus?.({ preventScroll: true });
      lastSelectedAnchorId = id;
      if (id === activeId && activeDetail?.id === id) return;
      return selectRecord(id);
    }

    case 'lib-toggle-select':
      selectMode = !selectMode;
      if (!selectMode) {
        selectedIds.clear();
        lastSelectedAnchorId = null;
      } else {
        clearCmpPickTimer();
        cmpPickMode = false;
        cmpPickedIds = [];
      }
      syncCardSelectionStates();
      return;

    case 'lib-select-all':
      if (!selectMode) selectMode = true;
      for (const it of items) selectedIds.add(it.id);
      syncCardSelectionStates();
      return;

    case 'lib-select-invert': {
      if (!selectMode) selectMode = true;
      const next = new Set();
      for (const it of items) {
        if (!selectedIds.has(it.id)) next.add(it.id);
      }
      selectedIds.clear();
      next.forEach((id) => selectedIds.add(id));
      syncCardSelectionStates();
      return;
    }

    case 'lib-batch-bookmark':
      return batchBookmarkSelected();

    case 'lib-toggle-cmp2':
      clearCmpPickTimer();
      cmpPickMode = !cmpPickMode;
      cmpPickedIds = [];
      if (cmpPickMode) {
        selectMode = false;
        selectedIds.clear();
        lastSelectedAnchorId = null;
      }
      syncCardSelectionStates();
      return;

    case 'lib-cancel-cmp2':
      clearCmpPickTimer();
      cmpPickMode = false;
      cmpPickedIds = [];
      syncCardSelectionStates();
      return;

    case 'lib-delete-open': {
      const targets = selectMode && selectedIds.size > 0
        ? Array.from(selectedIds)
        : activeId
          ? [activeId]
          : [];
      if (!targets.length) {
        showToast('Select a generation to delete', 'info', 2000);
        return;
      }
      openDeleteModal(targets);
      return;
    }

    case 'lib-delete-backdrop':
      if (ev?.target === el) closeDeleteModal();
      return;

    case 'lib-delete-cancel':
      closeDeleteModal();
      return;

    case 'lib-delete-confirm':
      return confirmDelete();

    case 'lib-toggle-current-fav':
      return toggleBookmarkById(activeId);

    case 'lib-stage':
      setActiveStage(el.dataset.stage || 'out');
      setInspectorButtonsDisabled(!activeDetail, activeDetail);
      return;

    case 'lib-open-viewer':
      if (activeDetail) openLightbox(activeDetail, activeStage, 'view', getViewerCallbacks());
      return;

    case 'lib-open-compare':
      if (activeDetail) openLightbox(activeDetail, activeStage, 'compare', getViewerCallbacks());
      return;

    case 'lib-jump-gen':
      if (el.dataset.id) {
        await jumpToGeneration(el.dataset.id);
      }
      return;

    case 'lib-copy-seed':
      ev?.stopPropagation();
      if (el.dataset.seed && el.dataset.seed !== '—') {
        try {
          await navigator.clipboard.writeText(el.dataset.seed);
          showToast(`Seed ${el.dataset.seed} copied`, 'ok', 1800);
        } catch {
          showToast('Clipboard access denied', 'err', 2200);
        }
      }
      return;

    case 'lib-prompt-mode': {
      const nextMode = el.dataset.mode === 'raw' ? 'raw' : 'final';
      if (nextMode === promptViewMode) return;
      promptViewMode = nextMode;
      renderPromptBox();
      const txt = document.getElementById('hist-prompt-text');
      if (txt) {
        txt.classList.remove('studio-anim-in');
        void txt.offsetWidth;
        txt.classList.add('studio-anim-in');
      }
      return;
    }

    case 'lib-copy-prompt': {
      const txt = document.getElementById('hist-prompt-text')?.value || '';
      if (!txt) return;
      try {
        await navigator.clipboard.writeText(txt);
        showToast('Prompt copied to clipboard', 'ok', 1800);
      } catch {
        showToast('Clipboard access denied', 'err', 2200);
      }
      return;
    }

    case 'lib-send-ref':
      if (!activeDetail?.urls?.ref) {
        showToast('This record has no reference image', 'warn', 2200);
        return;
      }
      if (state.isDirty || state.editDirty || state.canvasHasImage) {
        const ok = await showConfirmModal({
          title: 'Replace canvas image?',
          message: 'Sending this reference image will overwrite your current canvas and mask.',
          confirmLabel: 'Replace Canvas',
          kicker: 'Overwrite Workspace',
          danger: false,
        });
        if (!ok) return;
      }
      await sendImageToCanvas(activeDetail.urls.ref, {
        sourceId: activeDetail.id,
        toastMsg: 'Reference sent to canvas',
      });
      return;

    case 'lib-send-out':
      if (!activeDetail?.urls?.out) {
        showToast('No result image available', 'warn', 2200);
        return;
      }
      if (state.isDirty || state.editDirty || state.canvasHasImage) {
        const ok = await showConfirmModal({
          title: 'Replace canvas image?',
          message: 'Sending this result image will overwrite your current canvas and mask.',
          confirmLabel: 'Replace Canvas',
          kicker: 'Overwrite Workspace',
          danger: false,
        });
        if (!ok) return;
      }
      await sendImageToCanvas(activeDetail.urls.out, {
        sourceId: activeDetail.id,
        toastMsg: 'Result sent to canvas',
      });
      return;

    case 'lib-send-mask':
      if (!activeDetail?.urls?.mask) {
        showToast('This generation has no saved mask', 'warn', 2200);
        return;
      }
      await sendMaskToCanvas(activeDetail.urls.mask, {
        fallbackImageUrl: activeDetail.urls.ref || activeDetail.urls.out || null,
        sourceId: activeDetail.id,
      });
      return;

    case 'lib-send-prompt':
      if (!activeDetail) return;
      sendPromptToEditor({
        promptRaw: activeDetail.prompt_raw || '',
        finalPrompt: activeDetail.prompt || '',
      });
      return;

    case 'lib-send-ref2': {
      const url = activeDetail?.urls?.[activeStage] || activeDetail?.urls?.out || null;
      if (!url) {
        showToast('No image available to use as Ref 2', 'warn', 2200);
        return;
      }
      await sendRef2ToEditor(url);
      return;
    }

    case 'lib-download': {
      const url = activeDetail?.urls?.[activeStage] || activeDetail?.urls?.out || null;
      if (!url) {
        showToast('No image available to download', 'warn', 2200);
        return;
      }
      const sep = url.includes('?') ? '&' : '?';
      const dlUrl = `${url}${sep}download=1&seq=${encodeURIComponent(activeDetail?.seq || 0)}`;
      try {
        const resp = await fetch(dlUrl);
        if (!resp.ok) {
          throw new Error(resp.status === 404 ? 'File no longer exists on disk' : `HTTP ${resp.status}`);
        }
        const blob = await resp.blob();
        const disp = resp.headers.get('Content-Disposition') || '';
        const fnMatch = disp.match(/filename="([^"]+)"/i);
        const dlName = fnMatch ? fnMatch[1] : `noframe_gen_${activeDetail?.seq || 0}.png`;
        const objUrl = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = objUrl;
        a.download = dlName;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
      } catch (err) {
        showToast(`Download failed: ${err.message}`, 'err', 3200);
      }
      return;
    }

    case 'lib-load-editor':
      if (!activeDetail) return;
      if (state.isDirty || state.editDirty || state.canvasHasImage) {
        const ok = await showConfirmModal({
          title: 'Replace current editor workspace?',
          message: 'Loading this generation will overwrite your current canvas, mask, prompt, and references.',
          confirmLabel: 'Load in Editor',
          kicker: 'Overwrite Workspace',
          danger: false,
        });
        if (!ok) return;
      }
      await loadRecordInEditor(activeDetail);
      return;

    case 'lib-regenerate': {
      if (!activeDetail?.id) {
        showToast('Select a generation first to regenerate', 'info', 2000);
        return;
      }
      const targetId = activeDetail.id;
      const comfyCheck = await ensureComfyBackendOrPrompt({
        actionLabel: 'regenerate this image',
        confirmLabel: 'Start & Regenerate',
      });
      if (!comfyCheck?.ready) {
        if (!comfyCheck?.cancelled) {
          showToast(comfyCheck?.error || 'ComfyUI is offline', 'err', 3500);
        }
        return;
      }
      const btn = el;
      const svg = btn?.querySelector('svg');
      if (btn) {
        btn.disabled = true;
        btn.classList.add('is-regenerating');
      }
      try {
        const res = await apiFetch(`/api/library/${encodeURIComponent(targetId)}/regenerate`, {
          method: 'POST',
        });
        const pos = res?.position ?? 1;
        if (svg) {
          svg.classList.remove('fs-spin-ccw-once');
          void svg.offsetWidth;
          svg.classList.add('fs-spin-ccw-once');
        }
        showToast(
          pos > 1 ? `Regeneration queued (#${pos}, new seed)` : 'Regeneration started (new seed)',
          'ok',
          2600,
        );
      } catch (err) {
        if (err.status === 409) {
          showToast(err.message || 'Cannot regenerate: original input file was deleted from disk', 'err', 4200);
        } else {
          showToast(`Regenerate failed: ${err.message}`, 'err', 3500);
        }
      } finally {
        if (btn) {
          btn.classList.remove('is-regenerating');
          btn.disabled = !activeDetail?.id;
        }
      }
      return;
    }

    case 'lib-copy-img':
      return copyStageImage(activeStage);

    case 'lib-reveal': {
      if (!activeDetail?.id) return;
      const kind = activeDetail?.urls?.[activeStage] ? activeStage : 'out';
      try {
        await apiFetch(`/api/library/${encodeURIComponent(activeDetail.id)}/reveal?kind=${encodeURIComponent(kind)}`, {
          method: 'POST',
        });
      } catch (err) {
        showToast(`Reveal failed: ${err.message}`, 'err', 3000);
      }
      return;
    }

    default:
      return;
  }
}

export function isDeleteModalOpen() {
  return deleteModalOpen;
}

export function handleLibraryKey(ev) {
  if (deleteModalOpen) {
    if (ev.key === 'Escape') {
      ev.preventDefault();
      closeDeleteModal();
      return true;
    }
    if (ev.key === 'Enter') {
      const ae = document.activeElement;
      if (ae && ae.dataset?.action === 'lib-delete-cancel') {
        ev.preventDefault();
        closeDeleteModal();
        return true;
      }
      ev.preventDefault();
      confirmDelete();
      return true;
    }
    if (ev.key === ' ') {
      const modal = document.getElementById('delete-confirm-modal');
      if (!modal?.contains(document.activeElement)) {
        ev.preventDefault();
      }
      return true;
    }
    if (ev.key === 'Tab') {
      const cancelBtn = document.querySelector('#delete-confirm-modal [data-action="lib-delete-cancel"]');
      const okBtn = document.getElementById('del-modal-confirm-btn');
      if (cancelBtn && okBtn) {
        ev.preventDefault();
        if (document.activeElement === cancelBtn) okBtn.focus();
        else cancelBtn.focus();
      }
      return true;
    }
    return true;
  }
  if (ev.key === 'Escape' && (cmpPickMode || selectMode)) {
    ev.preventDefault();
    clearCmpPickTimer();
    cmpPickMode = false;
    cmpPickedIds = [];
    selectMode = false;
    selectedIds.clear();
    lastSelectedAnchorId = null;
    syncCardSelectionStates();
    return true;
  }
  if (ev.ctrlKey || ev.metaKey || ev.altKey) {
    return false;
  }
  if (ev.key === 'ArrowLeft') {
    ev.preventDefault();
    navigateDelta(-1, { scrollIntoView: true });
    return true;
  }
  if (ev.key === 'ArrowRight') {
    ev.preventDefault();
    navigateDelta(1, { scrollIntoView: true });
    return true;
  }
  if (ev.key === 'ArrowUp') {
    ev.preventDefault();
    navigateRow(-1);
    return true;
  }
  if (ev.key === 'ArrowDown') {
    ev.preventDefault();
    navigateRow(1);
    return true;
  }
  if (
    (ev.key === ' ' || ev.key === 'Enter') &&
    activeDetail &&
    !selectMode &&
    !cmpPickMode &&
    !ev.target?.closest?.('button, a, [role="button"], input, select, textarea')
  ) {
    ev.preventDefault();
    openLightbox(activeDetail, activeStage, 'view', getViewerCallbacks());
    return true;
  }
  for (const s of STAGE_META) {
    if (activeDetail && (ev.code === `Digit${s.hotkey}` || ev.key === s.hotkey)) {
      if (s.key === 'out' || activeDetail.urls?.[s.key]) {
        ev.preventDefault();
        setActiveStage(s.key);
        setInspectorButtonsDisabled(false, activeDetail);
        return true;
      }
    }
  }
  if ((ev.code === 'KeyC' || ev.key === 'c' || ev.key === 'C') && activeDetail) {
    if (activeDetail.urls?.ref || activeDetail.urls?.raw) {
      openLightbox(activeDetail, activeStage, 'compare', getViewerCallbacks());
    } else {
      showToast('This generation has no reference or pre-upscale image to compare', 'info', 2200);
    }
    return true;
  }
  if ((ev.code === 'KeyB' || ev.key === 'b' || ev.key === 'B') && activeId) {
    toggleBookmarkById(activeId);
    return true;
  }
  if (ev.key === 'Delete') {
    const targets = selectMode && selectedIds.size > 0 ? Array.from(selectedIds) : activeId ? [activeId] : [];
    if (targets.length) openDeleteModal(targets);
    return true;
  }
  return false;
}

export function initLibrary() {
  try {
    const savedCols = Number(localStorage.getItem(STORAGE_COLS_KEY));
    if ([4, 6, 8].includes(savedCols)) setGridDensity(savedCols, { persist: false });
    const savedView = localStorage.getItem(STORAGE_VIEW_KEY);
    if (savedView === 'grid' || savedView === 'date' || savedView === 'list') {
      setViewMode(savedView, { persist: false, rerender: false });
    } else {
      setViewMode('grid', { persist: false, rerender: false });
    }
    const savedFit = localStorage.getItem(STORAGE_FIT_KEY);
    if (savedFit === 'fit' || savedFit === 'crop') setFitMode(savedFit, { persist: false });
    const savedParams = localStorage.getItem(STORAGE_PARAMS_KEY);
    if (savedParams === '1') paramsOpen = true;
  } catch {
    /* ignore */
  }
  setParamsOpen(paramsOpen, { persist: false });

  const searchEl = document.getElementById('lib-search-input');
  if (searchEl) {
    searchEl.addEventListener('input', () => {
      filterQuery = searchEl.value || '';
      clearTimeout(searchDebounceTimer);
      searchDebounceTimer = setTimeout(() => {
        fetchLibraryPage(true);
      }, 220);
    });
    searchEl.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape') {
        if (searchEl.value) {
          ev.stopPropagation();
          searchEl.value = '';
          filterQuery = '';
          clearTimeout(searchDebounceTimer);
          fetchLibraryPage(true);
        } else {
          searchEl.blur();
        }
      }
    });
  }

  const sentinel = document.getElementById('lib-scroll-sentinel');
  const grid = document.getElementById('lib-gallery-grid');
  if (grid) {
    grid.addEventListener('dblclick', async (ev) => {
      if (selectMode || cmpPickMode || ev.shiftKey || ev.ctrlKey) return;
      if (ev.target?.closest?.('.lib-fav-btn')) return;
      const card = ev.target?.closest?.('.lib-card');
      const id = card?.dataset?.id;
      if (!id) return;
      if (activeDetail?.id !== id) {
        await selectRecord(id);
      }
      if (activeDetail?.id === id) {
        openLightbox(activeDetail, activeStage, 'view', getViewerCallbacks());
      }
    });
  }
  if (sentinel && grid && 'IntersectionObserver' in window) {
    sentinelObserver = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting) && items.length > 0 && items.length < totalFiltered) {
          fetchLibraryPage(false);
        }
      },
      { root: grid, rootMargin: '120px' },
    );
    sentinelObserver.observe(sentinel);
  }
}
