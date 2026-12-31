# -*- coding: utf-8 -*-
"""NoFrame Studio — Runtime environment inspector & installer (ComfyUI + llama.cpp)."""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

from fs import APP_VERSION
from fs.core import comfy, config
from fs.core.models_manager import (
    _COORD,
    _CURL_ETH_AUTO_STEPS_MBPS,
    _CURL_RETRYABLE_CODES,
    _CURL_WIFI_AUTO_STEPS_MBPS,
    _AutoSpeedGovernor,
    _TokenBucket,
    _build_curl_invocation,
    _close_response_soft,
    _compute_curl_limit_mbps,
    _find_system_curl,
    _is_wifi_default_route,
    _parse_curl_dump_headers,
    _parse_curl_http_error_code,
    _parse_curl_status_and_location,
    _set_current_thread_below_normal,
    _set_process_low_io_priority,
    _terminate_proc_soft,
    _truncate_part_to_offset,
    bump_session_drop_step,
    get_session_drop_step,
    is_group_busy,
    get_downloader,
)

_ALLOWED_HOSTS = {
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
}
_USER_AGENT = f"NoFrameStudio/{APP_VERSION}"
_CHUNK_BYTES = 256 * 1024
_WRITE_BUFFER_BYTES = 4 * 1024 * 1024
_DOWNLOAD_RETRY_DELAYS: tuple[float, ...] = (3.0, 5.0, 10.0, 15.0, 20.0, 30.0, 30.0, 45.0)
_EMIT_INTERVAL_S = 0.25
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
_BELOW_NORMAL_PRIORITY = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000) if sys.platform == "win32" else 0
_ALLOWED_CUDA_TAGS = {"cu124", "cu128", "cu130", "cpu"}
_ALLOWED_LLM_BACKENDS = {"cuda-12.4", "cpu"}
_MIN_COMFY_FREE_BYTES = 6 * 1024 * 1024 * 1024  # 6 GB
_MAX_ZIP_FILES = 25000
_MAX_ZIP_TOTAL_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB
_MAX_ZIP_SINGLE_FILE = 4 * 1024 * 1024 * 1024  # 4 GiB
_WIN_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_TAG_NAME_RX = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
PINNED_COMFY_TAG = "v0.47.0"
_ACTIVE_RESPS_LOCK = threading.Lock()
_ACTIVE_RESPS_BY_EVENT: dict[int, Any] = {}
_ACTIVE_PROCS_BY_EVENT: dict[int, subprocess.Popen[Any]] = {}
_API_RETRY_DELAYS: tuple[float, ...] = (2.0, 4.0, 8.0)
_RETRYABLE_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}


class InstallConflictError(RuntimeError):
    """Raised when an environment install job for the target is already running."""


def _check_free_space(dest: Path, min_bytes: int) -> None:
    """Verify sufficient free disk space on the nearest existing ancestor of `dest`."""
    probe = dest
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    if usage.free < min_bytes:
        need_gb = min_bytes / (1024 ** 3)
        have_gb = usage.free / (1024 ** 3)
        raise ValueError(
            f"Not enough free disk space on {probe} (need at least {need_gb:.1f} GB, have {have_gb:.1f} GB)"
        )


def find_uv() -> str | None:
    """Locate uv executable (bundled tools/uv.exe -> PATH -> ~/.local/bin/uv.exe)."""
    candidates = [
        config.ROOT_DIR / "tools" / ("uv.exe" if sys.platform == "win32" else "uv"),
    ]
    which_uv = shutil.which("uv")
    if which_uv:
        candidates.append(Path(which_uv))
    candidates.append(Path.home() / ".local" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv"))
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


def is_python_home_valid(python_path: str | Path) -> bool:
    """Fast filesystem check that a Python executable (and its pyvenv.cfg home, if any) exists."""
    if not python_path:
        return False
    try:
        py = Path(python_path)
        if not py.is_file():
            return False
        cfg = py.parent.parent / "pyvenv.cfg"
        if cfg.is_file():
            for raw in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
                key, sep, val = raw.partition("=")
                if sep and key.strip().lower() == "home":
                    home_dir = Path(val.strip().strip('"'))
                    if not home_dir.is_absolute():
                        home_dir = (cfg.parent / home_dir).resolve()
                    if sys.platform == "win32":
                        return (home_dir / "python.exe").is_file()
                    return home_dir.is_dir()
        return True
    except OSError:
        return False


def _is_venv_python_healthy(venv_py: Path) -> bool:
    """Verify venv python exists, has a valid pyvenv.cfg home, and can execute."""
    if not is_python_home_valid(venv_py):
        return False
    try:
        res = subprocess.run(
            [str(venv_py), "-c", "import sys"],
            timeout=10.0,
            env=config.sanitized_subprocess_env(),
            creationflags=_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return res.returncode == 0
    except Exception:
        return False


def recommended_vram_profile(vram_mb: int) -> str:
    """Choose the initial VRAM profile ('4gb', '8gb', '12gb', or '16gb+') from GPU VRAM in MB."""
    if vram_mb >= 15000:
        return "16gb+"
    if vram_mb >= 11000:
        return "12gb"
    if 0 < vram_mb < 7000:
        return "4gb"
    return "8gb"


def parse_nvidia_smi_output(raw: str) -> dict[str, Any]:
    """Parse `nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader,nounits`."""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    if not lines:
        return {
            "found": False,
            "name": "",
            "vram_mb": 0,
            "driver_version": "",
            "driver_major": 0,
            "recommended_torch_cuda": "cpu",
            "recommended_llama_backend": "cpu",
            "recommended_vram_profile": "8gb",
        }

    # Pick the primary / highest-VRAM GPU line if multiple GPUs exist
    best: tuple[int, str, str, int] | None = None
    for ln in lines:
        parts = [p.strip() for p in ln.split(",")]
        if len(parts) < 3:
            continue
        name = parts[0]
        try:
            vram_mb = int(float(parts[1]))
        except ValueError:
            vram_mb = 0
        driver_ver = parts[2]
        m_drv = re.match(r"(\d+)", driver_ver)
        driver_major = int(m_drv.group(1)) if m_drv else 0
        if best is None or vram_mb > best[0]:
            best = (vram_mb, name, driver_ver, driver_major)

    if best is None:
        return {
            "found": False,
            "name": "",
            "vram_mb": 0,
            "driver_version": "",
            "driver_major": 0,
            "recommended_torch_cuda": "cpu",
            "recommended_llama_backend": "cpu",
            "recommended_vram_profile": "8gb",
        }

    vram_mb, name, driver_ver, driver_major = best
    is_blackwell = bool(re.search(r"\bRTX\s*50(?:[5-9]0|90D)\b", name, re.I))
    if is_blackwell or driver_major >= 580:
        torch_cuda = "cu130"
    elif driver_major >= 570:
        torch_cuda = "cu128"
    else:
        torch_cuda = "cu124"
    llama_backend = "cuda-12.4" if (driver_major >= 550 and vram_mb >= 5000) else "cpu"
    return {
        "found": True,
        "name": name,
        "vram_mb": vram_mb,
        "driver_version": driver_ver,
        "driver_major": driver_major,
        "recommended_torch_cuda": torch_cuda,
        "recommended_llama_backend": llama_backend,
        "recommended_vram_profile": recommended_vram_profile(vram_mb),
    }


def _validate_https_url(url: str) -> str:
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in _ALLOWED_HOSTS:
        raise ValueError(f"Blocked or invalid download URL host: {parsed.scheme}://{host}")
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _http_get_json_any(
    url: str,
    timeout: float = 20.0,
    cancel_ev: threading.Event | None = None,
) -> Any:
    _validate_https_url(url)
    last_exc: Exception | None = None
    total_attempts = len(_API_RETRY_DELAYS) + 1
    for attempt in range(total_attempts):
        if cancel_ev is not None and cancel_ev.is_set():
            raise InterruptedError("Cancelled")
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _USER_AGENT,
                "Accept": "application/vnd.github+json",
            },
        )
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                exc.close()
            except Exception:
                pass
            if code not in _RETRYABLE_HTTP_CODES or attempt >= len(_API_RETRY_DELAYS):
                raise
            last_exc = exc
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            if attempt >= len(_API_RETRY_DELAYS):
                raise
            last_exc = exc

        delay = _API_RETRY_DELAYS[attempt]
        if cancel_ev is not None:
            if cancel_ev.wait(delay):
                raise InterruptedError("Cancelled")
        else:
            time.sleep(delay)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("GitHub API request failed")


