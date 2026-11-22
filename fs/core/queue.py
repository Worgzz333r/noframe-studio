# -*- coding: utf-8 -*-
"""NoFrame Studio — Two-layer persistent generation queue (fs_jobs.json, depth=1 in ComfyUI, WS + polling fallback)."""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from fs.core import comfy, config, pipeline

try:
    import websocket as _websocket_mod
except ImportError:  # pragma: no cover
    _websocket_mod = None


EmitterFn = Callable[[str, dict[str, Any]], None]
WsFactoryFn = Callable[[str, float], Any]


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
        self._jobs_file = Path(jobs_file) if jobs_file else (config.ROOT_DIR / "fs_jobs.json")
        self._staging_root = (
            Path(staging_root) if staging_root else (Path(config.history_dir()) / "queue_staging")
        )
        self._emitter: EmitterFn | None = emitter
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
        self._active_ws: Any = None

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
        self._jobs_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "paused": self._paused,
            "current_job": self._current,
            "items": self._items,
        }
        tmp = self._jobs_file.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self._jobs_file)

    def _load_unlocked(self) -> None:
        if not self._jobs_file.is_file():
            return
        try:
            with open(self._jobs_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("fs_jobs.json root must be object")
            self._paused = bool(data.get("paused", False))
            cur = data.get("current_job")
            self._current = cur if isinstance(cur, dict) else None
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
        if sdir and os.path.isdir(sdir):
            shutil.rmtree(sdir, ignore_errors=True)

    def _cleanup_orphan_staging_unlocked(self) -> None:
        if not self._staging_root.is_dir():
            return
        keep_ids: set[str] = set()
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
            "model": str(params.get("model") or "uc_int8"),
            "steps": int(params.get("steps", 25)),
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
                "progress_pct": self._progress_pct if has_current else 0,
                "phase": self._phase if has_current else "",
                "items": [
                    self._serialize_job_summary(it, position=idx + 1)
                    for idx, it in enumerate(self._items)
                ],
            }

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
        """Recover unfinished or completed-while-down jobs from fs_jobs.json on startup."""
        recovered_done = 0
        resumed_active = 0
        requeued = 0
        dropped = 0
        done_events: list[dict[str, Any]] = []

        with self._lock:
            if not already_loaded:
                self._load_unlocked()
            cur = self._current
            if cur is not None:
                ctx = cur.get("ctx")
                if not isinstance(ctx, dict) or not ctx.get("prompt_id"):
                    # Crashed before submission -> re-queue at front
                    cur["status"] = "queued"
                    cur["started_at"] = None
                    cur["ctx"] = None
                    self._items.insert(0, cur)
                    self._current = None
                    requeued += 1
                else:
                    pid = str(ctx["prompt_id"])
                    try:
                        hist = comfy.get_history(pid, timeout=5.0)
                        entry = hist.get(pid)
                        if entry:
                            try:
                                res = pipeline.check_and_finish(ctx, history_entry=entry)
                                if res is not None:
                                    recovered_done += 1
                                    done_events.append(self._make_job_done_payload(cur, res))
                                    self._cleanup_staging(cur)
                                    self._current = None
                                else:
                                    resumed_active += 1
                            except Exception as exc:
                                print(f"[QUEUE RECOVER] job {cur['job_id']} ended with error: {exc}", flush=True)
                                self._cleanup_staging(cur)
                                self._current = None
                                dropped += 1
                        else:
                            # Not in history yet: check if still in ComfyUI's live queue
                            try:
                                cq = comfy.get_comfy_queue(timeout=5.0)
                                in_comfy = _is_prompt_in_comfy_queue(cq, pid)
                            except Exception:
                                in_comfy = True
                            if in_comfy:
                                resumed_active += 1
                                self._phase = "Resuming in ComfyUI"
                            else:
                                # ComfyUI restarted and lost this prompt -> re-queue cleanly
                                cur["status"] = "queued"
                                cur["started_at"] = None
                                cur["ctx"] = None
                                self._items.insert(0, cur)
                                self._current = None
                                requeued += 1
                    except Exception:
                        # ComfyUI offline right now -> keep current_job so worker waits/monitors once up
                        resumed_active += 1
                        self._phase = "Waiting for ComfyUI"

            self._cleanup_orphan_staging_unlocked()
            self._save_unlocked()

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
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._load_unlocked()
            if not recover_async:
                self.recover_on_start(already_loaded=True)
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
        self._close_active_ws()
        with self._cond:
            self._cond.notify_all()
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=timeout)
        self._thread = None

    # ---------------- Queue Mutations ----------------

    def enqueue(
        self,
        params: dict[str, Any],
        file_bytes: dict[str, bytes | None] | None = None,
        file_paths: dict[str, str | None] | None = None,
    ) -> dict[str, Any]:
        """Stage input files into history/queue_staging/{job_id}/ and append job to local queue."""
        job_id = f"job_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        staging_dir = self._staging_root / job_id
        staging_dir.mkdir(parents=True, exist_ok=True)
        staged_files: dict[str, str | None] = {"image": None, "mask": None, "ref2": None, "ref3": None}

        try:
            for slot in ("image", "mask", "ref2", "ref3"):
                raw_b = (file_bytes or {}).get(slot)
                src_p = (file_paths or {}).get(slot)
                if raw_b:
                    dst = staging_dir / f"{slot}.png"
                    dst.write_bytes(raw_b)
                    staged_files[slot] = str(dst)
                elif src_p and os.path.isfile(src_p):
                    ext = os.path.splitext(src_p)[1] or ".png"
                    dst = staging_dir / f"{slot}{ext}"
                    shutil.copyfile(src_p, dst)
                    staged_files[slot] = str(dst)

            # Enforce mask.size == image.size upfront before queuing
            if staged_files["image"] and staged_files["mask"]:
                pipeline.validate_mask_dimensions(staged_files["image"], staged_files["mask"])
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

        job = {
            "job_id": job_id,
            "created_at": time.time(),
            "started_at": None,
            "status": "queued",
            "params": dict(params or {}),
            "staging_dir": str(staging_dir),
            "files": staged_files,
            "ctx": None,
        }

        with self._cond:
            self._items.append(job)
            position = len(self._items) + (1 if self._current is not None else 0)
            self._save_unlocked()
            self._cond.notify_all()

        self._emit("queue_state", self.snapshot())
        return {"job_id": job_id, "position": position}

    def pause(self) -> dict[str, Any]:
        with self._cond:
            self._paused = True
            self._save_unlocked()
        snap = self.snapshot()
        self._emit("queue_state", snap)
        return snap

    def resume(self) -> dict[str, Any]:
        with self._cond:
            self._paused = False
            self._save_unlocked()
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
            self._items = new_items
            self._save_unlocked()
        snap = self.snapshot()
        self._emit("queue_state", snap)
        return snap

    def cancel_job(self, job_id: str) -> bool:
        removed_job: dict[str, Any] | None = None
        with self._cond:
            for idx, it in enumerate(self._items):
                if it.get("job_id") == job_id:
                    removed_job = self._items.pop(idx)
                    break
            if removed_job is not None:
                self._save_unlocked()
        if removed_job is None:
            return False
        self._cleanup_staging(removed_job)
        self._emit("queue_state", self.snapshot())
        return True

    def stop_current(self) -> bool:
        with self._cond:
            if self._current is None:
                return False
            self._stop_requested = True
            has_pid = bool((self._current.get("ctx") or {}).get("prompt_id"))
            self._phase = "Stopping…"
            self._cond.notify_all()

        self._emit("queue_state", self.snapshot())
        if has_pid:
            try:
                comfy.interrupt(timeout=5.0)
            except Exception as exc:
                print(f"[QUEUE] ComfyUI /interrupt warning: {exc}", flush=True)
        return True

    def stop_all(self) -> dict[str, Any]:
        dropped: list[dict[str, Any]] = []
        with self._cond:
            dropped = list(self._items)
            self._items = []
            self._paused = False
            self._save_unlocked()
            self._cond.notify_all()
        for job in dropped:
            self._cleanup_staging(job)
        self.stop_current()
        snap = self.snapshot()
        self._emit("queue_state", snap)
        return snap

    # ---------------- Worker Execution ----------------

    def _close_active_ws(self) -> None:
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
            "out_url": f"/media/history/{gen_id}/out" if rec.get("out") else None,
            "raw_url": f"/media/history/{gen_id}/raw" if rec.get("raw") else None,
            "ref_url": f"/media/history/{gen_id}/ref" if rec.get("ref") else None,
        }

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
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
                    self._save_unlocked()
                else:
                    job = self._current
                    if not job.get("started_at"):
                        job["started_at"] = time.time()
                    self._stop_requested = False

            self._emit("queue_state", self.snapshot())
            self._execute_current_job(job)

    def _open_ws(self) -> Any:
        try:
            url = comfy.comfy_ws_url(self.client_id)
            ws = self._ws_factory(url, 2.0)
            self._active_ws = ws
            return ws
        except Exception:
            return None

    def _execute_current_job(self, job: dict[str, Any]) -> None:
        ws = None
        try:
            was_recovered = False
            ctx = job.get("ctx")
            if not isinstance(ctx, dict) or not ctx.get("prompt_id"):
                ws = self._open_ws()
                ctx = pipeline.prepare_and_submit(
                    job,
                    client_id=self.client_id,
                    on_phase=lambda ph: self._set_progress(phase=ph),
                    should_abort=lambda: self._stop_requested or self._stop_event.is_set(),
                )
                with self._lock:
                    job["ctx"] = ctx
                    self._phase = "Queued in ComfyUI"
                    self._save_unlocked()
                self._emit("queue_state", self.snapshot())
            else:
                was_recovered = True
                ws = self._open_ws()

            result = self._monitor_until_done(ctx, ws, was_recovered=was_recovered)
            if result is None and self._stop_event.is_set():
                # Graceful server shutdown while ComfyUI keeps running: preserve fs_jobs.json for recovery!
                return

            done_payload = self._make_job_done_payload(job, result)
            with self._lock:
                self._current = None
                self._progress_pct = 0
                self._phase = ""
                self._stop_requested = False
                self._save_unlocked()
            self._cleanup_staging(job)
            self._emit("job_done", done_payload)
            self._emit("queue_state", self.snapshot())

        except pipeline.JobInterruptedError as exc:
            with self._lock:
                self._current = None
                self._progress_pct = 0
                self._phase = ""
                self._stop_requested = False
                self._save_unlocked()
            self._cleanup_staging(job)
            self._emit(
                "job_error",
                {"job_id": job["job_id"], "interrupted": True, "message": str(exc) or "Generation stopped"},
            )
            self._emit("queue_state", self.snapshot())

        except Exception as exc:
            if self._stop_event.is_set():
                return
            with self._lock:
                self._current = None
                self._progress_pct = 0
                self._phase = ""
                self._stop_requested = False
                self._save_unlocked()
            self._cleanup_staging(job)
            self._emit(
                "job_error",
                {"job_id": job["job_id"], "interrupted": False, "message": str(exc)},
            )
            self._emit("queue_state", self.snapshot())
        finally:
            self._close_active_ws()

    def _monitor_until_done(
        self, ctx: dict[str, Any], ws: Any, *, was_recovered: bool = False
    ) -> dict[str, Any] | None:
        prompt_id = str(ctx["prompt_id"])
        last_poll = 0.0
        missing_after_stop = 0
        missing_recovered = 0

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
                            raise RuntimeError(str(emsg))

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
                try:
                    res = pipeline.check_and_finish(ctx)
                    if res is not None:
                        return res
                except pipeline.JobInterruptedError:
                    raise
                except RuntimeError:
                    raise
                except Exception:
                    # Transient ComfyUI HTTP hiccup -> keep polling
                    pass

                if self._stop_requested:
                    try:
                        cq = comfy.get_comfy_queue(timeout=3.0)
                        if not _is_prompt_in_comfy_queue(cq, prompt_id):
                            missing_after_stop += 1
                            if missing_after_stop >= 2:
                                raise pipeline.JobInterruptedError("Generation stopped")
                    except pipeline.JobInterruptedError:
                        raise
                    except Exception:
                        missing_after_stop += 1
                        if missing_after_stop >= 3:
                            raise pipeline.JobInterruptedError("Generation stopped")
                elif was_recovered:
                    try:
                        cq = comfy.get_comfy_queue(timeout=3.0)
                        if _is_prompt_in_comfy_queue(cq, prompt_id):
                            missing_recovered = 0
                        else:
                            missing_recovered += 1
                            if missing_recovered >= 3:
                                raise RuntimeError("Recovered job no longer exists in ComfyUI")
                    except RuntimeError:
                        raise
                    except Exception:
                        # ComfyUI still offline — keep waiting
                        pass

        return None


_DEFAULT_QUEUE: JobQueue | None = None
_DEFAULT_LOCK = threading.Lock()


def get_queue() -> JobQueue:
    global _DEFAULT_QUEUE
    with _DEFAULT_LOCK:
        if _DEFAULT_QUEUE is None:
            _DEFAULT_QUEUE = JobQueue()
        return _DEFAULT_QUEUE
