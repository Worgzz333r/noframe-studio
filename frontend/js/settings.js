/**
 * NoFrame Studio — Settings sidebar navigation, Models & Setup manager, and live system status.
 */
import { apiFetch } from './api.js';
import { closeAllDropdowns, esc, showToast, showConfirmModal } from './dom.js';
import { state, setState, getLlmDisplayName } from './state.js';

let currentConfig = null;
let trayIpcAvailable = false;
let browseInFlight = false;
let selectedVramProfile = '8gb';
let activeSection = 'services'; // services | models | storage | paths
let preflightOpen = true;
let preflightInFlight = null;
let inventoryInFlight = null;
let lastInventory = null;
let customDownloadSlot = 'llm_model';
let dlPollTimer = null;
let initialHydrated = false;
const expandedCatalogSlots = new Set();
const downloadsMap = new Map();
const pendingRestartServices = { comfy: false, llm: false };

const SETTINGS_SECTIONS = ['services', 'models', 'storage', 'paths'];

const RETENTION_LABELS = {
  0: 'Unlimited',
  50: 'Keep last 50',
  100: 'Keep last 100',
  250: 'Keep last 250',
};

const FORMAT_LABELS = {
  png: 'PNG (Lossless)',
  webp: 'WebP (95%)',
};

const VRAM_PROFILE_META = {
  '8gb': {
    label: '8 GB · Low VRAM',
    hint: '--cache-none --disable-cuda-malloc --disable-async-offload --reserve-vram 2.5 · LLM -ngl 6',
  },
  '12gb': {
    label: '12 GB · Balanced',
    hint: '--reserve-vram 1.5 · LLM -ngl 16',
  },
  '16gb+': {
    label: '16+ GB · Full Speed',
    hint: 'No VRAM cap flags · LLM -ngl 99',
  },
  custom: {
    label: 'Custom',
    hint: 'Uses Extra ComfyUI Args only · LLM -ngl 6',
  },
};

const CUSTOM_DL_SLOT_LABELS = {
  llm_model: 'LLM Prompt Enhancer (.gguf)',
  llm_mmproj: 'Vision Projector MMProj (.gguf)',
  unet: 'Diffusion UNET',
  clip: 'Text / Vision Encoder',
  vae: 'VAE',
  upscaler: 'Upscaler',
};

const LAUNCH_AFFECTING_KEYS = [
  'comfy_dir',
  'comfy_python',
  'vram_profile',
  'comfy_extra_args',
  'llm_dir',
  'llm_model',
  'llm_mmproj',
];

function extractPortLabel(urlStr, fallbackPort) {
  try {
    const u = new URL(urlStr);
    return `:${u.port || (u.protocol === 'https:' ? '443' : '80')}`;
  } catch {
    return `:${fallbackPort}`;
  }
}

function formatBytesShort(bytes) {
  const b = Number(bytes || 0);
  if (b >= 1024 ** 3) return `${(b / 1024 ** 3).toFixed(2)} GB`;
  if (b >= 1024 ** 2) return `${(b / 1024 ** 2).toFixed(1)} MB`;
  if (b >= 1024) return `${Math.round(b / 1024)} KB`;
  return `${b} B`;
}

