/**
 * NoFrame Studio — Studio tab (Prompt Pills, Sliders Registry, Export / Import Pack).
 */
import { apiFetch } from './api.js';
import { esc, showToast, showConfirmModal } from './dom.js';
import { state, setState, subscribe, getLlmDisplayName } from './state.js';
import { renderHeaderBusyDots, ensureLlmSidecarOrPrompt } from './settings.js';

let pillsData = [];
let slidersData = [];
let studioInitializedData = false;
let sliderStepDrafts = {};

let activeSubtab = 'pills';
let activePillId = null; // null = creating new pill
let activeSliderId = null; // null = creating new slider
let pillDirty = false;
let sliderDirty = false;
let pillEditSeq = 0;
let sliderEditSeq = 0;
let pillDraftSessionSeq = 0;
let sliderDraftSessionSeq = 0;
let pillSaveInFlight = null;
let pillCreateInFlight = false;
let pillSaveSeq = 0;
let sliderSaveInFlight = null;
let sliderCreateInFlight = false;
let sliderSaveSeq = 0;
let pillAutocompletePreparing = false;
let sliderAutocompletePreparing = false;

function syncStudioDirty() {
  setState({ studioDirty: pillDirty || sliderDirty });
}
function markPillDirty() {
  pillDirty = true;
  pillEditSeq += 1;
  syncStudioDirty();
}
function clearPillDirty() {
  pillDirty = false;
  pillEditSeq += 1;
  syncStudioDirty();
}
function markSliderDirty() {
  sliderDirty = true;
  sliderEditSeq += 1;
  syncStudioDirty();
}
function clearSliderDirty() {
  sliderDirty = false;
  sliderEditSeq += 1;
  syncStudioDirty();
}

let pillSearch = '';
let pillCatFilter = 'all';
let pillSortMode = 'order'; // order | name
const selectedPillIds = new Set();
const pillTouchedFields = new Set(); // fields manually edited by user since load / last AI run
const pillFieldLocks = { label: false, text: false, tip: false };
let pillInFlight = null; // { id, seq, session, updateLabel, updateText, updateTip, llmName }
let pillAutocompleteAbort = null;

let sliderSearch = '';
let sliderSortMode = 'order'; // order | name
const selectedSliderIds = new Set();
const sliderFieldLocks = { tip: false, steps: false, lock: false, uc: false };
let sliderInFlight = null; // { id, seq, session, updateTip, updateSteps, updateLock, updateUc, llmName }
let sliderAutocompleteAbort = null;

function abortPillAutocomplete() {
  if (pillAutocompleteAbort) {
    try { pillAutocompleteAbort.abort(); } catch {}
    pillAutocompleteAbort = null;
  }
}

function abortSliderAutocomplete() {
  if (sliderAutocompleteAbort) {
    try { sliderAutocompleteAbort.abort(); } catch {}
    sliderAutocompleteAbort = null;
  }
}

function isStudioLlmBlocked() {
  return state.system?.llm_ready === false && !state.system?.llm_online;
}

function syncPillBusyUI() {
  const btn = document.getElementById('btn-pill-complete');
  const nameEl = document.getElementById('pill-edit-name');
  const snipEl = document.getElementById('pill-edit-snippet');
  const descEl = document.getElementById('pill-edit-desc');
  const match = Boolean(
    pillInFlight &&
    pillInFlight.id === activePillId &&
    pillInFlight.session === pillDraftSessionSeq &&
    pillInFlight.seq === pillEditSeq
  );
  const blocked = isStudioLlmBlocked();
  if (btn) {
    btn.disabled = Boolean(pillInFlight || pillAutocompletePreparing || blocked);
    btn.title = blocked
      ? 'Install optional AI Enhancer (llama.cpp + models) in Settings first'
      : `Auto-fill unlocked pill fields with ${getLlmDisplayName()}`;
  }
  nameEl?.classList.toggle('fs-ai-generating', match && pillInFlight.updateLabel);
  snipEl?.classList.toggle('fs-ai-generating', match && pillInFlight.updateText);
  descEl?.classList.toggle('fs-ai-generating', match && pillInFlight.updateTip);
  setFieldBusy(nameEl, match && pillInFlight.updateLabel, match ? `Label · ${pillInFlight.llmName}…` : '');
  setFieldBusy(snipEl, match && pillInFlight.updateText, match ? `Snippet · ${pillInFlight.llmName}…` : '');
  setFieldBusy(descEl, match && pillInFlight.updateTip, match ? `Tooltip · ${pillInFlight.llmName}…` : '');
}

function syncSliderBusyUI() {
  const btn = document.getElementById('btn-slider-complete');
  const stepsEl = document.getElementById('sl-steps-container');
  const tipEl = document.getElementById('sl-edit-tip');
  const lockEl = document.getElementById('sl-edit-lock');
  const ucEl = document.getElementById('sl-edit-uc');
  const match = Boolean(
    sliderInFlight &&
    sliderInFlight.id === activeSliderId &&
    sliderInFlight.session === sliderDraftSessionSeq &&
    sliderInFlight.seq === sliderEditSeq
  );
  const blocked = isStudioLlmBlocked();
  if (btn) {
    btn.disabled = Boolean(sliderInFlight || sliderAutocompletePreparing || blocked);
    btn.title = blocked
      ? 'Install optional AI Enhancer (llama.cpp + models) in Settings first'
      : `Auto-fill unlocked slider fields with ${getLlmDisplayName()}`;
  }
  setFieldBusy(stepsEl, match && sliderInFlight.updateSteps, match ? `Steps · ${sliderInFlight.llmName}…` : '');
  setFieldBusy(tipEl, match && sliderInFlight.updateTip, match ? `Tooltip · ${sliderInFlight.llmName}…` : '');
  setFieldBusy(lockEl, match && sliderInFlight.updateLock, match ? `Lock · ${sliderInFlight.llmName}…` : '');
  setFieldBusy(ucEl, match && sliderInFlight.updateUc, match ? `Avoid · ${sliderInFlight.llmName}…` : '');
}

function renderFieldLockButtons() {
  for (const [k, btnId] of [
    ['label', 'btn-pill-lock-label'],
    ['text', 'btn-pill-lock-text'],
    ['tip', 'btn-pill-lock-tip'],
  ]) {
    const btn = document.getElementById(btnId);
    if (!btn) continue;
    const locked = Boolean(pillFieldLocks[k]);
    btn.classList.toggle('is-locked', locked);
    btn.setAttribute('aria-pressed', String(locked));
  }
  for (const [k, btnId] of [
    ['tip', 'btn-sl-lock-tip'],
    ['steps', 'btn-sl-lock-steps'],
    ['lock', 'btn-sl-lock-lock'],
    ['uc', 'btn-sl-lock-uc'],
  ]) {
    const btn = document.getElementById(btnId);
    if (!btn) continue;
    const locked = Boolean(sliderFieldLocks[k]);
    btn.classList.toggle('is-locked', locked);
    btn.setAttribute('aria-pressed', String(locked));
  }
}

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

function flashField(el) {
  if (!el) return;
  el.classList.remove('studio-flash');
  void el.offsetWidth;
  el.classList.add('studio-flash');
}

