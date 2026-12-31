/**
 * NoFrame Studio — Unified Fullscreen Lightbox & Split Compare Slider
 * with synchronized Zoom/Pan, 6-stage switcher, top-bar actions, and Pair Compare diff strip.
 */
import { esc, lockPageScroll, trapModalTabKey, unlockPageScroll } from './dom.js';
import { STAGE_META, computeCompareDiff } from './library_helpers.js';

let isOpen = false;
let viewerMode = 'view'; // 'view' | 'compare'
let isPairCompare = false;
let currentStage = 'out'; // 'out' | 'raw' | 'ref' | 'mask' | 'ref2' | 'ref3'
let preferredStage = 'out';
let cmpLeftSource = 'ref'; // 'ref' | 'raw'
let currentDetail = null;
let viewerCallbacks = {};
let diffExpanded = false;
let currentDiffPair = null;
let pairLeft = null;
let pairRight = null;
let splitPct = 50;
let zoom = 1;
let panX = 0;
let panY = 0;
let draggingSplit = false;
let panning = false;
let panStartX = 0;
let panStartY = 0;
let panOriginX = 0;
let panOriginY = 0;
let spaceHeld = false;
let cachedEls = null;

function getEls() {
  if (cachedEls && cachedEls.modal) return cachedEls;
  cachedEls = {
    modal: document.getElementById('cmp-modal'),
    modeSwitch: document.getElementById('viewer-mode-switch'),
    btnView: document.getElementById('viewer-mode-view'),
    btnCompare: document.getElementById('viewer-mode-compare'),
    genLabel: document.getElementById('viewer-gen-label'),
    barView: document.getElementById('viewer-bar-view'),
    barCompare: document.getElementById('viewer-bar-compare'),
    actionsBar: document.getElementById('viewer-actions-bar'),
    actFav: document.getElementById('viewer-act-fav'),
    actCopy: document.getElementById('viewer-act-copy'),
    actLoad: document.getElementById('viewer-act-load'),
    actDelete: document.getElementById('viewer-act-delete'),
    diffBar: document.getElementById('viewer-compare-diff'),
    lblLeft: document.getElementById('cmp-flt-lbl-left'),
    lblRight: document.getElementById('cmp-flt-lbl-right'),
    cmpSrcToggle: document.getElementById('cmp-left-src-toggle'),
    pairSwapBtn: document.getElementById('cmp-pair-swap-btn'),
    zoomLabel: document.getElementById('viewer-zoom-label'),
    stageBtns: Object.fromEntries(
      STAGE_META.map((s) => [s.key, document.getElementById(`viewer-stage-${s.key}`)]),
    ),
    navPrev: document.getElementById('viewer-nav-prev'),
    navNext: document.getElementById('viewer-nav-next'),
    stageSlider: document.getElementById('cmp-stage-slider'),
    zoomLayer: document.getElementById('cmp-zoom-layer'),
    imgRight: document.getElementById('cmp-img-right'),
    imgLeft: document.getElementById('cmp-img-left'),
    splitBar: document.getElementById('cmp-split-bar'),
  };
  return cachedEls;
}

function normalizeCallbacks(navOrCallbacks) {
  if (typeof navOrCallbacks === 'function') {
    return { onNav: navOrCallbacks };
  }
  if (navOrCallbacks && typeof navOrCallbacks === 'object') {
    return navOrCallbacks;
  }
  return {};
}

function setImgUrl(imgEl, url) {
  if (!imgEl) return;
  if (url) {
    const changed = imgEl.getAttribute('src') !== url;
    imgEl.src = url;
    if (changed) {
      imgEl.classList.remove('hero-swap-anim');
      void imgEl.offsetWidth;
      imgEl.classList.add('hero-swap-anim');
    }
  } else {
    imgEl.removeAttribute('src');
  }
}

function hasComparisonSource(detail) {
  const urls = detail?.urls || {};
  return Boolean(urls.ref || urls.raw);
}

export function getViewerMode() {
  return viewerMode;
}

export function getViewerStage() {
  return currentStage;
}

