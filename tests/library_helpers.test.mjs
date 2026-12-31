import assert from 'node:assert/strict';
import test from 'node:test';

import {
  STAGE_META,
  formatLibraryModelLabel,
  groupDateBucket,
  extractDetailSpecs,
  computeCompareDiff,
} from '../frontend/js/library_helpers.js';

test('STAGE_META defines all 6 ordered stages with hotkeys 1-6', () => {
  assert.deepEqual(
    STAGE_META.map((s) => s.key),
    ['out', 'raw', 'ref', 'mask', 'ref2', 'ref3'],
  );
  assert.deepEqual(
    STAGE_META.map((s) => s.hotkey),
    ['1', '2', '3', '4', '5', '6'],
  );
});

test('formatLibraryModelLabel strips known weight extensions', () => {
  assert.equal(formatLibraryModelLabel('qwen-image-2.1.safetensors'), 'qwen-image-2.1');
  assert.equal(formatLibraryModelLabel('flux2.gguf'), 'flux2');
  assert.equal(formatLibraryModelLabel('legacy.ckpt'), 'legacy');
  assert.equal(formatLibraryModelLabel(''), 'uc_int8');
});

test('groupDateBucket classifies Today, Yesterday, same-year, other-year, and invalid', () => {
  const now = new Date(2026, 11, 31, 14, 0, 0); // Dec 31, 2026
  assert.deepEqual(groupDateBucket('2026-12-31 09:15:00', now), { key: '2026-12-31', label: 'Today' });
  assert.deepEqual(groupDateBucket('2026-12-30 23:59:59', now), { key: '2026-12-30', label: 'Yesterday' });
  assert.deepEqual(groupDateBucket('2026-12-28 12:00:00', now), { key: '2026-12-28', label: 'Dec 28' });
  assert.deepEqual(groupDateBucket('2025-11-05 08:30:00', now), { key: '2025-11-05', label: 'Nov 5, 2025' });
  assert.deepEqual(groupDateBucket('', now), { key: 'unknown', label: 'Earlier' });
  assert.deepEqual(groupDateBucket('2026-02-31 10:00:00', now), { key: 'unknown', label: 'Earlier' });
});

test('extractDetailSpecs formats aspect ratio and custom size presets cleanly', () => {
  const specs = extractDetailSpecs({
    width: 1376,
    height: 768,
    has_mask: true,
    refs_count: 2,
    params: {
      model: 'qwen-image.safetensors',
      seed: 42,
      steps: 24,
      cfg: 1.5,
      denoise: 0.85,
      resolution: '1024',
      aspect_ratio: '16:9',
      upscale: true,
      upscale_method: 'ultrasharp',
      lora: 'detail.safetensors',
      lora_strength: 0.7,
      enhance: true,
      enhancer_mode: 'balanced',
      mask_crop: true,
      feathering: 2.0,
    },
  });
  assert.equal(specs.modelLabel, 'qwen-image');
  assert.equal(specs.outputSizeStr, '1376 × 768 px');
  assert.equal(specs.targetPresetStr, 'Balanced (1.0 MP) · 16:9');
  assert.equal(specs.upscalerStr, '4x-UltraSharp');
  assert.equal(specs.loraStr, 'detail (0.7)');
  assert.equal(specs.hasCustomCfg, true);
  assert.equal(specs.maskStr, 'Yes · Mask crop · feather 2%');
  assert.equal(specs.refsCount, 2);
});

test('computeCompareDiff returns only differing fields', () => {
  const base = {
    prompt: 'studio portrait of a cat',
    width: 1024,
    height: 1024,
    has_mask: false,
    refs_count: 0,
    pill_labels: ['Soft Light'],
    slider_items: [{ label: 'Contrast', value: 1 }],
    params: {
      model: 'qwen-image.safetensors',
      seed: 100,
      steps: 20,
      cfg: 1.0,
      denoise: 0.9,
      resolution: '1024',
      aspect_ratio: '1:1',
      upscale: false,
      enhance: false,
    },
  };
  assert.deepEqual(computeCompareDiff(base, structuredClone(base)), []);

  const other = structuredClone(base);
  other.params.seed = 200;
  other.params.steps = 30;
  other.prompt = 'studio portrait of a dog';
  const diffs = computeCompareDiff(base, other);
  assert.deepEqual(
    diffs.map((d) => d.key),
    ['seed', 'steps', 'prompt'],
  );
  assert.equal(diffs[0].a, '100');
  assert.equal(diffs[0].b, '200');
  assert.equal(diffs[2].fullA, 'studio portrait of a cat');
  assert.equal(diffs[2].fullB, 'studio portrait of a dog');
});
