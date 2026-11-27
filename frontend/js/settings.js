/**
 * NoFrame Studio — Settings tab & Header live system status pills.
 */
import { apiFetch } from './api.js';
import { closeAllDropdowns, esc, showToast, showConfirmModal } from './dom.js';
import { state, setState, getLlmDisplayName } from './state.js';

let currentConfig = null;
let trayIpcAvailable = false;
let browseInFlight = false;
let selectedVramProfile = '8gb';
let preflightOpen = null; // null = auto (open on issues), true/false = user override
let preflightInFlight = null;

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

function setDotColor(el, online) {
  if (!el) return;
  el.classList.remove('bg-emerald-500', 'bg-rose-500', 'bg-amber-400', 'bg-[var(--fs-line-3)]');
  if (online === true) el.classList.add('bg-emerald-500');
  else if (online === false) el.classList.add('bg-rose-500');
  else el.classList.add('bg-[var(--fs-line-3)]');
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
        gpu_name: stats.gpu_name ?? state.system.gpu_name,
        vram_used_gb: stats.vram_used_gb !== undefined ? stats.vram_used_gb : state.system.vram_used_gb,
        vram_total_gb: stats.vram_total_gb !== undefined ? stats.vram_total_gb : state.system.vram_total_gb,
      },
    });
  }
  const llmName = getLlmDisplayName();

  // Header status pills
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
  const svcDesc = document.getElementById('svc-llm-model-desc');
  if (svcDesc) svcDesc.textContent = `${llmName} · Prompt Enhancer`;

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
  setVal('cfg-llm-model', cfg.llm_model || 'Qwen3-VL-4B-Q4_K_M.gguf');
  setVal('cfg-llm-mmproj', cfg.llm_mmproj || 'mmproj-F16.gguf');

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
  setState({ settingsDirty: false });
}

function readConfigFromForm() {
  const getVal = (id) => (document.getElementById(id)?.value || '').trim();
  const autoComfy = document.getElementById('cfg-auto-comfy')?.checked ?? true;
  const autoLlm = document.getElementById('cfg-auto-llm')?.checked ?? true;
  return {
    comfy_dir: getVal('cfg-comfy-dir'),
    comfy_python: getVal('cfg-comfy-python'),
    comfy_url: getVal('cfg-comfy-url'),
    llm_dir: getVal('cfg-llm-dir'),
    llm_url: getVal('cfg-llm-url'),
    llm_model: getVal('cfg-llm-model') || 'Qwen3-VL-4B-Q4_K_M.gguf',
    llm_mmproj: getVal('cfg-llm-mmproj') || 'mmproj-F16.gguf',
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

  if (preflightOpen === null && autoExpandOnIssue) {
    setPreflightListOpen(missingReq > 0 || hasSvcErr);
  } else if (preflightOpen !== null) {
    setPreflightListOpen(Boolean(preflightOpen));
  }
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
  } catch (err) {
    console.error('[settings load]', err);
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
      if (!state.settingsDirty || 'comfy_dir' in patch) {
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
    loadPreflight({ autoExpandOnIssue: true });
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

  showToast('LLM Sidecar did not come online within 60s — check Settings -> Open Logs', 'err', 5000);
  return { ready: false, error: 'timeout' };
}

async function handleServiceAction(svc, action) {
  try {
    await apiFetch(`/api/system/service/${encodeURIComponent(svc)}/${encodeURIComponent(action)}`, { method: 'POST' });
    const label = svc === 'comfy' ? 'ComfyUI' : 'Qwen VL';
    showToast(`${label}: ${action} requested via tray`, 'ok', 2500);
    setTimeout(() => {
      refreshSystemStatusOnly();
      loadPreflight({ autoExpandOnIssue: true });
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

    case 'config-test': {
      const connEl = document.getElementById('set-conn-result');
      if (connEl) connEl.textContent = 'Testing…';
      if (el) el.disabled = true;
      try {
        const res = await apiFetch('/api/config/test', {
          method: 'POST',
          json: readConfigFromForm(),
        });
        const cTxt = res.comfy_online ? 'Comfy OK' : 'Comfy OFF';
        const lTxt = res.llm_online ? 'LLM OK' : 'LLM OFF';
        const missingDirs = [];
        if (res.comfy_dir_exists === false) missingDirs.push('Comfy dir missing');
        if (res.llm_dir_exists === false) missingDirs.push('LLM dir missing');
        if (res.output_dir_exists === false) missingDirs.push('Output dir missing');
        const dirSuffix = missingDirs.length ? ` · ⚠ ${missingDirs.join(', ')}` : ' · Paths OK';
        if (connEl) {
          connEl.textContent = `${cTxt} · ${lTxt}${dirSuffix}`;
          connEl.className =
            res.comfy_online && res.llm_online && !missingDirs.length
              ? 'text-[11px] font-mono text-emerald-400'
              : 'text-[11px] font-mono text-amber-300';
        }
        showToast(
          `Connection test: ${cTxt}, ${lTxt}${dirSuffix}`,
          res.comfy_online && !missingDirs.length ? 'ok' : 'warn',
          3200
        );
      } catch (err) {
        if (connEl) connEl.textContent = 'Test failed';
        showToast(`Connection test failed: ${err.message}`, 'err', 3500);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }

    case 'config-save':
      return saveConfigPatch(readConfigFromForm());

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
    'cfg-llm-model',
    'cfg-llm-mmproj',
  ]) {
    document.getElementById(id)?.addEventListener('input', () => {
      setState({ settingsDirty: true });
    });
  }
  loadSettingsData();
}
