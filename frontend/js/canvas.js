/**
 * NoFrame Studio — Mask Canvas Editor
 *
 * Ported from battle-tested mask_canvas.py core (Brush, Eraser, polygonal Lasso,
 * cursor-centered Zoom, Space/Middle Pan, Undo/Redo 30, MAXSIDE=2560, Fullscreen,
 * Drag&Drop, hover-guarded Ctrl+V paste) and extended with:
 * - Magic Wand flood-fill with adjustable color tolerance (Alt+click subtracts)
 * - Invert mask (I)
 * - Compact 1-byte alpha Undo/Redo snapshots (4x lower RAM at 2560px)
 * - Lossless binary PNG Blob export for multipart/form-data
 * - IndexedDB auto-session persistence (image + mask survive F5 / UI restart)
 */
import { state, setState } from './state.js';
import { showToast, showConfirmModal, isConfirmModalOpen } from './dom.js';
import { isViewerOpen } from './viewer.js';
import { computeWandMask } from './wand_algo.js';

const MAXSIDE = 2560;
const MAX_UNDO = 30;
const MAX_FRAME_HISTORY_BYTES = 64 * 1024 * 1024;
const MAX_FRAME_HISTORY = 8;
const MAX_PERSIST_HISTORY = 20;
const MAX_PERSIST_RLE_WORDS = 500000;
const ALPHA_THRESHOLD = 8;
const EXPORT_ALPHA_THRESHOLD = 127;
const MASK_MIN_PIXELS = 100;
const MASK_RGB = [255, 45, 45];
const IDB_NAME = 'noframe_studio_db';
const IDB_VERSION = 1;
const IDB_STORE = 'session';
const IDB_KEY = 'canvas_current';
const IDB_IMG_KEY = 'canvas_image';
const IDB_MASK_KEY = 'canvas_mask';
const IMAGE_PERSIST_DEBOUNCE_MS = 250;
const MASK_PERSIST_DEBOUNCE_MS = 1200;
const SAM_CLIENT_ID = Math.random().toString(36).slice(2, 8);

const S = {
  tool: 'brush', // brush | eraser | lasso | wand
  size: 64,
  tolerance: 32,
  maskEpoch: 0,
  wandEpoch: 0,
  imageUid: '',
  sourceGenId: null,
  resultToCanvas: false,
  w: 0,
  h: 0,
  s: 1,
  tx: 0,
  ty: 0,
  hasImg: false,
  hasMask: false,
  maskPixels: 0,
  alpha: null, // Uint8Array(w * h) authoritative mask alpha
  dirty: null, // { x0, y0, x1, y1 } active stroke bounding box
  pendingSegs: [],
  strokePts: [],
  strokeErase: false,
  strokeSize: 64,
  basePixelData: null,
  strokeRaf: 0,
  cursorRaf: 0,
  lassoRaf: 0,
  viewRaf: 0,
  userZoomed: false,
  needsFit: false,
  undo: [], // { kind: 'patch', x, y, w, h, before, after } | { kind: 'full', before, after }
  redo: [],
  frameUndo: [],
  frameRedo: [],
  hover: false,
  rootHover: false,
  space: false,
  drawing: false,
  lassoErase: false,
  pan: null,
  pts: [],
  last: null,
  pointerX: null,
  pointerY: null,
  baseBlob: null, // cached PNG Blob of base canvas
  baseBlobPromise: null,
  persistBlob: null, // original full-size image Blob (JPEG/WebP/PNG) for zero-lag IDB persistence
  loadSeq: 0,
  imgPersistSeq: 0,
  imgPersistTimer: null,
  maskPersistSeq: 0,
  maskPersistTimer: null,
  maskPersistIdleId: 0,
};

const changeListeners = new Set();

let els = null;
let bctx = null;
let mctx = null;
let lctx = null;
let idbPromise = null;
let cachedDb = null;
let idbWriteChain = Promise.resolve();
let cachedStageRect = null;
let lastCursorDiam = -1;
let lastCursorVisible = false;
let lastZoomText = '';
let scratchCanvas = null;
let scratchCtx = null;
let uploadCanvas = null;
let uploadCtx = null;

/* ---------------- IndexedDB Auto-Session ---------------- */

function openSessionDB() {
  if (idbPromise) return idbPromise;
  if (typeof indexedDB === 'undefined') {
    return Promise.resolve(null);
  }
  idbPromise = new Promise((resolve) => {
    try {
      const req = indexedDB.open(IDB_NAME, IDB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(IDB_STORE)) {
          db.createObjectStore(IDB_STORE);
        }
      };
      req.onsuccess = () => {
        const db = req.result;
        cachedDb = db;
        db.onclose = () => {
          if (cachedDb === db) cachedDb = null;
          idbPromise = null;
        };
        db.onversionchange = () => {
          db.close();
          if (cachedDb === db) cachedDb = null;
          idbPromise = null;
        };
        resolve(db);
      };
      req.onerror = () => {
        console.warn('[canvas IDB open error]', req.error);
        cachedDb = null;
        idbPromise = null;
        resolve(null);
      };
    } catch (err) {
      console.warn('[canvas IDB unavailable]', err);
      cachedDb = null;
      idbPromise = null;
      resolve(null);
    }
  });
  return idbPromise;
}

async function idbGet(key) {
  const db = await openSessionDB();
  if (!db) return null;
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(IDB_STORE, 'readonly');
      const req = tx.objectStore(IDB_STORE).get(key);
      req.onsuccess = () => resolve(req.result || null);
      req.onerror = () => resolve(null);
      tx.onabort = () => resolve(null);
    } catch (_) {
      resolve(null);
    }
  });
}

async function idbPut(key, value) {
  const db = await openSessionDB();
  if (!db) return;
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(IDB_STORE, 'readwrite');
      tx.objectStore(IDB_STORE).put(value, key);
      tx.oncomplete = () => resolve();
      tx.onerror = () => {
        console.warn('[canvas IDB put error]', tx.error);
        resolve();
      };
      tx.onabort = () => {
        console.warn('[canvas IDB put aborted]', tx.error);
        resolve();
      };
    } catch (err) {
      console.warn('[canvas IDB put failed]', err);
      resolve();
    }
  });
}

async function idbDelete(key) {
  const db = await openSessionDB();
  if (!db) return;
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(IDB_STORE, 'readwrite');
      tx.objectStore(IDB_STORE).delete(key);
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
      tx.onabort = () => resolve();
    } catch (_) {
      resolve();
    }
  });
}

export function sessionIdbGet(key) {
  return idbGet(key);
}

export function sessionIdbPut(key, value) {
  return idbPut(key, value);
}

export function sessionIdbDelete(key) {
  return idbDelete(key);
}

export function sessionIdbPutSync(key, value) {
  if (!cachedDb) return false;
  try {
    const tx = cachedDb.transaction(IDB_STORE, 'readwrite');
    tx.objectStore(IDB_STORE).put(value, key);
    tx.commit?.();
    return true;
  } catch (_) {
    return false;
  }
}

export function sessionIdbDeleteSync(key) {
  if (!cachedDb) return false;
  try {
    const tx = cachedDb.transaction(IDB_STORE, 'readwrite');
    tx.objectStore(IDB_STORE).delete(key);
    tx.commit?.();
    return true;
  } catch (_) {
    return false;
  }
}

export async function sessionIdbClearAll() {
  try {
    const db = await openSessionDB();
    if (!db) return;
    await new Promise((resolve) => {
      const tx = db.transaction(IDB_STORE, 'readwrite');
      tx.objectStore(IDB_STORE).clear();
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
      tx.onabort = () => resolve();
    });
  } catch (err) {
    console.warn('[IDB clear]', err);
  }
}

export function restoreCanvasSession() {
  return restoreSessionFromIDB();
}

function toUint8Array(val) {
  if (!val) return null;
  if (val instanceof Uint8Array) return val;
  if (ArrayBuffer.isView(val)) return new Uint8Array(val.buffer, val.byteOffset, val.byteLength);
  if (val instanceof ArrayBuffer) return new Uint8Array(val);
  return null;
}

function encodeAlphaRLE(alpha) {
  if (!alpha || !alpha.length) return null;
  let cap = 256;
  let buf = new Uint32Array(cap);
  let len = 0;
  let cur = alpha[0];
  let run = 1;
  const pushWord = (word) => {
    if (len >= cap) {
      cap *= 2;
      const next = new Uint32Array(cap);
      next.set(buf);
      buf = next;
    }
    buf[len++] = word >>> 0;
  };
  for (let i = 1; i < alpha.length; i++) {
    const v = alpha[i];
    if (v === cur && run < 0x00ffffff) {
      run++;
    } else {
      pushWord((cur << 24) | run);
      cur = v;
      run = 1;
    }
  }
  pushWord((cur << 24) | run);
  return buf.subarray(0, len).slice();
}

function decodeAlphaRLE(rle, expectedLen) {
  if (!rle || !expectedLen) return null;
  let words = null;
  if (rle instanceof Uint32Array) {
    words = rle;
  } else if (rle instanceof ArrayBuffer && (rle.byteLength % 4) === 0) {
    words = new Uint32Array(rle);
  } else if (ArrayBuffer.isView(rle) && (rle.byteLength % 4) === 0) {
    words = new Uint32Array(rle.buffer, rle.byteOffset, rle.byteLength / 4);
  }
  if (!words) return null;
  const out = new Uint8Array(expectedLen);
  let pos = 0;
  for (let i = 0; i < words.length && pos < expectedLen; i++) {
    const w = words[i];
    const val = (w >>> 24) & 0xff;
    const len = Math.min(w & 0x00ffffff, expectedLen - pos);
    if (val > 0 && len > 0) {
      out.fill(val, pos, pos + len);
    }
    pos += len;
  }
  return pos === expectedLen ? out : null;
}

function serializeHistoryEntry(entry) {
  if (!entry) return null;
  if (entry._ser) return entry._ser;
  let ser = null;
  if (entry.kind === 'patch') {
    const beforeRle = encodeAlphaRLE(entry.before);
    const afterRle = encodeAlphaRLE(entry.after);
    if (!beforeRle || !afterRle) return null;
    ser = {
      kind: 'patch',
      x: entry.x,
      y: entry.y,
      w: entry.w,
      h: entry.h,
      beforeRle,
      afterRle,
    };
  } else if (entry.kind === 'full') {
    const beforeRle = encodeAlphaRLE(entry.before);
    const afterRle = encodeAlphaRLE(entry.after);
    if (!beforeRle || !afterRle) return null;
    ser = {
      kind: 'full',
      beforeRle,
      afterRle,
    };
  }
  if (ser) entry._ser = ser;
  return ser;
}

function serializeHistoryForIDB(undoStack, redoStack) {
  let wordsUsed = 0;
  const pickStack = (stack) => {
    const picked = [];
    if (!Array.isArray(stack) || !stack.length) return picked;
    for (let i = stack.length - 1; i >= 0 && picked.length < MAX_PERSIST_HISTORY; i--) {
      const ser = serializeHistoryEntry(stack[i]);
      if (!ser) continue;
      const wCount = ser.beforeRle.length + ser.afterRle.length;
      if (wordsUsed + wCount > MAX_PERSIST_RLE_WORDS) break;
      wordsUsed += wCount;
      picked.push(ser);
    }
    picked.reverse();
    return picked;
  };
  return {
    undo: pickStack(undoStack),
    redo: pickStack(redoStack),
  };
}

function deserializeHistoryStack(arr, imgW, imgH) {
  const out = [];
  if (!Array.isArray(arr) || imgW <= 0 || imgH <= 0) return out;
  for (let i = 0; i < arr.length; i++) {
    const item = arr[i];
    if (!item || typeof item !== 'object') continue;
    if (item.kind === 'patch') {
      const x = Number(item.x);
      const y = Number(item.y);
      const w = Number(item.w);
      const h = Number(item.h);
      if (
        !Number.isInteger(x) ||
        !Number.isInteger(y) ||
        !Number.isInteger(w) ||
        !Number.isInteger(h) ||
        x < 0 ||
        y < 0 ||
        w <= 0 ||
        h <= 0 ||
        x + w > imgW ||
        y + h > imgH
      ) {
        continue;
      }
      const before = decodeAlphaRLE(item.beforeRle, w * h);
      const after = decodeAlphaRLE(item.afterRle, w * h);
      if (before && after) {
        out.push({ kind: 'patch', x, y, w, h, before, after });
      }
    } else if (item.kind === 'full') {
      const before = decodeAlphaRLE(item.beforeRle, imgW * imgH);
      const after = decodeAlphaRLE(item.afterRle, imgW * imgH);
      if (before && after) {
        out.push({ kind: 'full', before, after });
      }
    }
  }
  return out.slice(-MAX_UNDO);
}

function buildMaskPersistRecord() {
  const maskRle = S.maskPixels > 0 && S.alpha ? encodeAlphaRLE(S.alpha) : null;
  const hist = serializeHistoryForIDB(S.undo, S.redo);
  return {
    maskRle,
    undo: hist.undo,
    redo: hist.redo,
    w: S.w,
    h: S.h,
    updatedAt: Date.now(),
  };
}

function scheduleImagePersist() {
  clearTimeout(S.imgPersistTimer);
  const seq = ++S.imgPersistSeq;
  S.imgPersistTimer = setTimeout(() => {
    S.imgPersistTimer = null;
    idbWriteChain = idbWriteChain
      .then(async () => {
        if (seq !== S.imgPersistSeq) return;
        if (!S.hasImg || !S.w || !S.h) {
          await Promise.all([idbDelete(IDB_IMG_KEY), idbDelete(IDB_MASK_KEY), idbDelete(IDB_KEY)]);
          return;
        }
        const db = await openSessionDB();
        const imageBlob = S.persistBlob || (await exportImageBlob());
        if (seq !== S.imgPersistSeq || !db || !imageBlob) return;
        await new Promise((resolve, reject) => {
          const tx = db.transaction(IDB_STORE, 'readwrite');
          writeFrameRecords(tx.objectStore(IDB_STORE), imageBlob);
          tx.oncomplete = resolve;
          tx.onabort = () => reject(tx.error);
        });
      })
      .catch((err) => console.warn('[canvas image persist]', err));
  }, IMAGE_PERSIST_DEBOUNCE_MS);
}

function writeFrameRecords(store, imageBlob) {
  store.put({ imageBlob, w: S.w, h: S.h, sourceGenId: S.sourceGenId, updatedAt: Date.now() }, IDB_IMG_KEY);
  store.put(buildMaskPersistRecord(), IDB_MASK_KEY);
  store.delete(IDB_KEY);
}

function cancelIdleSave() {
  if (S.maskPersistIdleId && typeof cancelIdleCallback === 'function') {
    cancelIdleCallback(S.maskPersistIdleId);
  }
  S.maskPersistIdleId = 0;
}

function scheduleMaskPersist() {
  clearTimeout(S.maskPersistTimer);
  cancelIdleSave();
  const seq = ++S.maskPersistSeq;
  S.maskPersistTimer = setTimeout(() => {
    S.maskPersistTimer = null;
    if (S.drawing) {
      scheduleMaskPersist();
      return;
    }
    const runSave = () => {
      S.maskPersistIdleId = 0;
      if (seq !== S.maskPersistSeq) return;
      if (S.drawing) {
        scheduleMaskPersist();
        return;
      }
      idbWriteChain = idbWriteChain
        .then(async () => {
          if (seq !== S.maskPersistSeq || !S.hasImg || !S.w || !S.h) return;
          await idbPut(IDB_MASK_KEY, buildMaskPersistRecord());
        })
        .catch((err) => console.warn('[canvas mask persist]', err));
    };
    if (typeof requestIdleCallback === 'function') {
      S.maskPersistIdleId = requestIdleCallback(runSave, { timeout: 2000 });
    } else {
      runSave();
    }
  }, MASK_PERSIST_DEBOUNCE_MS);
}

function schedulePersist({ maskOnly = true } = {}) {
  scheduleMaskPersist();
  if (!maskOnly) {
    scheduleImagePersist();
  }
}

/* ---------------- Low-Level Helpers ---------------- */

function canvasToPngBlob(canvas) {
  return new Promise((resolve) => {
    if (!canvas || !canvas.width || !canvas.height) {
      resolve(null);
      return;
    }
    canvas.toBlob((blob) => resolve(blob || null), 'image/png');
  });
}

