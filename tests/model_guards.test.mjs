import test from 'node:test';
import assert from 'node:assert/strict';

import {
  isTurboLoraName,
  evaluateLoraCompatibility,
  evaluateGenerationAdvisories,
} from '../frontend/js/model_guards.js';

test('isTurboLoraName detects turbo/lightning/step LoRAs cleanly', () => {
  assert.equal(isTurboLoraName('qwen_image_2.1_turbo_lora_fro_153mb_bf16.safetensors'), true);
  assert.equal(isTurboLoraName('my-lightning-8step.safetensors'), true);
  assert.equal(isTurboLoraName('sd_4step_lcm_lora.safetensors'), false);
  assert.equal(isTurboLoraName('style_watercolor_v2.safetensors'), false);
  assert.equal(isTurboLoraName(''), false);
});

test('evaluateLoraCompatibility blocks incompatible and mismatched LoRAs', () => {
  const qwenDef = { id: 'qwen.safetensors', family: 'qwen21', family_name: 'Qwen Image 2.1' };
  const meta = {
    'sdxl_style.safetensors': { family: 'unsupported', family_name: 'Unsupported (SDXL)', compatible: false },
    'klein_sprite.safetensors': { family: 'flux2_klein', family_name: 'FLUX.2 Klein 4B', compatible: true },
    'qwen_turbo.safetensors': { family: 'qwen21', family_name: 'Qwen Image 2.1', compatible: true },
  };
  assert.equal(evaluateLoraCompatibility('sdxl_style.safetensors', meta, qwenDef).blocked, true);
  assert.equal(evaluateLoraCompatibility('klein_sprite.safetensors', meta, qwenDef).blocked, true);
  const ok = evaluateLoraCompatibility('qwen_turbo.safetensors', meta, qwenDef);
  assert.equal(ok.blocked, false);
  assert.equal(ok.isTurbo, true);
});

test('evaluateGenerationAdvisories flags distilled CFG/steps, high-MP, Turbo LoRA, and UC off', () => {
  const kleinWarns = evaluateGenerationAdvisories({
    family: 'flux2_klein',
    steps: 20,
    cfg: 2.0,
    width: 1472,
    height: 1120,
  });
  const kleinCodes = kleinWarns.map((x) => x.code);
  assert.ok(kleinCodes.includes('distilled_cfg'));
  assert.ok(kleinCodes.includes('klein_steps'));
  assert.ok(kleinCodes.includes('klein_res'));

  const ziWarns = evaluateGenerationAdvisories({
    family: 'z_image_turbo',
    steps: 20,
    cfg: 1.5,
    width: 1536,
    height: 1536,
  });
  const ziCodes = ziWarns.map((x) => x.code);
  assert.ok(ziCodes.includes('distilled_cfg'));
  assert.ok(ziCodes.includes('zimage_steps'));
  assert.ok(ziCodes.includes('zimage_res'));

  const qwenWarns = evaluateGenerationAdvisories({
    family: 'qwen21',
    steps: 25,
    cfg: 1.0,
    width: 1792,
    height: 1344,
    lora: 'qwen_image_2.1_turbo_lora_fro_153mb_bf16.safetensors',
    hasActiveUcSliders: true,
  });
  const qwenCodes = qwenWarns.map((x) => x.code);
  assert.ok(qwenCodes.includes('qwen_turbo_steps'));
  assert.ok(qwenCodes.includes('qwen_res'));
  assert.ok(qwenCodes.includes('uc_inactive_cfg1'));

  const zeroStrengthWarns = evaluateGenerationAdvisories({
    family: 'qwen21',
    steps: 8,
    cfg: 1.0,
    width: 1024,
    height: 1024,
    lora: 'qwen_image_2.1_turbo_lora_fro_153mb_bf16.safetensors',
    loraStrength: 0,
  });
  assert.ok(zeroStrengthWarns.map((x) => x.code).includes('qwen_turbo_zero_strength'));

  const partialDenoiseWarns = evaluateGenerationAdvisories({
    family: 'qwen21',
    steps: 8,
    cfg: 1.0,
    width: 1024,
    height: 1024,
    lora: 'qwen_image_2.1_turbo_lora_fro_153mb_bf16.safetensors',
    loraStrength: 1.0,
    denoise: 0.85,
    hasImage: true,
  });
  assert.ok(partialDenoiseWarns.map((x) => x.code).includes('qwen_turbo_denoise'));

  const qwenEditPartial = evaluateGenerationAdvisories({
    family: 'qwen21',
    steps: 25,
    cfg: 1.0,
    width: 1024,
    height: 1024,
    lora: '',
    denoise: 0.85,
    hasImage: true,
  });
  const qep = qwenEditPartial.find((x) => x.code === 'qwen_edit_partial_denoise');
  assert.ok(qep);
  assert.equal(qep.action?.patch?.denoise, 1.0);

  const qwenT2iPartial = evaluateGenerationAdvisories({
    family: 'qwen21',
    steps: 25,
    cfg: 1.0,
    width: 1024,
    height: 1024,
    lora: '',
    denoise: 0.85,
    hasImage: false,
  });
  assert.ok(!qwenT2iPartial.map((x) => x.code).includes('qwen_edit_partial_denoise'));
});
