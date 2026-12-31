/**
 * DOM utilities, XSS escaping, toast notifications, and delegated data-action router.
 */

export function esc(val) {
  return String(val ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

export function $(selector, root = document) {
  return root.querySelector(selector);
}

export function $$(selector, root = document) {
  return Array.from(root.querySelectorAll(selector));
}

export function formatDuration(totalSeconds) {
  const s = Math.round(Number(totalSeconds) || 0);
  if (s <= 0) return '0s';
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  if (m < 60) return `${m}m ${String(r).padStart(2, '0')}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${String(m % 60).padStart(2, '0')}m`;
}

let toastHostBound = false;

function ensureToastStackHost() {
  const stack = document.getElementById('fs-toast-stack');
  if (!stack) return null;
  if (!toastHostBound) {
    toastHostBound = true;
    document.addEventListener('fullscreenchange', ensureToastStackHost);
  }
  const setupDlg = document.getElementById('setup-dialog');
  const targetParent = document.fullscreenElement || (setupDlg?.open ? setupDlg : document.body);
  if (targetParent && stack.parentElement !== targetParent) {
    targetParent.appendChild(stack);
  }
  return stack;
}

export function showToast(message, kind = 'info', durationMs = 3500) {
  const stack = ensureToastStackHost();
  if (!stack) return null;

  const el = document.createElement('div');
  el.className = `fs-toast ${kind === 'ok' ? 'is-ok' : kind === 'err' ? 'is-err' : kind === 'warn' ? 'is-warn' : ''}`;
  el.innerHTML = `<span class="flex-1">${esc(message)}</span>`;
  stack.appendChild(el);

  if (durationMs > 0) {
    setTimeout(() => {
      el.style.opacity = '0';
      el.style.transform = 'translateY(-4px)';
      el.style.transition = 'opacity 0.2s, transform 0.2s';
      setTimeout(() => el.remove(), 220);
    }, durationMs);
  }
  return el;
}

export function showReloadBanner(message, buttonLabel) {
  const stack = ensureToastStackHost();
  if (!stack || document.getElementById('fs-reload-banner')) return;

  const el = document.createElement('div');
  el.id = 'fs-reload-banner';
  el.className = 'fs-toast is-warn';
  el.innerHTML = `
    <span class="flex-1">${esc(message)}</span>
    <button type="button" class="btn btn-sm btn-primary text-xs !h-6 !px-2.5" data-action="reload-page">${esc(buttonLabel)}</button>
  `;
  stack.appendChild(el);
}

export function closeAllDropdowns(exceptId = null) {
  document.querySelectorAll('.select-menu.show, .select-menu.open').forEach((menu) => {
    if (menu.id !== exceptId) {
      menu.classList.remove('show', 'open');
      const cs = menu.closest('.custom-select');
      const trigger = cs?.querySelector('.select-btn');
      if (trigger) trigger.setAttribute('aria-expanded', 'false');
      const arrow = trigger?.querySelector('svg');
      if (arrow) arrow.style.transform = 'none';
    }
  });
}

export function toggleDropdown(menuId) {
  const menu = document.getElementById(menuId);
  if (!menu) return;
  const wasOpen = menu.classList.contains('show') || menu.classList.contains('open');
  closeAllDropdowns();
  if (!wasOpen) {
    menu.classList.add('show', 'open');
    const trigger = menu.closest('.custom-select')?.querySelector('.select-btn');
    if (trigger) trigger.setAttribute('aria-expanded', 'true');
    const arrow = trigger?.querySelector('svg');
    if (arrow) arrow.style.transform = 'rotate(180deg)';
  }
}

export function toggleSection(targetId, headerEl) {
  const wrapper = document.getElementById(targetId);
  if (!wrapper) return;
  const willOpen = !wrapper.classList.contains('open');
  clearTimeout(wrapper._settleTimer);
  if (!willOpen) {
    wrapper.classList.remove('settled');
  }
  wrapper.classList.toggle('open', willOpen);
  const bar = headerEl?.closest?.('.fs-toggle-bar') || headerEl;
  if (bar) {
    bar.classList.toggle('open', willOpen);
    bar.setAttribute('aria-expanded', String(willOpen));
  }
  document
    .querySelectorAll(`[data-action="toggle-section"][data-target="${CSS.escape(targetId)}"]`)
    .forEach((btn) => btn.setAttribute('aria-expanded', String(willOpen)));
  if (willOpen) {
    wrapper._settleTimer = setTimeout(() => {
      if (wrapper.classList.contains('open')) {
        wrapper.classList.add('settled');
      }
    }, 310);

    const targetEl = bar?.parentElement || wrapper;
    const scrollBottomIntoView = () => {
      const rect = targetEl.getBoundingClientRect();
      const excess = rect.bottom + 32 - window.innerHeight;
      if (excess > 0) {
        window.scrollBy({ top: excess, behavior: 'smooth' });
      }
    };
    setTimeout(scrollBottomIntoView, 90);
    setTimeout(scrollBottomIntoView, 280);
  }
}

let activeConfirmResolver = null;
let confirmModalBound = false;
let confirmScrollLocked = false;
let confirmPrevFocus = null;
let pageScrollLockCount = 0;
let lockedScrollY = 0;

export function lockPageScroll() {
  pageScrollLockCount += 1;
  if (pageScrollLockCount === 1) {
    lockedScrollY = window.scrollY || document.documentElement.scrollTop || 0;
    document.body.style.setProperty('--fs-lock-top', `-${lockedScrollY}px`);
    document.documentElement.classList.add('fs-scroll-lock');
    document.body.classList.add('fs-scroll-lock');
  }
}

export function unlockPageScroll() {
  if (pageScrollLockCount <= 0) return;
  pageScrollLockCount -= 1;
  if (pageScrollLockCount === 0) {
    const y = lockedScrollY;
    lockedScrollY = 0;
    document.documentElement.classList.remove('fs-scroll-lock');
    document.body.classList.remove('fs-scroll-lock');
    document.body.style.removeProperty('--fs-lock-top');
    window.scrollTo(0, y);
  }
}

function resolveConfirmModal(result) {
  const modal = document.getElementById('fs-confirm-modal');
  if (modal) {
    modal.classList.remove('is-open');
    if (modal.parentElement && modal.parentElement !== document.body) {
      document.body.appendChild(modal);
    }
  }
  if (confirmScrollLocked) {
    confirmScrollLocked = false;
    unlockPageScroll();
  }
  const fn = activeConfirmResolver;
  activeConfirmResolver = null;
  const prevFocus = confirmPrevFocus;
  confirmPrevFocus = null;
  if (prevFocus?.isConnected) {
    try {
      prevFocus.focus({ preventScroll: true });
    } catch (_) {}
  }
  if (fn) fn(Boolean(result));
}

function ensureConfirmModalBound() {
  if (confirmModalBound) return;
  const modal = document.getElementById('fs-confirm-modal');
  if (!modal) return;
  confirmModalBound = true;

  modal.addEventListener('click', (ev) => {
    if (ev.target === modal) resolveConfirmModal(false);
  });
  document.getElementById('fs-confirm-cancel')?.addEventListener('click', () => resolveConfirmModal(false));
  document.getElementById('fs-confirm-ok')?.addEventListener('click', () => resolveConfirmModal(true));
}

export function isConfirmModalOpen() {
  return Boolean(document.getElementById('fs-confirm-modal')?.classList.contains('is-open'));
}

export function trapModalTabKey(ev, container) {
  if (ev.key !== 'Tab' || !container) return false;
  const focusables = Array.from(
    container.querySelectorAll(
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    )
  ).filter((el) => el.offsetParent !== null);
  if (!focusables.length) {
    ev.preventDefault();
    return true;
  }
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  const active = document.activeElement;
  if (!container.contains(active)) {
    ev.preventDefault();
    (ev.shiftKey ? last : first).focus();
    return true;
  }
  if (ev.shiftKey && active === first) {
    ev.preventDefault();
    last.focus();
    return true;
  }
  if (!ev.shiftKey && active === last) {
    ev.preventDefault();
    first.focus();
    return true;
  }
  return true;
}

export function handleConfirmModalKey(ev) {
  if (!isConfirmModalOpen()) return false;
  if (ev.key === 'Escape') {
    ev.preventDefault();
    resolveConfirmModal(false);
    return true;
  }
  if (ev.key === 'Enter') {
    const ae = document.activeElement;
    if (ae && ae.id === 'fs-confirm-cancel') {
      ev.preventDefault();
      resolveConfirmModal(false);
      return true;
    }
    ev.preventDefault();
    resolveConfirmModal(true);
    return true;
  }
  if (ev.key === ' ') {
    const modal = document.getElementById('fs-confirm-modal');
    if (!modal?.contains(document.activeElement)) {
      ev.preventDefault();
    }
    return true;
  }
  if (ev.key === 'Tab') {
    const cancelBtn = document.getElementById('fs-confirm-cancel');
    const okBtn = document.getElementById('fs-confirm-ok');
    if (cancelBtn && okBtn) {
      ev.preventDefault();
      if (document.activeElement === cancelBtn) okBtn.focus();
      else cancelBtn.focus();
    }
    return true;
  }
  return true;
}

export function showConfirmModal({
  title = 'Are you sure?',
  message = '',
  confirmLabel = 'Confirm',
  cancelLabel = 'Cancel',
  kicker = 'Confirm Action',
  danger = true,
} = {}) {
  ensureConfirmModalBound();
  const modal = document.getElementById('fs-confirm-modal');
  if (!modal) {
    return Promise.resolve(window.confirm(`${title}\n\n${message}`));
  }
  if (activeConfirmResolver) {
    resolveConfirmModal(false);
  }

  const titleEl = document.getElementById('fs-confirm-title');
  const descEl = document.getElementById('fs-confirm-desc');
  const okBtn = document.getElementById('fs-confirm-ok');
  const cancelBtn = document.getElementById('fs-confirm-cancel');

  if (titleEl) titleEl.textContent = title;
  if (descEl) descEl.textContent = message;
  if (okBtn) {
    okBtn.textContent = confirmLabel;
    okBtn.className = danger
      ? 'btn btn-sm btn-danger w-full text-xs font-semibold'
      : 'btn btn-sm btn-primary w-full text-xs font-semibold';
  }
  if (cancelBtn) cancelBtn.textContent = cancelLabel;

  // Native Browser Fullscreen and open <dialog> render in the Top Layer.
  // Reparent the confirm modal inside the active top-layer host while open.
  const setupDlg = document.getElementById('setup-dialog');
  const host = document.fullscreenElement || (setupDlg?.open ? setupDlg : document.body);
  if (host && modal.parentElement !== host) {
    host.appendChild(modal);
  }

  confirmPrevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  modal.classList.add('is-open');
  if (!confirmScrollLocked) {
    confirmScrollLocked = true;
    lockPageScroll();
  }
  (danger ? cancelBtn : okBtn)?.focus();

  return new Promise((resolve) => {
    activeConfirmResolver = resolve;
  });
}

export async function copyImageUrlToClipboard(url) {
  if (!url) throw new Error('No image available');
  if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined') {
    throw new Error('Image clipboard is not supported by this browser');
  }
  const resp = await fetch(url);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  let blob = await resp.blob();
  if (blob.type !== 'image/png') {
    const bmp = await createImageBitmap(blob);
    const cv = document.createElement('canvas');
    cv.width = bmp.width;
    cv.height = bmp.height;
    cv.getContext('2d').drawImage(bmp, 0, 0);
    bmp.close?.();
    blob = await new Promise((res, rej) =>
      cv.toBlob((b) => (b ? res(b) : rej(new Error('PNG encode failed'))), 'image/png'),
    );
  }
  await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]);
}

