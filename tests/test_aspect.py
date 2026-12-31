# -*- coding: utf-8 -*-
"""Unit tests for fs.core.aspect, config sanitization, and pipeline T2I aspect ratio handling."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fs.core import aspect, config, history as history_core, pipeline, queue as queue_mod


class TestAspectMath(unittest.TestCase):
    def test_normalize_aspect_ratio(self):
        self.assertEqual(aspect.normalize_aspect_ratio("4:3"), "4:3")
        self.assertEqual(aspect.normalize_aspect_ratio(" 16:9 "), "16:9")
        self.assertEqual(aspect.normalize_aspect_ratio("CUSTOM"), "custom")
        self.assertEqual(aspect.normalize_aspect_ratio("5:4"), "5:4")
        self.assertEqual(aspect.normalize_aspect_ratio("invalid"), "1:1")
        self.assertEqual(aspect.normalize_aspect_ratio(None), "1:1")

    def test_normalize_custom_side(self):
        self.assertEqual(aspect.normalize_custom_side(1000), 992)
        self.assertEqual(aspect.normalize_custom_side(100), 256)
        self.assertEqual(aspect.normalize_custom_side(5000), 2048)
        self.assertEqual(aspect.normalize_custom_side(True, 1024), 1024)
        self.assertEqual(aspect.normalize_custom_side("abc", 1280), 1280)
        self.assertEqual(aspect.normalize_custom_side(float("nan"), 768), 768)
        self.assertEqual(aspect.normalize_custom_side(-500, 1024), 256 if False else 1024)

    def test_all_presets_multiple_of_32_and_clamped(self):
        for res in ("768", "1024", "1280", "1536", "original"):
            for ar in aspect.ASPECT_PRESETS:
                w, h = aspect.compute_t2i_dimensions(res, ar)
                self.assertEqual(w % 32, 0, f"{res} {ar} w={w}")
                self.assertEqual(h % 32, 0, f"{res} {ar} h={h}")
                self.assertGreaterEqual(w, 256)
                self.assertGreaterEqual(h, 256)
                self.assertLessEqual(w, 2048)
                self.assertLessEqual(h, 2048)
                rw, rh = aspect.ASPECT_PRESETS[ar]
                if rw > rh:
                    self.assertGreater(w, h)
                elif rh > rw:
                    self.assertGreater(h, w)
                else:
                    self.assertEqual(w, h)

    def test_custom_overrides_resolution(self):
        self.assertEqual(aspect.compute_t2i_dimensions("768", "custom", 1280, 960), (1280, 960))
        self.assertEqual(aspect.compute_t2i_dimensions("1536", "custom", 1200, 700), (1216, 704))


class TestAspectConfigAndPipeline(unittest.TestCase):
    def test_config_sanitizes_aspect_settings(self):
        self.assertEqual(config._sanitize_ui_setting("aspect_ratio", "16:9", "1:1"), "16:9")
        self.assertEqual(config._sanitize_ui_setting("aspect_ratio", "bogus", "1:1"), "1:1")
        self.assertEqual(config._sanitize_ui_setting("custom_width", 1190, 1024), 1184)
        self.assertEqual(config._sanitize_ui_setting("custom_height", 9999, 1024), 2048)
        self.assertEqual(config._sanitize_ui_setting("custom_width", False, 1024), 1024)

    def test_prepare_and_submit_t2i_respects_aspect_ratio(self):
        captured = {}

        def fake_build_workflow(**kwargs):
            captured.update(kwargs)
            return {"20": {"class_type": "TextEncodeQwenImage21", "inputs": {}}}

        with (
            mock.patch.object(pipeline.comfy, "build_workflow", side_effect=fake_build_workflow),
            mock.patch.object(pipeline.comfy, "submit_prompt", return_value={"prompt_id": "pid-1"}),
            mock.patch.object(pipeline.models_manager, "resolve_family_components", return_value={
                "family": {"id": "qwen21", "name": "Qwen Image 2.1", "roles": ["t2i", "edit"], "workflow": "qwen21", "defaults": {"steps": 25, "cfg": 1.0, "denoise": 0.9}},
                "ready": True,
                "unet": "qwen.safetensors",
                "clip": "clip.safetensors",
                "vae": "vae.safetensors",
            }),
            mock.patch.object(pipeline.pills_mod, "load", return_value=[]),
            mock.patch.object(pipeline.sliders_mod, "load", return_value=[]),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                res = pipeline.prepare_and_submit(
                    {
                        "id": "job-aspect-1",
                        "staging_dir": tmp,
                        "params": {
                            "prompt": "editorial coupe",
                            "final_prompt": "editorial coupe",
                            "resolution": "1024",
                            "aspect_ratio": "4:3",
                            "auto_enhance": False,
                            "model": "uc_int8",
                        },
                        "files": {"image": None, "mask": None, "ref2": None, "ref3": None},
                    }
                )
        expected_w, expected_h = aspect.compute_t2i_dimensions("1024", "4:3")
        self.assertEqual((captured["width"], captured["height"]), (expected_w, expected_h))
        self.assertEqual(res["log"]["aspect_ratio"], "4:3")
        self.assertEqual(res["log"]["width"], expected_w)
        self.assertEqual(res["log"]["height"], expected_h)

    def test_build_regenerate_spec_preserves_t2i_aspect(self):
        fake_rec = {
            "id": "gen-aspect-1",
            "ref": None,
            "mask_file": None,
            "refs_files": [],
            "prompt": "poster",
            "prompt_raw": "poster",
            "params": {
                "model": "uc_int8",
                "resolution": "1024",
                "aspect_ratio": "custom",
                "custom_width": 1280,
                "custom_height": 960,
                "width": 1280,
                "height": 960,
                "steps": 25,
                "cfg": 1.0,
                "denoise": 1.0,
            },
        }
        with mock.patch.object(history_core, "get_record", return_value=fake_rec):
            params, files = pipeline.build_regenerate_spec("gen-aspect-1")
        self.assertIsNone(files["image"])
        self.assertEqual(params["aspect_ratio"], "custom")
        self.assertEqual(params["custom_width"], 1280)
        self.assertEqual(params["custom_height"], 960)

    def test_queue_sanitize_job_params_aspect(self):
        out = queue_mod._sanitize_job_params({
            "aspect_ratio": " 5:4 ",
            "custom_width": 1190,
            "custom_height": 9999,
        })
        self.assertEqual(out["aspect_ratio"], "5:4")
        self.assertEqual(out["custom_width"], 1184)
        self.assertEqual(out["custom_height"], 2048)

        out_bad_ar = queue_mod._sanitize_job_params({"aspect_ratio": "invalid"})
        self.assertEqual(out_bad_ar["aspect_ratio"], "1:1")

        for bad in (True, False, "nan", "abc", -500, 0):
            with self.assertRaises(ValueError, msg=f"Should reject custom_width={bad!r}"):
                queue_mod._sanitize_job_params({"custom_width": bad})
            with self.assertRaises(ValueError, msg=f"Should reject custom_height={bad!r}"):
                queue_mod._sanitize_job_params({"custom_height": bad})


if __name__ == "__main__":
    unittest.main()
