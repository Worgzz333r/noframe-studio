/**
 * NoFrame Studio — Pure helper utilities for Library & Viewer (Stage 2).
 */

export const STAGE_META = [
  { key: 'out', shortLabel: 'Result', viewerLabel: 'Result', hotkey: '1' },
  { key: 'raw', shortLabel: 'Pre-up', viewerLabel: 'Pre-upscale', hotkey: '2' },
  { key: 'ref', shortLabel: 'Ref', viewerLabel: 'Reference', hotkey: '3' },
  { key: 'mask', shortLabel: 'Mask', viewerLabel: 'Mask', hotkey: '4' },
  { key: 'ref2', shortLabel: 'Ref 2', viewerLabel: 'Ref 2', hotkey: '5' },
  { key: 'ref3', shortLabel: 'Ref 3', viewerLabel: 'Ref 3', hotkey: '6' },
];

const SHORT_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

const RES_PRESET_LABELS = {
  '768': 'Fast (0.6 MP)',
  '1024': 'Balanced (1.0 MP)',
  auto: 'Balanced (1.0 MP)',
  '1280': 'High Detail (1.6 MP)',
  '1536': 'Ultra Detail (2.4 MP)',
  original: 'Original (≤2048)',
};

export function formatLibraryModelLabel(raw) {
  return String(raw || 'uc_int8').replace(/\.(safetensors|gguf|ckpt)$/i, '');
}

/**
 * Group a history timestamp ("YYYY-MM-DD HH:MM:SS") into a friendly date bucket.
 */
export function groupDateBucket(tsStr, now = new Date()) {
  const m = String(tsStr || '').trim().match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (!m) {
    return { key: 'unknown', label: 'Earlier' };
  }
  const year = Number(m[1]);
  const month = Number(m[2]);
  const day = Number(m[3]);
  if (month < 1 || month > 12 || day < 1 || day > 31) {
    return { key: 'unknown', label: 'Earlier' };
  }
  const key = `${m[1]}-${m[2]}-${m[3]}`;
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const target = new Date(year, month - 1, day);
  if (
    target.getFullYear() !== year ||
    target.getMonth() !== month - 1 ||
    target.getDate() !== day
  ) {
    return { key: 'unknown', label: 'Earlier' };
  }
  const diffDays = Math.round((today.getTime() - target.getTime()) / 86400000);
  if (diffDays === 0) return { key, label: 'Today' };
  if (diffDays === 1) return { key, label: 'Yesterday' };
  const monLabel = SHORT_MONTHS[month - 1];
  if (year === now.getFullYear()) {
    return { key, label: `${monLabel} ${day}` };
  }
  return { key, label: `${monLabel} ${day}, ${year}` };
}

/**
 * Normalize all displayable generation parameters from a Library detail object.
 */
export function extractDetailSpecs(detail) {
  const p = detail?.params || {};
  const seed = p.seed ?? '—';
  const steps = p.steps ?? '—';
  const cfgNum = p.cfg != null ? Number(p.cfg) : 1.0;
  const cfg = Number.isFinite(cfgNum) ? cfgNum.toFixed(1) : '1.0';
  const hasCustomCfg = Number.isFinite(cfgNum) && cfgNum > 1.0 + 1e-6;
  const denoise = p.denoise != null ? Number(p.denoise).toFixed(2) : '—';
  const genTimeNum = p.generation_time_s != null ? Number(p.generation_time_s) : null;
  const hasGenTime = genTimeNum != null && Number.isFinite(genTimeNum) && genTimeNum > 0;
  const rawModel = p.model || 'uc_int8';
  const modelLabel = formatLibraryModelLabel(rawModel);

  const loraShort = p.lora ? String(p.lora).replace(/\.safetensors$/i, '') : 'None';
  const loraStr = p.lora && p.lora_strength != null ? `${loraShort} (${p.lora_strength})` : loraShort;

  const upscalerStr = p.upscale
    ? p.upscale_method === 'ultrasharp'
      ? '4x-UltraSharp'
      : p.upscale_method === 'lanczos'
        ? 'Lanczos'
        : p.upscale_method || 'Lanczos'
    : 'Off';

  const outW = detail?.width || p.width;
  const outH = detail?.height || p.height;
  const outputSizeStr = outW && outH ? `${outW} × ${outH} px` : '—';

  const resKey = p.resolution != null ? String(p.resolution).trim().toLowerCase() : '';
  const resLabel = resKey ? (RES_PRESET_LABELS[resKey] || `${p.resolution}px`) : '';
  const arRaw = p.aspect_ratio != null ? String(p.aspect_ratio).trim().toLowerCase() : '';
  const targetPresetParts = [];
  if (arRaw === 'custom') {
    targetPresetParts.push(
      p.custom_width && p.custom_height && outputSizeStr === '—'
        ? `Custom (${p.custom_width} × ${p.custom_height})`
        : 'Custom W×H',
    );
  } else {
    if (resLabel) targetPresetParts.push(resLabel);
    if (arRaw === 'source') {
      targetPresetParts.push('Match Source');
    } else if (arRaw) {
      targetPresetParts.push(arRaw);
    } else if (p.max_side != null && Number(p.max_side) > 0) {
      targetPresetParts.push(`max ${p.max_side}px`);
    }
  }
  const targetPresetStr = targetPresetParts.length ? targetPresetParts.join(' · ') : '—';

  let enhanceStr = '—';
  if (p.enhance === false) {
    enhanceStr = 'Off';
  } else if (p.enhance === true) {
    const m = String(p.enhancer_mode || 'balanced').trim();
    enhanceStr = m ? m.charAt(0).toUpperCase() + m.slice(1).toLowerCase() : 'Balanced';
  }

  const hasMask = Boolean(detail?.has_mask || p.mask);
  const maskStr = hasMask
    ? `Yes · ${p.mask_crop ? 'Mask crop' : 'Full frame'}${
        p.feathering != null ? ` · feather ${Number(p.feathering).toFixed(1).replace(/\.0$/, '')}%` : ''
      }`
    : 'None';

  const refsCount = Number(detail?.refs_count || 0);

  const pillsArr = Array.isArray(detail?.pill_labels)
    ? detail.pill_labels
    : Array.isArray(p.pill_ids)
      ? p.pill_ids
      : Array.isArray(p.pills)
        ? p.pills
        : [];

  const sliderItems = Array.isArray(detail?.slider_items)
    ? detail.slider_items
    : Object.entries(p.sliders && typeof p.sliders === 'object' ? p.sliders : {}).map(([k, v]) => ({
        label: k,
        value: v,
      }));

  return {
    rawModel,
    modelLabel,
    seed: String(seed),
    steps: String(steps),
    cfg,
    hasCustomCfg,
    denoise,
    genTimeNum: hasGenTime ? genTimeNum : null,
    loraStr,
    upscalerStr,
    outputSizeStr,
    targetPresetStr,
    enhanceStr,
    hasMask,
    maskStr,
    refsCount,
    pillsArr,
    sliderItems,
  };
}