function loadHtmlImage(source) {
  return new Promise((resolve, reject) => {
    let objectUrl = null;
    const im = new Image();
    const cleanup = () => {
      if (objectUrl) {
        URL.revokeObjectURL(objectUrl);
        objectUrl = null;
      }
    };
    im.onload = () => {
      cleanup();
      resolve(im);
    };
    im.onerror = () => {
      cleanup();
      reject(new Error('Failed to decode image'));
    };
    if (source instanceof Blob) {
      objectUrl = URL.createObjectURL(source);
      im.src = objectUrl;
    } else if (typeof source === 'string' && source.length > 0) {
      im.src = source;
    } else {
      reject(new Error('Unsupported image source'));
    }
  });
}

function markDirty(x0, y0, x1, y1) {
  if (!S.w || !S.h) return;
  const cx0 = Math.max(0, Math.floor(x0));
  const cy0 = Math.max(0, Math.floor(y0));
  const cx1 = Math.min(S.w, Math.ceil(x1));
  const cy1 = Math.min(S.h, Math.ceil(y1));
  if (cx1 <= cx0 || cy1 <= cy0) return;
  if (!S.dirty) {
    S.dirty = { x0: cx0, y0: cy0, x1: cx1, y1: cy1 };
  } else {
    if (cx0 < S.dirty.x0) S.dirty.x0 = cx0;
    if (cy0 < S.dirty.y0) S.dirty.y0 = cy0;
    if (cx1 > S.dirty.x1) S.dirty.x1 = cx1;
    if (cy1 > S.dirty.y1) S.dirty.y1 = cy1;
  }
}

function ensureScratchCtx(w, h) {
  if (!scratchCanvas) {
    scratchCanvas = document.createElement('canvas');
    scratchCtx = scratchCanvas.getContext('2d', { willReadFrequently: true });
  }
  if (scratchCanvas.width !== w || scratchCanvas.height !== h) {
    scratchCanvas.width = w;
    scratchCanvas.height = h;
  }
  return scratchCtx;
}

function ensureUploadCtx(w, h) {
  if (!uploadCanvas) {
    uploadCanvas = document.createElement('canvas');
    uploadCtx = uploadCanvas.getContext('2d');
  }
  if (uploadCanvas.width !== w || uploadCanvas.height !== h) {
    uploadCanvas.width = w;
    uploadCanvas.height = h;
  }
  return uploadCtx;
}

function getBasePixelData() {
  if (!S.hasImg || !S.w || !S.h || !els?.base) return null;
  if (S.basePixelData && S.basePixelData.length === S.w * S.h * 4) {
    return S.basePixelData;
  }
  const tmp = document.createElement('canvas');
  tmp.width = S.w;
  tmp.height = S.h;
  const tctx = tmp.getContext('2d', { willReadFrequently: true });
  tctx.drawImage(els.base, 0, 0, S.w, S.h);
  S.basePixelData = tctx.getImageData(0, 0, S.w, S.h).data;
  tmp.width = 0;
  tmp.height = 0;
  return S.basePixelData;
}

function activateLassoLayer() {
  if (!els?.lasso || !S.w || !S.h) return;
  if (els.lasso.width !== S.w || els.lasso.height !== S.h) {
    els.lasso.width = S.w;
    els.lasso.height = S.h;
    els.lasso.style.width = `${S.w}px`;
    els.lasso.style.height = `${S.h}px`;
  }
  els.lasso.style.display = 'block';
}

function deactivateLassoLayer() {
  if (!els?.lasso) return;
  if (lctx && els.lasso.width && els.lasso.height) {
    lctx.clearRect(0, 0, els.lasso.width, els.lasso.height);
  }
  els.lasso.width = 0;
  els.lasso.height = 0;
  els.lasso.style.width = '';
  els.lasso.style.height = '';
  els.lasso.style.display = 'none';
}

function restorePatchToCanvas(x, y, w, h, alphaSlice) {
  if (!alphaSlice || w <= 0 || h <= 0 || !mctx) return;
  const uctx = ensureUploadCtx(w, h);
  const img = uctx.createImageData(w, h);
  const d = img.data;
  const [r, g, b] = MASK_RGB;
  for (let i = 0, p = 0; i < alphaSlice.length; i++, p += 4) {
    const a = alphaSlice[i];
    if (a > 0) {
      d[p] = r;
      d[p + 1] = g;
      d[p + 2] = b;
      d[p + 3] = a;
    }
  }
  uctx.putImageData(img, 0, 0);
  mctx.save();
  mctx.globalCompositeOperation = 'source-over';
  mctx.clearRect(x, y, w, h);
  mctx.drawImage(uploadCanvas, 0, 0, w, h, x, y, w, h);
  mctx.restore();
  if (w * h > 1048576) {
    uploadCanvas.width = 1;
    uploadCanvas.height = 1;
  }
}

function restoreAlpha(alpha) {
  if (!alpha || alpha.length !== S.w * S.h) return;
  S.alpha = new Uint8Array(alpha);
  let activeCount = 0;
  for (let i = 0; i < S.alpha.length; i++) {
    if (S.alpha[i] > ALPHA_THRESHOLD) activeCount++;
  }
  S.maskPixels = activeCount;
  restorePatchToCanvas(0, 0, S.w, S.h, S.alpha);
}

function computeHasMask() {
  if (!S.hasImg || !S.w || !S.h) {
    S.maskPixels = 0;
    return false;
  }
  return S.maskPixels >= MASK_MIN_PIXELS;
}

function emitChange() {
  const snapshot = getCanvasState();
  setState({
    isDirty: S.hasMask,
    canvasHasImage: S.hasImg,
    canvasHasMask: S.hasMask,
    canvasDims: { w: S.w, h: S.h },
  });
  for (const fn of changeListeners) {
    try {
      fn(snapshot);
    } catch (err) {
      console.error('[canvas listener]', err);
    }
  }
}

/* ---------------- UI & View Sync ---------------- */

function updateSliderFill(inputEl) {
  if (!inputEl) return;
  const min = Number(inputEl.min || 0);
  const max = Number(inputEl.max || 100);
  const val = Number(inputEl.value || 0);
  const pct = max > min ? ((val - min) / (max - min)) * 100 : 0;
  inputEl.style.setProperty('--p', `${Math.max(0, Math.min(100, pct))}%`);
}

function setSize(v) {
  const clamped = Math.max(4, Math.min(256, Math.round(Number(v) || 64)));
  S.size = clamped;
  if (els?.sizeSlider) {
    els.sizeSlider.value = String(clamped);
    updateSliderFill(els.sizeSlider);
  }
  if (els?.sizeVal) els.sizeVal.textContent = String(clamped);
  cursorUpdate();
}

function setTolerance(v) {
  const clamped = Math.max(1, Math.min(128, Math.round(Number(v) || 32)));
  S.tolerance = clamped;
  if (els?.tolSlider) {
    els.tolSlider.value = String(clamped);
    updateSliderFill(els.tolSlider);
  }
  if (els?.tolVal) els.tolVal.textContent = String(clamped);
}

function cancelActiveStroke() {
  const hadActive = Boolean(S.dirty || S.drawing);
  if (S.strokeRaf) {
    cancelAnimationFrame(S.strokeRaf);
    S.strokeRaf = 0;
  }
  if (S.cursorRaf) {
    cancelAnimationFrame(S.cursorRaf);
    S.cursorRaf = 0;
  }
  S.pendingSegs.length = 0;
  S.strokePts = [];
  S.strokeErase = false;
  if (S.lassoRaf) {
    cancelAnimationFrame(S.lassoRaf);
    S.lassoRaf = 0;
  }
  if (S.dirty && S.alpha) {
    const { x0: bx, y0: by, x1, y1 } = S.dirty;
    const bw = x1 - bx;
    const bh = y1 - by;
    if (bw > 0 && bh > 0) {
      const patch = new Uint8Array(bw * bh);
      for (let dy = 0; dy < bh; dy++) {
        const srcRow = (by + dy) * S.w + bx;
        patch.set(S.alpha.subarray(srcRow, srcRow + bw), dy * bw);
      }
      restorePatchToCanvas(bx, by, bw, bh, patch);
    }
    S.dirty = null;
  }
  if (!S.drawing) {
    if (hadActive) emitChange();
    return;
  }
  S.drawing = false;
  S.last = null;
  S.pts = [];
  S.lassoErase = false;
  deactivateLassoLayer();
  emitChange();
}

function setTool(tool) {
  if (!['brush', 'eraser', 'lasso', 'wand'].includes(tool)) return;
  if (S.drawing) cancelActiveStroke();
  if (S.tool === 'wand' && tool !== 'wand' && samSession.active) {
    commitSamSession();
  }
  S.tool = tool;
  if (!els) return;
  els.root.querySelectorAll('[data-tool]').forEach((b) => {
    b.classList.toggle('on', b.dataset.tool === tool);
  });
  els.stage.classList.remove('brush', 'eraser', 'lasso', 'wand');
  els.stage.classList.add(tool);

  updateWandToolbar();

  if (tool === 'wand') {
    if (samAvailable !== true) {
      refreshSamAvailability();
    } else if (S.hasImg && isSamActiveMode()) {
      ensureSamEncoded();
    }
  }

  updateButtonsAndBadges();
  cursorUpdate();
}

function updateButtonsAndBadges() {
  if (!els) return;
  const hasAnyPaint = S.hasMask || S.maskPixels > 0;
  if (els.btnUndo) {
    els.btnUndo.disabled = !(S.undo.length || S.frameUndo.length || samSession.active);
    els.btnUndo.title = samSession.active
      ? 'Undo last SAM point/box (Ctrl+Z / Backspace)'
      : 'Undo (Ctrl+Z)';
  }
  if (els.btnRedo) els.btnRedo.disabled = !(S.redo.length || S.frameRedo.length);
  if (els.btnGrow) els.btnGrow.disabled = !hasAnyPaint;
  if (els.btnShrink) els.btnShrink.disabled = !hasAnyPaint;
  if (els.btnInvert) els.btnInvert.disabled = !S.hasImg;
  if (els.btnClear) {
    els.btnClear.disabled = !S.hasImg;
    els.btnClear.title =
      samSession.active && !hasAnyPaint
        ? 'Cancel active Smart Wand selection'
        : hasAnyPaint
          ? 'Clear mask (Ctrl+Z to undo)'
          : 'Remove base image (asks confirmation)';
  }
  if (els.dimsBadge) {
    els.dimsBadge.textContent = S.hasImg ? `${S.w} × ${S.h}` : '';
    els.dimsBadge.classList.toggle('hidden', !S.hasImg);
  }
  if (els.statusDot && els.statusBadge) {
    if (!S.hasImg) {
      els.statusDot.style.background = 'var(--fs-line-3)';
      els.statusBadge.textContent = 'No image loaded';
      els.statusBadge.style.color = 'var(--fs-mut)';
    } else if (samEncoding) {
      els.statusDot.style.background = '#fbbf24';
      els.statusBadge.textContent = 'SAM analyzing image…';
      els.statusBadge.style.color = '#fcd34d';
    } else if (samSession.active) {
      const pCount = samSession.points.length;
      const promptDesc = pCount
        ? `${pCount} pt${pCount > 1 ? 's' : ''}${samSession.box ? ' + box' : ''}`
        : 'box';
      const opDesc = samSession.subtract ? ' · sub' : '';
      els.statusDot.style.background = '#38bdf8';
      els.statusBadge.textContent = `${promptDesc}${opDesc} · LMB + / RMB − · Click dot or Ctrl+Z: undo · Enter: apply`;
      els.statusBadge.style.color = '#7dd3fc';
    } else if (S.tool === 'wand' && isSamActiveMode()) {
      if (S.hasMask) {
        els.statusDot.style.background = 'var(--fs-acc)';
        els.statusBadge.textContent = 'Mask active · Click: +pt · Drag: box · Alt/RMB: −exclude';
        els.statusBadge.style.color = 'var(--fs-acc)';
      } else {
        els.statusDot.style.background = '#38bdf8';
        els.statusBadge.textContent = 'Smart Wand · Click: +pt · Drag: box · Right-click: −exclude';
        els.statusBadge.style.color = '#7dd3fc';
      }
    } else if (S.hasMask) {
      els.statusDot.style.background = 'var(--fs-acc)';
      els.statusBadge.textContent = 'Mask active — red zone only';
      els.statusBadge.style.color = 'var(--fs-acc)';
    } else if (S.maskPixels > 0) {
      els.statusDot.style.background = '#fbbf24';
      els.statusBadge.textContent = 'Mask too small (<100 px) — paint larger area';
      els.statusBadge.style.color = '#fcd34d';
    } else {
      els.statusDot.style.background = 'var(--fs-mut)';
      els.statusBadge.textContent = 'No mask — full frame edit';
      els.statusBadge.style.color = 'var(--fs-mut)';
    }
  }
}

function refreshStageRect() {
  cachedStageRect = els?.stage ? els.stage.getBoundingClientRect() : null;
  return cachedStageRect;
}

function applyView() {
  if (!els) return;
  els.view.style.transform = `translate3d(${S.tx}px, ${S.ty}px, 0) scale(${S.s})`;
  els.view.classList.toggle('is-pixelated', S.s >= 3);
  if (els.zoomVal) {
    const zText = `${Math.round(S.s * 100)}%`;
    if (zText !== lastZoomText) {
      lastZoomText = zText;
      els.zoomVal.textContent = zText;
    }
  }
  if (!S.pan) {
    cursorUpdate();
  }
}

function scheduleViewUpdate() {
  if (S.viewRaf) return;
  S.viewRaf = requestAnimationFrame(() => {
    S.viewRaf = 0;
    applyView();
  });
}

function fit() {
  if (!els || !S.hasImg || !S.w || !S.h) return;
  const r = refreshStageRect();
  if (!r || r.width < 10 || r.height < 10) {
    S.needsFit = true;
    return;
  }
  S.needsFit = false;
  S.userZoomed = false;
  S.s = Math.min(r.width / S.w, r.height / S.h) * 0.96;
  S.tx = (r.width - S.w * S.s) / 2;
  S.ty = (r.height - S.h * S.s) / 2;
  applyView();
}

function zoomAt(factor, cx, cy) {
  if (!S.hasImg || !S.w) return;
  const ns = Math.max(0.05, Math.min(16, S.s * factor));
  const k = ns / S.s;
  S.tx = cx - (cx - S.tx) * k;
  S.ty = cy - (cy - S.ty) * k;
  S.s = ns;
  S.userZoomed = true;
  applyView();
  if (samSession.active || samSession.draggingBox) {
    renderSamOverlay();
  }
}

function stageCenter() {
  const r = cachedStageRect || refreshStageRect();
  if (!r) return [0, 0];
  return [r.width / 2, r.height / 2];
}

function toImg(ev) {
  const r = cachedStageRect || refreshStageRect();
  if (!r || !S.s) return [0, 0];
  return [
    (ev.clientX - r.left - S.tx) / S.s,
    (ev.clientY - r.top - S.ty) / S.s,
  ];
}

function cursorUpdate(ev) {
  if (!els?.cursor) return;
  if (ev && typeof ev.clientX === 'number' && typeof ev.clientY === 'number') {
    S.pointerX = ev.clientX;
    S.pointerY = ev.clientY;
  }
  const showBrush =
    S.hasImg &&
    S.hover &&
    !S.space &&
    !S.pan &&
    (S.tool === 'brush' || S.tool === 'eraser');
  if (!showBrush) {
    if (lastCursorVisible) {
      els.cursor.style.display = 'none';
      lastCursorVisible = false;
    }
    return;
  }
  if (!lastCursorVisible) {
    els.cursor.style.display = 'block';
    lastCursorVisible = true;
  }
  const d = Math.max(4, S.size * S.s);
  if (d !== lastCursorDiam) {
    lastCursorDiam = d;
    els.cursor.style.width = `${d}px`;
    els.cursor.style.height = `${d}px`;
  }
  if (S.pointerX !== null && S.pointerY !== null) {
    const r = cachedStageRect || refreshStageRect();
    if (r) {
      els.cursor.style.transform = `translate3d(${S.pointerX - r.left - d / 2}px, ${S.pointerY - r.top - d / 2}px, 0)`;
    }
  }
}

