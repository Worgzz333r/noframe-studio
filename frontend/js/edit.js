/**
 * NoFrame Studio — Qwen Edit tab controller.
 *
 * Manages prompts, live Prompt Pills (with mutually exclusive groups),
 * Modifier Sliders, Ref 2 / Ref 3 slots, Advanced Settings + ui_settings_v2 persistence,
 * live resolution preview, Enhance Prompt, Generate with Qwen (lossless PNG Blobs),
 * Result Preview / Compare / Result -> Canvas, and Load from Library / Queue.
 */
import { state, setState, subscribe, getLlmDisplayName } from './state.js';
import { composePrompt, editComposition, hasNonNativePromptScript, promptBase, restoreComposition, sliderKey } from './prompt.js';
import { apiFetch } from './api.js';
import { esc, showToast, showConfirmModal, closeAllDropdowns, formatDuration, copyImageUrlToClipboard } from './dom.js';
import { generationSetup, renderHeaderBusyDots, ensureLlmSidecarOrPrompt, ensureComfyBackendOrPrompt, getComfyReadinessMessage } from './settings.js';
import {
  exportCanvasBlobs,
  commitPendingSam,
  loadCanvasImage,
  loadCanvasMask,
  clearCanvasAll,
  undoCanvasReplacement,
  getCanvasState,
  onCanvasChange,
  handleCanvasAction,
  setCanvasInputLocked,
  loadCanvasFile,
  sessionIdbGet,
  sessionIdbPut,
  sessionIdbDelete,
  sessionIdbPutSync,
  sessionIdbDeleteSync,
} from './canvas.js';
import { openLightbox, openPairCompare } from './viewer.js';
import {
  computeMiniBoxSize,
  computeT2iDims,
  getCustomSizeWarnings,
  getVramBudgetBadge,
  isSwappableAspect,
  normalizeAspectRatio,
  normalizeCustomSide,
  swapAspectRatio,
} from './aspect.js';
import {
  evaluateGenerationAdvisories,
  evaluateLoraCompatibility,
  isTurboLoraName,
} from './model_guards.js';

const RES_LABELS = {
  '768': 'Fast (0.6 MP)',
  '1024': 'Balanced (1.0 MP)',
  auto: 'Balanced (1.0 MP)',
  '1280': 'High Detail (1.6 MP)',
  '1536': 'Ultra Detail (2.4 MP)',
  original: 'Original (≤2048)',
};

function normalizeResolutionPreset(val) {
  const raw = String(val ?? '1024').trim().toLowerCase();
  if (!raw || raw === 'auto' || raw === 'авто') return '1024';
  if (raw === 'original') return 'original';
  const num = Number(raw);
  if (Number.isFinite(num) && num > 0) {
    return String(Math.max(256, Math.min(2048, Math.round(num / 32) * 32)));
  }
  return '1024';
}
const UPSCALE_LABELS = {
  lanczos: 'Lanczos',
  ultrasharp: '4x-UltraSharp',
};
const ENHANCER_MODE_LABELS = {
  strict: 'Strict',
  balanced: 'Balanced',
  rich: 'Rich',
};
const IDB_EDIT_PROMPTS_KEY = 'edit_prompts';
const IDB_EDIT_REF_KEYS = { ref2: 'edit_ref2', ref3: 'edit_ref3' };
const IDB_EDIT_LAST_RESULT_KEY = 'edit_last_result';
const PROMPT_PERSIST_DEBOUNCE_MS = 300;

let pillDefs = [];
let sliderDefs = [];
let modelDefs = [];
let loraList = [];
let loraMeta = {};
let upscalerDefs = [];
let activeUpscalerLabel = '';

let activePillIds = new Set();
let sliderValues = {}; // { slider_id: number }
let batchCount = 1;
let livePreviewSeq = 0;
let pendingLivePreviewSeq = 0;
let livePreviewLoading = false;
let livePreviewGen = 0;
let currentSettings = {
  auto_enhance: false,
  enhancer_mode: 'balanced',
  upscale: false,
  upscale_method: 'lanczos',
  model: 'uc_int8',
  lora: '',
  lora_strength: 0.7,
  resolution: '1024',
  aspect_ratio: '1:1',
  custom_width: 1024,
  custom_height: 1024,
  seed: -1,
  steps: 25,
  cfg: 1.0,
  denoise: 1.0,
  feathering: 2.0,
  mask_crop: false,
};
let lastPreviewRenderDims = { w: 1024, h: 1024 };

const refs = {
  ref2: { blob: null, url: null, w: 0, h: 0 },
  ref3: { blob: null, url: null, w: 0, h: 0 },
};

let pendingActiveJobId = null;
let pendingActiveJobStartedAt = null;
let userCanvasExpanded = false;
let prevCanvasHasImage = false;
let lastResult = null; // { genId, outUrl, rawUrl, refUrl, seed, elapsedS }
let lastUsedPrompt = '';
let enhancing = false;
let enhancePreparing = false;
let enhanceCancelled = false;
let enhanceAbortController = null;
let submitting = false;
let generatePreparing = false;
let finalPromptManuallyEdited = false;
let settingsSaveTimer = null;
let settingsDirty = false;
let pendingPreHydrateSave = false;
let promptPersistTimer = null;
let promptPersistDirty = false;
let promptPersistSeq = 0;
let promptUserTouched = false;
let hydrated = false;
let initialCatalogsPromise = null;
let tabSwitchFn = null;
let studioSubtabFn = null;
let editorLoadSeq = 0;
let catalogRefreshSeq = 0;
let editorSettingsSeq = 0;
const refLoadSeq = { ref2: 0, ref3: 0 };

export function registerEditNavCallbacks({ onSwitchTab, onStudioSubtab } = {}) {
  tabSwitchFn = onSwitchTab || null;
  studioSubtabFn = onStudioSubtab || null;
}

/* ---------------- Helpers ---------------- */

function sliderScaleVals(sl) {
  const mn = Number(sl.min);
  const mx = Number(sl.max);
  const st = Number(sl.step);
  if (!(st > 0) || mx <= mn) return [mn];
  const out = [];
  for (let i = 0; i < 64; i++) {
    const v = mn + i * st;
    if (v > mx + 1e-6) break;
    out.push(Number(v.toFixed(4)));
  }
  return out.length ? out : [mn];
}

function formatNum(v, decimals = 2) {
  return Number(v).toFixed(decimals);
}

function updateAdvSliderFill(inputEl) {
  if (!inputEl) return;
  const min = Number(inputEl.min || 0);
  const max = Number(inputEl.max || 100);
  const val = Number(inputEl.value || 0);
  const pct = max > min ? ((val - min) / (max - min)) * 100 : 0;
  inputEl.style.setProperty('--p', `${Math.max(0, Math.min(100, pct))}%`);
}

let finalComposition = null;
let finalPromptVerbatim = false;

function renderFinalPrompt(input, base) {
  finalComposition = composePrompt(base, pillDefs, activePillIds, sliderDefs, sliderValues);
  input.value = finalComposition.rendered;
  finalPromptVerbatim = Boolean(finalComposition.rendered.trim());
}

function syncAddonsInFinalPrompt() {
  const fIn = document.getElementById('final-prompt');
  if (!fIn || !fIn.value.trim()) return;
  renderFinalPrompt(fIn, promptBase(fIn.value, finalComposition));
  syncClearButtons();
  schedulePromptPersist();
}

function buildSettingsPayload() {
  const { ui_surface: _s, ui_accent: _a, ui_header: _h, ...editOnly } = currentSettings;
  return {
    ...editOnly,
    pills: Array.from(activePillIds),
    sliders: { ...sliderValues },
  };
}

function flushSettingsNow({ keepalive = false } = {}) {
  if (!settingsDirty) return Promise.resolve();
  if (!hydrated && !(keepalive && pendingPreHydrateSave)) return Promise.resolve();
  clearTimeout(settingsSaveTimer);
  settingsSaveTimer = null;
  settingsDirty = false;
  pendingPreHydrateSave = false;
  const payload = buildSettingsPayload();
  if (keepalive) {
    try {
      fetch('/api/ui-settings', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        keepalive: true,
      }).catch(() => {});
    } catch (_) {}
    return Promise.resolve();
  }
  return apiFetch('/api/ui-settings', { method: 'PUT', json: payload }).catch((err) => {
    console.warn('[edit save settings]', err);
  });
}

export function flushEditSettingsIfNeeded() {
  return flushSettingsNow({ keepalive: false });
}

function scheduleSettingsSave() {
  editorSettingsSeq += 1;
  settingsDirty = true;
  if (!hydrated) {
    pendingPreHydrateSave = true;
    return;
  }
  clearTimeout(settingsSaveTimer);
  settingsSaveTimer = setTimeout(() => {
    flushSettingsNow({ keepalive: false });
  }, 400);
}

function buildPromptPersistRecord() {
  const prompt = document.getElementById('prompt-input')?.value || '';
  const finalPrompt = document.getElementById('final-prompt')?.value || '';
  if (!prompt && !finalPrompt) return null;
  return {
    prompt,
    finalPrompt,
    finalBase: promptBase(finalPrompt, finalComposition),
    finalPromptVerbatim: Boolean(finalPromptVerbatim && finalPrompt.trim()),
    finalPromptManuallyEdited: Boolean(finalPromptManuallyEdited && finalPrompt.trim()),
    updatedAt: Date.now(),
  };
}

function schedulePromptPersist() {
  promptPersistDirty = true;
  clearTimeout(promptPersistTimer);
  const seq = ++promptPersistSeq;
  promptPersistTimer = setTimeout(() => {
    promptPersistTimer = null;
    if (seq !== promptPersistSeq) return;
    promptPersistDirty = false;
    const rec = buildPromptPersistRecord();
    const op = rec ? sessionIdbPut(IDB_EDIT_PROMPTS_KEY, rec) : sessionIdbDelete(IDB_EDIT_PROMPTS_KEY);
    op.catch((err) => console.warn('[edit prompt persist]', err));
  }, PROMPT_PERSIST_DEBOUNCE_MS);
}

function flushPromptPersistSync() {
  if (!promptPersistDirty && !promptPersistTimer) return;
  const rec = buildPromptPersistRecord();
  const ok = rec
    ? sessionIdbPutSync(IDB_EDIT_PROMPTS_KEY, rec)
    : sessionIdbDeleteSync(IDB_EDIT_PROMPTS_KEY);
  if (ok) {
    if (promptPersistTimer) {
      clearTimeout(promptPersistTimer);
      promptPersistTimer = null;
    }
    promptPersistSeq++;
    promptPersistDirty = false;
  }
}

function persistRefSlot(slot, blob, seq) {
  const key = IDB_EDIT_REF_KEYS[slot];
  if (!key || seq !== refLoadSeq[slot]) return;
  const op = blob ? sessionIdbPut(key, { blob, updatedAt: Date.now() }) : sessionIdbDelete(key);
  op.catch((err) => console.warn(`[edit ${slot} persist]`, err));
}

function persistLastResult() {
  const op =
    lastResult && lastResult.outUrl
      ? sessionIdbPut(IDB_EDIT_LAST_RESULT_KEY, {
          genId: lastResult.genId || null,
          outUrl: lastResult.outUrl,
          rawUrl: lastResult.rawUrl || null,
          refUrl: lastResult.refUrl || null,
          seed: lastResult.seed ?? null,
          elapsedS: lastResult.elapsedS ?? 0,
          lastUsedPrompt: lastUsedPrompt || '',
          updatedAt: Date.now(),
        })
      : sessionIdbDelete(IDB_EDIT_LAST_RESULT_KEY);
  op.catch((err) => console.warn('[edit result persist]', err));
}

async function restoreEditSessionFromIDB() {
  const startEditorSeq = editorLoadSeq;
  const startRef2Seq = refLoadSeq.ref2;
  const startRef3Seq = refLoadSeq.ref3;
  try {
    if (initialCatalogsPromise) {
      try {
        await initialCatalogsPromise;
      } catch (_) {}
    }
    const [promptRec, ref2Rec, ref3Rec, resRec] = await Promise.all([
      sessionIdbGet(IDB_EDIT_PROMPTS_KEY),
      sessionIdbGet(IDB_EDIT_REF_KEYS.ref2),
      sessionIdbGet(IDB_EDIT_REF_KEYS.ref3),
      sessionIdbGet(IDB_EDIT_LAST_RESULT_KEY),
    ]);
    if (promptRec && !promptUserTouched && editorLoadSeq === startEditorSeq) {
      const pIn = document.getElementById('prompt-input');
      const fIn = document.getElementById('final-prompt');
      if (pIn) pIn.value = typeof promptRec.prompt === 'string' ? promptRec.prompt : '';
      if (fIn) fIn.value = typeof promptRec.finalPrompt === 'string' ? promptRec.finalPrompt : '';
      finalComposition = typeof promptRec.finalBase === 'string'
        ? restoreComposition(promptRec.finalBase, fIn?.value.trim() || '', pillDefs, activePillIds, sliderDefs, sliderValues)
        : null;
      finalPromptVerbatim = Boolean(
        (promptRec.finalPromptVerbatim !== undefined
          ? promptRec.finalPromptVerbatim
          : Boolean(finalComposition && finalComposition.base !== finalComposition.rendered))
        && (fIn?.value || '').trim()
      );
      finalPromptManuallyEdited = Boolean(
        promptRec.finalPromptManuallyEdited && (fIn?.value || '').trim()
      );
      syncClearButtons();
    }
    const refTasks = [];
    if (ref2Rec?.blob instanceof Blob && refLoadSeq.ref2 === startRef2Seq && editorLoadSeq === startEditorSeq) {
      refTasks.push(setRefBlob('ref2', ref2Rec.blob, { persist: false }));
    }
    if (ref3Rec?.blob instanceof Blob && refLoadSeq.ref3 === startRef3Seq && editorLoadSeq === startEditorSeq) {
      refTasks.push(setRefBlob('ref3', ref3Rec.blob, { persist: false }));
    }
    if (refTasks.length) {
      await Promise.all(refTasks);
    }
    if (resRec && resRec.genId && !lastResult && editorLoadSeq === startEditorSeq) {
      try {
        const detail = await apiFetch('/api/library/' + encodeURIComponent(resRec.genId));
        if (detail?.urls?.out && !lastResult && editorLoadSeq === startEditorSeq) {
          lastResult = {
            genId: detail.id,
            outUrl: detail.urls.out,
            rawUrl: detail.urls.raw || null,
            refUrl: detail.urls.ref || null,
            seed: detail.params?.seed ?? resRec.seed ?? null,
            elapsedS: detail.params?.generation_time_s ?? resRec.elapsedS ?? 0,
          };
          lastUsedPrompt = detail.prompt || resRec.lastUsedPrompt || '';
          renderResultPreview();
          renderLastPromptBox();
        } else if (!detail?.urls?.out) {
          sessionIdbDelete(IDB_EDIT_LAST_RESULT_KEY).catch(() => {});
        }
      } catch (err) {
        if (err?.status === 404) {
          sessionIdbDelete(IDB_EDIT_LAST_RESULT_KEY).catch(() => {});
        }
      }
    }
    updateAccordionSummaries();
    updateResolutionPreview();
  } catch (err) {
    console.warn('[edit restore session]', err);
  }
}

export function restoreEditSession() {
  return restoreEditSessionFromIDB();
}

function getActiveModelDef() {
  if (!modelDefs.length) return null;
  return modelDefs.find((m) => m.id === currentSettings.model) || modelDefs[0];
}

function activeModelSupportsEdit() {
  const m = getActiveModelDef();
  if (!m || !Array.isArray(m.roles) || !m.roles.length) return true;
  return m.roles.includes('edit');
}

function activeFamilyUsesDenoise() {
  const m = getActiveModelDef();
  if (!m) return true;
  return m.family !== 'flux2_klein' && m.family !== 'z_image_turbo';
}

function setQuickToggleDisabled(wrapId, inputId, disabled, reason) {
  const wrap = document.getElementById(wrapId);
  const input = document.getElementById(inputId);
  if (!wrap) return;
  wrap.classList.remove('hidden');
  wrap.classList.toggle('is-disabled', Boolean(disabled));
  wrap.setAttribute('aria-disabled', disabled ? 'true' : 'false');
  if (input) input.disabled = Boolean(disabled);
  const label = wrap.querySelector('label');
  if (label) label.title = disabled && reason ? reason : '';
  const tip = wrap.querySelector('.fs-info-tip');
  if (tip) {
    if (tip.dataset.baseTip === undefined) {
      tip.dataset.baseTip = tip.getAttribute('data-tip') || '';
    }
    const baseTip = tip.dataset.baseTip;
    if (disabled && reason) {
      tip.setAttribute('data-tip', `Currently disabled: ${reason}. ${baseTip}`);
    } else {
      tip.setAttribute('data-tip', baseTip);
    }
  }
}

