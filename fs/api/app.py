# -*- coding: utf-8 -*-
"""NoFrame Studio — FastAPI application, CSRF middleware, static mount, and SSE."""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
FRONTEND_DIR = ROOT_DIR / "frontend"

# Unique per server boot so browser clients detect restarts via SSE hello
BUILD_ID = f"{int(time.time())}-{secrets.token_hex(4)}"

_DEFAULT_PORT = os.environ.get("FS_PORT", "7870").strip() or "7870"
ALLOWED_HOSTS = {f"127.0.0.1:{_DEFAULT_PORT}", f"localhost:{_DEFAULT_PORT}"}
ALLOWED_ORIGINS = {
    f"http://127.0.0.1:{_DEFAULT_PORT}",
    f"http://localhost:{_DEFAULT_PORT}",
}
MUTATING_METHODS = {"POST", "PUT", "DELETE", "PATCH"}

from fs import APP_VERSION
from fs.api import routes_edit, routes_env, routes_library, routes_models, routes_studio, routes_system
from fs.core import env_installer, history as history_core, models_manager, queue as queue_core, sam_wand

def _dev_tools_enabled() -> bool:
    return os.environ.get("FS_DEV_TOOLS", "").strip() == "1"


_routes_dev_mod: Any = None
_shutdown_event: asyncio.Event | None = None
_event_loop: asyncio.AbstractEventLoop | None = None
_uvicorn_server: Any = None
_sse_subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]] | None]] = set()
_stats_task: asyncio.Task[None] | None = None
_cleanup_task: asyncio.Task[Any] | None = None


def register_uvicorn_server(server: Any) -> None:
    """Register the active Uvicorn server instance for graceful tray-initiated shutdown."""
    global _uvicorn_server
    _uvicorn_server = server


async def _system_stats_loop() -> None:
    """Broadcast system_stats over SSE every 4s while at least one client is connected."""
    shutdown_ev = get_shutdown_event()
    while not shutdown_ev.is_set():
        if _sse_subscribers:
            try:
                stats = await asyncio.to_thread(routes_system.collect_system_stats, cache_readiness=True)
                broadcast_event("system_stats", stats)
            except Exception:
                pass
        try:
            await asyncio.wait_for(shutdown_ev.wait(), timeout=4.0)
        except asyncio.TimeoutError:
            pass


def get_shutdown_event() -> asyncio.Event:
    global _shutdown_event
    if _shutdown_event is None:
        _shutdown_event = asyncio.Event()
    return _shutdown_event


def _broadcast_on_loop(event_type: str, payload: dict[str, Any]) -> None:
    dead: list[asyncio.Queue[tuple[str, dict[str, Any]] | None]] = []
    for q in list(_sse_subscribers):
        try:
            q.put_nowait((event_type, payload))
        except asyncio.QueueFull:
            # Force slow/backgrounded client to disconnect and reconnect cleanly instead of becoming a zombie
            dead.append(q)
            while True:
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    break
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
    for q in dead:
        _sse_subscribers.discard(q)