/* ---------------- Floating Viewport-Aware Tooltip Portal ---------------- */

let tooltipsBound = false;
let tooltipEl = null;
let tooltipTitleEl = null;
let tooltipBodyEl = null;
let tooltipTarget = null;
let tooltipTimer = null;

function ensureTooltipEl() {
  if (tooltipEl) return tooltipEl;
  tooltipEl = document.getElementById('fs-tooltip');
  if (!tooltipEl) {
    tooltipEl = document.createElement('div');
    tooltipEl.id = 'fs-tooltip';
    tooltipEl.setAttribute('role', 'tooltip');
    tooltipEl.setAttribute('aria-hidden', 'true');
    tooltipEl.innerHTML = `<div class="fs-tip-title"></div><div class="fs-tip-body"></div><span class="fs-tip-arrow" aria-hidden="true"></span>`;
  }
  tooltipTitleEl = tooltipEl.querySelector('.fs-tip-title');
  tooltipBodyEl = tooltipEl.querySelector('.fs-tip-body');
  const setupDlg = document.getElementById('setup-dialog');
  const host = document.fullscreenElement || (setupDlg?.open ? setupDlg : document.body);
  if (host && tooltipEl.parentElement !== host) {
    host.appendChild(tooltipEl);
  }
  return tooltipEl;
}