function formatEta(sec) {
  if (sec == null || !Number.isFinite(sec) || sec < 0) return '—';
  if (sec < 60) return `${Math.round(sec)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  if (m < 60) return `${m}m ${s}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

function setDotColor(el, online) {
  if (!el) return;
  el.classList.remove('bg-emerald-500', 'bg-rose-500', 'bg-amber-400', 'bg-[var(--fs-line-3)]');
  if (online === true) el.classList.add('bg-emerald-500');
  else if (online === false) el.classList.add('bg-rose-500');
  else el.classList.add('bg-[var(--fs-line-3)]');
}

function setNavDotState(id, statusClass) {
  const el = document.getElementById(id);
  if (!el) return;
  el.classList.remove('is-ok', 'is-warn', 'is-missing');
  if (statusClass) el.classList.add(statusClass);
}

/* Busy (amber) header dots: services light up yellow while they are actually working */
const COMFY_BUSY_PHASES = new Set([
  'Queued in ComfyUI',
  'Submitting to ComfyUI',
  'Resuming in ComfyUI',
  'Waiting for ComfyUI',
  'Loading model',
  'Encoding prompt & refs',
  'Decoding latent',
  'Upscaling',
  'Saving result',
  'Stopping…',
]);

function isComfyBusy() {
  const q = state.queue;
  if (!q?.running || !q?.current_job) return false;
  const phase = q.phase || '';
  return COMFY_BUSY_PHASES.has(phase) || /^Sampling\b/.test(phase) || /^Node /.test(phase);
}

function isLlmBusy() {
  if (state.editStatus === 'enhancing' || state.studioLlmBusy) return true;
  const q = state.queue;
  return Boolean(q?.running && q?.current_job && q.phase === 'Enhancing prompt');
}

export function renderHeaderBusyDots() {
  const applyDot = (id, busy, online) => {
    const el = document.getElementById(id);
    if (!el) return;
    if (busy) {
      el.classList.remove('bg-emerald-500', 'bg-rose-500', 'bg-[var(--fs-line-3)]');
      el.classList.add('bg-amber-400');
    } else {
      setDotColor(el, online);
    }
  };
  applyDot('hdr-comfy-dot', isComfyBusy(), state.system?.comfy_online);
  applyDot('hdr-llm-dot', isLlmBusy(), state.system?.llm_online);
}

function updateServiceToggleBtn(btnId, online) {
  const btn = document.getElementById(btnId);
  if (!btn) return;
  btn.dataset.online = online ? '1' : '0';
  btn.disabled = !trayIpcAvailable;
  btn.title = trayIpcAvailable
    ? online
      ? 'Stop service via system tray'
      : 'Start service via system tray'
    : 'Requires system tray (start_studio.bat / fs_tray.py)';
  if (online) {
    btn.classList.remove('btn-primary');
    btn.classList.add('btn-danger');
    btn.innerHTML = `<svg class="w-3 h-3 shrink-0" viewBox="0 0 24 24" fill="currentColor"><rect x="5" y="5" width="14" height="14" rx="2.5"/></svg><span>Stop</span>`;
  } else {
    btn.classList.remove('btn-danger');
    btn.classList.add('btn-primary');
    btn.innerHTML = `<svg class="w-3 h-3 shrink-0" viewBox="0 0 24 24" fill="currentColor"><polygon points="6,4 20,12 6,20"/></svg><span>Start</span>`;
  }
}

export function getActiveSettingsSection() {
  return activeSection;
}

export function switchSettingsSection(secKey, { updateHash = true } = {}) {
  const target = SETTINGS_SECTIONS.includes(secKey) ? secKey : 'services';
  activeSection = target;
  for (const key of SETTINGS_SECTIONS) {
    const navBtn = document.getElementById(`set-nav-${key}`);
    const panel = document.getElementById(`set-sec-${key}`);
    navBtn?.classList.toggle('active', key === target);
    panel?.classList.toggle('active', key === target);
  }
  if (updateHash && state.activeTab === 'settings') {
    const nextHash = target === 'services' ? '#settings' : `#settings/${target}`;
    if (location.hash !== nextHash) {
      try {
        history.replaceState(null, '', nextHash);
      } catch (_) {}
    }
  }
  if (target === 'models' && !lastInventory) {
    loadModelsInventory();
  }
}

function syncUnsavedBar(dirty) {
  const bar = document.getElementById('set-unsaved-bar');
  if (bar) bar.classList.toggle('hidden', !dirty);
}

function renderRestartBanner() {
  const bar = document.getElementById('set-models-restart-bar');
  const txt = document.getElementById('set-models-restart-text');
  const btnComfy = document.getElementById('btn-models-restart-comfy');
  const btnLlm = document.getElementById('btn-models-restart-llm');
  if (!bar) return;

  const needComfy = pendingRestartServices.comfy && Boolean(state.system?.comfy_online);
  const needLlm = pendingRestartServices.llm && Boolean(state.system?.llm_online);
  if (!needComfy && !needLlm) {
    bar.classList.add('hidden');
    return;
  }
  if (btnComfy) btnComfy.classList.toggle('hidden', !needComfy);
  if (btnLlm) btnLlm.classList.toggle('hidden', !needLlm);
  if (txt) {
    if (needComfy && needLlm) {
      txt.textContent = 'ComfyUI and LLM models changed — restart both running services to load them.';
    } else if (needComfy) {
      txt.textContent = 'ComfyUI model selection changed — restart ComfyUI to apply.';
    } else {
      txt.textContent = 'LLM Sidecar model selection changed — restart LLM Sidecar to apply.';
    }
  }
  bar.classList.remove('hidden');
}

export function renderSystemStats(stats) {
  if (!stats) return;

  if (stats.tray_ipc_available !== undefined) {
    trayIpcAvailable = Boolean(stats.tray_ipc_available);
  }

  const comfyPort = extractPortLabel(stats.comfy_url || currentConfig?.comfy_url, '8188');
  const llmPort = extractPortLabel(stats.llm_url || currentConfig?.llm_url, '8081');
  const prevComfyOnline = state.system?.comfy_online;

  if (state.system) {
    setState({
      system: {
        ...state.system,
        comfy_online: stats.comfy_online ?? state.system.comfy_online,
        llm_online: stats.llm_online ?? state.system.llm_online,
        llm_model: stats.llm_model !== undefined ? (stats.llm_model || '') : state.system.llm_model,
        comfy_unet: stats.comfy_unet !== undefined ? (stats.comfy_unet || '') : state.system.comfy_unet,
        gpu_name: stats.gpu_name ?? state.system.gpu_name,
        vram_used_gb: stats.vram_used_gb !== undefined ? stats.vram_used_gb : state.system.vram_used_gb,
        vram_total_gb: stats.vram_total_gb !== undefined ? stats.vram_total_gb : state.system.vram_total_gb,
      },
    });
  }
  const llmName = getLlmDisplayName();
  const activeUnet = (stats.comfy_unet || currentConfig?.comfy_unet || 'qwen-image-2.1-UC-Q6_K-int8.safetensors').trim();

  // Header status pills & subtitle
  const hdrModelSub = document.getElementById('hdr-model-subtitle');
  if (hdrModelSub) hdrModelSub.textContent = activeUnet;

  setDotColor(document.getElementById('hdr-comfy-dot'), stats.comfy_online);
  setDotColor(document.getElementById('hdr-llm-dot'), stats.llm_online);
  const hdrComfyLbl = document.getElementById('hdr-comfy-label');
  const hdrLlmLbl = document.getElementById('hdr-llm-label');
  if (hdrComfyLbl) hdrComfyLbl.textContent = `ComfyUI ${comfyPort}`;
  if (hdrLlmLbl) hdrLlmLbl.textContent = `${llmName} ${llmPort}`;

  // Sync active LLM model name across overlays, Studio buttons, and Settings row
  const fpLbl = document.getElementById('final-prompt-loader-label');
  if (fpLbl) fpLbl.textContent = `Enhancing prompt with ${llmName}…`;
  const pillCompLbl = document.getElementById('btn-pill-complete-label');
  if (pillCompLbl) pillCompLbl.textContent = `Complete with ${llmName}`;
  const slCompLbl = document.getElementById('btn-slider-complete-label');
  if (slCompLbl) slCompLbl.textContent = `Complete with ${llmName}`;
  const svcComfyDesc = document.getElementById('svc-comfy-model-desc');
  if (svcComfyDesc) svcComfyDesc.textContent = activeUnet;
  const svcDesc = document.getElementById('svc-llm-model-desc');
  if (svcDesc) svcDesc.textContent = `${llmName} · Prompt Enhancer`;

  // Services sidebar dot
  if (stats.comfy_online && stats.llm_online) setNavDotState('set-nav-dot-services', 'is-ok');
  else if (stats.comfy_online) setNavDotState('set-nav-dot-services', 'is-warn');
  else if (stats.comfy_online === false) setNavDotState('set-nav-dot-services', 'is-missing');

  const hdrVramText = document.getElementById('hdr-vram-text');
  const hdrVramPill = document.getElementById('hdr-vram-pill');
  const hdrVramDot = document.getElementById('hdr-vram-dot');
  const setGpuName = document.getElementById('set-gpu-name');
  const setVramLabel = document.getElementById('set-vram-label');
  const setVramBar = document.getElementById('set-vram-bar');

  if (setGpuName && stats.gpu_name) {
    setGpuName.textContent = stats.gpu_name;
  }

  if (stats.vram_used_gb != null && stats.vram_total_gb != null) {
    const used = Number(stats.vram_used_gb).toFixed(1);
    const total = Number(stats.vram_total_gb).toFixed(1);
    const pct = Math.min(100, Math.max(0, Number(stats.vram_pct || 0)));
    if (hdrVramText) hdrVramText.textContent = `${used} / ${total} GB VRAM`;
    if (hdrVramPill) hdrVramPill.title = `${stats.gpu_name || 'GPU'}: ${used} / ${total} GB (${pct}%)`;
    if (setVramLabel) setVramLabel.textContent = `${used} / ${total} GB VRAM (${pct}%)`;
    if (setVramBar) setVramBar.style.width = `${pct}%`;
    if (hdrVramDot) {
      hdrVramDot.classList.remove('bg-emerald-500', 'bg-amber-400', 'bg-rose-500');
      hdrVramDot.classList.add(pct >= 90 ? 'bg-rose-500' : pct >= 75 ? 'bg-amber-400' : 'bg-emerald-500');
    }
  } else {
    if (hdrVramText) hdrVramText.textContent = '— VRAM';
    if (setVramLabel) setVramLabel.textContent = 'VRAM unavailable';
    if (setVramBar) setVramBar.style.width = '0%';
  }

  // Settings tab service rows
  setDotColor(document.getElementById('svc-comfy-dot'), stats.comfy_online);
  setDotColor(document.getElementById('svc-llm-dot'), stats.llm_online);

  const comfySt = document.getElementById('svc-comfy-status');
  if (comfySt) {
    comfySt.textContent = stats.comfy_online ? `Online ${comfyPort}` : 'Offline';
    comfySt.className = stats.comfy_online
      ? 'text-[10.5px] font-mono text-emerald-400'
      : 'text-[10.5px] font-mono text-rose-400';
  }
  const llmSt = document.getElementById('svc-llm-status');
  if (llmSt) {
    llmSt.textContent = stats.llm_online ? `Online ${llmPort}` : 'Offline';
    llmSt.className = stats.llm_online
      ? 'text-[10.5px] font-mono text-emerald-400'
      : 'text-[10.5px] font-mono text-rose-400';
  }

  updateServiceToggleBtn('btn-svc-comfy-toggle', Boolean(stats.comfy_online));
  updateServiceToggleBtn('btn-svc-llm-toggle', Boolean(stats.llm_online));
  document.querySelectorAll('[data-action="svc-action"]').forEach((btn) => {
    btn.disabled = !trayIpcAvailable;
    if (!trayIpcAvailable) {
      btn.title = 'Requires system tray (start_studio.bat / fs_tray.py)';
    }
  });

  if (stats.history_dir !== undefined) {
    const stor = document.getElementById('set-storage-path');
    if (stor) {
      stor.textContent = `${stats.history_dir} · ${stats.history_size_mb ?? 0} MB · ${stats.history_count ?? 0} renders`;
    }
  }

  renderHeaderBusyDots();
  renderRestartBanner();
  if (prevComfyOnline !== true && stats.comfy_online === true && state.activeTab === 'settings') {
    loadPreflight({ autoExpandOnIssue: false });
  }
}

function setDropdownSelected(menuId, valAttr, labelElId, labelText) {
  const menu = document.getElementById(menuId);
  if (menu) {
    menu.querySelectorAll('.select-opt').forEach((opt) => {
      opt.classList.toggle('selected', String(opt.dataset.value) === String(valAttr));
    });
  }
  const lbl = document.getElementById(labelElId);
  if (lbl) lbl.textContent = labelText;
}

function updateVramProfileUI(profile) {
  const key = VRAM_PROFILE_META[profile] ? profile : '8gb';
  selectedVramProfile = key;
  const meta = VRAM_PROFILE_META[key];
  setDropdownSelected('select-set-vram-profile', key, 'set-vram-profile-val', meta.label);
  const hint = document.getElementById('set-vram-profile-hint');
  if (hint) hint.textContent = meta.hint;
}

function applyConfigToForm(cfg) {
  if (!cfg) return;
  currentConfig = { ...cfg };

  const setVal = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.value = val ?? '';
  };
  setVal('cfg-comfy-dir', cfg.comfy_dir);
  setVal('cfg-comfy-url', cfg.comfy_url);
  setVal('cfg-llm-dir', cfg.llm_dir);
  setVal('cfg-llm-url', cfg.llm_url);
  setVal('cfg-output-dir', cfg.output_dir);
  setVal('cfg-comfy-python', cfg.comfy_python || '');
  setVal('cfg-comfy-extra-args', cfg.comfy_extra_args || '');

  const autoComfy = document.getElementById('cfg-auto-comfy');
  if (autoComfy) autoComfy.checked = Boolean(cfg.auto_start_comfy);
  const autoLlm = document.getElementById('cfg-auto-llm');
  if (autoLlm) autoLlm.checked = Boolean(cfg.auto_start_llm);

  const lim = Number(cfg.history_limit || 0);
  const limLabel = RETENTION_LABELS[lim] || `Keep last ${lim}`;
  setDropdownSelected('select-set-retention', lim, 'set-retention-val', limLabel);

  const fmt = (cfg.save_format || 'png').toLowerCase();
  setDropdownSelected('select-set-format', fmt, 'set-format-val', FORMAT_LABELS[fmt] || 'PNG (Lossless)');
  updateVramProfileUI(String(cfg.vram_profile || '8gb').toLowerCase());

  const hdrModelSub = document.getElementById('hdr-model-subtitle');
  if (hdrModelSub && cfg.comfy_unet) hdrModelSub.textContent = cfg.comfy_unet;
  const svcComfyDesc = document.getElementById('svc-comfy-model-desc');
  if (svcComfyDesc && cfg.comfy_unet) svcComfyDesc.textContent = cfg.comfy_unet;

  setState({ settingsDirty: false });
  syncUnsavedBar(false);
}