function truncateText(text, maxLen = 36) {
  const s = String(text || '').trim().replace(/\s+/g, ' ');
  if (!s) return '—';
  if (s.length <= maxLen) return s;
  return `${s.slice(0, maxLen - 1)}…`;
}

function formatPillsSummary(pillsArr) {
  if (!pillsArr.length) return 'None';
  return pillsArr.join(', ');
}

function formatSlidersSummary(sliderItems) {
  if (!sliderItems.length) return 'None';
  return sliderItems
    .map((sl) => `${sl.label}: ${sl.value}`)
    .sort()
    .join(', ');
}

/**
 * Compute only the differing parameters between two generation detail objects.
 */
export function computeCompareDiff(detailA, detailB) {
  if (!detailA || !detailB) return [];
  const a = extractDetailSpecs(detailA);
  const b = extractDetailSpecs(detailB);
  const diffs = [];

  const pushIfDiff = (key, label, valA, valB, fullA = null, fullB = null) => {
    const sA = String(valA ?? '—');
    const sB = String(valB ?? '—');
    if (sA === sB) return;
    const entry = { key, label, a: sA, b: sB };
    if (fullA !== null || fullB !== null) {
      entry.fullA = fullA ?? sA;
      entry.fullB = fullB ?? sB;
    }
    diffs.push(entry);
  };

  pushIfDiff('model', 'Model', a.modelLabel, b.modelLabel);
  pushIfDiff('seed', 'Seed', a.seed, b.seed);
  pushIfDiff('steps', 'Steps', a.steps, b.steps);
  pushIfDiff('denoise', 'Denoise', a.denoise, b.denoise);
  pushIfDiff('cfg', 'CFG', a.cfg, b.cfg);
  pushIfDiff('size', 'Size', a.outputSizeStr, b.outputSizeStr);
  pushIfDiff('preset', 'Preset', a.targetPresetStr, b.targetPresetStr);
  pushIfDiff('upscaler', 'Upscaler', a.upscalerStr, b.upscalerStr);
  pushIfDiff('lora', 'LoRA', a.loraStr, b.loraStr);
  pushIfDiff('enhance', 'Enhance', a.enhanceStr, b.enhanceStr);
  pushIfDiff('mask', 'Mask', a.maskStr, b.maskStr);
  pushIfDiff('refs', 'Extra Refs', String(a.refsCount), String(b.refsCount));

  const pillsA = formatPillsSummary(a.pillsArr);
  const pillsB = formatPillsSummary(b.pillsArr);
  if (pillsA !== pillsB) {
    pushIfDiff('pills', 'Pills', truncateText(pillsA, 28), truncateText(pillsB, 28), pillsA, pillsB);
  }

  const slA = formatSlidersSummary(a.sliderItems);
  const slB = formatSlidersSummary(b.sliderItems);
  if (slA !== slB) {
    pushIfDiff('sliders', 'Sliders', truncateText(slA, 28), truncateText(slB, 28), slA, slB);
  }

  const promptA = String(detailA.prompt || '').trim();
  const promptB = String(detailB.prompt || '').trim();
  if (promptA !== promptB) {
    pushIfDiff('prompt', 'Prompt', truncateText(promptA, 34), truncateText(promptB, 34), promptA || '—', promptB || '—');
  }

  return diffs;
}
