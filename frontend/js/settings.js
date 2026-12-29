/**
 * NoFrame Studio — Settings sidebar navigation, Models & Setup manager, and live system status.
 */
import { button, firstVisit, initWelcome, inviteTour, welcomeAction } from './setup.js';
import { apiFetch } from './api.js';
import { closeAllDropdowns, esc, showToast, showConfirmModal } from './dom.js';
import { state, setState, getLlmDisplayName } from './state.js';
import { refreshSamAvailability } from './canvas.js';

let currentConfig = null;
let trayIpcAvailable = false;
let browseInFlight = false;
let selectedVramProfile = '8gb';
let activeSection = 'services'; // services | models | storage | paths
let activeModelFilter = 'all'; // all | qwen | llm | tools
let settingsNavCb = null;
let refreshEditorModels = null;
let openModelInEditCb = null;

export function registerSettingsNavCallbacks({ onNavigateSettings, onEditor, onRefreshEditorModels, onOpenModelInEdit } = {}) {
  initWelcome(sec => sec === 'qwen' ? onEditor() : onNavigateSettings(sec), applyFolder);
  settingsNavCb = typeof onNavigateSettings === 'function' ? onNavigateSettings : null;
  refreshEditorModels = onRefreshEditorModels;
  openModelInEditCb = typeof onOpenModelInEdit === 'function' ? onOpenModelInEdit : null;
}
const PREFLIGHT_DISMISSED_KEY = 'fs_preflight_dismissed_v1';
let preflightOpen = true;
let preflightUserToggled = false;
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
let hadExplicitInitHash = false;

let lastRenderedEnvSig = '';
const serviceTransition = { comfy: null, llm: null }; // 'starting' | 'restarting' | 'stopping' | null
const serviceTransitionSeq = { comfy: 0, llm: 0 };
const serviceTransitionSawDown = { comfy: false, llm: false };

export function setInitialUrlHadHash(flag) {
  hadExplicitInitHash = Boolean(flag);
}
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
let downloadsUserCollapsed = false;
let lastBarActionsSig = '';
let onboardingDismissed = false;
try {
  onboardingDismissed = sessionStorage.getItem('fs_onboarding_dismissed') === '1';
} catch (_) {}
const catalogSlotOverrides = new Map();

function isSlotCatalogOpen(slotId, defaultOpen) {
  if (catalogSlotOverrides.has(slotId)) {
    return Boolean(catalogSlotOverrides.get(slotId));
  }
  return Boolean(defaultOpen);
}
const downloadsMap = new Map();
const pendingRestartServices = { llm: false };
const pendingPerfRestart = { comfy: false, llm: false };
const appliedPerfBaseline = { comfy: null, llm: null };

function snapshotPerfBaseline(svc, cfg = currentConfig) {
  if (!cfg) return;
  const prof = String(cfg.vram_profile || '8gb').toLowerCase();
  const extra = String(cfg.comfy_extra_args || '').trim();
  if (svc === 'comfy') appliedPerfBaseline.comfy = { vram_profile: prof, comfy_extra_args: extra };
  else if (svc === 'llm') appliedPerfBaseline.llm = { vram_profile: prof };
}

function syncPendingPerfRestart(cfg = currentConfig) {
  if (!cfg) return;
  const prof = String(cfg.vram_profile || '8gb').toLowerCase();
  const extra = String(cfg.comfy_extra_args || '').trim();
  pendingPerfRestart.comfy = Boolean(
    state.system?.comfy_online &&
    appliedPerfBaseline.comfy &&
    (appliedPerfBaseline.comfy.vram_profile !== prof || appliedPerfBaseline.comfy.comfy_extra_args !== extra),
  );
  pendingPerfRestart.llm = Boolean(
    state.system?.llm_online &&
    appliedPerfBaseline.llm &&
    appliedPerfBaseline.llm.vram_profile !== prof,
  );
  renderRestartBanner();
}

export const SETTINGS_SECTIONS = ['services','performance','models','storage','paths'];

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
    label: '4–6 GB · Max RAM Offload',
    summary: 'Best for 4–6 GB GPUs. Maximizes RAM offload and keeps AI Enhancer on CPU so ComfyUI has all GPU memory.',
    comfy: 'Aggressive RAM offload · no model cache · 0.6 GB VRAM reserve · auto-frees idle VRAM',
    llm: 'CPU only (0 MB VRAM) · 4K context',
    clip: 'Qwen3-VL 8B W4A8 (5.9 GB, compact)',
    res: 'Up to 768 px',
    hint: 'ComfyUI: --cache-none --disable-cuda-malloc --disable-async-offload --disable-pinned-memory --reserve-vram 0.6  |  LLM: -ngl 0 --no-mmproj-offload -np 1 -c 4096',
  },
  '8gb': {
    label: '8 GB · Balanced Offload',
    summary: 'Balanced default for 8 GB GPUs. Offloads weights to RAM safely while keeping 2.5 GB VRAM headroom.',
    comfy: 'RAM offload · no model cache · 2.5 GB VRAM reserve · auto-frees idle VRAM',
    llm: 'Hybrid (6 GPU layers, vision encoder on CPU) · 4K context',
    clip: 'Qwen3-VL 8B W4A8 (5.9 GB, compact)',
    res: '768 – 1024 px',
    hint: 'ComfyUI: --cache-none --disable-cuda-malloc --disable-async-offload --disable-pinned-memory --reserve-vram 2.5  |  LLM: -ngl 6 --no-mmproj-offload -np 1 -c 4096',
  },
  '12gb': {
    label: '12 GB · VRAM Cached',
    summary: 'Faster repeat renders on 12 GB GPUs. Keeps models cached in VRAM and selects the higher-precision encoder.',
    comfy: 'Models cached in VRAM · 1.5 GB VRAM reserve',
    llm: 'Mostly GPU (16 GPU layers) · 8K context',
    clip: 'Qwen3-VL 8B INT8 (8.7 GB, higher precision)',
    res: '1024 – 1280 px',
    hint: 'ComfyUI: --reserve-vram 1.5  |  LLM: -ngl 16 -np 1 -c 8192',
  },
  '16gb+': {
    label: '16+ GB · Full GPU Speed',
    summary: 'Full GPU speed for 16 GB+ GPUs. No memory caps — both ComfyUI and AI Enhancer stay fully in VRAM.',
    comfy: 'Full GPU caching · no VRAM cap flags',
    llm: 'Full GPU (all layers) · 8K context',
    clip: 'Qwen3-VL 8B INT8 (8.7 GB, higher precision)',
    res: '1280 – 1536 px / Original',
    hint: 'ComfyUI: (no VRAM cap flags)  |  LLM: -ngl 99 -np 1 -c 8192',
  },
  custom: {
    label: 'Custom · Manual Flags',
    summary: 'No automatic ComfyUI VRAM flags — Studio launches ComfyUI using only your custom launch flags below.',
    comfy: 'Manual flags only (no automatic VRAM caps)',
    llm: 'Hybrid default (6 GPU layers) · 8K context',
    clip: 'Qwen3-VL 8B W4A8 (5.9 GB, compact)',
    res: 'Depends on your custom flags',
    hint: 'ComfyUI: (custom flags only)  |  LLM: -ngl 6 -np 1 -c 8192',
  },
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
          ? 'Install llama.cpp in Engines first'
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
  const expandDownloads = secKey === 'downloads';
  const normalized = expandDownloads ? 'models' : secKey;
  const target = SETTINGS_SECTIONS.includes(normalized) ? normalized : 'services';
  activeSection = target;
  if (expandDownloads) {
    downloadsExpanded = true;
    renderDownloadsList();
  }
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
  const saveEl = byId('settings-save-state');
  if (saveEl) {
    saveEl.textContent = dirty ? 'Unsaved changes' : 'All changes saved';
    saveEl.classList.toggle('is-dirty', Boolean(dirty));
  }
  const bar = document.getElementById('set-unsaved-bar');
  if (bar) bar.classList.toggle('hidden', !dirty);
}

function renderRestartBanner() {
  const bar = document.getElementById('set-models-restart-bar');
  const txt = document.getElementById('set-models-restart-text');
  const btnComfy = document.getElementById('btn-models-restart-comfy');
  const btnLlm = document.getElementById('btn-models-restart-llm');
  if (bar) {
    const needLlm = pendingRestartServices.llm && Boolean(state.system?.llm_online);
    if (btnComfy) btnComfy.classList.add('hidden');
    if (!needLlm) {
      bar.classList.add('hidden');
    } else {
      if (btnLlm) btnLlm.classList.remove('hidden');
      if (txt) {
        txt.textContent = 'LLM Sidecar model selection changed — restart LLM Sidecar to apply.';
      }
      bar.classList.remove('hidden');
    }
  }

  const pBar = document.getElementById('set-perf-restart-bar');
  const pTxt = document.getElementById('set-perf-restart-text');
  const pBtn = document.getElementById('btn-perf-restart');
  if (pBar) {
    const needPerfComfy = pendingPerfRestart.comfy && Boolean(state.system?.comfy_online);
    const needPerfLlm = pendingPerfRestart.llm && Boolean(state.system?.llm_online);
    if (!needPerfComfy && !needPerfLlm) {
      pBar.classList.add('hidden');
    } else {
      const who = needPerfComfy && needPerfLlm ? 'ComfyUI and LLM Sidecar' : needPerfComfy ? 'ComfyUI' : 'LLM Sidecar';
      if (pTxt) {
        pTxt.textContent = `Performance profile changed — restart ${who} to apply launch flags.`;
      }
      if (pBtn) {
        const busy = Boolean((needPerfComfy && serviceTransition.comfy) || (needPerfLlm && serviceTransition.llm));
        pBtn.textContent = busy
          ? 'Restarting…'
          : needPerfComfy && needPerfLlm
            ? 'Restart Engines'
            : needPerfComfy
              ? 'Restart ComfyUI'
              : 'Restart LLM Sidecar';
        pBtn.disabled = !trayIpcAvailable || busy;
        pBtn.title = !trayIpcAvailable
          ? 'Requires system tray (start_studio.bat / fs_tray.py)'
          : 'Restart running engine(s) via system tray';
      }
      pBar.classList.remove('hidden');
    }
  }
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
  if (stats.comfy_online === false) {
    appliedPerfBaseline.comfy = null;
    pendingPerfRestart.comfy = false;
  } else if (stats.comfy_online === true && !appliedPerfBaseline.comfy && currentConfig) {
    snapshotPerfBaseline('comfy', currentConfig);
  }
  if (stats.llm_online === false) {
    appliedPerfBaseline.llm = null;
    pendingPerfRestart.llm = false;
  } else if (stats.llm_online === true && !appliedPerfBaseline.llm && currentConfig) {
    snapshotPerfBaseline('llm', currentConfig);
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

  // Header status pills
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
    if (vramTot != null && vramTot > 0 && !lastEnvStatus?.gpu?.recommended_vram_profile) {
      const mbApprox = vramTot * 1024;
      const rec = mbApprox < 6500 ? '4gb' : mbApprox < 10500 ? '8gb' : mbApprox < 15000 ? '12gb' : '16gb+';
      updateRecommendedVramBadge(rec);
    }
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
      comfySt.className = 'text-[10.5px] font-mono text-[var(--fs-acc)]';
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
      llmSt.className = 'text-[10.5px] font-mono text-[var(--fs-acc)]';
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
  syncPendingPerfRestart();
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
  const valid = new Set(['all', 'qwen', 'loras', 'llm', 'tools']);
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
      grp.classList.toggle('hidden', target !== 'all' && g !== target);
    });
  }
}

function updateRecommendedVramBadge(profileKey) {
  const grid = document.getElementById('set-vram-profile-grid');
  if (!grid) return;
  grid.querySelectorAll('.fs-vram-card').forEach((card) => {
    const pill = card.querySelector('.fs-vram-rec-pill');
    if (!pill) return;
    pill.classList.toggle('hidden', card.dataset.value !== profileKey);
  });
}

function updateVramProfileUI(profile) {
  const key = VRAM_PROFILE_META[profile] ? profile : '8gb';
  selectedVramProfile = key;
  const meta = VRAM_PROFILE_META[key];
  setSegmentedSelected('set-vram-profile-grid', key);
  const sumEl = document.getElementById('set-vram-profile-summary');
  if (sumEl) sumEl.textContent = meta.summary;
  const setSpec = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.textContent = val;
  };
  setSpec('set-vram-spec-comfy', meta.comfy);
  setSpec('set-vram-spec-llm', meta.llm);
  setSpec('set-vram-spec-clip', meta.clip);
  setSpec('set-vram-spec-res', meta.res);

  const customWrap = document.getElementById('set-vram-custom-wrap');
  if (customWrap) customWrap.classList.toggle('hidden', key !== 'custom');

  const extraVal = String(currentConfig?.comfy_extra_args || '').trim();
  const perfInp = document.getElementById('cfg-perf-extra-args');
  if (perfInp && document.activeElement !== perfInp) {
    perfInp.value = extraVal;
  }

  const hint = document.getElementById('set-vram-profile-hint');
  if (hint) {
    hint.textContent =
      key === 'custom'
        ? `ComfyUI: ${extraVal || '(none set)'}  |  LLM: -ngl 6 -c 8192`
        : meta.hint;
  }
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
  const samAutoUnload = document.getElementById('cfg-sam-auto-unload');
  if (samAutoUnload) samAutoUnload.checked = cfg.sam_auto_unload !== false;

  const lim = Number(cfg.history_limit || 0);
  setSegmentedSelected('set-retention-seg', lim);

  const fmt = (cfg.save_format || 'png').toLowerCase();
  setSegmentedSelected('set-format-seg', fmt);
  updateVramProfileUI(String(cfg.vram_profile || '8gb').toLowerCase());
  const perfExtra = document.getElementById('cfg-perf-extra-args');
  if (perfExtra && document.activeElement !== perfExtra) {
    perfExtra.value = cfg.comfy_extra_args || '';
  }
  updateDownloadSpeedUI(cfg.download_speed_limit_mbps);

  const svcComfyDesc = document.getElementById('svc-comfy-model-desc');
  if (svcComfyDesc && cfg.comfy_unet) svcComfyDesc.textContent = cfg.comfy_unet;

  setState({ settingsDirty: false });
  syncUnsavedBar(false);
  if (!appliedPerfBaseline.comfy && state.system?.comfy_online !== false) snapshotPerfBaseline('comfy', cfg);
  if (!appliedPerfBaseline.llm && state.system?.llm_online !== false) snapshotPerfBaseline('llm', cfg);
  syncPendingPerfRestart(cfg);
}

