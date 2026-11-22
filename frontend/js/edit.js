/**
 * NoFrame Studio — Qwen Edit tab controller.
 *
 * Manages prompts, live Prompt Pills (with mutually exclusive groups),
 * Modifier Sliders, Ref 2 / Ref 3 slots, Advanced Settings + ui_settings_v2 persistence,
 * live resolution preview, Enhance Prompt, Generate with Qwen (lossless PNG Blobs),
 * Result Preview / Compare / Result -> Canvas, and Load from Library / Queue.
 */
import { state, setState } from './state.js';
import { apiFetch } from './api.js';
import { esc, showToast, closeAllDropdowns } from './dom.js';
import {
  exportCanvasBlobs,
  loadCanvasImage,
  clearCanvasAll,
  getCanvasState,
  onCanvasChange,
} from './canvas.js';
import { openPairCompare } from './viewer.js';

const AUTO_MAX_SIDE = 1024;
const RES_LABELS = {
  auto: 'Auto (1024 max)',
  '1536': '1536',
  '1280': '1280',
  '1024': '1024',
  '896': '896',
  '768': '768',
  '640': '640',
};
const UPSCALE_LABELS = {
  lanczos: 'Lanczos',
  ultrasharp: '4x-UltraSharp',
};

let pillDefs = [];
let sliderDefs = [];
let modelDefs = [{ id: 'uc_int8', label: 'UC int8 (Q6) — Uncensored' }];
let loraList = [];

let activePillIds = new Set();
let sliderValues = {}; // { slider_id: number }
let currentSettings = {
  auto_enhance: true,
  keep_style: true,
  upscale: false,
  upscale_method: 'lanczos',
  model: 'uc_int8',
  lora: '',
  lora_strength: 0.7,
  resolution: 'auto',
  seed: -1,
  steps: 25,
  denoise: 0.9,
  feathering: 4.0,
};

const refs = {
  ref2: { blob: null, url: null, w: 0, h: 0 },
  ref3: { blob: null, url: null, w: 0, h: 0 },
};

let sourceGenId = null;
let lastResult = null; // { genId, outUrl, rawUrl, refUrl, seed, elapsedS }
let enhancing = false;
let settingsSaveTimer = null;
let settingsDirty = false;
let hydrated = false;
let tabSwitchFn = null;
let studioSubtabFn = null;

export function registerEditNavCallbacks({ onSwitchTab, onStudioSubtab } = {}) {
  tabSwitchFn = onSwitchTab || null;
  studioSubtabFn = onStudioSubtab || null;
}

/* ---------------- Helpers ---------------- */

function sliderKey(v) {
  const f = Number(v);
  return Math.abs(f - Math.round(f)) < 1e-6 ? String(Math.round(f)) : String(Number(f.toFixed(4)));
}

function sliderScaleVals(sl) {
  const mn = Number(sl.min);
  const mx = Number(sl.max);
  const st = Number(sl.step);
  if (!(st > 0) || mx <= mn) return [mn];
  const out = [];
  for (let i = 0; i < 64; i++) {
    const v = mn + i * st;
    if (v > mx + 1e-6) break;
    out.push(Number(v.toFixed(4)));
  }
  return out.length ? out : [mn];
}

function formatNum(v, decimals = 2) {
  return Number(v).toFixed(decimals);
}

function buildSettingsPayload() {
  return {
    ...currentSettings,
    pills: Array.from(activePillIds),
    sliders: { ...sliderValues },
  };
}

function flushSettingsNow({ keepalive = false } = {}) {
  if (!hydrated || !settingsDirty) return;
  clearTimeout(settingsSaveTimer);
  settingsSaveTimer = null;
  settingsDirty = false;
  const payload = buildSettingsPayload();
  if (keepalive) {
    try {
      fetch('/api/ui-settings', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        keepalive: true,
      }).catch(() => {});
    } catch (_) {}
    return;
  }
  apiFetch('/api/ui-settings', { method: 'PUT', json: payload }).catch((err) => {
    console.warn('[edit save settings]', err);
  });
}

function scheduleSettingsSave() {
  if (!hydrated) return;
  settingsDirty = true;
  clearTimeout(settingsSaveTimer);
  settingsSaveTimer = setTimeout(() => {
    flushSettingsNow({ keepalive: false });
  }, 400);
}

function syncClearButtons() {
  const pIn = document.getElementById('prompt-input');
  const pBtn = document.getElementById('btn-clear-prompt');
  if (pIn && pBtn) pBtn.style.display = pIn.value.trim() ? 'inline-block' : 'none';

  const fIn = document.getElementById('final-prompt');
  const fBtn = document.getElementById('btn-clear-final-prompt');
  if (fIn && fBtn) fBtn.style.display = fIn.value.trim() ? 'inline-block' : 'none';
}

/* ---------------- Resolution Preview ---------------- */

export function updateResolutionPreview() {
  const el = document.getElementById('res-preview-text');
  if (!el) return;

  const cv = getCanvasState();
  let sw = 0;
  let sh = 0;
  let srcLabel = '';
  if (cv.hasImage && cv.w > 0 && cv.h > 0) {
    sw = cv.w;
    sh = cv.h;
  } else if (refs.ref2.w > 0 && refs.ref2.h > 0) {
    sw = refs.ref2.w;
    sh = refs.ref2.h;
    srcLabel = ' (Ref 2)';
  } else if (refs.ref3.w > 0 && refs.ref3.h > 0) {
    sw = refs.ref3.w;
    sh = refs.ref3.h;
    srcLabel = ' (Ref 3)';
  }

  const res = String(currentSettings.resolution || 'auto').toLowerCase();
  if (!sw || !sh) {
    const side = res === 'auto' ? AUTO_MAX_SIDE : Math.max(256, Math.round((Number(res) || AUTO_MAX_SIDE) / 16) * 16);
    el.textContent = `Source: — → Qwen render: ${side} × ${side} px (t2i)`;
    return;
  }

  const maxSide =
    res === 'auto'
      ? Math.min(Math.max(sw, sh), AUTO_MAX_SIDE)
      : Math.max(256, Math.round((Number(res) || AUTO_MAX_SIDE) / 16) * 16);
  const scale = Math.min(1, maxSide / Math.max(sw, sh));
  const rw = Math.max(256, Math.round((sw * scale) / 16) * 16);
  const rh = Math.max(256, Math.round((sh * scale) / 16) * 16);
  const upNote = currentSettings.upscale ? ` → upscale ${sw} × ${sh}` : '';
  el.textContent = `Source${srcLabel}: ${sw} × ${sh} px → Qwen render: ${rw} × ${rh} px${upNote}`;
}

