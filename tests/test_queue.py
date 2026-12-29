# -*- coding: utf-8 -*-
"""Unit tests for fs/core/pipeline.py and two-layer fs/core/queue.py (with mocked ComfyUI + WS)."""
from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from fs.core import comfy, config, history as history_core, pipeline, queue as queue_mod


def _make_png_bytes(size: tuple[int, int], color: tuple[int, int, int, int] | tuple[int, int, int], mode: str = "RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_png_file(path: Path, size: tuple[int, int], color: tuple[int, int, int, int] | tuple[int, int, int], mode: str = "RGB") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new(mode, size, color).save(path, format="PNG")
    return str(path)


class _SandboxMixin:
    """Isolate history_dir, config, and temp files per test."""

    def _setup_sandbox(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="fs_queue_test_"))
        self._hist_dir = self._tmp / "history"
        self._hist_dir.mkdir(parents=True, exist_ok=True)
        self._cfg_patch = mock.patch.object(config, "history_dir", return_value=str(self._hist_dir))
        self._fmt_patch = mock.patch.object(config, "save_format", return_value="png")
        self._lim_patch = mock.patch.object(config, "history_limit", return_value=0)
        self._cfg_patch.start()
        self._fmt_patch.start()
        self._lim_patch.start()
        history_core._MIGRATED_PATH = None
        history_core._invalidate_cache()

    def _teardown_sandbox(self) -> None:
        self._cfg_patch.stop()
        self._fmt_patch.stop()
        self._lim_patch.stop()
        history_core._MIGRATED_PATH = None
        history_core._invalidate_cache()
        shutil.rmtree(self._tmp, ignore_errors=True)