function scheduleCursorUpdate(ev) {
  if (ev && typeof ev.clientX === 'number' && typeof ev.clientY === 'number') {
    S.pointerX = ev.clientX;
    S.pointerY = ev.clientY;
  }
  if (S.cursorRaf) return;
  S.cursorRaf = requestAnimationFrame(() => {
    S.cursorRaf = 0;
    cursorUpdate();
  });
}

/* ---------------- Undo / Redo & Commit ---------------- */

function pushUndoEntry(entry) {
  S.undo.push(entry);
  if (S.undo.length > MAX_UNDO) S.undo.shift();
  S.redo = [];
  S.frameRedo = [];
}

function captureFrame({ keepRedo = true } = {}) {
  if (!S.hasImg) return { pixels: null, bytes: 0, sourceGenId: S.sourceGenId };
  const pixels = bctx.getImageData(0, 0, S.w, S.h);
  let bytes = pixels.data.byteLength + S.alpha.byteLength;
  const copyMaskHistory = (history) => {
    const tail = [];
    for (let i = history.length - 1; i >= 0; i--) {
      const entry = history[i];
      const size = entry.before.byteLength + entry.after.byteLength
        + (entry._ser?.beforeRle.byteLength ?? 0) + (entry._ser?.afterRle.byteLength ?? 0);
      if (size + bytes > MAX_FRAME_HISTORY_BYTES / 2) break;
      bytes += size;
      tail.unshift(entry);
    }
    return tail;
  };
  const undo = copyMaskHistory(S.undo);
  const redo = keepRedo ? copyMaskHistory(S.redo) : [];
  return { pixels, alpha: S.alpha, undo, redo, bytes, sourceGenId: S.sourceGenId, resultToCanvas: S.resultToCanvas };
}

function pushFrame(stack, frame) {
  stack.push(frame);
  while (
    S.frameUndo.length + S.frameRedo.length > MAX_FRAME_HISTORY ||
    [...S.frameUndo, ...S.frameRedo].reduce((sum, item) => sum + item.bytes, 0) > MAX_FRAME_HISTORY_BYTES
  ) {
    if (stack.length > 1) stack.shift();
    else (stack === S.frameUndo ? S.frameRedo : S.frameUndo).shift();
  }
}

function rememberFrame() {
  const frame = captureFrame({ keepRedo: false });
  S.frameRedo = [];
  pushFrame(S.frameUndo, frame);
}

function moveFrame(from, to) {
  if (!from.length) return false;
  if (S.drawing) cancelActiveStroke();
  const current = captureFrame();
  const frame = from.pop();
  pushFrame(to, current);
  if (!frame.pixels) {
    clearCanvasAll({ history: 'keep', sourceGenId: frame.sourceGenId });
    return true;
  }
  const { width, height } = frame.pixels;
  resetCanvasSurface(width, height, ++S.loadSeq);
  bctx.putImageData(frame.pixels, 0, 0);
  S.sourceGenId = frame.sourceGenId;
  S.resultToCanvas = frame.resultToCanvas;
  S.undo = frame.undo;
  S.redo = frame.redo;
  restoreAlpha(frame.alpha);
  finishFrameChange(true);
  return true;
}

export function undoCanvasReplacement() {
  return moveFrame(S.frameUndo, S.frameRedo);
}

function commitMaskChange({ persist = true, maskOnly = true } = {}) {
  S.hasMask = computeHasMask();
  updateButtonsAndBadges();
  emitChange();
  if (persist) schedulePersist({ maskOnly });
}

function commitDirtyStroke(strokeSpec = null) {
  if (!S.dirty || !S.alpha || !strokeSpec || !Array.isArray(strokeSpec.pts) || !strokeSpec.pts.length) {
    S.dirty = null;
    commitMaskChange({ persist: true, maskOnly: true });
    return;
  }
  const { x0: bx, y0: by, x1, y1 } = S.dirty;
  S.dirty = null;
  const bw = x1 - bx;
  const bh = y1 - by;
  if (bw <= 0 || bh <= 0) {
    commitMaskChange({ persist: true, maskOnly: true });
    return;
  }

  const pts = strokeSpec.pts;
  if (strokeSpec.kind === 'lasso' && pts.length <= 2) {
    commitMaskChange({ persist: true, maskOnly: true });
    return;
  }

  const sctx = ensureScratchCtx(bw, bh);
  sctx.clearRect(0, 0, bw, bh);
  sctx.save();
  sctx.translate(-bx, -by);
  if (strokeSpec.kind === 'lasso') {
    sctx.fillStyle = '#ffffff';
    sctx.beginPath();
    for (let i = 0; i < pts.length; i++) {
      if (i) sctx.lineTo(pts[i][0], pts[i][1]);
      else sctx.moveTo(pts[i][0], pts[i][1]);
    }
    sctx.closePath();
    sctx.fill();
  } else {
    const strokeSize = strokeSpec.size || S.size;
    sctx.fillStyle = '#ffffff';
    sctx.beginPath();
    sctx.arc(pts[0][0], pts[0][1], strokeSize / 2, 0, Math.PI * 2);
    sctx.fill();
    if (pts.length >= 2) {
      sctx.strokeStyle = '#ffffff';
      sctx.lineWidth = strokeSize;
      sctx.lineCap = 'round';
      sctx.lineJoin = 'round';
      sctx.beginPath();
      sctx.moveTo(pts[0][0], pts[0][1]);
      for (let i = 1; i < pts.length; i++) {
        sctx.lineTo(pts[i][0], pts[i][1]);
      }
      sctx.stroke();
    }
  }
  sctx.restore();

  const patch = sctx.getImageData(0, 0, bw, bh).data;
  if (bw * bh > 1048576) {
    scratchCanvas.width = 1;
    scratchCanvas.height = 1;
  }

  const before = new Uint8Array(bw * bh);
  const after = new Uint8Array(bw * bh);
  const erase = Boolean(strokeSpec.erase);
  let changed = false;

  for (let dy = 0; dy < bh; dy++) {
    const rowOff = (by + dy) * S.w + bx;
    const pRow = dy * bw;
    for (let dx = 0; dx < bw; dx++) {
      const aIdx = rowOff + dx;
      const pIdx = pRow + dx;
      const oldA = S.alpha[aIdx];
      const sa = patch[pIdx * 4 + 3];
      let newA = oldA;
      if (sa > 0) {
        if (!erase) {
          newA = sa === 255 ? 255 : Math.min(255, sa + (((oldA * (255 - sa) + 127) / 255) | 0));
        } else {
          newA = sa === 255 ? 0 : (((oldA * (255 - sa) + 127) / 255) | 0);
        }
      }
      before[pIdx] = oldA;
      after[pIdx] = newA;
      if (oldA !== newA) {
        changed = true;
        const wasOn = oldA > ALPHA_THRESHOLD;
        const isOn = newA > ALPHA_THRESHOLD;
        if (!wasOn && isOn) S.maskPixels++;
        else if (wasOn && !isOn) S.maskPixels--;
        S.alpha[aIdx] = newA;
      }
    }
  }

  if (changed) {
    S.maskEpoch++;
    S.wandEpoch++;
    pushUndoEntry({ kind: 'patch', x: bx, y: by, w: bw, h: bh, before, after });
  }
  commitMaskChange({ persist: true, maskOnly: true });
}

function applyHistoryEntry(entry, useBefore) {
  if (!entry || !S.alpha) return;
  if (entry.kind === 'patch') {
    const src = useBefore ? entry.before : entry.after;
    const { x: bx, y: by, w: bw, h: bh } = entry;
    for (let dy = 0; dy < bh; dy++) {
      const rowOff = (by + dy) * S.w + bx;
      const pRow = dy * bw;
      for (let dx = 0; dx < bw; dx++) {
        const aIdx = rowOff + dx;
        const oldA = S.alpha[aIdx];
        const newA = src[pRow + dx];
        if (oldA !== newA) {
          const wasOn = oldA > ALPHA_THRESHOLD;
          const isOn = newA > ALPHA_THRESHOLD;
          if (!wasOn && isOn) S.maskPixels++;
          else if (wasOn && !isOn) S.maskPixels--;
          S.alpha[aIdx] = newA;
        }
      }
    }
    restorePatchToCanvas(bx, by, bw, bh, src);
  } else if (entry.kind === 'full') {
    restoreAlpha(useBefore ? entry.before : entry.after);
  }
}

function undo() {
  if (!S.undo.length) return undoCanvasReplacement();
  if (samSession.active) cancelSamSession();
  S.maskEpoch++;
  S.wandEpoch++;
  const entry = S.undo.pop();
  applyHistoryEntry(entry, true);
  S.redo.push(entry);
  commitMaskChange({ persist: true, maskOnly: true });
}

function redo() {
  if (!S.redo.length) return moveFrame(S.frameRedo, S.frameUndo);
  if (samSession.active) cancelSamSession();
  S.maskEpoch++;
  S.wandEpoch++;
  const entry = S.redo.pop();
  applyHistoryEntry(entry, false);
  S.undo.push(entry);
  if (S.undo.length > MAX_UNDO) S.undo.shift();
  commitMaskChange({ persist: true, maskOnly: true });
}

/* ---------------- Drawing Tools ---------------- */

function stamp(x, y) {
  const sz = S.drawing ? S.strokeSize || S.size : S.size;
  const erase = S.drawing ? S.strokeErase : S.tool === 'eraser';
  mctx.save();
  mctx.globalCompositeOperation = erase ? 'destination-out' : 'source-over';
  mctx.fillStyle = '#ff2d2d';
  mctx.beginPath();
  mctx.arc(x, y, sz / 2, 0, Math.PI * 2);
  mctx.fill();
  mctx.restore();
  const pad = sz / 2 + 2;
  markDirty(x - pad, y - pad, x + pad, y + pad);
}

function flushPendingSegs() {
  if (S.strokeRaf) {
    cancelAnimationFrame(S.strokeRaf);
    S.strokeRaf = 0;
  }
  if (!S.pendingSegs.length || !S.last) return;
  const pts = S.pendingSegs;
  const start = S.last;
  const sz = S.strokeSize || S.size;
  const erase = S.strokeErase;
  let minX = start[0];
  let maxX = start[0];
  let minY = start[1];
  let maxY = start[1];

  mctx.save();
  mctx.globalCompositeOperation = erase ? 'destination-out' : 'source-over';
  mctx.strokeStyle = '#ff2d2d';
  mctx.lineWidth = sz;
  mctx.lineCap = 'round';
  mctx.lineJoin = 'round';
  mctx.beginPath();
  mctx.moveTo(start[0], start[1]);
  for (let i = 0; i < pts.length; i++) {
    const p = pts[i];
    if (p[0] < minX) minX = p[0];
    if (p[0] > maxX) maxX = p[0];
    if (p[1] < minY) minY = p[1];
    if (p[1] > maxY) maxY = p[1];
    mctx.lineTo(p[0], p[1]);
  }
  mctx.stroke();
  mctx.restore();

  const pad = sz / 2 + 2;
  markDirty(minX - pad, minY - pad, maxX + pad, maxY + pad);
  S.last = pts[pts.length - 1];
  S.pendingSegs.length = 0;
  cursorUpdate();
}

function scheduleLassoPreview() {
  if (S.lassoRaf) return;
  S.lassoRaf = requestAnimationFrame(() => {
    S.lassoRaf = 0;
    if (S.drawing && S.tool === 'lasso') {
      lassoPreview();
    }
  });
}

function lassoPreview() {
  lctx.clearRect(0, 0, S.w, S.h);
  if (S.pts.length < 2) return;
  const lw = Math.max(1, 2 / S.s);
  const dash = [6 / S.s, 4 / S.s];

  // Dark under-stroke for contrast on bright photos
  lctx.save();
  lctx.lineWidth = lw + 1 / S.s;
  lctx.setLineDash([]);
  lctx.strokeStyle = 'rgba(0,0,0,0.65)';
  lctx.beginPath();
  S.pts.forEach((p, i) => (i ? lctx.lineTo(p[0], p[1]) : lctx.moveTo(p[0], p[1])));
  lctx.stroke();

  // Bright dashed top stroke
  lctx.lineWidth = lw;
  lctx.setLineDash(dash);
  lctx.strokeStyle = S.lassoErase ? '#fb7185' : '#ffffff';
  lctx.beginPath();
  S.pts.forEach((p, i) => (i ? lctx.lineTo(p[0], p[1]) : lctx.moveTo(p[0], p[1])));
  lctx.stroke();
  lctx.restore();
}

/**
 * Smart Magic Wand:
 * 1. Robust seed sampling: average 3x3 patch around click point to reject single-pixel noise/grain.
 * 2. Perceptual color space: weighted YCbCr separating Luminance from Chrominance.
 *    Smooth lighting transitions & natural shadows don't break selection, while real color differences stop it.
 * 3. Contiguous (4-connected BFS flood fill) or Global (full-image color match).
 * 4. Morphological hole filling: closes isolated 1-2px noise gaps & JPEG compression artifacts.
 * 5. Anti-aliased edge smoothing + subpixel grow: 3x3 box coverage feathering produces soft,
 *    halo-free borders ideal for AI inpainting without harsh 1-bit staircases.
 * Runs off the main thread in `wand_worker.js` with synchronous fallback if Worker is unavailable.
 */

let wandWorker = null;
let wandWorkerFailed = false;
let wandWorkerSeq = -1;
let wandReqSeq = 0;
let wandPending = 0;
let wandPendingGen = 0;
let samSegmentPromise = null;
let wandIdleResolvers = [];
let wandBusyTimer = 0;
const wandInFlightMeta = new Map();

const SAM_EDGE_STORAGE_KEY = 'fs_sam_edge_px';
const SAM_EDGE_DEFAULT = 2;
const SAM_EDGE_MIN = -4;
const SAM_EDGE_MAX = 8;

function loadSamEdgePx() {
  try {
    const raw = localStorage.getItem(SAM_EDGE_STORAGE_KEY);
    if (raw === null || raw === '') return SAM_EDGE_DEFAULT;
    const n = Number.parseInt(raw, 10);
    if (!Number.isFinite(n)) return SAM_EDGE_DEFAULT;
    return Math.max(SAM_EDGE_MIN, Math.min(SAM_EDGE_MAX, n));
  } catch {
    return SAM_EDGE_DEFAULT;
  }
}

let samAvailable = null; // null = unknown, true = ready on backend, false = fallback to local worker
let wandMode = 'sam'; // 'sam' | 'color'
let wandSubtractPref = false;
let samEdgePx = loadSamEdgePx();
let samEncoding = false;
let samEncodedKey = '';
let samEncodePromise = null;
let samEncodeKeyInFlight = '';
let samEncodeAbortCtrl = null;

let samOverlayCanvas = null;
let samOverlayCtx = null;

const samSession = {
  active: false,
  points: [], // { x, y, label }
  box: null, // [x1, y1, x2, y2] | null
  subtract: false,
  level: 'auto', // 'auto' | 's' | 'm' | 'l'
  resolvedLevel: null,
  preview: null, // { bMinX, bMinY, bw, bh, maskAlpha } | null
  history: [], // { type: 'point' } | { type: 'box', prevBox }
  dragStart: null,
  dragCurrent: null,
  dragAlt: false,
  draggingBox: false,
  hoveredPointIdx: -1,
  abortCtrl: null,
};

function isSamActiveMode() {
  return samAvailable !== false && wandMode === 'sam';
}

