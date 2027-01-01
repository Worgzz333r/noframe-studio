/**
 * NoFrame Studio — Dev-only Debug & QA Drawer (loaded only when FS_DEV_TOOLS=1).
 *
 * Strictly isolated:
 * - Uses only fs-dev-* CSS classes (no Tailwind utility prefixes).
 * - Uses only data-dev-action (does not pollute main.js action parity).
 * - Does not call t() (no i18n pollution).
 */
import { apiFetch } from './api.js';
import { esc, showToast } from './dom.js';
import { applyTheme, SURFACE_PRESETS, HEADER_PRESETS } from './theme.js';

let pollTimer = null;
let drawerOpen = false;
let lastLogSource = 'ui';

const STYLE_CSS = `
.fs-dev-fab {
  position: fixed;
  right: 16px;
  bottom: 16px;
  z-index: 9980;
  padding: 6px 12px;
  border-radius: 999px;
  border: 1px solid var(--fs-acc-line, rgba(163, 179, 80, 0.5));
  background: var(--fs-elevated, #17171c);
  color: var(--fs-acc-text, #dbe69c);
  font-family: var(--fs-font, ui-monospace, monospace);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.08em;
  cursor: pointer;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
}
.fs-dev-fab:hover {
  background: var(--fs-hover, #1e1e24);
  border-color: var(--fs-acc, #a3b350);
}
.fs-dev-drawer {
  position: fixed;
  top: 0;
  right: 0;
  width: min(520px, 96vw);
  height: 100vh;
  z-index: 9990;
  display: none;
  flex-direction: column;
  background: var(--fs-card, #141417);
  color: var(--fs-text, #ececee);
  border-left: 1px solid var(--fs-line, #28282f);
  box-shadow: -16px 0 48px rgba(0, 0, 0, 0.6);
  font-family: var(--fs-font, ui-monospace, monospace);
  font-size: 12px;
}
.fs-dev-drawer.fs-dev-open {
  display: flex;
}
.fs-dev-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 14px;
  border-bottom: 1px solid var(--fs-line, #28282f);
  background: var(--fs-card-2, #0e0e11);
}
.fs-dev-title {
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.06em;
  color: var(--fs-acc-text, #dbe69c);
}
.fs-dev-body {
  flex: 1 1 auto;
  overflow-y: auto;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.fs-dev-sec {
  border: 1px solid var(--fs-line, #28282f);
  border-radius: 10px;
  background: var(--fs-card-2, #0e0e11);
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.fs-dev-sec-title {
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--fs-mut, #9c9ca6);
}
.fs-dev-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}
.fs-dev-check {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  color: var(--fs-mid, #c2c2ca);
  cursor: pointer;
}
.fs-dev-btn {
  padding: 5px 10px;
  border-radius: 7px;
  border: 1px solid var(--fs-line-2, #34343d);
  background: var(--fs-elevated, #17171c);
  color: var(--fs-text, #ececee);
  font-family: inherit;
  font-size: 11px;
  cursor: pointer;
}
.fs-dev-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.fs-dev-btn:hover:not(:disabled) {
  background: var(--fs-hover, #1e1e24);
  border-color: var(--fs-acc, #a3b350);
}
.fs-dev-btn-pri {
  border-color: var(--fs-acc-line, rgba(163, 179, 80, 0.5));
  background: var(--fs-acc-bg, rgba(163, 179, 80, 0.14));
  color: var(--fs-acc-text, #dbe69c);
}
.fs-dev-btn-danger {
  border-color: var(--fs-danger-line, rgba(224, 82, 82, 0.55));
  background: var(--fs-danger-bg, rgba(224, 82, 82, 0.10));
  color: var(--fs-danger, #e05252);
}
.fs-dev-stats {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px;
}
.fs-dev-stat {
  border: 1px solid var(--fs-line-0, #1e1e23);
  border-radius: 7px;
  padding: 6px 8px;
  background: var(--fs-field, #141418);
  font-size: 11px;
}
.fs-dev-stat-k {
  color: var(--fs-mut, #9c9ca6);
  font-size: 10px;
  display: block;
}
.fs-dev-term {
  margin: 0;
  padding: 8px 10px;
  border-radius: 8px;
  border: 1px solid var(--fs-line-0, #1e1e23);
  background: var(--fs-well, #070709);
  color: var(--fs-mid, #c2c2ca);
  font-size: 11px;
  line-height: 1.4;
  max-height: 220px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
}
.fs-dev-line-pass { color: #7ee787; }
.fs-dev-line-skip { color: #f2cc60; }
.fs-dev-line-fail { color: #ff7b72; }
`;