/* ---------------- Pills & Sliders Rendering ---------------- */

function renderPills() {
  const box = document.getElementById('edit-pills-container');
  const badge = document.getElementById('badge-pills-count');
  const resetBtn = document.getElementById('btn-reset-pills');
  if (!box) return;

  const visible = pillDefs.filter((p) => !p.hidden);
  const validIds = new Set(visible.map((p) => p.id));
  for (const id of Array.from(activePillIds)) {
    if (!validIds.has(id)) activePillIds.delete(id);
  }

  if (badge) {
    badge.textContent = String(activePillIds.size);
    badge.style.display = 'inline-flex';
    badge.classList.toggle('empty', activePillIds.size === 0);
  }
  if (resetBtn) {
    resetBtn.style.display = 'inline-block';
    resetBtn.classList.toggle('is-hidden', activePillIds.size === 0);
  }

  if (!visible.length) {
    box.innerHTML = `<div class="text-[11px] text-[var(--fs-mut)]">No visible prompt pills. Add them in Studio.</div>`;
    return;
  }

  const groups = new Map();
  for (const p of visible) {
    const cat = (p.cat || '').trim() || 'General';
    if (!groups.has(cat)) groups.set(cat, []);
    groups.get(cat).push(p);
  }

  const checkSvg =
    '<svg class="w-3 h-3 text-[var(--fs-acc)] flex-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12l5 5l10 -10"/></svg>';

  let html = '';
  for (const [cat, list] of groups.entries()) {
    html += `<div><div class="text-[10px] text-[var(--fs-mut)] uppercase font-semibold mb-1.5 tracking-wider">${esc(cat)}</div><div class="flex flex-wrap gap-1.5">`;
    for (const p of list) {
      const on = activePillIds.has(p.id);
      const tipAttr = p.tip ? ` data-tip="${esc(p.tip)}"` : '';
      html += `<button type="button" class="chip${on ? ' active' : ''}" data-action="edit-toggle-pill" data-pill-id="${esc(p.id)}"${tipAttr}>${on ? checkSvg : ''}${esc(p.label)}</button>`;
    }
    html += `</div></div>`;
  }
  box.innerHTML = html;
}

function togglePill(pillId) {
  const pill = pillDefs.find((p) => p.id === pillId);
  if (!pill) return;

  if (activePillIds.has(pillId)) {
    activePillIds.delete(pillId);
  } else {
    // Enforce mutually exclusive pill.group
    const grp = (pill.group || '').trim();
    if (grp) {
      for (const other of pillDefs) {
        if ((other.group || '').trim() === grp && other.id !== pillId) {
          activePillIds.delete(other.id);
        }
      }
    }
    activePillIds.add(pillId);
  }
  renderPills();
  scheduleSettingsSave();
}

function renderSliders() {
  const box = document.getElementById('edit-sliders-container');
  const badge = document.getElementById('badge-sliders-count');
  const resetBtn = document.getElementById('btn-reset-sliders');
  if (!box) return;

  const visible = sliderDefs.filter((s) => !s.hidden);
  const validIds = new Set(visible.map((s) => s.id));
  for (const k of Object.keys(sliderValues)) {
    if (!validIds.has(k)) delete sliderValues[k];
  }

  let activeCount = 0;
  for (const sl of visible) {
    const defVal = Number(sl.default ?? 0);
    const curVal = sliderValues[sl.id] !== undefined ? Number(sliderValues[sl.id]) : defVal;
    if (Math.abs(curVal - defVal) > 1e-6) activeCount++;
  }

  if (badge) {
    badge.textContent = String(activeCount);
    badge.style.display = 'inline-flex';
    badge.classList.toggle('empty', activeCount === 0);
  }
  if (resetBtn) {
    resetBtn.style.display = 'inline-block';
    resetBtn.classList.toggle('is-hidden', activeCount === 0);
  }

  if (!visible.length) {
    box.innerHTML = `<div class="text-[11px] text-[var(--fs-mut)]">No visible modifier sliders. Configure them in Studio.</div>`;
    return;
  }

  box.innerHTML = visible
    .map((sl, idx) => {
      const defVal = Number(sl.default ?? 0);
      const curVal = sliderValues[sl.id] !== undefined ? Number(sliderValues[sl.id]) : defVal;
      const vals = sliderScaleVals(sl);
      const isNeutral = Math.abs(curVal - defVal) < 1e-6;
      const key = sliderKey(curVal);
      const stepHint = isNeutral ? 'neutral' : ((sl.steps || {})[key] || '').slice(0, 34);
      const valText = isNeutral ? `${key} (neutral)` : stepHint ? `${key} · ${stepHint}` : key;
      const borderCls = idx > 0 ? ' pt-1.5 border-t border-[var(--fs-line-0)]' : '';
      const tipHtml = sl.tip
        ? `<span class="fs-info-tip" data-tip="${esc(sl.tip)}"><svg class="w-3.5 h-3.5 text-[var(--fs-mut)] hover:text-[var(--fs-acc)] transition-colors cursor-help" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg></span>`
        : '';

      const ticksHtml = vals
        .map((v, ti) => {
          const pct = vals.length > 1 ? (ti / (vals.length - 1)) * 100 : 0;
          const major = Math.abs(v - defVal) < 1e-6 || ti === 0 || ti === vals.length - 1;
          const k = sliderKey(v);
          const lbl = Math.abs(v - defVal) < 1e-6 ? `${k} (neutral)` : k;
          return `<div class="fs-tick${major ? ' major' : ''}" style="left:${pct.toFixed(1)}%" data-tick-val="${esc(v)}" title="${esc(lbl)}"></div>`;
        })
        .join('');

      return `
        <div class="space-y-0.5${borderCls}" data-edit-slider="${esc(sl.id)}">
          <div class="flex justify-between items-center text-xs gap-2">
            <span class="text-[var(--fs-text)] text-[11.5px] font-medium flex items-center gap-1.5 truncate">${esc(sl.label)}${tipHtml}</span>
            <span class="font-mono text-[10.5px] shrink-0 ${isNeutral ? 'text-[var(--fs-mut)]' : 'text-[var(--fs-acc)]'}" data-slider-val-lbl="${esc(sl.id)}">${esc(valText)}</span>
          </div>
          <div class="slider-box">
            <input type="range" class="edit-mod-slider" data-slider-id="${esc(sl.id)}" min="${esc(sl.min)}" max="${esc(sl.max)}" step="${esc(sl.step)}" value="${esc(curVal)}" data-default="${esc(defVal)}">
            <div class="fs-ticks fs-ticks-pos">${ticksHtml}</div>
          </div>
        </div>`;
    })
    .join('');
}

