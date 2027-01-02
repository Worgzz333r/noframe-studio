# -*- coding: utf-8 -*-
"""Regression tests for Module 1 audit fixes (#1-#11)."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from fs.api.app import app
from fs.core import comfy, enhancer, pipeline, queue as queue_mod, sam_wand

HEADERS = {"Origin": "http://127.0.0.1:7870", "Host": "127.0.0.1:7870"}


def _write_png(path: Path, size: tuple[int, int] = (64, 64), color: tuple[int, int, int] = (120, 140, 160), mode: str = "RGB") -> Path:
    Image.new(mode, size, color).save(path, format="PNG")
    return path


class TestModule1AuditFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp_dir.name)
        self.q = queue_mod.JobQueue(
            jobs_file=self.tmp / "fs_jobs.json",
            staging_root=self.tmp / "staging",
            ws_factory=lambda _u, _t: None,
            poll_interval=0.01,
        )

    def tearDown(self) -> None:
        self.q.stop(timeout=2.0)
        sam_wand.reset_sessions()
        self._tmp_dir.cleanup()

    # #1: cancel ComfyUI prompt on fatal monitoring error, not on JobInterruptedError
    def test_execute_current_job_cancels_prompt_only_on_non_interrupt_error(self) -> None:
        job_err = {
            "job_id": "j_err",
            "status": "running",
            "params": {},
            "files": {},
            "ctx": {"prompt_id": "pid_fail", "client_id": "c1"},
        }
        self.q._current = job_err
        with (
            mock.patch.object(self.q, "_monitor_until_done", side_effect=RuntimeError("boom")),
            mock.patch.object(self.q, "_cancel_comfy_prompt") as m_cancel,
        ):
            self.q._execute_current_job(job_err)
        m_cancel.assert_called_once_with("pid_fail")

        job_int = {
            "job_id": "j_int",
            "status": "running",
            "params": {},
            "files": {},
            "ctx": {"prompt_id": "pid_int", "client_id": "c1"},
        }
        self.q._current = job_int
        with (
            mock.patch.object(self.q, "_monitor_until_done", side_effect=pipeline.JobInterruptedError("stop")),
            mock.patch.object(self.q, "_cancel_comfy_prompt") as m_cancel2,
        ):
            self.q._execute_current_job(job_int)
        m_cancel2.assert_not_called()

    # #1: get_history timeout tolerated while prompt is in ComfyUI queue, capped by _MAX_QUEUED_HISTORY_TIMEOUTS
    def test_monitor_tolerates_history_timeout_while_prompt_queued_with_cap(self) -> None:
        ctx = {"prompt_id": "pid_slow", "client_id": "c1"}
        calls = {"n": 0}

        def _slow_then_ok(_ctx, timeout=8.0):
            calls["n"] += 1
            if calls["n"] <= 5:
                raise urllib.error.URLError(TimeoutError("timed out"))
            return {"gen_id": "g_ok", "rec": {"id": "g_ok"}}

        with (
            mock.patch.object(pipeline, "check_and_finish", side_effect=_slow_then_ok),
            mock.patch.object(comfy, "get_comfy_queue", return_value={"queue_running": [[0, "pid_slow"]], "queue_pending": []}),
        ):
            res = self.q._monitor_until_done(ctx, None, was_recovered=False)
        self.assertEqual(res["gen_id"], "g_ok")
        self.assertEqual(self.q._phase, "Waiting for ComfyUI")

        # Cap reached -> RuntimeError
        with (
            mock.patch.object(pipeline, "check_and_finish", side_effect=TimeoutError("timed out")),
            mock.patch.object(comfy, "get_comfy_queue", return_value={"queue_running": [[0, "pid_slow"]], "queue_pending": []}),
        ):
            with self.assertRaisesRegex(RuntimeError, "stopped responding"):
                self.q._monitor_until_done(ctx, None, was_recovered=False)

        # /queue also unreachable -> fails after 4 attempts
        queue_calls = {"n": 0}

        def _fail_q(timeout=3.0):
            queue_calls["n"] += 1
            raise urllib.error.URLError("refused")

        with (
            mock.patch.object(pipeline, "check_and_finish", side_effect=TimeoutError("timed out")),
            mock.patch.object(comfy, "get_comfy_queue", side_effect=_fail_q),
        ):
            with self.assertRaisesRegex(RuntimeError, "stopped responding"):
                self.q._monitor_until_done(ctx, None, was_recovered=False)
        self.assertEqual(queue_calls["n"], 4)

    # #2: check_and_finish fallbacks preserve mask + geometry (or fail explicitly if assets are missing)
    def test_check_and_finish_postprocess_fallbacks_log_render(self) -> None:
        out_dl = _write_png(self.tmp / "out.png", (64, 64), (200, 100, 50))
        work_im = _write_png(self.tmp / "work.png", (128, 128), (10, 20, 30))
        crop_mask_im = Image.new("L", (64, 64), 0)
        crop_mask_im.paste(255, (16, 16, 48, 48))
        crop_mask_p = self.tmp / "crop_mask.png"
        crop_mask_im.save(crop_mask_p, format="PNG")
        entry = {"status": {"status_str": "success", "completed": True}, "outputs": {"23": {"images": [{"filename": "a.png"}]}}}
        ctx_crop = {
            "prompt_id": "pid_crop",
            "job_id": "j_crop",
            "prompt": "p",
            "crop_ctx": {
                "work_image_path": str(work_im),
                "crop_mask_path": str(crop_mask_p),
                "crop_box": [0, 0, 64, 64],
            },
            "log": {},
        }
        captured: dict[str, str] = {}

        def _fake_log(**kw):
            captured["out_path"] = kw["out_path"]
            with Image.open(kw["out_path"]) as im:
                captured["size"] = im.size
                captured["corner"] = im.getpixel((120, 120))
            return {"id": "gen_crop"}

        with (
            mock.patch.object(comfy, "grab_image", return_value=str(out_dl)),
            mock.patch.object(pipeline, "apply_crop_stitch", side_effect=MemoryError("oom")),
            mock.patch.object(pipeline.history_core, "get_finalized_generation", return_value=None),
            mock.patch.object(pipeline.history_core, "log_generation", side_effect=_fake_log),
        ):
            res = pipeline.check_and_finish(ctx_crop, history_entry=entry)
        self.assertEqual(res["gen_id"], "gen_crop")
        self.assertEqual(captured["size"], (128, 128))
        self.assertEqual(captured["corner"], (10, 20, 30))
        self.assertNotEqual(captured["out_path"], str(out_dl))

        # composite OOM fallback preserves mask + full (128, 128) geometry via lightweight PIL composite
        out_dl2 = _write_png(self.tmp / "out2.png", (64, 64), (10, 200, 30))
        full_mask_im = Image.new("L", (128, 128), 0)
        full_mask_im.paste(255, (40, 40, 88, 88))
        full_mask_p = self.tmp / "full_mask.png"
        full_mask_im.save(full_mask_p, format="PNG")
        ctx_comp = {
            "prompt_id": "pid_comp",
            "job_id": "j_comp",
            "prompt": "p",
            "composite_ctx": {"orig_path": str(work_im), "mask_path": str(full_mask_p)},
            "log": {},
        }
        captured2: dict[str, object] = {}

        def _fake_log2(**kw):
            captured2["out_path"] = kw["out_path"]
            with Image.open(kw["out_path"]) as im:
                captured2["size"] = im.size
                captured2["corner"] = im.getpixel((4, 4))
            return {"id": "gen_comp"}

        with (
            mock.patch.object(comfy, "grab_image", return_value=str(out_dl2)),
            mock.patch.object(pipeline, "apply_masked_composite", side_effect=MemoryError("oom")),
            mock.patch.object(pipeline.history_core, "get_finalized_generation", return_value=None),
            mock.patch.object(pipeline.history_core, "log_generation", side_effect=_fake_log2),
        ):
            res2 = pipeline.check_and_finish(ctx_comp, history_entry=entry)
        self.assertEqual(res2["gen_id"], "gen_comp")
        # Without up_size, _fallback_masked_composite keeps the render's downscaled aspect size (64x64)
        self.assertEqual(captured2["size"], (64, 64))
        self.assertEqual(captured2["corner"], (10, 20, 30))
        self.assertNotEqual(captured2["out_path"], str(out_dl2))

        # Missing staged mask must raise RuntimeError instead of logging raw render
        out_dl3 = _write_png(self.tmp / "out3.png", (64, 64), (10, 200, 30))
        ctx_bad = {
            "prompt_id": "pid_bad",
            "job_id": "j_bad",
            "prompt": "p",
            "crop_ctx": {"work_image_path": str(work_im), "crop_box": [0, 0, 64, 64]},
            "log": {},
        }
        with (
            mock.patch.object(comfy, "grab_image", return_value=str(out_dl3)),
            mock.patch.object(pipeline.history_core, "get_finalized_generation", return_value=None),
            self.assertRaises(RuntimeError),
        ):
            pipeline.check_and_finish(ctx_bad, history_entry=entry)

    # #2: bbox path in apply_masked_composite (>4 MP) and threshold branch in _composite_masked_seamless
    def test_apply_masked_composite_bbox_and_large_threshold(self) -> None:
        orig = _write_png(self.tmp / "big_orig.png", (2200, 2000), (40, 50, 60))
        rend = _write_png(self.tmp / "big_rend.png", (1000, 909), (200, 120, 80))
        mask_im = Image.new("L", (2200, 2000), 0)
        mask_im.paste(255, (901, 903, 1101, 1103))
        mask_p = self.tmp / "big_mask.png"
        mask_im.save(mask_p, format="PNG")

        with mock.patch.object(pipeline, "_composite_masked_seamless", wraps=pipeline._composite_masked_seamless) as m_cmp:
            out_p = pipeline.apply_masked_composite(
                str(rend),
                {"orig_path": str(orig), "mask_path": str(mask_p), "up_size": [2200, 2000], "feathering": 4.0},
                out_dir=self.tmp,
            )
        self.assertEqual(m_cmp.call_count, 1)
        crop_orig_arg = m_cmp.call_args.args[0]
        crop_rend_arg = m_cmp.call_args.args[1]
        self.assertEqual(crop_rend_arg.size, crop_orig_arg.size)
        self.assertLess(crop_orig_arg.width * crop_orig_arg.height, 2200 * 2000 * 0.85)
        self.assertEqual(m_cmp.call_args.kwargs.get("ref_max_side"), 2200)
        with Image.open(out_p) as out_im:
            self.assertEqual(out_im.size, (2200, 2000))
            self.assertEqual(out_im.getpixel((10, 10)), (40, 50, 60))
            self.assertEqual(out_im.getpixel((1000, 1000)), (200, 120, 80))

        # Threshold branch (> _MAX_LAPLACIAN_PIXELS) uses zero-float32 Image.composite
        with (
            mock.patch.object(pipeline, "_MAX_LAPLACIAN_PIXELS", 1000),
            mock.patch.object(pipeline, "_laplacian_pyramid_blend") as m_lap,
        ):
            small_orig = Image.new("RGB", (64, 64), (20, 30, 40))
            small_rend = Image.new("RGB", (64, 64), (200, 190, 180))
            small_mask = Image.new("L", (64, 64), 0)
            small_mask.paste(255, (16, 16, 48, 48))
            blended = pipeline._composite_masked_seamless(small_orig, small_rend, small_mask)
        m_lap.assert_not_called()
        self.assertEqual(blended.size, (64, 64))

    # #3: preserve_final=True keeps verbatim even if base==final; batch cache without preserve_final still appends pills
    def test_preserve_final_vs_batch_cache(self) -> None:
        pills = [{"id": "p1", "text": "new pill text"}]
        with (
            mock.patch.object(pipeline.pills_mod, "load", return_value=pills),
            mock.patch.object(pipeline.sliders_mod, "load", return_value=[]),
            mock.patch.object(pipeline.comfy, "build_qwen_workflow") as m_wf,
            mock.patch.object(pipeline.comfy, "submit_prompt", return_value={"prompt_id": "pid_p3"}),
        ):
            pipeline.prepare_and_submit({
                "params": {
                    "final_prompt": "old verbatim text",
                    "base_prompt": "old verbatim text",
                    "pills": ["p1"],
                    "preserve_final": True,
                    "auto_enhance": False,
                }
            })
            self.assertEqual(m_wf.call_args.kwargs["prompt"], "old verbatim text")

            pipeline.prepare_and_submit({
                "params": {
                    "final_prompt": "cached base",
                    "base_prompt": "cached base",
                    "pills": ["p1"],
                    "auto_enhance": True,
                }
            })
            self.assertEqual(m_wf.call_args.kwargs["prompt"], "cached base, new pill text")

    # #4: expand_ref_tokens leaves missing slots literal
    def test_expand_ref_tokens_keeps_missing_slots_literal(self) -> None:
        base = _write_png(self.tmp / "b.png")
        ref3 = _write_png(self.tmp / "r3.png")
        self.assertEqual(
            pipeline.expand_ref_tokens(
                "Use #ref2 with #base and #ref3",
                image_path=str(base),
                ref2_path=None,
                ref3_path=str(ref3),
            ),
            "Use #ref2 with Image 1 and Image 2",
        )
        self.assertEqual(
            pipeline.expand_ref_tokens("Keep #ref1 and #ref2 in t2i"),
            "Keep #ref1 and #ref2 in t2i",
        )

    # #5: freeze recovered prompt on requeue in both paths
    def test_requeue_freezes_recovered_prompt(self) -> None:
        job = {
            "job_id": "j_rec",
            "status": "running",
            "params": {"prompt": "raw instruction", "auto_enhance": True},
            "files": {},
            "ctx": {"prompt_id": "pid_old", "prompt": "enhanced prompt, pill", "log": {"base_prompt": "enhanced prompt"}},
        }
        self.q._current = job
        with mock.patch.object(self.q, "_monitor_until_done", side_effect=queue_mod._RequeueRecoveredJobError("gone")):
            self.q._execute_current_job(job)
        self.assertEqual(len(self.q._items), 1)
        p = self.q._items[0]["params"]
        self.assertEqual(p["final_prompt"], "enhanced prompt, pill")
        self.assertEqual(p["base_prompt"], "enhanced prompt")
        self.assertIs(p["preserve_final"], True)

        job2 = {
            "job_id": "j_rec2",
            "status": "running",
            "params": {"prompt": "raw 2", "auto_enhance": True},
            "files": {},
            "ctx": {"prompt_id": "pid_old2", "prompt": "resolved 2", "log": {"base_prompt": ""}},
        }
        self.q._current = job2
        self.q._save_unlocked()
        with (
            mock.patch.object(comfy, "get_history", return_value={}),
            mock.patch.object(comfy, "get_comfy_queue", return_value={"queue_running": [], "queue_pending": []}),
        ):
            summary = self.q.recover_on_start(already_loaded=True)
        self.assertEqual(summary["requeued"], 1)
        p2 = self.q._items[0]["params"]
        self.assertEqual(p2["final_prompt"], "resolved 2")
        self.assertEqual(p2["base_prompt"], "")
        self.assertIs(p2["preserve_final"], True)

    # #6: strict bool validation in _sanitize_job_params and _safe_bool
    def test_boolean_validation_and_safe_bool(self) -> None:
        for key in ("upscale", "auto_enhance", "mask_crop", "preserve_final"):
            for bad in ("false", "0", 1, "true"):
                with self.assertRaises(ValueError):
                    queue_mod._sanitize_job_params({key: bad})
            self.assertIs(queue_mod._sanitize_job_params({key: False})[key], False)
            self.assertIs(queue_mod._sanitize_job_params({key: True})[key], True)
        self.assertFalse(pipeline._safe_bool("false", True))
        self.assertFalse(pipeline._safe_bool("0", True))
        self.assertTrue(pipeline._safe_bool("true", False))
        self.assertTrue(pipeline._safe_bool("1", False))

    # #7: POST /api/generate strips client-supplied _batch_id when batch_count=1
    def test_post_generate_strips_client_batch_id(self) -> None:
        client = TestClient(app)
        seen: list[dict] = []

        def _fake_enqueue_batch(batch, file_bytes=None):
            seen.extend(batch)
            return [{"job_id": "j1", "position": 1}]

        with mock.patch.object(queue_mod.get_queue(), "enqueue_batch", side_effect=_fake_enqueue_batch):
            resp = client.post(
                "/api/generate",
                headers=HEADERS,
                data={"params": json.dumps({"prompt": "hi", "batch_count": 1, "_batch_id": "attacker_id"})},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("_batch_id", seen[0])

    # #8: _cleanup_staging refuses outside paths and root itself
    def test_cleanup_staging_blocks_outside_and_root(self) -> None:
        outside = self.tmp / "outside_dir"
        outside.mkdir()
        sentinel = outside / "keep.txt"
        sentinel.write_text("safe", encoding="utf-8")
        root = self.q._staging_root
        root.mkdir(parents=True, exist_ok=True)
        root_file = root / "keep_root.txt"
        root_file.write_text("safe", encoding="utf-8")

        self.q._cleanup_staging({"staging_dir": str(outside)})
        self.q._cleanup_staging({"staging_dir": str(root)})
        self.assertTrue(sentinel.is_file())
        self.assertTrue(root_file.is_file())

    # #9: SAM grace period, _pending_unload reset in segment_prompt, non-blocking _ensure_sessions
    def test_sam_wand_grace_pending_and_lockfree_load(self) -> None:
        sam_wand.reset_sessions()
        sam_wand._encoder_sess = object()
        sam_wand._decoder_sess = object()
        sam_wand._active_ops = 0
        sam_wand._last_used_at = time.monotonic()
        with mock.patch.object(sam_wand.config, "sam_auto_unload", return_value=True):
            self.assertFalse(sam_wand.unload_if_unused(min_idle_s=30.0))
            self.assertTrue(sam_wand.is_sam_loaded())
            sam_wand._last_used_at = time.monotonic() - 35.0
            self.assertTrue(sam_wand.unload_if_unused(min_idle_s=30.0))
            self.assertFalse(sam_wand.is_sam_loaded())

        # segment_prompt clears _pending_unload even when sam_auto_unload() is False
        class _FakeDec:
            def run(self, _out, _feed):
                sam_wand._pending_unload = True
                return (
                    np.array([[[0.9, 0.8, 0.7]]], dtype=np.float32),
                    np.zeros((1, 1, 3, 256, 256), dtype=np.float32),
                    None,
                )

        sam_wand._encoder_sess = object()
        sam_wand._decoder_sess = _FakeDec()
        with sam_wand._cache_lock:
            sam_wand._emb_cache["k1"] = (64, 64, sam_wand._session_gen, (np.zeros((1, 1)),) * 3)
        with mock.patch.object(sam_wand.config, "sam_auto_unload", return_value=False):
            sam_wand.segment_prompt("k1", points=[(10, 10, 1)])
        self.assertFalse(sam_wand._pending_unload)

        # _ensure_sessions must NOT hold _session_lock during InferenceSession construction
        sam_wand.reset_sessions()
        entered = threading.Event()
        release = threading.Event()
        lock_acquired_during_load = {"ok": False}

        class _FakeOpts:
            graph_optimization_level = None

        class _FakeOrt(types.SimpleNamespace):
            class GraphOptimizationLevel:
                ORT_ENABLE_ALL = 1

            @staticmethod
            def SessionOptions():
                return _FakeOpts()

            @staticmethod
            def InferenceSession(_path, sess_options=None, providers=None):
                entered.set()
                release.wait(timeout=2.0)
                return object()

        def _probe_lock():
            if entered.wait(timeout=2.0):
                acquired = sam_wand._session_lock.acquire(timeout=1.0)
                lock_acquired_during_load["ok"] = acquired
                if acquired:
                    sam_wand._session_lock.release()
                release.set()

        fake_dir = self.tmp / "sam_fake"
        (fake_dir / "onnx").mkdir(parents=True)
        with (
            mock.patch.dict(sys.modules, {"onnxruntime": _FakeOrt()}),
            mock.patch.object(sam_wand, "_resolve_model_dir", return_value=("sam2.1-tiny", fake_dir)),
        ):
            probe = threading.Thread(target=_probe_lock)
            probe.start()
            sam_wand._ensure_sessions()
            probe.join(timeout=2.0)
        self.assertTrue(lock_acquired_during_load["ok"])

        # Mid-load reset_sessions() discards stale sessions
        sam_wand.reset_sessions()
        entered2 = threading.Event()
        release2 = threading.Event()

        class _FakeOrt2(_FakeOrt):
            @staticmethod
            def InferenceSession(_path, sess_options=None, providers=None):
                entered2.set()
                release2.wait(timeout=2.0)
                return object()

        def _reset_mid_load():
            if entered2.wait(timeout=2.0):
                sam_wand.reset_sessions()
                release2.set()

        with (
            mock.patch.dict(sys.modules, {"onnxruntime": _FakeOrt2()}),
            mock.patch.object(sam_wand, "_resolve_model_dir", return_value=("sam2.1-tiny", fake_dir)),
        ):
            t_reset = threading.Thread(target=_reset_mid_load)
            t_reset.start()
            with self.assertRaisesRegex(RuntimeError, "changed during loading"):
                sam_wand._ensure_sessions()
            t_reset.join(timeout=2.0)
        self.assertFalse(sam_wand.is_sam_loaded())

    # #9: encode_image cache hit updates _last_used_at without nesting _session_lock inside _cache_lock
    def test_sam_encode_cache_hit_no_lock_inversion(self) -> None:
        sam_wand.reset_sessions()
        with sam_wand._cache_lock:
            sam_wand._emb_cache["cached_k"] = (64, 64, sam_wand._session_gen, (np.zeros((1, 1)),) * 3)
        sam_wand._last_used_at = 0.0

        orig_session_lock = sam_wand._session_lock
        lock_order_ok = {"ok": True}

        class _CheckingLock:
            def __enter__(self):
                # _cache_lock must NOT be held when acquiring _session_lock
                if sam_wand._cache_lock.locked():
                    lock_order_ok["ok"] = False
                orig_session_lock.acquire()
                return self

            def __exit__(self, *args):
                orig_session_lock.release()

        with mock.patch.object(sam_wand, "_session_lock", _CheckingLock()):
            res = sam_wand.encode_image(b"", "cached_k")
        self.assertTrue(res["cached"])
        self.assertTrue(lock_order_ok["ok"])
        self.assertGreater(sam_wand._last_used_at, 0.0)

    # #10: complete_pill preserves valid attempt 1 snippet when attempt 2 fails, and labels locked snippet honestly
    def test_complete_pill_keeps_valid_attempt1_and_labels_locked_snippet(self) -> None:
        with (
            mock.patch.object(enhancer, "ensure_sidecar"),
            mock.patch.object(
                enhancer.comfy,
                "api",
                side_effect=[
                    {"choices": [{"message": {"content": "LABEL: Glow\nSNIPPET: warm golden skin glow\nTOOLTIP:"}}]},
                    {"choices": [{"message": {"content": "I cannot help with that request."}}]},
                ],
            ) as m_api,
        ):
            out = enhancer.complete_pill(label="Glow")
        self.assertEqual(m_api.call_count, 2)
        self.assertEqual(out["text"], "warm golden skin glow")

        with (
            mock.patch.object(enhancer, "ensure_sidecar"),
            mock.patch.object(
                enhancer.comfy,
                "api",
                return_value={"choices": [{"message": {"content": "LABEL: Warm\nSNIPPET: ignored\nTOOLTIP: adds warmth"}}]},
            ) as m_api2,
        ):
            out2 = enhancer.complete_pill(text="fixed snippet", regenerate=False)
        user_msg = m_api2.call_args.args[1]["messages"][1]["content"]
        self.assertIn("locked", user_msg.lower())
        self.assertEqual(out2["text"], "fixed snippet")

    # #11: raw connection error formatted via format_comfy_error
    def test_monitor_formats_connection_error(self) -> None:
        ctx = {"prompt_id": "pid_conn", "client_id": "c1"}
        raw_err = urllib.error.URLError("[WinError 10061] No connection could be made")
        with mock.patch.object(pipeline, "check_and_finish", side_effect=raw_err):
            with self.assertRaises(RuntimeError) as exc_ctx:
                self.q._monitor_until_done(ctx, None, was_recovered=False)
        self.assertIn("ComfyUI is offline or unreachable", str(exc_ctx.exception))
        self.assertNotIn("10061", str(exc_ctx.exception))

    # #1 E2E: cancel timed-out job strictly before submitting next job
    def test_queue_cancels_timed_out_job_before_starting_next_job(self) -> None:
        events: list[str] = []
        done_ids: list[str] = []
        err_ids: list[str] = []
        ev_lock = threading.Lock()
        done_flag = threading.Event()
        sub_count = {"n": 0}

        def _on_event(etype: str, payload: dict) -> None:
            with ev_lock:
                if etype == "job_done":
                    done_ids.append(payload["job_id"])
                elif etype == "job_error":
                    err_ids.append(payload["job_id"])
                if len(done_ids) >= 1 and len(err_ids) >= 1:
                    done_flag.set()

        self.q.set_emitter(_on_event)

        def _fake_submit(job, **kw):
            sub_count["n"] += 1
            pid = f"pid_{sub_count['n']}"
            events.append(f"submit:{pid}")
            return {"prompt_id": pid, "prompt": "p", "prompt_raw": "p", "seed": sub_count["n"], "log": {}}

        def _fake_cancel(pid: str):
            events.append(f"cancel:{pid}")
            return True

        def _fake_finish(ctx, timeout=8.0):
            if ctx["prompt_id"] == "pid_1":
                raise TimeoutError("timed out")
            return {"gen_id": "gen_2", "rec": {"id": "gen_2", "prompt": "p"}, "seed": 2}

        with (
            mock.patch.object(pipeline, "prepare_and_submit", side_effect=_fake_submit),
            mock.patch.object(self.q, "_cancel_comfy_prompt", side_effect=_fake_cancel),
            mock.patch.object(pipeline, "check_and_finish", side_effect=_fake_finish),
            mock.patch.object(comfy, "get_comfy_queue", side_effect=urllib.error.URLError("timeout")),
        ):
            self.q.pause()
            j1 = self.q.enqueue({"final_prompt": "first", "auto_enhance": False})["job_id"]
            j2 = self.q.enqueue({"final_prompt": "second", "auto_enhance": False})["job_id"]
            self.q.start(recover_async=False)
            self.q.resume()
            self.assertTrue(done_flag.wait(timeout=5.0), "Queue did not finish both jobs in time")

        self.assertEqual(err_ids, [j1])
        self.assertEqual(done_ids, [j2])
        self.assertEqual(events, ["submit:pid_1", "cancel:pid_1", "submit:pid_2"])

    # #2: LAB uint8 LUT branch shifts brightness toward original
    def test_match_boundary_tone_lab_lut_branch(self) -> None:
        orig_rgb = np.full((64, 64, 3), 160, dtype=np.uint8)
        rend_rgb = np.full((64, 64, 3), 140, dtype=np.uint8)
        mask_u8 = np.zeros((64, 64), dtype=np.uint8)
        mask_u8[22:42, 22:42] = 255
        with mock.patch.object(pipeline, "_MAX_LAPLACIAN_PIXELS", 1000):
            matched = pipeline._match_boundary_tone_lab(orig_rgb, rend_rgb, mask_u8)
        self.assertEqual(matched.shape, (64, 64, 3))
        self.assertEqual(matched.dtype, np.uint8)
        self.assertGreater(float(matched.mean()), float(rend_rgb.mean()) + 10.0)
        self.assertLess(abs(float(matched.mean()) - float(orig_rgb.mean())), 6.0)

    # #3 E2E: batch cache still applies pills when preserve_final is False
    def test_batch_cache_still_applies_pills_with_preserve_final_false(self) -> None:
        submitted_prompts: list[str] = []
        done_flag = threading.Event()
        done_count = {"n": 0}
        ev_lock = threading.Lock()

        def _on_event(etype: str, _payload: dict) -> None:
            if etype == "job_done":
                with ev_lock:
                    done_count["n"] += 1
                    if done_count["n"] >= 2:
                        done_flag.set()

        self.q.set_emitter(_on_event)
        pills = [{"id": "p1", "text": "soft light"}]

        def _fake_submit_prompt(wf, **kw):
            submitted_prompts.append(wf["20"]["inputs"]["prompt"])
            return {"prompt_id": f"pid_b_{len(submitted_prompts)}"}

        def _fake_finish(ctx, timeout=8.0):
            return {"gen_id": f"gen_{ctx['prompt_id']}", "rec": {"id": ctx["prompt_id"], "prompt": ctx["prompt"]}, "seed": ctx["seed"]}

        with (
            mock.patch.object(pipeline.pills_mod, "load", return_value=pills),
            mock.patch.object(pipeline.sliders_mod, "load", return_value=[]),
            mock.patch.object(pipeline.enhancer, "enhance_prompt", return_value="enhanced coat") as m_enh,
            mock.patch.object(pipeline.comfy, "submit_prompt", side_effect=_fake_submit_prompt),
            mock.patch.object(pipeline, "check_and_finish", side_effect=_fake_finish),
        ):
            self.q.pause()
            self.q.enqueue({"prompt": "red coat", "final_prompt": "", "preserve_final": False, "auto_enhance": True, "pills": ["p1"], "_batch_id": "b_e2e"})
            self.q.enqueue({"prompt": "red coat", "final_prompt": "", "preserve_final": False, "auto_enhance": True, "pills": ["p1"], "_batch_id": "b_e2e"})
            self.q.start(recover_async=False)
            self.q.resume()
            self.assertTrue(done_flag.wait(timeout=5.0), "Batch jobs did not finish in time")

        self.assertEqual(m_enh.call_count, 1)
        self.assertEqual(submitted_prompts, ["enhanced coat, soft light", "enhanced coat, soft light"])

    # #5 E2E: frozen recovered job skips auto_enhance on resubmit
    def test_requeued_recovered_job_skips_auto_enhance_on_resubmit(self) -> None:
        job = {
            "job_id": "j_rec_e2e",
            "status": "running",
            "params": {"prompt": "raw instruction", "auto_enhance": True, "pills": ["p1"]},
            "files": {},
            "ctx": {"prompt_id": "pid_old", "prompt": "enhanced prompt, pill", "log": {"base_prompt": "enhanced prompt"}},
        }
        queue_mod._freeze_recovered_prompt(job)
        job["ctx"] = None
        with (
            mock.patch.object(pipeline.pills_mod, "load", return_value=[{"id": "p1", "text": "changed pill"}]),
            mock.patch.object(pipeline.sliders_mod, "load", return_value=[]),
            mock.patch.object(pipeline.enhancer, "enhance_prompt") as m_enh,
            mock.patch.object(pipeline.comfy, "build_qwen_workflow") as m_wf,
            mock.patch.object(pipeline.comfy, "submit_prompt", return_value={"prompt_id": "pid_new"}),
        ):
            pipeline.prepare_and_submit(job)
        m_enh.assert_not_called()
        self.assertEqual(m_wf.call_args.kwargs["prompt"], "enhanced prompt, pill")

    # #6 + #7 E2E: HTTP 400 on string bool and batch_count=2 overwrites attacker _batch_id
    def test_http_rejects_string_bool_and_overwrites_batch_id(self) -> None:
        client = TestClient(app)
        resp_bad = client.post(
            "/api/generate",
            headers=HEADERS,
            data={"params": json.dumps({"prompt": "x", "upscale": "false"})},
        )
        self.assertEqual(resp_bad.status_code, 400)

        seen: list[dict] = []

        def _fake_enqueue_batch(batch, file_bytes=None):
            seen.extend(batch)
            return [{"job_id": f"j{i}", "position": i + 1} for i in range(len(batch))]

        with mock.patch.object(queue_mod.get_queue(), "enqueue_batch", side_effect=_fake_enqueue_batch):
            resp_ok = client.post(
                "/api/generate",
                headers=HEADERS,
                data={"params": json.dumps({"prompt": "x", "batch_count": 2, "_batch_id": "attacker"})},
            )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(len(seen), 2)
        for item in seen:
            self.assertTrue(str(item.get("_batch_id") or "").startswith("b_"))
            self.assertNotEqual(item.get("_batch_id"), "attacker")
        self.assertEqual(seen[0]["_batch_id"], seen[1]["_batch_id"])

    # #8: .. traversal blocked while legitimate staging child is deleted
    def test_cleanup_staging_blocks_traversal_and_removes_legit_child(self) -> None:
        outside = self.tmp / "outside_dir"
        outside.mkdir(exist_ok=True)
        sentinel = outside / "keep.txt"
        sentinel.write_text("safe", encoding="utf-8")

        root = self.q._staging_root
        legit = root / "job_legit"
        legit.mkdir(parents=True, exist_ok=True)
        (legit / "tmp.png").write_bytes(b"data")

        traversal = str(root / ".." / "outside_dir")
        self.q._cleanup_staging({"staging_dir": traversal})
        self.q._cleanup_staging({"staging_dir": str(legit)})
        self.assertTrue(sentinel.is_file())
        self.assertFalse(legit.exists())

    # #9: concurrent encode_image cache hits + reset_sessions / unload_if_unused never deadlock
    def test_sam_concurrent_cache_hit_and_reset_no_deadlock(self) -> None:
        sam_wand.reset_sessions()
        errors: list[BaseException] = []
        tiny_png = io.BytesIO()
        Image.new("RGB", (32, 32), (10, 20, 30)).save(tiny_png, format="PNG")
        tiny_bytes = tiny_png.getvalue()

        def _worker_cache() -> None:
            try:
                for _ in range(200):
                    with sam_wand._session_lock:
                        gen = sam_wand._session_gen
                    with sam_wand._cache_lock:
                        sam_wand._emb_cache["stress_k"] = (32, 32, gen, (np.zeros((1, 1)),) * 3)
                    try:
                        sam_wand.encode_image(tiny_bytes, "stress_k")
                    except RuntimeError:
                        pass
            except BaseException as exc:
                errors.append(exc)

        def _worker_reset() -> None:
            try:
                for i in range(200):
                    if i % 2 == 0:
                        sam_wand.reset_sessions()
                    else:
                        sam_wand.unload_if_unused()
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_worker_cache)
        t2 = threading.Thread(target=_worker_reset)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertFalse(t1.is_alive(), "Deadlock detected in cache thread")
        self.assertFalse(t2.is_alive(), "Deadlock detected in reset thread")
        self.assertEqual(errors, [])

    # #10: complete_pill merges label + tip across attempts
    def test_complete_pill_merges_meta_across_attempts(self) -> None:
        with (
            mock.patch.object(enhancer, "ensure_sidecar"),
            mock.patch.object(
                enhancer.comfy,
                "api",
                side_effect=[
                    {"choices": [{"message": {"content": "LABEL: Warm\nSNIPPET: warm tone\nTOOLTIP:"}}]},
                    {"choices": [{"message": {"content": "LABEL:\nSNIPPET: golden warm tone\nTOOLTIP: adds golden warmth"}}]},
                ],
            ) as m_api,
        ):
            out = enhancer.complete_pill(text="warm draft", regenerate=True)
        self.assertEqual(m_api.call_count, 2)
        self.assertEqual(out["label"], "Warm")
        self.assertEqual(out["text"], "golden warm tone")
        self.assertEqual(out["tip"], "adds golden warmth")


if __name__ == "__main__":
    unittest.main()
