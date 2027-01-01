# -*- coding: utf-8 -*-
"""NoFrame Studio — Two-layer persistent generation queue (fs_jobs.json, depth=1 in ComfyUI, WS + polling fallback)."""
from __future__ import annotations

import json
import math
import os
import shutil
import struct
import threading
import time
import urllib.error
import uuid
from pathlib import Path
from typing import Any, Callable

from fs.core import comfy, config, pipeline, sam_wand

try:
    import websocket as _websocket_mod
except ImportError:  # pragma: no cover
    _websocket_mod = None


EmitterFn = Callable[[str, dict[str, Any]], None]
WsFactoryFn = Callable[[str, float], Any]


class _RequeueRecoveredJobError(Exception):
    """Internal signal to requeue a recovered job whose prompt_id is absent in a restarted ComfyUI."""


def _default_ws_factory(url: str, timeout: float = 2.0) -> Any:
    if _websocket_mod is None:
        return None
    return _websocket_mod.create_connection(url, timeout=timeout)


def _prompt_preview(params: dict[str, Any]) -> str:
    txt = str(params.get("final_prompt") or params.get("prompt") or "").strip()
    if not txt:
        pills = params.get("pills") or []
        sliders = params.get("sliders") or {}
        parts = []
        if pills:
            parts.append(f"{len(pills)} pill(s)")
        if sliders:
            parts.append(f"{len(sliders)} slider(s)")
        return ", ".join(parts) if parts else "(empty prompt)"
    return txt if len(txt) <= 96 else txt[:93].rstrip() + "…"


def _is_prompt_in_comfy_queue(q_data: dict[str, Any], prompt_id: str) -> bool:
    for key in ("queue_running", "queue_pending"):
        for item in q_data.get(key) or []:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and str(item[1]) == prompt_id:
                return True
    return False


def _safe_int(val: Any, default: int) -> int:
    try:
        if isinstance(val, bool) or val is None or val == "":
            return default
        return int(val)
    except (TypeError, ValueError):
        return default


_MAX_PREVIEW_BYTES = 8 * 1024 * 1024


def parse_comfy_preview_frame(
    raw: bytes | bytearray,
    expected_prompt_id: str | None = None,
) -> tuple[str, bytes] | None:
    """Decode ComfyUI binary WS preview frames (PREVIEW_IMAGE=1, PREVIEW_IMAGE_WITH_METADATA=4)."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 12:
        return None
    event_id = struct.unpack_from(">I", raw, 0)[0]
    if event_id == 1:
        img_bytes = bytes(raw[8:])
    elif event_id == 4:
        meta_len = struct.unpack_from(">I", raw, 4)[0]
        if meta_len > 65536 or (8 + meta_len) >= len(raw):
            return None
        try:
            meta = json.loads(bytes(raw[8 : 8 + meta_len]).decode("utf-8"))
        except Exception:
            return None
        if isinstance(meta, dict) and expected_prompt_id:
            mpid = meta.get("prompt_id")
            if mpid and str(mpid) != str(expected_prompt_id):
                return None
        img_bytes = bytes(raw[8 + meta_len :])
    else:
        return None

    if not img_bytes or len(img_bytes) > _MAX_PREVIEW_BYTES:
        return None
    if img_bytes.startswith(b"\xff\xd8\xff"):
        return ("image/jpeg", img_bytes)
    if img_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("image/png", img_bytes)
    if img_bytes.startswith(b"RIFF") and img_bytes[8:12] == b"WEBP":
        return ("image/webp", img_bytes)
    return None


def _sanitize_job_params(raw_params: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize job params before staging/persisting into fs_jobs.json."""
    if raw_params is None:
        return {}
    if not isinstance(raw_params, dict):
        raise ValueError("params must be a JSON object")
    out = dict(raw_params)

    if "steps" in out:
        raw_steps = out["steps"]
        if isinstance(raw_steps, bool) or raw_steps is None or raw_steps == "":
            raise ValueError("steps must be an integer between 1 and 100")
        try:
            fsteps = float(raw_steps)
            if not math.isfinite(fsteps) or not fsteps.is_integer():
                raise ValueError("steps must be an integer between 1 and 100")
            out["steps"] = max(1, min(100, int(fsteps)))
        except (TypeError, ValueError, OverflowError):
            raise ValueError("steps must be an integer between 1 and 100")

    if "seed" in out and out["seed"] is not None and out["seed"] != "":
        if isinstance(out["seed"], bool):
            raise ValueError("seed must be an integer")
        try:
            out["seed"] = int(out["seed"])
        except (TypeError, ValueError, OverflowError):
            raise ValueError("seed must be an integer")

    for fkey, lo, hi in (
        ("denoise", 0.05, 1.0),
        ("cfg", 1.0, 5.0),
        ("lora_strength", 0.0, 2.0),
        ("feathering", 0.0, 25.0),
    ):
        if fkey in out and out[fkey] is not None and out[fkey] != "":
            if isinstance(out[fkey], bool):
                raise ValueError(f"{fkey} must be a finite number")
            try:
                fv = float(out[fkey])
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"{fkey} must be a finite number")
            if not math.isfinite(fv):
                raise ValueError(f"{fkey} must be a finite number")
            out[fkey] = max(lo, min(hi, fv))

    if "pills" in out:
        raw_pills = out["pills"]
        if raw_pills is None:
            out["pills"] = []
        elif isinstance(raw_pills, list):
            out["pills"] = [str(p).strip() for p in raw_pills if isinstance(p, (str, int)) and str(p).strip()]
        else:
            raise ValueError("pills must be a list of pill IDs")

    if "sliders" in out:
        raw_sliders = out["sliders"]
        if raw_sliders is None:
            out["sliders"] = {}
        elif isinstance(raw_sliders, dict):
            clean_sl: dict[str, float] = {}
            for k, v in raw_sliders.items():
                if isinstance(v, bool):
                    raise ValueError(f"slider value for '{k}' must be a finite number")
                try:
                    fv = float(v)
                except (TypeError, ValueError, OverflowError):
                    raise ValueError(f"slider value for '{k}' must be a finite number")
                if not math.isfinite(fv):
                    raise ValueError(f"slider value for '{k}' must be a finite number")
                clean_sl[str(k)] = fv
            out["sliders"] = clean_sl
        else:
            raise ValueError("sliders must be an object mapping slider IDs to values")

    if "_batch_id" in out:
        bid = str(out.get("_batch_id") or "").strip()[:32]
        if bid:
            out["_batch_id"] = bid
        else:
            out.pop("_batch_id", None)

    if "aspect_ratio" in out:
        from fs.core import aspect as aspect_mod
        out["aspect_ratio"] = aspect_mod.normalize_aspect_ratio(out["aspect_ratio"])

    for dim_key in ("custom_width", "custom_height"):
        if dim_key in out and out[dim_key] is not None and out[dim_key] != "":
            from fs.core import aspect as aspect_mod
            raw_dim = out[dim_key]
            if isinstance(raw_dim, bool):
                raise ValueError(f"{dim_key} must be a positive finite number")
            try:
                fv = float(raw_dim)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"{dim_key} must be a positive finite number")
            if not math.isfinite(fv) or fv <= 0:
                raise ValueError(f"{dim_key} must be a positive finite number")
            out[dim_key] = aspect_mod.normalize_custom_side(fv)

    for bkey in ("upscale", "auto_enhance", "mask_crop", "preserve_final"):
        if bkey in out and out[bkey] is not None:
            if not isinstance(out[bkey], bool):
                raise ValueError(f"{bkey} must be a boolean")

    return out