function readConfigFromForm() {
  const getVal = (id) => (document.getElementById(id)?.value || '').trim();
  const autoComfy = document.getElementById('cfg-auto-comfy')?.checked ?? true;
  const autoLlm = document.getElementById('cfg-auto-llm')?.checked ?? true;
  return {
    comfy_dir: getVal('cfg-comfy-dir'),
    comfy_python: getVal('cfg-comfy-python'),
    comfy_url: getVal('cfg-comfy-url'),
    comfy_unet: currentConfig?.comfy_unet || 'qwen-image-2.1-UC-Q6_K-int8.safetensors',
    comfy_clip: currentConfig?.comfy_clip || 'qwen3vl_8b_w4a8.safetensors',
    comfy_vae: currentConfig?.comfy_vae || 'qwen_image_2.1_vae_bf16.safetensors',
    comfy_upscaler: currentConfig?.comfy_upscaler || '4x-UltraSharp.pth',
    llm_dir: getVal('cfg-llm-dir'),
    llm_url: getVal('cfg-llm-url'),
    llm_model: currentConfig?.llm_model || 'Qwen3-VL-4B-Q4_K_M.gguf',
    llm_mmproj: currentConfig?.llm_mmproj || 'mmproj-F16.gguf',
    vram_profile: selectedVramProfile || '8gb',
    comfy_extra_args: getVal('cfg-comfy-extra-args'),
    output_dir: getVal('cfg-output-dir'),
    auto_start_comfy: autoComfy,
    auto_start_llm: autoLlm,
    history_limit: currentConfig?.history_limit ?? 0,
    save_format: currentConfig?.save_format ?? 'png',
  };
}

function renderServiceErrorBox(elId, errMsg) {
  const el = document.getElementById(elId);
  if (!el) return;
  if (!errMsg) {
    el.classList.add('hidden');
    el.innerHTML = '';
    return;
  }
  el.innerHTML = `
    <span class="fs-svc-err-msg">${esc(errMsg)}</span>
    <button type="button" data-action="open-folder" data-target="logs" class="fs-svc-err-link">Open Logs</button>
  `;
  el.classList.remove('hidden');
}

function setPreflightListOpen(isOpen) {
  const listEl = document.getElementById('set-preflight-list');
  const toggleBtn = document.getElementById('btn-preflight-toggle');
  if (listEl) listEl.classList.toggle('hidden', !isOpen);
  if (toggleBtn) toggleBtn.classList.toggle('is-open', isOpen);
}

function renderPreflight(data, { autoExpandOnIssue = true } = {}) {
  if (!data) return;
  const svcErrs = data.service_errors || {};
  renderServiceErrorBox('svc-comfy-err', svcErrs.comfy || '');
  renderServiceErrorBox('svc-llm-err', svcErrs.llm || '');

  const summary = data.summary || {};
  const missingReq = Number(summary.missing_required || 0);
  const warnings = Number(summary.warnings || 0);
  const okCount = Number(summary.ok_count || 0);
  const reqTotal = Number(summary.required_total || 0);
  const hasSvcErr = Boolean(svcErrs.comfy || svcErrs.llm);

  const dotEl = document.getElementById('set-preflight-dot');
  const sumEl = document.getElementById('set-preflight-summary');
  const listEl = document.getElementById('set-preflight-list');

  let stateClass = 'is-ok';
  let sumText = `Ready · ${okCount}/${reqTotal}`;
  if (missingReq > 0 || hasSvcErr) {
    stateClass = 'is-missing';
    const issueTotal = missingReq + (hasSvcErr ? 1 : 0);
    sumText = `${issueTotal} issue${issueTotal === 1 ? '' : 's'}`;
  } else if (warnings > 0) {
    stateClass = 'is-warn';
    sumText = `Ready · ${warnings} optional`;
  }

  setNavDotState('set-nav-dot-paths', stateClass);

  if (dotEl) {
    dotEl.classList.remove('is-ok', 'is-warn', 'is-missing');
    dotEl.classList.add(stateClass);
  }
  if (sumEl) {
    sumEl.classList.remove('is-ok', 'is-warn', 'is-missing');
    sumEl.classList.add(stateClass);
    sumEl.textContent = sumText;
  }

  if (listEl) {
    const badgeLabel = { ok: 'OK', missing: 'Missing', warn: 'Optional', skipped: 'Skipped' };
    const checks = Array.isArray(data.checks) ? data.checks : [];
    const renderRows = (arr) =>
      arr
        .map((c) => {
          const st = ['ok', 'missing', 'warn', 'skipped'].includes(c.status) ? c.status : 'skipped';
          return `
            <div class="fs-preflight-row">
              <div class="fs-preflight-row-main">
                <div class="fs-preflight-row-title">${esc(c.label)}</div>
                <div class="fs-preflight-row-detail">${esc(c.detail)}</div>
              </div>
              <span class="fs-preflight-badge is-${st}">${esc(badgeLabel[st] || st)}</span>
            </div>
          `;
        })
        .join('');
    const comfyChecks = checks.filter((c) => c.group !== 'llm');
    const llmChecks = checks.filter((c) => c.group === 'llm');
    let html = '';
    if (comfyChecks.length) {
      html += `<div class="fs-preflight-group">ComfyUI</div>${renderRows(comfyChecks)}`;
    }
    if (llmChecks.length) {
      html += `<div class="fs-preflight-group">LLM Sidecar (Optional)</div>${renderRows(llmChecks)}`;
    }
    listEl.innerHTML = html;
  }

  if (autoExpandOnIssue && (missingReq > 0 || hasSvcErr)) {
    preflightOpen = true;
  }
  setPreflightListOpen(Boolean(preflightOpen));
}