function syncFavButton(detail) {
  const { actFav } = getEls();
  if (!actFav) return;
  const bm = Boolean(detail?.bookmarked);
  actFav.classList.toggle('is-fav-active', bm);
  actFav.querySelector('.ico-bm-outline')?.classList.toggle('hidden', bm);
  actFav.querySelector('.ico-bm-filled')?.classList.toggle('hidden', !bm);
  actFav.setAttribute('aria-pressed', bm ? 'true' : 'false');
}

export function updateViewerDetail(detail) {
  if (!isOpen || isPairCompare || !detail || !currentDetail) return;
  if (detail.id !== currentDetail.id) return;
  currentDetail = detail;
  syncFavButton(detail);
}

function renderDiffBar(detailA, detailB) {
  const { diffBar } = getEls();
  if (!diffBar) return;
  if (!detailA || !detailB) {
    diffBar.innerHTML = '';
    diffBar.classList.add('hidden');
    diffBar.classList.remove('is-expanded');
    return;
  }
  const diffs = computeCompareDiff(detailA, detailB);
  if (!diffs.length) {
    diffBar.innerHTML = '<span class="fs-viewer-diff-same">Identical parameters</span>';
    diffBar.classList.remove('hidden', 'is-expanded');
    return;
  }
  const MAX_COLLAPSED = 5;
  const hasOverflow = diffs.length > MAX_COLLAPSED;
  let visible = diffs;
  if (!diffExpanded && hasOverflow) {
    visible = diffs.slice(0, MAX_COLLAPSED);
    const promptIdx = diffs.findIndex((d) => d.key === 'prompt');
    if (promptIdx >= MAX_COLLAPSED) {
      visible[MAX_COLLAPSED - 1] = diffs[promptIdx];
    }
  }
  const pillsHtml = visible
    .map((d) => {
      if (d.key === 'prompt') {
        const title = `Prompt:\nA: ${d.fullA ?? d.a}\nB: ${d.fullB ?? d.b}`;
        return `<span class="fs-viewer-diff-pill" title="${esc(title)}"><span class="fs-viewer-diff-k">Prompt:</span><span class="fs-viewer-diff-b">changed</span></span>`;
      }
      const title = `${d.label}: ${d.fullA ?? d.a} → ${d.fullB ?? d.b}`;
      return `<span class="fs-viewer-diff-pill" title="${esc(title)}"><span class="fs-viewer-diff-k">${esc(d.label)}:</span><span class="fs-viewer-diff-a">${esc(d.a)}</span><span class="fs-viewer-diff-arrow">→</span><span class="fs-viewer-diff-b">${esc(d.b)}</span></span>`;
    })
    .join('');
  const toggleHtml = hasOverflow
    ? `<button type="button" id="viewer-diff-toggle" data-action="viewer-diff-toggle" class="fs-viewer-diff-toggle">${diffExpanded ? 'Show less' : `+${diffs.length - MAX_COLLAPSED} more`}</button>`
    : '';
  diffBar.innerHTML = pillsHtml + toggleHtml;
  diffBar.classList.remove('hidden');
  diffBar.classList.toggle('is-expanded', diffExpanded);
}

function clampPan() {
  const { stageSlider } = getEls();
  if (!stageSlider || zoom <= 1) {
    panX = 0;
    panY = 0;
    return;
  }
  const maxX = ((zoom - 1) * stageSlider.clientWidth) / 2;
  const maxY = ((zoom - 1) * stageSlider.clientHeight) / 2;
  panX = Math.max(-maxX, Math.min(maxX, panX));
  panY = Math.max(-maxY, Math.min(maxY, panY));
}

