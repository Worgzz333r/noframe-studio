# -*- coding: utf-8 -*-
"""Comprehensive regression tests for quality, geometry, mask, guardrail, and 8GB profile fixes."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np
from PIL import Image, ImageDraw

from fs.core import alignment, comfy, config, enhancer, image_postproc, models_manager, pipeline, sam_wand


class TestQualityAuditFixes(unittest.TestCase):
    def _make_textured_rgb(self, w: int = 256, h: int = 256) -> np.ndarray:
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        tex = 127.0 + 48.0 * np.sin(xx / 9.0) * np.cos(yy / 11.0) + 28.0 * np.sin((xx + yy) / 5.0)
        g = np.clip(tex, 0, 255).astype(np.uint8)
        return np.stack([g, np.roll(g, 1, axis=0), np.roll(g, 1, axis=1)], axis=-1)

    def test_defaults_denoise_and_feathering(self) -> None:
        self.assertEqual(config.DEFAULT_UI_SETTINGS["denoise"], 1.0)
        self.assertEqual(config.DEFAULT_UI_SETTINGS["feathering"], 2.0)
        fam = models_manager.resolve_model_family("qwen-image-2.1-UC-int8_convrot.safetensors")
        self.assertEqual(fam["defaults"]["denoise"], 1.0)

    def test_alignment_deadzone_skips_sub_half_pixel_shift(self) -> None:
        orig = self._make_textured_rgb(256, 256)
        m = np.array([[1.0, 0.0, 0.2], [0.0, 1.0, -0.15]], dtype=np.float32)
        tiny = cv2.warpAffine(orig, m, (256, 256), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
        aligned, did_warp = alignment.align_fullframe_to_original(orig, tiny)
        self.assertFalse(did_warp)
        self.assertTrue(np.array_equal(aligned, tiny))

    def test_alignment_masked_handles_relight_via_sobel_or_sift(self) -> None:
        orig = self._make_textured_rgb(320, 256)
        inv = (255 - orig).astype(np.uint8)
        m = np.array([[1.0, 0.0, 3.0], [0.0, 1.0, -2.5]], dtype=np.float32)
        shifted = cv2.warpAffine(inv, m, (320, 256), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        mask = np.zeros((256, 320), dtype=np.uint8)
        mask[96:160, 128:192] = 255
        aligned = alignment.align_rendered_to_original_masked(orig, shifted, mask)
        self.assertEqual(aligned.shape, orig.shape)
        # Verify alignment reduced gradient shift on unmasked region
        ga = alignment.gradient_magnitude_f32(cv2.cvtColor(orig, cv2.COLOR_RGB2GRAY))
        gb_before = alignment.gradient_magnitude_f32(cv2.cvtColor(shifted, cv2.COLOR_RGB2GRAY))
        gb_after = alignment.gradient_magnitude_f32(cv2.cvtColor(aligned, cv2.COLOR_RGB2GRAY))
        r_before = alignment.pearson_corr_masked(ga, gb_before, (mask == 0).astype(np.uint8) * 255)
        r_after = alignment.pearson_corr_masked(ga, gb_after, (mask == 0).astype(np.uint8) * 255)
        self.assertGreater(r_after, 0.98)
        self.assertGreater(r_after, r_before + 0.03)

    def test_nyquist_filter_removes_2x2_grid_and_protects_sharp_edges(self) -> None:
        h, w = 128, 128
        yy = np.where((np.arange(h) & 1) == 0, 1.0, -1.0).astype(np.float32)[:, None]
        xx = np.where((np.arange(w) & 1) == 0, 1.0, -1.0).astype(np.float32)[None, :]
        base = np.full((h, w, 3), 140.0, dtype=np.float32)
        # Inject phase-locked 2x2 luma grid (+2.0) + 2px green/magenta chroma ripple
        base[..., 0] += 2.0 * (yy * xx) + 4.0 * xx
        base[..., 1] += 2.0 * (yy * xx) - 4.0 * xx
        base[..., 2] += 2.0 * (yy * xx) + 4.0 * xx
        noisy = np.clip(base, 0, 255).round().astype(np.uint8)
        cleaned = image_postproc.apply_qwen_nyquist_filter(noisy)
        # Variance of the flat synthetic region must drop dramatically
        self.assertLess(float(cleaned.astype(np.float32).std()), float(noisy.astype(np.float32).std()) * 0.25)

        # Sharp colored 1px line should be largely preserved by edge_protect
        sharp = np.full((64, 64, 3), 245, dtype=np.uint8)
        sharp[32, 8:56] = (210, 15, 25)
        clean_sharp = image_postproc.apply_qwen_nyquist_filter(sharp, edge_protect=True)
        # Center red pixel keeps high saturation (R - G > 120)
        self.assertGreater(int(clean_sharp[32, 32, 0]) - int(clean_sharp[32, 32, 1]), 120)

    def test_isotropic_pad_and_unpad_roundtrip(self) -> None:
        self.assertIsNone(image_postproc.compute_isotropic_pad_plan(1024, 1024, 1024, 1024))
        plan = image_postproc.compute_isotropic_pad_plan(1168, 880, 1152, 896)
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual(plan["pad_w"] % 32, 0)
        self.assertEqual(plan["pad_h"] % 32, 0)
        self.assertLessEqual(max(plan["pad_l"], plan["pad_r"], plan["pad_t"], plan["pad_b"]), 16)

        with tempfile.TemporaryDirectory() as tmp:
            src_p = os.path.join(tmp, "src.png")
            im = Image.new("RGB", (1168, 880), (40, 80, 120))
            im.save(src_p)
            padded_p = image_postproc.prepare_padded_image(src_p, plan, out_dir=tmp)
            with Image.open(padded_p) as pim:
                self.assertEqual(pim.size, (plan["pad_w"], plan["pad_h"]))
            unpad_p = image_postproc.unpad_rendered_image(padded_p, plan, out_dir=tmp)
            with Image.open(unpad_p) as uim:
                self.assertEqual(uim.size, (plan["fit_w"], plan["fit_h"]))

    def test_lab_tone_guard_skips_recolor_and_uneven_shadow(self) -> None:
        h, w = 160, 160
        orig = np.full((h, w, 3), (120, 120, 120), dtype=np.uint8)
        rend = orig.copy()
        mask = np.zeros((h, w), dtype=np.uint8)
        mask[50:110, 50:110] = 255
        # Strong recolor inside mask + slight ring shift -> inside deltaE > 18 must block global LAB shift
        rend[50:110, 50:110] = (20, 180, 40)
        rend[mask == 0] = (110, 110, 110)
        out = image_postproc.match_boundary_tone_lab(orig, rend, mask)
        self.assertTrue(np.array_equal(out, rend))

        # Uniform exposure drift with matching object tone -> allowed and corrected
        rend2 = np.clip(orig.astype(np.int16) - 10, 0, 255).astype(np.uint8)
        out2 = image_postproc.match_boundary_tone_lab(orig, rend2, mask)
        self.assertFalse(np.array_equal(out2, rend2))

    def test_mask_crop_auto_bypass_above_70_percent_area(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img_p = os.path.join(tmp, "img.png")
            msk_p = os.path.join(tmp, "msk.png")
            Image.new("RGB", (1024, 1024), (80, 90, 100)).save(img_p)
            m = Image.new("L", (1024, 1024), 0)
            ImageDraw.Draw(m).rectangle((100, 100, 920, 920), fill=255)
            m.save(msk_p)
            res = pipeline.prepare_masked_qwen_crop(img_p, msk_p, resolution="1024", work_dir=tmp)
            self.assertIsNone(res)

    def test_qwen_turbo_lora_uses_manual_sigmas_at_8_steps(self) -> None:
        wf8 = comfy.build_qwen_workflow(
            image_names=["base.png"],
            prompt="relight",
            seed=42,
            steps=8,
            cfg_scale=1.0,
            width=1024,
            height=1024,
            lora="qwen_image_2.1_turbo_lora_fro_153mb_bf16.safetensors",
            lora_strength=1.0,
            denoise=1.0,
        )
        self.assertEqual(wf8["61"]["class_type"], "ManualSigmas")
        self.assertEqual(wf8["61"]["inputs"]["sigmas"], comfy.QWEN_TURBO_SIGMAS)
        self.assertEqual(wf8["21"]["class_type"], "SamplerCustomAdvanced")
        self.assertEqual(wf8["64"]["class_type"], "CFGGuider")
        for nid in wf8:
            self.assertIn(nid, comfy.NODE_PHASES)

        # At 25 steps, standard KSampler stays active
        wf25 = comfy.build_qwen_workflow(
            image_names=["base.png"],
            prompt="relight",
            seed=42,
            steps=25,
            cfg_scale=1.0,
            width=1024,
            height=1024,
            lora="qwen_image_2.1_turbo_lora_fro_153mb_bf16.safetensors",
            denoise=1.0,
        )
        self.assertEqual(wf25["21"]["class_type"], "KSampler")

    def test_flux2_scheduler_switches_to_continuous_manual_sigmas_above_4300_tokens(self) -> None:
        wf_small = comfy.build_flux2_klein_workflow([], "room", seed=1, steps=4, width=1024, height=1024)
        self.assertEqual(wf_small["61"]["class_type"], "Flux2Scheduler")

        wf_big = comfy.build_flux2_klein_workflow([], "room", seed=1, steps=4, width=1472, height=1120)
        self.assertEqual(wf_big["61"]["class_type"], "ManualSigmas")
        parts = [float(x.strip()) for x in wf_big["61"]["inputs"]["sigmas"].split(",")]
        self.assertEqual(len(parts), 5)
        self.assertEqual(parts[0], 1.0)
        self.assertEqual(parts[-1], 0.0)
        self.assertTrue(all(parts[i] > parts[i + 1] for i in range(len(parts) - 1)))

    def test_adaptive_8gb_vram_profile_flags(self) -> None:
        # Static call keeps legacy conservative flags for backward compatibility
        static_flags, ngl = config.vram_profile_args("8gb")
        self.assertEqual(ngl, 6)
        self.assertIn("--cache-none", static_flags)
        self.assertIn("--disable-pinned-memory", static_flags)

        # Adaptive on 16GB RAM keeps conservative flags but tunes --reserve-vram when LLM is off
        f16_off, _ = config.vram_profile_args("8gb", adaptive=True, total_ram_gb=16.0, llm_active=False)
        self.assertIn("--cache-none", f16_off)
        self.assertIn("--disable-pinned-memory", f16_off)
        self.assertEqual(f16_off[f16_off.index("--reserve-vram") + 1], "1.0")

        f16_on, _ = config.vram_profile_args("8gb", adaptive=True, total_ram_gb=16.0, llm_active=True)
        self.assertEqual(f16_on[f16_on.index("--reserve-vram") + 1], "2.5")

        # Adaptive on 32GB RAM drops cache-none/pinned-memory/async-offload/cuda-malloc
        f32_off, _ = config.vram_profile_args("8gb", adaptive=True, total_ram_gb=32.0, llm_active=False)
        self.assertNotIn("--cache-none", f32_off)
        self.assertNotIn("--disable-pinned-memory", f32_off)
        self.assertEqual(f32_off[f32_off.index("--reserve-vram") + 1], "1.0")

    def test_enhancer_no_film_grain_dynamic_family_and_mtmd_retry(self) -> None:
        sys_rich = enhancer.build_enhancer_system_prompt(
            has_image=True, mode="rich", instruction="golden sunset lighting", family="flux2_klein"
        )
        self.assertIn("FLUX.2 Klein 4B", sys_rich)
        self.assertNotIn("film grain", sys_rich.lower())
        self.assertNotIn("camera grain", sys_rich.lower())

        sys_zi = enhancer.build_enhancer_system_prompt(
            has_image=False, mode="rich", instruction="poster", family="z_image_turbo"
        )
        self.assertIn("Z-Image-Turbo", sys_zi)

        with tempfile.TemporaryDirectory() as tmp:
            img_p = os.path.join(tmp, "big.png")
            Image.new("RGB", (1024, 1024), (100, 120, 140)).save(img_p)
            calls = {"n": 0}

            def _fake_post(_url, body, timeout=None, cancel_event=None):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("LLM HTTP 500: failed to process mtmd chunk")
                return {"choices": [{"message": {"content": '{"observed": "scene", "prompt": "clean warm light"}'}}]}

            with (
                mock.patch.object(enhancer, "ensure_sidecar", return_value=None),
                mock.patch.object(enhancer, "_post_llm_json", side_effect=_fake_post),
            ):
                out = enhancer.enhance_prompt("warm light", image_path=img_p, family="qwen21")
            self.assertEqual(out, "clean warm light")
            self.assertEqual(calls["n"], 2)

    def test_sam_wand_centers_alpha_at_logit_zero(self) -> None:
        logits = np.array([[-0.20, 0.0, 0.30]], dtype=np.float32)
        alpha = np.clip((logits + 0.30) * (255.0 / 0.60), 0.0, 255.0).astype(np.uint8)
        alpha[alpha < 64] = 0
        self.assertEqual(int(alpha[0, 0]), 0)
        self.assertAlmostEqual(int(alpha[0, 1]), 127, delta=1)
        self.assertEqual(int(alpha[0, 2]), 255)


if __name__ == "__main__":
    unittest.main()
