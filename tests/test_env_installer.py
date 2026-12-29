# -*- coding: utf-8 -*-
"""Unit & API tests for fs.core.env_installer and /api/env/* routes."""
from __future__ import annotations

import io
import shutil
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from fs.api import app as app_mod
from fs.core import config, env_installer, models_manager

HEADERS = {
    "Host": "127.0.0.1:7870",
    "Origin": "http://127.0.0.1:7870",
}


class TestEnvInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="fs_env_test_"))
        self._cfg_file = self._tmp / "app_config.json"
        self._patches = [
            mock.patch.object(config, "APP_CONFIG_PATH", self._cfg_file),
        ]
        for p in self._patches:
            p.start()
        config.reload_config()
        self.client = TestClient(app_mod.app)

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_inspect_comfy_does_not_install_or_change_config(self) -> None:
        path = self._tmp / "custom"
        before = config.comfy_dir()
        inspect = lambda: self.client.post("/api/env/inspect/comfy", headers=HEADERS, json={"target_dir": str(path)})
        data = inspect().json()
        self.assertFalse(data["installed"])
        self.assertGreater(data["free_gb"], 0)
        self.assertFalse(path.exists())
        (path / "comfy_extras").mkdir(parents=True)
        (path / "main.py").write_text("# test", encoding="utf-8")
        self.assertFalse(inspect().json()["has_nodes"])
        (path / "comfy_extras" / "nodes_qwen.py").write_text("TextEncodeQwenImage21 QwenImage21Cache", encoding="utf-8")
        info = inspect().json()
        self.assertTrue(info["has_nodes"])
        self.assertFalse(info["python_ok"])
        venv_py = path / ".venv" / "Scripts" / "python.exe"
        venv_py.parent.mkdir(parents=True, exist_ok=True)
        venv_py.write_bytes(b"")
        self.assertTrue(inspect().json()["python_ok"])
        self.assertEqual(config.comfy_dir(), before)

    def test_comfy_download_target_normalizes_paths(self) -> None:
        inst = env_installer.EnvInstaller()
        target = (self._tmp / "ComfyTarget").resolve()
        target.mkdir(parents=True, exist_ok=True)
        other = (self._tmp / "OtherDir").resolve()
        other.mkdir(parents=True, exist_ok=True)
        non_norm = f"{str(target).lower()}\\."
        with mock.patch.object(config, "comfy_dir", return_value=str(target)):
            inst._jobs["comfy"] = {"status": "running", "target_dir": non_norm}
            self.assertTrue(inst.comfy_download_target())
            inst._jobs["comfy"] = {"status": "error", "target_dir": non_norm}
            self.assertTrue(inst.comfy_download_target())
            inst._jobs["comfy"] = {"status": "done", "target_dir": non_norm}
            self.assertFalse(inst.comfy_download_target())
            inst._jobs["comfy"] = {"status": "running", "target_dir": str(other)}
            self.assertFalse(inst.comfy_download_target())

    def test_llm_download_allowed_while_enhancer_waiting_for_comfy(self) -> None:
        inst = env_installer.get_installer()
        fake_dl = mock.MagicMock()
        fake_dl.enqueue.return_value = {"id": "dl1", "status": "queued"}
        fake_dl.enqueue_pack.return_value = {"ok": True, "downloads": [], "skipped": []}
        with mock.patch.dict(inst._jobs, {"llm": {"status": "running", "target_dir": str(self._tmp)}}, clear=False), \
             mock.patch.object(models_manager, "get_downloader", return_value=fake_dl):
            r1 = self.client.post(
                "/api/models/download",
                headers=HEADERS,
                json={"catalog_id": "huihui_qwen3vl_4b_ablit_q4", "activate": True},
            )
            r2 = self.client.post(
                "/api/models/download-pack",
                headers=HEADERS,
                json={"pack": "llm"},
            )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertFalse(fake_dl.enqueue.call_args.kwargs["require_engine"])
        self.assertFalse(fake_dl.enqueue_pack.call_args.kwargs["require_engine"])

    def test_cancel_enhancer_waiting_for_base_does_not_reserve_transfer_slot(self) -> None:
        inst = env_installer.EnvInstaller()
        inst._jobs["llm"] = {"status": "running"}
        cancel = threading.Event()
        cancel.set()
        with mock.patch.object(env_installer, "is_group_busy", return_value=True), \
             mock.patch.object(env_installer, "_COORD") as coord, \
             mock.patch.object(env_installer, "get_downloader") as downloader:
            inst._run_llm_install(self._tmp, "cpu", cancel, 0, with_models=True)
        coord.mark_env_job_queued.assert_not_called()
        coord.acquire_env_execution_slot.assert_not_called()
        downloader.assert_not_called()
        self.assertEqual(inst._jobs["llm"]["status"], "cancelled")

    def test_parse_nvidia_smi_output(self) -> None:
        rtx3050 = env_installer.parse_nvidia_smi_output("NVIDIA GeForce RTX 3050 Ti Laptop GPU, 4096, 560.94\n")
        self.assertTrue(rtx3050["found"])
        self.assertEqual(rtx3050["vram_mb"], 4096)
        self.assertEqual(rtx3050["driver_major"], 560)
        self.assertEqual(rtx3050["recommended_torch_cuda"], "cu124")
        self.assertEqual(rtx3050["recommended_llama_backend"], "cpu")
        self.assertEqual(rtx3050["recommended_vram_profile"], "4gb")

        rtx3060_6g = env_installer.parse_nvidia_smi_output("NVIDIA GeForce RTX 3060 Laptop GPU, 6144, 560.94\n")
        self.assertEqual(rtx3060_6g["recommended_llama_backend"], "cuda-12.4")
        self.assertEqual(rtx3060_6g["recommended_vram_profile"], "4gb")

        rtx4070 = env_installer.parse_nvidia_smi_output("NVIDIA GeForce RTX 4070, 12288, 572.16\n")
        self.assertEqual(rtx4070["recommended_torch_cuda"], "cu128")
        self.assertEqual(rtx4070["recommended_llama_backend"], "cuda-12.4")
        self.assertEqual(rtx4070["recommended_vram_profile"], "12gb")

        rtx4080 = env_installer.parse_nvidia_smi_output("NVIDIA GeForce RTX 4080, 16384, 580.10\n")
        self.assertEqual(rtx4080["recommended_torch_cuda"], "cu130")
        self.assertEqual(rtx4080["recommended_vram_profile"], "16gb+")

        rtx5060 = env_installer.parse_nvidia_smi_output("NVIDIA GeForce RTX 5060, 8151, 621.40\n")
        self.assertEqual(rtx5060["recommended_torch_cuda"], "cu130")
        self.assertEqual(rtx5060["recommended_llama_backend"], "cuda-12.4")
        self.assertEqual(rtx5060["recommended_vram_profile"], "8gb")

        old_drv = env_installer.parse_nvidia_smi_output("NVIDIA GeForce GTX 1070, 8192, 535.98\n")
        self.assertEqual(old_drv["recommended_torch_cuda"], "cu124")
        self.assertEqual(old_drv["recommended_llama_backend"], "cpu")
        self.assertEqual(old_drv["recommended_vram_profile"], "8gb")

        none_gpu = env_installer.parse_nvidia_smi_output("")
        self.assertFalse(none_gpu["found"])
        self.assertEqual(none_gpu["recommended_torch_cuda"], "cpu")
        self.assertEqual(none_gpu["recommended_llama_backend"], "cpu")
        self.assertEqual(none_gpu["recommended_vram_profile"], "8gb")

    def test_apply_recommended_vram_profile(self) -> None:
        config._atomic_write_json(self._cfg_file, {"vram_profile": "8gb", "auto_start_llm": True})
        with mock.patch.object(
            env_installer.EnvInstaller,
            "detect_gpu",
            return_value={"found": True, "vram_mb": 16384, "recommended_vram_profile": "16gb+"},
        ):
            chosen = env_installer.apply_recommended_vram_profile(self._cfg_file)
        self.assertEqual(chosen, "16gb+")
        saved = config._read_json(self._cfg_file)
        self.assertEqual(saved.get("vram_profile"), "16gb+")
        self.assertTrue(saved.get("auto_start_llm"))

        # Low-VRAM GPU (<6.5 GB, e.g. 4 GB laptop RTX 3050 Ti) selects 4gb and disables auto_start_llm on fresh init
        config._atomic_write_json(self._cfg_file, {"vram_profile": "8gb", "auto_start_llm": True})
        with mock.patch.object(
            env_installer.EnvInstaller,
            "detect_gpu",
            return_value={"found": True, "vram_mb": 4096, "recommended_vram_profile": "4gb"},
        ):
            chosen_low = env_installer.apply_recommended_vram_profile(self._cfg_file)
        self.assertEqual(chosen_low, "4gb")
        saved_low = config._read_json(self._cfg_file)
        self.assertEqual(saved_low.get("vram_profile"), "4gb")
        self.assertFalse(saved_low.get("auto_start_llm"))

    def test_check_free_space_rejects_low_disk(self) -> None:
        low_usage = shutil._ntuple_diskusage(100 * 1024 ** 3, 98 * 1024 ** 3, 2 * 1024 ** 3)
        with mock.patch("shutil.disk_usage", return_value=low_usage):
            with self.assertRaises(ValueError):
                env_installer._check_free_space(self._tmp / "ComfyUI", env_installer._MIN_COMFY_FREE_BYTES)

    def test_select_llama_release_assets(self) -> None:
        assets = [
            {
                "name": "llama-b5000-bin-win-cuda-12.4-x64.zip",
                "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b5000/llama-b5000-bin-win-cuda-12.4-x64.zip",
            },
            {
                "name": "cudart-llama-bin-win-cuda-12.4-x64.zip",
                "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b5000/cudart-llama-bin-win-cuda-12.4-x64.zip",
            },
            {
                "name": "llama-b5000-bin-win-cpu-x64.zip",
                "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b5000/llama-b5000-bin-win-cpu-x64.zip",
            },
        ]

        cuda_sel = env_installer.select_llama_release_assets(assets, "cuda-12.4")
        self.assertEqual(
            [a["name"] for a in cuda_sel],
            ["llama-b5000-bin-win-cuda-12.4-x64.zip", "cudart-llama-bin-win-cuda-12.4-x64.zip"],
        )

        cpu_sel = env_installer.select_llama_release_assets(assets, "cpu")
        self.assertEqual([a["name"] for a in cpu_sel], ["llama-b5000-bin-win-cpu-x64.zip"])

        releases = [
            {"tag_name": "v1.1.0", "prerelease": False, "assets": []},
            {"tag_name": "b5000", "prerelease": True, "assets": assets},
        ]
        tag, picked = env_installer.select_llama_release_from_list(releases, "cuda-12.4")
        self.assertEqual(tag, "b5000")
        self.assertEqual(len(picked), 2)

    def test_filter_requirements_without_torch(self) -> None:
        raw = "\n".join([
            "comfyui-frontend-package==1.57.6",
            "torch",
            "torchsde",
            "torchvision>=0.19.0",
            "torchaudio==2.5.0",
            "safetensors>=0.4.2",
            "comfy-kitchen==0.2.40",
        ])
        filtered = env_installer.filter_requirements_without_torch(raw)
        lines = filtered.splitlines()
        self.assertIn("comfyui-frontend-package==1.57.6", lines)
        self.assertIn("torchsde", lines)
        self.assertIn("safetensors>=0.4.2", lines)
        self.assertIn("comfy-kitchen==0.2.40", lines)
        self.assertNotIn("torch", lines)
        self.assertNotIn("torchvision>=0.19.0", lines)
        self.assertNotIn("torchaudio==2.5.0", lines)

    def test_safe_extract_zip_strip_and_rejects_traversal(self) -> None:
        good_zip = self._tmp / "good.zip"
        with zipfile.ZipFile(good_zip, "w") as zf:
            zf.writestr("ComfyUI-0.43/main.py", "print('ok')\n")
            zf.writestr("ComfyUI-0.43/comfy_extras/nodes_qwen.py", "TextEncodeQwenImage21\n")

        out_dir = self._tmp / "ComfyUI"
        env_installer.safe_extract_zip(good_zip, out_dir, strip_top_dir=True)
        self.assertTrue((out_dir / "main.py").is_file())
        self.assertTrue((out_dir / "comfy_extras" / "nodes_qwen.py").is_file())

        bad_zip = self._tmp / "bad.zip"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../evil.txt", "nope")
        bad_zip.write_bytes(buf.getvalue())

        with self.assertRaises(ValueError):
            env_installer.safe_extract_zip(bad_zip, out_dir, strip_top_dir=False)

    def test_env_status_and_csrf_protection(self) -> None:
        resp = self.client.get("/api/env/status", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        for key in ("gpu", "uv", "comfy", "llm", "jobs"):
            self.assertIn(key, data)

        csrf = self.client.post("/api/env/install/comfy", headers={"Host": "127.0.0.1:7870"}, json={})
        self.assertEqual(csrf.status_code, 403)
        self.assertEqual(csrf.json().get("error"), "invalid_origin")

    def test_is_python_home_valid(self) -> None:
        self.assertFalse(env_installer.is_python_home_valid(""))
        self.assertFalse(env_installer.is_python_home_valid(self._tmp / "missing" / "python.exe"))

        standalone_dir = self._tmp / "standalone"
        standalone_dir.mkdir()
        standalone_py = standalone_dir / "python.exe"
        standalone_py.write_bytes(b"")
        self.assertTrue(env_installer.is_python_home_valid(standalone_py))

        base_home = self._tmp / "base_py"
        base_home.mkdir()
        (base_home / "python.exe").write_bytes(b"")

        good_venv = self._tmp / "good_venv"
        (good_venv / "Scripts").mkdir(parents=True)
        good_py = good_venv / "Scripts" / "python.exe"
        good_py.write_bytes(b"")
        (good_venv / "pyvenv.cfg").write_text(f"home = {base_home}\n", encoding="utf-8")
        self.assertTrue(env_installer.is_python_home_valid(good_py))

        bad_venv = self._tmp / "bad_venv"
        (bad_venv / "Scripts").mkdir(parents=True)
        bad_py = bad_venv / "Scripts" / "python.exe"
        bad_py.write_bytes(b"")
        (bad_venv / "pyvenv.cfg").write_text(
            f"home = {self._tmp / 'deleted_tools_python'}\n", encoding="utf-8"
        )
        self.assertFalse(env_installer.is_python_home_valid(bad_py))

    def test_comfy_install_uses_self_contained_python_and_repairs_broken_venv(self) -> None:
        dest = self._tmp / "ComfyUI"
        (dest / ".venv" / "Scripts").mkdir(parents=True)
        (dest / ".venv" / "Scripts" / "python.exe").write_bytes(b"")
        (dest / ".venv" / "pyvenv.cfg").write_text(
            f"home = {self._tmp / 'deleted_tools_python'}\n", encoding="utf-8"
        )

        mock_zip_bytes = io.BytesIO()
        with zipfile.ZipFile(mock_zip_bytes, "w") as zf:
            zf.writestr("ComfyUI-0.43/main.py", "print('ok')\n")
            zf.writestr("ComfyUI-0.43/requirements.txt", "safetensors>=0.4.2\n")
        zip_payload = mock_zip_bytes.getvalue()

        def fake_download(_url, dest_path, _on_progress, _cancel_ev):
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(zip_payload)

        uv_calls: list[tuple[list[str], dict[str, str]]] = []

        def fake_run_uv(_self_inst, _target, cmd, _cwd, env, _cancel_ev, _s, _e, job_gen=0):
            uv_calls.append((list(cmd), dict(env)))

        inst = env_installer.EnvInstaller()
        with (
            mock.patch.object(env_installer, "_http_get_json", return_value={"tag_name": "v0.43.0"}),
            mock.patch.object(env_installer, "_download_file_resumable", side_effect=fake_download),
            mock.patch.object(config, "save_app_config"),
            mock.patch.object(env_installer.EnvInstaller, "_run_uv_command", autospec=True, side_effect=fake_run_uv),
        ):
            inst._jobs["comfy"] = {"target": "comfy", "status": "running"}
            inst._run_comfy_install("uv.exe", dest, "cu130", threading.Event())

        self.assertEqual(inst._jobs["comfy"]["status"], "done")
        venv_calls = [c for c in uv_calls if len(c[0]) >= 2 and c[0][1] == "venv"]
        self.assertEqual(len(venv_calls), 1)
        cmd, env = venv_calls[0]
        self.assertIn("--python-preference", cmd)
        self.assertIn("only-managed", cmd)
        self.assertEqual(env.get("UV_PYTHON_INSTALL_DIR"), str(dest / ".python"))
        self.assertEqual(env.get("UV_PYTHON_PREFERENCE"), "only-managed")
        self.assertEqual(env.get("UV_CONCURRENT_DOWNLOADS"), "4")
        self.assertEqual(env.get("UV_CONCURRENT_INSTALLS"), "2")

    def test_broken_venv_is_removed_before_uv_venv_runs(self) -> None:
        dest = self._tmp / "ComfyUI_rm"
        broken_marker = dest / ".venv" / "stale_marker.txt"
        (dest / ".venv" / "Scripts").mkdir(parents=True)
        (dest / ".venv" / "Scripts" / "python.exe").write_bytes(b"")
        (dest / ".venv" / "pyvenv.cfg").write_text(f"home = {self._tmp / 'missing_py'}\n", encoding="utf-8")
        broken_marker.write_text("stale", encoding="utf-8")

        mock_zip_bytes = io.BytesIO()
        with zipfile.ZipFile(mock_zip_bytes, "w") as zf:
            zf.writestr("ComfyUI-0.43/main.py", "print('ok')\n")
        zip_payload = mock_zip_bytes.getvalue()

        def fake_download(_url, dest_path, _on_progress, _cancel_ev):
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(zip_payload)

        marker_existed_at_uv_call: list[bool] = []

        def fake_run_uv(_self_inst, _target, cmd, _cwd, _env, _cancel_ev, _s, _e, job_gen=0):
            if len(cmd) >= 2 and cmd[1] == "venv":
                marker_existed_at_uv_call.append(broken_marker.exists())

        inst = env_installer.EnvInstaller()
        with (
            mock.patch.object(env_installer, "_http_get_json", return_value={"tag_name": "v0.43.0"}),
            mock.patch.object(env_installer, "_download_file_resumable", side_effect=fake_download),
            mock.patch.object(config, "save_app_config"),
            mock.patch.object(env_installer.EnvInstaller, "_run_uv_command", autospec=True, side_effect=fake_run_uv),
        ):
            inst._jobs["comfy"] = {"target": "comfy", "status": "running"}
            inst._run_comfy_install("uv.exe", dest, "cu130", threading.Event())

        self.assertEqual(marker_existed_at_uv_call, [False])

    def test_download_rejects_truncated_stream_and_zip_rejects_reserved_and_limits(self) -> None:
        # 1. _download_file_resumable refuses to promote truncated stream (downloaded < total)
        class _TruncResp:
            status = 200
            headers = {"Content-Length": "100"}

            def __init__(self) -> None:
                self._sent = False

            def read(self, _n: int) -> bytes:
                if not self._sent:
                    self._sent = True
                    return b"abc"
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        dest_zip = self._tmp / "trunc.zip"
        with (
            mock.patch.object(env_installer, "_validate_https_url", side_effect=lambda u: u),
            mock.patch.object(env_installer, "_find_system_curl", return_value=None),
            mock.patch.object(env_installer._OPENER, "open", return_value=_TruncResp()),
            mock.patch.object(env_installer, "_DOWNLOAD_RETRY_DELAYS", (0.0, 0.0)),
        ):
            with self.assertRaises(RuntimeError):
                env_installer._download_file_resumable(
                    "https://github.com/a/b.zip",
                    dest_zip,
                    lambda _d, _t: None,
                    threading.Event(),
                )
        self.assertFalse(dest_zip.exists())

        # 2. safe_extract_zip rejects Windows reserved device names, file count cap, and cancel_ev
        reserved_zip = self._tmp / "reserved.zip"
        with zipfile.ZipFile(reserved_zip, "w") as zf:
            zf.writestr("sub/CON.txt", "bad")
        with self.assertRaises(ValueError):
            env_installer.safe_extract_zip(reserved_zip, self._tmp / "out1")

        good_zip = self._tmp / "good.zip"
        with zipfile.ZipFile(good_zip, "w") as zf:
            zf.writestr("a.txt", "hello")
        cancel_ev = threading.Event()
        cancel_ev.set()
        with self.assertRaises(InterruptedError):
            env_installer.safe_extract_zip(good_zip, self._tmp / "out2", cancel_ev=cancel_ev)

        with mock.patch.object(env_installer, "_MAX_ZIP_FILES", 1):
            many_zip = self._tmp / "many.zip"
            with zipfile.ZipFile(many_zip, "w") as zf:
                zf.writestr("a.txt", "1")
                zf.writestr("b.txt", "2")
            with self.assertRaises(ValueError):
                env_installer.safe_extract_zip(many_zip, self._tmp / "out3")

    def test_select_llama_skips_draft_and_unsafe_names_and_relative_pyvenv_home(self) -> None:
        rels = [
            {
                "tag_name": "b9999",
                "draft": True,
                "assets": [
                    {"name": "llama-b9999-bin-win-cpu-x64.zip", "browser_download_url": "https://github.com/d.zip"}
                ],
            },
            {
                "tag_name": "b1000",
                "draft": False,
                "assets": [
                    {"name": "../evil-llama-bin-win-cpu-x64.zip", "browser_download_url": "https://github.com/bad.zip"},
                    {"name": "llama-b1000-bin-win-cpu-x64.zip", "browser_download_url": "https://github.com/ok.zip"},
                ],
            },
        ]
        tag, assets = env_installer.select_llama_release_from_list(rels, "cpu")
        self.assertEqual(tag, "b1000")
        self.assertEqual([a["name"] for a in assets], ["llama-b1000-bin-win-cpu-x64.zip"])

        # Relative home in pyvenv.cfg resolves relative to cfg.parent
        rel_root = self._tmp / "rel_py"
        (rel_root / "base").mkdir(parents=True)
        (rel_root / "base" / "python.exe").write_bytes(b"")
        (rel_root / "venv" / "Scripts").mkdir(parents=True)
        rel_py = rel_root / "venv" / "Scripts" / "python.exe"
        rel_py.write_bytes(b"")
        (rel_root / "venv" / "pyvenv.cfg").write_text("home = ..\\base\n", encoding="utf-8")
        self.assertTrue(env_installer.is_python_home_valid(rel_py))

    def test_cancel_install_keeps_running_while_thread_alive_and_blocks_overlap(self) -> None:
        inst = env_installer.EnvInstaller()
        gate = threading.Event()
        inst._jobs["llm"] = {"target": "llm", "status": "running", "phase": "Downloading", "pct": 10.0}
        inst._cancels["llm"] = threading.Event()
        t = threading.Thread(target=gate.wait, daemon=True)
        t.start()
        inst._threads["llm"] = t
        try:
            snap = inst.cancel_install("llm")
            self.assertIsNotNone(snap)
            self.assertEqual(snap["status"], "running")
            self.assertEqual(snap["phase"], "Cancelling…")
            with self.assertRaises(env_installer.InstallConflictError):
                inst.start_llm_install(target_dir=str(self._tmp / "llm_dir"), backend="cpu")
        finally:
            gate.set()
            t.join(timeout=2.0)

    def test_pinned_comfy_tag_default_and_latest_fallback(self) -> None:
        dest = self._tmp / "ComfyUI_pin"
        mock_zip_bytes = io.BytesIO()
        with zipfile.ZipFile(mock_zip_bytes, "w") as zf:
            zf.writestr("ComfyUI-0.47.0/main.py", "print('ok')\n")
        zip_payload = mock_zip_bytes.getvalue()
        urls: list[str] = []

        def fake_download(url, dest_path, _on_progress, _cancel_ev):
            urls.append(url)
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(zip_payload)

        def fake_run_uv(_self_inst, _target, _cmd, _cwd, _env, _cancel_ev, _s, _e, job_gen=0):
            return

        inst = env_installer.EnvInstaller()
        with (
            mock.patch.object(
                env_installer, "_http_get_json", side_effect=AssertionError("should not query GitHub for pinned default")
            ),
            mock.patch.object(env_installer, "_download_file_resumable", side_effect=fake_download),
            mock.patch.object(config, "save_app_config"),
            mock.patch.object(env_installer.EnvInstaller, "_run_uv_command", autospec=True, side_effect=fake_run_uv),
        ):
            inst._jobs["comfy"] = {"target": "comfy", "status": "running"}
            inst._run_comfy_install("uv.exe", dest, "cu128", threading.Event())

        expected_url = f"https://github.com/Comfy-Org/ComfyUI/archive/refs/tags/{env_installer.PINNED_COMFY_TAG}.zip"
        self.assertEqual(urls, [expected_url])

        urls.clear()
        with (
            mock.patch.object(env_installer, "_http_get_json", side_effect=RuntimeError("rate limited")),
            mock.patch.object(env_installer, "_download_file_resumable", side_effect=fake_download),
            mock.patch.object(config, "save_app_config"),
            mock.patch.object(env_installer.EnvInstaller, "_run_uv_command", autospec=True, side_effect=fake_run_uv),
        ):
            inst._jobs["comfy"] = {"target": "comfy", "status": "running"}
            inst._run_comfy_install("uv.exe", self._tmp / "ComfyUI_latest_fb", "cu128", threading.Event(), comfy_tag="latest")

        self.assertEqual(urls, [expected_url])

        with mock.patch.object(env_installer, "find_uv", return_value="uv.exe"):
            with self.assertRaises(ValueError):
                inst.start_comfy_install(target_dir=str(self._tmp / "ComfyUI_bad"), comfy_tag="../evil")

    def test_github_api_retries_dns_error_and_curl_download_resumes(self) -> None:
        import urllib.error

        # 1. _http_get_json_any recovers from transient getaddrinfo (11001) errors
        calls = {"n": 0}

        class _OkResp:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self) -> bytes:
                return b'{"tag_name": "v1.2.3"}'

        def fake_open(_req, timeout=20.0):
            calls["n"] += 1
            if calls["n"] < 3:
                raise urllib.error.URLError(OSError(11001, "getaddrinfo failed"))
            return _OkResp()

        with (
            mock.patch.object(env_installer, "_API_RETRY_DELAYS", (0.0, 0.0, 0.0)),
            mock.patch.object(env_installer._OPENER, "open", side_effect=fake_open),
        ):
            res = env_installer._http_get_json("https://api.github.com/repos/Comfy-Org/ComfyUI/releases/latest")
        self.assertEqual(res.get("tag_name"), "v1.2.3")
        self.assertEqual(calls["n"], 3)

        # 2. _download_file_resumable uses curl.exe on Windows HTTPS and promotes partial cleanly
        dest_curl = self._tmp / "env_curl" / "llama.zip"
        part_curl = dest_curl.with_suffix(".zip.part")
        part_curl.parent.mkdir(parents=True, exist_ok=True)
        part_curl.write_bytes(b"head-")
        cmds: list[list[str]] = []

        class _FakeProc:
            def __init__(self, rc: int, fn=None) -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(b"")
                self._fn = fn
                self._done = False

            def poll(self):
                if not self._done:
                    self._done = True
                    if self._fn:
                        self._fn()
                return self.returncode

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def wait(self, timeout=None) -> int:
                return self.returncode

        def fake_popen(cmd, **_kw):
            cmds.append(list(cmd))
            return _FakeProc(0, fn=lambda: part_curl.write_bytes(b"head-tail"))

        with (
            mock.patch("fs.core.env_installer.sys.platform", "win32"),
            mock.patch.object(env_installer, "_find_system_curl", return_value="curl.exe"),
            mock.patch.object(env_installer, "_is_wifi_default_route", return_value=False),
            mock.patch("subprocess.Popen", side_effect=fake_popen),
        ):
            env_installer._download_file_resumable(
                "https://github.com/ggml-org/llama.cpp/releases/download/b1/llama.zip",
                dest_curl,
                lambda _d, _t: None,
                threading.Event(),
            )
        self.assertTrue(dest_curl.is_file())
        self.assertEqual(dest_curl.read_bytes(), b"head-tail")
        self.assertFalse(part_curl.exists())
        self.assertEqual(len(cmds), 1)
        self.assertIn("--proto", cmds[0])
        self.assertIn("--continue-at", cmds[0])

    def test_coordinator_serializes_engine_install_and_model_download(self) -> None:
        from fs.core import models_manager
        import http.server
        import socketserver
        import time

        class _OkHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args) -> None:
                return

            def do_GET(self) -> None:
                body = b"coord-model-data"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        srv = _Srv(("127.0.0.1", 0), _OkHandler)
        port = srv.server_address[1]
        st = threading.Thread(target=srv.serve_forever, daemon=True)
        st.start()

        llm_dir = self._tmp / "coord_llm"
        (llm_dir / "models").mkdir(parents=True, exist_ok=True)
        config.save_app_config({"llm_dir": str(llm_dir)})

        mgr = models_manager.ModelDownloadManager(allow_localhost_for_tests=True)
        coord = models_manager._COORD
        cancel_ev = threading.Event()
        try:
            with mock.patch.object(models_manager, "_DOWNLOADER", mgr):
                coord.mark_env_job_queued("llm")
                coord.acquire_env_execution_slot("llm", cancel_ev)
                dl = mgr.enqueue(
                    custom_url=f"http://127.0.0.1:{port}/coord.gguf",
                    slot="llm_model",
                    activate=False,
                )
                time.sleep(0.35)
                cur = next(d for d in mgr.list_downloads() if d["id"] == dl["id"])
                self.assertEqual(cur["status"], "queued")
                self.assertIn("Waiting for engine", cur.get("detail", ""))

                coord.release_env_execution_slot("llm")
                coord.mark_env_job_finished("llm")

                deadline = time.monotonic() + 5.0
                final_dl = None
                while time.monotonic() < deadline:
                    cur = next(d for d in mgr.list_downloads() if d["id"] == dl["id"])
                    if cur["status"] in ("done", "error"):
                        final_dl = cur
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(final_dl)
                self.assertEqual(final_dl["status"], "done")
        finally:
            coord.release_env_execution_slot("llm")
            coord.mark_env_job_finished("llm")
            mgr.stop(timeout=2.0)
            srv.shutdown()
            srv.server_close()

    def test_detect_gpu_uses_cache_during_active_transfer(self) -> None:
        import time

        inst = env_installer.EnvInstaller()
        cached = {"gpu_name": "Cached GPU", "vram_total_mb": 4096, "driver_version": "560.0", "recommended_llama_backend": "cuda-12.4"}
        inst._gpu_cache = (time.monotonic() - 60.0, dict(cached))
        with (
            mock.patch("fs.core.models_manager.is_any_transfer_active", return_value=True),
            mock.patch("subprocess.check_output", side_effect=AssertionError("nvidia-smi should not be called")),
        ):
            res = inst.detect_gpu(force=False)
        self.assertEqual(res["gpu_name"], "Cached GPU")

    def test_start_comfy_install_blocks_when_online_even_for_new_dir_and_rejects_empty_download(self) -> None:
        inst = env_installer.EnvInstaller()
        new_dir = self._tmp / "FreshComfyDir"

        class _OkResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        with (
            mock.patch.object(env_installer, "find_uv", return_value="uv.exe"),
            mock.patch.object(env_installer.urllib.request, "urlopen", return_value=_OkResp()),
        ):
            with self.assertRaises(env_installer.InstallConflictError):
                inst.start_comfy_install(target_dir=str(new_dir), cuda_tag="cu128")

        # Live process check when port is not listening yet
        with (
            mock.patch.object(env_installer, "find_uv", return_value="uv.exe"),
            mock.patch.object(env_installer.urllib.request, "urlopen", side_effect=OSError("refused")),
            mock.patch.object(env_installer, "_has_running_process_in_dir", return_value=True),
        ):
            with self.assertRaises(env_installer.InstallConflictError):
                inst.start_comfy_install(target_dir=str(new_dir), cuda_tag="cu128")

        # 0-byte 200 OK response without Content-Length must fail instead of creating dest_path
        class _EmptyResp:
            status = 200
            headers = {}

            def read(self, _n: int) -> bytes:
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        dest = self._tmp / "empty.zip"
        with (
            mock.patch.object(env_installer, "_validate_https_url", side_effect=lambda u: u),
            mock.patch.object(env_installer, "_find_system_curl", return_value=None),
            mock.patch.object(env_installer._OPENER, "open", return_value=_EmptyResp()),
            mock.patch.object(env_installer, "_DOWNLOAD_RETRY_DELAYS", (0.0,)),
        ):
            with self.assertRaises(RuntimeError):
                env_installer._download_file_resumable(
                    "https://github.com/a/b.zip",
                    dest,
                    lambda _d, _t: None,
                    threading.Event(),
                )
        self.assertFalse(dest.exists())

    def test_download_file_resumable_curl_redirects_and_refresh(self) -> None:
        dest = self._tmp / "pkg.zip"
        part = dest.with_suffix(".zip.part")
        base_url = "https://github.com/org/repo/archive/refs/tags/v1.0.0.zip"
        redir_url = "https://codeload.github.com/org/repo/zip/refs/tags/v1.0.0"
        refreshed_url = "https://release-assets.githubusercontent.com/fresh.zip"
        calls: list[str] = []

        class _FakeCurlProc:
            def __init__(self, rc: int, hdr_path: str, hdr_txt: str = "", body: bytes = b"", stderr_txt: str = "") -> None:
                self.returncode = rc
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(stderr_txt.encode("utf-8"))
                self._hdr_path = hdr_path
                self._hdr_txt = hdr_txt
                self._body = body
                self._polled = False

            def poll(self):
                if not self._polled:
                    self._polled = True
                    if self._hdr_txt and self._hdr_path:
                        Path(self._hdr_path).write_bytes(self._hdr_txt.encode("utf-8"))
                    if self._body:
                        with open(part, "ab") as f:
                            f.write(self._body)
                    return self.returncode
                return self.returncode

        def _fake_popen_redirect(cmd, **_kw):
            hdr_p = cmd[cmd.index("--dump-header") + 1]
            url = cmd[-1]
            calls.append(url)
            if len(calls) == 1:
                return _FakeCurlProc(
                    0,
                    hdr_p,
                    hdr_txt=f"HTTP/1.1 302 Found\r\nLocation: {redir_url}\r\n\r\n",
                    body=b"<html>redirect</html>",
                )
            return _FakeCurlProc(
                0,
                hdr_p,
                hdr_txt="HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\n",
                body=b"PK1234",
            )

        with mock.patch.object(env_installer, "_resolve_allowed_download_url", return_value=base_url), mock.patch.object(
            env_installer.subprocess, "Popen", side_effect=_fake_popen_redirect
        ):
            ok = env_installer._download_file_resumable_curl(
                "curl.exe", base_url, dest, lambda _d, _t: None, threading.Event()
            )
        self.assertTrue(ok)
        self.assertEqual(dest.read_bytes(), b"PK1234")
        self.assertEqual(calls, [base_url, redir_url])

        # Disallowed redirect host must raise ValueError
        dest_bad = self._tmp / "bad.zip"
        part = dest_bad.with_suffix(".zip.part")

        def _fake_popen_bad_redir(cmd, **_kw):
            hdr_p = cmd[cmd.index("--dump-header") + 1]
            return _FakeCurlProc(
                0,
                hdr_p,
                hdr_txt="HTTP/1.1 302 Found\r\nLocation: https://evil.example/x.zip\r\n\r\n",
                body=b"nope",
            )

        with mock.patch.object(env_installer, "_resolve_allowed_download_url", return_value=base_url), mock.patch.object(
            env_installer.subprocess, "Popen", side_effect=_fake_popen_bad_redir
        ):
            with self.assertRaises(ValueError):
                env_installer._download_file_resumable_curl(
                    "curl.exe", base_url, dest_bad, lambda _d, _t: None, threading.Event()
                )

        # Presigned 403 refreshes target_url and succeeds
        dest_ref = self._tmp / "refresh.zip"
        part = dest_ref.with_suffix(".zip.part")
        ref_calls: list[str] = []

        def _fake_popen_refresh(cmd, **_kw):
            hdr_p = cmd[cmd.index("--dump-header") + 1]
            url = cmd[-1]
            ref_calls.append(url)
            if len(ref_calls) == 1:
                return _FakeCurlProc(
                    22,
                    hdr_p,
                    stderr_txt="curl: (22) The requested URL returned error: 403",
                )
            return _FakeCurlProc(
                0,
                hdr_p,
                hdr_txt="HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n",
                body=b"GOOD",
            )

        with mock.patch.object(
            env_installer, "_resolve_allowed_download_url", side_effect=[redir_url, refreshed_url]
        ), mock.patch.object(env_installer.subprocess, "Popen", side_effect=_fake_popen_refresh):
            ok = env_installer._download_file_resumable_curl(
                "curl.exe", base_url, dest_ref, lambda _d, _t: None, threading.Event()
            )
        self.assertTrue(ok)
        self.assertEqual(dest_ref.read_bytes(), b"GOOD")
        self.assertEqual(ref_calls, [redir_url, refreshed_url])

    def test_p2_blackwell_regex_cuda_release_fallback_and_urllib_404_fast_fail(self) -> None:
        import urllib.error

        # Workstation RTX 5000 Ada must NOT be classified as Blackwell cu130
        ada = env_installer.parse_nvidia_smi_output("NVIDIA RTX 5000 Ada Generation, 32760, 572.16")
        self.assertNotEqual(ada["recommended_torch_cuda"], "cu130")
        b5060 = env_installer.parse_nvidia_smi_output("NVIDIA GeForce RTX 5060, 8151, 572.16")
        self.assertEqual(b5060["recommended_torch_cuda"], "cu130")

        # Prefer earlier release with CUDA over newer CPU-only release
        releases = [
            {
                "tag_name": "b9001",
                "draft": False,
                "assets": [{"name": "llama-b9001-bin-win-cpu-x64.zip", "browser_download_url": "https://github.com/a/cpu.zip"}],
            },
            {
                "tag_name": "b9000",
                "draft": False,
                "assets": [
                    {"name": "llama-b9000-bin-win-cuda-12.4-x64.zip", "browser_download_url": "https://github.com/a/cuda.zip"},
                    {"name": "cudart-llama-bin-win-cuda-12.4-x64.zip", "browser_download_url": "https://github.com/a/cudart.zip"},
                ],
            },
        ]
        tag, assets = env_installer.select_llama_release_from_list(releases, "cuda-12.4")
        self.assertEqual(tag, "b9000")
        self.assertEqual(len(assets), 2)

        # Permanent HTTP 404 fails immediately without sleeping through retry delays
        err_404 = urllib.error.HTTPError("https://github.com/a/missing.zip", 404, "Not Found", {}, None)
        with (
            mock.patch.object(env_installer._OPENER, "open", side_effect=err_404) as m_open,
            mock.patch.object(env_installer, "_DOWNLOAD_RETRY_DELAYS", (5.0, 10.0)),
        ):
            with self.assertRaises(RuntimeError) as cm:
                env_installer._download_file_resumable_urllib(
                    "https://github.com/a/missing.zip",
                    self._tmp / "missing.zip",
                    lambda _d, _t: None,
                    threading.Event(),
                )
            self.assertIn("404", str(cm.exception))
            self.assertEqual(m_open.call_count, 1)

    def test_run_comfy_install_rolls_back_dir_on_failure(self) -> None:
        inst = env_installer.EnvInstaller()
        old_dir = self._tmp / "old_comfy"
        old_dir.mkdir(parents=True, exist_ok=True)
        new_dir = self._tmp / "new_comfy"
        config.save_app_config({"comfy_dir": str(old_dir), "comfy_python": ""})
        config.save_app_config({"comfy_dir": str(new_dir), "comfy_python": ""})

        with mock.patch.object(env_installer, "_download_file_resumable", side_effect=RuntimeError("boom")):
            inst._run_comfy_install(
                "uv.exe",
                new_dir,
                "cu128",
                threading.Event(),
                job_gen=0,
                prev_comfy_dir=str(old_dir),
                prev_comfy_python="",
            )
        self.assertEqual(Path(config.comfy_dir()), old_dir)