function applyTransformAndSplit() {
  const { stageSlider, zoomLayer, imgLeft, splitBar, zoomLabel } = getEls();
  clampPan();
  if (zoomLayer) {
    zoomLayer.style.transform = `translate(${panX}px, ${panY}px) scale(${zoom})`;
  }
  if (zoomLabel) {
    zoomLabel.textContent = `${Math.round(zoom * 100)}%`;
  }
  if (splitBar) {
    splitBar.style.left = `${splitPct}%`;
  }
  if (imgLeft) {
    const stageW = stageSlider?.clientWidth || 1;
    const panPct = (panX / stageW) * 100;
    const localSplitPct = 50 + (splitPct - 50 - panPct) / zoom;
    const clipRight = Math.max(0, Math.min(100, 100 - localSplitPct));
    imgLeft.style.clipPath = `inset(0 ${clipRight}% 0 0)`;
  }
  updateStageCursor();
}

function updateStageCursor() {
  const { stageSlider } = getEls();
  if (!stageSlider) return;
  const showCompare = isPairCompare || viewerMode === 'compare';
  stageSlider.classList.toggle('cursor-ew-resize', showCompare && !spaceHeld && !panning);
  if (panning) {
    stageSlider.style.cursor = 'grabbing';
  } else if (zoom > 1 && (spaceHeld || !showCompare)) {
    stageSlider.style.cursor = 'grab';
  } else {
    stageSlider.style.cursor = '';
  }
}

function resetZoom() {
  zoom = 1;
  panX = 0;
  panY = 0;
  applyTransformAndSplit();
}

function setZoomAt(nextZoom, clientX = null, clientY = null) {
  const clamped = Math.max(1, Math.min(6, Number(nextZoom) || 1));
  const { stageSlider } = getEls();
  const ratio = clamped / zoom;
  if (stageSlider && clientX !== null && clientY !== null && clamped > 1) {
    const rect = stageSlider.getBoundingClientRect();
    const cx = clientX - (rect.left + rect.width / 2);
    const cy = clientY - (rect.top + rect.height / 2);
    panX = cx - (cx - panX) * ratio;
    panY = cy - (cy - panY) * ratio;
  } else if (clamped > 1) {
    panX *= ratio;
    panY *= ratio;
  }
  zoom = clamped;
  if (zoom <= 1.001) {
    zoom = 1;
    panX = 0;
    panY = 0;
  }
  applyTransformAndSplit();
}

function setSplit(pct) {
  splitPct = Math.max(0, Math.min(100, pct));
  applyTransformAndSplit();
}