export async function loadPreflight({ autoExpandOnIssue = true } = {}) {
  if (preflightInFlight) return preflightInFlight;
  preflightInFlight = (async () => {
    try {
      const data = await apiFetch('/api/system/preflight');
      renderPreflight(data, { autoExpandOnIssue });
      return data;
    } catch (err) {
      console.error('[settings preflight]', err);
      return null;
    } finally {
      preflightInFlight = null;
    }
  })();
  return preflightInFlight;
}

/* ---------------- Models & Setup Manager ---------------- */

function updateModelsNavBadge() {
  const badge = document.getElementById('set-nav-badge-models');
  if (!badge) return;
  const activeDls = Array.from(downloadsMap.values()).filter((d) => d.status === 'downloading' || d.status === 'queued');
  badge.classList.remove('is-ok', 'is-missing', 'is-dl');
  if (activeDls.length > 0) {
    const first = activeDls[0];
    const pctTxt = Number.isFinite(first.pct) && first.pct > 0 ? `${Math.round(first.pct)}%` : `${activeDls.length} ↓`;
    badge.textContent = pctTxt;
    badge.classList.add('is-dl');
    return;
  }
  const sum = lastInventory?.summary;
  if (!sum) {
    badge.textContent = '—';
    return;
  }
  if (sum.all_comfy_ready) {
    badge.textContent = `${sum.comfy_ready}/${sum.comfy_total}`;
    badge.classList.add('is-ok');
  } else {
    badge.textContent = `${sum.comfy_ready}/${sum.comfy_total}`;
    badge.classList.add('is-missing');
  }
}

function upsertDownload(dl) {
  if (!dl || !dl.id) return false;
  const prev = downloadsMap.get(dl.id);
  if (prev) {
    const prevTs = Number(prev.updated_at || 0);
    const nextTs = Number(dl.updated_at || 0);
    if (nextTs && prevTs && nextTs < prevTs) {
      return false;
    }
    if (dl.status === 'queued' && ['downloading', 'paused', 'done', 'error'].includes(prev.status)) {
      return false;
    }
  }
  downloadsMap.set(dl.id, dl);
  return true;
}

function syncDownloadPolling() {
  const hasActive = Array.from(downloadsMap.values()).some(
    (d) => d.status === 'queued' || d.status === 'downloading',
  );
  if (hasActive && !dlPollTimer) {
    dlPollTimer = setInterval(async () => {
      try {
        const res = await apiFetch('/api/models/downloads');
        const list = Array.isArray(res?.downloads) ? res.downloads : [];
        for (const dl of list) {
          const cur = downloadsMap.get(dl.id);
          if (
            !cur ||
            cur.status !== dl.status ||
            cur.downloaded_bytes !== dl.downloaded_bytes ||
            cur.error !== dl.error
          ) {
            onModelDownloadEvent(dl);
          }
        }
      } catch (_) {}
      syncDownloadPolling();
    }, 1200);
  } else if (!hasActive && dlPollTimer) {
    clearInterval(dlPollTimer);
    dlPollTimer = null;
  }
}

function formatDownloadMeta(dl) {
  const pct = Math.max(0, Math.min(100, Number(dl.pct || 0)));
  const st = dl.status || 'queued';
  if (st === 'downloading') {
    return `${pct.toFixed(1)}% · ${dl.speed_mbps || 0} MB/s · ETA ${formatEta(dl.eta_s)}`;
  }
  if (st === 'queued') return 'Queued…';
  if (st === 'paused') return `Paused at ${pct.toFixed(1)}%`;
  if (st === 'done') return dl.activate ? 'Completed · Active' : 'Completed';
  if (st === 'error') return dl.error || 'Download failed';
  return '';
}

function renderDownloadsList() {
  const wrap = document.getElementById('set-downloads-wrap');
  const listEl = document.getElementById('set-downloads-list');
  if (!wrap || !listEl) return;

  const items = Array.from(downloadsMap.values());
  if (!items.length) {
    wrap.classList.add('hidden');
    listEl.innerHTML = '';
    updateModelsNavBadge();
    return;
  }

  wrap.classList.remove('hidden');
  listEl.innerHTML = items
    .map((dl) => {
      const pct = Math.max(0, Math.min(100, Number(dl.pct || 0)));
      const st = dl.status || 'queued';
      const fillClass =
        st === 'error' ? 'is-error' : st === 'paused' ? 'is-paused' : st === 'done' ? 'is-done' : '';
      const bytesTxt = dl.total_bytes
        ? `${formatBytesShort(dl.downloaded_bytes)} / ${formatBytesShort(dl.total_bytes)}`
        : formatBytesShort(dl.downloaded_bytes);
      const metaTxt = formatDownloadMeta(dl);

      const actionBtn =
        st === 'downloading' || st === 'queued'
          ? `<button type="button" data-action="model-download-pause" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pause</button>`
          : st === 'paused' || st === 'error'
            ? `<button type="button" data-action="model-download-resume" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-primary text-xs !h-7 !px-2.5">Resume</button>`
            : '';

      return `
        <div class="fs-dl-card" id="dl-card-${esc(dl.id)}">
          <div class="flex items-center justify-between gap-2">
            <div class="min-w-0">
              <div class="text-xs font-medium text-[var(--fs-text-hi)] truncate">${esc(dl.label || dl.filename)}</div>
              <div id="dl-meta-${esc(dl.id)}" class="text-[10.5px] font-mono ${st === 'error' ? 'text-rose-400' : 'text-[var(--fs-mut)]'} truncate">${esc(metaTxt)}</div>
            </div>
            <div class="flex items-center gap-2 shrink-0">
              <span id="dl-stats-${esc(dl.id)}" class="text-[10.5px] font-mono text-[var(--fs-mut)]">${esc(bytesTxt)}</span>
              ${actionBtn}
            </div>
          </div>
          <div class="fs-dl-bar">
            <div id="dl-fill-${esc(dl.id)}" class="fs-dl-fill ${fillClass}" style="width: ${pct}%;"></div>
          </div>
        </div>
      `;
    })
    .join('');

  updateModelsNavBadge();
}

function findDownloadForCatalogItem(catalogItem) {
  for (const dl of downloadsMap.values()) {
    if (dl.catalog_id && dl.catalog_id === catalogItem.id) {
      return dl;
    }
    if (dl.filename && dl.filename.toLowerCase() === catalogItem.filename.toLowerCase()) {
      return dl;
    }
  }
  return null;
}

