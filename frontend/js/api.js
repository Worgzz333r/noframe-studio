/**
 * HTTP fetch client and SSE EventSource manager with smart build_id reload.
 */
import { state, setState } from './state.js';
import { showReloadBanner, showToast } from './dom.js';
import { t } from './i18n.js';

let sseSource = null;
let hadDisconnect = false;

export async function apiFetch(url, options = {}) {
  const opts = { ...options };
  if (opts.json !== undefined) {
    opts.headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
    opts.body = JSON.stringify(opts.json);
    delete opts.json;
  }
  const res = await fetch(url, opts);
  const ct = res.headers.get('content-type') || '';
  const data = ct.includes('application/json') ? await res.json() : await res.text();
  if (!res.ok) {
    const err = new Error(typeof data === 'object' && data?.error ? data.error : `HTTP ${res.status}`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

export function connectSSE(handlers = {}) {
  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }

  const es = new EventSource('/api/events');
  sseSource = es;

  es.addEventListener('hello', (ev) => {
    try {
      const data = JSON.parse(ev.data);
      const nextBuild = data.build_id;
      if (state.buildId && nextBuild && state.buildId !== nextBuild) {
        if (!state.isDirty) {
          window.location.reload();
          return;
        }
        showReloadBanner(t('ui.updated'), t('ui.reload'));
      }
      setState({ buildId: nextBuild, sseConnected: true });
      if (hadDisconnect) {
        hadDisconnect = false;
        showToast(t('sse.reconnected'), 'ok', 2500);
      }
      handlers.onHello?.(data);
    } catch (err) {
      console.error('[SSE hello]', err);
    }
  });

  es.addEventListener('queue_state', (ev) => {
    try {
      const data = JSON.parse(ev.data);
      setState({ queue: data });
      handlers.onQueueState?.(data);
    } catch (err) {
      console.error('[SSE queue_state]', err);
    }
  });

  es.addEventListener('system_stats', (ev) => {
    try {
      const data = JSON.parse(ev.data);
      setState({ system: data });
      handlers.onSystemStats?.(data);
    } catch (err) {
      console.error('[SSE system_stats]', err);
    }
  });

  es.addEventListener('job_done', (ev) => {
    try {
      handlers.onJobDone?.(JSON.parse(ev.data));
    } catch (err) {
      console.error('[SSE job_done]', err);
    }
  });

  es.addEventListener('job_error', (ev) => {
    try {
      handlers.onJobError?.(JSON.parse(ev.data));
    } catch (err) {
      console.error('[SSE job_error]', err);
    }
  });

  es.onerror = () => {
    if (state.sseConnected) {
      hadDisconnect = true;
      setState({ sseConnected: false });
    }
  };

  return es;
}
