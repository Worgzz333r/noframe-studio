/**
 * NoFrame Studio — Aspect Ratio presets & T2I dimension math.
 * Mirrors fs/core/aspect.py identically (multiple-of-32 aligned, clamped 256–2048).
 */

export const ASPECT_PRESETS = [
  { id: '1:1', label: '1:1', w: 1, h: 1, tip: 'Square (avatar, gallery)' },
  { id: '5:4', label: '5:4', w: 5, h: 4, tip: 'Medium-format photo (landscape)' },
  { id: '4:3', label: '4:3', w: 4, h: 3, tip: 'Standard photo (landscape)' },
  { id: '3:2', label: '3:2', w: 3, h: 2, tip: 'Classic camera (landscape)' },
  { id: '16:9', label: '16:9', w: 16, h: 9, tip: 'Widescreen / video' },
  { id: '21:9', label: '21:9', w: 21, h: 9, tip: 'Ultrawide / cinema' },
  { id: '4:5', label: '4:5', w: 4, h: 5, tip: 'Social portrait' },
  { id: '3:4', label: '3:4', w: 3, h: 4, tip: 'Classic portrait' },
  { id: '2:3', label: '2:3', w: 2, h: 3, tip: 'Classic camera (portrait)' },
  { id: '9:16', label: '9:16', w: 9, h: 16, tip: 'Vertical / Reels / Stories' },
  { id: 'custom', label: 'Custom', w: 0, h: 0, tip: 'Custom width × height (multiple of 32)' },
];

const ASPECT_MAP = new Map([
  ['1:1', [1, 1]],
  ['5:4', [5, 4]],
  ['4:3', [4, 3]],
  ['3:2', [3, 2]],
  ['16:9', [16, 9]],
  ['21:9', [21, 9]],
  ['4:5', [4, 5]],
  ['3:4', [3, 4]],
  ['2:3', [2, 3]],
  ['9:16', [9, 16]],
]);

const SWAP_MAP = {
  '1:1': '1:1',
  '5:4': '4:5',
  '4:5': '5:4',
  '4:3': '3:4',
  '3:4': '4:3',
  '3:2': '2:3',
  '2:3': '3:2',
  '16:9': '9:16',
  '9:16': '16:9',
  '21:9': '9:16',
};

export function normalizeAspectRatio(val) {
  const raw = String(val ?? '').trim().toLowerCase();
  if (raw === 'custom' || ASPECT_MAP.has(raw)) return raw;
  return '1:1';
}

export function normalizeCustomSide(val, fallback = 1024, { multiple = 32, minSide = 256, maxSide = 2048 } = {}) {
  let num = fallback;
  if (typeof val !== 'boolean' && val !== null && val !== undefined && String(val).trim() !== '') {
    const fv = Number(val);
    if (Number.isFinite(fv) && fv > 0) num = fv;
  }
  const snapped = Math.round(num / multiple) * multiple;
  return Math.max(minSide, Math.min(maxSide, snapped));
}

export function isSwappableAspect(ar, customW = null, customH = null) {
  const norm = normalizeAspectRatio(ar);
  if (norm === '1:1') return false;
  if (norm === 'custom' && customW !== null && customH !== null) {
    const nw = Number(customW);
    const nh = Number(customH);
    if (Number.isFinite(nw) && nw > 0 && Number.isFinite(nh) && nh > 0) {
      return normalizeCustomSide(nw) !== normalizeCustomSide(nh);
    }
  }
  return true;
}

export function swapAspectRatio(ar, customW = 1024, customH = 1024) {
  const norm = normalizeAspectRatio(ar);
  if (norm === 'custom') {
    return {
      aspect_ratio: 'custom',
      custom_width: normalizeCustomSide(customH, 1024),
      custom_height: normalizeCustomSide(customW, 1024),
    };
  }
  return {
    aspect_ratio: SWAP_MAP[norm] || '1:1',
    custom_width: normalizeCustomSide(customW, 1024),
    custom_height: normalizeCustomSide(customH, 1024),
  };
}