class TestPipeline(_SandboxMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_sandbox()

    def tearDown(self) -> None:
        self._teardown_sandbox()

    def test_mask_to_binary_rgba_bw_and_threshold(self) -> None:
        # 1) Opaque B&W mask with 20x20=400 white pixels -> valid
        bw = Image.new("RGB", (100, 100), (0, 0, 0))
        bw.paste((255, 255, 255), (10, 10, 30, 30))
        out1 = pipeline.mask_to_binary(bw, self._tmp / "m_bw.png")
        self.assertIsNotNone(out1)
        with Image.open(out1) as im:
            self.assertEqual(im.mode, "L")
            self.assertEqual(im.getpixel((15, 15)), 255)
            self.assertEqual(im.getpixel((0, 0)), 0)

        # 2) Red-on-transparent RGBA overlay with 20x20 pixels -> valid
        rgba = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
        rgba.paste((255, 45, 45, 200), (40, 40, 60, 60))
        out2 = pipeline.mask_to_binary(rgba, self._tmp / "m_rgba.png")
        self.assertIsNotNone(out2)
        with Image.open(out2) as im:
            self.assertEqual(im.getpixel((50, 50)), 255)
            self.assertEqual(im.getpixel((5, 5)), 0)

        # 3) Tiny mask (< 100 px) -> None
        tiny = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
        tiny.paste((255, 45, 45, 255), (0, 0, 5, 5))  # 25 px
        self.assertIsNone(pipeline.mask_to_binary(tiny, self._tmp / "m_tiny.png"))

    def test_validate_mask_dimensions_mismatch(self) -> None:
        p1 = _make_png_file(self._tmp / "a.png", (128, 128), (10, 20, 30))
        p2 = _make_png_file(self._tmp / "b.png", (64, 64), (255, 255, 255))
        with self.assertRaises(ValueError):
            pipeline.validate_mask_dimensions(p1, p2)

    def test_resolve_inputs_ref2_promotion(self) -> None:
        r2 = _make_png_file(self._tmp / "r2.png", (64, 64), (10, 20, 30))
        r3 = _make_png_file(self._tmp / "r3.png", (64, 64), (40, 50, 60))
        mk = _make_png_file(self._tmp / "mk.png", (64, 64), (255, 255, 255))
        imgs, mask = pipeline.resolve_inputs(None, mk, r2, r3)
        self.assertEqual(imgs, [r2, r3])
        self.assertIsNone(mask)

    def test_masked_crop_and_stitch_pixel_perfect(self) -> None:
        base_img = Image.new("RGB", (512, 512), (20, 40, 180))
        # Paint a recognizable corner marker outside the crop box
        base_img.putpixel((2, 2), (250, 10, 10))
        base_path = self._tmp / "base.png"
        base_img.save(base_path, "PNG")

        mask_img = Image.new("L", (512, 512), 0)
        mask_img.paste(255, (220, 220, 280, 280))
        mask_path = self._tmp / "mask.png"
        mask_img.save(mask_path, "PNG")

        work_dir = self._tmp / "stage"
        crop_ctx = pipeline.prepare_masked_qwen_crop(
            str(base_path), str(mask_path), max_side=512, upscale=False, work_dir=work_dir
        )
        self.assertIsNotNone(crop_ctx)
        x0, y0, x1, y1 = crop_ctx["crop_box"]
        self.assertEqual(x0 % 16, 0)
        self.assertEqual(y0 % 16, 0)
        self.assertTrue(os.path.isfile(crop_ctx["work_image_path"]))

        # Simulate ComfyUI rendering the crop solid green
        rendered = self._tmp / "rendered_crop.png"
        Image.new("RGB", (x1 - x0, y1 - y0), (0, 220, 0)).save(rendered, "PNG")

        stitched_path = pipeline.apply_crop_stitch(str(rendered), crop_ctx, out_dir=self._tmp)
        with Image.open(stitched_path) as out:
            self.assertEqual(out.size, (512, 512))
            self.assertEqual(out.getpixel((2, 2)), (250, 10, 10))  # untouched outside crop
            self.assertEqual(out.getpixel((250, 250)), (0, 220, 0))  # pasted inside crop

    def test_prompt_priority_rules_and_slider_uc(self) -> None:
        fake_sliders = [
            {
                "id": "sl_size",
                "label": "Size",
                "min": -1,
                "max": 1,
                "step": 1,
                "default": 0,
                "steps": {"1": "larger shape"},
                "lock": "keep face",
                "uc": "distorted anatomy",
                "hidden": False,
            }
        ]
        fake_pills = [{"id": "p_film", "label": "Film", "text": "35mm film grain", "hidden": False}]
        captured_wf: list[dict] = []

        def _fake_submit(wf, client_id=None, timeout=60.0):
            captured_wf.append(wf)
            return {"prompt_id": "pid_rules"}

        with mock.patch("fs.core.pills.load", return_value=fake_pills), \
             mock.patch("fs.core.sliders.load", return_value=fake_sliders), \
             mock.patch("fs.core.enhancer.enhance_prompt") as m_enh, \
             mock.patch.object(comfy, "submit_prompt", side_effect=_fake_submit):

            # Rule 3a: final_prompt non-empty -> skips enhance_prompt and deterministically syncs active pills & sliders
            ctx = pipeline.prepare_and_submit(
                {
                    "params": {
                        "prompt": "short",
                        "final_prompt": "user edited prompt",
                        "auto_enhance": True,
                        "pills": ["p_film"],
                        "sliders": {"sl_size": 1},
                        "seed": 42,
                    },
                    "files": {},
                    "staging_dir": str(self._tmp / "s1"),
                }
            )
            m_enh.assert_not_called()
            self.assertIn("user edited prompt", ctx["prompt"])
            self.assertIn("35mm film grain", ctx["prompt"])
            self.assertIn("larger shape", ctx["prompt"])
            self.assertEqual(ctx["negative_prompt"], "distorted anatomy")
            self.assertEqual(captured_wf[-1]["20"]["inputs"]["negative_prompt"], "distorted anatomy")

            # Rule 3b: prompt/final_prompt empty + auto_enhance=True + pill -> skips LLM and assembles pill deterministically
            ctx2 = pipeline.prepare_and_submit(
                {
                    "params": {
                        "prompt": "",
                        "final_prompt": "",
                        "auto_enhance": True,
                        "pills": ["p_film"],
                        "sliders": {},
                        "seed": 43,
                    },
                    "files": {},
                    "staging_dir": str(self._tmp / "s2"),
                }
            )
            m_enh.assert_not_called()
            self.assertEqual(ctx2["prompt"], "35mm film grain")

            # Rule 3c: non-empty prompt + auto_enhance=True + pill -> enhances ONLY prompt, then appends pill
            m_enh.reset_mock()
            m_enh.return_value = "cinematic analog frame"
            ctx3 = pipeline.prepare_and_submit(
                {
                    "params": {
                        "prompt": "make dramatic",
                        "final_prompt": "",
                        "auto_enhance": True,
                        "pills": ["p_film"],
                        "sliders": {},
                        "seed": 44,
                    },
                    "files": {},
                    "staging_dir": str(self._tmp / "s3"),
                }
            )
            m_enh.assert_called_once()
            self.assertNotIn("active_modifiers", m_enh.call_args.kwargs)
            self.assertEqual(ctx3["prompt"], "cinematic analog frame, 35mm film grain")

    def test_check_and_finish_checks_status_before_outputs(self) -> None:
        ctx = {"prompt_id": "pid_err"}
        with self.assertRaises(pipeline.JobInterruptedError):
            pipeline.check_and_finish(
                ctx,
                history_entry={
                    "status": {"status_str": "error", "messages": [["execution_interrupted", {}]]},
                    "outputs": {},
                },
            )
        with self.assertRaises(RuntimeError) as cm:
            pipeline.check_and_finish(
                ctx,
                history_entry={
                    "status": {"status_str": "error", "messages": [["execution_error", {"exception_message": "OOM"}]]},
                    "outputs": {},
                },
            )
        self.assertNotIsInstance(cm.exception, pipeline.JobInterruptedError)

    def test_build_regenerate_spec_t2i_vs_missing_ref(self) -> None:
        out_p = _make_png_file(self._tmp / "out.png", (64, 64), (10, 20, 30))
        # Pure t2i record (ref is None)
        rec_t2i = history_core.log_generation(
            tab="qwen",
            prompt="a sunset",
            params={"steps": 20, "seed": 111, "model": "uc_int8"},
            ref_path=None,
            out_path=out_p,
        )
        params, files = pipeline.build_regenerate_spec(rec_t2i["id"])
        self.assertIsNone(files["image"])
        self.assertEqual(params["seed"], -1)
        self.assertFalse(params["auto_enhance"])
        self.assertEqual(params["source_gen_id"], rec_t2i["id"])

        # Record whose ref file was deleted -> FileNotFoundError('source_missing')
        ref_p = _make_png_file(self._tmp / "ref.png", (64, 64), (90, 90, 90))
        rec_i2i = history_core.log_generation(
            tab="qwen",
            prompt="edit it",
            params={"steps": 20, "seed": 222, "model": "uc_int8"},
            ref_path=ref_p,
            out_path=out_p,
        )
        os.remove(rec_i2i["ref"])
        with self.assertRaises(FileNotFoundError) as cm:
            pipeline.build_regenerate_spec(rec_i2i["id"])
        self.assertEqual(str(cm.exception), "source_missing")


class _FakeWS:
    """Scriptable fake WebSocket for deterministic WS progress testing."""

    def __init__(self, messages: list[str | Exception]) -> None:
        self._msgs = list(messages)
        self.closed = False

    def settimeout(self, _t: float) -> None:
        pass

    def recv(self) -> str:
        if self.closed or not self._msgs:
            raise TimeoutError("ws timeout")
        item = self._msgs.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


class TestJobQueue(_SandboxMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_sandbox()
        self._jobs_file = self._tmp / "fs_jobs.json"
        self._staging = self._tmp / "staging"
        self._events: list[tuple[str, dict]] = []
        self._ev_lock = threading.Lock()
        self._queues: list[queue_mod.JobQueue] = []

    def tearDown(self) -> None:
        for q in self._queues:
            q.stop(timeout=2.0)
        self._teardown_sandbox()

    def _emit_recorder(self, ev_type: str, payload: dict) -> None:
        with self._ev_lock:
            self._events.append((ev_type, payload))

    def _make_queue(self, ws_factory=None, poll_interval: float = 0.05) -> queue_mod.JobQueue:
        q = queue_mod.JobQueue(
            jobs_file=self._jobs_file,
            staging_root=self._staging,
            emitter=self._emit_recorder,
            ws_factory=ws_factory or (lambda _u, _t: None),
            poll_interval=poll_interval,
        )
        self._queues.append(q)
        return q

    def _wait_until(self, pred, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.02)
        return False

    def test_depth_1_and_ws_progress_phases(self) -> None:
        in_flight = 0
        max_concurrent = 0
        submit_order: list[str] = []
        finished_pids: set[str] = set()
        gate_j1 = threading.Event()
        pid_counter = 0

        def _fake_submit(wf, client_id=None, timeout=60.0):
            nonlocal in_flight, max_concurrent, pid_counter
            pid_counter += 1
            pid = f"pid_{pid_counter}"
            submit_order.append(wf["20"]["inputs"]["prompt"])
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
            return {"prompt_id": pid}

        def _fake_history(pid=None, timeout=15.0):
            if pid == "pid_1" and not gate_j1.is_set():
                return {}
            if pid:
                if pid not in finished_pids:
                    finished_pids.add(pid)
                return {
                    pid: {
                        "status": {"status_str": "success"},
                        "outputs": {"23": {"images": [{"filename": f"{pid}.png", "subfolder": "", "type": "output"}]}},
                    }
                }
            return {}

        def _fake_grab(entry, node_id):
            nonlocal in_flight
            in_flight = max(0, in_flight - 1)
            p = self._tmp / f"dl_{time.time_ns()}.png"
            _make_png_file(p, (64, 64), (100, 150, 200))
            return str(p)

        ws_scripts = [
            [
                json.dumps({"type": "executing", "data": {"prompt_id": "pid_1", "node": "1"}}),
                json.dumps({"type": "executing", "data": {"prompt_id": "pid_1", "node": "20"}}),
                json.dumps({"type": "progress", "data": {"prompt_id": "pid_1", "value": 5, "max": 20}}),
                json.dumps({"type": "executing", "data": {"prompt_id": "pid_1", "node": "22"}}),
                json.dumps({"type": "executing", "data": {"prompt_id": "pid_1", "node": None}}),
            ],
            [
                json.dumps({"type": "progress", "data": {"prompt_id": "pid_2", "value": 20, "max": 20}}),
                json.dumps({"type": "executing", "data": {"prompt_id": "pid_2", "node": None}}),
            ],
        ]

        def _ws_factory(_url, _timeout):
            return _FakeWS(ws_scripts.pop(0) if ws_scripts else [])

        with mock.patch("fs.core.pills.load", return_value=[]), \
             mock.patch("fs.core.sliders.load", return_value=[]), \
             mock.patch.object(comfy, "submit_prompt", side_effect=_fake_submit), \
             mock.patch.object(comfy, "get_history", side_effect=_fake_history), \
             mock.patch.object(comfy, "grab_image", side_effect=_fake_grab):

            q = self._make_queue(ws_factory=_ws_factory)
            q.start(recover_async=False)

            r1 = q.enqueue({"final_prompt": "first job", "auto_enhance": False, "seed": 10})
            r2 = q.enqueue({"final_prompt": "second job", "auto_enhance": False, "seed": 20})

            # Wait until pid_1 receives WS Sampling 5/20 progress while pid_2 is still waiting locally
            ok_prog = self._wait_until(
                lambda: any(
                    ev == "queue_state" and p.get("phase") == "Sampling 5/20" and p.get("progress_pct") == 25
                    for ev, p in self._events
                )
            )
            self.assertTrue(ok_prog)
            self.assertEqual(len(submit_order), 1)  # depth = 1 in ComfyUI!
            self.assertEqual(len(q.snapshot()["items"]), 1)

            # Allow job 1 to finish -> job 2 automatically runs
            gate_j1.set()
            ok_done = self._wait_until(
                lambda: sum(1 for ev, _ in self._events if ev == "job_done") == 2
            )
            self.assertTrue(ok_done)
            self.assertEqual(max_concurrent, 1)
            self.assertEqual(submit_order, ["first job", "second job"])

            phases = [p.get("phase") for ev, p in self._events if ev == "queue_state"]
            self.assertIn("Loading model", phases)
            self.assertIn("Encoding prompt & refs", phases)
            self.assertIn("Sampling 5/20", phases)
            self.assertIn("Decoding latent", phases)

            # Staging directories cleaned after completion
            self.assertFalse((self._staging / r1["job_id"]).exists())
            self.assertFalse((self._staging / r2["job_id"]).exists())

    def test_ws_disconnect_fallback_to_http_polling(self) -> None:
        polls = 0

        def _broken_ws(_url, _timeout):
            raise ConnectionRefusedError("ws down")

        def _fake_submit(_wf, client_id=None, timeout=60.0):
            return {"prompt_id": "pid_poll"}

        def _fake_history(pid=None, timeout=15.0):
            nonlocal polls
            polls += 1
            if polls < 3:
                return {}
            return {
                "pid_poll": {
                    "status": {"status_str": "success"},
                    "outputs": {"23": {"images": [{"filename": "ok.png", "subfolder": "", "type": "output"}]}},
                }
            }

        def _fake_grab(_entry, _node):
            p = self._tmp / "poll_out.png"
            _make_png_file(p, (64, 64), (10, 200, 30))
            return str(p)

        with mock.patch("fs.core.pills.load", return_value=[]), \
             mock.patch("fs.core.sliders.load", return_value=[]), \
             mock.patch.object(comfy, "submit_prompt", side_effect=_fake_submit), \
             mock.patch.object(comfy, "get_history", side_effect=_fake_history), \
             mock.patch.object(comfy, "grab_image", side_effect=_fake_grab):

            q = self._make_queue(ws_factory=_broken_ws)
            q.start(recover_async=False)
            q.enqueue({"final_prompt": "poll job", "auto_enhance": False, "seed": 7})

            ok = self._wait_until(lambda: any(ev == "job_done" for ev, _ in self._events))
            self.assertTrue(ok)
            self.assertGreaterEqual(polls, 3)

    def test_honest_pause_finishes_current_and_holds_next(self) -> None:
        gate_j1 = threading.Event()
        submitted: list[str] = []

        def _fake_submit(wf, client_id=None, timeout=60.0):
            idx = len(submitted) + 1
            submitted.append(wf["20"]["inputs"]["prompt"])
            return {"prompt_id": f"pid_p{idx}"}

        def _fake_history(pid=None, timeout=15.0):
            if pid == "pid_p1" and not gate_j1.is_set():
                return {}
            return {
                pid: {
                    "status": {"status_str": "success"},
                    "outputs": {"23": {"images": [{"filename": "x.png", "subfolder": "", "type": "output"}]}},
                }
            }

        def _fake_grab(_e, _n):
            p = self._tmp / f"g_{time.time_ns()}.png"
            _make_png_file(p, (64, 64), (50, 50, 50))
            return str(p)

        with mock.patch("fs.core.pills.load", return_value=[]), \
             mock.patch("fs.core.sliders.load", return_value=[]), \
             mock.patch.object(comfy, "submit_prompt", side_effect=_fake_submit), \
             mock.patch.object(comfy, "get_history", side_effect=_fake_history), \
             mock.patch.object(comfy, "grab_image", side_effect=_fake_grab):

            q = self._make_queue()
            q.start(recover_async=False)
            q.enqueue({"final_prompt": "job one", "auto_enhance": False, "seed": 1})
            q.enqueue({"final_prompt": "job two", "auto_enhance": False, "seed": 2})

            # Wait until job one is running in ComfyUI
            self.assertTrue(self._wait_until(lambda: len(submitted) == 1))

            snap = q.pause()
            self.assertTrue(snap["paused"])
            self.assertTrue(snap["finishing_current"])

            # Release job one -> it finishes, but job two must NOT start while paused!
            gate_j1.set()
            self.assertTrue(self._wait_until(lambda: sum(1 for ev, _ in self._events if ev == "job_done") == 1))
            time.sleep(0.2)
            self.assertEqual(submitted, ["job one"])
            snap2 = q.snapshot()
            self.assertTrue(snap2["paused"])
            self.assertFalse(snap2["finishing_current"])
            self.assertEqual(len(snap2["items"]), 1)

            # Resume -> job two runs and finishes
            q.resume()
            self.assertTrue(self._wait_until(lambda: sum(1 for ev, _ in self._events if ev == "job_done") == 2))
            self.assertEqual(submitted, ["job one", "job two"])

    def test_reorder_and_cancel_waiting_jobs(self) -> None:
        submitted: list[str] = []

        def _fake_submit(wf, client_id=None, timeout=60.0):
            submitted.append(wf["20"]["inputs"]["prompt"])
            return {"prompt_id": f"pid_r{len(submitted)}"}

        def _fake_history(pid=None, timeout=15.0):
            return {
                pid: {
                    "status": {"status_str": "success"},
                    "outputs": {"23": {"images": [{"filename": "r.png", "subfolder": "", "type": "output"}]}},
                }
            }

        def _fake_grab(_e, _n):
            p = self._tmp / f"r_{time.time_ns()}.png"
            _make_png_file(p, (64, 64), (10, 10, 10))
            return str(p)

        with mock.patch("fs.core.pills.load", return_value=[]), \
             mock.patch("fs.core.sliders.load", return_value=[]), \
             mock.patch.object(comfy, "submit_prompt", side_effect=_fake_submit), \
             mock.patch.object(comfy, "get_history", side_effect=_fake_history), \
             mock.patch.object(comfy, "grab_image", side_effect=_fake_grab):

            q = self._make_queue()
            q.pause()
            q.start(recover_async=False)

            j1 = q.enqueue({"final_prompt": "A", "auto_enhance": False, "seed": 1})["job_id"]
            j2 = q.enqueue({"final_prompt": "B", "auto_enhance": False, "seed": 2})["job_id"]
            j3 = q.enqueue({"final_prompt": "C", "auto_enhance": False, "seed": 3})["job_id"]

            q.reorder([j3, j1, j2])
            ids = [it["job_id"] for it in q.snapshot()["items"]]
            self.assertEqual(ids, [j3, j1, j2])

            self.assertTrue(q.cancel_job(j1))
            self.assertFalse((self._staging / j1).exists())
            self.assertFalse(q.cancel_job("nonexistent"))

            q.resume()
            self.assertTrue(self._wait_until(lambda: sum(1 for ev, _ in self._events if ev == "job_done") == 2))
            self.assertEqual(submitted, ["C", "B"])

    def test_stop_current_interrupts_without_hanging(self) -> None:
        interrupted = threading.Event()

        def _fake_submit(_wf, client_id=None, timeout=60.0):
            return {"prompt_id": "pid_stop"}

        def _fake_interrupt(prompt_id, timeout=5.0):
            self.assertEqual(prompt_id, "pid_stop")
            interrupted.set()
            return True

        def _fake_history(pid=None, timeout=15.0):
            if interrupted.is_set():
                return {
                    "pid_stop": {
                        "status": {"status_str": "error", "messages": [["execution_interrupted", {}]]},
                        "outputs": {},
                    }
                }
            return {}

        with mock.patch("fs.core.pills.load", return_value=[]), \
             mock.patch("fs.core.sliders.load", return_value=[]), \
             mock.patch.object(comfy, "submit_prompt", side_effect=_fake_submit), \
             mock.patch.object(comfy, "cancel_prompt", side_effect=_fake_interrupt), \
             mock.patch.object(comfy, "get_history", side_effect=_fake_history):

            q = self._make_queue()
            q.start(recover_async=False)
            r = q.enqueue({"final_prompt": "long run", "auto_enhance": False, "seed": 9})

            self.assertTrue(self._wait_until(lambda: q.snapshot()["running"]))
            self.assertTrue(self._wait_until(lambda: q.get_job_detail(r["job_id"])["ctx"] is not None))

            self.assertTrue(q.stop_current())
            self.assertTrue(self._wait_until(lambda: any(ev == "job_error" for ev, _ in self._events)))

            err_events = [p for ev, p in self._events if ev == "job_error"]
            self.assertTrue(err_events[0]["interrupted"])
            self.assertFalse(q.snapshot()["running"])
            self.assertIsNone(q.snapshot()["current_job"])
            self.assertFalse((self._staging / r["job_id"]).exists())

    def test_stop_all_clears_waiting_and_interrupts_active(self) -> None:
        interrupted = threading.Event()

        def _fake_submit(_wf, client_id=None, timeout=60.0):
            return {"prompt_id": "pid_all"}

        def _fake_interrupt(prompt_id, timeout=5.0):
            self.assertEqual(prompt_id, "pid_all")
            interrupted.set()
            return True

        def _fake_history(pid=None, timeout=15.0):
            if interrupted.is_set():
                return {
                    "pid_all": {
                        "status": {"status_str": "error", "messages": [["execution_interrupted", {}]]},
                        "outputs": {},
                    }
                }
            return {}

        with mock.patch("fs.core.pills.load", return_value=[]), \
             mock.patch("fs.core.sliders.load", return_value=[]), \
             mock.patch.object(comfy, "submit_prompt", side_effect=_fake_submit), \
             mock.patch.object(comfy, "cancel_prompt", side_effect=_fake_interrupt), \
             mock.patch.object(comfy, "get_history", side_effect=_fake_history):

            q = self._make_queue()
            q.start(recover_async=False)
            r1 = q.enqueue({"final_prompt": "active", "auto_enhance": False, "seed": 1})
            r2 = q.enqueue({"final_prompt": "waiting", "auto_enhance": False, "seed": 2})

            self.assertTrue(self._wait_until(lambda: q.get_job_detail(r1["job_id"]) and q.get_job_detail(r1["job_id"])["ctx"] is not None))
            q.pause()
            self.assertTrue(q.snapshot()["paused"])
            q.stop_all()
            self.assertTrue(self._wait_until(lambda: not q.snapshot()["running"]))
            self.assertFalse(q.snapshot()["paused"])
            self.assertEqual(q.snapshot()["items"], [])
            self.assertFalse((self._staging / r2["job_id"]).exists())

    def test_crash_recovery_completed_while_down_with_mask_stitch(self) -> None:
        # Prepare a real staged masked crop job in fs_jobs.json as if UI crashed after submit
        stage_dir = self._staging / "job_crashed_1"
        stage_dir.mkdir(parents=True, exist_ok=True)
        base_img = Image.new("RGB", (512, 512), (30, 60, 120))
        base_img.putpixel((4, 4), (240, 20, 20))
        base_p = stage_dir / "image.png"
        base_img.save(base_p, "PNG")

        mask_img = Image.new("L", (512, 512), 0)
        mask_img.paste(255, (200, 200, 260, 260))
        mask_p = stage_dir / "mask.png"
        mask_img.save(mask_p, "PNG")

        crop_ctx = pipeline.prepare_masked_qwen_crop(
            str(base_p), str(mask_p), max_side=512, upscale=False, work_dir=stage_dir
        )
        x0, y0, x1, y1 = crop_ctx["crop_box"]

        persisted = {
            "version": 1,
            "paused": False,
            "current_job": {
                "job_id": "job_crashed_1",
                "created_at": time.time() - 30,
                "started_at": time.time() - 25,
                "status": "running",
                "params": {"final_prompt": "masked recovery", "seed": 777, "steps": 20, "model": "uc_int8"},
                "staging_dir": str(stage_dir),
                "files": {"image": str(base_p), "mask": str(mask_p), "ref2": None, "ref3": None},
                "ctx": {
                    "prompt_id": "pid_orphan_crop",
                    "prompt": "masked recovery",
                    "prompt_raw": "masked recovery",
                    "seed": 777,
                    "steps": 20,
                    "crop_ctx": crop_ctx,
                    "up_size": None,
                    "original_ref_path": str(base_p),
                    "orig_mask_path": str(mask_p),
                    "orig_ref_files": [],
                    "source_gen_id": None,
                    "log": {"steps": 20, "seed": 777, "model": "uc_int8", "mask": True, "mask_crop": True},
                },
            },
            "items": [
                {
                    "job_id": "job_waiting_after_crash",
                    "created_at": time.time() - 10,
                    "started_at": None,
                    "status": "queued",
                    "params": {"final_prompt": "still queued", "seed": 888, "steps": 20},
                    "staging_dir": str(self._staging / "job_waiting_after_crash"),
                    "files": {"image": None, "mask": None, "ref2": None, "ref3": None},
                    "ctx": None,
                }
            ],
        }
        self._jobs_file.write_text(json.dumps(persisted), encoding="utf-8")

        def _fake_history(pid=None, timeout=15.0):
            return {
                "pid_orphan_crop": {
                    "status": {"status_str": "success"},
                    "outputs": {"23": {"images": [{"filename": "crop_done.png", "subfolder": "", "type": "output"}]}},
                }
            }

        def _fake_grab(_e, _n):
            p = self._tmp / "orphan_crop_out.png"
            Image.new("RGB", (x1 - x0, y1 - y0), (0, 255, 80)).save(p, "PNG")
            return str(p)

        with mock.patch.object(comfy, "get_history", side_effect=_fake_history), \
             mock.patch.object(comfy, "grab_image", side_effect=_fake_grab):
            q = self._make_queue()
            summary = q.recover_on_start()

        self.assertEqual(summary["recovered_done"], 1)
        self.assertFalse(stage_dir.exists())  # staging cleaned after recovery
        self.assertEqual(len(q.snapshot()["items"]), 1)
        self.assertEqual(q.snapshot()["items"][0]["job_id"], "job_waiting_after_crash")

        recs = history_core.read_all()
        self.assertEqual(len(recs), 1)
        with Image.open(recs[0]["out"]) as stitched:
            self.assertEqual(stitched.size, (512, 512))
            self.assertEqual(stitched.getpixel((4, 4)), (240, 20, 20))  # outer preserved!
            self.assertEqual(stitched.getpixel((230, 230)), (0, 255, 80))  # crop stitched!

    def test_crash_recovery_pre_submit_requeues_to_front(self) -> None:
        persisted = {
            "version": 1,
            "paused": True,
            "current_job": {
                "job_id": "job_pre_submit",
                "created_at": time.time() - 5,
                "started_at": time.time() - 4,
                "status": "running",
                "params": {"final_prompt": "requeue me"},
                "staging_dir": str(self._staging / "job_pre_submit"),
                "files": {"image": None, "mask": None, "ref2": None, "ref3": None},
                "ctx": None,
            },
            "items": [
                {
                    "job_id": "job_second",
                    "created_at": time.time() - 2,
                    "started_at": None,
                    "status": "queued",
                    "params": {"final_prompt": "second"},
                    "staging_dir": str(self._staging / "job_second"),
                    "files": {"image": None, "mask": None, "ref2": None, "ref3": None},
                    "ctx": None,
                }
            ],
        }
        self._jobs_file.write_text(json.dumps(persisted), encoding="utf-8")

        q = self._make_queue()
        summary = q.recover_on_start()
        self.assertEqual(summary["requeued"], 1)
        ids = [it["job_id"] for it in q.snapshot()["items"]]
        self.assertEqual(ids, ["job_pre_submit", "job_second"])

    def test_enqueue_rejects_mismatched_mask_and_cleans_staging(self) -> None:
        q = self._make_queue()
        with self.assertRaises(ValueError):
            q.enqueue(
                {"final_prompt": "bad mask"},
                file_bytes={
                    "image": _make_png_bytes((128, 128), (10, 20, 30)),
                    "mask": _make_png_bytes((64, 64), (255, 255, 255)),
                },
            )
        # Staging folder must not leak
        if self._staging.exists():
            self.assertEqual(list(self._staging.iterdir()), [])

    def test_get_job_detail_returns_staged_files(self) -> None:
        q = self._make_queue()
        q.pause()
        res = q.enqueue(
            {"prompt": "hi", "steps": 18, "sliders": {"sl1": 1}},
            file_bytes={
                "image": _make_png_bytes((64, 64), (10, 20, 30)),
                "mask": _make_png_bytes((64, 64), (255, 255, 255)),
                "ref2": _make_png_bytes((64, 64), (90, 90, 90)),
            },
        )
        detail = q.get_job_detail(res["job_id"])
        self.assertIsNotNone(detail)
        self.assertEqual(detail["params"]["steps"], 18)
        self.assertTrue(os.path.isfile(detail["files"]["image"]))
        self.assertTrue(os.path.isfile(detail["files"]["mask"]))
        self.assertTrue(os.path.isfile(detail["files"]["ref2"]))
        self.assertIsNone(detail["files"]["ref3"])

    def test_graceful_stop_during_prepare_preserves_job_for_recovery(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def _fake_prepare(job_spec, client_id=None, on_phase=None, should_abort=None, cancel_event=None):
            entered.set()
            release.wait(timeout=5.0)
            if should_abort and should_abort():
                raise pipeline.JobInterruptedError("Generation stopped before submission")
            return {"prompt_id": "pid_never"}

        q = self._make_queue()
        with mock.patch.object(pipeline, "prepare_and_submit", side_effect=_fake_prepare):
            q.start(recover_async=False)
            res = q.enqueue(
                {"final_prompt": "keep me", "auto_enhance": False},
                file_bytes={"image": _make_png_bytes((64, 64), (10, 20, 30))},
            )
            self.assertTrue(entered.wait(timeout=3.0))

            # Trigger graceful server stop while prepare_and_submit is in flight
            def _release_soon():
                time.sleep(0.05)
                release.set()

            threading.Thread(target=_release_soon, daemon=True).start()
            q.stop(timeout=3.0)

        # Job and staging dir must remain intact in fs_jobs.json for next startup recovery
        self.assertTrue((self._staging / res["job_id"]).is_dir())
        saved = json.loads(self._jobs_file.read_text(encoding="utf-8"))
        self.assertIsNotNone(saved.get("current_job"))
        self.assertEqual(saved["current_job"]["job_id"], res["job_id"])

    def test_recovered_job_waits_while_comfy_offline_then_finishes(self) -> None:
        import urllib.error

        job_id = "job_offline_wait"
        sdir = self._staging / job_id
        sdir.mkdir(parents=True, exist_ok=True)
        persisted = {
            "paused": False,
            "current_job": {
                "job_id": job_id,
                "created_at": time.time() - 5,
                "started_at": time.time() - 4,
                "status": "running",
                "params": {"final_prompt": "offline wait", "auto_enhance": False, "seed": 5},
                "staging_dir": str(sdir),
                "files": {"image": None, "mask": None, "ref2": None, "ref3": None},
                "ctx": {"prompt_id": "pid_off", "params": {"final_prompt": "offline wait"}, "seed": 5},
            },
            "items": [],
        }
        self._jobs_file.write_text(json.dumps(persisted), encoding="utf-8")

        attempts = 0
        out_img = self._tmp / "recovered_ok.png"
        _make_png_file(out_img, (64, 64), (50, 120, 200))

        def _fake_check(ctx, timeout=8.0):
            nonlocal attempts
            attempts += 1
            if attempts < 7:
                raise urllib.error.URLError(ConnectionRefusedError(10061, "Connection refused"))
            return {
                "gen_id": "gen_0001_offline",
                "seed": 5,
                "rec": {"prompt": "offline wait", "out": str(out_img)},
            }

        with mock.patch.object(comfy, "get_history", side_effect=ConnectionRefusedError("offline")), mock.patch.object(
            pipeline, "check_and_finish", side_effect=_fake_check
        ), mock.patch.object(comfy, "get_comfy_queue", side_effect=ConnectionRefusedError("offline")):
            q = self._make_queue(poll_interval=0.05)
            q.start(recover_async=False)
            ok = self._wait_until(lambda: any(ev == "job_done" for ev, _ in self._events), timeout=5.0)
            self.assertTrue(ok)
            self.assertGreaterEqual(attempts, 7)

    def test_recovered_job_missing_in_restarted_comfy_is_requeued_preserving_staging(self) -> None:
        job_id = "job_requeue_after_restart"
        sdir = self._staging / job_id
        sdir.mkdir(parents=True, exist_ok=True)
        src_img = sdir / "image.png"
        _make_png_file(src_img, (64, 64), (10, 20, 30))
        persisted = {
            "paused": False,
            "current_job": {
                "job_id": job_id,
                "created_at": time.time() - 10,
                "started_at": time.time() - 9,
                "status": "running",
                "params": {"final_prompt": "requeue me", "auto_enhance": False, "seed": 42},
                "staging_dir": str(sdir),
                "files": {"image": str(src_img), "mask": None, "ref2": None, "ref3": None},
                "ctx": {"prompt_id": "pid_gone", "params": {"final_prompt": "requeue me"}, "seed": 42},
            },
            "items": [],
        }
        self._jobs_file.write_text(json.dumps(persisted), encoding="utf-8")

        out_img = self._tmp / "requeued_ok.png"
        _make_png_file(out_img, (64, 64), (30, 140, 220))
        submitted = threading.Event()
        hist_calls = 0

        def _fake_history(pid, timeout=5.0):
            nonlocal hist_calls
            hist_calls += 1
            if pid == "pid_gone":
                if hist_calls == 1:
                    raise ConnectionRefusedError("offline")
                return {}
            return {pid: {"status": {"status_str": "success"}, "outputs": {"99": {"images": []}}}}

        def _fake_queue(timeout=3.0):
            return {"queue_running": [], "queue_pending": []}

        def _fake_prepare(job_spec, **_kw):
            self.assertTrue(Path(job_spec["files"]["image"]).is_file())
            submitted.set()
            return {"prompt_id": "pid_new", "params": job_spec["params"], "seed": 42}

        def _fake_check(ctx, **_kw):
            if ctx.get("prompt_id") == "pid_new":
                return {"gen_id": "gen_requeued", "seed": 42, "rec": {"prompt": "requeue me", "out": str(out_img)}}
            return None

        with (
            mock.patch.object(comfy, "get_history", side_effect=_fake_history),
            mock.patch.object(comfy, "get_comfy_queue", side_effect=_fake_queue),
            mock.patch.object(pipeline, "prepare_and_submit", side_effect=_fake_prepare),
            mock.patch.object(pipeline, "check_and_finish", side_effect=_fake_check),
            mock.patch.object(pipeline, "finalized_result", return_value=None),
        ):
            q = self._make_queue(poll_interval=0.02)
            q.start(recover_async=False)
            self.assertTrue(submitted.wait(timeout=5.0))
            ok = self._wait_until(
                lambda: any(ev == "job_done" and p.get("gen_id") == "gen_requeued" for ev, p in self._events),
                timeout=5.0,
            )
            self.assertTrue(ok)
            self.assertFalse(any(ev == "job_error" for ev, _ in self._events))

    def test_p2_recovered_job_reuses_persisted_client_id_for_ws(self) -> None:
        job_id = "job_ws_cid"
        sdir = self._staging / job_id
        sdir.mkdir(parents=True, exist_ok=True)
        persisted = {
            "paused": False,
            "current_job": {
                "job_id": job_id,
                "created_at": time.time() - 5,
                "started_at": time.time() - 4,
                "status": "running",
                "params": {"final_prompt": "ws cid", "auto_enhance": False, "seed": 9},
                "staging_dir": str(sdir),
                "files": {"image": None, "mask": None, "ref2": None, "ref3": None},
                "ctx": {
                    "prompt_id": "pid_cid",
                    "client_id": "orig-client-123",
                    "params": {"final_prompt": "ws cid"},
                    "seed": 9,
                },
            },
            "items": [],
        }
        self._jobs_file.write_text(json.dumps(persisted), encoding="utf-8")
        seen_cids: list[str | None] = []

        q = self._make_queue(poll_interval=0.02)
        with (
            mock.patch.object(q, "_open_ws", side_effect=lambda client_id=None: (seen_cids.append(client_id) or None)),
            mock.patch.object(comfy, "get_history", return_value={}),
            mock.patch.object(comfy, "get_comfy_queue", return_value={"queue_running": [[0, "pid_cid"]], "queue_pending": []}),
            mock.patch.object(
                pipeline,
                "check_and_finish",
                return_value={"gen_id": "gen_cid", "seed": 9, "rec": {"prompt": "ws cid", "out": ""}},
            ),
            mock.patch.object(pipeline, "finalized_result", return_value=None),
        ):
            q.start(recover_async=False)
            ok = self._wait_until(lambda: any(ev == "job_done" for ev, _ in self._events), timeout=4.0)
            self.assertTrue(ok)
        self.assertEqual(seen_cids, ["orig-client-123"])

    def test_enhancer_post_llm_json_pre_cancelled_aborts_immediately(self) -> None:
        from fs.core import enhancer

        ev = threading.Event()
        ev.set()
        with mock.patch("http.client.HTTPConnection") as m_conn:
            with self.assertRaises(enhancer.EnhanceCancelledError):
                enhancer._post_llm_json("http://127.0.0.1:8081/v1/chat/completions", {"x": 1}, cancel_event=ev)
            m_conn.assert_not_called()

    def test_wave3_nan_guards_64bit_seed_and_media_safety(self) -> None:
        from PIL import Image
        from fastapi.testclient import TestClient
        from fs.api.app import app
        from fs.api import routes_edit
        from fs.core import config, enhancer

        # 1. _sanitize_job_params rejects NaN/Inf across floats and sliders
        for bad in (float("nan"), float("inf"), float("-inf")):
            for key in ("denoise", "cfg", "lora_strength", "feathering"):
                with self.assertRaises(ValueError):
                    queue_mod._sanitize_job_params({key: bad})
            with self.assertRaises(ValueError):
                queue_mod._sanitize_job_params({"sliders": {"s1": bad}})

        # 2. _sanitize_ui_setting falls back cleanly on NaN/Inf
        self.assertEqual(config._sanitize_ui_setting("denoise", float("nan"), 0.8), 0.8)
        self.assertEqual(config._sanitize_ui_setting("cfg", float("inf"), 1.0), 1.0)
        self.assertEqual(config._sanitize_ui_setting("resolution", "nan", "1024"), "1024")
        self.assertEqual(config._sanitize_ui_setting("sliders", {"a": 1.0, "b": float("nan")}, {}), {"a": 1.0})

        # 3. pipeline.prepare_and_submit keeps exact 64-bit seed > 2**53
        big_seed = 9007199254740993  # 2**53 + 1 (not exactly representable in float64)
        captured = {}

        def _fake_submit(wf, client_id=None, timeout=60.0):
            captured["seed"] = wf["21"]["inputs"]["seed"]
            return {"prompt_id": "pid_seed"}

        with mock.patch("fs.core.pills.load", return_value=[]), mock.patch(
            "fs.core.sliders.load", return_value=[]
        ), mock.patch.object(comfy, "submit_prompt", side_effect=_fake_submit):
            res = pipeline.prepare_and_submit(
                {"params": {"final_prompt": "test", "auto_enhance": False, "seed": big_seed}, "files": {}},
                client_id="cid_seed",
            )
        self.assertEqual(res["seed"], big_seed)
        self.assertEqual(captured["seed"], big_seed)

        # 4. complete_slider survives non-dict steps in LLM response
        with mock.patch.object(enhancer, "ensure_sidecar"), mock.patch.object(
            enhancer.comfy,
            "api",
            return_value={
                "choices": [
                    {"message": {"content": json.dumps({"tip": "t", "steps": ["bad"], "lock": "lk", "uc": "uc"})}}
                ]
            },
        ):
            out = enhancer.complete_slider(label="Test", min_val=-1, max_val=1, step=1)
        self.assertEqual(out["steps"], {})
        self.assertEqual(out["lock"], "lk")

        # 5. DecompressionBombError maps to ValueError -> 400 instead of 500
        with mock.patch("fs.api.routes_edit.Image.open", side_effect=Image.DecompressionBombError("bomb")):
            with self.assertRaises(ValueError):
                routes_edit._validate_and_normalize_image_bytes(b"fake", "image")

        # 6. /media/queue/{job_id}/image returns clean 404 if file vanishes concurrently
        q = self._make_queue()
        img = self._tmp / "gone.png"
        _make_png_file(img, (32, 32), (10, 20, 30))
        rec = q.enqueue({"final_prompt": "x", "auto_enhance": False}, file_bytes={"image": img.read_bytes()})
        detail = q.get_job_detail(rec["job_id"])
        staged_img = Path(detail["files"]["image"])
        with mock.patch("fs.api.routes_edit.queue_core.get_queue", return_value=q):
            c = TestClient(app, base_url="http://127.0.0.1:7870")
            # Simulate race where os.path.isfile returned True or path disappeared right before read_bytes
            with mock.patch.object(Path, "read_bytes", side_effect=FileNotFoundError("vanished")):
                r = c.get(f"/media/queue/{rec['job_id']}/image")
                self.assertEqual(r.status_code, 404)
        self.assertTrue(staged_img.exists())

    def test_stop_all_clears_waiting_before_interrupt_and_retries_comfy_interrupt(self) -> None:
        gate = threading.Event()
        interrupt_calls = 0
        queue_polls = 0

        def _fake_submit(wf, client_id=None, timeout=60.0):
            return {"prompt_id": "pid_stop_all"}

        def _fake_history(pid=None, timeout=15.0):
            return {}

        def _fake_interrupt(prompt_id, timeout=5.0):
            nonlocal interrupt_calls
            self.assertEqual(prompt_id, "pid_stop_all")
            interrupt_calls += 1
            if interrupt_calls >= 2:
                gate.set()
            return True

        def _fake_comfy_queue(timeout=5.0):
            nonlocal queue_polls
            queue_polls += 1
            # First poll reports job still running in ComfyUI -> triggers retry interrupt!
            if not gate.is_set():
                return {"queue_running": [[0, "pid_stop_all"]], "queue_pending": []}
            return {"queue_running": [], "queue_pending": []}

        with mock.patch("fs.core.pills.load", return_value=[]), mock.patch(
            "fs.core.sliders.load", return_value=[]
        ), mock.patch.object(comfy, "submit_prompt", side_effect=_fake_submit), mock.patch.object(
            comfy, "get_history", side_effect=_fake_history
        ), mock.patch.object(
            comfy, "cancel_prompt", side_effect=_fake_interrupt
        ), mock.patch.object(
            comfy, "get_comfy_queue", side_effect=_fake_comfy_queue
        ):
            q = self._make_queue(poll_interval=0.05)
            q.start(recover_async=False)

            q.enqueue({"final_prompt": "active job", "auto_enhance": False})
            q.enqueue({"final_prompt": "queued job 1", "auto_enhance": False})
            q.enqueue({"final_prompt": "queued job 2", "auto_enhance": False})

            entered = self._wait_until(
                lambda: (q.snapshot().get("current_job") is not None)
                and any(ev == "queue_state" and p.get("phase") == "Queued in ComfyUI" for ev, p in self._events),
                timeout=4.0,
            )
            self.assertTrue(entered)

            snap = q.stop_all()
            self.assertEqual(snap["items"], [])

            stopped = self._wait_until(
                lambda: any(ev == "job_error" and p.get("interrupted") for ev, p in self._events),
                timeout=6.0,
            )
            self.assertTrue(stopped)
            self.assertGreaterEqual(interrupt_calls, 2)
            self.assertGreaterEqual(queue_polls, 2)
            self.assertEqual(q.snapshot()["items"], [])
            self.assertIsNone(q.snapshot()["current_job"])

    def test_worker_survives_transient_save_permission_error(self) -> None:
        q = self._make_queue(poll_interval=0.05)
        real_save = q._save_unlocked
        worker_saves = {"n": 0}

        def _flaky_save() -> None:
            if threading.current_thread() is getattr(q, "_thread", None):
                worker_saves["n"] += 1
                if worker_saves["n"] == 1:
                    raise PermissionError("locked by antivirus")
            real_save()

        out_img = _make_png_file(self._tmp / "worker_ok.png", (32, 32), (10, 20, 30))

        with (
            mock.patch.object(q, "_save_unlocked", side_effect=_flaky_save),
            mock.patch.object(
                pipeline,
                "prepare_and_submit",
                return_value={"prompt_id": "pid_flaky", "seed": 1, "gen_t0": time.time(), "final_prompt": "ok"},
            ),
            mock.patch.object(
                pipeline,
                "check_and_finish",
                return_value={
                    "gen_id": "gen_flaky",
                    "out_path": str(out_img),
                    "raw_path": None,
                    "seed": 1,
                    "prompt": "ok",
                    "prompt_raw": "ok",
                    "params": {},
                    "elapsed_s": 0.1,
                },
            ),
            mock.patch.object(comfy, "get_history", return_value={"pid_flaky": {"outputs": {"23": {}}}}),
        ):
            q.start(recover_async=False)
            q.enqueue({"final_prompt": "flaky save test", "auto_enhance": False})
            done = self._wait_until(lambda: any(ev == "job_done" for ev, _ in self._events), timeout=4.0)
            self.assertTrue(done)
            self.assertIsNotNone(q._thread)
            self.assertTrue(q._thread.is_alive())
            self.assertIsNone(q.snapshot()["current_job"])

    def test_recover_on_start_rechecks_history_before_requeue(self) -> None:
        out_img = _make_png_file(self._tmp / "rec_done.png", (32, 32), (10, 20, 30))
        self._jobs_file.parent.mkdir(parents=True, exist_ok=True)
        self._jobs_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "paused": False,
                    "current_job": {
                        "job_id": "job_rec_race",
                        "status": "running",
                        "created_at": time.time(),
                        "started_at": time.time(),
                        "params": {"final_prompt": "race"},
                        "files": {},
                        "ctx": {"prompt_id": "pid_race", "seed": 7, "final_prompt": "race"},
                    },
                    "items": [],
                }
            ),
            encoding="utf-8",
        )
        q = self._make_queue(poll_interval=0.05)
        hist_calls = {"n": 0}

        def _race_history(pid=None, timeout=5.0):
            hist_calls["n"] += 1
            if hist_calls["n"] == 1:
                return {}  # still finishing on first check
            return {pid: {"outputs": {"23": {}}}}  # completed right before queue check

        with (
            mock.patch.object(comfy, "get_history", side_effect=_race_history),
            mock.patch.object(comfy, "get_comfy_queue", return_value={"queue_running": [], "queue_pending": []}),
            mock.patch.object(
                pipeline,
                "check_and_finish",
                return_value={
                    "gen_id": "gen_race",
                    "out_path": str(out_img),
                    "raw_path": None,
                    "seed": 7,
                    "prompt": "race",
                    "prompt_raw": "race",
                    "params": {},
                    "elapsed_s": 0.2,
                },
            ),
        ):
            summary = q.recover_on_start()

        self.assertEqual(summary["recovered_done"], 1)
        self.assertEqual(summary["requeued"], 0)
        self.assertEqual(q.snapshot()["items"], [])
        self.assertIsNone(q.snapshot()["current_job"])

    def test_parse_preview_frame_and_preview_route_and_batch_generate(self) -> None:
        import struct
        from fastapi.testclient import TestClient
        from fs.api.app import app

        jpeg_bytes = b"\xff\xd8\xff\xe0dummyjpegdata"
        png_bytes = b"\x89PNG\r\n\x1a\ndummypngdata"

        frame1 = struct.pack(">II", 1, 1) + jpeg_bytes
        self.assertEqual(queue_mod.parse_comfy_preview_frame(frame1), ("image/jpeg", jpeg_bytes))

        meta_ok = json.dumps({"prompt_id": "pid_match"}).encode("utf-8")
        frame4_ok = struct.pack(">II", 4, len(meta_ok)) + meta_ok + png_bytes
        self.assertEqual(
            queue_mod.parse_comfy_preview_frame(frame4_ok, expected_prompt_id="pid_match"),
            ("image/png", png_bytes),
        )
        self.assertIsNone(
            queue_mod.parse_comfy_preview_frame(frame4_ok, expected_prompt_id="pid_other")
        )
        self.assertIsNone(queue_mod.parse_comfy_preview_frame(b"badframe"))

        q = self._make_queue(poll_interval=0.05)
        q.pause()
        img_bytes = _make_png_bytes((32, 32), (20, 40, 60))
        with mock.patch("fs.api.routes_edit.queue_core.get_queue", return_value=q):
            c = TestClient(app, base_url="http://127.0.0.1:7870")
            r_empty = c.get("/api/queue/preview")
            self.assertEqual(r_empty.status_code, 204)

            q._preview_data = (7, "job_x", "image/jpeg", jpeg_bytes)
            r_prev = c.get("/api/queue/preview")
            self.assertEqual(r_prev.status_code, 200)
            self.assertEqual(r_prev.content, jpeg_bytes)
            self.assertEqual(r_prev.headers.get("x-preview-seq"), "7")

            r_bad_batch = c.post(
                "/api/generate",
                headers={"Host": "127.0.0.1:7870", "Origin": "http://127.0.0.1:7870"},
                data={"params": json.dumps({"prompt": "hi", "batch_count": 5})},
            )
            self.assertEqual(r_bad_batch.status_code, 400)

            r_batch = c.post(
                "/api/generate",
                headers={"Host": "127.0.0.1:7870", "Origin": "http://127.0.0.1:7870"},
                data={"params": json.dumps({"prompt": "cinematic night", "auto_enhance": True, "seed": 100, "batch_count": 3})},
                files={"image": ("base.png", img_bytes, "image/png")},
            )
            self.assertEqual(r_batch.status_code, 200)
            bdata = r_batch.json()
            self.assertEqual(bdata["queued_count"], 3)
            self.assertEqual(len(bdata["job_ids"]), 3)
            items = q.snapshot()["items"]
            self.assertEqual([it["seed"] for it in items], [100, 101, 102])
            batch_ids = {q.get_job_detail(jid)["params"].get("_batch_id") for jid in bdata["job_ids"]}
            self.assertEqual(len(batch_ids), 1)
            self.assertTrue(next(iter(batch_ids)))

        # Verify JobQueue caches enhanced prompt across batch siblings (enhance called once!)
        out_img = _make_png_file(self._tmp / "batch_out.png", (32, 32), (10, 20, 30))
        enh_calls: list[str] = []
        submits: list[str] = []
        logged_enhance_flags: list[bool] = []

        def _fake_enhance(text, **_kw):
            enh_calls.append(text)
            return f"enhanced {text}"

        def _fake_submit(wf, client_id=None, timeout=60.0):
            submits.append(wf["20"]["inputs"]["prompt"])
            return {"prompt_id": f"pid_b_{len(submits)}"}

        def _fake_finish(ctx, timeout=8.0):
            logged_enhance_flags.append(bool((ctx.get("log") or {}).get("enhance")))
            return {
                "gen_id": f"gen_{ctx['seed']}",
                "out_path": str(out_img),
                "raw_path": None,
                "seed": ctx["seed"],
                "prompt": ctx["prompt"],
                "prompt_raw": ctx["prompt_raw"],
                "params": {},
                "elapsed_s": 0.1,
            }

        with (
            mock.patch("fs.core.pills.load", return_value=[]),
            mock.patch("fs.core.sliders.load", return_value=[]),
            mock.patch("fs.core.enhancer.enhance_prompt", side_effect=_fake_enhance),
            mock.patch.object(comfy, "submit_prompt", side_effect=_fake_submit),
            mock.patch.object(comfy, "upload_image", return_value="up.png"),
            mock.patch.object(pipeline, "check_and_finish", side_effect=_fake_finish),
            mock.patch.object(comfy, "get_history", return_value={"pid_b_1": {"outputs": {"23": {}}}}),
        ):
            q.start(recover_async=False)
            q.resume()
            done_all = self._wait_until(
                lambda: sum(1 for ev, _ in self._events if ev == "job_done") >= 3,
                timeout=6.0,
            )
            self.assertTrue(done_all)
        self.assertEqual(len(enh_calls), 1)
        self.assertEqual(len(submits), 3)
        self.assertEqual(len(set(submits)), 1)
        self.assertEqual(logged_enhance_flags, [True, True, True])

    def test_recovered_job_http_error_does_not_wedge_queue(self) -> None:
        import urllib.error

        q = self._make_queue()
        q._poll_interval = 0.01
        job = {
            "job_id": "rec_http_err",
            "status": "running",
            "prompt_id": "pid_rec_404",
            "ctx": {"prompt_id": "pid_rec_404", "prompt_raw": "x"},
            "params": {},
        }
        q._current = job
        err_404 = urllib.error.HTTPError("http://127.0.0.1:8188/view", 404, "Not Found", {}, None)  # type: ignore[arg-type]
        with (
            mock.patch.object(pipeline, "check_and_finish", side_effect=err_404),
            mock.patch.object(comfy, "get_comfy_queue", return_value={"queue_running": [["1", "pid_rec_404"]], "queue_pending": []}),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                q._monitor_until_done(job["ctx"], None, was_recovered=True)
        self.assertIn("404", str(ctx.exception))

    def test_recover_on_start_respects_stop_requested(self) -> None:
        q = self._make_queue()
        q._current = {
            "job_id": "rec_stop_race",
            "status": "running",
            "prompt_id": "pid_stop_race",
            "ctx": {"prompt_id": "pid_stop_race", "prompt_raw": "test"},
            "params": {},
        }
        q._save_unlocked()

        def _fake_hist(_pid: str, timeout: float = 5.0):
            with q._lock:
                q._stop_requested = True
            return {}

        with (
            mock.patch.object(comfy, "get_history", side_effect=_fake_hist),
            mock.patch.object(comfy, "get_comfy_queue", return_value={"queue_running": [], "queue_pending": []}),
        ):
            res = q.recover_on_start(already_loaded=True)
        self.assertEqual(res["dropped"], 1)
        self.assertEqual(res["requeued"], 0)
        self.assertIsNone(q._current)
        self.assertEqual(q._items, [])

    def test_batch_empty_prompt_keeps_base_prompt_empty_and_last_error_recorded(self) -> None:
        img_p = self._tmp / "batch_empty.png"
        _make_png_file(img_p, (32, 32), (10, 20, 30))
        q = self._make_queue(poll_interval=0.05)
        seen: list[tuple[int, str, str]] = []

        def _fake_finish(ctx, timeout=8.0):
            seen.append((ctx["seed"], (ctx.get("log") or {}).get("base_prompt"), ctx["prompt"]))
            return {
                "gen_id": f"gen_{ctx['seed']}",
                "out_path": str(img_p),
                "raw_path": None,
                "seed": ctx["seed"],
                "prompt": ctx["prompt"],
                "prompt_raw": ctx["prompt_raw"],
                "params": ctx.get("log") or {},
                "elapsed_s": 0.1,
            }

        with (
            mock.patch("fs.core.pills.load", return_value=[{"id": "p_film", "label": "Film", "text": "35mm film grain", "hidden": False}]),
            mock.patch("fs.core.sliders.load", return_value=[]),
            mock.patch.object(comfy, "upload_image", return_value="up.png"),
            mock.patch.object(comfy, "submit_prompt", side_effect=lambda wf, **kw: {"prompt_id": f"pid_{wf['21']['inputs']['seed']}"}),
            mock.patch.object(pipeline, "check_and_finish", side_effect=_fake_finish),
        ):
            q.pause()
            raw = img_p.read_bytes()
            q.enqueue({"prompt": "", "final_prompt": "", "auto_enhance": True, "pills": ["p_film"], "seed": 201, "_batch_id": "b_empty"}, file_bytes={"image": raw})
            q.enqueue({"prompt": "", "final_prompt": "", "auto_enhance": True, "pills": ["p_film"], "seed": 202, "_batch_id": "b_empty"}, file_bytes={"image": raw})
            q.start(recover_async=False)
            q.resume()
            self.assertTrue(self._wait_until(lambda: len(seen) == 2, timeout=4.0))
        self.assertEqual([row[1] for row in seen], ["", ""])

        # Verify last_error is exposed in snapshot after failure
        with mock.patch.object(pipeline, "prepare_and_submit", side_effect=RuntimeError("boom_oom")):
            j_err = q.enqueue({"final_prompt": "fail me", "auto_enhance": False}, file_bytes={"image": img_p.read_bytes()})
            self.assertTrue(self._wait_until(lambda: (q.snapshot().get("last_error") or {}).get("job_id") == j_err["job_id"], timeout=4.0))
        last_err = q.snapshot()["last_error"]
        self.assertEqual(last_err["job_id"], j_err["job_id"])
        self.assertFalse(last_err["interrupted"])
        self.assertIn("boom_oom", last_err["message"])


if __name__ == "__main__":
    unittest.main()
