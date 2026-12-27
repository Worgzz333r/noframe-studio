/**
 * Module Web Worker for Smart Magic Wand mask computation.
 *
 * Caches the base image RGBA buffer per image load sequence (`seq`) so clicks
 * don't re-transfer ~26 MB on every operation, and returns only the tight
 * bounding-box alpha patch as a Transferable Uint8Array.
 */
import { computeWandMask } from './wand_algo.js';

let cachedSeq = -1;
let cachedW = 0;
let cachedH = 0;
let cachedPixels = null;

self.onmessage = (ev) => {
  const msg = ev.data;
  if (!msg || typeof msg !== 'object') return;

  if (msg.type === 'clearImage') {
    cachedSeq = -1;
    cachedW = 0;
    cachedH = 0;
    cachedPixels = null;
    return;
  }

  if (msg.type === 'setImage') {
    if (msg.buffer instanceof ArrayBuffer && msg.w > 0 && msg.h > 0) {
      const px = new Uint8ClampedArray(msg.buffer);
      if (px.length === msg.w * msg.h * 4) {
        cachedSeq = msg.seq;
        cachedW = msg.w;
        cachedH = msg.h;
        cachedPixels = px;
      }
    }
    return;
  }

  if (msg.type === 'run') {
    const { reqId, seq, maskEpoch, wandEpoch, w, h, ix, iy, tolerance, contiguous, subtract, buffer } = msg;
    if (buffer instanceof ArrayBuffer && w > 0 && h > 0) {
      const px = new Uint8ClampedArray(buffer);
      if (px.length === w * h * 4) {
        cachedSeq = seq;
        cachedW = w;
        cachedH = h;
        cachedPixels = px;
      }
    }

    if (
      cachedSeq !== seq ||
      cachedW !== w ||
      cachedH !== h ||
      !cachedPixels ||
      cachedPixels.length !== w * h * 4
    ) {
      self.postMessage({ type: 'result', reqId, seq, maskEpoch, wandEpoch, empty: true, reason: 'stale-image' });
      return;
    }

    const res = computeWandMask({ ix, iy, w, h, tolerance, contiguous }, cachedPixels);
    if (res.empty) {
      self.postMessage({ type: 'result', reqId, seq, maskEpoch, wandEpoch, empty: true });
      return;
    }

    self.postMessage(
      {
        type: 'result',
        reqId,
        seq,
        maskEpoch,
        wandEpoch,
        subtract: Boolean(subtract),
        empty: false,
        bMinX: res.bMinX,
        bMinY: res.bMinY,
        bw: res.bw,
        bh: res.bh,
        maskAlpha: res.maskAlpha,
      },
      [res.maskAlpha.buffer],
    );
  }
};
