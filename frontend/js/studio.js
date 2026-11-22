/**
 * NoFrame Studio — Studio tab (Prompt Pills, Sliders Registry, Export / Import Pack).
 */
import { apiFetch } from './api.js';
import { esc, showToast } from './dom.js';

let pillsData = [];
let slidersData = [];

let activeSubtab = 'pills';
let activePillId = null; // null = creating new pill
let activeSliderId = null; // null = creating new slider

let pillSearch = '';
let pillCatFilter = 'all';
let pillSortMode = 'order'; // order | name
const selectedPillIds = new Set();

let sliderSearch = '';
let sliderSortMode = 'order'; // order | name
const selectedSliderIds = new Set();

let importMode = 'merge';
let parsedImportData = null;

function flashStudioStatus(msg) {
  const el = document.getElementById('studio-save-status');
  if (!el) return;
  el.textContent = msg;
  el.style.opacity = '1';
  el.style.transform = 'translateY(0)';
  clearTimeout(el._t);
  el._t = setTimeout(() => {
    el.style.opacity = '0';
    el.style.transform = 'translateY(2px)';
  }, 2400);
}

function stepKey(v) {
  const n = Math.round(Number(v) * 1e6) / 1e6;
  return Number.isInteger(n) ? String(n) : String(n);
}

function computeScaleVals(minV, maxV, stepV) {
  const lo = Number(minV);
  const hi = Number(maxV);
  const st = Number(stepV);
  if (!Number.isFinite(lo) || !Number.isFinite(hi) || !Number.isFinite(st) || st <= 0 || hi <= lo) {
    return [];
  }
  const n = Math.round((hi - lo) / st) + 1;
  if (n < 1 || n > 9) return [];
  const out = [];
  for (let i = 0; i < n; i++) {
    out.push(Math.round((lo + i * st) * 1e6) / 1e6);
  }
  return out;
}

function updateSubtabSlider(btnEl) {
  const slider = document.getElementById('fs-subtab-slider');
  if (!slider || !btnEl) return;
  slider.style.left = `${btnEl.offsetLeft}px`;
  slider.style.width = `${btnEl.offsetWidth}px`;
}

export function switchStudioSubtab(subtab) {
  if (!['pills', 'sliders', 'export'].includes(subtab)) return;
  activeSubtab = subtab;
  for (const key of ['pills', 'sliders', 'export']) {
    const sec = document.getElementById(`sec-studio-${key}`);
    const btn = document.getElementById(`subtab-${key}`);
    const active = key === subtab;
    if (sec) sec.style.display = active ? 'grid' : 'none';
    if (btn) {
      btn.classList.toggle('active', active);
      if (active) updateSubtabSlider(btn);
    }
  }
  if (subtab === 'export') {
    refreshExportPreview();
  }
}

// ── Datalist dynamic category suggestions ────────────────────────────────────

function syncCategoryDatalists() {
  const pillCats = new Set(['Skin', 'Film', 'Lighting', 'Body', 'Pose', 'Hair']);
  for (const p of pillsData) {
    if (p.cat) pillCats.add(p.cat);
  }
  const dlP = document.getElementById('studio-cat-suggestions');
  if (dlP) {
    dlP.innerHTML = Array.from(pillCats)
      .sort()
      .map((c) => `<option value="${esc(c)}"></option>`)
      .join('');
  }

  const slCats = new Set(['Anatomy', 'Skin', 'Expression', 'Lighting']);
  for (const s of slidersData) {
    if (s.cat) slCats.add(s.cat);
  }
  const dlS = document.getElementById('studio-sl-cats');
  if (dlS) {
    dlS.innerHTML = Array.from(slCats)
      .sort()
      .map((c) => `<option value="${esc(c)}"></option>`)
      .join('');
  }
}

// ── Pills Table & Editor ─────────────────────────────────────────────────────

function getFilteredPills() {
  const q = pillSearch.trim().toLowerCase();
  let list = pillsData.filter((p) => {
    if (pillCatFilter !== 'all') {
      const cat = p.cat || '';
      if (pillCatFilter === '__uncat__' ? cat !== '' : cat !== pillCatFilter) return false;
    }
    if (!q) return true;
    return (
      (p.label || '').toLowerCase().includes(q) ||
      (p.text || '').toLowerCase().includes(q) ||
      (p.cat || '').toLowerCase().includes(q) ||
      (p.group || '').toLowerCase().includes(q)
    );
  });
  if (pillSortMode === 'name') {
    list = [...list].sort((a, b) => (a.label || '').localeCompare(b.label || ''));
  }
  return list;
}

function updatePillBulkButtons() {
  const count = selectedPillIds.size;
  const visBtn = document.getElementById('btn-pills-vis');
  const delBtn = document.getElementById('btn-pills-del');
  if (visBtn) visBtn.disabled = count === 0;
  if (delBtn) delBtn.disabled = count === 0;
}

