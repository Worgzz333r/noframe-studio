# -*- coding: utf-8 -*-
"""Unit and API tests for SAM 2.1 Smart Magic Wand and OpenCV masked compositing."""
from __future__ import annotations

import io
import math
import os
import tempfile
import unittest
from unittest import mock

import cv2
import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from fs.api import app as app_mod
from fs.core import enhancer, pipeline, sam_wand

HEADERS = {
    "Host": "127.0.0.1:7870",
    "Origin": "http://127.0.0.1:7870",
}


def _png_bytes(size: tuple[int, int] = (64, 64), color: tuple[int, int, int] = (80, 120, 160)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class TestSamWandAPIAndLogic(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app_mod.app)

    def test_wand_status_returns_flags(self) -> None:
        with mock.patch.object(sam_wand, "is_sam_available", return_value=True), mock.patch.object(
            sam_wand, "is_sam_loaded", return_value=False
        ), mock.patch.object(sam_wand, "active_model_name", return_value="sam2.1-tiny"):
            r = self.client.get("/api/wand/status", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"available": True, "loaded": False, "model": "sam2.1-tiny"})

    def test_wand_encode_503_when_unavailable_and_400_on_bad_params(self) -> None:
        png = _png_bytes()
        with mock.patch.object(sam_wand, "is_sam_available", return_value=False):
            r_503 = self.client.post(
                "/api/wand/encode",
                headers=HEADERS,
                files={"image": ("img.png", png, "image/png")},
                data={"image_key": "k1", "orig_w": "64", "orig_h": "64"},
            )
        self.assertEqual(r_503.status_code, 503)

        with mock.patch.object(sam_wand, "is_sam_available", return_value=True):
            r_bad_dims = self.client.post(
                "/api/wand/encode",
                headers=HEADERS,
                files={"image": ("img.png", png, "image/png")},
                data={"image_key": "k1", "orig_w": "99999", "orig_h": "64"},
            )
            self.assertEqual(r_bad_dims.status_code, 400)

            r_bad_key = self.client.post(
                "/api/wand/encode",
                headers=HEADERS,
                files={"image": ("img.png", png, "image/png")},
                data={"image_key": "x" * 200, "orig_w": "64", "orig_h": "64"},
            )
            self.assertEqual(r_bad_key.status_code, 400)

    def test_wand_segment_400_empty_or_nan_and_404_not_encoded(self) -> None:
        with mock.patch.object(sam_wand, "is_sam_available", return_value=True):
            r_empty = self.client.post(
                "/api/wand/segment",
                headers=HEADERS,
                json={"image_key": "missing-key", "points": []},
            )
            self.assertEqual(r_empty.status_code, 400)

            r_nan = self.client.post(
                "/api/wand/segment",
                headers={**HEADERS, "Content-Type": "application/json"},
                content='{"image_key":"missing-key","points":[{"x":NaN,"y":10,"label":1}]}',
            )
            self.assertIn(r_nan.status_code, (400, 422))

            r_404 = self.client.post(
                "/api/wand/segment",
                headers=HEADERS,
                json={"image_key": "missing-key", "points": [{"x": 10, "y": 10, "label": 1}]},
            )
            self.assertEqual(r_404.status_code, 404)

    def test_clean_logits_256_removes_islands_and_fills_small_holes(self) -> None:
        logits = np.full((256, 256), -4.0, dtype=np.float32)
        # Main foreground square [60:180, 60:180]
        logits[60:180, 60:180] = 4.0
        # Small internal hole [100:104, 100:104] -> should be filled
        logits[100:104, 100:104] = -1.5
        # Small negative-point hole [140:144, 140:144] -> should be preserved
        logits[140:144, 140:144] = -1.5
        # Tiny disconnected island [10:14, 10:14] without positive point -> should be removed
        logits[10:14, 10:14] = 2.5
        # Tiny disconnected island [220:224, 220:224] WITH positive point -> should be kept
        logits[220:224, 220:224] = 2.5

        pts = [
            (120.0, 120.0, 1),  # inside main square
            (222.0, 222.0, 1),  # inside second tiny island
            (142.0, 142.0, 0),  # negative point inside second hole
        ]
        cleaned = sam_wand._clean_logits_256(logits, pts, orig_w=256, orig_h=256)

        self.assertGreater(float(cleaned[102, 102]), 0.0)
        self.assertLess(float(cleaned[142, 142]), 0.0)
        self.assertLess(float(cleaned[12, 12]), 0.0)
        self.assertGreater(float(cleaned[222, 222]), 0.0)