function syncBaseImagePanelState() {
  const card = document.getElementById('mc-card');
  const collapsedBar = document.getElementById('mc-collapsed-bar');
  const collapsedTitle = document.getElementById('mc-collapsed-title');
  const collapsedSub = document.getElementById('mc-collapsed-sub');
  const collapsedActions = document.getElementById('mc-collapsed-actions');
  const lockedBadge = document.getElementById('mc-collapsed-locked-badge');
  const toggleBtn = document.getElementById('btn-mc-toggle');
  const refsSection = document.getElementById('mc-refs-section');
  const refsBar = document.getElementById('refs-toggle-bar');
  const refsWrap = document.getElementById('wrap-refs');
  const refsSummary = document.getElementById('badge-refs-summary');
  const cv = getCanvasState();
  const hasAnyImage = Boolean(cv.hasImage || refs.ref2.blob || refs.ref3.blob);
  const isT2iOnly = !activeModelSupportsEdit();
  const hideEditOnly = isT2iOnly || !hasAnyImage;
  const mObj = getActiveModelDef();
  const famLabel = mObj?.family_name || 'This model';

  setCanvasInputLocked(
    isT2iOnly,
    `${famLabel} is Text-to-Image only — switch to Qwen or FLUX.2 to edit images`,
  );

  if (card) {
    const wasCollapsed = card.classList.contains('is-collapsed');
    card.classList.toggle('is-locked', isT2iOnly);
    const shouldCollapse = isT2iOnly || !cv.hasImage || !userCanvasExpanded;
    card.classList.toggle('is-collapsed', shouldCollapse);
    if (collapsedBar) collapsedBar.classList.toggle('hidden', !shouldCollapse);
    if (toggleBtn) {
      toggleBtn.classList.toggle('hidden', isT2iOnly || !cv.hasImage);
      toggleBtn.setAttribute('aria-expanded', shouldCollapse ? 'false' : 'true');
      toggleBtn.title = shouldCollapse ? 'Expand Base Image canvas' : 'Collapse Base Image canvas';
      const lbl = document.getElementById('mc-toggle-label');
      if (lbl) lbl.textContent = shouldCollapse ? 'Expand' : 'Collapse';
    }
    if (collapsedActions) collapsedActions.classList.toggle('hidden', isT2iOnly || Boolean(cv.hasImage));
    if (lockedBadge) lockedBadge.classList.toggle('hidden', !isT2iOnly);
    if (collapsedTitle && collapsedSub) {
      if (isT2iOnly) {
        collapsedTitle.textContent = 'Not available with this model';
        collapsedSub.textContent = hasAnyImage
          ? 'Your loaded images & mask are preserved, but unused in Text-to-Image mode.'
          : `${famLabel} generates from text prompts only.`;
      } else if (cv.hasImage) {
        collapsedTitle.textContent = `Base image loaded (${cv.w} × ${cv.h})`;
        collapsedSub.textContent = 'Canvas collapsed — click Expand to edit image or mask.';
      } else if (refs.ref2.blob || refs.ref3.blob) {
        const prom = refs.ref2.blob ? 'Ref 2' : 'Ref 3';
        collapsedTitle.textContent = `${prom} active as Base image`;
        collapsedSub.textContent = `Canvas is empty — ${prom} will be promoted to Image 1.`;
      } else {
        collapsedTitle.textContent = 'No image — Text-to-Image mode';
        collapsedSub.textContent = 'Drop an image here, paste (Ctrl+V), or upload to edit.';
      }
    }
    if (wasCollapsed && !shouldCollapse && cv.hasImage) {
      handleCanvasAction('mc-zoom-fit');
    }
  }

  if (refsSection) {
    refsSection.classList.toggle('hidden', isT2iOnly);
  }
  if (refsBar) {
    refsBar.classList.toggle('is-locked', isT2iOnly);
    refsBar.setAttribute('aria-disabled', isT2iOnly ? 'true' : 'false');
    if (isT2iOnly) {
      refsWrap?.classList.remove('open', 'settled');
      refsBar.classList.remove('open');
      refsBar.setAttribute('aria-expanded', 'false');
    }
  }
  if (refsSummary && isT2iOnly) refsSummary.style.display = 'none';

  // Keep quick toggles visible and disable them cleanly when inactive
  const upscaleDisabled = isT2iOnly || !hasAnyImage;
  const upscaleReason = isT2iOnly
    ? `${famLabel} is Text-to-Image only`
    : (!hasAnyImage ? 'Load a base image to enable Upscale' : '');
  const maskCropDisabled = isT2iOnly || !cv.hasImage || !cv.hasMask;
  const maskCropReason = isT2iOnly
    ? `${famLabel} is Text-to-Image only`
    : (!cv.hasImage
      ? 'Load a base image and draw a mask to enable'
      : (!cv.hasMask ? 'Draw a mask on the base image to enable' : ''));
  setQuickToggleDisabled('upscale-toggle-wrap', 'q-upscale', upscaleDisabled, upscaleReason);
  setQuickToggleDisabled('mask-crop-toggle-wrap', 'q-mask-crop', maskCropDisabled, maskCropReason);
  document.getElementById('feather-slider-wrap')?.classList.toggle('hidden', hideEditOnly);
  document.getElementById('denoise-slider-wrap')?.classList.toggle('hidden', hideEditOnly || !activeFamilyUsesDenoise());

  // Mode pill & missing-components banner in top model bar
  const modePill = document.getElementById('edit-model-mode-pill');
  if (modePill) {
    modePill.classList.remove('is-t2i', 'is-warn');
    if (mObj && mObj.ready === false) {
      modePill.textContent = 'Missing deps';
      modePill.classList.add('is-warn');
    } else if (isT2iOnly) {
      modePill.textContent = 'T2I only';
      modePill.classList.add('is-t2i');
    } else {
      modePill.textContent = 'Edit + T2I';
    }
  }
  const missBanner = document.getElementById('edit-model-missing-banner');
  const missText = document.getElementById('edit-model-missing-text');
  const missingList = Array.isArray(mObj?.missing_components) ? mObj.missing_components : [];
  if (missBanner) {
    const showMiss = missingList.length > 0;
    missBanner.classList.toggle('hidden', !showMiss);
    if (showMiss) {
      missBanner.title = `Missing: ${missingList.map((x) => x.filename).join(', ')}`;
      if (missText) missText.textContent = 'Missing deps →';
    } else {
      missBanner.title = '';
    }
  }
}

function updateAccordionSummaries() {
  const isT2iOnly = !activeModelSupportsEdit();
  const refsBadge = document.getElementById('badge-refs-summary');
  const promoteHint = document.getElementById('refs-promote-hint');
  const refCount = (refs.ref2.blob ? 1 : 0) + (refs.ref3.blob ? 1 : 0);
  if (refsBadge) {
    if (!isT2iOnly && refCount > 0) {
      refsBadge.textContent = `${refCount} loaded`;
      refsBadge.style.display = 'inline-block';
    } else {
      refsBadge.style.display = 'none';
    }
  }
  const cv = getCanvasState();
  if (promoteHint) {
    syncPromptHint();
    const hasPromote = !isT2iOnly && !cv.hasImage && Boolean(refs.ref2.blob || refs.ref3.blob);
    if (hasPromote) {
      if (refs.ref2.blob) {
        promoteHint.innerHTML = 'Base canvas is empty — <strong>Ref 2</strong> will be used as the Base image (Image 1), and Ref 3 will shift to Image 2.';
      } else {
        promoteHint.innerHTML = 'Base canvas and Ref 2 are empty — <strong>Ref 3</strong> will be used as the Base image (Image 1).';
      }
    }
    promoteHint.classList.toggle('hidden', !hasPromote);
  }

  const refChipsBar = document.getElementById('prompt-ref-chips');
  if (refChipsBar) {
    const showBar = !isT2iOnly && refCount > 0;
    refChipsBar.classList.toggle('hidden', !showBar);
    document.getElementById('btn-insert-ref1')?.classList.toggle('hidden', !cv.hasImage);
    document.getElementById('btn-insert-ref2')?.classList.toggle('hidden', !Boolean(refs.ref2.blob));
    document.getElementById('btn-insert-ref3')?.classList.toggle('hidden', !Boolean(refs.ref3.blob));
  }

  const advBadge = document.getElementById('badge-adv-summary');
  if (advBadge) {
    const hasAnyImage = Boolean(cv.hasImage || refs.ref2.blob || refs.ref3.blob);
    const parts = [];
    parts.push(`${Math.round(Number(currentSettings.steps ?? 25))} st`);
    const cfgVal = Number(currentSettings.cfg ?? 1.0);
    if (cfgVal > 1.0 + 1e-6) parts.push(`CFG ${formatNum(cfgVal, 1)}`);
    if (!isT2iOnly && hasAnyImage && activeFamilyUsesDenoise()) {
      parts.push(`${formatNum(currentSettings.denoise ?? 1.0, 2)} den`);
    }
    advBadge.textContent = parts.join(' · ');
    advBadge.className = cfgVal > 1.0 + 1e-6 ? 'fs-acc-summary is-active' : 'fs-acc-summary';
  }
  syncBaseImagePanelState();
  syncResultToCanvasBtn();
  syncSeedRowUI();
}

function syncSeedRowUI() {
  const row = document.getElementById('used-seed-row');
  const field = document.getElementById('used-seed-field');
  const lockIco = document.getElementById('used-seed-lock-ico');
  const lbl = document.getElementById('used-seed-label');
  const seedIn = document.getElementById('input-seed');
  const tag = document.getElementById('used-seed-state-tag');
  const copyBtn = document.getElementById('copy-seed-btn');
  const lockBtn = document.getElementById('reuse-seed-btn');
  const unlockBtn = document.getElementById('unlock-seed-btn');
  if (!row) return;

  const seedVal = Number(currentSettings.seed ?? -1);
  const seedLocked = Number.isFinite(seedVal) && seedVal >= 0;
  const hasLastSeed = lastResult?.seed !== undefined && lastResult?.seed !== null;

  row.classList.remove('is-locked');
  if (field) field.classList.toggle('is-locked', seedLocked);
  if (lockIco) lockIco.classList.toggle('hidden', !seedLocked);
  if (lbl) lbl.textContent = 'Seed';

  if (seedLocked) {
    if (seedIn) {
      if (document.activeElement !== seedIn) {
        seedIn.value = String(Math.trunc(seedVal));
      }
      seedIn.placeholder = 'Random (or type #)';
      seedIn.classList.remove('has-last-seed');
    }
    if (tag) tag.classList.remove('hidden');
    if (copyBtn) copyBtn.disabled = false;
    if (lockBtn) lockBtn.classList.add('hidden');
    if (unlockBtn) unlockBtn.classList.remove('hidden');
  } else {
    if (seedIn) {
      if (document.activeElement !== seedIn) {
        seedIn.value = '';
      }
      seedIn.placeholder = hasLastSeed ? `Last: ${lastResult.seed}` : 'Random (or type #)';
      seedIn.classList.toggle('has-last-seed', hasLastSeed);
    }
    if (tag) tag.classList.add('hidden');
    if (copyBtn) copyBtn.disabled = !hasLastSeed;
    if (lockBtn) {
      lockBtn.disabled = !hasLastSeed;
      lockBtn.classList.remove('hidden');
    }
    if (unlockBtn) unlockBtn.classList.add('hidden');
  }
}

function getEffectiveEnhanceFinal(promptText, finalRaw) {
  const pTrim = (promptText || '').trim();
  if (finalPromptManuallyEdited || !pTrim) {
    return promptBase(finalRaw, finalComposition);
  }
  return '';
}

function insertRefTokenInPrompt(token) {
  const inp = document.getElementById('prompt-input');
  if (!inp || !token) return;
  const val = inp.value || '';
  const start = Number.isInteger(inp.selectionStart) ? inp.selectionStart : val.length;
  const end = Number.isInteger(inp.selectionEnd) ? inp.selectionEnd : start;
  const before = val.slice(0, start);
  const after = val.slice(end);
  const needLead = before.length > 0 && !/\s$/.test(before);
  const needTrail = after.length === 0 || !/^\s/.test(after);
  const insert = `${needLead ? ' ' : ''}${token}${needTrail ? ' ' : ''}`;
  inp.value = before + insert + after;
  const caret = before.length + insert.length;
  inp.focus();
  try {
    inp.setSelectionRange(caret, caret);
  } catch (_) {}
  finalPromptManuallyEdited = false;
  promptUserTouched = true;
  syncClearButtons();
  schedulePromptPersist();
}

function isLlmBlocked() {
  return state.system?.llm_ready === false && !state.system?.llm_online;
}

function isComfyBlocked() {
  return state.system?.comfy_ready === false;
}

function syncLlmControlsAvailability() {
  const blocked = isLlmBlocked();
  const missEngine = state.system?.llm_missing === 'missing_engine';
  const reason = missEngine
    ? 'Install optional AI Enhancer (llama.cpp + models) in Settings to enable'
    : 'Download LLM Enhancer GGUF & MMProj models in Settings to enable';

  const autoWrap = document.getElementById('auto-enhance-wrap');
  const autoLbl = autoWrap?.querySelector('label');
  const autoChk = document.getElementById('q-auto-enhance');
  const enhStatus = document.getElementById('enhancer-status');
  if (autoChk) {
    autoChk.disabled = blocked;
    autoChk.checked = blocked ? false : Boolean(currentSettings.auto_enhance);
  }
  if (autoLbl) {
    autoLbl.style.opacity = blocked ? '0.5' : '';
    autoLbl.title = blocked ? reason : '';
  } else if (autoWrap) {
    autoWrap.style.opacity = blocked ? '0.5' : '';
    autoWrap.title = blocked ? reason : '';
  }
  if (enhStatus) {
    enhStatus.classList.toggle('hidden', !blocked);
    enhStatus.textContent = blocked ? (missEngine ? 'Install enhancer →' : 'Missing models →') : '';
    enhStatus.title = blocked ? reason : '';
  }

  const modeBtn = document.querySelector('[data-menu="select-enhancer-mode-menu"]');
  if (modeBtn) {
    modeBtn.setAttribute('aria-disabled', blocked ? 'true' : 'false');
    modeBtn.style.opacity = blocked ? '0.5' : '';
    modeBtn.style.cursor = blocked ? 'not-allowed' : '';
    modeBtn.title = blocked ? reason : '';
  }
  syncPromptLanguageWarnings();
}

function syncPromptLanguageWarnings() {
  const fam = getActiveModelDef()?.family || 'qwen21';
  const allowCjk = fam === 'qwen21' || fam === 'z_image_turbo';
  const pText = document.getElementById('prompt-input')?.value || '';
  const fText = document.getElementById('final-prompt')?.value || '';
  const llmBlocked = isLlmBlocked();
  const autoOn = !llmBlocked && Boolean(currentSettings.auto_enhance);
  const showFinalWarn = Boolean(fText.trim()) && hasNonNativePromptScript(fText, { allowCjk });
  const showPromptWarn = !fText.trim() && !autoOn && Boolean(pText.trim()) && hasNonNativePromptScript(pText, { allowCjk });

  const finalWarn = document.getElementById('final-prompt-lang-warn');
  const finalHint = document.getElementById('final-prompt-hint');
  const finalEnhBtn = document.getElementById('btn-final-enhance-en');
  if (finalWarn) finalWarn.classList.toggle('hidden', !showFinalWarn);
  if (finalHint) finalHint.classList.toggle('hidden', showFinalWarn);
  if (finalEnhBtn) {
    finalEnhBtn.classList.toggle('hidden', llmBlocked);
    finalEnhBtn.disabled = enhancing || enhancePreparing;
  }

  const promptWarn = document.getElementById('prompt-lang-warn');
  const promptAutoBtn = document.getElementById('btn-prompt-enable-auto');
  if (promptWarn) promptWarn.classList.toggle('hidden', !showPromptWarn);
  if (promptAutoBtn) promptAutoBtn.classList.toggle('hidden', llmBlocked);
}

function syncEnhanceButtonState() {
  const btn = document.getElementById('btn-enhance');
  if (!btn) return;
  const lbl = document.getElementById('btn-enhance-label');
  const sparkIco = document.getElementById('btn-enhance-ico-spark');
  const cancelIco = document.getElementById('btn-enhance-ico-cancel');
  if (enhancing) {
    btn.disabled = false;
    btn.classList.remove('btn-secondary');
    btn.classList.add('btn-danger');
    btn.title = 'Cancel active prompt enhancement';
    if (sparkIco) sparkIco.classList.add('hidden');
    if (cancelIco) cancelIco.classList.remove('hidden');
    if (lbl) lbl.textContent = 'Cancel Enhance';
    return;
  }
  const pText = (document.getElementById('prompt-input')?.value || '').trim();
  const fRaw = document.getElementById('final-prompt')?.value || '';
  const fEff = getEffectiveEnhanceFinal(pText, fRaw);
  const hasPrompt = Boolean(pText || fEff);
  const llmBlocked = isLlmBlocked();
  btn.classList.remove('btn-danger');
  btn.classList.add('btn-secondary');
  btn.disabled = llmBlocked || !hasPrompt;
  if (llmBlocked) {
    btn.title = state.system?.llm_missing === 'missing_engine'
      ? 'Install llama.cpp & LLM models in Settings to enable Enhance Prompt'
      : 'Download LLM Enhancer models in Settings to enable Enhance Prompt';
  } else {
    btn.title = hasPrompt
      ? `Enhance prompt with ${getLlmDisplayName()}`
      : 'Enter a prompt instruction first';
  }
  if (sparkIco) sparkIco.classList.remove('hidden');
  if (cancelIco) cancelIco.classList.add('hidden');
  if (lbl) lbl.textContent = 'Enhance Prompt';
  syncPromptLanguageWarnings();
}

function syncGenerateButtonState(q = state.queue) {
  const btn = document.getElementById('btn-generate');
  const lbl = document.getElementById('btn-generate-label');
  const playIco = document.getElementById('btn-gen-ico-play');
  const queueIco = document.getElementById('btn-gen-ico-queue');
  document.querySelectorAll('#edit-batch-seg [data-action="edit-batch-count"]').forEach((b) => {
    const cnt = Number(b.dataset.count || 1);
    const active = cnt === batchCount;
    b.classList.toggle('active', active);
    b.setAttribute('aria-pressed', active ? 'true' : 'false');
  });
  if (!btn || submitting || generatePreparing) return;
  const busy = Boolean(q?.running || q?.current_job);
  if (lbl) {
    if (batchCount > 1) {
      lbl.textContent = busy ? `Add ×${batchCount} to Queue` : `Generate ×${batchCount}`;
    } else {
      lbl.textContent = busy ? 'Add to Queue' : 'Generate';
    }
  }
  if (playIco) playIco.classList.toggle('hidden', busy);
  if (queueIco) queueIco.classList.toggle('hidden', !busy);

  const comfyBlocked = isComfyBlocked();
  const loraCheck = evaluateLoraCompatibility(currentSettings.lora, loraMeta, getActiveModelDef());
  const batchSeg = document.getElementById('edit-batch-seg');
  if (comfyBlocked || state.setupLabel) {
    btn.disabled = Boolean(state.setupState?.busy);
    if (lbl) lbl.textContent = state.setupLabel || 'Set up generation';
    btn.title = state.setupState?.title || getComfyReadinessMessage();
    batchSeg?.classList.add('is-setup-muted');
  } else if (loraCheck.blocked) {
    btn.disabled = true;
    btn.title = loraCheck.reason;
    batchSeg?.classList.add('is-setup-muted');
  } else {
    btn.disabled = false;
    batchSeg?.classList.remove('is-setup-muted');
    btn.title = busy
      ? `Add ${batchCount > 1 ? `×${batchCount} variations` : 'another generation'} to queue (Ctrl+Enter)`
      : `${batchCount > 1 ? `Generate ×${batchCount} variations` : 'Generate'} (Ctrl+Enter)`;
  }
  updateAccordionSummaries();
}

function syncPromptHint() {
  const isT2iOnly = !activeModelSupportsEdit();
  const image = !isT2iOnly && Boolean(getCanvasState().hasImage || refs.ref2.blob || refs.ref3.blob);
  const input = document.getElementById('prompt-input');
  document.querySelector('label[for="prompt-input"]').textContent = image ? 'What should change?' : 'Describe the image';
  input.placeholder = image ? 'Change the sky to a warm sunset…' : 'Describe a scene in your own words…';
}

function syncClearButtons() {
  syncPromptHint();
  const pIn = document.getElementById('prompt-input');
  const pBtn = document.getElementById('btn-clear-prompt');
  const pHasText = Boolean(pIn?.value.trim());
  if (pIn && pBtn) pBtn.style.display = pHasText ? 'inline-block' : 'none';

  const fIn = document.getElementById('final-prompt');
  const fBtn = document.getElementById('btn-clear-final-prompt');
  const fHasText = Boolean(fIn?.value.trim());
  if (fIn && fBtn) fBtn.style.display = fHasText ? 'inline-block' : 'none';

  syncEnhanceButtonState();
  syncPromptLanguageWarnings();

  setState({
    editDirty: Boolean(pHasText || fHasText || refs.ref2.blob || refs.ref3.blob),
  });
  syncWorkspaceClearBtn();
}

function syncWorkspaceClearBtn() {
  const btn = document.getElementById('btn-clear-workspace');
  if (!btn) return;
  const cv = getCanvasState();
  const pHas = Boolean((document.getElementById('prompt-input')?.value || '').trim());
  const fHas = Boolean((document.getElementById('final-prompt')?.value || '').trim());
  const hasAnything = Boolean(
    cv.hasImage ||
      cv.hasMask ||
      pHas ||
      fHas ||
      refs.ref2.blob ||
      refs.ref3.blob ||
      lastResult?.outUrl ||
      (lastUsedPrompt && lastUsedPrompt.trim())
  );
  btn.disabled = !hasAnything;
}

/* ---------------- Resolution Preview & VRAM Badges ---------------- */

function computeRenderDims(sw, sh, resVal) {
  const norm = normalizeResolutionPreset(resVal);
  const multiple = 32;
  const minSide = 256;
  const maxOriginalSide = 2048;

  if (!sw || !sh) {
    const target = norm === 'original' ? 1024 : Number(norm) || 1024;
    const side = Math.max(minSide, Math.min(maxOriginalSide, Math.round(target / multiple) * multiple));
    return { w: side, h: side };
  }

  let scale = 1;
  if (norm === 'original') {
    scale = Math.min(1, maxOriginalSide / Math.max(sw, sh));
  } else {
    const target = Math.max(minSide, Math.min(maxOriginalSide, Number(norm) || 1024));
    scale = Math.min(1, Math.sqrt((target * target) / (sw * sh)));
  }
  const rw = Math.max(minSide, Math.round((sw * scale) / multiple) * multiple);
  const rh = Math.max(minSide, Math.round((sh * scale) / multiple) * multiple);
  return { w: rw, h: rh };
}