function readConfigFromForm() {
  const getVal = (id, fallbackKey = '') => {
    const el = document.getElementById(id);
    if (!el) return fallbackKey ? String(currentConfig?.[fallbackKey] || '').trim() : '';
    return (el.value || '').trim();
  };
  const autoComfy = document.getElementById('cfg-auto-comfy')?.checked ?? true;
  const autoLlm = document.getElementById('cfg-auto-llm')?.checked ?? true;
  const samAutoUnload = document.getElementById('cfg-sam-auto-unload')?.checked ?? true;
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
    sam_auto_unload: samAutoUnload,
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
  if (toggleBtn) {
    toggleBtn.classList.toggle('is-open', isOpen);
    toggleBtn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
  }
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
  const hidden = state.activeTab === 'settings' || onboardingDismissed || !message || !['missing_nodes','readiness_unavailable'].includes(state.system?.comfy_missing);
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
        return { section: 'services', filter: '', label: 'Engines →' };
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

  if (autoExpandOnIssue && !preflightUserToggled && (missingReq > 0 || hasSvcErr)) {
    preflightOpen = true;
  }
  setPreflightListOpen(Boolean(preflightOpen));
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
  const allDls = Array.from(downloadsMap.values());
  const activeDls = allDls.filter((d) => ACTIVE_DL_STATUSES.has(d.status));
  const runningEnv = Array.from(envJobsMap.values()).some((j) => j?.status === 'running');
  const hasErr = allDls.some((d) => d.status === 'error');
  const hasPaused = allDls.some((d) => d.status === 'paused');

  badge.classList.remove('is-ok', 'is-missing', 'is-dl', 'is-warn');
  if (activeDls.length > 0) {
    const first = activeDls.find((d) => d.status === 'downloading') || activeDls[0];
    badge.textContent =
      first.status === 'cancelling'
        ? 'Cancelling'
        : first.status === 'pausing'
          ? 'Pausing'
          : Number.isFinite(first.pct) && first.pct > 0
            ? `${Math.round(first.pct)}%`
            : `${activeDls.length} ↓`;
    badge.classList.add('is-dl');
  } else if (runningEnv) {
    badge.textContent = 'Setup';
    badge.classList.add('is-dl');
  } else if (hasErr) {
    badge.textContent = 'Error';
    badge.classList.add('is-missing');
  } else if (hasPaused) {
    badge.textContent = 'Paused';
    badge.classList.add('is-warn');
  } else {
    const sum = lastInventory?.summary;
    if (!sum) {
      badge.textContent = '—';
    } else if (sum.all_comfy_ready) {
      badge.textContent = `${sum.comfy_ready}/${sum.comfy_total}`;
      badge.classList.add('is-ok');
    } else {
      badge.textContent = `${sum.comfy_ready}/${sum.comfy_total}`;
      badge.classList.add('is-missing');
    }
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
  if (st === 'queued') return dl.detail || 'Queued…';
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
      ? 'fs-dl-dot fs-dl-dot-active'
      : errCnt
        ? 'fs-dl-dot fs-dl-dot-err'
        : pausedCnt
          ? 'fs-dl-dot fs-dl-dot-warn'
          : 'fs-dl-dot fs-dl-dot-ok';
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

const DL_SLOT_LABELS = {
  unet: 'UNET',
  clip: 'Encoder',
  vae: 'VAE',
  lora: 'LoRA',
  upscaler: 'Upscaler',
  llm_model: 'LLM',
  llm_mmproj: 'MMProj',
  sam2: 'SAM 2.1',
};

function inferDownloadSourceLabel(dl) {
  if (Array.isArray(dl?.source_labels) && dl.source_labels.length) {
    const first = String(dl.source_labels[0]);
    return first === 'Hugging Face' ? 'HF' : first;
  }
  const url = String(dl?.url || '').toLowerCase();
  if (url.includes('huggingface.co') || url.includes('hf.co')) return 'HF';
  if (url.includes('modelscope.')) return 'ModelScope';
  if (url.includes('civitai.com')) return 'Civitai';
  if (url.startsWith('https://')) return 'URL';
  return '';
}

function renderDownloadsList() {
  renderQuickSetupCard();
  const wrap = document.getElementById('set-downloads-wrap');
  const listEl = document.getElementById('set-downloads-list');
  if (!wrap || !listEl) return;

  const items = Array.from(downloadsMap.values());
  if (!items.length) {
    downloadsExpanded = false;
    downloadsUserCollapsed = false;
    lastBarActionsSig = '';
    wrap.classList.add('hidden');
    listEl.innerHTML = '';
    updateModelsNavBadge();
    return;
  }

  const hasUrgent = items.some(
    (d) => ACTIVE_DL_STATUSES.has(d.status) || d.status === 'paused' || d.status === 'error',
  );
  if (hasUrgent && !downloadsUserCollapsed) {
    downloadsExpanded = true;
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
      const slotTag = DL_SLOT_LABELS[dl.slot] || '';
      const srcTag = inferDownloadSourceLabel(dl);
      const tagsHtml = [
        slotTag ? `<span class="fs-dl-tag">${esc(slotTag)}</span>` : '',
        srcTag ? `<span class="fs-dl-tag is-src">${esc(srcTag)}</span>` : '',
      ].filter(Boolean).join('');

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
              <div class="flex items-center gap-1.5 min-w-0 flex-wrap">
                <span class="text-xs font-medium text-[var(--fs-text-hi)] truncate">${esc(dl.label || dl.filename)}</span>
                ${tagsHtml}
              </div>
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

const EXT_LINK_ICON_SVG =
  '<svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 6H6a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-6"/><path d="M11 13l9-9"/><path d="M15 4h5v5"/></svg>';

const MODEL_ICONS = {
  unet: '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"><path d="m12 2 10 5.5v9L12 22 2 16.5v-9L12 2Zm0 20v-9L2 7.5M12 13l10-5.5"/></svg>',
  llm: '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8L12 3z"/><path d="M19 15l.9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9L19 15z"/></svg>',
  upscaler: '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M16 4h4v4"/><path d="M14 10l6-6"/><path d="M8 20H4v-4"/><path d="M4 20l6-6"/></svg>',
  sam: '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M6 21l15-15l-3-3l-15 15l3 3"/><path d="M15 6l3 3"/><path d="M9 3a2 2 0 0 0 2 2a2 2 0 0 0-2 2a2 2 0 0 0-2-2a2 2 0 0 0 2-2"/><path d="M19 13a2 2 0 0 0 2 2a2 2 0 0 0-2 2a2 2 0 0 0-2-2a2 2 0 0 0 2-2"/></svg>',
  lora: '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2l8 4.5-8 4.5-8-4.5L12 2z"/><path d="M4 12l8 4.5 8-4.5"/><path d="M4 17.5L12 22l8-4.5"/></svg>',
};

function renderExtLink(url) {
  const trimmed = String(url || '').trim();
  if (!/^https?:\/\//i.test(trimmed)) return '';
  return `<a href="${esc(trimmed)}" target="_blank" rel="noopener noreferrer" class="fs-model-ext-link" title="Open on Hugging Face" aria-label="Open on Hugging Face">${EXT_LINK_ICON_SVG}</a>`;
}

function renderInlineDlProgress(trackId, dl) {
  if (!dl || !['queued', 'downloading', 'pausing', 'cancelling', 'paused', 'error'].includes(dl.status)) {
    return '';
  }
  const pct = Math.max(0, Math.min(100, Number(dl.pct || 0)));
  const fillClass =
    dl.status === 'error' ? 'is-error' : dl.status === 'paused' || dl.status === 'pausing' ? 'is-paused' : '';
  const bytesTxt = formatDownloadBytes(dl);
  return `
    <div class="fs-cat-dl-progress">
      <div class="flex items-center justify-between gap-2 text-[10.5px] font-mono">
        <span data-cat-dl-meta="${esc(trackId)}" class="${dl.status === 'error' ? 'text-rose-400' : 'text-[var(--fs-mut)]'} truncate">${esc(formatDownloadMeta(dl))}</span>
        <span data-cat-dl-stats="${esc(trackId)}" class="text-[var(--fs-mut)] shrink-0">${esc(bytesTxt)}</span>
      </div>
      <div class="fs-dl-bar">
        <div data-cat-dl-fill="${esc(trackId)}" class="fs-dl-fill ${fillClass}" style="width: ${pct}%;"></div>
      </div>
    </div>
  `;
}

function renderFlatModelRow({ iconSvg, muted = false, title, badgeHtml = '', subtitle, specs = [], pageUrl = '', actionHtml = '', inlineProgressHtml = '' }) {
  const specsHtml = specs.filter(Boolean).map((s) => `<span>${esc(s)}</span>`).join('');
  return `
    <div class="fs-generator-row${muted ? ' is-muted' : ''}">
      <div class="fs-generator-main">
        ${iconSvg}
        <div class="fs-generator-title">
          <strong>${esc(title)}${badgeHtml || ''}</strong>
          <span>${esc(subtitle)}</span>
        </div>
        <div class="fs-generator-specs">${specsHtml}</div>
        <div class="fs-generator-actions">
          ${renderExtLink(pageUrl)}
          ${actionHtml}
        </div>
      </div>
      ${inlineProgressHtml || ''}
    </div>
  `;
}

function renderDiscoverButton(target) {
  return `<button type="button" data-action="models-view" data-view="discover" data-target="${esc(target)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact shrink-0">Open Discover</button>`;
}

function renderMissingModelRow({ icon, title, target }) {
  return renderFlatModelRow({
    iconSvg: MODEL_ICONS[icon],
    muted: true,
    title,
    subtitle: 'Not installed',
    actionHtml: target ? renderDiscoverButton(target) : '',
  });
}

function showInModelView(installed, download) {
  return modelsView === 'discover' || installed || ACTIVE_DL_STATUSES.has(download?.status);
}

function renderCatalogItemAction(item, dl, engineReady, engineMissingTitle) {
  if (dl && dl.status === 'cancelling') {
    return `
      <span data-cat-dl-pct="${esc(item.id)}" class="text-[10.5px] font-mono text-rose-400">Cancelling…</span>
      <button type="button" disabled class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2.5">Cancelling…</button>
    `;
  }
  if (dl && dl.status === 'pausing') {
    return `
      <span data-cat-dl-pct="${esc(item.id)}" class="text-[10.5px] font-mono text-[var(--fs-mut)]">Pausing…</span>
      <button type="button" disabled class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pausing…</button>
      <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>
    `;
  }
  if (dl && (dl.status === 'downloading' || dl.status === 'queued')) {
    const pct = Math.round(Number(dl.pct || 0));
    return `
      <span data-cat-dl-pct="${esc(item.id)}" class="text-[10.5px] font-mono text-[var(--fs-acc)]">${dl.status === 'queued' ? 'Queued' : `${pct}%`}</span>
      <button type="button" data-action="model-download-pause" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pause</button>
      <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Cancel download & delete .part">Cancel</button>
    `;
  }
  if (item.active) {
    return `
      <span class="fs-model-active-pill">Active</span>
      <button type="button" data-action="model-delete-local" data-slot="${esc(item.slot)}" data-name="${esc(item.local_name)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete model file from disk">Delete</button>
    `;
  }
  if (item.installed) {
    return `
      <button type="button" data-action="model-select-local" data-slot="${esc(item.slot)}" data-value="${esc(item.local_name)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Use</button>
      <button type="button" data-action="model-delete-local" data-slot="${esc(item.slot)}" data-name="${esc(item.local_name)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete model file from disk">Delete</button>
    `;
  }
  if (item.partial_bytes > 0 || (dl && (dl.status === 'paused' || dl.status === 'error'))) {
    const totalEst = Number(item.size_gb || 0) * 1024 ** 3;
    const partBytes = Math.max(Number(item.partial_bytes || 0), Number(dl?.downloaded_bytes || 0));
    const pctStr = totalEst > 0 && partBytes > 0 ? ` (${Math.min(99, Math.round((partBytes / totalEst) * 100))}%)` : '';
    const actionLabel = dl && dl.status === 'error' && partBytes === 0 ? 'Retry' : `Resume${pctStr}`;
    const cancelAttr = dl
      ? `data-action="model-download-cancel" data-dl-id="${esc(dl.id)}"`
      : `data-action="model-partial-discard" data-catalog-id="${esc(item.id)}"`;
    const dlDisabledAttr = engineReady ? '' : ` disabled title="${esc(engineMissingTitle)}"`;
    return `
      <button type="button" data-action="model-download" data-catalog-id="${esc(item.id)}"${dlDisabledAttr} class="btn btn-sm btn-primary text-xs !h-7 btn-compact">${esc(actionLabel)}</button>
      <button type="button" ${cancelAttr} class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Cancel & delete partial file">Cancel</button>
    `;
  }
  const dlDisabledAttr = engineReady ? '' : ` disabled title="${esc(engineMissingTitle)}"`;
  return `<button type="button" data-action="model-download" data-catalog-id="${esc(item.id)}"${dlDisabledAttr} class="btn btn-sm btn-primary text-xs !h-7 btn-compact">Download</button>`;
}

function renderCatalogRows(catalogItems, engineReady, engineMissingTitle) {
  return catalogItems
    .map((item) => {
      const dl = findDownloadForCatalogItem(item);
      const actionHtml = renderCatalogItemAction(item, dl, engineReady, engineMissingTitle);
      const inlineProgressHtml = renderInlineDlProgress(item.id, dl);

      if (item.slot === 'unet') {
        const srcLabels = Array.isArray(item.source_labels) && item.source_labels.length ? item.source_labels : [];
        const srcShort = srcLabels.map((l) => (l === 'Hugging Face' ? 'HF' : l)).join(' · ');
        return renderFlatModelRow({
          iconSvg: MODEL_ICONS.unet,
          muted: !item.installed && !item.active,
          title: item.display_name || item.name,
          subtitle: `${item.variant || item.badge} · Generation & editing`,
          specs: [item.precision || '', `${item.size_gb} GB`, item.vram_gb ? `${item.vram_gb} GB+ VRAM` : '', srcShort],
          pageUrl: item.page_url,
          actionHtml,
          inlineProgressHtml,
        });
      }

      const rawBadge = String(item.badge || '').trim();
      const showBadge = rawBadge && !/^(optional|required)$/i.test(rawBadge) && !item.active;
      const srcLabels = Array.isArray(item.source_labels) ? item.source_labels : [];
      const srcPillsHtml = srcLabels
        .map((l) => `<span class="fs-model-source-pill">${esc(l === 'Hugging Face' ? 'HF' : l)}</span>`)
        .join('');
      return `
        <div class="fs-model-cat-row">
          <div class="fs-model-cat-main">
            <div class="fs-model-cat-meta">
              <div class="fs-model-cat-top">
                <span class="text-xs font-medium text-[var(--fs-text-hi)]">${esc(item.name)}</span>
                ${showBadge ? `<span class="fs-model-badge">${esc(rawBadge)}</span>` : ''}
                ${srcPillsHtml}
                <span class="text-[10.5px] font-mono text-[var(--fs-mut)]">${esc(item.size_gb)} GB</span>
              </div>
              <div class="text-[11px] text-[var(--fs-mut)] mt-0.5">${esc(item.description)}</div>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              ${renderExtLink(item.page_url)}
              ${actionHtml}
            </div>
          </div>
          ${inlineProgressHtml}
        </div>
      `;
    })
    .join('');
}

function renderSlotCard(slot, catalogItems, { engineReady = true, engineMissingTitle = '', hiddenDiscoverCount = 0 } = {}) {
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
  const showCatalog = isSlotCatalogOpen(slot.id, !slot.active_exists || hasDownloadInSlot);

  const catalogRowsHtml = renderCatalogRows(catalogItems, engineReady, engineMissingTitle);

  const toggleHtml = catalogItems.length
    ? `
      <button type="button" data-action="model-toggle-catalog" data-slot="${esc(slot.id)}" data-open="${showCatalog ? '1' : '0'}" aria-expanded="${showCatalog ? 'true' : 'false'}" class="fs-model-cat-toggle">
        <span>${showCatalog ? 'Hide catalog options' : `Available downloads & variants (${catalogItems.length})`}</span>
      </button>
    `
    : '';

  const activeFileObj = files.find((f) => f.active);
  const activeRelName = activeFileObj?.name || '';
  const deleteActiveBtn = slot.active_exists && activeRelName
    ? `<button type="button" data-action="model-delete-local" data-slot="${esc(slot.id)}" data-name="${esc(activeRelName)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-[34px] !px-2.5 shrink-0" title="Delete active model file from disk">Delete</button>`
    : '';

  const discoverHintHtml =
    !catalogItems.length && hiddenDiscoverCount > 0 && !slot.active_exists
      ? `
        <div class="flex items-center justify-between gap-2 pt-2 border-t border-[var(--fs-line-0)] text-[11px] text-[var(--fs-mut)]">
          <span>Not installed yet — switch to Discover to download.</span>
          ${renderDiscoverButton(`discover-slot-${slot.id}`)}
        </div>
      `
      : '';

  return `
    <div class="fs-model-slot" data-slot-card="${esc(slot.id)}"${modelsView === 'discover' ? ` id="discover-slot-${esc(slot.id)}"` : ''}>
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
      ${discoverHintHtml}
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

function renderSamAdvancedCard(sam) {
  const allVariants = Array.isArray(sam?.variants) ? sam.variants : [];
  const cfgVar = sam?.configured_variant || 'auto';
  const badgeCls = cfgVar === 'off' ? 'is-opt' : sam?.available ? 'is-ok' : 'is-opt';
  const badgeTxt = cfgVar === 'off' ? 'Disabled' : sam?.available ? 'Ready' : 'Optional';

  const modeLabels = {
    auto: sam?.model ? `Auto · active: ${sam.model}` : 'Auto (prefer Base+)',
    'sam2.1-base-plus': 'SAM 2.1 Base+',
    'sam2.1-tiny': 'SAM 2.1 Tiny',
    off: 'Off (Color Wand only)',
  };
  const activeModeLabel = modeLabels[cfgVar] || cfgVar;

  const dropdownOpts = [
    `<div class="select-opt ${cfgVar === 'auto' ? 'selected' : ''}" data-action="model-select-sam" data-value="auto">Auto (prefer Base+)</div>`,
    ...allVariants
      .filter((v) => v.installed)
      .map(
        (v) =>
          `<div class="select-opt ${cfgVar === v.id ? 'selected' : ''}" data-action="model-select-sam" data-value="${esc(v.id)}">${esc(v.name)} <span class="text-[10px] text-[var(--fs-mut)] font-mono">(${v.size_mb_actual || v.size_mb} MB)</span></div>`,
      ),
    `<div class="select-opt ${cfgVar === 'off' ? 'selected' : ''}" data-action="model-select-sam" data-value="off">Off (Color Wand only)</div>`,
  ].join('');

  return `
    <div class="fs-model-slot" data-slot-card="sam2">
      <div class="fs-model-slot-head">
        <div class="fs-model-slot-title">
          <span class="fs-model-status ${badgeCls}">${esc(badgeTxt)}</span>
          <span class="text-xs font-semibold text-[var(--fs-text-hi)]">Magic Wand Mode (SAM 2.1)</span>
          <span class="text-[10.5px] font-mono text-[var(--fs-mut)] truncate">models/</span>
        </div>
        <button type="button" data-action="open-folder" data-target="sam2" class="btn btn-sm btn-secondary fs-model-dir-btn" title="Open SAM models folder">
          <svg class="w-3.5 h-3.5 text-[var(--fs-mut)]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>
          <span>Folder</span>
        </button>
      </div>
      <p class="text-[11px] text-[var(--fs-mut)] m-0 leading-relaxed">CPU ONNX segmentation (0 MB GPU VRAM). Falls back to Color Wand when Off or uninstalled.</p>
      <div class="custom-select">
        <button type="button" class="select-btn text-xs !py-2" data-action="toggle-dropdown" data-menu="select-model-slot-sam2">
          <span class="truncate font-mono ${sam?.available && cfgVar !== 'off' ? 'text-[var(--fs-text-hi)]' : 'text-[var(--fs-mut)]'}">${esc(activeModeLabel)}</span>
          <svg class="w-3.5 h-3.5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m6 9 6 6 6-6"/></svg>
        </button>
        <div class="select-menu" id="select-model-slot-sam2">
          ${dropdownOpts}
        </div>
      </div>
    </div>
  `;
}

function renderSamVariantAction(v, dl) {
  if (dl && dl.status === 'cancelling') {
    return `
      <span data-cat-dl-pct="${esc(v.catalog_id)}" class="text-[10.5px] font-mono text-rose-400">Cancelling…</span>
      <button type="button" disabled class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2.5">Cancelling…</button>
    `;
  }
  if (dl && dl.status === 'pausing') {
    return `
      <span data-cat-dl-pct="${esc(v.catalog_id)}" class="text-[10.5px] font-mono text-[var(--fs-mut)]">Pausing…</span>
      <button type="button" disabled class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pausing…</button>
      <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>
    `;
  }
  if (dl && (dl.status === 'downloading' || dl.status === 'queued')) {
    const pct = Math.round(Number(dl.pct || 0));
    return `
      <span data-cat-dl-pct="${esc(v.catalog_id)}" class="text-[10.5px] font-mono text-[var(--fs-acc)]">${dl.status === 'queued' ? 'Queued' : `${pct}%`}</span>
      <button type="button" data-action="model-download-pause" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pause</button>
      <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>
    `;
  }
  if (v.installed) {
    const useOrActive = v.active
      ? `<span class="fs-model-active-pill">Active</span>`
      : `<button type="button" data-action="model-select-sam" data-value="${esc(v.id)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Use</button>`;
    return `
      ${useOrActive}
      <button type="button" data-action="model-delete-sam" data-variant="${esc(v.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete SAM 2.1 model from disk">Delete</button>
    `;
  }
  if (dl && (dl.status === 'paused' || dl.status === 'error')) {
    const btnLabel = dl.status === 'error' && !(Number(dl.downloaded_bytes || 0) > 0) ? 'Retry' : 'Resume';
    return `
      <button type="button" data-action="model-download-sam" data-variant="${esc(v.id)}" class="btn btn-sm btn-primary text-xs !h-7 btn-compact">${btnLabel}</button>
      <button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>
    `;
  }
  return `<button type="button" data-action="model-download-sam" data-variant="${esc(v.id)}" class="btn btn-sm btn-primary text-xs !h-7 btn-compact">Download</button>`;
}

function renderFamilyUnetAction(item, dl, familyReady, engineReady, engineMissingTitle, famId = '') {
  if (dl && (dl.status === 'downloading' || dl.status === 'queued' || dl.status === 'pausing' || dl.status === 'cancelling')) {
    return renderCatalogItemAction(item, dl, engineReady, engineMissingTitle);
  }
  if (item.installed) {
    const defaultHtml = famId === 'qwen21'
      ? (item.active
          ? `<span class="fs-model-active-pill" title="Default Core diffusion model">Default</span>`
          : `<button type="button" data-action="model-select-local" data-slot="unet" data-value="${esc(item.local_name)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact" title="Set as default Core diffusion model">Set Default</button>`)
      : '';
    const primaryHtml = familyReady && item.local_name
      ? `<button type="button" data-action="model-open-in-edit" data-value="${esc(item.local_name)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Open in Edit</button>`
      : `<span class="fs-model-status is-warn">Installed</span>`;
    return `
      ${defaultHtml}
      ${primaryHtml}
      <button type="button" data-action="model-delete-local" data-slot="${esc(item.slot)}" data-name="${esc(item.local_name)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete model file from disk">Delete</button>
    `;
  }
  return renderCatalogItemAction(item, dl, engineReady, engineMissingTitle);
}

function estimatePackRemainingGb(itemIds, allCatalog, slots) {
  const seen = new Set();
  let total = 0;
  for (const id of itemIds) {
    const item = allCatalog.find((c) => c.id === id);
    if (!item || seen.has(item.id)) continue;
    seen.add(item.id);
    const localOk = Boolean(item.installed) || Boolean((slots[item.slot]?.files || []).some((f) => f.filename.toLowerCase() === item.filename.toLowerCase() && Number(f.size_bytes || 0) > 0));
    if (!localOk) total += Number(item.size_gb || 0);
  }
  return total;
}

function renderStorageBar(inv) {
  const el = document.getElementById('set-models-storage');
  if (!el) return;
  let st = inv?.storage;
  if (!st || typeof st !== 'object') {
    const slotsMap = inv?.slots || {};
    const sumSlot = (ids) =>
      ids.reduce(
        (acc, sid) => acc + (slotsMap[sid]?.files || []).reduce((s, f) => s + Number(f.size_bytes || 0), 0),
        0,
      );
    const samBytes = (Array.isArray(inv?.sam?.variants) ? inv.sam.variants : [])
      .filter((v) => v?.installed)
      .reduce((acc, v) => acc + Math.round(Number(v.size_mb_actual || 0) * 1024 * 1024), 0);
    st = {
      image_models_bytes: sumSlot(['unet', 'clip', 'vae']),
      loras_bytes: sumSlot(['lora']),
      llm_bytes: sumSlot(['llm_model', 'llm_mmproj']),
      tools_bytes: sumSlot(['upscaler']) + samBytes,
    };
  }
  const segs = [
    { key: 'img', filter: 'qwen', label: 'Image Models', bytes: Number(st.image_models_bytes || 0) },
    { key: 'llm', filter: 'llm', label: 'AI Enhancer', bytes: Number(st.llm_bytes || 0) },
    { key: 'lora', filter: 'loras', label: 'LoRAs', bytes: Number(st.loras_bytes || 0) },
    { key: 'tools', filter: 'tools', label: 'Tools', bytes: Number(st.tools_bytes || 0) },
  ];
  const sumSegs = segs.reduce((acc, s) => acc + s.bytes, 0);
  const total = Number(st.total_bytes || sumSegs);
  const freeBytes = Number(st.disk_free_bytes || 0);
  const freeTxt = freeBytes > 0
    ? `${formatBytesShort(freeBytes)} free${st.disk_label ? ` on ${st.disk_label}` : ''}`
    : '';
  const nonZero = segs.filter((s) => s.bytes > 0);
  const barHtml = total > 0 && nonZero.length
    ? nonZero
        .map((s) => {
          const pct = (s.bytes / total) * 100;
          const pctLbl = pct < 1 ? '<1%' : `${Math.round(pct)}%`;
          return `<button type="button" class="fs-storage-seg is-${s.key}" data-action="models-filter" data-filter="${s.filter}" style="width:${pct.toFixed(2)}%" title="${esc(s.label)}: ${esc(formatBytesShort(s.bytes))} (${pctLbl})"></button>`;
        })
        .join('')
    : '';
  const legendHtml = total > 0 && nonZero.length
    ? nonZero
        .map((s) => {
          const pct = (s.bytes / total) * 100;
          const pctLbl = pct < 1 ? '<1%' : `${Math.round(pct)}%`;
          return `<button type="button" class="fs-storage-item" data-action="models-filter" data-filter="${s.filter}"><span class="fs-storage-dot is-${s.key}"></span><span>${esc(s.label)}</span><span class="font-mono text-[var(--fs-text)]">${esc(formatBytesShort(s.bytes))}</span><span class="text-[var(--fs-mut)]">${pctLbl}</span></button>`;
        })
        .join('')
    : `<span class="text-[11px] text-[var(--fs-mut)]">No models installed yet</span>`;
  el.classList.remove('hidden');
  el.innerHTML = `
    <div class="fs-storage-head">
      <span class="font-medium text-[var(--fs-text-hi)]">Model Storage <span class="fs-storage-total">· ${esc(total > 0 ? formatBytesShort(total) : '0 B')}</span></span>
      ${freeTxt ? `<span class="font-mono text-[11px] text-[var(--fs-mut)]">${esc(freeTxt)}</span>` : ''}
    </div>
    <div class="fs-storage-bar" role="presentation">${barHtml}</div>
    <div class="fs-storage-legend">${legendHtml}</div>
  `;
}

function renderDepCard({ state = 'ok', role = '', title = '', tag = '', filename = '', sizeText = '', tooltip = '', actionHtml = '', inlineProgressHtml = '' }) {
  const glyph = state === 'ok' ? '✓' : state === 'miss' ? '!' : '○';
  return `
    <div class="fs-dep-card is-${state}"${tooltip ? ` title="${esc(tooltip)}"` : ''}>
      <div class="fs-dep-top">
        <span class="fs-dep-glyph">${glyph}</span>
        ${role ? `<span class="fs-dep-role">${esc(role)}</span>` : ''}
        <span class="fs-dep-title truncate">${esc(title)}</span>
        ${tag ? `<span class="fs-dep-tag">${esc(tag)}</span>` : ''}
      </div>
      <div class="fs-dep-bot">
        <span class="fs-dep-meta truncate" title="${esc(filename)}">${esc(filename)}${sizeText ? ` · ${esc(sizeText)}` : ''}</span>
        <div class="fs-dep-actions">${actionHtml}</div>
      </div>
      ${inlineProgressHtml || ''}
    </div>
  `;
}

function renderImageFamilyCard(fam, { allCatalog, allFamilies = [], slots, famReadiness, comfyDlAllowed }) {
  const fid = fam.id;
  const fr = famReadiness[fid] || {};
  const famUnetsAll = allCatalog.filter((i) => i.family === fid && i.slot === 'unet');
  const famUnets = famUnetsAll.filter((i) => showInModelView(i.installed, findDownloadForCatalogItem(i)));
  const isInstalledLocal = Boolean(fr.unet_installed);
  const anyDownloading = famUnetsAll.some((i) => ACTIVE_DL_STATUSES.has(findDownloadForCatalogItem(i)?.status));
  if (modelsView === 'installed' && !isInstalledLocal && !anyDownloading) return '';

  const isT2i = Array.isArray(fam.roles) && !fam.roles.includes('edit');
  const roleLabel = isT2i ? 'T2I only' : 'Edit + T2I';
  const stepHint = fid === 'flux2_klein'
    ? `${fam.defaults?.steps ?? 4} steps · Fast`
    : fid === 'z_image_turbo'
      ? `${fam.defaults?.steps ?? 8} steps · Cyrillic`
      : `${fam.defaults?.steps ?? 25} steps`;

  const statusPill = fr.ready
    ? `<span class="fs-model-status is-ok">Ready</span>`
    : fr.unet_installed
      ? `<span class="fs-model-status is-warn">Missing deps</span>`
      : `<span class="fs-model-status is-opt">Not installed</span>`;

  const highVram = ['12gb', '16gb+'].includes(selectedVramProfile);
  const packActions = [];
  if (!fr.ready && comfyDlAllowed && modelsView === 'discover') {
    if (fid === 'qwen21') {
      const rem = estimatePackRemainingGb(['qwen21_uc_int8', highVram ? 'qwen3vl_8b_int8' : 'qwen3vl_8b_w4a8', 'qwen21_vae_bf16'], allCatalog, slots);
      if (rem > 0.01) {
        packActions.push(`<button type="button" data-action="model-download-pack" data-pack="required" class="btn btn-sm btn-primary text-xs !h-7 btn-compact shrink-0">Install Pack (~${rem.toFixed(1)} GB)</button>`);
      }
    } else if (fid === 'flux2_klein') {
      const remNv = estimatePackRemainingGb(['flux2_klein_4b_nvfp4', 'qwen3_4b_fp8_mixed', 'flux2_vae'], allCatalog, slots);
      const remFp = estimatePackRemainingGb(['flux2_klein_4b_fp8', 'qwen3_4b_fp8_mixed', 'flux2_vae'], allCatalog, slots);
      if (remNv > 0.01) {
        packActions.push(`<button type="button" data-action="model-download-pack" data-pack="flux2_klein_nvfp4" class="btn btn-sm btn-primary text-xs !h-7 btn-compact shrink-0">Install NVFP4 (~${remNv.toFixed(1)} GB)</button>`);
      }
      if (remFp > 0.01) {
        packActions.push(`<button type="button" data-action="model-download-pack" data-pack="flux2_klein_fp8" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact shrink-0">FP8 (~${remFp.toFixed(1)} GB)</button>`);
      }
    } else if (fid === 'z_image_turbo') {
      const remZi = estimatePackRemainingGb(['z_image_turbo_int8', 'qwen3_4b_fp8_mixed', 'flux_ae_vae'], allCatalog, slots);
      if (remZi > 0.01) {
        packActions.push(`<button type="button" data-action="model-download-pack" data-pack="z_image_turbo" class="btn btn-sm btn-primary text-xs !h-7 btn-compact shrink-0">Install Pack (~${remZi.toFixed(1)} GB)</button>`);
      }
    }
  }

  const engineMissingTitle = `Install ComfyUI first before downloading ${fam.name} models`;
  const unetRowsHtml = famUnets
    .map((item) => {
      const dl = findDownloadForCatalogItem(item);
      const srcLabels = Array.isArray(item.source_labels) && item.source_labels.length ? item.source_labels : [];
      const srcShort = srcLabels.map((l) => (l === 'Hugging Face' ? 'HF' : l)).join(' · ');
      return renderFlatModelRow({
        iconSvg: MODEL_ICONS.unet,
        muted: !item.installed,
        title: item.display_name || item.name,
        subtitle: item.variant || item.description,
        specs: [item.precision || '', `${item.size_gb} GB`, item.vram_gb ? `${item.vram_gb} GB+ VRAM` : '', srcShort],
        pageUrl: item.page_url,
        actionHtml: renderFamilyUnetAction(item, dl, Boolean(fr.ready), comfyDlAllowed, engineMissingTitle, fid),
        inlineProgressHtml: renderInlineDlProgress(item.id, dl),
      });
    })
    .join('');

  // Custom local UNETs belonging to this family (not listed in catalog)
  const catNames = new Set(famUnetsAll.map((i) => i.filename.toLowerCase()));
  const localExtraHtml = (fr.installed_unets || [])
    .filter((name) => !catNames.has(name.split('/').pop().toLowerCase()))
    .map((relName) => {
      const fObj = (slots.unet?.files || []).find((f) => f.name === relName);
      const defaultHtml = fid === 'qwen21'
        ? (fObj?.active
            ? `<span class="fs-model-active-pill" title="Default Core diffusion model">Default</span>`
            : `<button type="button" data-action="model-select-local" data-slot="unet" data-value="${esc(relName)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact" title="Set as default Core diffusion model">Set Default</button>`)
        : '';
      return renderFlatModelRow({
        iconSvg: MODEL_ICONS.unet,
        title: relName,
        subtitle: 'Local diffusion model',
        specs: [fObj ? `${fObj.size_gb} GB` : ''],
        actionHtml: `${defaultHtml}${fr.ready ? `<button type="button" data-action="model-open-in-edit" data-value="${esc(relName)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Open in Edit</button>` : ''}<button type="button" data-action="model-delete-local" data-slot="unet" data-name="${esc(relName)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete model file from disk">Delete</button>`,
      });
    })
    .join('');

  const clipCands = Array.isArray(fam.components?.clip) ? fam.components.clip : [];
  const vaeCands = Array.isArray(fam.components?.vae) ? fam.components.vae : [];
  const otherClipNames = new Set();
  const otherVaeNames = new Set();
  for (const ofam of allFamilies) {
    if (!ofam || ofam.id === fid || ofam.group !== 'comfy' || ofam.section !== 'comfy') continue;
    for (const fn of (ofam.components?.clip || [])) otherClipNames.add(String(fn).toLowerCase());
    for (const fn of (ofam.components?.vae || [])) otherVaeNames.add(String(fn).toLowerCase());
  }
  const _depDelBtn = (slotId, relName) =>
    `<button type="button" data-action="model-delete-local" data-slot="${slotId}" data-name="${esc(relName)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn fs-dep-btn fs-dep-del" title="Delete ${esc(relName)} from disk">Delete</button>`;
  const _depUseBtn = (slotId, relName) =>
    `<button type="button" data-action="model-select-local" data-slot="${slotId}" data-value="${esc(relName)}" class="btn btn-sm btn-secondary fs-dep-btn">Use</button>`;
  const _depActivePill = `<span class="fs-model-active-pill fs-dep-active">Active</span>`;
  const _depDlAction = (item, dl, missingTitle) => {
    if (!item) return '';
    if (dl && ['downloading', 'queued', 'pausing', 'cancelling', 'paused', 'error'].includes(dl.status)) {
      return renderCatalogItemAction(item, dl, comfyDlAllowed, missingTitle);
    }
    if (!comfyDlAllowed) {
      return `<button type="button" disabled class="btn btn-sm btn-secondary fs-dep-btn" title="${esc(missingTitle)}">Download</button>`;
    }
    return `<button type="button" data-action="model-download" data-catalog-id="${esc(item.id)}" class="btn btn-sm btn-primary fs-dep-btn">Download</button>`;
  };
  const depCards = [];
  if (fid === 'qwen21') {
    const clipFiles = (slots.clip?.files || []).filter((f) => Number(f.size_bytes || 0) > 0);
    const anyQwenClipInstalled = clipCands.some((fn) =>
      clipFiles.some((f) => f.filename.toLowerCase() === fn.toLowerCase()),
    );
    const qwenClipSet = new Set(clipCands.map((fn) => fn.toLowerCase()));
    for (const fn of clipCands) {
      const low = fn.toLowerCase();
      const matched = clipFiles.find((f) => f.filename.toLowerCase() === low);
      const shortLbl = low.includes('int8') ? 'INT8' : low.includes('w4a8') ? 'W4A8' : fn;
      const clipTitle = low.includes('int8') ? 'Qwen3-VL 8B · INT8' : low.includes('w4a8') ? 'Qwen3-VL 8B · W4A8' : fn;
      const clipItem = allCatalog.find((x) => x.slot === 'clip' && x.filename.toLowerCase() === low);
      const clipDl = clipItem ? findDownloadForCatalogItem(clipItem) : null;
      if (matched) {
        depCards.push(renderDepCard({
          state: 'ok',
          role: 'Encoder',
          title: clipTitle,
          filename: matched.name,
          sizeText: formatBytesShort(matched.size_bytes),
          actionHtml: `${matched.active ? _depActivePill : _depUseBtn('clip', matched.name)}${_depDelBtn('clip', matched.name)}`,
        }));
      } else if (!anyQwenClipInstalled && fn === clipCands[0]) {
        depCards.push(renderDepCard({
          state: 'miss',
          role: 'Encoder',
          title: clipTitle,
          tag: 'Required',
          filename: fn,
          sizeText: clipItem?.size_gb ? `${clipItem.size_gb} GB` : '',
          actionHtml: _depDlAction(clipItem, clipDl, engineMissingTitle),
          inlineProgressHtml: clipItem && clipDl ? renderInlineDlProgress(clipItem.id, clipDl) : '',
        }));
      } else if (comfyDlAllowed && modelsView === 'discover' && clipItem) {
        depCards.push(renderDepCard({
          state: 'opt',
          role: 'Encoder',
          title: clipTitle,
          tag: shortLbl === 'INT8' ? 'Optional alt · 12 GB+' : 'Optional alt · 8 GB+',
          tooltip: 'Optional alternative — only one encoder is needed for Qwen 2.1',
          filename: fn,
          sizeText: clipItem.size_gb ? `${clipItem.size_gb} GB` : '',
          actionHtml: _depDlAction(clipItem, clipDl, engineMissingTitle),
          inlineProgressHtml: clipDl ? renderInlineDlProgress(clipItem.id, clipDl) : '',
        }));
      }
    }
    for (const f of clipFiles) {
      const low = f.filename.toLowerCase();
      if (qwenClipSet.has(low) || otherClipNames.has(low)) continue;
      depCards.push(renderDepCard({
        state: 'ok',
        role: 'Encoder',
        title: f.name,
        filename: f.name,
        sizeText: formatBytesShort(f.size_bytes),
        actionHtml: `${f.active ? _depActivePill : _depUseBtn('clip', f.name)}${_depDelBtn('clip', f.name)}`,
      }));
    }

    const vaeFiles = (slots.vae?.files || []).filter((f) => Number(f.size_bytes || 0) > 0);
    const qwenVaeSet = new Set(vaeCands.map((fn) => fn.toLowerCase()));
    if (vaeCands.length) {
      const matchedVae = vaeFiles.find((f) => qwenVaeSet.has(f.filename.toLowerCase()));
      const dispVae = matchedVae ? matchedVae.filename : vaeCands[0];
      const vaeItem = allCatalog.find((x) => x.slot === 'vae' && x.filename.toLowerCase() === dispVae.toLowerCase());
      const vaeDl = vaeItem ? findDownloadForCatalogItem(vaeItem) : null;
      if (matchedVae) {
        depCards.push(renderDepCard({
          state: 'ok',
          role: 'VAE',
          title: 'Qwen 2.1 VAE',
          filename: matchedVae.name,
          sizeText: formatBytesShort(matchedVae.size_bytes),
          actionHtml: `${matchedVae.active ? _depActivePill : _depUseBtn('vae', matchedVae.name)}${_depDelBtn('vae', matchedVae.name)}`,
        }));
      } else {
        depCards.push(renderDepCard({
          state: 'miss',
          role: 'VAE',
          title: 'Qwen 2.1 VAE',
          tag: 'Required',
          filename: dispVae,
          sizeText: vaeItem?.size_gb ? `${vaeItem.size_gb} GB` : '',
          actionHtml: _depDlAction(vaeItem, vaeDl, engineMissingTitle),
          inlineProgressHtml: vaeItem && vaeDl ? renderInlineDlProgress(vaeItem.id, vaeDl) : '',
        }));
      }
    }
    for (const f of vaeFiles) {
      const low = f.filename.toLowerCase();
      if (qwenVaeSet.has(low) || otherVaeNames.has(low)) continue;
      depCards.push(renderDepCard({
        state: 'ok',
        role: 'VAE',
        title: f.name,
        filename: f.name,
        sizeText: formatBytesShort(f.size_bytes),
        actionHtml: `${f.active ? _depActivePill : _depUseBtn('vae', f.name)}${_depDelBtn('vae', f.name)}`,
      }));
    }
  } else {
    if (clipCands.length) {
      const matchedClip = (slots.clip?.files || []).find((f) =>
        Number(f.size_bytes || 0) > 0 && clipCands.some((fn) => f.filename.toLowerCase() === fn.toLowerCase()),
      );
      const dispClip = matchedClip ? matchedClip.filename : clipCands[0];
      const clipItem = allCatalog.find((x) => x.slot === 'clip' && x.filename.toLowerCase() === dispClip.toLowerCase());
      const clipDl = clipItem ? findDownloadForCatalogItem(clipItem) : null;
      const isShared = Array.isArray(clipItem?.shared_families) && clipItem.shared_families.length > 1;
      if (matchedClip) {
        depCards.push(renderDepCard({
          state: 'ok',
          role: 'Encoder',
          title: clipItem?.name || dispClip,
          tag: isShared ? 'Shared' : '',
          filename: matchedClip.name,
          sizeText: formatBytesShort(matchedClip.size_bytes),
          actionHtml: _depDelBtn('clip', matchedClip.name),
        }));
      } else {
        depCards.push(renderDepCard({
          state: 'miss',
          role: 'Encoder',
          title: clipItem?.name || dispClip,
          tag: isShared ? 'Shared' : 'Required',
          filename: dispClip,
          sizeText: clipItem?.size_gb ? `${clipItem.size_gb} GB` : '',
          actionHtml: _depDlAction(clipItem, clipDl, engineMissingTitle),
          inlineProgressHtml: clipItem && clipDl ? renderInlineDlProgress(clipItem.id, clipDl) : '',
        }));
      }
    }
    if (vaeCands.length) {
      const matchedVae = (slots.vae?.files || []).find((f) =>
        Number(f.size_bytes || 0) > 0 && vaeCands.some((fn) => f.filename.toLowerCase() === fn.toLowerCase()),
      );
      const dispVae = matchedVae ? matchedVae.filename : vaeCands[0];
      const vaeItem = allCatalog.find((x) => x.slot === 'vae' && x.filename.toLowerCase() === dispVae.toLowerCase());
      const vaeDl = vaeItem ? findDownloadForCatalogItem(vaeItem) : null;
      if (matchedVae) {
        depCards.push(renderDepCard({
          state: 'ok',
          role: 'VAE',
          title: vaeItem?.name || dispVae,
          filename: matchedVae.name,
          sizeText: formatBytesShort(matchedVae.size_bytes),
          actionHtml: _depDelBtn('vae', matchedVae.name),
        }));
      } else {
        depCards.push(renderDepCard({
          state: 'miss',
          role: 'VAE',
          title: vaeItem?.name || dispVae,
          tag: 'Required',
          filename: dispVae,
          sizeText: vaeItem?.size_gb ? `${vaeItem.size_gb} GB` : '',
          actionHtml: _depDlAction(vaeItem, vaeDl, engineMissingTitle),
          inlineProgressHtml: vaeItem && vaeDl ? renderInlineDlProgress(vaeItem.id, vaeDl) : '',
        }));
      }
    }
  }
  const famLoraLinks = Array.isArray(fam.lora_links) ? fam.lora_links : [];
  const famLoraLinkHtml = famLoraLinks.length && famLoraLinks[0]?.url
    ? `<a class="fs-family-lora-link" href="${esc(famLoraLinks[0].url)}" target="_blank" rel="noopener noreferrer" title="Browse compatible LoRAs on Hugging Face">Find LoRAs ↗</a>`
    : '';

  return `
    <div class="fs-family-card${fr.ready ? ' is-ready' : ''}" data-family-card="${esc(fid)}">
      <div class="fs-family-head">
        <div class="min-w-0">
          <div class="fs-family-title-row">
            <span class="fs-family-title">${esc(fam.name)}</span>
            ${statusPill}
            <span class="fs-model-mode-pill${isT2i ? ' is-t2i' : ''}">${esc(roleLabel)}</span>
            <span class="fs-model-source-pill">${esc(stepHint)}</span>
          </div>
          <div class="fs-family-desc">${esc(fam.description || '')}</div>
        </div>
        ${packActions.length ? `<div class="flex items-center gap-1.5 shrink-0 flex-wrap">${packActions.join('')}</div>` : ''}
      </div>
      ${(unetRowsHtml || localExtraHtml) ? `<div class="fs-generator-list">${unetRowsHtml}${localExtraHtml}</div>` : ''}
      ${(depCards.length || famLoraLinkHtml) ? `
        <div class="fs-dep-section">
          <div class="fs-dep-head">
            <span class="fs-family-comps-lbl">Dependencies</span>
            ${famLoraLinkHtml}
          </div>
          ${depCards.length ? `<div class="fs-dep-grid${depCards.length === 1 ? ' is-single' : ''}">${depCards.join('')}</div>` : ''}
        </div>
      ` : ''}
    </div>
  `;
}

function renderModelsTab(inv) {
  if (!inv) return;
  lastInventory = inv;
  renderStorageBar(inv);

  const sum = inv.summary || {};
  const { comfyEngineOk, comfyInstalling, llmExeOk, llmInstalling } = getEngineFlags();
  const comfyDlAllowed = comfyEngineOk || comfyInstalling || lastEnvStatus?.comfy_download_target;
  const llmDlAllowed = llmExeOk || llmInstalling;

  const pill = document.getElementById('set-models-summary-pill');
  if (pill) {
    pill.classList.remove('is-ok', 'is-warn', 'is-missing');
    if (sum.all_comfy_ready) {
      pill.classList.add('is-ok');
      const famCnt = Number(sum.image_families_ready ?? 0);
      const loraCnt = Number(sum.lora_count ?? inv.slots?.lora?.files?.length ?? 0);
      const parts = [];
      if (famCnt > 0) parts.push(`${famCnt} Image Model${famCnt === 1 ? '' : 's'}`);
      else parts.push(`Core ${sum.comfy_ready}/${sum.comfy_total} ready`);
      if (loraCnt > 0) parts.push(`${loraCnt} LoRA${loraCnt === 1 ? '' : 's'}`);
      if (sum.llm_ready >= sum.llm_total && sum.llm_total > 0) parts.push('Enhancer Ready');
      pill.textContent = parts.join(' · ');
    } else {
      pill.classList.add('is-missing');
      pill.textContent = `Setup needed (${sum.comfy_ready}/${sum.comfy_total})`;
    }
  }

  const slots = inv.slots || {};
  const allCatalog = Array.isArray(inv.catalog) ? inv.catalog : [];
  const catalog = allCatalog.filter((i) => showInModelView(i.installed, findDownloadForCatalogItem(i)));
  const hiddenCountFor = (slotId) =>
    modelsView === 'installed' ? allCatalog.filter((i) => i.slot === slotId && !i.installed && !i.active).length : 0;
  const missingRequired = required.some((k) => !inv.slots?.[k]?.active_exists);
  const comfyOptions = {
    engineReady: comfyDlAllowed,
    engineMissingTitle: 'Install ComfyUI first before downloading image models',
  };

  // --- Group 1: Image Models (unified family cards) ---
  const comfyBox = document.getElementById('set-models-comfy');
  if (comfyBox) {
    const comfyNotice = !comfyDlAllowed && modelsView !== 'installed' && !missingRequired
      ? `
        <div class="p-3 rounded-xl bg-[var(--fs-field)] border border-[var(--fs-line-0)] flex items-center justify-between gap-2 flex-wrap">
          <div class="min-w-0">
            <div class="text-xs font-medium text-amber-300">ComfyUI engine is not installed yet</div>
            <div class="text-[11px] text-[var(--fs-mut)] mt-0.5">Install ComfyUI (or select an existing ComfyUI folder) before downloading image models.</div>
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            <button type="button" data-action="env-install-comfy" class="btn btn-sm btn-primary text-xs !h-7 btn-compact">Install ComfyUI</button>
            <button type="button" data-action="env-browse-comfy" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Use Existing…</button>
          </div>
        </div>
      `
      : '';
    const families = Array.isArray(inv.families) ? inv.families : [];
    const famReadiness = inv.family_readiness || {};
    const imageFams = families.filter((f) => f && f.group === 'comfy' && f.section === 'comfy');
    const familyCardsHtml = imageFams
      .map((fam) => renderImageFamilyCard(fam, { allCatalog, allFamilies: families, slots, famReadiness, comfyDlAllowed }))
      .filter(Boolean)
      .join('');

    const emptyRow = modelsView === 'installed' && !familyCardsHtml
      ? renderMissingModelRow({ icon: 'unet', title: 'Image Models', target: comfyBox.id })
      : '';

    comfyBox.innerHTML = comfyNotice + `
      <div class="fs-models-families">
        ${familyCardsHtml || emptyRow}
      </div>
    `;
  }

  // --- Group 1b: LoRA Adapters ---
  const lorasBox = document.getElementById('set-models-loras');
  const lorasCntEl = document.getElementById('set-models-loras-count');
  const loraFiles = Array.isArray(slots.lora?.files) ? slots.lora.files.filter((f) => Number(f.size_bytes || 0) > 0) : [];
  if (lorasCntEl) lorasCntEl.textContent = `${loraFiles.length} installed`;
  if (lorasBox) {
    const loraDls = Array.from(downloadsMap.values()).filter(
      (d) => d.slot === 'lora' && (ACTIVE_DL_STATUSES.has(d.status) || d.status === 'paused' || d.status === 'error'),
    );
    const loraFileRows = loraFiles
      .map((f) => {
        const compat = f.compat || null;
        let badgeHtml = `<span class="fs-lora-compat-pill is-unk">Unknown</span>`;
        let subtitle = 'LoRA adapter · select in Edit top bar';
        if (compat && compat.compatible === true) {
          badgeHtml = `<span class="fs-lora-compat-pill is-ok">${esc(compat.short_label || compat.family_name)}</span>`;
          subtitle = `Compatible with ${compat.family_name} · select in Edit top bar`;
        } else if (compat && compat.compatible === false) {
          badgeHtml = `<span class="fs-lora-compat-pill is-warn">${esc(compat.family_name || 'Unsupported')}</span>`;
          subtitle = 'Not compatible with installed Studio image models';
        }
        return renderFlatModelRow({
          iconSvg: MODEL_ICONS.lora,
          title: f.name,
          badgeHtml,
          subtitle,
          specs: [formatBytesShort(f.size_bytes)],
          actionHtml: `<button type="button" data-action="model-delete-local" data-slot="lora" data-name="${esc(f.name)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete LoRA file from disk">Delete</button>`,
        });
      })
      .join('');
    const allLoraLinks = [];
    for (const fam of (Array.isArray(inv.families) ? inv.families : [])) {
      if (fam?.group !== 'comfy' || fam?.section !== 'comfy') continue;
      for (const link of (Array.isArray(fam.lora_links) ? fam.lora_links : [])) {
        if (link?.url && link?.label) allLoraLinks.push(link);
      }
    }
    const loraBrowseBarHtml = allLoraLinks.length
      ? `
        <div class="fs-lora-browse-bar">
          <span class="fs-lora-browse-lbl">Browse compatible LoRAs:</span>
          ${allLoraLinks
            .map(
              (lk) =>
                `<a class="fs-lora-browse-link" href="${esc(lk.url)}" target="_blank" rel="noopener noreferrer">${esc(lk.label)} ↗</a>`,
            )
            .join('')}
        </div>
      `
      : '';
    const loraDlRows = loraDls
      .map((dl) => {
        const st = dl.status || 'queued';
        let act = '';
        if (st === 'downloading' || st === 'queued') {
          act = `<button type="button" data-action="model-download-pause" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary text-xs !h-7 !px-2.5">Pause</button><button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>`;
        } else if (st === 'paused' || st === 'error') {
          act = `<button type="button" data-action="model-download-resume" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-primary text-xs !h-7 !px-2.5">Resume</button><button type="button" data-action="model-download-cancel" data-dl-id="${esc(dl.id)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>`;
        }
        return renderFlatModelRow({
          iconSvg: MODEL_ICONS.lora,
          muted: true,
          title: dl.label || dl.filename,
          subtitle: formatDownloadMeta(dl),
          specs: [inferDownloadSourceLabel(dl)],
          actionHtml: act,
          inlineProgressHtml: renderInlineDlProgress(dl.id, dl),
        });
      })
      .join('');
    if (!loraFileRows && !loraDlRows) {
      lorasBox.innerHTML = `
        <div class="fs-lora-empty">
          <div class="min-w-0">
            <div class="text-xs font-medium text-[var(--fs-text-hi)]">No LoRA adapters installed</div>
            <div class="text-[11px] text-[var(--fs-mut)] mt-0.5">Drop <code>.safetensors</code> files into <code>models/loras</code> or add from URL / local disk.</div>
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            <button type="button" data-action="model-add-open" data-slot="lora" class="btn btn-sm btn-primary text-xs !h-7 btn-compact">+ Add LoRA</button>
            <button type="button" data-action="open-folder" data-target="comfy_loras" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Open Folder</button>
          </div>
        </div>
        ${loraBrowseBarHtml}
      `;
    } else {
      lorasBox.innerHTML = `<div class="fs-generator-list">${loraDlRows}${loraFileRows}</div>${loraBrowseBarHtml}`;
    }
  }

  // --- Group 2: AI Prompt Enhancer (flat rows + mmproj dependency pill) ---
  const llmBox = document.getElementById('set-models-llm');
  const llmModelSlot = slots.llm_model;
  const llmMmprojSlot = slots.llm_mmproj;
  const llmAnyInstalled = Boolean(llmModelSlot?.files?.length || llmMmprojSlot?.files?.length);
  const llmItems = allCatalog.filter((c) => c.slot === 'llm_model' || c.slot === 'llm_mmproj');
  const llmDls = llmItems.map((item) => findDownloadForCatalogItem(item)).filter(Boolean);
  const activeLlmDl = llmDls.find((d) => ACTIVE_DL_STATUSES.has(d.status)) || null;
  if (llmBox) {
    if (!showInModelView(llmAnyInstalled, activeLlmDl)) {
      llmBox.innerHTML = `<div class="fs-generator-list">${renderMissingModelRow({ icon: 'llm', title: 'AI Prompt Enhancer', target: llmBox.id })}</div>`;
    } else if (!llmDlAllowed && !llmAnyInstalled) {
      const pausedOrErrLlmDl = llmDls.find((d) => d.status === 'paused' || d.status === 'error') || null;
      const llmDisplayDl = activeLlmDl || pausedOrErrLlmDl;
      const llmRowHtml = renderFlatModelRow({
        iconSvg: MODEL_ICONS.llm,
        muted: true,
        title: 'Qwen3-VL 4B · AI Prompt Enhancer',
        subtitle: 'Installs llama.cpp + prompt enhancer & vision projector',
        specs: ['Q4_K_M + F16', '3.1 GB'],
        pageUrl: 'https://huggingface.co/noctrex/Huihui-Qwen3-VL-4B-Instruct-abliterated-GGUF',
        actionHtml: `<button type="button" data-action="setup-install-llm-bundle" class="btn btn-sm btn-primary text-xs !h-7 btn-compact">Install Enhancer</button>`,
        inlineProgressHtml: llmDisplayDl ? renderInlineDlProgress(llmDisplayDl.catalog_id || 'llm_bundle', llmDisplayDl) : '',
      });
      llmBox.innerHTML = `<div class="fs-generator-list">${llmRowHtml}</div>`;
    } else {
      const catLlmModelItems = allCatalog.filter((i) => i.slot === 'llm_model');
      const catLlmNames = new Set();
      for (const it of catLlmModelItems) {
        catLlmNames.add(String(it.filename || '').toLowerCase());
        for (const al of (it.aliases || [])) catLlmNames.add(String(al).toLowerCase());
      }
      const llmRows = [];
      for (const item of catLlmModelItems) {
        const dl = findDownloadForCatalogItem(item);
        if (!showInModelView(item.installed, dl)) continue;
        const rowTitle = item.id === 'huihui_qwen3vl_4b_ablit_q4'
          ? 'Qwen3-VL 4B · Uncensored'
          : item.id === 'stock_qwen3vl_4b_q4'
            ? 'Qwen3-VL 4B · Official'
            : item.name;
        const isActiveDl = dl && ['downloading', 'queued', 'pausing', 'cancelling'].includes(dl.status);
        let actionHtml;
        if (item.installed && !isActiveDl) {
          const useOrActive = item.active
            ? `<span class="fs-model-active-pill">Active</span>`
            : `<button type="button" data-action="model-select-local" data-slot="llm_model" data-value="${esc(item.local_name)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Use</button>`;
          actionHtml = `${useOrActive}<button type="button" data-action="model-delete-local" data-slot="llm_model" data-name="${esc(item.local_name)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete model file from disk">Delete</button>`;
        } else {
          actionHtml = renderCatalogItemAction(item, dl, llmDlAllowed, 'Install llama.cpp first before downloading LLM models');
        }
        llmRows.push(renderFlatModelRow({
          iconSvg: MODEL_ICONS.llm,
          muted: !item.installed,
          title: rowTitle,
          subtitle: item.description,
          specs: ['Q4_K_M', `${item.size_gb} GB`],
          pageUrl: item.page_url,
          actionHtml,
          inlineProgressHtml: renderInlineDlProgress(item.id, dl),
        }));
      }
      const localLlmFiles = (llmModelSlot?.files || []).filter((f) => {
        const low = f.filename.toLowerCase();
        return Number(f.size_bytes || 0) > 0 && !low.includes('mmproj') && !catLlmNames.has(low);
      });
      for (const f of localLlmFiles) {
        const useOrActive = f.active
          ? `<span class="fs-model-active-pill">Active</span>`
          : `<button type="button" data-action="model-select-local" data-slot="llm_model" data-value="${esc(f.name)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Use</button>`;
        llmRows.push(renderFlatModelRow({
          iconSvg: MODEL_ICONS.llm,
          title: f.name,
          subtitle: 'Local LLM prompt enhancer',
          specs: [formatBytesShort(f.size_bytes)],
          actionHtml: `${useOrActive}<button type="button" data-action="model-delete-local" data-slot="llm_model" data-name="${esc(f.name)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete model file from disk">Delete</button>`,
        }));
      }

      const mmprojFiles = (llmMmprojSlot?.files || []).filter((f) => Number(f.size_bytes || 0) > 0);
      const mmprojItem = allCatalog.find((i) => i.slot === 'llm_mmproj') || null;
      const mmprojDl = mmprojItem ? findDownloadForCatalogItem(mmprojItem) : null;
      const mmprojCards = [];
      if (mmprojFiles.length) {
        for (const f of mmprojFiles) {
          const actHtml = `${f.active ? `<span class="fs-model-active-pill fs-dep-active">Active</span>` : `<button type="button" data-action="model-select-local" data-slot="llm_mmproj" data-value="${esc(f.name)}" class="btn btn-sm btn-secondary fs-dep-btn">Use</button>`}<button type="button" data-action="model-delete-local" data-slot="llm_mmproj" data-name="${esc(f.name)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn fs-dep-btn fs-dep-del" title="Delete ${esc(f.name)} from disk">Delete</button>`;
          mmprojCards.push(renderDepCard({
            state: 'ok',
            role: 'MMProj',
            title: f.filename.toLowerCase() === 'mmproj-f16.gguf' ? 'Vision Projector (F16)' : f.name,
            filename: f.name,
            sizeText: formatBytesShort(f.size_bytes),
            actionHtml: actHtml,
          }));
        }
      } else if (mmprojItem) {
        const dlBtn = llmDlAllowed
          ? (mmprojDl && ['downloading', 'queued', 'pausing', 'cancelling', 'paused', 'error'].includes(mmprojDl.status)
            ? renderCatalogItemAction(mmprojItem, mmprojDl, llmDlAllowed, 'Install llama.cpp first')
            : `<button type="button" data-action="model-download" data-catalog-id="${esc(mmprojItem.id)}" class="btn btn-sm btn-primary fs-dep-btn">Download</button>`)
          : `<button type="button" data-action="setup-install-llm-bundle" class="btn btn-sm btn-primary fs-dep-btn">Install Enhancer</button>`;
        mmprojCards.push(renderDepCard({
          state: 'miss',
          role: 'MMProj',
          title: 'Vision Projector (F16)',
          tag: 'Required',
          filename: mmprojItem.filename,
          sizeText: `${mmprojItem.size_gb} GB`,
          actionHtml: dlBtn,
          inlineProgressHtml: mmprojDl ? renderInlineDlProgress(mmprojItem.id, mmprojDl) : '',
        }));
      }
      const mmprojDepsHtml = mmprojCards.length
        ? `<div class="fs-dep-section fs-llm-deps"><div class="fs-dep-head"><span class="fs-family-comps-lbl">Dependencies</span></div><div class="fs-dep-grid${mmprojCards.length === 1 ? ' is-single' : ''}">${mmprojCards.join('')}</div></div>`
        : '';

      llmBox.innerHTML = `<div class="fs-generator-list">${llmRows.join('')}${mmprojDepsHtml}</div>`;
    }
  }

  // --- Group 3: Tools (Upscaler + Smart Magic Wand SAM 2.1) ---
  const toolsBox = document.getElementById('set-models-tools');
  const sam = inv.sam || {};
  if (toolsBox) {
    const upscalers = allCatalog.filter((item) => item.slot === 'upscaler');
    const catUpNames = new Set(upscalers.map((i) => String(i.filename || '').toLowerCase()));
    const upscalerRows = catalog.filter((item) => item.slot === 'upscaler').map((item) => {
      const download = findDownloadForCatalogItem(item);
      const isActiveDl = download && ['downloading', 'queued', 'pausing', 'cancelling'].includes(download.status);
      let actionHtml;
      if (item.installed && !isActiveDl) {
        const useOrActive = item.active
          ? `<span class="fs-model-active-pill">Active</span>`
          : `<button type="button" data-action="model-select-local" data-slot="upscaler" data-value="${esc(item.local_name)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Use</button>`;
        actionHtml = `${useOrActive}<button type="button" data-action="model-delete-local" data-slot="upscaler" data-name="${esc(item.local_name)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete upscaler file from disk">Delete</button>`;
      } else {
        actionHtml = renderCatalogItemAction(item, download, comfyDlAllowed, 'Install ComfyUI first before downloading upscaler models');
      }
      return renderFlatModelRow({
        iconSvg: MODEL_ICONS.upscaler,
        muted: !item.installed,
        title: item.display_name || item.name,
        subtitle: item.description,
        specs: [item.size_gb ? formatBytesShort(item.size_gb * 1024 ** 3) : ''],
        pageUrl: item.page_url,
        actionHtml,
        inlineProgressHtml: renderInlineDlProgress(item.id, download),
      });
    });
    const upscalerSlot = slots.upscaler;
    for (const f of (upscalerSlot?.files || [])) {
      if (Number(f.size_bytes || 0) <= 0 || catUpNames.has(f.filename.toLowerCase())) continue;
      const useOrActive = f.active
        ? `<span class="fs-model-active-pill">Active</span>`
        : `<button type="button" data-action="model-select-local" data-slot="upscaler" data-value="${esc(f.name)}" class="btn btn-sm btn-secondary text-xs !h-7 btn-compact">Use</button>`;
      upscalerRows.push(renderFlatModelRow({
        iconSvg: MODEL_ICONS.upscaler,
        title: f.name,
        subtitle: f.active ? 'Active local upscaler' : 'Installed local upscaler',
        specs: [formatBytesShort(f.size_bytes)],
        actionHtml: `${useOrActive}<button type="button" data-action="model-delete-local" data-slot="upscaler" data-name="${esc(f.name)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2" title="Delete upscaler file from disk">Delete</button>`,
      }));
    }

    const samVariants = Array.isArray(sam.variants) ? sam.variants : [];
    const samRows = [];
    for (const variant of samVariants) {
      const download = findDownloadForCatalogItem({ id: variant.catalog_id, filename: variant.id });
      if (!showInModelView(variant.installed, download)) continue;
      samRows.push(renderFlatModelRow({
        iconSvg: MODEL_ICONS.sam,
        muted: !variant.installed,
        title: variant.name,
        subtitle: variant.description,
        specs: ['CPU ONNX', `${variant.size_mb_actual || variant.size_mb} MB`],
        pageUrl: variant.page_url,
        actionHtml: renderSamVariantAction(variant, download),
        inlineProgressHtml: !variant.installed ? renderInlineDlProgress(variant.catalog_id, download) : '',
      }));
    }

    const cfgVar = sam?.configured_variant || 'auto';
    const showSamMode = (samVariants.some((v) => v.installed) || cfgVar === 'off' || modelsView === 'discover') && (samVariants.length || cfgVar === 'off');
    const samModeBarHtml = showSamMode ? (() => {
      const modeLabels = {
        auto: sam?.model ? `Auto · ${sam.model}` : 'Auto (prefer Base+)',
        'sam2.1-base-plus': 'SAM 2.1 Base+',
        'sam2.1-tiny': 'SAM 2.1 Tiny',
        off: 'Off (Color Wand only)',
      };
      const activeModeLabel = modeLabels[cfgVar] || cfgVar;
      const dropdownOpts = [
        `<div class="select-opt ${cfgVar === 'auto' ? 'selected' : ''}" data-action="model-select-sam" data-value="auto">Auto (prefer Base+)</div>`,
        ...samVariants
          .filter((v) => v.installed)
          .map(
            (v) =>
              `<div class="select-opt ${cfgVar === v.id ? 'selected' : ''}" data-action="model-select-sam" data-value="${esc(v.id)}">${esc(v.name)} <span class="text-[10px] text-[var(--fs-mut)] font-mono">(${v.size_mb_actual || v.size_mb} MB)</span></div>`,
          ),
        `<div class="select-opt ${cfgVar === 'off' ? 'selected' : ''}" data-action="model-select-sam" data-value="off">Off (Color Wand only)</div>`,
      ].join('');
      return `
        <div class="fs-sam-mode-bar">
          <div class="min-w-0">
            <span class="text-xs font-medium text-[var(--fs-text-hi)]">Magic Wand Mode</span>
            <span class="fs-sam-mode-sub">CPU ONNX · 0 MB VRAM</span>
          </div>
          <div class="custom-select">
            <button type="button" class="select-btn text-xs" data-action="toggle-dropdown" data-menu="select-model-slot-sam2">
              <span class="truncate font-mono ${sam?.available && cfgVar !== 'off' ? 'text-[var(--fs-text-hi)]' : 'text-[var(--fs-mut)]'}">${esc(activeModeLabel)}</span>
              <svg class="w-3.5 h-3.5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m6 9 6 6 6-6"/></svg>
            </button>
            <div class="select-menu" id="select-model-slot-sam2">
              ${dropdownOpts}
            </div>
          </div>
        </div>
      `;
    })() : '';

    const upGroupHtml = modelsView === 'discover'
      ? (upscalerRows.length ? `<div id="discover-upscaler" class="fs-generator-group">${upscalerRows.join('')}</div>` : '')
      : (upscalerRows.join('') || renderMissingModelRow({ icon: 'upscaler', title: upscalerSlot?.label || 'Upscaler', target: upscalers.length ? 'discover-upscaler' : '' }));
    const samGroupHtml = modelsView === 'discover'
      ? ((samRows.length || samModeBarHtml) ? `<div id="discover-sam" class="fs-generator-group">${samRows.join('')}${samModeBarHtml}</div>` : '')
      : `${samRows.join('') || renderMissingModelRow({ icon: 'sam', title: 'Magic Wand (SAM)', target: samVariants.length ? 'discover-sam' : '' })}${samModeBarHtml}`;

    toolsBox.innerHTML = `<div class="fs-generator-list">${upGroupHtml}${samGroupHtml}</div>`;
  }

  renderDownloadsList();
  renderRestartBanner();
  syncDownloadPolling();
  applyModelsFilter(activeModelFilter);
  renderQuickSetupCard();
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
      const selId = CSS.escape(String(ev.catalog_id));
      document.querySelectorAll(`[data-cat-dl-fill="${selId}"]`).forEach((el) => {
        el.style.width = `${pct}%`;
      });
      document.querySelectorAll(`[data-cat-dl-meta="${selId}"]`).forEach((el) => {
        el.textContent = metaTxt;
      });
      document.querySelectorAll(`[data-cat-dl-stats="${selId}"]`).forEach((el) => {
        el.textContent = bytesTxt;
      });
      document.querySelectorAll(`[data-cat-dl-pct="${selId}"]`).forEach((el) => {
        el.textContent = `${Math.round(pct)}%`;
      });
    }

    updateDownloadsSummaryBar(Array.from(downloadsMap.values()));
    updateModelsNavBadge();
    syncDownloadPolling();
    renderQuickSetupCard();
    return;
  }

  renderDownloadsList();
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
    if (['unet', 'clip', 'vae', 'lora', 'upscaler'].includes(ev.slot)) refreshEditorModels?.();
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
      ? 'text-[10.5px] font-mono text-[var(--fs-mid)]'
      : 'text-[10.5px] font-mono text-amber-400';
  }
  const lowVramHint = document.getElementById('set-low-vram-hint');
  if (lowVramHint && status.gpu?.found) {
    if (status.gpu.recommended_vram_profile) {
      updateRecommendedVramBadge(status.gpu.recommended_vram_profile);
    }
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
    comfyBadge = 'Ready';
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

  const llmBadge = llm.installed ? 'Ready' : 'Optional';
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
    status.comfy_download_target,
    status.jobs?.comfy?.status || 'idle',
    status.jobs?.llm?.status || 'idle',
  ].join(':');
  if (lastInventory && envSig !== lastRenderedEnvSig) {
    lastRenderedEnvSig = envSig;
    renderModelsTab(lastInventory);
  } else {
    lastRenderedEnvSig = envSig;
  }
  syncEnvPolling();
  renderQuickSetupCard();
}

const byId = id => document.getElementById(id);
let includeAI = true;
let packBusy = false;
let modelsView = 'discover';
const userAdvancedOpen = { qwen: null, llm: null, tools: null };
let setupRoute = '';
const required = ['unet','clip','vae'];

async function applyFolder(info) {
  const changing = info.path.toLowerCase() !== (lastEnvStatus?.comfy?.dir || '').toLowerCase();
  if (changing && (state.system?.comfy_online || envJobsMap.get('comfy')?.status === 'running')) {
    throw Error('Stop ComfyUI and finish the current installation before switching folders.');
  }
  if (changing && state.settingsDirty) throw Error('Save or discard your edits in Advanced before switching folders.');
  if (!info.in_progress) {
    if (!info.installed) {
      const res = await apiFetch('/api/env/install/comfy',{method:'POST',json:{target_dir:info.path}});
      onEnvInstallEvent(res.job);
    } else if (changing) {
      if (!await saveConfigPatch({comfy_dir:info.path,comfy_python:''})) throw Error('Could not change the ComfyUI folder.');
    }
  }
  if (inventoryInFlight) await inventoryInFlight;
  await Promise.all([loadModelsInventory({force:true}),loadEnvStatus(),refreshSystemStatusOnly()]);
  selectView('discover');
  return info.installed && required.every(k => lastInventory?.slots?.[k]?.active_exists);
}

function selectView(view) {
  modelsView = view;
  userAdvancedOpen.qwen = null;
  userAdvancedOpen.llm = null;
  userAdvancedOpen.tools = null;
  catalogSlotOverrides.clear();
  byId('model-views').querySelectorAll('button').forEach(b => {
    b.classList.toggle('active', b.dataset.view === view);
    b.setAttribute('aria-pressed', String(b.dataset.view === view));
  });
  byId('models-local-hint').classList.toggle('hidden', view !== 'installed');
  if (lastInventory) renderModelsTab(lastInventory);
}

async function addPack(pack) {
  const res = await apiFetch('/api/models/download-pack',{method:'POST',json:{pack}});
  if (res.skipped?.some(item => item.reason === 'activated_existing')) {
    const cfg = await apiFetch('/api/config');
    if (cfg.comfy_unet && cfg.comfy_unet !== currentConfig?.comfy_unet) {
      await apiFetch('/api/ui-settings', {method:'PUT',json:{model:cfg.comfy_unet}});
      await refreshEditorModels?.({ reloadSettings: true });
    }
    currentConfig = cfg;
  }
  for (const dl of res.downloads || []) upsertDownload(dl);
  renderDownloadsList();
  syncDownloadPolling();
}

async function setupBase() {
  if (packBusy) return;
  packBusy = true;
  const extra = includeAI && (!getEngineFlags().llmExeOk || ['llm_model','llm_mmproj'].some(k=>!lastInventory.slots[k]?.active_exists));
  renderQuickSetupCard();
  try {
    await addPack('required');
    if (extra) {
      if (getEngineFlags().llmExeOk) await addPack('llm');
      else if (!getEngineFlags().llmInstalling) {
        const res = await apiFetch('/api/env/install/llm',{method:'POST',json:{with_models:true}});
        onEnvInstallEvent(res.job);
      }
    }
    inviteTour();
  } catch (err) {
    showToast(err.message,'err',6000);
  } finally {
    packBusy = false;
    await Promise.all([loadModelsInventory({force:true}),refreshSystemStatusOnly(),loadEnvStatus()]);
    renderQuickSetupCard();
  }
}

export function isTransferPopoverOpen() {
  const pop = byId('transfer-popover');
  return Boolean(pop && !pop.classList.contains('hidden'));
}

export function closeTransferPopover() {
  transferOpen(false);
}

function transferOpen(open) {
  byId('transfer-popover')?.classList.toggle('hidden', !open);
  byId('transfer-button')?.setAttribute('aria-expanded',String(open));
  if (open) renderQuickSetupCard();
}

function shortTransferName(dl) {
  const raw = String(dl?.label || dl?.filename || 'Model')
    .replace(/\.(safetensors|gguf|pth|onnx|bin|pt)$/i, '')
    .replace(/\s*\([^)]*\)\s*/g, ' ')
    .trim();
  const compact = raw
    .replace(/^Qwen\s+Image\s+2\.1/i, 'Qwen 2.1')
    .replace(/^Huihui\s+Qwen3-VL\s+4B.*$/i, 'Qwen3-VL 4B')
    .replace(/^Qwen3-VL\s+8B\s+Encoder/i, 'Qwen3-VL 8B')
    .replace(/^SAM\s+2\.1\s+Hiera\s+/i, 'SAM 2.1 ')
    .trim();
  return compact.length > 22 ? `${compact.slice(0, 21).trimEnd()}…` : compact;
}

function renderTransfers(items) {
  const jobs = [...envJobsMap.values()].filter(j => ['running','error'].includes(j.status));
  const jobsHtml = jobs.map(j => {
    const pct = Math.max(0, Math.min(100, Math.round(Number(j.pct || 0))));
    const isErr = j.status === 'error';
    const name = j.target === 'comfy' ? 'ComfyUI' : 'llama.cpp';
    const msg = j.error || j.phase || (isErr ? 'Installation failed' : 'Installing…');
    return `
      <div class="fs-dl-engine-card">
        <div class="flex items-center justify-between gap-2">
          <div class="min-w-0">
            <div class="text-xs font-medium text-[var(--fs-text-hi)] truncate">${esc(name)}</div>
            <div class="text-[10.5px] font-mono ${isErr ? 'text-rose-400' : 'text-[var(--fs-mut)]'} truncate">${esc(msg)}</div>
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            <span class="text-[10.5px] font-mono text-[var(--fs-mut)]">${pct}%</span>
            ${j.status === 'running' ? `<button type="button" data-action="env-cancel-install" data-target="${esc(j.target)}" class="btn btn-sm btn-secondary fs-dl-cancel-btn text-xs !h-7 !px-2">Cancel</button>` : ''}
          </div>
        </div>
        <div class="fs-dl-bar">
          <div class="fs-dl-fill ${isErr ? 'is-error' : ''}" style="width: ${pct}%;"></div>
        </div>
      </div>
    `;
  }).join('');
  const hasEngineErr = jobs.some(j => j.status === 'error');
  const engEl = byId('downloads-engine');
  if (engEl) {
    engEl.classList.toggle('hidden', !jobsHtml);
    engEl.innerHTML = jobsHtml
      ? `<div class="fs-dl-engine-list">${jobsHtml}</div>${hasEngineErr ? '<div class="fs-dl-engine-foot"><button type="button" class="btn btn-secondary btn-sm" data-action="settings-jump" data-section="services">Manage engines →</button></div>' : ''}`
      : '';
  }
  updateModelsNavBadge();

  const activeItems = items.filter(d => ACTIVE_DL_STATUSES.has(d.status));
  const runningJobs = jobs.filter(j => j.status === 'running');
  const errItems = items.filter(d => d.status === 'error');
  const errJobs = jobs.filter(j => j.status === 'error');
  const pausedItems = items.filter(d => d.status === 'paused');

  const btn = byId('transfer-button');
  const btnLbl = byId('transfer-btn-label');
  if (btn && btnLbl) {
    btn.classList.remove('is-active', 'is-paused', 'is-error');
    if (activeItems.length > 0) {
      const primary = activeItems.find(d => d.status === 'downloading') || activeItems[0];
      const extra = activeItems.length > 1 ? ` +${activeItems.length - 1}` : '';
      let text;
      if (primary.status === 'downloading' && Number(primary.total_bytes || 0) > 0) {
        text = `${shortTransferName(primary)} · ${Math.round(Number(primary.pct || 0))}%${extra}`;
      } else if (primary.status === 'downloading') {
        text = `${shortTransferName(primary)} · ${primary.speed_mbps ? `${primary.speed_mbps} MB/s` : '…'}${extra}`;
      } else if (primary.status === 'pausing') {
        text = 'Pausing…';
      } else if (primary.status === 'cancelling') {
        text = 'Cancelling…';
      } else {
        text = `${shortTransferName(primary)} · Queued${extra}`;
      }
      btn.classList.add('is-active');
      btnLbl.textContent = text;
      btn.title = text;
      btn.setAttribute('aria-label', `Downloads: ${text}`);
    } else if (runningJobs.length > 0) {
      const j = runningJobs[0];
      const text = `${j.target === 'comfy' ? 'ComfyUI' : 'llama.cpp'} · ${Math.round(Number(j.pct || 0))}%`;
      btn.classList.add('is-active');
      btnLbl.textContent = text;
      btn.title = text;
      btn.setAttribute('aria-label', `Installing: ${text}`);
    } else if (errItems.length > 0 || errJobs.length > 0) {
      const text = 'Download issue';
      btn.classList.add('is-error');
      btnLbl.textContent = text;
      btn.title = text;
      btn.setAttribute('aria-label', text);
    } else if (pausedItems.length > 0) {
      const text = `Paused · ${pausedItems.length}`;
      btn.classList.add('is-paused');
      btnLbl.textContent = text;
      btn.title = text;
      btn.setAttribute('aria-label', `Downloads: ${text}`);
    } else {
      btnLbl.textContent = '';
      btn.title = 'Downloads';
      btn.setAttribute('aria-label', 'Downloads');
    }
  }

  const footer = byId('transfer-footer');
  if (footer) {
    const fHtml =
      `<button type="button" class="btn btn-sm btn-secondary" data-action="settings-jump" data-section="models" data-expand-downloads="1">Manage in Models →</button>` +
      (errJobs.length ? `<button type="button" class="btn btn-sm btn-secondary" data-action="settings-jump" data-section="services">Manage engines →</button>` : '');
    if (footer.dataset.sig !== fHtml) {
      footer.dataset.sig = fHtml;
      footer.innerHTML = fHtml;
    }
  }

  const summary = byId('transfer-summary');
  if (summary.closest('.hidden')) return;
  const popJobsHtml = jobs.map(j => {
    const pct = Math.max(0, Math.min(100, Math.round(Number(j.pct || 0))));
    const isErr = j.status === 'error';
    const name = j.target === 'comfy' ? 'ComfyUI' : 'llama.cpp';
    const msg = j.error || j.phase || (isErr ? 'Installation failed' : 'Installing…');
    return `
      <div class="fs-transfer-item">
        <div class="fs-transfer-item-top">
          <div class="fs-transfer-item-info">
            <div class="fs-transfer-item-name">${esc(name)}</div>
            <div class="fs-transfer-item-meta ${isErr ? 'is-error' : ''}">${esc(msg)}</div>
          </div>
          <div class="fs-transfer-item-actions">
            <span class="fs-transfer-item-meta">${pct}%</span>
            ${j.status === 'running' ? `<button type="button" class="btn btn-sm btn-secondary fs-dl-cancel-btn !h-7 !px-2 text-xs" data-action="env-cancel-install" data-target="${esc(j.target)}">Cancel</button>` : ''}
          </div>
        </div>
        <div class="fs-dl-bar"><div class="fs-dl-fill ${isErr ? 'is-error' : ''}" style="width: ${pct}%;"></div></div>
      </div>
    `;
  }).join('');
  const popItemsHtml = items.map(d => {
    const st = d.status || 'queued';
    const pct = Math.max(0, Math.min(100, Number(d.pct || 0)));
    const isPaused = st === 'paused' || st === 'error';
    const isErr = st === 'error';
    const fillCls = isErr || st === 'cancelling' ? 'is-error' : st === 'paused' || st === 'pausing' ? 'is-paused' : '';
    const controls = [];
    if (st === 'downloading' || st === 'queued') {
      controls.push(`<button type="button" class="btn btn-sm btn-secondary !h-7 !px-2 text-xs" data-action="model-download-pause" data-dl-id="${esc(d.id)}">Pause</button>`);
      controls.push(`<button type="button" class="btn btn-sm btn-secondary fs-dl-cancel-btn !h-7 !px-2 text-xs" data-action="model-download-cancel" data-dl-id="${esc(d.id)}">Cancel</button>`);
    } else if (isPaused) {
      controls.push(`<button type="button" class="btn btn-sm btn-secondary !h-7 !px-2 text-xs" data-action="model-download-resume" data-dl-id="${esc(d.id)}">${isErr && !Number(d.downloaded_bytes || 0) ? 'Retry' : 'Resume'}</button>`);
      controls.push(`<button type="button" class="btn btn-sm btn-secondary fs-dl-cancel-btn !h-7 !px-2 text-xs" data-action="model-download-cancel" data-dl-id="${esc(d.id)}">Cancel</button>`);
    }
    return `
      <div class="fs-transfer-item">
        <div class="fs-transfer-item-top">
          <div class="fs-transfer-item-info">
            <div class="fs-transfer-item-name" title="${esc(d.filename)}">${esc(d.label || d.filename)}</div>
            <div class="fs-transfer-item-meta ${isErr ? 'is-error' : ''}">${esc(formatDownloadMeta(d))}</div>
          </div>
          <div class="fs-transfer-item-actions">${controls.join('')}</div>
        </div>
        <div class="fs-dl-bar"><div class="fs-dl-fill ${fillCls}" style="width: ${pct}%;"></div></div>
      </div>
    `;
  }).join('');
  const content = popJobsHtml + popItemsHtml || 'No active downloads';
  if (summary.dataset.content !== content) {
    summary.dataset.content = content;
    summary.innerHTML = content;
  }
}

export function renderQuickSetupCard() {
  const items = [...downloadsMap.values()].filter(d => ACTIVE_DL_STATUSES.has(d.status) || ['paused','error'].includes(d.status));
  renderTransfers(items);
  if (!lastEnvStatus || !lastInventory || !currentConfig) return;
  const { comfyEngineOk, comfyInstalling, llmExeOk, llmInstalling } = getEngineFlags();
  const env = lastEnvStatus;
  const ready = state.system?.comfy_ready;
  firstVisit(comfyEngineOk || comfyInstalling || ready || env.comfy?.installed, env.comfy?.dir || currentConfig.comfy_dir, hadExplicitInitHash);
  const missing = required.filter(k=>!lastInventory.slots?.[k]?.active_exists);
  const task = items.find(d => missing.includes(d.slot));
  const outstanding = missing.filter(k=>!items.some(d=>d.slot === k));
  const failed = envJobsMap.get('comfy')?.status === 'error';
  setupRoute = ready ? (state.system?.comfy_online === false ? 'start' : '') :
    comfyInstalling ? 'services' : task ? 'models-dl' : !comfyEngineOk || failed || !missing.length ? 'services' : 'models';
  const label = !setupRoute ? '' : setupRoute === 'start' ? (serviceTransition.comfy ? 'Starting ComfyUI…' : 'Start ComfyUI') : comfyInstalling ? 'Installing ComfyUI…' :
    task ? ({paused:'Downloads paused',error:'Check downloads'}[task.status] || 'Downloading models…') : 'Set up generation';
  const busy = setupRoute === 'start' && Boolean(serviceTransition.comfy);
  const title = !setupRoute
    ? ''
    : setupRoute === 'start'
      ? (serviceTransition.comfy ? 'ComfyUI is starting…' : 'Start ComfyUI backend via system tray')
      : comfyInstalling
        ? 'ComfyUI installation in progress — click to view in Settings → Engines'
        : task
          ? (task.status === 'paused'
              ? 'Model downloads are paused — click to resume'
              : task.status === 'error'
                ? 'A model download failed — click to check'
                : 'Downloading required models — click to view progress')
          : (getComfyReadinessMessage() || 'Open setup in Settings');
  const prevSs = state.setupState;
  if (state.setupLabel !== label || !prevSs || prevSs.busy !== busy || prevSs.title !== title || prevSs.route !== setupRoute) {
    setState({ setupLabel: label, setupState: { route: setupRoute, label, busy, title } });
  }

  const card = byId('set-quick-setup-card');
  card.classList.toggle('hidden', !missing.length || modelsView !== 'discover');
  if (card.classList.contains('hidden')) return;
  const high = ['12gb','16gb+'].includes(selectedVramProfile);
  const ids = ['qwen21_uc_int8', high?'qwen3vl_8b_int8':'qwen3vl_8b_w4a8','qwen21_vae_bf16'];
  const size = list => (lastInventory.catalog || []).filter(i=>list.includes(i.id) && !i.installed && !items.some(d=>d.slot===i.slot) && !lastInventory.slots[i.slot]?.active_exists)
    .reduce((n,i)=>n+Number(i.size_gb||0),0).toFixed(1);
  const aiMissing = !llmExeOk || ['llm_model','llm_mmproj'].some(k=>!lastInventory.slots[k]?.active_exists);
  const canQueue = comfyEngineOk || comfyInstalling || env.comfy_download_target;
  const low = env.gpu?.vram_mb && env.gpu.vram_mb < 8192;
  const manage = '<button type="button" class="btn btn-sm btn-secondary" data-action="model-downloads-show">View queue ↓</button>';
  const aiGb = size(['huihui_qwen3vl_4b_ablit_q4','qwen3vl_4b_mmproj_f16']);
  const aiSizeLabel = Number(aiGb) > 0 ? `~${aiGb} GB` : 'llama.cpp runtime';
  const remainingLabel = !outstanding.length && task ? 'Queued in Downloads' : `~${size(ids)} GB remaining`;
  const html = `<div class="fs-sec">Recommended · ${esc(selectedVramProfile.toUpperCase())} profile</div>
    <h3>Qwen Image 2.1 · Base set</h3>
    <p>Uncensored INT8 · Qwen3-VL 8B ${high?'INT8':'W4A8'} · VAE &nbsp; / &nbsp; ${remainingLabel}</p>
    ${low ? '<p class="text-amber-300">Less than 8 GB VRAM detected. Generation may be slow or run out of memory.</p>':''}
    ${failed ? '<p class="text-amber-300">ComfyUI installation failed. Retry in Engines. Model downloads can continue.</p>':''}
    ${canQueue && aiMissing && !llmInstalling && outstanding.length ? `<label class="fs-qs-check-label"><input type="checkbox" id="include-ai" class="fs-check" ${includeAI?'checked':''}><span>Include AI Enhancer · llama.cpp + Qwen3-VL 4B + MMProj (${aiSizeLabel}). Auto-enhance stays off by default.</span></label>` : ''}
    <div class="fs-setup-actions">${canQueue && !comfyInstalling && !task ? button('welcome-open','Setup wizard') : ''}
      ${task ? manage : ''}
      ${canQueue ? (outstanding.length ? button('setup-base', packBusy?'Queueing…':task?'Add missing files':'Install base set',true) : '') : button('welcome-open','Choose ComfyUI folder',true)}</div>`;
  if (card.dataset.signature !== html) {
    card.dataset.signature = html;
    card.innerHTML = html;
    if (byId('include-ai')) byId('include-ai').onchange = e => {includeAI = e.target.checked;};
    if (packBusy) card.querySelectorAll('input,button').forEach(b => b.disabled = true);
  }
}

export function generationSetup() {
  if (setupRoute === 'start') return handleServiceAction('comfy','start');
  if (setupRoute === 'models-dl') {
    settingsNavCb?.('models');
    downloadsExpanded = true;
    renderDownloadsList();
    requestAnimationFrame(() => {
      byId('set-downloads-wrap')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    });
    return;
  }
  if (setupRoute === 'services' && !lastEnvStatus?.comfy?.installed && !envJobsMap.get('comfy')) {
    return welcomeAction('welcome-open',lastEnvStatus?.comfy?.dir || currentConfig?.comfy_dir || '');
  }
  settingsNavCb?.(setupRoute || 'models');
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

  if (job.status === 'error' && prev?.status !== 'error') loadEnvStatus();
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
  const samAutoUnloadEl = document.getElementById('cfg-sam-auto-unload');
  if (samAutoUnloadEl) samAutoUnloadEl.checked = cfg.sam_auto_unload !== false;
  updateVramProfileUI(String(cfg.vram_profile || '8gb').toLowerCase());
  const perfExtra = document.getElementById('cfg-perf-extra-args');
  if (perfExtra && document.activeElement !== perfExtra) {
    perfExtra.value = cfg.comfy_extra_args || '';
  }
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
      if (!state.settingsDirty || [...TEXT_FORM_KEYS].every(k => k in patch)) {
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
    syncPendingPerfRestart(currentConfig);
    const launchKeys = Object.keys(patch || {});
    const isPerfOnlyPatch = launchKeys.length > 0 && launchKeys.every((k) => k === 'vram_profile' || k === 'comfy_extra_args');
    const launchChanged = LAUNCH_AFFECTING_KEYS.some(
      (k) => k in patch && String(prevCfg[k] ?? '') !== String(res.config?.[k] ?? patch[k] ?? ''),
    );
    const anyOnline = Boolean(state.system?.comfy_online || state.system?.llm_online);
    const needRestartToast = isPerfOnlyPatch
      ? (pendingPerfRestart.comfy || pendingPerfRestart.llm)
      : (launchChanged && anyOnline);
    if (needRestartToast) {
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
        ? `The optional llama.cpp engine is not installed yet, so LLM Sidecar cannot start to ${actionLabel}. Install llama.cpp in Settings → Engines, or disable Auto-enhance.`
        : `The LLM Sidecar GGUF / MMProj model files are not downloaded yet, so the sidecar cannot start to ${actionLabel}. Download them in Settings → Models, or disable Auto-enhance.`,
      confirmLabel: missingEngine ? 'Open Engines' : 'Open Models',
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

  const prevErr = sysStatus?.service_errors?.llm || lastPreflightData?.service_errors?.llm || '';
  const prevErrSeq = Number(sysStatus?.service_error_seqs?.llm || state.system?.service_error_seqs?.llm || 0);
  const myLlmSeq = ++serviceTransitionSeq.llm;
  serviceTransition.llm = 'starting';
  renderQuickSetupCard();
  try {
    await apiFetch('/api/system/service/llm/start', { method: 'POST' });
  } catch (err) {
    if (serviceTransitionSeq.llm === myLlmSeq) serviceTransition.llm = null;
    renderQuickSetupCard();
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
        if (serviceTransitionSeq.llm === myLlmSeq) serviceTransition.llm = null;
        renderQuickSetupCard();
        showToast('LLM Sidecar is online', 'ok', 2000);
        return { ready: true, started: true };
      }
      const svcErr = st?.service_errors?.llm || '';
      const curErrSeq = Number(st?.service_error_seqs?.llm || 0);
      if (svcErr && (curErrSeq > prevErrSeq || (curErrSeq === 0 && svcErr !== prevErr))) {
        if (serviceTransitionSeq.llm === myLlmSeq) serviceTransition.llm = null;
        renderQuickSetupCard();
        showToast(`LLM Sidecar failed to start: ${svcErr}`, 'err', 5000);
        return { ready: false, error: svcErr };
      }
    } catch (_) {}
  }

  if (serviceTransitionSeq.llm === myLlmSeq) serviceTransition.llm = null;
  renderQuickSetupCard();
  showToast('LLM Sidecar did not come online within 60s — check Settings → Advanced → Open Logs', 'err', 5000);
  return { ready: false, error: 'timeout' };
}

async function waitForServiceOnline(svc, { action = 'start', timeoutMs = 90000, prevError = '', prevErrorSeq = 0 } = {}) {
  const onlineKey = svc === 'comfy' ? 'comfy_online' : 'llm_online';
  const label = svc === 'comfy' ? 'ComfyUI' : 'LLM Sidecar';
  const startedAt = Date.now();
  const deadline = startedAt + timeoutMs;

  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 1500));
    try {
      const st = await apiFetch('/api/system/status');
      const svcErr = st?.service_errors?.[svc] || '';
      const curErrSeq = Number(st?.service_error_seqs?.[svc] || 0);
      if (svcErr && (curErrSeq > prevErrorSeq || (curErrSeq === 0 && svcErr !== prevError))) {
        serviceTransition[svc] = null;
        serviceTransitionSawDown[svc] = false;
        renderSystemStats(st);
        renderQuickSetupCard();
        loadPreflight({ autoExpandOnIssue: false, force: true });
        showToast(`${label} failed to start: ${svcErr}`, 'err', 5000);
        return { ready: false, error: svcErr };
      }
      if (action === 'restart' && st?.[onlineKey] === false) {
        serviceTransitionSawDown[svc] = true;
      }
      const restartReady = action !== 'restart' || serviceTransitionSawDown[svc] || (Date.now() - startedAt) >= 9000;
      if (st?.[onlineKey] && restartReady) {
        serviceTransition[svc] = null;
        serviceTransitionSawDown[svc] = false;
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
  serviceTransitionSawDown[svc] = false;
  await refreshSystemStatusOnly().catch(() => {});
  renderQuickSetupCard();
  showToast(`${label} did not come online within ${Math.round(timeoutMs / 1000)}s — check Settings → Advanced → Open Logs`, 'err', 5000);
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

  const prevErr = sysStatus?.service_errors?.comfy || lastPreflightData?.service_errors?.comfy || '';
  const prevErrSeq = Number(sysStatus?.service_error_seqs?.comfy || state.system?.service_error_seqs?.comfy || 0);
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
  return await waitForServiceOnline('comfy', { action: 'start', timeoutMs: 90000, prevError: prevErr, prevErrorSeq: prevErrSeq });
}

async function handleServiceAction(svc, action) {
  if (serviceTransition[svc]) return;
  const label = svc === 'comfy' ? 'ComfyUI' : 'LLM Sidecar';
  const prevErr = state.system?.service_errors?.[svc] || lastPreflightData?.service_errors?.[svc] || '';
  const prevErrSeq = Number(state.system?.service_error_seqs?.[svc] || 0);
  const mySeq = ++serviceTransitionSeq[svc];
  serviceTransition[svc] = action === 'restart' ? 'restarting' : action === 'start' ? 'starting' : 'stopping';
  serviceTransitionSawDown[svc] = false;
  if (state.system) renderSystemStats({ ...state.system });
  renderQuickSetupCard();

  try {
    await apiFetch(`/api/system/service/${encodeURIComponent(svc)}/${encodeURIComponent(action)}`, { method: 'POST' });
    if (action === 'restart' || action === 'start') {
      if (action === 'restart' && svc === 'llm') pendingRestartServices.llm = false;
      snapshotPerfBaseline(svc, currentConfig);
      syncPendingPerfRestart();
    }
    if (action === 'start' || action === 'restart') {
      showToast(`${label}: ${action === 'restart' ? 'restarting' : 'starting'}…`, 'info', 2500);
      await waitForServiceOnline(svc, { action, timeoutMs: 90000, prevError: prevErr, prevErrorSeq: prevErrSeq });
    } else {
      showToast(`${label}: stop requested via tray`, 'ok', 2200);
      setTimeout(async () => {
        if (serviceTransitionSeq[svc] === mySeq) {
          serviceTransition[svc] = null;
        }
        await refreshSystemStatusOnly().catch(() => {});
        renderQuickSetupCard();
        loadPreflight({ autoExpandOnIssue: false });
      }, 1500);
    }
  } catch (err) {
    if (serviceTransitionSeq[svc] === mySeq) {
      serviceTransition[svc] = null;
    }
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
  if (action.startsWith('welcome-') || action.startsWith('tour-')) {
    return welcomeAction(action,lastEnvStatus?.comfy?.dir || currentConfig?.comfy_dir || '');
  }
  switch (action) {
    case 'setup-base': return setupBase();
    case 'models-view': {
      const { target, view } = el.dataset;
      if (!target) return selectView(view);
      applyModelsFilter(el.closest('[data-model-group]')?.dataset.modelGroup);
      selectView('discover');
      const section = byId(target);
      if (!section) return;
      const details = section.closest('details');
      if (details) details.open = true;
      section.classList.add('is-highlighted');
      section.tabIndex = -1;
      section.focus({ preventScroll: true });
      const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      section.scrollIntoView({ behavior: reducedMotion ? 'instant' : 'smooth', block: 'center' });
      setTimeout(() => section.classList.remove('is-highlighted'), 3000);
      return;
    }
    case 'model-add-toggle': {
      const box = byId('set-models-add-box');
      if (!box) return;
      box.open = !box.open;
      syncModelAddActivateVisibility();
      if (box.open) box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      return;
    }
    case 'model-add-open': {
      const box = byId('set-models-add-box');
      const slotSel = byId('model-add-slot');
      if (slotSel && el?.dataset?.slot) slotSel.value = el.dataset.slot;
      if (el?.dataset?.slot === 'lora') setModelAddMode('import');
      syncModelAddActivateVisibility();
      if (box) {
        box.open = true;
        box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
      requestAnimationFrame(() => {
        const urlPane = byId('model-add-pane-url');
        if (urlPane && !urlPane.classList.contains('hidden')) byId('model-custom-url')?.focus();
        else byId('model-import-path')?.focus();
      });
      return;
    }
    case 'model-open-in-edit': {
      const modelId = el?.dataset?.value;
      if (modelId && openModelInEditCb) openModelInEditCb(modelId);
      return;
    }
    case 'model-add-mode': {
      setModelAddMode(el.dataset.mode === 'import' ? 'import' : 'url');
      return;
    }
    case 'model-import-mode': {
      const mode = el.dataset.mode === 'move' ? 'move' : 'copy';
      document.querySelectorAll('#model-import-mode-seg .fs-seg-btn').forEach((b) => {
        b.classList.toggle('active', b.dataset.mode === mode);
      });
      return;
    }
    case 'model-custom-download': {
      const slot = document.getElementById('model-add-slot')?.value || 'unet';
      const customUrl = (document.getElementById('model-custom-url')?.value || '').trim();
      const filename = (document.getElementById('model-custom-filename')?.value || '').trim() || undefined;
      const sha256 = (document.getElementById('model-custom-sha256')?.value || '').trim() || undefined;
      const activate = Boolean(document.getElementById('model-custom-activate')?.checked);
      if (!customUrl) {
        showToast('Enter a public HTTPS URL to download', 'warn', 2600);
        return;
      }
      el.disabled = true;
      try {
        const res = await apiFetch('/api/models/download', {
          method: 'POST',
          json: { custom_url: customUrl, slot, filename, sha256, activate },
        });
        if (res?.download) {
          downloadsUserCollapsed = false;
          downloadsExpanded = true;
          upsertDownload(res.download);
          renderDownloadsList();
          if (lastInventory) renderModelsTab(lastInventory);
          syncDownloadPolling();
          showToast(`Queued download: ${res.download.filename || slot}`, 'ok', 2800);
          const urlEl = document.getElementById('model-custom-url');
          const fnEl = document.getElementById('model-custom-filename');
          const shaEl = document.getElementById('model-custom-sha256');
          if (urlEl) urlEl.value = '';
          if (fnEl) fnEl.value = '';
          if (shaEl) shaEl.value = '';
        }
      } catch (err) {
        showToast(err?.message || 'Failed to queue custom download', 'err', 4000);
      } finally {
        el.disabled = false;
      }
      return;
    }
    case 'model-import-browse': {
      if (browseInFlight) {
        showToast('File picker is already open — check your taskbar or Alt+Tab', 'info', 2600);
        return;
      }
      browseInFlight = true;
      const slot = document.getElementById('model-add-slot')?.value || 'unet';
      const curPath = (document.getElementById('model-import-path')?.value || '').trim();
      el.disabled = true;
      try {
        const res = await apiFetch('/api/system/browse-file', {
          method: 'POST',
          json: { slot, initial_dir: curPath || undefined },
        });
        if (res?.ok && res.path) {
          const pathEl = document.getElementById('model-import-path');
          if (pathEl) pathEl.value = res.path;
        }
      } catch (err) {
        showToast(err?.message || 'Could not open file picker', 'err', 3200);
      } finally {
        browseInFlight = false;
        el.disabled = false;
      }
      return;
    }
    case 'model-import-submit': {
      const slot = document.getElementById('model-add-slot')?.value || 'unet';
      const sourcePath = (document.getElementById('model-import-path')?.value || '').trim();
      const filename = (document.getElementById('model-import-filename')?.value || '').trim() || undefined;
      const activate = Boolean(document.getElementById('model-import-activate')?.checked);
      const activeModeBtn = document.querySelector('#model-import-mode-seg .fs-seg-btn.active');
      const mode = activeModeBtn?.dataset.mode === 'move' ? 'move' : 'copy';
      if (!sourcePath) {
        showToast('Select a local model file first', 'warn', 2600);
        return;
      }
      el.disabled = true;
      try {
        const res = await apiFetch('/api/models/import', {
          method: 'POST',
          json: { slot, source_path: sourcePath, mode, filename, activate },
        });
        if (res?.ok) {
          if (slot === 'lora' && res.compat?.compatible === false) {
            showToast(
              `${res.filename} imported, but detected ${res.compat.family_name} — incompatible with Studio models`,
              'warn',
              5200,
            );
          } else if (slot === 'lora' && res.compat?.compatible === true) {
            showToast(
              `${res.filename} imported · Compatible with ${res.compat.family_name}`,
              'ok',
              3400,
            );
          } else {
            showToast(
              `${res.filename} imported (${mode === 'move' ? 'moved' : 'copied'})${res.activated ? ' & activated' : ''}`,
              'ok',
              3200,
            );
          }
          const pathEl = document.getElementById('model-import-path');
          const fnEl = document.getElementById('model-import-filename');
          if (pathEl) pathEl.value = '';
          if (fnEl) fnEl.value = '';
          if (res.activated) {
            const grp = ['llm_model', 'llm_mmproj'].includes(slot) ? 'llm' : 'comfy';
            if (grp === 'llm' && state.system?.llm_online) pendingRestartServices.llm = true;
            if (grp === 'comfy' && state.system?.comfy_online) pendingRestartServices.comfy = true;
          }
          await loadModelsInventory({ force: true });
          loadPreflight({ autoExpandOnIssue: false, force: true });
          if (['unet', 'clip', 'vae', 'lora', 'upscaler'].includes(slot)) refreshEditorModels?.();
        }
      } catch (err) {
        showToast(err?.message || 'Model import failed', 'err', 4200);
      } finally {
        el.disabled = false;
      }
      return;
    }
    case 'transfer-toggle': return transferOpen(byId('transfer-popover').classList.contains('hidden'));
    case 'settings-nav':
      switchSettingsSection(el?.dataset?.section || 'services');
      return;

    case 'settings-jump': {
      const sec = el?.dataset?.section || 'models';
      const expandDl = el?.dataset?.expandDownloads === '1' || sec === 'downloads';
      transferOpen(false);
      if (state.activeTab !== 'settings') settingsNavCb?.(sec === 'downloads' ? 'models' : sec);
      else switchSettingsSection(sec);
      if (sec === 'models' && el?.dataset?.modelFilter) {
        applyModelsFilter(el.dataset.modelFilter);
      }
      if (expandDl) {
        downloadsExpanded = true;
        renderDownloadsList();
        requestAnimationFrame(() => {
          const target = !byId('set-downloads-wrap')?.classList.contains('hidden')
            ? byId('set-downloads-wrap')
            : byId('downloads-engine');
          target?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        });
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

    case 'save-custom-extra-args': {
      const perfInp = document.getElementById('cfg-perf-extra-args');
      const val = (perfInp?.value || '').trim();
      const ok = await saveConfigPatch({ comfy_extra_args: val });
      if (ok) {
        const advInp = document.getElementById('cfg-comfy-extra-args');
        if (advInp) advInp.value = val;
        updateVramProfileUI(selectedVramProfile);
      }
      return ok;
    }

    case 'perf-restart-engines': {
      const targets = [];
      if (pendingPerfRestart.comfy && state.system?.comfy_online) targets.push('comfy');
      if (pendingPerfRestart.llm && state.system?.llm_online) targets.push('llm');
      if (!targets.length) return;
      await Promise.all(targets.map((svc) => handleServiceAction(svc, 'restart')));
      renderRestartBanner();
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
      const wasOpen = el?.dataset?.open === '1';
      catalogSlotOverrides.set(slot, !wasOpen);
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
      if (saved && ['unet', 'clip', 'vae', 'upscaler'].includes(slotId)) {
        await apiFetch('/api/ui-settings', slotId === 'unet' ? { method: 'PUT', json: { model: val } } : { method: 'GET' })
          .then(() => refreshEditorModels?.({ reloadSettings: slotId === 'unet' }))
          .catch(() => {});
      }
      if (saved) {
        await loadModelsInventory({ force: true });
        if (required.includes(slotId) && required.every(k => lastInventory?.slots?.[k]?.active_exists)) inviteTour();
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
        if (catItem?.slot) catalogSlotOverrides.delete(catItem.slot);
        const slotObj = catItem ? lastInventory?.slots?.[catItem.slot] : null;
        const isOptionalComfy = Boolean(catItem?.group === 'comfy' && catItem?.family && catItem.family !== 'qwen21');
        const autoActivate = isOptionalComfy ? false : !(slotObj && slotObj.active_exists);
        const res = await apiFetch('/api/models/download', {
          method: 'POST',
          json: { catalog_id: catId, activate: autoActivate },
        });
        if (res?.download) {
          downloadsUserCollapsed = false;
          downloadsExpanded = true;
          if (upsertDownload(res.download)) {
            renderDownloadsList();
            if (lastInventory) renderModelsTab(lastInventory);
          }
          syncDownloadPolling();
          inviteTour();
          showToast(`Queued download: ${res.download.filename}`, 'info', 2200);
        }
      } catch (err) {
        showToast(`Download failed: ${err.message}`, 'err', 4000);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }
    case 'model-download-pack': {
      const pack = el?.dataset?.pack;
      if (!pack) return;
      if (el) el.disabled = true;
      try {
        const res = await apiFetch('/api/models/download-pack', {
          method: 'POST',
          json: { pack },
        });
        const dls = Array.isArray(res?.downloads) ? res.downloads : [];
        let changed = false;
        for (const d of dls) {
          if (upsertDownload(d)) changed = true;
        }
        if (changed) {
          downloadsUserCollapsed = false;
          downloadsExpanded = true;
          renderDownloadsList();
          if (lastInventory) renderModelsTab(lastInventory);
        }
        syncDownloadPolling();
        if (dls.length) {
          showToast(`Queued ${dls.length} download(s) for ${pack}`, 'info', 2600);
        } else {
          showToast('All files for this pack are already installed or queued', 'ok', 2400);
        }
      } catch (err) {
        showToast(`Pack download failed: ${err.message}`, 'err', 4000);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'model-downloads-toggle': {
      downloadsExpanded = !downloadsExpanded;
      downloadsUserCollapsed = !downloadsExpanded;
      renderDownloadsList();
      return;
    }

    case 'model-downloads-show': {
      downloadsUserCollapsed = false;
      downloadsExpanded = true;
      renderDownloadsList();
      requestAnimationFrame(() => {
        byId('set-downloads-wrap')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      });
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
                : {
                    custom_url: old.url,
                    slot: old.slot,
                    filename: old.filename,
                    sha256: old.expected_sha256 || undefined,
                    activate: old.activate,
                  },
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

    case 'setup-install-llm-bundle': {
      if (el) el.disabled = true;
      try {
        const llm = lastEnvStatus?.llm || {};
        const llmJob = envJobsMap.get('llm') || lastEnvStatus?.jobs?.llm || null;
        if (!llm.installed && llmJob?.status !== 'running') {
          const envRes = await apiFetch('/api/env/install/llm', { method: 'POST', json: {with_models:true} });
          if (envRes?.job) onEnvInstallEvent(envRes.job);
          return;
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
      catalogSlotOverrides.delete('sam2');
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
        if (['unet', 'clip', 'vae', 'lora', 'upscaler'].includes(slot)) refreshEditorModels?.();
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
      preflightUserToggled = true;
      preflightOpen = !currentlyOpen;
      setPreflightListOpen(preflightOpen);
      return;
    }

    case 'preflight-run': {
      preflightUserToggled = false;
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
        title: 'Restore Edit defaults?',
        message: 'All Edit parameters (steps, denoise, seed, active prompt pills, and sliders) will be reset to factory defaults.',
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

function setModelAddMode(mode) {
  const eff = mode === 'import' ? 'import' : 'url';
  document.querySelectorAll('#model-add-mode-seg .fs-seg-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.mode === eff);
  });
  document.getElementById('model-add-pane-url')?.classList.toggle('hidden', eff !== 'url');
  document.getElementById('model-add-pane-import')?.classList.toggle('hidden', eff !== 'import');
}

function syncModelAddActivateVisibility() {
  const slot = byId('model-add-slot')?.value || 'unet';
  const hideActivate = slot === 'lora';
  document.querySelectorAll('.fs-model-add-activate-wrap').forEach((w) => {
    w.classList.toggle('hidden', hideActivate);
  });
  if (hideActivate) {
    const c1 = byId('model-custom-activate');
    const c2 = byId('model-import-activate');
    if (c1) c1.checked = false;
    if (c2) c2.checked = false;
  }
}

export function initSettings() {
  byId('model-add-slot')?.addEventListener('change', () => {
    const c1 = byId('model-custom-activate');
    const c2 = byId('model-import-activate');
    if (c1) c1.checked = false;
    if (c2) c2.checked = false;
    syncModelAddActivateVisibility();
  });
  syncModelAddActivateVisibility();
  document.addEventListener('click', e => {
    if (!e.target.closest('.fs-transfer-anchor')) transferOpen(false);
  },true);
  const autoComfy = document.getElementById('cfg-auto-comfy');
  const autoLlm = document.getElementById('cfg-auto-llm');
  const samAutoUnload = document.getElementById('cfg-sam-auto-unload');
  autoComfy?.addEventListener('change', () => saveConfigPatch({ auto_start_comfy: autoComfy.checked }));
  autoLlm?.addEventListener('change', () => saveConfigPatch({ auto_start_llm: autoLlm.checked }));
  samAutoUnload?.addEventListener('change', () => saveConfigPatch({ sam_auto_unload: samAutoUnload.checked }));

  const perfExtraInp = document.getElementById('cfg-perf-extra-args');
  perfExtraInp?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      handleSettingsAction('save-custom-extra-args', null, e);
    }
  });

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
