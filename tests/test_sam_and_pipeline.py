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


if __name__ == "__main__":
    unittest.main()