function updateModifierSliderValue(slId, rawVal) {
  const sl = sliderDefs.find((s) => s.id === slId);
  if (!sl) return;
  const v = Number(rawVal);
  const defVal = Number(sl.default ?? 0);
  if (Math.abs(v - defVal) < 1e-6) {
    delete sliderValues[slId];
  } else {
    sliderValues[slId] = v;
  }

  // Update label & badge without destroying DOM while dragging
  const lbl = document.querySelector(`[data-slider-val-lbl="${CSS.escape(slId)}"]`);
  if (lbl) {
    const isNeutral = Math.abs(v - defVal) < 1e-6;
    const key = sliderKey(v);
    const stepHint = isNeutral ? 'neutral' : ((sl.steps || {})[key] || '').slice(0, 34);
    lbl.textContent = isNeutral ? `${key} (neutral)` : stepHint ? `${key} · ${stepHint}` : key;
    lbl.className = `font-mono text-[10.5px] shrink-0 ${isNeutral ? 'text-[var(--fs-mut)]' : 'text-[var(--fs-acc)]'}`;
  }

  const visible = sliderDefs.filter((s) => !s.hidden);
  let activeCount = 0;
  for (const s of visible) {
    const dv = Number(s.default ?? 0);
    const cv = sliderValues[s.id] !== undefined ? Number(sliderValues[s.id]) : dv;
    if (Math.abs(cv - dv) > 1e-6) activeCount++;
  }
  const badge = document.getElementById('badge-sliders-count');
  const resetBtn = document.getElementById('btn-reset-sliders');
  if (badge) {
    badge.textContent = String(activeCount);
    badge.style.display = 'inline-flex';
    badge.classList.toggle('empty', activeCount === 0);
  }
  if (resetBtn) {
    resetBtn.style.display = 'inline-block';
    resetBtn.classList.toggle('is-hidden', activeCount === 0);
  }
  scheduleSettingsSave();
}

/* ---------------- Advanced Settings & Models ---------------- */

function renderModelsAndLoras() {
  const mMenu = document.getElementById('select-model-menu');
  if (mMenu) {
    mMenu.innerHTML = modelDefs
      .map((m) => {
        const sel = m.id === currentSettings.model ? ' selected' : '';
        return `<div class="select-opt${sel}" data-action="edit-select-opt" data-field="model" data-value="${esc(m.id)}">${esc(m.label)}</div>`;
      })
      .join('');
  }

  // Validate saved lora against live disk list
  if (currentSettings.lora && !loraList.includes(currentSettings.lora)) {
    currentSettings.lora = '';
  }

  const lMenu = document.getElementById('select-lora-menu');
  if (lMenu) {
    const opts = [{ value: '', label: '(No LoRA)' }, ...loraList.map((f) => ({ value: f, label: f }))];
    lMenu.innerHTML = opts
      .map((o) => {
        const sel = o.value === (currentSettings.lora || '') ? ' selected' : '';
        return `<div class="select-opt${sel}" data-action="edit-select-opt" data-field="lora" data-value="${esc(o.value)}">${esc(o.label)}</div>`;
      })
      .join('');
  }

  syncSettingsToDOM();
}

function syncSettingsToDOM() {
  const autoEl = document.getElementById('q-auto-enhance');
  const keepEl = document.getElementById('q-keep-style');
  const upsEl = document.getElementById('q-upscale');
  if (autoEl) autoEl.checked = Boolean(currentSettings.auto_enhance);
  if (keepEl) keepEl.checked = Boolean(currentSettings.keep_style);
  if (upsEl) upsEl.checked = Boolean(currentSettings.upscale);

  // Model label
  const mObj = modelDefs.find((m) => m.id === currentSettings.model) || modelDefs[0];
  const mTxt = document.getElementById('selected-model-text');
  if (mTxt && mObj) mTxt.textContent = mObj.label.split('—')[0].trim();

  // LoRA label & strength visibility
  const loraVal = currentSettings.lora || '';
  const lTxt = document.getElementById('selected-lora-text');
  if (lTxt) lTxt.textContent = loraVal || '(No LoRA)';
  const loraWrap = document.getElementById('lora-strength-wrap');
  if (loraWrap) loraWrap.classList.toggle('hidden', !loraVal);

  // Resolution label
  const resVal = String(currentSettings.resolution || 'auto');
  const rTxt = document.getElementById('selected-res-text');
  if (rTxt) rTxt.textContent = RES_LABELS[resVal] || resVal;

  // Upscale method label
  const uVal = String(currentSettings.upscale_method || 'lanczos').toLowerCase();
  const uTxt = document.getElementById('selected-upscale-text');
  if (uTxt) uTxt.textContent = UPSCALE_LABELS[uVal] || 'Lanczos';

  // Mark selected options in menus
  for (const [menuId, val] of [
    ['select-model-menu', currentSettings.model],
    ['select-lora-menu', loraVal],
    ['select-res-menu', resVal],
    ['select-upscale-menu', uVal],
  ]) {
    document.querySelectorAll(`#${menuId} .select-opt`).forEach((opt) => {
      opt.classList.toggle('selected', (opt.dataset.value ?? '') === String(val ?? ''));
    });
  }

  // Seed & sliders
  const seedIn = document.getElementById('input-seed');
  if (seedIn) seedIn.value = String(currentSettings.seed ?? -1);

  const denEl = document.getElementById('slider-denoise');
  const denVal = document.getElementById('val-denoise');
  if (denEl) denEl.value = String(currentSettings.denoise);
  if (denVal) denVal.textContent = formatNum(currentSettings.denoise, 2);

  const stEl = document.getElementById('slider-steps');
  const stVal = document.getElementById('val-steps');
  if (stEl) stEl.value = String(currentSettings.steps);
  if (stVal) stVal.textContent = String(Math.round(currentSettings.steps));

  const lsEl = document.getElementById('slider-lora-s');
  const lsVal = document.getElementById('val-lora-s');
  if (lsEl) lsEl.value = String(currentSettings.lora_strength);
  if (lsVal) lsVal.textContent = formatNum(currentSettings.lora_strength, 2);

  const ftEl = document.getElementById('slider-feather');
  const ftVal = document.getElementById('val-feather');
  if (ftEl) ftEl.value = String(currentSettings.feathering);
  if (ftVal) ftVal.textContent = `${formatNum(currentSettings.feathering, 1)}%`;

  updateResolutionPreview();
}