def _http_get_json(
    url: str,
    timeout: float = 20.0,
    cancel_ev: threading.Event | None = None,
) -> dict[str, Any]:
    data = _http_get_json_any(url, timeout=timeout, cancel_ev=cancel_ev)
    return data if isinstance(data, dict) else {}


def _kill_proc_tree(proc: Any) -> None:
    """Terminate a process and all its descendant subprocesses (Windows-safe)."""
    if proc is None:
        return
    try:
        import psutil  # type: ignore[import-untyped]

        parent = psutil.Process(proc.pid)
        children = parent.children(recursive=True)
        for ch in children:
            try:
                ch.terminate()
            except Exception:
                pass
        try:
            parent.terminate()
        except Exception:
            pass
        _, alive = psutil.wait_procs(children + [parent], timeout=3.0)
        for p in alive:
            try:
                p.kill()
            except Exception:
                pass
        return
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
                timeout=5.0,
                env=config.sanitized_subprocess_env(),
            )
            return
        except Exception:
            pass
    try:
        proc.terminate()
    except Exception:
        pass


def _resolve_allowed_download_url(url: str, timeout: float = 15.0) -> str:
    """Resolve redirects through _SafeRedirectHandler so curl.exe only connects to _ALLOWED_HOSTS."""
    _validate_https_url(url)
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": _USER_AGENT})
        with _OPENER.open(req, timeout=timeout) as resp:
            final = str(resp.geturl() or url)
            _validate_https_url(final)
            return final
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 405, 501):
            return url
        if "Redirect" in str(exc) or "Disallowed" in str(exc):
            raise
        return url
    except ValueError:
        raise
    except Exception:
        return url


def _replace_with_retry(src: str | Path, dst: str | Path, retries: int = 5, delay: float = 0.15) -> None:
    """Replace destination file with short retries for transient Windows file locks."""
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(delay * (attempt + 1))
    if last_err is not None:
        raise last_err


def _download_file_resumable_curl(
    curl_exe: str,
    url: str,
    dest_path: Path,
    on_progress: Callable[[int, int], None],
    cancel_ev: threading.Event,
) -> bool:
    """Native Windows curl.exe resumable download; returns False if launch fails at 0 bytes to fall back to urllib."""
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")
    is_wifi = _is_wifi_default_route()
    cur_drop_step = get_session_drop_step()
    total = 0
    bytes_transferred_any = 0
    consec_failures = 0
    error_attempts = 0
    max_error_attempts = 40
    ev_key = id(cancel_ev)
    target_url = _resolve_allowed_download_url(url)
    curl_redirects = 0
    cdn_refreshes = 0

    while error_attempts < max_error_attempts:
        if cancel_ev.is_set():
            raise InterruptedError("Cancelled")

        offset = part_path.stat().st_size if part_path.is_file() else 0
        start_offset = offset
        cur_bytes = offset
        proc: subprocess.Popen[Any] | None = None
        header_tmp_path = ""
        speed_changed = False

        try:
            fd, header_tmp_path = tempfile.mkstemp(prefix="fs_env_curl_", suffix=".txt")
            os.close(fd)

            cfg_limit = config.download_speed_limit_mbps()
            active_limit_mbps = _compute_curl_limit_mbps(cfg_limit, is_wifi, cur_drop_step)
            cmd, stdin_cfg = _build_curl_invocation(
                curl_exe,
                target_url,
                str(part_path),
                header_tmp_path,
                offset=offset,
                limit_mbps=active_limit_mbps,
                auth_headers=None,
            )
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    env=config.sanitized_subprocess_env(),
                    creationflags=_NO_WINDOW | _BELOW_NORMAL_PRIORITY,
                )
            except OSError:
                if bytes_transferred_any == 0:
                    return False
                raise

            _set_process_low_io_priority(proc)

            with _ACTIVE_RESPS_LOCK:
                _ACTIVE_PROCS_BY_EVENT[ev_key] = proc

            if proc.stdin is not None:
                try:
                    proc.stdin.write(stdin_cfg.encode("utf-8"))
                    proc.stdin.flush()
                except OSError:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass

            on_progress(cur_bytes, total)
            last_emit_at = time.monotonic()

            while proc.poll() is None:
                if cancel_ev.is_set():
                    _terminate_proc_soft(proc)
                    raise InterruptedError("Cancelled")

                want_limit = _compute_curl_limit_mbps(config.download_speed_limit_mbps(), is_wifi, cur_drop_step)
                if abs(want_limit - active_limit_mbps) > 1e-6:
                    _terminate_proc_soft(proc)
                    speed_changed = True
                    break

                if total <= 0 and header_tmp_path:
                    hdr_t, _ = _parse_curl_dump_headers(header_tmp_path, offset=start_offset)
                    if hdr_t > 0:
                        total = hdr_t

                if part_path.is_file():
                    try:
                        sz = part_path.stat().st_size
                        if sz > cur_bytes:
                            bytes_transferred_any += sz - cur_bytes
                            cur_bytes = sz
                    except OSError:
                        pass

                now = time.monotonic()
                if (now - last_emit_at) >= _EMIT_INTERVAL_S:
                    on_progress(cur_bytes, total)
                    last_emit_at = now

                if cancel_ev.wait(0.2):
                    _terminate_proc_soft(proc)
                    raise InterruptedError("Cancelled")

            rc = proc.returncode
            stderr_raw = b""
            if proc.stderr is not None:
                try:
                    stderr_raw = proc.stderr.read() or b""
                except OSError:
                    pass
            stderr_clean = stderr_raw.decode("utf-8", errors="replace").strip()

            hdr_total, _ = _parse_curl_dump_headers(header_tmp_path, offset=start_offset)
            if hdr_total > 0:
                total = hdr_total
            if part_path.is_file():
                try:
                    cur_bytes = part_path.stat().st_size
                except OSError:
                    pass

            if speed_changed:
                continue

            if cancel_ev.is_set():
                raise InterruptedError("Cancelled")

            last_status, last_loc = _parse_curl_status_and_location(header_tmp_path)
            if 300 <= last_status < 400 and last_loc:
                _truncate_part_to_offset(str(part_path), start_offset)
                cur_bytes = start_offset
                curl_redirects += 1
                if curl_redirects > 10:
                    raise RuntimeError("Too many redirects")
                next_url = urljoin(target_url, last_loc)
                _validate_https_url(next_url)
                target_url = next_url
                continue
            curl_redirects = 0

            if rc == 0:
                if cur_bytes <= 0 or (total > 0 and cur_bytes < total):
                    error_attempts += 1
                    if consec_failures >= len(_DOWNLOAD_RETRY_DELAYS):
                        raise OSError(
                            "Download returned 0 bytes"
                            if cur_bytes <= 0
                            else f"Incomplete download ({cur_bytes}/{total} bytes)"
                        )
                    delay = _DOWNLOAD_RETRY_DELAYS[consec_failures]
                    consec_failures += 1
                    if cancel_ev.wait(delay):
                        raise InterruptedError("Cancelled")
                    continue
                on_progress(cur_bytes, total)
                _replace_with_retry(part_path, dest_path)
                return True

            http_code = _parse_curl_http_error_code(stderr_clean) if rc == 22 else None
            if rc == 33 or (rc == 22 and http_code == 416):
                if start_offset > 0 and total > 0 and start_offset == total and part_path.is_file():
                    on_progress(total, total)
                    _replace_with_retry(part_path, dest_path)
                    return True
                part_path.unlink(missing_ok=True)
                error_attempts += 1
                if consec_failures < len(_DOWNLOAD_RETRY_DELAYS):
                    consec_failures += 1
                    continue
                raise RuntimeError("Server rejected resume range")

            if rc == 22 and http_code in (401, 403) and target_url != url and cdn_refreshes < 2:
                cdn_refreshes += 1
                curl_redirects = 0
                target_url = _resolve_allowed_download_url(url)
                continue

            is_retryable = rc in _CURL_RETRYABLE_CODES or (rc == 22 and http_code in _RETRYABLE_HTTP_CODES)
            if not is_retryable:
                raise RuntimeError(f"Download failed (curl exit {rc}): {stderr_clean or 'unknown error'}")

            bytes_this_attempt = max(0, cur_bytes - start_offset)
            if bytes_this_attempt >= 5 * 1024 * 1024:
                consec_failures = 0

            error_attempts += 1
            if consec_failures >= len(_DOWNLOAD_RETRY_DELAYS):
                if rc == 6:
                    raise OSError(11001, "getaddrinfo failed")
                raise RuntimeError(f"Download failed after retries (curl exit {rc}): {stderr_clean}")

            delay = _DOWNLOAD_RETRY_DELAYS[consec_failures]
            consec_failures += 1
            if bytes_this_attempt >= 1024 * 1024 and rc not in (6, 7):
                steps = _CURL_WIFI_AUTO_STEPS_MBPS if is_wifi else _CURL_ETH_AUTO_STEPS_MBPS
                cur_drop_step = min(len(steps) - 1, cur_drop_step + 1)
                bump_session_drop_step(cur_drop_step)

            if cancel_ev.wait(delay):
                raise InterruptedError("Cancelled")
        finally:
            with _ACTIVE_RESPS_LOCK:
                if proc is not None and _ACTIVE_PROCS_BY_EVENT.get(ev_key) is proc:
                    _ACTIVE_PROCS_BY_EVENT.pop(ev_key, None)
            if proc is not None:
                _terminate_proc_soft(proc)
                if proc.stderr is not None:
                    try:
                        proc.stderr.close()
                    except OSError:
                        pass
            if header_tmp_path and os.path.isfile(header_tmp_path):
                try:
                    os.remove(header_tmp_path)
                except OSError:
                    pass

    raise RuntimeError("Download failed after retries")