function updateWandToolbar() {
  if (!els) return;
  const isWand = S.tool === 'wand';
  const isLasso = S.tool === 'lasso';
  const samActive = isSamActiveMode();
  const showSam = isWand && samActive && S.hasImg;
  const showTol = isWand && !samActive;
  const showSize = !isWand && !isLasso;
  const showLasso = isLasso;
  els.toolVsep?.classList.toggle('hidden', !(showSize || showTol || showSam || showLasso));
  els.sizeWrap?.classList.toggle('hidden', !showSize);
  els.lassoHint?.classList.toggle('hidden', !showLasso);
  els.samWrap?.classList.toggle('hidden', !showSam);
  els.tolWrap?.classList.toggle('hidden', !showTol);
  els.wandModeGroupTop?.classList.toggle('hidden', !(showTol && samAvailable === true));

  const activeMode = samActive ? 'sam' : 'color';
  if (Array.isArray(els.wandModeBtns)) {
    for (const btn of els.wandModeBtns) {
      const isOn = btn.dataset.mode === activeMode;
      btn.classList.toggle('on', isOn);
      btn.setAttribute('aria-pressed', isOn ? 'true' : 'false');
    }
  }
  if (els.wandOpBtn) {
    const sub = samSession.active ? samSession.subtract : wandSubtractPref;
    els.wandOpBtn.textContent = sub ? 'Sub' : 'Add';
    els.wandOpBtn.classList.toggle('op-sub', sub);
  }
  if (els.wandLevelBtns) {
    els.wandLevelBtns.forEach((btn) => {
      const lvl = btn.dataset.level;
      btn.classList.toggle('on', lvl === samSession.level);
      btn.classList.toggle(
        'resolved-hint',
        Boolean(samSession.active && samSession.level === 'auto' && lvl === samSession.resolvedLevel),
      );
    });
  }
  if (els.wandEdgeVal) {
    els.wandEdgeVal.textContent = samEdgePx > 0 ? `+${samEdgePx}px` : `${samEdgePx}px`;
    els.wandEdgeVal.classList.toggle('on', samEdgePx > 0);
    els.wandEdgeVal.classList.toggle('op-sub', samEdgePx < 0);
  }
  if (els.wandEdgeDec) {
    els.wandEdgeDec.disabled = samEdgePx <= SAM_EDGE_MIN;
  }
  if (els.wandEdgeInc) {
    els.wandEdgeInc.disabled = samEdgePx >= SAM_EDGE_MAX;
  }
  if (els.wandApplyBtn) {
    const ready = Boolean(samSession.active && samSession.preview);
    els.wandApplyBtn.disabled = !ready;
    els.wandApplyBtn.classList.toggle('apply-ready', ready);
  }
  if (els.wandCancelBtn) {
    els.wandCancelBtn.disabled = !samSession.active;
  }
}

function setSamEdgePx(nextPx) {
  const n = Number(nextPx);
  const clamped = Number.isFinite(n) ? Math.max(SAM_EDGE_MIN, Math.min(SAM_EDGE_MAX, Math.round(n))) : SAM_EDGE_DEFAULT;
  if (clamped === samEdgePx) return;
  samEdgePx = clamped;
  try {
    localStorage.setItem(SAM_EDGE_STORAGE_KEY, String(samEdgePx));
  } catch {
    /* ignore storage errors */
  }
  updateWandToolbar();
  if (samSession.active && (samSession.points.length || samSession.box)) {
    runSamSegment();
  }
}

function setWandBusy(busy) {
  if (wandBusyTimer) {
    clearTimeout(wandBusyTimer);
    wandBusyTimer = 0;
  }
  els?.stage?.classList.toggle('wand-busy', Boolean(busy));
  if (!busy && wandIdleResolvers.length) {
    const resolvers = wandIdleResolvers.splice(0, wandIdleResolvers.length);
    for (const resolve of resolvers) resolve();
  }
}

export async function waitForPendingMaskWork(timeoutMs = 15000) {
  const deadline = Date.now() + Math.max(0, Number(timeoutMs) || 0);
  while (samSegmentPromise || wandPending > 0) {
    const remaining = deadline - Date.now();
    if (remaining <= 0) break;
    const waiters = [];
    if (samSegmentPromise) waiters.push(samSegmentPromise.catch(() => {}));
    if (wandPending > 0) {
      waiters.push(new Promise((resolve) => wandIdleResolvers.push(resolve)));
    }
    let timerId = 0;
    await Promise.race([
      Promise.allSettled(waiters),
      new Promise((resolve) => {
        timerId = setTimeout(resolve, remaining);
      }),
    ]);
    if (timerId) clearTimeout(timerId);
  }
}

function clearWandWorkerImage() {
  wandWorkerSeq = -1;
  wandInFlightMeta.clear();
  wandPending = 0;
  wandPendingGen++;
  samEncoding = false;
  samEncodedKey = '';
  samEncodePromise = null;
  samEncodeKeyInFlight = '';
  if (samSession.abortCtrl) {
    try {
      samSession.abortCtrl.abort();
    } catch {
      /* ignore */
    }
    samSession.abortCtrl = null;
  }
  if (samEncodeAbortCtrl) {
    try {
      samEncodeAbortCtrl.abort();
    } catch {
      /* ignore */
    }
    samEncodeAbortCtrl = null;
  }
  setWandBusy(false);
  if (wandWorker) {
    try {
      wandWorker.postMessage({ type: 'clearImage' });
    } catch {
      /* ignore */
    }
  }
}

export async function refreshSamAvailability() {
  const prev = samAvailable;
  try {
    const res = await fetch('/api/wand/status');
    if (!res.ok) {
      samAvailable = false;
    } else {
      const data = await res.json();
      samAvailable = Boolean(data?.available);
    }
  } catch {
    samAvailable = false;
  }

  if (samAvailable === true) {
    samEncodedKey = '';
    if (prev !== true) {
      wandMode = 'sam';
    }
    updateWandToolbar();
    updateButtonsAndBadges();
    if (S.tool === 'wand' && S.hasImg && isSamActiveMode()) {
      ensureSamEncoded();
    }
  } else {
    samEncodedKey = '';
    if (samSession.active || samSession.draggingBox) {
      cancelSamSession();
    }
    updateWandToolbar();
    updateButtonsAndBadges();
  }
  return samAvailable;
}

async function probeSamAvailability() {
  return refreshSamAvailability();
}

function buildSamUploadBlob() {
  return new Promise((resolve) => {
    if (!S.hasImg || !S.w || !S.h || !els?.base) {
      resolve(null);
      return;
    }
    const maxSide = 1024;
    const scale = Math.min(1, maxSide / Math.max(S.w, S.h));
    const tw = Math.max(1, Math.round(S.w * scale));
    const th = Math.max(1, Math.round(S.h * scale));
    const tmp = document.createElement('canvas');
    tmp.width = tw;
    tmp.height = th;
    const tctx = tmp.getContext('2d');
    tctx.drawImage(els.base, 0, 0, tw, th);
    tmp.toBlob(
      (blob) => {
        tmp.width = 0;
        tmp.height = 0;
        resolve(blob);
      },
      'image/jpeg',
      0.92,
    );
  });
}

function currentSamImageKey() {
  return S.imageUid || `wand-${SAM_CLIENT_ID}-${S.loadSeq}-${S.w}x${S.h}`;
}

async function ensureSamEncoded() {
  if (!S.hasImg || !S.w || !S.h || samAvailable === false) return false;
  const key = currentSamImageKey();
  if (samEncodedKey === key) return true;
  if (samEncodePromise && samEncodeKeyInFlight === key) {
    return samEncodePromise;
  }

  const seq = S.loadSeq;
  const w0 = S.w;
  const h0 = S.h;
  if (samEncodeAbortCtrl) {
    try {
      samEncodeAbortCtrl.abort();
    } catch {
      /* ignore */
    }
  }
  const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
  samEncodeAbortCtrl = ctrl;
  samEncodeKeyInFlight = key;
  samEncoding = true;
  updateButtonsAndBadges();
  const p = (async () => {
    try {
      const blob = await buildSamUploadBlob();
      if (!blob || seq !== S.loadSeq || ctrl?.signal.aborted) return false;
      const fd = new FormData();
      fd.append('image', blob, 'wand.jpg');
      fd.append('image_key', key);
      fd.append('orig_w', String(w0));
      fd.append('orig_h', String(h0));
      const res = await fetch('/api/wand/encode', {
        method: 'POST',
        body: fd,
        signal: ctrl?.signal,
      });
      if (res.status === 503) {
        samAvailable = false;
        updateWandToolbar();
        return false;
      }
      if (!res.ok) return false;
      samAvailable = true;
      if (seq === S.loadSeq) samEncodedKey = key;
      return seq === S.loadSeq;
    } catch {
      return false;
    } finally {
      if (samEncodeAbortCtrl === ctrl) {
        samEncodeAbortCtrl = null;
      }
      if (samEncodeKeyInFlight === key) {
        samEncodePromise = null;
        samEncodeKeyInFlight = '';
        samEncoding = false;
        updateButtonsAndBadges();
      }
    }
  })();
  samEncodePromise = p;
  return p;
}

async function decodeMaskPngAlpha(blob, bw, bh) {
  const bmp = await createImageBitmap(blob);
  try {
    const tmp = document.createElement('canvas');
    tmp.width = bw;
    tmp.height = bh;
    const tctx = tmp.getContext('2d', { willReadFrequently: true });
    tctx.drawImage(bmp, 0, 0, bw, bh);
    const rgba = tctx.getImageData(0, 0, bw, bh).data;
    tmp.width = 0;
    tmp.height = 0;
    const out = new Uint8Array(bw * bh);
    for (let i = 0; i < out.length; i++) {
      out[i] = rgba[i * 4];
    }
    return out;
  } finally {
    bmp.close();
  }
}

function renderSamOverlay() {
  if (!lctx || !S.hasImg || !S.w || !S.h) return;
  if (!samSession.active && !samSession.draggingBox) {
    lctx.clearRect(0, 0, S.w, S.h);
    deactivateLassoLayer();
    return;
  }

  activateLassoLayer();
  lctx.clearRect(0, 0, S.w, S.h);

  const pv = samSession.preview;
  if (pv && pv.maskAlpha && pv.bw > 0 && pv.bh > 0) {
    if (!samOverlayCanvas) {
      samOverlayCanvas = document.createElement('canvas');
      samOverlayCtx = samOverlayCanvas.getContext('2d');
    }
    if (samOverlayCanvas.width !== pv.bw || samOverlayCanvas.height !== pv.bh) {
      samOverlayCanvas.width = pv.bw;
      samOverlayCanvas.height = pv.bh;
    }
    const imgData = samOverlayCtx.createImageData(pv.bw, pv.bh);
    const dst = imgData.data;
    const src = pv.maskAlpha;
    const [pr, pg, pb] = samSession.subtract ? [251, 146, 60] : [56, 189, 248];
    for (let i = 0, off = 0; i < src.length; i++, off += 4) {
      const a = src[i];
      if (!a) continue;
      dst[off] = pr;
      dst[off + 1] = pg;
      dst[off + 2] = pb;
      dst[off + 3] = Math.round(a * 0.52);
    }
    samOverlayCtx.putImageData(imgData, 0, 0);
    lctx.drawImage(samOverlayCanvas, pv.bMinX, pv.bMinY);
  }

  const drawBox = samSession.draggingBox && samSession.dragStart && samSession.dragCurrent
    ? [
        Math.min(samSession.dragStart[0], samSession.dragCurrent[0]),
        Math.min(samSession.dragStart[1], samSession.dragCurrent[1]),
        Math.max(samSession.dragStart[0], samSession.dragCurrent[0]),
        Math.max(samSession.dragStart[1], samSession.dragCurrent[1]),
      ]
    : samSession.box;

  if (drawBox) {
    const [bx1, by1, bx2, by2] = drawBox;
    const lw = Math.max(1.2, 2 / S.s);
    lctx.save();
    lctx.lineWidth = lw + 1 / S.s;
    lctx.setLineDash([]);
    lctx.strokeStyle = 'rgba(0, 0, 0, 0.65)';
    lctx.strokeRect(bx1, by1, bx2 - bx1, by2 - by1);

    lctx.lineWidth = lw;
    lctx.setLineDash([6 / S.s, 4 / S.s]);
    lctx.strokeStyle = '#38bdf8';
    lctx.strokeRect(bx1, by1, bx2 - bx1, by2 - by1);
    lctx.restore();
  }

  if (samSession.points.length) {
    const baseR = Math.max(3.5, 5.5 / S.s);
    const strokeW = Math.max(1.2, 2 / S.s);
    lctx.save();
    for (let i = 0; i < samSession.points.length; i++) {
      const pt = samSession.points[i];
      const hovered = i === samSession.hoveredPointIdx;
      const r = hovered ? baseR * 1.32 : baseR;
      if (hovered) {
        lctx.beginPath();
        lctx.arc(pt.x, pt.y, r + 2.5 / S.s, 0, Math.PI * 2);
        lctx.strokeStyle = '#fbbf24';
        lctx.lineWidth = Math.max(1.5, 2.2 / S.s);
        lctx.stroke();
      }
      lctx.beginPath();
      lctx.arc(pt.x, pt.y, r, 0, Math.PI * 2);
      lctx.fillStyle = pt.label > 0 ? '#22c55e' : '#ef4444';
      lctx.fill();
      lctx.lineWidth = strokeW;
      lctx.strokeStyle = '#ffffff';
      lctx.stroke();
      if (hovered) {
        const xr = r * 0.42;
        lctx.beginPath();
        lctx.moveTo(pt.x - xr, pt.y - xr);
        lctx.lineTo(pt.x + xr, pt.y + xr);
        lctx.moveTo(pt.x + xr, pt.y - xr);
        lctx.lineTo(pt.x - xr, pt.y + xr);
        lctx.lineWidth = Math.max(1.2, 1.8 / S.s);
        lctx.strokeStyle = '#ffffff';
        lctx.stroke();
      }
    }
    lctx.restore();
  }
}

function findSamPointAt(imgX, imgY) {
  if (!samSession.active || !samSession.points.length) return -1;
  const hitR = Math.max(8, 11 / S.s);
  const hitRSq = hitR * hitR;
  for (let i = samSession.points.length - 1; i >= 0; i--) {
    const pt = samSession.points[i];
    const dx = pt.x - imgX;
    const dy = pt.y - imgY;
    if (dx * dx + dy * dy <= hitRSq) return i;
  }
  return -1;
}

function removeSamPointAt(idx) {
  if (idx < 0 || idx >= samSession.points.length) return false;
  const [removed] = samSession.points.splice(idx, 1);
  samSession.hoveredPointIdx = -1;
  els?.stage?.classList.remove('wand-pt-hover');
  samSession.history = samSession.history.filter((h) => !(h.type === 'point' && h.pt === removed));
  if (!samSession.points.length && !samSession.box) {
    cancelSamSession();
    return true;
  }
  renderSamOverlay();
  updateWandToolbar();
  updateButtonsAndBadges();
  runSamSegment();
  return true;
}

function resetSamSessionState({ keepPref = true } = {}) {
  if (samSession.abortCtrl) {
    try {
      samSession.abortCtrl.abort();
    } catch {
      /* ignore */
    }
    samSession.abortCtrl = null;
  }
  samSession.active = false;
  samSession.points = [];
  samSession.box = null;
  samSession.resolvedLevel = null;
  samSession.preview = null;
  samSession.history = [];
  samSession.dragStart = null;
  samSession.dragCurrent = null;
  samSession.dragAlt = false;
  samSession.draggingBox = false;
  samSession.hoveredPointIdx = -1;
  els?.stage?.classList.remove('wand-pt-hover');
  setState({ samActive: false });
  samSession.subtract = keepPref ? wandSubtractPref : false;
  if (samOverlayCanvas && samOverlayCanvas.width > 1) {
    samOverlayCanvas.width = 1;
    samOverlayCanvas.height = 1;
  }
}

function cancelSamSession() {
  const hadSession = samSession.active || samSession.draggingBox;
  resetSamSessionState({ keepPref: true });
  if (lctx && S.w && S.h) {
    lctx.clearRect(0, 0, S.w, S.h);
  }
  deactivateLassoLayer();
  if (hadSession) {
    updateWandToolbar();
    updateButtonsAndBadges();
  }
}

export function commitPendingSam() {
  return commitSamSession();
}

function commitSamSession() {
  if (!samSession.active) return false;
  const pv = samSession.preview;
  const subtract = samSession.subtract;
  resetSamSessionState({ keepPref: true });
  if (lctx && S.w && S.h) {
    lctx.clearRect(0, 0, S.w, S.h);
  }
  deactivateLassoLayer();
  if (pv && pv.maskAlpha && S.hasImg && S.alpha) {
    applyWandPatch({ ...pv, subtract });
  }
  updateWandToolbar();
  updateButtonsAndBadges();
  return Boolean(pv);
}