/* ---------------- Ref 2 / Ref 3 Slots ---------------- */

function readImageDims(blob) {
  return new Promise((resolve) => {
    const url = URL.createObjectURL(blob);
    const im = new Image();
    im.onload = () => {
      resolve({ url, w: im.naturalWidth || 0, h: im.naturalHeight || 0 });
    };
    im.onerror = () => {
      URL.revokeObjectURL(url);
      resolve({ url: null, w: 0, h: 0 });
    };
    im.src = url;
  });
}

async function setRefBlob(slot, blob) {
  if (!refs[slot]) return;
  if (refs[slot].url) {
    URL.revokeObjectURL(refs[slot].url);
  }
  const preview = document.getElementById(`${slot}-preview`);
  const ph = document.getElementById(`${slot}-placeholder`);
  const clr = document.getElementById(`${slot}-clear`);

  if (!blob) {
    refs[slot] = { blob: null, url: null, w: 0, h: 0 };
    if (preview) {
      preview.src = '';
      preview.classList.add('hidden');
    }
    if (ph) ph.classList.remove('hidden');
    if (clr) clr.classList.add('hidden');
    updateResolutionPreview();
    return;
  }

  const info = await readImageDims(blob);
  refs[slot] = { blob, url: info.url, w: info.w, h: info.h };
  if (preview && info.url) {
    preview.src = info.url;
    preview.classList.remove('hidden');
  }
  if (ph) ph.classList.add('hidden');
  if (clr) clr.classList.remove('hidden');
  updateResolutionPreview();
}

async function setRefFromUrl(slot, url) {
  if (!url) {
    await setRefBlob(slot, null);
    return;
  }
  try {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    await setRefBlob(slot, blob);
  } catch (err) {
    console.warn(`[edit load ${slot}]`, err);
    await setRefBlob(slot, null);
  }
}

async function pasteToRefSlot(slot) {
  if (!navigator.clipboard?.read) {
    showToast('Clipboard image read is not supported in this browser — drag & drop instead', 'warn', 3000);
    return;
  }
  try {
    const items = await navigator.clipboard.read();
    for (const item of items) {
      const imgType = item.types.find((t) => t.startsWith('image/'));
      if (imgType) {
        const blob = await item.getType(imgType);
        await setRefBlob(slot, blob);
        showToast(`Pasted image into ${slot.toUpperCase()}`, 'ok', 2000);
        return;
      }
    }
    showToast('No image found in clipboard', 'info', 2200);
  } catch (err) {
    showToast(`Clipboard paste failed: ${err.message}`, 'warn', 2800);
  }
}

/* ---------------- Status Matrix & Result Preview ---------------- */

function renderStatusRow(status, text, badgeText) {
  const dot = document.getElementById('gen-status-dot');
  const txtEl = document.getElementById('gen-status-text');
  const bdgEl = document.getElementById('gen-status-badge');
  if (!dot || !txtEl || !bdgEl) return;

  setState({ editStatus: status });

  const styles = {
    idle: {
      dot: 'w-2 h-2 rounded-full bg-[var(--fs-line-3)] flex-none',
      txt: 'text-[11.5px] font-medium text-[var(--fs-mut)] truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md bg-[var(--fs-card-2)] border border-[var(--fs-line)] font-mono text-[var(--fs-mut)] font-medium shrink-0',
    },
    enhancing: {
      dot: 'w-2 h-2 rounded-full bg-amber-400 animate-pulse flex-none',
      txt: 'text-[11.5px] font-medium text-amber-300 truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md bg-amber-500/15 border border-amber-400/35 font-mono text-amber-300 font-medium shrink-0',
    },
    queued: {
      dot: 'w-2 h-2 rounded-full bg-sky-400 animate-pulse flex-none',
      txt: 'text-[11.5px] font-medium text-[var(--fs-text-hi)] truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md bg-sky-500/15 border border-sky-400/35 font-mono text-sky-300 font-medium shrink-0',
    },
    running: {
      dot: 'w-2 h-2 rounded-full bg-[var(--fs-acc)] animate-pulse flex-none',
      txt: 'text-[11.5px] font-medium text-[var(--fs-text-hi)] truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md bg-[rgba(163,179,80,0.14)] border border-[rgba(163,179,80,0.35)] font-mono text-[var(--fs-acc)] font-medium shrink-0',
    },
    done: {
      dot: 'w-2 h-2 rounded-full bg-[var(--fs-acc)] flex-none',
      txt: 'text-[11.5px] font-medium text-[var(--fs-text-hi)] truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md bg-[rgba(163,179,80,0.12)] border border-[rgba(163,179,80,0.25)] font-mono text-[var(--fs-acc)] font-medium shrink-0',
    },
    error: {
      dot: 'w-2 h-2 rounded-full bg-rose-400 flex-none',
      txt: 'text-[11.5px] font-medium text-rose-300 truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md bg-rose-500/15 border border-rose-400/35 font-mono text-rose-300 font-medium shrink-0',
    },
  };

  const st = styles[status] || styles.idle;
  dot.className = st.dot;
  txtEl.className = st.txt;
  txtEl.textContent = text;
  bdgEl.className = st.bdg;
  bdgEl.textContent = badgeText;
}

