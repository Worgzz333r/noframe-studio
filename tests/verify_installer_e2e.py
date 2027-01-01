# -*- coding: utf-8 -*-
"""End-to-end silent installer smoke test (clean install, live server, upgrade, uninstall).

Intended for clean Windows CI runners (windows-latest) or isolated VMs/Sandboxes.
Passes /TASKS= so Desktop shortcuts are not created.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _find_default_installer() -> Path | None:
    dist_dir = ROOT_DIR / "dist"
    if not dist_dir.is_dir():
        return None
    matches = sorted(dist_dir.glob("NoFrameStudio-Setup-*.exe"))
    return matches[0] if matches else None


def _http_get(url: str, *, timeout: float = 10.0) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), headers, resp.read()
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return int(exc.code), headers, exc.read()


def _http_post_json(
    url: str,
    payload: dict,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, bytes]:
    body = json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()


def _log(msg: str) -> None:
    print(f"[installer-e2e] {msg}", flush=True)


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _run_installer(installer: Path, install_dir: Path, log_file: Path, env: dict[str, str]) -> None:
    cmd = [
        str(installer),
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/SP-",
        "/TASKS=",
        f"/DIR={install_dir}",
        f"/LOG={log_file}",
    ]
    _log(f"Running installer: {installer.name} -> {install_dir}")
    res = subprocess.run(cmd, env=env, timeout=600, check=False)
    if res.returncode != 0:
        setup_log = install_dir / "logs" / "setup_log.txt"
        tail = ""
        if setup_log.is_file():
            tail = "\n--- setup_log.txt (tail) ---\n" + setup_log.read_text(encoding="utf-8", errors="replace")[-3000:]
        inno_tail = ""
        if log_file.is_file():
            inno_tail = "\n--- inno.log (tail) ---\n" + log_file.read_text(encoding="utf-8", errors="replace")[-3000:]
        raise RuntimeError(f"Installer exited with code {res.returncode}{tail}{inno_tail}")


def _phase_clean_install(installer: Path, install_dir: Path, tmp_root: Path, base_env: dict[str, str]) -> None:
    _log("Phase 1: Clean silent install (Unicode + spaces path)")
    inno_log = tmp_root / "inno_clean.log"
    _run_installer(installer, install_dir, inno_log, base_env)

    expected = [
        install_dir / "logs" / "setup_log.txt",
        install_dir / ".venv" / "Scripts" / "python.exe",
        install_dir / ".venv" / ".setup_ok",
        install_dir / ".venv" / ".req_hash",
        install_dir / "app_config.json",
        install_dir / "NoFrameStudio.exe",
        install_dir / "unins000.exe",
        install_dir / "app_comfy.py",
    ]
    for p in expected:
        _assert(p.is_file(), f"Missing expected installed file: {p}")

    # Verify dev-only files were excluded from the release installer
    dev_routes = install_dir / "fs" / "api" / "routes_dev.py"
    dev_panel = install_dir / "frontend" / "js" / "dev_panel.js"
    _assert(not dev_routes.exists(), f"Dev file leaked into installer: {dev_routes}")
    _assert(not dev_panel.exists(), f"Dev file leaked into installer: {dev_panel}")

    # Verify .webp MIME registration inside installed .venv
    venv_py = install_dir / ".venv" / "Scripts" / "python.exe"
    mime_res = subprocess.run(
        [
            str(venv_py),
            "-c",
            (
                "import mimetypes, fs.api.routes_edit, fs.api.routes_library; "
                "mt = mimetypes.guess_type('sample.webp')[0]; "
                "assert mt == 'image/webp', f'Unexpected webp mime: {mt}'"
            ),
        ],
        cwd=str(install_dir),
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    _assert(
        mime_res.returncode == 0,
        f".webp MIME check failed (rc={mime_res.returncode}): {mime_res.stdout} {mime_res.stderr}",
    )
    _log("Phase 1 PASS")


def _phase_live_server(install_dir: Path, tmp_root: Path, base_env: dict[str, str]) -> None:
    _log("Phase 2: Live installed server smoke test")
    port = _free_port()
    token = secrets.token_hex(16)
    base_url = f"http://127.0.0.1:{port}"
    venv_py = install_dir / ".venv" / "Scripts" / "python.exe"
    server_log = tmp_root / "e2e_server.log"
    env = dict(
        base_env,
        FS_ALLOW_NO_TRAY="1",
        FS_NO_BROWSER="1",
        FS_NO_POPUP="1",
        FS_PORT=str(port),
        FS_TRAY_TOKEN=token,
        PYTHONUTF8="1",
    )
    log_fh = open(server_log, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [str(venv_py), str(install_dir / "app_comfy.py")],
        cwd=str(install_dir),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    output_text = ""
    try:
        deadline = time.monotonic() + 45.0
        health_data: dict | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log_fh.flush()
                output_text = server_log.read_text(encoding="utf-8", errors="replace") if server_log.is_file() else ""
                raise RuntimeError(f"Installed server exited early (rc={proc.returncode}):\n{output_text}")
            try:
                status, _hdrs, body = _http_get(f"{base_url}/api/health", timeout=2.0)
                if status == 200:
                    health_data = json.loads(body.decode("utf-8"))
                    break
            except Exception:
                time.sleep(0.25)

        _assert(health_data is not None, "Server did not respond on /api/health within 45s")
        assert health_data is not None
        _assert(health_data.get("status") == "ok", f"Unexpected /api/health status: {health_data}")
        _assert(health_data.get("app") == "noframe_studio", f"Unexpected /api/health app: {health_data}")
        _assert(not health_data.get("dev_tools"), f"dev_tools unexpectedly enabled: {health_data}")

        # Probe core UI & API routes
        st, hdrs, body = _http_get(f"{base_url}/")
        _assert(st == 200, f"GET / returned {st}")
        _assert("text/html" in hdrs.get("content-type", ""), f"Unexpected / content-type: {hdrs}")
        _assert(len(body) > 500, "GET / body unexpectedly small")

        for asset_path in ("/js/main.js", "/css/tokens.css"):
            st, _hdrs, _body = _http_get(f"{base_url}{asset_path}")
            _assert(st == 200, f"GET {asset_path} returned {st}")

        for api_path in ("/api/system/preflight", "/api/models/inventory"):
            st, _hdrs, body = _http_get(f"{base_url}{api_path}", timeout=20.0)
            _assert(st == 200, f"GET {api_path} returned {st}: {body[:200]!r}")
            parsed = json.loads(body.decode("utf-8"))
            _assert(isinstance(parsed, dict), f"GET {api_path} did not return JSON object")

        # Dev endpoint must NOT exist in installed release build
        st, _hdrs, _body = _http_get(f"{base_url}/api/dev/status")
        _assert(st == 404, f"GET /api/dev/status expected 404, got {st}")

        # Graceful shutdown via internal endpoint
        st, body = _http_post_json(
            f"{base_url}/api/internal/shutdown",
            {},
            headers={"Origin": base_url, "X-FS-Token": token},
        )
        _assert(st == 200, f"POST /api/internal/shutdown returned {st}: {body!r}")

        try:
            proc.wait(timeout=15.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
            log_fh.flush()
            output_text = server_log.read_text(encoding="utf-8", errors="replace") if server_log.is_file() else ""
            raise RuntimeError(f"Server did not exit cleanly within 15s after shutdown:\n{output_text}")

        log_fh.close()
        output_text = server_log.read_text(encoding="utf-8", errors="replace") if server_log.is_file() else ""
        _assert(proc.returncode == 0, f"Server exited with rc={proc.returncode}:\n{output_text}")
        _assert("Traceback (most recent call last):" not in (output_text or ""), f"Traceback in server output:\n{output_text}")
        _log("Phase 2 PASS")
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except Exception:
                pass
        if not log_fh.closed:
            log_fh.close()


def _phase_upgrade_install(installer: Path, install_dir: Path, tmp_root: Path, base_env: dict[str, str]) -> None:
    _log("Phase 3: Upgrade install over existing user data")
    cfg_path = install_dir / "app_config.json"
    cfg_data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    cfg_data["vram_profile"] = "16gb+"
    cfg_data["_e2e_sentinel"] = "keep-me"
    cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

    pills_sentinel = json.dumps([{"id": "p_e2e", "label": "E2E Pill", "text": "test", "tip": "tip"}])
    sliders_sentinel = json.dumps([{"id": "s_e2e", "label": "E2E Slider", "tip": "tip", "cat": "custom", "min": 0, "max": 2, "step": 1, "default": 0, "steps": {"0": "", "1": "a", "2": "b"}}])
    (install_dir / "pills.json").write_text(pills_sentinel, encoding="utf-8")
    (install_dir / "sliders.json").write_text(sliders_sentinel, encoding="utf-8")

    hist_dir = install_dir / "history"
    hist_dir.mkdir(parents=True, exist_ok=True)
    hist_jsonl = hist_dir / "history.jsonl"
    hist_sentinel = hist_dir / "sentinel.txt"
    hist_jsonl.write_text('{"id":"gen_e2e_1","prompt":"sentinel"}\n', encoding="utf-8")
    hist_sentinel.write_text("user-history-file", encoding="utf-8")

    inno_log = tmp_root / "inno_upgrade.log"
    _run_installer(installer, install_dir, inno_log, base_env)

    # Confirm user data survived upgrade
    cfg_after = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    _assert(cfg_after.get("vram_profile") == "16gb+", f"app_config.json vram_profile overwritten: {cfg_after}")
    _assert(cfg_after.get("_e2e_sentinel") == "keep-me", "app_config.json sentinel lost on upgrade")
    _assert((install_dir / "pills.json").read_text(encoding="utf-8") == pills_sentinel, "pills.json lost on upgrade")
    _assert((install_dir / "sliders.json").read_text(encoding="utf-8") == sliders_sentinel, "sliders.json lost on upgrade")
    _assert("gen_e2e_1" in hist_jsonl.read_text(encoding="utf-8"), "history.jsonl lost on upgrade")
    _assert(hist_sentinel.read_text(encoding="utf-8") == "user-history-file", "history sentinel lost on upgrade")
    _log("Phase 3 PASS")


def _phase_uninstall(install_dir: Path, base_env: dict[str, str]) -> None:
    _log("Phase 4: Silent uninstall")
    unins = install_dir / "unins000.exe"
    _assert(unins.is_file(), f"Missing uninstaller: {unins}")
    res = subprocess.run(
        [str(unins), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
        env=base_env,
        timeout=120,
        check=False,
    )
    _assert(res.returncode == 0, f"Uninstaller exited with rc={res.returncode}")

    # Inno uninstaller delegates deletion to a helper spawned in %TEMP%
    deadline = time.monotonic() + 20.0
    exe_path = install_dir / "NoFrameStudio.exe"
    venv_path = install_dir / ".venv"
    while time.monotonic() < deadline:
        if not exe_path.exists() and not venv_path.exists():
            break
        time.sleep(0.25)

    _assert(not exe_path.exists(), f"NoFrameStudio.exe still exists after uninstall: {exe_path}")
    _assert(not venv_path.exists(), f".venv still exists after uninstall: {venv_path}")

    # User history MUST survive uninstall
    hist_jsonl = install_dir / "history" / "history.jsonl"
    hist_sentinel = install_dir / "history" / "sentinel.txt"
    _assert(hist_jsonl.is_file(), "history.jsonl was deleted during uninstall!")
    _assert(hist_sentinel.is_file(), "history sentinel file was deleted during uninstall!")
    _log("Phase 4 PASS")


def main() -> int:
    parser = argparse.ArgumentParser(description="E2E silent verification for NoFrame Studio Windows installer.")
    parser.add_argument("--installer", type=Path, default=None, help="Path to NoFrameStudio-Setup-*.exe")
    parser.add_argument("--keep-temp", action="store_true", help="Keep temporary install directory on exit")
    args = parser.parse_args()

    if sys.platform != "win32":
        _log("SKIP: Windows-only installer E2E test")
        return 0

    installer = args.installer or _find_default_installer()
    if installer is None or not installer.is_file():
        print(f"[installer-e2e] FAIL: Installer executable not found: {installer}", file=sys.stderr)
        return 1

    base_env = dict(os.environ, FS_NO_POPUP="1", FS_NO_PAUSE="1", PYTHONUTF8="1")
    tmp_root = Path(tempfile.mkdtemp(prefix="fs_inst_e2e_"))
    install_dir = tmp_root / "Тест Студія" / "NoFrame App"

    try:
        _phase_clean_install(installer.resolve(), install_dir, tmp_root, base_env)
        _phase_live_server(install_dir, tmp_root, base_env)
        _phase_upgrade_install(installer.resolve(), install_dir, tmp_root, base_env)
        _phase_uninstall(install_dir, base_env)
        _log("ALL PHASES PASSED")
        return 0
    except Exception as exc:
        print(f"[installer-e2e] FAIL: {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        if args.keep_temp:
            _log(f"Kept temp directory: {tmp_root}")
        else:
            shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
