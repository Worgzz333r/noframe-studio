/**
 * NoFrame Studio — Library tab (Gallery, Filters, Infinite Scroll, HUD Inspector, Compare Pick-2, Delete Modal).
 */
import { apiFetch } from './api.js';
import { closeAllDropdowns, esc, showToast, formatDuration, copyImageUrlToClipboard, lockPageScroll, unlockPageScroll } from './dom.js';
import { state } from './state.js';
import { openLightbox, openPairCompare, isViewerOpen, getViewerMode } from './viewer.js';
import { sendImageToCanvas, sendMaskToCanvas, loadRecordInEditor } from './edit.js';
import { ensureComfyBackendOrPrompt } from './settings.js';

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

let activeId = null;
let activeDetail = null;
let activeStage = 'out';
let promptViewMode = 'final'; // 'final' | 'raw'

let selectMode = false;
const selectedIds = new Set();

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

  if (allBtn) {
    allBtn.className = !filterBookmarked
      ? 'shrink-0 px-2.5 h-[28px] rounded-full text-xs font-medium bg-[var(--fs-card-2)] border border-[var(--fs-acc)] text-[var(--fs-acc)] shadow-sm transition-all flex items-center'
      : 'shrink-0 px-2.5 h-[28px] rounded-full text-xs font-medium bg-[var(--fs-field)] border border-[var(--fs-line)] text-[var(--fs-mut)] hover:text-[var(--fs-text)] transition-all flex items-center';
  }
  if (favBtn) {
    favBtn.className = filterBookmarked
      ? 'shrink-0 px-2.5 h-[28px] rounded-full text-xs font-medium bg-amber-400/15 border border-amber-400/60 text-amber-300 shadow-sm transition-all flex items-center gap-1'
      : 'shrink-0 px-2.5 h-[28px] rounded-full text-xs font-medium bg-[var(--fs-field)] border border-[var(--fs-line)] text-[var(--fs-mut)] hover:text-[var(--fs-text)] hover:border-[var(--fs-line-2)] transition-all flex items-center gap-1';
  }
  if (resetBtn) {
    resetBtn.classList.toggle('is-hidden', !isAnyFilterActive());
  }

  // Model dropdown
  const mMenu = document.getElementById('select-lib-model-menu');
  const mTxt = document.getElementById('selected-lib-model-text');
  if (mTxt) mTxt.textContent = filterModel === 'all' ? 'All models' : filterModel;
  if (mMenu) {
    const opts = [
      { v: 'all', l: 'All models' },
      ...modelsList.map((m) => ({ v: m, l: m })),
    ];
    mMenu.innerHTML = opts
      .map(
        (o) =>
          `<div class="select-opt ${filterModel === o.v ? 'selected' : ''}" data-action="lib-filter-model" data-value="${esc(o.v)}">${esc(o.l)}</div>`
      )
      .join('');
  }

  // LoRA dropdown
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
          `<div class="select-opt ${filterLora === o.v ? 'selected' : ''}" data-action="lib-filter-lora" data-value="${esc(o.v)}">${esc(o.l)}</div>`
      )
      .join('');
  }
}

function setGridDensity(cols) {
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
    const btn = document.getElementById(`grid-btn-${c}`);
    if (!btn) continue;
    btn.className =
      c === gridCols
        ? 'px-2 py-0.5 rounded bg-[var(--fs-card-2)] text-[var(--fs-acc)] font-bold transition-all shadow-sm'
        : 'px-2 py-0.5 rounded text-[var(--fs-mut)] hover:text-white transition-all';
  }
  if (changed) maybeLoadMoreIfUnderfilled();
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

