/**
 * NoFrame Studio — per-family parameter guardrails, LoRA compatibility checks,
 * and resolution/CFG/steps advisories.
 *
 * Extracted out of edit.js to respect modular boundaries and allow direct Node unit tests.
 */

const TURBO_LORA_RE = /(?:^|[\s._/-])(turbo|lightning|8step|step8)(?:$|[\s._/-])/i;

export function isTurboLoraName(loraName) {
  const s = String(loraName || '').trim();
  if (!s) return false;
  return TURBO_LORA_RE.test(s);
}

/**
 * Evaluate LoRA compatibility with the active model family.
 * Returns { blocked: boolean, reason: string, isTurbo: boolean }.
 */
export function evaluateLoraCompatibility(loraName, loraMeta, activeModelDef) {
  const val = String(loraName || '').trim();
  if (!val) return { blocked: false, reason: '', isTurbo: false };
  const meta = loraMeta && typeof loraMeta === 'object' ? loraMeta[val] || null : null;
  const activeFam = activeModelDef?.family || '';
  const activeLabel = activeModelDef?.family_name || activeModelDef?.label || 'this model';
  const isTurbo = isTurboLoraName(val);

  if (meta && meta.compatible === false) {
    return {
      blocked: true,
      reason: `Blocked: "${val}" (${meta.family_name || 'Unsupported'}) is not compatible with ${activeLabel}. Clear or replace the LoRA to generate.`,
      isTurbo,
    };
  }
  if (meta && meta.family && meta.family !== 'unknown' && activeFam && meta.family !== activeFam) {
    return {
      blocked: true,
      reason: `Blocked: "${val}" targets ${meta.family_name || meta.family}, while ${activeLabel} is active. Clear or replace the LoRA to generate.`,
      isTurbo,
    };
  }
  return { blocked: false, reason: '', isTurbo };
}

/**
 * Compute per-family non-blocking advisories for CFG, steps, resolution, Turbo LoRA,
 * and inactive Avoid (UC) sliders.
 * Returns array of { code: string, severity: 'warn'|'info', text: string, action?: { label: string, patch: object } }.
 */
export function evaluateGenerationAdvisories({
  family = 'qwen21',
  steps = 25,
  cfg = 1.0,
  width = 1024,
  height = 1024,
  lora = '',
  loraStrength = 0.7,
  denoise = 1.0,
  hasImage = false,
  hasActiveUcSliders = false,
} = {}) {
  const items = [];
  const fam = String(family || 'qwen21').toLowerCase();
  const st = Math.round(Number(steps) || 0);
  const cfgNum = Number(cfg) || 1.0;
  const w = Number(width) || 0;
  const h = Number(height) || 0;
  const mp = w > 0 && h > 0 ? (w * h) / 1_000_000 : 0;
  const turboLora = fam === 'qwen21' && isTurboLoraName(lora);

  if (fam === 'flux2_klein') {
    if (cfgNum > 1.05) {
      items.push({
        code: 'distilled_cfg',
        severity: 'warn',
        text: `CFG ${cfgNum.toFixed(1)} over-sharpens distilled FLUX.2 Klein 4B — recommended CFG 1.0.`,
        action: { label: 'Set CFG 1.0', patch: { cfg: 1.0 } },
      });
    }
    if (st > 6) {
      items.push({
        code: 'klein_steps',
        severity: 'warn',
        text: `${st} steps breaks the 4-step distilled FLUX.2 Klein trajectory (can cause 16×16 sky blocks) — recommended 4 steps.`,
        action: { label: 'Set 4 steps', patch: { steps: 4 } },
      });
    }
    if (mp > 1.35) {
      items.push({
        code: 'klein_res',
        severity: 'info',
        text: `Output is ${mp.toFixed(2)} MP — FLUX.2 Klein 4B is sharpest around ~1.0 MP (1024 preset).`,
      });
    }
  } else if (fam === 'z_image_turbo') {
    if (cfgNum > 1.05) {
      items.push({
        code: 'distilled_cfg',
        severity: 'warn',
        text: `CFG ${cfgNum.toFixed(1)} distorts distilled Z-Image-Turbo and slows generation — recommended CFG 1.0.`,
        action: { label: 'Set CFG 1.0', patch: { cfg: 1.0 } },
      });
    }
    if (st < 6 || st > 10) {
      items.push({
        code: 'zimage_steps',
        severity: 'warn',
        text: `Z-Image-Turbo is distilled for 8 steps (optimal 6–10); ${st} steps may degrade sharpness or waste time.`,
        action: { label: 'Set 8 steps', patch: { steps: 8 } },
      });
    }
    if (mp > 1.55) {
      items.push({
        code: 'zimage_res',
        severity: 'warn',
        text: `Output is ${mp.toFixed(2)} MP (>1.5 MP) — Z-Image-Turbo loses sharpness and runs ~2.5× slower above 1.5 MP.`,
      });
    }
  } else if (fam === 'qwen21') {
    if (turboLora) {
      if (Number(loraStrength) <= 0) {
        items.push({
          code: 'qwen_turbo_zero_strength',
          severity: 'warn',
          text: 'Turbo LoRA strength is 0 — official 8-step ManualSigmas is bypassed (using standard KSampler).',
          action: { label: 'Set strength 1.0', patch: { lora_strength: 1.0 } },
        });
      } else if (hasImage && Number(denoise) < 1.0 - 1e-6) {
        items.push({
          code: 'qwen_turbo_denoise',
          severity: 'warn',
          text: 'Turbo LoRA 8-step ManualSigmas only activates at denoise 1.0 — partial denoise falls back to KSampler/simple.',
          action: { label: 'Set denoise 1.0', patch: { denoise: 1.0 } },
        });
      } else if (st !== 8) {
        items.push({
          code: 'qwen_turbo_steps',
          severity: 'warn',
          text: `Turbo LoRA detected: official 8-step ManualSigmas schedule activates at 8 steps (currently ${st}).`,
          action: { label: 'Set 8 steps', patch: { steps: 8 } },
        });
      } else {
        items.push({
          code: 'qwen_turbo_active',
          severity: 'info',
          text: 'Turbo LoRA active: using official 8-step ManualSigmas schedule.',
        });
      }
    }
    if (!turboLora && hasImage && Number(denoise) < 0.95 - 1e-6) {
      items.push({
        code: 'qwen_edit_partial_denoise',
        severity: 'warn',
        text: `Denoise ${Number(denoise).toFixed(2)} on Qwen Edit can leave partial/blotchy edits — recommended denoise 1.0.`,
        action: { label: 'Set denoise 1.0', patch: { denoise: 1.0 } },
      });
    }
    if (mp > 1.55) {
      items.push({
        code: 'qwen_res',
        severity: 'warn',
        text: `Output is ${mp.toFixed(2)} MP (>1.5 MP) — higher risk of texture artifacts on Qwen 2.1 and ~2–3× slower on 8 GB VRAM.`,
      });
    }
  }

  if (hasActiveUcSliders && cfgNum <= 1.05) {
    items.push({
      code: 'uc_inactive_cfg1',
      severity: 'info',
      text: 'Avoid (UC) slider negatives are inactive at CFG 1.0 (raise CFG > 1.0 on Qwen 2.1 only if negative guidance is needed).',
    });
  }

  return items;
}