function renderResultPreview() {
  const img = document.getElementById('result-img');
  const empty = document.getElementById('result-empty');
  const btnToCanvas = document.getElementById('btn-result-to-canvas');
  const btnCmp = document.getElementById('btn-result-compare');
  const seedDisp = document.getElementById('used-seed-display');
  const copyBtn = document.getElementById('copy-seed-btn');
  const reuseBtn = document.getElementById('reuse-seed-btn');

  if (!lastResult || !lastResult.outUrl) {
    if (img) {
      img.src = '';
      img.classList.add('hidden');
    }
    if (empty) empty.classList.remove('hidden');
    if (btnToCanvas) btnToCanvas.disabled = true;
    if (btnCmp) btnCmp.disabled = true;
    if (seedDisp) {
      seedDisp.textContent = '—';
      seedDisp.className = 'font-mono text-xs text-[var(--fs-mut)] font-semibold tracking-wider select-all';
    }
    if (copyBtn) copyBtn.disabled = true;
    if (reuseBtn) reuseBtn.disabled = true;
    return;
  }

  if (img) {
    img.src = `${lastResult.outUrl}?t=${Date.now()}`;
    img.classList.remove('hidden');
  }
  if (empty) empty.classList.add('hidden');
  if (btnToCanvas) btnToCanvas.disabled = false;
  if (btnCmp) btnCmp.disabled = false;
  if (seedDisp) {
    seedDisp.textContent = String(lastResult.seed ?? '—');
    seedDisp.className = 'font-mono text-xs text-[var(--fs-acc)] font-semibold tracking-wider select-all';
  }
  if (copyBtn) copyBtn.disabled = false;
  if (reuseBtn) reuseBtn.disabled = false;
}

export function onEditQueueState(q) {
  if (enhancing) return;
  if (!q) return;

  if (q.running && q.current_job) {
    const pct = Math.round(q.progress_pct || 0);
    const phase = q.phase || 'Generating';
    if (q.finishing_current) {
      renderStatusRow('running', `Paused · finishing current (${phase})`, `${pct}%`);
    } else {
      renderStatusRow('running', phase, `${pct}%`);
    }
  } else if (q.items && q.items.length > 0) {
    if (q.paused) {
      renderStatusRow('queued', `Queue paused · ${q.items.length} waiting`, 'paused');
    } else {
      renderStatusRow('queued', `Queued · ${q.items.length} waiting`, 'queued');
    }
  } else if (state.editStatus === 'running' || state.editStatus === 'queued') {
    if (lastResult) {
      renderStatusRow('done', `Ready · ${lastResult.elapsedS}s`, 'done');
    } else {
      renderStatusRow('idle', 'Idle — ready to generate', 'idle');
    }
  }
}

export function onEditJobDone(ev) {
  if (!ev || !ev.out_url) return;
  lastResult = {
    genId: ev.gen_id,
    outUrl: ev.out_url,
    rawUrl: ev.raw_url || null,
    refUrl: ev.ref_url || null,
    seed: ev.seed,
    elapsedS: ev.elapsed_s ?? 0,
  };
  renderResultPreview();
  if (!state.queue?.running) {
    renderStatusRow('done', `Ready · ${lastResult.elapsedS}s`, 'done');
  }
  showToast(`Generation done (${lastResult.elapsedS}s · seed ${ev.seed})`, 'ok', 2800);
}

export function onEditJobError(ev) {
  if (!ev) return;
  if (ev.interrupted) {
    renderStatusRow('idle', 'Generation stopped', 'stopped');
    showToast('Generation stopped', 'warn', 2400);
  } else {
    renderStatusRow('error', ev.message || 'Generation failed', 'error');
    showToast(`Generation failed: ${ev.message || 'Unknown error'}`, 'err', 4500);
  }
}

/* ---------------- Enhance & Generate Actions ---------------- */

async function buildFormData(paramsObj) {
  const fd = new FormData();
  fd.append('params', JSON.stringify(paramsObj));
  const { image, mask } = await exportCanvasBlobs();
  if (image) fd.append('image', image, 'image.png');
  if (mask) fd.append('mask', mask, 'mask.png');
  if (refs.ref2.blob) fd.append('ref2', refs.ref2.blob, 'ref2.png');
  if (refs.ref3.blob) fd.append('ref3', refs.ref3.blob, 'ref3.png');
  return fd;
}

export async function triggerEnhance() {
  if (enhancing) return;
  enhancing = true;

  const btn = document.getElementById('btn-enhance');
  const lbl = document.getElementById('btn-enhance-label');
  if (btn) btn.disabled = true;
  if (lbl) lbl.textContent = 'Enhancing…';
  renderStatusRow('enhancing', 'Enhancing prompt with Qwen VL 4B…', 'enhancing');

  try {
    const promptText = document.getElementById('prompt-input')?.value || '';
    const finalText = document.getElementById('final-prompt')?.value || '';
    const params = {
      prompt: promptText,
      final_prompt: finalText,
      keep_style: Boolean(currentSettings.keep_style),
      pills: Array.from(activePillIds),
      sliders: { ...sliderValues },
    };
    const fd = await buildFormData(params);
    const res = await apiFetch('/api/enhance', { method: 'POST', body: fd });
    const fIn = document.getElementById('final-prompt');
    if (fIn && res?.final_prompt !== undefined) {
      fIn.value = res.final_prompt;
      syncClearButtons();
    }
    showToast('Prompt enhanced', 'ok', 2200);
    if (state.queue?.running) {
      enhancing = false;
      onEditQueueState(state.queue);
    } else if (lastResult) {
      renderStatusRow('done', `Ready · ${lastResult.elapsedS}s`, 'done');
    } else {
      renderStatusRow('idle', 'Prompt enhanced — ready to generate', 'ready');
    }
  } catch (err) {
    renderStatusRow('error', `Enhance failed: ${err.message}`, 'error');
    showToast(`Enhance failed: ${err.message}`, 'err', 4000);
  } finally {
    enhancing = false;
    if (btn) btn.disabled = false;
    if (lbl) lbl.textContent = 'Enhance Prompt';
  }
}