function injectStyle() {
  if (document.getElementById('fs-dev-style')) return;
  const st = document.createElement('style');
  st.id = 'fs-dev-style';
  st.textContent = STYLE_CSS;
  document.head.appendChild(st);
}

function formatTerminalLines(lines) {
  if (!Array.isArray(lines) || lines.length === 0) {
    return '<span class="fs-dev-stat-k">No task output yet.</span>';
  }
  return lines
    .map((line) => {
      const s = esc(String(line));
      if (line.includes('[PASS]')) return `<div class="fs-dev-line-pass">${s}</div>`;
      if (line.includes('[SKIP]')) return `<div class="fs-dev-line-skip">${s}</div>`;
      if (line.includes('[FAIL]') || line.includes('Error:')) return `<div class="fs-dev-line-fail">${s}</div>`;
      return `<div>${s}</div>`;
    })
    .join('');
}

function renderStatus(data) {
  const statsEl = document.getElementById('fs-dev-stats');
  const taskLbl = document.getElementById('fs-dev-task-label');
  const termEl = document.getElementById('fs-dev-term');
  if (!data) return;

  const sys = data.system || {};
  const q = data.queue || {};
  const task = data.task || {};

  if (statsEl) {
    const vramStr = sys.vram_total_gb
      ? `${sys.vram_used_gb ?? 0} / ${sys.vram_total_gb} GB (${sys.vram_pct ?? 0}%)`
      : 'n/a';
    statsEl.innerHTML = `
      <div class="fs-dev-stat"><span class="fs-dev-stat-k">ComfyUI</span>${sys.comfy_online ? 'online' : 'offline'}</div>
      <div class="fs-dev-stat"><span class="fs-dev-stat-k">Qwen3-VL Sidecar</span>${sys.llm_online ? 'online' : 'offline'}</div>
      <div class="fs-dev-stat"><span class="fs-dev-stat-k">VRAM</span>${esc(vramStr)}</div>
      <div class="fs-dev-stat"><span class="fs-dev-stat-k">Queue</span>${q.running ? 'running' : 'idle'} · wait=${q.waiting_count || 0}${q.paused ? ' · paused' : ''}</div>
    `;
  }

  if (taskLbl) {
    if (task.running) {
      taskLbl.textContent = `Running: ${task.command_label || task.kind}`;
    } else if (task.command_label) {
      taskLbl.textContent = `Last: ${task.command_label} (rc=${task.returncode ?? '?'})`;
    } else {
      taskLbl.textContent = 'Idle';
    }
  }

  const isRunning = Boolean(task.running);
  document.querySelectorAll('#fs-dev-root .fs-dev-run-btn').forEach((btn) => {
    btn.disabled = isRunning;
  });
  const stopBtn = document.getElementById('fs-dev-stop-btn');
  if (stopBtn) stopBtn.disabled = !isRunning;

  if (termEl) {
    const atBottom = termEl.scrollHeight - termEl.scrollTop - termEl.clientHeight < 40;
    termEl.innerHTML = formatTerminalLines(task.logs || []);
    if (atBottom) termEl.scrollTop = termEl.scrollHeight;
  }
}

async function refreshStatus() {
  try {
    const data = await apiFetch('/api/dev/status');
    renderStatus(data);
  } catch (err) {
    console.warn('[dev_panel status]', err);
  }
}

async function loadLogTail(source) {
  lastLogSource = source || lastLogSource;
  const out = document.getElementById('fs-dev-log-tail');
  if (!out) return;
  out.textContent = 'Loading...';
  try {
    const res = await apiFetch(`/api/dev/logs?source=${encodeURIComponent(lastLogSource)}&lines=120`);
    out.textContent = res?.content || '(empty)';
    out.scrollTop = out.scrollHeight;
  } catch (err) {
    out.textContent = `Error: ${err.message || err}`;
  }
}

function setDrawerOpen(open) {
  drawerOpen = Boolean(open);
  const drawer = document.getElementById('fs-dev-drawer');
  if (drawer) drawer.classList.toggle('fs-dev-open', drawerOpen);
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  if (drawerOpen) {
    refreshStatus();
    loadLogTail(lastLogSource);
    pollTimer = setInterval(refreshStatus, 1500);
  }
}

function collectSmokeOptions() {
  const families = [];
  for (const fam of ['qwen21', 'flux2_klein', 'z_image_turbo']) {
    const cb = document.getElementById(`fs-dev-fam-${fam}`);
    if (cb && cb.checked) families.push(fam);
  }
  return {
    families,
    skip_llm: !document.getElementById('fs-dev-opt-llm')?.checked,
    skip_sam: !document.getElementById('fs-dev-opt-sam')?.checked,
    skip_queue: !document.getElementById('fs-dev-opt-queue')?.checked,
    size: 512,
    steps: 4,
  };
}

