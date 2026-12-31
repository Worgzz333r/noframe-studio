/**
 * NoFrame Studio — Surface & Accent theme controller.
 *
 * Manages Obsidian/Graphite/Daylight/Paper surfaces and dynamic --fs-acc color tokens with
 * instant localStorage boot (zero flicker) and backend persistence via /api/ui-settings.
 */
import { apiFetch } from './api.js';

const STORAGE_SURFACE_KEY = 'fs_ui_surface_v2';
const STORAGE_ACCENT_KEY = 'fs_ui_accent';
const STORAGE_HEADER_KEY = 'fs_ui_header';

export const SURFACE_PRESETS = ['obsidian', 'graphite', 'daylight', 'paper'];
const LIGHT_SURFACES = new Set(['daylight', 'paper']);
export const HEADER_PRESETS = ['standard', 'compact'];

export const ACCENT_PRESETS = {
  olive: '#a3b350',
  sky: '#56b4e9',
  amber: '#e5a94c',
  lavender: '#a78bfa',
  coral: '#eb7a6c',
  mono: '#d4d6dc',
};

const HEX_RX = /^#[0-9a-f]{6}$/;

let currentSurface = 'obsidian';
let currentAccent = 'olive';
let currentHeader = 'standard';
let persistTimer = null;

function normalizeSurface(raw) {
  const s = String(raw || '').trim().toLowerCase();
  return SURFACE_PRESETS.includes(s) ? s : 'obsidian';
}

function normalizeHeader(raw) {
  return String(raw || '').trim().toLowerCase() === 'compact' ? 'compact' : 'standard';
}

function normalizeAccent(raw) {
  const s = String(raw || '').trim().toLowerCase();
  if (s in ACCENT_PRESETS || HEX_RX.test(s)) return s;
  return 'olive';
}

function resolveAccentHex(accent, isLight = false) {
  if (accent === 'mono') return isLight ? '#272930' : ACCENT_PRESETS.mono;
  return ACCENT_PRESETS[accent] || (HEX_RX.test(accent) ? accent : ACCENT_PRESETS.olive);
}