function setFieldBusy(el, busy, message) {
  if (!el) return;
  const parent = el.parentElement;
  if (!parent) return;
  let loader = parent.querySelector(':scope > .fs-field-loader');
  if (busy) {
    if (!loader) {
      parent.classList.add('fs-field-wrap');
      loader = document.createElement('div');
      loader.className = 'fs-field-loader';
      loader.setAttribute('aria-hidden', 'true');
      loader.innerHTML = '<div class="fs-final-prompt-pill"><span class="fs-final-prompt-spinner"></span><span class="fs-field-loader-text"></span></div>';
      parent.appendChild(loader);
    }
    // Anchor flush over the target element (respecting its border radius)
    loader.style.top = `${el.offsetTop}px`;
    loader.style.left = `${el.offsetLeft}px`;
    loader.style.width = `${el.offsetWidth}px`;
    loader.style.height = `${el.offsetHeight}px`;
    const br = getComputedStyle(el).borderRadius;
    loader.style.borderRadius = br && br !== '0px' ? br : '8px';
    const t = loader.querySelector('.fs-field-loader-text');
    if (t) t.textContent = message || `${getLlmDisplayName()}…`;
    loader.classList.add('is-on');
  } else if (loader) {
    loader.classList.remove('is-on');
  }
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
  if (Math.abs((hi - lo) / st - Math.round((hi - lo) / st)) > 1e-6) return [];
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

export function syncStudioSubtabSlider() {
  const btn = document.getElementById(`subtab-${activeSubtab}`);
  if (btn) updateSubtabSlider(btn);
}

export function switchStudioSubtab(subtab) {
  if (!['pills', 'sliders', 'export'].includes(subtab)) return;
  const prev = activeSubtab;
  const flushP = prev !== subtab ? flushStudioDrafts({ notify: true }) : Promise.resolve();
  activeSubtab = subtab;
  if (state.activeTab === 'studio') {
    try {
      const nextHash = `#studio/${subtab}`;
      if (location.hash !== nextHash) history.replaceState(null, '', nextHash);
    } catch (_) {}
  }
  for (const key of ['pills', 'sliders', 'export']) {
    const sec = document.getElementById(`sec-studio-${key}`);
    const btn = document.getElementById(`subtab-${key}`);
    const active = key === subtab;
    if (sec) {
      sec.style.display = active ? 'grid' : 'none';
      if (active && prev !== subtab) {
        sec.classList.remove('studio-anim-in');
        void sec.offsetWidth;
        sec.classList.add('studio-anim-in');
      }
    }
    if (btn) {
      btn.classList.toggle('active', active);
      if (active) updateSubtabSlider(btn);
    }
  }
  if (subtab === 'export') {
    Promise.resolve(flushP)
      .catch(() => {})
      .then(() => {
        if (activeSubtab === 'export') refreshExportPreview();
      });
  }
}

// ── Datalist dynamic category suggestions ────────────────────────────────────

function syncCategoryDatalists() {
  // Suggestions come only from categories that actually exist in pills/sliders data
  const pillCats = new Set();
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

  const slCats = new Set();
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
  const hasUncat = pillsData.some((p) => !(p.cat || '').trim());
  const chips = [
    { key: 'all', label: `All (${pillsData.length})` },
    ...cats.map((c) => ({ key: c, label: c })),
    ...(hasUncat ? [{ key: '__uncat__', label: 'General' }] : []),
  ];
  wrap.innerHTML = chips
    .map((c) => {
      const active = pillCatFilter === c.key;
      const cls = active ? 'fs-pill-cat-chip is-active' : 'fs-pill-cat-chip';
      return `<button type="button" data-action="pill-cat-filter" data-cat="${esc(c.key)}" class="${cls}">${esc(c.label)}</button>`;
    })
    .join('');
}

function renderPillsList() {
  const listEl = document.getElementById('studio-pills-list');
  const countEl = document.getElementById('studio-pills-count');
  if (countEl) countEl.textContent = `${pillsData.length} prompt pills`;

  renderPillCategoryChips();

  const items = getFilteredPills();
  const pickAll = document.getElementById('pill-pick-all');
  if (pickAll) {
    pickAll.checked = items.length > 0 && items.every((p) => selectedPillIds.has(p.id));
  }
  updatePillBulkButtons();

  if (!listEl) return;
  if (!items.length) {
    if (pillsData.length === 0) {
      listEl.innerHTML = `<div class="py-8 px-4 text-center text-xs text-[var(--fs-mut)]">No prompt pills yet. Click <strong>New Pill</strong> to create one.<div class="fs-empty-action"><button type="button" data-action="pack-load-demo" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Load Starter Demo Pack</button></div></div>`;
    } else {
      listEl.innerHTML = `<div class="py-8 px-4 text-center text-xs text-[var(--fs-mut)]">No matching pills.<div class="fs-empty-action"><button type="button" data-action="pill-cat-filter" data-cat="all" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Show all categories</button></div></div>`;
    }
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
          <button type="button" data-action="pill-toggle-vis" data-id="${esc(p.id)}" class="p-1 rounded hover:bg-[var(--fs-hover)] ml-auto flex items-center justify-center" title="${p.hidden ? 'Show prompt pill' : 'Hide prompt pill'}">
            ${eyeIcon}
          </button>
        </div>
      `;
    })
    .join('');
}

function updatePillLivePreview() {
  const chip = document.getElementById('pill-prev-chip');
  const grpEl = document.getElementById('pill-prev-group');
  const snipOut = document.getElementById('pill-prev-snippet');
  const label = (document.getElementById('pill-edit-name')?.value || '').trim();
  const group = (document.getElementById('pill-edit-group')?.value || '').trim();
  const snippet = (document.getElementById('pill-edit-snippet')?.value || '').trim();
  const tip = (document.getElementById('pill-edit-desc')?.value || '').trim();

  if (chip) {
    chip.textContent = label || 'Untitled pill';
    if (tip) chip.title = tip;
    else chip.removeAttribute('title');
  }
  if (grpEl) {
    grpEl.classList.toggle('hidden', !group);
    if (group) grpEl.textContent = `Exclusive: ${group}`;
  }
  if (snipOut) {
    if (snippet) {
      snipOut.textContent = `, ${snippet}`;
      snipOut.classList.remove('is-empty');
    } else {
      snipOut.textContent = 'Enter a prompt snippet above…';
      snipOut.classList.add('is-empty');
    }
  }
}

function updateSliderLivePreview({ resetValue = false } = {}) {
  const labelEl = document.getElementById('sl-prev-label');
  const valEl = document.getElementById('sl-prev-val');
  const rangeEl = document.getElementById('sl-prev-range');
  const phraseEl = document.getElementById('sl-prev-phrase');
  const lockRow = document.getElementById('sl-prev-lock-row');
  const lockOut = document.getElementById('sl-prev-lock');

  const label = (document.getElementById('sl-edit-name')?.value || '').trim();
  const minVal = Number(document.getElementById('sl-edit-min')?.value ?? -2);
  const maxVal = Number(document.getElementById('sl-edit-max')?.value ?? 2);
  const stepVal = Number(document.getElementById('sl-edit-step')?.value ?? 1);
  const defVal = Number(document.getElementById('sl-edit-default')?.value ?? 0);
  const lockText = (document.getElementById('sl-edit-lock')?.value || '').trim();
  const steps = readStepsFromDOM();
  const vals = computeScaleVals(minVal, maxVal, stepVal);

  if (labelEl) labelEl.textContent = label || 'Untitled slider';

  let curVal = defVal;
  let defKey = stepKey(defVal);
  if (vals.length && rangeEl) {
    defKey = stepKey(vals.reduce((best, cur) => (Math.abs(cur - defVal) < Math.abs(best - defVal) ? cur : best), vals[0]));
    rangeEl.min = String(vals[0]);
    rangeEl.max = String(vals[vals.length - 1]);
    rangeEl.step = String(stepVal > 0 ? stepVal : 1);
    const existing = Number(rangeEl.value);
    const inBounds = Number.isFinite(existing) && existing >= vals[0] - 1e-6 && existing <= vals[vals.length - 1] + 1e-6;
    if (resetValue || !inBounds) {
      const firstActive = vals.find((v) => stepKey(v) !== defKey && String(steps[stepKey(v)] || '').trim());
      curVal = firstActive !== undefined ? firstActive : vals.reduce((best, cur) => (Math.abs(cur - defVal) < Math.abs(best - defVal) ? cur : best), vals[0]);
      rangeEl.value = String(curVal);
    } else {
      curVal = existing;
    }
  } else if (rangeEl) {
    curVal = Number(rangeEl.value) || 0;
  }

  const curKey = vals.length
    ? stepKey(vals.reduce((best, cur) => (Math.abs(cur - curVal) < Math.abs(best - curVal) ? cur : best), vals[0]))
    : stepKey(curVal);
  const isNeutral = curKey === defKey;
  const phrase = isNeutral ? '' : String(steps[curKey] || '').trim();

  if (valEl) valEl.textContent = isNeutral ? `${curKey} (default)` : curKey;
  if (phraseEl) {
    if (phrase) {
      phraseEl.textContent = phrase;
      phraseEl.classList.remove('is-empty');
    } else {
      phraseEl.textContent = isNeutral ? 'Neutral (no prompt change)' : `No phrase set for ${curKey}`;
      phraseEl.classList.add('is-empty');
    }
  }
  if (lockRow && lockOut) {
    const showLock = Boolean(lockText && phrase);
    lockRow.classList.toggle('hidden', !showLock);
    if (showLock) lockOut.textContent = lockText;
  }
}

function populatePillForm(pill) {
  abortPillAutocomplete();
  pillDraftSessionSeq += 1;
  const badge = document.getElementById('pill-editor-badge');
  const saveLbl = document.getElementById('btn-save-pill-label');
  const delOneBtn = document.getElementById('btn-pill-delete-one');
  const setVal = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.value = v ?? '';
  };

  clearPillDirty();
  pillTouchedFields.clear();
  pillTouchedFields.clear();

  if (!pill) {
    activePillId = null;
    pillFieldLocks.label = false;
    pillFieldLocks.text = false;
    pillFieldLocks.tip = false;
    if (badge) badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-[var(--fs-acc)]"></span>New Pill`;
    if (saveLbl) saveLbl.textContent = 'Create Pill';
    if (delOneBtn) delOneBtn.disabled = true;
    setVal('pill-edit-name', '');
    setVal('pill-edit-cat', '');
    setVal('pill-edit-group', '');
    setVal('pill-edit-snippet', '');
    setVal('pill-edit-desc', '');
    const vis = document.getElementById('pill-edit-visible');
    if (vis) vis.checked = true;
    renderFieldLockButtons();
    syncPillBusyUI();
    updatePillLivePreview();
    return;
  }

  activePillId = pill.id;
  pillFieldLocks.label = Boolean(pill.label);
  pillFieldLocks.text = false;
  pillFieldLocks.tip = false;
  if (badge) badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-[var(--fs-acc)]"></span>Editing: ${esc(pill.label)}`;
  if (saveLbl) saveLbl.textContent = 'Save Pill';
  if (delOneBtn) delOneBtn.disabled = false;
  setVal('pill-edit-name', pill.label);
  setVal('pill-edit-cat', pill.cat || '');
  setVal('pill-edit-group', pill.group || '');
  setVal('pill-edit-snippet', pill.text);
  setVal('pill-edit-desc', pill.tip || '');
  const vis = document.getElementById('pill-edit-visible');
  if (vis) vis.checked = !pill.hidden;
  renderFieldLockButtons();
  syncPillBusyUI();
  updatePillLivePreview();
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

  const saveBtn = document.getElementById('btn-pill-save');
  if (saveBtn) saveBtn.disabled = true;
  try {
    while (pillSaveInFlight) {
      await pillSaveInFlight;
    }
    const wasUpdate = Boolean(activePillId);
    const mySaveSeq = ++pillSaveSeq;
    const url = activePillId ? `/api/pills/${encodeURIComponent(activePillId)}` : '/api/pills';
    const method = activePillId ? 'PUT' : 'POST';
    const run = (async () => {
      const res = await apiFetch(url, { method, json: payload });
      if (mySaveSeq === pillSaveSeq) {
        pillsData = res.items || pillsData;
      }
      if (res.item) activePillId = res.item.id;
      return res;
    })();
    pillSaveInFlight = run;
    try {
      await run;
    } finally {
      if (pillSaveInFlight === run) pillSaveInFlight = null;
    }
    syncCategoryDatalists();
    renderPillsList();
    populatePillForm(pillsData.find((p) => p.id === activePillId) || null);
    showToast(`Prompt pill "${shortSaveName(payload.label)}" ${wasUpdate ? 'saved' : 'created'}`, 'ok', 2000);
  } catch (err) {
    showToast(`Save failed: ${err.message}`, 'err', 3500);
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

function pillPayloadEquals(existing, p) {
  if (!existing) return false;
  return (
    existing.label === p.label &&
    existing.cat === p.cat &&
    existing.group === p.group &&
    existing.text === p.text &&
    existing.tip === p.tip &&
    Boolean(existing.hidden) === p.hidden
  );
}

function sliderPayloadEquals(existing, p) {
  if (!existing) return false;
  const a = existing.steps || {};
  const b = p.steps || {};
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const k of keys) {
    if ((a[k] || '') !== (b[k] || '')) return false;
  }
  return (
    existing.label === p.label &&
    existing.cat === p.cat &&
    existing.tip === p.tip &&
    Number(existing.min) === p.min &&
    Number(existing.max) === p.max &&
    Number(existing.step) === p.step &&
    Number(existing.default) === Number(p.default) &&
    (existing.lock || '') === p.lock &&
    (existing.uc || '') === p.uc &&
    Boolean(existing.hidden) === p.hidden
  );
}

async function autoSavePillDraft({ keepalive = false } = {}) {
  if (!pillDirty) return null;
  if (!keepalive) {
    while (pillSaveInFlight) {
      await pillSaveInFlight;
    }
    if (!pillDirty) return null;
  }
  const payload = {
    label: (document.getElementById('pill-edit-name')?.value || '').trim(),
    cat: (document.getElementById('pill-edit-cat')?.value || '').trim(),
    group: (document.getElementById('pill-edit-group')?.value || '').trim(),
    text: (document.getElementById('pill-edit-snippet')?.value || '').trim(),
    tip: (document.getElementById('pill-edit-desc')?.value || '').trim(),
    hidden: !(document.getElementById('pill-edit-visible')?.checked ?? true),
  };
  // Publish only complete drafts — half-typed pills must not leak into the registry
  if (!payload.label || !payload.text) return null;
  // Skip when the form content already equals the saved pill — no phantom saves
  if (activePillId) {
    const existing = pillsData.find((p) => p.id === activePillId);
    if (pillPayloadEquals(existing, payload)) {
      clearPillDirty();
      return null;
    }
  }
  const url = activePillId ? `/api/pills/${encodeURIComponent(activePillId)}` : '/api/pills';
  const method = activePillId ? 'PUT' : 'POST';
  if (keepalive) {
    if (!activePillId && pillCreateInFlight) return null;
    // Page is unloading: fire-and-forget keepalive request, no response handling
    try {
      fetch(url, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), keepalive: true }).catch(() => {});
    } catch (_) {}
    return null;
  }
  const isCreate = !activePillId;
  if (isCreate) pillCreateInFlight = true;
  // Snapshot target and edit sequence so an in-flight request never clobbers
  // a newly switched or newly edited form
  const wasTarget = activePillId;
  const seqAtStart = pillEditSeq;
  const mySaveSeq = ++pillSaveSeq;
  const run = (async () => {
    try {
      const res = await apiFetch(url, { method, json: payload });
      if (mySaveSeq === pillSaveSeq) {
        pillsData = res.items || pillsData;
      }
      // Bind a newly created pill so the next flush updates it instead of duplicating
      if (res.item && activePillId === wasTarget) activePillId = res.item.id;
      syncCategoryDatalists();
      renderPillsList();
      if (pillEditSeq === seqAtStart) {
        pillDirty = false;
        syncStudioDirty();
      }
      return payload.label;
    } catch (err) {
      console.warn('[studio auto-save pill]', err);
      return null;
    } finally {
      if (isCreate) pillCreateInFlight = false;
      if (pillSaveInFlight === run) pillSaveInFlight = null;
    }
  })();
  pillSaveInFlight = run;
  return run;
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

  if (pillFieldLocks.label && pillFieldLocks.text && pillFieldLocks.tip) {
    showToast('All fields are locked — unlock a field to regenerate', 'info', 2500);
    return;
  }

  const nonEmptyCount = (label ? 1 : 0) + (text ? 1 : 0) + (tip ? 1 : 0);
  const noManualLocks = !pillFieldLocks.label && !pillFieldLocks.text && !pillFieldLocks.tip;
  // Auto-anchor: with 1 filled field anchor it; with 2 filled fields (and no manual locks) anchor both to fill the 3rd;
  // with all 3 filled and unlocked, keep label/tip as context and regenerate snippet.
  let lockLabel = pillFieldLocks.label || (nonEmptyCount === 1 && Boolean(label));
  let lockText = pillFieldLocks.text;
  let lockTip = pillFieldLocks.tip || (nonEmptyCount === 1 && Boolean(tip));
  if (noManualLocks && nonEmptyCount === 2) {
    lockLabel = Boolean(label);
    lockText = Boolean(text);
    lockTip = Boolean(tip);
  } else if (noManualLocks && nonEmptyCount === 3) {
    lockLabel = true;
    lockTip = Boolean(tip);
  }

  const updateLabel = !lockLabel;
  const updateText = !lockText;
  const updateTip = !lockTip;

  const reqLabel = lockLabel ? label : '';
  const isDraftText = Boolean(text) && (pillTouchedFields.has('text') || (nonEmptyCount === 1 && Boolean(text)));
  const reqText = lockText || isDraftText ? text : '';
  const reqTip = lockTip ? tip : '';
  const prevText = updateText && text && !isDraftText ? text : '';
  const regenerate = updateText && Boolean(text);

  const llmName = getLlmDisplayName();
  const contextMsg = isDraftText
    ? `Enriching Snippet draft with ${llmName}…`
    : regenerate
      ? `Regenerating unlocked fields with ${llmName}…`
      : `Completing unlocked fields with ${llmName}…`;

  if (pillInFlight || pillAutocompletePreparing) return;

  const targetPillId = activePillId;
  const seqAtStart = pillEditSeq;
  const sessionAtStart = pillDraftSessionSeq;
  pillAutocompletePreparing = true;
  const pillBtn = document.getElementById('btn-pill-complete');
  if (pillBtn) pillBtn.disabled = true;
  let llmCheck;
  try {
    llmCheck = await ensureLlmSidecarOrPrompt({
      actionLabel: 'run Studio AI autocomplete',
      confirmLabel: 'Start Sidecar',
    });
  } finally {
    pillAutocompletePreparing = false;
    syncPillBusyUI();
  }
  if (!llmCheck?.ready) return;
  if (activePillId !== targetPillId || pillDraftSessionSeq !== sessionAtStart) return;

  const ctrl = new AbortController();
  pillAutocompleteAbort = ctrl;
  const job = { id: targetPillId, seq: seqAtStart, session: sessionAtStart, updateLabel, updateText, updateTip, llmName };
  pillInFlight = job;
  showToast(contextMsg, 'info', 2500);
  syncPillBusyUI();
  setState({ studioLlmBusy: true });
  renderHeaderBusyDots();

  const pillReqPayload = {
    label: reqLabel,
    text: reqText,
    tip: reqTip,
    regenerate,
    prev_text: prevText,
  };
  const applyPillAutocompleteResult = (res) => {
    const stillSame = (
      !ctrl.signal.aborted &&
      activePillId === targetPillId &&
      pillDraftSessionSeq === sessionAtStart &&
      pillEditSeq === seqAtStart
    );
    if (stillSame) {
      if (updateLabel && res.label && nameEl) {
        nameEl.value = res.label;
        flashField(nameEl);
      }
      if (updateText && res.text && snipEl) {
        snipEl.value = res.text;
        flashField(snipEl);
      }
      if (updateTip && res.tip && descEl) {
        descEl.value = res.tip;
        flashField(descEl);
      }
      pillTouchedFields.clear();
      markPillDirty();
      updatePillLivePreview();
      flashStudioStatus(regenerate ? `Regenerated with ${llmName}` : `Completed with ${llmName}`);
    } else if (!ctrl.signal.aborted) {
      showToast('AI pill completion discarded — form changed', 'info', 2600);
    }
  };

  try {
    const res = await apiFetch('/api/pills/autocomplete', {
      method: 'POST',
      json: pillReqPayload,
      signal: ctrl.signal,
    });
    applyPillAutocompleteResult(res);
  } catch (err) {
    if (ctrl.signal.aborted || err?.name === 'AbortError') {
      return;
    }
    if (err.status === 503 && err.data?.code === 'llm_offline') {
      setState({ system: { ...state.system, llm_online: false } });
      renderHeaderBusyDots();
      const retryCheck = await ensureLlmSidecarOrPrompt({
        actionLabel: 'run Studio AI autocomplete',
        confirmLabel: 'Start Sidecar',
        forcePrompt: true,
      });
      if (retryCheck.ready && !ctrl.signal.aborted) {
        try {
          const res = await apiFetch('/api/pills/autocomplete', {
            method: 'POST',
            json: pillReqPayload,
            signal: ctrl.signal,
          });
          applyPillAutocompleteResult(res);
        } catch (retryErr) {
          if (ctrl.signal.aborted || retryErr?.name === 'AbortError') return;
          showToast(`${llmName} autocomplete failed: ${retryErr.message}`, 'err', 4000);
        }
      }
      return;
    }
    showToast(`${llmName} autocomplete failed: ${err.message}`, 'err', 4000);
  } finally {
    if (pillAutocompleteAbort === ctrl) pillAutocompleteAbort = null;
    if (pillInFlight === job) {
      pillInFlight = null;
      if (!sliderInFlight) {
        setState({ studioLlmBusy: false });
        renderHeaderBusyDots();
      }
      syncPillBusyUI();
    }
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
    const demoBtn = slidersData.length === 0
      ? `<div class="fs-empty-action"><button type="button" data-action="pack-load-demo" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Load Starter Demo Pack</button></div>`
      : '';
    listEl.innerHTML = `<div class="py-8 px-4 text-center text-xs text-[var(--fs-mut)]">No sliders found. Click <strong>New Slider</strong> to create one.${demoBtn}</div>`;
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
  document.querySelectorAll('#sl-steps-container [data-step-key]').forEach((inp) => {
    const k = inp.dataset.stepKey;
    const val = (inp.value || '').trim();
    if (val) sliderStepDrafts[k] = val;
    else delete sliderStepDrafts[k];
  });
  const out = {};
  for (const [k, v] of Object.entries(sliderStepDrafts)) {
    if (v && String(v).trim()) out[k] = String(v).trim();
  }
  return out;
}

function renderSliderStepsEditor(existingSteps = null) {
  const wrap = document.getElementById('sl-steps-container');
  if (!wrap) return;
  if (existingSteps !== null) {
    sliderStepDrafts = { ...(existingSteps || {}) };
  } else {
    readStepsFromDOM();
  }
  const minV = document.getElementById('sl-edit-min')?.value ?? -2;
  const maxV = document.getElementById('sl-edit-max')?.value ?? 2;
  const stepV = document.getElementById('sl-edit-step')?.value ?? 1;
  const defV = Number(document.getElementById('sl-edit-default')?.value ?? 0);

  const vals = computeScaleVals(minV, maxV, stepV);
  if (!vals.length) {
    wrap.innerHTML = `<div class="text-xs text-rose-400 font-mono">Invalid scale (min &lt; max, step &gt; 0, max 9 steps) — previously typed step phrases are preserved</div>`;
    return;
  }

  const map = sliderStepDrafts;
  const defKey = stepKey(vals.reduce((best, cur) => (Math.abs(cur - defV) < Math.abs(best - defV) ? cur : best), vals[0]));

  wrap.innerHTML = vals
    .map((v) => {
      const k = stepKey(v);
      const isDef = k === defKey;
      const curVal = map[k] || '';
      if (isDef) {
        return `
          <div class="flex items-center gap-2 opacity-65">
            <span class="w-10 text-center text-[11px] font-mono font-bold fs-slider-def-badge rounded py-1 shrink-0">${esc(k)}</span>
            <input type="text" value="" disabled placeholder="Neutral default (injects nothing)" class="flex-1 bg-[var(--fs-card-2)] border border-[var(--fs-line-0)] rounded-lg px-2.5 py-1.5 text-xs font-mono text-[var(--fs-mut)] cursor-not-allowed">
          </div>
        `;
      }
      return `
        <div class="flex items-center gap-2">
          <span class="w-10 text-center text-[11px] font-mono text-[var(--fs-mid)] bg-[var(--fs-card-2)] border border-[var(--fs-line)] rounded py-1 shrink-0">${esc(k)}</span>
          <input type="text" data-step-key="${esc(k)}" value="${esc(curVal)}" placeholder="English prompt phrase for step ${esc(k)}..." class="fs-input flex-1 font-mono">
        </div>
      `;
    })
    .join('');
  updateSliderLivePreview();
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
  abortSliderAutocomplete();
  sliderDraftSessionSeq += 1;
  const badge = document.getElementById('slider-editor-badge');
  const saveLbl = document.getElementById('btn-save-slider-label');
  const delOneBtn = document.getElementById('btn-slider-delete-one');
  const setVal = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.value = v ?? '';
  };

  clearSliderDirty();

  if (!sl) {
    activeSliderId = null;
    sliderFieldLocks.tip = false;
    sliderFieldLocks.steps = false;
    sliderFieldLocks.lock = false;
    sliderFieldLocks.uc = false;
    if (badge) badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-[var(--fs-acc)]"></span>New Slider`;
    if (saveLbl) saveLbl.textContent = 'Create Slider';
    if (delOneBtn) delOneBtn.disabled = true;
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
    renderFieldLockButtons();
    syncSliderBusyUI();
    updateSliderLivePreview({ resetValue: true });
    return;
  }

  activeSliderId = sl.id;
  sliderFieldLocks.tip = false;
  sliderFieldLocks.steps = false;
  sliderFieldLocks.lock = false;
  sliderFieldLocks.uc = false;
  if (badge) badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-[var(--fs-acc)]"></span>Editing: ${esc(sl.label)}`;
  if (saveLbl) saveLbl.textContent = 'Save Slider';
  if (delOneBtn) delOneBtn.disabled = false;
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
  renderFieldLockButtons();
  syncSliderBusyUI();
  updateSliderLivePreview({ resetValue: true });
}