class TestOpenCVPipelineCompositing(unittest.TestCase):
    def test_align_rendered_to_original_recovers_small_shift(self) -> None:
        h, w = 256, 256
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        # Rich multi-frequency texture so ECC/phase correlation locks reliably
        tex = (
            127.0
            + 50.0 * np.sin(xx / 9.0) * np.cos(yy / 11.0)
            + 30.0 * np.sin((xx + yy) / 5.0)
        )
        orig_g = np.clip(tex, 0, 255).astype(np.uint8)
        orig_rgb = np.stack([orig_g, np.roll(orig_g, 1, axis=0), np.roll(orig_g, 1, axis=1)], axis=-1)

        # Shift rendered image by (+4, -3) px
        shift_m = np.array([[1.0, 0.0, 4.0], [0.0, 1.0, -3.0]], dtype=np.float32)
        shifted_rgb = cv2.warpAffine(orig_rgb, shift_m, (w, h), borderMode=cv2.BORDER_REPLICATE)

        mask_u8 = np.zeros((h, w), dtype=np.uint8)
        mask_u8[96:160, 96:160] = 255
        unmasked = mask_u8 == 0

        before_err = float(np.mean(np.abs(orig_rgb[unmasked].astype(np.float32) - shifted_rgb[unmasked].astype(np.float32))))
        aligned = pipeline._align_rendered_to_original(orig_rgb, shifted_rgb, mask_u8)
        after_err = float(np.mean(np.abs(orig_rgb[unmasked].astype(np.float32) - aligned[unmasked].astype(np.float32))))

        self.assertEqual(aligned.shape, orig_rgb.shape)
        self.assertLess(after_err, before_err * 0.25)

    def test_laplacian_pyramid_blend_even_and_odd_dimensions(self) -> None:
        for w, h in ((128, 128), (135, 97)):
            orig_f = np.full((h, w, 3), 40.0, dtype=np.float32)
            rend_f = np.full((h, w, 3), 210.0, dtype=np.float32)
            alpha_f = np.zeros((h, w), dtype=np.float32)
            alpha_f[h // 4 : (3 * h) // 4, w // 4 : (3 * w) // 4] = 1.0

            blended = pipeline._laplacian_pyramid_blend(orig_f, rend_f, alpha_f, levels=3)
            self.assertEqual(blended.shape, (h, w, 3))
            self.assertEqual(blended.dtype, np.uint8)
            self.assertGreater(int(blended[h // 2, w // 2, 0]), 190)
            self.assertLess(int(blended[2, 2, 0]), 60)

    def test_composite_masked_seamless_preserves_unmasked_and_blends_masked(self) -> None:
        w, h = 163, 129  # odd dimensions
        orig = Image.new("RGB", (w, h), (30, 50, 70))
        rend = Image.new("RGB", (w, h), (220, 120, 40))
        mask = Image.new("L", (w, h), 0)
        # Paint centered mask box
        mask_arr = np.zeros((h, w), dtype=np.uint8)
        mask_arr[45:85, 55:110] = 255
        mask = Image.fromarray(mask_arr, mode="L")

        out = pipeline._composite_masked_seamless(orig, rend, mask, feathering=3.0)
        self.assertEqual(out.size, (w, h))
        self.assertEqual(out.mode, "RGB")

        out_arr = np.asarray(out)
        # Far outside mask remains exact original
        self.assertEqual(tuple(out_arr[4, 4]), (30, 50, 70))
        # Center of mask gets rendered color
        self.assertEqual(tuple(out_arr[65, 82]), (220, 120, 40))

    def _make_textured_rgb(self, size: tuple[int, int] = (256, 256)) -> np.ndarray:
        w, h = size
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        tex = (
            127.0
            + 50.0 * np.sin(xx / 9.0) * np.cos(yy / 11.0)
            + 30.0 * np.sin((xx + yy) / 5.0)
        )
        g = np.clip(tex, 0, 255).astype(np.uint8)
        return np.stack([g, np.roll(g, 1, axis=0), np.roll(g, 1, axis=1)], axis=-1)

    def test_fullframe_align_recovers_subpixel_shift(self) -> None:
        orig_rgb = self._make_textured_rgb((256, 256))
        shift_m = np.array([[1.0, 0.0, 2.0], [0.0, 1.0, -1.5]], dtype=np.float32)
        shifted = cv2.warpAffine(orig_rgb, shift_m, (256, 256), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        shifted = np.clip(shifted.astype(np.float32) + 8.0, 0, 255).astype(np.uint8)

        with tempfile.TemporaryDirectory() as tmp:
            orig_p = os.path.join(tmp, "orig.png")
            rend_p = os.path.join(tmp, "rend.png")
            Image.fromarray(orig_rgb, "RGB").save(orig_p)
            Image.fromarray(shifted, "RGB").save(rend_p)

            before = float(np.mean(np.abs(orig_rgb[8:-8, 8:-8].astype(np.float32) - (shifted[8:-8, 8:-8].astype(np.float32) - 8.0))))
            out_p = pipeline.apply_fullframe_align(rend_p, orig_p, preserve_aspect=True, out_dir=tmp)
            self.assertNotEqual(out_p, rend_p)
            out_arr = np.asarray(Image.open(out_p).convert("RGB"), dtype=np.float32)
            after = float(np.mean(np.abs(orig_rgb[8:-8, 8:-8].astype(np.float32) - (out_arr[8:-8, 8:-8] - 8.0))))
            self.assertLess(after, before * 0.25)

    def test_fullframe_align_skips_unrelated_scene(self) -> None:
        orig_rgb = self._make_textured_rgb((256, 256))
        rng = np.random.default_rng(42)
        other_rgb = rng.integers(0, 256, size=(256, 256, 3), dtype=np.uint8)

        with tempfile.TemporaryDirectory() as tmp:
            orig_p = os.path.join(tmp, "orig.png")
            rend_p = os.path.join(tmp, "rend.png")
            Image.fromarray(orig_rgb, "RGB").save(orig_p)
            Image.fromarray(other_rgb, "RGB").save(rend_p)

            out_p = pipeline.apply_fullframe_align(rend_p, orig_p, preserve_aspect=True, out_dir=tmp)
            self.assertEqual(out_p, rend_p)

    def test_fullframe_align_restores_aspect_ratio_when_upscale_off(self) -> None:
        orig_rgb = np.zeros((1080, 1920, 3), dtype=np.uint8)
        rend_rgb = np.zeros((384, 640, 3), dtype=np.uint8)  # 5:3 rounded /32 vs 16:9

        with tempfile.TemporaryDirectory() as tmp:
            orig_p = os.path.join(tmp, "orig.png")
            rend_p = os.path.join(tmp, "rend.png")
            Image.fromarray(orig_rgb, "RGB").save(orig_p)
            Image.fromarray(rend_rgb, "RGB").save(rend_p)

            out_p = pipeline.apply_fullframe_align(rend_p, orig_p, preserve_aspect=True, out_dir=tmp)
            self.assertNotEqual(out_p, rend_p)
            with Image.open(out_p) as out_im:
                ow, oh = out_im.size
            self.assertLessEqual(ow, 1920)
            self.assertLessEqual(oh, 1080)
            self.assertAlmostEqual(ow / oh, 1920 / 1080, delta=0.005)

    def test_fullframe_align_noop_when_already_aligned(self) -> None:
        orig_rgb = self._make_textured_rgb((256, 256))
        with tempfile.TemporaryDirectory() as tmp:
            orig_p = os.path.join(tmp, "orig.png")
            rend_p = os.path.join(tmp, "rend.png")
            Image.fromarray(orig_rgb, "RGB").save(orig_p)
            Image.fromarray(orig_rgb, "RGB").save(rend_p)

            out_p = pipeline.apply_fullframe_align(rend_p, orig_p, preserve_aspect=True, out_dir=tmp)
            self.assertEqual(out_p, rend_p)

    def test_prepare_masked_qwen_crop_preserves_aspect_and_uses_fullres_crop_when_upscale_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img_p = os.path.join(tmp, "wide_2400.png")
            msk_p = os.path.join(tmp, "wide_mask.png")
            Image.new("RGB", (2400, 1350), (90, 110, 130)).save(img_p, "PNG")
            msk = Image.new("L", (2400, 1350), 0)
            msk_arr = np.zeros((1350, 2400), dtype=np.uint8)
            msk_arr[500:800, 1000:1300] = 255
            Image.fromarray(msk_arr, "L").save(msk_p, "PNG")

            crop_ctx = pipeline.prepare_masked_qwen_crop(
                img_p, msk_p, resolution="1024", upscale=False, work_dir=tmp
            )
            self.assertIsNotNone(crop_ctx)
            x0, y0, x1, y1 = crop_ctx["crop_box"]
            with Image.open(crop_ctx["work_image_path"]) as work_im:
                ww, wh = work_im.size
            with Image.open(crop_ctx["crop_path"]) as crop_im:
                cw, ch = crop_im.size
            self.assertAlmostEqual(ww / wh, 2400 / 1350, delta=0.005)
            self.assertGreater(cw, x1 - x0)
            self.assertGreater(ch, y1 - y0)

            rendered_p = os.path.join(tmp, "rendered_crop.png")
            Image.new("RGB", (cw, ch), (200, 100, 50)).save(rendered_p, "PNG")
            stitched_p = pipeline.apply_crop_stitch(rendered_p, crop_ctx, out_dir=tmp)
            with Image.open(stitched_p) as stitched_im:
                self.assertEqual(stitched_im.size, (ww, wh))

    def test_align_rendered_to_original_rejects_low_correlation_background(self) -> None:
        orig_rgb = self._make_textured_rgb((256, 256))
        rng = np.random.default_rng(7)
        other_rgb = rng.integers(0, 256, size=(256, 256, 3), dtype=np.uint8)
        mask_u8 = np.zeros((256, 256), dtype=np.uint8)
        mask_u8[96:160, 96:160] = 255

        aligned = pipeline._align_rendered_to_original(orig_rgb, other_rgb, mask_u8)
        self.assertTrue(np.array_equal(aligned, other_rgb))

    def test_fullframe_align_recovers_micro_scale_and_shift(self) -> None:
        orig_rgb = self._make_textured_rgb((320, 240))
        affine_m = np.array([[1.004, 0.0, 1.2], [0.0, 1.006, -0.9]], dtype=np.float32)
        warped_in = cv2.warpAffine(orig_rgb, affine_m, (320, 240), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)

        with tempfile.TemporaryDirectory() as tmp:
            orig_p = os.path.join(tmp, "orig.png")
            rend_p = os.path.join(tmp, "rend.png")
            Image.fromarray(orig_rgb, "RGB").save(orig_p)
            Image.fromarray(warped_in, "RGB").save(rend_p)

            before = float(np.mean(np.abs(orig_rgb[8:-8, 8:-8].astype(np.float32) - warped_in[8:-8, 8:-8].astype(np.float32))))
            out_p = pipeline.apply_fullframe_align(rend_p, orig_p, preserve_aspect=True, out_dir=tmp)
            self.assertNotEqual(out_p, rend_p)
            out_arr = np.asarray(Image.open(out_p).convert("RGB"), dtype=np.float32)
            after = float(np.mean(np.abs(orig_rgb[8:-8, 8:-8].astype(np.float32) - out_arr[8:-8, 8:-8])))
            self.assertLess(after, before * 0.25)

        tw, th = pipeline._preserve_orig_aspect_size((2528, 1696), (1248, 832))
        self.assertLess(abs((tw / th) - (2528 / 1696)), 1e-4)

    def test_fullframe_align_recovers_relight_shift_and_micro_scale(self) -> None:
        rng = np.random.default_rng(123)
        orig = np.full((384, 384, 3), 235, dtype=np.uint8)
        relit = np.full((384, 384, 3), 18, dtype=np.uint8)
        orig[64:320, 64:320] = (140, 125, 115)
        relit[64:320, 64:320] = (95, 85, 78)
        for _ in range(60):
            cx, cy = int(rng.integers(80, 304)), int(rng.integers(80, 304))
            r = int(rng.integers(6, 20))
            c1 = tuple(int(v) for v in rng.integers(25, 235, size=3))
            c2 = tuple(max(10, min(245, int(v * 0.68))) for v in c1)
            if rng.random() < 0.5:
                cv2.circle(orig, (cx, cy), r, c1, -1)
                cv2.circle(relit, (cx, cy), r, c2, -1)
            else:
                cv2.rectangle(orig, (cx - r, cy - r), (cx + r, cy + r), c1, -1)
                cv2.rectangle(relit, (cx - r, cy - r), (cx + r, cy + r), c2, -1)

        m = np.array([[0.975, 0.0, 4.8], [0.0, 0.975, 2.0]], dtype=np.float32)
        warped_in = cv2.warpAffine(relit, m, (384, 384), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        before_mae = float(np.mean(np.abs(relit[72:312, 72:312].astype(np.float32) - warped_in[72:312, 72:312].astype(np.float32))))
        out, ok = pipeline._align_fullframe_sift_fallback(orig, warped_in)
        self.assertTrue(ok)
        after_mae = float(np.mean(np.abs(relit[72:312, 72:312].astype(np.float32) - out[72:312, 72:312].astype(np.float32))))
        self.assertLess(after_mae, before_mae * 0.35)

    def test_fullframe_align_sift_rejects_large_intentional_zoom(self) -> None:
        orig_rgb = self._make_textured_rgb((384, 384))
        m = np.array([[0.85, 0.0, 28.0], [0.0, 0.85, 28.0]], dtype=np.float32)
        zoomed_out = cv2.warpAffine(orig_rgb, m, (384, 384), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        with tempfile.TemporaryDirectory() as tmp:
            orig_p = os.path.join(tmp, "orig.png")
            rend_p = os.path.join(tmp, "rend.png")
            Image.fromarray(orig_rgb, "RGB").save(orig_p)
            Image.fromarray(zoomed_out, "RGB").save(rend_p)

            out_p = pipeline.apply_fullframe_align(rend_p, orig_p, preserve_aspect=True, out_dir=tmp)
            self.assertEqual(out_p, rend_p)

    def test_fullframe_align_recovers_inverted_luminance_scale_and_shift(self) -> None:
        orig_rgb = self._make_textured_rgb((384, 320))
        inverted = (255 - orig_rgb).astype(np.float32)
        inverted[:, :, 0] *= 0.92
        inverted[:, :, 2] *= 0.82
        inverted_u8 = np.clip(inverted, 0, 255).astype(np.uint8)
        affine_m = np.array([[1.004, 0.0, -3.0], [0.0, 1.020, -6.0]], dtype=np.float32)
        warped_in = cv2.warpAffine(
            inverted_u8, affine_m, (384, 320), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE
        )

        ga = pipeline._gradient_magnitude_f32(cv2.cvtColor(orig_rgb, cv2.COLOR_RGB2GRAY))
        gb_before = pipeline._gradient_magnitude_f32(cv2.cvtColor(warped_in, cv2.COLOR_RGB2GRAY))
        before_mae = float(np.mean(np.abs(ga[16:-16, 16:-16] - gb_before[16:-16, 16:-16])))

        with tempfile.TemporaryDirectory() as tmp:
            orig_p = os.path.join(tmp, "orig.png")
            rend_p = os.path.join(tmp, "rend.png")
            Image.fromarray(orig_rgb, "RGB").save(orig_p)
            Image.fromarray(warped_in, "RGB").save(rend_p)

            out_p = pipeline.apply_fullframe_align(rend_p, orig_p, preserve_aspect=True, out_dir=tmp)
            self.assertNotEqual(out_p, rend_p)
            aligned = np.asarray(Image.open(out_p).convert("RGB"), dtype=np.uint8)
            gb_after = pipeline._gradient_magnitude_f32(cv2.cvtColor(aligned, cv2.COLOR_RGB2GRAY))
            after_mae = float(np.mean(np.abs(ga[16:-16, 16:-16] - gb_after[16:-16, 16:-16])))
            self.assertLess(after_mae, before_mae * 0.45)


class TestRefTokenExpansionAndEnhancerIndexing(unittest.TestCase):
    def _write_png(self, path: str, color: tuple[int, int, int] = (100, 120, 140), mode: str = "RGB") -> str:
        Image.new(mode, (32, 32), color).save(path, format="PNG")
        return path

    def test_expand_ref_tokens_all_slots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = self._write_png(os.path.join(tmp, "base.png"))
            ref2 = self._write_png(os.path.join(tmp, "ref2.png"))
            ref3 = self._write_png(os.path.join(tmp, "ref3.png"))
            out = pipeline.expand_ref_tokens(
                "Put jacket from #ref2 onto person in #base and @Base (#ref1) with lighting from @Ref3; keep #ref4, word#ref1, and my#base intact",
                image_path=base,
                ref2_path=ref2,
                ref3_path=ref3,
            )
            self.assertEqual(
                out,
                "Put jacket from Image 2 onto person in Image 1 and Image 1 (Image 1) with lighting from Image 3; keep #ref4, word#ref1, and my#base intact",
            )

    def test_expand_ref_tokens_base_and_ref3_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = self._write_png(os.path.join(tmp, "base.png"))
            ref3 = self._write_png(os.path.join(tmp, "ref3.png"))
            out = pipeline.expand_ref_tokens(
                "Match dress in #ref3 on subject in #ref1",
                image_path=base,
                ref2_path=None,
                ref3_path=ref3,
            )
            self.assertEqual(out, "Match dress in Image 2 on subject in Image 1")

    def test_expand_ref_tokens_promotion_when_base_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ref2 = self._write_png(os.path.join(tmp, "ref2.png"))
            ref3 = self._write_png(os.path.join(tmp, "ref3.png"))
            out = pipeline.expand_ref_tokens(
                "Take subject #ref2 and style #ref3",
                image_path=None,
                ref2_path=ref2,
                ref3_path=ref3,
            )
            self.assertEqual(out, "Take subject Image 1 and style Image 2")

    def test_enhancer_mask_does_not_shift_ref_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = self._write_png(os.path.join(tmp, "base.png"))
            ref2 = self._write_png(os.path.join(tmp, "ref2.png"))
            mask = os.path.join(tmp, "mask.png")
            Image.new("L", (32, 32), 255).save(mask, format="PNG")

            captured: dict[str, object] = {}

            def _fake_post_llm(url, body, timeout=None, cancel_event=None):
                captured["body"] = body
                return {"choices": [{"message": {"content": '{"observed": "ok", "prompt": "edited using Image 2"}'}}]}

            with (
                mock.patch.object(enhancer, "ensure_sidecar", return_value=None),
                mock.patch.object(enhancer, "_post_llm_json", side_effect=_fake_post_llm),
            ):
                res = enhancer.enhance_prompt(
                    "copy jacket from Image 2",
                    image_path=[base, ref2],
                    mask_path=mask,
                )

            self.assertEqual(res, "edited using Image 2")
            user_content = captured["body"]["messages"][1]["content"]
            text_parts = [item["text"] for item in user_content if item.get("type") == "text"]
            joined = "\n".join(text_parts)
            self.assertIn("This is Image 1, the base image to edit.", joined)
            self.assertIn("This is Image 2, a visual reference", joined)
            self.assertNotIn("image 3", joined.lower())

    def test_p1_exif_orientation_crop_edge_guard_and_sam_concurrency(self) -> None:
        from PIL import ImageDraw
        from fs.api import routes_edit
        from fs.core import comfy

        with tempfile.TemporaryDirectory() as tmp:
            # 1. EXIF Orientation=6 JPEG (1600x900 stored -> 900x1600 portrait oriented)
            jpg_p = os.path.join(tmp, "rotated.jpg")
            im = Image.new("RGB", (1600, 900), (40, 80, 120))
            exif = im.getexif()
            exif[274] = 6  # Rotate 90 CW
            im.save(jpg_p, format="JPEG", exif=exif.tobytes())

            with open(jpg_p, "rb") as jf:
                raw_jpg = jf.read()
            norm_png = routes_edit._validate_and_normalize_image_bytes(raw_jpg, "image")
            with Image.open(io.BytesIO(norm_png)) as norm_im:
                self.assertEqual(norm_im.size, (900, 1600))
            rw, rh = comfy.fit_size(jpg_p, "1024")
            self.assertLess(rw, rh)

            # 2. prepare_masked_qwen_crop on non-32-aligned width=1000 with mask touching right edge
            edge_img = os.path.join(tmp, "edge_1000.png")
            edge_msk = os.path.join(tmp, "edge_mask.png")
            Image.new("RGB", (1000, 800), (100, 100, 100)).save(edge_img, "PNG")
            msk = Image.new("L", (1000, 800), 0)
            ImageDraw.Draw(msk).rectangle((960, 350, 999, 450), fill=255)
            msk.save(edge_msk, "PNG")

            crop_ctx = pipeline.prepare_masked_qwen_crop(
                edge_img,
                edge_msk,
                resolution="1024",
                upscale=True,
                work_dir=tmp,
            )
            self.assertIsNotNone(crop_ctx)
            x0, _y0, x1, _y1 = crop_ctx["crop_box"]
            self.assertLessEqual(x0, 960)
            self.assertGreaterEqual(x1, 1000)

            # 3. check_and_finish raises when ComfyUI reports completed without node 23 output
            with self.assertRaises(RuntimeError):
                pipeline.check_and_finish(
                    {"prompt_id": "pid_empty"},
                    history_entry={"status": {"completed": True, "status_str": "success"}, "outputs": {}},
                )

            # 4. sam_wand.encode_image rejects oversized source before convert() & avoids cross-gen cache poison
            sam_wand.reset_sessions()
            big_png = io.BytesIO()
            Image.new("L", (9000, 10), 0).save(big_png, format="PNG")
            with self.assertRaises(ValueError):
                sam_wand.encode_image(big_png.getvalue(), "too_big", orig_w=100, orig_h=100)

            small_png = io.BytesIO()
            Image.new("RGB", (64, 64), (10, 20, 30)).save(small_png, format="PNG")

            class _FakeEnc:
                def run(self, _out, _feed):
                    # Simulate variant switch mid-encode
                    sam_wand.reset_sessions()
                    return [np.zeros((1, 1), dtype=np.float32)] * 3

            with mock.patch.object(sam_wand, "_ensure_sessions", return_value=(_FakeEnc(), None, sam_wand._session_gen)):
                with self.assertRaises(RuntimeError):
                    sam_wand.encode_image(small_png.getvalue(), "race_key")
            self.assertNotIn("race_key", sam_wand._emb_cache)

    def test_align_rendered_to_original_recovers_micro_scale_and_shift(self) -> None:
        h, w = 256, 320
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        tex = (
            127.0
            + 50.0 * np.sin(xx / 9.0) * np.cos(yy / 11.0)
            + 30.0 * np.sin((xx + yy) / 5.0)
        )
        g = np.clip(tex, 0, 255).astype(np.uint8)
        orig_rgb = np.stack([g, np.roll(g, 1, axis=0), np.roll(g, 1, axis=1)], axis=-1)
        affine_m = np.array([[1.004, 0.0, 1.5], [0.0, 0.996, -1.2]], dtype=np.float32)
        warped_in = cv2.warpAffine(orig_rgb, affine_m, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)

        mask_u8 = np.zeros((h, w), dtype=np.uint8)
        mask_u8[96:160, 128:192] = 255
        unmasked = mask_u8 == 0

        before = float(np.mean(np.abs(orig_rgb[unmasked].astype(np.float32) - warped_in[unmasked].astype(np.float32))))
        aligned = pipeline._align_rendered_to_original(orig_rgb, warped_in, mask_u8)
        after = float(np.mean(np.abs(orig_rgb[unmasked].astype(np.float32) - aligned[unmasked].astype(np.float32))))
        self.assertLess(after, before * 0.25)

    def test_sam_auto_unload_preload_and_defer(self) -> None:
        sam_wand.reset_sessions()
        with (
            mock.patch.object(sam_wand.config, "sam_auto_unload", return_value=True),
            mock.patch.object(sam_wand, "is_sam_available", return_value=True),
            mock.patch.object(sam_wand, "is_sam_loaded", return_value=False),
            mock.patch.object(sam_wand.threading, "Thread") as m_thread,
        ):
            sam_wand.preload_async()
            m_thread.assert_not_called()

        with (
            mock.patch.object(sam_wand.config, "sam_auto_unload", return_value=False),
            mock.patch.object(sam_wand, "is_sam_available", return_value=True),
            mock.patch.object(sam_wand, "is_sam_loaded", return_value=False),
            mock.patch.object(sam_wand.threading, "Thread") as m_thread,
        ):
            sam_wand.preload_async()
            m_thread.assert_called_once()

        # When idle, unload_if_unused clears sessions and returns True
        sam_wand._encoder_sess = object()
        sam_wand._decoder_sess = object()
        sam_wand._active_ops = 0
        self.assertTrue(sam_wand.unload_if_unused())
        self.assertFalse(sam_wand.is_sam_loaded())

        # When an op is active, unload_if_unused defers and marks _pending_unload
        sam_wand._encoder_sess = object()
        sam_wand._decoder_sess = object()
        sam_wand._active_ops = 1
        try:
            self.assertFalse(sam_wand.unload_if_unused())
            self.assertTrue(sam_wand._pending_unload)
            self.assertTrue(sam_wand.is_sam_loaded())
        finally:
            sam_wand._active_ops = 0
            sam_wand.reset_sessions()

    def test_encode_image_keeps_embeddings_when_unload_requested_mid_encode(self) -> None:
        sam_wand.reset_sessions()
        small_png = io.BytesIO()
        Image.new("RGB", (64, 64), (10, 20, 30)).save(small_png, format="PNG")

        class _FakeEncUnload:
            def run(self, _out, _feed):
                # Queue calls unload_if_unused() while encode is running
                self.deferred = not sam_wand.unload_if_unused()
                return [np.zeros((1, 1), dtype=np.float32)] * 3

        fake_enc = _FakeEncUnload()
        sam_wand._encoder_sess = fake_enc
        sam_wand._decoder_sess = object()
        try:
            res = sam_wand.encode_image(small_png.getvalue(), "keep_key")
            self.assertTrue(res["ok"])
            self.assertTrue(fake_enc.deferred)
            self.assertIn("keep_key", sam_wand._emb_cache)
            self.assertTrue(sam_wand.is_sam_loaded())
            self.assertFalse(sam_wand._pending_unload)
        finally:
            sam_wand.reset_sessions()

    def test_enhancer_ensure_sidecar_uses_np1_and_no_mmproj_offload_on_8gb(self) -> None:
        from fs.core import enhancer

        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "llama-server.exe")
            models_dir = os.path.join(tmp, "models")
            os.makedirs(models_dir, exist_ok=True)
            model_p = os.path.join(models_dir, "m.gguf")
            mm_p = os.path.join(models_dir, "mm.gguf")
            for p in (exe, model_p, mm_p):
                with open(p, "w", encoding="utf-8") as f:
                    f.write("stub")

            fake_proc = mock.MagicMock()
            fake_proc.poll.return_value = None
            with (
                mock.patch.object(enhancer.comfy, "check_llm_online", side_effect=[False, False, True]),
                mock.patch.object(enhancer.config, "reload_config"),
                mock.patch.object(enhancer.config, "auto_start_llm", return_value=True),
                mock.patch.object(enhancer.config, "llm_dir", return_value=tmp),
                mock.patch.object(enhancer.config, "llm_url", return_value="http://127.0.0.1:8081"),
                mock.patch.object(enhancer.config, "llm_model", return_value="m.gguf"),
                mock.patch.object(enhancer.config, "llm_mmproj", return_value="mm.gguf"),
                mock.patch.object(enhancer.config, "vram_profile", return_value="8gb"),
                mock.patch.object(enhancer.config, "vram_profile_args", return_value=([], 6)),
                mock.patch.object(enhancer.time, "sleep"),
                mock.patch.object(enhancer.subprocess, "Popen", return_value=fake_proc) as m_popen,
            ):
                enhancer.ensure_sidecar(auto_start=True)
            cmd = m_popen.call_args[0][0]
            env = m_popen.call_args.kwargs.get("env") or {}
            self.assertIn("--no-mmproj-offload", cmd)
            self.assertIn("--no-webui", cmd)
            self.assertIn("--no-slots", cmd)
            self.assertIn("--no-cors-credentials", cmd)
            self.assertIn("--cors-origins", cmd)
            self.assertIn("-np", cmd)
            self.assertEqual(cmd[cmd.index("-np") + 1], "1")
            self.assertEqual(cmd[-2:], ["-c", "8192"])
            self.assertTrue(env.get("LLAMA_API_KEY"))

    def test_enhancer_profiles_and_llm_auth_headers_scope(self) -> None:
        from fs.core import comfy, enhancer

        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "llama-server.exe")
            models_dir = os.path.join(tmp, "models")
            os.makedirs(models_dir, exist_ok=True)
            for name in ("m.gguf", "mm.gguf"):
                with open(os.path.join(models_dir, name), "w", encoding="utf-8") as f:
                    f.write("stub")
            with open(exe, "w", encoding="utf-8") as f:
                f.write("stub")

            fake_proc = mock.MagicMock()
            fake_proc.poll.return_value = None
            for prof, ngl, expect_ctx in (("custom", 6, "8192"), ("4gb", 0, "6144")):
                with (
                    mock.patch.object(enhancer.comfy, "check_llm_online", side_effect=[False, False, True]),
                    mock.patch.object(enhancer.config, "reload_config"),
                    mock.patch.object(enhancer.config, "auto_start_llm", return_value=True),
                    mock.patch.object(enhancer.config, "llm_dir", return_value=tmp),
                    mock.patch.object(enhancer.config, "llm_url", return_value="http://127.0.0.1:8081"),
                    mock.patch.object(enhancer.config, "llm_model", return_value="m.gguf"),
                    mock.patch.object(enhancer.config, "llm_mmproj", return_value="mm.gguf"),
                    mock.patch.object(enhancer.config, "vram_profile", return_value=prof),
                    mock.patch.object(enhancer.config, "vram_profile_args", return_value=([], ngl)),
                    mock.patch.object(enhancer.time, "sleep"),
                    mock.patch.object(enhancer.subprocess, "Popen", return_value=fake_proc) as m_popen,
                ):
                    enhancer.ensure_sidecar(auto_start=True)
                cmd = m_popen.call_args[0][0]
                self.assertIn("--no-mmproj-offload", cmd)
                self.assertEqual(cmd[-2:], ["-c", expect_ctx])

        with mock.patch.dict(os.environ, {"FS_LLM_API_KEY": "secret123"}, clear=False):
            self.assertEqual(comfy.llm_auth_headers("http://127.0.0.1:8081/v1/models"), {"Authorization": "Bearer secret123"})
            self.assertEqual(comfy.llm_auth_headers("http://localhost:8081/v1/models"), {"Authorization": "Bearer secret123"})
            self.assertEqual(comfy.llm_auth_headers("https://remote.example.com/v1/models"), {})

    def test_build_llm_server_cmd_shared_profiles(self) -> None:
        from fs.core import comfy

        c4 = comfy.build_llm_server_cmd("llama.exe", "m.gguf", "mm.gguf", ngl=0, profile="4gb", llm_port=8081, ui_port=7870)
        self.assertIn("--no-mmproj-offload", c4)
        self.assertEqual(c4[-2:], ["-c", "6144"])

        c8 = comfy.build_llm_server_cmd("llama.exe", "m.gguf", "mm.gguf", ngl=6, profile="8gb", llm_port=8081, ui_port=7870)
        self.assertIn("--no-mmproj-offload", c8)
        self.assertEqual(c8[-2:], ["-c", "8192"])

        c16 = comfy.build_llm_server_cmd("llama.exe", "m.gguf", "mm.gguf", ngl=99, profile="16gb+", llm_port=8081, ui_port=7870)
        self.assertNotIn("--no-mmproj-offload", c16)
        self.assertEqual(c16[-2:], ["-c", "8192"])

        cc = comfy.build_llm_server_cmd("llama.exe", "m.gguf", "mm.gguf", ngl=6, profile="custom", llm_port=8081, ui_port=7870)
        self.assertIn("--no-mmproj-offload", cc)
        self.assertIn("--no-webui", cc)
        self.assertIn("--no-slots", cc)
        self.assertIn("--no-cors-credentials", cc)

    def test_encode_image_unloads_on_error_when_pending_and_short_timer_on_success(self) -> None:
        sam_wand.reset_sessions()
        small_png = io.BytesIO()
        Image.new("RGB", (64, 64), (10, 20, 30)).save(small_png, format="PNG")

        class _FakeEncFail:
            def run(self, _out, _feed):
                sam_wand.unload_if_unused()
                raise RuntimeError("boom")

        sam_wand._encoder_sess = _FakeEncFail()
        sam_wand._decoder_sess = object()
        try:
            with mock.patch.object(sam_wand.config, "sam_auto_unload", return_value=True):
                with self.assertRaises(RuntimeError):
                    sam_wand.encode_image(small_png.getvalue(), "fail_key")
            self.assertFalse(sam_wand.is_sam_loaded())
            self.assertFalse(sam_wand._pending_unload)
        finally:
            sam_wand.reset_sessions()

        class _FakeEncOk:
            def run(self, _out, _feed):
                sam_wand.unload_if_unused()
                return [np.zeros((1, 1), dtype=np.float32)] * 3

        sam_wand._encoder_sess = _FakeEncOk()
        sam_wand._decoder_sess = object()
        try:
            with (
                mock.patch.object(sam_wand.config, "sam_auto_unload", return_value=True),
                mock.patch.object(sam_wand.threading, "Timer") as m_timer,
            ):
                res = sam_wand.encode_image(small_png.getvalue(), "ok_short_key")
            self.assertTrue(res["ok"])
            self.assertIn("ok_short_key", sam_wand._emb_cache)
            self.assertTrue(sam_wand.is_sam_loaded())
            self.assertEqual(m_timer.call_args[0][0], 15.0)
        finally:
            sam_wand.reset_sessions()

    def test_enhance_edit_prompt_ignores_images_for_t2i_only_model(self) -> None:
        from fs.core import enhancer, pipeline

        with tempfile.TemporaryDirectory() as tmp:
            img_p = os.path.join(tmp, "src.png")
            mask_p = os.path.join(tmp, "mask.png")
            Image.new("RGB", (64, 64), (10, 20, 30)).save(img_p, format="PNG")
            Image.new("L", (64, 64), 255).save(mask_p, format="PNG")
            with mock.patch.object(enhancer, "enhance_prompt", return_value="enhanced t2i") as m_enh:
                out = pipeline.enhance_edit_prompt(
                    prompt="neon cafe sign",
                    image_path=img_p,
                    mask_path=mask_p,
                    model="z_image_turbo_int8_convrot.safetensors",
                )
            self.assertIn("enhanced t2i", out)
            self.assertIsNone(m_enh.call_args.kwargs.get("image_path"))
            self.assertIsNone(m_enh.call_args.kwargs.get("mask_path"))

    def test_prepare_and_submit_probes_online_clips_and_vaes_for_optional_family(self) -> None:
        from fs.core import comfy, models_manager, pipeline

        miss_comp = {
            "family": {
                "id": "flux2_klein",
                "name": "FLUX.2 Klein 4B",
                "workflow": "flux2_klein",
                "roles": ["t2i", "edit"],
                "max_refs": 2,
                "clip_type": "flux2",
                "defaults": {"steps": 4, "cfg": 1.0, "denoise": 1.0},
                "components": {"clip": ["qwen_3_4b_fp8_mixed.safetensors"], "vae": ["flux2-vae.safetensors"]},
            },
            "clip": "",
            "vae": "",
            "ready": False,
            "missing_components": [{"slot": "clip", "filename": "qwen_3_4b_fp8_mixed.safetensors"}],
        }
        ready_comp = {**miss_comp, "clip": "remote/qwen_3_4b_fp8_mixed.safetensors", "vae": "remote/flux2-vae.safetensors", "ready": True, "missing_components": []}

        def _fake_resolve(unet, *, online_clips=None, online_vaes=None):
            if online_clips and online_vaes:
                return ready_comp
            return miss_comp

        def _fake_obj_info(node, **_kw):
            if node == "CLIPLoader":
                return {"CLIPLoader": {"input": {"required": {"clip_name": [["remote/qwen_3_4b_fp8_mixed.safetensors"]]}}}}
            if node == "VAELoader":
                return {"VAELoader": {"input": {"required": {"vae_name": [["remote/flux2-vae.safetensors"]]}}}}
            return {}

        with (
            mock.patch.object(models_manager, "resolve_family_components", side_effect=_fake_resolve) as m_res,
            mock.patch.object(comfy, "get_object_info", side_effect=_fake_obj_info),
            mock.patch.object(comfy, "build_workflow", return_value={"1": {}}),
            mock.patch.object(comfy, "submit_prompt", return_value={"prompt_id": "pid_f2"}),
        ):
            ctx = pipeline.prepare_and_submit(
                {"params": {"model": "flux-2-klein-4b-nvfp4.safetensors", "final_prompt": "test", "auto_enhance": False}, "files": {}}
            )
        self.assertEqual(ctx["prompt_id"], "pid_f2")
        self.assertEqual(m_res.call_count, 2)
        self.assertEqual(m_res.call_args_list[1].kwargs["online_clips"], ["remote/qwen_3_4b_fp8_mixed.safetensors"])
        self.assertEqual(m_res.call_args_list[1].kwargs["online_vaes"], ["remote/flux2-vae.safetensors"])

    def test_fullframe_align_ignores_replaced_sky_and_recovers_lower_drift(self) -> None:
        import cv2
        from fs.core import pipeline

        rng = np.random.default_rng(7)
        h, w = 288, 384
        orig = np.zeros((h, w, 3), dtype=np.uint8)
        sky_end = int(h * 0.35)
        # Original calm cool sky
        orig[:sky_end, :] = (170, 185, 200)
        # Structured lower 65%: textured blocks/rocks + sharp pavilion lines
        base_tex = rng.integers(35, 110, size=(h - sky_end, w, 1), dtype=np.uint8)
        orig[sky_end:, :] = base_tex
        cv2.rectangle(orig, (190, 110), (360, 165), (210, 215, 220), -1)
        cv2.rectangle(orig, (200, 120), (260, 155), (45, 55, 65), -1)
        cv2.rectangle(orig, (275, 120), (345, 155), (60, 70, 80), -1)
        cv2.line(orig, (0, 200), (190, 175), (230, 230, 235), 3)
        cv2.line(orig, (120, 280), (320, 190), (25, 30, 35), 4)

        # Build rendered edit: relit lower scene with micro-scale + drift
        rend = orig.copy().astype(np.float32)
        rend[sky_end:, :, 0] = np.clip(rend[sky_end:, :, 0] * 1.18 + 18.0, 0, 255)
        rend[sky_end:, :, 1] = np.clip(rend[sky_end:, :, 1] * 0.92 + 5.0, 0, 255)
        rend[sky_end:, :, 2] = np.clip(rend[sky_end:, :, 2] * 0.72, 0, 255)
        rend_u8 = rend.astype(np.uint8)
        M = np.array([[1.003, 0.0, 1.2], [0.0, 0.997, 1.6]], dtype=np.float32)
        rend_u8 = cv2.warpAffine(rend_u8, M, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT_101)
        # Replace top 35% (sky) completely with unrelated strong sunset clouds
        yy, xx = np.mgrid[0:sky_end, 0:w].astype(np.float32)
        clouds = (np.sin(xx * 0.07 + yy * 0.09) * 0.5 + np.cos(xx * 0.04 - yy * 0.13) * 0.5)
        rend_u8[:sky_end, :, 0] = np.clip(210 + clouds * 40, 0, 255).astype(np.uint8)
        rend_u8[:sky_end, :, 1] = np.clip(115 + clouds * 55, 0, 255).astype(np.uint8)
        rend_u8[:sky_end, :, 2] = np.clip(55 - clouds * 30, 0, 255).astype(np.uint8)

        aligned, did_warp = pipeline._align_fullframe_to_original(orig, rend_u8)
        self.assertTrue(did_warp)

        ga = pipeline._gradient_magnitude_f32(cv2.cvtColor(orig[sky_end:], cv2.COLOR_RGB2GRAY))
        gb = pipeline._gradient_magnitude_f32(cv2.cvtColor(aligned[sky_end:], cv2.COLOR_RGB2GRAY))
        hw = cv2.createHanningWindow((w, h - sky_end), cv2.CV_32F)
        (dx, dy), _r = cv2.phaseCorrelate((ga - float(ga.mean())) * hw, (gb - float(gb.mean())) * hw)
        self.assertLessEqual(abs(dx), 0.45, f"residual dx={dx:.3f}")
        self.assertLessEqual(abs(dy), 0.45, f"residual dy={dy:.3f}")


if __name__ == "__main__":
    unittest.main()