let lastVramBadgeKey = null;

function syncResolutionVramBadges(vramTotalGb) {
  const hasNum = typeof vramTotalGb === 'number' && Number.isFinite(vramTotalGb) && vramTotalGb > 0;
  const vram = hasNum ? vramTotalGb : 8;
  const tierKey = !hasNum ? 'unknown' : vram <= 10 ? `low-${Math.round(vram)}` : vram < 20 ? 'mid' : 'high';
  if (tierKey === lastVramBadgeKey) return;
  lastVramBadgeKey = tierKey;

  const cfg =
    vram <= 10
      ? {
          '1024': { cls: 'is-rec', text: 'Recommended' },
          '1536': { cls: 'is-warn', text: `Heavy · ${Math.round(vram)} GB` },
          original: { cls: 'is-warn', text: `Heavy · ${Math.round(vram)} GB` },
        }
      : vram < 20
        ? {
            '1280': { cls: 'is-rec', text: 'Recommended' },
            '1536': { cls: 'is-note', text: 'Slower' },
          }
        : {
            '1280': { cls: 'is-rec', text: 'Recommended' },
          };

  document.querySelectorAll('#select-res-menu [data-res-badge]').forEach((badge) => {
    const key = badge.dataset.resBadge;
    const spec = cfg[key];
    badge.className = spec ? `fs-res-badge ${spec.cls}` : 'fs-res-badge';
    badge.textContent = spec ? spec.text : '';
  });
}

const DOCK_MP_LABELS = {
  '768': '0.6 MP',
  '1024': '1.0 MP',
  '1280': '1.6 MP',
  '1536': '2.4 MP',
  original: 'Orig',
};

export function isOutputPopoverOpen() {
  return Boolean(document.getElementById('output-popover')?.classList.contains('open'));
}

export function setOutputPopoverOpen(open) {
  const pop = document.getElementById('output-popover');
  const btn = document.getElementById('btn-output-pop');
  if (!pop || !btn) return;
  const next = Boolean(open);
  pop.classList.toggle('open', next);
  btn.classList.toggle('open', next);
  btn.setAttribute('aria-expanded', next ? 'true' : 'false');
}

export function closeOutputPopover() {
  setOutputPopoverOpen(false);
}

function updateResultAspectGuide(rw, rh, isT2i) {
  const guide = document.getElementById('result-aspect-guide');
  const lbl = document.getElementById('result-aspect-guide-label');
  const dimsEl = document.getElementById('result-aspect-guide-dims');
  if (!guide || !lbl || !dimsEl) return;

  const ar = normalizeAspectRatio(currentSettings.aspect_ratio);
  const { w: gw, h: gh } = computeMiniBoxSize(rw, rh, 68, 24);
  guide.style.width = `${gw}px`;
  guide.style.height = `${gh}px`;
  lbl.textContent = isT2i ? (ar === 'custom' ? 'W×H' : ar) : 'src';
  dimsEl.textContent = rw > 0 && rh > 0 ? `${rw} × ${rh} px` : '';
  dimsEl.classList.toggle('hidden', !(rw > 0 && rh > 0));
}

export function updateResolutionPreview() {
  const el = document.getElementById('res-preview-text');
  const aspectDimsEl = document.getElementById('t2i-aspect-dims');
  const dockIco = document.getElementById('output-dock-ico');
  const dockRatio = document.getElementById('output-dock-ratio');
  const dockMp = document.getElementById('output-dock-mp');
  const dockDims = document.getElementById('output-dock-dims');
  const swapBtn = document.getElementById('btn-aspect-swap');
  const popSwapBtn = document.getElementById('btn-pop-swap');
  const t2iSec = document.getElementById('output-pop-t2i-section');
  const editSec = document.getElementById('output-pop-edit-section');
  const editNote = document.getElementById('output-pop-edit-note');
  const origMpBtn = document.getElementById('output-pop-mp-original');
  const mpReadout = document.getElementById('output-pop-mp-readout');
  const vramBadge = document.getElementById('output-pop-vram');

  const isT2iOnly = !activeModelSupportsEdit();
  const mObj = getActiveModelDef();
  const famLabel = mObj?.family_name || 'Qwen 2.1';
  const cv = getCanvasState();
  let sw = 0;
  let sh = 0;
  let srcLabel = '';
  if (!isT2iOnly) {
    if (cv.hasImage && cv.w > 0 && cv.h > 0) {
      sw = cv.w;
      sh = cv.h;
    } else if (refs.ref2.w > 0 && refs.ref2.h > 0) {
      sw = refs.ref2.w;
      sh = refs.ref2.h;
      srcLabel = ' (Ref 2)';
    } else if (refs.ref3.w > 0 && refs.ref3.h > 0) {
      sw = refs.ref3.w;
      sh = refs.ref3.h;
      srcLabel = ' (Ref 3)';
    }
  }

  const isT2i = !sw || !sh;
  const ar = normalizeAspectRatio(currentSettings.aspect_ratio);
  const resNorm = normalizeResolutionPreset(currentSettings.resolution);
  const { w: rw, h: rh } = isT2i
    ? computeT2iDims(resNorm, ar, currentSettings.custom_width, currentSettings.custom_height)
    : computeRenderDims(sw, sh, resNorm);
  const mp = ((rw * rh) / 1_000_000).toFixed(2);
  lastPreviewRenderDims = { w: rw, h: rh };
  syncModelGuardrailsUI();

  if (dockIco) {
    const { w: iw, h: ih } = computeMiniBoxSize(rw, rh, 13, 6);
    dockIco.style.width = `${iw}px`;
    dockIco.style.height = `${ih}px`;
    dockIco.classList.toggle('is-custom', isT2i && ar === 'custom');
  }
  const heroBox = document.getElementById('output-pop-hero-box');
  if (heroBox) {
    const { w: hw, h: hh } = computeMiniBoxSize(rw, rh, 26, 11);
    heroBox.style.width = `${hw}px`;
    heroBox.style.height = `${hh}px`;
    heroBox.classList.toggle('is-custom', isT2i && ar === 'custom');
  }
  const heroMeta = document.getElementById('output-pop-hero-meta');
  if (heroMeta) {
    const orient = rw === rh ? 'Square' : rw > rh ? 'Landscape' : 'Portrait';
    const ratioLbl = isT2i ? (ar === 'custom' ? 'Custom' : ar) : 'Match Source';
    heroMeta.textContent = `${ratioLbl} · ${mp} MP · ${orient}`;
  }
  if (dockRatio) {
    dockRatio.textContent = isT2i ? (ar === 'custom' ? 'Custom' : ar) : 'Match';
  }
  if (dockMp) {
    dockMp.textContent = isT2i && ar === 'custom' ? `${mp} MP` : (DOCK_MP_LABELS[resNorm] || `${mp} MP`);
  }
  if (dockDims) {
    dockDims.textContent = `${rw} × ${rh}`;
  }
  if (aspectDimsEl) {
    aspectDimsEl.textContent = `${rw} × ${rh} px`;
  }
  if (mpReadout) {
    mpReadout.textContent = `${mp} MP`;
  }
  const canSwap = isT2i && isSwappableAspect(ar, currentSettings.custom_width, currentSettings.custom_height);
  if (swapBtn) swapBtn.disabled = !canSwap;
  if (popSwapBtn) popSwapBtn.disabled = !canSwap;
  if (t2iSec) t2iSec.classList.toggle('hidden', !isT2i);
  if (editSec) editSec.classList.toggle('hidden', isT2i);
  if (origMpBtn) origMpBtn.classList.toggle('hidden', isT2i);
  if (editNote && !isT2i) {
    editNote.textContent = `Source${srcLabel} ${sw} × ${sh} → ${rw} × ${rh} px. Edit locks the source ratio so SAM 2.1 masks and Compare stay pixel-accurate.`;
  }
  if (vramBadge) {
    const badge = getVramBudgetBadge(rw, rh, state.system?.vram_total_gb);
    vramBadge.className = `fs-vram-pill is-${badge.tone}`;
    vramBadge.textContent = badge.text;
  }
  const sizeWarnEl = document.getElementById('output-pop-size-warn');
  if (sizeWarnEl) {
    const warns = isT2i ? getCustomSizeWarnings(rw, rh) : [];
    sizeWarnEl.classList.toggle('hidden', warns.length === 0);
    sizeWarnEl.replaceChildren(
      ...warns.map((msg) => {
        const line = document.createElement('span');
        line.textContent = `⚠ ${msg}`;
        return line;
      }),
    );
  }

  updateResultAspectGuide(rw, rh, isT2i);

  if (!el) return;
  if (isT2i) {
    el.textContent = `Source: — → ${famLabel} render: ${rw} × ${rh} px (${mp} MP, t2i · ${ar})`;
    return;
  }

  const upNote = currentSettings.upscale ? ` → upscale ${sw} × ${sh}` : '';
  el.textContent = `Source${srcLabel}: ${sw} × ${sh} px → ${famLabel} render: ${rw} × ${rh} px (${mp} MP)${upNote}`;
}

/* ---------------- Pills & Sliders Rendering ---------------- */

function renderPills() {
  const box = document.getElementById('edit-pills-container');
  const badge = document.getElementById('badge-pills-count');
  const resetBtn = document.getElementById('btn-reset-pills');
  if (!box) return;

  const visible = pillDefs.filter((p) => !p.hidden);
  const validIds = new Set(visible.map((p) => p.id));
  for (const id of Array.from(activePillIds)) {
    if (!validIds.has(id)) activePillIds.delete(id);
  }

  if (badge) {
    badge.textContent = String(activePillIds.size);
    badge.style.display = 'inline-flex';
    badge.classList.toggle('empty', activePillIds.size === 0);
  }
  if (resetBtn) {
    resetBtn.style.display = 'inline-block';
    resetBtn.classList.toggle('is-hidden', activePillIds.size === 0);
  }

  if (!visible.length) {
    if (!pillDefs.length) {
      box.innerHTML = `<div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[var(--fs-mut)]"><span>No prompt pills yet.</span><span class="flex items-center gap-3"><button type="button" data-action="edit-load-demo-pack" class="font-medium text-[var(--fs-acc)] hover:underline cursor-pointer">Load Starter Pack</button><button type="button" data-action="edit-goto-pills" class="text-[var(--fs-mid)] hover:text-[var(--fs-text-hi)] hover:underline cursor-pointer">Open Studio →</button></span></div>`;
    } else {
      box.innerHTML = `<div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[var(--fs-mut)]"><span>All prompt pills are hidden.</span><button type="button" data-action="edit-goto-pills" class="text-[var(--fs-acc)] hover:underline cursor-pointer">Manage in Studio →</button></div>`;
    }
    return;
  }

  const groups = new Map();
  for (const p of visible) {
    const cat = (p.cat || '').trim() || 'General';
    if (!groups.has(cat)) groups.set(cat, []);
    groups.get(cat).push(p);
  }

  let html = '';
  for (const [cat, list] of groups.entries()) {
    html += `<div><div class="text-[10px] text-[var(--fs-mut)] uppercase font-semibold mb-1.5 tracking-wider">${esc(cat)}</div><div class="flex flex-wrap gap-1.5">`;
    for (const p of list) {
      const on = activePillIds.has(p.id);
      const tipAttr = p.tip ? ` data-tip="${esc(p.tip)}"` : '';
      html += `<button type="button" class="chip${on ? ' active' : ''}" data-action="edit-toggle-pill" data-pill-id="${esc(p.id)}"${tipAttr}>${esc(p.label)}</button>`;
    }
    html += `</div></div>`;
  }
  box.innerHTML = html;
}

function togglePill(pillId) {
  const pill = pillDefs.find((p) => p.id === pillId);
  if (!pill) return;

  if (activePillIds.has(pillId)) {
    activePillIds.delete(pillId);
  } else {
    // Enforce mutually exclusive pill.group
    const grp = (pill.group || '').trim();
    if (grp) {
      for (const other of pillDefs) {
        if ((other.group || '').trim() === grp && other.id !== pillId) {
          activePillIds.delete(other.id);
        }
      }
    }
    activePillIds.add(pillId);
  }
  renderPills();
  syncAddonsInFinalPrompt();
  syncModelGuardrailsUI();
  scheduleSettingsSave();
}

function renderSliders() {
  const box = document.getElementById('edit-sliders-container');
  const badge = document.getElementById('badge-sliders-count');
  const resetBtn = document.getElementById('btn-reset-sliders');
  if (!box) return;

  const visible = sliderDefs.filter((s) => !s.hidden);
  const validIds = new Set(visible.map((s) => s.id));
  for (const k of Object.keys(sliderValues)) {
    if (!validIds.has(k)) delete sliderValues[k];
  }

  let activeCount = 0;
  for (const sl of visible) {
    const defVal = Number(sl.default ?? 0);
    const curVal = sliderValues[sl.id] !== undefined ? Number(sliderValues[sl.id]) : defVal;
    if (Math.abs(curVal - defVal) > 1e-6) activeCount++;
  }

  if (badge) {
    badge.textContent = String(activeCount);
    badge.style.display = 'inline-flex';
    badge.classList.toggle('empty', activeCount === 0);
  }
  if (resetBtn) {
    resetBtn.style.display = 'inline-block';
    resetBtn.classList.toggle('is-hidden', activeCount === 0);
  }

  if (!visible.length) {
    if (!sliderDefs.length) {
      box.innerHTML = `<div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[var(--fs-mut)]"><span>No modifier sliders yet.</span><span class="flex items-center gap-3"><button type="button" data-action="edit-load-demo-pack" class="font-medium text-[var(--fs-acc)] hover:underline cursor-pointer">Load Starter Pack</button><button type="button" data-action="edit-goto-sliders" class="text-[var(--fs-mid)] hover:text-[var(--fs-text-hi)] hover:underline cursor-pointer">Open Studio →</button></span></div>`;
    } else {
      box.innerHTML = `<div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[var(--fs-mut)]"><span>All modifier sliders are hidden.</span><button type="button" data-action="edit-goto-sliders" class="text-[var(--fs-acc)] hover:underline cursor-pointer">Manage in Studio →</button></div>`;
    }
    return;
  }

  box.innerHTML = visible
    .map((sl, idx) => {
      const defVal = Number(sl.default ?? 0);
      const curVal = sliderValues[sl.id] !== undefined ? Number(sliderValues[sl.id]) : defVal;
      const vals = sliderScaleVals(sl);
      const isNeutral = Math.abs(curVal - defVal) < 1e-6;
      const key = sliderKey(curVal);
      const stepHint = isNeutral ? 'neutral' : ((sl.steps || {})[key] || '').slice(0, 34);
      const valText = isNeutral ? `${key} (neutral)` : stepHint ? `${key} · ${stepHint}` : key;
      const borderCls = idx > 0 ? ' pt-1.5 border-t border-[var(--fs-line-0)]' : '';
      const tipHtml = sl.tip
        ? `<span class="fs-info-tip" tabindex="0" data-tip-title="${esc(sl.label || '')}" data-tip="${esc(sl.tip)}"><svg class="w-3.5 h-3.5 text-[var(--fs-mut)] hover:text-[var(--fs-acc)] transition-colors cursor-help" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg></span>`
        : '';

      const ticksHtml = vals
        .map((v, ti) => {
          const pct = vals.length > 1 ? (ti / (vals.length - 1)) * 100 : 0;
          const major = Math.abs(v - defVal) < 1e-6 || ti === 0 || ti === vals.length - 1;
          const k = sliderKey(v);
          const lbl = Math.abs(v - defVal) < 1e-6 ? `${k} (neutral)` : k;
          return `<div class="fs-tick${major ? ' major' : ''}" style="left:${pct.toFixed(1)}%" data-tick-val="${esc(v)}" title="${esc(lbl)}"></div>`;
        })
        .join('');

      return `
        <div class="space-y-0.5${borderCls}" data-edit-slider="${esc(sl.id)}">
          <div class="flex justify-between items-center text-xs gap-2">
            <span class="text-[var(--fs-text)] text-[11.5px] font-medium flex items-center gap-1.5 truncate">${esc(sl.label)}${tipHtml}</span>
            <span class="font-mono text-[10.5px] shrink-0 ${isNeutral ? 'text-[var(--fs-mut)]' : 'text-[var(--fs-acc)]'}" data-slider-val-lbl="${esc(sl.id)}">${esc(valText)}</span>
          </div>
          <div class="slider-box">
            <input type="range" class="edit-mod-slider" data-slider-id="${esc(sl.id)}" min="${esc(sl.min)}" max="${esc(sl.max)}" step="${esc(sl.step)}" value="${esc(curVal)}" data-default="${esc(defVal)}">
            <div class="fs-ticks fs-ticks-pos">${ticksHtml}</div>
          </div>
        </div>`;
    })
    .join('');
}

function updateModifierSliderValue(slId, rawVal) {
  const sl = sliderDefs.find((s) => s.id === slId);
  if (!sl) return;
  const v = Number(rawVal);
  const defVal = Number(sl.default ?? 0);
  if (Math.abs(v - defVal) < 1e-6) {
    delete sliderValues[slId];
  } else {
    sliderValues[slId] = v;
  }

  // Update label & badge without destroying DOM while dragging
  const lbl = document.querySelector(`[data-slider-val-lbl="${CSS.escape(slId)}"]`);
  if (lbl) {
    const isNeutral = Math.abs(v - defVal) < 1e-6;
    const key = sliderKey(v);
    const stepHint = isNeutral ? 'neutral' : ((sl.steps || {})[key] || '').slice(0, 34);
    lbl.textContent = isNeutral ? `${key} (neutral)` : stepHint ? `${key} · ${stepHint}` : key;
    lbl.className = `font-mono text-[10.5px] shrink-0 ${isNeutral ? 'text-[var(--fs-mut)]' : 'text-[var(--fs-acc)]'}`;
  }

  const visible = sliderDefs.filter((s) => !s.hidden);
  let activeCount = 0;
  for (const s of visible) {
    const dv = Number(s.default ?? 0);
    const cv = sliderValues[s.id] !== undefined ? Number(sliderValues[s.id]) : dv;
    if (Math.abs(cv - dv) > 1e-6) activeCount++;
  }
  const badge = document.getElementById('badge-sliders-count');
  const resetBtn = document.getElementById('btn-reset-sliders');
  if (badge) {
    badge.textContent = String(activeCount);
    badge.style.display = 'inline-flex';
    badge.classList.toggle('empty', activeCount === 0);
  }
  if (resetBtn) {
    resetBtn.style.display = 'inline-block';
    resetBtn.classList.toggle('is-hidden', activeCount === 0);
  }
  syncAddonsInFinalPrompt();
  syncModelGuardrailsUI();
  scheduleSettingsSave();
}

function hasActiveUcSliders() {
  for (const s of sliderDefs) {
    if (!s || s.hidden) continue;
    const uc = String(s.uc || '').trim();
    if (!uc) continue;
    const dv = Number(s.default ?? 0);
    const cv = sliderValues[s.id] !== undefined ? Number(sliderValues[s.id]) : dv;
    if (Math.abs(cv - dv) > 1e-6) return true;
  }
  return false;
}