function undoSamStep() {
  if (!samSession.active || !samSession.history.length) return false;
  const last = samSession.history.pop();
  if (last.type === 'point') {
    const pIdx = last.pt ? samSession.points.indexOf(last.pt) : samSession.points.length - 1;
    if (pIdx >= 0) samSession.points.splice(pIdx, 1);
    else samSession.points.pop();
  } else if (last.type === 'box') {
    samSession.box = last.prevBox || null;
  }
  samSession.hoveredPointIdx = -1;
  els?.stage?.classList.remove('wand-pt-hover');
  if (!samSession.points.length && !samSession.box) {
    cancelSamSession();
    return true;
  }
  renderSamOverlay();
  updateWandToolbar();
  updateButtonsAndBadges();
  runSamSegment();
  return true;
}

function runSamSegment() {
  if (!S.hasImg || !S.w || !S.h || !S.alpha || !samSession.active) return Promise.resolve();
  if (!samSession.points.length && !samSession.box) return Promise.resolve();

  const p = (async () => {
    if (samSession.abortCtrl) {
      try {
        samSession.abortCtrl.abort();
      } catch {
        /* ignore */
      }
    }
    const ctrl = new AbortController();
    samSession.abortCtrl = ctrl;

    const seq = S.loadSeq;
    const maskEpoch = S.maskEpoch;
    const myPendingGen = wandPendingGen;
    wandPending++;
    if (!wandBusyTimer) {
      wandBusyTimer = setTimeout(() => {
        wandBusyTimer = 0;
        if (wandPending > 0) els?.stage?.classList.add('wand-busy');
      }, 80);
    }

    try {
      const encoded = await ensureSamEncoded();
      if (ctrl.signal.aborted || !S.hasImg || !S.alpha || seq !== S.loadSeq || maskEpoch !== S.maskEpoch || !samSession.active) {
        return;
      }
      if (!encoded) {
        const firstPt = samSession.points[0];
        const wasSub = samSession.subtract;
        cancelSamSession();
        if (samAvailable === false) {
          updateWandToolbar();
          showToast('AI Wand unavailable — switched to Color Wand', 'warn', 2400);
          if (firstPt) magicWandWithWorkerOrSync(Math.floor(firstPt.x), Math.floor(firstPt.y), wasSub);
        }
        return;
      }

      const key = currentSamImageKey();
      const payload = {
        image_key: key,
        points: samSession.points.map((pt) => ({ x: pt.x, y: pt.y, label: pt.label })),
        box: samSession.box,
        level: samSession.level,
        expand_px: samEdgePx,
      };

      let res = await fetch('/api/wand/segment', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        signal: ctrl.signal,
      });

      if (res.status === 404 && !ctrl.signal.aborted && seq === S.loadSeq) {
        samEncodedKey = '';
        const reEncoded = await ensureSamEncoded();
        if (!reEncoded || ctrl.signal.aborted || seq !== S.loadSeq || !samSession.active) return;
        res = await fetch('/api/wand/segment', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: ctrl.signal,
        });
      }

      if (ctrl.signal.aborted || seq !== S.loadSeq || maskEpoch !== S.maskEpoch || !samSession.active) {
        return;
      }

      if (res.status === 204) {
        samSession.preview = null;
        samSession.resolvedLevel = null;
        renderSamOverlay();
        updateWandToolbar();
        updateButtonsAndBadges();
        return;
      }

      if (!res.ok) {
        if (res.status === 503) {
          samAvailable = false;
          const firstPt = samSession.points[0];
          const wasSub = samSession.subtract;
          cancelSamSession();
          updateWandToolbar();
          showToast('AI Wand unavailable — switched to Color Wand', 'warn', 2400);
          if (firstPt) magicWandWithWorkerOrSync(Math.floor(firstPt.x), Math.floor(firstPt.y), wasSub);
        } else {
          showToast(`Smart Wand failed (HTTP ${res.status})`, 'err', 2800);
        }
        return;
      }

      const x0 = Number(res.headers.get('X-Wand-X'));
      const y0 = Number(res.headers.get('X-Wand-Y'));
      const bw = Number(res.headers.get('X-Wand-W'));
      const bh = Number(res.headers.get('X-Wand-H'));
      const resolvedLvl = res.headers.get('X-Wand-Level') || null;
      if (!Number.isFinite(x0) || !Number.isFinite(y0) || bw <= 0 || bh <= 0) return;

      const blob = await res.blob();
      const maskAlpha = await decodeMaskPngAlpha(blob, bw, bh);
      if (ctrl.signal.aborted || !S.hasImg || !S.alpha || seq !== S.loadSeq || maskEpoch !== S.maskEpoch || !samSession.active) {
        return;
      }

      samSession.preview = { bMinX: x0, bMinY: y0, bw, bh, maskAlpha };
      samSession.resolvedLevel = resolvedLvl;
      renderSamOverlay();
      updateWandToolbar();
      updateButtonsAndBadges();
    } catch (err) {
      if (err?.name === 'AbortError') return;
      console.warn('[SAM wand failed]', err);
      if (!ctrl.signal.aborted && S.hasImg && S.alpha && seq === S.loadSeq && maskEpoch === S.maskEpoch) {
        const firstPt = samSession.points[0];
        const wasSub = samSession.subtract;
        cancelSamSession();
        if (firstPt) {
          magicWandWithWorkerOrSync(Math.floor(firstPt.x), Math.floor(firstPt.y), wasSub);
        }
      }
    } finally {
      if (samSession.abortCtrl === ctrl) {
        samSession.abortCtrl = null;
      }
      if (myPendingGen === wandPendingGen) {
        wandPending = Math.max(0, wandPending - 1);
        if (wandPending === 0) setWandBusy(false);
      }
    }
  })();

  samSegmentPromise = p;
  p.finally(() => {
    if (samSegmentPromise === p) samSegmentPromise = null;
  });
  return p;
}

function readBasePixelsFresh() {
  if (!S.hasImg || !S.w || !S.h || !els?.base) return null;
  const tmp = document.createElement('canvas');
  tmp.width = S.w;
  tmp.height = S.h;
  const tctx = tmp.getContext('2d', { willReadFrequently: true });
  tctx.drawImage(els.base, 0, 0, S.w, S.h);
  const data = tctx.getImageData(0, 0, S.w, S.h).data;
  tmp.width = 0;
  tmp.height = 0;
  return data;
}

function applyWandPatch({ bMinX, bMinY, bw, bh, maskAlpha, subtract }) {
  if (!S.hasImg || !S.w || !S.h || !S.alpha || !maskAlpha) return;
  const w = S.w;
  const before = new Uint8Array(bw * bh);
  const after = new Uint8Array(bw * bh);
  for (let dy = 0; dy < bh; dy++) {
    const srcRow = (bMinY + dy) * w + bMinX;
    const sub = S.alpha.subarray(srcRow, srcRow + bw);
    before.set(sub, dy * bw);
    after.set(sub, dy * bw);
  }

  let changed = false;
  for (let dy = 0; dy < bh; dy++) {
    const aRow = (bMinY + dy) * w + bMinX;
    const pRow = dy * bw;
    for (let dx = 0; dx < bw; dx++) {
      const alpha = maskAlpha[pRow + dx];
      if (!alpha) continue;
      const aIdx = aRow + dx;
      const pIdx = pRow + dx;
      const oldA = S.alpha[aIdx];
      const newA = subtract ? Math.max(0, oldA - alpha) : Math.max(oldA, alpha);
      if (oldA !== newA) {
        changed = true;
        const wasOn = oldA > ALPHA_THRESHOLD;
        const isOn = newA > ALPHA_THRESHOLD;
        if (!wasOn && isOn) S.maskPixels++;
        else if (wasOn && !isOn) S.maskPixels--;
        S.alpha[aIdx] = newA;
        after[pIdx] = newA;
      }
    }
  }

  if (changed) {
    S.maskEpoch++;
    restorePatchToCanvas(bMinX, bMinY, bw, bh, after);
    pushUndoEntry({ kind: 'patch', x: bMinX, y: bMinY, w: bw, h: bh, before, after });
    commitMaskChange({ persist: true, maskOnly: true });
  }
}

function ensureWandWorker() {
  if (wandWorkerFailed || typeof Worker === 'undefined') return null;
  if (wandWorker) return wandWorker;
  try {
    const workerUrl = new URL('./wand_worker.js', import.meta.url);
    wandWorker = new Worker(workerUrl, { type: 'module' });
    wandWorker.onmessage = (ev) => {
      const msg = ev.data;
      if (!msg || msg.type !== 'result') return;
      const hadMeta = wandInFlightMeta.has(msg.reqId);
      const meta = wandInFlightMeta.get(msg.reqId);
      if (hadMeta) {
        wandInFlightMeta.delete(msg.reqId);
        wandPending = Math.max(0, wandPending - 1);
        if (wandPending === 0) setWandBusy(false);
      }

      if (!S.hasImg || !S.alpha || S.drawing || msg.seq !== S.loadSeq || msg.wandEpoch !== S.wandEpoch) {
        return;
      }
      if (msg.reason === 'stale-image' && meta) {
        wandWorkerSeq = -1;
        magicWandSyncFallback(meta.ix, meta.iy, meta.subtract, meta.contiguous, meta.tolerance);
        return;
      }
      if (!msg.empty && msg.maskAlpha) {
        applyWandPatch({
          bMinX: msg.bMinX,
          bMinY: msg.bMinY,
          bw: msg.bw,
          bh: msg.bh,
          maskAlpha: msg.maskAlpha,
          subtract: msg.subtract,
        });
      }
    };
    wandWorker.onerror = (err) => {
      console.warn('[magic wand worker error, falling back to sync]', err);
      wandWorkerFailed = true;
      const pending = Array.from(wandInFlightMeta.values());
      wandInFlightMeta.clear();
      wandPending = 0;
      wandPendingGen++;
      wandWorkerSeq = -1;
      setWandBusy(false);
      try {
        wandWorker?.terminate();
      } catch {
        /* ignore */
      }
      wandWorker = null;
      for (const meta of pending) {
        if (S.hasImg && S.alpha && meta.seq === S.loadSeq && meta.wandEpoch === S.wandEpoch) {
          magicWandSyncFallback(meta.ix, meta.iy, meta.subtract, meta.contiguous, meta.tolerance);
        }
      }
    };
    return wandWorker;
  } catch (err) {
    console.warn('[magic wand worker init failed, using sync]', err);
    wandWorkerFailed = true;
    wandWorker = null;
    return null;
  }
}

function magicWandSyncFallback(ix, iy, subtract = false, contiguous = true, tolerance = S.tolerance) {
  if (!S.hasImg || !S.w || !S.h || !S.alpha) return;
  const baseData = getBasePixelData();
  if (!baseData) return;
  const res = computeWandMask(
    { ix, iy, w: S.w, h: S.h, tolerance, contiguous },
    baseData,
  );
  if (!res.empty && res.maskAlpha) {
    applyWandPatch({
      bMinX: res.bMinX,
      bMinY: res.bMinY,
      bw: res.bw,
      bh: res.bh,
      maskAlpha: res.maskAlpha,
      subtract,
    });
  }
}

function magicWandAt(x, y, subtract = false) {
  if (!S.hasImg || !S.w || !S.h || !S.alpha) return;
  const ix = Math.floor(x);
  const iy = Math.floor(y);
  if (ix < 0 || iy < 0 || ix >= S.w || iy >= S.h) return;
  magicWandWithWorkerOrSync(ix, iy, subtract);
}

function magicWandWithWorkerOrSync(ix, iy, subtract = false) {

  const worker = ensureWandWorker();
  if (!worker) {
    magicWandSyncFallback(ix, iy, subtract, true, S.tolerance);
    return;
  }

  const seq = S.loadSeq;
  const maskEpoch = S.maskEpoch;
  const wandEpoch = S.wandEpoch;
  const reqId = ++wandReqSeq;
  const contiguous = true;
  const tolerance = S.tolerance;

  const payload = {
    type: 'run',
    reqId,
    seq,
    maskEpoch,
    wandEpoch,
    w: S.w,
    h: S.h,
    ix,
    iy,
    tolerance,
    contiguous,
    subtract: Boolean(subtract),
  };

  let transfer = [];
  if (wandWorkerSeq !== seq) {
    const px = readBasePixelsFresh();
    if (!px) return;
    wandWorkerSeq = seq;
    payload.buffer = px.buffer;
    transfer = [px.buffer];
  }

  wandInFlightMeta.set(reqId, { ix, iy, subtract: Boolean(subtract), contiguous, tolerance, seq, maskEpoch, wandEpoch });
  wandPending++;
  if (!wandBusyTimer) {
    wandBusyTimer = setTimeout(() => {
      wandBusyTimer = 0;
      if (wandPending > 0) els?.stage?.classList.add('wand-busy');
    }, 80);
  }

  try {
    worker.postMessage(payload, transfer);
  } catch (err) {
    console.warn('[magic wand postMessage failed, using sync]', err);
    wandInFlightMeta.delete(reqId);
    wandPending = Math.max(0, wandPending - 1);
    if (wandPending === 0) setWandBusy(false);
    wandWorkerSeq = -1;
    magicWandSyncFallback(ix, iy, subtract, contiguous, tolerance);
  }
}

export function morphMask(radius = 2) {
  if (!S.hasImg || !S.w || !S.h || !S.alpha || !radius) return;
  if (S.drawing) cancelActiveStroke();
  if (samSession.active) commitSamSession();
  S.maskEpoch++;
  S.wandEpoch++;
  const w = S.w;
  const h = S.h;
  const total = w * h;
  const srcA = S.alpha;
  if (S.maskPixels === 0) {
    let anyActive = false;
    for (let i = 0; i < total; i++) {
      if (srcA[i] > ALPHA_THRESHOLD) {
        anyActive = true;
        break;
      }
    }
    if (!anyActive) return;
  }

  const before = srcA.slice();
  const grow = radius > 0;
  const r = Math.min(8, Math.max(1, Math.abs(Math.round(radius))));
  const tmp = new Uint8Array(total);
  const out = new Uint8Array(total);

  // Separable 1D horizontal pass (max for grow, min for shrink)
  for (let y = 0; y < h; y++) {
    const row = y * w;
    for (let x = 0; x < w; x++) {
      let best = grow ? 0 : 255;
      const x0 = Math.max(0, x - r);
      const x1 = Math.min(w - 1, x + r);
      for (let nx = x0; nx <= x1; nx++) {
        const v = srcA[row + nx];
        if (grow ? v > best : v < best) best = v;
      }
      tmp[row + x] = best;
    }
  }
  // Separable 1D vertical pass
  for (let y = 0; y < h; y++) {
    const row = y * w;
    const y0 = Math.max(0, y - r);
    const y1 = Math.min(h - 1, y + r);
    for (let x = 0; x < w; x++) {
      let best = grow ? 0 : 255;
      for (let ny = y0; ny <= y1; ny++) {
        const v = tmp[ny * w + x];
        if (grow ? v > best : v < best) best = v;
      }
      out[row + x] = best;
    }
  }

  restoreAlpha(out);
  pushUndoEntry({ kind: 'full', before, after: out.slice() });
  commitMaskChange({ persist: true, maskOnly: true });
}

export function invertMask() {
  if (!S.hasImg || !S.w || !S.h || !S.alpha) return;
  if (S.drawing) cancelActiveStroke();
  if (samSession.active) commitSamSession();
  S.maskEpoch++;
  S.wandEpoch++;
  const total = S.w * S.h;
  const before = S.alpha.slice();
  const after = new Uint8Array(total);
  for (let i = 0; i < total; i++) {
    after[i] = before[i] > ALPHA_THRESHOLD ? 0 : 255;
  }
  restoreAlpha(after);
  pushUndoEntry({ kind: 'full', before, after: after.slice() });
  commitMaskChange({ persist: true, maskOnly: true });
}

/* ---------------- Image & Mask Loading ---------------- */

async function applyMaskImageToLayer(maskSource, expectedSeq = null, expectedEpoch = null) {
  if (!maskSource || !S.hasImg || !S.w || !S.h) return false;
  const im = await loadHtmlImage(maskSource);
  if (
    (expectedSeq !== null && expectedSeq !== S.loadSeq) ||
    (expectedEpoch !== null && expectedEpoch !== S.maskEpoch) ||
    !S.hasImg ||
    !S.w ||
    !S.h
  ) {
    return false;
  }
  applyDecodedMask(im);
  return true;
}

