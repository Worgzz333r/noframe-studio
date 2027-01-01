# -*- coding: utf-8 -*-
"""Isolated live GPU & sidecar smoke test for NoFrame Studio (manual / Dev Panel).

Runs a temporary NoFrame Studio FastAPI instance on a free localhost port with
isolated FS_OUTPUT_DIR and FS_JOBS_FILE so real user history and queue state
are never touched. Prints explicit [PASS], [SKIP], and [FAIL] lines.
"""
from __future__ import annotations

import argparse
import io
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
from datetime import datetime
from pathlib import Path
from typing import Any

import psutil
from PIL import Image, ImageDraw

ROOT_DIR = Path(__file__).resolve().parents[1]
ALL_FAMILIES = ("qwen21", "flux2_klein", "z_image_turbo")


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_png_bytes(width: int, height: int, *, mask: bool = False) -> bytes:
    if mask:
        img = Image.new("RGB", (width, height), (0, 0, 0))
        draw = ImageDraw.Draw(img)
        pad_x = max(8, width // 4)
        pad_y = max(8, height // 4)
        draw.rectangle([pad_x, pad_y, width - pad_x, height - pad_y], fill=(255, 255, 255))
    else:
        img = Image.new("RGB", (width, height), (48, 62, 78))
        draw = ImageDraw.Draw(img)
        draw.ellipse([width // 4, height // 4, 3 * width // 4, 3 * height // 4], fill=(210, 82, 68))
        draw.rectangle([width // 8, 3 * height // 4, 7 * width // 8, height - width // 16], fill=(120, 92, 64))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _encode_multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    boundary = f"----NoFrameSmoke{secrets.token_hex(8)}"
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        parts.append(str(v).encode("utf-8"))
        parts.append(b"\r\n")
    for k, (fname, data, ctype) in files.items():
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(f'Content-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'.encode("utf-8"))
        parts.append(f"Content-Type: {ctype}\r\n\r\n".encode("utf-8"))
        parts.append(data)
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class _SmokeRunner:
    def __init__(self, base_url: str, token: str, timeout_s: float) -> None:
        self.base_url = base_url
        self.token = token
        self.timeout_s = timeout_s
        self.results: list[dict[str, Any]] = []
        self.generated_ids: list[str] = []

    def record(self, status: str, name: str, detail: str = "") -> None:
        self.results.append({"status": status, "name": name, "detail": detail})
        suffix = f" — {detail}" if detail else ""
        print(f"[{_ts()}] [{status}] {name}{suffix}", flush=True)

    def req(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs: dict[str, str] = {}
        if method.upper() in ("POST", "PUT", "DELETE", "PATCH"):
            hdrs["Origin"] = self.base_url
        if headers:
            hdrs.update(headers)
        data = raw_body
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        elif content_type:
            hdrs["Content-Type"] = content_type
        r = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=hdrs, method=method.upper())
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as exc:
            return int(exc.code), ({k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}), exc.read()

    def get_json(self, path: str, *, timeout: float = 20.0) -> tuple[int, Any]:
        st, _h, body = self.req("GET", path, timeout=timeout)
        try:
            return st, json.loads(body.decode("utf-8"))
        except Exception:
            return st, body.decode("utf-8", errors="replace")

    def post_json(self, path: str, payload: dict[str, Any], *, timeout: float = 60.0) -> tuple[int, Any]:
        st, _h, body = self.req("POST", path, json_body=payload, timeout=timeout)
        try:
            return st, json.loads(body.decode("utf-8"))
        except Exception:
            return st, body.decode("utf-8", errors="replace")

    def wait_for_job(self, job_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + self.timeout_s
        while time.monotonic() < deadline:
            st, q = self.get_json("/api/queue", timeout=10.0)
            if st != 200 or not isinstance(q, dict):
                time.sleep(0.5)
                continue
            last_done = q.get("last_done") or {}
            if last_done.get("job_id") == job_id:
                return {"ok": True, "gen_id": last_done.get("gen_id"), "queue": q}
            cur = q.get("current_job") or {}
            waiting = q.get("items") or []
            still_present = (cur.get("job_id") == job_id) or any(w.get("job_id") == job_id for w in waiting)
            if not still_present:
                last_err_obj = q.get("last_error") or {}
                last_err = (
                    str(last_err_obj.get("error") or "")
                    if isinstance(last_err_obj, dict)
                    else str(last_err_obj)
                )
                return {"ok": False, "error": last_err or "job disappeared without completion"}
            time.sleep(0.75)
        return {"ok": False, "error": f"timeout after {self.timeout_s:.0f}s"}

    def verify_output_image(self, gen_id: str, expected_size: tuple[int, int] | None = None) -> tuple[bool, str]:
        st, _h, img_bytes = self.req("GET", f"/media/history/{gen_id}/out", timeout=20.0)
        if st != 200:
            return False, f"media HTTP {st}"
        try:
            with Image.open(io.BytesIO(img_bytes)) as im:
                im.load()
                if im.width < 64 or im.height < 64:
                    return False, f"image too small: {im.size}"
                if expected_size and im.size != expected_size:
                    return False, f"unexpected size {im.size} != {expected_size}"
                extrema = im.convert("RGB").getextrema()
                if all(lo == hi for lo, hi in extrema):
                    return False, "output image is a flat solid color"
                return True, f"{im.width}x{im.height} ({len(img_bytes) // 1024} KB)"
        except Exception as exc:
            return False, f"invalid image: {exc}"

    def run_generation_check(
        self,
        label: str,
        params: dict[str, Any],
        *,
        files: dict[str, tuple[str, bytes, str]] | None = None,
        expected_size: tuple[int, int] | None = None,
    ) -> str | None:
        t0 = time.monotonic()
        body, ctype = _encode_multipart({"params": json.dumps(params)}, files or {})
        st, _h, raw = self.req("POST", "/api/generate", raw_body=body, content_type=ctype, timeout=30.0)
        if st != 200:
            self.record("FAIL", label, f"enqueue HTTP {st}: {raw.decode('utf-8', errors='replace')[:200]}")
            return None
        resp = json.loads(raw.decode("utf-8"))
        job_id = str(resp.get("job_id") or "")
        if not job_id:
            self.record("FAIL", label, f"missing job_id in response: {resp}")
            return None
        done = self.wait_for_job(job_id)
        if not done.get("ok"):
            self.record("FAIL", label, str(done.get("error") or "generation failed"))
            return None
        gen_id = str(done.get("gen_id") or "")
        if not gen_id:
            self.record("FAIL", label, "completed without gen_id")
            return None
        self.generated_ids.append(gen_id)
        ok, img_info = self.verify_output_image(gen_id, expected_size=expected_size)
        dt = time.monotonic() - t0
        if ok:
            self.record("PASS", label, f"{img_info} in {dt:.1f}s")
            return gen_id
        self.record("FAIL", label, img_info)
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Isolated live GPU & sidecar smoke test for NoFrame Studio.")
    parser.add_argument("--families", default="all", help="Comma-separated families (qwen21,flux2_klein,z_image_turbo) or 'all'")
    parser.add_argument("--skip-llm", action="store_true", help="Skip Qwen3-VL 4B sidecar checks")
    parser.add_argument("--skip-sam", action="store_true", help="Skip SAM 2.1 Smart Magic Wand checks")
    parser.add_argument("--skip-queue", action="store_true", help="Skip queue pause/stop-all and regenerate checks")
    parser.add_argument("--size", type=int, default=512, help="Square generation size in pixels (default: 512)")
    parser.add_argument("--steps", type=int, default=4, help="Sampling steps for smoke generations (default: 4)")
    parser.add_argument("--timeout", type=float, default=300.0, help="Per-job timeout in seconds (default: 300)")
    parser.add_argument("--allow-all-skip", action="store_true", help="Exit 0 even if every check was skipped")
    parser.add_argument("--json-report", type=Path, default=None, help="Optional path to write JSON summary report")
    args = parser.parse_args()

    if args.families.strip().lower() == "all":
        req_families = list(ALL_FAMILIES)
    else:
        req_families = [x.strip() for x in args.families.split(",") if x.strip()]
        invalid = [x for x in req_families if x not in ALL_FAMILIES]
        if invalid:
            print(f"[{_ts()}] [FAIL] Invalid --families value(s): {invalid}", file=sys.stderr, flush=True)
            return 1

    size = max(256, min(1024, (int(args.size) // 32) * 32))
    steps = max(1, min(30, int(args.steps)))

    port = _free_port()
    token = secrets.token_hex(16)
    base_url = f"http://127.0.0.1:{port}"
    tmp_dir = Path(tempfile.mkdtemp(prefix="fs_gpu_smoke_"))
    hist_dir = tmp_dir / "history"
    jobs_file = tmp_dir / "fs_jobs.json"
    hist_dir.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    for k in ("FS_DEV_TOOLS", "FS_TRAY_PORT"):
        env.pop(k, None)
    env.update(
        FS_PORT=str(port),
        FS_ALLOW_NO_TRAY="1",
        FS_NO_BROWSER="1",
        FS_NO_POPUP="1",
        FS_TRAY_TOKEN=token,
        FS_OUTPUT_DIR=str(hist_dir),
        FS_JOBS_FILE=str(jobs_file),
        PYTHONUTF8="1",
    )

    server_log = tmp_dir / "smoke_server.log"
    print(f"[{_ts()}] Starting isolated NoFrame Studio server on {base_url} (history={hist_dir})", flush=True)
    log_fh = open(server_log, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT_DIR / "app_comfy.py")],
        cwd=str(ROOT_DIR),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )

    runner = _SmokeRunner(base_url, token, timeout_s=float(args.timeout))
    comfy_online = False
    llm_online = False
    first_ready_model: dict[str, Any] | None = None

    try:
        # Wait for /api/health
        deadline = time.monotonic() + 30.0
        health_ok = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log_fh.flush()
                out = server_log.read_text(encoding="utf-8", errors="replace") if server_log.is_file() else ""
                runner.record("FAIL", "server_startup", f"exited early rc={proc.returncode}: {out[:300]}")
                return 1
            try:
                st, data = runner.get_json("/api/health", timeout=2.0)
                if st == 200 and isinstance(data, dict) and data.get("status") == "ok":
                    health_ok = True
                    break
            except Exception:
                time.sleep(0.2)
        if not health_ok:
            runner.record("FAIL", "server_startup", "did not respond on /api/health within 30s")
            return 1

        st_sys, sys_data = runner.get_json("/api/system/status", timeout=15.0)
        st_mod, mod_data = runner.get_json("/api/models", timeout=20.0)
        if st_sys == 200 and isinstance(sys_data, dict) and st_mod == 200 and isinstance(mod_data, dict):
            comfy_online = bool(sys_data.get("comfy_online"))
            llm_online = bool(sys_data.get("llm_online"))
            runner.record(
                "PASS",
                "server_health_preflight",
                f"comfy={'online' if comfy_online else 'offline'}, llm={'online' if llm_online else 'offline'}, gpu={sys_data.get('gpu_name') or 'unknown'}",
            )
        else:
            runner.record("FAIL", "server_health_preflight", f"status={st_sys} models={st_mod}")
            mod_data = {}

        models_list = list(mod_data.get("models") or []) if isinstance(mod_data, dict) else []
        synth_img = _make_png_bytes(size, size, mask=False)
        synth_mask = _make_png_bytes(size, size, mask=True)

        # Family generation checks
        for fam in req_families:
            if not comfy_online:
                runner.record("SKIP", f"{fam}_t2i", "ComfyUI offline")
                continue
            cand = next((m for m in models_list if m.get("family") == fam and m.get("ready")), None)
            if not cand:
                runner.record("SKIP", f"{fam}_t2i", "model family not installed/ready")
                continue
            if first_ready_model is None:
                first_ready_model = cand
            model_id = str(cand["id"])
            roles = list(cand.get("roles") or [])
            defaults = dict(cand.get("defaults") or {})
            cfg_val = float(defaults.get("cfg", 1.0))

            runner.run_generation_check(
                f"{fam}_t2i",
                {
                    "prompt": "minimal studio photo of a red apple on a wooden table",
                    "auto_enhance": False,
                    "model": model_id,
                    "aspect_ratio": "custom",
                    "custom_width": size,
                    "custom_height": size,
                    "steps": steps,
                    "cfg": cfg_val,
                    "seed": 42,
                },
                expected_size=(size, size),
            )

            if "edit" in roles:
                runner.run_generation_check(
                    f"{fam}_edit",
                    {
                        "prompt": "make the red apple bright green",
                        "auto_enhance": False,
                        "model": model_id,
                        "resolution": "original",
                        "steps": steps,
                        "cfg": cfg_val,
                        "denoise": 0.9,
                        "seed": 43,
                    },
                    files={"image": ("smoke.png", synth_img, "image/png")},
                    expected_size=(size, size),
                )

            if fam == "qwen21" and "edit" in roles:
                runner.run_generation_check(
                    "qwen21_masked_crop_edit",
                    {
                        "prompt": "turn the masked center area into a golden sphere",
                        "auto_enhance": False,
                        "model": model_id,
                        "resolution": "original",
                        "steps": steps,
                        "cfg": cfg_val,
                        "mask_crop": True,
                        "denoise": 0.95,
                        "seed": 44,
                    },
                    files={
                        "image": ("smoke.png", synth_img, "image/png"),
                        "mask": ("mask.png", synth_mask, "image/png"),
                    },
                    expected_size=(size, size),
                )

        # SAM 2.1 Smart Magic Wand
        if args.skip_sam:
            runner.record("SKIP", "sam_wand", "--skip-sam")
        else:
            st_w, w_data = runner.get_json("/api/wand/status", timeout=10.0)
            if st_w == 200 and isinstance(w_data, dict) and w_data.get("available"):
                t0 = time.monotonic()
                body, ctype = _encode_multipart(
                    {"image_key": "smoke_sam_1", "orig_w": str(size), "orig_h": str(size)},
                    {"image": ("smoke.png", synth_img, "image/png")},
                )
                st_enc, _h, raw_enc = runner.req("POST", "/api/wand/encode", raw_body=body, content_type=ctype, timeout=60.0)
                if st_enc != 200:
                    runner.record("FAIL", "sam_wand", f"encode HTTP {st_enc}: {raw_enc[:180]!r}")
                else:
                    st_seg, _h, raw_seg = runner.req(
                        "POST",
                        "/api/wand/segment",
                        json_body={
                            "image_key": "smoke_sam_1",
                            "points": [{"x": size / 2.0, "y": size / 2.0, "label": 1}],
                        },
                        timeout=30.0,
                    )
                    if st_seg == 200 and raw_seg.startswith(b"\x89PNG"):
                        runner.record("PASS", "sam_wand", f"mask PNG {len(raw_seg) // 1024} KB in {time.monotonic() - t0:.1f}s")
                    else:
                        runner.record("FAIL", "sam_wand", f"segment HTTP {st_seg} ({len(raw_seg)} bytes)")
            else:
                runner.record("SKIP", "sam_wand", "SAM 2.1 weights not available")

        # Qwen3-VL 4B sidecar
        if args.skip_llm:
            runner.record("SKIP", "llm_sidecar", "--skip-llm")
        elif not llm_online:
            runner.record("SKIP", "llm_sidecar", "Qwen3-VL sidecar offline")
        else:
            t0 = time.monotonic()
            body, ctype = _encode_multipart(
                {"params": json.dumps({"prompt": "red apple on wood table", "enhancer_mode": "balanced"})},
                {},
            )
            st_e, _h, raw_e = runner.req("POST", "/api/enhance", raw_body=body, content_type=ctype, timeout=90.0)
            if st_e == 200:
                ed = json.loads(raw_e.decode("utf-8"))
                out_txt = str(ed.get("final_prompt") or ed.get("prompt") or "").strip()
                if out_txt:
                    runner.record("PASS", "llm_enhance", f"{len(out_txt)} chars in {time.monotonic() - t0:.1f}s")
                else:
                    runner.record("FAIL", "llm_enhance", f"empty prompt returned: {ed}")
            else:
                runner.record("FAIL", "llm_enhance", f"HTTP {st_e}: {raw_e[:180]!r}")

            st_p, p_data = runner.post_json("/api/pills/autocomplete", {"label": "Warm sunset", "text": "", "tip": ""}, timeout=90.0)
            if st_p == 200 and isinstance(p_data, dict) and p_data.get("text"):
                runner.record("PASS", "llm_pill_autocomplete", f"ok ({len(str(p_data.get('text')))} chars)")
            else:
                runner.record("FAIL", "llm_pill_autocomplete", f"HTTP {st_p}: {str(p_data)[:180]}")

            st_s, s_data = runner.post_json(
                "/api/sliders/autocomplete",
                {"label": "Film grain", "tip": "", "min": 0, "max": 2, "step": 1, "default": 0, "steps": {}},
                timeout=90.0,
            )
            if st_s == 200 and isinstance(s_data, dict) and s_data.get("steps"):
                runner.record("PASS", "llm_slider_autocomplete", "ok")
            else:
                runner.record("FAIL", "llm_slider_autocomplete", f"HTTP {st_s}: {str(s_data)[:180]}")

        # Queue pause / stop-all + Library regenerate & delete
        if args.skip_queue:
            runner.record("SKIP", "queue_controls", "--skip-queue")
        else:
            st_pause, pause_d = runner.post_json("/api/queue/pause", {})
            if st_pause == 200 and isinstance(pause_d, dict) and pause_d.get("paused") is True:
                if comfy_online and first_ready_model is not None:
                    b_q, ct_q = _encode_multipart(
                        {
                            "params": json.dumps(
                                {
                                    "prompt": "queue smoke test",
                                    "auto_enhance": False,
                                    "model": first_ready_model["id"],
                                    "aspect_ratio": "custom",
                                    "custom_width": size,
                                    "custom_height": size,
                                    "steps": 1,
                                    "batch_count": 2,
                                }
                            )
                        },
                        {},
                    )
                    runner.req("POST", "/api/generate", raw_body=b_q, content_type=ct_q, timeout=20.0)
                st_stop, stop_d = runner.post_json("/api/queue/stop-all", {})
                if st_stop == 200 and isinstance(stop_d, dict) and stop_d.get("paused") is False:
                    runner.record("PASS", "queue_controls", "pause -> stop-all cleared queue and reset paused")
                else:
                    runner.record("FAIL", "queue_controls", f"stop-all HTTP {st_stop}: {stop_d}")
            else:
                runner.record("FAIL", "queue_controls", f"pause HTTP {st_pause}: {pause_d}")

            if runner.generated_ids:
                src_id = runner.generated_ids[0]
                st_reg, reg_d = runner.post_json(f"/api/library/{src_id}/regenerate", {}, timeout=30.0)
                if st_reg == 200 and isinstance(reg_d, dict) and reg_d.get("job_id"):
                    done_r = runner.wait_for_job(str(reg_d["job_id"]))
                    if done_r.get("ok") and done_r.get("gen_id"):
                        runner.generated_ids.append(str(done_r["gen_id"]))
                        runner.record("PASS", "library_regenerate", f"regenerated from {src_id}")
                    else:
                        runner.record("FAIL", "library_regenerate", str(done_r.get("error")))
                else:
                    runner.record("FAIL", "library_regenerate", f"HTTP {st_reg}: {reg_d}")

                st_del, _del_d = runner.post_json("/api/library/delete", {"ids": runner.generated_ids})
                if st_del == 200:
                    runner.record("PASS", "library_delete", f"deleted {len(runner.generated_ids)} smoke item(s)")
                else:
                    runner.record("FAIL", "library_delete", f"HTTP {st_del}")
            else:
                runner.record("SKIP", "library_regenerate", "no generated image available")

        # Clean shutdown
        st_sd, _h_sd, _b_sd = runner.req(
            "POST",
            "/api/internal/shutdown",
            json_body={},
            headers={"X-FS-Token": token},
            timeout=10.0,
        )
        try:
            proc.wait(timeout=15.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
            runner.record("FAIL", "clean_shutdown", "server did not exit within 15s")
        else:
            children = []
            try:
                children = psutil.Process(proc.pid).children(recursive=True)
            except Exception:
                children = []
            if st_sd == 200 and proc.returncode == 0 and not children:
                runner.record("PASS", "clean_shutdown", "rc=0, 0 leftover children")
            else:
                runner.record("FAIL", "clean_shutdown", f"http={st_sd} rc={proc.returncode} children={len(children)}")
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except Exception:
                pass
        if not log_fh.closed:
            log_fh.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)

    passed = sum(1 for r in runner.results if r["status"] == "PASS")
    skipped = sum(1 for r in runner.results if r["status"] == "SKIP")
    failed = sum(1 for r in runner.results if r["status"] == "FAIL")
    print(f"SUMMARY: passed={passed} skipped={skipped} failed={failed}", flush=True)

    if args.json_report:
        args.json_report.parent.mkdir(parents=True, exist_ok=True)
        args.json_report.write_text(
            json.dumps(
                {"passed": passed, "skipped": skipped, "failed": failed, "results": runner.results},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    if failed > 0:
        return 1
    if passed == 0 and not args.allow_all_skip:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