function updateModeButtons() {
  const grid = document.getElementById('lib-gallery-grid');
  if (grid) {
    grid.classList.toggle('is-select-mode', selectMode);
    grid.classList.toggle('is-cmp-pick-mode', cmpPickMode);
  }

  const selTxt = document.getElementById('btn-lib-select-text');
  if (selTxt) selTxt.textContent = selectMode ? `Done (${selectedIds.size})` : 'Select';

  const delTxt = document.getElementById('btn-batch-delete-text');
  if (delTxt) {
    delTxt.textContent = selectMode && selectedIds.size > 0 ? `Delete (${selectedIds.size})` : 'Delete';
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

  return `
    <div class="${cls}" data-action="lib-card-click" data-id="${esc(it.id)}">
      <button type="button" data-action="lib-card-fav" data-id="${esc(it.id)}" class="lib-fav-btn" title="Toggle bookmark">
        <svg class="ico-bm-outline w-3 h-3 pointer-events-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"></path></svg>
        <svg class="ico-bm-filled w-3 h-3 pointer-events-none" viewBox="0 0 24 24" fill="currentColor"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"></path></svg>
      </button>
      <img src="${esc(it.thumb_url)}" loading="lazy" decoding="async" alt="GEN #${esc(it.seq)}" class="w-full h-full object-cover">
      <span class="lib-check" aria-hidden="true">${checkContent}</span>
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

  // Remove old cards only (preserve empty state & sentinel)
  grid.querySelectorAll('.lib-card').forEach((n) => n.remove());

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
    const frag = document.createRange().createContextualFragment(items.map(renderCardHTML).join(''));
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
  document.querySelectorAll('#page-library .fs-hist-actions button').forEach((btn) => {
    const act = btn.dataset.action;
    if (disabled) {
      btn.disabled = true;
    } else if (act === 'lib-send-ref') {
      btn.disabled = !urls.ref;
    } else if (act === 'lib-open-compare') {
      btn.disabled = !canCompare;
    } else if (act === 'lib-send-mask') {
      btn.disabled = !urls.mask;
    } else {
      btn.disabled = false;
    }
  });
}

function formatLibraryModelLabel(raw) {
  return String(raw || 'uc_int8').replace(/\.(safetensors|gguf|ckpt)$/i, '');
}

function renderInspector(detail) {
  const prevDetailId = activeDetail?.id || null;
  activeDetail = detail;
  const timeEl = document.getElementById('hist-meta-time');
  const modelEl = document.getElementById('hist-meta-model');
  const genEl = document.getElementById('hist-meta-gen');
  const favBtn = document.getElementById('hist-fav-toggle-btn');
  const copyImgBtn = document.getElementById('hist-copy-img-btn');
  const revealBtn = document.getElementById('hist-reveal-btn');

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
    if (revealBtn) revealBtn.disabled = true;
    const hero = document.getElementById('hist-hero-img');
    if (hero) hero.removeAttribute('src');
    for (const [figId, imgId] of [
      ['hist-fig-out', 'hist-thumb-out'],
      ['hist-fig-raw', 'hist-thumb-raw'],
      ['hist-fig-ref', 'hist-thumb-ref'],
    ]) {
      const fig = document.getElementById(figId);
      const img = document.getElementById(imgId);
      if (fig) fig.style.display = 'none';
      if (img) img.removeAttribute('src');
    }
    const hudBox = document.getElementById('hist-params-detailed');
    if (hudBox) {
      hudBox.innerHTML = `<div class="hud-strip justify-between text-[var(--fs-mut)]"><span>No generation selected</span></div>`;
    }
    const promptTxt = document.getElementById('hist-prompt-text');
    if (promptTxt) promptTxt.value = '';
    setInspectorButtonsDisabled(true, null);
    return;
  }

  if (favBtn) favBtn.disabled = false;
  if (copyImgBtn) copyImgBtn.disabled = false;
  if (revealBtn) revealBtn.disabled = false;
  setInspectorButtonsDisabled(false, detail);

  const p = detail.params || {};
  if (timeEl) timeEl.textContent = detail.ts || '—';
  if (modelEl) {
    const rawModel = p.model || 'uc_int8';
    modelEl.textContent = formatLibraryModelLabel(rawModel);
    modelEl.title = rawModel;
  }
  if (genEl) genEl.textContent = `GEN #${detail.seq || '—'}`;

  if (favBtn) {
    const bm = Boolean(detail.bookmarked);
    favBtn.className = bm
      ? 'w-7 h-7 rounded-md border border-amber-400/50 bg-amber-400/10 text-amber-400 hover:text-[#fbbf24] hover:border-[#fbbf24]/70 transition-all flex items-center justify-center cursor-pointer shadow-sm'
      : 'w-7 h-7 rounded-md border border-[var(--fs-line)] bg-[var(--fs-field)] text-[var(--fs-mut)] hover:text-[#fbbf24] hover:border-[#fbbf24]/70 transition-all flex items-center justify-center cursor-pointer shadow-sm';
    favBtn.querySelector('.ico-bm-outline')?.classList.toggle('hidden', bm);
    favBtn.querySelector('.ico-bm-filled')?.classList.toggle('hidden', !bm);
  }

  // Stage thumbnails
  const urls = detail.urls || {};
  const setThumb = (figId, imgId, url) => {
    const fig = document.getElementById(figId);
    const img = document.getElementById(imgId);
    if (fig) fig.style.display = url ? 'block' : 'none';
    if (img) {
      if (url) img.src = url;
      else img.removeAttribute('src');
    }
  };
  setThumb('hist-fig-out', 'hist-thumb-out', urls.out);
  setThumb('hist-fig-raw', 'hist-thumb-raw', urls.raw);
  setThumb('hist-fig-ref', 'hist-thumb-ref', urls.ref);

  if (!urls[activeStage]) activeStage = 'out';
  setActiveStage(activeStage);

  // HUD Spec Strip & Drawer
  const hudBox = document.getElementById('hist-params-detailed');
  if (hudBox) {
    const seed = p.seed ?? '—';
    const steps = p.steps ?? '—';
    const cfgNum = p.cfg != null ? Number(p.cfg) : 1.0;
    const cfgStr = Number.isFinite(cfgNum) ? cfgNum.toFixed(1) : '1.0';
    const hasCustomCfg = Number.isFinite(cfgNum) && cfgNum > 1.0 + 1e-6;
    const den = p.denoise != null ? Number(p.denoise).toFixed(2) : '—';
    const genTimeNum = p.generation_time_s != null ? Number(p.generation_time_s) : null;
    const hasGenTime = genTimeNum != null && Number.isFinite(genTimeNum) && genTimeNum > 0;
    const loraShort = p.lora ? String(p.lora).replace(/\.safetensors$/i, '') : 'None';
    const loraStr = p.lora && p.lora_strength != null ? `${loraShort} (${p.lora_strength})` : loraShort;
    const upsc = p.upscale
      ? p.upscale_method === 'ultrasharp'
        ? '4x-UltraSharp'
        : p.upscale_method === 'lanczos'
          ? 'Lanczos'
          : p.upscale_method || 'Lanczos'
      : 'Off';
    const resStr = detail.width && detail.height ? `${detail.width} × ${detail.height} px` : '—';

    const RES_PRESET_LABELS = {
      '768': 'Fast (0.6 MP)',
      '1024': 'Balanced (1.0 MP)',
      auto: 'Balanced (1.0 MP)',
      '1280': 'High Detail (1.6 MP)',
      '1536': 'Ultra Detail (2.4 MP)',
      original: 'Original (≤2048)',
    };
    const resKey = p.resolution != null ? String(p.resolution).trim().toLowerCase() : '';
    const resLabel = resKey ? (RES_PRESET_LABELS[resKey] || `${p.resolution}px`) : '';
    const targetPresetParts = [];
    if (resLabel) targetPresetParts.push(resLabel);
    if (p.max_side != null && Number(p.max_side) > 0) targetPresetParts.push(`max ${p.max_side}px`);
    const targetPresetStr = targetPresetParts.length ? targetPresetParts.join(' · ') : '—';

    let enhanceStr = '—';
    if (p.enhance === false) {
      enhanceStr = 'Off';
    } else if (p.enhance === true) {
      const m = String(p.enhancer_mode || 'balanced').trim();
      enhanceStr = m ? m.charAt(0).toUpperCase() + m.slice(1).toLowerCase() : 'Balanced';
    }

    const hasMask = Boolean(detail.has_mask || p.mask);
    const maskStr = hasMask
      ? `Yes · ${p.mask_crop ? 'Mask crop' : 'Full frame'}${
          p.feathering != null ? ` · feather ${Number(p.feathering).toFixed(1).replace(/\.0$/, '')}%` : ''
        }`
      : 'None';

    const regenHtml =
      detail.source_gen_id && detail.source_gen_seq
        ? `<div class="flex justify-between items-start gap-2"><span class="shrink-0">Regenerated From:</span> <button type="button" data-action="lib-jump-gen" data-id="${esc(detail.source_gen_id)}" class="text-[var(--fs-acc)] hover:underline cursor-pointer text-right">GEN #${esc(detail.source_gen_seq)}</button></div>`
        : '';

    const pillsArr = Array.isArray(detail.pill_labels)
      ? detail.pill_labels
      : Array.isArray(p.pill_ids)
        ? p.pill_ids
        : Array.isArray(p.pills)
          ? p.pills
          : [];
    const sliderItems = Array.isArray(detail.slider_items)
      ? detail.slider_items
      : Object.entries(p.sliders && typeof p.sliders === 'object' ? p.sliders : {}).map(([k, v]) => ({
          label: k,
          value: v,
        }));

    const pillsHtml = pillsArr.length
      ? `
        <div class="pt-2 border-t border-[var(--fs-line-0)]">
          <div class="flex items-center justify-between text-[11px] font-semibold text-[var(--fs-text-hi)] mb-1.5">
            <span>Applied Prompt Pills</span>
            <span class="text-[10px] text-[var(--fs-mut)]">${pillsArr.length} active</span>
          </div>
          <div class="flex flex-wrap gap-1.5">
            ${pillsArr.map((x) => `<span class="px-2 py-0.5 rounded-md bg-[var(--fs-btn-ghost)] text-[var(--fs-acc)] text-[10.5px] border border-[var(--fs-line-2)]">${esc(x)}</span>`).join('')}
          </div>
        </div>`
      : '';

    const slidersHtml = sliderItems.length
      ? `
        <div class="pt-2 border-t border-[var(--fs-line-0)]">
          <div class="flex items-center justify-between text-[11px] font-semibold text-[var(--fs-text-hi)] mb-1.5">
            <span>Applied Sliders</span>
            <span class="text-[10px] text-[var(--fs-mut)]">${sliderItems.length} tuned</span>
          </div>
          <div class="flex flex-wrap gap-1.5">
            ${sliderItems
              .map(
                (sl) => `
              <span class="px-2 py-0.5 rounded-md bg-[var(--fs-btn-ghost)] text-[10.5px] border border-[var(--fs-line-2)] flex items-center gap-1.5">
                <span class="text-[var(--fs-mut)]">${esc(sl.label)}:</span>
                <span class="font-bold text-amber-300 font-mono">${esc(sl.value)}</span>
              </span>`
              )
              .join('')}
          </div>
        </div>`
      : '';

    const prevDrawer = hudBox.querySelector('#hud-drawer');
    const wasOpen = Boolean(prevDrawer && !prevDrawer.classList.contains('is-collapsed'));
    hudBox.innerHTML = `
      <div class="hud-strip justify-between cursor-pointer" data-action="lib-toggle-hud">
        <button type="button" data-action="lib-copy-seed" data-seed="${esc(seed)}" class="hud-seed-btn flex items-center gap-1 cursor-pointer group shrink-0" title="Click to copy seed">
          <span class="text-[var(--fs-mut)] text-[9.5px] pointer-events-none select-none">SEED</span>
          <span class="font-bold text-[var(--fs-acc)] group-hover:text-white group-hover:underline underline-offset-2 transition-colors">${esc(seed)}</span>
        </button>
        <span class="hud-sep"></span>
        <div class="flex items-center gap-0.5 text-[var(--fs-text-hi)] shrink-0">
          <span class="font-bold">${esc(steps)}</span><span class="text-[var(--fs-mut)] text-[9.5px]">st</span>
          <span class="text-[var(--fs-mut)] mx-0.5">·</span>
          <span class="font-bold">${esc(den)}</span><span class="text-[var(--fs-mut)] text-[9.5px]">den</span>
          <span class="text-[var(--fs-mut)] mx-0.5">·</span>
          <span class="font-bold ${hasCustomCfg ? 'text-amber-300' : ''}">${esc(cfgStr)}</span><span class="text-[var(--fs-mut)] text-[9.5px]">cfg</span>
        </div>
        ${hasGenTime ? `<span class="hud-sep"></span><span class="text-white font-medium shrink-0">${esc(formatDuration(genTimeNum))}</span>` : ''}
        <span class="hud-sep"></span>
        <svg id="hud-chevron" class="w-3.5 h-3.5 hud-chevron flex-none ml-auto text-[var(--fs-mut)] pointer-events-none transition-transform" style="${wasOpen ? 'transform:rotate(180deg)' : ''}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>
      </div>
      <div id="hud-drawer" class="${wasOpen ? '' : 'is-collapsed'} overflow-y-auto p-3 pr-2 text-xs font-mono text-[var(--fs-mut)] space-y-2 select-text">
        <div class="space-y-1.5">
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Output Size:</span> <span class="text-white text-right">${esc(resStr)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Target Preset:</span> <span class="text-white text-right">${esc(targetPresetStr)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Upscaler:</span> <span class="text-emerald-400 text-right">${esc(upsc)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">LoRA:</span> <span class="text-rose-300 text-right break-all">${esc(loraStr)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Prompt Enhance:</span> <span class="text-white text-right">${esc(enhanceStr)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Inpaint Mask:</span> <span class="fs-hud-val text-right">${esc(maskStr)}</span></div>
          <div class="flex justify-between items-start gap-2"><span class="shrink-0">Extra Refs:</span> <span class="text-cyan-400 text-right">${detail.refs_count || 0}</span></div>
          ${regenHtml}
        </div>
        ${pillsHtml}
        ${slidersHtml}
      </div>
    `;
    if (detail.id !== prevDetailId) {
      hudBox.classList.remove('studio-anim-in');
      void hudBox.offsetWidth;
      hudBox.classList.add('studio-anim-in');
    }
  }

  renderPromptBox();
  if (detail.id !== prevDetailId) {
    const txt = document.getElementById('hist-prompt-text');
    if (txt) {
      txt.classList.remove('studio-anim-in');
      void txt.offsetWidth;
      txt.classList.add('studio-anim-in');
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
  for (const s of ['out', 'raw', 'ref']) {
    document.getElementById(`hist-fig-${s}`)?.classList.toggle('active', s === stage);
  }
}

function renderPromptBox() {
  const txt = document.getElementById('hist-prompt-text');
  const btnFinal = document.getElementById('tab-prompt-final');
  const btnRaw = document.getElementById('tab-prompt-raw');
  const activeCls = 'px-2 py-0.5 rounded-md bg-[var(--fs-card-2)] text-[var(--fs-acc)] font-semibold shadow-sm transition-all cursor-pointer';
  const idleCls = 'px-2 py-0.5 rounded-md text-[var(--fs-mut)] hover:text-white transition-all cursor-pointer';
  if (btnFinal) btnFinal.className = promptViewMode === 'final' ? activeCls : idleCls;
  if (btnRaw) btnRaw.className = promptViewMode === 'raw' ? activeCls : idleCls;
  if (txt) {
    txt.value = activeDetail
      ? promptViewMode === 'raw'
        ? activeDetail.prompt_raw || activeDetail.prompt || ''
        : activeDetail.prompt || ''
      : '';
  }
}

let selectSeq = 0;

async function selectRecord(genId, { skipViewerSync = false } = {}) {
  if (!genId) {
    selectSeq++;
    activeId = null;
    renderInspector(null);
    return;
  }
  const mySeq = ++selectSeq;
  activeId = genId;
  document.querySelectorAll('#lib-gallery-grid .lib-card').forEach((card) => {
    card.classList.toggle('active', card.dataset.id === genId);
  });
  try {
    const detail = await apiFetch(`/api/library/${encodeURIComponent(genId)}`);
    if (mySeq === selectSeq && activeId === genId) {
      renderInspector(detail);
      if (!skipViewerSync && isViewerOpen()) {
        const keepMode =
          getViewerMode() === 'compare' && (detail?.urls?.ref || detail?.urls?.raw) ? 'compare' : 'view';
        openLightbox(detail, 'out', keepMode, navigateDelta);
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

function navigateDelta(delta) {
  if (!items.length) return;
  const idx = items.findIndex((x) => x.id === activeId);
  const nextIdx = idx < 0 ? 0 : Math.max(0, Math.min(items.length - 1, idx + delta));
  if (items[nextIdx] && items[nextIdx].id !== activeId) {
    selectRecord(items[nextIdx].id);
  }
}

let fetchSeq = 0;

async function fetchLibraryPage(reset = false, { background = false } = {}) {
  if (!reset && loadingPage) return;
  if (!reset && items.length >= totalFiltered && totalFiltered > 0) return;

  if (reset && !background) {
    selectedIds.clear();
    cmpPickedIds = [];
  }

  const mySeq = ++fetchSeq;
  loadingPage = true;
  const spinEl = document.getElementById('lib-loading-spinner');
  if (spinEl) {
    spinEl.classList.remove('hidden');
    spinEl.classList.add('flex');
  }

  const offset = reset ? 0 : items.length;
  const pageLimit = reset && background ? Math.min(200, Math.max(PAGE_SIZE, items.length)) : PAGE_SIZE;
  const qs = new URLSearchParams({
    offset: String(offset),
    limit: String(pageLimit),
    bookmarked: filterBookmarked ? '1' : '0',
    model: filterModel,
    lora: filterLora,
  });
  if (filterQuery.trim()) {
    qs.set('q', filterQuery.trim());
  }

  try {
    const res = await apiFetch(`/api/library?${qs.toString()}`);
    if (mySeq !== fetchSeq) return;
    totalFiltered = res.total || 0;
    totalAll = res.total_all || 0;
    bookmarkedCount = res.bookmarked_count || 0;
    modelsList = res.models || [];
    lorasList = res.loras || [];

    if (reset) {
      items = res.items || [];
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
        grid.classList.remove('lib-fade-in');
        void grid.offsetWidth;
        grid.classList.add('lib-fade-in');
      }
    }

    if (reset) {
      if (!activeId || !items.some((x) => x.id === activeId)) {
        if (background && activeId) {
          /* keep current Inspector selection */
        } else if (items[0]) {
          selectRecord(items[0].id, { skipViewerSync: background });
        } else {
          renderInspector(null);
        }
      } else {
        selectRecord(activeId, { skipViewerSync: background });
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
      items = items.filter((x) => x.id !== genId);
      totalFiltered = Math.max(0, totalFiltered - 1);
      if (activeId === genId) {
        if (items[0]) selectRecord(items[0].id);
        else renderInspector(null);
      }
      updateFilterUI();
      renderGalleryGrid();
    } else {
      if (activeDetail && activeDetail.id === genId) {
        activeDetail.bookmarked = nextBookmarked;
        renderInspector(activeDetail);
      }
      const card = document.querySelector(`#lib-gallery-grid .lib-card[data-id="${CSS.escape(genId)}"]`);
      if (card) card.classList.toggle('is-fav', nextBookmarked);
      updateFilterUI();
    }
  } catch (err) {
    showToast(`Bookmark failed: ${err.message}`, 'err', 3000);
  } finally {
    bookmarkInFlight.delete(genId);
  }
}

function openDeleteModal(ids) {
  if (!ids.length) return;
  const wasOpen = deleteModalOpen;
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
}

async function confirmDelete() {
  if (!pendingDeleteIds.length) return;
  const ids = [...pendingDeleteIds];
  closeDeleteModal();
  try {
    const res = await apiFetch('/api/library/delete', { method: 'POST', json: { ids } });
    ids.forEach((id) => selectedIds.delete(id));
    if (selectMode && selectedIds.size === 0) selectMode = false;
    showToast(`Deleted ${res.deleted} record(s)`, 'ok', 2500);
    await fetchLibraryPage(true);
  } catch (err) {
    showToast(`Delete failed: ${err.message}`, 'err', 3500);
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

    case 'lib-filter-all':
      filterBookmarked = false;
      filterModel = 'all';
      filterLora = 'all';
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

      // Ctrl+Click instant compare against currently active card
      if (ev?.ctrlKey && activeDetail && activeDetail.id !== id) {
        const other = items.find((x) => x.id === id);
        if (other) {
          openPairCompare(
            activeDetail.urls?.out,
            `GEN #${activeDetail.seq}`,
            other.out_url,
            `GEN #${other.seq}`
          );
          return;
        }
      }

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
              openPairCompare(a.out_url, `GEN #${a.seq}`, b.out_url, `GEN #${b.seq}`);
            }
          }, 220);
        }
        return;
      }

      if (selectMode || ev?.shiftKey) {
        if (!selectMode) selectMode = true;
        if (selectedIds.has(id)) selectedIds.delete(id);
        else selectedIds.add(id);
        syncCardSelectionStates();
        return;
      }

      return selectRecord(id);
    }

    case 'lib-toggle-select':
      selectMode = !selectMode;
      if (!selectMode) selectedIds.clear();
      if (selectMode) {
        clearCmpPickTimer();
        cmpPickMode = false;
        cmpPickedIds = [];
      }
      syncCardSelectionStates();
      return;

    case 'lib-toggle-cmp2':
      clearCmpPickTimer();
      cmpPickMode = !cmpPickMode;
      cmpPickedIds = [];
      if (cmpPickMode) {
        selectMode = false;
        selectedIds.clear();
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
      return;

    case 'lib-open-viewer':
      if (activeDetail) openLightbox(activeDetail, activeStage, 'view', navigateDelta);
      return;

    case 'lib-open-compare':
      if (activeDetail) openLightbox(activeDetail, activeStage, 'compare', navigateDelta);
      return;

    case 'lib-toggle-hud': {
      if (ev?.target?.closest('[data-action="lib-copy-seed"]')) return;
      const drawer = document.getElementById('hud-drawer');
      const chev = document.getElementById('hud-chevron');
      if (drawer) {
        const collapsed = drawer.classList.toggle('is-collapsed');
        if (chev) chev.style.transform = collapsed ? '' : 'rotate(180deg)';
      }
      return;
    }

    case 'lib-jump-gen':
      if (el.dataset.id) {
        await selectRecord(el.dataset.id);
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

    case 'lib-load-editor':
      if (!activeDetail) return;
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
          2600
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
          btn.disabled = false;
        }
      }
      return;
    }

    case 'lib-copy-img': {
      const url = activeDetail?.urls?.[activeStage] || activeDetail?.urls?.out;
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
      return;
    }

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
    syncCardSelectionStates();
    return true;
  }
  if (ev.ctrlKey || ev.metaKey || ev.altKey) {
    return false;
  }
  if (ev.key === 'ArrowLeft') {
    ev.preventDefault();
    navigateDelta(-1);
    return true;
  }
  if (ev.key === 'ArrowRight') {
    ev.preventDefault();
    navigateDelta(1);
    return true;
  }
  if (
    ev.key === ' ' &&
    activeDetail &&
    (!ev.target?.closest?.('button, a, [role="button"], input, select') || ev.target?.closest?.('#lib-hero-stage'))
  ) {
    ev.preventDefault();
    openLightbox(activeDetail, activeStage, 'view', navigateDelta);
    return true;
  }
  if ((ev.code === 'KeyC' || ev.key === 'c' || ev.key === 'C') && activeDetail) {
    if (activeDetail.urls?.ref || activeDetail.urls?.raw) {
      openLightbox(activeDetail, activeStage, 'compare', navigateDelta);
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
  if (sentinel && grid && 'IntersectionObserver' in window) {
    sentinelObserver = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting) && items.length > 0 && items.length < totalFiltered) {
          fetchLibraryPage(false);
        }
      },
      { root: grid, rootMargin: '120px' }
    );
    sentinelObserver.observe(sentinel);
  }
}
