# -*- coding: utf-8 -*-
"""Regression tests for pre-release audit fixes across backend, security, and API."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fs.api import routes_edit, routes_system
from fs.core import aspect, comfy, config, models_manager, pipeline, sam_wand


class TestPrereleaseAuditFixes(unittest.TestCase):
    def test_comfy_open_url_bypasses_proxy_for_loopback_and_honors_patch(self) -> None:
        sentinel = object()
        with mock.patch.object(comfy._LOOPBACK_OPENER, "open", return_value=sentinel) as mock_loop, \
             mock.patch("urllib.request.urlopen", return_value=object()):
            # Because urlopen is patched above, open_url delegates to patched urlopen.
            res = comfy.open_url("http://127.0.0.1:8188/system_stats", timeout=2.0)
            self.assertIsNot(res, sentinel)
            mock_loop.assert_not_called()

        # Without urlopen patched, loopback URL uses _LOOPBACK_OPENER directly.
        with mock.patch.object(comfy._LOOPBACK_OPENER, "open", return_value=sentinel) as mock_loop:
            res = comfy.open_url("http://127.0.0.1:8188/system_stats", timeout=2.0)
            self.assertIs(res, sentinel)
            mock_loop.assert_called_once()
            res2 = comfy.open_url("http://localhost:8081/health", timeout=2.0)
            self.assertIs(res2, sentinel)
            self.assertEqual(mock_loop.call_count, 2)

    def test_pipeline_check_and_finish_structured_error_vs_interrupt(self) -> None:
        ctx = {"prompt_id": "pid-1"}

        # "uninterrupted" inside current_inputs must NOT be misclassified as interrupt
        entry_err = {
            "status": {
                "status_str": "error",
                "messages": [
                    [
                        "execution_error",
                        {
                            "node_type": "KSampler",
                            "exception_message": "boom",
                            "current_inputs": {"prompt": "uninterrupted sunlight"},
                        },
                    ]
                ],
            }
        }
        with self.assertRaises(RuntimeError) as cm:
            pipeline.check_and_finish(ctx, history_entry=entry_err)
        self.assertIn("KSampler: boom", str(cm.exception))

        # Structured execution_interrupted message MUST raise JobInterruptedError
        entry_int = {
            "status": {
                "status_str": "error",
                "messages": [["execution_interrupted", {"prompt_id": "pid-1"}]],
            }
        }
        with self.assertRaises(pipeline.JobInterruptedError):
            pipeline.check_and_finish(ctx, history_entry=entry_int)

    def test_pipeline_format_comfy_error_winerror_1455_and_missing_node(self) -> None:
        msg_pf = pipeline.format_comfy_error("OSError: [WinError 1455] The paging file is too small")
        self.assertIn("pagefile", msg_pf.lower())

        msg_node = pipeline.format_comfy_error("Cannot execute because node CustomFooBar does not exist")
        self.assertIn("CustomFooBar", msg_node)
        self.assertNotIn("Qwen 2.1", msg_node)

    def test_delete_sam2_variant_blocks_when_loading_or_active(self) -> None:
        with mock.patch.object(sam_wand, "_loading", True), \
             mock.patch.object(sam_wand, "_active_ops", 0):
            with self.assertRaises(models_manager.DownloadConflictError):
                models_manager.delete_sam2_variant("sam2.1-tiny")

        with mock.patch.object(sam_wand, "_loading", False), \
             mock.patch.object(sam_wand, "_active_ops", 1):
            with self.assertRaises(models_manager.DownloadConflictError):
                models_manager.delete_sam2_variant("sam2.1-tiny")

    def test_sam_wand_encode_image_cache_hit_reschedules_idle_unload(self) -> None:
        with sam_wand._session_lock:
            gen = sam_wand._session_gen
        key = "test-cache-hit-key"
        with sam_wand._cache_lock:
            sam_wand._emb_cache[key] = (512, 512, gen, (None, None, None))
        try:
            with mock.patch.object(sam_wand, "_schedule_idle_unload_locked") as mock_sched:
                out = sam_wand.encode_image(b"", key)
            self.assertTrue(out["cached"])
            mock_sched.assert_called_once()
        finally:
            with sam_wand._cache_lock:
                sam_wand._emb_cache.pop(key, None)

    def test_config_save_ui_settings_recovers_corrupt_file_and_raises_on_lock(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fs_cfg_corrupt_") as tmp:
            ui_path = Path(tmp) / "ui_settings_v2.json"
            ui_path.write_text("{bad json", encoding="utf-8")
            with mock.patch.object(config, "UI_SETTINGS_V2_PATH", ui_path):
                saved = config.save_ui_settings({"steps": 30})
            self.assertEqual(saved["steps"], 30)
            self.assertTrue(ui_path.with_suffix(ui_path.suffix + ".bak").is_file() or (Path(tmp) / "ui_settings_v2.json.bak").is_file())
            self.assertEqual(json.loads(ui_path.read_text(encoding="utf-8"))["steps"], 30)

            with mock.patch.object(config, "UI_SETTINGS_V2_PATH", ui_path), \
                 mock.patch.object(config, "_read_json_checked_reason", return_value=(None, False, "locked")):
                with self.assertRaises(OSError):
                    config.save_ui_settings({"steps": 12})

    def test_config_reload_preserves_cache_and_validates_extra_args_and_locale(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fs_cfg_misc_") as tmp:
            cfg_path = Path(tmp) / "app_config.json"
            cfg_path.write_text('{"comfy_url": "http://127.0.0.1:8188"}', encoding="utf-8")
            with mock.patch.object(config, "APP_CONFIG_PATH", cfg_path), \
                 mock.patch.object(config, "_CONFIG_CACHE", {"comfy_url": "http://127.0.0.1:9999"}), \
                 mock.patch.object(config, "_read_json_checked", return_value=({}, False)):
                res = config.reload_config()
            self.assertEqual(res["comfy_url"], "http://127.0.0.1:9999")

        with self.assertRaises(ValueError):
            config._validate_extra_args("--foo\x00bar")
        with self.assertRaises(ValueError):
            config._validate_extra_args("--foo\x1bbar")

        with tempfile.TemporaryDirectory(prefix="fs_cfg_loc_") as tmp:
            ui_path = Path(tmp) / "ui_settings_v2.json"
            ui_path.write_text('{"locale": "uk", "steps": 40}', encoding="utf-8")
            with mock.patch.object(config, "UI_SETTINGS_V2_PATH", ui_path):
                reset = config.reset_ui_settings()
            self.assertEqual(reset.get("locale"), "uk")

    def test_aspect_half_up_rounding_parity_with_js(self) -> None:
        # 720 / 32 = 22.5 -> half-up rounds to 23 -> 23 * 32 = 736 (matches JS Math.round)
        self.assertEqual(aspect._round_half_up(720 / 32) * 32, 736)
        self.assertEqual(aspect.normalize_custom_side(720), 736)

    def test_sanitize_diagnostics_text_redacts_tokens_and_usernames(self) -> None:
        hf_dummy = "hf_" + "a" * 30
        civ_dummy = "civ_" + "987654321"
        raw = (
            "Authorization: Bearer super_secret_token_123\n"
            f"HF_TOKEN={hf_dummy}\n"
            f"CIVITAI_TOKEN={civ_dummy}\n"
            "Path: C:\\Users\\Demo\\AppData\\Local\\NoFrameStudio\n"
        )
        masked = routes_system.sanitize_diagnostics_text(raw)
        self.assertNotIn("super_secret_token_123", masked)
        self.assertNotIn(hf_dummy, masked)
        self.assertNotIn(civ_dummy, masked)
        self.assertNotIn("\\Demo\\", masked)
        self.assertIn("C:\\Users\\<USER>\\AppData", masked)

    def test_get_queue_media_rejects_outside_staging_root(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fs_stage_test_") as tmp:
            staging = Path(tmp) / "staging"
            staging.mkdir()
            outside = Path(tmp) / "secret.png"
            outside.write_bytes(b"\x89PNG\r\n\x1a\n")
            fake_q = mock.MagicMock()
            fake_q._staging_root = str(staging)
            fake_q.get_job_detail.return_value = {"files": {"image": str(outside)}}
            with mock.patch.object(routes_edit.queue_core, "get_queue", return_value=fake_q):
                resp = routes_edit.get_queue_media("job-1", "image")
            self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()