def _download_file_resumable_urllib(
    url: str,
    dest_path: Path,
    on_progress: Callable[[int, int], None],
    cancel_ev: threading.Event,
) -> None:
    """Resumable HTTPS urllib fallback (.part file) with transient auto-retries and optional speed limit."""
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")

    last_err: Exception | None = None
    total_attempts = len(_DOWNLOAD_RETRY_DELAYS) + 1
    governor = _AutoSpeedGovernor()
    bucket = _TokenBucket()
    for attempt in range(total_attempts):
        if cancel_ev.is_set():
            raise InterruptedError("Cancelled")

        offset = part_path.stat().st_size if part_path.is_file() else 0
        headers = {"User-Agent": _USER_AGENT}
        if offset > 0:
            headers["Range"] = f"bytes={offset}-"

        req = urllib.request.Request(url, headers=headers)
        ev_key = id(cancel_ev)
        try:
            with _OPENER.open(req, timeout=20.0) as resp:
                with _ACTIVE_RESPS_LOCK:
                    _ACTIVE_RESPS_BY_EVENT[ev_key] = resp
                try:
                    status = getattr(resp, "status", 200)
                    if status == 200 and offset > 0:
                        offset = 0
                        mode = "wb"
                    elif status == 206:
                        if offset > 0:
                            cr = str(resp.headers.get("Content-Range") or "").strip().lower()
                            if cr and not cr.startswith(f"bytes {offset}-"):
                                part_path.unlink(missing_ok=True)
                                raise OSError(f"Unexpected Content-Range for offset {offset}: {cr}")
                        mode = "ab"
                    else:
                        mode = "wb"

                    cl = resp.headers.get("Content-Length")
                    rem = int(cl) if cl and cl.isdigit() else 0
                    total = (offset + rem) if rem > 0 else 0

                    downloaded = offset
                    on_progress(downloaded, total)
                    last_emit_at = time.monotonic()

                    bucket.reset(last_emit_at)

                    read_fn = getattr(resp, "read1", None) or resp.read
                    with open(part_path, mode, buffering=_WRITE_BUFFER_BYTES) as f:
                        while True:
                            if cancel_ev.is_set():
                                raise InterruptedError("Cancelled")
                            cfg_limit = config.download_speed_limit_mbps()
                            limit_mbps = governor.effective_limit_mbps(cfg_limit, time.monotonic())
                            chunk_sz = (64 * 1024) if (0.0 < limit_mbps < 5.0) else _CHUNK_BYTES
                            t_read = time.monotonic()
                            chunk = read_fn(chunk_sz)
                            read_dt = time.monotonic() - t_read
                            if not chunk:
                                break
                            if cfg_limit == 0 and read_dt >= governor.SLOW_READ_S:
                                governor.on_read_stall(read_dt, time.monotonic())
                            f.write(chunk)
                            downloaded += len(chunk)
                            limit_mbps = governor.effective_limit_mbps(cfg_limit, time.monotonic())
                            sleep_s = bucket.consume(len(chunk), limit_mbps, time.monotonic())
                            if sleep_s > 0.005 and cancel_ev.wait(sleep_s):
                                raise InterruptedError("Cancelled")
                            now = time.monotonic()
                            if (now - last_emit_at) >= _EMIT_INTERVAL_S:
                                on_progress(downloaded, total)
                                last_emit_at = now
                finally:
                    with _ACTIVE_RESPS_LOCK:
                        if _ACTIVE_RESPS_BY_EVENT.get(ev_key) is resp:
                            _ACTIVE_RESPS_BY_EVENT.pop(ev_key, None)

            if cancel_ev.is_set():
                raise InterruptedError("Cancelled")
            if downloaded <= 0:
                raise OSError("Download returned 0 bytes")
            if total > 0 and downloaded < total:
                raise OSError(f"Incomplete download ({downloaded}/{total} bytes)")

            on_progress(downloaded, total)
            _replace_with_retry(part_path, dest_path)
            return
        except InterruptedError:
            raise
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                exc.close()
            except Exception:
                pass
            if code == 416 and part_path.is_file():
                part_path.unlink(missing_ok=True)
                last_err = exc
                continue
            if code not in _RETRYABLE_HTTP_CODES:
                raise RuntimeError(f"Download failed (HTTP {code}): {exc.reason}") from exc
            last_err = exc
        except (http.client.HTTPException, urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc

        if attempt < len(_DOWNLOAD_RETRY_DELAYS):
            if last_err is None or not isinstance(last_err, OSError) or downloaded_or_offset_nonzero(part_path):
                governor.on_network_drop()
            if cancel_ev.wait(_DOWNLOAD_RETRY_DELAYS[attempt]):
                raise InterruptedError("Cancelled")

    raise RuntimeError(f"Download failed after retries: {last_err}")


def downloaded_or_offset_nonzero(part_path: Path) -> bool:
    try:
        return part_path.is_file() and part_path.stat().st_size > 0
    except OSError:
        return False


def _download_file_resumable(
    url: str,
    dest_path: Path,
    on_progress: Callable[[int, int], None],
    cancel_ev: threading.Event,
) -> None:
    """Resumable HTTPS download (.part file) using curl.exe on Windows with Python urllib fallback."""
    _validate_https_url(url)
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    if sys.platform == "win32" and url.lower().startswith("https://"):
        curl_exe = _find_system_curl()
        if curl_exe:
            if _download_file_resumable_curl(curl_exe, url, dest_path, on_progress, cancel_ev):
                return

    _download_file_resumable_urllib(url, dest_path, on_progress, cancel_ev)


def safe_extract_zip(
    zip_path: Path,
    dest_dir: Path,
    strip_top_dir: bool = False,
    cancel_ev: threading.Event | None = None,
) -> None:
    """Safely extract zip into dest_dir, rejecting traversal, symlinks, reserved names, and zip bombs."""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > _MAX_ZIP_FILES:
            raise ValueError(f"Zip archive contains too many entries ({len(infos)} > {_MAX_ZIP_FILES})")

        top_prefix = ""
        if strip_top_dir:
            roots = set()
            for info in infos:
                norm = info.filename.replace("\\", "/").lstrip("/")
                if not norm:
                    continue
                first = norm.split("/", 1)[0]
                if first:
                    roots.add(first)
            if len(roots) == 1:
                top_prefix = next(iter(roots)) + "/"

        total_written = 0
        for info in infos:
            if cancel_ev is not None and cancel_ev.is_set():
                raise InterruptedError("Cancelled")

            # Reject symlinks stored in zip
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError(f"Zip symlink entry rejected: {info.filename}")

            raw_name = info.filename.replace("\\", "/")
            if not raw_name or raw_name.startswith("/") or (len(raw_name) >= 2 and raw_name[1] == ":"):
                raise ValueError(f"Unsafe zip member path: {info.filename}")
            if any(ord(ch) < 32 for ch in raw_name):
                raise ValueError(f"Unsafe control character in zip member path: {info.filename}")

            parts = [p for p in raw_name.split("/") if p]
            if any(p == ".." for p in parts):
                raise ValueError(f"Zip path traversal detected: {info.filename}")
            for seg in parts:
                if seg.endswith((".", " ")) or seg.split(".", 1)[0].upper() in _WIN_RESERVED_NAMES:
                    raise ValueError(f"Unsafe Windows zip member name: {info.filename}")

            rel = raw_name
            if top_prefix and rel.startswith(top_prefix):
                rel = rel[len(top_prefix):]
            elif top_prefix and (rel + "/") == top_prefix:
                continue
            rel = rel.strip("/")
            if not rel:
                continue

            target = (dest_root / rel).resolve()
            if target != dest_root and dest_root not in target.parents:
                raise ValueError(f"Zip entry escapes target directory: {info.filename}")

            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            if info.file_size > _MAX_ZIP_SINGLE_FILE:
                raise ValueError(f"Zip member exceeds max file size: {info.filename}")

            target.parent.mkdir(parents=True, exist_ok=True)
            file_written = 0
            try:
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    while True:
                        if cancel_ev is not None and cancel_ev.is_set():
                            raise InterruptedError("Cancelled")
                        chunk = src.read(256 * 1024)
                        if not chunk:
                            break
                        file_written += len(chunk)
                        total_written += len(chunk)
                        if file_written > _MAX_ZIP_SINGLE_FILE:
                            raise ValueError(f"Zip member exceeds max uncompressed size: {info.filename}")
                        if total_written > _MAX_ZIP_TOTAL_BYTES:
                            raise ValueError("Zip archive exceeds total uncompressed size limit")
                        dst.write(chunk)
            except BaseException:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                raise


def _safe_asset_filename(name: str) -> str:
    cleaned = str(name or "").strip()
    if (
        not cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or ".." in cleaned
        or any(ord(ch) < 32 for ch in cleaned)
        or cleaned.endswith((".", " "))
        or cleaned.split(".", 1)[0].upper() in _WIN_RESERVED_NAMES
        or not cleaned.lower().endswith(".zip")
    ):
        raise ValueError(f"Unsafe release asset filename: {name!r}")
    return cleaned


def select_llama_release_assets(
    assets: list[dict[str, Any]],
    backend: str,
    *,
    allow_cpu_fallback: bool = True,
) -> list[dict[str, Any]]:
    """Select llama.cpp Windows x64 archive(s) from GitHub release assets."""
    valid = []
    for a in assets or []:
        if not isinstance(a, dict):
            continue
        raw_name = str(a.get("name") or "")
        url = str(a.get("browser_download_url") or "")
        if not url.startswith("https://"):
            continue
        try:
            _safe_asset_filename(raw_name)
        except ValueError:
            continue
        valid.append(a)
    if not valid:
        return []

    def _find(pattern: str) -> dict[str, Any] | None:
        rx = re.compile(pattern, re.I)
        for a in valid:
            if rx.match(str(a.get("name") or "")):
                return a
        return None

    be = (backend or "cpu").strip().lower()
    if be.startswith("cuda"):
        main = _find(r"^llama-.*-bin-win-cuda-12\.4-x64\.zip$") or _find(r"^llama-.*-bin-win-cuda-12\.\d+-x64\.zip$")
        if main is not None:
            m_ver = re.search(r"cuda-(\d+\.\d+)", str(main.get("name") or ""), re.I)
            cudart = None
            if m_ver:
                ver_esc = re.escape(m_ver.group(1))
                cudart = _find(rf"^cudart-llama-bin-win-cuda-{ver_esc}-x64\.zip$")
            if cudart is None:
                cudart = _find(r"^cudart-llama-bin-win-cuda-12\.\d+-x64\.zip$")
            return [main, cudart] if cudart is not None else [main]
        if not allow_cpu_fallback:
            return []

    cpu = _find(r"^llama-.*-bin-win-cpu-x64\.zip$") or _find(r"^llama-.*-bin-win-avx2-x64\.zip$")
    return [cpu] if cpu is not None else []


def select_llama_release_from_list(
    releases: list[dict[str, Any]], backend: str
) -> tuple[str, list[dict[str, Any]]]:
    """Find the first non-draft release (including prereleases) with matching Windows x64 llama.cpp assets."""
    be = (backend or "cpu").strip().lower()
    if be.startswith("cuda"):
        for rel in releases or []:
            if not isinstance(rel, dict) or rel.get("draft"):
                continue
            assets = select_llama_release_assets(rel.get("assets") or [], backend, allow_cpu_fallback=False)
            if assets:
                tag = str(rel.get("tag_name") or "").strip()
                return tag, assets
    for rel in releases or []:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        assets = select_llama_release_assets(rel.get("assets") or [], backend, allow_cpu_fallback=True)
        if assets:
            tag = str(rel.get("tag_name") or "").strip()
            return tag, assets
    return "", []


_TORCH_PKG_RX = re.compile(r"^\s*(torch|torchvision|torchaudio)(?:$|[^A-Za-z0-9_.-])", re.I)


def filter_requirements_without_torch(raw_text: str) -> str:
    """Drop direct torch/torchvision/torchaudio lines so PyPI cannot overwrite CUDA wheels."""
    kept: list[str] = []
    for line in (raw_text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            kept.append(line)
            continue
        if _TORCH_PKG_RX.match(stripped):
            continue
        kept.append(line)
    return "\n".join(kept) + ("\n" if kept else "")


def inspect_comfy_folder(raw: str) -> dict[str, Any]:
    path = Path(config.resolve_path(config._validate_local_dir(raw, "comfy_dir"))).resolve()
    if path == path.parent or (path.exists() and not path.is_dir()):
        raise ValueError("Choose a dedicated ComfyUI folder")
    ancestor = next(p for p in (path, *path.parents) if p.exists())
    try:
        with tempfile.TemporaryFile(dir=str(ancestor)):
            pass
    except OSError as exc:
        raise ValueError("Choose a writable folder") from exc
    nodes = path / "comfy_extras" / "nodes_qwen.py"
    source = nodes.read_text("utf-8", errors="ignore") if nodes.is_file() else ""
    python = config.resolve_comfy_python(
        str(path),
        use_override=path == Path(config.comfy_dir()).resolve(),
        allow_app_fallback=False,
    )
    installed = (path / "main.py").is_file()
    return {
        "path": str(path),
        "free_gb": round(shutil.disk_usage(ancestor).free / 1024**3, 1),
        "installed": installed,
        "occupied": path.exists() and any(path.iterdir()),
        "python_ok": is_python_home_valid(python),
        "has_nodes": all(name in source for name in ("TextEncodeQwenImage21", "QwenImage21Cache")),
    }


def _has_running_process_in_dir(target_dir: Path, *, kind: str) -> bool:
    try:
        import psutil
    except ImportError:
        return False
    norm_root = os.path.normcase(os.path.abspath(str(target_dir)))
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if kind == "comfy" and not name.startswith("python"):
                continue
            if kind == "llm" and name != "llama-server.exe":
                continue
            args = proc.info.get("cmdline") or []
            matched = False
            for arg in args:
                if isinstance(arg, str) and os.path.isabs(arg):
                    try:
                        if os.path.commonpath([os.path.normcase(os.path.abspath(arg)), norm_root]) == norm_root:
                            matched = True
                            break
                    except (ValueError, OSError):
                        pass
            if not matched:
                try:
                    exe = proc.exe()
                    if isinstance(exe, str) and os.path.commonpath([os.path.normcase(os.path.abspath(exe)), norm_root]) == norm_root:
                        matched = True
                except Exception:
                    pass
            if not matched:
                try:
                    cwd = proc.cwd()
                    if isinstance(cwd, str) and os.path.commonpath([os.path.normcase(os.path.abspath(cwd)), norm_root]) == norm_root:
                        matched = True
                except Exception:
                    pass
            if matched:
                return True
        except Exception:
            continue
    return False


class EnvInstaller:
    """Thread-safe manager for ComfyUI and llama.cpp installation."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._emitter: Callable[[str, dict[str, Any]], None] | None = None
        self._gpu_cache: tuple[float, dict[str, Any]] | None = None
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancels: dict[str, threading.Event] = {}
        self._procs: dict[str, subprocess.Popen[str] | None] = {}
        self._threads: dict[str, threading.Thread | None] = {}
        self._job_gens: dict[str, int] = {}
        self._last_emit: dict[str, float] = {}

    def set_emitter(self, fn: Callable[[str, dict[str, Any]], None] | None) -> None:
        with self._lock:
            self._emitter = fn

    def _emit(self, target: str, force: bool = False) -> None:
        with self._lock:
            fn = self._emitter
            job = dict(self._jobs[target]) if target in self._jobs else None
            now = time.monotonic()
            if not force and (now - self._last_emit.get(target, 0.0)) < _EMIT_INTERVAL_S:
                return
            self._last_emit[target] = now
        if fn and job:
            try:
                fn("env_install", job)
            except Exception:
                pass

    def detect_gpu(self, force: bool = False) -> dict[str, Any]:
        with self._lock:
            cached = self._gpu_cache
        if not force and cached is not None:
            if (time.monotonic() - cached[0]) < 30.0:
                return dict(cached[1])
            try:
                from fs.core.models_manager import is_any_transfer_active

                if is_any_transfer_active():
                    return dict(cached[1])
            except Exception:
                pass
        try:
            out = subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.total,driver_version",
                    "--format=csv,noheader,nounits",
                ],
                timeout=4.0,
                creationflags=_NO_WINDOW,
                text=True,
                stderr=subprocess.DEVNULL,
                env=config.sanitized_subprocess_env(),
            )
            info = parse_nvidia_smi_output(out)
        except Exception:
            info = parse_nvidia_smi_output("")
        with self._lock:
            self._gpu_cache = (time.monotonic(), dict(info))
        return info

    def is_installing(self, target: str) -> bool:
        with self._lock:
            return self._jobs.get(target, {}).get("status") == "running"

    def installing_at(self, path: str) -> bool:
        with self._lock:
            job = self._jobs.get("comfy", {})
            target_dir = job.get("target_dir")
            return job.get("status") == "running" and bool(target_dir) and Path(target_dir).resolve() == Path(path).resolve()

    def comfy_download_target(self) -> bool:
        """An explicitly selected installation can receive weights even if setup failed."""
        with self._lock:
            job = self._jobs.get("comfy") or {}
            target_dir = job.get("target_dir")
            return (
                job.get("status") in ("running", "error")
                and bool(target_dir)
                and Path(target_dir).resolve() == Path(config.comfy_dir()).resolve()
            )

    def get_env_status(self) -> dict[str, Any]:
        gpu = self.detect_gpu()
        uv_path = find_uv()
        cdir = config.comfy_dir()
        ldir = config.llm_dir()
        c_path = Path(cdir) if cdir else None
        l_path = Path(ldir) if ldir else None

        comfy_installed = bool(c_path and (c_path / "main.py").is_file())
        comfy_py = config.resolve_comfy_python(cdir) if cdir else ""
        comfy_py_ok = is_python_home_valid(comfy_py)
        qwen_nodes_file = (c_path / "comfy_extras" / "nodes_qwen.py") if c_path else None
        has_qwen21 = False
        if qwen_nodes_file and qwen_nodes_file.is_file():
            try:
                has_qwen21 = "TextEncodeQwenImage21" in qwen_nodes_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                has_qwen21 = False

        llm_installed = bool(l_path and (l_path / "llama-server.exe").is_file())

        with self._lock:
            jobs = {
                "comfy": dict(self._jobs["comfy"]) if "comfy" in self._jobs else None,
                "llm": dict(self._jobs["llm"]) if "llm" in self._jobs else None,
            }

        return {
            "gpu": gpu,
            "comfy_download_target": self.comfy_download_target(),
            "uv": {"found": bool(uv_path), "path": uv_path or ""},
            "comfy": {
                "dir": cdir,
                "installed": comfy_installed,
                "python": comfy_py,
                "python_ok": comfy_py_ok,
                "has_qwen21": has_qwen21,
            },
            "llm": {
                "dir": ldir,
                "installed": llm_installed,
            },
            "jobs": jobs,
        }

    def _update_job(
        self,
        target: str,
        *,
        force_emit: bool = False,
        job_gen: int = 0,
        **fields: Any,
    ) -> None:
        with self._lock:
            if job_gen and self._job_gens.get(target, 0) != job_gen:
                return
            job = self._jobs.get(target)
            if not job:
                return
            job.update(fields)
            job["updated_at"] = time.time()
        self._emit(target, force=force_emit)

    def _run_uv_command(
        self,
        target: str,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str],
        cancel_ev: threading.Event,
        pct_start: float,
        pct_end: float,
        job_gen: int = 0,
    ) -> None:
        if cancel_ev.is_set():
            raise InterruptedError("Cancelled")

        clean_env = {
            k: v
            for k, v in env.items()
            if k not in config._SENSITIVE_SUBPROC_ENV_KEYS
        }
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=clean_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_NO_WINDOW | _BELOW_NORMAL_PRIORITY,
        )
        with self._lock:
            self._procs[target] = proc

        lines_seen = 0
        last_line = ""
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                if cancel_ev.is_set():
                    _kill_proc_tree(proc)
                    raise InterruptedError("Cancelled")
                line = raw.strip()
                if line:
                    lines_seen += 1
                    last_line = line[:140]
                    # Gentle asymptotic progress inside the step range
                    frac = min(0.95, lines_seen / (lines_seen + 25.0))
                    pct = pct_start + (pct_end - pct_start) * frac
                    self._update_job(target, job_gen=job_gen, pct=round(pct, 1), detail=last_line)
            rc = proc.wait()
        finally:
            if proc.poll() is None:
                _kill_proc_tree(proc)
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            with self._lock:
                if self._procs.get(target) is proc:
                    self._procs[target] = None

        if cancel_ev.is_set():
            raise InterruptedError("Cancelled")
        if rc != 0:
            raise RuntimeError(f"Command failed (exit {rc}): {last_line or cmd[0]}")

    def start_comfy_install(
        self,
        target_dir: str | None = None,
        cuda_tag: str | None = None,
        comfy_tag: str | None = None,
    ) -> dict[str, Any]:
        uv_path = find_uv()
        if not uv_path:
            raise RuntimeError("uv.exe not found — reinstall NoFrame Studio or install uv first")

        resolved_dir = config.resolve_path(
            config._validate_local_dir(target_dir, "comfy_dir") if target_dir and target_dir.strip() else config.comfy_dir()
        )
        if not resolved_dir:
            raise ValueError("Invalid comfy_dir")

        _check_free_space(Path(resolved_dir), _MIN_COMFY_FREE_BYTES)

        gpu = self.detect_gpu()
        tag = (cuda_tag or gpu.get("recommended_torch_cuda") or "cu124").strip().lower()
        if tag not in _ALLOWED_CUDA_TAGS:
            raise ValueError(f"Unsupported cuda_tag: {tag}")

        raw_ctag = (comfy_tag or "").strip()
        if not raw_ctag:
            resolved_comfy_tag = PINNED_COMFY_TAG
        elif raw_ctag.lower() == "latest":
            resolved_comfy_tag = "latest"
        elif _TAG_NAME_RX.fullmatch(raw_ctag):
            resolved_comfy_tag = raw_ctag
        else:
            raise ValueError(f"Unsupported comfy_tag: {raw_ctag}")

        try:
            q_url = config.comfy_url().rstrip("/") + "/queue"
            with comfy.open_url(q_url, timeout=1.0) as resp:
                if getattr(resp, "status", 0) == 200:
                    raise InstallConflictError(
                        "ComfyUI is currently running — stop it first before reinstalling or updating."
                    )
        except InstallConflictError:
            raise
        except Exception:
            pass
        if _has_running_process_in_dir(Path(resolved_dir), kind="comfy"):
            raise InstallConflictError(
                "ComfyUI process from the target folder is currently running — stop it first before reinstalling or updating."
            )

        with self._lock:
            cur = self._jobs.get("comfy")
            prev_t = self._threads.get("comfy")
            if (cur and cur.get("status") == "running") or (prev_t is not None and prev_t.is_alive()):
                raise InstallConflictError("ComfyUI installation is already running")
            prev_comfy_dir = ""
            prev_comfy_python = ""
            if Path(resolved_dir) != Path(config.comfy_dir()):
                if is_group_busy("comfy"):
                    raise InstallConflictError("Finish or pause downloads before changing the ComfyUI folder.")
                prev_comfy_dir = config.comfy_dir()
                prev_comfy_python = config.comfy_python()
                config.save_app_config({"comfy_dir": resolved_dir, "comfy_python": ""})
            cancel_ev = threading.Event()
            self._cancels["comfy"] = cancel_ev
            gen = self._job_gens.get("comfy", 0) + 1
            self._job_gens["comfy"] = gen
            job = {
                "target": "comfy",
                "status": "running",
                "phase": "Starting…",
                "detail": resolved_dir,
                "pct": 0.0,
                "target_dir": resolved_dir,
                "cuda_tag": tag,
                "comfy_tag": resolved_comfy_tag,
                "error": "",
                "started_at": time.time(),
                "updated_at": time.time(),
            }
            self._jobs["comfy"] = job

        _COORD.mark_env_job_queued("comfy")
        self._emit("comfy", force=True)
        t = threading.Thread(
            target=self._run_comfy_install,
            args=(uv_path, Path(resolved_dir), tag, cancel_ev, gen, resolved_comfy_tag),
            kwargs={"prev_comfy_dir": prev_comfy_dir, "prev_comfy_python": prev_comfy_python},
            daemon=True,
            name="fs-install-comfy",
        )
        with self._lock:
            self._threads["comfy"] = t
        try:
            t.start()
        except BaseException:
            _COORD.mark_env_job_finished("comfy")
            raise
        return dict(job)

    def _run_comfy_install(
        self,
        uv_path: str,
        dest: Path,
        cuda_tag: str,
        cancel_ev: threading.Event,
        job_gen: int = 0,
        comfy_tag: str | None = None,
        *,
        prev_comfy_dir: str = "",
        prev_comfy_python: str = "",
    ) -> None:
        _set_current_thread_below_normal()
        cache_dir = dest / "_install_cache"
        slot_acquired = False
        try:
            _COORD.acquire_env_execution_slot(
                "comfy",
                cancel_ev,
                on_waiting=lambda msg: self._update_job("comfy", force_emit=True, job_gen=job_gen, phase=msg, pct=0.0),
            )
            slot_acquired = True
            req_tag = (comfy_tag or "").strip() or PINNED_COMFY_TAG
            tag_label = PINNED_COMFY_TAG
            if req_tag.lower() == "latest":
                self._update_job(
                    "comfy",
                    force_emit=True,
                    job_gen=job_gen,
                    phase="Fetching latest ComfyUI release",
                    pct=2.0,
                    detail="Querying GitHub…",
                )
                try:
                    rel = _http_get_json(
                        "https://api.github.com/repos/Comfy-Org/ComfyUI/releases/latest",
                        timeout=15.0,
                        cancel_ev=cancel_ev,
                    )
                    tag_name = str(rel.get("tag_name") or "").strip()
                    if tag_name and _TAG_NAME_RX.fullmatch(tag_name):
                        tag_label = tag_name
                except InterruptedError:
                    raise
                except Exception:
                    tag_label = PINNED_COMFY_TAG
            else:
                tag_label = req_tag
            zip_url = f"https://github.com/Comfy-Org/ComfyUI/archive/refs/tags/{tag_label}.zip"

            zip_path = cache_dir / f"comfyui-{tag_label}.zip"
            self._update_job("comfy", force_emit=True, job_gen=job_gen, phase=f"Downloading ComfyUI ({tag_label})", pct=5.0, detail=zip_url)
            _download_file_resumable(
                zip_url,
                zip_path,
                lambda dl, tot: self._update_job(
                    "comfy",
                    job_gen=job_gen,
                    pct=round(5.0 + (15.0 * dl / tot) if tot > 0 else 12.0, 1),
                    detail=f"{dl / (1024 * 1024):.1f} MB" + (f" / {tot / (1024 * 1024):.1f} MB" if tot > 0 else ""),
                ),
                cancel_ev,
            )

            self._update_job("comfy", force_emit=True, job_gen=job_gen, phase="Extracting ComfyUI", pct=22.0, detail=str(dest))
            staging_dir = cache_dir / f"_staging_{uuid.uuid4().hex[:8]}"
            try:
                staging_dir.mkdir(parents=True, exist_ok=True)
                safe_extract_zip(zip_path, staging_dir, strip_top_dir=True, cancel_ev=cancel_ev)
                if not (staging_dir / "main.py").is_file():
                    raise RuntimeError("main.py was not found after extracting ComfyUI archive")
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copytree(staging_dir, dest, dirs_exist_ok=True)
            finally:
                shutil.rmtree(staging_dir, ignore_errors=True)

            venv_dir = dest / ".venv"
            venv_py = venv_dir / "Scripts" / "python.exe"
            env = dict(os.environ)
            env["UV_PYTHON_INSTALL_DIR"] = str(dest / ".python")
            env["UV_PYTHON_PREFERENCE"] = "only-managed"
            env.setdefault("UV_CONCURRENT_DOWNLOADS", "4")
            env.setdefault("UV_CONCURRENT_INSTALLS", "2")
            env.setdefault("UV_CONCURRENT_BUILDS", "2")

            self._update_job("comfy", force_emit=True, job_gen=job_gen, phase="Creating Python 3.12 venv", pct=30.0, detail=str(venv_dir))
            if not _is_venv_python_healthy(venv_py):
                if venv_dir.exists():
                    try:
                        shutil.rmtree(venv_dir)
                    except PermissionError as exc:
                        raise RuntimeError(
                            f"Cannot remove broken venv {venv_dir} (stop ComfyUI or close processes using it): {exc}"
                        ) from exc
                self._run_uv_command(
                    "comfy",
                    [uv_path, "venv", str(venv_dir), "--python", "3.12", "--seed", "--python-preference", "only-managed"],
                    dest,
                    env,
                    cancel_ev,
                    30.0,
                    40.0,
                    job_gen=job_gen,
                )

            existing_torch = ""
            if venv_py.is_file():
                try:
                    existing_torch = subprocess.check_output(
                        [str(venv_py), "-c", "import torch; print(torch.__version__)"],
                        timeout=10.0,
                        creationflags=_NO_WINDOW,
                        text=True,
                        stderr=subprocess.DEVNULL,
                        env=config.sanitized_subprocess_env(),
                    ).strip()
                except Exception:
                    existing_torch = ""

            if cuda_tag != "cpu" and f"+{cuda_tag}" in existing_torch:
                self._update_job(
                    "comfy",
                    force_emit=True,
                    job_gen=job_gen,
                    phase=f"PyTorch ({cuda_tag}) ready",
                    pct=75.0,
                    detail=f"PyTorch already matches {cuda_tag} ({existing_torch})",
                )
            else:
                whl_url = f"https://download.pytorch.org/whl/{cuda_tag}"
                self._update_job("comfy", force_emit=True, job_gen=job_gen, phase=f"Installing PyTorch ({cuda_tag})", pct=40.0, detail="This may take a few minutes…")
                torch_cmd = [
                    uv_path,
                    "pip",
                    "install",
                    "--python",
                    str(venv_py),
                ]
                if existing_torch:
                    torch_cmd.extend([
                        "--reinstall-package", "torch",
                        "--reinstall-package", "torchvision",
                        "--reinstall-package", "torchaudio",
                    ])
                torch_cmd.extend([
                    "torch",
                    "torchvision",
                    "torchaudio",
                    "--index-url",
                    whl_url,
                ])
                self._run_uv_command(
                    "comfy",
                    torch_cmd,
                    dest,
                    env,
                    cancel_ev,
                    40.0,
                    75.0,
                    job_gen=job_gen,
                )

            req_file = dest / "requirements.txt"
            if req_file.is_file():
                self._update_job("comfy", force_emit=True, job_gen=job_gen, phase="Installing ComfyUI requirements", pct=75.0, detail="requirements.txt")
                filtered_req = cache_dir / "comfy_requirements_no_torch.txt"
                filtered_req.parent.mkdir(parents=True, exist_ok=True)
                filtered_req.write_text(
                    filter_requirements_without_torch(req_file.read_text(encoding="utf-8", errors="replace")),
                    encoding="utf-8",
                )
                self._run_uv_command(
                    "comfy",
                    [uv_path, "pip", "install", "--python", str(venv_py), "-r", str(filtered_req)],
                    dest,
                    env,
                    cancel_ev,
                    75.0,
                    95.0,
                    job_gen=job_gen,
                )

            self._update_job("comfy", force_emit=True, job_gen=job_gen, phase="Finalizing configuration", pct=96.0, detail="Saving app_config.json")
            config.save_app_config({"comfy_dir": str(dest), "comfy_python": ""})
            shutil.rmtree(cache_dir, ignore_errors=True)
            self._update_job("comfy", force_emit=True, job_gen=job_gen, status="done", phase="ComfyUI installed", pct=100.0, detail=str(dest))
        except InterruptedError:
            if prev_comfy_dir and not (dest / "main.py").is_file() and Path(config.comfy_dir()) == dest:
                try:
                    config.save_app_config({"comfy_dir": prev_comfy_dir, "comfy_python": prev_comfy_python})
                except Exception:
                    pass
                try:
                    from fs.core import models_manager as _mm
                    _mm.get_downloader().cancel_queued_for_dir(str(dest))
                except Exception:
                    pass
            self._update_job("comfy", force_emit=True, job_gen=job_gen, status="cancelled", phase="Cancelled", detail="Installation cancelled")
        except Exception as exc:
            if prev_comfy_dir and not (dest / "main.py").is_file() and Path(config.comfy_dir()) == dest:
                try:
                    config.save_app_config({"comfy_dir": prev_comfy_dir, "comfy_python": prev_comfy_python})
                except Exception:
                    pass
                try:
                    from fs.core import models_manager as _mm
                    _mm.get_downloader().cancel_queued_for_dir(str(dest))
                except Exception:
                    pass
            self._update_job("comfy", force_emit=True, job_gen=job_gen, status="error", phase="Failed", error=str(exc), detail=str(exc))
        finally:
            if slot_acquired:
                _COORD.release_env_execution_slot("comfy")
            _COORD.mark_env_job_finished("comfy")

    def start_llm_install(self, target_dir: str | None = None, backend: str | None = None, *, with_models: bool = False) -> dict[str, Any]:
        resolved_dir = config.resolve_path(
            config._validate_local_dir(target_dir, "llm_dir") if target_dir and target_dir.strip() else config.llm_dir()
        )
        if not resolved_dir:
            raise ValueError("Invalid llm_dir")

        _check_free_space(Path(resolved_dir), 512 * 1024 * 1024)

        gpu = self.detect_gpu()
        be = (backend or gpu.get("recommended_llama_backend") or "cpu").strip().lower()
        if be not in _ALLOWED_LLM_BACKENDS:
            raise ValueError(f"Unsupported backend: {be}")

        try:
            m_url = config.llm_url().rstrip("/") + "/v1/models"
            req = urllib.request.Request(m_url, headers=comfy.llm_auth_headers(m_url))
            with comfy.open_url(req, timeout=1.5) as resp:
                if 200 <= getattr(resp, "status", 0) < 400:
                    raise InstallConflictError("LLM server is currently running; stop it before updating")
        except InstallConflictError:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 503:
                raise InstallConflictError("LLM server is currently loading a model; stop it before updating")
        except Exception:
            pass
        if _has_running_process_in_dir(Path(resolved_dir), kind="llm"):
            raise InstallConflictError("LLM server process from the target folder is currently running; stop it before updating")

        with self._lock:
            cur = self._jobs.get("llm")
            prev_t = self._threads.get("llm")
            if (cur and cur.get("status") == "running") or (prev_t is not None and prev_t.is_alive()):
                raise InstallConflictError("llama.cpp installation is already running")
            prev_llm_dir = ""
            if Path(resolved_dir) != Path(config.llm_dir()):
                if is_group_busy("llm"):
                    raise InstallConflictError("Finish or pause downloads before changing the llama.cpp folder.")
                prev_llm_dir = config.llm_dir()
                config.save_app_config({"llm_dir": resolved_dir})
            cancel_ev = threading.Event()
            self._cancels["llm"] = cancel_ev
            gen = self._job_gens.get("llm", 0) + 1
            self._job_gens["llm"] = gen
            job = {
                "target": "llm",
                "status": "running",
                "phase": "Starting…",
                "detail": resolved_dir,
                "pct": 0.0,
                "target_dir": resolved_dir,
                "backend": be,
                "error": "",
                "started_at": time.time(),
                "updated_at": time.time(),
            }
            self._jobs["llm"] = job

        if not with_models:
            _COORD.mark_env_job_queued("llm")
        self._emit("llm", force=True)
        t = threading.Thread(
            target=self._run_llm_install,
            args=(Path(resolved_dir), be, cancel_ev, gen, with_models),
            kwargs={"prev_llm_dir": prev_llm_dir},
            daemon=True,
            name="fs-install-llm",
        )
        with self._lock:
            self._threads["llm"] = t
        try:
            t.start()
        except BaseException:
            _COORD.mark_env_job_finished("llm")
            raise
        return dict(job)

    def _run_llm_install(
        self,
        dest: Path,
        backend: str,
        cancel_ev: threading.Event,
        job_gen: int = 0,
        with_models: bool = False,
        *,
        prev_llm_dir: str = "",
    ) -> None:
        _set_current_thread_below_normal()
        cache_dir = dest / "_install_cache"
        slot_acquired = False
        try:
            if with_models:
                self._update_job("llm", force_emit=True, job_gen=job_gen, phase="Waiting for image downloads")
                while is_group_busy("comfy"):
                    if cancel_ev.wait(0.5):
                        raise InterruptedError("Cancelled")
                if cancel_ev.is_set():
                    raise InterruptedError("Cancelled")
                if Path(config.llm_dir()) != dest:
                    raise RuntimeError("Enhancer folder changed. Start installation again.")
                _COORD.mark_env_job_queued("llm")
            _COORD.acquire_env_execution_slot(
                "llm",
                cancel_ev,
                on_waiting=lambda msg: self._update_job("llm", force_emit=True, job_gen=job_gen, phase=msg, pct=0.0),
            )
            slot_acquired = True
            self._update_job("llm", force_emit=True, job_gen=job_gen, phase="Fetching latest llama.cpp release", pct=3.0, detail="Querying GitHub…")
            rels = _http_get_json_any(
                "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10",
                timeout=20.0,
                cancel_ev=cancel_ev,
            )
            if not isinstance(rels, list):
                rels = [rels] if isinstance(rels, dict) else []
            tag_name, selected = select_llama_release_from_list(rels, backend)
            if not selected:
                raise RuntimeError(f"No matching Windows x64 llama.cpp release assets found for backend={backend}")

            total_assets = len(selected)
            downloaded_zips: list[Path] = []
            for idx, asset in enumerate(selected):
                raw_name = str(asset.get("name") or f"llama_{idx}.zip")
                name = _safe_asset_filename(raw_name)
                url = str(asset.get("browser_download_url") or "")
                zip_path = cache_dir / name
                base_pct = 10.0 + (70.0 * idx / total_assets)
                span_pct = 70.0 / total_assets
                phase_lbl = f"Downloading {tag_name or 'llama.cpp'} ({name})"
                self._update_job("llm", force_emit=True, job_gen=job_gen, phase=phase_lbl, pct=round(base_pct, 1), detail=name)
                _download_file_resumable(
                    url,
                    zip_path,
                    lambda dl, tot, b=base_pct, s=span_pct, n=name: self._update_job(
                        "llm",
                        job_gen=job_gen,
                        pct=round(b + (s * dl / tot) if tot > 0 else b + s * 0.5, 1),
                        detail=f"{n}: {dl / (1024 * 1024):.1f} MB" + (f" / {tot / (1024 * 1024):.1f} MB" if tot > 0 else ""),
                    ),
                    cancel_ev,
                )
                downloaded_zips.append(zip_path)

            staging_dir = cache_dir / f"_staging_{uuid.uuid4().hex[:8]}"
            try:
                staging_dir.mkdir(parents=True, exist_ok=True)
                for idx, zip_path in enumerate(downloaded_zips):
                    pct = 80.0 + (14.0 * idx / max(1, len(downloaded_zips)))
                    self._update_job("llm", force_emit=True, job_gen=job_gen, phase=f"Extracting {zip_path.name}", pct=round(pct, 1), detail=str(dest))
                    safe_extract_zip(zip_path, staging_dir, strip_top_dir=False, cancel_ev=cancel_ev)

                if not (staging_dir / "llama-server.exe").is_file():
                    raise RuntimeError("llama-server.exe was not found after extracting llama.cpp archive")

                dest.mkdir(parents=True, exist_ok=True)
                shutil.copytree(staging_dir, dest, dirs_exist_ok=True)
                # Remove stale backend DLLs not present in the new staging dir so CUDA->CPU switches stay clean.
                new_names = {p.name.lower() for p in staging_dir.iterdir() if p.is_file()}
                for pat in ("ggml-*.dll", "cudart64_*.dll", "cublas*.dll", "llama.dll"):
                    for old_dll in dest.glob(pat):
                        if old_dll.name.lower() in new_names:
                            continue
                        try:
                            old_dll.unlink(missing_ok=True)
                        except OSError:
                            pass
            finally:
                shutil.rmtree(staging_dir, ignore_errors=True)

            self._update_job("llm", force_emit=True, job_gen=job_gen, phase="Finalizing configuration", pct=96.0, detail="Saving app_config.json")
            config.save_app_config({"llm_dir": str(dest)})
            shutil.rmtree(cache_dir, ignore_errors=True)
            if with_models and not cancel_ev.is_set():
                get_downloader().enqueue_pack("llm", require_engine=True)
            self._update_job("llm", force_emit=True, job_gen=job_gen, status="done", phase="llama.cpp installed", pct=100.0, detail=str(dest))
        except InterruptedError:
            if prev_llm_dir and not (dest / "llama-server.exe").is_file() and Path(config.llm_dir()) == dest:
                try:
                    config.save_app_config({"llm_dir": prev_llm_dir})
                except Exception:
                    pass
            self._update_job("llm", force_emit=True, job_gen=job_gen, status="cancelled", phase="Cancelled", detail="Installation cancelled")
        except Exception as exc:
            if prev_llm_dir and not (dest / "llama-server.exe").is_file() and Path(config.llm_dir()) == dest:
                try:
                    config.save_app_config({"llm_dir": prev_llm_dir})
                except Exception:
                    pass
            self._update_job("llm", force_emit=True, job_gen=job_gen, status="error", phase="Failed", error=str(exc), detail=str(exc))
        finally:
            if slot_acquired:
                _COORD.release_env_execution_slot("llm")
            _COORD.mark_env_job_finished("llm")

    def cancel_install(self, target: str) -> dict[str, Any] | None:
        key = str(target or "").strip().lower()
        resp_to_close = None
        proc_to_kill = None
        main_proc = None
        finished_early = False
        with self._lock:
            job = self._jobs.get(key)
            if not job:
                return None
            ev = self._cancels.get(key)
            if ev:
                ev.set()
                with _ACTIVE_RESPS_LOCK:
                    resp_to_close = _ACTIVE_RESPS_BY_EVENT.pop(id(ev), None)
                    proc_to_kill = _ACTIVE_PROCS_BY_EVENT.pop(id(ev), None)
            main_proc = self._procs.get(key)
            if job.get("status") == "running":
                t = self._threads.get(key)
                if t is not None and t.is_alive():
                    job["phase"] = "Cancelling…"
                else:
                    job["status"] = "cancelled"
                    job["phase"] = "Cancelled"
                    finished_early = True
                job["updated_at"] = time.time()
            snap = dict(job)
        if main_proc and main_proc.poll() is None:
            _kill_proc_tree(main_proc)
        if resp_to_close is not None:
            _close_response_soft(resp_to_close)
        if proc_to_kill is not None:
            _terminate_proc_soft(proc_to_kill)
        if finished_early:
            _COORD.mark_env_job_finished(key)
        self._emit(key, force=True)
        return snap


_INSTALLER: EnvInstaller | None = None
_INSTALLER_LOCK = threading.Lock()


def get_installer() -> EnvInstaller:
    global _INSTALLER
    with _INSTALLER_LOCK:
        if _INSTALLER is None:
            _INSTALLER = EnvInstaller()
        return _INSTALLER


def apply_recommended_vram_profile(config_path: Path | None = None) -> str:
    """Detect GPU VRAM and write the recommended `vram_profile` into app_config.json."""
    target = config_path or config.APP_CONFIG_PATH
    if not target.is_file():
        return "8gb"
    try:
        gpu = get_installer().detect_gpu(force=True)
        profile = str(gpu.get("recommended_vram_profile") or "8gb")
        if profile not in config.VRAM_PROFILES:
            profile = "8gb"
        patch: dict[str, Any] = {"vram_profile": profile}
        try:
            vram_mb = int(gpu.get("vram_mb") or 0)
        except (TypeError, ValueError):
            vram_mb = 0
        if gpu.get("found") and 0 < vram_mb < 6500:
            patch["auto_start_llm"] = False
        if target == config.APP_CONFIG_PATH:
            config.save_app_config(patch)
            config.reload_config()
        else:
            data = config._read_json(target)
            data.update(patch)
            config._atomic_write_json(target, data)
        return profile
    except Exception:
        return "8gb"