export async function triggerGenerate() {
  const btn = document.getElementById('btn-generate');
  const lbl = document.getElementById('btn-generate-label');
  if (btn) btn.disabled = true;
  if (lbl) lbl.textContent = 'Submitting…';

  try {
    const promptText = document.getElementById('prompt-input')?.value || '';
    const finalText = document.getElementById('final-prompt')?.value || '';
    const seedRaw = document.getElementById('input-seed')?.value ?? '-1';
    const seedNum = Number.isFinite(Number(seedRaw)) && seedRaw.trim() !== '' ? Math.trunc(Number(seedRaw)) : -1;

    const params = {
      prompt: promptText,
      final_prompt: finalText,
      auto_enhance: Boolean(currentSettings.auto_enhance),
      keep_style: Boolean(currentSettings.keep_style),
      mask_crop: true,
      upscale: Boolean(currentSettings.upscale),
      upscale_method: currentSettings.upscale_method || 'lanczos',
      pills: Array.from(activePillIds),
      sliders: { ...sliderValues },
      model: currentSettings.model || 'uc_int8',
      lora: currentSettings.lora || null,
      lora_strength: Number(currentSettings.lora_strength ?? 0.7),
      resolution: String(currentSettings.resolution || 'auto'),
      seed: seedNum,
      steps: Math.round(Number(currentSettings.steps ?? 25)),
      denoise: Number(currentSettings.denoise ?? 0.9),
      feathering: Number(currentSettings.feathering ?? 4.0),
      source_gen_id: sourceGenId,
    };

    const fd = await buildFormData(params);
    const res = await apiFetch('/api/generate', { method: 'POST', body: fd });
    const pos = res?.position ?? 1;
    if (!state.queue?.running) {
      renderStatusRow('queued', `Submitted to queue (#${pos})`, 'queued');
    }
    showToast(pos > 1 ? `Added to queue (#${pos})` : 'Generation started', 'ok', 2200);
  } catch (err) {
    renderStatusRow('error', `Submit failed: ${err.message}`, 'error');
    showToast(`Generate failed: ${err.message}`, 'err', 4000);
  } finally {
    if (btn) btn.disabled = false;
    if (lbl) lbl.textContent = 'Generate with Qwen';
  }
}

/* ---------------- Cross-Tab Loaders (Library & Queue -> Editor) ---------------- */

export async function sendImageToCanvas(url, { sourceId = null, toastMsg = null } = {}) {
  if (!url) {
    showToast('No image available to send', 'warn', 2200);
    return;
  }
  tabSwitchFn?.('qwen');
  try {
    await loadCanvasImage(url, { resetMask: true, persist: true });
    sourceGenId = sourceId;
    updateResolutionPreview();
    if (toastMsg) showToast(toastMsg, 'ok', 2000);
  } catch (err) {
    showToast(`Failed to load image on canvas: ${err.message}`, 'err', 3200);
  }
}

function applyParamsToEditor(params, { promptRaw = '', finalPrompt = '' } = {}) {
  const pIn = document.getElementById('prompt-input');
  const fIn = document.getElementById('final-prompt');
  if (pIn) pIn.value = promptRaw || '';
  if (fIn) {
    const trimmedFinal = (finalPrompt || '').trim();
    const trimmedRaw = (promptRaw || '').trim();
    fIn.value = trimmedFinal && trimmedFinal !== trimmedRaw ? trimmedFinal : '';
  }
  syncClearButtons();

  const p = params || {};
  currentSettings.auto_enhance = p.auto_enhance !== undefined ? Boolean(p.auto_enhance) : p.enhance !== undefined ? Boolean(p.enhance) : currentSettings.auto_enhance;
  currentSettings.keep_style = p.keep_style !== undefined ? Boolean(p.keep_style) : currentSettings.keep_style;
  currentSettings.upscale = p.upscale !== undefined ? Boolean(p.upscale) : currentSettings.upscale;
  if (p.upscale_method && p.upscale_method !== 'off') {
    currentSettings.upscale_method = String(p.upscale_method).toLowerCase();
  }
  if (p.model) currentSettings.model = String(p.model);
  currentSettings.lora = p.lora && !String(p.lora).startsWith('(') ? String(p.lora) : '';
  if (p.lora_strength !== undefined) currentSettings.lora_strength = Number(p.lora_strength);
  if (p.resolution) currentSettings.resolution = String(p.resolution);
  else if (p.max_side) currentSettings.resolution = String(p.max_side);
  if (p.seed !== undefined) currentSettings.seed = Number(p.seed);
  if (p.steps !== undefined) currentSettings.steps = Number(p.steps);
  if (p.denoise !== undefined) currentSettings.denoise = Number(p.denoise);
  if (p.feathering !== undefined) currentSettings.feathering = Number(p.feathering);

  activePillIds = new Set(Array.isArray(p.pills) ? p.pills : Array.isArray(p.pill_ids) ? p.pill_ids : []);
  sliderValues = {};
  if (p.sliders && typeof p.sliders === 'object' && !Array.isArray(p.sliders)) {
    for (const [k, v] of Object.entries(p.sliders)) {
      sliderValues[k] = Number(v);
    }
  }

  renderPills();
  renderSliders();
  syncSettingsToDOM();
  scheduleSettingsSave();
}