function syncModelGuardrailsUI() {
  const box = document.getElementById('edit-guardrails-box');
  if (!box) return;
  const mObj = getActiveModelDef();
  const fam = mObj?.family || 'qwen21';
  const loraCheck = evaluateLoraCompatibility(currentSettings.lora, loraMeta, mObj);
  if (loraCheck.blocked) {
    box.innerHTML = '';
    box.classList.add('hidden');
    return;
  }
  const advisories = evaluateGenerationAdvisories({
    family: fam,
    steps: currentSettings.steps,
    cfg: currentSettings.cfg,
    width: lastPreviewRenderDims.w,
    height: lastPreviewRenderDims.h,
    lora: currentSettings.lora,
    loraStrength: currentSettings.lora_strength,
    denoise: currentSettings.denoise,
    hasImage: Boolean(getCanvasState().hasImage || refs.ref2.blob || refs.ref3.blob),
    hasActiveUcSliders: hasActiveUcSliders(),
  });
  if (!advisories.length) {
    box.innerHTML = '';
    box.classList.add('hidden');
    return;
  }
  box.innerHTML = advisories
    .map((item) => {
      const cls = item.severity === 'warn' ? 'is-warn' : 'is-info';
      let btnHtml = '';
      if (item.action?.patch) {
        const attrs = Object.entries(item.action.patch)
          .map(([k, v]) => `data-patch-${esc(k.replace(/_/g, '-'))}="${esc(String(v))}"`)
          .join(' ');
        btnHtml = `<button type="button" class="fs-guardrail-fix" data-action="edit-apply-guardrail" ${attrs}>${esc(item.action.label)}</button>`;
      }
      return `<div class="fs-guardrail-row ${cls}"><span>${esc(item.text)}</span>${btnHtml}</div>`;
    })
    .join('');
  box.classList.remove('hidden');
}

/* ---------------- Advanced Settings & Models ---------------- */

function renderLoraMenu() {
  const lMenu = document.getElementById('select-lora-menu');
  if (!lMenu) return;
  const activeFamily = getActiveModelDef()?.family || '';
  const opts = [{ value: '', label: '(No LoRA)' }, ...loraList.map((f) => ({ value: f, label: f }))];
  lMenu.innerHTML = opts
    .map((o) => {
      const sel = o.value === (currentSettings.lora || '') ? ' selected' : '';
      if (!o.value) {
        return `<div class="select-opt${sel}" data-action="edit-select-opt" data-field="lora" data-value="">${esc(o.label)}</div>`;
      }
      const meta = loraMeta[o.value] || null;
      const isTurbo = Boolean(meta?.is_turbo) || isTurboLoraName(o.value);
      let tagHtml = '';
      if (meta?.compatible === false) {
        tagHtml = `<span class="fs-model-opt-tag is-miss" title="${esc(meta.family_name || 'Unsupported')}">${esc(meta.short_label || 'Unsupported')}</span>`;
      } else if (meta?.family && meta.family !== 'unknown') {
        const lblText = isTurbo && meta.family === 'qwen21'
          ? `${meta.short_label || meta.family_name} · Turbo 8st`
          : (meta.short_label || meta.family_name);
        if (activeFamily && meta.family === activeFamily) {
          tagHtml = `<span class="fs-model-opt-tag is-match">${esc(lblText)}</span>`;
        } else if (activeFamily) {
          tagHtml = `<span class="fs-model-opt-tag is-miss" title="Targets ${esc(meta.family_name)}">${esc(meta.short_label || meta.family_name)}</span>`;
        } else {
          tagHtml = `<span class="fs-model-opt-tag">${esc(lblText)}</span>`;
        }
      } else if (isTurbo) {
        tagHtml = `<span class="fs-model-opt-tag">Turbo 8st</span>`;
      }
      return `<div class="select-opt${sel}" data-action="edit-select-opt" data-field="lora" data-value="${esc(o.value)}"><div class="fs-model-opt-row"><span class="truncate">${esc(o.label)}</span>${tagHtml}</div></div>`;
    })
    .join('');
}

function renderModelsAndLoras() {
  const mMenu = document.getElementById('select-model-menu');
  if (mMenu) {
    if (!modelDefs.length) {
      mMenu.innerHTML = `<div class="select-opt selected" data-action="edit-select-opt" data-field="model" data-value="">(No model installed)</div>`;
    } else {
      mMenu.innerHTML = modelDefs
        .map((m) => {
          const sel = m.id === currentSettings.model ? ' selected' : '';
          const suffix = m.installed === false ? ' (missing)' : '';
          const isT2i = Array.isArray(m.roles) && m.roles.length > 0 && !m.roles.includes('edit');
          let tagHtml = '';
          if (m.ready === false && m.installed !== false) {
            tagHtml = `<span class="fs-model-opt-tag is-miss">missing deps</span>`;
          } else if (isT2i) {
            tagHtml = `<span class="fs-model-opt-tag is-t2i">T2I</span>`;
          } else if (Array.isArray(m.roles) && m.roles.includes('edit')) {
            tagHtml = `<span class="fs-model-opt-tag">Edit+T2I</span>`;
          }
          return `<div class="select-opt${sel}" data-action="edit-select-opt" data-field="model" data-value="${esc(m.id)}"><div class="fs-model-opt-row"><span class="truncate">${esc(m.label + suffix)}</span>${tagHtml}</div></div>`;
        })
        .join('');
    }
  }

  // Validate saved lora against live disk list
  if (currentSettings.lora && !loraList.includes(currentSettings.lora)) {
    currentSettings.lora = '';
  }

  renderLoraMenu();

  // Render upscalers strictly from actually installed files (+ built-in Lanczos)
  const uMenu = document.getElementById('select-upscale-menu');
  if (uMenu) {
    const uOpts = [{ value: 'lanczos', label: 'Lanczos (clean scaling)' }];
    if (upscalerDefs.length > 0) {
      const upName = activeUpscalerLabel || upscalerDefs[0]?.label || 'AI Upscaler';
      uOpts.push({ value: 'ultrasharp', label: `${upName} (AI detail)` });
    } else if (currentSettings.upscale_method === 'ultrasharp') {
      currentSettings.upscale_method = 'lanczos';
    }
    uMenu.innerHTML = uOpts
      .map((o) => {
        const sel = o.value === (currentSettings.upscale_method || 'lanczos') ? ' selected' : '';
        return `<div class="select-opt${sel}" data-action="edit-select-opt" data-field="upscale_method" data-value="${esc(o.value)}">${esc(o.label)}</div>`;
      })
      .join('');
  }

  syncSettingsToDOM();
}

function syncSettingsToDOM() {
  const autoEl = document.getElementById('q-auto-enhance');
  const upsEl = document.getElementById('q-upscale');
  const cropEl = document.getElementById('q-mask-crop');
  if (autoEl) autoEl.checked = Boolean(currentSettings.auto_enhance);
  if (upsEl) upsEl.checked = Boolean(currentSettings.upscale);
  if (cropEl) cropEl.checked = Boolean(currentSettings.mask_crop);

  // Model label
  const mObj = modelDefs.find((m) => m.id === currentSettings.model) || modelDefs[0];
  const mTxt = document.getElementById('selected-model-text');
  if (mTxt) {
    if (!mObj) mTxt.textContent = 'No model installed';
    else mTxt.textContent = mObj.label.split('—')[0].trim() + (mObj.installed === false ? ' (missing)' : '');
  }

  // LoRA label & strength visibility
  const loraVal = currentSettings.lora || '';
  const lTxt = document.getElementById('selected-lora-text');
  if (lTxt) lTxt.textContent = loraVal || '(No LoRA)';
  const loraWrap = document.getElementById('lora-strength-wrap');
  if (loraWrap) {
    const wasHidden = loraWrap.classList.contains('hidden');
    loraWrap.classList.toggle('hidden', !loraVal);
    if (loraVal && wasHidden) {
      loraWrap.classList.remove('studio-anim-in');
      void loraWrap.offsetWidth;
      loraWrap.classList.add('studio-anim-in');
    }
  }
  const loraWarn = document.getElementById('lora-compat-warn');
  if (loraWarn) {
    const loraCheck = evaluateLoraCompatibility(loraVal, loraMeta, mObj);
    if (loraCheck.blocked) {
      loraWarn.textContent = loraCheck.reason;
      loraWarn.classList.add('is-blocked');
      loraWarn.classList.remove('hidden');
    } else {
      loraWarn.textContent = '';
      loraWarn.classList.remove('is-blocked');
      loraWarn.classList.add('hidden');
    }
  }

  // Resolution label
  const resVal = normalizeResolutionPreset(currentSettings.resolution);
  currentSettings.resolution = resVal;
  const rTxt = document.getElementById('selected-res-text');
  if (rTxt) rTxt.textContent = RES_LABELS[resVal] || `${resVal} px`;

  // T2I Aspect Ratio & Output Popover controls
  const arVal = normalizeAspectRatio(currentSettings.aspect_ratio);
  currentSettings.aspect_ratio = arVal;
  currentSettings.custom_width = normalizeCustomSide(currentSettings.custom_width, 1024);
  currentSettings.custom_height = normalizeCustomSide(currentSettings.custom_height, 1024);
  document.querySelectorAll('#output-pop-t2i-section [data-action="edit-aspect-ratio"]').forEach((btn) => {
    const active = btn.dataset.ratio === arVal;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
  });
  const isCustomAr = arVal === 'custom';
  document.querySelectorAll('#output-pop-mp-grid [data-field="resolution"]').forEach((btn) => {
    btn.classList.toggle('selected', (btn.dataset.value ?? '') === resVal);
    btn.disabled = isCustomAr;
    btn.title = isCustomAr ? 'Controlled by Custom W×H' : '';
  });
  const mpGridEl = document.getElementById('output-pop-mp-grid');
  if (mpGridEl) mpGridEl.style.opacity = isCustomAr ? '0.45' : '';
  const swapDisabled = !isSwappableAspect(arVal, currentSettings.custom_width, currentSettings.custom_height);
  const popSwapBtn = document.getElementById('btn-pop-swap');
  if (popSwapBtn) popSwapBtn.disabled = swapDisabled;
  const customRow = document.getElementById('t2i-custom-dims-row');
  if (customRow) customRow.classList.toggle('hidden', arVal !== 'custom');
  const cwEl = document.getElementById('input-custom-w');
  if (cwEl && document.activeElement !== cwEl) cwEl.value = String(currentSettings.custom_width);
  const chEl = document.getElementById('input-custom-h');
  if (chEl && document.activeElement !== chEl) chEl.value = String(currentSettings.custom_height);

  // Upscale method label
  let uVal = String(currentSettings.upscale_method || 'lanczos').toLowerCase();
  if (uVal === 'ultrasharp' && !upscalerDefs.length) {
    uVal = 'lanczos';
    currentSettings.upscale_method = 'lanczos';
  }
  const uTxt = document.getElementById('selected-upscale-text');
  if (uTxt) {
    uTxt.textContent = uVal === 'ultrasharp' && upscalerDefs.length ? activeUpscalerLabel || UPSCALE_LABELS.ultrasharp : 'Lanczos';
  }

  // Enhancer mode label
  const emVal = String(currentSettings.enhancer_mode || 'balanced').toLowerCase();
  const emTxt = document.getElementById('selected-enhancer-mode-text');
  if (emTxt) emTxt.textContent = ENHANCER_MODE_LABELS[emVal] || 'Balanced';

  // Mark selected options in menus
  for (const [menuId, val] of [
    ['select-model-menu', currentSettings.model],
    ['select-lora-menu', loraVal],
    ['select-res-menu', resVal],
    ['select-upscale-menu', uVal],
    ['select-enhancer-mode-menu', emVal],
  ]) {
    document.querySelectorAll(`#${menuId} .select-opt`).forEach((opt) => {
      opt.classList.toggle('selected', (opt.dataset.value ?? '') === String(val ?? ''));
    });
  }

  // Sliders (seed is synced in syncSeedRowUI via updateAccordionSummaries)
  const denEl = document.getElementById('slider-denoise');
  const denVal = document.getElementById('val-denoise');
  if (denEl) {
    denEl.value = String(currentSettings.denoise);
    updateAdvSliderFill(denEl);
  }
  if (denVal) denVal.textContent = formatNum(currentSettings.denoise, 2);

  const stEl = document.getElementById('slider-steps');
  const stVal = document.getElementById('val-steps');
  if (stEl) {
    stEl.value = String(currentSettings.steps);
    updateAdvSliderFill(stEl);
  }
  if (stVal) stVal.textContent = String(Math.round(currentSettings.steps));

  const cfgNum = Math.max(1.0, Math.min(5.0, Number(currentSettings.cfg ?? 1.0) || 1.0));
  currentSettings.cfg = cfgNum;
  const cfgEl = document.getElementById('slider-cfg');
  const cfgValEl = document.getElementById('val-cfg');
  if (cfgEl) {
    cfgEl.value = String(cfgNum);
    updateAdvSliderFill(cfgEl);
  }
  if (cfgValEl) cfgValEl.textContent = formatNum(cfgNum, 1);
  syncCfgHint(cfgNum);

  const lsEl = document.getElementById('slider-lora-s');
  const lsVal = document.getElementById('val-lora-s');
  if (lsEl) {
    lsEl.value = String(currentSettings.lora_strength);
    updateAdvSliderFill(lsEl);
  }
  if (lsVal) lsVal.textContent = formatNum(currentSettings.lora_strength, 2);

  const ftEl = document.getElementById('slider-feather');
  const ftVal = document.getElementById('val-feather');
  if (ftEl) {
    ftEl.value = String(currentSettings.feathering);
    updateAdvSliderFill(ftEl);
  }
  if (ftVal) ftVal.textContent = `${formatNum(currentSettings.feathering, 1)}%`;

  updateAccordionSummaries();
  updateResolutionPreview();
  syncModelGuardrailsUI();
  syncGenerateButtonState();
  syncLlmControlsAvailability();
  syncEnhanceButtonState();
  syncPromptLanguageWarnings();
}

/* ---------------- Ref 2 / Ref 3 Slots ---------------- */

function readImageDims(blob) {
  return new Promise((resolve) => {
    const url = URL.createObjectURL(blob);
    const im = new Image();
    im.onload = () => {
      resolve({ url, w: im.naturalWidth || 0, h: im.naturalHeight || 0 });
    };
    im.onerror = () => {
      URL.revokeObjectURL(url);
      resolve({ url: null, w: 0, h: 0 });
    };
    im.src = url;
  });
}

async function setRefBlob(slot, blob, { expectedSeq = null, persist = true } = {}) {
  if (!refs[slot]) return;
  if (blob && blob.type === 'image/svg+xml') {
    showToast('SVG vector files are not supported — please use PNG, JPEG, or WebP', 'warn', 3200);
    return;
  }
  if (expectedSeq !== null && expectedSeq !== refLoadSeq[slot]) {
    return;
  }
  const mySeq = expectedSeq !== null ? expectedSeq : ++refLoadSeq[slot];
  const preview = document.getElementById(`${slot}-preview`);
  const ph = document.getElementById(`${slot}-placeholder`);
  const clr = document.getElementById(`${slot}-clear`);

  if (!blob) {
    if (refs[slot].url) URL.revokeObjectURL(refs[slot].url);
    refs[slot] = { blob: null, url: null, w: 0, h: 0 };
    if (preview) {
      preview.removeAttribute('src');
      preview.classList.add('hidden');
    }
    if (ph) ph.classList.remove('hidden');
    if (clr) clr.classList.add('hidden');
    syncClearButtons();
    updateAccordionSummaries();
    updateResolutionPreview();
    if (persist) persistRefSlot(slot, null, mySeq);
    return;
  }

  const info = await readImageDims(blob);
  if (mySeq !== refLoadSeq[slot]) {
    if (info.url) URL.revokeObjectURL(info.url);
    return;
  }
  if (!info.url) {
    showToast(`Failed to decode image for ${slot.toUpperCase()}`, 'err', 3000);
    return;
  }
  if (refs[slot].url) {
    URL.revokeObjectURL(refs[slot].url);
  }
  refs[slot] = { blob, url: info.url, w: info.w, h: info.h };
  if (preview) {
    preview.src = info.url;
    preview.classList.remove('hidden', 'fs-anim-img');
    void preview.offsetWidth;
    preview.classList.add('fs-anim-img');
  }
  if (ph) ph.classList.add('hidden');
  if (clr) clr.classList.remove('hidden');
  syncClearButtons();
  updateAccordionSummaries();
  updateResolutionPreview();
  if (persist) persistRefSlot(slot, blob, mySeq);
}

async function setRefFromUrl(slot, url) {
  const mySeq = ++refLoadSeq[slot];
  if (!url) {
    await setRefBlob(slot, null, { expectedSeq: mySeq });
    return true;
  }
  try {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    if (mySeq !== refLoadSeq[slot]) return false;
    await setRefBlob(slot, blob, { expectedSeq: mySeq });
    return true;
  } catch (err) {
    if (mySeq !== refLoadSeq[slot]) return false;
    console.warn(`[edit load ${slot}]`, err);
    await setRefBlob(slot, null, { expectedSeq: mySeq });
    return false;
  }
}

async function pasteToRefSlot(slot) {
  if (!navigator.clipboard?.read) {
    showToast('Clipboard image read is not supported in this browser — drag & drop instead', 'warn', 3000);
    return;
  }
  try {
    const items = await navigator.clipboard.read();
    for (const item of items) {
      const imgType = item.types.find((t) => t.startsWith('image/'));
      if (imgType) {
        const blob = await item.getType(imgType);
        await setRefBlob(slot, blob);
        showToast(`Pasted image into ${slot.toUpperCase()}`, 'ok', 2000);
        return;
      }
    }
    showToast('No image found in clipboard', 'info', 2200);
  } catch (err) {
    showToast(`Clipboard paste failed: ${err.message}`, 'warn', 2800);
  }
}

/* ---------------- Status Matrix & Result Preview ---------------- */

function renderStatusRow(status, text, badgeText) {
  const dot = document.getElementById('gen-status-dot');
  const txtEl = document.getElementById('gen-status-text');
  const bdgEl = document.getElementById('gen-status-badge');
  if (!dot || !txtEl || !bdgEl) return;

  setState({ editStatus: status });

  const styles = {
    idle: {
      dot: 'w-2 h-2 rounded-full fs-dot-idle flex-none',
      txt: 'text-[11.5px] font-medium text-[var(--fs-mut)] truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md border font-mono font-medium shrink-0 fs-status-idle',
    },
    enhancing: {
      dot: 'w-2 h-2 rounded-full fs-dot-amber animate-pulse flex-none',
      txt: 'text-[11.5px] font-medium text-amber-300 truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md border font-mono font-medium shrink-0 fs-status-enhancing',
    },
    warming: {
      dot: 'w-2 h-2 rounded-full fs-dot-amber animate-pulse flex-none',
      txt: 'text-[11.5px] font-medium text-amber-300 truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md border font-mono font-medium shrink-0 fs-status-enhancing',
    },
    queued: {
      dot: 'w-2 h-2 rounded-full fs-dot-sky animate-pulse flex-none',
      txt: 'text-[11.5px] font-medium text-[var(--fs-text-hi)] truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md border font-mono font-medium shrink-0 fs-status-queued',
    },
    running: {
      dot: 'w-2 h-2 rounded-full fs-dot-amber animate-pulse flex-none',
      txt: 'text-[11.5px] font-medium text-[var(--fs-text-hi)] truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md border font-mono font-medium shrink-0 fs-status-running',
    },
    done: {
      dot: 'w-2 h-2 rounded-full fs-dot-acc flex-none',
      txt: 'text-[11.5px] font-medium text-[var(--fs-text-hi)] truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md border font-mono font-medium shrink-0 fs-status-done',
    },
    error: {
      dot: 'w-2 h-2 rounded-full fs-dot-rose flex-none',
      txt: 'text-[11.5px] font-medium text-rose-300 truncate',
      bdg: 'text-[10px] px-2 py-0.5 rounded-md border font-mono font-medium shrink-0 fs-status-error',
    },
  };

  const st = styles[status] || styles.idle;
  dot.className = st.dot;
  txtEl.className = st.txt;
  txtEl.textContent = text;
  bdgEl.className = st.bdg;
  bdgEl.textContent = badgeText || '';
  bdgEl.style.display = badgeText ? '' : 'none';

  // Centralize progress/timer lifecycle so no handler can leave stale bars or tickers
  if (status === 'enhancing') {
    stopGenTimer();
    const row = document.getElementById('gen-status-row');
    const el = document.getElementById('gen-elapsed');
    if (el) el.classList.remove('is-on');
    if (row) {
      row.classList.remove('is-progressing');
      row.classList.add('is-indeterminate');
    }
  } else if (status !== 'running' && status !== 'warming') {
    stopGenTimer();
    hideGenProgress();
  }
  renderHeaderBusyDots();
}