function cycleThemeAndHeader() {
  const curSurf = document.documentElement.dataset.surface || 'obsidian';
  const curHdr = document.documentElement.dataset.header || 'standard';
  const nextIdx = (SURFACE_PRESETS.indexOf(curSurf) + 1) % SURFACE_PRESETS.length;
  const nextSurf = SURFACE_PRESETS[nextIdx];
  const nextHdr = nextIdx === 0
    ? HEADER_PRESETS[(HEADER_PRESETS.indexOf(curHdr) + 1) % HEADER_PRESETS.length]
    : curHdr;
  applyTheme({ surface: nextSurf, header: nextHdr }, { persist: false, syncBackend: false });
  showToast(`DEV theme: ${nextSurf} / ${nextHdr}`, 'ok', 1800);
}

async function handleDevAction(action, el) {
  try {
    switch (action) {
      case 'toggle':
        setDrawerOpen(!drawerOpen);
        return;
      case 'close':
        setDrawerOpen(false);
        return;
      case 'refresh':
        await refreshStatus();
        await loadLogTail(lastLogSource);
        return;
      case 'smoke-start': {
        const opts = collectSmokeOptions();
        if (!opts.families.length) {
          showToast('Select at least one family', 'warn', 2000);
          return;
        }
        await apiFetch('/api/dev/smoke/start', { method: 'POST', json: opts });
        await refreshStatus();
        return;
      }
      case 'test-start': {
        const preset = el?.dataset?.preset || 'quick';
        await apiFetch('/api/dev/tests/start', { method: 'POST', json: { preset } });
        await refreshStatus();
        return;
      }
      case 'task-stop':
        await apiFetch('/api/dev/task/stop', { method: 'POST' });
        await refreshStatus();
        return;
      case 'free-vram':
        await apiFetch('/api/system/free-vram', { method: 'POST' });
        showToast('DEV: Free VRAM requested', 'ok', 2000);
        await refreshStatus();
        return;
      case 'cleanup':
        await apiFetch('/api/dev/cleanup', { method: 'POST' });
        showToast('DEV: Temp & logs cleaned', 'ok', 2000);
        await loadLogTail(lastLogSource);
        return;
      case 'log-src':
        await loadLogTail(el?.dataset?.src || 'ui');
        return;
      case 'cycle-theme':
        cycleThemeAndHeader();
        return;
      case 'sim-q-err':
        await apiFetch('/api/dev/ui-trigger/queue-error', { method: 'POST', json: { action: 'inject' } });
        showToast('DEV: Simulated long queue error', 'warn', 2000);
        return;
      case 'clear-q-err':
        await apiFetch('/api/dev/ui-trigger/queue-error', { method: 'POST', json: { action: 'clear' } });
        showToast('DEV: Cleared simulated queue error', 'ok', 2000);
        return;
      case 'reset-storage': {
        const removed = [];
        for (let i = localStorage.length - 1; i >= 0; i--) {
          const k = localStorage.key(i);
          if (k && k.startsWith('fs_')) {
            localStorage.removeItem(k);
            removed.push(k);
          }
        }
        showToast(`DEV: Removed ${removed.length} fs_* localStorage key(s). Reload to test onboarding.`, 'ok', 3500);
        return;
      }
      default:
        return;
    }
  } catch (err) {
    showToast(`DEV error: ${err.message || err}`, 'err', 3000);
  }
}

