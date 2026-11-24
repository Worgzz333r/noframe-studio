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

const MAXSIDE = 2560;
const MAX_UNDO = 30;
const ALPHA_THRESHOLD = 8;
const MASK_MIN_PIXELS = 100;
const MASK_RGB = [255, 45, 45];
const IDB_NAME = 'noframe_studio_db';
const IDB_VERSION = 1;
const IDB_STORE = 'session';
const IDB_KEY = 'canvas_current';
const PERSIST_DEBOUNCE_MS = 280;

const S = {
  tool: 'brush', // brush | eraser | lasso | wand
  size: 64,
  tolerance: 32,
  w: 0,
  h: 0,
  s: 1,
  tx: 0,
  ty: 0,
  hasImg: false,
  hasMask: false,
  maskPixels: 0,
  userZoomed: false,
  needsFit: false,
  undo: [], // Uint8Array(w*h) alpha snapshots
  redo: [],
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
  loadSeq: 0,
  persistSeq: 0,
  persistTimer: null,
};

const changeListeners = new Set();

let els = null;
let bctx = null;
let mctx = null;
let lctx = null;
let idbPromise = null;
let idbWriteChain = Promise.resolve();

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
        db.onclose = () => {
          idbPromise = null;
        };
        db.onversionchange = () => {
          db.close();
          idbPromise = null;
        };
        resolve(db);
      };
      req.onerror = () => {
        console.warn('[canvas IDB open error]', req.error);
        idbPromise = null;
        resolve(null);
      };
    } catch (err) {
      console.warn('[canvas IDB unavailable]', err);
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

function schedulePersist() {
  clearTimeout(S.persistTimer);
  const seq = ++S.persistSeq;
  S.persistTimer = setTimeout(() => {
    idbWriteChain = idbWriteChain
      .then(async () => {
        if (seq !== S.persistSeq) return;
        if (!S.hasImg || !S.w || !S.h) {
          await idbDelete(IDB_KEY);
          return;
        }
        const imageBlob = await exportImageBlob();
        if (seq !== S.persistSeq || !imageBlob) return;
        const maskBlob = S.hasMask ? await exportRawMaskBlob() : null;
        if (seq !== S.persistSeq) return;
        await idbPut(IDB_KEY, {
          imageBlob,
          maskBlob,
          w: S.w,
          h: S.h,
          updatedAt: Date.now(),
        });
      })
      .catch((err) => console.warn('[canvas persist]', err));
  }, PERSIST_DEBOUNCE_MS);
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

function captureAlpha() {
  const data = mctx.getImageData(0, 0, S.w, S.h).data;
  const alpha = new Uint8Array(S.w * S.h);
  for (let i = 0, p = 3; i < alpha.length; i++, p += 4) {
    alpha[i] = data[p];
  }
  return alpha;
}

function restoreAlpha(alpha) {
  if (!alpha || alpha.length !== S.w * S.h) return;
  const img = mctx.createImageData(S.w, S.h);
  const d = img.data;
  const [r, g, b] = MASK_RGB;
  for (let i = 0, p = 0; i < alpha.length; i++, p += 4) {
    const a = alpha[i];
    if (a > 0) {
      d[p] = r;
      d[p + 1] = g;
      d[p + 2] = b;
      d[p + 3] = a;
    }
  }
  mctx.putImageData(img, 0, 0);
}

function computeHasMask() {
  if (!S.hasImg || !S.w || !S.h) {
    S.maskPixels = 0;
    return false;
  }
  const data = mctx.getImageData(0, 0, S.w, S.h).data;
  let count = 0;
  for (let i = 3; i < data.length; i += 4) {
    if (data[i] > ALPHA_THRESHOLD) {
      count++;
      if (count >= MASK_MIN_PIXELS) {
        S.maskPixels = count;
        return true;
      }
    }
  }
  S.maskPixels = count;
  return false;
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
  if (!S.drawing) return;
  S.drawing = false;
  S.last = null;
  S.pts = [];
  S.lassoErase = false;
  if (lctx && S.w && S.h) {
    lctx.clearRect(0, 0, S.w, S.h);
  }
}

function setTool(tool) {
  if (!['brush', 'eraser', 'lasso', 'wand'].includes(tool)) return;
  if (S.drawing) cancelActiveStroke();
  S.tool = tool;
  if (!els) return;
  els.root.querySelectorAll('[data-tool]').forEach((b) => {
    b.classList.toggle('on', b.dataset.tool === tool);
  });
  els.stage.classList.remove('brush', 'eraser', 'lasso', 'wand');
  els.stage.classList.add(tool);

  const isWand = tool === 'wand';
  els.sizeWrap?.classList.toggle('hidden', isWand);
  els.tolWrap?.classList.toggle('hidden', !isWand);

  cursorUpdate();
}

function updateButtonsAndBadges() {
  if (!els) return;
  const hasAnyPaint = S.hasMask || S.maskPixels > 0;
  if (els.btnUndo) els.btnUndo.disabled = !S.undo.length;
  if (els.btnRedo) els.btnRedo.disabled = !S.redo.length;
  if (els.btnGrow) els.btnGrow.disabled = !hasAnyPaint;
  if (els.btnShrink) els.btnShrink.disabled = !hasAnyPaint;
  if (els.btnInvert) els.btnInvert.disabled = !S.hasImg;
  if (els.btnClear) {
    els.btnClear.disabled = !S.hasImg;
    els.btnClear.title = hasAnyPaint
      ? 'Clear mask (Ctrl+Z to undo)'
      : 'Remove base image (asks confirmation)';
  }
  if (els.dimsBadge) {
    els.dimsBadge.textContent = S.hasImg ? `${S.w} × ${S.h}` : '—';
  }
  if (els.statusDot && els.statusBadge) {
    if (!S.hasImg) {
      els.statusDot.style.background = 'var(--fs-line-3)';
      els.statusBadge.textContent = 'No image loaded';
      els.statusBadge.style.color = 'var(--fs-mut)';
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

function applyView() {
  if (!els) return;
  els.view.style.transform = `translate(${S.tx}px, ${S.ty}px) scale(${S.s})`;
  els.view.classList.toggle('is-pixelated', S.s >= 3);
  if (els.zoomVal) els.zoomVal.textContent = `${Math.round(S.s * 100)}%`;
  cursorUpdate();
}

function fit() {
  if (!els || !S.hasImg || !S.w || !S.h) return;
  const r = els.stage.getBoundingClientRect();
  if (r.width < 10 || r.height < 10) {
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
}

function stageCenter() {
  const r = els.stage.getBoundingClientRect();
  return [r.width / 2, r.height / 2];
}

function toImg(ev) {
  const r = els.mask.getBoundingClientRect();
  if (!r.width || !r.height) return [0, 0];
  return [
    ((ev.clientX - r.left) / r.width) * S.w,
    ((ev.clientY - r.top) / r.height) * S.h,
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
    els.cursor.style.display = 'none';
    return;
  }
  const d = Math.max(4, S.size * S.s);
  els.cursor.style.display = 'block';
  els.cursor.style.width = `${d}px`;
  els.cursor.style.height = `${d}px`;
  if (S.pointerX !== null && S.pointerY !== null) {
    const r = els.stage.getBoundingClientRect();
    els.cursor.style.transform = `translate(${S.pointerX - r.left - d / 2}px, ${S.pointerY - r.top - d / 2}px)`;
  }
}

/* ---------------- Undo / Redo & Commit ---------------- */

function snap() {
  if (!S.hasImg || !S.w || !S.h) return;
  S.undo.push(captureAlpha());
  if (S.undo.length > MAX_UNDO) S.undo.shift();
  S.redo = [];
  updateButtonsAndBadges();
}

function commitMaskChange({ persist = true } = {}) {
  S.hasMask = computeHasMask();
  updateButtonsAndBadges();
  emitChange();
  if (persist) schedulePersist();
}

function undo() {
  if (!S.hasImg || !S.undo.length) return;
  S.redo.push(captureAlpha());
  restoreAlpha(S.undo.pop());
  commitMaskChange();
}

function redo() {
  if (!S.hasImg || !S.redo.length) return;
  S.undo.push(captureAlpha());
  restoreAlpha(S.redo.pop());
  commitMaskChange();
}

/* ---------------- Drawing Tools ---------------- */

function stamp(x, y) {
  mctx.save();
  mctx.globalCompositeOperation = S.tool === 'eraser' ? 'destination-out' : 'source-over';
  mctx.fillStyle = '#ff2d2d';
  mctx.beginPath();
  mctx.arc(x, y, S.size / 2, 0, Math.PI * 2);
  mctx.fill();
  mctx.restore();
}

function seg(a, b) {
  mctx.save();
  mctx.globalCompositeOperation = S.tool === 'eraser' ? 'destination-out' : 'source-over';
  mctx.strokeStyle = '#ff2d2d';
  mctx.lineWidth = S.size;
  mctx.lineCap = 'round';
  mctx.lineJoin = 'round';
  mctx.beginPath();
  mctx.moveTo(a[0], a[1]);
  mctx.lineTo(b[0], b[1]);
  mctx.stroke();
  mctx.restore();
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
 * 3. 4-connected BFS flood fill with bounding-box tracking.
 * 4. Morphological hole filling: closes isolated 1-2px noise gaps & JPEG compression artifacts.
 * 5. Anti-aliased edge smoothing + subpixel grow: 3x3 box coverage feathering produces soft,
 *    halo-free borders ideal for AI inpainting without harsh 1-bit staircases.
 */
function magicWandAt(x, y, subtract = false) {
  if (!S.hasImg || !S.w || !S.h) return;
  const ix = Math.floor(x);
  const iy = Math.floor(y);
  if (ix < 0 || iy < 0 || ix >= S.w || iy >= S.h) return;

  snap();

  const w = S.w;
  const h = S.h;
  const total = w * h;
  const baseData = bctx.getImageData(0, 0, w, h).data;
  const maskImg = mctx.getImageData(0, 0, w, h);
  const md = maskImg.data;

  // 1. Robust seed color sampling (average 3x3 window around click point)
  let srSum = 0;
  let sgSum = 0;
  let sbSum = 0;
  let sCount = 0;
  for (let dy = -1; dy <= 1; dy++) {
    const sy = iy + dy;
    if (sy < 0 || sy >= h) continue;
    const srow = sy * w;
    for (let dx = -1; dx <= 1; dx++) {
      const sx = ix + dx;
      if (sx < 0 || sx >= w) continue;
      const soff = (srow + sx) * 4;
      srSum += baseData[soff];
      sgSum += baseData[soff + 1];
      sbSum += baseData[soff + 2];
      sCount++;
    }
  }
  const sr = Math.round(srSum / sCount);
  const sg = Math.round(sgSum / sCount);
  const sb = Math.round(sbSum / sCount);

  // Convert seed to YCbCr
  const sy = 0.299 * sr + 0.587 * sg + 0.114 * sb;
  const scb = -0.168736 * sr - 0.331264 * sg + 0.5 * sb;
  const scr = 0.5 * sr - 0.418688 * sg - 0.081312 * sb;
  const maxDistSq = S.tolerance * S.tolerance;

  // 2. BFS flood fill with bounding-box tracking
  const startIdx = iy * w + ix;
  const visited = new Uint8Array(total);
  const queue = new Int32Array(total);
  let head = 0;
  let tail = 0;
  visited[startIdx] = 1;
  queue[tail++] = startIdx;

  let minX = ix;
  let maxX = ix;
  let minY = iy;
  let maxY = iy;

  function tryVisit(nIdx) {
    if (visited[nIdx]) return;
    const no = nIdx * 4;
    const r = baseData[no];
    const g = baseData[no + 1];
    const b = baseData[no + 2];
    const ny = 0.299 * r + 0.587 * g + 0.114 * b;
    const ncb = -0.168736 * r - 0.331264 * g + 0.5 * b;
    const ncr = 0.5 * r - 0.418688 * g - 0.081312 * b;
    const dy = ny - sy;
    const dcb = ncb - scb;
    const dcr = ncr - scr;
    if (0.4 * (dy * dy) + 2.0 * (dcb * dcb + dcr * dcr) <= maxDistSq) {
      visited[nIdx] = 1;
      queue[tail++] = nIdx;
    }
  }

  while (head < tail) {
    const idx = queue[head++];
    const px = idx % w;
    const py = (idx - px) / w;

    if (px < minX) minX = px;
    if (px > maxX) maxX = px;
    if (py < minY) minY = py;
    if (py > maxY) maxY = py;

    if (px > 0) tryVisit(idx - 1);
    if (px + 1 < w) tryVisit(idx + 1);
    if (py > 0) tryVisit(idx - w);
    if (py + 1 < h) tryVisit(idx + w);
  }

  // 3. Morphological hole filling within bounding box
  const bMinX = Math.max(0, minX - 2);
  const bMaxX = Math.min(w - 1, maxX + 2);
  const bMinY = Math.max(0, minY - 2);
  const bMaxY = Math.min(h - 1, maxY + 2);

  const stage1 = new Uint8Array(visited);
  for (let y = bMinY; y <= bMaxY; y++) {
    const row = y * w;
    for (let x = bMinX; x <= bMaxX; x++) {
      const idx = row + x;
      if (visited[idx]) continue;
      let neighbors = 0;
      if (x > 0 && visited[idx - 1]) neighbors++;
      if (x + 1 < w && visited[idx + 1]) neighbors++;
      if (y > 0 && visited[idx - w]) neighbors++;
      if (y + 1 < h && visited[idx + w]) neighbors++;
      if (x > 0 && y > 0 && visited[idx - w - 1]) neighbors++;
      if (x + 1 < w && y > 0 && visited[idx - w + 1]) neighbors++;
      if (x > 0 && y + 1 < h && visited[idx + w - 1]) neighbors++;
      if (x + 1 < w && y + 1 < h && visited[idx + w + 1]) neighbors++;
      if (neighbors >= 5) {
        stage1[idx] = 1;
      }
    }
  }

  // 4. Anti-aliasing with 3x3 subpixel box coverage & clean compositing
  const [mr, mg, mb] = MASK_RGB;

  for (let y = bMinY; y <= bMaxY; y++) {
    const row = y * w;
    for (let x = bMinX; x <= bMaxX; x++) {
      let sum = 0;
      for (let dy = -1; dy <= 1; dy++) {
        const ny = y + dy;
        if (ny < 0 || ny >= h) continue;
        const nrow = ny * w;
        for (let dx = -1; dx <= 1; dx++) {
          const nx = x + dx;
          if (nx < 0 || nx >= w) continue;
          if (stage1[nrow + nx]) sum++;
        }
      }
      const inside = stage1[row + x];
      if (!inside && sum < 3) continue;

      const alpha = sum === 9 ? 255 : Math.max(inside ? 128 : 0, Math.round(((sum - 2) / 7) * 255));
      const off = (row + x) * 4;

      if (subtract) {
        const curA = md[off + 3];
        const newA = Math.max(0, curA - alpha);
        md[off + 3] = newA;
        if (newA === 0) {
          md[off] = 0;
          md[off + 1] = 0;
          md[off + 2] = 0;
        }
      } else {
        md[off] = mr;
        md[off + 1] = mg;
        md[off + 2] = mb;
        md[off + 3] = Math.max(md[off + 3], alpha);
      }
    }
  }

  mctx.putImageData(maskImg, 0, 0);
  commitMaskChange();
}

export function morphMask(radius = 2) {
  if (!S.hasImg || !S.w || !S.h || !radius) return;
  if (S.drawing) cancelActiveStroke();
  const w = S.w;
  const h = S.h;
  const img = mctx.getImageData(0, 0, w, h);
  const d = img.data;
  const total = w * h;
  const srcA = new Uint8Array(total);
  let anyActive = false;
  for (let i = 0; i < total; i++) {
    const a = d[i * 4 + 3];
    srcA[i] = a;
    if (a > ALPHA_THRESHOLD) anyActive = true;
  }
  if (!anyActive) return;

  snap();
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

  const [mr, mg, mb] = MASK_RGB;
  for (let i = 0; i < total; i++) {
    const off = i * 4;
    const a = out[i];
    if (a > 0) {
      d[off] = mr;
      d[off + 1] = mg;
      d[off + 2] = mb;
      d[off + 3] = a;
    } else {
      d[off] = 0;
      d[off + 1] = 0;
      d[off + 2] = 0;
      d[off + 3] = 0;
    }
  }
  mctx.putImageData(img, 0, 0);
  commitMaskChange();
}

export function invertMask() {
  if (!S.hasImg || !S.w || !S.h) return;
  if (S.drawing) cancelActiveStroke();
  snap();
  const img = mctx.getImageData(0, 0, S.w, S.h);
  const d = img.data;
  const [mr, mg, mb] = MASK_RGB;
  for (let i = 0; i < d.length; i += 4) {
    if (d[i + 3] > ALPHA_THRESHOLD) {
      d[i] = 0;
      d[i + 1] = 0;
      d[i + 2] = 0;
      d[i + 3] = 0;
    } else {
      d[i] = mr;
      d[i + 1] = mg;
      d[i + 2] = mb;
      d[i + 3] = 255;
    }
  }
  mctx.putImageData(img, 0, 0);
  commitMaskChange();
}

/* ---------------- Image & Mask Loading ---------------- */

async function applyMaskImageToLayer(maskSource) {
  if (!maskSource || !S.hasImg || !S.w || !S.h) return;
  const im = await loadHtmlImage(maskSource);
  const tmp = document.createElement('canvas');
  tmp.width = S.w;
  tmp.height = S.h;
  const tctx = tmp.getContext('2d', { willReadFrequently: true });
  tctx.drawImage(im, 0, 0, S.w, S.h);
  const src = tctx.getImageData(0, 0, S.w, S.h).data;
  const out = mctx.createImageData(S.w, S.h);
  const dst = out.data;
  const [mr, mg, mb] = MASK_RGB;

  for (let i = 0; i < src.length; i += 4) {
    const r = src[i];
    const g = src[i + 1];
    const b = src[i + 2];
    const a = src[i + 3];
    // Supports both B&W server masks (rgb=white/black, a=255) and red RGBA overlays
    const isGray = r === g && g === b;
    const effAlpha = isGray ? Math.min(a, r) : a;
    if (effAlpha > ALPHA_THRESHOLD) {
      dst[i] = mr;
      dst[i + 1] = mg;
      dst[i + 2] = mb;
      dst[i + 3] = effAlpha;
    }
  }
  mctx.putImageData(out, 0, 0);
}

/**
 * Load an image (File, Blob, URL, or dataURL) into the canvas.
 * Optionally loads a matching mask overlay.
 */
export async function loadCanvasImage(
  source,
  { maskSource = null, resetMask = true, persist = true } = {}
) {
  if (!els) return null;
  const seq = ++S.loadSeq;
  const im = await loadHtmlImage(source);
  if (seq !== S.loadSeq) return null;

  const natW = im.naturalWidth;
  const natH = im.naturalHeight;
  if (!natW || !natH) {
    throw new Error('Image has zero dimensions');
  }

  const k = Math.min(1, MAXSIDE / Math.max(natW, natH));
  const w = Math.max(1, Math.round(natW * k));
  const h = Math.max(1, Math.round(natH * k));

  const sameDims = S.hasImg && S.w === w && S.h === h;
  const preservedAlpha = !resetMask && sameDims && S.hasMask ? captureAlpha() : null;

  [els.base, els.mask, els.lasso].forEach((c) => {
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
  S.baseBlob = null;
  S.baseBlobPromise = null;
  S.undo = [];
  S.redo = [];

  bctx.clearRect(0, 0, w, h);
  bctx.drawImage(im, 0, 0, w, h);
  mctx.clearRect(0, 0, w, h);
  lctx.clearRect(0, 0, w, h);

  // Deduplicated single PNG encode for both export and IndexedDB persistence
  S.baseBlobPromise = canvasToPngBlob(els.base).then((blob) => {
    if (seq === S.loadSeq && S.hasImg) {
      S.baseBlob = blob;
    }
    return blob;
  });

  if (maskSource) {
    try {
      await applyMaskImageToLayer(maskSource);
    } catch (err) {
      console.warn('[canvas load mask]', err);
    }
    if (seq !== S.loadSeq) return null;
  } else if (preservedAlpha) {
    restoreAlpha(preservedAlpha);
  }

  els.stage.classList.add('has');
  fit();
  commitMaskChange({ persist });

  return { w, h };
}

export async function loadCanvasMask(maskSource, { persist = true } = {}) {
  if (!S.hasImg || !S.w || !S.h || !maskSource) return false;
  snap();
  await applyMaskImageToLayer(maskSource);
  commitMaskChange({ persist });
  return true;
}

export function clearCanvasMask({ persist = true } = {}) {
  if (!S.hasImg || !S.hasMask) return false;
  snap();
  mctx.clearRect(0, 0, S.w, S.h);
  lctx.clearRect(0, 0, S.w, S.h);
  commitMaskChange({ persist });
  return true;
}

export function clearCanvasAll({ persist = true } = {}) {
  if (!els) return;
  S.loadSeq++;
  S.hasImg = false;
  S.hasMask = false;
  S.maskPixels = 0;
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

  [els.base, els.mask, els.lasso].forEach((c) => {
    c.width = 0;
    c.height = 0;
    c.style.width = '';
    c.style.height = '';
  });
  els.stage.classList.remove('has', 'drag', 'pan', 'panning');
  if (els.zoomVal) els.zoomVal.textContent = '100%';
  cursorUpdate();
  updateButtonsAndBadges();
  emitChange();
  if (persist) schedulePersist();
}

async function handleClearButton() {
  if (!S.hasImg) return;
  if (S.hasMask || S.maskPixels > 0) {
    clearCanvasMask();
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
  if (!file || !file.type?.startsWith('image/')) return;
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

async function exportRawMaskBlob() {
  if (!S.hasImg || !S.hasMask || !els?.mask) return null;
  return canvasToPngBlob(els.mask);
}

export async function exportImageBlob() {
  if (!S.hasImg || !S.w || !S.h || !els?.base) return null;
  if (S.baseBlob) return S.baseBlob;
  if (S.baseBlobPromise) {
    const blob = await S.baseBlobPromise;
    return S.hasImg ? blob : null;
  }
  const blob = await canvasToPngBlob(els.base);
  if (S.hasImg) S.baseBlob = blob;
  return blob;
}

/**
 * Exports binary black/white PNG Blob (white = painted red mask, black = untouched).
 * Returns null if no mask pixels exist.
 */
export async function exportMaskBlob() {
  if (!S.hasImg || !S.w || !S.h) return null;
  const src = mctx.getImageData(0, 0, S.w, S.h);
  const p = src.data;
  let active = 0;
  for (let i = 0; i < p.length; i += 4) {
    const on = p[i + 3] > ALPHA_THRESHOLD;
    if (on) active++;
    const v = on ? 255 : 0;
    p[i] = v;
    p[i + 1] = v;
    p[i + 2] = v;
    p[i + 3] = 255;
  }
  if (active < MASK_MIN_PIXELS) return null;
  const off = document.createElement('canvas');
  off.width = S.w;
  off.height = S.h;
  off.getContext('2d').putImageData(src, 0, 0);
  const blob = await canvasToPngBlob(off);
  off.width = 0;
  off.height = 0;
  return blob;
}

export async function exportCanvasBlobs() {
  const [image, mask] = await Promise.all([exportImageBlob(), exportMaskBlob()]);
  return { image, mask, w: S.w, h: S.h };
}

export function getCanvasState() {
  return {
    hasImage: S.hasImg,
    hasMask: S.hasMask,
    w: S.w,
    h: S.h,
    tool: S.tool,
    brushSize: S.size,
    wandTolerance: S.tolerance,
    zoom: S.s,
  };
}

export function onCanvasChange(fn) {
  changeListeners.add(fn);
  return () => changeListeners.delete(fn);
}

/* ---------------- Delegated Actions & Shortcuts ---------------- */

export function handleCanvasAction(action, el) {
  if (!els) return;
  switch (action) {
    case 'mc-open':
      els.fileInput?.click();
      return;
    case 'mc-tool':
      setTool(el.dataset.tool);
      return;
    case 'mc-grow':
      morphMask(2);
      return;
    case 'mc-shrink':
      morphMask(-2);
      return;
    case 'mc-invert':
      invertMask();
      return;
    case 'mc-clear':
      handleClearButton();
      return;
    case 'mc-undo':
      undo();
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

  // Escape exits fullscreen canvas regardless of activeElement
  if (ev.key === 'Escape' && isCanvasFullscreen()) {
    ev.preventDefault();
    exitCanvasFullscreen();
    return true;
  }

  if (state.activeTab !== 'qwen' && !isCanvasFullscreen()) return false;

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

  // Undo / Redo (layout-independent via ev.code)
  if ((ev.ctrlKey || ev.metaKey) && (code === 'KeyZ' || k === 'z')) {
    if (!S.hasImg) return false;
    ev.preventDefault();
    if (S.drawing) cancelActiveStroke();
    if (ev.shiftKey) redo();
    else undo();
    return true;
  }
  if ((ev.ctrlKey || ev.metaKey) && (code === 'KeyY' || k === 'y')) {
    if (!S.hasImg) return false;
    ev.preventDefault();
    if (S.drawing) cancelActiveStroke();
    redo();
    return true;
  }

  if (ev.ctrlKey || ev.metaKey || ev.altKey) return false;

  // Space pan (only when hovering canvas, focused inside canvas, or fullscreen)
  if (code === 'Space') {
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
    if (S.tool === 'wand') setTolerance(S.tolerance - 4);
    else setSize(S.size - (S.size > 64 ? 16 : 4));
    return true;
  }
  if (code === 'BracketRight' || ev.key === ']') {
    if (S.tool === 'wand') setTolerance(S.tolerance + 4);
    else setSize(S.size + (S.size >= 64 ? 16 : 4));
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
  });
  stage.addEventListener('pointerleave', () => {
    S.hover = false;
    cursorUpdate();
  });

  stage.addEventListener('pointerdown', (e) => {
    stage.focus({ preventScroll: true });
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
    if (e.button !== 0) return;

    const p = toImg(e);

    if (S.tool === 'wand') {
      magicWandAt(p[0], p[1], e.altKey);
      return;
    }

    try {
      stage.setPointerCapture(e.pointerId);
    } catch (_) {}
    snap();
    S.drawing = true;
    setState({ isDirty: true });

    if (S.tool === 'lasso') {
      S.lassoErase = e.altKey;
      S.pts = [p];
    } else {
      stamp(p[0], p[1]);
      S.last = p;
    }
  });

  stage.addEventListener('pointermove', (e) => {
    S.hover = true;
    cursorUpdate(e);
    if (S.pan) {
      S.tx = S.pan.tx + (e.clientX - S.pan.x);
      S.ty = S.pan.ty + (e.clientY - S.pan.y);
      applyView();
      return;
    }
    if (!S.drawing) return;
    const p = toImg(e);
    if (S.tool === 'lasso') {
      S.pts.push(p);
      lassoPreview();
    } else {
      seg(S.last, p);
      S.last = p;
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
      S.pan = null;
      stage.classList.remove('panning');
      if (!S.space) stage.classList.remove('pan');
      cursorUpdate(e);
      return;
    }
    if (!S.drawing) return;
    S.drawing = false;

    if (S.tool === 'lasso') {
      const drewPolygon = S.pts.length > 2;
      if (drewPolygon) {
        mctx.save();
        mctx.globalCompositeOperation = S.lassoErase ? 'destination-out' : 'source-over';
        mctx.fillStyle = '#ff2d2d';
        mctx.beginPath();
        S.pts.forEach((p, i) => (i ? mctx.lineTo(p[0], p[1]) : mctx.moveTo(p[0], p[1])));
        mctx.closePath();
        mctx.fill();
        mctx.restore();
      } else if (S.undo.length) {
        S.undo.pop();
      }
      S.pts = [];
      S.lassoErase = false;
      lctx.clearRect(0, 0, S.w, S.h);
      if (!drewPolygon) {
        updateButtonsAndBadges();
        emitChange();
        return;
      }
    }

    commitMaskChange();
  }

  stage.addEventListener('pointerup', endDraw);
  stage.addEventListener('pointercancel', endDraw);

  stage.addEventListener(
    'wheel',
    (e) => {
      if (!S.hasImg) return;
      e.preventDefault();
      const r = stage.getBoundingClientRect();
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
    if (e.code === 'KeyH' && S.peeking) {
      S.peeking = false;
      if (els?.mask) els.mask.style.opacity = '';
    }
  });

  window.addEventListener('blur', () => {
    if (S.space) {
      S.space = false;
      if (!S.pan) stage.classList.remove('pan');
      cursorUpdate();
    }
    if (S.peeking) {
      S.peeking = false;
      if (els?.mask) els.mask.style.opacity = '';
    }
  });

  document.addEventListener('paste', (e) => {
    if (state.activeTab !== 'qwen' && !isCanvasFullscreen()) return;
    if (state.guideOpen || isViewerOpen() || isConfirmModalOpen()) return;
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

    const canvasTargeted = S.hover || S.rootHover || isCanvasFullscreen() || root.contains(ae);
    if (!canvasTargeted) return;

    const items = Array.from(e.clipboardData?.items || []);
    const imgItem = items.find((i) => i.type.startsWith('image/'));
    if (!imgItem) return;

    const file = imgItem.getAsFile();
    if (file) {
      e.preventDefault();
      handleFileLoad(file);
    }
  });

  if (typeof ResizeObserver !== 'undefined') {
    new ResizeObserver(() => {
      if (S.hasImg && (!S.userZoomed || S.needsFit)) {
        fit();
      }
    }).observe(stage);
  }
}

async function restoreSessionFromIDB() {
  const startSeq = S.loadSeq;
  const saved = await idbGet(IDB_KEY);
  if (!saved || !saved.imageBlob || S.loadSeq !== startSeq) return;
  try {
    await loadCanvasImage(saved.imageBlob, {
      maskSource: saved.maskBlob || null,
      resetMask: true,
      persist: false,
    });
  } catch (err) {
    console.warn('[canvas restore session]', err);
  }
}

export function initCanvas() {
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
    sizeWrap: document.getElementById('mc-size-wrap'),
    sizeSlider: document.getElementById('mc-size-slider'),
    sizeVal: document.getElementById('brush-size-val'),
    tolWrap: document.getElementById('mc-tol-wrap'),
    tolSlider: document.getElementById('mc-tol-slider'),
    tolVal: document.getElementById('wand-tol-val'),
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

  bctx = base.getContext('2d', { willReadFrequently: true });
  mctx = mask.getContext('2d', { willReadFrequently: true });
  lctx = lasso.getContext('2d');

  setSize(64);
  setTolerance(32);
  setTool('brush');
  updateButtonsAndBadges();
  bindEvents();
  restoreSessionFromIDB();
}