function renderResultPreview() {
  const img = document.getElementById('result-img');
  const empty = document.getElementById('result-empty');
  const savedBadge = document.getElementById('result-saved-badge');
  const btnToCanvas = document.getElementById('btn-result-to-canvas');
  const btnCmp = document.getElementById('btn-result-compare');
  const btnCopyImg = document.getElementById('btn-result-copy-img');
  const btnReveal = document.getElementById('btn-result-reveal');
  const btnClear = document.getElementById('btn-result-clear');

  if (!lastResult || !lastResult.outUrl) {
    if (img) {
      img.removeAttribute('src');
      img.classList.add('hidden');
    }
    if (empty) empty.classList.remove('hidden');
    if (savedBadge) savedBadge.classList.add('hidden');
    syncResultToCanvasBtn();
    if (btnCmp) btnCmp.disabled = true;
    if (btnCopyImg) btnCopyImg.disabled = true;
    if (btnReveal) btnReveal.disabled = true;
    if (btnClear) btnClear.disabled = true;
    syncSeedRowUI();
    syncWorkspaceClearBtn();
    return;
  }

  if (img) {
    const sep = lastResult.outUrl.includes('?') ? '&' : '?';
    img.src = `${lastResult.outUrl}${sep}t=${Date.now()}`;
    img.classList.remove('hidden', 'fs-anim-img');
    void img.offsetWidth;
    img.classList.add('fs-anim-img');
  }
  if (empty) empty.classList.add('hidden');
  if (savedBadge) savedBadge.classList.toggle('hidden', !lastResult.genId);
  syncResultToCanvasBtn();
  if (btnCmp) btnCmp.disabled = !(lastResult.refUrl || lastResult.rawUrl);
  if (btnCopyImg) btnCopyImg.disabled = false;
  if (btnReveal) btnReveal.disabled = !lastResult.genId;
  if (btnClear) btnClear.disabled = false;
  syncSeedRowUI();
  syncWorkspaceClearBtn();
}

function clearResultPreview({ showFeedback = true } = {}) {
  lastResult = null;
  lastUsedPrompt = '';
  persistLastResult();
  renderResultPreview();
  renderLastPromptBox();
  if (!enhancing && !state.queue?.running) {
    renderStatusRow('idle', 'Idle — ready to generate', '');
  }
  if (showFeedback) {
    showToast('Result preview cleared (still saved in Library)', 'info', 2000);
  }
}

async function clearWorkspace() {
  const btn = document.getElementById('btn-clear-workspace');
  if (btn?.disabled) return;
  const ok = await showConfirmModal({
    title: 'Clear workspace?',
    message:
      'Clears the canvas image, mask, Ref 2 / Ref 3, prompts, and result preview. All settings, pills, sliders, and Library stay untouched.',
    confirmLabel: 'Clear Workspace',
    cancelLabel: 'Cancel',
    kicker: 'Reset Workspace',
    danger: true,
  });
  if (!ok) return;

  if (enhancing) cancelEnhance();
  editorLoadSeq += 1;
  userCanvasExpanded = false;

  clearCanvasAll({ persist: true });
  await Promise.all([setRefBlob('ref2', null), setRefBlob('ref3', null)]);

  const pIn = document.getElementById('prompt-input');
  const fIn = document.getElementById('final-prompt');
  if (pIn) pIn.value = '';
  if (fIn) fIn.value = '';
  finalComposition = null;
  finalPromptVerbatim = false;
  setEnhanceObserved('');
  finalPromptManuallyEdited = false;
  promptUserTouched = true;
  clearTimeout(promptPersistTimer);
  promptPersistTimer = null;
  promptPersistDirty = false;
  promptPersistSeq++;
  sessionIdbDelete(IDB_EDIT_PROMPTS_KEY).catch(() => {});

  batchCount = 1;
  syncGenerateButtonState();
  clearResultPreview({ showFeedback: false });

  syncClearButtons();
  updateAccordionSummaries();
  updateResolutionPreview();
  showToast('Workspace cleared — settings kept', 'ok', 2200);
}

let genTimerInterval = null;

function stopGenTimer() {
  if (genTimerInterval) {
    clearInterval(genTimerInterval);
    genTimerInterval = null;
  }
}

function updateGenElapsed(startedAt) {
  const el = document.getElementById('gen-elapsed');
  if (!el) return;
  if (startedAt) {
    el.textContent = formatDuration(Math.max(0, Date.now() / 1000 - startedAt));
    el.classList.add('is-on');
  } else {
    el.classList.remove('is-on');
  }
}

function ensureGenTimer() {
  if (genTimerInterval) return;
  genTimerInterval = setInterval(() => {
    const cur = state.queue?.current_job;
    if (!state.queue?.running || !cur?.started_at) {
      stopGenTimer();
      return;
    }
    if (!enhancing) updateGenElapsed(cur.started_at);
  }, 1000);
}

function renderGenProgress(pct, startedAt) {
  updateGenElapsed(startedAt);
  const row = document.getElementById('gen-status-row');
  if (!row) return;
  const clamped = Math.max(0, Math.min(100, pct));
  row.style.setProperty('--gen-p', `${clamped}%`);
  if (clamped > 0) {
    row.classList.add('is-progressing');
    row.classList.remove('is-indeterminate');
  } else {
    row.classList.remove('is-progressing');
    row.classList.add('is-indeterminate');
  }
}

function hideGenProgress() {
  const el = document.getElementById('gen-elapsed');
  const row = document.getElementById('gen-status-row');
  if (el) el.classList.remove('is-on');
  if (row) {
    row.classList.remove('is-progressing', 'is-indeterminate');
    row.style.setProperty('--gen-p', '0%');
  }
}

function isAmberQueuePhase(q, phase, pct) {
  if (q.finishing_current) return true;
  if (/^(Preparing|Enhancing|Uploading|Submitting|Queued|Waiting|Resuming|Loading|Stopping)/i.test(phase)) return true;
  // Sampling / Encoding at 0% (model initializing before step 1)
  if (pct <= 0 && !/^(Decoding|Upscaling)/i.test(phase)) return true;
  return false;
}

function syncCfgHint(cfgVal) {
  const hint = document.getElementById('cfg-hint');
  if (!hint) return;
  const fam = getActiveModelDef()?.family || 'qwen21';
  const isDistilled = fam === 'flux2_klein' || fam === 'z_image_turbo';
  const isHigh = Number(cfgVal) > 1.0 + 1e-6;
  if (isDistilled) {
    hint.textContent = isHigh
      ? 'Keep 1.0 · >1.0 may distort distilled models'
      : 'Distilled · recommended 1.0';
  } else {
    hint.textContent = isHigh ? 'Negative (UC) active · ~2× slower' : 'Fast native · Negative (UC) off';
  }
  hint.className = isHigh
    ? 'text-[10px] font-mono text-amber-300'
    : 'text-[10px] font-mono text-[var(--fs-mut)]';
}

function renderLastPromptBox() {
  const box = document.getElementById('last-prompt-box');
  const txtEl = document.getElementById('last-prompt-text');
  const copyBtn = document.getElementById('copy-last-prompt-btn');
  const useBtn = document.getElementById('use-last-prompt-btn');
  const hasPrompt = Boolean(lastUsedPrompt && lastUsedPrompt.trim());
  if (box) box.style.display = hasPrompt ? '' : 'none';
  if (txtEl) txtEl.textContent = hasPrompt ? lastUsedPrompt : '';
  if (copyBtn) copyBtn.disabled = !hasPrompt;
  if (useBtn) useBtn.disabled = !hasPrompt;
  syncWorkspaceClearBtn();
}

function syncLivePreviewVisuals(pctOverride = null) {
  const stage = document.getElementById('result-live-stage');
  const badgeText = document.getElementById('result-live-badge-text');
  const pct = Math.max(0, Math.min(100, Math.round(pctOverride ?? state.queue?.progress_pct ?? 0)));
  if (stage) {
    const blurPx = Math.max(5.5, 13.5 - (pct / 100) * 8).toFixed(1);
    const scale = (1.06 - (pct / 100) * 0.035).toFixed(3);
    stage.style.setProperty('--fs-live-blur', `${blurPx}px`);
    stage.style.setProperty('--fs-live-scale', scale);
  }
  if (badgeText) {
    badgeText.textContent = pct > 0 ? `Live Preview · ${pct}%` : 'Live Preview';
  }
}

function clearLivePreview() {
  livePreviewGen += 1;
  livePreviewSeq = 0;
  pendingLivePreviewSeq = 0;
  livePreviewLoading = false;
  const stage = document.getElementById('result-live-stage');
  const liveImg = document.getElementById('result-live-img');
  const badge = document.getElementById('result-live-badge');
  const badgeText = document.getElementById('result-live-badge-text');
  const empty = document.getElementById('result-empty');
  if (stage) {
    stage.classList.add('hidden');
    stage.style.removeProperty('--fs-live-blur');
    stage.style.removeProperty('--fs-live-scale');
  }
  if (liveImg) {
    liveImg.removeAttribute('src');
  }
  if (badge) badge.classList.add('hidden');
  if (badgeText) badgeText.textContent = 'Live Preview';
  if (empty) empty.classList.toggle('hidden', Boolean(lastResult && lastResult.outUrl));
}

function loadLivePreviewFrame(seq) {
  const myGen = livePreviewGen;
  livePreviewLoading = true;
  const loader = new Image();
  loader.onload = () => {
    if (myGen !== livePreviewGen) return;
    livePreviewLoading = false;
    if (!state.queue?.running) {
      clearLivePreview();
      return;
    }
    if (seq >= livePreviewSeq) {
      livePreviewSeq = seq;
      const stage = document.getElementById('result-live-stage');
      const liveImg = document.getElementById('result-live-img');
      const badge = document.getElementById('result-live-badge');
      const empty = document.getElementById('result-empty');
      if (liveImg) {
        liveImg.src = loader.src;
      }
      if (stage) stage.classList.remove('hidden');
      if (badge) badge.classList.remove('hidden');
      if (empty) empty.classList.add('hidden');
      syncLivePreviewVisuals();
    }
    if (pendingLivePreviewSeq > livePreviewSeq) {
      const nextSeq = pendingLivePreviewSeq;
      pendingLivePreviewSeq = 0;
      loadLivePreviewFrame(nextSeq);
    }
  };
  loader.onerror = () => {
    if (myGen !== livePreviewGen) return;
    livePreviewLoading = false;
    if (pendingLivePreviewSeq > seq && state.queue?.running) {
      const nextSeq = pendingLivePreviewSeq;
      pendingLivePreviewSeq = 0;
      loadLivePreviewFrame(nextSeq);
    }
  };
  loader.src = `/api/queue/preview?seq=${encodeURIComponent(seq)}`;
}

export function onEditJobPreview(ev) {
  const seq = Number(ev?.seq || 0);
  if (!seq || !state.queue?.running) return;
  if (seq <= livePreviewSeq) return;
  if (livePreviewLoading) {
    if (seq > pendingLivePreviewSeq) pendingLivePreviewSeq = seq;
    return;
  }
  loadLivePreviewFrame(seq);
}

export function onEditQueueState(q) {
  syncGenerateButtonState(q);
  if (enhancing || enhancePreparing) return;
  if (!q) return;

  if (q.running && q.current_job) {
    if (q.current_job.job_id && q.current_job.job_id !== pendingActiveJobId) {
      pendingActiveJobId = q.current_job.job_id;
      pendingActiveJobStartedAt = q.current_job.started_at
        ? Number(q.current_job.started_at) * 1000
        : Date.now();
    }
    if (q.current_job.prompt && q.current_job.prompt !== lastUsedPrompt) {
      lastUsedPrompt = q.current_job.prompt;
      renderLastPromptBox();
    }
    const pct = Math.round(q.progress_pct || 0);
    const phase = q.phase || 'Generating';
    const amber = isAmberQueuePhase(q, phase, pct);
    const badge = pct > 0 ? `${pct}%` : '';
    renderStatusRow(amber ? 'warming' : 'running', q.finishing_current ? `Paused · finishing current (${phase})` : phase, badge);
    renderGenProgress(pct, q.current_job.started_at);
    syncLivePreviewVisuals(pct);
    ensureGenTimer();
  } else {
    clearLivePreview();
    stopGenTimer();
    hideGenProgress();
    if (q.items && q.items.length > 0) {
      if (q.paused) {
        renderStatusRow('warming', `Queue paused · ${q.items.length} waiting`, 'paused');
      } else {
        renderStatusRow('queued', `Queued · ${q.items.length} waiting`, 'queued');
      }
    } else if (state.editStatus === 'running' || state.editStatus === 'queued' || state.editStatus === 'warming') {
      if (lastResult) {
        renderStatusRow('done', `Ready · ${lastResult.elapsedS}s`, '');
      } else {
        renderStatusRow('idle', 'Idle — ready to generate', '');
      }
    }
  }
}

export function onEditJobDone(ev) {
  syncPromptHint();
  if (!ev || !ev.out_url) return;
  clearLivePreview();
  pendingActiveJobId = null;
  pendingActiveJobStartedAt = null;
  lastResult = {
    genId: ev.gen_id,
    outUrl: ev.out_url,
    rawUrl: ev.raw_url || null,
    refUrl: ev.ref_url || null,
    seed: ev.seed,
    elapsedS: ev.elapsed_s ?? 0,
  };
  if (ev.prompt) {
    lastUsedPrompt = ev.prompt;
    renderLastPromptBox();
  }
  persistLastResult();
  renderResultPreview();
  syncGenerateButtonState();
  if (!state.queue?.running) {
    renderStatusRow('done', `Ready · ${lastResult.elapsedS}s`, '');
  }
  showToast(`Generation done (${lastResult.elapsedS}s · seed ${ev.seed})`, 'ok', 2800);
}

export function onEditJobError(ev) {
  if (!ev) return;
  clearLivePreview();
  pendingActiveJobId = null;
  pendingActiveJobStartedAt = null;
  syncGenerateButtonState();
  if (ev.interrupted) {
    renderStatusRow('idle', 'Generation stopped', 'stopped');
    showToast('Generation stopped', 'warn', 2400);
  } else {
    renderStatusRow('error', ev.message || 'Generation failed', 'error');
    showToast(`Generation failed: ${ev.message || 'Unknown error'}`, 'err', 4500);
  }
}

export async function onEditSseReconnected() {
  const expectedJobId = pendingActiveJobId;
  try {
    const q = await apiFetch('/api/queue');
    if (expectedJobId && q?.running && q?.current_job?.job_id === expectedJobId) {
      return;
    }
    if (expectedJobId && Array.isArray(q?.items) && q.items.some((it) => it?.job_id === expectedJobId)) {
      return;
    }
    if (!expectedJobId) {
      if (q?.last_error?.error && q?.last_error?.job_id) {
        onEditJobError(q.last_error);
      }
      return;
    }
    if (q?.last_done?.job_id === expectedJobId && q?.last_done?.gen_id) {
      const detail = await apiFetch(`/api/library/${encodeURIComponent(q.last_done.gen_id)}`);
      const outUrl = detail?.urls?.out || detail?.out_url;
      if (detail && outUrl) {
        onEditJobDone({
          gen_id: detail.id,
          out_url: outUrl,
          raw_url: detail?.urls?.raw || detail?.raw_url || null,
          ref_url: detail?.urls?.ref || detail?.ref_url || null,
          seed: detail.params?.seed,
          elapsed_s: detail.params?.generation_time_s ?? 0,
          prompt: detail.prompt || '',
        });
        return;
      }
      if (q.last_done.out_url) {
        onEditJobDone(q.last_done);
        return;
      }
    }
    if (q?.last_error?.job_id === expectedJobId) {
      onEditJobError(q.last_error);
      return;
    }
    if (q?.last_done?.gen_id && pendingActiveJobStartedAt && Number(q.last_done.finished_at || 0) * 1000 >= pendingActiveJobStartedAt - 1000) {
      const detail = await apiFetch(`/api/library/${encodeURIComponent(q.last_done.gen_id)}`);
      const outUrl = detail?.urls?.out || detail?.out_url;
      if (detail && outUrl) {
        onEditJobDone({
          gen_id: detail.id,
          out_url: outUrl,
          raw_url: detail?.urls?.raw || detail?.raw_url || null,
          ref_url: detail?.urls?.ref || detail?.ref_url || null,
          seed: detail.params?.seed,
          elapsed_s: detail.params?.generation_time_s ?? 0,
          prompt: detail.prompt || '',
        });
        return;
      }
    }
    const lib = await apiFetch('/api/library?limit=5');
    const matched = Array.isArray(lib?.items)
      ? lib.items.find((it) => it?.queue_job_id === expectedJobId)
      : null;
    if (matched?.id) {
      const detail = await apiFetch(`/api/library/${encodeURIComponent(matched.id)}`);
      const outUrl = detail?.urls?.out || detail?.out_url;
      if (detail && outUrl) {
        onEditJobDone({
          gen_id: detail.id,
          out_url: outUrl,
          raw_url: detail?.urls?.raw || detail?.raw_url || null,
          ref_url: detail?.urls?.ref || detail?.ref_url || null,
          seed: detail.params?.seed,
          elapsed_s: detail.params?.generation_time_s ?? 0,
          prompt: detail.prompt || '',
        });
        return;
      }
    }
    pendingActiveJobId = null;
    pendingActiveJobStartedAt = null;
  } catch (err) {
    console.warn('[edit sse resync]', err);
  }
}

/* ---------------- Enhance & Generate Actions ---------------- */

async function captureEditorBlobs({ commitSam = true } = {}) {
  const ref2Blob = refs.ref2.blob || null;
  const ref3Blob = refs.ref3.blob || null;
  const { image, mask } = await exportCanvasBlobs({ commitSam });
  return { image, mask, ref2: ref2Blob, ref3: ref3Blob };
}

function buildFormDataFromBlobs(paramsObj, blobs) {
  const fd = new FormData();
  fd.append('params', JSON.stringify(paramsObj));
  if (blobs?.image) fd.append('image', blobs.image, 'image.png');
  if (blobs?.mask) fd.append('mask', blobs.mask, 'mask.png');
  if (blobs?.ref2) fd.append('ref2', blobs.ref2, 'ref2.png');
  if (blobs?.ref3) fd.append('ref3', blobs.ref3, 'ref3.png');
  return fd;
}

async function buildFormData(paramsObj, { commitSam = true } = {}) {
  const blobs = await captureEditorBlobs({ commitSam });
  return buildFormDataFromBlobs(paramsObj, blobs);
}

function restoreIdleOrLastStatus() {
  if (state.queue?.running) {
    onEditQueueState(state.queue);
  } else if (lastResult) {
    renderStatusRow('done', `Ready · ${lastResult.elapsedS}s`, '');
  } else {
    renderStatusRow('idle', getComfyReadinessMessage() || 'Idle — ready to generate', '');
  }
}