def broadcast_event(event_type: str, payload: dict[str, Any]) -> None:
    """Thread-safe SSE broadcast to all connected clients without blocking."""
    loop = _event_loop
    if loop is None or not loop.is_running():
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        _broadcast_on_loop(event_type, payload)
    else:
        try:
            loop.call_soon_threadsafe(_broadcast_on_loop, event_type, payload)
        except RuntimeError:
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Lightweight startup (<50ms) so startup.html and fs_tray.py get HTTP 200 immediately."""
    global _stats_task, _cleanup_task, _event_loop
    _event_loop = asyncio.get_running_loop()
    ev = get_shutdown_event()
    ev.clear()
    jq = queue_core.get_queue()
    jq.set_emitter(broadcast_event)
    jq.start(recover_async=True)
    dm = models_manager.get_downloader()
    dm.set_emitter(broadcast_event)
    hydrate_task = asyncio.create_task(asyncio.to_thread(dm.hydrate_partials_from_disk))
    ei = env_installer.get_installer()
    ei.set_emitter(broadcast_event)
    sam_wand.preload_async()
    _stats_task = asyncio.create_task(_system_stats_loop())
    _cleanup_task = asyncio.create_task(asyncio.to_thread(history_core.cleanup_temp_and_logs))
    try:
        yield
    finally:
        ev.set()
        await asyncio.to_thread(ei.cancel_install, "comfy")
        await asyncio.to_thread(ei.cancel_install, "llm")
        await asyncio.to_thread(dm.stop, 2.0)
        await asyncio.to_thread(jq.stop, 2.0)
        if _routes_dev_mod is not None:
            await asyncio.to_thread(_routes_dev_mod.shutdown_dev_tasks)
        for t in (_stats_task, _cleanup_task, hydrate_task):
            if t is not None:
                t.cancel()
                try:
                    await t
                except BaseException:
                    pass
        _stats_task = None
        _cleanup_task = None
        _event_loop = None


app = FastAPI(title="NoFrame Studio", docs_url=None, redoc_url=None, lifespan=lifespan)
app.include_router(routes_system.router)
app.include_router(routes_models.router)
app.include_router(routes_env.router)
app.include_router(routes_studio.router)
app.include_router(routes_library.router)
app.include_router(routes_edit.router)

if _dev_tools_enabled():
    try:
        from fs.api import routes_dev as _routes_dev_mod  # type: ignore[no-redef]

        app.include_router(_routes_dev_mod.router)
    except ImportError:
        _routes_dev_mod = None


@app.middleware("http")
async def host_and_csrf_guard(request: Request, call_next):
    """Protect localhost API and media against DNS-rebinding and cross-origin CSRF."""
    host = (request.headers.get("host") or "").strip().lower()
    if host not in ALLOWED_HOSTS:
        return JSONResponse({"error": "invalid_host"}, status_code=403)

    if request.method.upper() in MUTATING_METHODS:
        origin = (request.headers.get("origin") or "").strip().lower()
        if origin not in ALLOWED_ORIGINS:
            return JSONResponse({"error": "invalid_origin"}, status_code=403)

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    if request.method.upper() == "GET" and request.url.path == "/api/health":
        response.headers.setdefault("Access-Control-Allow-Origin", "*")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "cross-origin")
    else:
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    if request.url.path == "/" or request.url.path.startswith(("/js/", "/css/")):
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


@app.get("/", include_in_schema=False)
def serve_index():
    return FileResponse(FRONTEND_DIR / "index.html", media_type="text/html; charset=utf-8")


@app.get("/favicon.ico", include_in_schema=False)
def serve_favicon():
    return FileResponse(FRONTEND_DIR / "assets" / "favicon.png", media_type="image/png")


@app.get("/api/health")
async def api_health():
    payload: dict[str, Any] = {
        "status": "ok",
        "app": "noframe_studio",
        "version": APP_VERSION,
        "build_id": BUILD_ID,
    }
    if _dev_tools_enabled() and _routes_dev_mod is not None:
        payload["dev_tools"] = True
    return payload


@app.post("/api/internal/shutdown")
async def api_internal_shutdown(request: Request):
    expected = os.environ.get("FS_TRAY_TOKEN", "").strip()
    provided = (request.headers.get("x-fs-token") or "").strip()
    if not expected or not provided or not hmac.compare_digest(provided, expected):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    get_shutdown_event().set()
    if _uvicorn_server is not None:
        _uvicorn_server.should_exit = True
    return {"ok": True}


@app.get("/api/events")
async def api_events(request: Request):
    """Server-Sent Events stream with hello(build_id), queue_state, and 15s heartbeat."""
    q: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue(maxsize=64)
    shutdown_ev = get_shutdown_event()

    def _fmt(event: str, data: dict[str, Any]) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    async def event_stream():
        _sse_subscribers.add(q)
        try:
            yield _fmt("hello", {"build_id": BUILD_ID})
            snap = await asyncio.to_thread(queue_core.get_queue().snapshot)
            yield _fmt("queue_state", snap)
            while not shutdown_ev.is_set():
                if await request.is_disconnected():
                    break
                get_task = asyncio.create_task(q.get())
                stop_task = asyncio.create_task(shutdown_ev.wait())
                try:
                    done, pending = await asyncio.wait(
                        {get_task, stop_task},
                        timeout=15.0,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for t in (get_task, stop_task):
                        if not t.done():
                            t.cancel()
                            try:
                                await t
                            except BaseException:
                                pass
                if stop_task in done or shutdown_ev.is_set():
                    break
                if get_task in done:
                    item = get_task.result()
                    if item is None:
                        # Slow client overflowed queue; close cleanly so browser reconnects with fresh snapshot
                        break
                    ev_type, payload = item
                    yield _fmt(ev_type, payload)
                else:
                    yield ": ping\n\n"
        finally:
            _sse_subscribers.discard(q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# Mount static frontend bundles (offline-only, zero external CDNs)
if (FRONTEND_DIR / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIR / "assets")), name="assets")
if (FRONTEND_DIR / "css").is_dir():
    app.mount("/css", StaticFiles(directory=str(FRONTEND_DIR / "css")), name="css")
if (FRONTEND_DIR / "js").is_dir():
    app.mount("/js", StaticFiles(directory=str(FRONTEND_DIR / "js")), name="js")
