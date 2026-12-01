/**
 * Shared Smart Magic Wand algorithm used by both `wand_worker.js` (module worker)
 * and `canvas.js` (synchronous fallback).
 *
 * Key properties:
 * - Point sampling at exact (ix, iy) so edge/thin-detail clicks never average in background colors.
 * - Balanced perceptual YCbCr distance: 1.0 * dy^2 + 1.5 * (dcb^2 + dcr^2) <= tol^2.
 * - Local edge-stop in Contiguous BFS: prevents leaking across sharp contours into similar-tone areas.
 * - Morphological 1-2px hole filling within bounding box.
 * - Clean edge AA without outward halo inflation.
 */

export function computeWandMask({ ix, iy, w, h, tolerance, contiguous }, pixels) {
  const total = w * h;
  if (ix < 0 || iy < 0 || ix >= w || iy >= h || !pixels || pixels.length < total * 4) {
    return { empty: true };
  }

  // 1. Exact point sample at (ix, iy)
  const startIdx = iy * w + ix;
  const sOff = startIdx * 4;
  const sr = pixels[sOff];
  const sg = pixels[sOff + 1];
  const sb = pixels[sOff + 2];

  const sy = 0.299 * sr + 0.587 * sg + 0.114 * sb;
  const scb = -0.168736 * sr - 0.331264 * sg + 0.5 * sb;
  const scr = 0.5 * sr - 0.418688 * sg - 0.081312 * sb;
  const maxDistSq = tolerance * tolerance;

  const selected = new Uint8Array(total);
  let minX = w;
  let maxX = -1;
  let minY = h;
  let maxY = -1;

  if (contiguous) {
    // 2a. 4-connected BFS with local edge-stop
    const stepMaxSq = Math.max(maxDistSq * 0.65, 256); // >= 16^2 so smooth gradients pass, sharp edges stop
    const queue = new Int32Array(total);
    let head = 0;
    let tail = 0;
    selected[startIdx] = 1;
    queue[tail++] = startIdx;
    minX = ix;
    maxX = ix;
    minY = iy;
    maxY = iy;

    const tryVisit = (nIdx, cy, ccb, ccr) => {
      if (selected[nIdx]) return;
      const no = nIdx * 4;
      const r = pixels[no];
      const g = pixels[no + 1];
      const b = pixels[no + 2];
      const ny = 0.299 * r + 0.587 * g + 0.114 * b;
      const ncb = -0.168736 * r - 0.331264 * g + 0.5 * b;
      const ncr = 0.5 * r - 0.418688 * g - 0.081312 * b;

      const dy = ny - sy;
      const dcb = ncb - scb;
      const dcr = ncr - scr;
      if (dy * dy + 1.5 * (dcb * dcb + dcr * dcr) > maxDistSq) return;

      const sdy = ny - cy;
      const sdcb = ncb - ccb;
      const sdcr = ncr - ccr;
      if (sdy * sdy + 1.5 * (sdcb * sdcb + sdcr * sdcr) > stepMaxSq) return;

      selected[nIdx] = 1;
      queue[tail++] = nIdx;
    };

    while (head < tail) {
      const idx = queue[head++];
      const px = idx % w;
      const py = (idx - px) / w;

      if (px < minX) minX = px;
      if (px > maxX) maxX = px;
      if (py < minY) minY = py;
      if (py > maxY) maxY = py;

      const co = idx * 4;
      const cr = pixels[co];
      const cg = pixels[co + 1];
      const cb = pixels[co + 2];
      const cy = 0.299 * cr + 0.587 * cg + 0.114 * cb;
      const ccb = -0.168736 * cr - 0.331264 * cg + 0.5 * cb;
      const ccr = 0.5 * cr - 0.418688 * cg - 0.081312 * cb;

      if (px > 0) tryVisit(idx - 1, cy, ccb, ccr);
      if (px + 1 < w) tryVisit(idx + 1, cy, ccb, ccr);
      if (py > 0) tryVisit(idx - w, cy, ccb, ccr);
      if (py + 1 < h) tryVisit(idx + w, cy, ccb, ccr);
    }
  } else {
    // 2b. Global color selection across the entire image
    for (let py = 0; py < h; py++) {
      const row = py * w;
      for (let px = 0; px < w; px++) {
        const idx = row + px;
        const no = idx * 4;
        const r = pixels[no];
        const g = pixels[no + 1];
        const b = pixels[no + 2];
        const ny = 0.299 * r + 0.587 * g + 0.114 * b;
        const ncb = -0.168736 * r - 0.331264 * g + 0.5 * b;
        const ncr = 0.5 * r - 0.418688 * g - 0.081312 * b;
        const dy = ny - sy;
        const dcb = ncb - scb;
        const dcr = ncr - scr;
        if (dy * dy + 1.5 * (dcb * dcb + dcr * dcr) <= maxDistSq) {
          selected[idx] = 1;
          if (px < minX) minX = px;
          if (px > maxX) maxX = px;
          if (py < minY) minY = py;
          if (py > maxY) maxY = py;
        }
      }
    }
  }

  if (maxX < minX || maxY < minY) {
    return { empty: true };
  }

  // 3. Morphological hole filling within bounding box
  const bMinX = Math.max(0, minX - 2);
  const bMaxX = Math.min(w - 1, maxX + 2);
  const bMinY = Math.max(0, minY - 2);
  const bMaxY = Math.min(h - 1, maxY + 2);

  const stage1 = new Uint8Array(selected);
  for (let y = bMinY; y <= bMaxY; y++) {
    const row = y * w;
    for (let x = bMinX; x <= bMaxX; x++) {
      const idx = row + x;
      if (selected[idx]) continue;
      let neighbors = 0;
      if (x > 0 && selected[idx - 1]) neighbors++;
      if (x + 1 < w && selected[idx + 1]) neighbors++;
      if (y > 0 && selected[idx - w]) neighbors++;
      if (y + 1 < h && selected[idx + w]) neighbors++;
      if (x > 0 && y > 0 && selected[idx - w - 1]) neighbors++;
      if (x + 1 < w && y > 0 && selected[idx - w + 1]) neighbors++;
      if (x > 0 && y + 1 < h && selected[idx + w - 1]) neighbors++;
      if (x + 1 < w && y + 1 < h && selected[idx + w + 1]) neighbors++;
      if (neighbors >= 5) {
        stage1[idx] = 1;
      }
    }
  }

  // 4. Clean edge anti-aliasing: solid interior, soft concave corners, no outward halo
  const bw = bMaxX - bMinX + 1;
  const bh = bMaxY - bMinY + 1;
  const maskAlpha = new Uint8Array(bw * bh);

  for (let py = bMinY; py <= bMaxY; py++) {
    const row = py * w;
    const pRow = (py - bMinY) * bw;
    for (let px = bMinX; px <= bMaxX; px++) {
      const inside = stage1[row + px];
      let sum = 0;
      for (let dy = -1; dy <= 1; dy++) {
        const ny = py + dy;
        if (ny < 0 || ny >= h) continue;
        const nrow = ny * w;
        for (let dx = -1; dx <= 1; dx++) {
          const nx = px + dx;
          if (nx < 0 || nx >= w) continue;
          if (stage1[nrow + nx]) sum++;
        }
      }
      if (inside) {
        maskAlpha[pRow + (px - bMinX)] = sum >= 4 ? 255 : Math.round((sum / 4) * 255);
      } else if (sum >= 6) {
        maskAlpha[pRow + (px - bMinX)] = Math.round(((sum - 5) / 4) * 160);
      }
    }
  }

  return { empty: false, bMinX, bMinY, bw, bh, maskAlpha };
}