function applyDecodedMask(im) {
  const tmp = document.createElement('canvas');
  tmp.width = S.w;
  tmp.height = S.h;
  const tctx = tmp.getContext('2d', { willReadFrequently: true });
  tctx.drawImage(im, 0, 0, S.w, S.h);
  const src = tctx.getImageData(0, 0, S.w, S.h).data;
  if (!S.alpha || S.alpha.length !== S.w * S.h) {
    S.alpha = new Uint8Array(S.w * S.h);
  }
  let activeCount = 0;

  for (let i = 0, aIdx = 0; i < src.length; i += 4, aIdx++) {
    const r = src[i];
    const g = src[i + 1];
    const b = src[i + 2];
    const a = src[i + 3];
    // Supports both B&W server masks (rgb=white/black, a=255) and red RGBA overlays
    const isGray = r === g && g === b;
    const effAlpha = isGray ? Math.min(a, r) : a;
    if (effAlpha > ALPHA_THRESHOLD) {
      S.alpha[aIdx] = effAlpha;
      activeCount++;
    } else {
      S.alpha[aIdx] = 0;
    }
  }
  tmp.width = 0;
  tmp.height = 0;
  S.maskPixels = activeCount;
  restorePatchToCanvas(0, 0, S.w, S.h, S.alpha);
}

/**
 * Load an image (File, Blob, URL, or dataURL) into the canvas.
 * Optionally loads a matching mask overlay.
 */
export async function loadCanvasImage(
  source,
  {
    maskSource = null, maskAlpha = null, undoHistory = null, redoHistory = null,
    resetMask = true, persist = true, trackReplacement = true, sourceGenId = null, resultToCanvas = false,
  } = {}
) {
  if (!els) return null;
  const seq = ++S.loadSeq;
  const im = await loadHtmlImage(source);
  const mask = maskSource ? await loadHtmlImage(maskSource).catch((err) => {
    console.warn('[canvas load mask]', err);
    return null;
  }) : null;
  if (seq !== S.loadSeq) return null;

  const natW = im.naturalWidth;
  const natH = im.naturalHeight;
  if (!natW || !natH) {
    throw new Error('Image has zero dimensions');
  }

  const k = Math.min(1, MAXSIDE / Math.max(natW, natH));
  const w = Math.max(1, Math.round(natW * k));
  const h = Math.max(1, Math.round(natH * k));

  if (S.drawing) cancelActiveStroke();
  const sameDims = S.hasImg && S.w === w && S.h === h;
  const preservedAlpha = !resetMask && sameDims && S.hasMask ? S.alpha : null;
  if (trackReplacement) rememberFrame();
  resetCanvasSurface(w, h, seq);
  S.sourceGenId = sourceGenId;
  S.resultToCanvas = resultToCanvas;
  bctx.drawImage(im, 0, 0, w, h);

  if (source instanceof Blob && w === natW && h === natH) {
    S.persistBlob = source;
    if (source.type === 'image/png') {
      S.baseBlob = source;
      S.baseBlobPromise = Promise.resolve(source);
    }
  }

  if (mask) applyDecodedMask(mask);
  else if (maskAlpha && maskAlpha.length === w * h) restoreAlpha(maskAlpha);
  else if (preservedAlpha) restoreAlpha(preservedAlpha);
  if (Array.isArray(undoHistory)) S.undo = undoHistory.slice(-MAX_UNDO);
  if (Array.isArray(redoHistory)) S.redo = redoHistory.slice(-MAX_UNDO);
  finishFrameChange(persist);
  return { w, h };
}

function resetCanvasSurface(w, h, seq) {
  S.pan = null;
  S.panLast = null;
  els.stage.classList.remove('panning');
  S.imageUid = `${SAM_CLIENT_ID}-${seq}-${Date.now().toString(36)}`;
  cancelSamSession();
  if (S.viewRaf) {
    cancelAnimationFrame(S.viewRaf);
    S.viewRaf = 0;
  }
  [els.base, els.mask].forEach((c) => {
    c.width = w;
    c.height = h;
    c.style.width = `${w}px`;
    c.style.height = `${h}px`;
  });
  els.view.style.width = `${w}px`;
  els.view.style.height = `${h}px`;

  S.w = w;
  S.h = h;
  S.hasImg = true;
  S.alpha = new Uint8Array(w * h);
  S.maskPixels = 0;
  S.dirty = null;
  S.strokePts = [];
  S.strokeErase = false;
  S.strokeSize = S.size;
  S.basePixelData = null;
  S.maskEpoch++;
  S.wandEpoch++;
  clearWandWorkerImage();
  S.baseBlob = null;
  S.baseBlobPromise = null;
  S.persistBlob = null;
  S.undo = [];
  S.redo = [];

  deactivateLassoLayer();
}

function finishFrameChange(persist) {
  els.stage.classList.add('has');
  fit();
  updateWandToolbar();
  commitMaskChange({ persist, maskOnly: false });
  if (S.tool === 'wand' && isSamActiveMode()) {
    ensureSamEncoded();
  }
}

export async function loadCanvasMask(maskSource, { persist = true } = {}) {
  if (!S.hasImg || !S.w || !S.h || !S.alpha || !maskSource) return false;
  if (samSession.active) cancelSamSession();
  if (S.drawing || S.pan || S.strokeRaf || S.lassoRaf || S.pendingSegs.length) {
    cancelActiveStroke();
    S.pan = null;
    S.panLast = null;
    els?.stage?.classList.remove('panning');
  }
  const seq = S.loadSeq;
  const epoch0 = S.maskEpoch;
  const w0 = S.w;
  const h0 = S.h;
  const before = S.alpha.slice();
  const applied = await applyMaskImageToLayer(maskSource, seq, epoch0);
  if (
    !applied ||
    seq !== S.loadSeq ||
    S.maskEpoch !== epoch0 ||
    S.w !== w0 ||
    S.h !== h0 ||
    !S.alpha ||
    S.alpha.length !== before.length
  ) {
    return false;
  }
  S.maskEpoch++;
  S.wandEpoch++;
  pushUndoEntry({ kind: 'full', before, after: S.alpha.slice() });
  commitMaskChange({ persist, maskOnly: true });
  return true;
}

export function clearCanvasMask({ persist = true } = {}) {
  if (samSession.active) cancelSamSession();
  if (!S.hasImg || !S.alpha || (!S.hasMask && S.maskPixels === 0)) return false;
  S.maskEpoch++;
  S.wandEpoch++;
  const before = S.alpha.slice();
  S.alpha.fill(0);
  S.maskPixels = 0;
  S.dirty = null;
  mctx.clearRect(0, 0, S.w, S.h);
  lctx.clearRect(0, 0, S.w, S.h);
  pushUndoEntry({ kind: 'full', before, after: new Uint8Array(S.w * S.h) });
  commitMaskChange({ persist, maskOnly: true });
  return true;
}

export function clearCanvasAll({ persist = true, history = 'reset', sourceGenId = null } = {}) {
  if (!els) return;
  if (history === 'record' && S.hasImg) {
    if (S.drawing) cancelActiveStroke();
    rememberFrame();
  } else if (history === 'reset') {
    S.frameUndo = [];
    S.frameRedo = [];
  }
  S.loadSeq++;
  if (S.strokeRaf) {
    cancelAnimationFrame(S.strokeRaf);
    S.strokeRaf = 0;
  }
  if (S.cursorRaf) {
    cancelAnimationFrame(S.cursorRaf);
    S.cursorRaf = 0;
  }
  S.pendingSegs.length = 0;
  S.strokePts = [];
  S.strokeErase = false;
  if (S.lassoRaf) {
    cancelAnimationFrame(S.lassoRaf);
    S.lassoRaf = 0;
  }
  if (S.viewRaf) {
    cancelAnimationFrame(S.viewRaf);
    S.viewRaf = 0;
  }
  S.hasImg = false;
  S.sourceGenId = sourceGenId;
  S.resultToCanvas = false;
  S.hasMask = false;
  S.maskPixels = 0;
  S.alpha = null;
  S.dirty = null;
  S.basePixelData = null;
  S.maskEpoch++;
  S.wandEpoch++;
  cancelSamSession();
  clearWandWorkerImage();
  S.drawing = false;
  S.pan = null;
  S.last = null;
  S.lassoErase = false;
  S.w = 0;
  S.h = 0;
  S.s = 1;
  S.tx = 0;
  S.ty = 0;
  S.userZoomed = false;
  S.needsFit = false;
  S.undo = [];
  S.redo = [];
  S.pts = [];
  S.baseBlob = null;
  S.baseBlobPromise = null;
  S.persistBlob = null;

  [els.base, els.mask].forEach((c) => {
    c.width = 0;
    c.height = 0;
    c.style.width = '';
    c.style.height = '';
  });
  for (const aux of [scratchCanvas, uploadCanvas, samOverlayCanvas]) {
    if (aux) {
      aux.width = 0;
      aux.height = 0;
    }
  }
  deactivateLassoLayer();
  els.stage.classList.remove('has', 'drag', 'pan', 'panning');
  if (els.zoomVal) {
    lastZoomText = '100%';
    els.zoomVal.textContent = '100%';
  }
  cursorUpdate();
  updateWandToolbar();
  updateButtonsAndBadges();
  emitChange();
  if (persist) schedulePersist({ maskOnly: false });
}

async function handleClearButton() {
  if (!S.hasImg) return;
  if (S.hasMask || S.maskPixels > 0 || samSession.active) {
    if (S.hasMask || S.maskPixels > 0) {
      clearCanvasMask();
    } else {
      cancelSamSession();
    }
    return;
  }
  const ok = await showConfirmModal({
    title: 'Remove base image from canvas?',
    message: 'This will clear the base image and reset the Undo/Redo history for this canvas.',
    confirmLabel: 'Remove Image',
    kicker: 'Clear Canvas',
    danger: true,
  });
  if (ok) {
    clearCanvasAll();
    if (isCanvasFullscreen()) {
      exitCanvasFullscreen();
    }
  }
}

async function handleFileLoad(file) {
  if (!file) return;
  if (!file.type?.startsWith('image/')) {
    showToast('Unsupported file type — drop a PNG, JPEG, or WebP image', 'warn', 2800);
    return;
  }
  if (file.type === 'image/svg+xml') {
    showToast('SVG vector files are not supported — please use PNG, JPEG, or WebP', 'warn', 3200);
    return;
  }
  try {
    await loadCanvasImage(file, { resetMask: true, persist: true });
  } catch (err) {
    console.error('[canvas loadFile]', err);
    showToast(`Failed to load image: ${err.message}`, 'err', 3000);
  }
}

/* ---------------- Fullscreen ---------------- */

export function isCanvasFullscreen() {
  if (!els?.root) return false;
  return document.fullscreenElement === els.root || els.root.classList.contains('mc-fs');
}

function enterCssFullscreen() {
  if (!els?.root) return;
  els.root.classList.add('mc-fs');
  document.body.style.overflow = 'hidden';
  setTimeout(fit, 60);
}

function exitCanvasFullscreen() {
  if (!els?.root) return;
  if (document.fullscreenElement === els.root && document.exitFullscreen) {
    document.exitFullscreen().catch(() => {});
  }
  els.root.classList.remove('mc-fs');
  document.body.style.overflow = '';
  setTimeout(fit, 60);
}

function toggleFullscreen() {
  if (!els?.root) return;
  if (isCanvasFullscreen()) {
    exitCanvasFullscreen();
    return;
  }
  if (document.fullscreenEnabled && els.root.requestFullscreen) {
    let settled = false;
    const fallback = () => {
      if (settled) return;
      settled = true;
      if (document.fullscreenElement !== els.root) {
        enterCssFullscreen();
      } else {
        setTimeout(fit, 60);
      }
    };
    const guardTimer = setTimeout(fallback, 180);
    try {
      const p = els.root.requestFullscreen();
      if (p && typeof p.then === 'function') {
        p.then(() => {
          clearTimeout(guardTimer);
          fallback();
        }).catch(() => {
          clearTimeout(guardTimer);
          fallback();
        });
        return;
      }
    } catch (_) {
      clearTimeout(guardTimer);
    }
  }
  enterCssFullscreen();
}

/* ---------------- Lossless PNG Blob Exports ---------------- */

export async function exportImageBlob() {
  if (!S.hasImg || !S.w || !S.h || !els?.base) return null;
  const seq = S.loadSeq;
  if (S.baseBlob) return S.baseBlob;
  if (!S.baseBlobPromise) {
    S.baseBlobPromise = canvasToPngBlob(els.base)
      .then((blob) => {
        if (seq === S.loadSeq && S.hasImg) {
          if (blob) {
            S.baseBlob = blob;
          } else {
            S.baseBlobPromise = null;
          }
        }
        return blob;
      })
      .catch(() => {
        if (seq === S.loadSeq) S.baseBlobPromise = null;
        return null;
      });
  }
  const blob = await S.baseBlobPromise;
  return S.hasImg && S.loadSeq === seq ? blob : null;
}

/**
 * Exports binary black/white PNG Blob (white = painted red mask, black = untouched).
 * Returns null if no mask pixels exist.
 */
export async function exportMaskBlob({ commitSam = true, waitPending = true } = {}) {
  if (waitPending) {
    await waitForPendingMaskWork();
  }
  if (!S.hasImg || !S.w || !S.h || !S.alpha) return null;
  let alpha = S.alpha;
  if (samSession.active && samSession.preview) {
    if (commitSam) {
      commitSamSession();
      alpha = S.alpha;
    } else {
      const pv = samSession.preview;
      if (pv?.maskAlpha && pv.bw > 0 && pv.bh > 0) {
        const tmp = new Uint8Array(S.alpha);
        const subtract = Boolean(samSession.subtract);
        const w = S.w;
        for (let dy = 0; dy < pv.bh; dy++) {
          const aRow = (pv.bMinY + dy) * w + pv.bMinX;
          const pRow = dy * pv.bw;
          for (let dx = 0; dx < pv.bw; dx++) {
            const pa = pv.maskAlpha[pRow + dx];
            if (!pa) continue;
            const aIdx = aRow + dx;
            const oldA = tmp[aIdx];
            tmp[aIdx] = subtract ? Math.max(0, oldA - pa) : Math.max(oldA, pa);
          }
        }
        alpha = tmp;
      }
    }
  }
  const total = S.w * S.h;
  const off = document.createElement('canvas');
  off.width = S.w;
  off.height = S.h;
  const octx = off.getContext('2d');
  const img = octx.createImageData(S.w, S.h);
  const p = img.data;
  let active = 0;
  for (let i = 0; i < total; i++) {
    if (alpha[i] > EXPORT_ALPHA_THRESHOLD) active++;
  }
  const threshold = active >= MASK_MIN_PIXELS ? EXPORT_ALPHA_THRESHOLD : ALPHA_THRESHOLD;
  active = 0;
  for (let i = 0, off4 = 0; i < total; i++, off4 += 4) {
    const on = alpha[i] > threshold;
    if (on) active++;
    const v = on ? 255 : 0;
    p[off4] = v;
    p[off4 + 1] = v;
    p[off4 + 2] = v;
    p[off4 + 3] = 255;
  }
  if (active < MASK_MIN_PIXELS) {
    off.width = 0;
    off.height = 0;
    return null;
  }
  octx.putImageData(img, 0, 0);
  const blob = await canvasToPngBlob(off);
  off.width = 0;
  off.height = 0;
  return blob;
}

export async function exportCanvasBlobs({ commitSam = true, waitPending = true } = {}) {
  if (waitPending) {
    await waitForPendingMaskWork();
  }
  for (let attempt = 0; attempt < 2; attempt++) {
    const seq = S.loadSeq;
    const w = S.w;
    const h = S.h;
    const [image, mask] = await Promise.all([exportImageBlob(), exportMaskBlob({ commitSam, waitPending: false })]);
    if (S.loadSeq === seq) {
      return { image, mask, w, h };
    }
    if (!S.hasImg) {
      return { image: null, mask: null, w: 0, h: 0 };
    }
  }
  return { image: null, mask: null, w: 0, h: 0 };
}