export function computeT2iDims(
  resVal = '1024',
  aspectRatio = '1:1',
  customW = 1024,
  customH = 1024,
  { multiple = 32, minSide = 256, maxSide = 2048 } = {},
) {
  const ar = normalizeAspectRatio(aspectRatio);
  if (ar === 'custom') {
    return {
      w: normalizeCustomSide(customW, 1024, { multiple, minSide, maxSide }),
      h: normalizeCustomSide(customH, 1024, { multiple, minSide, maxSide }),
    };
  }

  const raw = String(resVal ?? '1024').trim().toLowerCase();
  let target = 1024;
  if (raw && raw !== 'auto' && raw !== 'авто' && raw !== 'original') {
    const fv = Number(raw);
    if (Number.isFinite(fv) && fv > 0) target = Math.trunc(fv);
  }
  target = Math.max(minSide, Math.min(maxSide, target));

  if (ar === '1:1') {
    const side = Math.max(minSide, Math.min(maxSide, Math.round(target / multiple) * multiple));
    return { w: side, h: side };
  }

  const [rw, rh] = ASPECT_MAP.get(ar);
  const area = target * target;
  const ratio = rw / rh;
  const rawW = Math.sqrt(area * ratio);
  const rawH = Math.sqrt(area / ratio);
  const cap = Math.min(1, maxSide / Math.max(rawW, rawH));
  const w = Math.max(minSide, Math.min(maxSide, Math.round((rawW * cap) / multiple) * multiple));
  const h = Math.max(minSide, Math.min(maxSide, Math.round((rawH * cap) / multiple) * multiple));
  return { w, h };
}

export function computeMiniBoxSize(w, h, maxPx = 13, minPx = 6) {
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) {
    return { w: maxPx, h: maxPx };
  }
  if (w >= h) {
    return { w: maxPx, h: Math.max(minPx, Math.round((h / w) * maxPx)) };
  }
  return { w: Math.max(minPx, Math.round((w / h) * maxPx)), h: maxPx };
}

export function getVramBudgetBadge(rw, rh, vramTotalGb) {
  const hasNum = typeof vramTotalGb === 'number' && Number.isFinite(vramTotalGb) && vramTotalGb > 0;
  const vram = hasNum ? Math.round(vramTotalGb) : 8;
  const mp = Math.max(0, (Number(rw) || 0) * (Number(rh) || 0)) / 1_000_000;
  if (vram <= 6) {
    if (mp <= 0.65) return { tone: 'ok', text: `${vram} GB · OK` };
    if (mp <= 1.15) return { tone: 'note', text: `${vram} GB · Tight` };
    return { tone: 'warn', text: `Heavy · ${vram} GB` };
  }
  if (vram <= 10) {
    if (mp <= 1.15) return { tone: 'ok', text: `${vram} GB · OK` };
    if (mp <= 1.75) return { tone: 'note', text: `${vram} GB · Moderate` };
    return { tone: 'warn', text: `Heavy · ${vram} GB` };
  }
  if (vram < 20) {
    if (mp <= 1.85) return { tone: 'ok', text: `${vram} GB · OK` };
    return { tone: 'note', text: 'Slower' };
  }
  return { tone: 'ok', text: `${vram} GB · Fast` };
}

export function getCustomSizeWarnings(rw, rh) {
  const w = Number(rw) || 0;
  const h = Number(rh) || 0;
  if (w <= 0 || h <= 0) return [];
  const minS = Math.min(w, h);
  const maxS = Math.max(w, h);
  const warns = [];
  if (minS < 512) {
    warns.push('Side under 512 px — faces, text, and fine details may look blurry or distorted.');
  }
  if (maxS / minS > 2.5) {
    warns.push('Extreme aspect ratio (>2.5:1) — may cause duplicated subjects or broken framing.');
  }
  if (w * h > 2_450_000) {
    warns.push('Above optimal area (>2.4 MP) — higher risk of artifacts and slow RAM offload. Prefer 1.0–1.6 MP + Upscale.');
  }
  return warns;
}