export async function loadRecordInEditor(detail) {
  if (!detail) return;
  tabSwitchFn?.('qwen');

  const urls = detail.urls || {};
  sourceGenId = detail.id || null;

  applyParamsToEditor(detail.params || {}, {
    promptRaw: detail.prompt_raw || detail.prompt || '',
    finalPrompt: detail.prompt || '',
  });

  if (urls.ref) {
    try {
      await loadCanvasImage(urls.ref, {
        maskSource: urls.mask || null,
        resetMask: true,
        persist: true,
      });
    } catch (err) {
      showToast(`Could not load source photo: ${err.message}`, 'warn', 3000);
    }
  } else {
    clearCanvasAll({ persist: true });
  }

  await Promise.all([setRefFromUrl('ref2', urls.ref2 || null), setRefFromUrl('ref3', urls.ref3 || null)]);
  updateResolutionPreview();
  showToast(`Loaded GEN #${detail.seq || ''} in Editor`, 'ok', 2200);
}

export async function loadQueueJobInEditor(jobId) {
  if (!jobId) return;
  try {
    const data = await apiFetch(`/api/queue/${encodeURIComponent(jobId)}`);
    tabSwitchFn?.('qwen');

    const params = data.params || {};
    const urls = data.urls || {};
    sourceGenId = params.source_gen_id || null;

    applyParamsToEditor(params, {
      promptRaw: params.prompt || '',
      finalPrompt: params.final_prompt || '',
    });

    if (urls.image) {
      await loadCanvasImage(urls.image, {
        maskSource: urls.mask || null,
        resetMask: true,
        persist: true,
      });
    } else {
      clearCanvasAll({ persist: true });
    }

    await Promise.all([setRefFromUrl('ref2', urls.ref2 || null), setRefFromUrl('ref3', urls.ref3 || null)]);
    updateResolutionPreview();
    showToast('Loaded job parameters & images into Editor', 'ok', 2200);
  } catch (err) {
    if (err.status === 404) {
      showToast('Job already finished — load settings from Library', 'warn', 3200);
    } else {
      showToast(`Failed to load job: ${err.message}`, 'err', 3200);
    }
  }
}

/* ---------------- Delegated Actions & Events ---------------- */

export async function handleEditAction(action, el, ev) {
  switch (action) {
    case 'edit-clear-prompt': {
      const inp = document.getElementById('prompt-input');
      if (inp) {
        inp.value = '';
        inp.focus();
      }
      syncClearButtons();
      return;
    }
    case 'edit-clear-final-prompt': {
      const inp = document.getElementById('final-prompt');
      if (inp) {
        inp.value = '';
        inp.focus();
      }
      syncClearButtons();
      return;
    }
    case 'edit-toggle-pill':
      togglePill(el.dataset.pillId);
      return;
    case 'edit-reset-pills':
      ev?.stopPropagation();
      activePillIds.clear();
      renderPills();
      scheduleSettingsSave();
      return;
    case 'edit-goto-pills':
      ev?.stopPropagation();
      tabSwitchFn?.('studio');
      studioSubtabFn?.('pills');
      return;
    case 'edit-reset-sliders':
      ev?.stopPropagation();
      sliderValues = {};
      renderSliders();
      scheduleSettingsSave();
      return;
    case 'edit-goto-sliders':
      ev?.stopPropagation();
      tabSwitchFn?.('studio');
      studioSubtabFn?.('sliders');
      return;
    case 'edit-select-opt': {
      const field = el.dataset.field;
      const val = el.dataset.value ?? '';
      if (field && field in currentSettings) {
        currentSettings[field] = val;
        syncSettingsToDOM();
        scheduleSettingsSave();
      }
      closeAllDropdowns();
      return;
    }
    case 'ref-upload': {
      const slot = el.dataset.slot;
      document.getElementById(`${slot}-file-input`)?.click();
      return;
    }
    case 'ref-clear': {
      ev?.stopPropagation();
      const slot = el.dataset.slot;
      await setRefBlob(slot, null);
      return;
    }
    case 'ref-paste': {
      const slot = el.dataset.slot;
      await pasteToRefSlot(slot);
      return;
    }
    case 'edit-enhance':
      await triggerEnhance();
      return;
    case 'edit-generate':
      await triggerGenerate();
      return;
    case 'edit-result-to-canvas':
      if (lastResult?.outUrl) {
        await sendImageToCanvas(lastResult.outUrl, {
          sourceId: lastResult.genId,
          toastMsg: 'Result sent to canvas',
        });
      }
      return;
    case 'edit-result-compare':
      if (lastResult?.outUrl) {
        const leftUrl = lastResult.refUrl || lastResult.rawUrl || lastResult.outUrl;
        const leftLabel = lastResult.refUrl ? 'Reference' : lastResult.rawUrl ? 'Pre-upscale' : 'Result';
        openPairCompare(leftUrl, leftLabel, lastResult.outUrl, 'Result');
      }
      return;
    case 'edit-result-view':
      if (lastResult?.outUrl) {
        const leftUrl = lastResult.refUrl || lastResult.rawUrl || lastResult.outUrl;
        const leftLabel = lastResult.refUrl ? 'Reference' : lastResult.rawUrl ? 'Pre-upscale' : 'Result';
        openPairCompare(leftUrl, leftLabel, lastResult.outUrl, 'Result');
      }
      return;
    case 'edit-copy-seed':
      if (lastResult?.seed !== undefined && lastResult?.seed !== null) {
        await navigator.clipboard.writeText(String(lastResult.seed));
        const st = document.getElementById('copy-seed-status');
        if (st) {
          st.textContent = 'Copied!';
          setTimeout(() => {
            st.textContent = 'Copy';
          }, 1500);
        }
      }
      return;
    case 'edit-reuse-seed':
      if (lastResult?.seed !== undefined && lastResult?.seed !== null) {
        currentSettings.seed = Number(lastResult.seed);
        const inp = document.getElementById('input-seed');
        if (inp) inp.value = String(currentSettings.seed);
        scheduleSettingsSave();
        showToast(`Seed ${currentSettings.seed} set in Advanced Settings`, 'ok', 2000);
      }
      return;
    default:
      return;
  }
}

