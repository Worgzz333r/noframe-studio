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


if __name__ == "__main__":
    unittest.main()
