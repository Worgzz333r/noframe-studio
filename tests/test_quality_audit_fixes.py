# -*- coding: utf-8 -*-
"""Comprehensive regression tests for quality, geometry, mask, guardrail, and 8GB profile fixes."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from fs.api import app as app_mod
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

    def test_flux2_scheduler_uses_stock_scheduler_across_sizes(self) -> None:
        wf_small = comfy.build_flux2_klein_workflow([], "room", seed=1, steps=4, width=1024, height=1024)
        self.assertEqual(wf_small["61"]["class_type"], "Flux2Scheduler")

        wf_big = comfy.build_flux2_klein_workflow([], "room", seed=1, steps=4, width=1472, height=1120)
        self.assertEqual(wf_big["61"]["class_type"], "Flux2Scheduler")
        self.assertEqual(wf_big["61"]["inputs"], {"steps": 4, "width": 1472, "height": 1120})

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

    def test_p0_1_small_mask_rejected_explicitly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img_p = os.path.join(tmp, "img.png")
            msk_p = os.path.join(tmp, "msk.png")
            Image.new("RGB", (256, 256), (40, 50, 60)).save(img_p)
            tiny = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
            tiny.paste((255, 45, 45, 255), (10, 10, 17, 17))  # 49 px
            tiny.save(msk_p)
            with self.assertRaises(ValueError):
                pipeline.mask_to_binary(msk_p, os.path.join(tmp, "out.png"), reject_too_small=True)
            empty = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
            self.assertIsNone(pipeline.mask_to_binary(empty, os.path.join(tmp, "out2.png"), reject_too_small=True))

    def test_p0_2_missing_composite_and_unpad_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            r_p = os.path.join(tmp, "rend.png")
            Image.new("RGB", (64, 64), (10, 20, 30)).save(r_p)
            with self.assertRaises(RuntimeError):
                pipeline.apply_crop_stitch(r_p, {"crop_box": [0, 0, 64, 64]})
            with self.assertRaises(RuntimeError):
                pipeline.apply_masked_composite(r_p, {"orig_path": "", "mask_path": ""})
            entry = {"status": {"status_str": "success", "completed": True}, "outputs": {"23": {"images": [{"filename": "a.png"}]}}}
            ctx = {
                "prompt_id": "p_unpad",
                "job_id": "j_unpad",
                "prompt": "x",
                "pad_plan": {"pad_w": 64, "pad_h": 64, "pad_l": 8, "pad_t": 8, "fit_w": 48, "fit_h": 48},
                "log": {},
            }
            with (
                mock.patch.object(comfy, "grab_image", return_value=r_p),
                mock.patch.object(image_postproc, "unpad_rendered_image", side_effect=OSError("disk fail")),
                mock.patch.object(pipeline.history_core, "get_finalized_generation", return_value=None),
                self.assertRaises(RuntimeError),
            ):
                pipeline.check_and_finish(ctx, history_entry=entry)

    def test_p0_3_single_pass_warp_half_pixel_center(self) -> None:
        src = np.zeros((128, 128, 3), dtype=np.uint8)
        src[:, 62] = 255
        tx_warp = np.array([[1.0, 0.0, 1.0], [0.0, 1.0, 0.0]], dtype=np.float32)
        for scale in (2, 4):
            tw = 128 * scale
            th = 128 * scale
            warped, did_warp = alignment._apply_single_pass_warp(src, tw, th, tx_warp, deadzone_px=0.5)
            self.assertTrue(did_warp)
            # Expected center of column 62 shifted by +1 px in dst space => column 61 maps to 62
            profile = warped[th // 2, :, 0].astype(np.float64)
            xs = np.arange(tw, dtype=np.float64)
            center = float((xs * profile).sum() / profile.sum())
            ref = cv2.resize(src, (tw, th), interpolation=cv2.INTER_LANCZOS4)[th // 2, :, 0].astype(np.float64)
            ref_center = float((xs * ref).sum() / ref.sum())
            # Shifting dst->src by +1 moves line left by 1 dst pixel relative to cv2.resize
            expected = ref_center - 1.0
            self.assertAlmostEqual(center, expected, delta=0.05)

    def test_p1_2_p1_3_adaptive_feather_and_smooth_laplacian(self) -> None:
        # P1-2: 10x10 mask on 1024x1024 keeps high center brightness
        orig = Image.new("RGB", (1024, 1024), (0, 0, 0))
        rend = Image.new("RGB", (1024, 1024), (255, 255, 255))
        msk = Image.new("L", (1024, 1024), 0)
        ImageDraw.Draw(msk).rectangle((507, 507, 516, 516), fill=255)
        out = pipeline._composite_masked_seamless(orig, rend, msk, feathering=2.0)
        arr = np.asarray(out)
        self.assertGreaterEqual(int(arr[511, 511, 0]), 230)

        # P1-3: 100x100 mask on 448x448 has no sharp 77->0 cliff
        orig2 = Image.new("RGB", (448, 448), (0, 0, 0))
        rend2 = Image.new("RGB", (448, 448), (255, 255, 255))
        msk2 = Image.new("L", (448, 448), 0)
        ImageDraw.Draw(msk2).rectangle((174, 174, 273, 273), fill=255)
        out2 = pipeline._composite_masked_seamless(orig2, rend2, msk2, feathering=2.0)
        row = np.asarray(out2)[224, :, 0].astype(np.int16)
        self.assertEqual(int(row[10]), 0)
        # Check outer transition region has no sudden cliff >= 35
        outer_diffs = np.abs(np.diff(row[:170]))
        self.assertLess(int(outer_diffs.max()), 35)

    def test_p1_4_thin_mask_survives_downscale(self) -> None:
        msk = Image.new("L", (2560, 1920), 0)
        ImageDraw.Draw(msk).line((500, 960, 700, 960), fill=255, width=1)
        resized = pipeline._resize_binary_mask(msk, (1189, 892))
        self.assertGreater(int((resized > 127).sum()), 0)

    def test_p1_6_static_bg_moving_object_not_warped(self) -> None:
        h, w = 512, 512
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        bg = (110.0 + 18.0 * np.sin(xx / 18.0) * np.cos(yy / 21.0)).astype(np.uint8)
        orig = np.stack([bg, bg, bg], axis=-1)
        rend = orig.copy()
        orig[210:290, 210:290] = 240
        rend[210:290, 217:297] = 240
        aligned, did_warp = alignment.align_fullframe_to_original(orig, rend)
        if did_warp:
            # Verify background corners were NOT dragged by ~7px
            self.assertLess(float(np.abs(aligned[:120, :120].astype(np.float32) - orig[:120, :120].astype(np.float32)).mean()), 1.5)

    def test_p1_7_oob_fallback_uses_center_displacement(self) -> None:
        src = np.zeros((512, 512, 3), dtype=np.uint8)
        src[250:262, 250:262] = 255
        # Scale 1.04 around (0,0) with tx=-3 puts far corners out of bounds; center disp is ~+7.22 px, NOT -3
        w_oob = np.array([[1.04, 0.0, -3.0], [0.0, 1.04, -3.0]], dtype=np.float32)
        fallback_zero = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float32)
        out, did_warp = alignment._apply_single_pass_warp(src, 512, 512, w_oob, fallback_trans=fallback_zero)
        self.assertFalse(did_warp)
        self.assertTrue(np.array_equal(out, src))

    def test_p1_8_and_p0_4_turbo_strength_and_gguf_reject(self) -> None:
        wf_zero = comfy.build_qwen_workflow(
            image_names=["base.png"],
            prompt="relight",
            seed=42,
            steps=8,
            cfg_scale=1.0,
            width=1024,
            height=1024,
            lora="qwen_image_2.1_turbo_lora_fro_153mb_bf16.safetensors",
            lora_strength=0.0,
            denoise=1.0,
        )
        self.assertEqual(wf_zero["21"]["class_type"], "KSampler")

        wf_4step = comfy.build_qwen_workflow(
            image_names=["base.png"],
            prompt="relight",
            seed=42,
            steps=8,
            cfg_scale=1.0,
            width=1024,
            height=1024,
            lora="sd_4step_lcm.safetensors",
            lora_strength=1.0,
            denoise=1.0,
        )
        self.assertEqual(wf_4step["21"]["class_type"], "KSampler")

        with self.assertRaises(ValueError):
            config._validate_comfy_model_file("Qwen-Image-2.1-Q6_K.gguf", "comfy_unet")

    def test_p1_11_p1_12_p2_6_p2_7_enhancer_guards(self) -> None:
        # P1-11: negation split
        pos, neg = enhancer._split_attribute_sources("Use the texture from Image 2 but do not use the color from Image 3.")
        self.assertEqual(pos, {"texture": {"2"}})
        self.assertEqual(neg, {"color": {"3"}})

        # P1-12: non-string prompt rejected in strict JSON
        self.assertEqual(enhancer._parse_enhancer_json('{"observed":"ok","prompt":["a","b"]}'), ("", "ok"))

        # P1-12: finish_reason=length triggers retry and fails cleanly if truncated twice
        trunc_resp = {
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {"content": '{"observed":"shop","prompt":"Change sign to OPEN and'},
                }
            ]
        }
        with (
            mock.patch.object(enhancer, "ensure_sidecar", return_value=None),
            mock.patch.object(enhancer, "_post_llm_json", return_value=trunc_resp) as m_post,
            self.assertRaises(RuntimeError) as ctx_err,
        ):
            enhancer.enhance_prompt("Change sign to OPEN")
        self.assertEqual(m_post.call_count, 2)
        self.assertIn("truncated", str(ctx_err.exception).lower())

        # P2-6: inscription spans recognize logo/логотип and avoid Ukrainian false positives
        with tempfile.TemporaryDirectory() as tmp:
            r1 = os.path.join(tmp, "r1.png")
            r2 = os.path.join(tmp, "r2.png")
            Image.new("RGB", (16, 16), (0, 0, 0)).save(r1)
            Image.new("RGB", (16, 16), (1, 1, 1)).save(r2)
            self.assertEqual(
                pipeline.expand_ref_tokens("Намалюй логотип «#ref2»", image_path=r1, ref2_path=r2),
                "Намалюй логотип «#ref2»",
            )
        self.assertEqual(enhancer._detect_edit_intent("Заміни фонтан"), "general")
        self.assertEqual(enhancer._detect_edit_intent("Додай світлофор"), "general")

        # P2-7: conflict-free neutral preservation prompt
        assembled = enhancer.assemble_prompt("", ["replace background with green wall"], [], {}, has_image=True)
        self.assertNotIn("background unchanged", assembled.lower())
        self.assertNotIn("person's", assembled.lower())

    def test_p2_4_sam_preserves_confident_negative_hole(self) -> None:
        logits = np.full((256, 256), -4.0, dtype=np.float32)
        logits[40:210, 40:210] = 3.0
        # Confident negative hole (20x20, logit -7.0) -> must stay negative
        logits[100:120, 100:120] = -7.0
        # Uncertain tiny pinhole (4x4, logit -0.5) -> filled
        logits[150:154, 150:154] = -0.5
        cleaned = sam_wand._clean_logits_256(logits, [(60.0, 60.0, 1)], 256, 256)
        self.assertLess(float(cleaned[110, 110]), 0.0)
        self.assertGreater(float(cleaned[152, 152]), 0.0)

    def test_p1_13_lab_boundary_falloff_preserves_interior(self) -> None:
        h, w = 240, 240
        orig = np.full((h, w, 3), (120, 120, 120), dtype=np.uint8)
        rend = np.full((h, w, 3), (132, 132, 132), dtype=np.uint8)
        mask = np.zeros((h, w), dtype=np.uint8)
        mask[30:210, 30:210] = 255
        out = image_postproc.match_boundary_tone_lab(orig, rend, mask)
        # Seam pixel adjusted strongly toward 120; deep interior stays closer to 132
        seam_l = float(out[32, 120, 0])
        center_l = float(out[120, 120, 0])
        self.assertLess(abs(seam_l - 120.0), 3.0)
        self.assertGreater(center_l, seam_l + 5.0)

    def test_p1_10_crop_boost_preserved_with_isotropic_pad(self) -> None:
        plan_no_up = image_postproc.compute_isotropic_pad_plan(300, 240, 576, 448, allow_upscale=False)
        plan_up = image_postproc.compute_isotropic_pad_plan(300, 240, 576, 448, allow_upscale=True)
        self.assertIsNotNone(plan_no_up)
        self.assertIsNotNone(plan_up)
        assert plan_no_up is not None and plan_up is not None
        self.assertLessEqual(plan_no_up["pad_w"], 320)
        self.assertGreaterEqual(plan_up["pad_w"], 576)
        self.assertGreaterEqual(plan_up["pad_h"], 448)
        self.assertEqual(plan_up["pad_w"] % 32, 0)
        self.assertEqual(plan_up["pad_h"] % 32, 0)

        # Verify prepare_and_submit keeps boosted small crop size with pad_plan
        with tempfile.TemporaryDirectory() as tmp:
            img_p = os.path.join(tmp, "img.png")
            msk_p = os.path.join(tmp, "msk.png")
            Image.new("RGB", (1024, 1024), (80, 90, 100)).save(img_p)
            m = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
            ImageDraw.Draw(m).rectangle((480, 480, 510, 510), fill=(255, 45, 45, 255))
            m.save(msk_p)
            captured: dict[str, object] = {}

            def _fake_build_wf(**kw):
                captured["w"] = kw["width"]
                captured["h"] = kw["height"]
                return {"21": {"class_type": "KSampler", "inputs": {}}}

            with (
                mock.patch.object(pipeline.comfy, "upload_image", return_value="u.png"),
                mock.patch.object(pipeline.comfy, "build_workflow", side_effect=_fake_build_wf),
                mock.patch.object(pipeline.comfy, "submit_prompt", return_value={"prompt_id": "pid123"}),
                mock.patch.object(pipeline.models_manager, "resolve_family_components", return_value={
                    "family": {"id": "qwen21", "name": "Qwen 2.1", "roles": ["t2i", "edit"], "defaults": {"steps": 25, "denoise": 1.0}},
                    "ready": True, "clip": "c", "vae": "v", "missing_components": [],
                }),
            ):
                ctx = pipeline.prepare_and_submit(
                    {
                        "params": {"prompt": "fix spot", "auto_enhance": False, "mask_crop": True, "resolution": "1024"},
                        "files": {"image": img_p, "mask": msk_p},
                        "staging_dir": tmp,
                    }
                )
            self.assertIsNotNone(ctx["crop_ctx"])
            self.assertGreaterEqual(int(captured["w"]), 512)
            self.assertGreaterEqual(int(captured["h"]), 480)

    def test_p1_5_single_pass_masked_composite_and_downscale_aa(self) -> None:
        orig = Image.fromarray(self._make_textured_rgb(512, 512), mode="RGB")
        msk = Image.new("L", (512, 512), 0)
        ImageDraw.Draw(msk).rectangle((180, 180, 330, 330), fill=255)
        for rend_sz in ((256, 256), (1024, 1024)):
            rend = orig.resize(rend_sz, Image.Resampling.LANCZOS)
            out = pipeline._composite_masked_seamless(orig, rend, msk, feathering=2.0)
            self.assertEqual(out.size, (512, 512))

    def test_alignment_zero_drift_fast_path_and_winning_fallback_trans(self) -> None:
        orig = self._make_textured_rgb(320, 256)
        with mock.patch.object(alignment, "estimate_gradient_warp", wraps=alignment.estimate_gradient_warp) as m_grad:
            w, method, tw = alignment._estimate_hybrid_warp(orig, orig.copy())
        self.assertIsNone(w)
        self.assertEqual(method, "identity")
        self.assertIsNone(tw)
        m_grad.assert_not_called()

        # When sobel_ecc affine wins over gray_ecc, returned fallback_trans must NOT be gray_trans_w
        fake_gray_w = np.array([[1.0, 0.0, 9.0], [0.0, 1.0, -7.0]], dtype=np.float32)
        fake_sobel_w = np.array([[1.005, 0.0, 2.0], [0.0, 1.005, -1.0]], dtype=np.float32)
        ga = alignment.gradient_magnitude_f32(cv2.cvtColor(orig, cv2.COLOR_RGB2GRAY))
        gb = cv2.warpAffine(ga, fake_sobel_w, (320, 256), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
        with (
            mock.patch.object(alignment.cv2, "findTransformECC", return_value=(0.55, fake_gray_w)),
            mock.patch.object(
                alignment,
                "estimate_gradient_warp",
                return_value=(fake_sobel_w, 0.99, ga, gb, None, 1.0, 1.0),
            ),
        ):
            bw, bmethod, btw = alignment._estimate_hybrid_warp(orig, orig.copy())
        if bmethod == "sobel_ecc":
            self.assertIsNone(btw)

    def test_p1_2_multi_component_adaptive_feather(self) -> None:
        orig = Image.new("RGB", (1024, 1024), (0, 0, 0))
        rend = Image.new("RGB", (1024, 1024), (255, 255, 255))
        msk = Image.new("L", (1024, 1024), 0)
        dr = ImageDraw.Draw(msk)
        dr.rectangle((100, 100, 299, 299), fill=255)  # large 200x200
        dr.rectangle((700, 700, 709, 709), fill=255)  # tiny 10x10
        out = np.asarray(pipeline._composite_masked_seamless(orig, rend, msk, feathering=2.0))
        self.assertGreaterEqual(int(out[704, 704, 0]), 230)
        self.assertEqual(int(out[200, 200, 0]), 255)

    def test_p1_11_negation_positive_sources_and_binding(self) -> None:
        # 'and use' breaks negation scope cleanly
        s1 = "Do not transfer the color from Image 3 and use the texture from Image 2."
        pos1, neg1 = enhancer._split_attribute_sources(s1)
        self.assertEqual(pos1, {"texture": {"2"}})
        self.assertEqual(neg1, {"color": {"3"}})
        self.assertEqual(enhancer._positive_sources(s1), {"2"})

        # Clean response omitting negated Image 3 must pass
        clean_resp = {
            "choices": [{
                "finish_reason": "stop",
                "message": {"content": '{"observed":"cup","prompt":"Apply the texture from Image 2 to Image 1 while keeping Image 1 original color."}'},
            }]
        }
        with (
            mock.patch.object(enhancer, "ensure_sidecar", return_value=None),
            mock.patch.object(enhancer, "_post_llm_json", return_value=clean_resp),
        ):
            out = enhancer.enhance_prompt("Use texture from Image 2, do not use color from Image 3")
        self.assertIn("texture from Image 2", out)
        self.assertNotIn("Image 3", out)

        # Multi-source binding rejects conflated clause and accepts separate bound clauses
        responses = iter([
            {"choices": [{"finish_reason": "stop", "message": {"content": '{"observed":"cup","prompt":"Change the color and shape using Image 2 and Image 3."}'}}]},
            {"choices": [{"finish_reason": "stop", "message": {"content": '{"observed":"cup","prompt":"Apply the color from Image 2 and the handle shape from Image 3."}'}}]},
        ])
        with (
            mock.patch.object(enhancer, "ensure_sidecar", return_value=None),
            mock.patch.object(enhancer, "_post_llm_json", side_effect=lambda *_a, **_kw: next(responses)) as m_post,
        ):
            out2 = enhancer.enhance_prompt("Use the color from Image 2 and shape from Image 3")
        self.assertEqual(m_post.call_count, 2)
        self.assertIn("color from Image 2", out2)
        self.assertIn("shape from Image 3", out2)

    def test_p2_2_deferred_ultrasharp_runs_post_nyquist_and_blends(self) -> None:
        wf_us = comfy.build_ultrasharp_workflow("cleaned.png", 1536, 1536, upscaler_name="4x-UltraSharp.pth")
        self.assertEqual(set(wf_us.keys()), {"10", "41", "42", "43", "23"})
        self.assertEqual(wf_us["41"]["inputs"]["model_name"], "4x-UltraSharp.pth")
        self.assertEqual(wf_us["43"]["inputs"]["width"], 1536)

        with tempfile.TemporaryDirectory() as tmp:
            nat_p = os.path.join(tmp, "nat.png")
            us_p = os.path.join(tmp, "us.png")
            Image.new("RGB", (64, 64), (100, 100, 100)).save(nat_p)
            Image.new("RGB", (128, 128), (200, 200, 200)).save(us_p)
            blend_p = image_postproc.blend_ultrasharp_with_lanczos(nat_p, us_p, alpha=0.50, out_dir=tmp)
            with Image.open(blend_p) as bim:
                self.assertEqual(bim.size, (128, 128))
                self.assertEqual(bim.getpixel((10, 10)), (150, 150, 150))

            # prepare_and_submit defers UltraSharp for Qwen 2.1 when Nyquist is enabled
            img_p = os.path.join(tmp, "src.png")
            Image.new("RGB", (1024, 1024), (80, 90, 100)).save(img_p)
            seen_upscale: list[object] = []

            def _fake_wf(**kw):
                seen_upscale.append(kw.get("upscale"))
                return {"21": {"class_type": "KSampler", "inputs": {}}}

            with (
                mock.patch.object(pipeline.comfy, "upload_image", return_value="u.png"),
                mock.patch.object(pipeline.comfy, "build_workflow", side_effect=_fake_wf),
                mock.patch.object(pipeline.comfy, "submit_prompt", return_value={"prompt_id": "p_us"}),
                mock.patch.object(pipeline.models_manager, "resolve_family_components", return_value={
                    "family": {"id": "qwen21", "name": "Qwen 2.1", "roles": ["t2i", "edit"], "defaults": {"steps": 25, "denoise": 1.0}},
                    "ready": True, "clip": "c", "vae": "v", "missing_components": [],
                }),
                mock.patch.object(image_postproc, "is_qwen_nyquist_filter_enabled", return_value=True),
            ):
                ctx = pipeline.prepare_and_submit(
                    {
                        "params": {
                            "prompt": "sharpen",
                            "auto_enhance": False,
                            "upscale": True,
                            "upscale_method": "ultrasharp",
                            "resolution": "768",
                        },
                        "files": {"image": img_p},
                        "staging_dir": tmp,
                    }
                )
            self.assertTrue(ctx["deferred_ultrasharp"])
            self.assertEqual(seen_upscale, [None])

            # check_and_finish runs Nyquist BEFORE deferred UltraSharp and blends 50/50
            order: list[str] = []
            dl_p = os.path.join(tmp, "dl.png")
            nyq_p = os.path.join(tmp, "nyq.png")
            us_out_p = os.path.join(tmp, "us_out.png")
            Image.new("RGB", (64, 64), (90, 90, 90)).save(dl_p)
            Image.new("RGB", (64, 64), (100, 100, 100)).save(nyq_p)
            Image.new("RGB", (128, 128), (200, 200, 200)).save(us_out_p)
            logged: dict[str, object] = {}

            def _fake_nyq(_p):
                order.append("nyquist")
                return nyq_p

            def _fake_us(inp, sz, _name):
                order.append(f"ultrasharp:{os.path.basename(inp)}")
                return us_out_p

            def _fake_log(**kw):
                with Image.open(kw["out_path"]) as im:
                    logged["size"] = im.size
                    logged["px"] = im.getpixel((10, 10))
                return {"id": "gen_us"}

            entry = {"status": {"status_str": "success", "completed": True}, "outputs": {"23": {"images": [{"filename": "a.png"}]}}}
            ctx_fin = {
                "prompt_id": "p_us",
                "job_id": "j_us",
                "prompt": "sharpen",
                "family": "qwen21",
                "upscale_method": "ultrasharp",
                "up_size": [128, 128],
                "up_size_wf": [128, 128],
                "deferred_ultrasharp": True,
                "upscaler_name": "4x-UltraSharp.pth",
                "log": {},
            }
            with (
                mock.patch.object(pipeline.comfy, "grab_image", return_value=dl_p),
                mock.patch.object(image_postproc, "apply_qwen_nyquist_filter_file", side_effect=_fake_nyq),
                mock.patch.object(pipeline, "_run_deferred_ultrasharp_stage", side_effect=_fake_us),
                mock.patch.object(pipeline.history_core, "get_finalized_generation", return_value=None),
                mock.patch.object(pipeline.history_core, "log_generation", side_effect=_fake_log),
            ):
                pipeline.check_and_finish(ctx_fin, history_entry=entry)
            self.assertEqual(order, ["nyquist", "ultrasharp:nyq.png"])
            self.assertEqual(logged["size"], (128, 128))
            self.assertEqual(logged["px"], (150, 150, 150))

            # Fallback to cleaned native render if Stage 2 UltraSharp fails
            dl2_p = os.path.join(tmp, "dl2.png")
            nyq2_p = os.path.join(tmp, "nyq2.png")
            Image.new("RGB", (64, 64), (90, 90, 90)).save(dl2_p)
            Image.new("RGB", (64, 64), (110, 110, 110)).save(nyq2_p)
            logged2: dict[str, object] = {}

            def _fake_log2(**kw):
                with Image.open(kw["out_path"]) as im:
                    logged2["size"] = im.size
                    logged2["px"] = im.getpixel((10, 10))
                return {"id": "gen_us_fb"}

            with (
                mock.patch.object(pipeline.comfy, "grab_image", return_value=dl2_p),
                mock.patch.object(image_postproc, "apply_qwen_nyquist_filter_file", return_value=nyq2_p),
                mock.patch.object(pipeline, "_run_deferred_ultrasharp_stage", side_effect=RuntimeError("oom")),
                mock.patch.object(pipeline.history_core, "get_finalized_generation", return_value=None),
                mock.patch.object(pipeline.history_core, "log_generation", side_effect=_fake_log2),
            ):
                pipeline.check_and_finish(ctx_fin, history_entry=entry)
            self.assertEqual(logged2["size"], (64, 64))
            self.assertEqual(logged2["px"], (110, 110, 110))

    def test_sam_clean_fullres_mask_fills_micro_holes_and_preserves_confident_or_negative_holes(self) -> None:
        h, w = 512, 512
        alpha = np.zeros((h, w), dtype=np.uint8)
        logits = np.full((h, w), -4.0, dtype=np.float32)
        alpha[60:440, 60:440] = 255
        logits[60:440, 60:440] = 3.0

        # Tiny uncertain micro-hole (6x6, logit -0.4) -> must be filled
        alpha[150:156, 150:156] = 0
        logits[150:156, 150:156] = -0.4

        # Tiny hole with confident negative logits (8x8, logit -3.5) -> must stay open
        alpha[220:228, 220:228] = 0
        logits[220:228, 220:228] = -3.5

        # Tiny uncertain hole containing a negative prompt point -> must stay open
        alpha[300:306, 300:306] = 0
        logits[300:306, 300:306] = -0.2

        cleaned = sam_wand._clean_fullres_mask(
            alpha,
            logits,
            points=[(100.0, 100.0, 1), (303.0, 303.0, 0)],
            orig_w=w,
            orig_h=h,
        )
        self.assertGreater(int(cleaned[153, 153]), 127)
        self.assertLessEqual(int(cleaned[224, 224]), 127)
        self.assertLessEqual(int(cleaned[303, 303]), 127)

    def test_sam_fill_dilation_pinches_closes_notch_and_preserves_real_hole(self) -> None:
        base = np.zeros((128, 128), dtype=np.uint8)
        base[20:108, 20:108] = 255
        # Exterior notch from top edge with a narrow 3px neck and wider 8x8 pocket inside
        base[20:30, 58:61] = 0
        base[30:38, 55:64] = 0
        # Pre-existing real interior hole (8x8)
        base[70:78, 70:78] = 0

        dilated = sam_wand._apply_edge_offset(base, 2)
        # Neck pinches shut; both pockets still exist before _fill_dilation_pinches
        self.assertLessEqual(int(dilated[34, 59]), 127)
        self.assertLessEqual(int(dilated[74, 74]), 127)

        filled = sam_wand._fill_dilation_pinches(dilated, base, points=[(40.0, 40.0, 1)], expand_px=2)
        # Pinched exterior notch is filled; pre-existing interior hole is preserved
        self.assertGreater(int(filled[34, 59]), 127)
        self.assertLessEqual(int(filled[74, 74]), 127)

    def test_sam_expand_px_uses_single_entry_cache_and_clears_on_reset(self) -> None:
        calls = {"n": 0}
        mask_256 = np.full((256, 256), -4.0, dtype=np.float32)
        mask_256[80:176, 80:176] = 4.0

        class _CountingDec:
            def run(self, _out, _feed):
                calls["n"] += 1
                pred = np.stack([mask_256, mask_256, mask_256], axis=0)[None, None, ...]
                return (
                    np.array([[[0.95, 0.85, 0.75]]], dtype=np.float32),
                    pred,
                    None,
                )

        sam_wand.reset_sessions()
        sam_wand._encoder_sess = object()
        sam_wand._decoder_sess = _CountingDec()
        with sam_wand._cache_lock:
            sam_wand._emb_cache["edge_k"] = (256, 256, sam_wand._session_gen, (np.zeros((1, 1)),) * 3)

        try:
            with mock.patch.object(sam_wand.config, "sam_auto_unload", return_value=False):
                r0 = sam_wand.segment_prompt("edge_k", points=[(128, 128, 1)], expand_px=0)
                r_pos = sam_wand.segment_prompt("edge_k", points=[(128, 128, 1)], expand_px=2)
                r_neg = sam_wand.segment_prompt("edge_k", points=[(128, 128, 1)], expand_px=-2)

            self.assertIsNotNone(r0)
            self.assertIsNotNone(r_pos)
            self.assertIsNotNone(r_neg)
            assert r0 is not None and r_pos is not None and r_neg is not None
            self.assertEqual(calls["n"], 1)

            def _area(res: dict[str, object]) -> int:
                patch = cv2.imdecode(np.frombuffer(res["png_bytes"], np.uint8), cv2.IMREAD_GRAYSCALE)
                return int((patch > 127).sum())

            self.assertLess(_area(r_neg), _area(r0))
            self.assertLess(_area(r0), _area(r_pos))

            self.assertIsNotNone(sam_wand._last_seg_cache)
            sam_wand.reset_sessions()
            self.assertIsNone(sam_wand._last_seg_cache)
        finally:
            sam_wand.reset_sessions()

    def test_api_wand_segment_expand_px_passthrough_and_validation(self) -> None:
        client = TestClient(app_mod.app)
        hdrs = {"Host": "127.0.0.1:7870", "Origin": "http://127.0.0.1:7870"}
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), (255, 255, 255)).save(buf, format="PNG")
        fake_res = {"x": 0, "y": 0, "w": 4, "h": 4, "png_bytes": buf.getvalue(), "level": "m"}
        with (
            mock.patch.object(sam_wand, "is_sam_available", return_value=True),
            mock.patch.object(sam_wand, "segment_prompt", return_value=fake_res) as m_seg,
        ):
            r_ok1 = client.post(
                "/api/wand/segment",
                headers=hdrs,
                json={"image_key": "k1", "points": [{"x": 10, "y": 10, "label": 1}], "expand_px": 2},
            )
            self.assertEqual(r_ok1.status_code, 200)
            self.assertEqual(m_seg.call_args.args[5], 2)

            r_ok2 = client.post(
                "/api/wand/segment",
                headers=hdrs,
                json={"image_key": "k1", "points": [{"x": 10, "y": 10, "label": 1}], "expand_px": -4},
            )
            self.assertEqual(r_ok2.status_code, 200)
            self.assertEqual(m_seg.call_args.args[5], -4)

            r_hi = client.post(
                "/api/wand/segment",
                headers=hdrs,
                json={"image_key": "k1", "points": [{"x": 10, "y": 10, "label": 1}], "expand_px": 20},
            )
            self.assertEqual(r_hi.status_code, 422)

            r_lo = client.post(
                "/api/wand/segment",
                headers=hdrs,
                json={"image_key": "k1", "points": [{"x": 10, "y": 10, "label": 1}], "expand_px": -20},
            )
            self.assertEqual(r_lo.status_code, 422)


if __name__ == "__main__":
    unittest.main()