function renderPillCategoryChips() {
  const wrap = document.getElementById('studio-pill-cats');
  if (!wrap) return;
  const cats = Array.from(new Set(pillsData.map((p) => p.cat || '').filter(Boolean))).sort();
  const chips = [
    { key: 'all', label: `All (${pillsData.length})` },
    ...cats.map((c) => ({ key: c, label: c })),
  ];
  wrap.innerHTML = chips
    .map((c) => {
      const active = pillCatFilter === c.key;
      const cls = active
        ? 'px-2.5 py-0.5 rounded-full border border-[rgba(163,179,80,0.45)] bg-[rgba(163,179,80,0.14)] text-[var(--fs-acc)] font-medium text-[11px] transition-colors cursor-pointer'
        : 'px-2.5 py-0.5 rounded-full border border-[var(--fs-line)] bg-[var(--fs-field)] text-[var(--fs-mut)] hover:text-[var(--fs-text)] text-[11px] transition-colors cursor-pointer';
      return `<button type="button" data-action="pill-cat-filter" data-cat="${esc(c.key)}" class="${cls}">${esc(c.label)}</button>`;
    })
    .join('');
}

function renderPillsList() {
  const listEl = document.getElementById('studio-pills-list');
  const countEl = document.getElementById('studio-pills-count');
  if (countEl) countEl.textContent = `${pillsData.length} pills`;

  renderPillCategoryChips();

  const items = getFilteredPills();
  const pickAll = document.getElementById('pill-pick-all');
  if (pickAll) {
    pickAll.checked = items.length > 0 && items.every((p) => selectedPillIds.has(p.id));
  }
  updatePillBulkButtons();

  if (!listEl) return;
  if (!items.length) {
    listEl.innerHTML = `<div class="py-8 px-4 text-center text-xs text-[var(--fs-mut)]">No pills yet. Click <strong>New Pill</strong> to create one.</div>`;
    return;
  }

  listEl.innerHTML = items
    .map((p) => {
      const isActive = p.id === activePillId;
      const isChecked = selectedPillIds.has(p.id);
      const hiddenCls = p.hidden ? 'is-hidden' : '';
      const activeCls = isActive ? 'selected' : '';
      const eyeIcon = p.hidden
        ? `<svg class="w-3.5 h-3.5 text-[var(--fs-mut)]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><line x1="1" y1="1" x2="23" y2="23"/></svg>`
        : `<svg class="w-3.5 h-3.5 text-[var(--fs-acc)]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M10 12a2 2 0 1 0 4 0a2 2 0 0 0 -4 0"/><path d="M21 12c-2.4 4 -5.4 6 -9 6c-3.6 0 -6.6 -2 -9 -6c2.4 -4 5.4 -6 9 -6c3.6 0 6.6 2 9 6"/></svg>`;
      return `
        <div class="fs-pill-tr ${activeCls} ${hiddenCls}" data-action="pill-select-row" data-id="${esc(p.id)}">
          <label class="inline-flex items-center justify-center cursor-pointer" data-stop="1">
            <input type="checkbox" class="fs-check" data-pill-pick="${esc(p.id)}" ${isChecked ? 'checked' : ''}>
          </label>
          <div class="min-w-0">
            <div class="flex items-center gap-1.5">
              <span class="text-xs font-medium text-[var(--fs-text-hi)] truncate">${esc(p.label)}</span>
              ${p.group ? `<span class="text-[10px] font-mono px-1.5 py-0 rounded bg-[var(--fs-card-2)] border border-[var(--fs-line)] text-[var(--fs-mut)]">${esc(p.group)}</span>` : ''}
            </div>
            <div class="text-[11px] font-mono text-[var(--fs-mut)] truncate">${esc(p.text)}</div>
          </div>
          <span class="text-[11px] text-[var(--fs-mid)] truncate">${esc(p.cat || '—')}</span>
          <button type="button" data-action="pill-toggle-vis" data-id="${esc(p.id)}" class="p-1 rounded hover:bg-[var(--fs-hover)] ml-auto flex items-center justify-center" title="${p.hidden ? 'Show pill' : 'Hide pill'}">
            ${eyeIcon}
          </button>
        </div>
      `;
    })
    .join('');
}

function populatePillForm(pill) {
  const badge = document.getElementById('pill-editor-badge');
  const saveLbl = document.getElementById('btn-save-pill-label');
  const setVal = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.value = v ?? '';
  };

  if (!pill) {
    activePillId = null;
    if (badge) badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-[var(--fs-acc)]"></span>New Pill`;
    if (saveLbl) saveLbl.textContent = 'Create Pill';
    setVal('pill-edit-name', '');
    setVal('pill-edit-cat', '');
    setVal('pill-edit-group', '');
    setVal('pill-edit-snippet', '');
    setVal('pill-edit-desc', '');
    const vis = document.getElementById('pill-edit-visible');
    if (vis) vis.checked = true;
    return;
  }

  activePillId = pill.id;
  if (badge) badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-[var(--fs-acc)]"></span>Editing: ${esc(pill.label)}`;
  if (saveLbl) saveLbl.textContent = 'Save Pill';
  setVal('pill-edit-name', pill.label);
  setVal('pill-edit-cat', pill.cat || '');
  setVal('pill-edit-group', pill.group || '');
  setVal('pill-edit-snippet', pill.text);
  setVal('pill-edit-desc', pill.tip || '');
  const vis = document.getElementById('pill-edit-visible');
  if (vis) vis.checked = !pill.hidden;
}

