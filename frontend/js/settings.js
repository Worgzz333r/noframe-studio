/**
 * NoFrame Studio — Settings sidebar navigation, Models & Setup manager, and live system status.
 */
import { apiFetch } from './api.js';
import { closeAllDropdowns, esc, showToast, showConfirmModal } from './dom.js';
import { state, setState, getLlmDisplayName } from './state.js';
import { refreshSamAvailability } from './canvas.js';

let currentConfig = null;
let trayIpcAvailable = false;
let browseInFlight = false;
let selectedVramProfile = '8gb';
let activeSection = 'services'; // services | models | storage | paths
let activeModelFilter = 'all'; // all | qwen | llm | tools | custom
let settingsNavCb = null;

export function registerSettingsNavCallbacks({ onNavigateSettings } = {}) {
  settingsNavCb = typeof onNavigateSettings === 'function' ? onNavigateSettings : null;
}
const PREFLIGHT_DISMISSED_KEY = 'fs_preflight_dismissed_v1';
let preflightOpen = true;
let preflightInFlight = null;
let lastPreflightData = null;
let dismissedPreflightIds = loadDismissedPreflightIds();

function loadDismissedPreflightIds() {
  try {
    const raw = localStorage.getItem(PREFLIGHT_DISMISSED_KEY);
    if (!raw) return new Set();
    const arr = JSON.parse(raw);
    return Array.isArray(arr) ? new Set(arr.filter((x) => typeof x === 'string')) : new Set();
  } catch {
    return new Set();
  }
}

function saveDismissedPreflightIds() {
  try {
    localStorage.setItem(PREFLIGHT_DISMISSED_KEY, JSON.stringify([...dismissedPreflightIds]));
  } catch {
    // ignore storage errors
  }
}
let inventoryInFlight = null;
let lastInventory = null;
let lastQuickSetupSig = '';
let quickSetupSessionActive = false;
let quickSetupManualDismissed = false;
let hadExplicitInitHash = false;
let firstRunAutofocusEvaluated = false;
let lastRenderedEnvSig = '';
const serviceTransition = { comfy: null, llm: null }; // 'starting' | 'restarting' | 'stopping' | null
const serviceTransitionSawDown = { comfy: false, llm: false };

export function setInitialUrlHadHash(flag) {
  hadExplicitInitHash = Boolean(flag);
}
let customDownloadSlot = 'llm_model';
let dlPollTimer = null;
let dlPollMode = null; // 'poll' | 'watchdog' | null
let dlPollInFlight = false;
let dlClearSeq = 0;
let lastDlSseAt = 0;
let pendingInventoryRefresh = false;
let pendingPreflightRefresh = false;
let lastEnvStatus = null;
let envStatusInFlight = null;
let envPollTimer = null;
const envJobsMap = new Map();
let initialHydrated = false;
let downloadsExpanded = false;
let lastBarActionsSig = '';
let onboardingDismissed = false;
try {
  onboardingDismissed = sessionStorage.getItem('fs_onboarding_dismissed') === '1';
} catch (_) {}
const expandedCatalogSlots = new Set();
const downloadsMap = new Map();
const pendingRestartServices = { llm: false };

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
  '4gb': {
    label: '4–6 GB · Ultra-Low',
    hint: '--cache-none --disable-cuda-malloc --disable-async-offload --reserve-vram 0.6 · LLM CPU-only (-ngl 0)',
  },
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