function renderSlotCard(slot, catalogItems) {
  const statusCls = slot.active_exists ? 'is-ok' : slot.required ? 'is-missing' : 'is-opt';
  const statusTxt = slot.active_exists ? 'Ready' : slot.required ? 'Missing' : 'Optional';

  const files = Array.isArray(slot.files) ? slot.files : [];
  const menuId = `select-model-slot-${slot.id}`;
  const activeLabel = files.find((f) => f.active)?.name || slot.active || 'Select model…';
  const dropdownOptions = files.length
    ? files
        .map(
          (f) =>
            `<div class="select-opt ${f.active ? 'selected' : ''}" data-action="model-select-local" data-slot="${esc(slot.id)}" data-value="${esc(f.name)}">${esc(f.name)} <span class="text-[10px] text-[var(--fs-mut)] font-mono">(${f.size_gb} GB)</span></div>`,
        )
        .join('')
    : `<div class="px-3 py-2 text-[11px] text-[var(--fs-mut)]">No files found in ${esc(slot.primary_dir)}</div>`;

  const hasDownloadInSlot = catalogItems.some((c) => {
    const dl = findDownloadForCatalogItem(c);
    return dl && (dl.status === 'downloading' || dl.status === 'queued');
  });
  const showCatalog = !slot.active_exists || expandedCatalogSlots.has(slot.id) || hasDownloadInSlot;

  const catalogRowsHtml = catalogItems
    .map((item) => {
      const dl = findDownloadForCatalogItem(item);
      let actionHtml = '';
      if (dl && (dl.status === 'downloading' || dl.status === 'queued')) {
        const pct = Math.round(Number(dl.pct || 0));
        actionHtml = `
          <span id="cat-dl-pct-${esc(item.id)}" class="text-[10.5px] font-mono text-[var(--fs-acc)]">${dl.status === 'queued' ? 'Queued' : `${pct}%`}</span>
          <button type="button" data-action="model-download-pause" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pause</button>
        `;
      } else if (item.active) {
        actionHtml = `<span class="fs-model-active-pill">Active ✓</span>`;
      } else if (item.installed) {
        actionHtml = `<button type="button" data-action="model-select-local" data-slot="${esc(item.slot)}" data-value="${esc(item.local_name)}" class="btn btn-sm btn-secondary text-xs !h-7 !px-3">Use</button>`;
      } else if (item.partial_bytes > 0 || (dl && dl.status === 'paused')) {
        const totalEst = Number(item.size_gb || 0) * 1024 ** 3;
        const partBytes = Math.max(Number(item.partial_bytes || 0), Number(dl?.downloaded_bytes || 0));
        const pctStr = totalEst > 0 ? ` (${Math.min(99, Math.round((partBytes / totalEst) * 100))}%)` : '';
        actionHtml = `<button type="button" data-action="model-download" data-catalog-id="${esc(item.id)}" class="btn btn-sm btn-primary text-xs !h-7 !px-3">Resume${esc(pctStr)}</button>`;
      } else {
        actionHtml = `<button type="button" data-action="model-download" data-catalog-id="${esc(item.id)}" class="btn btn-sm btn-primary text-xs !h-7 !px-3">Download</button>`;
      }

      let inlineProgressHtml = '';
      if (dl && ['queued', 'downloading', 'paused', 'error'].includes(dl.status)) {
        const pct = Math.max(0, Math.min(100, Number(dl.pct || 0)));
        const fillClass = dl.status === 'error' ? 'is-error' : dl.status === 'paused' ? 'is-paused' : '';
        const bytesTxt = dl.total_bytes
          ? `${formatBytesShort(dl.downloaded_bytes)} / ${formatBytesShort(dl.total_bytes)}`
          : formatBytesShort(dl.downloaded_bytes);
        inlineProgressHtml = `
          <div class="fs-cat-dl-progress">
            <div class="flex items-center justify-between gap-2 text-[10.5px] font-mono">
              <span id="cat-dl-meta-${esc(item.id)}" class="${dl.status === 'error' ? 'text-rose-400' : 'text-[var(--fs-mut)]'} truncate">${esc(formatDownloadMeta(dl))}</span>
              <span id="cat-dl-stats-${esc(item.id)}" class="text-[var(--fs-mut)] shrink-0">${esc(bytesTxt)}</span>
            </div>
            <div class="fs-dl-bar">
              <div id="cat-dl-fill-${esc(item.id)}" class="fs-dl-fill ${fillClass}" style="width: ${pct}%;"></div>
            </div>
          </div>
        `;
      }

      return `
        <div class="fs-model-cat-row">
          <div class="fs-model-cat-main">
            <div class="fs-model-cat-meta">
              <div class="fs-model-cat-top">
                <span class="text-xs font-medium text-[var(--fs-text-hi)]">${esc(item.name)}</span>
                <span class="fs-model-badge">${esc(item.badge)}</span>
                <span class="text-[10.5px] font-mono text-[var(--fs-mut)]">${esc(item.size_gb)} GB</span>
              </div>
              <div class="text-[11px] text-[var(--fs-mut)] mt-0.5">${esc(item.description)}</div>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <a href="${esc(item.page_url)}" target="_blank" rel="noopener noreferrer" class="fs-model-hf-link" title="Open HuggingFace page">HF ↗</a>
              ${actionHtml}
            </div>
          </div>
          ${inlineProgressHtml}
        </div>
      `;
    })
    .join('');

  const toggleHtml = catalogItems.length
    ? `
      <button type="button" data-action="model-toggle-catalog" data-slot="${esc(slot.id)}" class="fs-model-cat-toggle">
        <span>${showCatalog ? 'Hide HuggingFace options' : `Available downloads & variants (${catalogItems.length})`}</span>
      </button>
    `
    : '';

  return `
    <div class="fs-model-slot" data-slot-card="${esc(slot.id)}">
      <div class="fs-model-slot-head">
        <div class="fs-model-slot-title">
          <span class="fs-model-status ${statusCls}">${esc(statusTxt)}</span>
          <span class="text-xs font-semibold text-[var(--fs-text-hi)]">${esc(slot.label)}</span>
          <span class="text-[10.5px] font-mono text-[var(--fs-mut)] truncate">${esc(slot.primary_dir)}</span>
        </div>
        <button type="button" data-action="open-folder" data-target="${esc(slot.open_target)}" class="btn btn-sm btn-secondary fs-model-dir-btn" title="Open model folder">
          <svg class="w-3.5 h-3.5 text-[var(--fs-mut)]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>
          <span>Folder</span>
        </button>
      </div>
      ${slot.hint ? `<p class="text-[11px] text-[var(--fs-mut)] m-0 leading-relaxed">${esc(slot.hint)}</p>` : ''}

      <div class="custom-select">
        <button type="button" class="select-btn text-xs !py-2" data-action="toggle-dropdown" data-menu="${esc(menuId)}">
          <span class="truncate font-mono ${slot.active_exists ? 'text-[var(--fs-text-hi)]' : 'text-amber-300'}">${esc(activeLabel)}${slot.active_exists ? '' : ' (not found on disk)'}</span>
          <svg class="w-3.5 h-3.5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m6 9 6 6 6-6"/></svg>
        </button>
        <div class="select-menu" id="${esc(menuId)}">
          ${dropdownOptions}
        </div>
      </div>

      ${toggleHtml}
      ${catalogItems.length ? `<div class="fs-model-catalog ${showCatalog ? '' : 'hidden'}">${catalogRowsHtml}</div>` : ''}
    </div>
  `;
}

function renderModelsTab(inv) {
  if (!inv) return;
  lastInventory = inv;

  for (const dl of inv.downloads || []) {
    upsertDownload(dl);
  }

  const sum = inv.summary || {};
  const pill = document.getElementById('set-models-summary-pill');
  if (pill) {
    pill.classList.remove('is-ok', 'is-warn', 'is-missing');
    if (sum.all_comfy_ready) {
      pill.classList.add('is-ok');
      pill.textContent = `ComfyUI ${sum.comfy_ready}/${sum.comfy_total} · LLM ${sum.llm_ready}/${sum.llm_total}`;
    } else {
      pill.classList.add('is-missing');
      pill.textContent = `ComfyUI ${sum.comfy_ready}/${sum.comfy_total} · Missing required`;
    }
  }

  const llmExeEl = document.getElementById('set-models-llm-exe');
  if (llmExeEl) {
    llmExeEl.textContent = sum.llm_exe_ok ? 'llama-server.exe OK' : 'llama-server.exe not found (optional)';
    llmExeEl.className = sum.llm_exe_ok
      ? 'text-[10.5px] font-mono text-emerald-400'
      : 'text-[10.5px] font-mono text-amber-300';
  }

  const slots = inv.slots || {};
  const catalog = Array.isArray(inv.catalog) ? inv.catalog : [];
  const comfyBox = document.getElementById('set-models-comfy');
  if (comfyBox) {
    comfyBox.innerHTML = ['unet', 'clip', 'vae', 'upscaler']
      .filter((sid) => slots[sid])
      .map((sid) => renderSlotCard(slots[sid], catalog.filter((c) => c.slot === sid)))
      .join('');
  }

  const llmBox = document.getElementById('set-models-llm');
  if (llmBox) {
    llmBox.innerHTML = ['llm_model', 'llm_mmproj']
      .filter((sid) => slots[sid])
      .map((sid) => renderSlotCard(slots[sid], catalog.filter((c) => c.slot === sid)))
      .join('');
  }

  renderDownloadsList();
  renderRestartBanner();
  syncDownloadPolling();
}

