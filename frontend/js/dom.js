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

export function showToast(message, kind = 'info', durationMs = 3500) {
  const stack = document.getElementById('fs-toast-stack');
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
  const stack = document.getElementById('fs-toast-stack');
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
      const arrow = menu.closest('.custom-select')?.querySelector('.select-btn svg');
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
    const arrow = menu.closest('.custom-select')?.querySelector('.select-btn svg');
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
  if (headerEl) {
    headerEl.classList.toggle('open', willOpen);
  }
  if (willOpen) {
    wrapper._settleTimer = setTimeout(() => {
      if (wrapper.classList.contains('open')) {
        wrapper.classList.add('settled');
      }
    }, 310);

    const targetEl = headerEl?.parentElement || wrapper;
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

function resolveConfirmModal(result) {
  const modal = document.getElementById('fs-confirm-modal');
  if (modal) {
    modal.classList.remove('is-open');
    if (modal.parentElement && modal.parentElement !== document.body) {
      document.body.appendChild(modal);
    }
  }
  const fn = activeConfirmResolver;
  activeConfirmResolver = null;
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
  document.getElementById('fs-confirm-close')?.addEventListener('click', () => resolveConfirmModal(false));
  document.getElementById('fs-confirm-cancel')?.addEventListener('click', () => resolveConfirmModal(false));
  document.getElementById('fs-confirm-ok')?.addEventListener('click', () => resolveConfirmModal(true));
}

export function isConfirmModalOpen() {
  return Boolean(document.getElementById('fs-confirm-modal')?.classList.contains('is-open'));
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
    if (ae && (ae.id === 'fs-confirm-cancel' || ae.id === 'fs-confirm-close')) {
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
  const kickerEl = document.getElementById('fs-confirm-kicker');
  const dotEl = document.getElementById('fs-confirm-dot');

  if (titleEl) titleEl.textContent = title;
  if (descEl) descEl.textContent = message;
  if (okBtn) {
    okBtn.textContent = confirmLabel;
    okBtn.className = danger
      ? 'btn btn-sm btn-danger w-full text-xs font-semibold'
      : 'btn btn-sm btn-primary w-full text-xs font-semibold';
  }
  if (cancelBtn) cancelBtn.textContent = cancelLabel;
  if (kickerEl) {
    kickerEl.textContent = kicker;
    kickerEl.style.color = danger ? 'var(--fs-danger)' : 'var(--fs-acc)';
  }
  if (dotEl) {
    dotEl.style.background = danger ? 'var(--fs-danger)' : 'var(--fs-acc)';
  }

  // Native Browser Fullscreen renders only descendants of fullscreenElement in the Top Layer.
  // Reparent the confirm modal inside it while open so it never hides underneath fullscreen canvas.
  const fsEl = document.fullscreenElement;
  if (fsEl && !fsEl.contains(modal)) {
    fsEl.appendChild(modal);
  } else if (!fsEl && modal.parentElement !== document.body) {
    document.body.appendChild(modal);
  }

  modal.classList.add('is-open');
  setTimeout(() => okBtn?.focus(), 20);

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