export function getCanvasState() {
  return {
    hasImage: S.hasImg,
    hasMask: S.hasMask,
    maskPixels: S.maskPixels,
    maskTooSmall: Boolean(S.hasImg && !S.hasMask && S.maskPixels > 0),
    w: S.w,
    h: S.h,
    tool: S.tool,
    brushSize: S.size,
    wandTolerance: S.tolerance,
    zoom: S.s,
    loadSeq: S.loadSeq,
    sourceGenId: S.sourceGenId,
    resultToCanvas: S.resultToCanvas && Boolean(S.frameUndo.length),
  };
}

export function onCanvasChange(fn) {
  changeListeners.add(fn);
  return () => changeListeners.delete(fn);
}

/* ---------------- Delegated Actions & Shortcuts ---------------- */

let inputLockedReason = '';

export function setCanvasInputLocked(locked, reason = '') {
  inputLockedReason = locked ? (reason || 'Input image is not available with the selected model') : '';
}

export function loadCanvasFile(file) {
  if (inputLockedReason) {
    showToast(inputLockedReason, 'warn', 2800);
    return Promise.resolve(false);
  }
  return handleFileLoad(file);
}

export async function pasteImageFromClipboard() {
  if (inputLockedReason) {
    showToast(inputLockedReason, 'warn', 2800);
    return;
  }
  if (!navigator.clipboard?.read) {
    showToast('Press Ctrl+V to paste an image from clipboard', 'info', 2400);
    return;
  }
  try {
    const items = await navigator.clipboard.read();
    for (const item of items) {
      const imgType = item.types.find((t) => t.startsWith('image/'));
      if (imgType) {
        const blob = await item.getType(imgType);
        if (blob) {
          await handleFileLoad(blob);
          return;
        }
      }
    }
    showToast('No image found in clipboard', 'warn', 2200);
  } catch (err) {
    console.warn('[clipboard paste]', err);
    showToast('Clipboard access blocked — press Ctrl+V instead', 'info', 2600);
  }
}

export async function handleCanvasAction(action, el) {
  if (!els) return;
  switch (action) {
    case 'mc-open':
      if (inputLockedReason) {
        showToast(inputLockedReason, 'warn', 2800);
        return;
      }
      els.fileInput?.click();
      return;
    case 'mc-paste':
      return pasteImageFromClipboard();
    case 'mc-tool':
      if (samSession.active && samSegmentPromise && el.dataset.tool !== 'wand') {
        await waitForPendingMaskWork();
      }
      setTool(el.dataset.tool);
      return;
    case 'mc-wand-mode': {
      if (samAvailable !== true) return;
      const targetMode = el?.dataset?.mode;
      if (targetMode === 'sam' || targetMode === 'color') {
        if (targetMode === wandMode) return;
        if (targetMode === 'color') {
          if (samSession.active) commitSamSession();
          wandMode = 'color';
        } else {
          wandMode = 'sam';
          if (S.hasImg) ensureSamEncoded();
        }
      } else if (wandMode === 'sam') {
        if (samSession.active) commitSamSession();
        wandMode = 'color';
      } else {
        wandMode = 'sam';
        if (S.hasImg) ensureSamEncoded();
      }
      updateWandToolbar();
      updateButtonsAndBadges();
      return;
    }
    case 'mc-wand-op':
      if (samSession.active) {
        samSession.subtract = !samSession.subtract;
        renderSamOverlay();
      } else {
        wandSubtractPref = !wandSubtractPref;
        samSession.subtract = wandSubtractPref;
      }
      updateWandToolbar();
      updateButtonsAndBadges();
      return;
    case 'mc-wand-level': {
      const lvl = el?.dataset?.level;
      if (['auto', 's', 'm', 'l'].includes(lvl) && samSession.level !== lvl) {
        samSession.level = lvl;
        updateWandToolbar();
        if (samSession.active) runSamSegment();
      }
      return;
    }
    case 'mc-wand-edge': {
      const delta = Number(el?.dataset?.delta || 0);
      if (delta) setSamEdgePx(samEdgePx + delta);
      return;
    }
    case 'mc-wand-edge-reset':
      setSamEdgePx(samEdgePx === 0 ? SAM_EDGE_DEFAULT : 0);
      return;
    case 'mc-wand-apply':
      if (samSegmentPromise) await waitForPendingMaskWork();
      commitSamSession();
      return;
    case 'mc-wand-cancel':
      cancelSamSession();
      return;
    case 'mc-grow':
      if (samSession.active && samSegmentPromise) await waitForPendingMaskWork();
      morphMask(2);
      return;
    case 'mc-shrink':
      if (samSession.active && samSegmentPromise) await waitForPendingMaskWork();
      morphMask(-2);
      return;
    case 'mc-invert':
      if (samSession.active && samSegmentPromise) await waitForPendingMaskWork();
      invertMask();
      return;
    case 'mc-clear':
      handleClearButton();
      return;
    case 'mc-undo':
      if (samSession.active) undoSamStep();
      else undo();
      return;
    case 'mc-redo':
      redo();
      return;
    case 'mc-zoom-one':
      if (S.hasImg) {
        const [cx, cy] = stageCenter();
        zoomAt(1 / S.s, cx, cy);
      }
      return;
    case 'mc-zoom-fit':
      fit();
      return;
    case 'mc-zoom-in':
      if (S.hasImg) {
        const [cx, cy] = stageCenter();
        zoomAt(1.25, cx, cy);
      }
      return;
    case 'mc-zoom-out':
      if (S.hasImg) {
        const [cx, cy] = stageCenter();
        zoomAt(0.8, cx, cy);
      }
      return;
    case 'mc-fullscreen':
      toggleFullscreen();
      return;
    default:
      return;
  }
}

export function handleCanvasKey(ev) {
  if (!els) return false;

  // Escape cancels active SAM session first, or exits fullscreen canvas
  if (ev.key === 'Escape') {
    if (samSession.active && (state.activeTab === 'qwen' || isCanvasFullscreen())) {
      ev.preventDefault();
      cancelSamSession();
      return true;
    }
    if (isCanvasFullscreen()) {
      ev.preventDefault();
      exitCanvasFullscreen();
      return true;
    }
  }

  if (state.activeTab !== 'qwen' && !isCanvasFullscreen()) return false;
  if (inputLockedReason) return false;
  const mcCardCollapsed = document.getElementById('mc-card')?.classList.contains('is-collapsed');

  const ae = document.activeElement;
  const tag = (ae?.tagName || '').toLowerCase();
  const type = (ae?.type || '').toLowerCase();
  const inTextInput =
    ae &&
    ((tag === 'input' && type !== 'range' && type !== 'checkbox' && type !== 'button') ||
      tag === 'textarea' ||
      tag === 'select' ||
      ae.isContentEditable);
  if (inTextInput) return false;

  const k = ev.key.toLowerCase();
  const code = ev.code || '';

  if (mcCardCollapsed && !((ev.ctrlKey || ev.metaKey) && (code === 'KeyY' || k === 'y' || (ev.shiftKey && (code === 'KeyZ' || k === 'z'))) && S.frameRedo.length > 0)) {
    return false;
  }

  // Undo / Redo (layout-independent via ev.code)
  if ((ev.ctrlKey || ev.metaKey) && (code === 'KeyZ' || k === 'z')) {
    if (!S.hasImg && !S.frameUndo.length && !S.frameRedo.length) return false;
    ev.preventDefault();
    if (S.drawing) cancelActiveStroke();
    if (!ev.shiftKey && samSession.active) {
      undoSamStep();
      return true;
    }
    if (ev.shiftKey) redo();
    else undo();
    return true;
  }
  if ((ev.ctrlKey || ev.metaKey) && (code === 'KeyY' || k === 'y')) {
    if (!S.hasImg && !S.frameRedo.length) return false;
    ev.preventDefault();
    if (S.drawing) cancelActiveStroke();
    redo();
    return true;
  }

  if (ev.ctrlKey || ev.metaKey || ev.altKey) return false;

  if (ev.key === 'Enter' && samSession.active) {
    ev.preventDefault();
    if (samSegmentPromise) {
      waitForPendingMaskWork().then(() => {
        if (samSession.active) commitSamSession();
      });
    } else {
      commitSamSession();
    }
    return true;
  }
  if ((ev.key === 'Backspace' || ev.key === 'Delete') && samSession.active) {
    ev.preventDefault();
    undoSamStep();
    return true;
  }

  // Space pan (only when hovering canvas, focused inside canvas, or fullscreen)
  if (code === 'Space') {
    if (ae?.closest?.('button')) return false;
    if (S.hasImg && (S.hover || S.rootHover || isCanvasFullscreen() || els.root.contains(ae))) {
      ev.preventDefault();
      if (!S.space) {
        S.space = true;
        els.stage.classList.add('pan');
        cursorUpdate();
      }
      return true;
    }
    return false;
  }

  if (code === 'KeyB' || k === 'b') {
    setTool('brush');
    return true;
  }
  if (code === 'KeyE' || k === 'e') {
    setTool('eraser');
    return true;
  }
  if (code === 'KeyL' || k === 'l') {
    setTool('lasso');
    return true;
  }
  if (code === 'KeyW' || k === 'w') {
    setTool('wand');
    return true;
  }
  if (code === 'KeyI' || k === 'i') {
    if (S.hasImg) invertMask();
    return true;
  }
  if (code === 'KeyH' || k === 'h') {
    if (S.hasImg && els.mask && !S.peeking) {
      S.peeking = true;
      els.mask.style.opacity = '0';
    }
    return true;
  }
  if (code === 'BracketLeft' || ev.key === '[') {
    if (S.tool === 'wand') {
      if (isSamActiveMode()) {
        const order = ['s', 'm', 'l'];
        const cur = order.includes(samSession.level)
          ? samSession.level
          : order.includes(samSession.resolvedLevel)
            ? samSession.resolvedLevel
            : 'm';
        samSession.level = order[Math.max(0, order.indexOf(cur) - 1)];
        updateWandToolbar();
        if (samSession.active) runSamSegment();
      } else {
        setTolerance(S.tolerance - 4);
      }
    } else {
      setSize(S.size - (S.size > 64 ? 16 : 4));
    }
    return true;
  }
  if (code === 'BracketRight' || ev.key === ']') {
    if (S.tool === 'wand') {
      if (isSamActiveMode()) {
        const order = ['s', 'm', 'l'];
        const cur = order.includes(samSession.level)
          ? samSession.level
          : order.includes(samSession.resolvedLevel)
            ? samSession.resolvedLevel
            : 'm';
        samSession.level = order[Math.min(2, order.indexOf(cur) + 1)];
        updateWandToolbar();
        if (samSession.active) runSamSegment();
      } else {
        setTolerance(S.tolerance + 4);
      }
    } else {
      setSize(S.size + (S.size >= 64 ? 16 : 4));
    }
    return true;
  }
  if ((code === 'Digit0' || ev.key === '0') && S.hasImg && (S.hover || S.rootHover || isCanvasFullscreen())) {
    ev.preventDefault();
    fit();
    return true;
  }

  return false;
}

/* ---------------- Event Binding & Init ---------------- */