_MAX_QUEUED_HISTORY_TIMEOUTS = 20


def _freeze_recovered_prompt(job: dict[str, Any]) -> None:
    """Persist the already-resolved prompt onto a requeued recovered job to avoid re-running auto_enhance."""
    ctx = job.get("ctx")
    if not isinstance(ctx, dict):
        return
    params = job.get("params")
    if not isinstance(params, dict):
        params = {}
        job["params"] = params
    if str(params.get("final_prompt") or "").strip():
        return
    resolved_prompt = str(ctx.get("prompt") or "").strip()
    if not resolved_prompt:
        return
    params["final_prompt"] = resolved_prompt
    log_data = ctx.get("log")
    if isinstance(log_data, dict) and isinstance(log_data.get("base_prompt"), str):
        params["base_prompt"] = log_data["base_prompt"]
    else:
        params["base_prompt"] = resolved_prompt
    params["preserve_final"] = True


class JobQueue:
    """Two-layer persistent job queue: unlimited waiting list in fs_jobs.json, depth=1 in ComfyUI."""

    def __init__(
        self,
        jobs_file: str | Path | None = None,
        staging_root: str | Path | None = None,
        emitter: EmitterFn | None = None,
        ws_factory: WsFactoryFn | None = None,
        poll_interval: float = 1.0,
    ) -> None:
        env_jobs = os.environ.get("FS_JOBS_FILE", "").strip()
        self._jobs_file = Path(jobs_file) if jobs_file else (Path(env_jobs) if env_jobs else (config.ROOT_DIR / "fs_jobs.json"))
        self._fixed_staging_root: Path | None = Path(staging_root) if staging_root else None
        self._emitter: EmitterFn | None = emitter
        self._uses_default_ws = ws_factory is None
        self._ws_factory: WsFactoryFn = ws_factory or _default_ws_factory
        self._poll_interval = max(0.05, float(poll_interval))
        self.client_id = f"noframe_{uuid.uuid4().hex[:10]}"

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._paused: bool = False
        self._current: dict[str, Any] | None = None
        self._items: list[dict[str, Any]] = []
        self._progress_pct: int = 0
        self._phase: str = ""
        self._stop_requested: bool = False
        self._checkpoint_pending = False
        self._active_ws: Any = None
        self._job_cancel_event: threading.Event | None = None
        self._inflight_staging_ids: set[str] = set()
        self._last_done: dict[str, Any] | None = None
        self._last_error: dict[str, Any] | None = None
        self._batch_prompts: dict[str, str] = {}
        self._preview_seq: int = 0
        self._preview_data: tuple[int, str, str, bytes] | None = None
        self._last_preview_emit: float = 0.0

    @property
    def _staging_root(self) -> Path:
        if self._fixed_staging_root is not None:
            return self._fixed_staging_root
        return Path(config.history_dir()) / "queue_staging"

    def set_emitter(self, emitter: EmitterFn | None) -> None:
        self._emitter = emitter

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        fn = self._emitter
        if fn is None:
            return
        try:
            fn(event_type, payload)
        except Exception as exc:
            print(f"[QUEUE emit {event_type}] {exc}", flush=True)

    # ---------------- Persistence ----------------

    def _save_unlocked(self) -> None:
        payload = {
            "version": 1,
            "paused": self._paused,
            "stop_requested": self._stop_requested and self._current is not None,
            "current_job": self._current,
            "items": self._items,
        }
        config.atomic_write_text(self._jobs_file, json.dumps(payload, ensure_ascii=False, indent=2))
        self._checkpoint_pending = False

    def _load_unlocked(self) -> None:
        if not self._jobs_file.is_file():
            return
        try:
            with open(self._jobs_file, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("fs_jobs.json root must be object")
            self._paused = bool(data.get("paused", False))
            cur = data.get("current_job")
            self._current = cur if isinstance(cur, dict) else None
            self._stop_requested = bool(self._current and data.get("stop_requested"))
            raw_items = data.get("items")
            self._items = [it for it in (raw_items or []) if isinstance(it, dict)]
        except Exception as exc:
            print(f"[QUEUE] corrupted fs_jobs.json ({exc}) — backing up and starting empty", flush=True)
            try:
                shutil.copyfile(self._jobs_file, self._jobs_file.with_suffix(".json.bak"))
            except OSError:
                pass
            self._paused = False
            self._current = None
            self._items = []

    def _cleanup_staging(self, job: dict[str, Any] | None) -> None:
        if not job:
            return
        sdir = job.get("staging_dir")
        if not sdir:
            return
        try:
            root = self._staging_root.resolve()
            target = Path(sdir).resolve()
        except OSError:
            return
        if target == root or not target.is_relative_to(root):
            print(f"[QUEUE] Refusing to remove staging path outside root: {sdir}", flush=True)
            return
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)

    def _cleanup_orphan_staging_unlocked(self) -> None:
        if not self._staging_root.is_dir():
            return
        keep_ids: set[str] = set(self._inflight_staging_ids)
        if self._current and self._current.get("job_id"):
            keep_ids.add(str(self._current["job_id"]))
        for it in self._items:
            if it.get("job_id"):
                keep_ids.add(str(it["job_id"]))
        for entry in self._staging_root.iterdir():
            if entry.is_dir() and entry.name not in keep_ids:
                shutil.rmtree(entry, ignore_errors=True)

    # ---------------- Snapshot & Inspection ----------------

    def _serialize_job_summary(self, job: dict[str, Any], position: int | None = None) -> dict[str, Any]:
        params = job.get("params") or {}
        files = job.get("files") or {}
        ctx = job.get("ctx") or {}
        started_at = job.get("started_at")
        elapsed = round(max(0.0, time.time() - float(started_at)), 1) if started_at else 0.0
        refs_count = sum(1 for k in ("ref2", "ref3") if files.get(k))
        out: dict[str, Any] = {
            "job_id": job["job_id"],
            "status": job.get("status", "queued"),
            "prompt_preview": _prompt_preview(params),
            "prompt": str(ctx.get("prompt") or ""),
            "model": str(params.get("model") or "uc_int8"),
            "steps": _safe_int(params.get("steps", 25), 25),
            "seed": ctx.get("seed", params.get("seed", -1)),
            "has_image": bool(files.get("image")),
            "has_mask": bool(files.get("mask")),
            "refs_count": refs_count,
            "source_gen_id": params.get("source_gen_id"),
            "created_at": job.get("created_at"),
            "started_at": started_at,
            "elapsed_s": elapsed,
        }
        if position is not None:
            out["position"] = position
        return out

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            has_current = self._current is not None
            return {
                "running": has_current,
                "paused": self._paused,
                "finishing_current": bool(self._paused and has_current),
                "current_job": self._serialize_job_summary(self._current) if has_current else None,
                "last_done": dict(self._last_done) if self._last_done else None,
                "last_error": dict(self._last_error) if self._last_error else None,
                "progress_pct": self._progress_pct if has_current else 0,
                "phase": self._phase if has_current else "",
                "items": [
                    self._serialize_job_summary(it, position=idx + 1)
                    for idx, it in enumerate(self._items)
                ],
            }

    def get_latest_preview(self) -> tuple[int, str, str, bytes] | None:
        with self._lock:
            return self._preview_data

    def get_job_detail(self, job_id: str) -> dict[str, Any] | None:
        """Return full params and staged file paths for an active or waiting job."""
        with self._lock:
            target = None
            if self._current and self._current.get("job_id") == job_id:
                target = self._current
            else:
                for it in self._items:
                    if it.get("job_id") == job_id:
                        target = it
                        break
            if target is None:
                return None
            files = dict(target.get("files") or {})
            return {
                "job_id": target["job_id"],
                "status": target.get("status", "queued"),
                "params": dict(target.get("params") or {}),
                "files": {k: (v if v and os.path.isfile(v) else None) for k, v in files.items()},
                "ctx": dict(target["ctx"]) if isinstance(target.get("ctx"), dict) else None,
            }

    # ---------------- Lifecycle & Recovery ----------------

    def recover_on_start(self, *, already_loaded: bool = False) -> dict[str, int]:
        """Recover unfinished or completed-while-down jobs from fs_jobs.json without holding _lock over I/O."""
        recovered_done = 0
        resumed_active = 0
        requeued = 0
        dropped = 0
        done_events: list[dict[str, Any]] = []

        probe_job_id: str | None = None
        probe_ctx: dict[str, Any] | None = None

        with self._lock:
            if not already_loaded:
                self._load_unlocked()
            cur = self._current
            if cur is not None:
                ctx = cur.get("ctx")
                if not isinstance(ctx, dict) or not ctx.get("prompt_id"):
                    if self._stop_requested:
                        self._stop_requested = False
                        dropped += 1
                    else:
                        cur["status"] = "queued"
                        cur["started_at"] = None
                        cur["ctx"] = None
                        self._items.insert(0, cur)
                        requeued += 1
                    self._current = None
                    self._save_unlocked()
                    self._cleanup_orphan_staging_unlocked()
                else:
                    probe_job_id = str(cur["job_id"])
                    probe_ctx = {**ctx, "job_id": probe_job_id}
            else:
                self._cleanup_orphan_staging_unlocked()
                self._save_unlocked()

        if probe_job_id and probe_ctx:
            pid = str(probe_ctx["prompt_id"])
            outcome = "waiting_offline"
            finish_res: dict[str, Any] | None = None
            err_msg: str | None = None

            try:
                finish_res = pipeline.finalized_result(probe_ctx)
                if finish_res is not None:
                    outcome = "done"
                elif entry := comfy.get_history(pid, timeout=5.0).get(pid):
                    try:
                        finish_res = pipeline.check_and_finish(probe_ctx, history_entry=entry)
                        outcome = "done" if finish_res is not None else "resumed"
                    except (pipeline.JobInterruptedError, RuntimeError) as exc:
                        err_msg = str(exc)
                        outcome = "dropped"
                    except Exception as exc:
                        print(f"[QUEUE RECOVER] transient finish error for {probe_job_id}: {exc}", flush=True)
                        outcome = "resumed"
                else:
                    try:
                        cq = comfy.get_comfy_queue(timeout=5.0)
                        in_comfy = _is_prompt_in_comfy_queue(cq, pid)
                    except Exception:
                        in_comfy = True
                    if in_comfy:
                        outcome = "resumed"
                    else:
                        # Re-check history once: job may have completed right between get_history and get_comfy_queue
                        try:
                            hist2 = comfy.get_history(pid, timeout=5.0)
                            entry2 = hist2.get(pid)
                        except Exception:
                            entry2 = None
                        if entry2:
                            try:
                                finish_res = pipeline.check_and_finish(probe_ctx, history_entry=entry2)
                                outcome = "done" if finish_res is not None else "resumed"
                            except (pipeline.JobInterruptedError, RuntimeError) as exc:
                                err_msg = str(exc)
                                outcome = "dropped"
                            except Exception as exc:
                                print(f"[QUEUE RECOVER] transient finish error for {probe_job_id}: {exc}", flush=True)
                                outcome = "resumed"
                        else:
                            outcome = "requeued"
            except Exception:
                outcome = "waiting_offline"

            to_cleanup: dict[str, Any] | None = None
            with self._lock:
                if self._stop_event.is_set():
                    return {
                        "recovered_done": recovered_done,
                        "resumed_active": resumed_active,
                        "requeued": requeued,
                        "dropped": dropped,
                    }
                cur = self._current
                if cur is not None and str(cur.get("job_id")) == probe_job_id:
                    if self._stop_requested and outcome == "requeued":
                        to_cleanup = cur
                        self._current = None
                        self._progress_pct = 0
                        self._phase = ""
                        self._stop_requested = False
                        dropped += 1
                    elif outcome == "done" and finish_res is not None:
                        recovered_done += 1
                        payload = self._make_job_done_payload(cur, finish_res)
                        self._last_done = payload
                        done_events.append(payload)
                        to_cleanup = cur
                        self._current = None
                        self._progress_pct = 0
                        self._phase = ""
                        self._stop_requested = False
                    elif outcome == "dropped":
                        print(f"[QUEUE RECOVER] job {cur['job_id']} ended with error: {err_msg}", flush=True)
                        self._last_error = {
                            "job_id": cur["job_id"],
                            "error": err_msg or "Recovered job ended with an error",
                            "finished_at": time.time(),
                        }
                        to_cleanup = cur
                        self._current = None
                        self._progress_pct = 0
                        self._phase = ""
                        self._stop_requested = False
                        dropped += 1
                    elif outcome == "requeued":
                        _freeze_recovered_prompt(cur)
                        cur["status"] = "queued"
                        cur["started_at"] = None
                        cur["ctx"] = None
                        self._items.insert(0, cur)
                        self._current = None
                        self._progress_pct = 0
                        self._phase = ""
                        self._stop_requested = False
                        requeued += 1
                    elif outcome == "resumed":
                        resumed_active += 1
                        if not self._stop_requested:
                            self._phase = "Resuming in ComfyUI"
                    else:
                        resumed_active += 1
                        if not self._stop_requested:
                            self._phase = "Waiting for ComfyUI"

                self._cleanup_orphan_staging_unlocked()
                self._save_unlocked()

            if to_cleanup is not None:
                self._cleanup_staging(to_cleanup)

        for payload in done_events:
            self._emit("job_done", payload)
        self._emit("queue_state", self.snapshot())
        return {
            "recovered_done": recovered_done,
            "resumed_active": resumed_active,
            "requeued": requeued,
            "dropped": dropped,
        }

    def start(self, *, recover_async: bool = True) -> None:
        need_sync_recover = False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._load_unlocked()
            need_sync_recover = not recover_async
        if need_sync_recover:
            self.recover_on_start(already_loaded=True)
        with self._lock:
            if self._stop_event.is_set() or (self._thread is not None and self._thread.is_alive()):
                return
            self._thread = threading.Thread(
                target=self._worker_entry,
                args=(recover_async,),
                name="fs-job-queue",
                daemon=True,
            )
            self._thread.start()

    def _worker_entry(self, do_recover: bool) -> None:
        if do_recover:
            try:
                self.recover_on_start(already_loaded=True)
            except Exception as exc:
                print(f"[QUEUE RECOVER] unexpected error: {exc}", flush=True)
        self._worker_loop()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        with self._lock:
            if self._job_cancel_event is not None:
                self._job_cancel_event.set()
        self._close_active_ws()
        with self._cond:
            self._cond.notify_all()
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=timeout)
        if th is None or not th.is_alive():
            self._thread = None

    # ---------------- Queue Mutations ----------------

    def enqueue(
        self,
        params: dict[str, Any],
        file_bytes: dict[str, bytes | None] | None = None,
        file_paths: dict[str, str | None] | None = None,
    ) -> dict[str, Any]:
        """Stage and enqueue one job."""
        return self.enqueue_batch([params], file_bytes=file_bytes, file_paths=file_paths)[0]

    def enqueue_batch(
        self,
        params_batch: list[dict[str, Any]],
        file_bytes: dict[str, bytes | None] | None = None,
        file_paths: dict[str, str | None] | None = None,
    ) -> list[dict[str, Any]]:
        """Stage all inputs before publishing the batch in one queue write."""
        jobs: list[dict[str, Any]] = []
        staging_root = self._staging_root
        for params in params_batch:
            job_id = f"job_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            jobs.append({
                "job_id": job_id,
                "created_at": time.time(),
                "started_at": None,
                "status": "queued",
                "params": _sanitize_job_params(params),
                "staging_dir": str(staging_root / job_id),
                "files": {},
                "ctx": None,
            })
        if not jobs:
            return []
        job_ids = {job["job_id"] for job in jobs}
        with self._lock:
            self._inflight_staging_ids.update(job_ids)
        staged_dirs = []
        try:
            for job in jobs:
                staging_dir = Path(job["staging_dir"])
                staging_dir.mkdir(parents=True, exist_ok=False)
                staged_dirs.append(staging_dir)
                job["files"] = self._stage_inputs(staging_dir, file_bytes or {}, file_paths or {})
            with self._cond:
                first_position = len(self._items) + (1 if self._current is not None else 0) + 1
                self._persist_pending_unlocked(self._items + jobs, self._paused)
                self._cond.notify_all()
        except Exception:
            for staging_dir in staged_dirs:
                shutil.rmtree(staging_dir, ignore_errors=True)
            raise
        finally:
            with self._lock:
                self._inflight_staging_ids.difference_update(job_ids)

        self._emit("queue_state", self.snapshot())
        return [
            {"job_id": job["job_id"], "position": first_position + index}
            for index, job in enumerate(jobs)
        ]

    def _stage_inputs(
        self, staging_dir: Path, file_bytes: dict[str, bytes | None], file_paths: dict[str, str | None]
    ) -> dict[str, str | None]:
        staged: dict[str, str | None] = dict.fromkeys(("image", "mask", "ref2", "ref3"))
        for slot in staged:
            raw = file_bytes.get(slot)
            source = file_paths.get(slot)
            if raw:
                dst = staging_dir / f"{slot}.png"
                dst.write_bytes(raw)
                staged[slot] = str(dst)
            elif source:
                ext = os.path.splitext(source)[1] or ".png"
                dst = staging_dir / f"{slot}{ext}"
                try:
                    shutil.copyfile(source, dst)
                except FileNotFoundError as exc:
                    if os.path.isfile(source):
                        raise
                    error = "source_missing" if slot == "image" else f"{slot}_missing"
                    raise FileNotFoundError(error) from exc
                staged[slot] = str(dst)
        if staged["image"] and staged["mask"]:
            pipeline.validate_mask_dimensions(staged["image"], staged["mask"])
        return staged

    def _persist_pending_unlocked(self, items: list[dict[str, Any]], paused: bool) -> None:
        previous_items, previous_paused = self._items, self._paused
        self._items, self._paused = items, paused
        try:
            self._save_unlocked()
        except Exception:
            self._items, self._paused = previous_items, previous_paused
            raise

    def pause(self) -> dict[str, Any]:
        with self._cond:
            self._persist_pending_unlocked(self._items, True)
        snap = self.snapshot()
        self._emit("queue_state", snap)
        return snap

    def resume(self) -> dict[str, Any]:
        with self._cond:
            self._persist_pending_unlocked(self._items, False)
            self._cond.notify_all()
        snap = self.snapshot()
        self._emit("queue_state", snap)
        return snap

    def reorder(self, order: list[str]) -> dict[str, Any]:
        with self._cond:
            by_id = {it["job_id"]: it for it in self._items}
            new_items: list[dict[str, Any]] = []
            seen: set[str] = set()
            for jid in order or []:
                if jid in by_id and jid not in seen:
                    new_items.append(by_id[jid])
                    seen.add(jid)
            for it in self._items:
                if it["job_id"] not in seen:
                    new_items.append(it)
            self._persist_pending_unlocked(new_items, self._paused)
        snap = self.snapshot()
        self._emit("queue_state", snap)
        return snap

    def cancel_job(self, job_id: str) -> bool:
        removed_job: dict[str, Any] | None = None
        with self._cond:
            for idx, it in enumerate(self._items):
                if it.get("job_id") == job_id:
                    removed_job = it
                    self._persist_pending_unlocked(self._items[:idx] + self._items[idx + 1:], self._paused)
                    break
        if removed_job is None:
            return False
        self._cleanup_staging(removed_job)
        self._emit("queue_state", self.snapshot())
        return True

    def _persist_stop_unlocked(self, *, all_jobs: bool) -> str | None:
        previous_stop = self._stop_requested
        self._stop_requested = self._current is not None
        try:
            self._persist_pending_unlocked(
                [] if all_jobs else self._items, False if all_jobs else self._paused
            )
        except Exception:
            self._stop_requested = previous_stop
            raise
        if self._current is None:
            return None
        if self._job_cancel_event is not None:
            self._job_cancel_event.set()
        self._phase = "Stopping…"
        return (self._current.get("ctx") or {}).get("prompt_id")

    def stop_current(self) -> bool:
        with self._cond:
            if self._current is None:
                return False
            prompt_id = self._persist_stop_unlocked(all_jobs=False)
            self._cond.notify_all()

        self._emit("queue_state", self.snapshot())
        if prompt_id:
            self._cancel_comfy_prompt(prompt_id)
        return True

    def _cancel_comfy_prompt(self, prompt_id: str) -> bool | None:
        try:
            return comfy.cancel_prompt(prompt_id, timeout=3.0)
        except Exception as exc:
            print(f"[QUEUE] ComfyUI cancel warning: {exc}", flush=True)
            return None

    def stop_all(self) -> dict[str, Any]:
        with self._cond:
            dropped = self._items
            prompt_id = self._persist_stop_unlocked(all_jobs=True)
            self._cond.notify_all()
        snap = self.snapshot()
        self._emit("queue_state", snap)
        for job in dropped:
            self._cleanup_staging(job)
        if prompt_id:
            self._cancel_comfy_prompt(prompt_id)
        return snap

    # ---------------- Worker Execution ----------------

    def _close_active_ws(self) -> None:
        with self._lock:
            ws = self._active_ws
            self._active_ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _set_progress(self, phase: str | None = None, pct: int | None = None) -> None:
        changed = False
        with self._lock:
            if phase is not None and phase != self._phase:
                if self._stop_requested and not phase.startswith(("Stopping", "Waiting for older ComfyUI")):
                    pass
                else:
                    self._phase = phase
                    changed = True
            if pct is not None and pct != self._progress_pct:
                self._progress_pct = max(0, min(100, int(pct)))
                changed = True
        if changed:
            self._emit("queue_state", self.snapshot())

    def _make_job_done_payload(self, job: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        gen_id = result["gen_id"]
        rec = result.get("rec") or {}
        started_at = job.get("started_at") or job.get("created_at") or time.time()
        elapsed_s = round(max(0.0, time.time() - float(started_at)), 1)
        return {
            "job_id": job["job_id"],
            "gen_id": gen_id,
            "source_gen_id": result.get("source_gen_id"),
            "elapsed_s": elapsed_s,
            "seed": result.get("seed"),
            "prompt": str(rec.get("prompt") or ""),
            "out_url": f"/media/history/{gen_id}/out" if rec.get("out") else None,
            "raw_url": f"/media/history/{gen_id}/raw" if rec.get("raw") else None,
            "ref_url": f"/media/history/{gen_id}/ref" if rec.get("ref") else None,
        }

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                with self._cond:
                    while (
                        not self._stop_event.is_set()
                        and self._current is None
                        and (self._paused or not self._items)
                    ):
                        self._cond.wait(timeout=0.5)

                    if self._stop_event.is_set():
                        return

                    if self._current is None:
                        job = self._items.pop(0)
                        job["status"] = "running"
                        job["started_at"] = time.time()
                        self._current = job
                        self._progress_pct = 0
                        self._phase = "Preparing"
                        self._stop_requested = False
                        try:
                            self._save_unlocked()
                        except Exception:
                            job.update(status="queued", started_at=None)
                            self._items.insert(0, job)
                            self._current = None
                            self._phase = ""
                            raise
                    else:
                        job = self._current
                        if not job.get("started_at"):
                            job["started_at"] = time.time()

                self._emit("queue_state", self.snapshot())
                self._execute_current_job(job)
            except Exception as exc:
                print(f"[QUEUE worker error] {exc}", flush=True)
                time.sleep(0.5)

    def _open_ws(self, client_id: str | None = None) -> Any:
        try:
            url = comfy.comfy_ws_url(client_id or self.client_id)
            ws = self._ws_factory(url, 2.0)
            with self._lock:
                self._active_ws = ws
            return ws
        except Exception:
            return None

    def _execute_current_job(self, job: dict[str, Any]) -> None:
        ws = None
        cancel_ev = threading.Event()
        with self._lock:
            self._job_cancel_event = cancel_ev
            if self._stop_requested or self._stop_event.is_set():
                cancel_ev.set()
        try:
            was_recovered = False
            ctx = job.get("ctx")
            if not isinstance(ctx, dict) or not ctx.get("prompt_id"):
                ws = self._open_ws()
                job_params = job.get("params") or {}
                batch_id = str(job_params.get("_batch_id") or "").strip()
                batch_auto = pipeline._safe_bool(job_params.get("auto_enhance"), True)
                has_manual_final = bool(str(job_params.get("final_prompt") or "").strip())
                has_raw_prompt = bool(str(job_params.get("prompt") or "").strip())
                cached_batch_prompt = ""
                if batch_id and batch_auto and not has_manual_final and has_raw_prompt:
                    with self._lock:
                        cached_batch_prompt = self._batch_prompts.get(batch_id, "")
                job_for_submit = (
                    {
                        **job,
                        "params": {
                            **job_params,
                            "final_prompt": cached_batch_prompt,
                            "base_prompt": cached_batch_prompt,
                        },
                    }
                    if cached_batch_prompt
                    else job
                )
                if self._uses_default_ws and batch_auto and not has_manual_final and not cached_batch_prompt:
                    if str((job_for_submit.get("params") or {}).get("prompt") or "").strip() or str((job_for_submit.get("params") or {}).get("final_prompt") or "").strip():
                        comfy.free_vram_if_low_headroom()
                if config.sam_auto_unload():
                    try:
                        sam_wand.unload_if_unused(min_idle_s=30.0)
                    except Exception:
                        pass
                ctx = pipeline.prepare_and_submit(
                    job_for_submit,
                    client_id=self.client_id,
                    on_phase=lambda ph: self._set_progress(phase=ph),
                    should_abort=lambda: self._stop_requested or self._stop_event.is_set(),
                    cancel_event=cancel_ev,
                )
                if batch_id and batch_auto and not has_manual_final and has_raw_prompt and not cached_batch_prompt and ctx.get("prompt"):
                    with self._lock:
                        base = (ctx.get("log") or {}).get("base_prompt")
                        cached_val = base if isinstance(base, str) else str(ctx["prompt"])
                        if cached_val:
                            self._batch_prompts[batch_id] = cached_val
                        while len(self._batch_prompts) > 24:
                            self._batch_prompts.pop(next(iter(self._batch_prompts)))
                # Total generation time (Preparing/Enhance/Submit/Sampling) for the history record
                ctx["job_id"] = job["job_id"]
                ctx["client_id"] = self.client_id
                ctx["generation_started_at"] = job.get("started_at") or time.time()
                aborted_mid_submit = False
                with self._lock:
                    job["ctx"] = ctx
                    aborted_mid_submit = bool(self._stop_requested)
                    self._phase = "Stopping…" if aborted_mid_submit else "Queued in ComfyUI"
                    # ComfyUI has accepted the job. Keep ownership even if the checkpoint fails.
                    self._checkpoint_submission_unlocked()
                if aborted_mid_submit:
                    self._cancel_comfy_prompt(ctx["prompt_id"])
                self._emit("queue_state", self.snapshot())
            else:
                was_recovered = True
                # Reset the timer at recovery so the downtime between restarts is not counted into the render time
                now_ts = time.time()
                with self._lock:
                    ctx["job_id"] = job["job_id"]
                    ctx["generation_started_at"] = now_ts
                    job["started_at"] = now_ts
                self._emit("queue_state", self.snapshot())
                ws = self._open_ws(client_id=str(ctx.get("client_id") or "") or None)

            result = self._monitor_until_done(ctx, ws, was_recovered=was_recovered, job_id=str(job["job_id"]))
            if result is None:
                if self._stop_event.is_set():
                    # Graceful server shutdown while ComfyUI keeps running: preserve fs_jobs.json for recovery!
                    return
                raise RuntimeError("Generation finished without output")

            done_payload = self._make_job_done_payload(job, result)
            if not self._persist_terminal_state(done_payload):
                return
            self._cleanup_staging(job)
            self._emit("job_done", done_payload)
            self._emit("queue_state", self.snapshot())

        except _RequeueRecoveredJobError:
            if self._stop_event.is_set():
                return
            requeued_ok = False
            with self._lock:
                if not self._stop_requested:
                    _freeze_recovered_prompt(job)
                    job["status"] = "queued"
                    job["started_at"] = None
                    job["ctx"] = None
                    self._items.insert(0, job)
                    self._current = None
                    self._progress_pct = 0
                    self._phase = ""
                    self._stop_requested = False
                    self._save_unlocked()
                    requeued_ok = True
            if requeued_ok:
                self._emit("queue_state", self.snapshot())
                return
            error_payload = {
                "job_id": job["job_id"],
                "interrupted": True,
                "message": "Generation stopped",
            }
            if not self._persist_terminal_state(error_payload=error_payload):
                return
            self._cleanup_staging(job)
            self._emit("job_error", error_payload)
            self._emit("queue_state", self.snapshot())
        except Exception as exc:
            interrupted = isinstance(exc, pipeline.JobInterruptedError)
            if not interrupted and not self._stop_event.is_set():
                failed_pid = str((job.get("ctx") or {}).get("prompt_id") or "")
                if failed_pid:
                    self._cancel_comfy_prompt(failed_pid)
            error_payload = {
                "job_id": job["job_id"],
                "interrupted": interrupted,
                "message": str(exc) or ("Generation stopped" if interrupted else "Generation failed"),
            }
            if self._stop_event.is_set() or not self._persist_terminal_state(error_payload=error_payload):
                return
            self._cleanup_staging(job)
            self._emit("job_error", error_payload)
            self._emit("queue_state", self.snapshot())
        finally:
            with self._lock:
                self._job_cancel_event = None
                self._preview_data = None
            self._close_active_ws()

    def _persist_terminal_state(
        self,
        done_payload: dict[str, Any] | None = None,
        error_payload: dict[str, Any] | None = None,
    ) -> bool:
        """Keep staging and the current job until its removal is durable."""
        while True:
            with self._lock:
                current = self._current
                self._current = None
                try:
                    self._save_unlocked()
                except OSError:
                    self._current = current
                    self._phase = "Waiting to save queue"
                else:
                    if done_payload is not None:
                        self._last_done = dict(done_payload)
                    if error_payload is not None:
                        self._last_error = dict(error_payload)
                    self._progress_pct = 0
                    self._phase = ""
                    self._stop_requested = False
                    return True
            self._emit("queue_state", self.snapshot())
            if self._stop_event.wait(1.0):
                return False

    def _checkpoint_submission_unlocked(self) -> None:
        try:
            self._save_unlocked()
        except OSError as exc:
            self._checkpoint_pending = True
            print(f"[QUEUE] Retrying submitted job checkpoint: {exc}", flush=True)

    def _monitor_until_done(
        self, ctx: dict[str, Any], ws: Any, *, was_recovered: bool = False, job_id: str = ""
    ) -> dict[str, Any] | None:
        prompt_id = str(ctx["prompt_id"])
        monitor_started = time.monotonic()
        last_poll = 0.0
        last_interrupt_retry = 0.0
        missing_after_stop = 0
        missing_in_comfy = 0
        consecutive_finish_errors = 0
        queued_timeout_count = 0

        while not self._stop_event.is_set():
            should_poll_now = False

            if ws is not None:
                try:
                    if hasattr(ws, "settimeout"):
                        ws.settimeout(self._poll_interval)
                    raw = ws.recv()
                    if raw is None or raw == "":
                        self._close_active_ws()
                        ws = None
                        should_poll_now = True
                    elif isinstance(raw, str):
                        msg = json.loads(raw)
                        mtype = msg.get("type")
                        data = msg.get("data") or {}
                        msg_pid = data.get("prompt_id")

                        if mtype == "executing" and msg_pid == prompt_id:
                            node = data.get("node")
                            if node is None:
                                should_poll_now = True
                            else:
                                phase = comfy.phase_for_node(str(node)) or f"Node {node}"
                                self._set_progress(phase=phase)

                        elif mtype == "progress" and msg_pid in (None, prompt_id):
                            val = int(data.get("value", 0))
                            mx = max(1, int(data.get("max", 1)))
                            pct = min(99, max(0, round((val / mx) * 100)))
                            self._set_progress(phase=f"Sampling {val}/{mx}", pct=pct)

                        elif mtype == "execution_interrupted" and msg_pid == prompt_id:
                            raise pipeline.JobInterruptedError("Generation stopped")

                        elif mtype == "execution_error" and msg_pid == prompt_id:
                            emsg = data.get("exception_message") or "ComfyUI execution error"
                            raise RuntimeError(pipeline.format_comfy_error(emsg))

                    elif isinstance(raw, (bytes, bytearray)):
                        parsed_prev = parse_comfy_preview_frame(raw, expected_prompt_id=prompt_id)
                        if parsed_prev is not None:
                            mime, img_bytes = parsed_prev
                            emit_seq: int | None = None
                            now_prev = time.monotonic()
                            prev_jid = job_id or prompt_id
                            with self._lock:
                                self._preview_seq += 1
                                seq = self._preview_seq
                                self._preview_data = (seq, prev_jid, mime, img_bytes)
                                if now_prev - self._last_preview_emit >= 0.15:
                                    self._last_preview_emit = now_prev
                                    emit_seq = seq
                            if emit_seq is not None:
                                self._emit("job_preview", {"job_id": prev_jid, "seq": emit_seq})

                except pipeline.JobInterruptedError:
                    raise
                except RuntimeError:
                    raise
                except Exception as exc:
                    # Timeout is normal; any other WS failure transparently falls back to HTTP polling
                    is_timeout = isinstance(exc, TimeoutError) or (
                        _websocket_mod is not None
                        and isinstance(exc, getattr(_websocket_mod, "WebSocketTimeoutException", ()))
                    )
                    if not is_timeout:
                        self._close_active_ws()
                        ws = None
                        should_poll_now = True
            else:
                self._stop_event.wait(timeout=self._poll_interval)
                should_poll_now = True

            if self._stop_event.is_set():
                return None

            now = time.monotonic()
            if should_poll_now or (now - last_poll >= self._poll_interval):
                last_poll = now
                if self._checkpoint_pending:
                    with self._lock:
                        self._checkpoint_submission_unlocked()
                try:
                    res = pipeline.check_and_finish(ctx, timeout=8.0)
                    consecutive_finish_errors = 0
                    queued_timeout_count = 0
                    if res is not None:
                        return res
                except pipeline.JobInterruptedError:
                    raise
                except RuntimeError:
                    raise
                except Exception as exc:
                    reason = getattr(exc, "reason", None)
                    is_timeout = (
                        isinstance(exc, TimeoutError)
                        or isinstance(reason, TimeoutError)
                        or "timed out" in str(exc).lower()
                    )
                    # Distinguish offline/connection-refused ComfyUI on recovered jobs vs repeated errors
                    is_conn_err = (
                        not is_timeout
                        and isinstance(exc, (urllib.error.URLError, ConnectionRefusedError, ConnectionResetError))
                        and not isinstance(exc, urllib.error.HTTPError)
                    )
                    if is_conn_err and was_recovered:
                        if not self._stop_requested:
                            self._set_progress(phase="Waiting for ComfyUI")
                    elif is_timeout:
                        in_queue = False
                        try:
                            cq_timeout = comfy.get_comfy_queue(timeout=3.0)
                            in_queue = isinstance(cq_timeout, dict) and _is_prompt_in_comfy_queue(cq_timeout, prompt_id)
                        except Exception:
                            in_queue = False
                        if in_queue:
                            consecutive_finish_errors = 0
                            queued_timeout_count += 1
                            if not self._stop_requested:
                                self._set_progress(phase="Waiting for ComfyUI")
                            if queued_timeout_count >= _MAX_QUEUED_HISTORY_TIMEOUTS:
                                raise RuntimeError(
                                    "ComfyUI stopped responding (CUDA/VRAM freeze) — restart ComfyUI from tray"
                                )
                        else:
                            consecutive_finish_errors += 1
                            print(f"[QUEUE] check_and_finish attempt {consecutive_finish_errors} failed: {exc}", flush=True)
                            if consecutive_finish_errors >= 4:
                                raise RuntimeError(
                                    "ComfyUI stopped responding (CUDA/VRAM freeze) — restart ComfyUI from tray"
                                )
                    else:
                        consecutive_finish_errors += 1
                        print(f"[QUEUE] check_and_finish attempt {consecutive_finish_errors} failed: {exc}", flush=True)
                        if consecutive_finish_errors >= 4:
                            raise RuntimeError(pipeline.format_comfy_error(exc))

                if self._stop_requested:
                    try:
                        cq = comfy.get_comfy_queue(timeout=3.0)
                        if not isinstance(cq, dict) or not {"queue_running", "queue_pending"} <= cq.keys():
                            continue
                        if not _is_prompt_in_comfy_queue(cq, prompt_id):
                            missing_after_stop += 1
                            if missing_after_stop >= 2:
                                raise pipeline.JobInterruptedError("Generation stopped")
                        else:
                            missing_after_stop = 0
                            if now - last_interrupt_retry >= 2.0:
                                last_interrupt_retry = now
                                if self._cancel_comfy_prompt(prompt_id) is False:
                                    self._set_progress(phase="Waiting for older ComfyUI to finish")
                    except pipeline.JobInterruptedError:
                        raise
                    except Exception as exc:
                        reason = getattr(exc, "reason", None)
                        is_timeout = (
                            isinstance(exc, TimeoutError)
                            or isinstance(reason, TimeoutError)
                            or "timed out" in str(exc).lower()
                        )
                        is_stop_conn_err = (
                            not is_timeout
                            and isinstance(exc, (urllib.error.URLError, ConnectionRefusedError, ConnectionResetError))
                            and not isinstance(exc, urllib.error.HTTPError)
                        )
                        if is_stop_conn_err:
                            missing_after_stop += 1
                            if missing_after_stop >= 2:
                                raise pipeline.JobInterruptedError("Generation stopped")
                        else:
                            missing_after_stop = 0
                elif was_recovered or (now - monitor_started >= max(5.0, self._poll_interval * 5)):
                    try:
                        cq = comfy.get_comfy_queue(timeout=3.0)
                        if isinstance(cq, dict) and ("queue_running" in cq or "queue_pending" in cq):
                            if _is_prompt_in_comfy_queue(cq, prompt_id):
                                missing_in_comfy = 0
                            else:
                                missing_in_comfy += 1
                                if missing_in_comfy >= 3:
                                    # Final history check before declaring lost
                                    final_res = pipeline.check_and_finish(ctx)
                                    if final_res is not None:
                                        return final_res
                                    if was_recovered:
                                        raise _RequeueRecoveredJobError(
                                            "Recovered job no longer exists in ComfyUI"
                                        )
                                    raise RuntimeError(
                                        "Job disappeared from ComfyUI (ComfyUI may have restarted)"
                                    )
                    except (_RequeueRecoveredJobError, RuntimeError, pipeline.JobInterruptedError):
                        raise
                    except urllib.error.HTTPError as exc:
                        consecutive_finish_errors += 1
                        print(f"[QUEUE] final check_and_finish HTTP error ({consecutive_finish_errors}): {exc}", flush=True)
                        if consecutive_finish_errors >= 4:
                            raise RuntimeError(pipeline.format_comfy_error(exc))
                    except Exception as exc:
                        if not isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, OSError)):
                            print(f"[QUEUE] final check warning: {exc}", flush=True)

        return None


_DEFAULT_QUEUE: JobQueue | None = None
_DEFAULT_LOCK = threading.Lock()


def get_queue() -> JobQueue:
    global _DEFAULT_QUEUE
    with _DEFAULT_LOCK:
        if _DEFAULT_QUEUE is None:
            _DEFAULT_QUEUE = JobQueue()
        return _DEFAULT_QUEUE