function renderViewer() {
  const els = getEls();
  if (!els.modal) return;

  const canCompare = isPairCompare || hasComparisonSource(currentDetail);
  if (!canCompare && viewerMode === 'compare') {
    viewerMode = 'view';
  }
  const showCompare = isPairCompare || viewerMode === 'compare';

  if (els.modeSwitch) els.modeSwitch.style.display = isPairCompare ? 'none' : 'inline-flex';
  if (els.barCompare) els.barCompare.style.display = showCompare ? 'inline-flex' : 'none';
  if (els.imgRight) els.imgRight.alt = showCompare ? 'Right comparison image' : 'Generation preview';
  const hasAnyAction = !isPairCompare && Boolean(
    viewerCallbacks.onToggleFav || viewerCallbacks.onCopyImg || viewerCallbacks.onLoadEditor || viewerCallbacks.onDelete
  );
  if (els.actionsBar) {
    els.actionsBar.classList.toggle('hidden', !hasAnyAction);
    const toggleAct = (sel, show) => {
      const btn = els.actionsBar.querySelector(sel);
      if (btn) btn.classList.toggle('hidden', !show);
    };
    toggleAct('[data-action="viewer-fav"]', Boolean(viewerCallbacks.onToggleFav));
    toggleAct('[data-action="viewer-copy-img"]', Boolean(viewerCallbacks.onCopyImg));
    toggleAct('[data-action="viewer-load-editor"]', Boolean(viewerCallbacks.onLoadEditor));
    toggleAct('[data-action="viewer-delete"]', Boolean(viewerCallbacks.onDelete));
  }
  const showNav = !isPairCompare && Boolean(viewerCallbacks.onNav);
  const navBounds = showNav && typeof viewerCallbacks.getNavBounds === 'function'
    ? viewerCallbacks.getNavBounds()
    : { hasPrev: true, hasNext: true };
  if (els.navPrev) {
    els.navPrev.style.display = showNav ? 'flex' : 'none';
    els.navPrev.disabled = !navBounds.hasPrev;
  }
  if (els.navNext) {
    els.navNext.style.display = showNav ? 'flex' : 'none';
    els.navNext.disabled = !navBounds.hasNext;
  }
  if (!isPairCompare && els.diffBar) {
    els.diffBar.classList.add('hidden');
    els.diffBar.innerHTML = '';
  }

  const activeBtnCls = 'px-2.5 py-1 rounded-md bg-white/15 text-white font-semibold transition-all cursor-pointer';
  const idleBtnCls = 'px-2.5 py-1 rounded-md text-white/60 hover:text-white transition-all cursor-pointer';
  if (els.btnView) els.btnView.className = showCompare ? idleBtnCls : activeBtnCls;
  if (els.btnCompare) {
    els.btnCompare.className = showCompare ? activeBtnCls : idleBtnCls;
    els.btnCompare.disabled = !canCompare;
  }

  if (els.imgLeft) els.imgLeft.style.display = showCompare ? 'block' : 'none';
  if (els.splitBar) els.splitBar.style.display = showCompare ? 'block' : 'none';

  if (isPairCompare) {
    if (els.barView) els.barView.style.display = 'none';
    if (els.cmpSrcToggle) els.cmpSrcToggle.classList.add('hidden');
    if (els.pairSwapBtn) els.pairSwapBtn.classList.remove('hidden');
  } else if (currentDetail) {
    if (els.pairSwapBtn) els.pairSwapBtn.classList.add('hidden');
    const urls = currentDetail.urls || {};
    if (!urls[currentStage]) currentStage = 'out';
    if (els.genLabel) els.genLabel.textContent = `GEN #${currentDetail.seq || '—'}`;
    syncFavButton(currentDetail);

    const availableStages = STAGE_META.filter((s) => Boolean(urls[s.key]));
    if (els.barView) {
      els.barView.style.display = !showCompare && availableStages.length > 1 ? 'inline-flex' : 'none';
    }

    const stageActive = 'px-2.5 py-1 rounded-md fs-viewer-stage-active font-semibold transition-all cursor-pointer';
    const stageIdle = 'px-2.5 py-1 rounded-md text-white/60 hover:text-white transition-all cursor-pointer';
    for (const s of STAGE_META) {
      const btn = els.stageBtns[s.key];
      if (!btn) continue;
      btn.style.display = urls[s.key] ? 'inline-block' : 'none';
      btn.className = currentStage === s.key ? stageActive : stageIdle;
    }

    const hasBoth = Boolean(urls.ref && urls.raw);
    if (cmpLeftSource === 'raw' && !urls.raw) cmpLeftSource = 'ref';
    if (cmpLeftSource === 'ref' && !urls.ref) cmpLeftSource = 'raw';

    if (els.cmpSrcToggle) {
      els.cmpSrcToggle.classList.toggle('hidden', !hasBoth);
      if (hasBoth) {
        els.cmpSrcToggle.textContent = cmpLeftSource === 'ref' ? '⇄ Raw' : '⇄ Ref';
      }
    }

    if (showCompare) {
      const useRaw = cmpLeftSource === 'raw' && urls.raw;
      const leftUrl = useRaw ? urls.raw : (urls.ref || urls.raw || urls.out || '');
      const rightUrl = urls.out || '';
      if (els.lblLeft) els.lblLeft.textContent = useRaw ? 'Pre-upscale' : (urls.ref ? 'Reference' : urls.raw ? 'Pre-upscale' : 'Result');
      if (els.lblRight) els.lblRight.textContent = 'Result';
      setImgUrl(els.imgLeft, leftUrl);
      setImgUrl(els.imgRight, rightUrl);
    } else {
      const url = urls[currentStage] || urls.out || '';
      setImgUrl(els.imgRight, url);
    }
  }
  applyTransformAndSplit();
}

let viewerPrevFocus = null;