function bindEvents() {
  const { root, stage, fileInput, sizeSlider, tolSlider } = els;

  root.addEventListener('pointerenter', () => {
    S.rootHover = true;
  });
  root.addEventListener('pointerleave', () => {
    S.rootHover = false;
  });

  stage.addEventListener('pointerenter', () => {
    S.hover = true;
    refreshStageRect();
  });
  stage.addEventListener('pointerleave', () => {
    S.hover = false;
    if (samSession.hoveredPointIdx !== -1) {
      samSession.hoveredPointIdx = -1;
      stage.classList.remove('wand-pt-hover');
      renderSamOverlay();
    }
    cursorUpdate();
  });

  stage.addEventListener('contextmenu', (e) => {
    if (e.target.closest('#mc-sam-wrap')) return;
    if (S.tool === 'wand' && isSamActiveMode() && S.hasImg) {
      e.preventDefault();
    }
  });

  stage.addEventListener('pointerdown', (e) => {
    if (e.target.closest('#mc-sam-wrap')) return;
    if (document.activeElement !== stage) {
      stage.focus({ preventScroll: true });
    }
    refreshStageRect();
    if (!S.hasImg) {
      if (e.button === 0) fileInput.click();
      return;
    }
    if (e.button === 1 || S.space) {
      S.pan = { x: e.clientX, y: e.clientY, tx: S.tx, ty: S.ty };
      try {
        stage.setPointerCapture(e.pointerId);
      } catch (_) {}
      stage.classList.add('pan', 'panning');
      cursorUpdate();
      e.preventDefault();
      return;
    }

    if (S.tool === 'wand' && isSamActiveMode()) {
      if (e.button === 2) {
        if (samSession.active) {
          const p = toImg(e);
          const hitIdx = findSamPointAt(p[0], p[1]);
          if (hitIdx >= 0) {
            removeSamPointAt(hitIdx);
            return;
          }
          const ix = Math.floor(p[0]);
          const iy = Math.floor(p[1]);
          if (ix >= 0 && iy >= 0 && ix < S.w && iy < S.h) {
            const pt = { x: ix, y: iy, label: 0 };
            samSession.points.push(pt);
            samSession.history.push({ type: 'point', pt });
            renderSamOverlay();
            updateWandToolbar();
            updateButtonsAndBadges();
            runSamSegment();
          }
        }
        return;
      }
      if (e.button !== 0) return;
      const p = toImg(e);
      samSession.dragStart = p;
      samSession.dragCurrent = p;
      samSession.dragAlt = e.altKey;
      samSession.draggingBox = false;
      try {
        stage.setPointerCapture(e.pointerId);
      } catch (_) {}
      return;
    }

    if (e.button !== 0) return;

    const p = toImg(e);

    if (S.tool === 'wand') {
      magicWandAt(p[0], p[1], e.altKey);
      return;
    }

    try {
      stage.setPointerCapture(e.pointerId);
    } catch (_) {}
    S.dirty = null;
    S.drawing = true;
    setState({ isDirty: true });

    if (S.tool === 'lasso') {
      activateLassoLayer();
      S.lassoErase = e.altKey;
      S.pts = [p];
    } else {
      if (S.cursorRaf) {
        cancelAnimationFrame(S.cursorRaf);
        S.cursorRaf = 0;
      }
      S.strokePts = [p];
      S.strokeErase = S.tool === 'eraser';
      S.strokeSize = S.size;
      stamp(p[0], p[1]);
      S.last = p;
    }
  });

  stage.addEventListener('pointermove', (e) => {
    S.hover = true;
    if (S.pan) {
      S.tx = S.pan.tx + (e.clientX - S.pan.x);
      S.ty = S.pan.ty + (e.clientY - S.pan.y);
      scheduleViewUpdate();
      return;
    }
    if (samSession.dragStart) {
      const p = toImg(e);
      samSession.dragCurrent = p;
      if (!samSession.dragAlt) {
        const distPx = Math.hypot(p[0] - samSession.dragStart[0], p[1] - samSession.dragStart[1]) * S.s;
        if (distPx >= 8) {
          samSession.draggingBox = true;
        }
      }
      if (samSession.draggingBox) {
        renderSamOverlay();
      } else {
        scheduleCursorUpdate(e);
      }
      return;
    }
    if (!S.drawing) {
      if (e.target.closest('#mc-sam-wrap')) return;
      if (S.tool === 'wand' && isSamActiveMode() && samSession.active) {
        const p = toImg(e);
        const idx = findSamPointAt(p[0], p[1]);
        if (idx !== samSession.hoveredPointIdx) {
          samSession.hoveredPointIdx = idx;
          stage.classList.toggle('wand-pt-hover', idx >= 0);
          renderSamOverlay();
        }
      }
      scheduleCursorUpdate(e);
      return;
    }
    const p = toImg(e);
    if (S.tool === 'lasso') {
      scheduleCursorUpdate(e);
      const prev = S.pts[S.pts.length - 1];
      const minStep = Math.max(1.5, 2 / S.s);
      if (!prev || Math.hypot(p[0] - prev[0], p[1] - prev[1]) >= minStep) {
        S.pts.push(p);
        scheduleLassoPreview();
      }
    } else {
      if (typeof e.clientX === 'number' && typeof e.clientY === 'number') {
        S.pointerX = e.clientX;
        S.pointerY = e.clientY;
      }
      S.pendingSegs.push(p);
      S.strokePts.push(p);
      if (!S.strokeRaf) {
        S.strokeRaf = requestAnimationFrame(flushPendingSegs);
      }
    }
  });

  function endDraw(e) {
    if (e?.pointerId !== undefined) {
      try {
        if (stage.hasPointerCapture?.(e.pointerId)) {
          stage.releasePointerCapture(e.pointerId);
        }
      } catch (_) {}
    }
    if (S.pan) {
      if (S.viewRaf) {
        cancelAnimationFrame(S.viewRaf);
        S.viewRaf = 0;
        applyView();
      }
      S.pan = null;
      stage.classList.remove('panning');
      if (!S.space) stage.classList.remove('pan');
      cursorUpdate(e);
      return;
    }
    if (samSession.dragStart) {
      const wasDraggingBox = samSession.draggingBox;
      const start = samSession.dragStart;
      const cur = samSession.dragCurrent || start;
      const alt = samSession.dragAlt;
      samSession.dragStart = null;
      samSession.dragCurrent = null;
      samSession.dragAlt = false;
      samSession.draggingBox = false;
      if (e?.type === 'pointercancel') {
        renderSamOverlay();
        return;
      }
      if (wasDraggingBox) {
        const x1 = Math.max(0, Math.min(S.w - 1, Math.min(start[0], cur[0])));
        const y1 = Math.max(0, Math.min(S.h - 1, Math.min(start[1], cur[1])));
        const x2 = Math.max(0, Math.min(S.w, Math.max(start[0], cur[0])));
        const y2 = Math.max(0, Math.min(S.h, Math.max(start[1], cur[1])));
        if (x2 - x1 >= 2 && y2 - y1 >= 2) {
          if (!samSession.active) {
            samSession.subtract = wandSubtractPref;
          }
          samSession.active = true;
          setState({ samActive: true });
          samSession.history.push({ type: 'box', prevBox: samSession.box });
          samSession.box = [x1, y1, x2, y2];
          renderSamOverlay();
          updateWandToolbar();
          updateButtonsAndBadges();
          runSamSegment();
        } else {
          renderSamOverlay();
        }
        return;
      }
      const hitIdx = findSamPointAt(cur[0], cur[1]);
      if (hitIdx >= 0) {
        removeSamPointAt(hitIdx);
        return;
      }
      const ix = Math.floor(cur[0]);
      const iy = Math.floor(cur[1]);
      if (ix < 0 || iy < 0 || ix >= S.w || iy >= S.h) {
        renderSamOverlay();
        return;
      }
      if (alt) {
        if (samSession.active) {
          const pt = { x: ix, y: iy, label: 0 };
          samSession.points.push(pt);
          samSession.history.push({ type: 'point', pt });
        } else {
          samSession.active = true;
          setState({ samActive: true });
          samSession.subtract = true;
          const pt = { x: ix, y: iy, label: 1 };
          samSession.points.push(pt);
          samSession.history.push({ type: 'point', pt });
        }
      } else {
        if (!samSession.active) {
          samSession.subtract = wandSubtractPref;
        }
        samSession.active = true;
        setState({ samActive: true });
        const pt = { x: ix, y: iy, label: 1 };
        samSession.points.push(pt);
        samSession.history.push({ type: 'point', pt });
      }
      renderSamOverlay();
      updateWandToolbar();
      updateButtonsAndBadges();
      runSamSegment();
      return;
    }
    if (!S.drawing) return;
    if (S.tool !== 'lasso') {
      flushPendingSegs();
    }
    S.drawing = false;

    if (S.tool === 'lasso') {
      if (S.lassoRaf) {
        cancelAnimationFrame(S.lassoRaf);
        S.lassoRaf = 0;
      }
      const lassoPts = S.pts;
      const lassoErase = S.lassoErase;
      const drewPolygon = lassoPts.length > 2;
      if (drewPolygon) {
        let minX = lassoPts[0][0];
        let maxX = minX;
        let minY = lassoPts[0][1];
        let maxY = minY;
        mctx.save();
        mctx.globalCompositeOperation = lassoErase ? 'destination-out' : 'source-over';
        mctx.fillStyle = '#ff2d2d';
        mctx.beginPath();
        lassoPts.forEach((pt, i) => {
          if (pt[0] < minX) minX = pt[0];
          if (pt[0] > maxX) maxX = pt[0];
          if (pt[1] < minY) minY = pt[1];
          if (pt[1] > maxY) maxY = pt[1];
          if (i) mctx.lineTo(pt[0], pt[1]);
          else mctx.moveTo(pt[0], pt[1]);
        });
        mctx.closePath();
        mctx.fill();
        mctx.restore();
        markDirty(minX - 2, minY - 2, maxX + 2, maxY + 2);
      }
      S.pts = [];
      S.lassoErase = false;
      deactivateLassoLayer();
      if (!drewPolygon) {
        updateButtonsAndBadges();
        emitChange();
        return;
      }
      commitDirtyStroke({ kind: 'lasso', pts: lassoPts, erase: lassoErase });
      return;
    }

    const strokePts = S.strokePts;
    const strokeErase = S.strokeErase;
    const strokeSize = S.strokeSize;
    S.strokePts = [];
    S.strokeErase = false;
    commitDirtyStroke({ kind: 'brush', pts: strokePts, erase: strokeErase, size: strokeSize });
  }

  stage.addEventListener('pointerup', endDraw);
  stage.addEventListener('pointercancel', endDraw);

  stage.addEventListener(
    'wheel',
    (e) => {
      if (e.target.closest('#mc-sam-wrap')) return;
      if (!S.hasImg) return;
      e.preventDefault();
      const r = cachedStageRect || refreshStageRect();
      if (!r) return;
      zoomAt(e.deltaY < 0 ? 1.12 : 1 / 1.12, e.clientX - r.left, e.clientY - r.top);
      if (S.pan) {
        S.pan.tx = S.tx;
        S.pan.ty = S.ty;
        S.pan.x = e.clientX;
        S.pan.y = e.clientY;
      }
    },
    { passive: false }
  );

  stage.addEventListener('dragover', (e) => {
    e.preventDefault();
    stage.classList.add('drag');
  });
  stage.addEventListener('dragleave', (e) => {
    if (!stage.contains(e.relatedTarget)) {
      stage.classList.remove('drag');
    }
  });
  stage.addEventListener('drop', (e) => {
    e.preventDefault();
    stage.classList.remove('drag');
    if (inputLockedReason) {
      showToast(inputLockedReason, 'warn', 2800);
      return;
    }
    const f = e.dataTransfer?.files?.[0];
    if (f) handleFileLoad(f);
  });

  fileInput.addEventListener('change', () => {
    const f = fileInput.files?.[0];
    fileInput.value = '';
    if (f) handleFileLoad(f);
  });

  sizeSlider?.addEventListener('input', () => setSize(sizeSlider.value));
  tolSlider?.addEventListener('input', () => setTolerance(tolSlider.value));

  document.addEventListener('fullscreenchange', () => {
    if (document.fullscreenElement === els?.root) {
      els.root.classList.remove('mc-fs');
    } else if (!els?.root?.classList.contains('mc-fs')) {
      document.body.style.overflow = '';
    }
    setTimeout(fit, 60);
  });

  document.addEventListener('keyup', (e) => {
    if (e.code === 'Space' && S.space) {
      S.space = false;
      if (!S.pan) stage.classList.remove('pan');
      cursorUpdate();
    }
    if ((e.code === 'KeyH' || (e.key || '').toLowerCase() === 'h') && S.peeking) {
      S.peeking = false;
      if (els?.mask) els.mask.style.opacity = '';
    }
  });

  window.addEventListener('blur', () => {
    if (S.drawing) cancelActiveStroke();
    if (samSession.draggingBox || samSession.dragStart) {
      samSession.dragStart = null;
      samSession.dragCurrent = null;
      samSession.dragAlt = false;
      samSession.draggingBox = false;
      renderSamOverlay();
    }
    if (S.pan) {
      S.pan = null;
      S.panLast = null;
      stage.classList.remove('panning');
    }
    if (S.space) {
      S.space = false;
    }
    if (!S.pan && !S.space) {
      stage.classList.remove('pan');
    }
    cursorUpdate();
    if (S.peeking) {
      S.peeking = false;
      if (els?.mask) els.mask.style.opacity = '';
    }
  });

  document.addEventListener('paste', (e) => {
    if (state.activeTab !== 'qwen' && !isCanvasFullscreen()) return;
    if (state.guideOpen || isViewerOpen() || isConfirmModalOpen() || document.getElementById('setup-dialog')?.open) return;
    const ae = document.activeElement;
    const tag = (ae?.tagName || '').toLowerCase();
    const type = (ae?.type || '').toLowerCase();
    if (
      ae &&
      ((tag === 'input' && type !== 'range' && type !== 'checkbox' && type !== 'button') ||
        tag === 'textarea' ||
        ae.isContentEditable)
    ) {
      return;
    }

    const items = Array.from(e.clipboardData?.items || []);
    const imgItem = items.find((i) => i.type.startsWith('image/'));
    if (!imgItem) return;

    const file = imgItem.getAsFile();
    if (file) {
      e.preventDefault();
      if (inputLockedReason) {
        showToast(inputLockedReason, 'warn', 2800);
        return;
      }
      handleFileLoad(file);
    }
  });

  if (typeof ResizeObserver !== 'undefined') {
    new ResizeObserver(() => {
      if (stage.clientWidth <= 0 || stage.clientHeight <= 0) return;
      refreshStageRect();
      if (S.hasImg && (!S.userZoomed || S.needsFit)) {
        fit();
      }
    }).observe(stage);
  }
  window.addEventListener('resize', refreshStageRect, { passive: true });
  window.addEventListener('scroll', refreshStageRect, { passive: true });
  const flushCanvasPersistSync = () => {
    const hasPendingImg = Boolean(S.imgPersistTimer);
    const hasPendingMask = Boolean(S.maskPersistTimer || S.maskPersistIdleId);
    if (!hasPendingImg && !hasPendingMask) return;
    if (!cachedDb) return;
    const imgBlobToSave = S.persistBlob || S.baseBlob;
    const canSaveImg = hasPendingImg && (!S.hasImg || !S.w || !S.h || Boolean(imgBlobToSave));
    const canSaveMask = hasPendingMask && (!S.hasImg || !S.w || !S.h || !hasPendingImg || Boolean(imgBlobToSave));
    if (!canSaveImg && !canSaveMask) return;
    if (canSaveImg) {
      clearTimeout(S.imgPersistTimer);
      S.imgPersistTimer = null;
      S.imgPersistSeq++;
    }
    if (canSaveMask) {
      clearTimeout(S.maskPersistTimer);
      S.maskPersistTimer = null;
      cancelIdleSave();
      S.maskPersistSeq++;
    }
    try {
      const tx = cachedDb.transaction(IDB_STORE, 'readwrite');
      const store = tx.objectStore(IDB_STORE);
      if (!S.hasImg || !S.w || !S.h) {
        store.delete(IDB_IMG_KEY);
        store.delete(IDB_MASK_KEY);
        store.delete(IDB_KEY);
        tx.commit?.();
        return;
      }
      if (canSaveImg && imgBlobToSave) {
        writeFrameRecords(store, imgBlobToSave);
      } else if (canSaveMask && !hasPendingImg) {
        store.put(buildMaskPersistRecord(), IDB_MASK_KEY);
      }
      tx.commit?.();
    } catch (_) {}
  };
  window.addEventListener('pagehide', flushCanvasPersistSync);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flushCanvasPersistSync();
  });
}

async function restoreSessionFromIDB() {
  const startSeq = S.loadSeq;
  try {
    const [imgRec, maskRec] = await Promise.all([idbGet(IDB_IMG_KEY), idbGet(IDB_MASK_KEY)]);
    if (imgRec?.imageBlob) {
      if (S.loadSeq !== startSeq) return;
      const dimsOk = !maskRec?.w || (maskRec.w === imgRec.w && maskRec.h === imgRec.h);
      const expectedLen = imgRec.w && imgRec.h ? imgRec.w * imgRec.h : 0;
      const maskAlpha =
        maskRec && dimsOk
          ? (maskRec.maskRle
              ? decodeAlphaRLE(maskRec.maskRle, expectedLen)
              : toUint8Array(maskRec.maskAlpha))
          : null;
      const undoHistory =
        maskRec && dimsOk && imgRec.w && imgRec.h
          ? deserializeHistoryStack(maskRec.undo, imgRec.w, imgRec.h)
          : null;
      const redoHistory =
        maskRec && dimsOk && imgRec.w && imgRec.h
          ? deserializeHistoryStack(maskRec.redo, imgRec.w, imgRec.h)
          : null;
      await loadCanvasImage(imgRec.imageBlob, {
        maskAlpha,
        undoHistory,
        redoHistory,
        resetMask: true,
        persist: false,
        trackReplacement: false,
        sourceGenId: imgRec.sourceGenId ?? null,
      });
      return;
    }
  } catch (err) {
    console.warn('[canvas restore split session]', err);
  }

  const saved = await idbGet(IDB_KEY);
  if (!saved || !saved.imageBlob || S.loadSeq !== startSeq) return;
  try {
    await loadCanvasImage(saved.imageBlob, {
      maskSource: saved.maskBlob || null,
      resetMask: true,
      persist: false,
      trackReplacement: false,
    });
    // Migrate legacy single-key record so subsequent mask-only edits preserve the base image
    schedulePersist({ maskOnly: false });
  } catch (err) {
    console.warn('[canvas restore session]', err);
  }
}

export function initCanvas({ autoRestore = true } = {}) {
  const root = document.getElementById('mc-root');
  const stage = document.getElementById('mc-stage');
  const view = document.getElementById('mc-view');
  const base = document.getElementById('mc-base');
  const mask = document.getElementById('mc-mask');
  const lasso = document.getElementById('mc-lasso');
  if (!root || !stage || !view || !base || !mask || !lasso) return;

  els = {
    root,
    stage,
    view,
    base,
    mask,
    lasso,
    cursor: document.getElementById('mc-cursor'),
    fileInput: document.getElementById('mc-file-input'),
    toolVsep: document.getElementById('mc-tool-vsep'),
    sizeWrap: document.getElementById('mc-size-wrap'),
    sizeSlider: document.getElementById('mc-size-slider'),
    sizeVal: document.getElementById('brush-size-val'),
    lassoHint: document.getElementById('mc-lasso-hint'),
    tolWrap: document.getElementById('mc-tol-wrap'),
    tolSlider: document.getElementById('mc-tol-slider'),
    tolVal: document.getElementById('wand-tol-val'),
    samWrap: document.getElementById('mc-sam-wrap'),
    wandModeGroupTop: document.getElementById('mc-wand-mode-group-top'),
    wandModeBtns: Array.from(document.querySelectorAll('[data-action="mc-wand-mode"][data-mode]')),
    wandOpBtn: document.getElementById('mc-wand-op-btn'),
    wandApplyBtn: document.getElementById('mc-wand-apply'),
    wandCancelBtn: document.getElementById('mc-wand-cancel'),
    wandLevelBtns: Array.from(root.querySelectorAll('[data-action="mc-wand-level"]')),
    wandEdgeDec: document.getElementById('mc-wand-edge-dec'),
    wandEdgeVal: document.getElementById('mc-wand-edge-val'),
    wandEdgeInc: document.getElementById('mc-wand-edge-inc'),
    zoomVal: document.getElementById('canvas-zoom-val'),
    dimsBadge: document.getElementById('mc-dims-badge'),
    statusDot: document.getElementById('mask-status-dot'),
    statusBadge: document.getElementById('mask-status-badge'),
    btnGrow: document.getElementById('tool-grow'),
    btnShrink: document.getElementById('tool-shrink'),
    btnInvert: document.getElementById('tool-invert'),
    btnClear: document.getElementById('mc-btn-clear'),
    btnUndo: document.getElementById('mc-btn-undo'),
    btnRedo: document.getElementById('mc-btn-redo'),
  };

  bctx = base.getContext('2d');
  mctx = mask.getContext('2d');
  lctx = lasso.getContext('2d');

  setSize(24);
  setTolerance(32);
  setTool('brush');
  probeSamAvailability();
  updateButtonsAndBadges();
  bindEvents();
  if (autoRestore) {
    restoreSessionFromIDB();
  }
}