function computeAccentInk(hex) {
  const toLin = (c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  const r = toLin(parseInt(hex.slice(1, 3), 16) / 255);
  const g = toLin(parseInt(hex.slice(3, 5), 16) / 255);
  const b = toLin(parseInt(hex.slice(5, 7), 16) / 255);
  const lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
  return lum > 0.179 ? '#111215' : '#f6f7f9';
}

function syncThemeControls() {
  const isPreset = currentAccent in ACCENT_PRESETS;
  const isLight = LIGHT_SURFACES.has(currentSurface);
  const hex = resolveAccentHex(currentAccent, isLight);

  document.querySelectorAll('[data-action="theme-surface"]').forEach((btn) => {
    const active = btn.dataset.surface === currentSurface;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
  });

  document.querySelectorAll('[data-action="theme-accent"]').forEach((btn) => {
    const active = btn.dataset.accent === currentAccent;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
  });

  document.querySelectorAll('[data-action="theme-header"]').forEach((btn) => {
    const active = btn.dataset.header === currentHeader;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
  });

  const customWrap = document.getElementById('set-accent-custom-wrap');
  if (customWrap) customWrap.classList.toggle('active', !isPreset);

  const colorInp = document.getElementById('set-accent-color-input');
  if (colorInp && colorInp.value.toLowerCase() !== hex.toLowerCase()) {
    colorInp.value = hex;
  }

  const hexLbl = document.getElementById('set-accent-hex-label');
  if (hexLbl) hexLbl.textContent = hex;
}

function saveThemeToBackend(delayMs = 0) {
  clearTimeout(persistTimer);
  const run = () => {
    apiFetch('/api/ui-settings', {
      method: 'PUT',
      json: { ui_surface: currentSurface, ui_accent: currentAccent, ui_header: currentHeader },
    }).catch((err) => console.warn('[theme save]', err));
  };
  if (delayMs > 0) {
    persistTimer = setTimeout(run, delayMs);
  } else {
    run();
  }
}

function computeUiAccentHex(hex, isLight) {
  const toLin = (c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  const ri = parseInt(hex.slice(1, 3), 16);
  const gi = parseInt(hex.slice(3, 5), 16);
  const bi = parseInt(hex.slice(5, 7), 16);
  const lum = 0.2126 * toLin(ri / 255) + 0.7152 * toLin(gi / 255) + 0.0722 * toLin(bi / 255);
  if (isLight && lum > 0.42) {
    return `#${[ri, gi, bi].map((v) => Math.max(0, Math.min(255, Math.round(v * 0.58))).toString(16).padStart(2, '0')).join('')}`;
  }
  if (!isLight && lum < 0.08) {
    return `#${[ri, gi, bi].map((v) => Math.max(0, Math.min(255, Math.round(v * 0.45 + 255 * 0.55))).toString(16).padStart(2, '0')).join('')}`;
  }
  return hex;
}

let userTouchedTheme = false;

export function applyTheme(
  { surface, accent, header } = {},
  { persist = true, syncBackend = true, delayMs = 0 } = {},
) {
  if (syncBackend) userTouchedTheme = true;
  if (surface !== undefined) currentSurface = normalizeSurface(surface);
  if (accent !== undefined) currentAccent = normalizeAccent(accent);
  if (header !== undefined) currentHeader = normalizeHeader(header);

  const isLight = LIGHT_SURFACES.has(currentSurface);
  const hex = resolveAccentHex(currentAccent, isLight);
  const root = document.documentElement;
  root.dataset.surface = currentSurface;
  root.dataset.theme = isLight ? 'light' : 'dark';
  root.dataset.header = currentHeader;
  root.style.setProperty('--fs-acc', hex);
  root.style.setProperty('--fs-acc-ui', computeUiAccentHex(hex, isLight));
  root.style.setProperty('--fs-acc-ink', computeAccentInk(hex));

  if (persist) {
    try {
      localStorage.setItem(STORAGE_SURFACE_KEY, currentSurface);
      localStorage.setItem(STORAGE_ACCENT_KEY, currentAccent);
      localStorage.setItem(STORAGE_HEADER_KEY, currentHeader);
    } catch (_) {}
  }

  syncThemeControls();

  if (header !== undefined) {
    requestAnimationFrame(() => window.dispatchEvent(new Event('resize')));
  }

  if (syncBackend) {
    saveThemeToBackend(delayMs);
  }
}

export function handleThemeAction(action, el) {
  switch (action) {
    case 'theme-surface':
      applyTheme({ surface: el?.dataset?.surface || 'obsidian' });
      return;
    case 'theme-accent':
      applyTheme({ accent: el?.dataset?.accent || 'olive' });
      return;
    case 'theme-header':
      applyTheme({ header: el?.dataset?.header || 'standard' });
      return;
    case 'theme-reset':
      applyTheme({ surface: 'obsidian', accent: 'olive', header: 'standard' });
      return;
    default:
      return;
  }
}

export function initTheme() {
  let hasStoredSurface = false;
  let hasStoredAccent = false;
  let hasStoredHeader = false;
  let storedSurface = 'obsidian';
  let storedAccent = 'olive';
  let storedHeader = 'standard';
  try {
    const s = localStorage.getItem(STORAGE_SURFACE_KEY);
    const a = localStorage.getItem(STORAGE_ACCENT_KEY);
    const h = localStorage.getItem(STORAGE_HEADER_KEY);
    if (s) {
      hasStoredSurface = true;
      storedSurface = s;
    }
    if (a) {
      hasStoredAccent = true;
      storedAccent = a;
    }
    if (h) {
      hasStoredHeader = true;
      storedHeader = h;
    }
  } catch (_) {}

  applyTheme(
    { surface: storedSurface, accent: storedAccent, header: storedHeader },
    { persist: false, syncBackend: false },
  );

  const colorInp = document.getElementById('set-accent-color-input');
  if (colorInp) {
    colorInp.addEventListener('input', () => {
      applyTheme({ accent: colorInp.value }, { persist: true, syncBackend: true, delayMs: 250 });
    });
    colorInp.addEventListener('change', () => {
      applyTheme({ accent: colorInp.value }, { persist: true, syncBackend: true, delayMs: 0 });
    });
  }

  if (!hasStoredSurface || !hasStoredAccent || !hasStoredHeader) {
    apiFetch('/api/ui-settings')
      .then((settings) => {
        if (!settings || userTouchedTheme) return;
        const patch = {};
        if (!hasStoredSurface && settings.ui_surface) patch.surface = settings.ui_surface;
        if (!hasStoredAccent && settings.ui_accent) patch.accent = settings.ui_accent;
        if (!hasStoredHeader && settings.ui_header) patch.header = settings.ui_header;
        if (Object.keys(patch).length) {
          applyTheme(patch, { persist: true, syncBackend: false });
        }
      })
      .catch(() => {});
  }
}