export function syncObservedOverflow() {
  const row = document.getElementById('enhance-observed-row');
  const txt = document.getElementById('enhance-observed-text');
  if (!row || !txt || row.classList.contains('hidden') || row.classList.contains('is-expanded')) return;
  const clipped = txt.scrollWidth > txt.clientWidth + 1;
  row.classList.toggle('is-expandable', clipped);
  row.tabIndex = clipped ? 0 : -1;
  row.title = clipped ? 'Click to show full scene description' : '';
}

function toggleEnhanceObserved() {
  const row = document.getElementById('enhance-observed-row');
  const more = document.getElementById('enhance-observed-more');
  if (!row || (!row.classList.contains('is-expandable') && !row.classList.contains('is-expanded'))) return;
  const expanded = row.classList.toggle('is-expanded');
  row.setAttribute('aria-expanded', expanded ? 'true' : 'false');
  if (more) more.textContent = expanded ? 'less' : '...';
  row.title = expanded ? 'Click to collapse' : 'Click to show full scene description';
  if (!expanded) {
    requestAnimationFrame(syncObservedOverflow);
  }
}

function setEnhanceObserved(text) {
  const row = document.getElementById('enhance-observed-row');
  const txt = document.getElementById('enhance-observed-text');
  const more = document.getElementById('enhance-observed-more');
  if (!row || !txt) return;
  const clean = String(text || '').trim();
  row.classList.remove('is-expanded', 'is-expandable');
  row.setAttribute('aria-expanded', 'false');
  row.tabIndex = -1;
  row.title = '';
  if (more) more.textContent = '...';
  if (!clean) {
    txt.textContent = '';
    row.classList.add('hidden');
    return;
  }
  txt.textContent = clean;
  row.classList.remove('hidden');
  requestAnimationFrame(syncObservedOverflow);
}

function applyEnhancedPromptResponse(res) {
  const fIn = document.getElementById('final-prompt');
  if (fIn && res?.final_prompt !== undefined) {
    renderFinalPrompt(fIn, res.base_prompt ?? res.final_prompt);
    finalPromptManuallyEdited = false;
    promptUserTouched = true;
    syncClearButtons();
    schedulePromptPersist();
  }
  setEnhanceObserved(res?.observed || '');
  showToast('Prompt enhanced', 'ok', 2200);
  if (state.queue?.running) {
    enhancing = false;
    onEditQueueState(state.queue);
  } else if (lastResult) {
    renderStatusRow('done', `Ready · ${lastResult.elapsedS}s`, '');
  } else {
    renderStatusRow('idle', 'Prompt enhanced — ready to generate', '');
  }
}

function cancelEnhance() {
  enhanceCancelled = true;
  if (enhanceAbortController) {
    enhanceAbortController.abort();
  }
}

export async function triggerEnhance() {
  if (enhancing) {
    cancelEnhance();
    return;
  }
  if (enhancePreparing) return;
  const promptText = document.getElementById('prompt-input')?.value || '';
  const finalRaw = document.getElementById('final-prompt')?.value || '';
  const effectiveFinal = getEffectiveEnhanceFinal(promptText, finalRaw);
  if (!promptText.trim() && !effectiveFinal) {
    syncEnhanceButtonState();
    return;
  }
  if (activeModelSupportsEdit() && getCanvasState().maskTooSmall) {
    showToast('Mask is too small (<100 px) — paint a larger area or clear the mask before enhancing.', 'err', 3800);
    return;
  }

  enhancePreparing = true;
  const enhBtn = document.getElementById('btn-enhance');
  if (enhBtn) enhBtn.disabled = true;
  const snapshotParams = {
    prompt: promptText,
    final_prompt: effectiveFinal,
    model: currentSettings.model || '',
    enhancer_mode: currentSettings.enhancer_mode || 'balanced',
    pills: Array.from(activePillIds),
    sliders: { ...sliderValues },
  };
  let capturedBlobs = null;
  let llmCheck;
  try {
    capturedBlobs = activeModelSupportsEdit()
      ? await captureEditorBlobs({ commitSam: false })
      : { image: null, mask: null, ref2: null, ref3: null };
    const q = state.queue;
    const comfyGenerating = Boolean(
      q?.running && q?.current_job && q.phase !== 'Enhancing prompt'
    );
    const vramTotal = Number(state.system?.vram_total_gb);
    const vramUsed = Number(state.system?.vram_used_gb);
    const hasTotal = Number.isFinite(vramTotal) && vramTotal > 0;
    const hasUsed = Number.isFinite(vramUsed) && vramUsed >= 0;
    const vramPct = hasTotal && hasUsed ? (vramUsed / vramTotal) * 100 : null;
    const lowOrBusyVram = (hasTotal && vramTotal <= 8.5) || (vramPct !== null && vramPct >= 80);
    if (comfyGenerating && lowOrBusyVram) {
      const vramNote = hasTotal && hasUsed
        ? ` Current VRAM usage: ${vramUsed.toFixed(1)} / ${vramTotal.toFixed(1)} GB (${Math.round(vramPct)}%).`
        : '';
      const proceed = await showConfirmModal({
        title: 'ComfyUI is currently rendering',
        message: `Running the LLM prompt enhancer while ComfyUI is generating on ≤8 GB VRAM or under high VRAM load may slow down rendering or cause CUDA Out of Memory.${vramNote}`,
        confirmLabel: 'Enhance Anyway',
        cancelLabel: 'Wait',
        kicker: 'VRAM Warning',
        danger: false,
      });
      if (!proceed) {
        syncEnhanceButtonState();
        return;
      }
    }
    llmCheck = await ensureLlmSidecarOrPrompt({
      actionLabel: 'enhance the prompt',
      confirmLabel: 'Start Sidecar',
      onStarting: () => renderStatusRow('enhancing', 'Starting LLM Sidecar…', ''),
    });
  } finally {
    enhancePreparing = false;
    if (!enhancing) syncEnhanceButtonState();
  }
  if (!llmCheck?.ready) {
    syncEnhanceButtonState();
    if (!llmCheck?.cancelled) {
      renderStatusRow('error', llmCheck?.error || 'LLM Sidecar is offline', 'error');
    } else {
      restoreIdleOrLastStatus();
    }
    return;
  }

  enhanceCancelled = false;
  enhancing = true;
  enhanceAbortController = new AbortController();

  const fWrap = document.getElementById('final-prompt-wrap');
  syncEnhanceButtonState();
  if (fWrap) fWrap.classList.add('is-enhancing');
  renderStatusRow('enhancing', `Enhancing prompt with ${getLlmDisplayName()}…`, '');

  try {
    const fd = buildFormDataFromBlobs(snapshotParams, capturedBlobs);
    try {
      const res = await apiFetch('/api/enhance', {
        method: 'POST',
        body: fd,
        signal: enhanceAbortController.signal,
      });
      applyEnhancedPromptResponse(res);
    } catch (err) {
      if (enhanceCancelled || err?.name === 'AbortError' || enhanceAbortController?.signal?.aborted) {
        throw err;
      }
      if (err.status === 503 && err.data?.code === 'llm_offline') {
        setState({ system: { ...state.system, llm_online: false } });
        renderHeaderBusyDots();
        const retryCheck = await ensureLlmSidecarOrPrompt({
          actionLabel: 'enhance the prompt',
          confirmLabel: 'Start Sidecar',
          onStarting: () => renderStatusRow('enhancing', 'Starting LLM Sidecar…', ''),
          forcePrompt: true,
        });
        if (enhanceCancelled || enhanceAbortController?.signal?.aborted) {
          throw Object.assign(new Error('Aborted'), { name: 'AbortError' });
        }
        if (retryCheck.ready) {
          enhanceAbortController = new AbortController();
          renderStatusRow('enhancing', `Enhancing prompt with ${getLlmDisplayName()}…`, '');
          const retryFd = buildFormDataFromBlobs(snapshotParams, capturedBlobs);
          const res = await apiFetch('/api/enhance', {
            method: 'POST',
            body: retryFd,
            signal: enhanceAbortController.signal,
          });
          applyEnhancedPromptResponse(res);
        } else if (retryCheck.cancelled) {
          restoreIdleOrLastStatus();
        } else {
          renderStatusRow('error', `Enhance failed: ${retryCheck.error || err.message}`, 'error');
        }
        return;
      }
      throw err;
    }
  } catch (err) {
    if (enhanceCancelled || err?.name === 'AbortError' || enhanceAbortController?.signal?.aborted) {
      restoreIdleOrLastStatus();
      showToast('Enhance cancelled', 'info', 2000);
      return;
    }
    renderStatusRow('error', `Enhance failed: ${err.message}`, 'error');
    showToast(`Enhance failed: ${err.message}`, 'err', 4000);
  } finally {
    enhanceAbortController = null;
    enhancing = false;
    enhanceCancelled = false;
    if (fWrap) fWrap.classList.remove('is-enhancing');
    syncEnhanceButtonState();
  }
}

function commitCustomDimInputs({ save = false } = {}) {
  if (normalizeAspectRatio(currentSettings.aspect_ratio) !== 'custom') return;
  let changed = false;
  for (const [elId, key] of [
    ['input-custom-w', 'custom_width'],
    ['input-custom-h', 'custom_height'],
  ]) {
    const inp = document.getElementById(elId);
    if (!inp) continue;
    const snapped = normalizeCustomSide(inp.value, currentSettings[key]);
    if (snapped !== currentSettings[key]) changed = true;
    currentSettings[key] = snapped;
    inp.value = String(snapped);
  }
  updateResolutionPreview();
  if (save && changed) scheduleSettingsSave();
}

export async function triggerGenerate() {
  if (submitting || generatePreparing) return;
  if (enhancing) {
    showToast('Wait for Enhance Prompt to finish before generating', 'info', 2200);
    return;
  }
  if (isComfyBlocked() || state.setupLabel) return generationSetup();
  const activeDefCheck = getActiveModelDef();
  if (activeDefCheck && activeDefCheck.ready === false) {
    showToast(`Model "${activeDefCheck.label || activeDefCheck.id}" is missing required components — check Settings → Models`, 'warn', 3600);
    return;
  }
  const loraCheck = evaluateLoraCompatibility(currentSettings.lora, loraMeta, activeDefCheck);
  if (loraCheck.blocked) {
    showToast(loraCheck.reason, 'err', 3800);
    return;
  }
  commitCustomDimInputs({ save: true });

  const promptText = document.getElementById('prompt-input')?.value || '';
  const finalText = document.getElementById('final-prompt')?.value || '';
  const effectiveAutoEnhance = Boolean(currentSettings.auto_enhance && !isLlmBlocked());
  const willAutoEnhance = Boolean(effectiveAutoEnhance && promptText.trim() && !finalText.trim());
  const seedRaw = (document.getElementById('input-seed')?.value ?? '').trim();
  const parsedSeed = seedRaw === '' ? -1 : Number(seedRaw);
  const seedNum = Number.isFinite(parsedSeed) && parsedSeed >= 0 && parsedSeed <= Number.MAX_SAFE_INTEGER ? Math.trunc(parsedSeed) : -1;
  if (seedRaw !== '' && Number.isFinite(parsedSeed) && parsedSeed >= 0 && parsedSeed <= Number.MAX_SAFE_INTEGER && seedNum !== currentSettings.seed) {
    currentSettings.seed = seedNum;
    updateAccordionSummaries();
    scheduleSettingsSave();
  }
  const isT2iOnly = !activeModelSupportsEdit();
  if (!isT2iOnly && getCanvasState().maskTooSmall) {
    showToast('Mask is too small (<100 px) — paint a larger area or clear the mask before generating.', 'err', 3800);
    return;
  }
  const snapshotParams = {
    prompt: promptText,
    final_prompt: finalText,
    base_prompt: promptBase(finalText, finalComposition),
    preserve_final: Boolean(finalPromptVerbatim && finalText.trim()),
    auto_enhance: effectiveAutoEnhance,
    enhancer_mode: currentSettings.enhancer_mode || 'balanced',
    mask_crop: isT2iOnly ? false : Boolean(currentSettings.mask_crop),
    upscale: isT2iOnly ? false : Boolean(currentSettings.upscale),
    upscale_method: currentSettings.upscale_method || 'lanczos',
    pills: Array.from(activePillIds),
    sliders: { ...sliderValues },
    model: currentSettings.model || 'uc_int8',
    lora: currentSettings.lora || null,
    lora_strength: Number(currentSettings.lora_strength ?? 0.7),
    resolution: normalizeResolutionPreset(currentSettings.resolution),
    aspect_ratio: normalizeAspectRatio(currentSettings.aspect_ratio),
    custom_width: normalizeCustomSide(currentSettings.custom_width, 1024),
    custom_height: normalizeCustomSide(currentSettings.custom_height, 1024),
    seed: seedNum,
    steps: Math.round(Number(currentSettings.steps ?? 25)),
    cfg: Number(currentSettings.cfg ?? 1.0),
    denoise: isT2iOnly ? 1.0 : Number(currentSettings.denoise ?? 1.0),
    feathering: Number(currentSettings.feathering ?? 2.0),
    source_gen_id: isT2iOnly ? null : getCanvasState().sourceGenId,
    batch_count: batchCount,
  };
  const btn = document.getElementById('btn-generate');
  generatePreparing = true;
  if (btn) btn.disabled = true;
  let capturedBlobs = null;
  try {
    capturedBlobs = isT2iOnly
      ? { image: null, mask: null, ref2: null, ref3: null }
      : await captureEditorBlobs({ commitSam: false });
    const comfyCheck = await ensureComfyBackendOrPrompt({
      actionLabel: `generate with ${getActiveModelDef()?.family_name || 'ComfyUI'}`,
      confirmLabel: 'Start & Generate',
      onStarting: () => renderStatusRow('warming', 'Starting ComfyUI…', ''),
    });
    if (!comfyCheck?.ready) {
      if (comfyCheck?.cancelled) {
        restoreIdleOrLastStatus();
      } else {
        renderStatusRow('error', comfyCheck?.error || 'ComfyUI is offline', 'error');
      }
      return;
    }
    if (willAutoEnhance) {
      const llmCheck = await ensureLlmSidecarOrPrompt({
        actionLabel: 'run Auto-enhance before generating (or cancel and turn off Auto-enhance)',
        confirmLabel: 'Start & Generate',
        onStarting: () => renderStatusRow('enhancing', 'Starting LLM Sidecar…', ''),
      });
      if (!llmCheck?.ready) {
        if (!llmCheck?.cancelled) {
          renderStatusRow('error', llmCheck?.error || 'LLM Sidecar is offline', 'error');
        } else {
          restoreIdleOrLastStatus();
        }
        return;
      }
    }
    if (!isT2iOnly) {
      commitPendingSam();
    }
  } finally {
    generatePreparing = false;
    syncGenerateButtonState();
  }

  submitting = true;
  const lbl = document.getElementById('btn-generate-label');
  if (btn) btn.disabled = true;
  if (lbl) lbl.textContent = 'Submitting…';

  try {
    const fd = buildFormDataFromBlobs(snapshotParams, capturedBlobs);
    const res = await apiFetch('/api/generate', { method: 'POST', body: fd });
    const pos = res?.position ?? 1;
    const qCnt = Number(res?.queued_count || 1);
    if (!state.queue?.running) {
      renderStatusRow('queued', qCnt > 1 ? `Submitted ×${qCnt} to queue (#${pos})` : `Submitted to queue (#${pos})`, 'queued');
    }
    if (qCnt > 1) {
      showToast(pos > 1 ? `Added ×${qCnt} variations to queue (#${pos})` : `Started batch of ${qCnt} variations`, 'ok', 2400);
    } else {
      showToast(pos > 1 ? `Added to queue (#${pos})` : 'Generation started', 'ok', 2200);
    }
  } catch (err) {
    renderStatusRow('error', `Submit failed: ${err.message}`, 'error');
    showToast(`Generate failed: ${err.message}`, 'err', 4000);
  } finally {
    submitting = false;
    syncGenerateButtonState();
  }
}

/* ---------------- Cross-Tab Loaders (Library & Queue -> Editor) ---------------- */

const ICON_RESULT_TO_CANVAS =
  '<svg class="w-3.5 h-3.5 text-[var(--fs-acc)] shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 13l-4 -4l4 -4m-4 4h11a4 4 0 0 1 4 4v2"/></svg><span class="truncate">Result → Canvas</span>';
const ICON_UNDO_CANVAS =
  '<svg class="w-3.5 h-3.5 text-amber-300 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7v6h6"/><path d="M21 17a9 9 0 0 0-9-9 9 9 0 0 0-6 2.3L3 13"/></svg><span class="truncate">Undo</span>';

function canUndoResultToCanvas() {
  const frame = getCanvasState();
  return Boolean(lastResult && frame.resultToCanvas && frame.sourceGenId === lastResult.genId);
}

function syncResultToCanvasBtn() {
  const btn = document.getElementById('btn-result-to-canvas');
  if (!btn) return;
  if (!activeModelSupportsEdit()) {
    btn.disabled = true;
    btn.title = 'Not available with this model (Text-to-Image only)';
    btn.innerHTML = ICON_RESULT_TO_CANVAS;
    return;
  }
  if (canUndoResultToCanvas()) {
    btn.disabled = false;
    const title = 'Undo Result → Canvas (restore previous canvas & mask)';
    if (btn.title !== title) {
      btn.title = title;
      btn.innerHTML = ICON_UNDO_CANVAS;
    }
  } else {
    btn.disabled = !(lastResult && lastResult.outUrl);
    const title = 'Send Result to Canvas';
    if (btn.title !== title) {
      btn.title = title;
      btn.innerHTML = ICON_RESULT_TO_CANVAS;
    }
  }
}

function undoSendImageToCanvas() {
  if (undoCanvasReplacement()) showToast('Previous canvas restored', 'ok', 2000);
}

export async function sendImageToCanvas(url, { sourceId = null, toastMsg = null, enableResultUndo = false } = {}) {
  if (!activeModelSupportsEdit()) {
    const famLabel = getActiveModelDef()?.family_name || 'This model';
    showToast(`${famLabel} is Text-to-Image only — switch to Qwen or FLUX.2 to edit images`, 'warn', 3200);
    return;
  }
  if (!url) {
    showToast('No image available to send', 'warn', 2200);
    return;
  }
  tabSwitchFn?.('qwen');
  const myLoadSeq = ++editorLoadSeq;
  try {
    const loaded = await loadCanvasImage(url, { sourceGenId: sourceId, resultToCanvas: enableResultUndo });
    if (!loaded || editorLoadSeq !== myLoadSeq) return;
    let seedUnlockedNote = '';
    if (enableResultUndo && Number(currentSettings.seed ?? -1) >= 0) {
      currentSettings.seed = -1;
      syncSeedRowUI();
      scheduleSettingsSave();
      seedUnlockedNote = ' · Seed unlocked (Random)';
    }
    if (toastMsg) showToast(`${toastMsg}${seedUnlockedNote}`, 'ok', seedUnlockedNote ? 2800 : 2000);
  } catch (err) {
    showToast(`Failed to load image on canvas: ${err.message}`, 'err', 3200);
  }
}