async function saveSliderFromForm() {
  const minVal = Number(document.getElementById('sl-edit-min')?.value);
  const maxVal = Number(document.getElementById('sl-edit-max')?.value);
  const stepVal = Number(document.getElementById('sl-edit-step')?.value);
  const defVal = Number(document.getElementById('sl-edit-default')?.value ?? 0);
  const vals = computeScaleVals(minVal, maxVal, stepVal);
  if (!vals.length) {
    showToast('Invalid slider scale: ensure Min < Max, Step > 0, and at most 9 steps', 'warn', 3500);
    return;
  }
  const allSteps = readStepsFromDOM();
  const validKeys = new Set(vals.map((v) => stepKey(v)));
  const cleanSteps = {};
  for (const [k, v] of Object.entries(allSteps)) {
    if (validKeys.has(k) && v) cleanSteps[k] = v;
  }

  const payload = {
    label: (document.getElementById('sl-edit-name')?.value || '').trim(),
    cat: (document.getElementById('sl-edit-cat')?.value || '').trim(),
    tip: (document.getElementById('sl-edit-tip')?.value || '').trim(),
    min: minVal,
    max: maxVal,
    step: stepVal,
    default: Number.isFinite(defVal) ? defVal : vals[0],
    steps: cleanSteps,
    lock: (document.getElementById('sl-edit-lock')?.value || '').trim(),
    uc: (document.getElementById('sl-edit-uc')?.value || '').trim(),
    hidden: !(document.getElementById('sl-edit-visible')?.checked ?? true),
  };
  if (!payload.label) {
    showToast('Slider Display Label is required', 'warn', 3000);
    return;
  }

  const saveBtn = document.getElementById('btn-slider-save');
  if (saveBtn) saveBtn.disabled = true;
  try {
    while (sliderSaveInFlight) {
      await sliderSaveInFlight;
    }
    const wasUpdate = Boolean(activeSliderId);
    const mySaveSeq = ++sliderSaveSeq;
    const url = activeSliderId ? `/api/sliders/${encodeURIComponent(activeSliderId)}` : '/api/sliders';
    const method = activeSliderId ? 'PUT' : 'POST';
    const run = (async () => {
      const res = await apiFetch(url, { method, json: payload });
      if (mySaveSeq === sliderSaveSeq) {
        slidersData = res.items || slidersData;
      }
      if (res.item) activeSliderId = res.item.id;
      return res;
    })();
    sliderSaveInFlight = run;
    try {
      await run;
    } finally {
      if (sliderSaveInFlight === run) sliderSaveInFlight = null;
    }
    syncCategoryDatalists();
    renderSlidersList();
    populateSliderForm(slidersData.find((s) => s.id === activeSliderId) || null);
    showToast(wasUpdate ? 'Slider saved' : 'Slider created', 'ok', 2000);
  } catch (err) {
    showToast(`Save failed: ${err.message}`, 'err', 3500);
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

async function autoSaveSliderDraft({ keepalive = false } = {}) {
  if (!sliderDirty) return null;
  if (!keepalive) {
    while (sliderSaveInFlight) {
      await sliderSaveInFlight;
    }
    if (!sliderDirty) return null;
  }
  const minVal = Number(document.getElementById('sl-edit-min')?.value);
  const maxVal = Number(document.getElementById('sl-edit-max')?.value);
  const stepVal = Number(document.getElementById('sl-edit-step')?.value);
  const defVal = Number(document.getElementById('sl-edit-default')?.value ?? 0);
  const vals = computeScaleVals(minVal, maxVal, stepVal);
  const label = (document.getElementById('sl-edit-name')?.value || '').trim();
  // Publish only valid complete drafts (label + working scale)
  if (!label || !vals.length) return null;
  const allSteps = readStepsFromDOM();
  const validKeys = new Set(vals.map((v) => stepKey(v)));
  const cleanSteps = {};
  for (const [k, v] of Object.entries(allSteps)) {
    if (validKeys.has(k) && v) cleanSteps[k] = v;
  }

  const candidate = {
    label,
    cat: (document.getElementById('sl-edit-cat')?.value || '').trim(),
    tip: (document.getElementById('sl-edit-tip')?.value || '').trim(),
    min: minVal,
    max: maxVal,
    step: stepVal,
    default: Number.isFinite(defVal) ? defVal : vals[0],
    steps: cleanSteps,
    lock: (document.getElementById('sl-edit-lock')?.value || '').trim(),
    uc: (document.getElementById('sl-edit-uc')?.value || '').trim(),
    hidden: !(document.getElementById('sl-edit-visible')?.checked ?? true),
  };
  // Skip when the form content already equals the saved slider — no phantom saves
  if (activeSliderId) {
    const existing = slidersData.find((s) => s.id === activeSliderId);
    if (sliderPayloadEquals(existing, candidate)) {
      clearSliderDirty();
      return null;
    }
  }

  const payload = candidate;
  const url = activeSliderId ? `/api/sliders/${encodeURIComponent(activeSliderId)}` : '/api/sliders';
  const method = activeSliderId ? 'PUT' : 'POST';
  if (keepalive) {
    if (!activeSliderId && sliderCreateInFlight) return null;
    if (!activeSliderId) sliderCreateInFlight = true;
    try {
      fetch(url, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), keepalive: true }).catch(() => {});
    } catch (_) {}
    return null;
  }
  const isCreate = !activeSliderId;
  if (isCreate) sliderCreateInFlight = true;
  const wasTarget = activeSliderId;
  const seqAtStart = sliderEditSeq;
  const mySaveSeq = ++sliderSaveSeq;
  const run = (async () => {
    try {
      const res = await apiFetch(url, { method, json: payload });
      if (mySaveSeq === sliderSaveSeq) {
        slidersData = res.items || slidersData;
      }
      if (res.item && activeSliderId === wasTarget) activeSliderId = res.item.id;
      syncCategoryDatalists();
      renderSlidersList();
      if (sliderEditSeq === seqAtStart) {
        sliderDirty = false;
        syncStudioDirty();
      }
      return payload.label;
    } catch (err) {
      console.warn('[studio auto-save slider]', err);
      return null;
    } finally {
      if (isCreate) sliderCreateInFlight = false;
      if (sliderSaveInFlight === run) sliderSaveInFlight = null;
    }
  })();
  sliderSaveInFlight = run;
  return run;
}


