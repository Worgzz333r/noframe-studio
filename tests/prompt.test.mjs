import assert from 'node:assert/strict';
import test from 'node:test';
import { composePrompt, editComposition, hasNonNativePromptScript, promptBase, restoreComposition } from '../frontend/js/prompt.js';

const pills = [{ id: 1, text: 'blue scarf' }, { id: 2, text: 'soft light' }];
const sliders = [{ id: 'size', steps: { 1: 'large coat', 2: 'long coat' }, lock: 'keep pose' }];

function compose(base, ids = [], size = 0) {
  return composePrompt(base, pills, new Set(ids), sliders, { size });
}

test('manual suffix changes disable only the overwritten control', () => {
  const ids = new Set([2]);
  const values = { size: 1 };
  let previous = compose('coat', ids, 1);
  for (const word of ['w', 'wa', 'war', 'warm']) {
    previous = editComposition(`coat, ${word} light, large coat, keep pose`, previous, pills, ids, sliders, values);
  }
  assert.equal(ids.size, 0);
  assert.equal(values.size, 1);
  assert.equal(compose(previous.base, ids, 1).rendered, 'coat, warm light, large coat, keep pose');
  assert.equal(compose(previous.base, ids).rendered, 'coat, warm light');
  const edited = editComposition('coat, warm light, short coat, keep pose', previous, pills, ids, sliders, values);
  assert.deepEqual(values, {});
  assert.equal(edited.base, 'coat, warm light, short coat, keep pose');
});

test('toggling pills and sliders preserves manual matches and punctuation', () => {
  const first = compose('blue scarf.', [1, 2], 1);
  assert.equal(first.rendered, 'blue scarf, soft light, large coat, keep pose');
  const base = promptBase(first.rendered, first);
  assert.equal(compose(base).rendered, 'blue scarf.');
  assert.equal(compose(base, [], 2).rendered, 'blue scarf, long coat, keep pose');
});

test('manual edits preserve ambiguous text and detach only a known suffix', () => {
  const first = compose('blue scarf.', [1, 2], 1);
  assert.equal(promptBase('red scarf, soft light, large coat, keep pose', first), 'red scarf');
  assert.equal(promptBase('blue scarf, my words', first), 'blue scarf, my words');
  assert.equal(promptBase('blue scarf', null), 'blue scarf');
});

test('an edit inside an automatic suffix survives catalog changes', () => {
  const original = compose('red coat', [2], 1);
  const edited = 'red coat, hard light, large coat, keep pose';
  const base = promptBase(edited, original);
  assert.equal(compose(base).rendered, edited);
});

test('editing a middle pill leaves the surrounding pills removable', () => {
  const definitions = [pills[1], pills[0], { id: 3, text: 'keep pose' }];
  const ids = new Set([2, 1, 3]);
  const saved = composePrompt('red coat', definitions, ids, [], {});
  let edited = { base: saved.base, rendered: saved.rendered };
  for (const scarf of ['g', 'green scarf']) {
    edited = editComposition(`red coat, soft light, ${scarf}, keep pose`, edited, definitions, ids, [], {});
  }
  assert.deepEqual([...ids], [2, 3]);
  assert.equal(edited.base, 'red coat, green scarf');
  ids.delete(2);
  assert.equal(composePrompt(edited.base, definitions, ids, [], {}).rendered, 'red coat, green scarf, keep pose');
  ids.delete(3);
  assert.equal(composePrompt(edited.base, definitions, ids, [], {}).rendered, 'red coat, green scarf');
});

test('ambiguous duplicate wording survives a middle edit', () => {
  const definitions = [pills[1], pills[0], { id: 3, text: 'keep pose' }];
  const ids = new Set([2, 1, 3]);
  const previous = composePrompt('red coat', definitions, ids, [], {});
  const edited = editComposition('soft light, red coat, soft light, green scarf, keep pose', previous, definitions, ids, [], {});
  assert.equal(edited.base, 'soft light, red coat, soft light, green scarf');
});

test('known add-ons can be removed after reload, while legacy text is preserved', () => {
  const saved = JSON.parse(JSON.stringify(compose('blue scarf.', [2], 1)));
  assert.equal(compose(promptBase(saved.rendered, saved)).rendered, 'blue scarf.');
  assert.equal(compose(promptBase(saved.rendered, null)).rendered, saved.rendered);

  const modifiersOnly = JSON.parse(JSON.stringify(compose('', [2])));
  assert.equal(compose(promptBase(modifiersOnly.rendered, modifiersOnly)).rendered, '');
});

test('clearing Final Prompt deactivates appended pills and sliders', () => {
  const ids = new Set([2]);
  const values = { size: 1 };
  const previous = compose('red coat', [2], 1);
  const next = editComposition('', previous, pills, ids, sliders, values);
  assert.equal(next, null);
  assert.equal(ids.size, 0);
  assert.deepEqual(values, {});
});

test('restoreComposition preserves removed or edited catalog phrases on toggle', () => {
  const historical = 'portrait of a woman, soft window light, 35mm film grain';
  const currentPills = [
    { id: 'p2', text: '35mm film grain' },
    { id: 'p3', text: 'kodak portra' },
  ];
  const ids = new Set(['p2']);
  const restored = restoreComposition('portrait of a woman', historical, currentPills, ids, [], {});
  assert.equal(restored.base, 'portrait of a woman, soft window light');
  ids.add('p3');
  const next = composePrompt(promptBase(restored.rendered, restored), currentPills, ids, [], {});
  assert.equal(next.rendered, 'portrait of a woman, soft window light, 35mm film grain, kodak portra');
});

test('hasNonNativePromptScript ignores quoted inscriptions, contractions, and punctuation', () => {
  assert.equal(hasNonNativePromptScript("Change the woman's jacket — don't alter lighting… 100× faster, 20°"), false);
  assert.equal(hasNonNativePromptScript('Replace the sign text with "Кав\'ярня"'), false);
  assert.equal(hasNonNativePromptScript('Write «Київ» on the banner'), false);
  assert.equal(hasNonNativePromptScript("Add caption 'Кав'ярня' on the door"), false);
  assert.equal(hasNonNativePromptScript('Paint „Привіт“ on the wall'), false);
});

test('hasNonNativePromptScript flags unquoted Cyrillic and respects allowCjk', () => {
  assert.equal(hasNonNativePromptScript('Заміни куртку на червону'), true);
  assert.equal(hasNonNativePromptScript('Change jacket колір to red'), true);
  assert.equal(hasNonNativePromptScript('Зміни напис на "Кав\'ярня"'), true);
  assert.equal(hasNonNativePromptScript('把外套改成红色', { allowCjk: true }), false);
  assert.equal(hasNonNativePromptScript('把外套改成红色', { allowCjk: false }), true);
});