export async function loadModelsInventory() {
  if (inventoryInFlight) return inventoryInFlight;
  inventoryInFlight = (async () => {
    try {
      const inv = await apiFetch('/api/models/inventory');
      renderModelsTab(inv);
      return inv;
    } catch (err) {
      console.error('[models inventory]', err);
      return null;
    } finally {
      inventoryInFlight = null;
    }
  })();
  return inventoryInFlight;
}

export function onModelDownloadEvent(ev) {
  if (!ev || !ev.id) return;
  const prev = downloadsMap.get(ev.id);
  if (!upsertDownload(ev)) return;

  const card = document.getElementById(`dl-card-${ev.id}`);
  if (card && prev && prev.status === ev.status && ev.status === 'downloading') {
    const pct = Math.max(0, Math.min(100, Number(ev.pct || 0)));
    const bytesTxt = ev.total_bytes
      ? `${formatBytesShort(ev.downloaded_bytes)} / ${formatBytesShort(ev.total_bytes)}`
      : formatBytesShort(ev.downloaded_bytes);
    const metaTxt = formatDownloadMeta(ev);

    const fill = document.getElementById(`dl-fill-${ev.id}`);
    const meta = document.getElementById(`dl-meta-${ev.id}`);
    const stats = document.getElementById(`dl-stats-${ev.id}`);
    if (fill) fill.style.width = `${pct}%`;
    if (meta) meta.textContent = metaTxt;
    if (stats) stats.textContent = bytesTxt;

    if (ev.catalog_id) {
      const catFill = document.getElementById(`cat-dl-fill-${ev.catalog_id}`);
      const catMeta = document.getElementById(`cat-dl-meta-${ev.catalog_id}`);
      const catStats = document.getElementById(`cat-dl-stats-${ev.catalog_id}`);
      const catPct = document.getElementById(`cat-dl-pct-${ev.catalog_id}`);
      if (catFill) catFill.style.width = `${pct}%`;
      if (catMeta) catMeta.textContent = metaTxt;
      if (catStats) catStats.textContent = bytesTxt;
      if (catPct) catPct.textContent = `${Math.round(pct)}%`;
    }

    updateModelsNavBadge();
    syncDownloadPolling();
    return;
  }

  renderDownloadsList();
  syncDownloadPolling();

  if (ev.status === 'done') {
    showToast(`${ev.filename} downloaded${ev.activate ? ' & activated' : ''}`, 'ok', 3200);
    if (ev.activate) {
      const grp = ['llm_model', 'llm_mmproj'].includes(ev.slot) ? 'llm' : 'comfy';
      if (grp === 'comfy' && state.system?.comfy_online) pendingRestartServices.comfy = true;
      if (grp === 'llm' && state.system?.llm_online) pendingRestartServices.llm = true;
    }
    loadModelsInventory();
    loadPreflight({ autoExpandOnIssue: false });
    apiFetch('/api/config').then((cfg) => {
      if (cfg) currentConfig = { ...cfg };
      refreshSystemStatusOnly();
    }).catch(() => {});
  } else if (ev.status === 'error') {
    showToast(`Download failed: ${ev.error || ev.filename}`, 'err', 4500);
    loadModelsInventory();
  } else if (lastInventory) {
    renderModelsTab(lastInventory);
  }
}

async function refreshSystemStatusOnly() {
  try {
    const status = await apiFetch('/api/system/status');
    setState({ system: { ...state.system, ...status } });
    renderSystemStats(status);
  } catch (err) {
    console.error('[settings status refresh]', err);
  }
}

export async function loadSettingsData() {
  try {
    const [status, cfg] = await Promise.all([
      apiFetch('/api/system/status'),
      apiFetch('/api/config'),
    ]);
    setState({ system: { ...state.system, ...status } });
    renderSystemStats(status);
    if (!state.settingsDirty || !currentConfig) {
      applyConfigToForm(cfg);
    }
    loadPreflight({ autoExpandOnIssue: true });
    loadModelsInventory();
  } catch (err) {
    console.error('[settings load]', err);
  } finally {
    if (!initialHydrated) {
      initialHydrated = true;
      document.getElementById('page-settings')?.classList.remove('is-hydrating');
    }
  }
}

async function saveConfigPatch(patch, confirm = false) {
  const saveBtn = document.querySelector('[data-action="config-save"]');
  if (saveBtn) saveBtn.disabled = true;
  const prevCfg = currentConfig ? { ...currentConfig } : {};
  try {
    const res = await apiFetch('/api/config', {
      method: 'PUT',
      json: { ...patch, confirm },
    });
    if (res.requires_confirm) {
      const ok = await showConfirmModal({
        title: `Trim Library to last ${res.new_limit} records?`,
        message: `Lowering History Retention to ${res.new_limit} will permanently delete ${res.will_delete_count} older non-bookmarked record(s). Bookmarked records are never deleted.`,
        confirmLabel: `Delete ${res.will_delete_count} & Save`,
        kicker: 'History Retention',
        danger: true,
      });
      if (ok) {
        return saveConfigPatch(patch, true);
      }
      applyConfigToForm(currentConfig);
      return;
    }
    if (res.config) {
      if (!state.settingsDirty || 'comfy_dir' in patch || 'llm_dir' in patch || 'output_dir' in patch) {
        applyConfigToForm(res.config);
      } else {
        currentConfig = { ...res.config };
        const lim = Number(res.config.history_limit || 0);
        setDropdownSelected('select-set-retention', lim, 'set-retention-val', RETENTION_LABELS[lim] || `Keep last ${lim}`);
        const fmt = (res.config.save_format || 'png').toLowerCase();
        setDropdownSelected('select-set-format', fmt, 'set-format-val', FORMAT_LABELS[fmt] || 'PNG (Lossless)');
        updateVramProfileUI(String(res.config.vram_profile || '8gb').toLowerCase());
      }
    }
    const launchChanged = LAUNCH_AFFECTING_KEYS.some(
      (k) => k in patch && String(prevCfg[k] ?? '') !== String(res.config?.[k] ?? patch[k] ?? ''),
    );
    const anyOnline = Boolean(state.system?.comfy_online || state.system?.llm_online);
    if (launchChanged && anyOnline) {
      showToast('Configuration saved — restart ComfyUI / LLM to apply launch changes', 'info', 4200);
    } else {
      showToast('Configuration saved', 'ok', 2200);
    }
    refreshSystemStatusOnly();
    loadPreflight({ autoExpandOnIssue: false });
    loadModelsInventory();
  } catch (err) {
    applyConfigToForm(currentConfig);
    showToast(`Failed to save config: ${err.message}`, 'err', 4000);
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

export async function ensureLlmSidecarOrPrompt({
  actionLabel = 'enhance the prompt',
  confirmLabel = 'Start Sidecar',
  onStarting = null,
  forcePrompt = false,
} = {}) {
  if (!forcePrompt) {
    if (state.system?.llm_online === true) {
      return { ready: true };
    }
    if (state.system?.llm_online == null) {
      try {
        const st = await apiFetch('/api/system/status');
        renderSystemStats(st);
        if (st?.llm_online === true) {
          return { ready: true };
        }
      } catch (_) {}
    }
  }

  const confirmed = await showConfirmModal({
    kicker: 'LLM Sidecar Offline',
    title: 'Start LLM Sidecar?',
    message: `LLM Sidecar is currently stopped. Start it now to ${actionLabel}?`,
    confirmLabel,
    cancelLabel: 'Cancel',
    danger: false,
  });
  if (!confirmed) {
    return { ready: false, cancelled: true };
  }

  try {
    await apiFetch('/api/system/service/llm/start', { method: 'POST' });
  } catch (err) {
    if (err.status === 503) {
      showToast('Tray IPC unavailable — start LLM Sidecar manually via start_studio.bat / Settings', 'warn', 4500);
    } else {
      showToast(`Failed to start LLM Sidecar: ${err.message}`, 'err', 4000);
    }
    return { ready: false, error: err.message };
  }

  onStarting?.();

  const deadline = Date.now() + 60000;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 1200));
    try {
      const st = await apiFetch('/api/system/status');
      renderSystemStats(st);
      if (st?.llm_online) {
        showToast('LLM Sidecar is online', 'ok', 2000);
        return { ready: true, started: true };
      }
      if (st?.service_errors?.llm) {
        showToast(`LLM Sidecar failed to start: ${st.service_errors.llm}`, 'err', 5000);
        return { ready: false, error: st.service_errors.llm };
      }
    } catch (_) {}
  }

  showToast('LLM Sidecar did not come online within 60s — check Settings -> Paths & Diagnostics -> Open Logs', 'err', 5000);
  return { ready: false, error: 'timeout' };
}

