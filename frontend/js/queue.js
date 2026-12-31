/**
 * NoFrame Studio — Queue Pill & Film-Reel Drawer controller.
 *
 * Honest two-layer queue UI:
 * - Pause / Resume (shows "Paused · finishing current" while active job finishes)
 * - Two-click arming confirm for Stop Current & Stop All
 * - Waiting list with Up/Down reorder, individual Cancel, and click-to-load in Editor
 * - Active job card click-to-load in Editor
 */
import { state, setState, hasUnsavedWork } from './state.js';
import { apiFetch } from './api.js';
import { esc, formatDuration, showToast, showConfirmModal } from './dom.js';
import { t } from './i18n.js';
import { loadQueueJobInEditor } from './edit.js';

const SVG_PAUSE = '<path d="M6 19h4V5H6v14zm8-14v14h4V5h-4z"/>';
const SVG_PLAY = '<path d="M8 5v14l11-7z"/>';

let armStopCurrentTimer = null;
let armStopAllTimer = null;
let armedStopCurrent = false;
let armedStopCurrentJobId = '';
let armedStopAll = false;
let dismissedQueueErrorKey = '';
let lastWaitingSignature = null;
let reorderingInFlight = false;
let lastSwapInfo = null; // { upId, downId } for one-shot reorder animation
let queueLiveSeq = 0;

export function markQueueLiveUpdate() {
  queueLiveSeq++;
}

function resetArmedStopCurrent() {
  armedStopCurrent = false;
  armedStopCurrentJobId = '';
  clearTimeout(armStopCurrentTimer);
  const stopBtn = document.getElementById('qv3-reel-btn-stop');
  if (stopBtn) {
    stopBtn.classList.remove('is-armed');
    const sp = stopBtn.querySelector('span');
    if (sp) sp.textContent = 'Stop';
  }
}

function resetArmedStopAll() {
  armedStopAll = false;
  clearTimeout(armStopAllTimer);
  const allBtn = document.getElementById('qv3-reel-btn-stop-all');
  if (allBtn) {
    allBtn.classList.remove('is-armed');
    const sp = allBtn.querySelector('span');
    if (sp) sp.textContent = 'Stop All';
  }
}

function resetArmedButtons() {
  resetArmedStopCurrent();
  resetArmedStopAll();
}

export function setQueueExpanded(expanded) {
  const wrap = document.getElementById('qv3-stack-wrapper');
  if (!wrap) return;
  const open = Boolean(expanded);
  wrap.classList.toggle('expanded', open);
  const hdrBtn = document.getElementById('hdr-queue-btn');
  if (hdrBtn) {
    hdrBtn.classList.toggle('is-open', open);
    hdrBtn.setAttribute('aria-expanded', String(open));
  }
  setState({ queueExpanded: open });
  if (!open) resetArmedButtons();
}

