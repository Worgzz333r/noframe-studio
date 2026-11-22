/**
 * NoFrame Studio — Settings tab & Header live system status pills.
 */
import { apiFetch } from './api.js';
import { closeAllDropdowns, showToast } from './dom.js';
import { state, setState } from './state.js';

let currentConfig = null;
let trayIpcAvailable = false;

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

function flashSettingsBadge(msg) {
  const el = document.getElementById('set-toast');
  if (!el) return;
  el.textContent = msg;
  el.style.opacity = '1';
  el.style.transform = 'translateY(0)';
  clearTimeout(el._t);
  el._t = setTimeout(() => {
    el.style.opacity = '0';
    el.style.transform = 'translateY(2px)';
  }, 2600);
}

function setDotColor(el, online) {
  if (!el) return;
  el.classList.remove('bg-emerald-500', 'bg-rose-500', 'bg-amber-400', 'bg-[var(--fs-line-3)]');
  if (online === true) el.classList.add('bg-emerald-500');
  else if (online === false) el.classList.add('bg-rose-500');
  else el.classList.add('bg-[var(--fs-line-3)]');
}

function updateServiceToggleBtn(btnId, online) {
  const btn = document.getElementById(btnId);
  if (!btn) return;
  btn.dataset.online = online ? '1' : '0';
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

  // Header status pills
  setDotColor(document.getElementById('hdr-comfy-dot'), stats.comfy_online);
  setDotColor(document.getElementById('hdr-llm-dot'), stats.llm_online);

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
    comfySt.textContent = stats.comfy_online ? 'Online :8188' : 'Offline';
    comfySt.className = stats.comfy_online
      ? 'text-[10.5px] font-mono text-emerald-400'
      : 'text-[10.5px] font-mono text-rose-400';
  }
  const llmSt = document.getElementById('svc-llm-status');
  if (llmSt) {
    llmSt.textContent = stats.llm_online ? 'Online :8081' : 'Offline';
    llmSt.className = stats.llm_online
      ? 'text-[10.5px] font-mono text-emerald-400'
      : 'text-[10.5px] font-mono text-rose-400';
  }

  updateServiceToggleBtn('btn-svc-comfy-toggle', Boolean(stats.comfy_online));
  updateServiceToggleBtn('btn-svc-llm-toggle', Boolean(stats.llm_online));

  if (stats.history_dir !== undefined) {
    const stor = document.getElementById('set-storage-path');
    if (stor) {
      stor.textContent = `${stats.history_dir} · ${stats.history_size_mb ?? 0} MB · ${stats.history_count ?? 0} renders`;
    }
  }
  if (stats.tray_ipc_available !== undefined) {
    trayIpcAvailable = Boolean(stats.tray_ipc_available);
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

export async function loadSettingsData() {
  try {
    const [status, cfg] = await Promise.all([
      apiFetch('/api/system/status'),
      apiFetch('/api/config'),
    ]);
    setState({ system: status });
    renderSystemStats(status);
    applyConfigToForm(cfg);
  } catch (err) {
    console.error('[settings load]', err);
  }
}

async function saveConfigPatch(patch, confirm = false) {
  try {
    const res = await apiFetch('/api/config', {
      method: 'PUT',
      json: { ...patch, confirm },
    });
    if (res.requires_confirm) {
      const ok = window.confirm(
        `Lowering History Retention to ${res.new_limit} will delete ${res.will_delete_count} older non-bookmarked records. Continue?`
      );
      if (ok) {
        return saveConfigPatch(patch, true);
      }
      applyConfigToForm(currentConfig);
      return;
    }
    if (res.config) applyConfigToForm(res.config);
    flashSettingsBadge('Config saved');
    showToast('Configuration saved', 'ok', 2200);
  } catch (err) {
    showToast(`Failed to save config: ${err.message}`, 'err', 4000);
  }
}

async function handleServiceAction(svc, action) {
  try {
    await apiFetch(`/api/system/service/${svc}/${action}`, { method: 'POST' });
    const label = svc === 'comfy' ? 'ComfyUI' : 'Qwen VL';
    flashSettingsBadge(`${label}: ${action} requested`);
    showToast(`${label}: ${action} requested via tray`, 'ok', 2500);
    setTimeout(loadSettingsData, 1500);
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
      try {
        await apiFetch('/api/system/free-vram', { method: 'POST' });
        flashSettingsBadge('VRAM freed');
        showToast('ComfyUI models unloaded & VRAM freed', 'ok', 2500);
        setTimeout(loadSettingsData, 600);
      } catch (err) {
        showToast(`Free VRAM failed: ${err.message}`, 'err', 3500);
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
      try {
        const cur = document.getElementById('cfg-output-dir')?.value || '';
        const res = await apiFetch('/api/system/browse-dir', {
          method: 'POST',
          json: { initial_dir: cur },
        });
        if (res.path) {
          const inp = document.getElementById('cfg-output-dir');
          if (inp) inp.value = res.path;
        }
      } catch (err) {
        showToast(`Browse failed: ${err.message}`, 'err', 3500);
      }
      return;

    case 'config-test': {
      const connEl = document.getElementById('set-conn-result');
      if (connEl) connEl.textContent = 'Testing…';
      try {
        const res = await apiFetch('/api/config/test', {
          method: 'POST',
          json: readConfigFromForm(),
        });
        const cTxt = res.comfy_online ? 'Comfy OK' : 'Comfy OFF';
        const lTxt = res.llm_online ? 'LLM OK' : 'LLM OFF';
        if (connEl) {
          connEl.textContent = `${cTxt} · ${lTxt}`;
          connEl.className =
            res.comfy_online && res.llm_online
              ? 'text-[11px] font-mono text-emerald-400'
              : 'text-[11px] font-mono text-amber-300';
        }
        showToast(`Connection test: ${cTxt}, ${lTxt}`, res.comfy_online ? 'ok' : 'warn', 3000);
      } catch (err) {
        if (connEl) connEl.textContent = 'Test failed';
        showToast(`Connection test failed: ${err.message}`, 'err', 3500);
      }
      return;
    }

    case 'config-save':
      return saveConfigPatch(readConfigFromForm());

    case 'select-retention': {
      const val = Number(el.dataset.value || 0);
      closeAllDropdowns();
      setDropdownSelected('select-set-retention', val, 'set-retention-val', RETENTION_LABELS[val] || `Keep last ${val}`);
      if (currentConfig) currentConfig.history_limit = val;
      return saveConfigPatch({ history_limit: val });
    }

    case 'select-format': {
      const val = el.dataset.value === 'webp' ? 'webp' : 'png';
      closeAllDropdowns();
      setDropdownSelected('select-set-format', val, 'set-format-val', FORMAT_LABELS[val]);
      if (currentConfig) currentConfig.save_format = val;
      return saveConfigPatch({ save_format: val });
    }

    case 'reset-ui-defaults': {
      const ok = window.confirm('Restore Qwen Edit parameters to factory defaults?');
      if (!ok) return;
      try {
        await apiFetch('/api/ui-settings/reset', { method: 'POST' });
        flashSettingsBadge('Defaults restored');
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
        loadSettingsData();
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
  loadSettingsData();
}
