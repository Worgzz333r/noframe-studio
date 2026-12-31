import test from 'node:test';
import assert from 'node:assert/strict';
import {
  computeMiniBoxSize,
  computeT2iDims,
  getCustomSizeWarnings,
  getVramBudgetBadge,
  isSwappableAspect,
  normalizeAspectRatio,
  normalizeCustomSide,
  swapAspectRatio,
} from '../frontend/js/aspect.js';

test('normalizeAspectRatio accepts known presets and falls back to 1:1', () => {
  assert.equal(normalizeAspectRatio('4:3'), '4:3');
  assert.equal(normalizeAspectRatio(' 21:9 '), '21:9');
  assert.equal(normalizeAspectRatio('CUSTOM'), 'custom');
  assert.equal(normalizeAspectRatio('5:4'), '5:4');
  assert.equal(normalizeAspectRatio('invalid'), '1:1');
  assert.equal(normalizeAspectRatio(null), '1:1');
});

test('normalizeCustomSide snaps to 32 and clamps to 256..2048', () => {
  assert.equal(normalizeCustomSide(1000), 992);
  assert.equal(normalizeCustomSide(120), 256);
  assert.equal(normalizeCustomSide(4096), 2048);
  assert.equal(normalizeCustomSide(true, 1024), 1024);
  assert.equal(normalizeCustomSide('bad', 768), 768);
});

test('swapAspectRatio flips presets and custom dimensions', () => {
  assert.equal(isSwappableAspect('1:1'), false);
  assert.equal(isSwappableAspect('4:3'), true);
  assert.equal(isSwappableAspect('custom', 1024, 1024), false);
  assert.equal(isSwappableAspect('custom', 1024, 768), true);
  assert.equal(swapAspectRatio('4:3').aspect_ratio, '3:4');
  assert.equal(swapAspectRatio('16:9').aspect_ratio, '9:16');
  assert.equal(swapAspectRatio('21:9').aspect_ratio, '9:16');
  assert.deepEqual(swapAspectRatio('custom', 1280, 960), {
    aspect_ratio: 'custom',
    custom_width: 960,
    custom_height: 1280,
  });
});

test('computeT2iDims matches Python aspect.py math', () => {
  assert.deepEqual(computeT2iDims('1024', '1:1'), { w: 1024, h: 1024 });
  assert.deepEqual(computeT2iDims('1024', '4:3'), { w: 1184, h: 896 });
  assert.deepEqual(computeT2iDims('1024', '16:9'), { w: 1376, h: 768 });
  assert.deepEqual(computeT2iDims('1024', '9:16'), { w: 768, h: 1376 });
  assert.deepEqual(computeT2iDims('1024', '21:9'), { w: 1568, h: 672 });
  assert.deepEqual(computeT2iDims('768', 'custom', 1280, 960), { w: 1280, h: 960 });
  assert.deepEqual(computeT2iDims('1536', '16:9'), { w: 2048, h: 1152 });
});

test('computeMiniBoxSize preserves orientation and clamps minimum', () => {
  assert.deepEqual(computeMiniBoxSize(1024, 1024, 13, 6), { w: 13, h: 13 });
  assert.deepEqual(computeMiniBoxSize(1376, 768, 13, 6), { w: 13, h: 7 });
  assert.deepEqual(computeMiniBoxSize(672, 1568, 13, 6), { w: 6, h: 13 });
});

test('getVramBudgetBadge returns sensible tone across VRAM tiers', () => {
  assert.equal(getVramBudgetBadge(768, 768, 4).tone, 'ok');
  assert.equal(getVramBudgetBadge(1024, 1024, 4).tone, 'note');
  assert.equal(getVramBudgetBadge(1280, 1280, 4).tone, 'warn');
  assert.equal(getVramBudgetBadge(1024, 1024, 6).tone, 'note');
  assert.equal(getVramBudgetBadge(1024, 1024, 8).tone, 'ok');
  assert.equal(getVramBudgetBadge(1280, 1280, 8).tone, 'note');
  assert.equal(getVramBudgetBadge(1536, 1536, 8).tone, 'warn');
  assert.equal(getVramBudgetBadge(1280, 1280, 12).tone, 'ok');
  assert.equal(getVramBudgetBadge(1536, 1536, 24).tone, 'ok');
});

test('getCustomSizeWarnings stays quiet on safe presets and flags edge cases', () => {
  assert.deepEqual(getCustomSizeWarnings(1024, 1024), []);
  assert.deepEqual(getCustomSizeWarnings(1184, 896), []);
  assert.deepEqual(getCustomSizeWarnings(1376, 768), []);
  assert.deepEqual(getCustomSizeWarnings(1568, 672), []);
  assert.deepEqual(getCustomSizeWarnings(1536, 1536), []);
  assert.ok(getCustomSizeWarnings(256, 1024).some((w) => w.includes('512 px')));
  assert.ok(getCustomSizeWarnings(256, 1024).some((w) => w.includes('>2.5:1')));
  assert.ok(getCustomSizeWarnings(1920, 512).some((w) => w.includes('>2.5:1')));
  assert.ok(getCustomSizeWarnings(2048, 2048).some((w) => w.includes('>2.4 MP')));
  assert.equal(getCustomSizeWarnings(256, 2048).length, 2);
});