export function renderQueue(q) {
  const wrap = document.getElementById('qv3-stack-wrapper');
  if (!wrap) return;

  const cur = q?.current_job || null;
  const items = Array.isArray(q?.items) ? q.items : [];
  const totalCount = items.length + (cur ? 1 : 0);
  const active = Boolean(q?.running || totalCount > 0);
  const paused = Boolean(q?.paused);
  const finishing = Boolean(q?.finishing_current);
  const pct = Math.max(0, Math.min(100, Math.round(q?.progress_pct || 0)));
  const phase = q?.phase || '';

  wrap.classList.toggle('is-idle', !active);
  wrap.classList.toggle('is-paused', paused && active);
  const hdrQueueBtn = document.getElementById('hdr-queue-btn');
  const hdrQueueCount = document.getElementById('hdr-queue-count');
  if (hdrQueueBtn) {
    hdrQueueBtn.classList.toggle('is-active', active && !paused);
    hdrQueueBtn.classList.toggle('is-paused', active && paused);
    hdrQueueBtn.title = active
      ? (paused ? `Queue paused (${totalCount})` : `Queue · ${totalCount} in queue`)
      : t('queue.idle');
  }
  if (hdrQueueCount) hdrQueueCount.textContent = String(totalCount);
  const pillBtn = wrap.querySelector('.queue-pill-btn');
  if (pillBtn) pillBtn.classList.toggle('is-paused', paused && active);
  const pillProgFill = document.getElementById('qv3-pill-progress-fill');
  if (pillProgFill) pillProgFill.style.width = `${cur ? pct : 0}%`;

  // Collapsed pill: toggle idle vs active view
  const idlePill = document.getElementById('qv3-card-idle-content');
  const activePill = document.getElementById('qv3-card-active-pill');
  if (idlePill) idlePill.style.display = active ? 'none' : 'flex';
  if (activePill) activePill.style.display = active ? 'flex' : 'none';

  const pillCount = document.getElementById('qv3-pill-count');
  const pillPct = document.getElementById('qv3-pill-pct');
  const pillTitle = document.getElementById('qv3-pill-title');
  const pillDot = document.getElementById('qv3-pill-dot');
  const pillPauseIcon = document.getElementById('qv3-pill-icon-pause');
  const pillStopBtn = document.getElementById('qv3-pill-btn-stop');

  if (pillCount) pillCount.textContent = String(totalCount);
  if (pillPct) pillPct.textContent = cur ? `${pct}%` : '';
  if (pillTitle) {
    pillTitle.textContent = finishing
      ? t('queue.finishing')
      : paused
        ? t('queue.paused')
        : phase || t('queue.in_process');
  }
  if (pillDot) {
    pillDot.className = paused
      ? 'w-2 h-2 rounded-full bg-amber-400 flex-none'
      : 'w-2 h-2 rounded-full bg-[var(--fs-acc)] animate-pulse flex-none';
  }
  if (pillPauseIcon) pillPauseIcon.innerHTML = paused ? SVG_PLAY : SVG_PAUSE;
  if (pillStopBtn) pillStopBtn.style.display = cur ? 'flex' : 'none';

  // Expanded drawer header & controls
  const badge = document.getElementById('film-reel-badge');
  const emptyState = document.getElementById('qv3-reel-empty-state');
  const activeCard = document.getElementById('qv3-reel-active-card');
  const controlRow = document.getElementById('qv3-reel-control-row');
  const reelPauseIcon = document.getElementById('qv3-reel-icon-pause');
  const reelPauseLabel = document.getElementById('qv3-reel-pause-label');
  const reelStopBtn = document.getElementById('qv3-reel-btn-stop');

  if (badge) badge.textContent = `${totalCount} in queue`;
  if (emptyState) {
    const nextDisp = active ? 'none' : 'block';
    const shownNow = nextDisp !== 'none' && emptyState.style.display === 'none';
    emptyState.style.display = nextDisp;
    if (shownNow) {
      emptyState.classList.remove('studio-anim-in');
      void emptyState.offsetWidth;
      emptyState.classList.add('studio-anim-in');
    }
  }
  if (activeCard) {
    const nextDisp = cur ? 'block' : 'none';
    const shownNow = nextDisp !== 'none' && activeCard.style.display === 'none';
    activeCard.style.display = nextDisp;
    if (shownNow) {
      activeCard.classList.remove('studio-anim-in');
      void activeCard.offsetWidth;
      activeCard.classList.add('studio-anim-in');
    }
    activeCard.dataset.jobId = cur?.job_id || '';
    activeCard.classList.toggle('is-paused', paused || finishing);
  }
  if (controlRow) controlRow.style.display = active ? 'grid' : 'none';
  if (reelPauseIcon) reelPauseIcon.innerHTML = paused ? SVG_PLAY : SVG_PAUSE;
  if (reelPauseLabel) reelPauseLabel.textContent = paused ? 'Resume' : 'Pause';
  if (reelStopBtn) reelStopBtn.disabled = !cur;
  if (!cur && armedStopCurrent) {
    resetArmedButtons();
  }
  if (!active && (armedStopCurrent || armedStopAll)) {
    resetArmedButtons();
  }

  // Active card details
  if (cur) {
    const titleEl = document.getElementById('qv3-reel-active-title');
    const promptEl = document.getElementById('qv3-reel-prompt');
    const barEl = document.getElementById('qv3-reel-bar');
    const pctEl = document.getElementById('qv3-reel-pct');

    if (titleEl) {
      const dotCls = finishing
        ? 'w-1.5 h-1.5 rounded-full bg-amber-400 animate-pulse'
        : 'w-1.5 h-1.5 rounded-full bg-[var(--fs-acc)] animate-pulse';
      const statusTxt = finishing ? 'PAUSED · FINISHING CURRENT' : (phase || 'ACTIVE').toUpperCase();
      titleEl.innerHTML = `<span class="${dotCls}"></span><span class="truncate">${esc(statusTxt)}</span>`;
    }
    if (promptEl) promptEl.textContent = cur.prompt_preview || '(empty prompt)';
    if (barEl) barEl.style.width = `${pct}%`;
    if (pctEl) {
      const elapsed = cur.elapsed_s ? ` · ${formatDuration(cur.elapsed_s)}` : '';
      pctEl.textContent = `${pct}% · ${phase || 'Running'}${elapsed}`;
    }
  }

  // Waiting items list (only re-render DOM when items signature changes so SSE progress ticks don't drop clicks)
  const listEl = document.getElementById('qv3-reel-queued-list');
  if (listEl) {
    const qErr = q?.last_error || null;
    const errKey = qErr ? `${qErr.job_id || ''}:${qErr.finished_at || ''}:${qErr.error || ''}` : '';
    let errBanner = document.getElementById('qv3-last-error-banner');
    if (qErr && qErr.error && errKey !== dismissedQueueErrorKey) {
      if (!errBanner) {
        errBanner = document.createElement('div');
        errBanner.id = 'qv3-last-error-banner';
        errBanner.className = 'qv3-error-banner';
        listEl.parentElement?.insertBefore(errBanner, listEl);
      }
      errBanner.innerHTML = `<span class="flex-1 min-w-0 break-words"><strong>Last job failed:</strong> ${esc(String(qErr.error))}</span><button type="button" data-action="queue-dismiss-error" class="q-act-btn shrink-0" aria-label="Dismiss error" title="Dismiss">✕</button>`;
      errBanner.classList.remove('hidden');
    } else if (errBanner) {
      errBanner.classList.add('hidden');
    }
    const sig = items
      .map((it) => `${it.job_id}:${it.steps || 25}:${it.has_mask ? 1 : 0}:${it.refs_count || 0}:${it.prompt_preview || ''}`)
      .join('|');
    if (sig !== lastWaitingSignature) {
      lastWaitingSignature = sig;
      if (!items.length) {
        listEl.innerHTML = '';
      } else {
        listEl.innerHTML = items
          .map((it, idx) => {
            const badges = [];
            if (it.has_mask) badges.push('mask');
            if (it.refs_count > 0) badges.push(`${it.refs_count} ref`);
            badges.push(`${it.steps || 25}st`);
            const canUp = idx > 0;
            const canDown = idx < items.length - 1;
            const swapCls = lastSwapInfo?.upId === it.job_id
              ? ' queue-swap-up'
              : lastSwapInfo?.downId === it.job_id
                ? ' queue-swap-down'
                : '';
            return `
              <div class="film-reel-card${swapCls} flex items-center gap-2 p-2 rounded-xl bg-[var(--fs-card-2)] border border-[var(--fs-line)] hover:border-[var(--fs-line-2)] transition-colors cursor-pointer" data-action="queue-load-job" data-job-id="${esc(it.job_id)}" title="Click to load parameters &amp; images into editor">
                <span class="font-mono text-[10px] text-[var(--fs-mut)] w-5 text-center shrink-0">#${idx + 1}</span>
                <div class="flex-1 min-w-0">
                  <p class="text-[11.5px] text-[var(--fs-text)] truncate m-0 leading-tight">${esc(it.prompt_preview || '(empty prompt)')}</p>
                  <div class="text-[10px] font-mono text-[var(--fs-mut)] mt-0.5">${esc(badges.join(' · '))}</div>
                </div>
                <div class="flex items-center gap-0.5 shrink-0">
                  <button type="button" data-action="queue-move" data-job-id="${esc(it.job_id)}" data-dir="-1" ${canUp ? '' : 'disabled'} class="q-act-btn" title="Move up" aria-label="Move job up">↑</button>
                  <button type="button" data-action="queue-move" data-job-id="${esc(it.job_id)}" data-dir="1" ${canDown ? '' : 'disabled'} class="q-act-btn" title="Move down" aria-label="Move job down">↓</button>
                  <button type="button" data-action="queue-cancel" data-job-id="${esc(it.job_id)}" class="q-act-btn q-act-del" title="Remove from queue" aria-label="Remove job from queue">✕</button>
                </div>
              </div>`;
          })
          .join('');
      }
      lastSwapInfo = null;
    }
  }
}