function shortSaveName(val) {
  const s = String(val || '').trim();
  return s.length > 22 ? `${s.slice(0, 21)}…` : s;
}

export async function flushStudioDrafts({ keepalive = false, notify = false } = {}) {
  // Called when leaving the Studio tab/subtab or hiding the page: publish valid drafts so
  // Qwen Edit chips & Export Preview (which read from the server) reflect the latest edits immediately.
  if (!pillDirty && !sliderDirty) return;
  if (keepalive) {
    autoSavePillDraft({ keepalive: true });
    autoSaveSliderDraft({ keepalive: true });
    return;
  }
  const hadDirtyPill = pillDirty;
  const hadDirtySlider = sliderDirty;
  const [pillLabel, slLabel] = await Promise.all([autoSavePillDraft(), autoSaveSliderDraft()]);
  const parts = [];
  if (pillLabel) parts.push(`Prompt pill "${shortSaveName(pillLabel)}"`);
  if (slLabel) parts.push(`Slider "${shortSaveName(slLabel)}"`);
  if (parts.length && notify) {
    const msg = `${parts.join(' · ')} saved`;
    if (state.activeTab === 'studio') {
      flashStudioStatus(msg);
    } else {
      showToast(msg, 'ok', 2200);
    }
  }
  if (notify && ((hadDirtyPill && !pillLabel && pillDirty) || (hadDirtySlider && !slLabel && sliderDirty))) {
    const missing = [];
    if (hadDirtyPill && !pillLabel && pillDirty) missing.push('pill (needs Label & Snippet)');
    if (hadDirtySlider && !slLabel && sliderDirty) missing.push('slider (needs Label & valid scale)');
    if (missing.length) {
      showToast(`Incomplete draft not auto-saved: ${missing.join(', ')}`, 'warn', 3500);
    }
  }
}