export function initDevPanel() {
  if (document.getElementById('fs-dev-root')) return;
  injectStyle();

  const root = document.createElement('div');
  root.id = 'fs-dev-root';
  root.innerHTML = `
    <button type="button" class="fs-dev-fab" data-dev-action="toggle" title="Open Dev Debug Panel">DEV</button>
    <aside id="fs-dev-drawer" class="fs-dev-drawer" aria-label="Developer Debug Panel">
      <div class="fs-dev-head">
        <span class="fs-dev-title">NOFRAME DEV TOOLS (FS_DEV_TOOLS=1)</span>
        <div class="fs-dev-row">
          <button type="button" class="fs-dev-btn" data-dev-action="refresh">Refresh</button>
          <button type="button" class="fs-dev-btn" data-dev-action="close">Close</button>
        </div>
      </div>
      <div class="fs-dev-body">
        <section class="fs-dev-sec">
          <div class="fs-dev-sec-title">Diagnostics &amp; Processes</div>
          <div id="fs-dev-stats" class="fs-dev-stats"></div>
          <div class="fs-dev-row">
            <button type="button" class="fs-dev-btn" data-dev-action="free-vram">Free VRAM</button>
            <button type="button" class="fs-dev-btn" data-dev-action="cleanup">Cleanup Temp &amp; Logs</button>
          </div>
        </section>

        <section class="fs-dev-sec">
          <div class="fs-dev-sec-title">Live GPU Smoke Runner</div>
          <div class="fs-dev-row">
            <label class="fs-dev-check"><input type="checkbox" id="fs-dev-fam-qwen21" checked>qwen21</label>
            <label class="fs-dev-check"><input type="checkbox" id="fs-dev-fam-flux2_klein" checked>flux2_klein</label>
            <label class="fs-dev-check"><input type="checkbox" id="fs-dev-fam-z_image_turbo" checked>z_image_turbo</label>
          </div>
          <div class="fs-dev-row">
            <label class="fs-dev-check"><input type="checkbox" id="fs-dev-opt-llm" checked>LLM</label>
            <label class="fs-dev-check"><input type="checkbox" id="fs-dev-opt-sam" checked>SAM</label>
            <label class="fs-dev-check"><input type="checkbox" id="fs-dev-opt-queue" checked>Queue</label>
          </div>
          <div class="fs-dev-row">
            <button type="button" class="fs-dev-btn fs-dev-btn-pri fs-dev-run-btn" data-dev-action="smoke-start">Run GPU Smoke</button>
            <button type="button" id="fs-dev-stop-btn" class="fs-dev-btn fs-dev-btn-danger" data-dev-action="task-stop" disabled>Stop Task</button>
          </div>
        </section>

        <section class="fs-dev-sec">
          <div class="fs-dev-sec-title">Quick Auto-Tests</div>
          <div class="fs-dev-row">
            <button type="button" class="fs-dev-btn fs-dev-btn-pri fs-dev-run-btn" data-dev-action="test-start" data-preset="quick">Quick Suite</button>
            <button type="button" class="fs-dev-btn fs-dev-run-btn" data-dev-action="test-start" data-preset="readiness">Readiness</button>
            <button type="button" class="fs-dev-btn fs-dev-run-btn" data-dev-action="test-start" data-preset="js">JS Tests</button>
            <button type="button" class="fs-dev-btn fs-dev-run-btn" data-dev-action="test-start" data-preset="snippets">Snippets</button>
          </div>
          <div id="fs-dev-task-label" class="fs-dev-stat-k">Idle</div>
          <div id="fs-dev-term" class="fs-dev-term"></div>
        </section>

        <section class="fs-dev-sec">
          <div class="fs-dev-sec-title">UI / QA Triggers</div>
          <div class="fs-dev-row">
            <button type="button" class="fs-dev-btn" data-dev-action="cycle-theme">Cycle Theme &amp; Header</button>
            <button type="button" class="fs-dev-btn" data-dev-action="sim-q-err">Sim Long Queue Error</button>
            <button type="button" class="fs-dev-btn" data-dev-action="clear-q-err">Clear Sim Error</button>
            <button type="button" class="fs-dev-btn fs-dev-btn-danger" data-dev-action="reset-storage">Reset fs_* Storage</button>
          </div>
        </section>

        <section class="fs-dev-sec">
          <div class="fs-dev-sec-title">Log Tail</div>
          <div class="fs-dev-row">
            <button type="button" class="fs-dev-btn" data-dev-action="log-src" data-src="ui">ui_log.txt</button>
            <button type="button" class="fs-dev-btn" data-dev-action="log-src" data-src="tray">tray_log.txt</button>
            <button type="button" class="fs-dev-btn" data-dev-action="log-src" data-src="setup">setup_log.txt</button>
          </div>
          <pre id="fs-dev-log-tail" class="fs-dev-term"></pre>
        </section>
      </div>
    </aside>
  `;

  root.addEventListener('click', (ev) => {
    const btn = ev.target?.closest?.('[data-dev-action]');
    if (!btn || !root.contains(btn)) return;
    ev.preventDefault();
    handleDevAction(btn.dataset.devAction, btn);
  });

  root.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Escape') {
      ev.stopPropagation();
    }
  });

  document.addEventListener('keydown', (ev) => {
    if (drawerOpen && ev.key === 'Escape') {
      ev.preventDefault();
      ev.stopPropagation();
      setDrawerOpen(false);
    }
  }, true);

  document.body.appendChild(root);
}
