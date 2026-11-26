/**
 * NoFrame Studio — Settings tab & Header live system status pills.
 */
import { apiFetch } from './api.js';
import { closeAllDropdowns, showToast, showConfirmModal } from './dom.js';
import { state, setState, getLlmDisplayName } from './state.js';

let currentConfig = null;
let trayIpcAvailable = false;
let browseInFlight = false;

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

  const autoComfy = document.getElementById('cfg-auto-comfy');
  if (autoComfy) autoComfy.checked = Boolean(cfg.auto_start_comfy);
  const autoLlm = document.getElementById('cfg-auto-llm');
  if (autoLlm) autoLlm.checked = Boolean(cfg.auto_start_llm);

  const lim = Number(cfg.history_limit || 0);
  const limLabel = RETENTION_LABELS[lim] || `Keep last ${lim}`;
  setDropdownSelected('select-set-retention', lim, 'set-retention-val', limLabel);

  const fmt = (cfg.save_format || 'png').toLowerCase();
  setDropdownSelected('select-set-format', fmt, 'set-format-val', FORMAT_LABELS[fmt] || 'PNG (Lossless)');
  setState({ settingsDirty: false });
}

function readConfigFromForm() {
  const getVal = (id) => (document.getElementById(id)?.value || '').trim();
  const autoComfy = document.getElementById('cfg-auto-comfy')?.checked ?? true;
  const autoLlm = document.getElementById('cfg-auto-llm')?.checked ?? true;
  return {
    comfy_dir: getVal('cfg-comfy-dir'),
    comfy_url: getVal('cfg-comfy-url'),
    llm_dir: getVal('cfg-llm-dir'),
    llm_url: getVal('cfg-llm-url'),
    output_dir: getVal('cfg-output-dir'),
    auto_start_comfy: autoComfy,
    auto_start_llm: autoLlm,
    history_limit: currentConfig?.history_limit ?? 0,
    save_format: currentConfig?.save_format ?? 'png',
  };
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
  } catch (err) {
    console.error('[settings load]', err);
  }
}

async function saveConfigPatch(patch, confirm = false) {
  const saveBtn = document.querySelector('[data-action="config-save"]');
  if (saveBtn) saveBtn.disabled = true;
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
      }
    }
    showToast('Configuration saved', 'ok', 2200);
    refreshSystemStatusOnly();
  } catch (err) {
    applyConfigToForm(currentConfig);
    showToast(`Failed to save config: ${err.message}`, 'err', 4000);
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

async function handleServiceAction(svc, action) {
  try {
    await apiFetch(`/api/system/service/${encodeURIComponent(svc)}/${encodeURIComponent(action)}`, { method: 'POST' });
    const label = svc === 'comfy' ? 'ComfyUI' : 'Qwen VL';
    showToast(`${label}: ${action} requested via tray`, 'ok', 2500);
    setTimeout(refreshSystemStatusOnly, 1500);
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

    case 'browse-output-dir':
      if (browseInFlight) return;
      browseInFlight = true;
      if (el) el.disabled = true;
      try {
        const cur = document.getElementById('cfg-output-dir')?.value || '';
        const res = await apiFetch('/api/system/browse-dir', {
          method: 'POST',
          json: { initial_dir: cur },
        });
        if (res.path) {
          const inp = document.getElementById('cfg-output-dir');
          if (inp && inp.value !== res.path) {
            inp.value = res.path;
            setState({ settingsDirty: true });
          }
        }
      } catch (err) {
        showToast(`Browse failed: ${err.message}`, 'err', 3500);
      } finally {
        browseInFlight = false;
        if (el) el.disabled = false;
      }
      return;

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

  for (const id of ['cfg-comfy-dir', 'cfg-comfy-url', 'cfg-llm-dir', 'cfg-llm-url', 'cfg-output-dir']) {
    document.getElementById(id)?.addEventListener('input', () => {
      setState({ settingsDirty: true });
    });
  }
  loadSettingsData();
}