export function hideTooltip() {
  clearTimeout(tooltipTimer);
  tooltipTimer = null;
  tooltipTarget = null;
  if (!tooltipEl) return;
  tooltipEl.classList.remove('is-visible', 'is-bottom');
  tooltipEl.setAttribute('aria-hidden', 'true');
}

function positionTooltip(target) {
  if (!target || !document.contains(target)) {
    hideTooltip();
    return;
  }
  const bodyText = (target.getAttribute('data-tip') || '').trim();
  if (!bodyText) {
    hideTooltip();
    return;
  }
  const titleText = (target.getAttribute('data-tip-title') || '').trim();
  const tip = ensureTooltipEl();
  const setupDlg = document.getElementById('setup-dialog');
  const host = document.fullscreenElement || (setupDlg?.open ? setupDlg : document.body);
  if (host && tip.parentElement !== host) {
    host.appendChild(tip);
  }

  if (tooltipTitleEl) tooltipTitleEl.textContent = titleText;
  if (tooltipBodyEl) tooltipBodyEl.textContent = bodyText;

  tip.classList.remove('is-visible', 'is-bottom');
  tip.style.left = '0px';
  tip.style.top = '0px';

  const tipW = tip.offsetWidth || 240;
  const tipH = tip.offsetHeight || 48;
  const r = target.getBoundingClientRect();
  const margin = 12;
  const gap = 10;

  let top = r.top - tipH - gap;
  let isBottom = false;
  if (top < margin && r.bottom + tipH + gap <= window.innerHeight - margin) {
    top = r.bottom + gap;
    isBottom = true;
  }
  top = Math.max(margin, Math.min(window.innerHeight - tipH - margin, top));

  const targetCenterX = r.left + r.width / 2;
  let left = targetCenterX - tipW / 2;
  left = Math.max(margin, Math.min(window.innerWidth - tipW - margin, left));

  const arrowX = Math.max(12, Math.min(tipW - 12, targetCenterX - left));
  tip.style.left = `${Math.round(left)}px`;
  tip.style.top = `${Math.round(top)}px`;
  tip.style.setProperty('--tip-arrow-x', `${Math.round(arrowX)}px`);
  tip.classList.toggle('is-bottom', isBottom);
  tip.classList.add('is-visible');
  tip.setAttribute('aria-hidden', 'false');
}

