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
