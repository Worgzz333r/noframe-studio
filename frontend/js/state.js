/**
 * Centralized reactive client store for NoFrame Studio.
 */

const listeners = new Set();

export const state = {
  activeTab: 'qwen',
  buildId: null,
  isDirty: false,
  editDirty: false,
  studioDirty: false,
  settingsDirty: false,
  settingsResetPending: false,
  canvasHasImage: false,
  canvasHasMask: false,
  samActive: false,
  canvasDims: { w: 0, h: 0 },
  sseConnected: false,
  editStatus: 'idle', // idle | enhancing | warming | queued | running | done | error
  studioLlmBusy: false,
  queueExpanded: false,
  queue: {
    running: false,
    paused: false,
    finishing_current: false,
    current_job: null,
    progress_pct: 0,
    phase: '',
    items: [],
  },
  system: {
    comfy_online: null,
    llm_online: null,
    comfy_ready: null,
    comfy_missing: '',
    llm_ready: null,
    llm_missing: '',
    llm_model: '',
    gpu_name: '',
    vram_used_gb: null,
    vram_total_gb: null,
  },
  guideOpen: false,
  guideTab: 'workflow',
};

export function getLlmDisplayName() {
  return (state.system?.llm_model || '').trim() || 'LLM';
}

export function hasUnsavedWork() {
  return Boolean(
    state.isDirty ||
      state.canvasHasImage ||
      state.samActive ||
      state.editDirty ||
      state.studioDirty ||
      state.studioLlmBusy ||
      state.settingsDirty ||
      state.editStatus === 'enhancing'
  );
}

export function setState(patch) {
  Object.assign(state, patch);
  for (const fn of listeners) {
    try {
      fn(state, patch);
    } catch (err) {
      console.error('[state listener]', err);
    }
  }
}

export function subscribe(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}