export function handleEditKey(ev) {
  if (state.activeTab !== 'qwen') return false;
  if ((ev.ctrlKey || ev.metaKey) && ev.key === 'Enter') {
    ev.preventDefault();
    triggerGenerate();
    return true;
  }
  return false;
}

/* ---------------- Bindings & Catalog Loading ---------------- */

function bindStaticInputs() {
  document.getElementById('prompt-input')?.addEventListener('input', syncClearButtons);
  document.getElementById('final-prompt')?.addEventListener('input', syncClearButtons);

  document.getElementById('q-auto-enhance')?.addEventListener('change', (e) => {
    currentSettings.auto_enhance = e.target.checked;
    scheduleSettingsSave();
  });
  document.getElementById('q-keep-style')?.addEventListener('change', (e) => {
    currentSettings.keep_style = e.target.checked;
    scheduleSettingsSave();
  });
  document.getElementById('q-upscale')?.addEventListener('change', (e) => {
    currentSettings.upscale = e.target.checked;
    updateResolutionPreview();
    scheduleSettingsSave();
  });

  document.getElementById('input-seed')?.addEventListener('change', (e) => {
    const v = Number(e.target.value);
    currentSettings.seed = Number.isFinite(v) && e.target.value.trim() !== '' ? Math.trunc(v) : -1;
    e.target.value = String(currentSettings.seed);
    scheduleSettingsSave();
  });

  // Advanced sliders
  const advBindings = [
    ['slider-denoise', 'denoise', 'val-denoise', (v) => formatNum(v, 2)],
    ['slider-steps', 'steps', 'val-steps', (v) => String(Math.round(v))],
    ['slider-lora-s', 'lora_strength', 'val-lora-s', (v) => formatNum(v, 2)],
    ['slider-feather', 'feathering', 'val-feather', (v) => `${formatNum(v, 1)}%`],
  ];
  for (const [elId, key, valId, fmt] of advBindings) {
    const inp = document.getElementById(elId);
    if (!inp) continue;
    inp.addEventListener('input', () => {
      currentSettings[key] = Number(inp.value);
      const vEl = document.getElementById(valId);
      if (vEl) vEl.textContent = fmt(currentSettings[key]);
      scheduleSettingsSave();
    });
  }

  // Dynamic modifier slider input delegation
  document.getElementById('edit-sliders-container')?.addEventListener('input', (e) => {
    const inp = e.target.closest('input.edit-mod-slider');
    if (!inp) return;
    updateModifierSliderValue(inp.dataset.sliderId, inp.value);
  });

  // Clickable tick marks for ALL .slider-box controls on Qwen Edit (static & dynamic)
  document.getElementById('page-qwen')?.addEventListener('click', (e) => {
    const tick = e.target.closest('.fs-tick');
    if (!tick) return;
    const box = tick.closest('.slider-box');
    const inp = box?.querySelector('input[type="range"]');
    if (!inp) return;
    let targetVal = tick.dataset.tickVal;
    if (targetVal === undefined) {
      const m = (tick.title || '').match(/-?\d+(?:\.\d+)?/);
      if (m) targetVal = m[0];
    }
    if (targetVal !== undefined) {
      inp.value = String(targetVal);
      inp.dispatchEvent(new Event('input', { bubbles: true }));
    }
  });

  // Ref 2 & Ref 3 file input + drag & drop
  for (const slot of ['ref2', 'ref3']) {
    const fi = document.getElementById(`${slot}-file-input`);
    fi?.addEventListener('change', () => {
      const f = fi.files?.[0];
      fi.value = '';
      if (f && f.type.startsWith('image/')) setRefBlob(slot, f);
    });
    const dz = document.getElementById(`${slot}-dropzone`);
    dz?.addEventListener('dragover', (e) => {
      e.preventDefault();
      dz.classList.add('border-[var(--fs-acc)]');
    });
    dz?.addEventListener('dragleave', () => {
      dz.classList.remove('border-[var(--fs-acc)]');
    });
    dz?.addEventListener('drop', (e) => {
      e.preventDefault();
      dz.classList.remove('border-[var(--fs-acc)]');
      const f = e.dataTransfer?.files?.[0];
      if (f && f.type.startsWith('image/')) setRefBlob(slot, f);
    });
  }

  onCanvasChange(() => {
    updateResolutionPreview();
  });

  window.addEventListener('pagehide', () => flushSettingsNow({ keepalive: true }));
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') {
      flushSettingsNow({ keepalive: true });
    }
  });
}

export async function refreshEditCatalogs({ reloadSettings = false } = {}) {
  try {
    const tasks = [
      apiFetch('/api/pills'),
      apiFetch('/api/sliders'),
      apiFetch('/api/models'),
    ];
    if (reloadSettings || !hydrated) {
      tasks.push(apiFetch('/api/ui-settings'));
    }
    const results = await Promise.all(tasks);
    pillDefs = Array.isArray(results[0]?.items) ? results[0].items : Array.isArray(results[0]) ? results[0] : [];
    sliderDefs = Array.isArray(results[1]?.items) ? results[1].items : Array.isArray(results[1]) ? results[1] : [];
    const modelsRes = results[2] || {};
    if (Array.isArray(modelsRes.models) && modelsRes.models.length) {
      modelDefs = modelsRes.models;
    }
    loraList = Array.isArray(modelsRes.loras) ? modelsRes.loras : [];

    if (results[3] && typeof results[3] === 'object') {
      const s = results[3];
      for (const k of Object.keys(currentSettings)) {
        if (s[k] !== undefined) currentSettings[k] = s[k];
      }
      activePillIds = new Set(Array.isArray(s.pills) ? s.pills : []);
      sliderValues = s.sliders && typeof s.sliders === 'object' ? { ...s.sliders } : {};
      hydrated = true;
    }

    renderPills();
    renderSliders();
    renderModelsAndLoras();
  } catch (err) {
    console.error('[edit load catalogs]', err);
  }
}

export function initEdit() {
  bindStaticInputs();
  renderResultPreview();
  renderStatusRow('idle', 'Idle — ready to generate', 'idle');
  syncClearButtons();
  refreshEditCatalogs({ reloadSettings: true });
}