export async function sendMaskToCanvas(
  maskUrl,
  { fallbackImageUrl = null, sourceId = null, toastMsg = 'Mask applied to canvas' } = {}
) {
  if (!activeModelSupportsEdit()) {
    const famLabel = getActiveModelDef()?.family_name || 'This model';
    showToast(`${famLabel} is Text-to-Image only — switch to Qwen or FLUX.2 to edit images`, 'warn', 3200);
    return;
  }
  if (!maskUrl) {
    showToast('This generation has no saved mask', 'warn', 2200);
    return;
  }
  const cv = getCanvasState();
  tabSwitchFn?.('qwen');
  const myLoadSeq = ++editorLoadSeq;
  try {
    if (cv.hasImage) {
      const ok = await loadCanvasMask(maskUrl, { persist: true });
      if (!ok || editorLoadSeq !== myLoadSeq) return;
      if (toastMsg) showToast(toastMsg, 'ok', 2200);
    } else if (fallbackImageUrl) {
      const loaded = await loadCanvasImage(fallbackImageUrl, { maskSource: maskUrl, sourceGenId: sourceId });
      if (!loaded || editorLoadSeq !== myLoadSeq) return;
      updateAccordionSummaries();
      updateResolutionPreview();
      showToast('Canvas was empty — loaded image + mask', 'ok', 2400);
    } else {
      showToast('Load an image on canvas first', 'warn', 2400);
    }
  } catch (err) {
    showToast(`Failed to apply mask: ${err.message}`, 'err', 3200);
  }
}

export function sendPromptToEditor({ promptRaw = '', finalPrompt = '' } = {}) {
  const trimmedRaw = String(promptRaw || '').trim();
  const trimmedFinal = String(finalPrompt || '').trim();
  if (!trimmedRaw && !trimmedFinal) {
    showToast('No prompt text to send', 'warn', 2200);
    return;
  }
  tabSwitchFn?.('qwen');
  const pIn = document.getElementById('prompt-input');
  const fIn = document.getElementById('final-prompt');
  finalComposition = null;
  if (pIn) pIn.value = trimmedRaw;
  if (fIn) fIn.value = trimmedFinal;
  setEnhanceObserved('');
  finalPromptVerbatim = Boolean(trimmedFinal);
  finalPromptManuallyEdited = Boolean(trimmedFinal && !trimmedRaw);
  promptUserTouched = true;
  syncClearButtons();
  schedulePromptPersist();
  (trimmedFinal && fIn ? fIn : pIn)?.focus?.();
  showToast('Prompt sent to Editor', 'ok', 2000);
}

export async function sendRef2ToEditor(url) {
  if (!activeModelSupportsEdit()) {
    const famLabel = getActiveModelDef()?.family_name || 'This model';
    showToast(`${famLabel} is Text-to-Image only — switch to Qwen or FLUX.2 to use reference images`, 'warn', 3200);
    return;
  }
  if (!url) {
    showToast('No image available to use as Ref 2', 'warn', 2200);
    return;
  }
  tabSwitchFn?.('qwen');
  const ok = await setRefFromUrl('ref2', url);
  if (!ok) {
    showToast('Failed to load image as Ref 2', 'err', 2800);
    return;
  }
  updateAccordionSummaries();
  updateResolutionPreview();
  const wrapRefs = document.getElementById('wrap-refs');
  if (wrapRefs && !wrapRefs.classList.contains('open')) {
    wrapRefs.classList.add('open', 'settled');
    const refsBar = document.getElementById('refs-toggle-bar');
    refsBar?.classList.add('open');
    refsBar?.setAttribute('aria-expanded', 'true');
  }
  showToast('Loaded as Ref 2', 'ok', 2000);
}

function applyParamsToEditor(params, { promptRaw = '', finalPrompt = '', preserveFinal = false, hasRef = undefined, unlockSeed = false } = {}) {
  editorSettingsSeq += 1;
  const pIn = document.getElementById('prompt-input');
  const fIn = document.getElementById('final-prompt');
  const trimmedRaw = (promptRaw || '').trim();
  const trimmedFinal = (finalPrompt || '').trim();
  finalComposition = null;
  if (pIn) pIn.value = trimmedRaw || (preserveFinal ? '' : trimmedFinal);
  if (fIn) {
    fIn.value = preserveFinal ? trimmedFinal : (!trimmedRaw && trimmedFinal ? trimmedFinal : '');
  }
  setEnhanceObserved('');
  finalPromptManuallyEdited = false;
  promptUserTouched = true;
  syncClearButtons();

  const finiteNum = (v) => (v != null && v !== '' && Number.isFinite(Number(v)) ? Number(v) : null);
  const p = params || {};
  currentSettings.auto_enhance = p.auto_enhance !== undefined ? Boolean(p.auto_enhance) : p.enhance !== undefined ? Boolean(p.enhance) : currentSettings.auto_enhance;
  currentSettings.upscale = p.upscale !== undefined ? Boolean(p.upscale) : currentSettings.upscale;
  if (p.upscale_method && p.upscale_method !== 'off') {
    const um = String(p.upscale_method).toLowerCase();
    currentSettings.upscale_method = um.includes('ultrasharp') ? 'ultrasharp' : 'lanczos';
  }
  if (p.model) {
    const reqModel = String(p.model);
    if (!modelDefs.length || modelDefs.some((m) => m.id === reqModel)) {
      currentSettings.model = reqModel;
    } else {
      const fallback = modelDefs.find((m) => m.installed !== false) || modelDefs[0];
      if (fallback) currentSettings.model = fallback.id;
      showToast(`Original model "${reqModel}" is not installed — using ${fallback?.label || 'active model'}`, 'warn', 3200);
    }
  }
  const rawLora = p.lora && !String(p.lora).startsWith('(') ? String(p.lora) : '';
  currentSettings.lora = rawLora && (!loraList.length || loraList.includes(rawLora)) ? rawLora : '';
  const loraS = finiteNum(p.lora_strength);
  if (loraS !== null) currentSettings.lora_strength = loraS;
  if (p.resolution) currentSettings.resolution = normalizeResolutionPreset(p.resolution);
  else if (p.max_side) currentSettings.resolution = normalizeResolutionPreset(p.max_side);
  if (p.aspect_ratio && String(p.aspect_ratio).toLowerCase() !== 'source') {
    currentSettings.aspect_ratio = normalizeAspectRatio(p.aspect_ratio);
  } else if (hasRef === false) {
    currentSettings.aspect_ratio = '1:1';
  }
  const cwVal = finiteNum(p.custom_width);
  if (cwVal !== null) currentSettings.custom_width = normalizeCustomSide(cwVal, 1024);
  const chVal = finiteNum(p.custom_height);
  if (chVal !== null) currentSettings.custom_height = normalizeCustomSide(chVal, 1024);
  const seedVal = finiteNum(p.seed);
  if (unlockSeed) {
    currentSettings.seed = -1;
  } else if (seedVal !== null) {
    currentSettings.seed = Math.trunc(seedVal);
  }
  const stepsVal = finiteNum(p.steps);
  if (stepsVal !== null) currentSettings.steps = Math.trunc(stepsVal);
  const cfgVal = finiteNum(p.cfg);
  if (cfgVal !== null) currentSettings.cfg = cfgVal;
  const denoiseVal = finiteNum(p.denoise);
  if (denoiseVal !== null) currentSettings.denoise = denoiseVal;
  const featherVal = finiteNum(p.feathering);
  if (featherVal !== null) currentSettings.feathering = featherVal;
  if (p.mask_crop !== undefined) currentSettings.mask_crop = Boolean(p.mask_crop);
  if (p.enhancer_mode && ENHANCER_MODE_LABELS[String(p.enhancer_mode).toLowerCase()]) {
    currentSettings.enhancer_mode = String(p.enhancer_mode).toLowerCase();
  }

  activePillIds = new Set(Array.isArray(p.pills) ? p.pills : Array.isArray(p.pill_ids) ? p.pill_ids : []);
  sliderValues = {};
  if (p.sliders && typeof p.sliders === 'object' && !Array.isArray(p.sliders)) {
    for (const [k, v] of Object.entries(p.sliders)) {
      const nv = finiteNum(v);
      if (nv !== null) sliderValues[k] = nv;
    }
  }
  finalComposition = preserveFinal && trimmedFinal && typeof p?.base_prompt === 'string'
    ? restoreComposition(p.base_prompt, trimmedFinal, pillDefs, activePillIds, sliderDefs, sliderValues)
    : null;
  finalPromptVerbatim = Boolean(preserveFinal && trimmedFinal);
  schedulePromptPersist();

  renderPills();
  renderSliders();
  renderLoraMenu();
  syncSettingsToDOM();
  scheduleSettingsSave();
}

export async function loadRecordInEditor(detail) {
  if (!detail) return;
  const mySeq = ++editorLoadSeq;
  tabSwitchFn?.('qwen', { skipSettingsReload: true });

  const urls = detail.urls || {};

  applyParamsToEditor(detail.params || {}, {
    promptRaw: detail.prompt_raw || '',
    finalPrompt: detail.prompt || '',
    preserveFinal: true,
    hasRef: Boolean(urls.ref),
    unlockSeed: true,
  });

  if (activeModelSupportsEdit()) {
    if (urls.ref) {
      try {
        await loadCanvasImage(urls.ref, {
          maskSource: urls.mask || null,
          sourceGenId: detail.id || null,
          resetMask: true,
          persist: true,
        });
      } catch (err) {
        showToast(`Could not load source photo: ${err.message}`, 'warn', 3000);
      }
    } else {
      clearCanvasAll({ history: 'record', sourceGenId: detail.id || null });
    }
    if (mySeq !== editorLoadSeq) return;

    await Promise.all([setRefFromUrl('ref2', urls.ref2 || null), setRefFromUrl('ref3', urls.ref3 || null)]);
    if (mySeq !== editorLoadSeq) return;
    if (urls.ref2 || urls.ref3) {
      const wrapRefs = document.getElementById('wrap-refs');
      if (wrapRefs && !wrapRefs.classList.contains('open')) {
        wrapRefs.classList.add('open', 'settled');
        const refsBar = document.getElementById('refs-toggle-bar');
        refsBar?.classList.add('open');
        refsBar?.setAttribute('aria-expanded', 'true');
      }
    }
  } else if (urls.ref || urls.ref2 || urls.ref3) {
    showToast('Active model is Text-to-Image only — prompt & settings loaded without images', 'info', 3000);
  }
  updateAccordionSummaries();
  updateResolutionPreview();
  showToast(`Loaded GEN #${detail.seq || ''} in Editor`, 'ok', 2200);
}

export async function loadQueueJobInEditor(jobId) {
  if (!jobId) return;
  const mySeq = ++editorLoadSeq;
  try {
    const data = await apiFetch(`/api/queue/${encodeURIComponent(jobId)}`);
    if (mySeq !== editorLoadSeq) return;
    tabSwitchFn?.('qwen', { skipSettingsReload: true });

    const params = data.params || {};
    const urls = data.urls || {};

    applyParamsToEditor(data.ctx_prompt ? { ...params, base_prompt: data.ctx_base_prompt } : params, {
      promptRaw: params.prompt || '',
      finalPrompt: data.ctx_prompt || params.final_prompt || '',
      preserveFinal: true,
    });

    if (urls.image) {
      await loadCanvasImage(urls.image, {
        maskSource: urls.mask || null,
        sourceGenId: params.source_gen_id || null,
        resetMask: true,
        persist: true,
      });
    } else {
      clearCanvasAll({ history: 'record', sourceGenId: params.source_gen_id || null });
    }
    if (mySeq !== editorLoadSeq) return;

    await Promise.all([setRefFromUrl('ref2', urls.ref2 || null), setRefFromUrl('ref3', urls.ref3 || null)]);
    if (mySeq !== editorLoadSeq) return;
    updateAccordionSummaries();
    updateResolutionPreview();
    showToast('Loaded job parameters & images into Editor', 'ok', 2200);
  } catch (err) {
    if (err.status === 404) {
      showToast('Job already finished — load settings from Library', 'warn', 3200);
    } else {
      showToast(`Failed to load job: ${err.message}`, 'err', 3200);
    }
  }
}

/* ---------------- Delegated Actions & Events ---------------- */

export async function handleEditAction(action, el, ev) {
  switch (action) {
    case 'edit-clear-prompt': {
      const inp = document.getElementById('prompt-input');
      if (inp) {
        inp.value = '';
        inp.focus();
      }
      promptUserTouched = true;
      syncClearButtons();
      schedulePromptPersist();
      return;
    }
    case 'edit-clear-final-prompt': {
      finalComposition = null;
      finalPromptVerbatim = false;
      const inp = document.getElementById('final-prompt');
      if (inp) {
        inp.value = '';
        inp.focus();
      }
      setEnhanceObserved('');
      finalPromptManuallyEdited = false;
      promptUserTouched = true;
      syncClearButtons();
      schedulePromptPersist();
      return;
    }
    case 'edit-enable-auto-enhance': {
      if (isLlmBlocked()) return;
      currentSettings.auto_enhance = true;
      const chk = document.getElementById('q-auto-enhance');
      if (chk) chk.checked = true;
      syncPromptLanguageWarnings();
      scheduleSettingsSave();
      showToast('Auto-enhance enabled', 'ok', 2000);
      return;
    }
    case 'edit-enhance-final-en': {
      const fVal = document.getElementById('final-prompt')?.value || '';
      if (!fVal.trim()) return;
      finalPromptManuallyEdited = true;
      await triggerEnhance();
      return;
    }
    case 'edit-toggle-observed':
      toggleEnhanceObserved();
      return;
    case 'edit-clear-workspace':
      await clearWorkspace();
      return;
    case 'edit-toggle-canvas': {
      if (!activeModelSupportsEdit()) return;
      const card = document.getElementById('mc-card');
      const isCollapsed = Boolean(card?.classList.contains('is-collapsed'));
      userCanvasExpanded = isCollapsed;
      syncBaseImagePanelState();
      return;
    }
    case 'edit-insert-ref':
      insertRefTokenInPrompt(el.dataset.refToken);
      return;
    case 'edit-toggle-pill':
      togglePill(el.dataset.pillId);
      return;
    case 'edit-reset-pills':
      ev?.stopPropagation();
      activePillIds.clear();
      renderPills();
      syncAddonsInFinalPrompt();
      scheduleSettingsSave();
      return;
    case 'edit-goto-pills':
      ev?.stopPropagation();
      tabSwitchFn?.('studio');
      studioSubtabFn?.('pills');
      return;
    case 'edit-reset-sliders':
      ev?.stopPropagation();
      sliderValues = {};
      renderSliders();
      syncAddonsInFinalPrompt();
      scheduleSettingsSave();
      return;
    case 'edit-goto-sliders':
      ev?.stopPropagation();
      tabSwitchFn?.('studio');
      studioSubtabFn?.('sliders');
      return;
    case 'edit-load-demo-pack': {
      ev?.stopPropagation();
      if (el) el.disabled = true;
      try {
        const demoPack = await apiFetch('/api/pack/demo');
        const res = await apiFetch('/api/pack/import', {
          method: 'POST',
          json: { mode: 'merge', data: demoPack },
        });
        await refreshEditCatalogs();
        const s = res?.summary || {};
        showToast(
          `Loaded Starter Pack (+${s.pills_added || 0} pills, +${s.sliders_added || 0} sliders)`,
          'ok',
          2800,
        );
      } catch (err) {
        showToast(`Failed to load Starter Pack: ${err.message}`, 'err', 3500);
      } finally {
        if (el) el.disabled = false;
      }
      return;
    }
    case 'edit-apply-guardrail': {
      let changed = false;
      if (el?.dataset?.patchCfg !== undefined) {
        const v = Number(el.dataset.patchCfg);
        if (Number.isFinite(v)) {
          currentSettings.cfg = v;
          changed = true;
        }
      }
      if (el?.dataset?.patchSteps !== undefined) {
        const v = Number(el.dataset.patchSteps);
        if (Number.isFinite(v)) {
          currentSettings.steps = Math.round(v);
          changed = true;
        }
      }
      if (el?.dataset?.patchDenoise !== undefined) {
        const v = Number(el.dataset.patchDenoise);
        if (Number.isFinite(v)) {
          currentSettings.denoise = v;
          changed = true;
        }
      }
      if (el?.dataset?.patchLoraStrength !== undefined) {
        const v = Number(el.dataset.patchLoraStrength);
        if (Number.isFinite(v)) {
          currentSettings.lora_strength = v;
          changed = true;
        }
      }
      if (changed) {
        syncSettingsToDOM();
        scheduleSettingsSave();
        showToast('Applied recommended parameter', 'ok', 1800);
      }
      return;
    }
    case 'edit-select-opt': {
      const field = el.dataset.field;
      const val = el.dataset.value ?? '';
      if (field && field in currentSettings) {
        const prevModelDef = field === 'model' ? getActiveModelDef() : null;
        const prevLora = field === 'lora' ? String(currentSettings.lora || '') : '';
        currentSettings[field] = val;
        if (field === 'model') {
          const nextModelDef = modelDefs.find((m) => m.id === val) || null;
          if (nextModelDef && prevModelDef && nextModelDef.family && nextModelDef.family !== prevModelDef.family) {
            const defs = nextModelDef.defaults || {};
            if (Number.isFinite(Number(defs.steps))) currentSettings.steps = Number(defs.steps);
            if (Number.isFinite(Number(defs.cfg))) currentSettings.cfg = Number(defs.cfg);
            if (Number.isFinite(Number(defs.denoise))) currentSettings.denoise = Number(defs.denoise);
            let loraNote = '';
            if (currentSettings.lora) {
              currentSettings.lora = '';
              loraNote = ' — LoRA reset';
            }
            const famLbl = nextModelDef.family_name || nextModelDef.label;
            showToast(`Switched to ${famLbl} (${currentSettings.steps} steps)${loraNote}`, 'info', 2800);
          }
          renderLoraMenu();
        } else if (field === 'lora') {
          const activeFam = getActiveModelDef()?.family || 'qwen21';
          if (activeFam === 'qwen21') {
            if (val && isTurboLoraName(val) && Math.round(Number(currentSettings.steps || 25)) !== 8) {
              currentSettings.steps = 8;
              showToast('Turbo LoRA selected — set 8 steps (official ManualSigmas)', 'info', 2600);
            } else if (!val && isTurboLoraName(prevLora) && Math.round(Number(currentSettings.steps || 8)) === 8) {
              currentSettings.steps = 25;
              showToast('Turbo LoRA cleared — restored 25 steps', 'info', 2200);
            }
          }
        }
        syncSettingsToDOM();
        scheduleSettingsSave();
      }
      closeAllDropdowns();
      return;
    }
    case 'ref-upload': {
      const slot = el.dataset.slot;
      document.getElementById(`${slot}-file-input`)?.click();
      return;
    }
    case 'ref-clear': {
      ev?.stopPropagation();
      const slot = el.dataset.slot;
      await setRefBlob(slot, null);
      return;
    }
    case 'ref-paste': {
      const slot = el.dataset.slot;
      await pasteToRefSlot(slot);
      return;
    }
    case 'edit-enhance':
      await triggerEnhance();
      return;
    case 'edit-generate':
      closeOutputPopover();
      await triggerGenerate();
      return;
    case 'edit-output-toggle':
      setOutputPopoverOpen(!isOutputPopoverOpen());
      return;
    case 'edit-aspect-ratio': {
      const ratio = normalizeAspectRatio(el?.dataset?.ratio || '1:1');
      currentSettings.aspect_ratio = ratio;
      syncSettingsToDOM();
      scheduleSettingsSave();
      return;
    }
    case 'edit-aspect-swap': {
      const next = swapAspectRatio(
        currentSettings.aspect_ratio,
        currentSettings.custom_width,
        currentSettings.custom_height,
      );
      currentSettings.aspect_ratio = next.aspect_ratio;
      currentSettings.custom_width = next.custom_width;
      currentSettings.custom_height = next.custom_height;
      syncSettingsToDOM();
      scheduleSettingsSave();
      return;
    }
    case 'edit-batch-count': {
      const n = Number(el?.dataset?.count || 1);
      batchCount = n === 2 || n === 4 ? n : 1;
      syncGenerateButtonState();
      return;
    }
    case 'edit-result-to-canvas':
      if (canUndoResultToCanvas()) {
        undoSendImageToCanvas();
      } else if (lastResult?.outUrl) {
        await sendImageToCanvas(lastResult.outUrl, {
          sourceId: lastResult.genId,
          toastMsg: 'Result sent to canvas',
          enableResultUndo: true,
        });
      }
      return;
    case 'edit-result-compare':
      if (lastResult?.outUrl) {
        if (lastResult.refUrl || lastResult.rawUrl) {
          openLightbox(
            {
              id: lastResult.genId,
              seq: lastResult.genId ? lastResult.genId.replace(/^gen_0*/, '').split('_')[0] : '—',
              urls: {
                out: lastResult.outUrl,
                raw: lastResult.rawUrl || null,
                ref: lastResult.refUrl || null,
              },
            },
            'out',
            'compare',
            {
              onCopyImg: async (stage) => {
                const targetUrl = stage === 'ref' ? lastResult.refUrl : stage === 'raw' ? lastResult.rawUrl : lastResult.outUrl;
                if (!targetUrl) return;
                try {
                  await copyImageUrlToClipboard(targetUrl);
                  showToast('Image copied to clipboard', 'ok', 1800);
                } catch (err) {
                  showToast(`Copy failed: ${err.message}`, 'err', 2600);
                }
              },
            }
          );
        } else {
          openPairCompare(lastResult.outUrl, 'Result', lastResult.outUrl, 'Result');
        }
      }
      return;
    case 'edit-result-copy-img':
      if (lastResult?.outUrl) {
        try {
          await copyImageUrlToClipboard(lastResult.outUrl);
          showToast('Image copied to clipboard', 'ok', 1800);
        } catch (err) {
          showToast(`Copy failed: ${err.message}`, 'err', 2600);
        }
      }
      return;
    case 'edit-result-reveal':
      if (lastResult?.genId) {
        try {
          await apiFetch(`/api/library/${encodeURIComponent(lastResult.genId)}/reveal?kind=out`, { method: 'POST' });
        } catch (err) {
          showToast(`Reveal failed: ${err.message}`, 'err', 3000);
        }
      }
      return;
    case 'edit-result-clear':
      clearResultPreview();
      return;
    case 'edit-result-view':
      if (lastResult?.outUrl) {
        openLightbox(
          {
            id: lastResult.genId,
            seq: lastResult.genId ? lastResult.genId.replace(/^gen_0*/, '').split('_')[0] : '—',
            urls: {
              out: lastResult.outUrl,
              raw: lastResult.rawUrl || null,
              ref: lastResult.refUrl || null,
            },
          },
          'out',
          'view',
          {
            onCopyImg: async (stage) => {
              const targetUrl = stage === 'ref' ? lastResult.refUrl : stage === 'raw' ? lastResult.rawUrl : lastResult.outUrl;
              if (!targetUrl) return;
              try {
                await copyImageUrlToClipboard(targetUrl);
                showToast('Image copied to clipboard', 'ok', 1800);
              } catch (err) {
                showToast(`Copy failed: ${err.message}`, 'err', 2600);
              }
            },
          }
        );
      }
      return;
    case 'edit-copy-seed': {
      const sVal = Number(currentSettings.seed ?? -1);
      const seedToCopy = (Number.isFinite(sVal) && sVal >= 0) ? Math.trunc(sVal) : lastResult?.seed;
      if (seedToCopy !== undefined && seedToCopy !== null) {
        try {
          await navigator.clipboard.writeText(String(seedToCopy));
          const st = document.getElementById('copy-seed-status');
          if (st) {
            st.textContent = 'Copied!';
            setTimeout(() => {
              st.textContent = 'Copy';
            }, 1500);
          }
        } catch {
          showToast('Clipboard access denied', 'err', 2200);
        }
      }
      return;
    }
    case 'edit-reuse-seed':
      if (lastResult?.seed !== undefined && lastResult?.seed !== null) {
        currentSettings.seed = Math.trunc(Number(lastResult.seed));
        const inp = document.getElementById('input-seed');
        if (inp) inp.value = String(currentSettings.seed);
        updateAccordionSummaries();
        scheduleSettingsSave();
        showToast(`Seed ${currentSettings.seed} locked`, 'ok', 2000);
      }
      return;
    case 'edit-random-seed':
      ev?.stopPropagation();
      currentSettings.seed = -1;
      {
        const inp = document.getElementById('input-seed');
        if (inp) inp.value = '';
      }
      updateAccordionSummaries();
      scheduleSettingsSave();
      showToast('Seed unlocked (Random)', 'info', 1800);
      return;
    case 'edit-copy-last-prompt':
      if (lastUsedPrompt && lastUsedPrompt.trim()) {
        try {
          await navigator.clipboard.writeText(lastUsedPrompt);
          const st = document.getElementById('copy-last-prompt-status');
          if (st) {
            st.textContent = 'Copied!';
            setTimeout(() => {
              st.textContent = 'Copy';
            }, 1500);
          }
        } catch {
          showToast('Clipboard access denied', 'err', 2200);
        }
      }
      return;
    case 'edit-last-prompt-to-final':
      if (lastUsedPrompt && lastUsedPrompt.trim()) {
        const fIn = document.getElementById('final-prompt');
        if (fIn) {
          finalComposition = null;
          fIn.value = lastUsedPrompt;
          setEnhanceObserved('');
          finalPromptVerbatim = Boolean(lastUsedPrompt.trim());
          finalPromptManuallyEdited = true;
          promptUserTouched = true;
          syncClearButtons();
          schedulePromptPersist();
          fIn.focus();
          showToast('Copied to Final Prompt', 'ok', 2000);
        }
      }
      return;
    default:
      return;
  }
}