async function togglePause() {
  const paused = Boolean(state.queue?.paused);
  const endpoint = paused ? '/api/queue/resume' : '/api/queue/pause';
  try {
    const snap = await apiFetch(endpoint, { method: 'POST' });
    queueLiveSeq++;
    setState({ queue: snap });
    renderQueue(snap);
    showToast(paused ? 'Queue resumed' : snap.finishing_current ? 'Queue paused — finishing current job' : 'Queue paused', 'info', 2200);
  } catch (err) {
    showToast(`Queue toggle failed: ${err.message}`, 'err', 3000);
  }
}

async function stopCurrent(fromPill = false) {
  if (!state.queue?.running) return;
  const targetJobId = state.queue?.current_job?.job_id || '';
  if (fromPill) {
    const ok = await showConfirmModal({
      title: 'Stop current generation?',
      message: 'The active render in ComfyUI will be interrupted immediately.',
      confirmLabel: 'Stop Render',
      kicker: 'Interrupt Generation',
      danger: true,
    });
    if (!ok) return;
  } else if (!armedStopCurrent) {
    armedStopCurrent = true;
    armedStopCurrentJobId = targetJobId;
    const stopBtn = document.getElementById('qv3-reel-btn-stop');
    stopBtn?.classList.add('is-armed');
    const sp = stopBtn?.querySelector('span');
    if (sp) sp.textContent = 'Confirm?';
    clearTimeout(armStopCurrentTimer);
    armStopCurrentTimer = setTimeout(resetArmedStopCurrent, 3500);
    return;
  }
  const armedJobId = armedStopCurrentJobId;
  resetArmedStopCurrent();
  const curJobId = state.queue?.current_job?.job_id || '';
  if ((armedJobId && curJobId && curJobId !== armedJobId) || (targetJobId && curJobId && curJobId !== targetJobId)) {
    showToast('Previous generation already finished', 'info', 2000);
    return;
  }
  try {
    const res = await apiFetch('/api/queue/stop-current', { method: 'POST' });
    if (res?.queue) {
      queueLiveSeq++;
      setState({ queue: res.queue });
      renderQueue(res.queue);
      showToast('Removed job from queue', 'info', 1800);
    }
    if (res?.ok) {
      showToast('Stopping current generation…', 'warn', 2200);
    } else {
      showToast('No active generation to stop', 'info', 2000);
    }
  } catch (err) {
    showToast(`Stop failed: ${err.message}`, 'err', 3000);
  }
}