async function savePillFromForm() {
  const payload = {
    label: (document.getElementById('pill-edit-name')?.value || '').trim(),
    cat: (document.getElementById('pill-edit-cat')?.value || '').trim(),
    group: (document.getElementById('pill-edit-group')?.value || '').trim(),
    text: (document.getElementById('pill-edit-snippet')?.value || '').trim(),
    tip: (document.getElementById('pill-edit-desc')?.value || '').trim(),
    hidden: !(document.getElementById('pill-edit-visible')?.checked ?? true),
  };
  if (!payload.label || !payload.text) {
    showToast('Display Label and Prompt Trigger Snippet are required', 'warn', 3000);
    return;
  }

  try {
    const res = activePillId
      ? await apiFetch(`/api/pills/${encodeURIComponent(activePillId)}`, { method: 'PUT', json: payload })
      : await apiFetch('/api/pills', { method: 'POST', json: payload });
    pillsData = res.items || pillsData;
    if (res.item) activePillId = res.item.id;
    syncCategoryDatalists();
    renderPillsList();
    populatePillForm(pillsData.find((p) => p.id === activePillId) || null);
    flashStudioStatus(activePillId ? 'Pill saved' : 'Pill created');
    showToast('Pill saved', 'ok', 2000);
  } catch (err) {
    showToast(`Save failed: ${err.message}`, 'err', 3500);
  }
}