async function autocompleteSliderForm() {
  const label = (document.getElementById('sl-edit-name')?.value || '').trim();
  if (!label) {
    showToast('Enter a Slider Display Label first', 'warn', 3000);
    return;
  }
  if (sliderFieldLocks.tip && sliderFieldLocks.steps && sliderFieldLocks.lock && sliderFieldLocks.uc) {
    showToast('All slider fields are locked — unlock a field to regenerate', 'info', 2500);
    return;
  }
  const tipEl = document.getElementById('sl-edit-tip');
  const lockEl = document.getElementById('sl-edit-lock');
  const ucEl = document.getElementById('sl-edit-uc');
  const stepsObj = readStepsFromDOM();
  const minVal = Number(document.getElementById('sl-edit-min')?.value ?? -2);
  const maxVal = Number(document.getElementById('sl-edit-max')?.value ?? 2);
  const stepVal = Number(document.getElementById('sl-edit-step')?.value ?? 1);
  const defVal = Number(document.getElementById('sl-edit-default')?.value ?? 0);
  const slValsPreview = computeScaleVals(minVal, maxVal, stepVal);
  const defKeyPreview = slValsPreview.length
    ? stepKey(slValsPreview.reduce((best, cur) => (Math.abs(cur - defVal) < Math.abs(best - defVal) ? cur : best), slValsPreview[0]))
    : '0';
  const allNonDefaultFilled = slValsPreview.length > 0 && slValsPreview.every((v) => stepKey(v) === defKeyPreview || Boolean(stepsObj[stepKey(v)]));
  const payload = {
    label,
    tip: sliderFieldLocks.tip ? (tipEl?.value || '').trim() : '',
    min: minVal,
    max: maxVal,
    step: stepVal,
    default: defVal,
    steps: stepsObj,
    lock: sliderFieldLocks.lock ? (lockEl?.value || '').trim() : '',
    uc: sliderFieldLocks.uc ? (ucEl?.value || '').trim() : '',
    lock_steps: Boolean(sliderFieldLocks.steps),
    regenerate_steps: !sliderFieldLocks.steps && allNonDefaultFilled,
  };

  const slVals = computeScaleVals(payload.min, payload.max, payload.step);
  if (!slVals.length) {
    showToast('Invalid slider scale — check min, max, and step', 'warn', 3000);
    return;
  }
  if (sliderInFlight || sliderAutocompletePreparing) return;

  const targetSliderId = activeSliderId;
  const seqAtStart = sliderEditSeq;
  const sessionAtStart = sliderDraftSessionSeq;
  sliderAutocompletePreparing = true;
  const slBtn = document.getElementById('btn-slider-complete');
  if (slBtn) slBtn.disabled = true;
  let llmCheck;
  try {
    llmCheck = await ensureLlmSidecarOrPrompt({
      actionLabel: 'run Studio AI autocomplete',
      confirmLabel: 'Start Sidecar',
    });
  } finally {
    sliderAutocompletePreparing = false;
    syncSliderBusyUI();
  }
  if (!llmCheck?.ready) return;
  if (activeSliderId !== targetSliderId || sliderDraftSessionSeq !== sessionAtStart) return;

  const llmName = getLlmDisplayName();
  const slDefKey = stepKey(slVals.reduce((best, cur) => (Math.abs(cur - payload.default) < Math.abs(best - payload.default) ? cur : best), slVals[0] ?? 0));
  const updateSteps = !sliderFieldLocks.steps && slVals.some((v) => stepKey(v) !== slDefKey);
  const updateTip = !sliderFieldLocks.tip;
  const updateLock = !sliderFieldLocks.lock;
  const updateUc = !sliderFieldLocks.uc;

  const ctrl = new AbortController();
  sliderAutocompleteAbort = ctrl;
  const job = { id: targetSliderId, seq: seqAtStart, session: sessionAtStart, updateTip, updateSteps, updateLock, updateUc, llmName };
  sliderInFlight = job;
  showToast(`Completing unlocked slider fields with ${llmName}…`, 'info', 2500);
  syncSliderBusyUI();
  setState({ studioLlmBusy: true });
  renderHeaderBusyDots();

  const applySliderAutocompleteResult = (res) => {
    if (res.unchanged) {
      showToast('All unlocked steps and fields are already filled', 'info', 2500);
      return;
    }
    const stillSame = (
      !ctrl.signal.aborted &&
      activeSliderId === targetSliderId &&
      sliderDraftSessionSeq === sessionAtStart &&
      sliderEditSeq === seqAtStart
    );
    if (stillSame) {
      if (updateTip && res.tip && tipEl) {
        tipEl.value = res.tip;
        flashField(tipEl);
      }
      if (updateLock && res.lock && lockEl) {
        lockEl.value = res.lock;
        flashField(lockEl);
      }
      if (updateUc && res.uc && ucEl) {
        ucEl.value = res.uc;
        flashField(ucEl);
      }
      if (updateSteps && res.steps) {
        renderSliderStepsEditor(res.steps);
        flashField(document.getElementById('sl-steps-container'));
      }
      updateDriftBadge();
      markSliderDirty();
      updateSliderLivePreview();
      flashStudioStatus(`Slider completed with ${llmName}`);
    } else if (!ctrl.signal.aborted) {
      showToast('AI slider completion discarded — form changed', 'info', 2600);
    }
  };

  try {
    const res = await apiFetch('/api/sliders/autocomplete', {
      method: 'POST',
      json: payload,
      signal: ctrl.signal,
    });
    applySliderAutocompleteResult(res);
  } catch (err) {
    if (ctrl.signal.aborted || err?.name === 'AbortError') {
      return;
    }
    if (err.status === 503 && err.data?.code === 'llm_offline') {
      setState({ system: { ...state.system, llm_online: false } });
      renderHeaderBusyDots();
      const retryCheck = await ensureLlmSidecarOrPrompt({
        actionLabel: 'run Studio AI autocomplete',
        confirmLabel: 'Start Sidecar',
        forcePrompt: true,
      });
      if (retryCheck.ready && !ctrl.signal.aborted) {
        try {
          const res = await apiFetch('/api/sliders/autocomplete', {
            method: 'POST',
            json: payload,
            signal: ctrl.signal,
          });
          applySliderAutocompleteResult(res);
        } catch (retryErr) {
          if (ctrl.signal.aborted || retryErr?.name === 'AbortError') return;
          showToast(`${llmName} autocomplete failed: ${retryErr.message}`, 'err', 4000);
        }
      }
      return;
    }
    showToast(`${llmName} autocomplete failed: ${err.message}`, 'err', 4000);
  } finally {
    if (sliderAutocompleteAbort === ctrl) sliderAutocompleteAbort = null;
    if (sliderInFlight === job) {
      sliderInFlight = null;
      if (!pillInFlight) {
        setState({ studioLlmBusy: false });
        renderHeaderBusyDots();
      }
      syncSliderBusyUI();
    }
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
    if (preview) {
      preview.textContent = jsonStr;
      preview.classList.remove('fs-tab-fade');
      void preview.offsetWidth;
      preview.classList.add('fs-tab-fade');
    }
    const kb = (new Blob([jsonStr]).size / 1024).toFixed(1);
    const sizeBadge = document.getElementById('exp-size-badge');
    if (sizeBadge) sizeBadge.textContent = `${kb} KB`;
    const total = (data.pills?.length || 0) + (data.sliders?.length || 0);
    const sumEl = document.getElementById('exp-items-summary');
    if (sumEl) sumEl.textContent = `${total} items selected`;
    const copyBtn = document.querySelector('[data-action="pack-copy"]');
    const dlBtn = document.querySelector('[data-action="pack-download"]');
    const emptySel = !incPills && !incSliders;
    if (copyBtn) copyBtn.disabled = emptySel;
    if (dlBtn) dlBtn.disabled = emptySel;
  } catch (err) {
    console.error('[pack export]', err);
    showToast(`Export preview failed: ${err.message}`, 'err', 3000);
  }
}

