/**
 * NoFrame Studio — Unified Fullscreen Lightbox & Split Compare Slider.
 */

let isOpen = false;
let viewerMode = 'view'; // 'view' | 'compare'
let isPairCompare = false;
let currentStage = 'out'; // 'out' | 'raw' | 'ref'
let currentDetail = null;
let navCallback = null; // (delta: -1 | 1) => void
let splitPct = 50;
let dragging = false;

function getEls() {
  return {
    modal: document.getElementById('cmp-modal'),
    modeSwitch: document.getElementById('viewer-mode-switch'),
    btnView: document.getElementById('viewer-mode-view'),
    btnCompare: document.getElementById('viewer-mode-compare'),
    genLabel: document.getElementById('viewer-gen-label'),
    barView: document.getElementById('viewer-bar-view'),
    barCompare: document.getElementById('viewer-bar-compare'),
    lblLeft: document.getElementById('cmp-flt-lbl-left'),
    lblRight: document.getElementById('cmp-flt-lbl-right'),
    stageOut: document.getElementById('viewer-stage-out'),
    stageRaw: document.getElementById('viewer-stage-raw'),
    stageRef: document.getElementById('viewer-stage-ref'),
    navPrev: document.getElementById('viewer-nav-prev'),
    navNext: document.getElementById('viewer-nav-next'),
    stageSlider: document.getElementById('cmp-stage-slider'),
    imgRight: document.getElementById('cmp-img-right'),
    imgLeft: document.getElementById('cmp-img-left'),
    splitBar: document.getElementById('cmp-split-bar'),
  };
}

function setSplit(pct) {
  splitPct = Math.max(0, Math.min(100, pct));
  const { imgLeft, splitBar } = getEls();
  if (imgLeft) imgLeft.style.clipPath = `inset(0 ${100 - splitPct}% 0 0)`;
  if (splitBar) splitBar.style.left = `${splitPct}%`;
}

function renderViewer() {
  const els = getEls();
  if (!els.modal) return;

  const showCompare = isPairCompare || viewerMode === 'compare';

  if (els.modeSwitch) els.modeSwitch.style.display = isPairCompare ? 'none' : 'inline-flex';
  if (els.barView) els.barView.style.display = showCompare ? 'none' : 'inline-flex';
  if (els.barCompare) els.barCompare.style.display = showCompare ? 'inline-flex' : 'none';
  if (els.navPrev) els.navPrev.style.display = !isPairCompare && navCallback ? 'flex' : 'none';
  if (els.navNext) els.navNext.style.display = !isPairCompare && navCallback ? 'flex' : 'none';

  const activeBtnCls = 'px-2.5 py-1 rounded-md bg-white/15 text-white font-semibold transition-all cursor-pointer';
  const idleBtnCls = 'px-2.5 py-1 rounded-md text-white/60 hover:text-white transition-all cursor-pointer';
  if (els.btnView) els.btnView.className = showCompare ? idleBtnCls : activeBtnCls;
  if (els.btnCompare) els.btnCompare.className = showCompare ? activeBtnCls : idleBtnCls;

  if (els.imgLeft) els.imgLeft.style.display = showCompare ? 'block' : 'none';
  if (els.splitBar) els.splitBar.style.display = showCompare ? 'block' : 'none';
  if (els.stageSlider) {
    els.stageSlider.classList.toggle('cursor-ew-resize', showCompare);
  }

  if (!isPairCompare && currentDetail) {
    const urls = currentDetail.urls || {};
    if (els.genLabel) els.genLabel.textContent = `GEN #${currentDetail.seq || '—'}`;
    if (els.stageRaw) els.stageRaw.style.display = urls.raw ? 'inline-block' : 'none';
    if (els.stageRef) els.stageRef.style.display = urls.ref ? 'inline-block' : 'none';

    const stageActive = 'px-2.5 py-1 rounded-md bg-[var(--fs-acc)]/20 text-[var(--fs-acc)] font-semibold transition-all cursor-pointer';
    const stageIdle = 'px-2.5 py-1 rounded-md text-white/60 hover:text-white transition-all cursor-pointer';
    if (els.stageOut) els.stageOut.className = currentStage === 'out' ? stageActive : stageIdle;
    if (els.stageRaw) els.stageRaw.className = currentStage === 'raw' ? stageActive : stageIdle;
    if (els.stageRef) els.stageRef.className = currentStage === 'ref' ? stageActive : stageIdle;

    if (showCompare) {
      const leftUrl = urls.ref || urls.raw || urls.out || '';
      const rightUrl = urls.out || '';
      if (els.lblLeft) els.lblLeft.textContent = urls.ref ? 'Reference' : urls.raw ? 'Pre-upscale' : 'Result';
      if (els.lblRight) els.lblRight.textContent = 'Result';
      if (els.imgLeft) els.imgLeft.src = leftUrl;
      if (els.imgRight) els.imgRight.src = rightUrl;
      setSplit(splitPct);
    } else {
      const url = urls[currentStage] || urls.out || '';
      if (els.imgRight) els.imgRight.src = url;
    }
  }
}