async function autocompletePillForm() {
  const nameEl = document.getElementById('pill-edit-name');
  const snipEl = document.getElementById('pill-edit-snippet');
  const descEl = document.getElementById('pill-edit-desc');
  const label = (nameEl?.value || '').trim();
  const text = (snipEl?.value || '').trim();
  const tip = (descEl?.value || '').trim();

  if (!label && !text && !tip) {
    showToast('Fill at least one field (Label, Snippet, or Tooltip) first', 'warn', 3000);
    return;
  }
  if (label && text && tip) {
    showToast('All fields are already filled — nothing to complete', 'info', 2500);
    return;
  }

  const btn = document.getElementById('btn-pill-complete');
  if (btn) btn.disabled = true;
  showToast('Completing pill with Qwen 4B…', 'info', 2500);
  try {
    const res = await apiFetch('/api/pills/autocomplete', {
      method: 'POST',
      json: { label, text, tip },
    });
    // Non-destructive: only fill fields that were empty
    if (!label && res.label && nameEl) nameEl.value = res.label;
    if (!text && res.text && snipEl) snipEl.value = res.text;
    if (!tip && res.tip && descEl) descEl.value = res.tip;
    flashStudioStatus('Completed with Qwen 4B');
  } catch (err) {
    showToast(`Qwen 4B autocomplete failed: ${err.message}`, 'err', 4000);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ── Sliders Table & Editor ───────────────────────────────────────────────────

function getFilteredSliders() {
  const q = sliderSearch.trim().toLowerCase();
  let list = slidersData.filter((s) => {
    if (!q) return true;
    return (
      (s.label || '').toLowerCase().includes(q) ||
      (s.cat || '').toLowerCase().includes(q) ||
      (s.tip || '').toLowerCase().includes(q)
    );
  });
  if (sliderSortMode === 'name') {
    list = [...list].sort((a, b) => (a.label || '').localeCompare(b.label || ''));
  }
  return list;
}

function updateSliderBulkButtons() {
  const count = selectedSliderIds.size;
  const visBtn = document.getElementById('btn-sliders-vis');
  const delBtn = document.getElementById('btn-sliders-del');
  if (visBtn) visBtn.disabled = count === 0;
  if (delBtn) delBtn.disabled = count === 0;
}

function renderSlidersList() {
  const listEl = document.getElementById('studio-sliders-list');
  const countEl = document.getElementById('studio-sliders-count');
  if (countEl) countEl.textContent = `${slidersData.length} sliders`;

  const items = getFilteredSliders();
  const pickAll = document.getElementById('slider-pick-all');
  if (pickAll) {
    pickAll.checked = items.length > 0 && items.every((s) => selectedSliderIds.has(s.id));
  }
  updateSliderBulkButtons();

  if (!listEl) return;
  if (!items.length) {
    listEl.innerHTML = `<div class="py-8 px-4 text-center text-xs text-[var(--fs-mut)]">No sliders found. Click <strong>New Slider</strong> to create one.</div>`;
    return;
  }

  listEl.innerHTML = items
    .map((s) => {
      const isActive = s.id === activeSliderId;
      const isChecked = selectedSliderIds.has(s.id);
      const hiddenCls = s.hidden ? 'is-hidden' : '';
      const activeCls = isActive ? 'selected' : '';
      const rangeStr = `${stepKey(s.min)}..${stepKey(s.max)}`;
      const eyeIcon = s.hidden
        ? `<svg class="w-3.5 h-3.5 text-[var(--fs-mut)]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><line x1="1" y1="1" x2="23" y2="23"/></svg>`
        : `<svg class="w-3.5 h-3.5 text-[var(--fs-acc)]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M10 12a2 2 0 1 0 4 0a2 2 0 0 0 -4 0"/><path d="M21 12c-2.4 4 -5.4 6 -9 6c-3.6 0 -6.6 -2 -9 -6c2.4 -4 5.4 -6 9 -6c3.6 0 6.6 2 9 6"/></svg>`;
      return `
        <div class="fs-pill-tr fs-sl-grid ${activeCls} ${hiddenCls}" data-action="slider-select-row" data-id="${esc(s.id)}">
          <label class="inline-flex items-center justify-center cursor-pointer" data-stop="1">
            <input type="checkbox" class="fs-check" data-slider-pick="${esc(s.id)}" ${isChecked ? 'checked' : ''}>
          </label>
          <span class="text-xs font-medium text-[var(--fs-text-hi)] truncate">${esc(s.label)}</span>
          <span class="text-[11px] text-[var(--fs-mid)] truncate">${esc(s.cat || '—')}</span>
          <span class="text-[11px] font-mono text-[var(--fs-mut)]">${esc(rangeStr)}</span>
          <button type="button" data-action="slider-toggle-vis" data-id="${esc(s.id)}" class="p-1 rounded hover:bg-[var(--fs-hover)] ml-auto flex items-center justify-center" title="${s.hidden ? 'Show slider' : 'Hide slider'}">
            ${eyeIcon}
          </button>
        </div>
      `;
    })
    .join('');
}

function readStepsFromDOM() {
  const out = {};
  document.querySelectorAll('#sl-steps-container [data-step-key]').forEach((inp) => {
    const val = (inp.value || '').trim();
    if (val) out[inp.dataset.stepKey] = val;
  });
  return out;
}

function renderSliderStepsEditor(existingSteps = null) {
  const wrap = document.getElementById('sl-steps-container');
  if (!wrap) return;
  const minV = document.getElementById('sl-edit-min')?.value ?? -2;
  const maxV = document.getElementById('sl-edit-max')?.value ?? 2;
  const stepV = document.getElementById('sl-edit-step')?.value ?? 1;
  const defV = Number(document.getElementById('sl-edit-default')?.value ?? 0);

  const vals = computeScaleVals(minV, maxV, stepV);
  if (!vals.length) {
    wrap.innerHTML = `<div class="text-xs text-rose-400 font-mono">Invalid scale (min &lt; max, step &gt; 0, max 9 steps)</div>`;
    return;
  }

  const map = existingSteps ?? readStepsFromDOM();
  const defKey = stepKey(vals.reduce((best, cur) => (Math.abs(cur - defV) < Math.abs(best - defV) ? cur : best), vals[0]));

  wrap.innerHTML = vals
    .map((v) => {
      const k = stepKey(v);
      const isDef = k === defKey;
      const curVal = map[k] || '';
      if (isDef) {
        return `
          <div class="flex items-center gap-2 opacity-65">
            <span class="w-10 text-center text-[11px] font-mono font-bold text-[var(--fs-acc)] bg-[rgba(163,179,80,0.12)] border border-[rgba(163,179,80,0.3)] rounded py-1 shrink-0">${esc(k)}</span>
            <input type="text" value="" disabled placeholder="Neutral default (injects nothing)" class="flex-1 bg-[var(--fs-card-2)] border border-[var(--fs-line-0)] rounded-lg px-2.5 py-1.5 text-xs font-mono text-[var(--fs-mut)] cursor-not-allowed">
          </div>
        `;
      }
      return `
        <div class="flex items-center gap-2">
          <span class="w-10 text-center text-[11px] font-mono text-[var(--fs-mid)] bg-[var(--fs-card-2)] border border-[var(--fs-line)] rounded py-1 shrink-0">${esc(k)}</span>
          <input type="text" data-step-key="${esc(k)}" value="${esc(curVal)}" placeholder="English prompt phrase for step ${esc(k)}..." class="flex-1 bg-[var(--fs-card-2)] border border-[var(--fs-line-2)] rounded-lg px-2.5 py-1.5 text-xs font-mono text-[var(--fs-text)] focus:border-[var(--fs-acc)] outline-none">
        </div>
      `;
    })
    .join('');
}

function updateDriftBadge() {
  const lock = (document.getElementById('sl-edit-lock')?.value || '').trim();
  const uc = (document.getElementById('sl-edit-uc')?.value || '').trim();
  const badge = document.getElementById('sl-drift-badge');
  if (!badge) return;
  if (lock || uc) {
    badge.textContent = 'Active';
    badge.className = 'text-[10px] font-mono text-[var(--fs-acc)] transition-colors';
  } else {
    badge.textContent = 'Optional';
    badge.className = 'text-[10px] font-mono text-[var(--fs-mut)] transition-colors';
  }
}

function populateSliderForm(sl) {
  const badge = document.getElementById('slider-editor-badge');
  const saveLbl = document.getElementById('btn-save-slider-label');
  const setVal = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.value = v ?? '';
  };

  if (!sl) {
    activeSliderId = null;
    if (badge) badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-[var(--fs-acc)]"></span>New Slider`;
    if (saveLbl) saveLbl.textContent = 'Create Slider';
    setVal('sl-edit-name', '');
    setVal('sl-edit-cat', '');
    setVal('sl-edit-tip', '');
    setVal('sl-edit-min', -2);
    setVal('sl-edit-max', 2);
    setVal('sl-edit-step', 1);
    setVal('sl-edit-default', 0);
    setVal('sl-edit-lock', '');
    setVal('sl-edit-uc', '');
    const vis = document.getElementById('sl-edit-visible');
    if (vis) vis.checked = true;
    renderSliderStepsEditor({});
    updateDriftBadge();
    return;
  }

  activeSliderId = sl.id;
  if (badge) badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-[var(--fs-acc)]"></span>Editing: ${esc(sl.label)}`;
  if (saveLbl) saveLbl.textContent = 'Save Slider';
  setVal('sl-edit-name', sl.label);
  setVal('sl-edit-cat', sl.cat || '');
  setVal('sl-edit-tip', sl.tip || '');
  setVal('sl-edit-min', sl.min);
  setVal('sl-edit-max', sl.max);
  setVal('sl-edit-step', sl.step);
  setVal('sl-edit-default', sl.default);
  setVal('sl-edit-lock', sl.lock || '');
  setVal('sl-edit-uc', sl.uc || '');
  const vis = document.getElementById('sl-edit-visible');
  if (vis) vis.checked = !sl.hidden;
  renderSliderStepsEditor(sl.steps || {});
  updateDriftBadge();
}

async function saveSliderFromForm() {
  const payload = {
    label: (document.getElementById('sl-edit-name')?.value || '').trim(),
    cat: (document.getElementById('sl-edit-cat')?.value || '').trim(),
    tip: (document.getElementById('sl-edit-tip')?.value || '').trim(),
    min: Number(document.getElementById('sl-edit-min')?.value ?? -2),
    max: Number(document.getElementById('sl-edit-max')?.value ?? 2),
    step: Number(document.getElementById('sl-edit-step')?.value ?? 1),
    default: Number(document.getElementById('sl-edit-default')?.value ?? 0),
    steps: readStepsFromDOM(),
    lock: (document.getElementById('sl-edit-lock')?.value || '').trim(),
    uc: (document.getElementById('sl-edit-uc')?.value || '').trim(),
    hidden: !(document.getElementById('sl-edit-visible')?.checked ?? true),
  };
  if (!payload.label) {
    showToast('Slider Display Label is required', 'warn', 3000);
    return;
  }

  try {
    const res = activeSliderId
      ? await apiFetch(`/api/sliders/${encodeURIComponent(activeSliderId)}`, { method: 'PUT', json: payload })
      : await apiFetch('/api/sliders', { method: 'POST', json: payload });
    slidersData = res.items || slidersData;
    if (res.item) activeSliderId = res.item.id;
    syncCategoryDatalists();
    renderSlidersList();
    populateSliderForm(slidersData.find((s) => s.id === activeSliderId) || null);
    flashStudioStatus('Slider saved');
    showToast('Slider saved', 'ok', 2000);
  } catch (err) {
    showToast(`Save failed: ${err.message}`, 'err', 3500);
  }
}

async function autocompleteSliderForm() {
  const label = (document.getElementById('sl-edit-name')?.value || '').trim();
  if (!label) {
    showToast('Enter a Slider Display Label first', 'warn', 3000);
    return;
  }
  const tipEl = document.getElementById('sl-edit-tip');
  const lockEl = document.getElementById('sl-edit-lock');
  const ucEl = document.getElementById('sl-edit-uc');
  const payload = {
    label,
    tip: (tipEl?.value || '').trim(),
    min: Number(document.getElementById('sl-edit-min')?.value ?? -2),
    max: Number(document.getElementById('sl-edit-max')?.value ?? 2),
    step: Number(document.getElementById('sl-edit-step')?.value ?? 1),
    default: Number(document.getElementById('sl-edit-default')?.value ?? 0),
    steps: readStepsFromDOM(),
    lock: (lockEl?.value || '').trim(),
    uc: (ucEl?.value || '').trim(),
  };

  const btn = document.getElementById('btn-slider-complete');
  if (btn) btn.disabled = true;
  showToast('Completing slider steps with Qwen 4B…', 'info', 2500);
  try {
    const res = await apiFetch('/api/sliders/autocomplete', { method: 'POST', json: payload });
    if (res.unchanged) {
      showToast('All steps and fields are already filled', 'info', 2500);
      return;
    }
    if (!payload.tip && res.tip && tipEl) tipEl.value = res.tip;
    if (!payload.lock && res.lock && lockEl) lockEl.value = res.lock;
    if (!payload.uc && res.uc && ucEl) ucEl.value = res.uc;
    if (res.steps) renderSliderStepsEditor(res.steps);
    updateDriftBadge();
    flashStudioStatus('Slider completed with Qwen 4B');
  } catch (err) {
    showToast(`Qwen 4B autocomplete failed: ${err.message}`, 'err', 4000);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ── Export / Import Pack ─────────────────────────────────────────────────────

async function refreshExportPreview() {
  const incPills = document.getElementById('exp-inc-pills')?.checked ? 1 : 0;
  const incSliders = document.getElementById('exp-inc-sliders')?.checked ? 1 : 0;
  const incHidden = document.getElementById('exp-inc-hidden')?.checked ? 1 : 0;

  const pStat = document.getElementById('exp-pills-stat');
  const sStat = document.getElementById('exp-sliders-stat');
  const pCount = incHidden ? pillsData.length : pillsData.filter((p) => !p.hidden).length;
  const sCount = incHidden ? slidersData.length : slidersData.filter((s) => !s.hidden).length;
  if (pStat) pStat.textContent = `${pCount} items`;
  if (sStat) sStat.textContent = `${sCount} items`;

  try {
    const data = await apiFetch(`/api/pack/export?pills=${incPills}&sliders=${incSliders}&hidden=${incHidden}`);
    const jsonStr = JSON.stringify(data, null, 2);
    const preview = document.getElementById('exp-json-preview');
    if (preview) preview.textContent = jsonStr;
    const kb = (new Blob([jsonStr]).size / 1024).toFixed(1);
    const sizeBadge = document.getElementById('exp-size-badge');
    if (sizeBadge) sizeBadge.textContent = `${kb} KB`;
    const total = (data.pills?.length || 0) + (data.sliders?.length || 0);
    const sumEl = document.getElementById('exp-items-summary');
    if (sumEl) sumEl.textContent = `${total} items selected`;
  } catch (err) {
    console.error('[pack export]', err);
  }
}

function parseImportTextarea() {
  const txt = (document.getElementById('imp-json-input')?.value || '').trim();
  const sumBox = document.getElementById('imp-summary-box');
  const applyBtn = document.getElementById('btn-imp-apply');
  const badge = document.getElementById('imp-status-badge');

  if (!txt) {
    parsedImportData = null;
    if (sumBox) sumBox.textContent = 'No JSON loaded yet.';
    if (applyBtn) applyBtn.disabled = true;
    if (badge) badge.textContent = 'Ready';
    return;
  }

  try {
    const obj = JSON.parse(txt);
    let pCount = 0;
    let sCount = 0;
    if (Array.isArray(obj)) {
      if (obj.length && obj[0] && typeof obj[0] === 'object' && 'min' in obj[0] && 'max' in obj[0]) {
        sCount = obj.length;
      } else {
        pCount = obj.length;
      }
    } else if (obj && typeof obj === 'object') {
      if (Array.isArray(obj.pills)) pCount = obj.pills.length;
      if (Array.isArray(obj.sliders)) sCount = obj.sliders.length;
    }
    if (pCount === 0 && sCount === 0) {
      throw new Error('No pills or sliders array found');
    }
    parsedImportData = obj;
    if (sumBox) sumBox.textContent = `Valid pack: ${pCount} pills, ${sCount} sliders`;
    if (applyBtn) applyBtn.disabled = false;
    if (badge) badge.textContent = 'Valid JSON';
  } catch (err) {
    parsedImportData = null;
    if (sumBox) sumBox.textContent = `Invalid JSON: ${err.message}`;
    if (applyBtn) applyBtn.disabled = true;
    if (badge) badge.textContent = 'Error';
  }
}

function setImportMode(mode) {
  importMode = mode === 'replace' ? 'replace' : 'merge';
  const mBtn = document.getElementById('imp-mode-merge');
  const rBtn = document.getElementById('imp-mode-replace');
  const activeCls = 'px-3 py-2 rounded-lg text-left border border-[rgba(163,179,80,0.45)] bg-[rgba(163,179,80,0.08)] transition-colors';
  const idleCls = 'px-3 py-2 rounded-lg text-left border border-[var(--fs-line)] bg-[var(--fs-field)] hover:border-[var(--fs-line-2)] transition-colors';
  if (mBtn) mBtn.className = importMode === 'merge' ? activeCls : idleCls;
  if (rBtn) rBtn.className = importMode === 'replace' ? activeCls : idleCls;
}

// ── Public Loader & Action Router ────────────────────────────────────────────

export async function loadStudioData() {
  try {
    const [pRes, sRes] = await Promise.all([apiFetch('/api/pills'), apiFetch('/api/sliders')]);
    pillsData = pRes.items || [];
    slidersData = sRes.items || [];
    syncCategoryDatalists();

    if (!activePillId || !pillsData.some((p) => p.id === activePillId)) {
      activePillId = pillsData[0]?.id || null;
    }
    if (!activeSliderId || !slidersData.some((s) => s.id === activeSliderId)) {
      activeSliderId = slidersData[0]?.id || null;
    }

    renderPillsList();
    populatePillForm(pillsData.find((p) => p.id === activePillId) || null);
    renderSlidersList();
    populateSliderForm(slidersData.find((s) => s.id === activeSliderId) || null);
    if (activeSubtab === 'export') refreshExportPreview();
  } catch (err) {
    console.error('[studio load]', err);
  }
}

export async function handleStudioAction(action, el, ev) {
  switch (action) {
    case 'studio-subtab':
      switchStudioSubtab(el.dataset.subtab);
      return;

    case 'pill-sort':
      pillSortMode = pillSortMode === 'order' ? 'name' : 'order';
      const pLbl = document.getElementById('pill-sort-label');
      if (pLbl) pLbl.textContent = pillSortMode === 'name' ? 'Sort: Name' : 'Sort: Order';
      renderPillsList();
      return;

    case 'pill-cat-filter':
      pillCatFilter = el.dataset.cat || 'all';
      renderPillsList();
      return;

    case 'pill-select-row':
      if (ev?.target?.closest('[data-stop="1"]') || ev?.target?.closest('button')) return;
      populatePillForm(pillsData.find((p) => p.id === el.dataset.id) || null);
      renderPillsList();
      return;

    case 'pill-toggle-vis': {
      ev?.stopPropagation();
      const pill = pillsData.find((p) => p.id === el.dataset.id);
      if (!pill) return;
      const res = await apiFetch('/api/pills/visibility', {
        method: 'POST',
        json: { ids: [pill.id], hidden: !pill.hidden },
      });
      pillsData = res.items || pillsData;
      renderPillsList();
      if (activePillId === pill.id) populatePillForm(pillsData.find((p) => p.id === pill.id));
      return;
    }

    case 'pill-new':
      populatePillForm(null);
      renderPillsList();
      document.getElementById('pill-edit-name')?.focus();
      return;

    case 'pill-reset':
      populatePillForm(pillsData.find((p) => p.id === activePillId) || null);
      return;

    case 'pill-save':
      return savePillFromForm();

    case 'pill-autocomplete':
      return autocompletePillForm();

    case 'pills-bulk-vis': {
      if (!selectedPillIds.size) return;
      const ids = Array.from(selectedPillIds);
      const anyVisible = pillsData.some((p) => selectedPillIds.has(p.id) && !p.hidden);
      const res = await apiFetch('/api/pills/visibility', {
        method: 'POST',
        json: { ids, hidden: anyVisible },
      });
      pillsData = res.items || pillsData;
      renderPillsList();
      flashStudioStatus(anyVisible ? 'Hidden selected pills' : 'Shown selected pills');
      return;
    }

    case 'pills-bulk-del': {
      if (!selectedPillIds.size) return;
      const ids = Array.from(selectedPillIds);
      if (!window.confirm(`Delete ${ids.length} selected pill(s)?`)) return;
      const res = await apiFetch('/api/pills/delete', { method: 'POST', json: { ids } });
      selectedPillIds.clear();
      pillsData = res.items || [];
      if (!pillsData.some((p) => p.id === activePillId)) {
        activePillId = pillsData[0]?.id || null;
      }
      renderPillsList();
      populatePillForm(pillsData.find((p) => p.id === activePillId) || null);
      flashStudioStatus(`Deleted ${res.deleted} pill(s)`);
      return;
    }

    case 'slider-sort':
      sliderSortMode = sliderSortMode === 'order' ? 'name' : 'order';
      const sLbl = document.getElementById('slider-sort-label');
      if (sLbl) sLbl.textContent = sliderSortMode === 'name' ? 'Sort: Name' : 'Sort: Order';
      renderSlidersList();
      return;

    case 'slider-select-row':
      if (ev?.target?.closest('[data-stop="1"]') || ev?.target?.closest('button')) return;
      populateSliderForm(slidersData.find((s) => s.id === el.dataset.id) || null);
      renderSlidersList();
      return;

    case 'slider-toggle-vis': {
      ev?.stopPropagation();
      const sl = slidersData.find((s) => s.id === el.dataset.id);
      if (!sl) return;
      const res = await apiFetch('/api/sliders/visibility', {
        method: 'POST',
        json: { ids: [sl.id], hidden: !sl.hidden },
      });
      slidersData = res.items || slidersData;
      renderSlidersList();
      if (activeSliderId === sl.id) populateSliderForm(slidersData.find((s) => s.id === sl.id));
      return;
    }

    case 'slider-new':
      populateSliderForm(null);
      renderSlidersList();
      document.getElementById('sl-edit-name')?.focus();
      return;

    case 'slider-reset':
      populateSliderForm(slidersData.find((s) => s.id === activeSliderId) || null);
      return;

    case 'slider-save':
      return saveSliderFromForm();

    case 'slider-autocomplete':
      return autocompleteSliderForm();

    case 'slider-toggle-drift': {
      const body = document.getElementById('sl-drift-body');
      const chev = document.getElementById('sl-drift-chev');
      if (body) {
        const open = body.classList.toggle('open');
        if (chev) chev.style.transform = open ? 'rotate(180deg)' : '';
      }
      return;
    }

    case 'sliders-bulk-vis': {
      if (!selectedSliderIds.size) return;
      const ids = Array.from(selectedSliderIds);
      const anyVisible = slidersData.some((s) => selectedSliderIds.has(s.id) && !s.hidden);
      const res = await apiFetch('/api/sliders/visibility', {
        method: 'POST',
        json: { ids, hidden: anyVisible },
      });
      slidersData = res.items || slidersData;
      renderSlidersList();
      flashStudioStatus(anyVisible ? 'Hidden selected sliders' : 'Shown selected sliders');
      return;
    }

    case 'sliders-bulk-del': {
      if (!selectedSliderIds.size) return;
      const ids = Array.from(selectedSliderIds);
      if (!window.confirm(`Delete ${ids.length} selected slider(s)?`)) return;
      const res = await apiFetch('/api/sliders/delete', { method: 'POST', json: { ids } });
      selectedSliderIds.clear();
      slidersData = res.items || [];
      if (!slidersData.some((s) => s.id === activeSliderId)) {
        activeSliderId = slidersData[0]?.id || null;
      }
      renderSlidersList();
      populateSliderForm(slidersData.find((s) => s.id === activeSliderId) || null);
      flashStudioStatus(`Deleted ${res.deleted} slider(s)`);
      return;
    }

    case 'pack-copy': {
      const txt = document.getElementById('exp-json-preview')?.textContent || '';
      if (!txt) return;
      await navigator.clipboard.writeText(txt);
      const lbl = document.getElementById('btn-exp-copy-lbl') || el?.querySelector('span');
      if (lbl) {
        lbl.textContent = 'Copied!';
        setTimeout(() => {
          lbl.textContent = 'Copy JSON';
        }, 1600);
      }
      showToast('Pack JSON copied to clipboard', 'ok', 2000);
      return;
    }

    case 'pack-download': {
      const txt = document.getElementById('exp-json-preview')?.textContent || '{}';
      const fname = (document.getElementById('exp-filename')?.value || 'noframe-studio-pack.json').trim() || 'noframe-studio-pack.json';
      const blob = new Blob([txt], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = fname.endsWith('.json') ? fname : `${fname}.json`;
      a.click();
      URL.revokeObjectURL(url);
      return;
    }

    case 'pack-import-mode':
      setImportMode(el.dataset.mode);
      return;

    case 'pack-import-clear': {
      const inp = document.getElementById('imp-json-input');
      if (inp) inp.value = '';
      parseImportTextarea();
      return;
    }

    case 'pack-import-apply': {
      if (!parsedImportData) return;
      if (importMode === 'replace' && !window.confirm('Replace all existing collections in this pack?')) {
        return;
      }
      try {
        const res = await apiFetch('/api/pack/import', {
          method: 'POST',
          json: { mode: importMode, data: parsedImportData },
        });
        pillsData = res.pills || pillsData;
        slidersData = res.sliders || slidersData;
        syncCategoryDatalists();
        renderPillsList();
        renderSlidersList();
        refreshExportPreview();
        const s = res.summary || {};
        showToast(
          `Imported (${importMode}): +${s.pills_added || 0}/${s.pills_updated || 0} pills, +${s.sliders_added || 0}/${s.sliders_updated || 0} sliders`,
          'ok',
          3500
        );
      } catch (err) {
        showToast(`Import failed: ${err.message}`, 'err', 4000);
      }
      return;
    }

    default:
      return;
  }
}

export function initStudio() {
  document.getElementById('pill-search')?.addEventListener('input', (e) => {
    pillSearch = e.target.value;
    renderPillsList();
  });
  document.getElementById('slider-search')?.addEventListener('input', (e) => {
    sliderSearch = e.target.value;
    renderSlidersList();
  });

  document.getElementById('pill-pick-all')?.addEventListener('change', (e) => {
    const items = getFilteredPills();
    if (e.target.checked) items.forEach((p) => selectedPillIds.add(p.id));
    else items.forEach((p) => selectedPillIds.delete(p.id));
    renderPillsList();
  });
  document.getElementById('slider-pick-all')?.addEventListener('change', (e) => {
    const items = getFilteredSliders();
    if (e.target.checked) items.forEach((s) => selectedSliderIds.add(s.id));
    else items.forEach((s) => selectedSliderIds.delete(s.id));
    renderSlidersList();
  });

  document.getElementById('studio-pills-list')?.addEventListener('change', (e) => {
    const id = e.target?.dataset?.pillPick;
    if (!id) return;
    if (e.target.checked) selectedPillIds.add(id);
    else selectedPillIds.delete(id);
    updatePillBulkButtons();
  });
  document.getElementById('studio-sliders-list')?.addEventListener('change', (e) => {
    const id = e.target?.dataset?.sliderPick;
    if (!id) return;
    if (e.target.checked) selectedSliderIds.add(id);
    else selectedSliderIds.delete(id);
    updateSliderBulkButtons();
  });

  for (const id of ['sl-edit-min', 'sl-edit-max', 'sl-edit-step', 'sl-edit-default']) {
    document.getElementById(id)?.addEventListener('input', () => renderSliderStepsEditor());
  }
  for (const id of ['sl-edit-lock', 'sl-edit-uc']) {
    document.getElementById(id)?.addEventListener('input', updateDriftBadge);
  }

  for (const id of ['exp-inc-pills', 'exp-inc-sliders', 'exp-inc-hidden']) {
    document.getElementById(id)?.addEventListener('change', refreshExportPreview);
  }
  document.getElementById('imp-json-input')?.addEventListener('input', parseImportTextarea);

  const dz = document.getElementById('imp-dropzone');
  const fi = document.getElementById('imp-file-input');
  dz?.addEventListener('click', () => fi?.click());
  dz?.addEventListener('dragover', (e) => {
    e.preventDefault();
    dz.classList.add('border-[var(--fs-acc)]');
  });
  dz?.addEventListener('dragleave', () => dz.classList.remove('border-[var(--fs-acc)]'));
  dz?.addEventListener('drop', (e) => {
    e.preventDefault();
    dz.classList.remove('border-[var(--fs-acc)]');
    const file = e.dataTransfer?.files?.[0];
    if (file) readImportFile(file);
  });
  fi?.addEventListener('change', () => {
    const file = fi.files?.[0];
    if (file) readImportFile(file);
    fi.value = '';
  });

  switchStudioSubtab('pills');
}

function readImportFile(file) {
  const reader = new FileReader();
  reader.onload = () => {
    const inp = document.getElementById('imp-json-input');
    if (inp) inp.value = String(reader.result || '');
    parseImportTextarea();
  };
  reader.readAsText(file, 'utf-8');
}