const TOP_PACK_KEYS = new Set(['pills', 'sliders', 'version', 'exported_at', 'app', 'name', 'description']);
const PILL_PACK_KEYS = new Set(['id', 'label', 'text', 'tip', 'cat', 'group', 'hidden']);
const SLIDER_PACK_KEYS = new Set(['id', 'label', 'tip', 'cat', 'min', 'max', 'step', 'default', 'steps', 'lock', 'uc', 'hidden']);

function isFinitePackNum(v) {
  return typeof v === 'number' && Number.isFinite(v);
}

function validatePackObject(obj) {
  let rawPills = null;
  let rawSliders = null;

  if (Array.isArray(obj)) {
    const looksSlider = obj.some(
      (it) => it && typeof it === 'object' && !Array.isArray(it) && ('min' in it || 'max' in it || 'step' in it),
    );
    if (looksSlider) rawSliders = obj;
    else rawPills = obj;
  } else if (obj && typeof obj === 'object') {
    for (const k of Object.keys(obj)) {
      if (!TOP_PACK_KEYS.has(k)) {
        throw new Error(`Unsupported pack key "${k}"`);
      }
    }
    if (!('pills' in obj) && !('sliders' in obj)) {
      throw new Error("Pack must contain 'pills' and/or 'sliders' array");
    }
    if ('pills' in obj) {
      if (!Array.isArray(obj.pills)) throw new Error("'pills' must be an array");
      rawPills = obj.pills;
    }
    if ('sliders' in obj) {
      if (!Array.isArray(obj.sliders)) throw new Error("'sliders' must be an array");
      rawSliders = obj.sliders;
    }
  } else {
    throw new Error('Root JSON must be an object or array');
  }

  const pList = rawPills || [];
  const sList = rawSliders || [];
  if (!pList.length && !sList.length) {
    throw new Error('Pack contains 0 pills and 0 sliders');
  }

  for (let i = 0; i < pList.length; i++) {
    const row = pList[i];
    if (!row || typeof row !== 'object' || Array.isArray(row)) {
      throw new Error(`pills[${i}] must be an object`);
    }
    for (const k of Object.keys(row)) {
      if (!PILL_PACK_KEYS.has(k)) {
        throw new Error(`pills[${i}]: unknown field "${k}"`);
      }
    }
    if (typeof row.label !== 'string' || !row.label.trim()) {
      throw new Error(`pills[${i}].label must be a non-empty string`);
    }
    if (typeof row.text !== 'string' || !row.text.trim()) {
      throw new Error(`pills[${i}].text must be a non-empty string`);
    }
    for (const sk of ['id', 'tip', 'cat', 'group']) {
      if (sk in row && row[sk] !== null && typeof row[sk] !== 'string') {
        throw new Error(`pills[${i}].${sk} must be a string`);
      }
    }
    if ('hidden' in row && typeof row.hidden !== 'boolean') {
      throw new Error(`pills[${i}].hidden must be a boolean`);
    }
  }

  for (let i = 0; i < sList.length; i++) {
    const row = sList[i];
    if (!row || typeof row !== 'object' || Array.isArray(row)) {
      throw new Error(`sliders[${i}] must be an object`);
    }
    for (const k of Object.keys(row)) {
      if (!SLIDER_PACK_KEYS.has(k)) {
        throw new Error(`sliders[${i}]: unknown field "${k}"`);
      }
    }
    if (typeof row.label !== 'string' || !row.label.trim()) {
      throw new Error(`sliders[${i}].label must be a non-empty string`);
    }
    if (!isFinitePackNum(row.min) || !isFinitePackNum(row.max) || !isFinitePackNum(row.step)) {
      throw new Error(`sliders[${i}] requires finite numeric min, max, and step`);
    }
    if (!computeScaleVals(row.min, row.max, row.step).length) {
      throw new Error(`sliders[${i}] has invalid scale (min < max, step > 0, max 9 steps)`);
    }
    if ('default' in row && row.default !== null && !isFinitePackNum(row.default)) {
      throw new Error(`sliders[${i}].default must be a finite number`);
    }
    if ('steps' in row && row.steps !== null) {
      if (typeof row.steps !== 'object' || Array.isArray(row.steps)) {
        throw new Error(`sliders[${i}].steps must be an object`);
      }
      for (const sv of Object.values(row.steps)) {
        if (typeof sv !== 'string') {
          throw new Error(`sliders[${i}].steps entries must be strings`);
        }
      }
    }
    for (const sk of ['id', 'tip', 'cat', 'lock', 'uc']) {
      if (sk in row && row[sk] !== null && typeof row[sk] !== 'string') {
        throw new Error(`sliders[${i}].${sk} must be a string`);
      }
    }
    if ('hidden' in row && typeof row.hidden !== 'boolean') {
      throw new Error(`sliders[${i}].hidden must be a boolean`);
    }
  }
  return { pCount: pList.length, sCount: sList.length };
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

  let obj;
  try {
    obj = JSON.parse(txt);
  } catch (err) {
    parsedImportData = null;
    if (sumBox) sumBox.textContent = `Invalid JSON syntax: ${err.message}`;
    if (applyBtn) applyBtn.disabled = true;
    if (badge) badge.textContent = 'Syntax error';
    return;
  }

  try {
    const { pCount, sCount } = validatePackObject(obj);
    parsedImportData = obj;
    if (sumBox) sumBox.textContent = `Valid pack: ${pCount} pills, ${sCount} sliders`;
    if (applyBtn) applyBtn.disabled = false;
    if (badge) badge.textContent = 'Valid pack';
  } catch (err) {
    parsedImportData = null;
    if (sumBox) sumBox.textContent = `Invalid pack schema: ${err.message}`;
    if (applyBtn) applyBtn.disabled = true;
    if (badge) badge.textContent = 'Invalid schema';
  }
}

function setImportMode(mode) {
  importMode = mode === 'replace' ? 'replace' : 'merge';
  const mBtn = document.getElementById('imp-mode-merge');
  const rBtn = document.getElementById('imp-mode-replace');
  if (mBtn) mBtn.classList.toggle('is-merge-active', importMode === 'merge');
  if (rBtn) rBtn.classList.toggle('is-replace-active', importMode === 'replace');
}

// ── Public Loader & Action Router ────────────────────────────────────────────

export async function loadStudioData() {
  try {
    const pendingSaves = [pillSaveInFlight, sliderSaveInFlight].filter(Boolean);
    if (pendingSaves.length) {
      await Promise.allSettled(pendingSaves);
    }
    const [pRes, sRes] = await Promise.all([apiFetch('/api/pills'), apiFetch('/api/sliders')]);
    pillsData = pRes.items || [];
    slidersData = sRes.items || [];
    syncCategoryDatalists();

    if (!studioInitializedData || !pillDirty) {
      if (activePillId !== null && !pillsData.some((p) => p.id === activePillId)) {
        activePillId = pillsData[0]?.id || null;
      } else if (!studioInitializedData && activePillId === null) {
        activePillId = pillsData[0]?.id || null;
      }
      populatePillForm(pillsData.find((p) => p.id === activePillId) || null);
    }
    if (!studioInitializedData || !sliderDirty) {
      if (activeSliderId !== null && !slidersData.some((s) => s.id === activeSliderId)) {
        activeSliderId = slidersData[0]?.id || null;
      } else if (!studioInitializedData && activeSliderId === null) {
        activeSliderId = slidersData[0]?.id || null;
      }
      populateSliderForm(slidersData.find((s) => s.id === activeSliderId) || null);
    }
    studioInitializedData = true;

    renderPillsList();
    renderSlidersList();
    if (activeSubtab === 'export') refreshExportPreview();
  } catch (err) {
    console.error('[studio load]', err);
    showToast(`Failed to load Studio data: ${err.message}`, 'err', 3200);
  }
}

