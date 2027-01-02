# -*- coding: utf-8 -*-
"""NoFrame Studio — Dev-only debug & QA API routes (mounted ONLY when FS_DEV_TOOLS=1)."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Literal

import psutil
from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from fs.core import history as history_core, queue as queue_core

router = APIRouter(prefix="/api/dev", tags=["dev"])

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
LOGS_DIR = ROOT_DIR / "logs"

_ALLOWED_FAMILIES = ("qwen21", "flux2_klein", "z_image_turbo")
_LOG_ALLOWLIST = {
    "ui": LOGS_DIR / "ui_log.txt",
    "tray": LOGS_DIR / "tray_log.txt",
    "setup": LOGS_DIR / "setup_log.txt",
}

_task_lock = threading.RLock()
_active_proc: subprocess.Popen[str] | None = None
_stop_requested = False
_task_state: dict[str, Any] = {
    "kind": "",
    "command_label": "",
    "running": False,
    "started_at": None,
    "ended_at": None,
    "returncode": None,
}
_task_logs: deque[str] = deque(maxlen=400)


class SmokeStartBody(BaseModel):
    families: list[str] = Field(default_factory=lambda: list(_ALLOWED_FAMILIES))
    skip_llm: bool = False
    skip_sam: bool = False
    skip_queue: bool = False
    size: int = 512
    steps: int = 4


class TestsStartBody(BaseModel):
    preset: Literal["quick", "readiness", "js", "snippets"] = "quick"


class QueueErrorTriggerBody(BaseModel):
    action: Literal["inject", "clear"] = "inject"
    message: str = ""


def _append_log(line: str) -> None:
    clean = str(line).rstrip("\r\n")
    with _task_lock:
        _task_logs.append(clean)


def _terminate_proc_tree(proc: subprocess.Popen[str] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        parent = psutil.Process(proc.pid)
        children = parent.children(recursive=True)
        for ch in children:
            try:
                ch.terminate()
            except Exception:
                pass
        parent.terminate()
        _gone, alive = psutil.wait_procs([*children, parent], timeout=3.0)
        for p in alive:
            try:
                p.kill()
            except Exception:
                pass
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def shutdown_dev_tasks() -> None:
    """Terminate any running background dev task on server teardown."""
    global _stop_requested
    with _task_lock:
        _stop_requested = True
        proc = _active_proc
    _terminate_proc_tree(proc)


def _task_snapshot() -> dict[str, Any]:
    with _task_lock:
        return {
            **_task_state,
            "logs": list(_task_logs),
        }


def _launch_sequence(kind: str, label: str, commands: list[tuple[str, list[str]]]) -> bool:
    """Launch one or more allowlisted commands sequentially in a background thread."""
    global _active_proc, _stop_requested
    with _task_lock:
        if _task_state["running"]:
            return False
        _stop_requested = False
        _task_logs.clear()
        _task_state.update(
            {
                "kind": kind,
                "command_label": label,
                "running": True,
                "started_at": time.time(),
                "ended_at": None,
                "returncode": None,
            }
        )

    def _runner() -> None:
        global _active_proc
        final_rc = 0
        env = dict(os.environ, PYTHONUTF8="1", FS_NO_POPUP="1")
        for k in ("FS_DEV_TOOLS", "FS_PORT", "FS_TRAY_TOKEN", "FS_TRAY_PORT"):
            env.pop(k, None)
        try:
            for step_name, cmd in commands:
                with _task_lock:
                    if _stop_requested:
                        _append_log("[DEV] Task stopped by user.")
                        final_rc = 130
                        break
                _append_log(f"=== {step_name} ===")
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(ROOT_DIR),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                with _task_lock:
                    _active_proc = proc
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    _append_log(raw_line)
                proc.wait()
                with _task_lock:
                    _active_proc = None
                if proc.returncode != 0:
                    final_rc = int(proc.returncode or 1)
                    _append_log(f"[DEV] Step '{step_name}' exited with code {final_rc}")
                    break
            if final_rc == 0:
                _append_log("[DEV] Completed successfully (exit code 0).")
        except Exception as exc:
            final_rc = 1
            _append_log(f"[DEV] Error: {exc}")
        finally:
            with _task_lock:
                _active_proc = None
                _task_state["running"] = False
                _task_state["ended_at"] = time.time()
                _task_state["returncode"] = final_rc

    t = threading.Thread(target=_runner, name=f"dev-{kind}", daemon=True)
    t.start()
    return True


def _build_test_commands(preset: str) -> list[tuple[str, list[str]]]:
    py = sys.executable
    node = shutil.which("node") or "node"
    js_tests = [
        node,
        "--test",
        "tests/prompt.test.mjs",
        "tests/aspect.test.mjs",
        "tests/library_helpers.test.mjs",
        "tests/model_guards.test.mjs",
    ]
    py_compile_cmd = [
        py,
        "-c",
        (
            "import py_compile, pathlib; "
            "files = ['app_comfy.py', 'fs_tray.py', 'fs/__init__.py'] + "
            "[str(p) for g in ('fs/api/*.py', 'fs/core/*.py', 'tests/*.py') for p in sorted(pathlib.Path('.').glob(g))]; "
            "[py_compile.compile(f, doraise=True) for f in files]; "
            "print(f'py_compile OK ({len(files)} files)')"
        ),
    ]
    readiness_cmd = [py, "-m", "unittest", "tests.test_release_readiness", "-v"]
    snippets_cmd = [py, "-X", "utf8", "tests/snippet_matrix.py"]
    node_check_cmd = [
        py,
        "-c",
        (
            "import pathlib, shutil, subprocess, sys; "
            "node = shutil.which('node') or 'node'; "
            "files = sorted(pathlib.Path('frontend/js').glob('*.js')) + sorted(pathlib.Path('frontend/js/locales').glob('*.js')); "
            "[subprocess.run([node, '--check', str(f)], check=True) for f in files]; "
            "print(f'node --check OK ({len(files)} files)')"
        ),
    ]

    if preset == "readiness":
        return [("Release Readiness", readiness_cmd)]
    if preset == "js":
        return [("JS Unit Tests", js_tests), ("JS Syntax Check", node_check_cmd)]
    if preset == "snippets":
        return [("Snippet Matrix", snippets_cmd)]
    return [
        ("Python Compile", py_compile_cmd),
        ("Release Readiness", readiness_cmd),
        ("JS Unit Tests", js_tests),
    ]


@router.get("/status")
async def get_dev_status():
    from fs.api import routes_system

    stats = await asyncio.to_thread(routes_system.collect_system_stats, cache_readiness=True)
    q_snap = await asyncio.to_thread(queue_core.get_queue().snapshot)
    return {
        "ok": True,
        "system": stats,
        "queue": {
            "paused": bool(q_snap.get("paused")),
            "waiting_count": len(q_snap.get("items") or []),
            "running": bool(q_snap.get("current_job")),
            "last_error": q_snap.get("last_error"),
        },
        "task": _task_snapshot(),
    }


@router.get("/logs")
def get_dev_logs(source: str = Query("ui"), lines: int = Query(120, ge=10, le=500)):
    key = source.strip().lower()
    if key not in _LOG_ALLOWLIST:
        return JSONResponse({"ok": False, "error": "invalid_log_source"}, status_code=400)
    target = _LOG_ALLOWLIST[key]
    if not target.is_file():
        return {"ok": True, "source": key, "exists": False, "content": f"({target.name} not found)"}
    try:
        raw = target.read_text(encoding="utf-8", errors="replace").splitlines()
        return {"ok": True, "source": key, "exists": True, "content": "\n".join(raw[-lines:])}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@router.post("/cleanup")
async def post_dev_cleanup():
    res = await asyncio.to_thread(history_core.cleanup_temp_and_logs)
    return {"ok": True, "result": res}


@router.post("/smoke/start")
def post_smoke_start(body: SmokeStartBody):
    families = [f.strip() for f in body.families if f.strip()]
    if not families:
        return JSONResponse({"ok": False, "error": "select_at_least_one_family"}, status_code=400)
    bad = [f for f in families if f not in _ALLOWED_FAMILIES]
    if bad:
        return JSONResponse({"ok": False, "error": f"invalid_families: {bad}"}, status_code=400)

    size = max(256, min(1024, (int(body.size) // 32) * 32))
    steps = max(1, min(30, int(body.steps)))
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        str(ROOT_DIR / "tests" / "smoke_live_gpu.py"),
        "--families",
        ",".join(families),
        "--size",
        str(size),
        "--steps",
        str(steps),
    ]
    if body.skip_llm:
        cmd.append("--skip-llm")
    if body.skip_sam:
        cmd.append("--skip-sam")
    if body.skip_queue:
        cmd.append("--skip-queue")

    started = _launch_sequence("smoke", f"Live GPU Smoke ({', '.join(families)})", [("Live GPU Smoke", cmd)])
    if not started:
        return JSONResponse({"ok": False, "error": "task_already_running"}, status_code=409)
    return {"ok": True, "task": _task_snapshot()}


@router.post("/tests/start")
def post_tests_start(body: TestsStartBody):
    cmds = _build_test_commands(body.preset)
    started = _launch_sequence("tests", f"Auto-tests ({body.preset})", cmds)
    if not started:
        return JSONResponse({"ok": False, "error": "task_already_running"}, status_code=409)
    return {"ok": True, "task": _task_snapshot()}


@router.post("/task/stop")
def post_task_stop():
    global _stop_requested
    with _task_lock:
        _stop_requested = True
        proc = _active_proc
        was_running = bool(_task_state["running"])
    _terminate_proc_tree(proc)
    return {"ok": True, "was_running": was_running}


@router.post("/ui-trigger/queue-error")
def post_ui_trigger_queue_error(body: QueueErrorTriggerBody):
    from fs.api import app as app_mod

    snap = queue_core.get_queue().snapshot()
    if body.action == "inject":
        token = body.message.strip() or (
            "SimulatedQueueError_UnbrokenLongToken_" + ("ABCDEF1234567890" * 10) + "_END"
        )
        snap = dict(snap)
        snap["last_error"] = {
            "job_id": "dev_sim_err",
            "error": token,
            "finished_at": time.time(),
        }
    else:
        snap = dict(snap)
        snap["last_error"] = None
    app_mod.broadcast_event("queue_state", snap)
    return {"ok": True, "action": body.action, "last_error": snap.get("last_error")}
