# -*- coding: utf-8 -*-
"""Regression tests for backend audit fixes (config validation, retention count, studio locks, uploads, orphans)."""
from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from PIL import Image

from fs.api import app as app_mod
from fs.core import config, enhancer, history, pills, queue as queue_mod, sliders

HEADERS = {
    "Host": "127.0.0.1:7860",
    "Origin": "http://127.0.0.1:7860",
}


def _img_bytes(fmt: str = "JPEG", size: tuple[int, int] = (64, 64), color: tuple[int, int, int] = (180, 90, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


class TestAuditRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="fs_audit_reg_"))
        self._hist_dir = self._tmp / "history"
        self._hist_dir.mkdir(parents=True, exist_ok=True)
        self._cfg_file = self._tmp / "app_config.json"
        self._ui_file = self._tmp / "ui_settings_v2.json"
        self._jobs_file = self._tmp / "fs_jobs.json"
        self._staging = self._tmp / "staging"

        self._q = queue_mod.JobQueue(
            jobs_file=self._jobs_file,
            staging_root=self._staging,
            ws_factory=lambda _u, _t: None,
            poll_interval=0.1,
        )
        self._q.pause()

        self._patches = [
            mock.patch.object(config, "APP_CONFIG_PATH", self._cfg_file),
            mock.patch.object(config, "UI_SETTINGS_V2_PATH", self._ui_file),
            mock.patch.object(config, "history_dir", return_value=str(self._hist_dir)),
            mock.patch.object(queue_mod, "get_queue", return_value=self._q),
        ]
        for p in self._patches:
            p.start()
        config.reload_config()
        history._MIGRATED_PATH = None
        history._invalidate_cache()
        self.client = TestClient(app_mod.app)

    def tearDown(self) -> None:
        self._q.stop(timeout=2.0)
        for p in self._patches:
            p.stop()
        history._MIGRATED_PATH = None
        history._invalidate_cache()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_config_rejects_empty_dir_unc_and_file_scheme(self) -> None:
        # Empty output_dir must be rejected with 400
        r1 = self.client.put("/api/config", headers=HEADERS, json={"output_dir": "   "})
        self.assertEqual(r1.status_code, 400)

        # UNC path must be rejected with 400
        r2 = self.client.put("/api/config", headers=HEADERS, json={"output_dir": r"\\evil-server\share"})
        self.assertEqual(r2.status_code, 400)

        # file:// scheme in comfy_url must be rejected with 400
        r3 = self.client.put("/api/config", headers=HEADERS, json={"comfy_url": "file:///C:/Windows/win.ini"})
        self.assertEqual(r3.status_code, 400)

        # Valid http URL and local dir succeed
        r4 = self.client.put(
            "/api/config",
            headers=HEADERS,
            json={"comfy_url": "http://127.0.0.1:8188/", "output_dir": str(self._hist_dir)},
        )
        self.assertEqual(r4.status_code, 200)
        self.assertEqual(r4.json()["config"]["comfy_url"], "http://127.0.0.1:8188")

    def test_retention_confirm_counts_only_non_bookmarked_records(self) -> None:
        src = self._tmp / "sample.png"
        src.write_bytes(_img_bytes("PNG"))
        ids = []
        for i in range(4):
            rec = history.log_generation("qwen", f"p{i}", {"seed": i}, out_path=str(src))
            ids.append(rec["id"])
        # Bookmark 2 of the 4 records -> only 2 non-bookmarked records remain
        history.toggle_bookmark(ids[0])
        history.toggle_bookmark(ids[1])
        self.assertEqual(history.count_non_bookmarked(), 2)

        # Setting history_limit=2 should NOT require confirmation because only 2 non-bookmarked records exist
        r_ok = self.client.put("/api/config", headers=HEADERS, json={"history_limit": 2})
        self.assertEqual(r_ok.status_code, 200)
        self.assertFalse(r_ok.json().get("requires_confirm", False))

        # Setting history_limit=1 SHOULD require confirmation with will_delete_count == 1
        r_confirm = self.client.put("/api/config", headers=HEADERS, json={"history_limit": 1})
        self.assertEqual(r_confirm.status_code, 200)
        self.assertTrue(r_confirm.json().get("requires_confirm"))
        self.assertEqual(r_confirm.json()["will_delete_count"], 1)

    def test_jpeg_upload_is_normalized_to_valid_png(self) -> None:
        jpg = _img_bytes("JPEG", size=(80, 60))
        r = self.client.post(
            "/api/generate",
            headers=HEADERS,
            data={"params": json.dumps({"prompt": "normalize jpeg", "steps": 15})},
            files={"image": ("photo.jpg", jpg, "image/jpeg")},
        )
        self.assertEqual(r.status_code, 200)
        jid = r.json()["job_id"]
        det = self._q.get_job_detail(jid)
        staged_path = det["files"]["image"]
        self.assertTrue(staged_path.endswith(".png"))
        with Image.open(staged_path) as im:
            self.assertEqual(im.format, "PNG")
            self.assertEqual(im.size, (80, 60))

    def test_ui_settings_sanitizes_corrupt_types(self) -> None:
        r = self.client.put(
            "/api/ui-settings",
            headers=HEADERS,
            json={
                "steps": "999",
                "denoise": -5,
                "seed": "not_a_seed",
                "pills": "not_a_list",
                "sliders": ["not_a_dict"],
                "upscale_method": "4x-UltraSharp",
            },
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["steps"], 100)
        self.assertEqual(body["denoise"], 0.05)
        self.assertEqual(body["seed"], -1)
        self.assertEqual(body["pills"], [])
        self.assertEqual(body["sliders"], {})
        self.assertEqual(body["upscale_method"], "ultrasharp")

    def test_enhancer_mask_preview_does_not_leak_temp_file(self) -> None:
        img_p = self._tmp / "base.png"
        msk_p = self._tmp / "mask.png"
        img_p.write_bytes(_img_bytes("PNG", size=(2000, 1500)))
        msk_p.write_bytes(_img_bytes("PNG", size=(2000, 1500), color=(255, 255, 255)))
        leaked_tmp = Path(tempfile.gettempdir()) / "qwen_mask_preview.png"
        if leaked_tmp.is_file():
            leaked_tmp.unlink()

        captured_body = {}

        def _fake_api(_url, body=None, timeout=120):
            captured_body.update(body or {})
            return {"choices": [{"message": {"content": "```json\n{\"rewritten_prompt\": \"clean in-memory result\"}\n```"}}]}

        with mock.patch("fs.core.enhancer.ensure_sidecar"), mock.patch("fs.core.comfy.api", side_effect=_fake_api):
            res = enhancer.enhance_prompt("add warm light", image_path=str(img_p), mask_path=str(msk_p))

        self.assertEqual(res, "clean in-memory result")
        self.assertFalse(leaked_tmp.is_file())

    def test_modular_enhancer_modes_and_observed_json_parser(self) -> None:
        # 1. Context-modular system prompt selection & pill isolation
        t2i_sys = enhancer.build_enhancer_system_prompt(has_image=False, mode="rich")
        self.assertIn("Text-to-Image mode", t2i_sys)
        self.assertIn("Style (Rich)", t2i_sys)
        self.assertNotIn("Mask boundary", t2i_sys)
        self.assertNotIn('"observed"', t2i_sys)

        mask_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            has_mask=True,
            has_refs=True,
            mode="strict",
            instruction="wearing bikini top and bikini bottom, no other clothes",
        )
        bal_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            mode="balanced",
            instruction="replace all her clothes with a matte black string bikini",
        )
        rich_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            mode="rich",
            instruction="change jacket to linen top",
        )
        nudity_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            mode="strict",
            instruction="naked",
            infer_breast_size=True,
        )
        nudity_no_size_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            mode="strict",
            instruction="naked",
            infer_breast_size=False,
        )
        uk_nudity_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            mode="balanced",
            instruction="роздягни",
        )
        self.assertIn("Style (Strict)", mask_sys)
        self.assertIn("Mask boundary", mask_sys)
        self.assertIn("Visual references", mask_sys)
        self.assertIn('"observed"', mask_sys)
        self.assertIn("NEVER lock or add unrequested preservation claims", mask_sys)
        self.assertIn("NEVER write 'nude'", mask_sys)
        self.assertNotIn("Nudity / clothing removal:", mask_sys)
        self.assertNotIn("Nudity / clothing removal:", bal_sys)
        self.assertIn("Nudity / clothing removal:", nudity_sys)
        self.assertIn("Inspect the visible chest contour", nudity_sys)
        self.assertIn("Do NOT state a specific breast size", nudity_no_size_sys)
        self.assertIn("Nudity / clothing removal:", uk_nudity_sys)

        from fs.core import pipeline as _pl
        s_defs = [{"id": "sb", "label": "Breast Size", "cat": "Breasts", "min": -2, "max": 2, "step": 1, "default": 0, "steps": {"-1": "smaller breasts", "1": "larger breasts"}, "hidden": False}]
        self.assertFalse(_pl._has_active_breast_slider(s_defs, {"sb": 0}))
        self.assertTrue(_pl._has_active_breast_slider(s_defs, {"sb": -1}))
        self.assertNotIn("If the instruction is empty", mask_sys)
        ex1_strict = json.loads(mask_sys.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        ex1_bal = json.loads(bal_sys.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        ex1_rich = json.loads(rich_sys.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        self.assertNotEqual(ex1_strict["prompt"], ex1_bal["prompt"])
        self.assertNotEqual(ex1_bal["prompt"], ex1_rich["prompt"])
        for ex1 in (ex1_strict, ex1_bal, ex1_rich):
            self.assertNotIn("fully nude", ex1["prompt"].lower())
            self.assertNotIn("swimwear", ex1["prompt"].lower())
            self.assertNotIn("bikini", ex1["prompt"].lower())
        self.assertGreater(len(ex1_rich["prompt"]), len(ex1_bal["prompt"]))
        self.assertGreater(len(ex1_bal["prompt"]), len(ex1_strict["prompt"]))
        ex2_json = json.loads(mask_sys.split("Example 2:\n", 1)[1])
        self.assertNotIn("grey hoodie", ex2_json["prompt"])

        # Nudity instructions get tailored anatomy + size Example 1 without bikini contamination
        n_bal = enhancer.build_enhancer_system_prompt(has_image=True, mode="balanced", instruction="naked", infer_breast_size=True)
        n_rich = enhancer.build_enhancer_system_prompt(has_image=True, mode="rich", instruction="naked", infer_breast_size=True)
        ex1_n_strict = json.loads(nudity_sys.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        ex1_n_no_size = json.loads(nudity_no_size_sys.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        ex1_n_bal = json.loads(n_bal.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        ex1_n_rich = json.loads(n_rich.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        for nex in (ex1_n_strict, ex1_n_bal, ex1_n_rich):
            self.assertIn("fully nude", nex["prompt"])
            self.assertIn("nipples", nex["prompt"])
            self.assertIn("medium-full", nex["prompt"])
            self.assertNotIn("bikini", nex["prompt"].lower())
        self.assertIn("fully nude", ex1_n_no_size["prompt"])
        self.assertIn("nipples", ex1_n_no_size["prompt"])
        self.assertNotIn("medium-full", ex1_n_no_size["prompt"])
        self.assertGreater(len(ex1_n_rich["prompt"]), len(ex1_n_bal["prompt"]))
        self.assertGreater(len(ex1_n_bal["prompt"]), len(ex1_n_strict["prompt"]))

        # 2. JSON {observed, prompt} parser + malformed/truncated JSON fallbacks + plain text fallback
        self.assertEqual(
            enhancer._parse_enhancer_output('{"observed": "tanned muddy skin", "prompt": "remove top seamlessly"}'),
            "remove top seamlessly",
        )
        self.assertEqual(
            enhancer._parse_enhancer_output('{"observed": "mud", "prompt": "clean edit with \\"quotes\\""'),
            'clean edit with "quotes"',
        )
        self.assertEqual(
            enhancer._parse_enhancer_output('{"observed": "mud", "prompt": "Remove only the top, leaving her upper body'),
            "Remove only the top, leaving her upper body",
        )
        self.assertEqual(enhancer._parse_enhancer_output('{"observed": "tanned muddy skin'), "")
        self.assertEqual(enhancer._parse_enhancer_output('{"observed": "tanned muddy skin", "prompt": ""}'), "")
        self.assertEqual(
            enhancer._parse_enhancer_output("<think>hmm</think>Plain English prompt."),
            "Plain English prompt.",
        )

        # 3. Empty prompt raises ValueError before touching sidecar; truncated JSON triggers retry
        with mock.patch("fs.core.enhancer.ensure_sidecar") as m_sidecar:
            with self.assertRaises(ValueError):
                enhancer.enhance_prompt("   ")
            m_sidecar.assert_not_called()

        responses = iter(
            [
                {"choices": [{"message": {"content": '{"observed": "truncated before prompt'}}]},
                {"choices": [{"message": {"content": '{"observed": "portrait", "prompt": "retried valid prompt"}'}}]},
            ]
        )
        with mock.patch("fs.core.enhancer.ensure_sidecar"), mock.patch(
            "fs.core.comfy.api", side_effect=lambda *_a, **_kw: next(responses)
        ) as m_api:
            out = enhancer.enhance_prompt("blur background")
        self.assertEqual(out, "retried valid prompt")
        self.assertEqual(m_api.call_count, 2)

    def test_library_search_by_prompt_and_seed(self) -> None:
        out1 = self._tmp / "o1.png"
        out2 = self._tmp / "o2.png"
        out1.write_bytes(_img_bytes("PNG"))
        out2.write_bytes(_img_bytes("PNG"))
        history.log_generation(
            tab="qwen",
            prompt="neon cyberpunk alley at night",
            prompt_raw="cyberpunk alley",
            params={"seed": 11122, "model": "uc_int8"},
            out_path=str(out1),
        )
        history.log_generation(
            tab="qwen",
            prompt="warm sunlit meadow portrait",
            prompt_raw="sunlit meadow",
            params={"seed": 77742, "model": "uc_int8"},
            out_path=str(out2),
        )
        r1 = self.client.get("/api/library?q=cyberpunk", headers=HEADERS)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["total"], 1)
        self.assertIn("cyberpunk", r1.json()["items"][0]["prompt_raw"].lower())

        r2 = self.client.get("/api/library?q=77742", headers=HEADERS)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["total"], 1)
        self.assertIn("meadow", r2.json()["items"][0]["prompt_raw"].lower())

    def test_config_blocks_output_dir_change_while_queue_active(self) -> None:
        self._q.enqueue({"prompt": "queued test job", "auto_enhance": False})
        other_dir = str(self._tmp / "other_history")
        r = self.client.put(
            "/api/config",
            headers=HEADERS,
            json={"output_dir": other_dir},
        )
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json().get("error"), "queue_active")

    def test_prepare_masked_qwen_crop_aligns_bottom_edge_to_multiple_of_32(self) -> None:
        from PIL import Image, ImageDraw
        from fs.core import pipeline

        img_p = self._tmp / "wide_odd_h.png"
        msk_p = self._tmp / "wide_odd_mask.png"
        Image.new("RGB", (640, 429), (120, 120, 120)).save(img_p, "PNG")
        msk = Image.new("L", (640, 429), 0)
        ImageDraw.Draw(msk).rectangle((220, 320, 340, 428), fill=255)
        msk.save(msk_p, "PNG")

        ctx = pipeline.prepare_masked_qwen_crop(
            str(img_p),
            str(msk_p),
            resolution="1024",
            upscale=True,
            work_dir=self._tmp,
        )
        self.assertIsNotNone(ctx)
        x0, y0, x1, y1 = ctx["crop_box"]
        self.assertEqual((x1 - x0) % 32, 0)
        self.assertEqual((y1 - y0) % 32, 0)
        self.assertGreaterEqual(x1 - x0, 256)
        self.assertGreaterEqual(y1 - y0, 256)


if __name__ == "__main__":
    unittest.main()
