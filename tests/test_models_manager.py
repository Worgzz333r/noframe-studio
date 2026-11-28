# -*- coding: utf-8 -*-
"""Tests for models inventory, config model fields, open-folder targets, and resumable HF downloader."""
from __future__ import annotations

import http.server
import os
import shutil
import socketserver
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from fs.api import app as app_mod
from fs.core import comfy, config, models_manager, queue as queue_mod

HEADERS = {
    "Host": "127.0.0.1:7860",
    "Origin": "http://127.0.0.1:7860",
}


class _RangeHandler(http.server.BaseHTTPRequestHandler):
    payload: bytes = b""
    slow_chunk: bool = False
    requests_log: list[dict[str, str]] = []

    def log_message(self, _format: str, *_args) -> None:
        return

    def do_GET(self) -> None:
        rng = self.headers.get("Range")
        self.requests_log.append({"path": self.path, "range": rng or ""})
        data = self.payload
        total = len(data)

        if rng and rng.startswith("bytes="):
            spec = rng[6:].split(",", 1)[0].strip()
            start_s, end_s = spec.split("-", 1)
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else total - 1
            if start >= total or start < 0:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.end_headers()
                return
            end = min(end, total - 1)
            slice_bytes = data[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Content-Length", str(len(slice_bytes)))
            self.end_headers()
            self._write_bytes(slice_bytes)
            return

        self.send_response(200)
        self.send_header("Content-Length", str(total))
        self.end_headers()
        self._write_bytes(data)

    def _write_bytes(self, blob: bytes) -> None:
        if not self.slow_chunk:
            self.wfile.write(blob)
            return
        step = 32 * 1024
        for off in range(0, len(blob), step):
            try:
                self.wfile.write(blob[off : off + step])
                self.wfile.flush()
                time.sleep(0.05)
            except OSError:
                break


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class TestModelsManager(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="fs_models_"))
        self._comfy_dir = self._tmp / "ComfyUI"
        self._llm_dir = self._tmp / "llm"
        self._hist_dir = self._tmp / "history"
        self._cfg_file = self._tmp / "app_config.json"
        self._ui_file = self._tmp / "ui_settings_v2.json"
        self._jobs_file = self._tmp / "fs_jobs.json"
        self._staging = self._tmp / "staging"

        for sub in (
            "models/diffusion_models",
            "models/text_encoders",
            "models/vae",
            "models/upscale_models",
        ):
            (self._comfy_dir / sub).mkdir(parents=True, exist_ok=True)
        (self._llm_dir / "models").mkdir(parents=True, exist_ok=True)
        self._hist_dir.mkdir(parents=True, exist_ok=True)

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
        config.save_app_config(
            {
                "comfy_dir": str(self._comfy_dir),
                "llm_dir": str(self._llm_dir),
                "output_dir": str(self._hist_dir),
            }
        )
        self.client = TestClient(app_mod.app)

    def tearDown(self) -> None:
        self._q.stop(timeout=2.0)
        for p in self._patches:
            p.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_inventory_scans_slots_mmproj_and_partials(self) -> None:
        (self._comfy_dir / "models/diffusion_models/qwen-image-2.1-UC-Q6_K-int8.safetensors").write_bytes(b"unet")
        (self._comfy_dir / "models/text_encoders/qwen3vl_8b_w4a8.safetensors").write_bytes(b"clip")
        (self._comfy_dir / "models/vae/qwen_image_2.1_vae_bf16.safetensors").write_bytes(b"vae")
        (self._llm_dir / "llama-server.exe").write_bytes(b"exe")
        (self._llm_dir / "models/Qwen3-VL-4B-Q4_K_M.gguf").write_bytes(b"llm1")
        (self._llm_dir / "models/mmproj-F16.gguf").write_bytes(b"mm1")
        (self._llm_dir / "models/Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf.part").write_bytes(b"123456")

        r = self.client.get("/api/models/inventory", headers=HEADERS)
        self.assertEqual(r.status_code, 200)
        inv = r.json()

        self.assertTrue(inv["summary"]["all_comfy_ready"])
        self.assertEqual(inv["summary"]["comfy_ready"], 3)
        self.assertEqual(inv["summary"]["llm_ready"], 2)
        self.assertTrue(inv["summary"]["llm_exe_ok"])

        llm_files = [f["name"] for f in inv["slots"]["llm_model"]["files"]]
        mm_files = [f["name"] for f in inv["slots"]["llm_mmproj"]["files"]]
        self.assertEqual(llm_files, ["Qwen3-VL-4B-Q4_K_M.gguf"])
        self.assertEqual(mm_files, ["mmproj-F16.gguf"])

        ablit = next(c for c in inv["catalog"] if c["id"] == "huihui_qwen3vl_4b_ablit_q4")
        self.assertFalse(ablit["installed"])
        self.assertEqual(ablit["partial_bytes"], 6)

    def test_config_comfy_models_validation_and_workflow_wiring(self) -> None:
        r_bad_dot = self.client.put(
            "/api/config",
            headers=HEADERS,
            json={"comfy_unet": r"..\evil.safetensors"},
        )
        self.assertEqual(r_bad_dot.status_code, 400)

        r_bad_unc = self.client.put(
            "/api/config",
            headers=HEADERS,
            json={"comfy_vae": "//server/share/vae.safetensors"},
        )
        self.assertEqual(r_bad_unc.status_code, 400)

        r_ok = self.client.put(
            "/api/config",
            headers=HEADERS,
            json={
                "comfy_unet": "custom_unet.safetensors",
                "comfy_clip": "custom_clip.safetensors",
                "comfy_vae": "custom_vae.safetensors",
                "comfy_upscaler": "custom_up.pth",
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        cfg = r_ok.json()["config"]
        self.assertEqual(cfg["comfy_unet"], "custom_unet.safetensors")
        self.assertEqual(config.comfy_unet(), "custom_unet.safetensors")

        wf = comfy.build_qwen_workflow(
            image_names=["a.png"],
            prompt="test",
            seed=1,
            upscale=(1024, 1024),
            upscale_method="ultrasharp",
            unet_name=config.comfy_unet(),
            clip_name=config.comfy_clip(),
            vae_name=config.comfy_vae(),
            upscaler_name=config.comfy_upscaler(),
        )
        self.assertEqual(wf["3"]["inputs"]["unet_name"], "custom_unet.safetensors")
        self.assertEqual(wf["1"]["inputs"]["clip_name"], "custom_clip.safetensors")
        self.assertEqual(wf["2"]["inputs"]["vae_name"], "custom_vae.safetensors")
        self.assertEqual(wf["41"]["inputs"]["model_name"], "custom_up.pth")

    def test_download_url_validation_and_ssrf_guard(self) -> None:
        for bad in (
            "file:///C:/Windows/win.ini",
            "http://127.0.0.1:8080/model.gguf",
            "https://evil.example.com/model.gguf",
            "https://huggingface.co/",
        ):
            with self.assertRaises(ValueError):
                models_manager.normalize_and_validate_download_url(bad)

        blob_url = "https://huggingface.co/owner/repo/blob/main/models/test.gguf"
        self.assertEqual(
            models_manager.normalize_and_validate_download_url(blob_url),
            "https://huggingface.co/owner/repo/resolve/main/models/test.gguf",
        )

        # API route must reject non-HF URLs with 400
        r = self.client.post(
            "/api/models/download",
            headers=HEADERS,
            json={"custom_url": "http://127.0.0.1:9999/test.gguf", "slot": "llm_model"},
        )
        self.assertEqual(r.status_code, 400)

    def test_downloader_200_resume_206_and_pause(self) -> None:
        payload = bytes((i % 251 for i in range(600 * 1024)))
        _RangeHandler.payload = payload
        _RangeHandler.slow_chunk = False
        _RangeHandler.requests_log = []

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        events: list[dict] = []
        mgr.set_emitter(lambda _ev, data: events.append(data))
        try:
            # 1. Full 200 download with activate=True
            dl1 = mgr.enqueue(
                custom_url=f"http://127.0.0.1:{port}/test_ablit.gguf",
                slot="llm_model",
                activate=True,
            )
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                cur = next(x for x in mgr.list_downloads() if x["id"] == dl1["id"])
                if cur["status"] in ("done", "error"):
                    break
                time.sleep(0.05)
            cur = next(x for x in mgr.list_downloads() if x["id"] == dl1["id"])
            self.assertEqual(cur["status"], "done", msg=cur.get("error"))
            target1 = self._llm_dir / "models/test_ablit.gguf"
            self.assertTrue(target1.is_file())
            self.assertEqual(target1.read_bytes(), payload)
            self.assertEqual(config.llm_model(), "test_ablit.gguf")

            # 2. Resume 206 from pre-existing .part file
            part2 = self._llm_dir / "models/resumed_model.gguf.part"
            split = 250 * 1024
            part2.write_bytes(payload[:split])
            dl2 = mgr.enqueue(
                custom_url=f"http://127.0.0.1:{port}/resumed_model.gguf",
                slot="llm_model",
                activate=False,
            )
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                cur2 = next(x for x in mgr.list_downloads() if x["id"] == dl2["id"])
                if cur2["status"] in ("done", "error"):
                    break
                time.sleep(0.05)
            cur2 = next(x for x in mgr.list_downloads() if x["id"] == dl2["id"])
            self.assertEqual(cur2["status"], "done", msg=cur2.get("error"))
            self.assertFalse(part2.exists())
            self.assertEqual((self._llm_dir / "models/resumed_model.gguf").read_bytes(), payload)
            self.assertTrue(any(r["range"] == f"bytes={split}-" for r in _RangeHandler.requests_log))

            # 3. Pause keeps .part file
            _RangeHandler.slow_chunk = True
            dl3 = mgr.enqueue(
                custom_url=f"http://127.0.0.1:{port}/paused_model.gguf",
                slot="llm_model",
                activate=False,
            )
            time.sleep(0.15)
            mgr.pause_download(dl3["id"])
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                cur3 = next(x for x in mgr.list_downloads() if x["id"] == dl3["id"])
                if cur3["status"] == "paused":
                    break
                time.sleep(0.05)
            self.assertEqual(cur3["status"], "paused")
            self.assertIn("url", cur3)
            self.assertTrue(cur3["url"].endswith("/paused_model.gguf"))
            self.assertTrue((self._llm_dir / "models/paused_model.gguf.part").is_file())
            self.assertGreater(len(events), 0)
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()

    def test_open_folder_model_targets(self) -> None:
        with mock.patch("os.startfile", create=True) as m_start:
            for tgt in ("comfy_unet", "comfy_clip", "comfy_vae", "comfy_upscaler", "llm", "llm_models"):
                r = self.client.post("/api/system/open-folder", headers=HEADERS, json={"target": tgt})
                self.assertEqual(r.status_code, 200, msg=tgt)
            self.assertEqual(m_start.call_count, 6)