export function openLightbox(detail, initialStage = 'out', initialMode = 'view', navOrCallbacks = null) {
  if (!detail) return;
  const { modal } = getEls();
  if (!modal) return;
  const wasViewerOpen = isOpen;
  const wasOpen = isOpen && !isPairCompare;
  if (!wasViewerOpen) {
    viewerPrevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  currentDetail = detail;
  if (!wasOpen) {
    preferredStage = detail.urls?.[initialStage] ? initialStage : 'out';
  }
  const targetStage = wasOpen ? preferredStage : initialStage;
  currentStage = detail.urls?.[targetStage] ? targetStage : 'out';
  viewerMode = initialMode === 'compare' && hasComparisonSource(detail) ? 'compare' : 'view';
  isPairCompare = false;
  diffExpanded = false;
  currentDiffPair = null;
  pairLeft = null;
  pairRight = null;
  viewerCallbacks = normalizeCallbacks(navOrCallbacks);
  if (!wasOpen) {
    splitPct = 50;
    cmpLeftSource = 'ref';
  }
  zoom = 1;
  panX = 0;
  panY = 0;

  modal.classList.remove('hidden');
  modal.style.display = 'flex';
  isOpen = true;
  if (!wasViewerOpen) lockPageScroll();
  renderViewer();
  if (!wasOpen) {
    modal.querySelector('[data-action="viewer-close"]')?.focus?.({ preventScroll: true });
  }
}

export function openPairCompare(leftUrl, leftLabel, rightUrl, rightLabel, { detailA = null, detailB = null } = {}) {
  const els = getEls();
  if (!els.modal) return;
  const wasViewerOpen = isOpen;
  if (!wasViewerOpen) {
    viewerPrevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  isPairCompare = true;
  viewerMode = 'compare';
  currentDetail = null;
  viewerCallbacks = {};
  diffExpanded = false;
  pairLeft = { url: leftUrl, label: leftLabel || 'Image A', detail: detailA || null };
  pairRight = { url: rightUrl, label: rightLabel || 'Image B', detail: detailB || null };
  currentDiffPair = detailA && detailB ? { detailA, detailB } : null;
  splitPct = 50;
  zoom = 1;
  panX = 0;
  panY = 0;

  if (els.genLabel) els.genLabel.textContent = 'COMPARE';
  if (els.lblLeft) els.lblLeft.textContent = pairLeft.label;
  if (els.lblRight) els.lblRight.textContent = pairRight.label;
  setImgUrl(els.imgLeft, pairLeft.url);
  setImgUrl(els.imgRight, pairRight.url);
  renderDiffBar(detailA, detailB);
  els.modal.classList.remove('hidden');
  els.modal.style.display = 'flex';
  isOpen = true;
  if (!wasViewerOpen) lockPageScroll();
  renderViewer();
  els.modal.querySelector('[data-action="viewer-close"]')?.focus?.({ preventScroll: true });
}

function swapPairCompare() {
  if (!isPairCompare || !pairLeft || !pairRight) return;
  const els = getEls();
  const prevLeft = pairLeft;
  pairLeft = pairRight;
  pairRight = prevLeft;
  if (els.lblLeft) els.lblLeft.textContent = pairLeft.label;
  if (els.lblRight) els.lblRight.textContent = pairRight.label;
  setImgUrl(els.imgLeft, pairLeft.url);
  setImgUrl(els.imgRight, pairRight.url);
  if (pairLeft.detail && pairRight.detail) {
    currentDiffPair = { detailA: pairLeft.detail, detailB: pairRight.detail };
    renderDiffBar(currentDiffPair.detailA, currentDiffPair.detailB);
  }
  applyTransformAndSplit();
}

export function closeViewer() {
  const wasViewerOpen = isOpen;
  draggingSplit = false;
  panning = false;
  spaceHeld = false;
  const { modal, diffBar } = getEls();
  if (modal) {
    modal.classList.add('hidden');
    modal.style.display = 'none';
  }
  if (diffBar) {
    diffBar.classList.add('hidden');
    diffBar.classList.remove('is-expanded');
    diffBar.innerHTML = '';
  }
  diffExpanded = false;
  currentDiffPair = null;
  pairLeft = null;
  pairRight = null;
  isOpen = false;
  if (wasViewerOpen) unlockPageScroll();
  if (viewerPrevFocus?.isConnected) {
    viewerPrevFocus.focus?.({ preventScroll: true });
  }
  viewerPrevFocus = null;
}

export function isViewerOpen() {
  return isOpen;
}

export function handleViewerAction(action, el, ev) {
  switch (action) {
    case 'viewer-close':
      closeViewer();
      return;
    case 'viewer-backdrop':
      if (ev?.target === el) closeViewer();
      return;
    case 'viewer-mode':
      if (isPairCompare) return;
      viewerMode = el.dataset.mode === 'compare' ? 'compare' : 'view';
      renderViewer();
      return;
    case 'viewer-stage':
      if (isPairCompare) return;
      currentStage = el.dataset.stage || 'out';
      preferredStage = currentStage;
      renderViewer();
      return;
    case 'viewer-cmp-source':
      if (isPairCompare || !currentDetail?.urls?.ref || !currentDetail?.urls?.raw) return;
      cmpLeftSource = cmpLeftSource === 'ref' ? 'raw' : 'ref';
      renderViewer();
      return;
    case 'viewer-pair-swap':
      swapPairCompare();
      return;
    case 'viewer-fav':
      if (isPairCompare) return;
      return viewerCallbacks.onToggleFav?.();
    case 'viewer-copy-img':
      if (isPairCompare) return;
      return viewerCallbacks.onCopyImg?.(viewerMode === 'compare' ? 'out' : currentStage);
    case 'viewer-load-editor': {
      if (isPairCompare) return;
      const fn = viewerCallbacks.onLoadEditor;
      closeViewer();
      return fn?.();
    }
    case 'viewer-delete':
      if (isPairCompare) return;
      return viewerCallbacks.onDelete?.();
    case 'viewer-diff-toggle':
      if (!isPairCompare || !currentDiffPair) return;
      diffExpanded = !diffExpanded;
      renderDiffBar(currentDiffPair.detailA, currentDiffPair.detailB);
      applyTransformAndSplit();
      return;
    case 'viewer-zoom-in':
      setZoomAt(zoom * 1.35);
      return;
    case 'viewer-zoom-out':
      setZoomAt(zoom / 1.35);
      return;
    case 'viewer-zoom-reset':
      resetZoom();
      return;
    case 'viewer-prev':
      viewerCallbacks.onNav?.(-1);
      return;
    case 'viewer-next':
      viewerCallbacks.onNav?.(1);
      return;
    default:
      return;
  }
}

export function handleViewerKey(ev) {
  if (!isOpen) return false;
  if (ev.key === 'Escape') {
    closeViewer();
    return true;
  }
  const { modal } = getEls();
  if (ev.key === 'Tab' && modal) {
    trapModalTabKey(ev, modal);
    return true;
  }
  if (ev.key === 'Enter' && modal && !modal.contains(document.activeElement)) {
    ev.preventDefault();
    return true;
  }
  if (ev.code === 'Space') {
    if (document.activeElement?.closest?.('button') && document.activeElement.dataset?.action !== 'viewer-close') return false;
    ev.preventDefault();
    if (ev.repeat) return true;
    if (zoom <= 1.001) {
      closeViewer();
      return true;
    }
    spaceHeld = true;
    updateStageCursor();
    return true;
  }
  if (ev.ctrlKey || ev.metaKey || ev.altKey) {
    return false;
  }
  if (ev.key === '0' || ev.code === 'Digit0') {
    ev.preventDefault();
    resetZoom();
    return true;
  }
  if (ev.key === '+' || ev.key === '=' || ev.code === 'Equal') {
    ev.preventDefault();
    setZoomAt(zoom * 1.35);
    return true;
  }
  if (ev.key === '-' || ev.code === 'Minus') {
    ev.preventDefault();
    setZoomAt(zoom / 1.35);
    return true;
  }
  if (isPairCompare && (ev.code === 'KeyX' || ev.key === 'x' || ev.key === 'X')) {
    ev.preventDefault();
    swapPairCompare();
    return true;
  }
  if (!isPairCompare) {
    if (ev.key === 'ArrowLeft') {
      ev.preventDefault();
      viewerCallbacks.onNav?.(-1);
      return true;
    }
    if (ev.key === 'ArrowRight') {
      ev.preventDefault();
      viewerCallbacks.onNav?.(1);
      return true;
    }
    if (ev.code === 'KeyB' || ev.key === 'b' || ev.key === 'B') {
      ev.preventDefault();
      viewerCallbacks.onToggleFav?.();
      return true;
    }
    if (ev.key === 'Delete') {
      ev.preventDefault();
      viewerCallbacks.onDelete?.();
      return true;
    }
    if (ev.code === 'KeyC' || ev.key === 'c' || ev.key === 'C') {
      if (hasComparisonSource(currentDetail)) {
        viewerMode = viewerMode === 'compare' ? 'view' : 'compare';
        renderViewer();
      }
      return true;
    }
    for (const s of STAGE_META) {
      if (ev.code === `Digit${s.hotkey}` || ev.key === s.hotkey) {
        if (s.key === 'out' || currentDetail?.urls?.[s.key]) {
          currentStage = s.key;
          preferredStage = s.key;
          viewerMode = 'view';
          renderViewer();
        }
        return true;
      }
    }
  }
  return true;
}

export function initViewer() {
  const slider = document.getElementById('cmp-stage-slider');
  if (!slider) return;

  const updateFromClientX = (clientX) => {
    const rect = slider.getBoundingClientRect();
    if (rect.width <= 0) return;
    const pct = ((clientX - rect.left) / rect.width) * 100;
    setSplit(pct);
  };

  slider.addEventListener(
    'wheel',
    (e) => {
      if (!isOpen) return;
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.18 : 1 / 1.18;
      setZoomAt(zoom * factor, e.clientX, e.clientY);
    },
    { passive: false },
  );

  slider.addEventListener('dblclick', (e) => {
    if (!isOpen) return;
    if (zoom > 1.05) resetZoom();
    else setZoomAt(2.2, e.clientX, e.clientY);
  });

  slider.addEventListener('pointerdown', (e) => {
    const showCompare = isPairCompare || viewerMode === 'compare';
    const wantsPan = e.button === 1 || spaceHeld || (!showCompare && zoom > 1);
    if (wantsPan && zoom > 1) {
      e.preventDefault();
      panning = true;
      panStartX = e.clientX;
      panStartY = e.clientY;
      panOriginX = panX;
      panOriginY = panY;
      slider.setPointerCapture?.(e.pointerId);
      updateStageCursor();
      return;
    }
    if (!showCompare || e.button !== 0) return;
    draggingSplit = true;
    slider.setPointerCapture?.(e.pointerId);
    updateFromClientX(e.clientX);
  });

  slider.addEventListener('pointermove', (e) => {
    if (panning) {
      panX = panOriginX + (e.clientX - panStartX);
      panY = panOriginY + (e.clientY - panStartY);
      applyTransformAndSplit();
      return;
    }
    if (!draggingSplit) return;
    updateFromClientX(e.clientX);
  });

  const endPointer = () => {
    draggingSplit = false;
    panning = false;
    updateStageCursor();
  };
  slider.addEventListener('pointerup', endPointer);
  slider.addEventListener('pointercancel', endPointer);

  window.addEventListener('keyup', (ev) => {
    if (ev.code === 'Space' && spaceHeld) {
      spaceHeld = false;
      updateStageCursor();
    }
  });
  window.addEventListener('blur', () => {
    if (spaceHeld || panning || draggingSplit) {
      spaceHeld = false;
      panning = false;
      draggingSplit = false;
      updateStageCursor();
    }
  });
  window.addEventListener(
    'resize',
    () => {
      if (isOpen) applyTransformAndSplit();
    },
    { passive: true },
  );
}