async function stopAll() {
  if (!armedStopAll) {
    armedStopAll = true;
    const allBtn = document.getElementById('qv3-reel-btn-stop-all');
    allBtn?.classList.add('is-armed');
    const sp = allBtn?.querySelector('span');
    if (sp) sp.textContent = 'Sure?';
    clearTimeout(armStopAllTimer);
    armStopAllTimer = setTimeout(resetArmedStopAll, 3500);
    return;
  }
  resetArmedStopAll();
  try {
    const snap = await apiFetch('/api/queue/stop-all', { method: 'POST' });
    queueLiveSeq++;
    setState({ queue: snap });
    renderQueue(snap);
    showToast('Queue cleared & current job stopping', 'warn', 2500);
  } catch (err) {
    showToast(`Stop all failed: ${err.message}`, 'err', 3000);
  }
}

async function moveWaitingJob(jobId, delta) {
  if (reorderingInFlight) return;
  const items = state.queue?.items || [];
  const ids = items.map((it) => it.job_id);
  const idx = ids.indexOf(jobId);
  const next = idx + delta;
  if (idx < 0 || next < 0 || next >= ids.length) return;
  const otherId = ids[next];
  [ids[idx], ids[next]] = [ids[next], ids[idx]];
  lastSwapInfo = delta < 0 ? { upId: jobId, downId: otherId } : { upId: otherId, downId: jobId };
  reorderingInFlight = true;
  try {
    const snap = await apiFetch('/api/queue/reorder', { method: 'POST', json: { order: ids } });
    queueLiveSeq++;
    setState({ queue: snap });
    renderQueue(snap);
  } catch (err) {
    lastSwapInfo = null;
    showToast(`Reorder failed: ${err.message}`, 'err', 2600);
  } finally {
    reorderingInFlight = false;
  }
}

