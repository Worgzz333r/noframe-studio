# -*- coding: utf-8 -*-
"""Tests for models inventory, config model fields, open-folder targets, and resumable HF downloader."""
from __future__ import annotations

import hashlib
import http.server
import io
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from fs.api import app as app_mod, routes_system
from fs.core import comfy, config, models_manager, queue as queue_mod

HEADERS = {
    "Host": "127.0.0.1:7870",
    "Origin": "http://127.0.0.1:7870",
}


class _RangeHandler(http.server.BaseHTTPRequestHandler):
    payload: bytes = b""
    slow_chunk: bool = False
    etag_sha256: str = ""
    cdn_etag: str = ""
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
                if self.etag_sha256:
                    self.send_header("X-Linked-Etag", f'"{self.etag_sha256}"')
                self.end_headers()
                return
            end = min(end, total - 1)
            slice_bytes = data[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Content-Length", str(len(slice_bytes)))
            if self.etag_sha256:
                self.send_header("X-Linked-Etag", f'"{self.etag_sha256}"')
            self.end_headers()
            self._write_bytes(slice_bytes)
            return

        self.send_response(200)
        self.send_header("Content-Length", str(total))
        if self.etag_sha256:
            self.send_header("X-Linked-Etag", f'"{self.etag_sha256}"')
        if self.cdn_etag:
            self.send_header("ETag", f'"{self.cdn_etag}"')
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
        (self._comfy_dir / "main.py").write_bytes(b"# comfy stub\n")
        py_stub = self._comfy_dir / ".venv" / "Scripts" / "python.exe"
        py_stub.parent.mkdir(parents=True, exist_ok=True)
        py_stub.write_bytes(b"")
        (self._llm_dir / "models").mkdir(parents=True, exist_ok=True)
        (self._llm_dir / "llama-server.exe").write_bytes(b"exe")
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
        (self._comfy_dir / "models/diffusion_models/qwen-image-2.1-UC-int8_convrot.safetensors").write_bytes(b"unet")
        (self._comfy_dir / "models/text_encoders/qwen3vl_8b_w4a8.safetensors").write_bytes(b"clip")
        (self._comfy_dir / "models/vae/qwen_image_2.1_vae_bf16.safetensors").write_bytes(b"vae")
        (self._llm_dir / "llama-server.exe").write_bytes(b"exe")
        (self._llm_dir / "models/Qwen3-VL-4B-Q4_K_M.gguf").write_bytes(b"llm1")
        (self._llm_dir / "models/mmproj-F16.gguf").write_bytes(b"mm1")
        (self._llm_dir / "models/Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf.part").write_bytes(b"123456")

        self.client.put(
            "/api/config",
            headers=HEADERS,
            json={"llm_model": "Qwen3-VL-4B-Q4_K_M.gguf"},
        )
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
            "http://modelscope.cn/models/org/repo/resolve/master/model.safetensors",
            "https://localhost/model.safetensors",
            "https://127.0.0.1/model.safetensors",
            "https://10.0.0.5/model.safetensors",
            "https://172.16.0.1/model.safetensors",
            "https://192.168.1.10/model.safetensors",
            "https://169.254.169.254/latest/meta-data/",
            "https://[::1]/model.safetensors",
            "https://[fc00::1]/model.safetensors",
            "https://user:pass@example.com/model.safetensors",
            "https://example.com/",
            "https://internal.local/model.safetensors",
            "https://huggingface.co/",
            "https://huggingface.co/x",
            "https://huggingface.co/owner/repo",
            "https://huggingface.co/owner/repo/resolve/main/",
            "https://huggingface.co/owner/repo/tree/main/model.gguf",
        ):
            with self.assertRaises(ValueError, msg=bad):
                models_manager.normalize_and_validate_download_url(bad)

        # Public non-HF HTTPS URLs must now be allowed
        for good in (
            "https://modelscope.cn/models/Comfy-Org/z_image_turbo/resolve/master/split_files/vae/ae.safetensors",
            "https://civitai.com/api/download/models/12345",
            "https://cdn.example.org/weights/custom_model.safetensors",
        ):
            self.assertEqual(models_manager.normalize_and_validate_download_url(good), good)

        blob_url = "https://huggingface.co/owner/repo/blob/main/models/test.gguf"
        self.assertEqual(
            models_manager.normalize_and_validate_download_url(blob_url),
            "https://huggingface.co/owner/repo/resolve/main/models/test.gguf",
        )
        branch_slash_url = "https://hf.co/owner/repo/blob/refs/pr/1/sub/model.gguf?download=true"
        self.assertEqual(
            models_manager.normalize_and_validate_download_url(branch_slash_url),
            "https://hf.co/owner/repo/resolve/refs/pr/1/sub/model.gguf?download=true",
        )

        # API route must reject local/private HTTP URLs with 400
        r = self.client.post(
            "/api/models/download",
            headers=HEADERS,
            json={"custom_url": "http://127.0.0.1:9999/test.gguf", "slot": "llm_model"},
        )
        self.assertEqual(r.status_code, 400)
        r_priv = self.client.post(
            "/api/models/download",
            headers=HEADERS,
            json={"custom_url": "https://192.168.1.50/test.gguf", "slot": "llm_model"},
        )
        self.assertEqual(r_priv.status_code, 400)

    def test_target_filename_windows_guard_and_slot_extensions(self) -> None:
        for bad in (
            "C:evil.gguf",
            "x.gguf:ads.gguf",
            "CON.gguf",
            "nul.gguf",
            "COM1.gguf",
            "../a.gguf",
            "a/b.gguf",
            r"a\b.gguf",
            "bad\x01.gguf",
            "trail.gguf.",
            "partial.gguf.part",
        ):
            with self.assertRaises(ValueError, msg=bad):
                models_manager._validate_target_filename(bad, "llm_model")

        # B2: .gguf must be rejected for ComfyUI unet/clip slots, accepted for llm_model
        with self.assertRaises(ValueError):
            models_manager._validate_target_filename("model.gguf", "unet")
        with self.assertRaises(ValueError):
            models_manager._validate_target_filename("enc.gguf", "clip")
        self.assertEqual(models_manager._validate_target_filename("model.safetensors", "unet"), "model.safetensors")
        self.assertEqual(models_manager._validate_target_filename("enc.safetensors", "clip"), "enc.safetensors")
        self.assertEqual(models_manager._validate_target_filename("llm.gguf", "llm_model"), "llm.gguf")

        r_gguf_unet = self.client.post(
            "/api/models/download",
            headers=HEADERS,
            json={"custom_url": "https://huggingface.co/owner/repo/resolve/main/model.gguf", "slot": "unet"},
        )
        self.assertEqual(r_gguf_unet.status_code, 400)

        mgr = models_manager.ModelDownloadManager()
        with mock.patch.object(models_manager, "_validate_target_filename", return_value=r"..\escape.gguf"):
            with self.assertRaises(ValueError):
                mgr.enqueue(
                    custom_url="https://huggingface.co/owner/repo/resolve/main/escape.gguf",
                    slot="llm_model",
                )

    def test_inventory_alias_matching(self) -> None:
        (self._llm_dir / "models/Qwen3-VL-4B-Q4_K_M.gguf").write_bytes(b"alias-llm")
        r = self.client.get("/api/models/inventory", headers=HEADERS)
        self.assertEqual(r.status_code, 200)
        inv = r.json()
        stock = next(c for c in inv["catalog"] if c["id"] == "stock_qwen3vl_4b_q4")
        self.assertTrue(stock["installed"])
        self.assertEqual(stock["local_name"], "Qwen3-VL-4B-Q4_K_M.gguf")

    def test_subfolder_workflow_and_strict_preflight_matching(self) -> None:
        wf = comfy.build_qwen_workflow(
            image_names=[],
            prompt="test",
            seed=7,
            lora="sub/my_lora.safetensors",
            upscale=(1024, 1024),
            upscale_method="ultrasharp",
            unet_name="sub/unet.safetensors",
            clip_name="sub/clip.safetensors",
            vae_name="sub/vae.safetensors",
            upscaler_name="sub/up.pth",
        )
        self.assertEqual(wf["3"]["inputs"]["unet_name"], "sub/unet.safetensors".replace("/", os.sep))
        self.assertEqual(wf["1"]["inputs"]["clip_name"], "sub/clip.safetensors".replace("/", os.sep))
        self.assertEqual(wf["2"]["inputs"]["vae_name"], "sub/vae.safetensors".replace("/", os.sep))
        self.assertEqual(wf["3b"]["inputs"]["lora_name"], "sub/my_lora.safetensors".replace("/", os.sep))
        self.assertEqual(wf["41"]["inputs"]["model_name"], "sub/up.pth".replace("/", os.sep))

        self.assertFalse(routes_system._match_model_in_choices(["other/m.safetensors"], "sub/m.safetensors"))
        self.assertTrue(routes_system._match_model_in_choices([r"sub\m.safetensors"], "sub/m.safetensors"))
        self.assertTrue(routes_system._match_model_in_choices(["sub/m.safetensors"], "m.safetensors"))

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
            part3 = self._llm_dir / "models/paused_model.gguf.part"
            part_deadline = time.monotonic() + 3.0
            while time.monotonic() < part_deadline and not part3.is_file():
                time.sleep(0.05)
            time.sleep(0.1)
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

    def test_pause_emits_pausing_and_rejects_conflict(self) -> None:
        payload = bytes((i % 251 for i in range(1024 * 1024)))
        _RangeHandler.payload = payload
        _RangeHandler.slow_chunk = True
        _RangeHandler.requests_log = []

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        statuses: list[str] = []
        mgr.set_emitter(lambda _ev, data: statuses.append(data["status"]))
        try:
            dl = mgr.enqueue(
                custom_url=f"http://127.0.0.1:{port}/pausing_model.gguf",
                slot="llm_model",
                activate=False,
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and "downloading" not in statuses:
                time.sleep(0.02)
            snap = mgr.pause_download(dl["id"])
            self.assertIsNotNone(snap)
            self.assertIn(snap["status"], ("pausing", "paused"))
            with mgr._lock:
                prev_status = mgr._items[dl["id"]]["status"]
                mgr._items[dl["id"]]["status"] = "pausing"
                with self.assertRaises(models_manager.DownloadConflictError):
                    mgr.enqueue(
                        custom_url=f"http://127.0.0.1:{port}/pausing_model.gguf",
                        slot="llm_model",
                        activate=False,
                    )
                if prev_status == "paused":
                    mgr._items[dl["id"]]["status"] = prev_status
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                cur = next(x for x in mgr.list_downloads() if x["id"] == dl["id"])
                if cur["status"] == "paused":
                    break
                time.sleep(0.03)
            self.assertEqual(cur["status"], "paused")
            self.assertNotIn("error", statuses)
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

            # B11: fallback to models/unet or models/clip when active model lives there
            (self._comfy_dir / "models/unet").mkdir(parents=True, exist_ok=True)
            (self._comfy_dir / "models/unet/legacy_unet.safetensors").write_bytes(b"u")
            config.save_app_config({"comfy_unet": "legacy_unet.safetensors"})
            r_unet = self.client.post("/api/system/open-folder", headers=HEADERS, json={"target": "comfy_unet"})
            self.assertEqual(r_unet.status_code, 200)
            self.assertEqual(Path(r_unet.json()["path"]), self._comfy_dir / "models/unet")

            (self._comfy_dir / "models/clip").mkdir(parents=True, exist_ok=True)
            (self._comfy_dir / "models/clip/legacy_clip.safetensors").write_bytes(b"c")
            config.save_app_config({"comfy_clip": "legacy_clip.safetensors"})
            r_clip = self.client.post("/api/system/open-folder", headers=HEADERS, json={"target": "comfy_clip"})
            self.assertEqual(r_clip.status_code, 200)
            self.assertEqual(Path(r_clip.json()["path"]), self._comfy_dir / "models/clip")

    def test_config_windows_path_guards_and_python_fallback(self) -> None:
        for bad_dir in (r"\/evil\share", r"/\evil\share", "C:relative", "D:"):
            with self.assertRaises(ValueError, msg=bad_dir):
                config.save_app_config({"comfy_dir": bad_dir})

        for bad_model in (
            r"C:\abs\model.safetensors",
            "C:evil.safetensors",
            r"\root\model.safetensors",
            "model.safetensors:ads",
            "CON.safetensors",
            r"sub\..\model.safetensors",
        ):
            with self.assertRaises(ValueError, msg=bad_model):
                config.save_app_config({"comfy_unet": bad_model})

        with self.assertRaises(ValueError):
            config.save_app_config({"history_limit": True})

        with self.assertRaises(ValueError):
            config.save_app_config({"comfy_extra_args": '--dir "unclosed'})

        self.assertEqual(config.resolve_path(r"\/evil\share"), "")
        self.assertEqual(config.resolve_path("C:evil"), "")
        self.assertEqual(config.resolve_llm_file(str(self._llm_dir), "C:evil.gguf"), "")
        self.assertEqual(config.resolve_llm_file(str(self._llm_dir), r"\Windows\win.ini"), "")

        with mock.patch.object(config, "ROOT_DIR", self._tmp / "no_venv_root"), mock.patch.object(
            config, "comfy_python", return_value=""
        ):
            resolved = config.resolve_comfy_python(str(self._tmp / "empty_comfy"))
            self.assertEqual(resolved, sys.executable)

    def test_cancel_download_and_discard_partial_routes(self) -> None:
        payload = bytes((i % 251 for i in range(1024 * 1024)))
        _RangeHandler.payload = payload
        _RangeHandler.slow_chunk = True
        _RangeHandler.requests_log = []

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        events: list[dict] = []
        mgr.set_emitter(lambda _ev, data: events.append(data))
        try:
            # 1. Cancel paused download removes item & .part
            dl = mgr.enqueue(
                custom_url=f"http://127.0.0.1:{port}/cancel_me.gguf",
                slot="llm_model",
                activate=False,
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not any(e["status"] == "downloading" for e in events):
                time.sleep(0.02)

            # Cancel while actively downloading -> transitions through cancelling to cancelled & removes .part
            snap = mgr.cancel_download(dl["id"])
            self.assertIsNotNone(snap)
            self.assertIn(snap["status"], ("cancelling", "cancelled"))
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if not any(x["id"] == dl["id"] for x in mgr.list_downloads()):
                    break
                time.sleep(0.03)
            self.assertFalse(any(x["id"] == dl["id"] for x in mgr.list_downloads()))
            self.assertFalse((self._llm_dir / "models/cancel_me.gguf.part").exists())
            self.assertTrue(any(e["status"] == "cancelled" for e in events))

            # 2. Discard orphaned .part via catalog API route
            cat_item = models_manager.MODEL_CATALOG[0]
            slot_def = models_manager.MODEL_SLOTS[cat_item["slot"]]
            base_dir = Path(config.llm_dir() if slot_def["group"] == "llm" else config.comfy_dir())
            orphan_part = base_dir / slot_def["primary_dir"] / (cat_item["filename"] + ".part")
            orphan_part.parent.mkdir(parents=True, exist_ok=True)
            orphan_part.write_bytes(b"partial-bytes")
            with mock.patch("fs.api.routes_models.models_manager.get_downloader", return_value=mgr):
                r_disc = self.client.post(
                    f"/api/models/catalog/{cat_item['id']}/discard-partial",
                    headers=HEADERS,
                )
                self.assertEqual(r_disc.status_code, 200)
                self.assertTrue(r_disc.json()["removed"])
                self.assertFalse(orphan_part.exists())

                r_404 = self.client.post("/api/models/download/nonexistent_id/cancel", headers=HEADERS)
                self.assertEqual(r_404.status_code, 404)
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()

    def test_delete_local_model_api_and_guards(self) -> None:
        target = self._comfy_dir / "models/diffusion_models/removable.safetensors"
        target.write_bytes(b"weights")

        r_bad = self.client.post(
            "/api/models/delete",
            headers=HEADERS,
            json={"slot": "unet", "name": "../escape.safetensors"},
        )
        self.assertEqual(r_bad.status_code, 400)

        r_404 = self.client.post(
            "/api/models/delete",
            headers=HEADERS,
            json={"slot": "unet", "name": "nonexistent.safetensors"},
        )
        self.assertEqual(r_404.status_code, 404)

        with mock.patch.object(self._q, "snapshot", return_value={"running": True, "current_job": "j1", "items": []}):
            r_busy = self.client.post(
                "/api/models/delete",
                headers=HEADERS,
                json={"slot": "unet", "name": "removable.safetensors"},
            )
            self.assertEqual(r_busy.status_code, 409)
            self.assertTrue(target.is_file())

        r_ok = self.client.post(
            "/api/models/delete",
            headers=HEADERS,
            json={"slot": "unet", "name": "removable.safetensors"},
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertTrue(r_ok.json()["ok"])
        self.assertFalse(target.exists())

    def test_download_sha256_etag_mismatch_removes_part(self) -> None:
        _RangeHandler.payload = b"hello-corrupted-payload"
        _RangeHandler.slow_chunk = False
        _RangeHandler.etag_sha256 = "0" * 64
        _RangeHandler.requests_log = []

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        try:
            dl = mgr.enqueue(
                custom_url=f"http://127.0.0.1:{port}/bad_hash.gguf",
                slot="llm_model",
                activate=False,
            )
            deadline = time.monotonic() + 5.0
            final_rec = None
            while time.monotonic() < deadline:
                cur = next((x for x in mgr.list_downloads() if x["id"] == dl["id"]), None)
                if cur and cur["status"] in ("done", "error"):
                    final_rec = cur
                    break
                time.sleep(0.03)
            self.assertIsNotNone(final_rec)
            self.assertEqual(final_rec["status"], "error")
            self.assertIn("SHA256 mismatch", final_rec["error"])
            self.assertEqual(final_rec["downloaded_bytes"], 0)
            self.assertEqual(final_rec["pct"], 0.0)
            self.assertFalse((self._llm_dir / "models/bad_hash.gguf").exists())
            self.assertFalse((self._llm_dir / "models/bad_hash.gguf.part").exists())
        finally:
            _RangeHandler.etag_sha256 = ""
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()

    def test_download_ignores_cdn_etag_xet_hash(self) -> None:
        _RangeHandler.payload = b"valid-model-bytes-from-xet-cdn"
        _RangeHandler.slow_chunk = False
        _RangeHandler.etag_sha256 = ""
        _RangeHandler.cdn_etag = "f" * 64  # Simulates HF XetHub CDN ETag (Xet Merkle hash, NOT SHA256)
        _RangeHandler.requests_log = []

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        try:
            dl = mgr.enqueue(
                custom_url=f"http://127.0.0.1:{port}/xet_ok.gguf",
                slot="llm_model",
                activate=False,
            )
            deadline = time.monotonic() + 5.0
            final_rec = None
            while time.monotonic() < deadline:
                cur = next((x for x in mgr.list_downloads() if x["id"] == dl["id"]), None)
                if cur and cur["status"] in ("done", "error"):
                    final_rec = cur
                    break
                time.sleep(0.03)
            self.assertIsNotNone(final_rec)
            self.assertEqual(final_rec["status"], "done")
            self.assertTrue((self._llm_dir / "models/xet_ok.gguf").is_file())
        finally:
            _RangeHandler.cdn_etag = ""
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()

    def test_sam2_variant_select_and_delete(self) -> None:
        from fs.core import sam_wand

        models_root = self._tmp / "sam_models_root"
        tiny_dir = models_root / "models" / "sam2" / "onnx"
        base_dir = models_root / "models" / "sam2_base_plus" / "onnx"
        tiny_dir.mkdir(parents=True)
        base_dir.mkdir(parents=True)
        for d in (tiny_dir, base_dir):
            for fname in (
                "vision_encoder.onnx",
                "vision_encoder.onnx_data",
                "prompt_encoder_mask_decoder.onnx",
                "prompt_encoder_mask_decoder.onnx_data",
            ):
                (d / fname).write_bytes(b"onnx")

        orig_cands = list(sam_wand._CANDIDATES)
        sam_wand._CANDIDATES[:] = [
            ("sam2.1-base-plus", models_root / "models" / "sam2_base_plus"),
            ("sam2.1-tiny", models_root / "models" / "sam2"),
        ]
        try:
            with mock.patch.object(config, "ROOT_DIR", models_root), mock.patch.object(
                sam_wand, "ROOT_DIR", models_root
            ), mock.patch.object(sam_wand, "preload_async"):
                sam_wand.reset_sessions()
                # Switch to tiny
                r_tiny = self.client.put("/api/config", headers=HEADERS, json={"sam_variant": "sam2.1-tiny"})
                self.assertEqual(r_tiny.status_code, 200)
                self.assertEqual(sam_wand.active_model_name(), "sam2.1-tiny")

                inv = self.client.get("/api/models/inventory", headers=HEADERS).json()
                self.assertEqual(inv["sam"]["configured_variant"], "sam2.1-tiny")
                v_by_id = {v["id"]: v for v in inv["sam"]["variants"]}
                self.assertTrue(v_by_id["sam2.1-tiny"]["active"])
                self.assertFalse(v_by_id["sam2.1-base-plus"]["active"])

                # Switch off
                r_off = self.client.put("/api/config", headers=HEADERS, json={"sam_variant": "off"})
                self.assertEqual(r_off.status_code, 200)
                self.assertFalse(sam_wand.is_sam_available())

                # Switch back to auto and delete tiny
                self.client.put("/api/config", headers=HEADERS, json={"sam_variant": "auto"})
                r_del = self.client.post("/api/models/sam/delete", headers=HEADERS, json={"variant": "sam2.1-tiny"})
                self.assertEqual(r_del.status_code, 200)
                self.assertFalse((models_root / "models" / "sam2").exists())
                self.assertEqual(sam_wand.active_model_name(), "sam2.1-base-plus")
        finally:
            sam_wand._CANDIDATES[:] = orig_cands
            sam_wand.reset_sessions()

    def test_hf_token_header_attached_for_hf_host(self) -> None:
        with mock.patch.dict(os.environ, {"HF_TOKEN": "hf_test_secret_123"}):
            hf_headers = models_manager._hf_auth_headers(
                "https://huggingface.co/owner/repo/resolve/main/model.gguf"
            )
            self.assertEqual(hf_headers.get("Authorization"), "Bearer hf_test_secret_123")

            other_headers = models_manager._hf_auth_headers(
                "http://127.0.0.1:8000/model.gguf"
            )
            self.assertNotIn("Authorization", other_headers)

    def test_http_416_verifies_redirect_linked_sha256_and_blocks_http_downgrade_redirect(self) -> None:
        import hashlib
        import io
        import urllib.error
        import urllib.request

        # 1. _HFRedirectHandler strips Authorization on non-HF host and refuses http:// downgrade
        handler = models_manager._HFRedirectHandler(allow_localhost=False)
        req = urllib.request.Request(
            "https://huggingface.co/owner/repo/resolve/main/m.gguf",
            headers={"Authorization": "Bearer hf_secret"},
        )
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(req, io.BytesIO(), 302, "Found", {}, "http://huggingface.co/downgraded.gguf")

        with mock.patch.object(models_manager, "_assert_resolved_host_public"):
            cdn_req = handler.redirect_request(
                req,
                io.BytesIO(),
                302,
                "Found",
                {"X-Linked-Etag": '"' + ("a" * 64) + '"'},
                "https://cdn-lfs.huggingface.co/blob/abc",
            )
        self.assertEqual(handler.linked_sha256, "a" * 64)
        self.assertNotIn("Authorization", cdn_req.headers)

        # 2. HTTP 416 resume with X-Linked-Etag only on 302 redirect still catches corrupted .part
        good_payload = b"valid_model_bytes_" * 100
        expected_sha = hashlib.sha256(good_payload).hexdigest()

        class _Redirect416Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", "/cdn")
                    self.send_header("X-Linked-Etag", f'"{expected_sha}"')
                    self.end_headers()
                    return
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(good_payload)}")
                self.end_headers()

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _Redirect416Handler)
        port = srv.server_address[1]
        st = threading.Thread(target=srv.serve_forever, daemon=True)
        st.start()
        try:
            dest_dir = self._tmp / "dl_416"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_file = dest_dir / "model.gguf"
            part_file = dest_dir / "model.gguf.part"
            part_file.write_bytes(b"X" * len(good_payload))  # same size, corrupted content

            mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
            with self.assertRaises(RuntimeError) as ctx:
                mgr._stream_http_to_part(
                    "dl_416_test",
                    f"http://127.0.0.1:{port}/start",
                    str(dest_dir),
                    str(dest_file),
                    str(part_file),
                    threading.Event(),
                )
            self.assertIn("SHA256", str(ctx.exception))
            self.assertFalse(dest_file.exists())
            self.assertFalse(part_file.exists())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_download_auto_retries_on_transient_error_and_resumes(self) -> None:
        import hashlib

        payload = b"retry_resume_payload_" * 2048  # ~43 KB
        split_at = len(payload) // 2
        expected_sha = hashlib.sha256(payload).hexdigest()
        req_ranges: list[str] = []
        attempt_no = {"n": 0}

        class _FlakyRangeHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args) -> None:
                return

            def do_GET(self) -> None:
                attempt_no["n"] += 1
                rng = self.headers.get("Range") or ""
                req_ranges.append(rng)
                if attempt_no["n"] == 1:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("X-Linked-Etag", f'"{expected_sha}"')
                    self.end_headers()
                    self.wfile.write(payload[:split_at])
                    self.wfile.flush()
                    return
                start = 0
                if rng.startswith("bytes="):
                    start = int(rng[6:].split("-", 1)[0] or "0")
                rem = payload[start:]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
                self.send_header("Content-Length", str(len(rem)))
                self.send_header("X-Linked-Etag", f'"{expected_sha}"')
                self.end_headers()
                self.wfile.write(rem)

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _FlakyRangeHandler)
        port = srv.server_address[1]
        st = threading.Thread(target=srv.serve_forever, daemon=True)
        st.start()
        try:
            dest_dir = self._tmp / "dl_retry"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_file = dest_dir / "model.gguf"
            part_file = dest_dir / "model.gguf.part"
            retry_msgs: list[str] = []

            mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
            with mock.patch.object(models_manager, "_RETRY_DELAYS_S", (0.01, 0.01)):
                status, final_b, total_b = mgr._stream_http_to_part(
                    "dl_retry_test",
                    f"http://127.0.0.1:{port}/model.gguf",
                    str(dest_dir),
                    str(dest_file),
                    str(part_file),
                    threading.Event(),
                    on_retry=lambda _c, _t, msg: retry_msgs.append(msg),
                )
            self.assertEqual(status, "ok")
            self.assertEqual(final_b, len(payload))
            self.assertEqual(total_b, len(payload))
            self.assertEqual(dest_file.read_bytes(), payload)
            self.assertEqual(len(req_ranges), 2)
            self.assertEqual(req_ranges[1], f"bytes={split_at}-")
            self.assertTrue(any("retrying (1/2)" in m for m in retry_msgs))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_download_formats_dns_error_cleanly_after_retries_exhausted(self) -> None:
        import urllib.error

        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        try:
            with (
                mock.patch.object(models_manager, "_RETRY_DELAYS_S", (0.01,)),
                mock.patch(
                    "urllib.request.OpenerDirector.open",
                    side_effect=urllib.error.URLError(OSError(11001, "getaddrinfo failed")),
                ),
            ):
                rec = mgr.enqueue(
                    custom_url="https://huggingface.co/owner/repo/resolve/main/dns_fail.gguf",
                    slot="llm_model",
                    activate=False,
                )
                final_rec = None
                for _ in range(100):
                    cur = next((d for d in mgr.list_downloads() if d["id"] == rec["id"]), None)
                    if cur and cur["status"] in ("done", "error"):
                        final_rec = cur
                        break
                    time.sleep(0.02)
            self.assertIsNotNone(final_rec)
            self.assertEqual(final_rec["status"], "error")
            self.assertIn("Network / DNS unreachable", final_rec["error"])
            self.assertEqual(mgr._session_drop_step, 0)
        finally:
            mgr.stop(timeout=2.0)

    def test_download_speed_limit_config_and_throttling(self) -> None:
        for good, expected in ((0, 0), (25, 25), (500, 500), ("", 0), ("auto", 0)):
            r = self.client.put("/api/config", headers=HEADERS, json={"download_speed_limit_mbps": good})
            self.assertEqual(r.status_code, 200, repr(good))
            self.assertEqual(r.json()["config"]["download_speed_limit_mbps"], expected)

        for bad in (-1, 501, True, "fast"):
            r = self.client.put("/api/config", headers=HEADERS, json={"download_speed_limit_mbps": bad})
            self.assertEqual(r.status_code, 400, repr(bad))

        payload = b"T" * (256 * 1024)
        _RangeHandler.payload = payload
        _RangeHandler.slow_chunk = False
        _RangeHandler.etag_sha256 = ""
        _RangeHandler.cdn_etag = ""
        _RangeHandler.requests_log = []

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        port = srv.server_address[1]
        st = threading.Thread(target=srv.serve_forever, daemon=True)
        st.start()
        try:
            config.save_app_config({"download_speed_limit_mbps": 1})
            dest_dir = self._tmp / "dl_throttle"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_file = dest_dir / "model.gguf"
            part_file = dest_dir / "model.gguf.part"
            mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
            with mock.patch.object(
                models_manager, "_wait_cancelable", wraps=models_manager._wait_cancelable
            ) as m_wait:
                status, final_b, _ = mgr._stream_http_to_part(
                    "dl_throttle_test",
                    f"http://127.0.0.1:{port}/model.gguf",
                    str(dest_dir),
                    str(dest_file),
                    str(part_file),
                    threading.Event(),
                )
            self.assertEqual(status, "ok")
            self.assertEqual(final_b, len(payload))
            self.assertTrue(any(call.args[2] > 0.005 for call in m_wait.call_args_list))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_auto_speed_governor_cpu_and_network_drop_adaptation(self) -> None:
        cpu_val = {"v": 40.0}
        gov = models_manager._AutoSpeedGovernor(cpu_reader=lambda: cpu_val["v"])

        # Slow-start begins safely at 15 MB/s (never unlimited in Auto)
        self.assertEqual(gov.effective_limit_mbps(0, now=0.0), 15.0)

        # Ramp up under sustained <=65% CPU (5s intervals): 15 -> 20 -> 25 -> 35 -> 50 (max Auto cap)
        self.assertEqual(gov.effective_limit_mbps(0, now=0.5), 15.0)
        self.assertEqual(gov.effective_limit_mbps(0, now=5.5), 20.0)
        self.assertEqual(gov.effective_limit_mbps(0, now=10.5), 25.0)
        self.assertEqual(gov.effective_limit_mbps(0, now=15.5), 35.0)
        self.assertEqual(gov.effective_limit_mbps(0, now=20.5), 50.0)
        self.assertEqual(gov.effective_limit_mbps(0, now=25.5), 50.0)

        # High CPU (>=80%) cuts by 2 steps (50 -> 25) and enforces 20s cooldown
        cpu_val["v"] = 85.0
        self.assertEqual(gov.effective_limit_mbps(0, now=26.0), 25.0)
        cpu_val["v"] = 40.0
        self.assertEqual(gov.effective_limit_mbps(0, now=35.0), 25.0)
        self.assertEqual(gov.effective_limit_mbps(0, now=45.0), 25.0)
        self.assertEqual(gov.effective_limit_mbps(0, now=46.0), 25.0)
        self.assertEqual(gov.effective_limit_mbps(0, now=51.0), 35.0)

        # Slow socket/disk read stall (>=2.0s) cuts speed immediately (35 -> 20)
        self.assertEqual(gov.on_read_stall(2.5, now=52.0), 20.0)

        # Network drops enforce persistent session ceiling 20 -> 12 -> 8 -> 5
        self.assertEqual(gov.on_network_drop(now=53.0), 20.0)
        self.assertEqual(gov.effective_limit_mbps(0, now=53.0), 20.0)
        self.assertEqual(gov.on_network_drop(now=54.0), 12.0)
        self.assertEqual(gov.on_network_drop(now=55.0), 8.0)
        self.assertEqual(gov.on_network_drop(now=56.0), 5.0)
        self.assertEqual(gov.effective_limit_mbps(0, now=57.0), 5.0)

        # Session drop step persists across a new governor instance (Resume / next model)
        gov_resumed = models_manager._AutoSpeedGovernor(
            cpu_reader=lambda: 20.0, initial_drop_step=gov.drop_step
        )
        self.assertEqual(gov_resumed.effective_limit_mbps(0, now=0.0), 5.0)

        # Explicit user overrides bypass Auto logic
        self.assertEqual(gov.effective_limit_mbps(50, now=60.0), 50.0)
        self.assertEqual(gov.effective_limit_mbps(500, now=61.0), 500.0)

        # TokenBucket caps post-stall burst credit to 0.25s (no catchup flood)
        bucket = models_manager._TokenBucket()
        self.assertGreater(bucket.consume(256 * 1024, 10.0, now=0.0), 0.0)
        # Even after a 5.0s stall at 10 MB/s, max burst credit is 2.5 MB, so 3 MB must pace
        sleep_after_stall = bucket.consume(3 * 1024 * 1024, 10.0, now=5.0)
        self.assertGreater(sleep_after_stall, 0.04)

    def test_download_pack_vram_selection_disk_check_and_skip_installed(self) -> None:
        mgr = models_manager.ModelDownloadManager()
        enqueued_calls: list[tuple[str, bool]] = []

        def fake_enqueue(*, catalog_id=None, activate=True, **_kw):
            enqueued_calls.append((str(catalog_id), bool(activate)))
            item = models_manager._CATALOG_BY_ID[str(catalog_id)]
            return {
                "id": f"dl_{catalog_id}",
                "catalog_id": str(catalog_id),
                "slot": item["slot"],
                "filename": item["filename"],
                "status": "queued",
                "activate": bool(activate),
            }

        fake_usage = shutil._ntuple_diskusage(100 * (1024 ** 3), 20 * (1024 ** 3), 80 * (1024 ** 3))
        with (
            mock.patch.object(mgr, "enqueue", side_effect=fake_enqueue),
            mock.patch("fs.core.models_manager.shutil.disk_usage", return_value=fake_usage),
            mock.patch("fs.core.config.vram_profile", return_value="8gb"),
        ):
            res_8gb = mgr.enqueue_pack("required")
        self.assertTrue(res_8gb["ok"])
        self.assertEqual(
            [c[0] for c in enqueued_calls],
            ["qwen21_uc_int8", "qwen3vl_8b_w4a8", "qwen21_vae_bf16"],
        )
        self.assertTrue(all(c[1] for c in enqueued_calls))

        # 12gb profile selects qwen3vl_8b_int8; pre-installed vae on disk is skipped
        vae_file = self._comfy_dir / "models" / "vae" / "qwen_image_2.1_vae_bf16.safetensors"
        vae_file.parent.mkdir(parents=True, exist_ok=True)
        vae_file.write_bytes(b"vae-bytes")
        enqueued_calls.clear()
        with (
            mock.patch.object(mgr, "enqueue", side_effect=fake_enqueue),
            mock.patch("fs.core.models_manager.shutil.disk_usage", return_value=fake_usage),
            mock.patch("fs.core.config.vram_profile", return_value="12gb"),
        ):
            res_12gb = mgr.enqueue_pack("required")
        self.assertEqual([c[0] for c in enqueued_calls], ["qwen21_uc_int8", "qwen3vl_8b_int8"])
        self.assertEqual(len(res_12gb["skipped"]), 1)
        self.assertEqual(res_12gb["skipped"][0]["catalog_id"], "qwen21_vae_bf16")
        self.assertEqual(res_12gb["skipped"][0]["reason"], "already_installed")

        # LLM pack queues abliterated GGUF + vision MMProj
        enqueued_calls.clear()
        with (
            mock.patch.object(mgr, "enqueue", side_effect=fake_enqueue),
            mock.patch("fs.core.models_manager.shutil.disk_usage", return_value=fake_usage),
        ):
            res_llm = mgr.enqueue_pack("llm")
        self.assertTrue(res_llm["ok"])
        self.assertEqual(
            [c[0] for c in enqueued_calls],
            ["huihui_qwen3vl_4b_ablit_q4", "qwen3vl_4b_mmproj_f16"],
        )

        # Upfront disk space check fails before enqueueing any item
        low_usage = shutil._ntuple_diskusage(20 * (1024 ** 3), 18 * (1024 ** 3), 2 * (1024 ** 3))
        enqueued_calls.clear()
        with (
            mock.patch.object(mgr, "enqueue", side_effect=fake_enqueue),
            mock.patch("fs.core.models_manager.shutil.disk_usage", return_value=low_usage),
        ):
            with self.assertRaises(ValueError) as ctx:
                mgr.enqueue_pack("llm")
        self.assertIn("Insufficient disk space", str(ctx.exception))
        self.assertEqual(enqueued_calls, [])

        # API route validation & wiring
        with mock.patch("fs.core.models_manager.get_downloader", return_value=mgr):
            r_bad = self.client.post("/api/models/download-pack", headers=HEADERS, json={"pack": "bogus"})
            self.assertEqual(r_bad.status_code, 400)
            with (
                mock.patch.object(mgr, "enqueue", side_effect=fake_enqueue),
                mock.patch("fs.core.models_manager.shutil.disk_usage", return_value=fake_usage),
            ):
                r_ok = self.client.post("/api/models/download-pack", headers=HEADERS, json={"pack": "llm"})
            self.assertEqual(r_ok.status_code, 200)
            self.assertTrue(r_ok.json()["ok"])

    def test_download_pack_activates_existing_disk_model_when_inactive(self) -> None:
        mgr = models_manager.ModelDownloadManager()
        config.save_app_config(
            {
                "vram_profile": "16gb+",
                "comfy_clip": "qwen3vl_8b_w4a8.safetensors",
            }
        )
        unet_file = self._comfy_dir / "models" / "diffusion_models" / "qwen-image-2.1-UC-int8_convrot.safetensors"
        clip_int8_file = self._comfy_dir / "models" / "text_encoders" / "qwen3vl_8b_int8_convrot.safetensors"
        vae_file = self._comfy_dir / "models" / "vae" / "qwen_image_2.1_vae_bf16.safetensors"
        for p in (unet_file, clip_int8_file, vae_file):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"ok")

        inv_before = models_manager.build_inventory()
        self.assertFalse(inv_before["slots"]["clip"]["active_exists"])

        enqueued_calls: list[str] = []
        with (
            mock.patch.object(mgr, "enqueue", side_effect=lambda **kw: enqueued_calls.append(str(kw.get("catalog_id")))),
            mock.patch("fs.core.models_manager.get_downloader", return_value=mgr),
        ):
            r = self.client.post("/api/models/download-pack", headers=HEADERS, json={"pack": "required"})

        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(enqueued_calls, [])
        self.assertEqual(body["downloads"], [])
        reasons = {s["slot"]: s["reason"] for s in body["skipped"]}
        self.assertEqual(reasons.get("clip"), "activated_existing")
        self.assertEqual(config.comfy_clip(), "qwen3vl_8b_int8_convrot.safetensors")

        inv_after = models_manager.build_inventory()
        self.assertTrue(inv_after["slots"]["clip"]["active_exists"])
        self.assertTrue(inv_after["summary"]["all_comfy_ready"])

    def test_hydrate_partials_from_disk_discovers_and_prunes(self) -> None:
        mgr = models_manager.ModelDownloadManager()
        cat_item = models_manager.MODEL_CATALOG[0]
        slot_def = models_manager.MODEL_SLOTS[cat_item["slot"]]
        base_dir = Path(config.llm_dir() if slot_def["group"] == "llm" else config.comfy_dir())
        part_path = base_dir / slot_def["primary_dir"] / (cat_item["filename"] + ".part")
        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_path.write_bytes(b"1234567890")

        sam_root = self._tmp / "sam_models"
        sam_def = models_manager.SAM2_VARIANTS["sam2.1-tiny"]
        sam_dir = sam_root / "models" / sam_def["dir_name"]
        sam_sub_part = sam_dir / (sam_def["files"][0][0] + ".part")
        sam_sub_part.parent.mkdir(parents=True, exist_ok=True)
        sam_sub_part.write_bytes(b"sam-part")

        with mock.patch.object(config, "ROOT_DIR", sam_root):
            added = mgr.hydrate_partials_from_disk()
            self.assertGreaterEqual(added, 2)
            dls = mgr.list_downloads()
            by_cat = {d["catalog_id"]: d for d in dls}
            self.assertEqual(by_cat[cat_item["id"]]["status"], "paused")
            self.assertEqual(by_cat[cat_item["id"]]["downloaded_bytes"], 10)
            self.assertEqual(by_cat[sam_def["catalog_id"]]["status"], "paused")
            self.assertEqual(by_cat[sam_def["catalog_id"]]["downloaded_bytes"], 8)

            # Idempotent re-scan does not duplicate
            self.assertEqual(mgr.hydrate_partials_from_disk(), 0)

            # Removing .part files prunes stale paused entries on next hydration
            part_path.unlink()
            sam_sub_part.unlink()
            mgr.hydrate_partials_from_disk()
            remaining_cats = {d["catalog_id"] for d in mgr.list_downloads()}
            self.assertNotIn(cat_item["id"], remaining_cats)
            self.assertNotIn(sam_def["catalog_id"], remaining_cats)

            # Cancelling a partially downloaded SAM 2.1 bundle (finished sub-file + .part) removes both & never resurrects
            sam_finished_sub = sam_dir / sam_def["files"][0][0].replace("/", os.sep)
            sam_finished_sub.parent.mkdir(parents=True, exist_ok=True)
            sam_finished_sub.write_bytes(b"already-fetched-onnx")
            sam_sub_part2 = sam_dir / (sam_def["files"][1][0].replace("/", os.sep) + ".part")
            sam_sub_part2.parent.mkdir(parents=True, exist_ok=True)
            sam_sub_part2.write_bytes(b"half-onnx")

            self.assertGreaterEqual(mgr.hydrate_partials_from_disk(), 1)
            sam_dl = next(d for d in mgr.list_downloads() if d["catalog_id"] == sam_def["catalog_id"])
            cancelled = mgr.cancel_download(sam_dl["id"])
            self.assertIsNotNone(cancelled)
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertFalse(sam_finished_sub.exists())
            self.assertFalse(sam_sub_part2.exists())
            self.assertEqual(mgr.hydrate_partials_from_disk(), 0)
            self.assertNotIn(sam_def["catalog_id"], {d["catalog_id"] for d in mgr.list_downloads()})

    def test_curl_limit_invocation_and_header_parsing_helpers(self) -> None:
        self.assertEqual(
            [models_manager._compute_curl_limit_mbps(0, True, s) for s in range(6)],
            [18.0, 12.0, 8.0, 5.0, 3.0, 3.0],
        )
        self.assertEqual(
            [models_manager._compute_curl_limit_mbps(0, False, s) for s in range(6)],
            [0.0, 35.0, 20.0, 12.0, 5.0, 5.0],
        )
        self.assertEqual(models_manager._compute_curl_limit_mbps(12, True, 3), 12.0)

        self.assertTrue(models_manager._classify_wifi_from_adapters(71, "Intel Wi-Fi 6", []))
        self.assertFalse(models_manager._classify_wifi_from_adapters(6, "Realtek PCIe GbE Family Controller", []))
        self.assertTrue(
            models_manager._classify_wifi_from_adapters(
                53,
                "WireGuard Tunnel",
                [(53, "WireGuard Tunnel"), (71, "MediaTek Wi-Fi 6 MT7921")],
            )
        )
        self.assertFalse(
            models_manager._classify_wifi_from_adapters(
                131,
                "OpenVPN TAP-Windows6",
                [(71, "Intel Wi-Fi 6"), (6, "Realtek PCIe GbE Family Controller")],
            )
        )
        self.assertFalse(models_manager._set_process_low_io_priority(object()))
        with models_manager._thread_background_io():
            pass

        cmd, stdin_cfg = models_manager._build_curl_invocation(
            r"C:\Windows\System32\curl.exe",
            "https://huggingface.co/owner/repo/resolve/main/model.safetensors",
            r"D:\tmp\model.safetensors.part",
            r"D:\tmp\hdr.txt",
            offset=128,
            limit_mbps=20.0,
            auth_headers={"Authorization": "Bearer secret_tok_123"},
        )
        for flag in ("--proto", "=https", "--proto-redir", "--continue-at", "--limit-rate", "-K", "-"):
            self.assertIn(flag, cmd)
        self.assertIn("20480K", cmd)
        self.assertNotIn("secret_tok_123", " ".join(cmd))
        self.assertIn("Authorization: Bearer secret_tok_123", stdin_cfg)

        hdr_file = self._tmp / "curl_hdrs.txt"
        sha = hashlib.sha256(b"payload").hexdigest()
        hdr_file.write_bytes(
            (
                f"HTTP/1.1 302 Found\r\n"
                f"X-Linked-Etag: \"{sha}\"\r\n"
                f"Location: https://cdn.example/blob\r\n\r\n"
                f"HTTP/1.1 206 Partial Content\r\n"
                f"ETag: \"not-a-sha256-xet-hash\"\r\n"
                f"Content-Range: bytes 100-199/500\r\n"
                f"Content-Length: 100\r\n\r\n"
            ).encode("utf-8")
        )
        self.assertEqual(models_manager._parse_curl_dump_headers(str(hdr_file), offset=100), (500, sha))

    def test_curl_downloader_success_dns_drop_step_mid_drop_and_fallback(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        dest_dir = self._tmp / "curl_dl"
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = "https://huggingface.co/owner/repo/resolve/main/model.safetensors"
        fmt_patch = mock.patch.object(models_manager, "validate_model_file_format")
        fmt_patch.start()
        self.addCleanup(fmt_patch.stop)

        class _FakeProc:
            def __init__(self, rc: int, stderr_txt: str = "", on_run=None) -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(stderr_txt.encode("utf-8"))
                self._on_run = on_run
                self._ran = False

            def poll(self):
                if not self._ran:
                    self._ran = True
                    if self._on_run:
                        self._on_run()
                return self.returncode

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def wait(self, timeout=None) -> int:
                return self.returncode

        try:
            # 1. Successful curl download + SHA256 verification + os.replace
            payload = b"curl-model-bytes-" * 64
            payload_sha = hashlib.sha256(payload).hexdigest()
            dest_ok = dest_dir / "ok.safetensors"
            part_ok = dest_dir / "ok.safetensors.part"

            def _popen_ok(cmd, **_kw):
                return _FakeProc(0, on_run=lambda: part_ok.write_bytes(payload))

            with (
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(mgr, "_probe_download_head", return_value=(len(payload), payload_sha)),
                mock.patch("subprocess.Popen", side_effect=_popen_ok),
            ):
                st, cur_b, tot_b = mgr._stream_http_to_part_curl(
                    "dl_curl_ok",
                    "curl.exe",
                    url,
                    str(dest_dir),
                    str(dest_ok),
                    str(part_ok),
                    threading.Event(),
                )
            self.assertEqual((st, cur_b, tot_b), ("ok", len(payload), len(payload)))
            self.assertTrue(dest_ok.is_file())
            self.assertFalse(part_ok.exists())

            # 2. 0-byte DNS failures (rc=6) must NOT advance _session_drop_step
            dest_dns = dest_dir / "dns.safetensors"
            part_dns = dest_dir / "dns.safetensors.part"
            with (
                mock.patch.object(models_manager, "_RETRY_DELAYS_S", (0.01,)),
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(mgr, "_probe_download_head", return_value=(1000, None)),
                mock.patch("subprocess.Popen", side_effect=lambda *a, **kw: _FakeProc(6, "Could not resolve host")),
            ):
                with self.assertRaises(OSError) as dns_ctx:
                    mgr._stream_http_to_part_curl(
                        "dl_curl_dns",
                        "curl.exe",
                        url,
                        str(dest_dir),
                        str(dest_dns),
                        str(part_dns),
                        threading.Event(),
                    )
                self.assertEqual(getattr(dns_ctx.exception, "errno", None), 11001)
            self.assertEqual(mgr._session_drop_step, 0)

            # 3. Mid-transfer drop (>= 1 MB written, rc=56) starts unthrottled & steps down within that download
            dest_drop = dest_dir / "drop.safetensors"
            part_drop = dest_dir / "drop.safetensors.part"
            attempts = {"n": 0}
            drop_cmds: list[list[str]] = []
            big_chunk = b"x" * (1200 * 1024)

            def _popen_drop(cmd, **_kw):
                drop_cmds.append(list(cmd))
                attempts["n"] += 1
                if attempts["n"] == 1:
                    return _FakeProc(56, "Recv failure", on_run=lambda: part_drop.write_bytes(big_chunk))
                return _FakeProc(0, on_run=lambda: part_drop.write_bytes(big_chunk + b"tail"))

            with (
                mock.patch.object(models_manager, "_RETRY_DELAYS_S", (0.01,)),
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(mgr, "_probe_download_head", return_value=(len(big_chunk) + 4, None)),
                mock.patch("subprocess.Popen", side_effect=_popen_drop),
            ):
                st, cur_b, tot_b = mgr._stream_http_to_part_curl(
                    "dl_curl_drop",
                    "curl.exe",
                    url,
                    str(dest_dir),
                    str(dest_drop),
                    str(part_drop),
                    threading.Event(),
                )
            self.assertEqual(st, "ok")
            self.assertEqual(len(drop_cmds), 2)
            self.assertIn("--limit-rate", drop_cmds[0])
            self.assertEqual(drop_cmds[0][drop_cmds[0].index("--limit-rate") + 1], "18432K")
            self.assertIn("--limit-rate", drop_cmds[1])
            self.assertEqual(drop_cmds[1][drop_cmds[1].index("--limit-rate") + 1], "12288K")
            self.assertEqual(mgr._session_drop_step, 1)

            # 3b. Subsequent download inherits session drop_step=1 (12 MB/s) instead of spiking back up
            dest_fresh = dest_dir / "fresh.safetensors"
            part_fresh = dest_dir / "fresh.safetensors.part"
            fresh_cmds: list[list[str]] = []
            fresh_payload = b"fresh-probe-" * 32
            fresh_sha = hashlib.sha256(fresh_payload).hexdigest()

            def _popen_fresh(cmd, **_kw):
                fresh_cmds.append(list(cmd))
                return _FakeProc(0, on_run=lambda: part_fresh.write_bytes(fresh_payload))

            with (
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(mgr, "_probe_download_head", return_value=(len(fresh_payload), fresh_sha)),
                mock.patch("subprocess.Popen", side_effect=_popen_fresh),
            ):
                st_f, _cur_f, _tot_f = mgr._stream_http_to_part_curl(
                    "dl_curl_fresh",
                    "curl.exe",
                    url,
                    str(dest_dir),
                    str(dest_fresh),
                    str(part_fresh),
                    threading.Event(),
                )
            self.assertEqual(st_f, "ok")
            self.assertEqual(len(fresh_cmds), 1)
            self.assertIn("--limit-rate", fresh_cmds[0])
            self.assertEqual(fresh_cmds[0][fresh_cmds[0].index("--limit-rate") + 1], "12288K")
            self.assertEqual(mgr._session_drop_step, 1)

            # 4. OSError launching curl.exe falls back seamlessly to _stream_http_to_part_urllib
            dest_fb = dest_dir / "fb.safetensors"
            part_fb = dest_dir / "fb.safetensors.part"
            with (
                mock.patch("fs.core.models_manager.sys.platform", "win32"),
                mock.patch.object(mgr, "_stream_http_to_part_chunked", return_value=None),
                mock.patch.object(models_manager, "_find_system_curl", return_value="curl.exe"),
                mock.patch.object(mgr, "_probe_download_head", return_value=(100, None)),
                mock.patch("subprocess.Popen", side_effect=OSError("blocked by policy")),
                mock.patch.object(mgr, "_stream_http_to_part_urllib", return_value=("ok", 100, 100)) as m_fb,
            ):
                res_fb = mgr._stream_http_to_part(
                    "dl_curl_fb",
                    url,
                    str(dest_dir),
                    str(dest_fb),
                    str(part_fb),
                    threading.Event(),
                )
            self.assertEqual(res_fb, ("ok", 100, 100))
            m_fb.assert_called_once()
        finally:
            mgr.stop(timeout=2.0)

    def test_api_blocks_model_download_until_engine_installed_or_installing(self) -> None:
        (self._llm_dir / "llama-server.exe").unlink(missing_ok=True)
        (self._comfy_dir / "main.py").unlink(missing_ok=True)

        mgr = models_manager.ModelDownloadManager()
        coord = models_manager._COORD
        try:
            with mock.patch("fs.core.models_manager.get_downloader", return_value=mgr):
                r_llm = self.client.post(
                    "/api/models/download",
                    headers=HEADERS,
                    json={"catalog_id": "huihui_qwen3vl_4b_ablit_q4", "activate": True},
                )
                self.assertEqual(r_llm.status_code, 409)
                self.assertEqual(r_llm.json().get("error"), "missing_engine")

                r_pack = self.client.post(
                    "/api/models/download-pack",
                    headers=HEADERS,
                    json={"pack": "required"},
                )
                self.assertEqual(r_pack.status_code, 409)
                self.assertEqual(r_pack.json().get("error"), "missing_engine")

                # When llama.cpp install is active in _COORD, enqueue succeeds; if install fails before
                # transfer starts, _download_item fails fast with missing-engine error.
                coord.mark_env_job_queued("llm")
                r_combo = self.client.post(
                    "/api/models/download",
                    headers=HEADERS,
                    json={"catalog_id": "huihui_qwen3vl_4b_ablit_q4", "activate": True},
                )
                self.assertEqual(r_combo.status_code, 200)
                dl_id = r_combo.json()["download"]["id"]
                coord.mark_env_job_finished("llm")

                deadline = time.monotonic() + 3.0
                final_dl = None
                while time.monotonic() < deadline:
                    cur = next((d for d in mgr.list_downloads() if d["id"] == dl_id), None)
                    if cur and cur["status"] in ("done", "error"):
                        final_dl = cur
                        break
                    time.sleep(0.03)
                self.assertIsNotNone(final_dl)
                self.assertEqual(final_dl["status"], "error")
                self.assertIn("Engine installation", final_dl["error"])
        finally:
            coord.mark_env_job_finished("llm")
            mgr.stop(timeout=2.0)

    def test_part_hasher_incremental_append_and_reset(self) -> None:
        p = self._tmp / "inc.part"
        part1 = b"alpha-chunk-" * 5
        part2 = b"beta-chunk-" * 4
        p.write_bytes(part1)
        h = models_manager._PartHasher(str(p))
        self.assertTrue(h.catch_up(max_bytes=10))
        self.assertEqual(h.offset, 10)
        self.assertTrue(h.catch_up(max_bytes=10))
        self.assertEqual(h.offset, 20)
        self.assertTrue(h.catch_up())
        self.assertEqual(h.offset, len(part1))

        with open(p, "ab") as f:
            f.write(part2)
        self.assertTrue(h.catch_up())
        self.assertEqual(h.offset, len(part1) + len(part2))
        self.assertEqual(h.hexdigest(), hashlib.sha256(part1 + part2).hexdigest())

        shorter = b"reset-short"
        p.write_bytes(shorter)
        self.assertTrue(h.catch_up())
        self.assertEqual(h.offset, len(shorter))
        self.assertEqual(h.hexdigest(), hashlib.sha256(shorter).hexdigest())

    def test_curl_resume_verifies_incrementally_and_reports_verifying(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        fmt_patch = mock.patch.object(models_manager, "validate_model_file_format")
        fmt_patch.start()
        self.addCleanup(fmt_patch.stop)
        dest_dir = self._tmp / "curl_inc"
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = "https://huggingface.co/owner/repo/resolve/main/model.safetensors"
        prefix = b"prefix-bytes-" * 10
        tail = b"tail-bytes-" * 12
        full = prefix + tail
        full_sha = hashlib.sha256(full).hexdigest()
        dest_p = dest_dir / "inc.safetensors"
        part_p = dest_dir / "inc.safetensors.part"
        part_p.write_bytes(prefix)

        class _FakeProc:
            def __init__(self, rc: int, stderr_txt: str = "", on_run=None) -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(stderr_txt.encode("utf-8"))
                self._on_run = on_run
                self._ran = False

            def poll(self):
                if not self._ran:
                    self._ran = True
                    if self._on_run:
                        self._on_run()
                return self.returncode

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def wait(self, timeout=None) -> int:
                return self.returncode

        def _append_tail() -> None:
            with open(part_p, "ab") as f:
                f.write(tail)

        msgs: list[str] = []
        try:
            with (
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(mgr, "_probe_download_head", return_value=(len(full), full_sha)),
                mock.patch("subprocess.Popen", side_effect=lambda *a, **kw: _FakeProc(0, on_run=_append_tail)),
            ):
                st, cur_b, tot_b = mgr._stream_http_to_part_curl(
                    "dl_curl_inc",
                    "curl.exe",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                    on_retry=lambda _c, _t, msg: msgs.append(msg),
                )
            self.assertEqual((st, cur_b, tot_b), ("ok", len(full), len(full)))
            self.assertTrue(dest_p.is_file())
            self.assertFalse(part_p.exists())
            self.assertTrue(any("Verifying integrity" in m for m in msgs), msgs)
        finally:
            mgr.stop(timeout=2.0)

    def test_curl_sha_mismatch_removes_part(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        dest_dir = self._tmp / "curl_badsha"
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = "https://huggingface.co/owner/repo/resolve/main/model.safetensors"
        payload = b"corrupted-model-payload-" * 16
        bad_sha = "0" * 64
        dest_p = dest_dir / "bad.safetensors"
        part_p = dest_dir / "bad.safetensors.part"

        class _FakeProc:
            def __init__(self, rc: int, stderr_txt: str = "", on_run=None) -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(stderr_txt.encode("utf-8"))
                self._on_run = on_run
                self._ran = False

            def poll(self):
                if not self._ran:
                    self._ran = True
                    if self._on_run:
                        self._on_run()
                return self.returncode

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def wait(self, timeout=None) -> int:
                return self.returncode

        try:
            with (
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(mgr, "_probe_download_head", return_value=(len(payload), bad_sha)),
                mock.patch("subprocess.Popen", side_effect=lambda *a, **kw: _FakeProc(0, on_run=lambda: part_p.write_bytes(payload))),
            ):
                with self.assertRaises(RuntimeError):
                    mgr._stream_http_to_part_curl(
                        "dl_curl_badsha",
                        "curl.exe",
                        url,
                        str(dest_dir),
                        str(dest_p),
                        str(part_p),
                        threading.Event(),
                    )
            self.assertFalse(part_p.exists())
            self.assertFalse(dest_p.exists())
        finally:
            mgr.stop(timeout=2.0)

    def test_session_drop_step_decays_and_bump_refreshes(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        try:
            with mgr._lock:
                mgr._session_drop_step = 3
                mgr._session_drop_at = time.monotonic() - (2 * models_manager._SESSION_DROP_DECAY_S + 5.0)
                self.assertEqual(mgr._session_drop_step_locked(), 1)
                self.assertIsNotNone(mgr._session_drop_at)

                bumped = mgr._bump_session_drop_locked(2)
                self.assertEqual(bumped, 2)
                self.assertIsNotNone(mgr._session_drop_at)
                self.assertLess(time.monotonic() - mgr._session_drop_at, 2.0)

                mgr._lower_session_drop_locked(0)
                self.assertEqual(mgr._session_drop_step, 0)
                self.assertIsNone(mgr._session_drop_at)

            with mock.patch.object(models_manager, "get_downloader", return_value=mgr):
                self.assertEqual(models_manager.bump_session_drop_step(2), 2)
                self.assertEqual(models_manager.get_session_drop_step(), 2)
                with mgr._lock:
                    mgr._session_drop_at = time.monotonic() - (models_manager._SESSION_DROP_DECAY_S + 1.0)
                self.assertEqual(models_manager.get_session_drop_step(), 1)
        finally:
            mgr.stop(timeout=2.0)

    def test_curl_cpu_cut_is_local_and_not_persisted(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        fmt_patch = mock.patch.object(models_manager, "validate_model_file_format")
        fmt_patch.start()
        self.addCleanup(fmt_patch.stop)
        dest_dir = self._tmp / "curl_cpucut"
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = "https://huggingface.co/owner/repo/resolve/main/model.safetensors"
        part1 = b"p" * 2048
        part2 = b"q" * 2048
        full = part1 + part2
        dest_p = dest_dir / "cpucut.safetensors"
        part_p = dest_dir / "cpucut.safetensors.part"

        class _FakeProcN:
            def __init__(self, rc: int, nones: int = 0, on_first_poll=None) -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(b"")
                self._nones = nones
                self._on_first_poll = on_first_poll
                self._polled = False

            def poll(self):
                if not self._polled:
                    self._polled = True
                    if self._on_first_poll:
                        self._on_first_poll()
                if self._nones > 0:
                    self._nones -= 1
                    return None
                return self.returncode

            def terminate(self) -> None:
                self._nones = 0
                self.returncode = 1

            def kill(self) -> None:
                self._nones = 0
                self.returncode = 1

            def wait(self, timeout=None) -> int:
                return self.returncode

        cmds: list[list[str]] = []
        calls = {"n": 0}

        def _popen(cmd, **_kw):
            cmds.append(list(cmd))
            calls["n"] += 1
            if calls["n"] == 1:
                return _FakeProcN(0, nones=50, on_first_poll=lambda: part_p.write_bytes(part1))
            return _FakeProcN(
                0,
                nones=0,
                on_first_poll=lambda: part_p.write_bytes(part_p.read_bytes() + part2) if part_p.exists() else part_p.write_bytes(part2),
            )

        try:
            with (
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(mgr, "_probe_download_head", return_value=(len(full), None)),
                mock.patch.object(models_manager, "_read_system_cpu_percent", return_value=95.0),
                mock.patch.object(models_manager, "_CURL_CPU_SAMPLE_S", 0.0),
                mock.patch.object(models_manager, "_CURL_HIGH_CPU_HOLD_S", 0.0),
                mock.patch("subprocess.Popen", side_effect=_popen),
            ):
                st, cur_b, tot_b = mgr._stream_http_to_part_curl(
                    "dl_curl_cpucut",
                    "curl.exe",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                )
            self.assertEqual((st, cur_b, tot_b), ("ok", len(full), len(full)))
            self.assertEqual(len(cmds), 2)
            self.assertIn("--limit-rate", cmds[0])
            self.assertEqual(cmds[0][cmds[0].index("--limit-rate") + 1], "18432K")
            self.assertIn("--limit-rate", cmds[1])
            self.assertEqual(cmds[1][cmds[1].index("--limit-rate") + 1], "12288K")
            self.assertEqual(mgr._session_drop_step, 0)
        finally:
            mgr.stop(timeout=2.0)

    def test_curl_recovers_step_after_stable_transfer(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        fmt_patch = mock.patch.object(models_manager, "validate_model_file_format")
        fmt_patch.start()
        self.addCleanup(fmt_patch.stop)
        dest_dir = self._tmp / "curl_recover"
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = "https://huggingface.co/owner/repo/resolve/main/model.safetensors"
        part1 = b"a" * 2048
        part2 = b"b" * 2048
        full = part1 + part2
        dest_p = dest_dir / "rec.safetensors"
        part_p = dest_dir / "rec.safetensors.part"

        class _FakeProcN:
            def __init__(self, rc: int, nones: int = 0, on_first_poll=None) -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(b"")
                self._nones = nones
                self._on_first_poll = on_first_poll
                self._polled = False

            def poll(self):
                if not self._polled:
                    self._polled = True
                    if self._on_first_poll:
                        self._on_first_poll()
                if self._nones > 0:
                    self._nones -= 1
                    return None
                return self.returncode

            def terminate(self) -> None:
                self._nones = 0
                self.returncode = 1

            def kill(self) -> None:
                self._nones = 0
                self.returncode = 1

            def wait(self, timeout=None) -> int:
                return self.returncode

        cmds: list[list[str]] = []
        calls = {"n": 0}

        def _popen(cmd, **_kw):
            cmds.append(list(cmd))
            calls["n"] += 1
            if calls["n"] == 1:
                return _FakeProcN(0, nones=50, on_first_poll=lambda: part_p.write_bytes(part1))
            return _FakeProcN(
                0,
                nones=0,
                on_first_poll=lambda: part_p.write_bytes(part_p.read_bytes() + part2) if part_p.exists() else part_p.write_bytes(part2),
            )

        try:
            with mgr._lock:
                mgr._session_drop_step = 2
                mgr._session_drop_at = time.monotonic()

            with (
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(mgr, "_probe_download_head", return_value=(len(full), None)),
                mock.patch.object(models_manager, "_read_system_cpu_percent", return_value=10.0),
                mock.patch.object(models_manager, "_CURL_RECOVER_STABLE_S", 0.0),
                mock.patch("subprocess.Popen", side_effect=_popen),
            ):
                st, cur_b, tot_b = mgr._stream_http_to_part_curl(
                    "dl_curl_rec",
                    "curl.exe",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                )
            self.assertEqual((st, cur_b, tot_b), ("ok", len(full), len(full)))
            self.assertEqual(len(cmds), 2)
            self.assertEqual(cmds[0][cmds[0].index("--limit-rate") + 1], "8192K")
            self.assertEqual(cmds[1][cmds[1].index("--limit-rate") + 1], "12288K")
            self.assertEqual(mgr._session_drop_step, 1)
        finally:
            mgr.stop(timeout=2.0)

    def test_curl_skips_head_probe_network_error_and_reads_headers_from_dump(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        fmt_patch = mock.patch.object(models_manager, "validate_model_file_format")
        fmt_patch.start()
        self.addCleanup(fmt_patch.stop)
        dest_dir = self._tmp / "curl_nohead"
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = "https://huggingface.co/owner/repo/resolve/main/model.safetensors"
        payload = b"head-skipped-curl-payload-" * 32
        payload_sha = hashlib.sha256(payload).hexdigest()
        dest_p = dest_dir / "nohead.safetensors"
        part_p = dest_dir / "nohead.safetensors.part"

        class _FakeProc:
            def __init__(self, rc: int, stderr_txt: str = "", on_run=None) -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(stderr_txt.encode("utf-8"))
                self._on_run = on_run
                self._ran = False

            def poll(self):
                if not self._ran:
                    self._ran = True
                    if self._on_run:
                        self._on_run()
                return self.returncode

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def wait(self, timeout=None) -> int:
                return self.returncode

        def _popen(cmd, **_kw):
            hdr_path = cmd[cmd.index("--dump-header") + 1]

            def _write_all() -> None:
                with open(hdr_path, "w", encoding="utf-8", newline="") as f:
                    f.write(
                        f"HTTP/1.1 302 Found\r\nX-Linked-Etag: \"{payload_sha}\"\r\n\r\n"
                        f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\n\r\n"
                    )
                part_p.write_bytes(payload)

            return _FakeProc(0, on_run=_write_all)

        try:
            with (
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(
                    mgr, "_probe_download_head", side_effect=urllib.error.URLError("TLS proxy error")
                ) as m_head,
                mock.patch("subprocess.Popen", side_effect=_popen),
            ):
                st, cur_b, tot_b = mgr._stream_http_to_part_curl(
                    "dl_curl_nohead",
                    "curl.exe",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                )
            self.assertEqual((st, cur_b, tot_b), ("ok", len(payload), len(payload)))
            self.assertTrue(dest_p.is_file())
            self.assertFalse(part_p.exists())
            m_head.assert_called_once()
        finally:
            mgr.stop(timeout=2.0)

    def test_curl_head_probe_404_fails_fast_without_launching_curl(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        dest_dir = self._tmp / "curl_head404"
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = "https://huggingface.co/owner/repo/resolve/main/missing.safetensors"
        dest_p = dest_dir / "missing.safetensors"
        part_p = dest_dir / "missing.safetensors.part"

        try:
            with (
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(
                    mgr,
                    "_probe_download_head",
                    side_effect=urllib.error.HTTPError(url, 404, "Not Found", {}, None),
                ),
                mock.patch("subprocess.Popen") as m_popen,
            ):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    mgr._stream_http_to_part_curl(
                        "dl_curl_404",
                        "curl.exe",
                        url,
                        str(dest_dir),
                        str(dest_p),
                        str(part_p),
                        threading.Event(),
                    )
                self.assertEqual(ctx.exception.code, 404)
            m_popen.assert_not_called()
        finally:
            mgr.stop(timeout=2.0)

    def test_curl_live_header_parse_populates_total_during_poll(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        fmt_patch = mock.patch.object(models_manager, "validate_model_file_format")
        fmt_patch.start()
        self.addCleanup(fmt_patch.stop)
        dest_dir = self._tmp / "curl_livehdr"
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = "https://huggingface.co/owner/repo/resolve/main/model.safetensors"
        part1 = b"live-hdr-1-" * 64
        part2 = b"live-hdr-2-" * 64
        full = part1 + part2
        dest_p = dest_dir / "livehdr.safetensors"
        part_p = dest_dir / "livehdr.safetensors.part"

        class _FakeProcN:
            def __init__(self, rc: int, nones: int = 0, on_first_poll=None, on_done=None) -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(b"")
                self._nones = nones
                self._on_first_poll = on_first_poll
                self._on_done = on_done
                self._polled = False
                self._done_ran = False

            def poll(self):
                if not self._polled:
                    self._polled = True
                    if self._on_first_poll:
                        self._on_first_poll()
                if self._nones > 0:
                    self._nones -= 1
                    return None
                if not self._done_ran:
                    self._done_ran = True
                    if self._on_done:
                        self._on_done()
                return self.returncode

            def terminate(self) -> None:
                self._nones = 0
                self.returncode = 1

            def kill(self) -> None:
                self._nones = 0
                self.returncode = 1

            def wait(self, timeout=None) -> int:
                return self.returncode

        def _popen(cmd, **_kw):
            hdr_path = cmd[cmd.index("--dump-header") + 1]

            def _first() -> None:
                with open(hdr_path, "w", encoding="utf-8", newline="") as f:
                    f.write(f"HTTP/1.1 200 OK\r\nContent-Length: {len(full)}\r\n\r\n")
                part_p.write_bytes(part1)

            def _finish() -> None:
                with open(part_p, "ab") as f:
                    f.write(part2)

            return _FakeProcN(0, nones=3, on_first_poll=_first, on_done=_finish)

        totals: list[int] = []
        try:
            with (
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(mgr, "_probe_download_head", side_effect=TimeoutError("head timed out")),
                mock.patch("subprocess.Popen", side_effect=_popen),
            ):
                st, cur_b, tot_b = mgr._stream_http_to_part_curl(
                    "dl_curl_livehdr",
                    "curl.exe",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                    on_progress=lambda _c, t, _bps: totals.append(t),
                )
            self.assertEqual((st, cur_b, tot_b), ("ok", len(full), len(full)))
            self.assertIn(len(full), totals)
            self.assertTrue(dest_p.is_file())
        finally:
            mgr.stop(timeout=2.0)

    def test_curl_speed_changes_do_not_consume_error_attempts(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        fmt_patch = mock.patch.object(models_manager, "validate_model_file_format")
        fmt_patch.start()
        self.addCleanup(fmt_patch.stop)
        dest_dir = self._tmp / "curl_speed_attempts"
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = "https://huggingface.co/owner/repo/resolve/main/model.safetensors"
        chunk = b"spd-" * 256
        full = chunk * 5
        dest_p = dest_dir / "spd.safetensors"
        part_p = dest_dir / "spd.safetensors.part"

        class _FakeProcN:
            def __init__(self, rc: int, nones: int = 0, on_first_poll=None) -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(b"")
                self._nones = nones
                self._on_first_poll = on_first_poll
                self._polled = False

            def poll(self):
                if not self._polled:
                    self._polled = True
                    if self._on_first_poll:
                        self._on_first_poll()
                if self._nones > 0:
                    self._nones -= 1
                    return None
                return self.returncode

            def terminate(self) -> None:
                self._nones = 0
                self.returncode = 1

            def kill(self) -> None:
                self._nones = 0
                self.returncode = 1

            def wait(self, timeout=None) -> int:
                return self.returncode

        state = {"limit": 5, "calls": 0}
        cmds: list[list[str]] = []

        def _popen(cmd, **_kw):
            cmds.append(list(cmd))
            state["calls"] += 1
            c = state["calls"]
            if c <= 4:
                def _step() -> None:
                    part_p.write_bytes(chunk * c)
                    state["limit"] = 5 * (c + 1)

                return _FakeProcN(0, nones=5, on_first_poll=_step)
            return _FakeProcN(0, nones=0, on_first_poll=lambda: part_p.write_bytes(full))

        try:
            with (
                mock.patch.object(models_manager, "_CURL_MAX_ERROR_ATTEMPTS", 2),
                mock.patch.object(models_manager, "_CURL_LIMIT_DEBOUNCE_S", 0.0),
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(mgr, "_probe_download_head", return_value=(len(full), None)),
                mock.patch.object(models_manager.config, "download_speed_limit_mbps", side_effect=lambda: state["limit"]),
                mock.patch("subprocess.Popen", side_effect=_popen),
            ):
                st, cur_b, tot_b = mgr._stream_http_to_part_curl(
                    "dl_curl_spd_att",
                    "curl.exe",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                )
            self.assertEqual((st, cur_b, tot_b), ("ok", len(full), len(full)))
            self.assertEqual(len(cmds), 5)
            rates = [c[c.index("--limit-rate") + 1] for c in cmds]
            self.assertEqual(rates, ["5120K", "10240K", "15360K", "20480K", "25600K"])
        finally:
            mgr.stop(timeout=2.0)

    def test_curl_speed_limit_change_debounced(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        fmt_patch = mock.patch.object(models_manager, "validate_model_file_format")
        fmt_patch.start()
        self.addCleanup(fmt_patch.stop)
        dest_dir = self._tmp / "curl_debounce"
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = "https://huggingface.co/owner/repo/resolve/main/model.safetensors"
        part1 = b"deb1-" * 128
        full = part1 + (b"deb2-" * 128)
        dest_p = dest_dir / "deb.safetensors"
        part_p = dest_dir / "deb.safetensors.part"

        state = {"limit": 10, "calls": 0, "polls": 0}
        cmds: list[list[str]] = []

        class _FakeProcDebounce:
            def __init__(self, rc: int, nones: int = 0, on_poll=None) -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(b"")
                self._nones = nones
                self._on_poll = on_poll

            def poll(self):
                if self._on_poll:
                    self._on_poll()
                if self._nones > 0:
                    self._nones -= 1
                    return None
                return self.returncode

            def terminate(self) -> None:
                self._nones = 0
                self.returncode = 1

            def kill(self) -> None:
                self._nones = 0
                self.returncode = 1

            def wait(self, timeout=None) -> int:
                return self.returncode

        def _popen(cmd, **_kw):
            cmds.append(list(cmd))
            state["calls"] += 1
            if state["calls"] == 1:
                def _on_poll_1() -> None:
                    state["polls"] += 1
                    if state["polls"] == 1:
                        part_p.write_bytes(part1)
                        state["limit"] = 15
                    elif state["polls"] == 2:
                        state["limit"] = 20

                return _FakeProcDebounce(0, nones=8, on_poll=_on_poll_1)
            return _FakeProcDebounce(0, nones=0, on_poll=lambda: part_p.write_bytes(full))

        try:
            with (
                mock.patch.object(models_manager, "_CURL_LIMIT_DEBOUNCE_S", 0.35),
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(mgr, "_probe_download_head", return_value=(len(full), None)),
                mock.patch.object(models_manager.config, "download_speed_limit_mbps", side_effect=lambda: state["limit"]),
                mock.patch("subprocess.Popen", side_effect=_popen),
            ):
                st, cur_b, tot_b = mgr._stream_http_to_part_curl(
                    "dl_curl_deb",
                    "curl.exe",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                )
            self.assertEqual((st, cur_b, tot_b), ("ok", len(full), len(full)))
            self.assertEqual(len(cmds), 2)
            self.assertEqual(cmds[0][cmds[0].index("--limit-rate") + 1], "10240K")
            self.assertEqual(cmds[1][cmds[1].index("--limit-rate") + 1], "20480K")
        finally:
            mgr.stop(timeout=2.0)

    def test_urllib_low_speed_watchdog_retries_and_resumes(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "urllib_watchdog"
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = "http://127.0.0.1:9999/model.safetensors"
        full = b"watchdog-payload-" * 64
        dest_p = dest_dir / "wd.safetensors"
        part_p = dest_dir / "wd.safetensors.part"

        class _FakeResp:
            def __init__(self, status: int, headers: dict[str, str], data: bytes, slow: bool) -> None:
                self.status = status
                self.headers = headers
                self._data = data
                self._pos = 0
                self._slow = slow

            def read1(self, n: int) -> bytes:
                if self._pos >= len(self._data):
                    return b""
                if self._slow:
                    time.sleep(0.05)
                    chunk = self._data[self._pos : self._pos + 10]
                else:
                    chunk = self._data[self._pos : self._pos + n]
                self._pos += len(chunk)
                return chunk

            def read(self, n: int = -1) -> bytes:
                return self.read1(len(self._data) if n < 0 else n)

            def close(self) -> None:
                pass

        open_calls = {"n": 0}

        class _FakeOpener:
            def open(self, req, timeout=None):
                open_calls["n"] += 1
                if open_calls["n"] == 1:
                    return _FakeResp(200, {"Content-Length": str(len(full))}, full, slow=True)
                rng = req.get_header("Range") or ""
                self.assertTrue_rng = rng
                offset = int(rng.split("=", 1)[1].split("-", 1)[0])
                rem = full[offset:]
                return _FakeResp(
                    206,
                    {
                        "Content-Range": f"bytes {offset}-{len(full) - 1}/{len(full)}",
                        "Content-Length": str(len(rem)),
                    },
                    rem,
                    slow=False,
                )

        retry_msgs: list[str] = []
        try:
            with (
                mock.patch.object(models_manager, "_URLLIB_LOW_SPEED_BPS", 5000.0),
                mock.patch.object(models_manager, "_URLLIB_LOW_SPEED_TIME_S", 0.12),
                mock.patch.object(models_manager, "_URLLIB_LOW_SPEED_WINDOW_S", 0.04),
                mock.patch.object(models_manager, "_RETRY_DELAYS_S", (0.01,)),
                mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),
            ):
                st, cur_b, tot_b = mgr._stream_http_to_part_urllib(
                    "dl_urllib_wd",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                    on_retry=lambda _c, _t, msg: retry_msgs.append(msg),
                )
            self.assertEqual((st, cur_b, tot_b), ("ok", len(full), len(full)))
            self.assertEqual(dest_p.read_bytes(), full)
            self.assertEqual(open_calls["n"], 2)
            self.assertTrue(any("Network dropped" in m for m in retry_msgs), retry_msgs)
        finally:
            mgr.stop(timeout=2.0)

    def test_clear_finished_preserves_paused_downloads(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        try:
            base_rec = {
                "catalog_id": None,
                "slot": "llm_model",
                "label": "custom.gguf",
                "filename": "custom.gguf",
                "url": "https://huggingface.co/owner/repo/resolve/main/custom.gguf",
                "downloaded_bytes": 100,
                "total_bytes": 200,
                "pct": 50.0,
                "speed_mbps": 0.0,
                "eta_s": None,
                "detail": "",
                "error": "",
                "activate": False,
                "updated_at": time.time(),
            }
            with mgr._lock:
                mgr._items["dl_done"] = {**base_rec, "id": "dl_done", "status": "done", "pct": 100.0}
                mgr._items["dl_err"] = {**base_rec, "id": "dl_err", "status": "error", "error": "boom"}
                mgr._items["dl_paused"] = {**base_rec, "id": "dl_paused", "status": "paused"}
            cleared = mgr.clear_finished()
            self.assertEqual(cleared, 2)
            remaining = mgr.list_downloads()
            self.assertEqual([r["id"] for r in remaining], ["dl_paused"])
        finally:
            mgr.stop(timeout=2.0)

    def test_enqueue_checks_aliases_and_decodes_custom_url_filename(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        try:
            alias_file = self._llm_dir / "models" / "Qwen3-VL-4B-Q4_K_M.gguf"
            alias_file.write_bytes(b"alias-exists")
            with self.assertRaises(models_manager.DownloadConflictError):
                mgr.enqueue(catalog_id="stock_qwen3vl_4b_q4", activate=True)

            with mock.patch.object(mgr, "_ensure_worker_locked"):
                dl = mgr.enqueue(
                    custom_url="https://huggingface.co/owner/repo/resolve/main/My%20Model%20v1.gguf",
                    slot="llm_model",
                    activate=False,
                )
            self.assertEqual(dl["filename"], "My Model v1.gguf")

            with self.assertRaises(ValueError):
                mgr.enqueue(
                    custom_url="https://huggingface.co/owner/repo/resolve/main/..%2Fevil.gguf",
                    slot="llm_model",
                    activate=False,
                )
        finally:
            mgr.stop(timeout=2.0)

    def test_enqueue_pack_reports_slot_busy_for_other_model_in_slot(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        try:
            other_dest = str(self._comfy_dir / "models" / "diffusion_models" / "qwen_image_2.1_int8_convrot.safetensors")
            with mgr._lock:
                mgr._items["dl_other_unet"] = {
                    "id": "dl_other_unet",
                    "catalog_id": "qwen21_official_int8",
                    "slot": "unet",
                    "label": "Qwen 2.1 Official",
                    "filename": "qwen_image_2.1_int8_convrot.safetensors",
                    "url": "https://huggingface.co/Comfy-Org/Qwen-Image-2.1/resolve/main/diffusion_models/qwen_image_2.1_int8_convrot.safetensors",
                    "dest_path": other_dest,
                    "status": "downloading",
                    "downloaded_bytes": 100,
                    "total_bytes": 1000,
                    "pct": 10.0,
                    "speed_mbps": 1.0,
                    "eta_s": 10,
                    "detail": "",
                    "error": "",
                    "activate": True,
                    "updated_at": time.time(),
                }
            with mock.patch.object(mgr, "enqueue", return_value={"id": "dl_mock", "status": "queued"}):
                res = mgr.enqueue_pack("required")
            reasons = {s["slot"]: s["reason"] for s in res.get("skipped", [])}
            self.assertEqual(reasons.get("unet"), "slot_busy")
        finally:
            mgr.stop(timeout=2.0)

    def _start_chunked_server(
        self,
        payload: bytes,
        *,
        accept_ranges: bool = True,
        etag_sha: str = "",
        fail_range_once: str | None = None,
        delay_ranges: dict[str, float] | None = None,
        gate_ranges: dict[str, threading.Event] | None = None,
        trickle_range_once: tuple[str, int, float] | None = None,
    ) -> tuple[_ThreadingHTTPServer, threading.Thread, list[str], str]:
        requests_ranges: list[str] = []
        fail_state = {"done": False}
        trickle_state = {"done": False}
        lock = threading.Lock()

        class _ChunkedHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _format: str, *_args) -> None:
                return

            def do_HEAD(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                if accept_ranges:
                    self.send_header("Accept-Ranges", "bytes")
                if etag_sha:
                    self.send_header("X-Linked-Etag", f'"{etag_sha}"')
                self.end_headers()

            def do_GET(self) -> None:
                rng = self.headers.get("Range") or ""
                do_trickle = False
                with lock:
                    requests_ranges.append(rng)
                    if fail_range_once and rng == fail_range_once and not fail_state["done"]:
                        fail_state["done"] = True
                        self.send_response(503)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if trickle_range_once and rng == trickle_range_once[0] and not trickle_state["done"]:
                        trickle_state["done"] = True
                        do_trickle = True
                if not rng.startswith("bytes="):
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                spec = rng.split("=", 1)[1]
                start_s, end_s = spec.split("-", 1)
                start = int(start_s)
                end = int(end_s) if end_s else len(payload) - 1
                end = min(end, len(payload) - 1)
                chunk = payload[start : end + 1]
                if delay_ranges and rng in delay_ranges:
                    time.sleep(delay_ranges[rng])
                if gate_ranges and rng in gate_ranges:
                    gate_ranges[rng].wait(timeout=3.0)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                if do_trickle and trickle_range_once is not None:
                    _, step_bytes, step_sleep = trickle_range_once
                    pos = 0
                    iters = 0
                    while pos < len(chunk) and iters < 30:
                        part = chunk[pos : pos + step_bytes]
                        try:
                            self.wfile.write(part)
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            return
                        pos += len(part)
                        iters += 1
                        time.sleep(step_sleep)
                    return
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _ChunkedHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        port = srv.server_address[1]
        return srv, t, requests_ranges, f"http://127.0.0.1:{port}/model.safetensors"

    def test_chunked_downloader_parallel_range_in_ram_sha256(self) -> None:
        payload = os.urandom(30 * 1024)
        sha = hashlib.sha256(payload).hexdigest()
        srv, th, rngs, url = self._start_chunked_server(payload, accept_ranges=True, etag_sha=sha)
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "chunked_ok"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "model.safetensors"
        part_p = dest_dir / "model.safetensors.part"
        try:
            with (
                mock.patch.object(models_manager, "_CHUNKED_MIN_BYTES", 1024),
                mock.patch.object(models_manager, "_CHUNKED_CHUNK_BYTES", 4096),
                mock.patch.object(models_manager, "_CHUNKED_WORKERS", 4),
                mock.patch.object(models_manager, "_hash_file_sha256") as m_disk_hash,
            ):
                res = mgr._stream_http_to_part_chunked(
                    "dl_chunked_ok",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                )
            self.assertEqual(res, ("ok", len(payload), len(payload)))
            self.assertEqual(dest_p.read_bytes(), payload)
            self.assertFalse(part_p.exists())
            self.assertGreaterEqual(len(rngs), 8)
            m_disk_hash.assert_not_called()
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_chunked_downloader_resumes_from_partial_and_verifies_sha(self) -> None:
        payload = os.urandom(25 * 1024)
        sha = hashlib.sha256(payload).hexdigest()
        prefix_len = 6 * 1024
        srv, th, rngs, url = self._start_chunked_server(payload, accept_ranges=True, etag_sha=sha)
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "chunked_res"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "res.safetensors"
        part_p = dest_dir / "res.safetensors.part"
        part_p.write_bytes(payload[:prefix_len])
        msgs: list[str] = []
        try:
            with (
                mock.patch.object(models_manager, "_CHUNKED_MIN_BYTES", 1024),
                mock.patch.object(models_manager, "_CHUNKED_CHUNK_BYTES", 4096),
                mock.patch.object(models_manager, "_CHUNKED_WORKERS", 4),
            ):
                res = mgr._stream_http_to_part_chunked(
                    "dl_chunked_res",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                    on_retry=lambda _c, _t, m: msgs.append(m),
                )
            self.assertEqual(res, ("ok", len(payload), len(payload)))
            self.assertEqual(dest_p.read_bytes(), payload)
            self.assertTrue(any("Verifying integrity" in m for m in msgs))
            self.assertTrue(any(r.startswith(f"bytes={prefix_len}-") for r in rngs), rngs)
            self.assertTrue(
                all(int(r.split("=", 1)[1].split("-", 1)[0]) >= prefix_len for r in rngs),
                rngs,
            )
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_chunked_downloader_retries_failed_chunk_and_completes(self) -> None:
        payload = os.urandom(20 * 1024)
        sha = hashlib.sha256(payload).hexdigest()
        srv, th, _rngs, url = self._start_chunked_server(
            payload, accept_ranges=True, etag_sha=sha, fail_range_once="bytes=8192-12287"
        )
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "chunked_retry"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "retry.safetensors"
        part_p = dest_dir / "retry.safetensors.part"
        msgs: list[str] = []
        try:
            with (
                mock.patch.object(models_manager, "_CHUNKED_MIN_BYTES", 1024),
                mock.patch.object(models_manager, "_CHUNKED_CHUNK_BYTES", 4096),
                mock.patch.object(models_manager, "_CHUNKED_WORKERS", 4),
                mock.patch.object(models_manager, "_RETRY_DELAYS_S", (0.01,)),
            ):
                res = mgr._stream_http_to_part_chunked(
                    "dl_chunked_retry",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                    on_retry=lambda _c, _t, m: msgs.append(m),
                )
            self.assertEqual(res, ("ok", len(payload), len(payload)))
            self.assertEqual(dest_p.read_bytes(), payload)
            self.assertTrue(any("Chunk retry" in m for m in msgs))
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_chunked_downloader_falls_back_when_no_accept_ranges(self) -> None:
        payload = os.urandom(20 * 1024)
        srv, th, _rngs, url = self._start_chunked_server(payload, accept_ranges=False)
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "chunked_no_rng"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "norng.safetensors"
        part_p = dest_dir / "norng.safetensors.part"
        try:
            with mock.patch.object(models_manager, "_CHUNKED_MIN_BYTES", 1024):
                res = mgr._stream_http_to_part_chunked(
                    "dl_chunked_norng",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                )
            self.assertIsNone(res)
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_collect_system_stats_caches_nvidia_smi_during_transfer(self) -> None:
        with (
            mock.patch.object(comfy, "check_comfy_online", return_value=False),
            mock.patch.object(comfy, "check_llm_online", return_value=False),
            mock.patch.object(models_manager, "is_any_transfer_active", return_value=True),
            mock.patch.object(
                comfy,
                "get_gpu_vram_stats",
                return_value={"gpu_name": "GPU", "vram_used_gb": 0.0, "vram_total_gb": 8.0, "vram_pct": 0},
            ) as m_vram,
        ):
            routes_system.collect_system_stats(cache_readiness=False)
        m_vram.assert_called_once_with(
            comfy_online=False,
            allow_nvidia_smi_cache=True,
            skip_nvidia_smi_when_cached=True,
        )

    def test_chunked_downloader_progress_monotonic_when_chunks_finish_out_of_order(self) -> None:
        payload = os.urandom(16 * 1024)
        sha = hashlib.sha256(payload).hexdigest()
        chunk0_release = threading.Event()
        srv, th, _rngs, url = self._start_chunked_server(
            payload,
            accept_ranges=True,
            etag_sha=sha,
            gate_ranges={"bytes=0-4095": chunk0_release},
        )
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "chunked_ooo"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "ooo.safetensors"
        part_p = dest_dir / "ooo.safetensors.part"
        progress_bytes: list[int] = []

        def _on_progress(cur: int, _tot: int, _bps: float) -> None:
            progress_bytes.append(cur)
            if cur >= 4096:
                chunk0_release.set()

        try:
            with (
                mock.patch.object(models_manager, "_CHUNKED_MIN_BYTES", 1024),
                mock.patch.object(models_manager, "_CHUNKED_CHUNK_BYTES", 4096),
                mock.patch.object(models_manager, "_CHUNKED_WORKERS", 4),
                mock.patch.object(models_manager, "_EMIT_INTERVAL_S", 0.02),
            ):
                res = mgr._stream_http_to_part_chunked(
                    "dl_chunked_ooo",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                    on_progress=_on_progress,
                )
            self.assertEqual(res, ("ok", len(payload), len(payload)))
            self.assertEqual(dest_p.read_bytes(), payload)
            self.assertGreaterEqual(len(progress_bytes), 3)
            self.assertTrue(any(0 < b < len(payload) for b in progress_bytes), progress_bytes)
            self.assertEqual(progress_bytes[-1], len(payload))
            for prev_b, cur_b in zip(progress_bytes, progress_bytes[1:]):
                self.assertGreaterEqual(cur_b, prev_b, progress_bytes)
        finally:
            chunk0_release.set()
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_chunked_downloader_resumes_emits_verify_pct_and_uses_background_io(self) -> None:
        payload = os.urandom(24 * 1024)
        sha = hashlib.sha256(payload).hexdigest()
        prefix_len = 8 * 1024
        srv, th, _rngs, url = self._start_chunked_server(payload, accept_ranges=True, etag_sha=sha)
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "chunked_res_pct"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "respct.safetensors"
        part_p = dest_dir / "respct.safetensors.part"
        part_p.write_bytes(payload[:prefix_len])
        msgs: list[str] = []
        bg_calls = 0
        real_bg = models_manager._thread_background_io

        def _counting_bg():
            nonlocal bg_calls
            bg_calls += 1
            return real_bg()

        try:
            with (
                mock.patch.object(models_manager, "_CHUNKED_MIN_BYTES", 1024),
                mock.patch.object(models_manager, "_CHUNKED_CHUNK_BYTES", 4096),
                mock.patch.object(models_manager, "_CHUNKED_WORKERS", 4),
                mock.patch.object(models_manager, "_EMIT_INTERVAL_S", 0.0),
                mock.patch.object(models_manager, "_HASH_READ_BYTES", 4096),
                mock.patch.object(models_manager, "_thread_background_io", side_effect=_counting_bg),
            ):
                res = mgr._stream_http_to_part_chunked(
                    "dl_chunked_respct",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                    on_retry=lambda _c, _t, m: msgs.append(m),
                )
            self.assertEqual(res, ("ok", len(payload), len(payload)))
            self.assertEqual(dest_p.read_bytes(), payload)
            self.assertTrue(any("Verifying integrity…" in m and "%" in m for m in msgs), msgs)
            self.assertGreaterEqual(bg_calls, 2)
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_chunked_downloader_low_speed_watchdog_retries_stalled_chunk(self) -> None:
        payload = os.urandom(16 * 1024)
        sha = hashlib.sha256(payload).hexdigest()
        srv, th, _rngs, url = self._start_chunked_server(
            payload,
            accept_ranges=True,
            etag_sha=sha,
            trickle_range_once=("bytes=0-4095", 16, 0.04),
        )
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "chunked_trickle"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "trickle.safetensors"
        part_p = dest_dir / "trickle.safetensors.part"
        msgs: list[str] = []
        try:
            with (
                mock.patch.object(models_manager, "_CHUNKED_MIN_BYTES", 1024),
                mock.patch.object(models_manager, "_CHUNKED_CHUNK_BYTES", 4096),
                mock.patch.object(models_manager, "_CHUNKED_WORKERS", 4),
                mock.patch.object(models_manager, "_CHUNKED_LOW_SPEED_WINDOW_S", 0.05),
                mock.patch.object(models_manager, "_CHUNKED_LOW_SPEED_TIME_S", 0.15),
                mock.patch.object(models_manager, "_RETRY_DELAYS_S", (0.01,)),
            ):
                res = mgr._stream_http_to_part_chunked(
                    "dl_chunked_trickle",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                    on_retry=lambda _c, _t, m: msgs.append(m),
                )
            self.assertEqual(res, ("ok", len(payload), len(payload)))
            self.assertEqual(dest_p.read_bytes(), payload)
            self.assertTrue(any("Chunk retry" in m for m in msgs), msgs)
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_total_estimated_clears_when_real_content_length_arrives(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        cat_item = models_manager.MODEL_CATALOG[0]
        try:
            with mock.patch.object(mgr, "_ensure_worker_locked"):
                snap = mgr.enqueue(catalog_id=cat_item["id"], activate=False)
            dl_id = snap["id"]
            self.assertTrue(snap["total_estimated"])
            self.assertGreater(snap["total_bytes"], 0)

            with mgr._lock:
                mgr._items[dl_id]["status"] = "downloading"

            mgr._update_progress(dl_id, 1024, 0, 512.0)
            rec = next(d for d in mgr.list_downloads() if d["id"] == dl_id)
            self.assertTrue(rec["total_estimated"])
            self.assertEqual(rec["pct"], 0.0)
            self.assertIsNone(rec["eta_s"])

            mgr._update_progress(dl_id, 250, 1000, 250.0)
            rec = next(d for d in mgr.list_downloads() if d["id"] == dl_id)
            self.assertFalse(rec["total_estimated"])
            self.assertEqual(rec["total_bytes"], 1000)
            self.assertEqual(rec["pct"], 25.0)
            self.assertEqual(rec["eta_s"], 3)
        finally:
            mgr.stop(timeout=2.0)

    def test_chunked_downloader_403_transient_refresh_failure_retries_and_recovers(self) -> None:
        payload = os.urandom(16 * 1024)
        sha = hashlib.sha256(payload).hexdigest()
        state = {"sent_403": False}
        lock = threading.Lock()

        class _AuthRefreshHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _format: str, *_args) -> None:
                return

            def do_GET(self) -> None:
                rng = self.headers.get("Range") or ""
                with lock:
                    if rng == "bytes=0-4095" and not state["sent_403"]:
                        state["sent_403"] = True
                        self.send_response(403)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                spec = rng.split("=", 1)[1]
                start_s, end_s = spec.split("-", 1)
                start = int(start_s)
                end = min(int(end_s), len(payload) - 1)
                chunk = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _AuthRefreshHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        port = srv.server_address[1]
        url = f"http://127.0.0.1:{port}/model.safetensors"
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "chunked_403"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "auth403.safetensors"
        part_p = dest_dir / "auth403.safetensors.part"
        msgs: list[str] = []
        try:
            # Transient refresh failure (returns None once) -> retries chunk and completes
            with (
                mock.patch.object(models_manager, "_CHUNKED_MIN_BYTES", 1024),
                mock.patch.object(models_manager, "_CHUNKED_CHUNK_BYTES", 4096),
                mock.patch.object(models_manager, "_CHUNKED_WORKERS", 4),
                mock.patch.object(models_manager, "_RETRY_DELAYS_S", (0.01,)),
                mock.patch.object(
                    mgr,
                    "_resolve_chunked_meta",
                    side_effect=[
                        (url, len(payload), sha),
                        None,
                        (url, len(payload), sha),
                    ],
                ),
            ):
                res = mgr._stream_http_to_part_chunked(
                    "dl_chunked_403_transient",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                    on_retry=lambda _c, _t, m: msgs.append(m),
                )
            self.assertEqual(res, ("ok", len(payload), len(payload)))
            self.assertEqual(dest_p.read_bytes(), payload)
            self.assertTrue(any("Chunk retry" in m for m in msgs), msgs)

            # Real origin 403 on refresh -> fails immediately with HTTPError (no retry backoff)
            state["sent_403"] = False
            dest_p2 = dest_dir / "auth403_fatal.safetensors"
            part_p2 = dest_dir / "auth403_fatal.safetensors.part"
            msgs2: list[str] = []
            with (
                mock.patch.object(models_manager, "_CHUNKED_MIN_BYTES", 1024),
                mock.patch.object(models_manager, "_CHUNKED_CHUNK_BYTES", 4096),
                mock.patch.object(models_manager, "_CHUNKED_WORKERS", 4),
                mock.patch.object(models_manager, "_RETRY_DELAYS_S", (0.01,)),
                mock.patch.object(
                    mgr,
                    "_resolve_chunked_meta",
                    side_effect=[
                        (url, len(payload), sha),
                        urllib.error.HTTPError(url, 403, "HTTP 403", {}, None),  # type: ignore[arg-type]
                    ],
                ),
            ):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    mgr._stream_http_to_part_chunked(
                        "dl_chunked_403_fatal",
                        url,
                        str(dest_dir),
                        str(dest_p2),
                        str(part_p2),
                        threading.Event(),
                        on_retry=lambda _c, _t, m: msgs2.append(m),
                    )
            self.assertEqual(ctx.exception.code, 403)
            self.assertEqual(msgs2, [])
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_chunked_downloader_cancel_during_head_leaves_no_part_file(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "chunked_cancel_head"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "cancelhead.safetensors"
        part_p = dest_dir / "cancelhead.safetensors.part"
        cancel_ev = threading.Event()

        def _fake_probe(_url: str):
            cancel_ev.set()
            return ("http://127.0.0.1:9/model.safetensors", 16 * 1024, None)

        try:
            with mock.patch.object(mgr, "_resolve_chunked_meta", side_effect=_fake_probe):
                res = mgr._stream_http_to_part_chunked(
                    "dl_cancel_head",
                    "http://127.0.0.1:9/model.safetensors",
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    cancel_ev,
                )
            self.assertEqual(res, ("aborted", 0, 16 * 1024))
            self.assertFalse(part_p.exists())
            self.assertFalse(dest_p.exists())
        finally:
            mgr.stop(timeout=2.0)

    def test_chunked_downloader_follows_redirect_on_range_get(self) -> None:
        payload = os.urandom(16 * 1024)
        sha = hashlib.sha256(payload).hexdigest()

        class _RedirectRangeHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _format: str, *_args) -> None:
                return

            def do_HEAD(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("X-Linked-Etag", f'"{sha}"')
                self.end_headers()

            def do_GET(self) -> None:
                if self.path == "/model.safetensors":
                    self.send_response(302)
                    self.send_header("Location", "/edge/model.safetensors")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                rng = self.headers.get("Range") or ""
                spec = rng.split("=", 1)[1]
                start_s, end_s = spec.split("-", 1)
                start = int(start_s)
                end = min(int(end_s), len(payload) - 1)
                chunk = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _RedirectRangeHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        port = srv.server_address[1]
        url = f"http://127.0.0.1:{port}/model.safetensors"
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "chunked_redir"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "redir.safetensors"
        part_p = dest_dir / "redir.safetensors.part"
        try:
            with (
                mock.patch.object(models_manager, "_CHUNKED_MIN_BYTES", 1024),
                mock.patch.object(models_manager, "_CHUNKED_CHUNK_BYTES", 4096),
                mock.patch.object(models_manager, "_CHUNKED_WORKERS", 4),
            ):
                res = mgr._stream_http_to_part_chunked(
                    "dl_chunked_redir",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                )
            self.assertEqual(res, ("ok", len(payload), len(payload)))
            self.assertEqual(dest_p.read_bytes(), payload)
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_chunked_downloader_wifi_adaptive_pacing_and_drop_backoff(self) -> None:
        payload = os.urandom(20 * 1024)
        sha = hashlib.sha256(payload).hexdigest()
        srv, th, _rngs, url = self._start_chunked_server(
            payload,
            accept_ranges=True,
            etag_sha=sha,
            fail_range_once="bytes=8192-12287",
        )
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        dest_dir = self._tmp / "chunked_wifi"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "wifi.safetensors"
        part_p = dest_dir / "wifi.safetensors.part"
        rtt_vals = iter([2.0, 120.0, 120.0])
        worker_names: list[str] = []
        real_thread = threading.Thread

        def _track_thread(*args, **kwargs):
            name = kwargs.get("name") or ""
            if name.startswith("fs-chunk-"):
                worker_names.append(name)
            return real_thread(*args, **kwargs)

        try:
            with (
                mock.patch.object(models_manager, "_CHUNKED_MIN_BYTES", 1024),
                mock.patch.object(models_manager, "_CHUNKED_CHUNK_BYTES", 4096),
                mock.patch.object(models_manager, "_CHUNKED_WORKERS", 4),
                mock.patch.object(models_manager, "_CHUNKED_WIFI_WORKERS", 2),
                mock.patch.object(models_manager, "_RETRY_DELAYS_S", (0.01,)),
                mock.patch.object(models_manager, "_is_wifi_default_route", return_value=True),
                mock.patch.object(models_manager, "_get_default_gateway_ipv4", return_value=0x0101A8C0),
                mock.patch.object(
                    models_manager, "_ping_ipv4_rtt_ms", side_effect=lambda *_a, **_kw: next(rtt_vals, 120.0)
                ),
                mock.patch.object(models_manager.threading, "Thread", side_effect=_track_thread),
            ):
                res = mgr._stream_http_to_part_chunked(
                    "dl_chunked_wifi",
                    url,
                    str(dest_dir),
                    str(dest_p),
                    str(part_p),
                    threading.Event(),
                )
            self.assertEqual(res, ("ok", len(payload), len(payload)))
            self.assertEqual(dest_p.read_bytes(), payload)
            self.assertEqual(len(worker_names), 2)
            self.assertGreaterEqual(mgr._session_drop_step, 1)
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_zero_byte_models_not_ready_and_empty_download_rejected(self) -> None:
        from fs.core import sam_wand

        # Create 0-byte model files for ComfyUI, LLM, and SAM
        unet_p = self._comfy_dir / "models/diffusion_models/qwen-image-2.1-UC-int8_convrot.safetensors"
        clip_p = self._comfy_dir / "models/text_encoders/qwen3vl_8b_w4a8.safetensors"
        vae_p = self._comfy_dir / "models/vae/qwen_image_2.1_vae_bf16.safetensors"
        for p in (unet_p, clip_p, vae_p):
            p.write_bytes(b"")
        (self._llm_dir / "models/Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf").write_bytes(b"")
        (self._llm_dir / "models/mmproj-F16.gguf").write_bytes(b"")

        sam_dir = self._tmp / "sam_zero" / "onnx"
        sam_dir.mkdir(parents=True, exist_ok=True)
        for fn in (
            "vision_encoder.onnx",
            "vision_encoder.onnx_data",
            "prompt_encoder_mask_decoder.onnx",
            "prompt_encoder_mask_decoder.onnx_data",
        ):
            (sam_dir / fn).write_bytes(b"")

        self.assertFalse(sam_wand._has_model_files(sam_dir.parent))
        self.assertEqual(sorted(config.missing_comfy_models(str(self._comfy_dir))), ["clip", "unet", "vae"])
        routes_system._comfy_ready_cache = None
        self.assertEqual(routes_system._comfy_readiness(False), (False, "missing_models"))
        self.assertEqual(routes_system._llm_readiness(False), (False, "missing_model"))

        inv = models_manager.build_inventory()
        self.assertFalse(inv["summary"]["all_comfy_ready"])
        self.assertEqual(inv["summary"]["comfy_ready"], 0)
        self.assertEqual(inv["summary"]["llm_ready"], 0)

        # Empty 200 response without Content-Length must fail and not create a 0-byte file
        class _EmptyNoCLHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args) -> None:
                return

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Connection", "close")
                self.end_headers()

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _EmptyNoCLHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        try:
            with mock.patch.object(models_manager, "_RETRY_DELAYS_S", (0.0,)):
                dl = mgr.enqueue(
                    custom_url=f"http://127.0.0.1:{port}/zero.gguf",
                    slot="llm_model",
                    activate=False,
                )
                deadline = time.monotonic() + 5.0
                final_rec = None
                while time.monotonic() < deadline:
                    cur = next((x for x in mgr.list_downloads() if x["id"] == dl["id"]), None)
                    if cur and cur["status"] in ("done", "error"):
                        final_rec = cur
                        break
                    time.sleep(0.03)
            self.assertIsNotNone(final_rec)
            self.assertEqual(final_rec["status"], "error")
            self.assertFalse((self._llm_dir / "models/zero.gguf").exists())
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()

    def test_user_models_catalog_merge_and_malformed_fallback(self) -> None:
        import json as _json

        user_cat = self._tmp / "user_models.json"
        user_cat.write_text(
            _json.dumps(
                {
                    "families": [{"id": "custom_fam", "name": "Custom Family", "group": "comfy", "slots": ["unet"]}],
                    "items": [
                        {
                            "id": "my_custom_unet",
                            "family": "custom_fam",
                            "slot": "unet",
                            "name": "My Custom UNET",
                            "filename": "my_custom.safetensors",
                            "size_gb": 1.2,
                            "sources": [
                                {"label": "ModelScope", "url": "https://modelscope.cn/models/a/b/resolve/master/my_custom.safetensors"},
                                {"label": "Hugging Face", "url": "https://huggingface.co/a/b/resolve/main/my_custom.safetensors"},
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(models_manager, "USER_MODELS_PATH", user_cat), mock.patch.object(
            models_manager, "_CATALOG_MTIME_SIG", (None, None)
        ):
            inv = models_manager.build_inventory()
            fam_ids = {f["id"] for f in inv["families"]}
            self.assertIn("qwen21", fam_ids)
            self.assertIn("custom_fam", fam_ids)
            item = next(c for c in inv["catalog"] if c["id"] == "my_custom_unet")
            self.assertTrue(item["user_defined"])
            self.assertEqual(item["source_labels"], ["ModelScope", "Hugging Face"])

        # Malformed user_models.json must not crash catalog loading
        user_cat.write_text("{not valid json", encoding="utf-8")
        with mock.patch.object(models_manager, "USER_MODELS_PATH", user_cat), mock.patch.object(
            models_manager, "_CATALOG_MTIME_SIG", (None, None)
        ):
            items = models_manager.get_catalog_items()
            self.assertTrue(len(items) > 0)

    def test_domain_token_isolation_and_dns_ssrf_guard(self) -> None:
        env_patch = {"HF_TOKEN": "hf_secret_123", "CIVITAI_TOKEN": "civ_secret_456"}
        with mock.patch.dict(os.environ, env_patch, clear=False):
            hf_h = models_manager._auth_headers_for_url("https://huggingface.co/a/b/resolve/main/m.safetensors")
            self.assertEqual(hf_h.get("Authorization"), "Bearer hf_secret_123")
            civ_h = models_manager._auth_headers_for_url("https://civitai.com/api/download/models/1")
            self.assertEqual(civ_h.get("Authorization"), "Bearer civ_secret_456")
            ms_h = models_manager._auth_headers_for_url("https://modelscope.cn/models/a/b/m.safetensors")
            self.assertNotIn("Authorization", ms_h)
            http_h = models_manager._auth_headers_for_url("http://huggingface.co/a/b/resolve/main/m.safetensors")
            self.assertNotIn("Authorization", http_h)

        # DNS SSRF guard blocks hosts resolving to private/loopback/link-local IPs
        for bad_ip in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "::1"):
            fake_info = [(2, 1, 6, "", (bad_ip, 443))]
            with mock.patch.object(models_manager.socket, "getaddrinfo", return_value=fake_info):
                with self.assertRaises(ValueError, msg=bad_ip):
                    models_manager._assert_resolved_host_public("evil.example.org", 443)

    def test_validate_model_file_format(self) -> None:
        import json as _json
        import struct as _struct

        # Valid minimal safetensors
        hdr = _json.dumps({"__metadata__": {"ok": "1"}}).encode("utf-8")
        st_ok = self._tmp / "ok.safetensors"
        st_ok.write_bytes(_struct.pack("<Q", len(hdr)) + hdr + b"\x00" * 16)
        models_manager.validate_model_file_format(str(st_ok), "ok.safetensors", strict=True)

        # Truncated/invalid safetensors
        st_bad = self._tmp / "bad.safetensors"
        st_bad.write_bytes(_struct.pack("<Q", 999999) + b"{}")
        with self.assertRaises(ValueError):
            models_manager.validate_model_file_format(str(st_bad), "bad.safetensors", strict=True)

        # Valid GGUF magic vs wrong magic
        gguf_ok = self._tmp / "ok.gguf"
        gguf_ok.write_bytes(b"GGUF\x03\x00\x00\x00" + b"\x00" * 32)
        models_manager.validate_model_file_format(str(gguf_ok), "ok.gguf", strict=True)

        gguf_bad = self._tmp / "bad.gguf"
        gguf_bad.write_bytes(b"NOPE" + b"\x00" * 32)
        with self.assertRaises(ValueError):
            models_manager.validate_model_file_format(str(gguf_bad), "bad.gguf", strict=True)

        # HTML login page disguised as .pth
        html_fake = self._tmp / "login.pth"
        html_fake.write_bytes(b"<!DOCTYPE html><html><body>Login</body></html>")
        with self.assertRaises(ValueError):
            models_manager.validate_model_file_format(str(html_fake), "login.pth", strict=True)

    def test_mirror_fallback_and_explicit_sha256(self) -> None:
        good_data = b"GGUF_MIRROR_OK_" * 64
        good_sha = hashlib.sha256(good_data).hexdigest()

        class _MirrorHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args) -> None:
                return

            def do_HEAD(self) -> None:
                if self.path.startswith("/fail"):
                    self.send_response(503)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(good_data)))
                self.end_headers()

            def do_GET(self) -> None:
                if self.path.startswith("/fail"):
                    self.send_response(503)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(good_data)))
                self.end_headers()
                self.wfile.write(good_data)

        srv = _ThreadingHTTPServer(("127.0.0.1", 0), _MirrorHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        fake_cat = {
            "id": "mirror_test_llm",
            "slot": "llm_model",
            "group": "llm",
            "name": "Mirror Test GGUF",
            "filename": "mirror_test.gguf",
            "size_gb": 0.001,
            "sha256": good_sha,
            "sources": [
                {"label": "Primary", "url": f"http://127.0.0.1:{port}/fail/mirror_test.gguf"},
                {"label": "Mirror", "url": f"http://127.0.0.1:{port}/ok/mirror_test.gguf"},
            ],
            "url": f"http://127.0.0.1:{port}/fail/mirror_test.gguf",
        }
        try:
            with mock.patch.object(models_manager, "get_catalog_item", return_value=fake_cat), mock.patch.object(
                models_manager, "_RETRY_DELAYS_S", (0.0,)
            ):
                dl = mgr.enqueue(catalog_id="mirror_test_llm", activate=False)
                deadline = time.monotonic() + 5.0
                final_rec = None
                while time.monotonic() < deadline:
                    cur = next((x for x in mgr.list_downloads() if x["id"] == dl["id"]), None)
                    if cur and cur["status"] in ("done", "error"):
                        final_rec = cur
                        break
                    time.sleep(0.03)
            self.assertIsNotNone(final_rec)
            self.assertEqual(final_rec["status"], "done", msg=str(final_rec))
            self.assertEqual((self._llm_dir / "models/mirror_test.gguf").read_bytes(), good_data)

            # Explicit bad SHA256 must fail and remove .part
            dl_bad = mgr.enqueue(
                custom_url=f"http://127.0.0.1:{port}/ok/bad_explicit.gguf",
                slot="llm_model",
                expected_sha256="0" * 64,
                activate=False,
            )
            deadline = time.monotonic() + 5.0
            bad_rec = None
            while time.monotonic() < deadline:
                cur = next((x for x in mgr.list_downloads() if x["id"] == dl_bad["id"]), None)
                if cur and cur["status"] in ("done", "error"):
                    bad_rec = cur
                    break
                time.sleep(0.03)
            self.assertIsNotNone(bad_rec)
            self.assertEqual(bad_rec["status"], "error")
            self.assertFalse((self._llm_dir / "models/bad_explicit.gguf").exists())
        finally:
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()

    def test_import_local_model_copy_move_and_guards(self) -> None:
        import json as _json
        import struct as _struct

        hdr = _json.dumps({"__metadata__": {"t": "1"}}).encode("utf-8")
        src_copy = self._tmp / "local_copy.safetensors"
        src_copy.write_bytes(_struct.pack("<Q", len(hdr)) + hdr + b"\x00" * 32)

        r_copy = self.client.post(
            "/api/models/import",
            headers=HEADERS,
            json={"slot": "unet", "source_path": str(src_copy), "mode": "copy", "activate": True},
        )
        self.assertEqual(r_copy.status_code, 200, msg=r_copy.text)
        self.assertTrue(src_copy.exists())
        self.assertTrue((self._comfy_dir / "models/diffusion_models/local_copy.safetensors").exists())

        # Duplicate conflict -> 409
        r_dup = self.client.post(
            "/api/models/import",
            headers=HEADERS,
            json={"slot": "unet", "source_path": str(src_copy), "mode": "copy", "activate": False},
        )
        self.assertEqual(r_dup.status_code, 409)

        # Move removes source file
        src_move = self._tmp / "local_move.gguf"
        src_move.write_bytes(b"GGUF\x03\x00\x00\x00" + b"\x00" * 32)
        r_move = self.client.post(
            "/api/models/import",
            headers=HEADERS,
            json={"slot": "llm_model", "source_path": str(src_move), "mode": "move", "activate": False},
        )
        self.assertEqual(r_move.status_code, 200, msg=r_move.text)
        self.assertFalse(src_move.exists())
        self.assertTrue((self._llm_dir / "models/local_move.gguf").exists())

        # mmproj guard -> 400
        src_mm = self._tmp / "mmproj-local.gguf"
        src_mm.write_bytes(b"GGUF\x03\x00\x00\x00" + b"\x00" * 16)
        r_mm = self.client.post(
            "/api/models/import",
            headers=HEADERS,
            json={"slot": "llm_model", "source_path": str(src_mm), "mode": "copy", "activate": False},
        )
        self.assertEqual(r_mm.status_code, 400)

        # Invalid format -> 400
        src_bad = self._tmp / "corrupt.safetensors"
        src_bad.write_bytes(b"<!DOCTYPE html>not weights")
        r_bad = self.client.post(
            "/api/models/import",
            headers=HEADERS,
            json={"slot": "unet", "source_path": str(src_bad), "mode": "copy", "activate": False},
        )
        self.assertEqual(r_bad.status_code, 400)

    def test_family_resolution_and_optional_packs_do_not_clobber_qwen(self) -> None:
        self.assertEqual(models_manager.resolve_model_family("flux-2-klein-4b-nvfp4.safetensors")["id"], "flux2_klein")
        self.assertEqual(models_manager.resolve_model_family("custom-flux2-klein-fp8.safetensors")["id"], "flux2_klein")
        self.assertEqual(models_manager.resolve_model_family("z_image_turbo_int8_convrot.safetensors")["id"], "z_image_turbo")
        self.assertEqual(models_manager.resolve_model_family("uc_int8")["id"], "qwen21")

        # Missing clip/vae reported for FLUX.2 Klein
        comp_miss = models_manager.resolve_family_components("flux-2-klein-4b-nvfp4.safetensors")
        self.assertFalse(comp_miss["ready"])
        self.assertEqual({m["filename"] for m in comp_miss["missing_components"]}, {"qwen_3_4b_fp8_mixed.safetensors", "flux2-vae.safetensors"})

        # Installing shared encoder + flux2-vae marks FLUX.2 ready, while Z-Image still misses ae.safetensors
        te_dir = self._comfy_dir / "models" / "text_encoders"
        vae_dir = self._comfy_dir / "models" / "vae"
        te_dir.mkdir(parents=True, exist_ok=True)
        vae_dir.mkdir(parents=True, exist_ok=True)
        (te_dir / "qwen_3_4b_fp8_mixed.safetensors").write_bytes(b"te")
        (vae_dir / "flux2-vae.safetensors").write_bytes(b"vae")

        comp_flux = models_manager.resolve_family_components("flux-2-klein-4b-nvfp4.safetensors")
        self.assertTrue(comp_flux["ready"])
        self.assertEqual(comp_flux["clip"], "qwen_3_4b_fp8_mixed.safetensors")
        self.assertEqual(comp_flux["vae"], "flux2-vae.safetensors")

        comp_zi = models_manager.resolve_family_components("z_image_turbo_int8_convrot.safetensors")
        self.assertFalse(comp_zi["ready"])
        self.assertEqual([m["filename"] for m in comp_zi["missing_components"]], ["ae.safetensors"])

        # Optional pack skips already-installed shared encoder & enqueues remaining items with activate=False
        mgr = models_manager.ModelDownloadManager()
        enqueued = []
        with mock.patch.object(mgr, "enqueue", side_effect=lambda **kw: enqueued.append(kw) or {"id": kw["catalog_id"], "status": "queued"}):
            res = mgr.enqueue_pack("z_image_turbo", require_engine=False)
        self.assertTrue(res["ok"])
        self.assertEqual([e["catalog_id"] for e in enqueued], ["z_image_turbo_int8", "flux_ae_vae"])
        self.assertTrue(all(e["activate"] is False for e in enqueued))

    def test_lora_slot_scan_import_delete_and_qwen_family_readiness(self) -> None:
        import json
        import struct

        self.assertIn("lora", models_manager.MODEL_SLOTS)
        self.assertEqual(models_manager.MODEL_SLOTS["lora"]["config_key"], "")
        self.assertEqual(models_manager.MODEL_SLOTS["lora"]["open_target"], "comfy_loras")

        # Create minimal valid safetensors LoRA file
        header = json.dumps({"__metadata__": {"test": "1"}}).encode("utf-8")
        lora_bytes = struct.pack("<Q", len(header)) + header + b"\x00\x00"
        src_lora = self._tmp / "demo_style.safetensors"
        src_lora.write_bytes(lora_bytes)

        prev_cfg = config.get_app_config()
        res_imp = models_manager.import_local_model("lora", str(src_lora), mode="copy", activate=True)
        self.assertTrue(res_imp["ok"])
        self.assertFalse(res_imp["activated"])
        self.assertEqual(res_imp["slot"], "lora")
        self.assertEqual(config.get_app_config()["comfy_unet"], prev_cfg["comfy_unet"])
        self.assertEqual(config.get_app_config()["comfy_vae"], prev_cfg["comfy_vae"])

        files, _partials = models_manager.scan_slot_files("lora")
        self.assertEqual([f["name"] for f in files], ["demo_style.safetensors"])

        inv = models_manager.build_inventory()
        self.assertIn("lora", inv["slots"])
        self.assertEqual(inv["summary"]["lora_count"], 1)
        self.assertIn("qwen21", inv["family_readiness"])
        self.assertIn("flux2_klein", inv["family_readiness"])
        self.assertIn("z_image_turbo", inv["family_readiness"])

        res_del = models_manager.delete_local_model("lora", "demo_style.safetensors")
        self.assertTrue(res_del["ok"])
        self.assertEqual(models_manager.scan_slot_files("lora")[0], [])

    def test_detect_lora_compatibility_and_catalog_metadata(self) -> None:
        import json
        import struct

        def _make_st(path: Path, header_obj: dict) -> Path:
            hdr = json.dumps(header_obj).encode("utf-8")
            path.write_bytes(struct.pack("<Q", len(hdr)) + hdr + b"\x00\x00")
            return path

        qwen_p = _make_st(
            self._tmp / "q.safetensors",
            {"diffusion_model.transformer_blocks.0.img_mlp.net.0.lora_A.weight": {"dtype": "BF16", "shape": [8, 4096], "data_offsets": [0, 0]}},
        )
        flux2_p = _make_st(
            self._tmp / "f2.safetensors",
            {"diffusion_model.double_blocks.4.img_attn.proj.lora_A.weight": {"dtype": "BF16", "shape": [16, 3072], "data_offsets": [0, 0]}},
        )
        zi_p = _make_st(
            self._tmp / "zi.safetensors",
            {
                "__metadata__": {"ss_base_model_version": "zimage"},
                "diffusion_model.layers.0.adaLN_modulation.0.lora_A.weight": {"dtype": "BF16", "shape": [16, 256], "data_offsets": [0, 0]},
            },
        )
        flux1_p = _make_st(
            self._tmp / "f1.safetensors",
            {"diffusion_model.double_blocks.12.img_attn.proj.lora_A.weight": {"dtype": "BF16", "shape": [16, 3072], "data_offsets": [0, 0]}},
        )
        sdxl_p = _make_st(
            self._tmp / "sdxl.safetensors",
            {
                "lora_unet_down_blocks_0_attentions_0.lora_down.weight": {"dtype": "BF16", "shape": [16, 320], "data_offsets": [0, 0]},
                "lora_te2_text_model.lora_down.weight": {"dtype": "BF16", "shape": [16, 768], "data_offsets": [0, 0]},
            },
        )
        empty_p = _make_st(self._tmp / "empty.safetensors", {"__metadata__": {}})
        bad_p = self._tmp / "corrupt.safetensors"
        bad_p.write_bytes(b"not-a-safetensors-file")

        self.assertEqual(models_manager.detect_lora_compatibility(str(qwen_p))["family"], "qwen21")
        self.assertTrue(models_manager.detect_lora_compatibility(str(qwen_p))["compatible"])
        self.assertEqual(models_manager.detect_lora_compatibility(str(flux2_p))["family"], "flux2_klein")
        self.assertTrue(models_manager.detect_lora_compatibility(str(flux2_p))["compatible"])
        self.assertEqual(models_manager.detect_lora_compatibility(str(zi_p))["family"], "z_image_turbo")
        self.assertTrue(models_manager.detect_lora_compatibility(str(zi_p))["compatible"])
        self.assertEqual(models_manager.detect_lora_compatibility(str(flux1_p))["family"], "unsupported")
        self.assertFalse(models_manager.detect_lora_compatibility(str(flux1_p))["compatible"])
        self.assertIn("FLUX.1", models_manager.detect_lora_compatibility(str(flux1_p))["family_name"])
        self.assertEqual(models_manager.detect_lora_compatibility(str(sdxl_p))["family"], "unsupported")
        self.assertFalse(models_manager.detect_lora_compatibility(str(sdxl_p))["compatible"])
        self.assertIn("SDXL", models_manager.detect_lora_compatibility(str(sdxl_p))["family_name"])
        self.assertEqual(models_manager.detect_lora_compatibility(str(empty_p))["family"], "unknown")
        self.assertIsNone(models_manager.detect_lora_compatibility(str(empty_p))["compatible"])
        self.assertEqual(models_manager.detect_lora_compatibility(str(bad_p))["family"], "unknown")

        # Import Qwen LoRA and verify compat in import response & inventory
        res_imp = models_manager.import_local_model("lora", str(qwen_p), mode="copy", activate=False)
        self.assertEqual(res_imp["compat"]["family"], "qwen21")

        inv = models_manager.build_inventory()
        lora_entries = inv["slots"]["lora"]["files"]
        self.assertEqual(len(lora_entries), 1)
        self.assertEqual(lora_entries[0]["compat"]["family"], "qwen21")

        uc_item = next(i for i in inv["catalog"] if i["id"] == "qwen21_uc_int8")
        self.assertEqual(uc_item["display_name"], "Qwen Image 2.1 Uncensored")

        fams_by_id = {f["id"]: f for f in inv["families"]}
        for fid in ("qwen21", "flux2_klein", "z_image_turbo"):
            self.assertTrue(fams_by_id[fid].get("lora_links"), f"Missing lora_links for {fid}")
            for lk in fams_by_id[fid]["lora_links"]:
                self.assertTrue(lk["url"].startswith("https://huggingface.co/"))

        st = inv.get("storage") or {}
        self.assertIn("image_models_bytes", st)
        self.assertIn("loras_bytes", st)
        self.assertIn("llm_bytes", st)
        self.assertIn("tools_bytes", st)
        self.assertGreater(st["loras_bytes"], 0)
        self.assertEqual(
            st["total_bytes"],
            st["image_models_bytes"] + st["loras_bytes"] + st["llm_bytes"] + st["tools_bytes"],
        )
        self.assertGreaterEqual(st["disk_free_bytes"], 0)

    def test_delete_active_unet_auto_reassigns_and_custom_family_unets_in_inventory(self) -> None:
        unet_dir = self._comfy_dir / "models" / "diffusion_models"
        unet_dir.mkdir(parents=True, exist_ok=True)
        uc = unet_dir / "qwen-image-2.1-UC-int8_convrot.safetensors"
        off = unet_dir / "qwen_image_2.1_int8_convrot.safetensors"
        flux_custom = unet_dir / "flux-2-klein-4b-bf16.safetensors"
        zi_custom = unet_dir / "z-image-turbo-fp8.safetensors"
        for p in (uc, off, flux_custom, zi_custom):
            p.write_bytes(b"weights")

        config.save_app_config({"comfy_unet": uc.name})
        inv = models_manager.build_inventory()
        fr = inv["family_readiness"]
        self.assertTrue(fr["flux2_klein"]["unet_installed"])
        self.assertIn(flux_custom.name, fr["flux2_klein"]["installed_unets"])
        self.assertTrue(fr["z_image_turbo"]["unet_installed"])
        self.assertIn(zi_custom.name, fr["z_image_turbo"]["installed_unets"])

        res = models_manager.delete_local_model("unet", uc.name)
        self.assertTrue(res["ok"])
        self.assertTrue(res["was_active"])
        self.assertEqual(res["reassigned_to"], off.name)
        self.assertEqual(config.comfy_unet(), off.name)

    def test_mirror_fallback_preserves_part_on_network_drop_and_unreachable_mirror(self) -> None:
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        dest_dir = self._comfy_dir / "models" / "diffusion_models"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "partial_test.safetensors"
        part_p = dest_dir / "partial_test.safetensors.part"
        part_p.write_bytes(b"PARTIAL_DATA" * 100)

        self.assertFalse(models_manager._is_mirror_fallback_eligible(OSError(11001, "getaddrinfo failed"), 1024))
        self.assertFalse(models_manager._is_mirror_fallback_eligible(TimeoutError("timed out"), 1024))
        self.assertTrue(models_manager._is_mirror_fallback_eligible(urllib.error.HTTPError("https://x", 503, "503", {}, None), 1024))
        self.assertTrue(models_manager._is_mirror_fallback_eligible(RuntimeError("SHA256 mismatch"), 1024))
        self.assertFalse(models_manager._is_mirror_fallback_eligible(urllib.error.URLError("Refusing host resolving to private IP"), 0))

        # Network drop with existing .part must NOT delete .part or probe mirror
        rec_net = {
            "id": "dl_net",
            "slot": "unet",
            "filename": dest_p.name,
            "url": "https://huggingface.co/o/r/resolve/main/partial_test.safetensors",
            "urls": [
                "https://huggingface.co/o/r/resolve/main/partial_test.safetensors",
                "https://modelscope.cn/models/o/r/resolve/master/partial_test.safetensors",
            ],
            "source_labels": ["Hugging Face", "ModelScope"],
            "dest_dir": str(dest_dir),
            "dest_path": str(dest_p),
            "part_path": str(part_p),
            "activate": False,
        }
        mgr._items["dl_net"] = {**rec_net, "status": "downloading", "downloaded_bytes": 0, "total_bytes": 0, "pct": 0.0, "speed_mbps": 0.0, "eta_s": None, "detail": "", "error": "", "updated_at": time.time()}
        mgr._cancel_events["dl_net"] = threading.Event()
        with mock.patch.object(mgr, "_stream_http_to_part", side_effect=OSError(11001, "getaddrinfo failed")), mock.patch.object(
            mgr, "_probe_mirror_reachable", side_effect=AssertionError("Must not switch mirrors on network drop")
        ):
            mgr._download_item("dl_net")
        self.assertTrue(part_p.is_file())
        self.assertEqual(mgr._items["dl_net"]["status"], "error")

        # HTTP 503 with unreachable mirror must also preserve .part
        mgr._items["dl_503"] = {**rec_net, "id": "dl_503", "status": "downloading", "downloaded_bytes": 0, "total_bytes": 0, "pct": 0.0, "speed_mbps": 0.0, "eta_s": None, "detail": "", "error": "", "updated_at": time.time()}
        mgr._cancel_events["dl_503"] = threading.Event()
        with mock.patch.object(
            mgr,
            "_stream_http_to_part",
            side_effect=urllib.error.HTTPError(rec_net["url"], 503, "Service Unavailable", {}, None),
        ), mock.patch.object(mgr, "_probe_mirror_reachable", return_value=False):
            mgr._download_item("dl_503")
        self.assertTrue(part_p.is_file())
        self.assertEqual(mgr._items["dl_503"]["status"], "error")

    def test_curl_redirect_validation_cdn_refresh_and_ssrf_non_retryable(self) -> None:
        self.assertFalse(models_manager._is_retryable_download_error(urllib.error.URLError("Refusing host resolving to private IP 127.0.0.1")))
        self.assertFalse(models_manager._is_retryable_download_error(urllib.error.URLError("Refusing non-HTTPS redirect to http://evil.example")))

        cmd, _ = models_manager._build_curl_invocation(
            r"C:\Windows\System32\curl.exe",
            "https://huggingface.co/owner/repo/resolve/main/model.safetensors",
            r"D:\tmp\model.safetensors.part",
            r"D:\tmp\hdr.txt",
        )
        self.assertNotIn("--location", cmd)
        self.assertNotIn("--max-redirs", cmd)
        self.assertIn("--proto-redir", cmd)

        # _resolve_chunked_meta must propagate SSRF "Refusing " errors instead of swallowing them
        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        with mock.patch.object(models_manager, "_assert_resolved_host_public", side_effect=ValueError("Refusing host 'evil.example' resolving to private or local IP 127.0.0.1")):
            with self.assertRaises(ValueError) as cm:
                mgr._resolve_chunked_meta("https://evil.example/model.safetensors")
            self.assertIn("Refusing host", str(cm.exception))

        # _stream_http_to_part_curl refreshes expired presigned CDN URL on HTTP 403
        dest_dir = self._tmp / "curl_refresh"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "model.safetensors"
        part_p = dest_dir / "model.safetensors.part"
        base_url = "https://huggingface.co/owner/repo/resolve/main/model.safetensors"
        cdn_urls = [
            "https://cdn1.example.com/signed?exp=old",
            "https://cdn2.example.com/signed?exp=new",
        ]
        probe_calls: list[str] = []
        curl_urls: list[str] = []

        def _fake_probe(u: str):
            probe_calls.append(u)
            return (8, None, cdn_urls[min(len(probe_calls) - 1, 1)])

        class _FakeCurlProc:
            def __init__(self, rc: int, stderr_txt: str = "", write_bytes: bytes = b"") -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(stderr_txt.encode("utf-8"))
                self._write_bytes = write_bytes
                self._polled = False

            def poll(self):
                if not self._polled:
                    self._polled = True
                    if self._write_bytes:
                        part_p.write_bytes(self._write_bytes)
                    return self.returncode
                return self.returncode

        def _fake_popen(popen_cmd, **_kw):
            target_u = popen_cmd[-1]
            curl_urls.append(target_u)
            if len(curl_urls) == 1:
                return _FakeCurlProc(22, "curl: (22) The requested URL returned error: 403")
            return _FakeCurlProc(0, "", write_bytes=b"12345678")

        with mock.patch.object(mgr, "_probe_download_head", side_effect=_fake_probe), mock.patch.object(
            models_manager, "_assert_resolved_host_public"
        ), mock.patch.object(models_manager, "validate_model_file_format"), mock.patch.object(
            models_manager.subprocess, "Popen", side_effect=_fake_popen
        ):
            status, final_b, total_b = mgr._stream_http_to_part_curl(
                "dl_ref",
                r"C:\Windows\System32\curl.exe",
                base_url,
                str(dest_dir),
                str(dest_p),
                str(part_p),
                threading.Event(),
            )
        self.assertEqual((status, final_b, total_b), ("ok", 8, 8))
        self.assertEqual(len(probe_calls), 2)
        self.assertEqual(curl_urls, cdn_urls)

    def test_curl_redirect_resets_hasher_and_sha_verifies(self) -> None:
        import hashlib

        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=False)
        dest_dir = self._tmp / "curl_hash_reset"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_p = dest_dir / "model.safetensors"
        part_p = dest_dir / "model.safetensors.part"
        payload = b"PAYLOAD_DATA_1234567890"
        expected_sha = hashlib.sha256(payload).hexdigest()
        base_url = "https://huggingface.co/owner/repo/resolve/main/model.safetensors"
        next_url = "https://cdn.example.com/model.safetensors"
        calls: list[str] = []

        class _FakeProc:
            def __init__(self, hdr_path: str, hdr_txt: str, body: bytes) -> None:
                self.returncode = 0
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(b"")
                self._hdr_path = hdr_path
                self._hdr_txt = hdr_txt
                self._body = body
                self._polls = 0

            def poll(self):
                self._polls += 1
                if self._polls == 1:
                    Path(self._hdr_path).write_bytes(self._hdr_txt.encode("utf-8"))
                    with open(part_p, "ab") as f:
                        f.write(self._body)
                    return None
                return 0

        def _fake_popen(popen_cmd, **_kw):
            hdr_p = popen_cmd[popen_cmd.index("--dump-header") + 1]
            calls.append(popen_cmd[-1])
            if len(calls) == 1:
                return _FakeProc(hdr_p, f"HTTP/1.1 302 Found\r\nLocation: {next_url}\r\n\r\n", b"<html>302</html>")
            return _FakeProc(hdr_p, f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\n\r\n", payload)

        with mock.patch.object(mgr, "_probe_download_head", return_value=(0, None, base_url)), mock.patch.object(
            models_manager, "_assert_resolved_host_public"
        ), mock.patch.object(models_manager, "validate_model_file_format"), mock.patch.object(
            models_manager.subprocess, "Popen", side_effect=_fake_popen
        ):
            status, final_b, total_b = mgr._stream_http_to_part_curl(
                "dl_hr",
                r"C:\Windows\System32\curl.exe",
                base_url,
                str(dest_dir),
                str(dest_p),
                str(part_p),
                threading.Event(),
                expected_sha256=expected_sha,
            )
        self.assertEqual((status, final_b, total_b), ("ok", len(payload), len(payload)))
        self.assertEqual(dest_p.read_bytes(), payload)

    def test_mirror_fallback_blocks_runtime_errors_with_part_or_disk_error(self) -> None:
        self.assertFalse(models_manager._is_mirror_fallback_eligible(RuntimeError("Insufficient disk space: 1 GB free"), 0))
        self.assertFalse(models_manager._is_mirror_fallback_eligible(RuntimeError("Disk write error while downloading"), 0))
        self.assertFalse(models_manager._is_mirror_fallback_eligible(RuntimeError("Download failed (curl exit 18)"), 4096))
        self.assertFalse(models_manager._is_mirror_fallback_eligible(RuntimeError("Server rejected resume range"), 4096))
        self.assertTrue(models_manager._is_mirror_fallback_eligible(RuntimeError("SHA256 mismatch"), 4096))
        self.assertTrue(models_manager._is_mirror_fallback_eligible(RuntimeError("Download failed (curl exit 18)"), 0))

    def test_load_catalog_data_corrupt_user_models_no_name_error(self) -> None:
        bad_user = self._tmp / "bad_user_models.json"
        bad_user.write_text("{corrupt json", encoding="utf-8")
        with mock.patch.object(models_manager, "USER_MODELS_PATH", bad_user):
            fams, items = models_manager.load_catalog_data()
        self.assertGreater(len(fams), 0)
        self.assertGreater(len(items), 0)

    def test_multifamily_slot_isolation_prevents_cross_contamination(self) -> None:
        import json as _json
        import struct as _struct

        header = _json.dumps({"__metadata__": {"t": "1"}}).encode("utf-8")
        st_bytes = _struct.pack("<Q", len(header)) + header + b"\x00\x00"

        # 1. import_local_model must never write FLUX.2/Z-Image clip/vae into comfy_clip/comfy_vae
        src_clip = self._tmp / "qwen_3_4b_fp8_mixed.safetensors"
        src_clip.write_bytes(st_bytes)
        src_vae = self._tmp / "flux2-vae.safetensors"
        src_vae.write_bytes(st_bytes)
        cur_cfg = dict(config.get_app_config())
        cur_cfg["comfy_clip"] = ""
        cur_cfg["comfy_vae"] = ""
        config.APP_CONFIG_PATH.write_text(_json.dumps(cur_cfg), encoding="utf-8")
        config.reload_config()

        r_clip = models_manager.import_local_model("clip", str(src_clip), mode="copy", activate=True)
        r_vae = models_manager.import_local_model("vae", str(src_vae), mode="copy", activate=True)
        self.assertFalse(r_clip["activated"])
        self.assertFalse(r_vae["activated"])
        raw_cfg = _json.loads(config.APP_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw_cfg["comfy_clip"], "")
        self.assertEqual(raw_cfg["comfy_vae"], "")

        # 2. Explicit activate=False must NOT overwrite an empty slot
        src_q_clip = self._tmp / "qwen3vl_8b_w4a8.safetensors"
        src_q_clip.write_bytes(st_bytes)
        r_opt_out = models_manager.import_local_model("clip", str(src_q_clip), mode="copy", activate=False)
        self.assertFalse(r_opt_out["activated"])
        raw_cfg = _json.loads(config.APP_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw_cfg["comfy_clip"], "")

        # 3. _finish_success must respect activate=False and reject other-family clip/vae
        mgr = models_manager.ModelDownloadManager()
        mgr._items["dl_f2"] = {"id": "dl_f2", "catalog_id": "flux2_vae", "slot": "vae", "status": "downloading"}
        mgr._finish_success("dl_f2", "vae", "flux2-vae.safetensors", True, 100)
        raw_cfg = _json.loads(config.APP_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw_cfg["comfy_vae"], "")

        mgr._items["dl_q"] = {"id": "dl_q", "catalog_id": "qwen21_vae_bf16", "slot": "vae", "status": "downloading"}
        mgr._finish_success("dl_q", "vae", "qwen_image_2.1_vae_bf16.safetensors", False, 100)
        raw_cfg = _json.loads(config.APP_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw_cfg["comfy_vae"], "")

        # 4. hydrate_partials_from_disk sets activate=False for optional family components
        vae_dir = self._comfy_dir / "models" / "vae"
        vae_dir.mkdir(parents=True, exist_ok=True)
        (vae_dir / "ae.safetensors.part").write_bytes(b"1234")
        added = mgr.hydrate_partials_from_disk()
        self.assertGreaterEqual(added, 1)
        hyd = next(r for r in mgr._items.values() if r.get("filename") == "ae.safetensors")
        self.assertFalse(hyd["activate"])

        # 5. delete_local_model on active qwen clip does not reassign to qwen_3_4b_fp8_mixed.safetensors
        config.save_app_config({"comfy_clip": "qwen3vl_8b_w4a8.safetensors"})
        del_res = models_manager.delete_local_model("clip", "qwen3vl_8b_w4a8.safetensors")
        self.assertIsNone(del_res["reassigned_to"])
        self.assertEqual(config.comfy_clip(), "qwen3vl_8b_w4a8.safetensors")

        # 6. resolve_family_components ignores contaminated config clip/vae for qwen21
        config.save_app_config({"comfy_clip": "qwen_3_4b_fp8_mixed.safetensors", "comfy_vae": "flux2-vae.safetensors"})
        comp_q = models_manager.resolve_family_components("qwen-image-2.1-UC-int8_convrot.safetensors")
        self.assertFalse(comp_q["ready"])
        self.assertEqual(comp_q["clip"], "")
        self.assertEqual(comp_q["vae"], "")

    def test_security_unc_import_pth_magic_cgnat_and_dns_fail_closed(self) -> None:
        # 1. UNC paths rejected before filesystem access
        for unc in (r"\\server\share\model.safetensors", "//server/share/model.safetensors"):
            with self.assertRaises(ValueError, msg=unc):
                models_manager.import_local_model("unet", unc, mode="copy")

        # 2. .pth/.pt/.ckpt magic header validation
        pth_zip = self._tmp / "ok_zip.pth"
        pth_zip.write_bytes(b"PK\x03\x04" + b"\x00" * 16)
        models_manager.validate_model_file_format(str(pth_zip), "ok_zip.pth", strict=True)

        pth_pkl = self._tmp / "ok_pkl.pth"
        pth_pkl.write_bytes(b"\x80\x04" + b"\x00" * 16)
        models_manager.validate_model_file_format(str(pth_pkl), "ok_pkl.pth", strict=True)

        pth_mz = self._tmp / "fake_exe.pth"
        pth_mz.write_bytes(b"MZ\x90\x00" + b"\x00" * 16)
        with self.assertRaises(ValueError):
            models_manager.validate_model_file_format(str(pth_mz), "fake_exe.pth", strict=True)

        # 3. CGNAT/Tailscale 100.64.0.0/10 blocked
        self.assertTrue(models_manager._is_blocked_ip("100.64.0.1"))
        self.assertTrue(models_manager._is_blocked_ip("100.127.255.254"))

        # 4. DNS lookup failure fails closed (raises OSError)
        with mock.patch.object(models_manager.socket, "getaddrinfo", side_effect=OSError(11001, "getaddrinfo failed")):
            with self.assertRaises(OSError):
                models_manager._assert_resolved_host_public("nonexistent.example.invalid", 443)

    def test_p2_pause_cancel_toctou_sam_active_ops_and_qwen_clip_precedence(self) -> None:
        from fs.core import sam_wand

        mgr = models_manager.ModelDownloadManager()
        part_p = self._tmp / "cancelling.safetensors.part"
        part_p.write_bytes(b"123456")
        mgr._items["dl_c"] = {
            "id": "dl_c",
            "catalog_id": None,
            "slot": "unet",
            "label": "cancelling.safetensors",
            "filename": "cancelling.safetensors",
            "url": "https://huggingface.co/a/b/resolve/main/c.safetensors",
            "dest_path": str(self._tmp / "cancelling.safetensors"),
            "part_path": str(part_p),
            "expected_sha256": "a" * 64,
            "status": "cancelling",
            "downloaded_bytes": 6,
            "total_bytes": 100,
            "pct": 6.0,
            "speed_mbps": 0.0,
            "eta_s": None,
            "detail": "",
            "error": "",
            "activate": False,
            "updated_at": time.time(),
        }
        self.assertEqual(mgr._public_rec(mgr._items["dl_c"])["expected_sha256"], "a" * 64)
        mgr._mark_paused("dl_c", 6, 100)
        self.assertNotIn("dl_c", mgr._items)
        self.assertFalse(part_p.exists())

        # delete_sam2_variant blocks deletion while SAM 2.1 op is active
        prev_ops = sam_wand._active_ops
        sam_wand._active_ops = 1
        try:
            with self.assertRaises(models_manager.DownloadConflictError):
                models_manager.delete_sam2_variant("sam2.1-tiny")
        finally:
            sam_wand._active_ops = prev_ops

        # Explicit qwen3vl_8b_int8_convrot.safetensors takes precedence over w4a8
        te_dir = self._comfy_dir / "models" / "text_encoders"
        te_dir.mkdir(parents=True, exist_ok=True)
        (te_dir / "qwen3vl_8b_w4a8.safetensors").write_bytes(b"w4")
        (te_dir / "qwen3vl_8b_int8_convrot.safetensors").write_bytes(b"i8")
        config.save_app_config({"comfy_clip": "qwen3vl_8b_int8_convrot.safetensors"})
        comp = models_manager.resolve_family_components("qwen-image-2.1-UC-int8_convrot.safetensors")
        self.assertEqual(comp["clip"], "qwen3vl_8b_int8_convrot.safetensors")

    def test_model_catalog_items_have_valid_sha256_hashes(self) -> None:
        import json as _json
        import re as _re

        raw = _json.loads(models_manager.CATALOG_PATH.read_text(encoding="utf-8"))
        items = raw.get("items") or []
        self.assertGreaterEqual(len(items), 15)
        for it in items:
            sha = str(it.get("sha256") or "")
            self.assertRegex(sha, r"^[0-9a-f]{64}$", msg=f"Invalid sha256 for {it.get('id')}")