function scheduleTooltip(target, delayMs) {
  clearTimeout(tooltipTimer);
  tooltipTarget = target;
  if (delayMs <= 0) {
    positionTooltip(target);
    return;
  }
  tooltipTimer = setTimeout(() => {
    if (tooltipTarget === target) {
      positionTooltip(target);
    }
  }, delayMs);
}

export function initTooltips() {
  if (tooltipsBound) return;
  tooltipsBound = true;

  document.addEventListener('mouseover', (ev) => {
    const target = ev.target?.closest?.('[data-tip]');
    if (!target) {
      if (tooltipTarget) hideTooltip();
      return;
    }
    if (target === tooltipTarget) return;
    const delay = target.classList?.contains('chip') ? 200 : 60;
    scheduleTooltip(target, delay);
  });

  document.addEventListener('mouseout', (ev) => {
    if (!tooltipTarget) return;
    const rel = ev.relatedTarget;
    if (rel && tooltipTarget.contains(rel)) return;
    const nextTarget = rel?.closest?.('[data-tip]');
    if (!nextTarget || nextTarget !== tooltipTarget) {
      hideTooltip();
    }
  });

  document.addEventListener('focusin', (ev) => {
    const target = ev.target?.closest?.('[data-tip]');
    if (target) {
      scheduleTooltip(target, 0);
    }
  });

  document.addEventListener('focusout', (ev) => {
    if (!tooltipTarget) return;
    const rel = ev.relatedTarget;
    if (rel && tooltipTarget.contains(rel)) return;
    hideTooltip();
  });

  document.addEventListener('pointerdown', hideTooltip, { capture: true, passive: true });
  document.addEventListener('scroll', hideTooltip, { capture: true, passive: true });
  window.addEventListener('resize', hideTooltip, { passive: true });
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape' && tooltipTarget) {
      hideTooltip();
    }
  });
}