async function handleServiceAction(svc, action) {
  try {
    await apiFetch(`/api/system/service/${encodeURIComponent(svc)}/${encodeURIComponent(action)}`, { method: 'POST' });
    if (action === 'restart' && (svc === 'comfy' || svc === 'llm')) {
      pendingRestartServices[svc] = false;
      renderRestartBanner();
    }
    const label = svc === 'comfy' ? 'ComfyUI' : 'LLM Sidecar';
    showToast(`${label}: ${action} requested via tray`, 'ok', 2500);
    setTimeout(() => {
      refreshSystemStatusOnly();
      loadPreflight({ autoExpandOnIssue: false });
    }, 1500);
  } catch (err) {
    if (err.status === 503) {
      showToast('Tray IPC unavailable — launch via start_studio.bat / fs_tray.py', 'warn', 4500);
    } else {
      showToast(`Service ${action} failed: ${err.message}`, 'err', 4000);
    }
  }
}

export async function handleSettingsAction(action, el) {
  switch (action) {
    case 'settings-nav':
      switchSettingsSection(el?.dataset?.section || 'services');
      return;

    case 'svc-action':
      return handleServiceAction(el.dataset.svc, el.dataset.svcAct);

    case 'svc-toggle': {
      const svc = el.dataset.svc;
      const isOnline = el.dataset.online === '1';
      return handleServiceAction(svc, isOnline ? 'stop' : 'start');
    }

    case 'free-vram':
      if (el) el.disabled = true;
      try {
        const res = await apiFetch('/api/system/free-vram', { method: 'POST' });
        if (res?.ok) {
          showToast('ComfyUI models unloaded & VRAM freed', 'ok', 2500);
        } else {
          showToast('ComfyUI did not confirm VRAM unload (is ComfyUI online?)', 'warn', 3200);
        }
        setTimeout(refreshSystemStatusOnly, 600);
      } catch (err) {
        showToast(`Free VRAM failed: ${err.message}`, 'err', 3500);
      } finally {
        if (el) el.disabled = false;
      }
      return;

    case 'open-folder':
      try {
        await apiFetch('/api/system/open-folder', {
          method: 'POST',
          json: { target: el.dataset.target || 'history' },
        });
      } catch (err) {
        showToast(`Open folder failed: ${err.message}`, 'err', 3000);
      }
      return;

    case 'browse-dir':
    case 'browse-output-dir': {
      if (browseInFlight) {
        showToast('Folder picker is already open — check your taskbar or Alt+Tab', 'info', 2600);
        return;
      }
      browseInFlight = true;
      if (el) el.disabled = true;
      try {
        const targetId = el?.dataset?.targetInput || 'cfg-output-dir';
        const inp = document.getElementById(targetId);
        const cur = inp?.value || '';
        const res = await apiFetch('/api/system/browse-dir', {
          method: 'POST',
          json: { initial_dir: cur },
        });
        if (res.path && inp && inp.value !== res.path) {
          inp.value = res.path;
          setState({ settingsDirty: true });
          syncUnsavedBar(true);
        }
      } catch (err) {
        showToast(`Browse failed: ${err.message}`, 'err', 3500);
      } finally {
        browseInFlight = false;
        if (el) el.disabled = false;
      }
      return;
    }

    case 'select-vram-profile': {
      const val = String(el?.dataset?.value || '8gb').toLowerCase();
      closeAllDropdowns();
      updateVramProfileUI(val);
      return saveConfigPatch({ vram_profile: selectedVramProfile });
    }

    case 'toggle-launch-adv': {
      const body = document.getElementById('set-launch-adv-body');
      const btn = document.getElementById('btn-launch-adv-toggle');
      if (body) {
        const nextOpen = body.classList.contains('hidden');
        body.classList.toggle('hidden', !nextOpen);
        btn?.classList.toggle('is-open', nextOpen);
      }
      return;
    }

    case 'toggle-custom-dl': {
      const body = document.getElementById('set-custom-dl-body');
      const btn = document.getElementById('btn-custom-dl-toggle');
      if (body) {
        const nextOpen = body.classList.contains('hidden');
        body.classList.toggle('hidden', !nextOpen);
        btn?.classList.toggle('is-open', nextOpen);
      }
      return;
    }

    case 'set-custom-dl-slot': {
      const slot = el?.dataset?.value || 'llm_model';
      if (CUSTOM_DL_SLOT_LABELS[slot]) {
        customDownloadSlot = slot;
        closeAllDropdowns();
        setDropdownSelected('select-set-custom-dl-slot', slot, 'set-custom-dl-slot-val', CUSTOM_DL_SLOT_LABELS[slot]);
      }
      return;
    }

    case 'models-refresh':
      if (el) el.disabled = true;
      try {
        await loadModelsInventory();
        showToast('Model inventory refreshed', 'ok', 1800);
      } finally {
        if (el) el.disabled = false;
      }
      return;

    case 'model-toggle-catalog': {
      const slot = el?.dataset?.slot;
      if (!slot) return;
      if (expandedCatalogSlots.has(slot)) expandedCatalogSlots.delete(slot);
      else expandedCatalogSlots.add(slot);
      if (lastInventory) renderModelsTab(lastInventory);
      return;
    }

    case 'model-select-local': {
      const slotId = el?.dataset?.slot;
      const val = el?.dataset?.value;
      closeAllDropdowns();
      const slotMeta = lastInventory?.slots?.[slotId];
      if (!slotMeta || !val) return;
      const group = slotMeta.group === 'llm' ? 'llm' : 'comfy';
      await saveConfigPatch({ [slotMeta.config_key]: val });
      if (group === 'comfy' && state.system?.comfy_online) {
        pendingRestartServices.comfy = true;
      } else if (group === 'llm' && state.system?.llm_online) {
        pendingRestartServices.llm = true;
      }
      renderRestartBanner();
      return;
    }

    case 'model-download': {
      const catId = el?.dataset?.catalogId;
      if (!catId) return;
      if (el) el.disabled = true;
      try {
        const res = await apiFetch('/api/models/download', {
          method: 'POST',
          json: { catalog_id: catId, activate: true },
        });
        if (res?.download) {
          if (upsertDownload(res.download)) {
            renderDownloadsList();
            if (lastInventory) renderModelsTab(lastInventory);
          }
          syncDownloadPolling();
          showToast(`Queued download: ${res.download.filename}`, 'info', 2200);
        }
      } catch (err) {
        showToast(`Download failed: ${err.message}`, 'err', 4000);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'model-download-custom': {
      const urlInp = document.getElementById('cfg-custom-dl-url');
      const fnameInp = document.getElementById('cfg-custom-dl-filename');
      const urlVal = (urlInp?.value || '').trim();
      const fnameVal = (fnameInp?.value || '').trim();
      if (!urlVal) {
        showToast('Enter a HuggingFace file URL first', 'warn', 2600);
        return;
      }
      if (el) el.disabled = true;
      try {
        const res = await apiFetch('/api/models/download', {
          method: 'POST',
          json: {
            custom_url: urlVal,
            slot: customDownloadSlot,
            filename: fnameVal || null,
            activate: true,
          },
        });
        if (res?.download) {
          if (urlInp) urlInp.value = '';
          if (fnameInp) fnameInp.value = '';
          if (upsertDownload(res.download)) {
            renderDownloadsList();
          }
          syncDownloadPolling();
          showToast(`Queued download: ${res.download.filename}`, 'info', 2400);
        }
      } catch (err) {
        showToast(`Custom download failed: ${err.message}`, 'err', 4200);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'model-download-pause': {
      const dlId = el?.dataset?.dlId;
      if (!dlId) return;
      if (el) {
        el.disabled = true;
        el.textContent = 'Pausing…';
      }
      try {
        const res = await apiFetch(`/api/models/download/${encodeURIComponent(dlId)}/pause`, { method: 'POST' });
        if (res?.download) {
          upsertDownload(res.download);
          renderDownloadsList();
          if (lastInventory) renderModelsTab(lastInventory);
          syncDownloadPolling();
        }
      } catch (err) {
        showToast(`Pause failed: ${err.message}`, 'err', 3000);
        if (el) {
          el.disabled = false;
          el.textContent = 'Pause';
        }
      }
      return;
    }

    case 'model-download-resume': {
      const dlId = el?.dataset?.dlId;
      const old = dlId ? downloadsMap.get(dlId) : null;
      if (!old) return;
      try {
        const payload = old.catalog_id
          ? { catalog_id: old.catalog_id, activate: old.activate }
          : { custom_url: old.url, slot: old.slot, filename: old.filename, activate: old.activate };
        const res = await apiFetch('/api/models/download', { method: 'POST', json: payload });
        if (res?.download) {
          if (dlId && res.download.id !== dlId) downloadsMap.delete(dlId);
          upsertDownload(res.download);
          renderDownloadsList();
          if (lastInventory) renderModelsTab(lastInventory);
          syncDownloadPolling();
        }
      } catch (err) {
        showToast(`Resume failed: ${err.message}`, 'err', 3500);
      }
      return;
    }

    case 'model-downloads-clear': {
      try {
        await apiFetch('/api/models/downloads/clear', { method: 'POST' });
        for (const [k, v] of downloadsMap.entries()) {
          if (['done', 'error', 'paused'].includes(v.status)) {
            downloadsMap.delete(k);
          }
        }
        renderDownloadsList();
      } catch (err) {
        showToast(`Clear failed: ${err.message}`, 'err', 3000);
      }
      return;
    }

    case 'preflight-toggle': {
      const listEl = document.getElementById('set-preflight-list');
      const currentlyOpen = listEl ? !listEl.classList.contains('hidden') : false;
      preflightOpen = !currentlyOpen;
      setPreflightListOpen(preflightOpen);
      return;
    }

    case 'preflight-run': {
      if (el) el.disabled = true;
      try {
        const res = await loadPreflight({ autoExpandOnIssue: true });
        if (res?.summary?.ready) {
          showToast('Environment check passed', 'ok', 2200);
        } else if (res) {
          showToast('Environment check found missing items', 'warn', 3200);
        }
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'copy-diagnostics': {
      if (el) el.disabled = true;
      try {
        const res = await apiFetch('/api/system/diagnostics');
        const txt = res?.text || '';
        if (!txt) throw new Error('Empty diagnostics report');
        if (navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(txt);
        } else {
          const ta = document.createElement('textarea');
          ta.value = txt;
          ta.style.position = 'fixed';
          ta.style.opacity = '0';
          document.body.appendChild(ta);
          ta.select();
          document.execCommand('copy');
          ta.remove();
        }
        showToast('Diagnostics copied to clipboard', 'ok', 2400);
      } catch (err) {
        showToast(`Failed to copy diagnostics: ${err.message}`, 'err', 3500);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'config-save':
      return saveConfigPatch(readConfigFromForm());

    case 'config-discard':
      if (currentConfig) {
        applyConfigToForm(currentConfig);
        showToast('Unsaved changes discarded', 'info', 2000);
      }
      return;

    case 'select-retention': {
      const val = Number(el.dataset.value || 0);
      closeAllDropdowns();
      setDropdownSelected('select-set-retention', val, 'set-retention-val', RETENTION_LABELS[val] || `Keep last ${val}`);
      return saveConfigPatch({ history_limit: val });
    }

    case 'select-format': {
      const val = el.dataset.value === 'webp' ? 'webp' : 'png';
      closeAllDropdowns();
      setDropdownSelected('select-set-format', val, 'set-format-val', FORMAT_LABELS[val]);
      return saveConfigPatch({ save_format: val });
    }

    case 'reset-ui-defaults': {
      const ok = await showConfirmModal({
        title: 'Restore Qwen Edit defaults?',
        message: 'All Qwen Edit parameters (steps, denoise, seed, active prompt pills, and sliders) will be reset to factory defaults.',
        confirmLabel: 'Reset Defaults',
        kicker: 'Workspace Defaults',
        danger: true,
      });
      if (!ok) return;
      try {
        await apiFetch('/api/ui-settings/reset', { method: 'POST' });
        setState({ settingsResetPending: true });
        showToast('UI parameters reset to defaults', 'ok', 2800);
      } catch (err) {
        showToast(`Reset failed: ${err.message}`, 'err', 3500);
      }
      return;
    }

    case 'orphans-scan': {
      const statusEl = document.getElementById('set-orphan-status');
      const resBox = document.getElementById('set-orphan-result');
      const foundTxt = document.getElementById('set-orphan-found-txt');
      if (statusEl) statusEl.textContent = 'Scanning ComfyUI output folder…';
      if (el) el.disabled = true;
      try {
        const res = await apiFetch('/api/system/orphans/scan');
        const cnt = res.count || 0;
        if (cnt === 0) {
          if (statusEl) statusEl.textContent = 'All ComfyUI outputs are already synced in Library.';
          resBox?.classList.add('hidden');
          showToast('No unimported renders found', 'ok', 2200);
        } else {
          if (statusEl) statusEl.textContent = `Found ${cnt} unimported render(s) in ComfyUI output.`;
          if (foundTxt) foundTxt.textContent = `${cnt} unimported render${cnt === 1 ? '' : 's'} found`;
          resBox?.classList.remove('hidden');
          showToast(`Found ${cnt} unimported render(s)`, 'info', 2500);
        }
      } catch (err) {
        if (statusEl) statusEl.textContent = `Scan failed: ${err.message}`;
        showToast(`Orphan scan failed: ${err.message}`, 'err', 3500);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'orphans-import': {
      const btn = document.getElementById('btn-import-orphans');
      const resBox = document.getElementById('set-orphan-result');
      const statusEl = document.getElementById('set-orphan-status');
      if (btn) btn.disabled = true;
      try {
        const res = await apiFetch('/api/system/orphans/import', { method: 'POST' });
        const cnt = res.imported_count || 0;
        resBox?.classList.add('hidden');
        if (statusEl) statusEl.textContent = `Imported ${cnt} render(s) into Library.`;
        showToast(`Imported ${cnt} orphan render(s) into Library`, 'ok', 3000);
        refreshSystemStatusOnly();
      } catch (err) {
        showToast(`Orphan import failed: ${err.message}`, 'err', 3500);
      } finally {
        if (btn) btn.disabled = false;
      }
      return;
    }

    default:
      return;
  }
}

export function initSettings() {
  const autoComfy = document.getElementById('cfg-auto-comfy');
  const autoLlm = document.getElementById('cfg-auto-llm');
  autoComfy?.addEventListener('change', () => saveConfigPatch({ auto_start_comfy: autoComfy.checked }));
  autoLlm?.addEventListener('change', () => saveConfigPatch({ auto_start_llm: autoLlm.checked }));

  for (const id of [
    'cfg-comfy-dir',
    'cfg-comfy-url',
    'cfg-llm-dir',
    'cfg-llm-url',
    'cfg-output-dir',
    'cfg-comfy-python',
    'cfg-comfy-extra-args',
  ]) {
    document.getElementById(id)?.addEventListener('input', () => {
      setState({ settingsDirty: true });
      syncUnsavedBar(true);
    });
  }
  switchSettingsSection('services', { updateHash: false });
  loadSettingsData();
}