export function handleEditKey(ev) {
  if (state.activeTab !== 'qwen') return false;
  if ((ev.ctrlKey || ev.metaKey) && ev.key === 'Enter') {
    ev.preventDefault();
    triggerGenerate();
    return true;
  }
  return false;
}

/* ---------------- Bindings & Catalog Loading ---------------- */

function bindStaticInputs() {
  document.getElementById('prompt-input')?.addEventListener('input', () => {
    finalPromptManuallyEdited = false;
    promptUserTouched = true;
    syncClearButtons();
    schedulePromptPersist();
  });
  document.getElementById('final-prompt')?.addEventListener('input', () => {
    const val = document.getElementById('final-prompt')?.value || '';
    const previousCount = activePillIds.size + Object.keys(sliderValues).length;
    finalComposition = editComposition(val, finalComposition, pillDefs, activePillIds, sliderDefs, sliderValues);
    if (activePillIds.size + Object.keys(sliderValues).length !== previousCount) {
      renderPills();
      renderSliders();
      scheduleSettingsSave();
    }
    finalPromptVerbatim = Boolean(val.trim());
    finalPromptManuallyEdited = Boolean(val.trim());
    promptUserTouched = true;
    syncClearButtons();
    schedulePromptPersist();
  });

  document.getElementById('q-auto-enhance')?.addEventListener('change', (e) => {
    currentSettings.auto_enhance = e.target.checked;
    syncPromptLanguageWarnings();
    scheduleSettingsSave();
  });
  window.addEventListener('resize', () => {
    syncObservedOverflow();
  });
  document.getElementById('q-upscale')?.addEventListener('change', (e) => {
    currentSettings.upscale = e.target.checked;
    updateResolutionPreview();
    scheduleSettingsSave();
  });
  document.getElementById('q-mask-crop')?.addEventListener('change', (e) => {
    currentSettings.mask_crop = e.target.checked;
    scheduleSettingsSave();
  });

  const seedEl = document.getElementById('input-seed');
  seedEl?.addEventListener('change', (e) => {
    const raw = (e.target.value ?? '').trim();
    const v = raw === '' ? -1 : Number(raw);
    if (Number.isFinite(v) && v >= 0) {
      currentSettings.seed = Math.trunc(v);
      e.target.value = String(currentSettings.seed);
    } else {
      currentSettings.seed = -1;
      e.target.value = '';
    }
    updateAccordionSummaries();
    scheduleSettingsSave();
  });
  seedEl?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.ctrlKey && !e.metaKey) {
      e.preventDefault();
      e.target.blur();
    }
  });

  // Custom T2I dimension inputs (multiple-of-32 snapped on change/blur)
  for (const [elId, key] of [
    ['input-custom-w', 'custom_width'],
    ['input-custom-h', 'custom_height'],
  ]) {
    const inp = document.getElementById(elId);
    if (!inp) continue;
    inp.addEventListener('input', () => {
      const fv = Number(inp.value);
      if (Number.isFinite(fv) && fv >= 256 && fv <= 2048) {
        currentSettings[key] = normalizeCustomSide(fv, currentSettings[key]);
        updateResolutionPreview();
        scheduleSettingsSave();
      }
    });
    const commitCustom = () => {
      currentSettings[key] = normalizeCustomSide(inp.value, currentSettings[key]);
      inp.value = String(currentSettings[key]);
      updateResolutionPreview();
      scheduleSettingsSave();
    };
    inp.addEventListener('change', commitCustom);
    inp.addEventListener('blur', commitCustom);
  }

  // Advanced sliders
  const advBindings = [
    ['slider-denoise', 'denoise', 'val-denoise', (v) => formatNum(v, 2)],
    ['slider-steps', 'steps', 'val-steps', (v) => String(Math.round(v))],
    ['slider-cfg', 'cfg', 'val-cfg', (v) => formatNum(v, 1)],
    ['slider-lora-s', 'lora_strength', 'val-lora-s', (v) => formatNum(v, 2)],
    ['slider-feather', 'feathering', 'val-feather', (v) => `${formatNum(v, 1)}%`],
  ];
  for (const [elId, key, valId, fmt] of advBindings) {
    const inp = document.getElementById(elId);
    if (!inp) continue;
    updateAdvSliderFill(inp);
    inp.addEventListener('input', () => {
      currentSettings[key] = Number(inp.value);
      updateAdvSliderFill(inp);
      const vEl = document.getElementById(valId);
      if (vEl) vEl.textContent = fmt(currentSettings[key]);
      if (key === 'cfg') syncCfgHint(currentSettings[key]);
      if (key === 'cfg' || key === 'steps' || key === 'denoise' || key === 'lora_strength') syncModelGuardrailsUI();
      updateAccordionSummaries();
      scheduleSettingsSave();
    });
  }

  // Dynamic modifier slider input delegation
  document.getElementById('edit-sliders-container')?.addEventListener('input', (e) => {
    const inp = e.target.closest('input.edit-mod-slider');
    if (!inp) return;
    updateModifierSliderValue(inp.dataset.sliderId, inp.value);
  });

  // Clickable tick marks for ALL .slider-box controls on Qwen Edit (static & dynamic)
  document.getElementById('page-qwen')?.addEventListener('click', (e) => {
    const tick = e.target.closest('.fs-tick');
    if (!tick) return;
    const box = tick.closest('.slider-box');
    const inp = box?.querySelector('input[type="range"]');
    if (!inp) return;
    let targetVal = tick.dataset.tickVal;
    if (targetVal === undefined) {
      const m = (tick.title || '').match(/-?\d+(?:\.\d+)?/);
      if (m) targetVal = m[0];
    }
    if (targetVal !== undefined) {
      inp.value = String(targetVal);
      inp.dispatchEvent(new Event('input', { bubbles: true }));
    }
  });

  // Ref 2 & Ref 3 file input + drag & drop
  for (const slot of ['ref2', 'ref3']) {
    const fi = document.getElementById(`${slot}-file-input`);
    fi?.addEventListener('change', () => {
      const f = fi.files?.[0];
      fi.value = '';
      if (f && f.type.startsWith('image/')) setRefBlob(slot, f);
    });
    const dz = document.getElementById(`${slot}-dropzone`);
    dz?.addEventListener('dragover', (e) => {
      e.preventDefault();
      dz.classList.add('border-[var(--fs-acc)]');
    });
    dz?.addEventListener('dragleave', () => {
      dz.classList.remove('border-[var(--fs-acc)]');
    });
    dz?.addEventListener('drop', (e) => {
      e.preventDefault();
      dz.classList.remove('border-[var(--fs-acc)]');
      const f = e.dataTransfer?.files?.[0];
      if (f && f.type.startsWith('image/')) setRefBlob(slot, f);
    });
  }

  // Collapsed Base Image bar supports drag & drop to load + auto-expand (or warns when T2I-only)
  const mcBar = document.getElementById('mc-collapsed-bar');
  mcBar?.addEventListener('dragover', (e) => {
    e.preventDefault();
    if (activeModelSupportsEdit()) mcBar.classList.add('is-drag');
  });
  mcBar?.addEventListener('dragleave', () => {
    mcBar.classList.remove('is-drag');
  });
  mcBar?.addEventListener('drop', (e) => {
    e.preventDefault();
    mcBar.classList.remove('is-drag');
    const f = e.dataTransfer?.files?.[0];
    if (f) loadCanvasFile(f);
  });

  onCanvasChange(() => {
    const cv = getCanvasState();
    if (!cv.hasImage) {
      userCanvasExpanded = false;
    } else if (!prevCanvasHasImage && activeModelSupportsEdit()) {
      userCanvasExpanded = true;
    }
    prevCanvasHasImage = Boolean(cv.hasImage);
    syncBaseImagePanelState();
    syncResultToCanvasBtn();
    updateAccordionSummaries();
    updateResolutionPreview();
    syncWorkspaceClearBtn();
  });

  window.addEventListener('pagehide', () => {
    flushSettingsNow({ keepalive: true });
    flushPromptPersistSync();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') {
      flushSettingsNow({ keepalive: true });
      flushPromptPersistSync();
    }
  });
}

export async function refreshEditCatalogs({ reloadSettings = false } = {}) {
  const myCatSeq = ++catalogRefreshSeq;
  const mySetSeq = editorSettingsSeq;
  try {
    const shouldFetchSettings = (reloadSettings || !hydrated) && !settingsDirty;
    const tasks = [
      apiFetch('/api/pills'),
      apiFetch('/api/sliders'),
      apiFetch('/api/models'),
    ];
    if (shouldFetchSettings) {
      tasks.push(apiFetch('/api/ui-settings'));
    }
    const settled = await Promise.allSettled(tasks);
    const settingsRes =
      shouldFetchSettings && settled[3]?.status === 'fulfilled' ? settled[3].value : null;

    if (shouldFetchSettings) {
      if (settingsRes && typeof settingsRes === 'object' && mySetSeq === editorSettingsSeq && !settingsDirty) {
        const s = settingsRes;
        for (const k of Object.keys(currentSettings)) {
          if (s[k] !== undefined) currentSettings[k] = s[k];
        }
        currentSettings.resolution = normalizeResolutionPreset(currentSettings.resolution);
        activePillIds = new Set(Array.isArray(s.pills) ? s.pills : []);
        sliderValues = s.sliders && typeof s.sliders === 'object' ? { ...s.sliders } : {};
        hydrated = true;
      } else {
        hydrated = true;
        if (pendingPreHydrateSave && settingsDirty) {
          pendingPreHydrateSave = false;
          clearTimeout(settingsSaveTimer);
          settingsSaveTimer = setTimeout(() => {
            flushSettingsNow({ keepalive: false });
          }, 400);
        }
      }
    } else if (!hydrated && settingsDirty) {
      hydrated = true;
      if (pendingPreHydrateSave) {
        pendingPreHydrateSave = false;
        clearTimeout(settingsSaveTimer);
        settingsSaveTimer = setTimeout(() => {
          flushSettingsNow({ keepalive: false });
        }, 400);
      }
    }

    if (myCatSeq !== catalogRefreshSeq) return;
    settled.forEach((r, idx) => {
      if (r.status === 'rejected') {
        console.warn(`[edit load catalog #${idx}]`, r.reason);
      }
    });
    const pillsRes = settled[0]?.status === 'fulfilled' ? settled[0].value : null;
    const slidersRes = settled[1]?.status === 'fulfilled' ? settled[1].value : null;
    const modelsRes = settled[2]?.status === 'fulfilled' ? settled[2].value : null;

    if (pillsRes !== null) {
      pillDefs = Array.isArray(pillsRes?.items) ? pillsRes.items : Array.isArray(pillsRes) ? pillsRes : [];
    }
    if (slidersRes !== null) {
      sliderDefs = Array.isArray(slidersRes?.items) ? slidersRes.items : Array.isArray(slidersRes) ? slidersRes : [];
    }
    if (modelsRes !== null) {
      const m = modelsRes || {};
      modelDefs = Array.isArray(m.models) ? m.models : [];
      loraList = Array.isArray(m.loras) ? m.loras : [];
      loraMeta = m.lora_meta && typeof m.lora_meta === 'object' ? m.lora_meta : {};
      upscalerDefs = Array.isArray(m.upscalers) ? m.upscalers : [];
      const activeUpObj =
        upscalerDefs.find((u) => u.id === m.active_upscaler) || upscalerDefs[0] || null;
      activeUpscalerLabel = activeUpObj ? activeUpObj.label : '';
    }

    if (modelDefs.length && !modelDefs.some((m) => m.id === currentSettings.model)) {
      const activeMod = modelsRes?.active_model;
      currentSettings.model =
        activeMod && modelDefs.some((m) => m.id === activeMod)
          ? activeMod
          : modelDefs[0].id;
    }

    renderPills();
    renderSliders();
    renderModelsAndLoras();
    if (reloadSettings && (document.getElementById('final-prompt')?.value || '').trim()) {
      syncAddonsInFinalPrompt();
    }
  } catch (err) {
    console.error('[edit load catalogs]', err);
  }
}

export async function openModelInEditor(modelId) {
  if (!modelId) return;
  if (!modelDefs.some((m) => m.id === modelId)) {
    await refreshEditCatalogs({ reloadSettings: false });
  }
  const nextModelDef = modelDefs.find((m) => m.id === modelId);
  if (!nextModelDef) return;
  const prevModelDef = getActiveModelDef();
  currentSettings.model = nextModelDef.id;
  if (prevModelDef && nextModelDef.family && nextModelDef.family !== prevModelDef.family) {
    const defs = nextModelDef.defaults || {};
    if (Number.isFinite(Number(defs.steps))) currentSettings.steps = Number(defs.steps);
    if (Number.isFinite(Number(defs.cfg))) currentSettings.cfg = Number(defs.cfg);
    if (Number.isFinite(Number(defs.denoise))) currentSettings.denoise = Number(defs.denoise);
    if (currentSettings.lora) {
      currentSettings.lora = '';
    }
  }
  renderLoraMenu();
  syncSettingsToDOM();
  scheduleSettingsSave();
  showToast(`Opened ${nextModelDef.label} in Edit`, 'ok', 2200);
}

export function initEdit({ autoRestore = true } = {}) {
  bindStaticInputs();
  syncResolutionVramBadges(state.system?.vram_total_gb);
  subscribe((_s, patch) => {
    if (patch.system !== undefined || patch.setupLabel !== undefined || patch.setupState !== undefined) {
      syncResolutionVramBadges(state.system?.vram_total_gb);
      syncGenerateButtonState();
      syncEnhanceButtonState();
      syncLlmControlsAvailability();
      if (state.editStatus === 'idle' && !lastResult && !state.queue?.running) {
        restoreIdleOrLastStatus();
      }
    }
  });
  renderResultPreview();
  syncGenerateButtonState();
  syncLlmControlsAvailability();
  restoreIdleOrLastStatus();
  syncClearButtons();
  initialCatalogsPromise = refreshEditCatalogs({ reloadSettings: true });
  if (autoRestore) {
    restoreEditSessionFromIDB();
  }
}
