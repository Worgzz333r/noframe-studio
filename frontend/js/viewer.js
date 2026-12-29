/**
 * NoFrame Studio — Unified Fullscreen Lightbox & Split Compare Slider
 * with synchronized Zoom/Pan and Ref ↔ Pre-upscale compare source toggle.
 */
import { lockPageScroll, trapModalTabKey, unlockPageScroll } from './dom.js';

let isOpen = false;
let viewerMode = 'view'; // 'view' | 'compare'
let isPairCompare = false;
let currentStage = 'out'; // 'out' | 'raw' | 'ref'
let cmpLeftSource = 'ref'; // 'ref' | 'raw'
let currentDetail = null;
let navCallback = null; // (delta: -1 | 1) => void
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
    lblLeft: document.getElementById('cmp-flt-lbl-left'),
    lblRight: document.getElementById('cmp-flt-lbl-right'),
    cmpSrcToggle: document.getElementById('cmp-left-src-toggle'),
    zoomLabel: document.getElementById('viewer-zoom-label'),
    stageOut: document.getElementById('viewer-stage-out'),
    stageRaw: document.getElementById('viewer-stage-raw'),
    stageRef: document.getElementById('viewer-stage-ref'),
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
  } else if (spaceHeld || (!showCompare && zoom > 1)) {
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
  if (stageSlider && clientX !== null && clientY !== null && clamped > 1) {
    const rect = stageSlider.getBoundingClientRect();
    const cx = clientX - (rect.left + rect.width / 2);
    const cy = clientY - (rect.top + rect.height / 2);
    const ratio = clamped / zoom;
    panX = cx - (cx - panX) * ratio;
    panY = cy - (cy - panY) * ratio;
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
  if (els.barView) els.barView.style.display = showCompare ? 'none' : 'inline-flex';
  if (els.barCompare) els.barCompare.style.display = showCompare ? 'inline-flex' : 'none';
  if (els.navPrev) els.navPrev.style.display = !isPairCompare && navCallback ? 'flex' : 'none';
  if (els.navNext) els.navNext.style.display = !isPairCompare && navCallback ? 'flex' : 'none';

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
    if (els.cmpSrcToggle) els.cmpSrcToggle.classList.add('hidden');
  } else if (currentDetail) {
    const urls = currentDetail.urls || {};
    if (els.genLabel) els.genLabel.textContent = `GEN #${currentDetail.seq || '—'}`;
    if (els.stageRaw) els.stageRaw.style.display = urls.raw ? 'inline-block' : 'none';
    if (els.stageRef) els.stageRef.style.display = urls.ref ? 'inline-block' : 'none';

    const stageActive = 'px-2.5 py-1 rounded-md fs-viewer-stage-active font-semibold transition-all cursor-pointer';
    const stageIdle = 'px-2.5 py-1 rounded-md text-white/60 hover:text-white transition-all cursor-pointer';
    if (els.stageOut) els.stageOut.className = currentStage === 'out' ? stageActive : stageIdle;
    if (els.stageRaw) els.stageRaw.className = currentStage === 'raw' ? stageActive : stageIdle;
    if (els.stageRef) els.stageRef.className = currentStage === 'ref' ? stageActive : stageIdle;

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

export function openLightbox(detail, initialStage = 'out', initialMode = 'view', onNav = null) {
  if (!detail) return;
  const { modal } = getEls();
  if (!modal) return;
  const wasViewerOpen = isOpen;
  const wasOpen = isOpen && !isPairCompare;
  if (!wasViewerOpen) {
    viewerPrevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  currentDetail = detail;
  currentStage = initialStage;
  viewerMode = initialMode === 'compare' && hasComparisonSource(detail) ? 'compare' : 'view';
  isPairCompare = false;
  navCallback = onNav;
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

export function openPairCompare(leftUrl, leftLabel, rightUrl, rightLabel) {
  const els = getEls();
  if (!els.modal) return;
  const wasViewerOpen = isOpen;
  if (!wasViewerOpen) {
    viewerPrevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  isPairCompare = true;
  viewerMode = 'compare';
  currentDetail = null;
  navCallback = null;
  splitPct = 50;
  zoom = 1;
  panX = 0;
  panY = 0;

  if (els.genLabel) els.genLabel.textContent = 'COMPARE';
  if (els.lblLeft) els.lblLeft.textContent = leftLabel || 'Image A';
  if (els.lblRight) els.lblRight.textContent = rightLabel || 'Image B';
  setImgUrl(els.imgLeft, leftUrl);
  setImgUrl(els.imgRight, rightUrl);
  els.modal.classList.remove('hidden');
  els.modal.style.display = 'flex';
  isOpen = true;
  if (!wasViewerOpen) lockPageScroll();
  renderViewer();
  els.modal.querySelector('[data-action="viewer-close"]')?.focus?.({ preventScroll: true });
}

export function closeViewer() {
  const wasViewerOpen = isOpen;
  draggingSplit = false;
  panning = false;
  spaceHeld = false;
  const { modal } = getEls();
  if (modal) {
    modal.classList.add('hidden');
    modal.style.display = 'none';
  }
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
      renderViewer();
      return;
    case 'viewer-cmp-source':
      if (isPairCompare || !currentDetail?.urls?.ref || !currentDetail?.urls?.raw) return;
      cmpLeftSource = cmpLeftSource === 'ref' ? 'raw' : 'ref';
      renderViewer();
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
      navCallback?.(-1);
      return;
    case 'viewer-next':
      navCallback?.(1);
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
    ev.preventDefault();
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
  if (!isPairCompare) {
    if (ev.key === 'ArrowLeft') {
      ev.preventDefault();
      navCallback?.(-1);
      return true;
    }
    if (ev.key === 'ArrowRight') {
      ev.preventDefault();
      navCallback?.(1);
      return true;
    }
    if (ev.code === 'KeyC' || ev.key === 'c' || ev.key === 'C') {
      if (hasComparisonSource(currentDetail)) {
        viewerMode = viewerMode === 'compare' ? 'view' : 'compare';
        renderViewer();
      }
      return true;
    }
    if (ev.code === 'Digit1' || ev.key === '1') {
      currentStage = 'out';
      viewerMode = 'view';
      renderViewer();
      return true;
    }
    if ((ev.code === 'Digit2' || ev.key === '2') && currentDetail?.urls?.raw) {
      currentStage = 'raw';
      viewerMode = 'view';
      renderViewer();
      return true;
    }
    if ((ev.code === 'Digit3' || ev.key === '3') && currentDetail?.urls?.ref) {
      currentStage = 'ref';
      viewerMode = 'view';
      renderViewer();
      return true;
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

  slider.addEventListener('dblclick', () => {
    if (!isOpen) return;
    if (zoom > 1.05) resetZoom();
    else setZoomAt(2.2);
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
    { passive: true }
  );
}