function updateServiceToggleBtn(btnId, online, { ready = true, missing = '', busy = false, svc = 'llm' } = {}) {
  const btn = document.getElementById(btnId);
  if (!btn) return;
  btn.dataset.online = online ? '1' : '0';
  const missingReq = !online && ready === false;
  btn.disabled = !trayIpcAvailable || busy || missingReq;
  if (!trayIpcAvailable) {
    btn.title = 'Requires system tray (start_studio.bat / fs_tray.py)';
  } else if (busy) {
    btn.title = 'Service transition in progress…';
  } else if (missingReq) {
    if (svc === 'comfy') {
      btn.title =
        missing === 'missing_engine'
          ? 'Install ComfyUI first'
          : 'Download required Qwen 2.1 models (UNET, CLIP, VAE) first';
    } else {
      btn.title =
        missing === 'missing_engine'
          ? 'Install llama.cpp in Engines & GPU first'
          : 'Download LLM model & MMProj in Models first';
    }
  } else {
    btn.title = online ? 'Stop service via system tray' : 'Start service via system tray';
  }
  if (online) {
    btn.classList.remove('btn-primary');
    btn.classList.add('btn-danger');
    btn.innerHTML = `<svg class="w-3 h-3 shrink-0" viewBox="0 0 24 24" fill="currentColor"><rect x="5" y="5" width="14" height="14" rx="2.5"/></svg><span>Stop</span>`;
  } else {
    btn.classList.remove('btn-danger');
    btn.classList.add('btn-primary');
    btn.innerHTML = `<svg class="w-3 h-3 shrink-0" viewBox="0 0 24 24" fill="currentColor"><polygon points="6,4 20,12 6,20"/></svg><span>${busy ? 'Starting…' : 'Start'}</span>`;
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

  const needLlm = pendingRestartServices.llm && Boolean(state.system?.llm_online);
  if (btnComfy) btnComfy.classList.add('hidden');
  if (!needLlm) {
    bar.classList.add('hidden');
    return;
  }
  if (btnLlm) btnLlm.classList.remove('hidden');
  if (txt) {
    txt.textContent = 'LLM Sidecar model selection changed — restart LLM Sidecar to apply.';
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

  if (serviceTransition.comfy === 'restarting' && stats.comfy_online === false) {
    serviceTransitionSawDown.comfy = true;
  }
  if (
    stats.comfy_online === true &&
    (serviceTransition.comfy === 'starting' || (serviceTransition.comfy === 'restarting' && serviceTransitionSawDown.comfy))
  ) {
    serviceTransition.comfy = null;
    serviceTransitionSawDown.comfy = false;
  } else if (stats.comfy_online === false && serviceTransition.comfy === 'stopping') {
    serviceTransition.comfy = null;
    serviceTransitionSawDown.comfy = false;
  }
  if (serviceTransition.llm === 'restarting' && stats.llm_online === false) {
    serviceTransitionSawDown.llm = true;
  }
  if (
    stats.llm_online === true &&
    (serviceTransition.llm === 'starting' || (serviceTransition.llm === 'restarting' && serviceTransitionSawDown.llm))
  ) {
    serviceTransition.llm = null;
    serviceTransitionSawDown.llm = false;
  } else if (stats.llm_online === false && serviceTransition.llm === 'stopping') {
    serviceTransition.llm = null;
    serviceTransitionSawDown.llm = false;
  }

  if (state.system) {
    setState({
      system: {
        ...state.system,
        comfy_online: stats.comfy_online ?? state.system.comfy_online,
        llm_online: stats.llm_online ?? state.system.llm_online,
        comfy_ready: stats.comfy_ready !== undefined ? Boolean(stats.comfy_ready) : state.system.comfy_ready,
        comfy_missing: stats.comfy_missing !== undefined ? String(stats.comfy_missing || '') : state.system.comfy_missing,
        llm_ready: stats.llm_ready !== undefined ? Boolean(stats.llm_ready) : state.system.llm_ready,
        llm_missing: stats.llm_missing !== undefined ? String(stats.llm_missing || '') : state.system.llm_missing,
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

  // Sync active LLM model name across overlays, Studio tooltips, and Settings row
  const fpLbl = document.getElementById('final-prompt-loader-label');
  if (fpLbl) fpLbl.textContent = `Enhancing prompt with ${llmName}…`;
  const pillCompBtn = document.getElementById('btn-pill-complete');
  if (pillCompBtn) pillCompBtn.title = `Auto-fill unlocked pill fields with ${llmName}`;
  const slCompBtn = document.getElementById('btn-slider-complete');
  if (slCompBtn) slCompBtn.title = `Auto-fill unlocked slider fields with ${llmName}`;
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

  const verEl = document.getElementById('set-app-version');
  if (verEl && stats.version) {
    verEl.textContent = `v${stats.version}`;
  }

  const lowVramHint = document.getElementById('set-low-vram-hint');
  if (lowVramHint) {
    const vramTot = stats.vram_total_gb != null ? Number(stats.vram_total_gb) : null;
    if (vramTot != null && vramTot > 0 && vramTot < 6.5) {
      lowVramHint.textContent = `Detected ${vramTot.toFixed(1)} GB VRAM — 4–6 GB profile keeps LLM Sidecar on CPU (0 MB VRAM); use ≤1.0 MP resolution to avoid out-of-memory errors.`;
      lowVramHint.classList.remove('hidden');
    } else {
      lowVramHint.classList.add('hidden');
    }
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
  const comfyStarting = serviceTransition.comfy === 'starting' || serviceTransition.comfy === 'restarting';
  if (comfySt) {
    if (stats.comfy_online) {
      comfySt.textContent = `Online ${comfyPort}`;
      comfySt.className = 'text-[10.5px] font-mono text-emerald-400';
    } else if (comfyStarting) {
      comfySt.textContent = serviceTransition.comfy === 'restarting' ? 'Restarting…' : 'Starting…';
      comfySt.className = 'text-[10.5px] font-mono text-amber-400';
    } else if (state.system?.comfy_ready === false) {
      comfySt.textContent = state.system.comfy_missing === 'missing_engine' ? 'Not Installed' : 'Models Missing';
      comfySt.className = 'text-[10.5px] font-mono text-amber-400';
    } else {
      comfySt.textContent = 'Offline';
      comfySt.className = 'text-[10.5px] font-mono text-rose-400';
    }
  }
  const llmSt = document.getElementById('svc-llm-status');
  const llmStarting = serviceTransition.llm === 'starting' || serviceTransition.llm === 'restarting';
  if (llmSt) {
    if (stats.llm_online) {
      llmSt.textContent = `Online ${llmPort}`;
      llmSt.className = 'text-[10.5px] font-mono text-emerald-400';
    } else if (llmStarting) {
      llmSt.textContent = serviceTransition.llm === 'restarting' ? 'Restarting…' : 'Starting…';
      llmSt.className = 'text-[10.5px] font-mono text-amber-400';
    } else if (state.system?.llm_ready === false) {
      llmSt.textContent = state.system.llm_missing === 'missing_engine' ? 'Not Installed' : 'Model Missing';
      llmSt.className = 'text-[10.5px] font-mono text-amber-400';
    } else {
      llmSt.textContent = 'Offline';
      llmSt.className = 'text-[10.5px] font-mono text-rose-400';
    }
  }

  updateServiceToggleBtn('btn-svc-comfy-toggle', Boolean(stats.comfy_online), {
    ready: state.system?.comfy_ready !== false,
    missing: state.system?.comfy_missing || '',
    busy: Boolean(serviceTransition.comfy),
    svc: 'comfy',
  });
  updateServiceToggleBtn('btn-svc-llm-toggle', Boolean(stats.llm_online), {
    ready: state.system?.llm_ready !== false,
    missing: state.system?.llm_missing || '',
    busy: Boolean(serviceTransition.llm),
    svc: 'llm',
  });
  document.querySelectorAll('[data-action="svc-action"]').forEach((btn) => {
    const svcKey = btn.dataset.svc;
    const isComfy = svcKey === 'comfy';
    const busy = Boolean(serviceTransition[svcKey]);
    const ready = isComfy
      ? state.system?.comfy_online || state.system?.comfy_ready !== false
      : state.system?.llm_ready !== false;
    btn.disabled = !trayIpcAvailable || busy || !ready;
    if (!trayIpcAvailable) {
      btn.title = 'Requires system tray (start_studio.bat / fs_tray.py)';
    } else if (busy) {
      btn.title = 'Service transition in progress…';
    } else if (!ready) {
      btn.title = isComfy ? 'Install ComfyUI & required Qwen 2.1 models first' : 'Install llama.cpp & LLM models first';
    } else if (btn.dataset.svcAct === 'restart') {
      btn.title = 'Restart service via system tray';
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
  refreshOnboardingBannerVisibility();
  if (lastEnvStatus) renderEnvStatus(lastEnvStatus);
  else renderQuickSetupCard();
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

function setSegmentedSelected(containerId, valAttr) {
  const wrap = document.getElementById(containerId);
  if (!wrap) return;
  wrap.querySelectorAll('[data-value]').forEach((btn) => {
    btn.classList.toggle('active', String(btn.dataset.value) === String(valAttr));
  });
}

function applyModelsFilter(filter) {
  const valid = new Set(['all', 'qwen', 'llm', 'tools', 'custom']);
  const target = valid.has(filter) ? filter : 'all';
  activeModelFilter = target;
  const tabs = document.getElementById('set-models-filter-tabs');
  if (tabs) {
    tabs.querySelectorAll('[data-filter]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.filter === target);
    });
  }
  const sec = document.getElementById('set-sec-models');
  if (sec) {
    sec.querySelectorAll('[data-model-group]').forEach((grp) => {
      const g = grp.dataset.modelGroup;
      const show = target === 'all' ? g !== 'custom' : g === target;
      grp.classList.toggle('hidden', !show);
    });
  }
}

function updateVramProfileUI(profile) {
  const key = VRAM_PROFILE_META[profile] ? profile : '8gb';
  selectedVramProfile = key;
  const meta = VRAM_PROFILE_META[key];
  setSegmentedSelected('set-vram-profile-grid', key);
  const hint = document.getElementById('set-vram-profile-hint');
  if (hint) hint.textContent = meta.hint;
}

function updateDownloadSpeedUI(mbps) {
  const n = Math.max(0, Math.min(500, Number(mbps || 0) || 0));
  const inp = document.getElementById('set-dl-speed-input');
  if (inp) inp.value = n > 0 ? String(n) : '';
}

let speedCommitInFlight = false;
async function commitDownloadSpeedInput() {
  const inp = document.getElementById('set-dl-speed-input');
  if (!inp || speedCommitInFlight) return;
  const raw = (inp.value || '').trim();
  let val = 0;
  if (raw === '' || raw.toLowerCase() === 'auto' || raw === '0') {
    val = 0;
  } else if (/^\d+$/.test(raw)) {
    val = Math.max(1, Math.min(500, parseInt(raw, 10)));
  } else {
    updateDownloadSpeedUI(currentConfig?.download_speed_limit_mbps);
    showToast('Enter 1–500 MB/s or leave empty for Auto', 'err', 2500);
    return;
  }
  const prev = Math.max(0, Math.min(500, Number(currentConfig?.download_speed_limit_mbps || 0) || 0));
  updateDownloadSpeedUI(val);
  if (val === prev) return;

  speedCommitInFlight = true;
  try {
    const res = await apiFetch('/api/config', { method: 'PUT', json: { download_speed_limit_mbps: val } });
    if (res?.config) {
      currentConfig = { ...res.config };
      updateDownloadSpeedUI(res.config.download_speed_limit_mbps);
    }
    showToast(
      val === 0 ? 'Download speed: Auto (adaptive)' : `Download speed capped at ${val} MB/s`,
      'ok',
      2200,
    );
  } catch (err) {
    updateDownloadSpeedUI(prev);
    showToast(`Failed to update speed limit: ${err.message}`, 'err', 3500);
  } finally {
    speedCommitInFlight = false;
  }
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
  setSegmentedSelected('set-retention-seg', lim);

  const fmt = (cfg.save_format || 'png').toLowerCase();
  setSegmentedSelected('set-format-seg', fmt);
  updateVramProfileUI(String(cfg.vram_profile || '8gb').toLowerCase());
  updateDownloadSpeedUI(cfg.download_speed_limit_mbps);

  const hdrModelSub = document.getElementById('hdr-model-subtitle');
  if (hdrModelSub && cfg.comfy_unet) hdrModelSub.textContent = cfg.comfy_unet;
  const svcComfyDesc = document.getElementById('svc-comfy-model-desc');
  if (svcComfyDesc && cfg.comfy_unet) svcComfyDesc.textContent = cfg.comfy_unet;

  setState({ settingsDirty: false });
  syncUnsavedBar(false);
}

function readConfigFromForm() {
  const getVal = (id, fallbackKey = '') => {
    const el = document.getElementById(id);
    if (!el) return fallbackKey ? String(currentConfig?.[fallbackKey] || '').trim() : '';
    return (el.value || '').trim();
  };
  const autoComfy = document.getElementById('cfg-auto-comfy')?.checked ?? true;
  const autoLlm = document.getElementById('cfg-auto-llm')?.checked ?? true;
  return {
    comfy_dir: getVal('cfg-comfy-dir', 'comfy_dir'),
    comfy_python: getVal('cfg-comfy-python', 'comfy_python'),
    comfy_url: getVal('cfg-comfy-url', 'comfy_url'),
    llm_dir: getVal('cfg-llm-dir', 'llm_dir'),
    llm_url: getVal('cfg-llm-url', 'llm_url'),
    comfy_extra_args: getVal('cfg-comfy-extra-args', 'comfy_extra_args'),
    output_dir: getVal('cfg-output-dir', 'output_dir'),
    auto_start_comfy: autoComfy,
    auto_start_llm: autoLlm,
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

const comfyReadinessMessages = {
  missing_engine: 'Install ComfyUI and its Python runtime in Settings.',
  missing_nodes: 'ComfyUI is missing required Qwen 2.1 nodes. Update ComfyUI in Settings.',
  missing_models: 'One or more required Qwen 2.1 models are missing. Check Models in Settings.',
  readiness_unavailable: 'Could not verify Qwen 2.1 readiness. Check ComfyUI in Settings.',
};

export function getComfyReadinessMessage(status = state.system) {
  if (status?.comfy_ready === false) {
    return comfyReadinessMessages[status.comfy_missing] || comfyReadinessMessages.readiness_unavailable;
  }
  return status?.comfy_online === false ? 'ComfyUI is offline. Start ComfyUI to use Qwen.' : '';
}

export function refreshOnboardingBannerVisibility() {
  const banner = document.getElementById('fs-onboarding-banner');
  if (!banner) return;
  const message = getComfyReadinessMessage();
  const hidden = state.activeTab === 'settings' || onboardingDismissed || !message;
  banner.classList.toggle('hidden', hidden);
  if (hidden) return;
  const txtEl = document.getElementById('fs-onboarding-text');
  const ctaEl = document.getElementById('fs-onboarding-cta');
  if (txtEl && txtEl.textContent !== message) txtEl.textContent = message;
  if (ctaEl) {
    const modelsMissing = state.system?.comfy_missing === 'missing_models';
    ctaEl.textContent = modelsMissing ? 'Open Models' : 'Open Setup';
    ctaEl.dataset.action = modelsMissing ? 'onboarding-goto-models' : 'onboarding-goto-setup';
  }
}

export function dismissOnboardingBanner() {
  onboardingDismissed = true;
  try {
    sessionStorage.setItem('fs_onboarding_dismissed', '1');
  } catch (_) {}
  const banner = document.getElementById('fs-onboarding-banner');
  if (banner) banner.classList.add('hidden');
}

function renderPreflight(data, { autoExpandOnIssue = true } = {}) {
  if (!data) return;
  lastPreflightData = data;
  const svcErrs = data.service_errors || {};
  renderServiceErrorBox('svc-comfy-err', svcErrs.comfy || '');
  renderServiceErrorBox('svc-llm-err', svcErrs.llm || '');

  const summary = data.summary || {};
  const missingReq = Number(summary.missing_required || 0);
  const okCount = Number(summary.ok_count || 0);
  const reqTotal = Number(summary.required_total || 0);
  const hasSvcErr = Boolean(svcErrs.comfy || svcErrs.llm);
  const checks = Array.isArray(data.checks) ? data.checks : [];
  const activeWarnings = checks.filter(
    (c) => !c.required && (c.status === 'warn' || c.status === 'missing') && !dismissedPreflightIds.has(c.id)
  ).length;

  const dotEl = document.getElementById('set-preflight-dot');
  const sumEl = document.getElementById('set-preflight-summary');
  const listEl = document.getElementById('set-preflight-list');

  let stateClass = 'is-ok';
  let sumText = `Ready · ${okCount}/${reqTotal}`;
  if (missingReq > 0 || hasSvcErr) {
    stateClass = 'is-missing';
    const issueTotal = missingReq + (hasSvcErr ? 1 : 0);
    sumText = `${issueTotal} issue${issueTotal === 1 ? '' : 's'}`;
  } else if (activeWarnings > 0) {
    stateClass = 'is-warn';
    sumText = `Ready · ${activeWarnings} optional`;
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
    const jumpSpecFor = (id) => {
      if (id === 'model_unet' || id === 'model_clip' || id === 'model_vae') {
        return { section: 'models', filter: 'qwen', label: 'Fix in Models →' };
      }
      if (id === 'model_ultrasharp') {
        return { section: 'models', filter: 'tools', label: 'Go to Models →' };
      }
      if (id === 'llm_model' || id === 'llm_mmproj') {
        return { section: 'models', filter: 'llm', label: 'Go to Models →' };
      }
      if (id === 'comfy_dir' || id === 'comfy_python' || id === 'llm_exe') {
        return { section: 'services', filter: '', label: 'Engines & GPU →' };
      }
      return null;
    };
    const renderRows = (arr) =>
      arr
        .map((c) => {
          const st = ['ok', 'missing', 'warn', 'skipped'].includes(c.status) ? c.status : 'skipped';
          const isOptionalWarn = !c.required && (st === 'warn' || st === 'missing');
          const isDismissed = isOptionalWarn && dismissedPreflightIds.has(c.id);
          const jump = st === 'warn' || st === 'missing' ? jumpSpecFor(c.id) : null;
          const jumpHtml = jump
            ? `<button type="button" class="fs-preflight-jump" data-action="settings-jump" data-section="${esc(jump.section)}"${jump.filter ? ` data-model-filter="${esc(jump.filter)}"` : ''}>${esc(jump.label)}</button>`
            : '';
          let rightHtml = `${jumpHtml}<span class="fs-preflight-badge is-${st}">${esc(badgeLabel[st] || st)}</span>`;
          if (isDismissed) {
            rightHtml = `${jumpHtml}<span class="fs-preflight-badge is-skipped">Dismissed</span><button type="button" class="fs-preflight-row-action" data-action="preflight-restore-item" data-check-id="${esc(c.id)}" title="Show warning again">Restore</button>`;
          } else if (isOptionalWarn) {
            rightHtml = `${jumpHtml}<span class="fs-preflight-badge is-${st}">${esc(badgeLabel[st] || st)}</span><button type="button" class="fs-preflight-row-action" data-action="preflight-dismiss-item" data-check-id="${esc(c.id)}" title="Dismiss optional warning">Dismiss</button>`;
          }
          return `
            <div class="fs-preflight-row">
              <div class="fs-preflight-row-main">
                <div class="fs-preflight-row-title">${esc(c.label)}</div>
                <div class="fs-preflight-row-detail">${esc(c.detail)}</div>
              </div>
              <div class="fs-preflight-row-right">${rightHtml}</div>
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
  if (state.system?.comfy_ready === false && !firstRunAutofocusEvaluated) {
    firstRunAutofocusEvaluated = true;
    let alreadyFocused = false;
    try {
      alreadyFocused = sessionStorage.getItem('fs_first_run_autofocused') === '1';
    } catch (_) {}
    if (!hadExplicitInitHash && !alreadyFocused) {
      try {
        sessionStorage.setItem('fs_first_run_autofocused', '1');
      } catch (_) {}
      settingsNavCb?.('services');
    }
  }
  renderQuickSetupCard();
}

export async function loadPreflight({ autoExpandOnIssue = true, force = false } = {}) {
  if (preflightInFlight) {
    if (force) pendingPreflightRefresh = true;
    return preflightInFlight;
  }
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
      if (pendingPreflightRefresh) {
        pendingPreflightRefresh = false;
        loadPreflight({ autoExpandOnIssue: false });
      }
    }
  })();
  return preflightInFlight;
}

/* ---------------- Models & Setup Manager ---------------- */

const ACTIVE_DL_STATUSES = new Set(['queued', 'downloading', 'pausing', 'cancelling']);

function updateModelsNavBadge() {
  const badge = document.getElementById('set-nav-badge-models');
  if (!badge) return;
  const activeDls = Array.from(downloadsMap.values()).filter((d) => ACTIVE_DL_STATUSES.has(d.status));
  badge.classList.remove('is-ok', 'is-missing', 'is-dl');
  if (activeDls.length > 0) {
    const first = activeDls[0];
    const pctTxt =
      first.status === 'cancelling'
        ? 'Cancelling'
        : first.status === 'pausing'
          ? 'Pausing'
          : Number.isFinite(first.pct) && first.pct > 0
            ? `${Math.round(first.pct)}%`
            : `${activeDls.length} ↓`;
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

const TERMINAL_DL_STATUSES = new Set(['paused', 'done', 'error', 'cancelled']);

function upsertDownload(dl) {
  if (!dl || !dl.id) return false;
  if (dl.status === 'cancelled') {
    downloadsMap.delete(dl.id);
    return true;
  }
  const prev = downloadsMap.get(dl.id);
  if (prev) {
    const prevTs = Number(prev.updated_at || 0);
    const nextTs = Number(dl.updated_at || 0);
    if (nextTs && prevTs && nextTs < prevTs) {
      return false;
    }
    if (TERMINAL_DL_STATUSES.has(prev.status) && ACTIVE_DL_STATUSES.has(dl.status)) {
      return false;
    }
    if (dl.status === 'queued' && ['downloading', 'pausing', 'cancelling', 'paused', 'done', 'error'].includes(prev.status)) {
      return false;
    }
    if (dl.status === 'downloading' && (prev.status === 'pausing' || prev.status === 'cancelling')) {
      return false;
    }
    if (dl.status === 'pausing' && prev.status === 'cancelling') {
      return false;
    }
  }
  if (ACTIVE_DL_STATUSES.has(dl.status)) {
    const dlFname = (dl.filename || '').toLowerCase();
    for (const [otherId, other] of downloadsMap.entries()) {
      if (otherId === dl.id || !TERMINAL_DL_STATUSES.has(other.status)) continue;
      const sameCat = dl.catalog_id && other.catalog_id === dl.catalog_id;
      const sameSlotFile =
        other.slot === dl.slot && dlFname && (other.filename || '').toLowerCase() === dlFname;
      if (sameCat || sameSlotFile) {
        downloadsMap.delete(otherId);
      }
    }
  }
  downloadsMap.set(dl.id, { ...dl, _seenAt: Date.now() });
  return true;
}

function pruneMissingDownloads(serverList, reqStartedAtMs) {
  const serverIds = new Set((serverList || []).map((d) => d.id));
  let removed = false;
  for (const [id, cur] of downloadsMap.entries()) {
    if (!serverIds.has(id) && Number(cur._seenAt || 0) < reqStartedAtMs - 100) {
      downloadsMap.delete(id);
      removed = true;
    }
  }
  return removed;
}

async function pollDownloadsOnce() {
  if (dlPollInFlight) return;
  dlPollInFlight = true;
  const reqStartedAtMs = Date.now();
  const clearSnap = dlClearSeq;
  try {
    const res = await apiFetch('/api/models/downloads');
    if (clearSnap !== dlClearSeq) return;
    const list = Array.isArray(res?.downloads) ? res.downloads : [];
    let anyDoneOrErr = false;
    for (const dl of list) {
      const cur = downloadsMap.get(dl.id);
      if (
        !cur ||
        cur.status !== dl.status ||
        cur.downloaded_bytes !== dl.downloaded_bytes ||
        (cur.detail || '') !== (dl.detail || '') ||
        cur.error !== dl.error
      ) {
        if (dl.status === 'done' || dl.status === 'error') anyDoneOrErr = true;
        applyDownloadEvent(dl);
      }
    }
    const removed = pruneMissingDownloads(list, reqStartedAtMs);
    if (removed) {
      renderDownloadsList();
      if (!anyDoneOrErr && lastInventory) renderModelsTab(lastInventory);
    }
  } catch (_) {
  } finally {
    dlPollInFlight = false;
  }
}

function syncDownloadPolling() {
  const hasActive = Array.from(downloadsMap.values()).some((d) => ACTIVE_DL_STATUSES.has(d.status));
  if (!hasActive) {
    if (dlPollTimer) {
      clearInterval(dlPollTimer);
      dlPollTimer = null;
      dlPollMode = null;
    }
    return;
  }
  const wantMode = state.sseConnected ? 'watchdog' : 'poll';
  if (dlPollTimer && dlPollMode === wantMode) return;
  if (dlPollTimer) {
    clearInterval(dlPollTimer);
    dlPollTimer = null;
  }
  dlPollMode = wantMode;
  const intervalMs = wantMode === 'poll' ? 1400 : 2500;
  dlPollTimer = setInterval(async () => {
    if (wantMode === 'watchdog' && state.sseConnected && Date.now() - lastDlSseAt < 4000) {
      syncDownloadPolling();
      return;
    }
    await pollDownloadsOnce();
    syncDownloadPolling();
  }, intervalMs);
}

function formatDownloadBytes(dl) {
  if (!dl.total_bytes) return formatBytesShort(dl.downloaded_bytes);
  const prefix = dl.total_estimated ? '~' : '';
  return `${formatBytesShort(dl.downloaded_bytes)} / ${prefix}${formatBytesShort(dl.total_bytes)}`;
}

function formatDownloadMeta(dl) {
  const pct = Math.max(0, Math.min(100, Number(dl.pct || 0)));
  const st = dl.status || 'queued';
  if (st === 'downloading') {
    if (dl.detail) return dl.detail;
    if (!dl.total_bytes || dl.total_estimated) return `${dl.speed_mbps || 0} MB/s`;
    return `${pct.toFixed(1)}% · ${dl.speed_mbps || 0} MB/s · ETA ${formatEta(dl.eta_s)}`;
  }
  if (st === 'cancelling') return 'Cancelling…';
  if (st === 'pausing') return 'Pausing…';
  if (st === 'queued') return 'Queued…';
  if (st === 'paused') {
    if (dl.total_estimated && dl.total_bytes) return `Paused (~${pct.toFixed(1)}%)`;
    if (!dl.total_bytes) return 'Paused';
    return `Paused at ${pct.toFixed(1)}%`;
  }
  if (st === 'done') return dl.activate ? 'Completed · Active' : 'Completed';
  if (st === 'error') return dl.error || 'Download failed';
  return '';
}

function updateDownloadsSummaryBar(items) {
  const barDot = document.getElementById('set-dl-bar-dot');
  const barSummary = document.getElementById('set-dl-bar-summary');
  const barActions = document.getElementById('set-dl-bar-actions');
  const barProg = document.getElementById('set-dl-bar-progress');
  const barFill = document.getElementById('set-dl-bar-fill');
  const toggleBtn = document.getElementById('set-downloads-toggle');
  const chevron = document.getElementById('set-dl-bar-chevron');
  const listEl = document.getElementById('set-downloads-list');

  if (toggleBtn) toggleBtn.setAttribute('aria-expanded', downloadsExpanded ? 'true' : 'false');
  if (chevron) chevron.classList.toggle('is-open', downloadsExpanded);
  if (listEl) listEl.classList.toggle('hidden', !downloadsExpanded);

  const active = items.filter((d) => ACTIVE_DL_STATUSES.has(d.status));
  const primary = active.find((d) => d.status === 'downloading') || active[0] || null;
  const pausedCnt = items.filter((d) => d.status === 'paused').length;
  const errCnt = items.filter((d) => d.status === 'error').length;
  const doneCnt = items.filter((d) => d.status === 'done').length;
  const clearableCnt = errCnt + doneCnt;

  if (barDot) {
    barDot.className = primary
      ? 'w-2 h-2 rounded-full bg-[var(--fs-acc)] animate-pulse shrink-0'
      : errCnt
        ? 'w-2 h-2 rounded-full bg-rose-400 shrink-0'
        : pausedCnt
          ? 'w-2 h-2 rounded-full bg-amber-400 shrink-0'
          : 'w-2 h-2 rounded-full bg-emerald-400 shrink-0';
  }

  if (barSummary) {
    if (primary) {
      const pct = Math.round(Number(primary.pct || 0));
      const extra = active.length > 1 ? ` (+${active.length - 1} queued)` : '';
      const hasExactTotal = Boolean(primary.total_bytes && !primary.total_estimated);
      if (primary.status === 'cancelling') {
        barSummary.textContent = `Cancelling ${primary.label || primary.filename}…${extra}`;
      } else if (primary.status === 'pausing') {
        barSummary.textContent = `Pausing ${primary.label || primary.filename}…${extra}`;
      } else if (primary.status === 'queued') {
        barSummary.textContent = `Queued: ${primary.label || primary.filename}${extra}`;
      } else if (primary.detail) {
        barSummary.textContent = hasExactTotal
          ? `${primary.label || primary.filename} · ${pct}% · ${primary.detail}${extra}`
          : `${primary.label || primary.filename} · ${primary.detail}${extra}`;
      } else {
        const eta = primary.eta_s ? ` · ETA ${formatEta(primary.eta_s)}` : '';
        barSummary.textContent = hasExactTotal
          ? `${primary.label || primary.filename} · ${pct}% · ${primary.speed_mbps || 0} MB/s${eta}${extra}`
          : `${primary.label || primary.filename} · ${primary.speed_mbps || 0} MB/s${extra}`;
      }
    } else {
      const parts = [];
      if (pausedCnt) parts.push(`${pausedCnt} paused`);
      if (errCnt) parts.push(`${errCnt} failed`);
      if (doneCnt) parts.push(`${doneCnt} completed`);
      barSummary.textContent = parts.join(' · ') || `${items.length} downloads`;
    }
  }

  if (barProg && barFill) {
    if (primary) {
      const pct = Math.max(0, Math.min(100, Number(primary.pct || 0)));
      barProg.classList.remove('hidden');
      barFill.className = `fs-dl-fill ${primary.status === 'pausing' ? 'is-paused' : primary.status === 'cancelling' ? 'is-error' : ''}`;
      barFill.style.width = `${pct}%`;
    } else {
      barProg.classList.add('hidden');
    }
  }

  if (barActions) {
    const isActivePrimary = Boolean(primary && (primary.status === 'downloading' || primary.status === 'queued'));
    const sig = isActivePrimary
      ? `active:${primary.id}:${primary.status}`
      : clearableCnt > 0
        ? 'clear'
        : 'none';
    if (sig !== lastBarActionsSig) {
      lastBarActionsSig = sig;
      const btns = [];
      if (isActivePrimary) {
        btns.push(`<button type="button" data-action="model-download-pause" data-dl-id="${esc(primary.id)}" class="btn btn-sm btn-secondary text-[11px] !h-6 !px-2">Pause</button>`);
        btns.push(`<button type="button" data-action="model-download-cancel" data-dl-id="${esc(primary.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-[11px] !h-6 !px-2" title="Cancel download & delete .part">Cancel</button>`);
      } else if (clearableCnt > 0) {
        btns.push(`<button type="button" data-action="model-downloads-clear" class="btn btn-sm btn-secondary text-[11px] !h-6 !px-2">Clear</button>`);
      }
      barActions.innerHTML = btns.join('');
    }
  }
}

function renderDownloadsList() {
  const wrap = document.getElementById('set-downloads-wrap');
  const listEl = document.getElementById('set-downloads-list');
  if (!wrap || !listEl) return;

  const items = Array.from(downloadsMap.values());
  if (!items.length) {
    downloadsExpanded = false;
    lastBarActionsSig = '';
    wrap.classList.add('hidden');
    listEl.innerHTML = '';
    updateModelsNavBadge();
    return;
  }

  wrap.classList.remove('hidden');
  updateDownloadsSummaryBar(items);

  listEl.innerHTML = items
    .map((dl) => {
      const pct = Math.max(0, Math.min(100, Number(dl.pct || 0)));
      const st = dl.status || 'queued';
      const fillClass =
        st === 'error' || st === 'cancelling'
          ? 'is-error'
          : st === 'paused' || st === 'pausing'
            ? 'is-paused'
            : st === 'done'
              ? 'is-done'
              : '';
      const bytesTxt = formatDownloadBytes(dl);
      const metaTxt = formatDownloadMeta(dl);

      let actionBtns = '';
      if (st === 'downloading' || st === 'queued') {
        actionBtns = `
          <button type="button" data-action="model-download-pause" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pause</button>
          <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2.5">Cancel</button>
        `;
      } else if (st === 'cancelling') {
        actionBtns = `<button type="button" disabled class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2.5">Cancelling…</button>`;
      } else if (st === 'pausing') {
        actionBtns = `
          <button type="button" disabled class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pausing…</button>
          <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2.5">Cancel</button>
        `;
      } else if (st === 'paused' || st === 'error') {
        const resumeLabel = st === 'error' && !(Number(dl.downloaded_bytes || 0) > 0) ? 'Retry' : 'Resume';
        actionBtns = `
          <button type="button" data-action="model-download-resume" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-primary text-xs !h-7 !px-2.5">${resumeLabel}</button>
          <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2.5">Cancel</button>
        `;
      }

      return `
        <div class="fs-dl-card" id="dl-card-${esc(dl.id)}">
          <div class="flex items-center justify-between gap-2">
            <div class="min-w-0">
              <div class="text-xs font-medium text-[var(--fs-text-hi)] truncate">${esc(dl.label || dl.filename)}</div>
              <div id="dl-meta-${esc(dl.id)}" class="text-[10.5px] font-mono ${st === 'error' ? 'text-rose-400' : 'text-[var(--fs-mut)]'} truncate">${esc(metaTxt)}</div>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <span id="dl-stats-${esc(dl.id)}" class="text-[10.5px] font-mono text-[var(--fs-mut)]">${esc(bytesTxt)}</span>
              ${actionBtns}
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
  renderQuickSetupCard();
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

function renderSlotCard(slot, catalogItems, { engineReady = true, engineMissingTitle = '' } = {}) {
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
    return dl && ACTIVE_DL_STATUSES.has(dl.status);
  });
  const showCatalog = !slot.active_exists || expandedCatalogSlots.has(slot.id) || hasDownloadInSlot;

  const catalogRowsHtml = catalogItems
    .map((item) => {
      const dl = findDownloadForCatalogItem(item);
      let actionHtml = '';
      if (dl && dl.status === 'cancelling') {
        actionHtml = `
          <span id="cat-dl-pct-${esc(item.id)}" class="text-[10.5px] font-mono text-rose-400">Cancelling…</span>
          <button type="button" disabled class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2.5">Cancelling…</button>
        `;
      } else if (dl && dl.status === 'pausing') {
        actionHtml = `
          <span id="cat-dl-pct-${esc(item.id)}" class="text-[10.5px] font-mono text-[var(--fs-mut)]">Pausing…</span>
          <button type="button" disabled class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pausing…</button>
          <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>
        `;
      } else if (dl && (dl.status === 'downloading' || dl.status === 'queued')) {
        const pct = Math.round(Number(dl.pct || 0));
        actionHtml = `
          <span id="cat-dl-pct-${esc(item.id)}" class="text-[10.5px] font-mono text-[var(--fs-acc)]">${dl.status === 'queued' ? 'Queued' : `${pct}%`}</span>
          <button type="button" data-action="model-download-pause" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pause</button>
          <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Cancel download & delete .part">Cancel</button>
        `;
      } else if (item.active) {
        actionHtml = `
          <span class="fs-model-active-pill">Active ✓</span>
          <button type="button" data-action="model-delete-local" data-slot="${esc(item.slot)}" data-name="${esc(item.local_name)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete model file from disk">Delete</button>
        `;
      } else if (item.installed) {
        actionHtml = `
          <button type="button" data-action="model-select-local" data-slot="${esc(item.slot)}" data-value="${esc(item.local_name)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Use</button>
          <button type="button" data-action="model-delete-local" data-slot="${esc(item.slot)}" data-name="${esc(item.local_name)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete model file from disk">Delete</button>
        `;
      } else if (item.partial_bytes > 0 || (dl && (dl.status === 'paused' || dl.status === 'error'))) {
        const totalEst = Number(item.size_gb || 0) * 1024 ** 3;
        const partBytes = Math.max(Number(item.partial_bytes || 0), Number(dl?.downloaded_bytes || 0));
        const pctStr = totalEst > 0 && partBytes > 0 ? ` (${Math.min(99, Math.round((partBytes / totalEst) * 100))}%)` : '';
        const actionLabel = dl && dl.status === 'error' && partBytes === 0 ? 'Retry' : `Resume${pctStr}`;
        const cancelAttr = dl
          ? `data-action="model-download-cancel" data-dl-id="${esc(dl.id)}"`
          : `data-action="model-partial-discard" data-catalog-id="${esc(item.id)}"`;
        const dlDisabledAttr = engineReady ? '' : ` disabled title="${esc(engineMissingTitle)}"`;
        actionHtml = `
          <button type="button" data-action="model-download" data-catalog-id="${esc(item.id)}"${dlDisabledAttr} class="btn btn-sm btn-primary text-xs !h-7 btn-compact">${esc(actionLabel)}</button>
          <button type="button" ${cancelAttr} class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Cancel & delete partial file">Cancel</button>
        `;
      } else {
        const dlDisabledAttr = engineReady ? '' : ` disabled title="${esc(engineMissingTitle)}"`;
        actionHtml = `<button type="button" data-action="model-download" data-catalog-id="${esc(item.id)}"${dlDisabledAttr} class="btn btn-sm btn-primary text-xs !h-7 btn-compact">Download</button>`;
      }

      let inlineProgressHtml = '';
      if (dl && ['queued', 'downloading', 'pausing', 'cancelling', 'paused', 'error'].includes(dl.status)) {
        const pct = Math.max(0, Math.min(100, Number(dl.pct || 0)));
        const fillClass =
          dl.status === 'error' ? 'is-error' : dl.status === 'paused' || dl.status === 'pausing' ? 'is-paused' : '';
        const bytesTxt = formatDownloadBytes(dl);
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

  const activeFileObj = files.find((f) => f.active);
  const activeRelName = activeFileObj?.name || '';
  const deleteActiveBtn = slot.active_exists && activeRelName
    ? `<button type="button" data-action="model-delete-local" data-slot="${esc(slot.id)}" data-name="${esc(activeRelName)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-[34px] !px-2.5 shrink-0" title="Delete active model file from disk">Delete</button>`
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

      <div class="flex items-center gap-2">
        <div class="custom-select flex-1 min-w-0">
          <button type="button" class="select-btn text-xs !py-2" data-action="toggle-dropdown" data-menu="${esc(menuId)}">
            <span class="truncate font-mono ${slot.active_exists ? 'text-[var(--fs-text-hi)]' : 'text-amber-300'}">${esc(activeLabel)}${slot.active_exists ? '' : ' (not found on disk)'}</span>
            <svg class="w-3.5 h-3.5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m6 9 6 6 6-6"/></svg>
          </button>
          <div class="select-menu" id="${esc(menuId)}">
            ${dropdownOptions}
          </div>
        </div>
        ${deleteActiveBtn}
      </div>

      ${toggleHtml}
      ${catalogItems.length ? `<div class="fs-model-catalog ${showCatalog ? '' : 'hidden'}">${catalogRowsHtml}</div>` : ''}
    </div>
  `;
}

function getEngineFlags() {
  const comfyJob = envJobsMap.get('comfy') || lastEnvStatus?.jobs?.comfy || null;
  const llmJob = envJobsMap.get('llm') || lastEnvStatus?.jobs?.llm || null;
  const comfyEngineOk = Boolean(
    lastInventory?.summary?.comfy_engine_ok ||
      (lastEnvStatus?.comfy?.installed && lastEnvStatus?.comfy?.python_ok),
  );
  const comfyInstalling = comfyJob?.status === 'running';
  const llmExeOk = Boolean(lastInventory?.summary?.llm_exe_ok || lastEnvStatus?.llm?.installed);
  const llmInstalling = llmJob?.status === 'running';
  return { comfyEngineOk, comfyInstalling, llmExeOk, llmInstalling };
}

function syncCustomDownloadAvailability() {
  const btn = document.getElementById('btn-custom-dl-start');
  if (!btn) return;
  const { comfyEngineOk, comfyInstalling, llmExeOk, llmInstalling } = getEngineFlags();
  const isLlmSlot = customDownloadSlot === 'llm_model' || customDownloadSlot === 'llm_mmproj';
  const ok = isLlmSlot ? llmExeOk || llmInstalling : comfyEngineOk || comfyInstalling;
  btn.disabled = !ok;
  if (!ok) {
    btn.title = isLlmSlot
      ? 'Install llama.cpp first before downloading LLM files'
      : 'Install ComfyUI first before downloading ComfyUI models';
  } else {
    btn.title = 'Download & activate model file from HuggingFace URL';
  }
}

function renderModelsTab(inv) {
  if (!inv) return;
  lastInventory = inv;

  const sum = inv.summary || {};
  const { comfyEngineOk, comfyInstalling, llmExeOk, llmInstalling } = getEngineFlags();
  const comfyDlAllowed = comfyEngineOk || comfyInstalling;
  const llmDlAllowed = llmExeOk || llmInstalling;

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
    llmExeEl.textContent = llmExeOk
      ? 'llama-server.exe OK'
      : llmInstalling
        ? 'Installing llama.cpp…'
        : 'llama-server.exe not found (optional)';
    llmExeEl.className = llmExeOk
      ? 'text-[10.5px] font-mono text-emerald-400'
      : 'text-[10.5px] font-mono text-amber-300';
  }

  const slots = inv.slots || {};
  const catalog = Array.isArray(inv.catalog) ? inv.catalog : [];
  const comfyBox = document.getElementById('set-models-comfy');
  if (comfyBox) {
    const comfyNotice = !comfyDlAllowed
      ? `
        <div class="p-3 rounded-xl bg-[var(--fs-field)] border border-[var(--fs-line-0)] flex items-center justify-between gap-2 flex-wrap">
          <div class="min-w-0">
            <div class="text-xs font-medium text-amber-300">ComfyUI engine is not installed yet</div>
            <div class="text-[11px] text-[var(--fs-mut)] mt-0.5">Install ComfyUI (or select an existing ComfyUI folder) before downloading Qwen 2.1 weights.</div>
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            <button type="button" data-action="env-install-comfy" class="btn btn-sm btn-primary text-xs !h-7 btn-compact">Install ComfyUI</button>
            <button type="button" data-action="env-browse-comfy" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Use Existing…</button>
          </div>
        </div>
      `
      : '';
    const cardsHtml = ['unet', 'clip', 'vae']
      .filter((sid) => slots[sid])
      .map((sid) =>
        renderSlotCard(slots[sid], catalog.filter((c) => c.slot === sid), {
          engineReady: comfyDlAllowed,
          engineMissingTitle: 'Install ComfyUI first before downloading Qwen 2.1 models',
        }),
      )
      .join('');
    comfyBox.innerHTML = comfyNotice + cardsHtml;
  }

  const upscalerBox = document.getElementById('set-models-upscaler');
  if (upscalerBox) {
    upscalerBox.innerHTML = slots.upscaler
      ? renderSlotCard(slots.upscaler, catalog.filter((c) => c.slot === 'upscaler'), {
          engineReady: comfyDlAllowed,
          engineMissingTitle: 'Install ComfyUI first before downloading upscaler models',
        })
      : '';
  }

  const llmBox = document.getElementById('set-models-llm');
  if (llmBox) {
    const llmNotice = !llmDlAllowed
      ? `
        <div class="p-3 rounded-xl bg-[var(--fs-field)] border border-[var(--fs-line-0)] flex items-center justify-between gap-2 flex-wrap">
          <div class="min-w-0">
            <div class="text-xs font-medium text-amber-300">llama.cpp engine is not installed yet</div>
            <div class="text-[11px] text-[var(--fs-mut)] mt-0.5">Install llama.cpp first, or install the complete AI Enhancer (llama.cpp + models) in one click.</div>
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            <button type="button" data-action="setup-install-llm-bundle" class="btn btn-sm btn-primary text-xs !h-7 btn-compact">+ Install AI Enhancer</button>
            <button type="button" data-action="env-install-llm" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">llama.cpp Only</button>
          </div>
        </div>
      `
      : '';
    const cardsHtml = ['llm_model', 'llm_mmproj']
      .filter((sid) => slots[sid])
      .map((sid) =>
        renderSlotCard(slots[sid], catalog.filter((c) => c.slot === sid), {
          engineReady: llmDlAllowed,
          engineMissingTitle: 'Install llama.cpp first before downloading LLM models',
        }),
      )
      .join('');
    llmBox.innerHTML = llmNotice + cardsHtml;
  }

  renderSamCard(inv.sam);
  syncCustomDownloadAvailability();
  renderDownloadsList();
  renderRestartBanner();
  syncDownloadPolling();
  applyModelsFilter(activeModelFilter);
  renderQuickSetupCard();
}

function renderSamCard(sam) {
  const statusEl = document.getElementById('set-models-sam-status');
  const container = document.getElementById('set-models-sam');
  const variants = Array.isArray(sam?.variants) ? sam.variants : [];
  const cfgVar = sam?.configured_variant || 'auto';
  const activeDl = variants
    .map((v) => findDownloadForCatalogItem({ id: v.catalog_id, filename: v.id }))
    .find((d) => d && ACTIVE_DL_STATUSES.has(d.status));

  if (statusEl) {
    if (cfgVar === 'off') {
      statusEl.textContent = 'Disabled (Color Wand only)';
      statusEl.className = 'text-[10.5px] font-mono text-[var(--fs-mut)]';
    } else if (sam?.available) {
      statusEl.textContent = `Ready (${sam.model || 'sam2.1'})`;
      statusEl.className = 'text-[10.5px] font-mono text-emerald-400';
    } else if (activeDl) {
      statusEl.textContent = activeDl.status === 'queued' ? 'Queued' : `Downloading ${Math.round(Number(activeDl.pct || 0))}%`;
      statusEl.className = 'text-[10.5px] font-mono text-[var(--fs-acc)]';
    } else {
      statusEl.textContent = 'Not installed (optional)';
      statusEl.className = 'text-[10.5px] font-mono text-amber-300';
    }
  }

  if (!container) return;

  const badgeCls = cfgVar === 'off' ? 'is-opt' : sam?.available ? 'is-ok' : 'is-opt';
  const badgeTxt = cfgVar === 'off' ? 'Disabled' : sam?.available ? 'Ready' : 'Optional';

  const modeLabels = {
    auto: sam?.model ? `Auto · active: ${sam.model}` : 'Auto (prefer Base+)',
    'sam2.1-base-plus': 'SAM 2.1 Hiera Base+',
    'sam2.1-tiny': 'SAM 2.1 Hiera Tiny',
    off: 'Off (Color Wand only)',
  };
  const activeModeLabel = modeLabels[cfgVar] || cfgVar;

  const dropdownOpts = [
    `<div class="select-opt ${cfgVar === 'auto' ? 'selected' : ''}" data-action="model-select-sam" data-value="auto">Auto (prefer Base+)</div>`,
    ...variants
      .filter((v) => v.installed)
      .map(
        (v) =>
          `<div class="select-opt ${cfgVar === v.id ? 'selected' : ''}" data-action="model-select-sam" data-value="${esc(v.id)}">${esc(v.name)} <span class="text-[10px] text-[var(--fs-mut)] font-mono">(${v.size_mb_actual || v.size_mb} MB)</span></div>`,
      ),
    `<div class="select-opt ${cfgVar === 'off' ? 'selected' : ''}" data-action="model-select-sam" data-value="off">Off (Color Wand only)</div>`,
  ].join('');

  const variantRowsHtml = variants
    .map((v) => {
      const dl = findDownloadForCatalogItem({ id: v.catalog_id, filename: v.id });
      let actionHtml = '';
      if (dl && dl.status === 'cancelling') {
        actionHtml = `
          <span id="cat-dl-pct-${esc(v.catalog_id)}" class="text-[10.5px] font-mono text-rose-400">Cancelling…</span>
          <button type="button" disabled class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2.5">Cancelling…</button>
        `;
      } else if (dl && dl.status === 'pausing') {
        actionHtml = `
          <span id="cat-dl-pct-${esc(v.catalog_id)}" class="text-[10.5px] font-mono text-[var(--fs-mut)]">Pausing…</span>
          <button type="button" disabled class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pausing…</button>
          <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>
        `;
      } else if (dl && (dl.status === 'downloading' || dl.status === 'queued')) {
        const pct = Math.round(Number(dl.pct || 0));
        actionHtml = `
          <span id="cat-dl-pct-${esc(v.catalog_id)}" class="text-[10.5px] font-mono text-[var(--fs-acc)]">${dl.status === 'queued' ? 'Queued' : `${pct}%`}</span>
          <button type="button" data-action="model-download-pause" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pause</button>
          <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>
        `;
      } else if (v.installed) {
        const useOrActive = v.active
          ? `<span class="fs-model-active-pill">Active ✓</span>`
          : `<button type="button" data-action="model-select-sam" data-value="${esc(v.id)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Use</button>`;
        actionHtml = `
          ${useOrActive}
          <button type="button" data-action="model-delete-sam" data-variant="${esc(v.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete SAM 2.1 model from disk">Delete</button>
        `;
      } else if (dl && (dl.status === 'paused' || dl.status === 'error')) {
        const btnLabel = dl.status === 'error' && !(Number(dl.downloaded_bytes || 0) > 0) ? 'Retry' : 'Resume';
        actionHtml = `
          <button type="button" data-action="model-download-sam" data-variant="${esc(v.id)}" class="btn btn-sm btn-primary text-xs !h-7 btn-compact">${btnLabel}</button>
          <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>
        `;
      } else {
        actionHtml = `<button type="button" data-action="model-download-sam" data-variant="${esc(v.id)}" class="btn btn-sm btn-primary text-xs !h-7 btn-compact">Download</button>`;
      }

      let inlineProgressHtml = '';
      if (!v.installed && dl && ['queued', 'downloading', 'pausing', 'cancelling', 'paused', 'error'].includes(dl.status)) {
        const pct = Math.max(0, Math.min(100, Number(dl.pct || 0)));
        const fillClass =
          dl.status === 'error' ? 'is-error' : dl.status === 'paused' || dl.status === 'pausing' ? 'is-paused' : '';
        const bytesTxt = formatDownloadBytes(dl);
        inlineProgressHtml = `
          <div class="fs-cat-dl-progress">
            <div class="flex items-center justify-between gap-2 text-[10.5px] font-mono">
              <span id="cat-dl-meta-${esc(v.catalog_id)}" class="${dl.status === 'error' ? 'text-rose-400' : 'text-[var(--fs-mut)]'} truncate">${esc(formatDownloadMeta(dl))}</span>
              <span id="cat-dl-stats-${esc(v.catalog_id)}" class="text-[var(--fs-mut)] shrink-0">${esc(bytesTxt)}</span>
            </div>
            <div class="fs-dl-bar">
              <div id="cat-dl-fill-${esc(v.catalog_id)}" class="fs-dl-fill ${fillClass}" style="width: ${pct}%;"></div>
            </div>
          </div>
        `;
      }

      return `
        <div class="fs-model-cat-row">
          <div class="fs-model-cat-main">
            <div class="fs-model-cat-meta">
              <div class="fs-model-cat-top">
                <span class="text-xs font-medium text-[var(--fs-text-hi)]">${esc(v.name)}</span>
                <span class="fs-model-badge">${esc(v.badge)}</span>
                <span class="text-[10.5px] font-mono text-[var(--fs-mut)]">${esc(v.installed && v.size_mb_actual ? v.size_mb_actual : v.size_mb)} MB</span>
              </div>
              <div class="text-[11px] text-[var(--fs-mut)] mt-0.5">${esc(v.description)}</div>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <a href="${esc(v.page_url)}" target="_blank" rel="noopener noreferrer" class="fs-model-hf-link" title="Open HuggingFace page">HF ↗</a>
              ${actionHtml}
            </div>
          </div>
          ${inlineProgressHtml}
        </div>
      `;
    })
    .join('');

  container.innerHTML = `
    <div class="fs-model-slot" data-slot-card="sam2">
      <div class="fs-model-slot-head">
        <div class="fs-model-slot-title">
          <span class="fs-model-status ${badgeCls}">${esc(badgeTxt)}</span>
          <span class="text-xs font-semibold text-[var(--fs-text-hi)]">SAM 2.1 ONNX</span>
          <span class="text-[10.5px] font-mono text-[var(--fs-mut)] truncate">models/</span>
        </div>
        <button type="button" data-action="open-folder" data-target="sam2" class="btn btn-sm btn-secondary fs-model-dir-btn" title="Open SAM models folder">
          <svg class="w-3.5 h-3.5 text-[var(--fs-mut)]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>
          <span>Folder</span>
        </button>
      </div>
      <p class="text-[11px] text-[var(--fs-mut)] m-0 leading-relaxed">Optional CPU ONNX object segmentation for Magic Wand (0 MB GPU VRAM; falls back to Color Wand if missing or Off).</p>

      <div class="custom-select">
        <button type="button" class="select-btn text-xs !py-2" data-action="toggle-dropdown" data-menu="select-model-slot-sam2">
          <span class="truncate font-mono ${sam?.available && cfgVar !== 'off' ? 'text-[var(--fs-text-hi)]' : 'text-[var(--fs-mut)]'}">${esc(activeModeLabel)}</span>
          <svg class="w-3.5 h-3.5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m6 9 6 6 6-6"/></svg>
        </button>
        <div class="select-menu" id="select-model-slot-sam2">
          ${dropdownOpts}
        </div>
      </div>

      <div class="fs-model-catalog">${variantRowsHtml}</div>
    </div>
  `;
}

export async function loadModelsInventory({ force = false } = {}) {
  if (inventoryInFlight) {
    if (force) pendingInventoryRefresh = true;
    return inventoryInFlight;
  }
  const reqStartedAtMs = Date.now();
  const clearSnap = dlClearSeq;
  inventoryInFlight = (async () => {
    try {
      const inv = await apiFetch('/api/models/inventory');
      if (clearSnap === dlClearSeq) {
        const serverDls = Array.isArray(inv?.downloads) ? inv.downloads : [];
        for (const dl of serverDls) {
          upsertDownload(dl);
        }
        pruneMissingDownloads(serverDls, reqStartedAtMs);
      }
      renderModelsTab(inv);
      return inv;
    } catch (err) {
      console.error('[models inventory]', err);
      return null;
    } finally {
      inventoryInFlight = null;
      if (pendingInventoryRefresh) {
        pendingInventoryRefresh = false;
        loadModelsInventory();
      }
    }
  })();
  return inventoryInFlight;
}

function applyDownloadEvent(ev) {
  if (!ev || !ev.id) return;
  const prev = downloadsMap.get(ev.id);
  if (!upsertDownload(ev)) return;

  const card = document.getElementById(`dl-card-${ev.id}`);
  if (card && prev && prev.status === ev.status && ev.status === 'downloading') {
    const pct = Math.max(0, Math.min(100, Number(ev.pct || 0)));
    const bytesTxt = formatDownloadBytes(ev);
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

    updateDownloadsSummaryBar(Array.from(downloadsMap.values()));
    updateModelsNavBadge();
    syncDownloadPolling();
    patchQuickSetupProgress();
    return;
  }

  renderDownloadsList();
  renderQuickSetupCard();
  syncDownloadPolling();

  if (ev.status === 'cancelled') {
    showToast(`Cancelled download: ${ev.filename || 'model'}`, 'info', 2500);
    loadModelsInventory({ force: true });
    return;
  }

  if (ev.status === 'done') {
    showToast(`${ev.filename} downloaded${ev.activate ? ' & activated' : ''}`, 'ok', 3200);
    if (ev.activate) {
      const grp = ['llm_model', 'llm_mmproj'].includes(ev.slot) ? 'llm' : 'comfy';
      if (grp === 'llm' && state.system?.llm_online) pendingRestartServices.llm = true;
    }
    loadModelsInventory({ force: true });
    loadPreflight({ autoExpandOnIssue: false, force: true });
    if (ev.slot === 'sam2') refreshSamAvailability();
    apiFetch('/api/config').then((cfg) => {
      if (cfg) currentConfig = { ...cfg };
      refreshSystemStatusOnly();
    }).catch(() => {});
  } else if (ev.status === 'error') {
    showToast(`Download failed: ${ev.error || ev.filename}`, 'err', 4500);
    loadModelsInventory({ force: true });
  } else if (lastInventory) {
    renderModelsTab(lastInventory);
  }
}

export function onModelDownloadEvent(ev) {
  lastDlSseAt = Date.now();
  applyDownloadEvent(ev);
}

/* ---------------- Runtime Environment Installer (ComfyUI & llama.cpp) ---------------- */

function formatGpuSummary(gpu) {
  if (!gpu?.found) return 'No NVIDIA GPU detected (CPU mode)';
  const gb = gpu.vram_mb ? `${(gpu.vram_mb / 1024).toFixed(1)} GB` : '? GB';
  const cuda =
    gpu.recommended_torch_cuda === 'cu130'
      ? 'CUDA 13.0'
      : gpu.recommended_torch_cuda === 'cu128'
        ? 'CUDA 12.8'
        : gpu.recommended_torch_cuda === 'cu124'
          ? 'CUDA 12.4'
          : 'CPU';
  return `${gpu.name} · ${gb} · ${cuda}`;
}

function renderEnvEngineStrip({ key, subtitle, dir, installed, badgeText, badgeClass, installAction, browseAction, openTarget, installLabel, reinstallLabel }) {
  const job = envJobsMap.get(key) || lastEnvStatus?.jobs?.[key] || null;
  const isRunning = job?.status === 'running';
  const isError = job?.status === 'error';
  const pct = Math.max(0, Math.min(100, Number(job?.pct || 0)));

  let statusPill = `<span class="fs-model-status ${badgeClass}">${esc(badgeText)}</span>`;
  if (isRunning) {
    statusPill = `<span class="fs-model-status is-warn">Installing ${Math.round(pct)}%</span>`;
  }

  let actionsHtml = '';
  if (isRunning) {
    actionsHtml = `
      <button type="button" disabled class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Installing…</button>
      <button type="button" data-action="env-cancel-install" data-target="${esc(key)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>
    `;
  } else {
    const primaryLabel = isError ? 'Retry Install' : installed ? reinstallLabel : installLabel;
    const primaryCls = installed && !isError ? 'btn-secondary' : 'btn-primary';
    const browseLabel = installed ? 'Change Folder' : 'Use Existing…';
    actionsHtml = `
      <button type="button" data-action="${esc(browseAction)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">${browseLabel}</button>
      <button type="button" data-action="open-folder" data-target="${esc(openTarget)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Open</button>
      <button type="button" data-action="${esc(installAction)}" class="btn btn-sm ${primaryCls} text-xs !h-7 btn-compact">${esc(primaryLabel)}</button>
    `;
  }

  let progressHtml = '';
  if (isRunning || isError) {
    const fillClass = isError ? 'is-error' : '';
    const msg = isError ? (job?.error || job?.detail || 'Installation failed') : `${job?.phase || 'Working…'}${job?.detail ? ` — ${job.detail}` : ''}`;
    progressHtml = `
      <div class="fs-cat-dl-progress mt-1">
        <div class="flex items-center justify-between gap-2 text-[10.5px] font-mono">
          <span class="${isError ? 'text-rose-400' : 'text-[var(--fs-mut)]'} truncate">${esc(msg)}</span>
          <span class="text-[var(--fs-mut)] shrink-0">${Math.round(pct)}%</span>
        </div>
        <div class="fs-dl-bar">
          <div class="fs-dl-fill ${fillClass}" style="width: ${pct}%;"></div>
        </div>
      </div>
    `;
  }

  return `
    <div class="fs-engine-strip">
      <div class="fs-engine-strip-top">
        <div class="fs-engine-strip-info">
          ${statusPill}
          <span class="text-[11px] font-mono text-[var(--fs-text)] truncate" title="${esc(dir || '')}">${esc(dir || 'Not configured')}</span>
        </div>
        <div class="fs-engine-strip-actions">${actionsHtml}</div>
      </div>
      <p class="text-[11px] text-[var(--fs-mut)] m-0 leading-relaxed">${esc(subtitle)}</p>
      ${progressHtml}
    </div>
  `;
}

export function renderEnvStatus(status = lastEnvStatus) {
  if (!status) return;
  lastEnvStatus = status;

  const gpuBadge = document.getElementById('set-env-gpu-badge');
  if (gpuBadge) {
    gpuBadge.textContent = formatGpuSummary(status.gpu);
    gpuBadge.className = status.gpu?.found
      ? 'text-[10.5px] font-mono text-emerald-400'
      : 'text-[10.5px] font-mono text-amber-400';
  }
  const lowVramHint = document.getElementById('set-low-vram-hint');
  if (lowVramHint && status.gpu?.found) {
    const mb = Number(status.gpu.vram_mb || 0);
    if (mb > 0 && mb < 6500) {
      lowVramHint.textContent = `Detected ${(mb / 1024).toFixed(1)} GB VRAM — 4–6 GB profile keeps LLM Sidecar on CPU (0 MB VRAM); use ≤1.0 MP resolution to avoid out-of-memory errors.`;
      lowVramHint.classList.remove('hidden');
    } else {
      lowVramHint.classList.add('hidden');
    }
  }

  const comfySlot = document.getElementById('set-env-comfy-slot');
  const llmSlot = document.getElementById('set-env-llm-slot');
  if (!comfySlot && !llmSlot) return;

  const comfy = status.comfy || {};
  const llm = status.llm || {};
  const uvOk = Boolean(status.uv?.found);

  let comfyBadge = 'Not installed';
  let comfyCls = 'is-missing';
  if (comfy.installed && comfy.python_ok && comfy.has_qwen21) {
    comfyBadge = 'Ready ✓';
    comfyCls = 'is-ok';
  } else if (comfy.installed && !comfy.has_qwen21) {
    comfyBadge = 'Needs Qwen 2.1';
    comfyCls = 'is-warn';
  } else if (comfy.installed && !comfy.python_ok) {
    comfyBadge = 'Missing Python';
    comfyCls = 'is-warn';
  }

  const comfySub = uvOk
    ? 'Isolated Python 3.12 + PyTorch backend for Qwen Image 2.1 generation.'
    : 'Bundled uv.exe not found — install uv or Browse to an existing ComfyUI folder.';

  const llmBadge = llm.installed ? 'Ready ✓' : 'Optional';
  const llmCls = llm.installed ? 'is-ok' : 'is-warn';
  const llmSub = 'Optional llama.cpp sidecar for Auto-enhance, Enhance Prompt, and Studio AI.';

  if (comfySlot) {
    comfySlot.innerHTML = renderEnvEngineStrip({
      key: 'comfy',
      subtitle: comfySub,
      dir: comfy.dir,
      installed: Boolean(comfy.installed && comfy.python_ok),
      badgeText: comfyBadge,
      badgeClass: comfyCls,
      installAction: 'env-install-comfy',
      browseAction: 'env-browse-comfy',
      openTarget: 'comfy',
      installLabel: 'Install ComfyUI',
      reinstallLabel: 'Reinstall / Update',
    });
  }

  if (llmSlot) {
    llmSlot.innerHTML = renderEnvEngineStrip({
      key: 'llm',
      subtitle: llmSub,
      dir: llm.dir,
      installed: Boolean(llm.installed),
      badgeText: llmBadge,
      badgeClass: llmCls,
      installAction: 'env-install-llm',
      browseAction: 'env-browse-llm',
      openTarget: 'llm',
      installLabel: 'Install llama.cpp',
      reinstallLabel: 'Update Binaries',
    });
  }

  const envSig = [
    Boolean(comfy.installed && comfy.python_ok),
    Boolean(llm.installed),
    status.jobs?.comfy?.status || 'idle',
    status.jobs?.llm?.status || 'idle',
  ].join(':');
  if (lastInventory && envSig !== lastRenderedEnvSig) {
    lastRenderedEnvSig = envSig;
    renderModelsTab(lastInventory);
  } else {
    lastRenderedEnvSig = envSig;
    syncCustomDownloadAvailability();
  }
  syncEnvPolling();
  renderQuickSetupCard();
}

function getQuickSetupState() {
  if (!lastEnvStatus || !lastInventory) return null;

  const comfy = lastEnvStatus?.comfy || {};
  const llm = lastEnvStatus?.llm || {};
  const comfyJob = envJobsMap.get('comfy') || lastEnvStatus?.jobs?.comfy || null;
  const llmJob = envJobsMap.get('llm') || lastEnvStatus?.jobs?.llm || null;
  const comfyOnline = Boolean(state.system?.comfy_online);
  const comfyReady = comfyOnline && state.system?.comfy_ready === true;
  const comfyCanStart = state.system?.comfy_online === false && state.system?.comfy_ready === true;
  const comfyMissing = state.system?.comfy_missing || '';
  const comfyNeedsQwen21 = Boolean(comfy.installed && comfy.python_ok && comfy.has_qwen21 === false && !comfyReady);
  const comfyInstalled = comfyReady || Boolean(comfy.installed && comfy.python_ok && comfy.has_qwen21 !== false);
  const llmInstalled = Boolean(llm.installed);

  const slots = lastInventory?.slots || {};
  const reqMissingSlots = comfyReady ? [] : ['unet', 'clip', 'vae'].filter((sid) => !slots[sid]?.active_exists);
  const reqReadyCount = 3 - reqMissingSlots.length;
  const llmMissingSlots = ['llm_model', 'llm_mmproj'].filter((sid) => !slots[sid]?.active_exists);
  const llmReadyCount = 2 - llmMissingSlots.length;

  const packDownloads = Array.from(downloadsMap.values()).filter((d) =>
    ['unet', 'clip', 'vae', 'llm_model', 'llm_mmproj'].includes(d.slot),
  );
  const reqPackDownloads = packDownloads.filter((d) => ['unet', 'clip', 'vae'].includes(d.slot));
  const llmPackDownloads = packDownloads.filter((d) => ['llm_model', 'llm_mmproj'].includes(d.slot));

  const reqActiveDl =
    reqPackDownloads.find((d) => d.status === 'downloading') ||
    reqPackDownloads.find((d) => ACTIVE_DL_STATUSES.has(d.status)) ||
    null;
  const llmActiveDl =
    llmPackDownloads.find((d) => d.status === 'downloading') ||
    llmPackDownloads.find((d) => ACTIVE_DL_STATUSES.has(d.status)) ||
    null;
  const activeDl = reqActiveDl || llmActiveDl || null;

  const reqPausedDl = reqActiveDl
    ? null
    : reqPackDownloads.find((d) => d.status === 'paused' || d.status === 'error') || null;
  const llmPausedDl = llmActiveDl || !llmInstalled
    ? null
    : llmPackDownloads.find((d) => d.status === 'paused' || d.status === 'error') || null;
  const pausedDl = reqPausedDl || llmPausedDl || null;

  const comfyStarting = serviceTransition.comfy === 'starting' || serviceTransition.comfy === 'restarting';
  const runningEnvJob =
    comfyJob?.status === 'running' ? comfyJob : llmJob?.status === 'running' ? llmJob : null;
  const coreRunning = Boolean(comfyJob?.status === 'running' || reqActiveDl || comfyStarting);
  const llmRunning = Boolean(llmJob?.status === 'running' || llmActiveDl);
  const anyRunning = Boolean(runningEnvJob || activeDl || comfyStarting);
  const setupIncomplete = Boolean(
    !comfyReady ||
      comfyJob?.status === 'running' ||
      reqActiveDl ||
      reqPausedDl,
  );

  const profile = String(currentConfig?.vram_profile || selectedVramProfile || '8gb').toLowerCase();
  const clipGb = profile === '12gb' || profile === '16gb+' ? 8.7 : 5.9;
  const slotSizes = { unet: 6.8, clip: clipGb, vae: 0.63, llm_model: 2.3, llm_mmproj: 0.78 };
  const reqMissingGb = reqMissingSlots.reduce((acc, s) => acc + (slotSizes[s] || 0), 0);
  const llmMissingGb = llmMissingSlots.reduce((acc, s) => acc + (slotSizes[s] || 0), 0);

  const vramMb = Number(
    lastEnvStatus?.gpu?.vram_mb ||
      (state.system?.vram_total_gb ? Number(state.system.vram_total_gb) * 1024 : 0),
  );
  const lowVram = vramMb > 0 && vramMb < 6500;
  const uvOk = Boolean(lastEnvStatus?.uv?.found);

  return {
    comfyInstalled,
    comfyNeedsQwen21,
    llmInstalled,
    comfyJob,
    llmJob,
    runningEnvJob,
    reqMissingSlots,
    reqReadyCount,
    llmMissingSlots,
    llmReadyCount,
    activeDl,
    pausedDl,
    comfyOnline,
    comfyReady,
    comfyCanStart,
    comfyMissing,
    comfyStarting,
    coreRunning,
    llmRunning,
    anyRunning,
    setupIncomplete,
    reqMissingGb: reqMissingGb.toFixed(1),
    llmMissingGb: llmMissingGb.toFixed(1),
    vramMb,
    lowVram,
    uvOk,
  };
}

function formatEnvJobProgress(job) {
  if (!job) return 'Installing…';
  if (job.status === 'error') return job.error || job.detail || 'Installation failed';
  const phase = job.phase || job.message || job.step || 'Installing…';
  return job.detail ? `${phase} — ${job.detail}` : phase;
}

function patchQuickSetupProgress(qs = getQuickSetupState()) {
  if (!qs) return;
  if (qs.runningEnvJob) {
    const job = qs.runningEnvJob;
    const pct = Math.max(0, Math.min(100, Number(job.pct || 0)));
    const meta = document.getElementById('qs-env-meta');
    const pctEl = document.getElementById('qs-env-pct');
    const fill = document.getElementById('qs-env-fill');
    if (meta) meta.textContent = formatEnvJobProgress(job);
    if (pctEl) pctEl.textContent = `${Math.round(pct)}%`;
    if (fill) fill.style.width = `${pct}%`;
  }
  if (qs.activeDl) {
    const dl = qs.activeDl;
    const pct = Math.max(0, Math.min(100, Number(dl.pct || 0)));
    const fileEl = document.getElementById('qs-dl-file');
    const metaEl = document.getElementById('qs-dl-meta');
    const statsEl = document.getElementById('qs-dl-stats');
    const fillEl = document.getElementById('qs-dl-fill');
    if (fileEl) fileEl.textContent = dl.label || dl.filename || 'Downloading…';
    if (metaEl) metaEl.textContent = formatDownloadMeta(dl);
    if (statsEl) {
      statsEl.textContent = formatDownloadBytes(dl);
    }
    if (fillEl) fillEl.style.width = `${pct}%`;
  }
}

export function renderQuickSetupCard() {
  const card = document.getElementById('set-quick-setup-card');
  if (!card) return;

  const qs = getQuickSetupState();
  if (!qs) {
    card.classList.add('hidden');
    lastQuickSetupSig = '';
    return;
  }
  if (qs.setupIncomplete) {
    quickSetupSessionActive = true;
    quickSetupManualDismissed = false;
  }
  const shouldHide = quickSetupManualDismissed || (!qs.setupIncomplete && !quickSetupSessionActive);
  if (shouldHide) {
    card.classList.add('hidden');
    lastQuickSetupSig = '';
    return;
  }

  const sig = JSON.stringify([
    qs.comfyInstalled,
    qs.comfyNeedsQwen21,
    qs.llmInstalled,
    qs.comfyJob?.status || 'idle',
    qs.comfyJob?.error || '',
    qs.llmJob?.status || 'idle',
    qs.llmJob?.error || '',
    qs.reqReadyCount,
    qs.llmReadyCount,
    qs.activeDl ? `${qs.activeDl.id}:${qs.activeDl.status}` : '',
    qs.pausedDl ? `${qs.pausedDl.id}:${qs.pausedDl.status}` : '',
    qs.comfyOnline,
    qs.comfyReady,
    qs.comfyCanStart,
    qs.comfyMissing,
    qs.comfyStarting,
    qs.reqMissingGb,
    qs.llmMissingGb,
    qs.lowVram,
    qs.uvOk,
    trayIpcAvailable,
  ]);
  if (sig === lastQuickSetupSig && !card.classList.contains('hidden')) {
    patchQuickSetupProgress(qs);
    return;
  }
  lastQuickSetupSig = sig;
  card.classList.remove('hidden');

  const modelsRejected = qs.comfyOnline && qs.comfyMissing === 'missing_models';
  const modelsReady = qs.reqReadyCount >= 3 && !modelsRejected;
  const doneCount =
    (qs.comfyInstalled ? 1 : 0) +
    (modelsReady ? 1 : 0) +
    (qs.comfyReady ? 1 : 0);

  // Step 1: Engines
  const s1Cls = qs.comfyInstalled ? 'is-done' : 'is-active';
  const s1Badge = qs.comfyJob?.status === 'running'
    ? '<span class="fs-qs-badge is-active">Installing…</span>'
    : qs.llmJob?.status === 'running'
      ? '<span class="fs-qs-badge is-active">Installing LLM…</span>'
      : qs.comfyInstalled
        ? '<span class="fs-qs-badge is-ok">Ready</span>'
        : qs.comfyNeedsQwen21
          ? '<span class="fs-qs-badge is-missing">Update Needed</span>'
          : '<span class="fs-qs-badge is-missing">Needed</span>';
  let s1Body = '';
  if (qs.runningEnvJob) {
    const job = qs.runningEnvJob;
    const pct = Math.max(0, Math.min(100, Number(job.pct || 0)));
    s1Body = `
      <div class="fs-qs-progress">
        <div class="flex items-center justify-between gap-2 text-[10.5px] font-mono">
          <span id="qs-env-meta" class="text-[var(--fs-mut)] truncate">${esc(formatEnvJobProgress(job))}</span>
          <span id="qs-env-pct" class="text-[var(--fs-mut)] shrink-0">${Math.round(pct)}%</span>
        </div>
        <div class="fs-dl-bar"><div id="qs-env-fill" class="fs-dl-fill" style="width: ${pct}%;"></div></div>
      </div>
      <div class="fs-qs-actions">
        <button type="button" data-action="env-cancel-install" data-target="${esc(job.target)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2.5">Cancel</button>
      </div>
    `;
  } else if (!qs.comfyInstalled) {
    const isErr = qs.comfyJob?.status === 'error';
    const errHtml = isErr
      ? `<div class="text-[11px] font-mono text-rose-400">${esc(formatEnvJobProgress(qs.comfyJob))}</div>`
      : '';
    const hintText = qs.comfyNeedsQwen21
      ? 'ComfyUI is missing native Qwen 2.1 nodes (TextEncodeQwenImage21). Update ComfyUI or browse to a newer folder.'
      : 'Installs isolated Python 3.12 + PyTorch + ComfyUI into the app directory.';
    if (!qs.comfyNeedsQwen21 && !isErr && qs.reqMissingSlots.length > 0) {
      const totalCoreGb = (6.0 + Number(qs.reqMissingGb || 0)).toFixed(1);
      s1Body = `
        <p class="fs-qs-hint">Installs ComfyUI runtime and queues required Qwen 2.1 models (~${esc(totalCoreGb)} GB total).</p>
        <div class="fs-qs-actions">
          <button type="button" data-action="setup-install-core" ${qs.uvOk ? '' : 'disabled title="uv.exe not found — Browse to an existing folder"'} class="btn btn-sm btn-primary text-xs !h-7 !px-3">Install Core Setup (~${esc(totalCoreGb)} GB)</button>
          <button type="button" data-action="env-install-comfy" ${qs.uvOk ? '' : 'disabled title="uv.exe not found — Browse to an existing folder"'} class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">ComfyUI Only</button>
          <button type="button" data-action="env-browse-comfy" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Browse existing</button>
        </div>
      `;
    } else {
      const btnLabel = isErr ? 'Retry Install' : qs.comfyNeedsQwen21 ? 'Update ComfyUI' : 'Install ComfyUI';
      s1Body = `
        <p class="fs-qs-hint">${hintText}</p>
        ${errHtml}
        <div class="fs-qs-actions">
          <button type="button" data-action="env-install-comfy" ${qs.uvOk ? '' : 'disabled title="uv.exe not found — Browse to an existing folder"'} class="btn btn-sm btn-primary text-xs !h-7 !px-3">${btnLabel}</button>
          <button type="button" data-action="env-browse-comfy" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Browse existing</button>
        </div>
      `;
    }
  } else if (!qs.llmInstalled) {
    const vramWarn = qs.lowVram
      ? `<div class="fs-qs-vram-warn">GPU has ${(qs.vramMb / 1024).toFixed(1)} GB VRAM — 4–6 GB profile runs optional AI Enhancer on CPU (0 MB VRAM; slower prompt rewrite).</div>`
      : '';
    const isLlmErr = qs.llmJob?.status === 'error';
    const llmErrHtml = isLlmErr
      ? `<div class="text-[11px] font-mono text-rose-400">${esc(formatEnvJobProgress(qs.llmJob))}</div>`
      : '';
    const engineEstGb = qs.vramMb > 0 && qs.vramMb < 5000 ? 0.04 : 0.6;
    const totalLlmGb = (engineEstGb + Number(qs.llmMissingGb || 0)).toFixed(1);
    const hasMissingLlmModels = qs.llmMissingSlots.length > 0;
    s1Body = `
      <p class="fs-qs-hint">ComfyUI engine is installed. You can optionally add AI Prompt Enhancer (llama.cpp + Qwen3-VL 4B).</p>
      ${vramWarn}
      ${llmErrHtml}
      <div class="fs-qs-actions">
        ${hasMissingLlmModels ? `<button type="button" data-action="setup-install-llm-bundle" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">+ Install AI Enhancer (~${esc(totalLlmGb)} GB)</button>` : ''}
        <button type="button" data-action="env-install-llm" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">${isLlmErr ? 'Retry llama.cpp Install' : hasMissingLlmModels ? 'llama.cpp Only' : '+ Install llama.cpp (Optional)'}</button>
      </div>
    `;
  } else {
    s1Body = '<p class="fs-qs-hint">ComfyUI and llama.cpp engines are installed.</p>';
  }

  // Step 2: Required Models
  const s2Cls = modelsReady ? 'is-done' : qs.comfyInstalled ? 'is-active' : '';
  const s2Badge = qs.activeDl
    ? '<span class="fs-qs-badge is-active">Downloading</span>'
    : modelsRejected
      ? '<span class="fs-qs-badge is-missing">Models Missing</span>'
      : modelsReady
        ? '<span class="fs-qs-badge is-ok">3 / 3 Ready</span>'
        : `<span class="fs-qs-badge ${qs.comfyInstalled ? 'is-missing' : 'is-wait'}">${qs.reqReadyCount} / 3 Ready</span>`;
  let s2Body = '';
  if (qs.activeDl) {
    const dl = qs.activeDl;
    const pct = Math.max(0, Math.min(100, Number(dl.pct || 0)));
    const bytesTxt = formatDownloadBytes(dl);
    const fillClass = dl.status === 'pausing' ? 'is-paused' : dl.status === 'cancelling' ? 'is-error' : '';
    const canAct = dl.status === 'downloading' || dl.status === 'queued';
    s2Body = `
      <div class="fs-qs-progress">
        <div id="qs-dl-file" class="text-[11px] font-medium text-[var(--fs-text-hi)] truncate">${esc(dl.label || dl.filename)}</div>
        <div class="flex items-center justify-between gap-2 text-[10.5px] font-mono">
          <span id="qs-dl-meta" class="text-[var(--fs-mut)] truncate">${esc(formatDownloadMeta(dl))}</span>
          <span id="qs-dl-stats" class="text-[var(--fs-mut)] shrink-0">${esc(bytesTxt)}</span>
        </div>
        <div class="fs-dl-bar"><div id="qs-dl-fill" class="fs-dl-fill ${fillClass}" style="width: ${pct}%;"></div></div>
      </div>
      <div class="fs-qs-actions">
        ${canAct ? `<button type="button" data-action="model-download-pause" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pause</button>` : ''}
        ${dl.status !== 'cancelling' ? `<button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2.5">Cancel</button>` : ''}
        <button type="button" data-action="settings-jump" data-section="models" class="btn btn-sm btn-ghost text-xs !h-7 btn-compact">Details →</button>
      </div>
    `;
  } else if (!qs.comfyInstalled && !qs.pausedDl) {
    s2Body = `
      <p class="fs-qs-hint">Requires Qwen 2.1 UNET, Qwen3-VL CLIP, and VAE (~${esc(qs.reqMissingGb)} GB).</p>
      <div class="fs-qs-actions">
        <button type="button" disabled title="Install ComfyUI in Step 1 first" class="btn btn-sm btn-secondary text-xs !h-7 !px-3">Download Required Pack (~${esc(qs.reqMissingGb)} GB)</button>
        <button type="button" data-action="settings-jump" data-section="models" class="btn btn-sm btn-ghost text-xs !h-7 btn-compact">Customize →</button>
      </div>
    `;
  } else if (qs.pausedDl) {
    const dl = qs.pausedDl;
    s2Body = `
      <p class="fs-qs-hint">${dl.status === 'error' ? 'Download failed' : 'Download paused'}: ${esc(dl.label || dl.filename)}</p>
      <div class="fs-qs-actions">
        <button type="button" data-action="model-download-resume" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-primary text-xs !h-7 !px-3">${dl.status === 'error' && !(Number(dl.downloaded_bytes || 0) > 0) ? 'Retry' : 'Resume'}</button>
        <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2.5">Cancel</button>
        <button type="button" data-action="settings-jump" data-section="models" class="btn btn-sm btn-ghost text-xs !h-7 btn-compact">Customize →</button>
      </div>
    `;
  } else if (qs.reqMissingSlots.length > 0) {
    s2Body = `
      <p class="fs-qs-hint">Queues missing Qwen 2.1 UNET, CLIP, and VAE (~${esc(qs.reqMissingGb)} GB) using your VRAM profile.</p>
      <div class="fs-qs-actions">
        <button type="button" data-action="setup-download-required" class="btn btn-sm btn-primary text-xs !h-7 !px-3">Download Required Pack (~${esc(qs.reqMissingGb)} GB)</button>
        <button type="button" data-action="settings-jump" data-section="models" class="btn btn-sm btn-ghost text-xs !h-7 btn-compact">Customize →</button>
      </div>
    `;
  } else if (modelsReady && qs.llmInstalled && qs.llmMissingSlots.length > 0) {
    s2Body = `
      <p class="fs-qs-hint">Required Qwen 2.1 models are ready. Add prompt enhancer GGUF + MMProj?</p>
      <div class="fs-qs-actions">
        <button type="button" data-action="setup-download-llm-pack" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">+ Enhancer Models (~${esc(qs.llmMissingGb)} GB)</button>
        <button type="button" data-action="settings-jump" data-section="models" class="btn btn-sm btn-ghost text-xs !h-7 btn-compact">Models →</button>
      </div>
    `;
  } else if (modelsReady && !qs.llmInstalled && qs.llmMissingSlots.length > 0) {
    const engineEstGb = qs.vramMb > 0 && qs.vramMb < 5000 ? 0.04 : 0.6;
    const totalLlmGb = (engineEstGb + Number(qs.llmMissingGb || 0)).toFixed(1);
    s2Body = `
      <p class="fs-qs-hint">Required Qwen 2.1 models are ready. Optional: add AI Prompt Enhancer (llama.cpp + models)?</p>
      <div class="fs-qs-actions">
        <button type="button" data-action="setup-install-llm-bundle" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">+ Install AI Enhancer (~${esc(totalLlmGb)} GB)</button>
        <button type="button" data-action="settings-jump" data-section="models" class="btn btn-sm btn-ghost text-xs !h-7 btn-compact">Models →</button>
      </div>
    `;
  } else {
    s2Body = `
      <p class="fs-qs-hint">${modelsRejected ? 'Check that ComfyUI can see the configured model paths.' : 'All required Qwen 2.1 models are installed and active.'}</p>
      <div class="fs-qs-actions">
        <button type="button" data-action="settings-jump" data-section="models" class="btn btn-sm btn-ghost text-xs !h-7 btn-compact">Manage in Models →</button>
      </div>
    `;
  }

  // Step 3: Launch
  const s3Ready = qs.comfyCanStart;
  const s3Cls = qs.comfyReady ? 'is-done' : (qs.comfyOnline || s3Ready) ? 'is-active' : '';
  const s3Badge = qs.comfyReady
    ? '<span class="fs-qs-badge is-ok">Ready</span>'
    : qs.comfyOnline
      ? '<span class="fs-qs-badge is-missing">Setup Required</span>'
      : qs.comfyStarting
        ? '<span class="fs-qs-badge is-active">Starting…</span>'
        : s3Ready
          ? '<span class="fs-qs-badge is-active">Ready to Start</span>'
          : '<span class="fs-qs-badge is-wait">Waiting</span>';
  let s3Body = '';
  if (qs.comfyReady) {
    s3Body = `
      <p class="fs-qs-hint">ComfyUI is running and connected. You are ready to edit images.</p>
      <div class="fs-qs-actions">
        <button type="button" data-action="switch-tab" data-tab="qwen" class="btn btn-sm btn-primary text-xs !h-7 !px-3">Open Qwen Edit →</button>
      </div>
    `;
  } else if (qs.comfyOnline) {
    s3Body = `<p class="fs-qs-hint">${esc(getComfyReadinessMessage() || 'Checking Qwen 2.1 readiness…')}</p>`;
  } else if (qs.comfyStarting) {
    s3Body = `
      <p class="fs-qs-hint">Launching ComfyUI backend — waiting for API readiness…</p>
      <div class="fs-qs-actions">
        <button type="button" disabled class="btn btn-sm btn-secondary text-xs !h-7 !px-3">Starting ComfyUI…</button>
      </div>
    `;
  } else if (s3Ready) {
    const startDisabled = trayIpcAvailable ? '' : 'disabled title="Requires system tray (start_studio.bat)"';
    s3Body = `
      <p class="fs-qs-hint">${trayIpcAvailable ? esc(getComfyReadinessMessage()) : 'Launch via start_studio.bat to control services from the tray.'}</p>
      <div class="fs-qs-actions">
        <button type="button" data-action="svc-action" data-svc="comfy" data-svc-act="start" ${startDisabled} class="btn btn-sm btn-primary text-xs !h-7 !px-3">Start ComfyUI</button>
      </div>
    `;
  } else {
    s3Body = `
      <p class="fs-qs-hint">${esc(getComfyReadinessMessage() || 'Checking ComfyUI setup…')}</p>
      <div class="fs-qs-actions">
        <button type="button" disabled class="btn btn-sm btn-secondary text-xs !h-7 !px-3">Start ComfyUI</button>
      </div>
    `;
  }

  const dismissBtn = doneCount >= 3
    ? `<button type="button" data-action="quick-setup-dismiss" class="fs-onboarding-close" title="Dismiss Quick Setup" aria-label="Dismiss">&times;</button>`
    : '';

  card.innerHTML = `
    <div class="fs-qs-head">
      <div>
        <p class="fs-sec !m-0">Quick Setup</p>
        <p class="text-[11px] text-[var(--fs-mut)] m-0 mt-0.5">Complete these 3 steps to start generating with Qwen Image 2.1</p>
      </div>
      <div class="flex items-center gap-2 shrink-0">
        <span class="fs-qs-pill">${doneCount} / 3 complete</span>
        ${dismissBtn}
      </div>
    </div>
    <div class="fs-qs-steps">
      <div class="fs-qs-step ${s1Cls}">
        <div class="fs-qs-step-top">
          <div class="fs-qs-step-title-row">
            <span class="fs-qs-step-num">${qs.comfyInstalled ? '✓' : '1'}</span>
            <span class="text-xs font-semibold text-[var(--fs-text-hi)]">Engines</span>
          </div>
          ${s1Badge}
        </div>
        ${s1Body}
      </div>
      <div class="fs-qs-step ${s2Cls}">
        <div class="fs-qs-step-top">
          <div class="fs-qs-step-title-row">
            <span class="fs-qs-step-num">${modelsReady ? '✓' : '2'}</span>
            <span class="text-xs font-semibold text-[var(--fs-text-hi)]">Required Models</span>
          </div>
          ${s2Badge}
        </div>
        ${s2Body}
      </div>
      <div class="fs-qs-step ${s3Cls}">
        <div class="fs-qs-step-top">
          <div class="fs-qs-step-title-row">
            <span class="fs-qs-step-num">${qs.comfyReady ? '✓' : '3'}</span>
            <span class="text-xs font-semibold text-[var(--fs-text-hi)]">Launch</span>
          </div>
          ${s3Badge}
        </div>
        ${s3Body}
      </div>
    </div>
  `;
}

function syncEnvPolling() {
  const anyRunning =
    envJobsMap.get('comfy')?.status === 'running' ||
    envJobsMap.get('llm')?.status === 'running' ||
    lastEnvStatus?.jobs?.comfy?.status === 'running' ||
    lastEnvStatus?.jobs?.llm?.status === 'running';

  if (anyRunning && !envPollTimer) {
    envPollTimer = setInterval(() => {
      loadEnvStatus().catch(() => {});
    }, 1500);
  } else if (!anyRunning && envPollTimer) {
    clearInterval(envPollTimer);
    envPollTimer = null;
  }
}

export async function loadEnvStatus() {
  if (envStatusInFlight) return envStatusInFlight;
  envStatusInFlight = (async () => {
    try {
      const data = await apiFetch('/api/env/status');
      if (data?.jobs) {
        for (const k of ['comfy', 'llm']) {
          const nextJob = data.jobs[k];
          if (!nextJob) continue;
          const prevJob = envJobsMap.get(k);
          if (prevJob?.status === 'running' && nextJob.status !== 'running') {
            onEnvInstallEvent(nextJob);
          } else {
            envJobsMap.set(k, nextJob);
          }
        }
      }
      renderEnvStatus(data);
      return data;
    } catch (err) {
      console.error('[env status]', err);
      return null;
    } finally {
      envStatusInFlight = null;
    }
  })();
  return envStatusInFlight;
}

export function onEnvInstallEvent(job) {
  if (!job || !job.target) return;
  const prev = envJobsMap.get(job.target);
  envJobsMap.set(job.target, job);
  if (lastEnvStatus) {
    lastEnvStatus.jobs = { ...(lastEnvStatus.jobs || {}), [job.target]: job };
  }
  renderEnvStatus();

  if (job.status === 'done' && prev?.status !== 'done') {
    showToast(`${job.target === 'comfy' ? 'ComfyUI' : 'llama.cpp'} installed successfully`, 'ok', 3500);
    loadEnvStatus();
    loadModelsInventory({ force: true });
    loadPreflight({ autoExpandOnIssue: false, force: true });
    apiFetch('/api/config').then((cfg) => {
      if (cfg) {
        currentConfig = cfg;
        if (!state.settingsDirty) applyConfigToForm(cfg);
      }
    }).catch(() => {});
  } else if (job.status === 'error' && prev?.status !== 'error') {
    showToast(`${job.target === 'comfy' ? 'ComfyUI' : 'llama.cpp'} install failed: ${job.error || 'Unknown error'}`, 'err', 4500);
  } else if (job.status === 'cancelled' && prev?.status !== 'cancelled') {
    showToast(`Cancelled ${job.target === 'comfy' ? 'ComfyUI' : 'llama.cpp'} installation`, 'info', 2500);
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

export function onSseReconnected() {
  refreshSystemStatusOnly();
  const hasRunningEnv =
    envJobsMap.get('comfy')?.status === 'running' ||
    envJobsMap.get('llm')?.status === 'running';
  if (hasRunningEnv) {
    loadEnvStatus().catch(() => {});
  }
  const hasActiveDl = Array.from(downloadsMap.values()).some((d) =>
    ['queued', 'downloading', 'pausing', 'cancelling'].includes(d?.status)
  );
  if (hasActiveDl) {
    pollDownloadsOnce().catch(() => {});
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
    loadEnvStatus();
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

const TEXT_FORM_KEYS = new Set([
  'comfy_dir',
  'comfy_python',
  'comfy_url',
  'llm_dir',
  'llm_url',
  'comfy_extra_args',
  'output_dir',
]);

function syncNonTextControlsFromConfig(cfg) {
  if (!cfg) return;
  const lim = Number(cfg.history_limit || 0);
  setSegmentedSelected('set-retention-seg', lim);
  const fmt = (cfg.save_format || 'png').toLowerCase();
  setSegmentedSelected('set-format-seg', fmt);
  const autoComfyEl = document.getElementById('cfg-auto-comfy');
  if (autoComfyEl) autoComfyEl.checked = Boolean(cfg.auto_start_comfy);
  const autoLlmEl = document.getElementById('cfg-auto-llm');
  if (autoLlmEl) autoLlmEl.checked = Boolean(cfg.auto_start_llm);
  updateVramProfileUI(String(cfg.vram_profile || '8gb').toLowerCase());
  updateDownloadSpeedUI(cfg.download_speed_limit_mbps);
}

async function saveConfigPatch(patch, confirm = false) {
  const saveBtn = document.querySelector('[data-action="config-save"]');
  if (saveBtn) saveBtn.disabled = true;
  const prevCfg = currentConfig ? { ...currentConfig } : {};
  const touchesTextForm = Object.keys(patch || {}).some((k) => TEXT_FORM_KEYS.has(k));
  const restoreOnAbort = () => {
    if (state.settingsDirty && !touchesTextForm) {
      syncNonTextControlsFromConfig(currentConfig);
    } else {
      applyConfigToForm(currentConfig);
    }
  };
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
        return await saveConfigPatch(patch, true);
      }
      restoreOnAbort();
      return false;
    }
    if (res.config) {
      const onlyDirPatch = Object.keys(patch || {}).every((k) =>
        ['comfy_dir', 'llm_dir', 'output_dir', 'confirm'].includes(k),
      );
      if (!state.settingsDirty) {
        applyConfigToForm(res.config);
      } else if (onlyDirPatch) {
        currentConfig = { ...res.config };
        if ('comfy_dir' in patch) {
          const el = document.getElementById('cfg-comfy-dir');
          if (el) el.value = res.config.comfy_dir || '';
        }
        if ('llm_dir' in patch) {
          const el = document.getElementById('cfg-llm-dir');
          if (el) el.value = res.config.llm_dir || '';
        }
        if ('output_dir' in patch) {
          const el = document.getElementById('cfg-output-dir');
          if (el) el.value = res.config.output_dir || '';
        }
      } else {
        currentConfig = { ...res.config };
        syncNonTextControlsFromConfig(res.config);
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
    loadPreflight({ autoExpandOnIssue: false, force: true });
    loadEnvStatus();
    loadModelsInventory({ force: true });
    return true;
  } catch (err) {
    restoreOnAbort();
    showToast(`Failed to save config: ${err.message}`, 'err', 4000);
    return false;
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
  if (!forcePrompt && state.system?.llm_online === true) {
    return { ready: true };
  }

  let sysStatus = state.system;
  try {
    const st = await apiFetch('/api/system/status');
    renderSystemStats(st);
    sysStatus = st;
    if (!forcePrompt && st?.llm_online === true) {
      return { ready: true };
    }
  } catch (_) {}

  if (!sysStatus?.llm_online && sysStatus?.llm_ready === false) {
    const missingEngine = sysStatus.llm_missing === 'missing_engine';
    const goToSetup = await showConfirmModal({
      kicker: missingEngine ? 'LLM Sidecar Not Installed' : 'LLM Model Missing',
      title: missingEngine ? 'llama.cpp is not installed' : 'LLM model file not found',
      message: missingEngine
        ? `The optional llama.cpp engine is not installed yet, so LLM Sidecar cannot start to ${actionLabel}. Install llama.cpp in Settings → Engines & GPU, or disable Auto-enhance.`
        : `The LLM Sidecar GGUF / MMProj model files are not downloaded yet, so the sidecar cannot start to ${actionLabel}. Download them in Settings → Models, or disable Auto-enhance.`,
      confirmLabel: missingEngine ? 'Open Engines & GPU' : 'Open Models',
      cancelLabel: 'Cancel',
      danger: false,
    });
    if (goToSetup) {
      settingsNavCb?.(missingEngine ? 'services' : 'models');
    }
    return { ready: false, cancelled: true, missing: sysStatus.llm_missing || 'missing_model' };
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

async function waitForServiceOnline(svc, { action = 'start', timeoutMs = 90000, prevError = '' } = {}) {
  const onlineKey = svc === 'comfy' ? 'comfy_online' : 'llm_online';
  const label = svc === 'comfy' ? 'ComfyUI' : 'LLM Sidecar';
  const minWaitMs = action === 'restart' ? 2000 : 0;
  const startedAt = Date.now();
  const deadline = startedAt + timeoutMs;

  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 1500));
    try {
      const st = await apiFetch('/api/system/status');
      const svcErr = st?.service_errors?.[svc] || '';
      if (svcErr && svcErr !== prevError) {
        serviceTransition[svc] = null;
        renderSystemStats(st);
        renderQuickSetupCard();
        loadPreflight({ autoExpandOnIssue: false, force: true });
        showToast(`${label} failed to start: ${svcErr}`, 'err', 5000);
        return { ready: false, error: svcErr };
      }
      if (st?.[onlineKey] && (Date.now() - startedAt) >= minWaitMs) {
        serviceTransition[svc] = null;
        renderSystemStats(st);
        renderQuickSetupCard();
        loadPreflight({ autoExpandOnIssue: false, force: true });
        if (svc === 'comfy' && st.comfy_ready !== true) {
          const error = getComfyReadinessMessage(st) || comfyReadinessMessages.readiness_unavailable;
          showToast(error, 'warn', 5000);
          return { ready: false, error };
        }
        showToast(`${label} is online`, 'ok', 2400);
        return { ready: true, status: st };
      }
      renderSystemStats(st);
    } catch (_) {}
  }

  serviceTransition[svc] = null;
  await refreshSystemStatusOnly().catch(() => {});
  renderQuickSetupCard();
  showToast(`${label} did not come online within ${Math.round(timeoutMs / 1000)}s — check Settings → Diagnostics & Advanced → Open Logs`, 'err', 5000);
  return { ready: false, error: 'timeout' };
}

export async function ensureComfyBackendOrPrompt({
  actionLabel = 'generate images',
  confirmLabel = 'Start ComfyUI',
  onStarting = null,
} = {}) {
  let sysStatus;
  try {
    sysStatus = await apiFetch('/api/system/status');
    renderSystemStats(sysStatus);
  } catch (_) {
    return { ready: false, error: comfyReadinessMessages.readiness_unavailable };
  }
  if (sysStatus?.comfy_online === true && sysStatus.comfy_ready === true) {
    return { ready: true };
  }

  if (sysStatus?.comfy_ready !== true) {
    const goToSetup = await showConfirmModal({
      kicker: 'Qwen 2.1 Setup',
      title: 'Qwen is unavailable',
      message: getComfyReadinessMessage(sysStatus) || comfyReadinessMessages.readiness_unavailable,
      confirmLabel: 'Open Setup',
      cancelLabel: 'Cancel',
      danger: false,
    });
    if (goToSetup) {
      settingsNavCb?.(sysStatus?.comfy_missing === 'missing_models' ? 'models' : 'services');
    }
    return { ready: false, cancelled: true, missing: sysStatus?.comfy_missing };
  }

  const confirmed = await showConfirmModal({
    kicker: 'ComfyUI Offline',
    title: 'Start ComfyUI?',
    message: `ComfyUI backend is currently stopped. Start it now to ${actionLabel}?`,
    confirmLabel,
    cancelLabel: 'Cancel',
    danger: false,
  });
  if (!confirmed) {
    return { ready: false, cancelled: true };
  }

  serviceTransition.comfy = 'starting';
  renderQuickSetupCard();
  try {
    await apiFetch('/api/system/service/comfy/start', { method: 'POST' });
  } catch (err) {
    serviceTransition.comfy = null;
    renderQuickSetupCard();
    if (err.status === 503) {
      showToast('Tray IPC unavailable — start ComfyUI manually via start_studio.bat / Settings', 'warn', 4500);
    } else {
      showToast(`Failed to start ComfyUI: ${err.message}`, 'err', 4000);
    }
    return { ready: false, error: err.message };
  }

  onStarting?.();
  return await waitForServiceOnline('comfy', { action: 'start', timeoutMs: 90000 });
}

async function handleServiceAction(svc, action) {
  if (serviceTransition[svc]) return;
  const label = svc === 'comfy' ? 'ComfyUI' : 'LLM Sidecar';
  const prevErr = lastPreflightData?.service_errors?.[svc] || '';
  serviceTransition[svc] = action === 'restart' ? 'restarting' : action === 'start' ? 'starting' : 'stopping';
  serviceTransitionSawDown[svc] = false;
  if (state.system) renderSystemStats({ ...state.system });
  renderQuickSetupCard();

  try {
    await apiFetch(`/api/system/service/${encodeURIComponent(svc)}/${encodeURIComponent(action)}`, { method: 'POST' });
    if (action === 'restart' && svc === 'llm') {
      pendingRestartServices.llm = false;
      renderRestartBanner();
    }
    if (action === 'start' || action === 'restart') {
      showToast(`${label}: ${action === 'restart' ? 'restarting' : 'starting'}…`, 'info', 2500);
      await waitForServiceOnline(svc, { action, timeoutMs: 90000, prevError: prevErr });
    } else {
      showToast(`${label}: stop requested via tray`, 'ok', 2200);
      setTimeout(async () => {
        serviceTransition[svc] = null;
        await refreshSystemStatusOnly().catch(() => {});
        renderQuickSetupCard();
        loadPreflight({ autoExpandOnIssue: false });
      }, 1500);
    }
  } catch (err) {
    serviceTransition[svc] = null;
    if (state.system) renderSystemStats({ ...state.system });
    renderQuickSetupCard();
    if (err.status === 503) {
      showToast('Tray IPC unavailable — launch via start_studio.bat / fs_tray.py', 'warn', 4500);
    } else {
      showToast(`Service ${action} failed: ${err.message}`, 'err', 4000);
    }
  }
}

export async function handleSettingsAction(action, el, ev) {
  switch (action) {
    case 'settings-nav':
      switchSettingsSection(el?.dataset?.section || 'services');
      return;

    case 'settings-jump': {
      const sec = el?.dataset?.section || 'models';
      switchSettingsSection(sec);
      if (sec === 'models' && el?.dataset?.modelFilter) {
        applyModelsFilter(el.dataset.modelFilter);
      }
      return;
    }

    case 'models-filter':
      applyModelsFilter(el?.dataset?.filter || 'all');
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

    case 'browse-dir': {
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

    case 'set-custom-dl-slot': {
      const slot = el?.dataset?.value || 'llm_model';
      if (CUSTOM_DL_SLOT_LABELS[slot]) {
        customDownloadSlot = slot;
        closeAllDropdowns();
        setDropdownSelected('select-set-custom-dl-slot', slot, 'set-custom-dl-slot-val', CUSTOM_DL_SLOT_LABELS[slot]);
        syncCustomDownloadAvailability();
      }
      return;
    }

    case 'models-refresh':
      if (el) el.disabled = true;
      try {
        const [, , preflight] = await Promise.all([
          loadEnvStatus(),
          loadModelsInventory({ force: true }),
          loadPreflight({ autoExpandOnIssue: false, force: true }),
          refreshSystemStatusOnly(),
        ]);
        if (preflight?.summary?.ready) {
          showToast('Environment & models ready', 'ok', 2200);
        } else {
          showToast('Environment & models refreshed', 'ok', 1800);
        }
      } finally {
        if (el) el.disabled = false;
      }
      return;

    case 'env-install-comfy':
    case 'env-install-llm': {
      const target = action === 'env-install-comfy' ? 'comfy' : 'llm';
      if (el) el.disabled = true;
      try {
        const res = await apiFetch(`/api/env/install/${target}`, { method: 'POST', json: {} });
        if (res?.job) {
          onEnvInstallEvent(res.job);
          showToast(`Started ${target === 'comfy' ? 'ComfyUI' : 'llama.cpp'} installation`, 'info', 2400);
        }
      } catch (err) {
        showToast(`Install failed: ${err.message}`, 'err', 4200);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'env-cancel-install': {
      const target = el?.dataset?.target;
      if (!target) return;
      if (el) el.disabled = true;
      try {
        const res = await apiFetch(`/api/env/install/${encodeURIComponent(target)}/cancel`, { method: 'POST' });
        if (res?.job) onEnvInstallEvent(res.job);
      } catch (err) {
        showToast(`Cancel failed: ${err.message}`, 'err', 3200);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'env-browse-comfy':
    case 'env-browse-llm': {
      if (browseInFlight) {
        showToast('Folder picker is already open — check your taskbar or Alt+Tab', 'info', 2600);
        return;
      }
      const cfgKey = action === 'env-browse-comfy' ? 'comfy_dir' : 'llm_dir';
      browseInFlight = true;
      if (el) el.disabled = true;
      try {
        const cur = currentConfig?.[cfgKey] || '';
        const res = await apiFetch('/api/system/browse-dir', {
          method: 'POST',
          json: { initial_dir: cur },
        });
        if (res?.path) {
          await saveConfigPatch({ [cfgKey]: res.path });
        }
      } catch (err) {
        showToast(`Browse failed: ${err.message}`, 'err', 3500);
      } finally {
        browseInFlight = false;
        if (el) el.disabled = false;
      }
      return;
    }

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
      const prevVal = currentConfig?.[slotMeta.config_key] || '';
      const saved = await saveConfigPatch({ [slotMeta.config_key]: val });
      if (saved && slotId === 'unet') {
        await apiFetch('/api/ui-settings', { method: 'PUT', json: { model: val } }).catch(() => {});
      }
      if (saved && group === 'llm' && state.system?.llm_online && val !== prevVal) {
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
        const catItem = Array.isArray(lastInventory?.catalog)
          ? lastInventory.catalog.find((c) => c.id === catId)
          : null;
        const slotObj = catItem ? lastInventory?.slots?.[catItem.slot] : null;
        const autoActivate = !(slotObj && slotObj.active_exists);
        const res = await apiFetch('/api/models/download', {
          method: 'POST',
          json: { catalog_id: catId, activate: autoActivate },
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
        const slotObj = lastInventory?.slots?.[customDownloadSlot];
        const autoActivate = !(slotObj && slotObj.active_exists);
        const res = await apiFetch('/api/models/download', {
          method: 'POST',
          json: {
            custom_url: urlVal,
            slot: customDownloadSlot,
            filename: fnameVal || null,
            activate: autoActivate,
          },
        });
        if (res?.download) {
          if (urlInp) urlInp.value = '';
          if (fnameInp) fnameInp.value = '';
          if (upsertDownload(res.download)) {
            renderDownloadsList();
            if (lastInventory) renderModelsTab(lastInventory);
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

    case 'model-downloads-toggle': {
      downloadsExpanded = !downloadsExpanded;
      renderDownloadsList();
      return;
    }

    case 'model-download-pause': {
      ev?.stopPropagation();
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

    case 'model-download-cancel': {
      ev?.stopPropagation();
      const dlId = el?.dataset?.dlId;
      if (!dlId) return;
      const cur = downloadsMap.get(dlId);
      if ((cur?.downloaded_bytes || 0) > 0) {
        const ok = await showConfirmModal({
          title: 'Cancel download?',
          message: `Stop downloading "${cur?.filename || 'this model'}" and delete its partial (.part) file?`,
          confirmLabel: 'Cancel & Delete',
          kicker: 'Cancel Download',
          danger: true,
        });
        if (!ok) return;
      }
      if (el) {
        el.disabled = true;
        el.textContent = 'Cancelling…';
      }
      try {
        const res = await apiFetch(`/api/models/download/${encodeURIComponent(dlId)}/cancel`, { method: 'POST' });
        if (res?.download) {
          upsertDownload(res.download);
          renderDownloadsList();
          if (lastInventory) renderModelsTab(lastInventory);
          if (res.download.status === 'cancelled') {
            showToast(`Cancelled download: ${res.download.filename || 'model'}`, 'info', 2500);
            loadModelsInventory({ force: true });
          }
          syncDownloadPolling();
        }
      } catch (err) {
        showToast(`Cancel failed: ${err.message}`, 'err', 3000);
        if (el) {
          el.disabled = false;
          el.textContent = 'Cancel';
        }
      }
      return;
    }

    case 'model-partial-discard': {
      ev?.stopPropagation();
      const catId = el?.dataset?.catalogId;
      if (!catId) return;
      const catItem = Array.isArray(lastInventory?.catalog)
        ? lastInventory.catalog.find((c) => c.id === catId)
        : null;
      const ok = await showConfirmModal({
        title: 'Discard partial download?',
        message: `Delete partial (.part) file for "${catItem?.filename || catId}" from disk?`,
        confirmLabel: 'Delete Partial',
        kicker: 'Discard Partial Download',
        danger: true,
      });
      if (!ok) return;
      if (el) el.disabled = true;
      try {
        await apiFetch(`/api/models/catalog/${encodeURIComponent(catId)}/discard-partial`, { method: 'POST' });
        showToast('Partial download deleted', 'info', 2400);
        await loadModelsInventory({ force: true });
      } catch (err) {
        showToast(`Discard failed: ${err.message}`, 'err', 3000);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'model-download-resume': {
      ev?.stopPropagation();
      const dlId = el?.dataset?.dlId;
      const old = dlId ? downloadsMap.get(dlId) : null;
      if (!old) return;
      if (el) el.disabled = true;
      try {
        const isSam = old.catalog_id === 'sam2_tiny' || old.catalog_id === 'sam2_base_plus';
        const samVariant = old.catalog_id === 'sam2_base_plus' ? 'sam2.1-base-plus' : 'sam2.1-tiny';
        const res = isSam
          ? await apiFetch('/api/models/sam/download', { method: 'POST', json: { variant: samVariant } })
          : await apiFetch('/api/models/download', {
              method: 'POST',
              json: old.catalog_id
                ? { catalog_id: old.catalog_id, activate: old.activate }
                : { custom_url: old.url, slot: old.slot, filename: old.filename, activate: old.activate },
            });
        if (res?.download) {
          if (dlId && res.download.id !== dlId) downloadsMap.delete(dlId);
          upsertDownload(res.download);
          renderDownloadsList();
          if (lastInventory) renderModelsTab(lastInventory);
          syncDownloadPolling();
        }
      } catch (err) {
        showToast(`Resume failed: ${err.message}`, 'err', 3500);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'quick-setup-dismiss':
      quickSetupManualDismissed = true;
      renderQuickSetupCard();
      return;

    case 'setup-install-core': {
      if (el) el.disabled = true;
      try {
        const comfy = lastEnvStatus?.comfy || {};
        const comfyInstalled = Boolean(comfy.installed && comfy.python_ok && comfy.has_qwen21 !== false);
        const comfyJob = envJobsMap.get('comfy') || lastEnvStatus?.jobs?.comfy || null;
        if (!comfyInstalled && comfyJob?.status !== 'running') {
          const envRes = await apiFetch('/api/env/install/comfy', { method: 'POST', json: {} });
          if (envRes?.job) onEnvInstallEvent(envRes.job);
        }
        const packRes = await apiFetch('/api/models/download-pack', {
          method: 'POST',
          json: { pack: 'required' },
        });
        const dls = Array.isArray(packRes?.downloads) ? packRes.downloads : [];
        for (const dl of dls) upsertDownload(dl);
        renderDownloadsList();
        if (lastInventory) renderModelsTab(lastInventory);
        syncDownloadPolling();
        renderQuickSetupCard();
        showToast(
          dls.length > 0
            ? `Started Core Setup (ComfyUI + ${dls.length} required model download(s))`
            : 'Started ComfyUI installation',
          'info',
          3000,
        );
      } catch (err) {
        showToast(`Core Setup failed: ${err.message}`, 'err', 4500);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'setup-install-llm-bundle': {
      if (el) el.disabled = true;
      try {
        const llm = lastEnvStatus?.llm || {};
        const llmJob = envJobsMap.get('llm') || lastEnvStatus?.jobs?.llm || null;
        if (!llm.installed && llmJob?.status !== 'running') {
          const envRes = await apiFetch('/api/env/install/llm', { method: 'POST', json: {} });
          if (envRes?.job) onEnvInstallEvent(envRes.job);
        }
        const packRes = await apiFetch('/api/models/download-pack', {
          method: 'POST',
          json: { pack: 'llm' },
        });
        const dls = Array.isArray(packRes?.downloads) ? packRes.downloads : [];
        for (const dl of dls) upsertDownload(dl);
        renderDownloadsList();
        if (lastInventory) renderModelsTab(lastInventory);
        syncDownloadPolling();
        renderQuickSetupCard();
        showToast(
          dls.length > 0
            ? `Started AI Enhancer install (llama.cpp + ${dls.length} model download(s))`
            : 'Started llama.cpp installation',
          'info',
          3000,
        );
      } catch (err) {
        showToast(`AI Enhancer install failed: ${err.message}`, 'err', 4500);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'setup-download-required':
    case 'setup-download-llm-pack': {
      const pack = action === 'setup-download-llm-pack' ? 'llm' : 'required';
      if (el) el.disabled = true;
      try {
        const res = await apiFetch('/api/models/download-pack', {
          method: 'POST',
          json: { pack },
        });
        const dls = Array.isArray(res?.downloads) ? res.downloads : [];
        const skipped = Array.isArray(res?.skipped) ? res.skipped : [];
        const activatedCnt = skipped.filter((s) => s?.reason === 'activated_existing').length;
        const prevUnet = currentConfig?.comfy_unet || '';
        let added = 0;
        for (const dl of dls) {
          if (upsertDownload(dl)) added += 1;
        }
        if (added > 0) {
          renderDownloadsList();
          if (lastInventory) renderModelsTab(lastInventory);
        }
        syncDownloadPolling();
        if (dls.length === 0 || activatedCnt > 0) {
          const [cfg] = await Promise.all([
            apiFetch('/api/config').catch(() => null),
            loadModelsInventory({ force: true }),
            loadPreflight({ autoExpandOnIssue: false, force: true }),
            refreshSystemStatusOnly(),
          ]);
          if (cfg) {
            currentConfig = { ...cfg };
            if (cfg.comfy_unet && cfg.comfy_unet !== prevUnet) {
              await apiFetch('/api/ui-settings', { method: 'PUT', json: { model: cfg.comfy_unet } }).catch(() => {});
            }
          }
        } else {
          renderQuickSetupCard();
        }
        if (dls.length > 0) {
          showToast(
            `Queued ${dls.length} ${pack === 'llm' ? 'LLM enhancer' : 'required'} model download(s)`,
            'info',
            2600,
          );
        } else if (activatedCnt > 0) {
          showToast('Activated existing local model(s)', 'ok', 2400);
        } else {
          showToast('All models in this pack are already installed or queued', 'ok', 2400);
        }
      } catch (err) {
        showToast(`Pack download failed: ${err.message}`, 'err', 4500);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'model-select-sam': {
      const val = el?.dataset?.value || 'auto';
      closeAllDropdowns();
      try {
        const res = await apiFetch('/api/config', { method: 'PUT', json: { sam_variant: val } });
        if (res?.config) currentConfig = { ...res.config };
        showToast(val === 'off' ? 'SAM 2.1 disabled (Color Wand active)' : `SAM 2.1 switched to ${val}`, 'ok', 2200);
        await loadModelsInventory({ force: true });
        refreshSamAvailability();
      } catch (err) {
        showToast(`Failed to switch SAM 2.1: ${err.message}`, 'err', 3500);
      }
      return;
    }

    case 'model-download-sam': {
      const variant = el?.dataset?.variant || 'sam2.1-tiny';
      if (el) el.disabled = true;
      try {
        const res = await apiFetch('/api/models/sam/download', {
          method: 'POST',
          json: { variant },
        });
        if (res?.download) {
          upsertDownload(res.download);
          renderDownloadsList();
          if (lastInventory) renderModelsTab(lastInventory);
          syncDownloadPolling();
          showToast(`Queued ${res.download.label || variant} download`, 'info', 2200);
        }
      } catch (err) {
        showToast(`SAM download failed: ${err.message}`, 'err', 3500);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'model-delete-sam': {
      const variant = el?.dataset?.variant;
      if (!variant) return;
      const ok = await showConfirmModal({
        title: 'Delete SAM 2.1 model?',
        message: `Permanently delete "${variant}" files from disk?`,
        confirmLabel: 'Delete Files',
        kicker: 'Delete SAM 2.1 Model',
        danger: true,
      });
      if (!ok) return;
      if (el) el.disabled = true;
      try {
        await apiFetch('/api/models/sam/delete', {
          method: 'POST',
          json: { variant },
        });
        showToast(`Deleted ${variant}`, 'info', 2400);
        await loadModelsInventory({ force: true });
        refreshSamAvailability();
      } catch (err) {
        showToast(`Delete failed: ${err.message}`, 'err', 3500);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'model-delete-local': {
      const slot = el?.dataset?.slot;
      const name = el?.dataset?.name;
      if (!slot || !name) return;
      const ok = await showConfirmModal({
        title: 'Delete model file?',
        message: `Permanently delete "${name}" from disk? You will need to re-download it to use it again.`,
        confirmLabel: 'Delete File',
        kicker: 'Delete Local Model',
        danger: true,
      });
      if (!ok) return;
      if (el) el.disabled = true;
      try {
        const res = await apiFetch('/api/models/delete', {
          method: 'POST',
          json: { slot, name },
        });
        showToast(`Deleted ${res?.deleted || name}`, 'info', 2600);
        await loadModelsInventory({ force: true });
        await loadPreflight({ autoExpandOnIssue: false, force: true });
      } catch (err) {
        showToast(`Delete failed: ${err.message}`, 'err', 3500);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'model-downloads-clear': {
      ev?.stopPropagation();
      try {
        dlClearSeq += 1;
        await apiFetch('/api/models/downloads/clear', { method: 'POST' });
        for (const [k, v] of downloadsMap.entries()) {
          if (['done', 'error'].includes(v.status)) {
            downloadsMap.delete(k);
          }
        }
        renderDownloadsList();
        if (lastInventory) renderModelsTab(lastInventory);
        loadModelsInventory({ force: true });
        syncDownloadPolling();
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

    case 'preflight-dismiss-item': {
      const id = el?.dataset?.checkId;
      if (id) {
        dismissedPreflightIds.add(id);
        saveDismissedPreflightIds();
        if (lastPreflightData) renderPreflight(lastPreflightData, { autoExpandOnIssue: false });
      }
      return;
    }

    case 'preflight-restore-item': {
      const id = el?.dataset?.checkId;
      if (id) {
        dismissedPreflightIds.delete(id);
        saveDismissedPreflightIds();
        if (lastPreflightData) renderPreflight(lastPreflightData, { autoExpandOnIssue: false });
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
      setSegmentedSelected('set-retention-seg', val);
      return saveConfigPatch({ history_limit: val });
    }

    case 'select-format': {
      const val = el.dataset.value === 'webp' ? 'webp' : 'png';
      setSegmentedSelected('set-format-seg', val);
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

  const speedInp = document.getElementById('set-dl-speed-input');
  if (speedInp) {
    speedInp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        speedInp.blur();
      }
    });
    speedInp.addEventListener('change', () => commitDownloadSpeedInput());
    speedInp.addEventListener('blur', () => commitDownloadSpeedInput());
  }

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
