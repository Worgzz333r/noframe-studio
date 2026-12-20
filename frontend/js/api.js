/**
 * HTTP fetch client and SSE EventSource manager with smart build_id reload.
 */
import { state, setState, hasUnsavedWork } from './state.js';
import { showReloadBanner, showToast } from './dom.js';
import { t } from './i18n.js';

let sseSource = null;
let hadDisconnect = false;
let hadInitialError = false;
let lastDisconnectToastAt = 0;

function extractApiErrorMessage(data, status) {
  if (data && typeof data === 'object') {
    if (typeof data.error === 'string' && data.error) return data.error;
    if (typeof data.message === 'string' && data.message) return data.message;
    if (Array.isArray(data.detail) && data.detail.length > 0) {
      return data.detail
        .map((d) => (d && typeof d === 'object' ? `${(d.loc || []).slice(-1)[0] || 'field'}: ${d.msg}` : String(d)))
        .join('; ');
    }
    if (typeof data.detail === 'string' && data.detail) return data.detail;
  }
  return `HTTP ${status}`;
}

export async function apiFetch(url, options = {}) {
  const opts = { ...options };
  if (opts.json !== undefined) {
    opts.headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
    opts.body = JSON.stringify(opts.json);
    delete opts.json;
  }
  const res = await fetch(url, opts);
  const ct = res.headers.get('content-type') || '';
  let data = null;
  if (ct.includes('application/json')) {
    try {
      data = await res.json();
    } catch {
      data = null;
    }
  } else {
    try {
      data = await res.text();
    } catch {
      data = '';
    }
  }
  if (!res.ok) {
    const err = new Error(extractApiErrorMessage(data, res.status));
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
        if (!hasUnsavedWork()) {
          window.location.reload();
          return;
        }
        showReloadBanner(t('ui.updated'), t('ui.reload'));
      }
      const wasReconnected = hadDisconnect;
      hadDisconnect = false;
      hadInitialError = false;
      setState({ buildId: nextBuild, sseConnected: true });
      if (wasReconnected) {
        showToast(t('sse.reconnected'), 'ok', 2500);
      }
      handlers.onHello?.({ ...data, reconnected: wasReconnected });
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
      setState({ system: { ...state.system, ...data } });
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

  es.addEventListener('job_preview', (ev) => {
    try {
      handlers.onJobPreview?.(JSON.parse(ev.data));
    } catch (err) {
      console.error('[SSE job_preview]', err);
    }
  });

  es.addEventListener('model_download', (ev) => {
    try {
      handlers.onModelDownload?.(JSON.parse(ev.data));
    } catch (err) {
      console.error('[SSE model_download]', err);
    }
  });

  es.addEventListener('env_install', (ev) => {
    try {
      handlers.onEnvInstall?.(JSON.parse(ev.data));
    } catch (err) {
      console.error('[SSE env_install]', err);
    }
  });

  es.onerror = () => {
    const isClosed = es.readyState === EventSource.CLOSED;
    const shouldToast = state.sseConnected || !hadInitialError;
    if (state.sseConnected) {
      hadDisconnect = true;
      setState({ sseConnected: false });
    }
    if (shouldToast) {
      hadInitialError = true;
      const now = Date.now();
      if (now - lastDisconnectToastAt > 10000) {
        lastDisconnectToastAt = now;
        showToast(t('sse.disconnected'), 'warn', 2800);
      }
    }
    if (isClosed && sseSource === es) {
      es.close();
      sseSource = null;
      setTimeout(() => {
        if (!sseSource) connectSSE(handlers);
      }, 2500);
    }
  };

  return es;
}