export async function handleStudioAction(action, el, ev) {
  switch (action) {
    case 'studio-subtab':
      switchStudioSubtab(el.dataset.subtab);
      return;

    case 'pill-sort': {
      pillSortMode = pillSortMode === 'order' ? 'name' : 'order';
      const pLbl = document.getElementById('pill-sort-label');
      if (pLbl) pLbl.textContent = pillSortMode === 'name' ? 'Sort: Name' : 'Sort: Order';
      renderPillsList();
      const listEl = document.getElementById('studio-pills-list');
      if (listEl) {
        listEl.classList.remove('studio-anim-in');
        void listEl.offsetWidth;
        listEl.classList.add('studio-anim-in');
      }
      return;
    }

    case 'pill-cat-filter': {
      pillCatFilter = el.dataset.cat || 'all';
      selectedPillIds.clear();
      renderPillsList();
      const listEl = document.getElementById('studio-pills-list');
      if (listEl) {
        listEl.classList.remove('studio-anim-in');
        void listEl.offsetWidth;
        listEl.classList.add('studio-anim-in');
      }
      return;
    }

    case 'pill-select-row':
      if (ev?.target?.closest('[data-stop="1"]') || ev?.target?.closest('button')) return;
      await flushStudioDrafts({ notify: true });
      populatePillForm(pillsData.find((p) => p.id === el.dataset.id) || null);
      renderPillsList();
      {
        const card = document.getElementById('pill-edit-name')?.closest('.fs-card');
        if (card) {
          card.classList.remove('fs-tab-fade');
          void card.offsetWidth;
          card.classList.add('fs-tab-fade');
        }
      }
      return;

    case 'pill-toggle-vis': {
      ev?.stopPropagation();
      const pill = pillsData.find((p) => p.id === el.dataset.id);
      if (!pill) return;
      try {
        const res = await apiFetch('/api/pills/visibility', {
          method: 'POST',
          json: { ids: [pill.id], hidden: !pill.hidden },
        });
        pillsData = res.items || pillsData;
        renderPillsList();
        if (activePillId === pill.id) {
          const updated = pillsData.find((p) => p.id === pill.id);
          const visEl = document.getElementById('pill-edit-visible');
          if (updated && visEl) visEl.checked = !updated.hidden;
        }
      } catch (err) {
        showToast(`Visibility toggle failed: ${err.message}`, 'err', 3000);
      }
      return;
    }

    case 'pill-new':
      await flushStudioDrafts({ notify: true });
      populatePillForm(null);
      renderPillsList();
      document.getElementById('pill-edit-name')?.focus();
      return;

    case 'pill-reset':
      populatePillForm(pillsData.find((p) => p.id === activePillId) || null);
      return;

    case 'pill-save':
      return savePillFromForm();

    case 'pill-delete-one': {
      if (!activePillId) return;
      const target = pillsData.find((p) => p.id === activePillId);
      const ok = await showConfirmModal({
        title: `Delete prompt pill "${target?.label || activePillId}"?`,
        message: 'This prompt pill will be permanently removed from Studio.',
        confirmLabel: 'Delete Pill',
        kicker: 'Confirm Deletion',
        danger: true,
      });
      if (!ok) return;
      try {
        const res = await apiFetch('/api/pills/delete', { method: 'POST', json: { ids: [activePillId] } });
        selectedPillIds.delete(activePillId);
        pillsData = res.items || [];
        activePillId = pillsData[0]?.id || null;
        renderPillsList();
        populatePillForm(pillsData.find((p) => p.id === activePillId) || null);
        showToast(`Prompt pill "${shortSaveName(target?.label)}" deleted`, 'ok', 2000);
      } catch (err) {
        showToast(`Delete failed: ${err.message}`, 'err', 3000);
      }
      return;
    }

    case 'pill-autocomplete':
      return autocompletePillForm();

    case 'pill-toggle-lock': {
      const f = el?.dataset?.lockField;
      if (f && f in pillFieldLocks) {
        pillFieldLocks[f] = !pillFieldLocks[f];
        renderFieldLockButtons();
      }
      return;
    }

    case 'pills-bulk-vis': {
      if (!selectedPillIds.size) return;
      const ids = Array.from(selectedPillIds);
      const anyVisible = pillsData.some((p) => selectedPillIds.has(p.id) && !p.hidden);
      try {
        const res = await apiFetch('/api/pills/visibility', {
          method: 'POST',
          json: { ids, hidden: anyVisible },
        });
        pillsData = res.items || pillsData;
        renderPillsList();
        if (activePillId && selectedPillIds.has(activePillId)) {
          const visEl = document.getElementById('pill-edit-visible');
          if (visEl) visEl.checked = !anyVisible;
        }
        showToast(anyVisible ? 'Hidden selected prompt pills' : 'Shown selected prompt pills', 'info', 2000);
      } catch (err) {
        showToast(`Bulk visibility failed: ${err.message}`, 'err', 3000);
      }
      return;
    }

    case 'pills-bulk-del': {
      if (!selectedPillIds.size) return;
      const ids = Array.from(selectedPillIds);
      const ok = await showConfirmModal({
        title: `Delete ${ids.length} selected prompt pills?`,
        message: 'Selected prompt pills will be permanently deleted from Studio.',
        confirmLabel: `Delete (${ids.length})`,
        kicker: 'Confirm Deletion',
        danger: true,
      });
      if (!ok) return;
      try {
        const res = await apiFetch('/api/pills/delete', { method: 'POST', json: { ids } });
        selectedPillIds.clear();
        pillsData = res.items || [];
        const deletedActive = activePillId !== null && ids.includes(activePillId);
        if (deletedActive) {
          activePillId = pillsData[0]?.id || null;
        }
        renderPillsList();
        if (deletedActive) {
          populatePillForm(pillsData.find((p) => p.id === activePillId) || null);
        }
        showToast(`Deleted ${res.deleted} prompt pill(s)`, 'ok', 2200);
      } catch (err) {
        showToast(`Bulk delete failed: ${err.message}`, 'err', 3000);
      }
      return;
    }

    case 'slider-sort': {
      sliderSortMode = sliderSortMode === 'order' ? 'name' : 'order';
      const sLbl = document.getElementById('slider-sort-label');
      if (sLbl) sLbl.textContent = sliderSortMode === 'name' ? 'Sort: Name' : 'Sort: Order';
      renderSlidersList();
      const listEl = document.getElementById('studio-sliders-list');
      if (listEl) {
        listEl.classList.remove('studio-anim-in');
        void listEl.offsetWidth;
        listEl.classList.add('studio-anim-in');
      }
      return;
    }

    case 'slider-select-row':
      if (ev?.target?.closest('[data-stop="1"]') || ev?.target?.closest('button')) return;
      await flushStudioDrafts({ notify: true });
      populateSliderForm(slidersData.find((s) => s.id === el.dataset.id) || null);
      renderSlidersList();
      {
        const card = document.getElementById('sl-edit-name')?.closest('.fs-card');
        if (card) {
          card.classList.remove('fs-tab-fade');
          void card.offsetWidth;
          card.classList.add('fs-tab-fade');
        }
      }
      return;

    case 'slider-toggle-vis': {
      ev?.stopPropagation();
      const sl = slidersData.find((s) => s.id === el.dataset.id);
      if (!sl) return;
      try {
        const res = await apiFetch('/api/sliders/visibility', {
          method: 'POST',
          json: { ids: [sl.id], hidden: !sl.hidden },
        });
        slidersData = res.items || slidersData;
        renderSlidersList();
        if (activeSliderId === sl.id) {
          const updated = slidersData.find((s) => s.id === sl.id);
          const visEl = document.getElementById('sl-edit-visible');
          if (updated && visEl) visEl.checked = !updated.hidden;
        }
      } catch (err) {
        showToast(`Visibility toggle failed: ${err.message}`, 'err', 3000);
      }
      return;
    }

    case 'slider-new':
      await flushStudioDrafts({ notify: true });
      populateSliderForm(null);
      renderSlidersList();
      document.getElementById('sl-edit-name')?.focus();
      return;

    case 'slider-reset':
      populateSliderForm(slidersData.find((s) => s.id === activeSliderId) || null);
      return;

    case 'slider-save':
      return saveSliderFromForm();

    case 'slider-delete-one': {
      if (!activeSliderId) return;
      const target = slidersData.find((s) => s.id === activeSliderId);
      const ok = await showConfirmModal({
        title: `Delete slider "${target?.label || activeSliderId}"?`,
        message: 'This modifier slider and its step mappings will be permanently removed from Studio.',
        confirmLabel: 'Delete Slider',
        kicker: 'Confirm Deletion',
        danger: true,
      });
      if (!ok) return;
      try {
        const res = await apiFetch('/api/sliders/delete', { method: 'POST', json: { ids: [activeSliderId] } });
        selectedSliderIds.delete(activeSliderId);
        slidersData = res.items || [];
        activeSliderId = slidersData[0]?.id || null;
        renderSlidersList();
        populateSliderForm(slidersData.find((s) => s.id === activeSliderId) || null);
        showToast('Slider deleted', 'ok', 2000);
      } catch (err) {
        showToast(`Delete failed: ${err.message}`, 'err', 3000);
      }
      return;
    }

    case 'slider-autocomplete':
      return autocompleteSliderForm();

    case 'slider-toggle-lock': {
      const f = el?.dataset?.lockField;
      if (f && f in sliderFieldLocks) {
        sliderFieldLocks[f] = !sliderFieldLocks[f];
        renderFieldLockButtons();
      }
      return;
    }

    case 'slider-toggle-drift': {
      const box = document.getElementById('sl-drift-box');
      const body = document.getElementById('sl-drift-body');
      const chev = document.getElementById('sl-drift-chev');
      if (body) {
        const open = body.classList.toggle('open');
        box?.classList.toggle('open', open);
        if (chev) chev.style.transform = open ? 'rotate(180deg)' : '';
      }
      return;
    }

    case 'sliders-bulk-vis': {
      if (!selectedSliderIds.size) return;
      const ids = Array.from(selectedSliderIds);
      const anyVisible = slidersData.some((s) => selectedSliderIds.has(s.id) && !s.hidden);
      try {
        const res = await apiFetch('/api/sliders/visibility', {
          method: 'POST',
          json: { ids, hidden: anyVisible },
        });
        slidersData = res.items || slidersData;
        renderSlidersList();
        if (activeSliderId && selectedSliderIds.has(activeSliderId)) {
          const visEl = document.getElementById('sl-edit-visible');
          if (visEl) visEl.checked = !anyVisible;
        }
        showToast(anyVisible ? 'Hidden selected sliders' : 'Shown selected sliders', 'info', 2000);
      } catch (err) {
        showToast(`Bulk visibility failed: ${err.message}`, 'err', 3000);
      }
      return;
    }

    case 'sliders-bulk-del': {
      if (!selectedSliderIds.size) return;
      const ids = Array.from(selectedSliderIds);
      const ok = await showConfirmModal({
        title: `Delete ${ids.length} selected slider(s)?`,
        message: 'Selected modifier sliders will be permanently deleted from Studio.',
        confirmLabel: `Delete (${ids.length})`,
        kicker: 'Confirm Deletion',
        danger: true,
      });
      if (!ok) return;
      try {
        const res = await apiFetch('/api/sliders/delete', { method: 'POST', json: { ids } });
        selectedSliderIds.clear();
        slidersData = res.items || [];
        const deletedActive = activeSliderId !== null && ids.includes(activeSliderId);
        if (deletedActive) {
          activeSliderId = slidersData[0]?.id || null;
        }
        renderSlidersList();
        if (deletedActive) {
          populateSliderForm(slidersData.find((s) => s.id === activeSliderId) || null);
        }
        showToast(`Deleted ${res.deleted} slider(s)`, 'ok', 2200);
      } catch (err) {
        showToast(`Bulk delete failed: ${err.message}`, 'err', 3000);
      }
      return;
    }

    case 'pack-copy': {
      const txt = document.getElementById('exp-json-preview')?.textContent || '';
      if (!txt) return;
      try {
        await navigator.clipboard.writeText(txt);
        const lbl = document.getElementById('btn-exp-copy-lbl') || el?.querySelector('span');
        if (lbl) {
          lbl.textContent = 'Copied!';
          setTimeout(() => {
            lbl.textContent = 'Copy JSON';
          }, 1600);
        }
        showToast('Pack JSON copied to clipboard', 'ok', 2000);
      } catch {
        showToast('Clipboard access denied', 'err', 2200);
      }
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
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      return;
    }

    case 'pack-load-demo': {
      if (el) el.disabled = true;
      try {
        await flushStudioDrafts();
        const demoPack = await apiFetch('/api/pack/demo');
        const res = await apiFetch('/api/pack/import', {
          method: 'POST',
          json: { mode: 'merge', data: demoPack },
        });
        pillsData = res.pills || pillsData;
        slidersData = res.sliders || slidersData;
        selectedPillIds.clear();
        selectedSliderIds.clear();
        if (!pillsData.some((p) => p.id === activePillId)) {
          activePillId = pillsData[0]?.id || null;
        }
        if (!slidersData.some((s) => s.id === activeSliderId)) {
          activeSliderId = slidersData[0]?.id || null;
        }
        syncCategoryDatalists();
        renderPillsList();
        populatePillForm(pillsData.find((p) => p.id === activePillId) || null);
        renderSlidersList();
        populateSliderForm(slidersData.find((s) => s.id === activeSliderId) || null);
        refreshExportPreview();
        const s = res.summary || {};
        showToast(
          `Loaded Starter Demo Pack: +${s.pills_added || 0}/${s.pills_updated || 0} pills, +${s.sliders_added || 0}/${s.sliders_updated || 0} sliders`,
          'ok',
          3200
        );
      } catch (err) {
        showToast(`Failed to load demo pack: ${err.message}`, 'err', 3500);
      } finally {
        if (el) el.disabled = false;
      }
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
      if (importMode === 'replace') {
        const ok = await showConfirmModal({
          title: 'Replace all existing collections?',
          message: 'Replace mode will overwrite your entire existing Pills and/or Sliders collection with the imported pack.',
          confirmLabel: 'Replace All',
          kicker: 'Destructive Import',
          danger: true,
        });
        if (!ok) return;
      }
      if (el) el.disabled = true;
      try {
        const res = await apiFetch('/api/pack/import', {
          method: 'POST',
          json: { mode: importMode, data: parsedImportData },
        });
        pillsData = res.pills || pillsData;
        slidersData = res.sliders || slidersData;
        selectedPillIds.clear();
        selectedSliderIds.clear();
        if (!pillsData.some((p) => p.id === activePillId)) {
          activePillId = pillsData[0]?.id || null;
        }
        if (!slidersData.some((s) => s.id === activeSliderId)) {
          activeSliderId = slidersData[0]?.id || null;
        }
        syncCategoryDatalists();
        renderPillsList();
        populatePillForm(pillsData.find((p) => p.id === activePillId) || null);
        renderSlidersList();
        populateSliderForm(slidersData.find((s) => s.id === activeSliderId) || null);
        refreshExportPreview();
        const s = res.summary || {};
        showToast(
          `Imported (${importMode}): +${s.pills_added || 0}/${s.pills_updated || 0} pills, +${s.sliders_added || 0}/${s.sliders_updated || 0} sliders`,
          'ok',
          3500
        );
      } catch (err) {
        showToast(`Import failed: ${err.message}`, 'err', 4000);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    default:
      return;
  }
}

export function initStudio() {
  subscribe((_s, patch) => {
    if (patch.system !== undefined) {
      syncPillBusyUI();
      syncSliderBusyUI();
    }
  });
  syncPillBusyUI();
  syncSliderBusyUI();
  document.getElementById('pill-search')?.addEventListener('input', (e) => {
    pillSearch = e.target.value;
    selectedPillIds.clear();
    renderPillsList();
  });
  document.getElementById('slider-search')?.addEventListener('input', (e) => {
    sliderSearch = e.target.value;
    selectedSliderIds.clear();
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
    const items = getFilteredPills();
    const pickAll = document.getElementById('pill-pick-all');
    if (pickAll) pickAll.checked = items.length > 0 && items.every((p) => selectedPillIds.has(p.id));
    updatePillBulkButtons();
  });
  document.getElementById('studio-sliders-list')?.addEventListener('change', (e) => {
    const id = e.target?.dataset?.sliderPick;
    if (!id) return;
    if (e.target.checked) selectedSliderIds.add(id);
    else selectedSliderIds.delete(id);
    const items = getFilteredSliders();
    const pickAll = document.getElementById('slider-pick-all');
    if (pickAll) pickAll.checked = items.length > 0 && items.every((s) => selectedSliderIds.has(s.id));
    updateSliderBulkButtons();
  });

  for (const id of ['pill-edit-name', 'pill-edit-cat', 'pill-edit-group', 'pill-edit-snippet', 'pill-edit-desc', 'pill-edit-visible']) {
    document.getElementById(id)?.addEventListener('input', markPillDirty);
    document.getElementById(id)?.addEventListener('change', markPillDirty);
  }
  for (const id of ['pill-edit-name', 'pill-edit-group', 'pill-edit-snippet', 'pill-edit-desc']) {
    document.getElementById(id)?.addEventListener('input', updatePillLivePreview);
    document.getElementById(id)?.addEventListener('change', updatePillLivePreview);
  }
  for (const [elId, fieldKey] of [
    ['pill-edit-name', 'label'],
    ['pill-edit-snippet', 'text'],
    ['pill-edit-desc', 'tip'],
  ]) {
    document.getElementById(elId)?.addEventListener('input', () => {
      pillTouchedFields.add(fieldKey);
      pillAiFields.delete(fieldKey);
    });
  }
  for (const id of ['sl-edit-name', 'sl-edit-cat', 'sl-edit-tip', 'sl-edit-lock', 'sl-edit-uc', 'sl-edit-visible']) {
    document.getElementById(id)?.addEventListener('input', markSliderDirty);
    document.getElementById(id)?.addEventListener('change', markSliderDirty);
  }
  for (const id of ['sl-edit-name', 'sl-edit-lock']) {
    document.getElementById(id)?.addEventListener('input', () => updateSliderLivePreview());
  }
  document.getElementById('sl-prev-range')?.addEventListener('input', () => updateSliderLivePreview());
  document.getElementById('sl-steps-container')?.addEventListener('input', (e) => {
    const k = e.target?.dataset?.stepKey;
    if (k !== undefined) {
      const val = (e.target.value || '').trim();
      if (val) sliderStepDrafts[k] = val;
      else delete sliderStepDrafts[k];
      markSliderDirty();
      updateSliderLivePreview();
    }
  });

  for (const id of ['sl-edit-min', 'sl-edit-max', 'sl-edit-step', 'sl-edit-default']) {
    document.getElementById(id)?.addEventListener('input', () => {
      markSliderDirty();
      renderSliderStepsEditor();
    });
  }
  for (const id of ['sl-edit-lock', 'sl-edit-uc']) {
    document.getElementById(id)?.addEventListener('input', updateDriftBadge);
  }

  for (const id of ['exp-inc-pills', 'exp-inc-sliders', 'exp-inc-hidden']) {
    document.getElementById(id)?.addEventListener('change', refreshExportPreview);
  }
  document.getElementById('imp-json-input')?.addEventListener('input', parseImportTextarea);

  window.addEventListener('pagehide', () => flushStudioDrafts({ keepalive: true }));
  window.addEventListener('pageshow', (ev) => {
    if (ev.persisted) {
      pillCreateInFlight = false;
      sliderCreateInFlight = false;
    }
  });
  document.addEventListener('visibilitychange', () => {
    // Page stays alive on tab switch: flush normally so response binds new ids
    if (document.visibilityState === 'hidden') flushStudioDrafts();
  });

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

  const hashParts = (location.hash || '').replace(/^#/, '').split('/');
  const initSub = hashParts[0] === 'studio' && ['pills', 'sliders', 'export'].includes(hashParts[1]) ? hashParts[1] : 'pills';
  switchStudioSubtab(initSub);
}

function readImportFile(file) {
  if (!file) return;
  if (!/\.json$/i.test(file.name || '') && file.type && file.type !== 'application/json') {
    showToast('Select a .json pack file to import', 'warn', 2600);
    return;
  }
  if (file.size > 2 * 1024 * 1024) {
    showToast('Pack file is too large (max 2 MB)', 'warn', 2800);
    return;
  }
  const reader = new FileReader();
  reader.onload = () => {
    const inp = document.getElementById('imp-json-input');
    if (inp) inp.value = String(reader.result || '');
    parseImportTextarea();
  };
  reader.readAsText(file, 'utf-8');
}