export function openLightbox(detail, initialStage = 'out', initialMode = 'view', onNav = null) {
  if (!detail) return;
  currentDetail = detail;
  currentStage = initialStage;
  viewerMode = initialMode;
  isPairCompare = false;
  navCallback = onNav;
  splitPct = 50;

  const { modal } = getEls();
  if (!modal) return;
  modal.classList.remove('hidden');
  modal.style.display = 'flex';
  isOpen = true;
  renderViewer();
}

export function openPairCompare(leftUrl, leftLabel, rightUrl, rightLabel) {
  isPairCompare = true;
  viewerMode = 'compare';
  currentDetail = null;
  navCallback = null;
  splitPct = 50;

  const els = getEls();
  if (!els.modal) return;
  if (els.genLabel) els.genLabel.textContent = 'COMPARE';
  if (els.lblLeft) els.lblLeft.textContent = leftLabel || 'Image A';
  if (els.lblRight) els.lblRight.textContent = rightLabel || 'Image B';
  if (els.imgLeft) els.imgLeft.src = leftUrl || '';
  if (els.imgRight) els.imgRight.src = rightUrl || '';
  els.modal.classList.remove('hidden');
  els.modal.style.display = 'flex';
  isOpen = true;
  renderViewer();
  setSplit(50);
}

export function closeViewer() {
  const { modal } = getEls();
  if (!modal) return;
  modal.classList.add('hidden');
  modal.style.display = 'none';
  isOpen = false;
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
    if (ev.key === 'c' || ev.key === 'C') {
      viewerMode = viewerMode === 'compare' ? 'view' : 'compare';
      renderViewer();
      return true;
    }
    if (ev.key === '1') {
      currentStage = 'out';
      viewerMode = 'view';
      renderViewer();
      return true;
    }
    if (ev.key === '2' && currentDetail?.urls?.raw) {
      currentStage = 'raw';
      viewerMode = 'view';
      renderViewer();
      return true;
    }
    if (ev.key === '3' && currentDetail?.urls?.ref) {
      currentStage = 'ref';
      viewerMode = 'view';
      renderViewer();
      return true;
    }
  }
  return false;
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

  slider.addEventListener('pointerdown', (e) => {
    if (!isPairCompare && viewerMode !== 'compare') return;
    dragging = true;
    slider.setPointerCapture?.(e.pointerId);
    updateFromClientX(e.clientX);
  });
  slider.addEventListener('pointermove', (e) => {
    if (!dragging) return;
    updateFromClientX(e.clientX);
  });
  slider.addEventListener('pointerup', () => {
    dragging = false;
  });
  slider.addEventListener('pointercancel', () => {
    dragging = false;
  });
}