async function cancelWaitingJob(jobId) {
  try {
    const res = await apiFetch(`/api/queue/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' });
    if (res?.queue) {
      queueLiveSeq++;
      setState({ queue: res.queue });
      renderQueue(res.queue);
      showToast('Removed job from queue', 'info', 1800);
    }
  } catch (err) {
    showToast(`Cancel failed: ${err.message}`, 'err', 2600);
  }
}

export async function handleQueueAction(action, el, ev) {
  switch (action) {
    case 'queue-toggle':
      setQueueExpanded(!state.queueExpanded);
      return;
    case 'queue-expand':
      setQueueExpanded(true);
      return;
    case 'queue-collapse':
      setQueueExpanded(false);
      return;
    case 'queue-pause':
      ev?.stopPropagation();
      await togglePause();
      return;
    case 'queue-stop-current':
      ev?.stopPropagation();
      await stopCurrent(el?.id === 'qv3-pill-btn-stop');
      return;
    case 'queue-stop-all':
      ev?.stopPropagation();
      await stopAll();
      return;
    case 'queue-move':
      ev?.stopPropagation();
      await moveWaitingJob(el.dataset.jobId, Number(el.dataset.dir || 0));
      return;
    case 'queue-cancel':
      ev?.stopPropagation();
      await cancelWaitingJob(el.dataset.jobId);
      return;
    case 'queue-dismiss-error': {
      const qErr = state.queue?.last_error;
      dismissedQueueErrorKey = qErr ? `${qErr.job_id || ''}:${qErr.finished_at || ''}:${qErr.error || ''}` : '__dismissed__';
      document.getElementById('qv3-last-error-banner')?.classList.add('hidden');
      return;
    }
    case 'queue-load-job': {
      const jid = el.dataset.jobId;
      if (!jid) return;
      if (state.isDirty || state.editDirty || state.canvasHasImage) {
        const ok = await showConfirmModal({
          title: 'Replace current editor workspace?',
          message: 'Loading this queued job will overwrite your current canvas, mask, prompt, and references.',
          confirmLabel: 'Load Job',
          kicker: 'Overwrite Workspace',
          danger: false,
        });
        if (!ok) return;
      }
      setQueueExpanded(false);
      await loadQueueJobInEditor(jid);
      return;
    }
    default:
      return;
  }
}

export async function initQueue(onHydrated = null) {
  renderQueue(state.queue);
  const startSeq = queueLiveSeq;
  try {
    const snap = await apiFetch('/api/queue');
    if (queueLiveSeq !== startSeq) return;
    setState({ queue: snap });
    renderQueue(snap);
    onHydrated?.(snap);
  } catch (_) {}
}
