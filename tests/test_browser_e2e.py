# -*- coding: utf-8 -*-
"""Headless Chromium (Edge/Chrome) CDP E2E smoke test for NoFrame Studio UI."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

import uvicorn
import websocket

from fs.api import app as app_mod
from fs.core import config, history, pills, queue as queue_mod, sliders


def _find_chromium_binary() -> str | None:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _CdpClient:
    """Minimal synchronous Chrome DevTools Protocol client over websocket-client."""

    def __init__(self, ws_url: str) -> None:
        self.ws = websocket.create_connection(ws_url, timeout=10.0, suppress_origin=True)
        self._seq = 0
        self.exceptions: list[str] = []
        self.console_errors: list[str] = []
        self.http_errors: list[str] = []
        self.failed_loads: list[str] = []

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass

    def _record_event(self, msg: dict) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            text = details.get("text") or "JS exception"
            exc_desc = (details.get("exception") or {}).get("description") or ""
            self.exceptions.append(f"{text}: {exc_desc}".strip(": "))
        elif method == "Runtime.consoleAPICalled":
            if params.get("type") == "error":
                args = params.get("args") or []
                parts = []
                for a in args:
                    if isinstance(a, dict):
                        parts.append(str(a.get("description") or a.get("value") or a.get("type") or ""))
                joined = " ".join(p for p in parts if p).strip()
                self.console_errors.append(joined or "console.error")
        elif method == "Network.responseReceived":
            resp = params.get("response") or {}
            status = int(resp.get("status") or 0)
            url = str(resp.get("url") or "")
            if status >= 400:
                self.http_errors.append(f"{status} {url}")
        elif method == "Network.loadingFailed":
            err_text = str(params.get("errorText") or "")
            # Ignore expected aborted SSE stream when navigating away/tearing down
            if "ERR_ABORTED" not in err_text:
                self.failed_loads.append(err_text)

    def call(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        self._seq += 1
        req_id = self._seq
        self.ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = self.ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result") or {}
            self._record_event(msg)
        raise TimeoutError(f"Timed out waiting for CDP response to {method}")

    def eval_js(self, expr: str, *, await_promise: bool = True):
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            raise AssertionError(f"Browser eval error: {details}")
        return (res.get("result") or {}).get("value")

    def drain_events(self, wait_s: float = 0.15) -> None:
        self.ws.settimeout(wait_s)
        try:
            while True:
                raw = self.ws.recv()
                self._record_event(json.loads(raw))
        except Exception:
            pass
        finally:
            self.ws.settimeout(10.0)


class TestBrowserE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._browser_bin = _find_chromium_binary()
        if not self._browser_bin:
            self.skipTest("Neither Edge nor Chrome is installed on this machine")

        self._tmp_ctx = tempfile.TemporaryDirectory(prefix="fs_e2e_", ignore_cleanup_errors=True)
        self._tmp = Path(self._tmp_ctx.name)
        self._hist_dir = self._tmp / "history"
        self._hist_dir.mkdir(parents=True, exist_ok=True)
        self._cfg_file = self._tmp / "app_config.json"
        self._ui_file = self._tmp / "ui_settings_v2.json"
        self._jobs_file = self._tmp / "fs_jobs.json"
        self._staging = self._tmp / "staging"
        self._profile_dir = self._tmp / "browser_profile"
        self._profile_dir.mkdir(parents=True, exist_ok=True)

        # Use isolated, unconfigured engine paths for the first-launch flow.
        missing_comfy = self._tmp / "missing_comfy"
        missing_llm = self._tmp / "missing_llm"

        self._q = queue_mod.JobQueue(
            jobs_file=self._jobs_file,
            staging_root=self._staging,
            ws_factory=lambda _u, _t: None,
            poll_interval=0.2,
        )
        self._q.pause()

        self._app_port = _free_port()
        self._orig_hosts = set(app_mod.ALLOWED_HOSTS)
        self._orig_origins = set(app_mod.ALLOWED_ORIGINS)
        app_mod.ALLOWED_HOSTS.add(f"127.0.0.1:{self._app_port}")
        app_mod.ALLOWED_ORIGINS.add(f"http://127.0.0.1:{self._app_port}")

        self._patches = [
            mock.patch.object(app_mod, "_shutdown_event", None),
            mock.patch.object(config, "APP_CONFIG_PATH", self._cfg_file),
            mock.patch.object(config, "UI_SETTINGS_V2_PATH", self._ui_file),
            mock.patch.object(pills, "PILLS_FILE", str(self._tmp / "pills.json")),
            mock.patch.object(sliders, "SLIDERS_FILE", str(self._tmp / "sliders.json")),
            mock.patch.object(config, "history_dir", return_value=str(self._hist_dir)),
            mock.patch.object(config, "comfy_dir", return_value=str(missing_comfy)),
            mock.patch.object(config, "llm_dir", return_value=str(missing_llm)),
            mock.patch.object(config, "resolve_comfy_python", return_value=""),
            mock.patch.object(queue_mod, "get_queue", return_value=self._q),
            mock.patch("fs.core.comfy.check_comfy_online", return_value=False),
            mock.patch("fs.core.comfy.check_llm_online", return_value=False),
            mock.patch("fs.core.comfy.get_gpu_vram_stats", return_value={"gpu_name": "Test GPU", "vram_used_gb": 1.0, "vram_total_gb": 12.0, "vram_pct": 8}),
            # First launch must not inherit SAM weights installed on the host.
            mock.patch("fs.core.sam_wand._has_model_files", return_value=False),
            mock.patch("fs.core.sam_wand.preload_async"),
        ]
        for p in self._patches:
            p.start()
        config.reload_config()
        history._MIGRATED_PATH = None
        history._invalidate_cache()

        uv_cfg = uvicorn.Config(app_mod.app, host="127.0.0.1", port=self._app_port, log_level="warning")
        self._server = uvicorn.Server(uv_cfg)
        self._srv_thread = threading.Thread(target=self._server.run, daemon=True)
        self._srv_thread.start()

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self._app_port}/api/health", timeout=1.0) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.05)
        else:
            raise RuntimeError("Uvicorn test server did not start in time")

        self._cdp_port = _free_port()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._browser_proc = subprocess.Popen(
            [
                self._browser_bin,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                f"--remote-debugging-port={self._cdp_port}",
                f"--user-data-dir={self._profile_dir}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        self._cdp: _CdpClient | None = None

    def tearDown(self) -> None:
        if self._cdp is not None:
            self._cdp.close()
        if getattr(self, "_browser_proc", None) is not None:
            try:
                self._browser_proc.terminate()
                self._browser_proc.wait(timeout=5.0)
            except Exception:
                try:
                    self._browser_proc.kill()
                    self._browser_proc.wait(timeout=3.0)
                except Exception:
                    pass
        if getattr(self, "_server", None) is not None:
            self._server.should_exit = True
            self._srv_thread.join(timeout=5.0)
        self._q.stop(timeout=2.0)
        app_mod.ALLOWED_HOSTS.clear()
        app_mod.ALLOWED_HOSTS.update(self._orig_hosts)
        app_mod.ALLOWED_ORIGINS.clear()
        app_mod.ALLOWED_ORIGINS.update(self._orig_origins)
        for p in self._patches:
            p.stop()
        history._MIGRATED_PATH = None
        history._invalidate_cache()
        self._tmp_ctx.cleanup()

    def _connect_cdp(self) -> _CdpClient:
        deadline = time.monotonic() + 10.0
        ws_url = ""
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self._cdp_port}/json/list", timeout=1.0) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                    page = next((t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                    if page:
                        ws_url = page["webSocketDebuggerUrl"]
                        break
            except Exception:
                time.sleep(0.05)
        if not ws_url:
            raise RuntimeError("Could not connect to headless browser CDP target")
        client = _CdpClient(ws_url)
        client.call("Runtime.enable")
        client.call("Network.enable")
        client.call("Page.enable")
        self._cdp = client
        return client

    def test_editor_enhance_manual_edit_and_library_modifiers(self) -> None:
        cdp = self._connect_cdp()
        cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
        pill_rows = [{"id": "p421", "label": "Light", "text": "soft light"}]
        slider_rows = [{
            "id": "size", "label": "Size", "min": 0, "max": 2, "step": 1,
            "default": 0, "steps": {"1": "big sign", "2": "large sign"},
        }]
        with (
            mock.patch.object(pills, "load", return_value=pill_rows),
            mock.patch.object(sliders, "load", return_value=slider_rows),
            mock.patch("fs.core.enhancer.enhance_prompt", side_effect=[
                "two blue cups", "two white cups", "manual blue sign",
            ]) as enhance,
        ):
            result = cdp.eval_js("""
            (async () => {
              const el = id => document.getElementById(id);
              const deadline = Date.now() + 8000;
              while (!el('setup-dialog')?.open && Date.now() < deadline) {
                await new Promise(resolve => setTimeout(resolve, 60));
              }
              document.querySelector('[data-action="welcome-close"]').click();
              const { state } = await import('/js/state.js');
              const { triggerEnhance, loadRecordInEditor, refreshEditCatalogs } = await import('/js/edit.js');
              const setInput = (field, value) => {
                field.value = value;
                field.dispatchEvent(new Event('input', { bubbles: true }));
              };
              const final = el('final-prompt');
              const result = [];
              setInput(el('prompt-input'), 'Дві сині чашки');
              for (const manual of [null, null, 'manual sign']) {
                if (manual) setInput(final, manual);
                Object.assign(state.system, { llm_ready: true, llm_online: true });
                await triggerEnhance();
                result.push(final.value);
              }
              await refreshEditCatalogs();
              const pill = () => document.querySelector('[data-pill-id="p421"]');
              const slider = () => document.querySelector('[data-slider-id="size"]');
              pill().click();
              setInput(slider(), 1);
              result.push(final.value);
              await loadRecordInEditor({
                id: 'm4', prompt_raw: 'raw', prompt: final.value,
                params: { base_prompt: 'manual blue sign', pills: ['p421'], sliders: { size: 1 } },
              });
              result.push(el('prompt-input').value, final.value);
              pill().click();
              setInput(slider(), 0);
              result.push(final.value);
              return result;
            })()
            """)
        self.assertEqual([call.args[0] for call in enhance.call_args_list],
                         ["Дві сині чашки", "Дві сині чашки", "manual sign"])
        rendered = "manual blue sign, soft light, big sign"
        self.assertEqual(result, [
            "two blue cups", "two white cups", "manual blue sign",
            rendered, "raw", rendered, "manual blue sign",
        ])

    def test_canvas_replacement_undo_restores_mask_dimensions_and_source(self) -> None:
        cdp = self._connect_cdp()
        cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
        result = cdp.eval_js(
            """
            (async () => {
              if (document.readyState !== 'complete') {
                await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
              }
              const canvas = await import('/js/canvas.js');
              const edit = await import('/js/edit.js');
              const read = () => {
                const { w, h, hasMask, sourceGenId } = canvas.getCanvasState();
                const base = document.getElementById('mc-base');
                const pixel = w ? Array.from(base.getContext('2d').getImageData(0, 0, 1, 1).data) : [];
                return { w, h, hasMask, sourceGenId, pixel };
              };
              const png = (w, h, color) => {
                const scratch = document.createElement('canvas');
                scratch.width = w;
                scratch.height = h;
                const ctx = scratch.getContext('2d');
                ctx.fillStyle = color;
                ctx.fillRect(0, 0, w, h);
                return scratch.toDataURL();
              };
              const red = png(32, 24, 'red');
              const blue = png(40, 32, 'blue');
              const whiteMask = png(32, 24, 'white');
              await edit.loadRecordInEditor({
                id: 'gen_1', urls: { ref: red, mask: whiteMask }, params: {},
              });
              const first = read();
              canvas.clearCanvasMask();
              canvas.handleCanvasAction('mc-undo');
              const maskUndone = read();
              edit.onEditJobDone({ gen_id: 'gen_2', out_url: blue });
              await edit.handleEditAction('edit-result-to-canvas');
              const resultOnCanvas = read();
              await edit.handleEditAction('edit-result-to-canvas');
              const resultUndone = read();
              canvas.handleCanvasAction('mc-redo');
              const resultRedone = read();
              const invalid = await canvas.loadCanvasImage('data:image/png;base64,AAAA').then(
                () => false, () => true,
              );
              const afterInvalid = read();
              const competing = await Promise.all([canvas.loadCanvasImage(red), canvas.loadCanvasImage(blue)]);
              canvas.handleCanvasAction('mc-undo');
              const afterRaceUndo = read();
              const waitForFrame = async (w) => {
                const deadline = Date.now() + 2000;
                while (read().w !== w && Date.now() < deadline) {
                  await new Promise(resolve => setTimeout(resolve, 16));
                }
                return read();
              };
              const redBlob = await (await fetch(red)).blob();
              const transfer = () => {
                const files = new DataTransfer();
                files.items.add(new File([redBlob], 'red.png', { type: 'image/png' }));
                return files;
              };
              const fileInput = document.getElementById('mc-file-input');
              fileInput.files = transfer().files;
              fileInput.dispatchEvent(new Event('change'));
              const fileLoaded = await waitForFrame(32);
              canvas.handleCanvasAction('mc-undo');
              const fileUndone = read();
              document.getElementById('mc-stage').dispatchEvent(new DragEvent('drop', { dataTransfer: transfer() }));
              const dropLoaded = await waitForFrame(32);
              canvas.handleCanvasAction('mc-undo');
              const dropUndone = read();
              Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: { read: async () => [{ types: ['image/png'], getType: async () => redBlob }] },
              });
              await canvas.pasteImageFromClipboard();
              const pasteLoaded = read();
              canvas.handleCanvasAction('mc-undo');
              const pasteUndone = read();
              const encodes = [];
              const realFetch = window.fetch;
              window.fetch = (url, options) => {
                if (url === '/api/wand/status') return Promise.resolve(Response.json({ available: true }));
                if (url === '/api/wand/encode') {
                  encodes.push({ key: options.body.get('image_key'), signal: options.signal });
                  if (encodes.length === 1) return new Promise(resolve => {
                    options.signal.addEventListener('abort', () => resolve(new Response(null, { status: 409 })));
                  });
                  return Promise.resolve(Response.json({}));
                }
                return realFetch(url, options);
              };
              const waitForEncodes = async (count) => {
                const deadline = Date.now() + 2000;
                while (encodes.length < count && Date.now() < deadline) {
                  await new Promise(resolve => setTimeout(resolve, 16));
                }
              };
              await canvas.refreshSamAvailability();
              canvas.handleCanvasAction('mc-tool', { dataset: { tool: 'wand' } });
              await waitForEncodes(1);
              await canvas.loadCanvasImage(red);
              await waitForEncodes(2);
              canvas.undoCanvasReplacement();
              await waitForEncodes(3);
              window.fetch = realFetch;
              return {
                first, maskUndone, resultOnCanvas, resultUndone, resultRedone,
                invalid, afterInvalid, latestWon: competing[0] === null, afterRaceUndo,
                fileLoaded, fileUndone, dropLoaded, dropUndone, pasteLoaded, pasteUndone,
                oldEncodeAborted: encodes[0]?.signal.aborted,
                uniqueEncodeKeys: new Set(encodes.map(item => item.key)).size,
              };
            })()
            """,
        )
        self.assertEqual(result["first"], {
            "w": 32, "h": 24, "hasMask": True, "sourceGenId": "gen_1", "pixel": [255, 0, 0, 255],
        })
        self.assertEqual(result["maskUndone"], result["first"])
        self.assertEqual(result["resultOnCanvas"], {
            "w": 40, "h": 32, "hasMask": False, "sourceGenId": "gen_2", "pixel": [0, 0, 255, 255],
        })
        self.assertEqual(result["resultUndone"], result["first"])
        self.assertEqual(result["resultRedone"], result["resultOnCanvas"])
        self.assertTrue(result["invalid"])
        self.assertEqual(result["afterInvalid"], result["resultOnCanvas"])
        self.assertTrue(result["latestWon"])
        self.assertEqual(result["afterRaceUndo"], result["resultOnCanvas"])
        self.assertTrue(result["oldEncodeAborted"])
        self.assertEqual(result["uniqueEncodeKeys"], 3)
        for entry in ("file", "drop", "paste"):
            self.assertEqual(result[f"{entry}Loaded"], {
                "w": 32, "h": 24, "hasMask": False, "sourceGenId": None, "pixel": [255, 0, 0, 255],
            }, entry)
            self.assertEqual(result[f"{entry}Undone"], result["resultOnCanvas"], entry)

    def test_welcome_queues_only_after_explicit_choice(self) -> None:
        cdp = self._connect_cdp()
        cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
        result = cdp.eval_js(
            """
            (async () => {
              const until = async test => {
                const deadline = Date.now() + 5000;
                while (!test() && Date.now() < deadline) await new Promise(r=>setTimeout(r,50));
                if (!test()) throw Error('Timed out: '+test);
              };
              const el = name => document.querySelector('[data-action="'+name+'"]');
              await until(()=>document.querySelector('#setup-dialog[open]'));
              const real = window.fetch.bind(window);
              const calls = [];
              const response = body => new Response(JSON.stringify(body),{headers:{'Content-Type':'application/json'}});
              window.fetch = async (url,opts) => {
                if (String(url).includes('/env/install/') || String(url).includes('/models/download-pack')) {
                  const data = JSON.parse(opts.body);
                  calls.push(data.pack || (data.with_models ? 'enhancer' : 'engine'));
                  if (data.pack) return response({downloads:[]});
                  return response({ok:true,job:{target:data.with_models?'llm':'comfy',status:'running',target_dir:data.target_dir}});
                }
                return real(url,opts);
              };
              el('welcome-folder').click();
              await until(()=>!el('welcome-apply').disabled);
              el('welcome-apply').click();
              await until(()=>document.querySelector('#set-sec-models.active'));
              if (calls.join() !== 'engine') return calls;
              await until(()=>el('setup-base'));
              document.getElementById('include-ai').click();
              el('setup-base').click();
              await until(()=>document.querySelector('#setup-dialog[open] [data-action="tour-open"]'));
              el('welcome-close').click();
              await new Promise(r=>setTimeout(r,300));
              return calls;
            })()
            """
        )
        self.assertEqual(result, ["engine", "required"])

    def test_live_ui_onboarding_quick_setup_tabs_guide_and_speed_limit(self) -> None:
        cdp = self._connect_cdp()
        base_url = f"http://127.0.0.1:{self._app_port}/"
        cdp.call("Page.navigate", {"url": base_url})

        onboarding = cdp.eval_js(
            """
            (async () => {
              const dialog = () => document.getElementById('setup-dialog');
              const deadline = Date.now() + 8000;
              while (!dialog()?.open && Date.now() < deadline) await new Promise(r => setTimeout(r,60));
              if (!dialog()?.open) return 'missing welcome';
              const click = name => document.querySelector('[data-action="'+name+'"]').click();
              click('welcome-folder');
              if (document.getElementById('welcome-path').disabled) return 'locked folder';
              click('welcome-back');
              click('welcome-close');
              if (dialog().open || !localStorage.getItem('nf_welcome_v1')) return 'skip failed';
              click('open-guide');
              document.querySelector('#guide-modal [data-action="tour-open"]').click();
              click('tour-next');
              click('tour-back');
              for (let i=0; i<7; i++) {
                if (!dialog().open || !document.getElementById('tour-highlight')) return 'missing step '+i;
                click('tour-next');
              }
              document.getElementById('tab-btn-settings').click();
              document.getElementById('set-nav-models').click();
              return !dialog().open && !document.getElementById('set-nav-downloads') &&
                document.getElementById('set-sec-models').classList.contains('active') &&
                Boolean(document.querySelector('#set-sec-models #set-dl-speed-input'));
            })()
            """
        )
        self.assertEqual(onboarding, True)

        speed_roundtrip = cdp.eval_js(
            """
            (async () => {
              document.getElementById('set-nav-models').click();
              await new Promise(r => setTimeout(r, 250));
              const sec = document.getElementById('set-sec-models');
              const inp = document.getElementById('set-dl-speed-input');
              if (!sec?.classList.contains('active') || !inp) return { ok: false, reason: 'models_not_active' };

              const views = Array.from(sec.querySelectorAll('#model-views [data-view]'), b => b.dataset.view);
              if (views.join(',') !== 'installed,discover') return { ok: false, reason: 'unexpected_model_views', views };
              if (sec.querySelector('#cfg-custom-dl-url')) return { ok: false, reason: 'url_form_present' };
              sec.querySelector('[data-view="installed"]').click();
              if (sec.querySelector('#models-local-hint').classList.contains('hidden') ||
                  !sec.querySelector('[data-model-group="qwen"] [data-action="open-folder"]')) {
                return { ok: false, reason: 'local_model_controls_missing' };
              }
              sec.querySelector('[data-view="discover"]').click();

              const qwenDlBtns = Array.from(
                document.querySelectorAll('[data-model-group="qwen"] [data-action="model-download"]')
              );
              const qwenDlAllDisabled = qwenDlBtns.length > 0 && qwenDlBtns.every(b => b.disabled === true);

              inp.value = '25';
              inp.dispatchEvent(new Event('change', { bubbles: true }));
              await new Promise(r => setTimeout(r, 350));
              const cfg1 = await (await fetch('/api/config')).json();

              inp.value = '';
              inp.dispatchEvent(new Event('change', { bubbles: true }));
              await new Promise(r => setTimeout(r, 350));
              const cfg2 = await (await fetch('/api/config')).json();

              return {
                ok: true,
                v1: cfg1.download_speed_limit_mbps,
                v2: cfg2.download_speed_limit_mbps,
                qwenDlCount: qwenDlBtns.length,
                qwenDlAllDisabled,
              };
            })()
            """
        )
        self.assertEqual(speed_roundtrip["ok"], True)
        self.assertEqual(speed_roundtrip["v1"], 25)
        self.assertEqual(speed_roundtrip["v2"], 0)
        self.assertTrue(speed_roundtrip["qwenDlAllDisabled"], f"Expected Qwen model downloads disabled: {speed_roundtrip}")

        # Verify Models discovery links, collapsible CLIP catalog, and sticky Environment Checklist.
        collapsible_ok = cdp.eval_js(
            """
            (async () => {
              const llmBundleBtn = Boolean(
                document.querySelector('#set-models-llm [data-action="setup-install-llm-bundle"]')
              );
              const ultraRow = Boolean(
                document.querySelector('#set-models-tools [data-action="model-download"][data-catalog-id="ultrasharp_4x"]')
              );
              const samRows = document.querySelectorAll(
                '#set-models-tools [data-action="model-download-sam"], #set-models-tools [data-action="model-delete-sam"]'
              ).length > 0;

              const noAdvancedSpoilers = (
                document.querySelectorAll('#set-models-comfy .fs-generator-advanced, #set-models-llm .fs-generator-advanced, #set-models-tools .fs-generator-advanced').length === 0
              );
              const storageEl = document.getElementById('set-models-storage');
              const storageVisible = Boolean(storageEl && !storageEl.classList.contains('hidden') && storageEl.textContent.includes('Model Storage'));
              const inlineSamMode = Boolean(document.querySelector('#set-models-tools #select-model-slot-sam2'));

              const discoveryLinks = {};
              for (const [group, target] of [
                ['qwen', 'set-models-comfy'], ['llm', 'set-models-llm'],
                ['tools', 'discover-upscaler'], ['tools', 'discover-sam'],
              ]) {
                document.querySelector('#set-models-filter-tabs [data-filter="all"]').click();
                document.querySelector('#model-views [data-view="installed"]').click();
                const groupEl = document.querySelector(`[data-model-group="${group}"]`);
                const button = groupEl?.querySelector(`.fs-generator-row [data-target="${target}"]`);
                const showsMissing = !groupEl?.classList.contains('hidden') &&
                  button?.closest('.fs-generator-row')?.textContent.includes('Not installed');
                button?.click();
                const section = document.getElementById(target);
                discoveryLinks[target] = Boolean(showsMissing && section?.classList.contains('is-highlighted') &&
                  document.activeElement === section &&
                  document.querySelector('#model-views [data-view="discover"]').getAttribute('aria-pressed') === 'true' &&
                  document.querySelector(`#set-models-filter-tabs [data-filter="${group}"]`).classList.contains('active'));
              }
              document.querySelector('#set-models-filter-tabs [data-filter="all"]').click();

              document.getElementById('set-nav-paths').click();
              await new Promise(r => setTimeout(r, 120));
              const pfBtn = document.getElementById('btn-preflight-toggle');
              const pfList = document.getElementById('set-preflight-list');
              if (!pfBtn || !pfList) {
                return { llmBundleBtn, ultraRow, samRows, noAdvancedSpoilers, storageVisible, inlineSamMode, discoveryLinks, pfCollapsed: false, pfStayedCollapsed: false };
              }
              if (pfList.classList.contains('hidden')) pfBtn.click();
              pfBtn.click();
              const pfCollapsed = pfList.classList.contains('hidden');

              document.getElementById('tab-btn-library').click();
              await new Promise(r => setTimeout(r, 120));
              document.getElementById('tab-btn-settings').click();
              await new Promise(r => setTimeout(r, 250));
              document.getElementById('set-nav-paths').click();
              await new Promise(r => setTimeout(r, 120));
              const pfStayedCollapsed = document.getElementById('set-preflight-list')?.classList.contains('hidden') || false;

              return {
                llmBundleBtn,
                ultraRow,
                samRows,
                noAdvancedSpoilers,
                storageVisible,
                inlineSamMode,
                discoveryLinks,
                pfCollapsed,
                pfStayedCollapsed,
              };
            })()
            """
        )
        self.assertEqual(
            collapsible_ok,
            {
                "llmBundleBtn": True,
                "ultraRow": True,
                "samRows": True,
                "noAdvancedSpoilers": True,
                "storageVisible": True,
                "inlineSamMode": True,
                "discoveryLinks": {
                    "set-models-comfy": True,
                    "set-models-llm": True,
                    "discover-upscaler": True,
                    "discover-sam": True,
                },
                "pfCollapsed": True,
                "pfStayedCollapsed": True,
            },
        )

        # Switch through remaining tabs and toggle Guide modal
        nav_ok = cdp.eval_js(
            """
            (async () => {
              const results = {};
              for (const tab of ['library', 'studio', 'qwen']) {
                document.getElementById('tab-btn-' + tab).click();
                await new Promise(r => setTimeout(r, 150));
                results[tab] = document.getElementById('page-' + tab)?.classList.contains('tab-active') || false;
              }
              const banner = document.getElementById('fs-onboarding-banner');
              const cta = document.getElementById('fs-onboarding-cta');
              results.bannerVisibleOnQwen = Boolean(banner && !banner.classList.contains('hidden') && cta && cta.textContent.trim().length > 0);
              document.querySelector('[data-action="open-guide"]').click();
              await new Promise(r => setTimeout(r, 100));
              results.guideOpen = document.getElementById('guide-modal')?.classList.contains('is-open') || false;
              document.querySelector('[data-action="close-guide"]').click();
              await new Promise(r => setTimeout(r, 100));
              results.guideClosed = !(document.getElementById('guide-modal')?.classList.contains('is-open'));
              return results;
            })()
            """
        )
        self.assertEqual(
            nav_ok,
            {
                "library": True,
                "studio": True,
                "qwen": True,
                "bannerVisibleOnQwen": False,
                "guideOpen": True,
                "guideClosed": True,
            },
        )

        # Verify dependent buttons are disabled, batch x1/x2 selector still updates label, and Starter Pack CTA works
        qwen_actions = cdp.eval_js(
            """
            (async () => {
              const genBtn = document.getElementById('btn-generate');
              const autoEnh = document.getElementById('q-auto-enhance');
              const genDisabled = Boolean(genBtn && genBtn.disabled === true);
              const autoEnhanceDisabled = Boolean(autoEnh && autoEnh.disabled === true);

              const b2 = document.querySelector('#edit-batch-seg [data-action="edit-batch-count"][data-count="2"]');
              const b1 = document.querySelector('#edit-batch-seg [data-action="edit-batch-count"][data-count="1"]');
              b2.click();
              const lbl2 = document.getElementById('btn-generate-label')?.textContent?.trim() || '';
              b1.click();
              const lbl1 = document.getElementById('btn-generate-label')?.textContent?.trim() || '';

              document.querySelector('[data-action="toggle-section"][data-target="wrap-pills"]')?.click();
              const deadline = Date.now() + 3000;
              while (Date.now() < deadline && !document.querySelector('#edit-pills-container [data-action="edit-load-demo-pack"]')) {
                await new Promise(r => setTimeout(r, 40));
              }
              const demoBtn = document.querySelector('#edit-pills-container [data-action="edit-load-demo-pack"]');
              if (!demoBtn) return { genDisabled, autoEnhanceDisabled, lbl2, lbl1, pillCount: -1 };
              demoBtn.click();
              const d2 = Date.now() + 5000;
              while (Date.now() < d2 && document.querySelectorAll('#edit-pills-container [data-action="edit-toggle-pill"]').length === 0) {
                await new Promise(r => setTimeout(r, 50));
              }
              const pillCount = document.querySelectorAll('#edit-pills-container [data-action="edit-toggle-pill"]').length;
              return { genDisabled, autoEnhanceDisabled, lbl2, lbl1, pillCount };
            })()
            """
        )
        self.assertFalse(qwen_actions["genDisabled"])
        self.assertTrue(qwen_actions["autoEnhanceDisabled"])
        self.assertEqual(qwen_actions["lbl2"], "Set up generation")
        self.assertEqual(qwen_actions["lbl1"], "Set up generation")
        self.assertGreater(qwen_actions["pillCount"], 0)

        cdp.drain_events()
        self.assertEqual(cdp.exceptions, [], f"Uncaught JS exceptions: {cdp.exceptions}")
        self.assertEqual(cdp.http_errors, [], f"HTTP >= 400 asset/API errors: {cdp.http_errors}")
        self.assertEqual(cdp.failed_loads, [], f"Failed network loads: {cdp.failed_loads}")

    def test_startup_splash_redirects_without_comfy(self) -> None:
        cdp = self._connect_cdp()
        splash_uri = (Path(__file__).resolve().parents[1] / "startup.html").resolve().as_uri()
        target_prefix = f"http://127.0.0.1:{self._app_port}/"
        cdp.call(
            "Page.navigate",
            {"url": f"{splash_uri}?port={self._app_port}&comfy_port=1&comfy_state=not_installed"},
        )

        deadline = time.monotonic() + 5.0
        final_url = ""
        while time.monotonic() < deadline:
            try:
                cur = cdp.eval_js("location.href", await_promise=False)
                if isinstance(cur, str):
                    final_url = cur
                    if final_url.startswith(target_prefix):
                        break
            except Exception:
                pass
            time.sleep(0.1)

        self.assertTrue(
            final_url.startswith(target_prefix),
            f"Expected startup.html to redirect to {target_prefix}, got {final_url!r}",
        )
        cdp.drain_events()
        self.assertEqual(cdp.exceptions, [], f"Uncaught JS exceptions: {cdp.exceptions}")

    def test_color_wand_worker_and_generate_waits_for_sam_and_snapshots_state(self) -> None:
        cdp = self._connect_cdp()
        cdp.call(
            "Emulation.setEmulatedMedia",
            {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]},
        )
        cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
        result = cdp.eval_js(
            """
            (async () => {
              if (document.readyState !== 'complete') {
                await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
              }
              const el = id => document.getElementById(id);
              const setupDeadline = Date.now() + 8000;
              while (!el('setup-dialog')?.open && Date.now() < setupDeadline) {
                await new Promise(resolve => setTimeout(resolve, 60));
              }
              if (el('setup-dialog')?.open) {
                document.querySelector('[data-action="welcome-close"]')?.click();
              }
              const canvas = await import('/js/canvas.js');
              const edit = await import('/js/edit.js');
              const { state } = await import('/js/state.js');
              const png = (w, h, draw) => {
                const c = document.createElement('canvas');
                c.width = w;
                c.height = h;
                draw(c.getContext('2d'), w, h);
                return c.toDataURL();
              };
              const imgUrl = png(64, 64, (ctx) => {
                ctx.fillStyle = '#000000';
                ctx.fillRect(0, 0, 64, 64);
                ctx.fillStyle = '#ffffff';
                ctx.fillRect(16, 16, 32, 32);
              });
              await canvas.loadCanvasImage(imgUrl);

              // 1. Color Magic Wand via wand_worker.js must apply mask (wandEpoch round-trip)
              const realFetch = window.fetch;
              window.fetch = (url, opts) => {
                if (url === '/api/wand/status') return Promise.resolve(Response.json({ available: false }));
                return realFetch(url, opts);
              };
              await canvas.refreshSamAvailability();
              canvas.handleCanvasAction('mc-tool', { dataset: { tool: 'wand' } });
              const topGroupHiddenWhenNoSam = el('mc-wand-mode-group-top')?.classList.contains('hidden');
              const stage = el('mc-stage');
              const base = el('mc-base');
              const br = base.getBoundingClientRect();
              const sr = stage.getBoundingClientRect();
              const cx = br.left + br.width * 0.5;
              const cy = br.top + br.height * 0.5;
              stage.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, button: 0, clientX: cx, clientY: cy, pointerId: 1 }));
              stage.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, button: 0, clientX: cx, clientY: cy, pointerId: 1 }));
              await canvas.waitForPendingMaskWork(8000);
              const wandDeadline = Date.now() + 8000;
              while (!canvas.getCanvasState().hasMask && Date.now() < wandDeadline) {
                await new Promise(r => setTimeout(r, 25));
              }
              const canvasAfterWand = canvas.getCanvasState();
              const colorWandHasMask = canvasAfterWand.hasMask;

              // 2. Delayed SAM segment + immediate triggerGenerate must wait for mask and snapshot prompt
              canvas.clearCanvasMask();
              const segMaskBlob = await (await fetch(png(20, 20, (ctx) => {
                ctx.fillStyle = '#ffffff';
                ctx.fillRect(0, 0, 20, 20);
              }))).blob();
              let capturedHasMask = false;
              let capturedPrompt = null;
              window.fetch = async (url, opts) => {
                if (url === '/api/wand/status') return Response.json({ available: true });
                if (url === '/api/wand/encode') return Response.json({ ok: true });
                if (url === '/api/models') {
                  return Response.json({
                    models: [{ id: 'uc_int8', label: 'Qwen 2.1', family: 'qwen21', roles: ['edit', 't2i'], installed: true, ready: true, missing_components: [] }],
                    active_model: 'uc_int8',
                    loras: [],
                    upscalers: [],
                  });
                }
                if (url === '/api/wand/segment') {
                  await new Promise(r => setTimeout(r, 200));
                  return new Response(segMaskBlob, {
                    status: 200,
                    headers: {
                      'Content-Type': 'image/png',
                      'X-Wand-X': '20',
                      'X-Wand-Y': '20',
                      'X-Wand-W': '20',
                      'X-Wand-H': '20',
                      'X-Wand-Level': 's',
                    },
                  });
                }
                if (url === '/api/system/status') {
                  await new Promise(r => setTimeout(r, 120));
                  return Response.json({ comfy_online: true, comfy_ready: true, llm_online: false, llm_ready: false });
                }
                if (url === '/api/generate') {
                  const fd = opts.body;
                  capturedHasMask = fd.has('mask');
                  capturedPrompt = JSON.parse(fd.get('params')).prompt;
                  return Response.json({ job_id: 'j_snap', position: 1, queued_count: 1 });
                }
                return realFetch(url, opts);
              };
              Object.assign(state.system, { comfy_online: true, comfy_ready: true, llm_online: false, llm_ready: false });
              state.setupLabel = '';
              await edit.refreshEditCatalogs();
              await canvas.refreshSamAvailability();
              document.querySelector('#mc-sam-wrap [data-action="mc-wand-mode"][data-mode="color"]').click();
              const switchedToColorTopVisible = !el('mc-wand-mode-group-top')?.classList.contains('hidden');
              document.querySelector('#mc-wand-mode-group-top [data-action="mc-wand-mode"][data-mode="sam"]').click();
              const switchedBackToSamHidden = el('mc-wand-mode-group-top')?.classList.contains('hidden');
              el('prompt-input').value = 'initial snapshot prompt';
              el('final-prompt').value = '';
              const brSam = base.getBoundingClientRect();
              const cxSam = brSam.left + brSam.width * 0.5;
              const cySam = brSam.top + brSam.height * 0.5;
              stage.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, button: 0, clientX: cxSam, clientY: cySam, pointerId: 2 }));
              stage.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, button: 0, clientX: cxSam, clientY: cySam, pointerId: 2 }));
              const genPromise = edit.triggerGenerate();
              await new Promise(r => setTimeout(r, 30));
              el('prompt-input').value = 'mutated while preparing';
              await genPromise;
              window.fetch = realFetch;
              return {
                colorWandHasMask,
                canvasAfterWand,
                baseRect: { x: br.left, y: br.top, w: br.width, h: br.height },
                stageRect: { x: sr.left, y: sr.top, w: sr.width, h: sr.height },
                topGroupHiddenWhenNoSam,
                switchedToColorTopVisible,
                switchedBackToSamHidden,
                capturedHasMask,
                capturedPrompt,
              };
            })()
            """
        )
        cdp.drain_events()
        self.assertTrue(
            result["colorWandHasMask"],
            f"result={result!r}, exceptions={cdp.exceptions!r}, http_errors={cdp.http_errors!r}, failed_loads={cdp.failed_loads!r}",
        )
        self.assertTrue(result["topGroupHiddenWhenNoSam"])
        self.assertTrue(result["switchedToColorTopVisible"])
        self.assertTrue(result["switchedBackToSamHidden"])
        self.assertTrue(result["capturedHasMask"])
        self.assertEqual(result["capturedPrompt"], "initial snapshot prompt")

    def test_studio_autocomplete_preserves_slider_steps_and_never_puts_after_discard(self) -> None:
        cdp = self._connect_cdp()
        cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
        pill_rows = [{"id": "p1", "label": "Film", "text": "35mm grain", "tip": "film look"}]
        slider_rows = [{
            "id": "s1",
            "label": "Temp",
            "min": -1,
            "max": 1,
            "step": 1,
            "default": 0,
            "steps": {"-1": "user cool"},
            "lock": "",
            "uc": "",
        }]
        with (
            mock.patch.object(pills, "load", return_value=pill_rows),
            mock.patch.object(sliders, "load", return_value=slider_rows),
        ):
            result = cdp.eval_js(
                """
                (async () => {
                  const el = id => document.getElementById(id);
                  const deadline = Date.now() + 8000;
                  while (!el('setup-dialog')?.open && Date.now() < deadline) {
                    await new Promise(resolve => setTimeout(resolve, 60));
                  }
                  document.querySelector('[data-action="welcome-close"]')?.click();
                  const { state } = await import('/js/state.js');
                  Object.assign(state.system, { llm_online: true, llm_ready: true });

                  let sentSliderSteps = null;
                  let pillPutCalls = 0;
                  let pillAutoCalls = 0;
                  const realFetch = window.fetch;
                  window.fetch = async (url, opts) => {
                    const u = String(url);
                    if (u === '/api/sliders/autocomplete') {
                      const body = JSON.parse(opts.body);
                      sentSliderSteps = body.steps;
                      return Response.json({
                        tip: 'warmth',
                        steps: { '-1': 'user cool', '1': 'warm glow' },
                        lock: '',
                        uc: '',
                      });
                    }
                    if (u === '/api/pills/autocomplete') {
                      pillAutoCalls += 1;
                      await new Promise(r => setTimeout(r, 220));
                      return Response.json({
                        label: 'AI Label',
                        text: 'ai snippet',
                        tip: 'ai tip',
                      });
                    }
                    if (u === '/api/pills/p1' && (opts?.method || 'GET').toUpperCase() === 'PUT') {
                      pillPutCalls += 1;
                      return Response.json({ ok: true, items: [] });
                    }
                    return realFetch(url, opts);
                  };

                  // Navigate to Studio and wait for catalog load
                  el('tab-btn-studio').click();
                  const waitSel = async (sel) => {
                    const dl = Date.now() + 4000;
                    while (!document.querySelector(sel) && Date.now() < dl) {
                      await new Promise(r => setTimeout(r, 40));
                    }
                    return document.querySelector(sel);
                  };

                  // 1. Slider autocomplete must send existing user-entered steps
                  document.querySelector('[data-action="studio-subtab"][data-subtab="sliders"]').click();
                  (await waitSel('[data-action="slider-select-row"][data-id="s1"]')).click();
                  await new Promise(r => setTimeout(r, 60));
                  el('btn-slider-complete').click();
                  const slDl = Date.now() + 3000;
                  while (!sentSliderSteps && Date.now() < slDl) {
                    await new Promise(r => setTimeout(r, 30));
                  }
                  await new Promise(r => setTimeout(r, 80));
                  const domStepNeg = document.querySelector('#sl-steps-container [data-step-key="-1"]')?.value || '';
                  const domStepPos = document.querySelector('#sl-steps-container [data-step-key="1"]')?.value || '';

                  // 2. Pill autocomplete + Discard (pill-reset) & New Pill must never PUT to disk or overwrite DOM
                  document.querySelector('[data-action="studio-subtab"][data-subtab="pills"]').click();
                  (await waitSel('[data-action="pill-select-row"][data-id="p1"]')).click();
                  await new Promise(r => setTimeout(r, 60));
                  el('btn-pill-complete').click();
                  await new Promise(r => setTimeout(r, 25));
                  document.querySelector('[data-action="pill-reset"]').click();
                  await new Promise(r => setTimeout(r, 380));
                  const pillNameAfterDiscard = el('pill-edit-name')?.value || '';

                  window.fetch = realFetch;
                  return {
                    sentSliderSteps,
                    domStepNeg,
                    domStepPos,
                    pillAutoCalls,
                    pillPutCalls,
                    pillNameAfterDiscard,
                  };
                })()
                """
            )
        self.assertEqual(result["sentSliderSteps"], {"-1": "user cool"})
        self.assertEqual(result["domStepNeg"], "user cool")
        self.assertEqual(result["domStepPos"], "warm glow")
        self.assertEqual(result["pillAutoCalls"], 1)
        self.assertEqual(result["pillPutCalls"], 0)
        self.assertNotEqual(result["pillNameAfterDiscard"], "AI Label")

    def test_models_add_panel_toggles_computed_visibility(self) -> None:
        cdp = self._connect_cdp()
        cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
        res = cdp.eval_js(
            """
            (async () => {
              const waitSel = async (sel) => {
                const dl = Date.now() + 8000;
                while (!document.querySelector(sel) && Date.now() < dl) {
                  await new Promise(r => setTimeout(r, 40));
                }
                return document.querySelector(sel);
              };
              const dl0 = Date.now() + 8000;
              while (!document.getElementById('setup-dialog')?.open && Date.now() < dl0) {
                await new Promise(r => setTimeout(r, 60));
              }
              document.querySelector('[data-action="welcome-close"]')?.click();
              document.querySelector('[data-action="switch-tab"][data-tab="settings"]').click();
              (await waitSel('[data-action="settings-nav"][data-section="models"]')).click();
              const box = await waitSel('#set-models-add-box');
              box.open = true;
              const urlPane = document.getElementById('model-add-pane-url');
              const impPane = document.getElementById('model-add-pane-import');
              const initDisplay = {
                url: getComputedStyle(urlPane).display,
                imp: getComputedStyle(impPane).display,
              };
              document.querySelector('[data-action="model-add-mode"][data-mode="import"]').click();
              const afterImpDisplay = {
                url: getComputedStyle(urlPane).display,
                imp: getComputedStyle(impPane).display,
              };
              const seg = document.getElementById('model-import-mode-seg');
              const segField = seg.closest('.fs-model-add-field');
              document.querySelector('[data-action="model-import-mode"][data-mode="move"]').click();
              const moveActive = seg.querySelector('.fs-seg-btn.active')?.dataset.mode;
              const segWidth = seg.getBoundingClientRect().width;
              const fieldWidth = segField.getBoundingClientRect().width;
              document.querySelector('[data-action="model-add-mode"][data-mode="url"]').click();
              const backUrlDisplay = {
                url: getComputedStyle(urlPane).display,
                imp: getComputedStyle(impPane).display,
              };

              // Verify all 3 Add Model actions serialize JSON bodies properly
              const captured = [];
              const realFetch = window.fetch;
              window.fetch = async (url, opts) => {
                const u = String(url);
                if (u === '/api/system/browse-file' || u === '/api/models/import' || u === '/api/models/download') {
                  captured.push({
                    url: u,
                    ct: opts?.headers?.['Content-Type'] || '',
                    parsed: JSON.parse(opts?.body || 'null'),
                  });
                  if (u === '/api/system/browse-file') return Response.json({ ok: true, path: 'C:/tmp/test.safetensors' });
                  if (u === '/api/models/import') return Response.json({ ok: true, filename: 'test.safetensors', activated: false });
                  return Response.json({ ok: true, download: { id: 'dl_1', filename: 'test.safetensors', status: 'queued' } });
                }
                return realFetch(url, opts);
              };
              try {
                document.getElementById('model-custom-url').value = 'https://example.com/test.safetensors';
                document.getElementById('btn-model-custom-download').click();
                await new Promise(r => setTimeout(r, 40));
                document.querySelector('[data-action="model-add-mode"][data-mode="import"]').click();
                document.querySelector('[data-action="model-import-browse"]').click();
                await new Promise(r => setTimeout(r, 40));
                document.getElementById('btn-model-import-submit').click();
                await new Promise(r => setTimeout(r, 60));
              } finally {
                window.fetch = realFetch;
              }
              return { initDisplay, afterImpDisplay, moveActive, segWidth, fieldWidth, backUrlDisplay, captured };
            })()
            """
        )
        self.assertEqual(res["initDisplay"], {"url": "flex", "imp": "none"})
        self.assertEqual(res["afterImpDisplay"], {"url": "none", "imp": "flex"})
        self.assertEqual(res["moveActive"], "move")
        self.assertLess(res["segWidth"], res["fieldWidth"] - 20)
        self.assertEqual(res["backUrlDisplay"], {"url": "flex", "imp": "none"})
        by_url = {c["url"]: c for c in res["captured"]}
        self.assertEqual(set(by_url.keys()), {"/api/models/download", "/api/system/browse-file", "/api/models/import"})
        for entry in by_url.values():
            self.assertEqual(entry["ct"], "application/json")
            self.assertIsInstance(entry["parsed"], dict)

    def test_edit_multimodel_collapsible_canvas_and_t2i_lock(self) -> None:
        cdp = self._connect_cdp()
        comfy_dir = self._tmp / "ComfyUI_e2e"
        (comfy_dir / "models" / "diffusion_models").mkdir(parents=True, exist_ok=True)
        (comfy_dir / "models" / "text_encoders").mkdir(parents=True, exist_ok=True)
        (comfy_dir / "models" / "vae").mkdir(parents=True, exist_ok=True)
        (comfy_dir / "models" / "diffusion_models" / "qwen-image-2.1-UC-int8_convrot.safetensors").write_bytes(b"q")
        (comfy_dir / "models" / "diffusion_models" / "z_image_turbo_int8_convrot.safetensors").write_bytes(b"z")
        (comfy_dir / "models" / "text_encoders" / "qwen3vl_8b_w4a8.safetensors").write_bytes(b"qt")
        (comfy_dir / "models" / "vae" / "qwen_image_2.1_vae_bf16.safetensors").write_bytes(b"qv")
        (comfy_dir / "models" / "text_encoders" / "qwen_3_4b_fp8_mixed.safetensors").write_bytes(b"zt")
        (comfy_dir / "models" / "vae" / "ae.safetensors").write_bytes(b"zv")
        with mock.patch.object(config, "comfy_dir", return_value=str(comfy_dir)), mock.patch.object(
            config, "comfy_unet", return_value="qwen-image-2.1-UC-int8_convrot.safetensors"
        ), mock.patch("fs.core.comfy.list_loras", return_value=["test_lora.safetensors"]):
            cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
            res = cdp.eval_js(
                """
                (async () => {
                  if (document.readyState !== 'complete') {
                    await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
                  }
                  const deadline = Date.now() + 8000;
                  while (!document.querySelector('#select-model-menu [data-value="z_image_turbo_int8_convrot.safetensors"]') && Date.now() < deadline) {
                    await new Promise(resolve => setTimeout(resolve, 60));
                  }
                  const welcomeClose = document.querySelector('[data-action="welcome-close"]');
                  if (welcomeClose && document.getElementById('setup-dialog')?.open) welcomeClose.click();

                  const canvas = await import('/js/canvas.js');
                  const mcCard = document.getElementById('mc-card');
                  const refsBar = document.getElementById('refs-toggle-bar');
                  const refsSection = document.getElementById('mc-refs-section');
                  const refsInsideMcCard = Boolean(refsSection && mcCard.contains(refsSection));
                  const refsVisibleQwen = refsSection ? getComputedStyle(refsSection).display !== 'none' : false;
                  const enhInPrompt = Boolean(document.getElementById('btn-enhance')?.closest('.fs-card')?.querySelector('#prompt-input'));
                  const batchInAdv = Boolean(document.getElementById('edit-batch-seg')?.closest('#output-dock'));
                  const initCollapsed = mcCard.classList.contains('is-collapsed');
                  const mcToggleBtn = document.getElementById('btn-mc-toggle');
                  const toggleHiddenInit = mcToggleBtn.classList.contains('hidden');

                  const modelBar = document.getElementById('edit-model-bar');
                  const modelBarVisibleOnEdit = modelBar ? getComputedStyle(modelBar).display !== 'none' : false;
                  document.getElementById('tab-btn-settings')?.click();
                  const modelBarHiddenOnSettings = modelBar ? getComputedStyle(modelBar).display === 'none' : false;
                  document.getElementById('tab-btn-qwen')?.click();
                  const loraHiddenInit = document.getElementById('lora-strength-wrap').classList.contains('hidden');

                  // Load image -> auto-expands Base Image card
                  const c = document.createElement('canvas');
                  c.width = 32; c.height = 32;
                  c.getContext('2d').fillStyle = '#336699';
                  c.getContext('2d').fillRect(0, 0, 32, 32);
                  await canvas.loadCanvasImage(c.toDataURL('image/png'));
                  const expandedAfterLoad = !mcCard.classList.contains('is-collapsed');
                  const toggleVisibleAfterLoad = !mcToggleBtn.classList.contains('hidden');
                  const toggleLabelExpanded = document.getElementById('mc-toggle-label')?.textContent?.trim() || '';
                  mcToggleBtn.click();
                  const manualCollapsedOk = mcCard.classList.contains('is-collapsed');
                  const manualCollapsedTitle = document.getElementById('mc-collapsed-title')?.textContent || '';
                  const toggleLabelCollapsed = document.getElementById('mc-toggle-label')?.textContent?.trim() || '';
                  mcToggleBtn.click();
                  const manualReexpandedOk = !mcCard.classList.contains('is-collapsed');
                  const promptTopWithImage = document.getElementById('prompt-input').getBoundingClientRect().top;

                  // Select LoRA, then switch to Z-Image-Turbo (T2I-only)
                  document.querySelector('#select-lora-menu [data-value="test_lora.safetensors"]').click();
                  const loraBefore = document.getElementById('selected-lora-text').textContent;
                  const loraStrengthVisible = !document.getElementById('lora-strength-wrap').classList.contains('hidden');
                  document.querySelector('#select-model-menu [data-value="z_image_turbo_int8_convrot.safetensors"]').click();
                  const cfgHintDefault = document.getElementById('cfg-hint')?.textContent || '';
                  const cfgSlider = document.getElementById('slider-cfg');
                  cfgSlider.value = '2.5';
                  cfgSlider.dispatchEvent(new Event('input', { bubbles: true }));
                  const cfgHintHigh = document.getElementById('cfg-hint')?.textContent || '';
                  cfgSlider.value = '1.0';
                  cfgSlider.dispatchEvent(new Event('input', { bubbles: true }));
                  const lockedState = {
                    isLocked: mcCard.classList.contains('is-locked'),
                    isCollapsed: mcCard.classList.contains('is-collapsed'),
                    badgeText: document.getElementById('mc-collapsed-title').textContent,
                    subText: document.getElementById('mc-collapsed-sub').textContent,
                    refsLocked: refsBar.getAttribute('aria-disabled') === 'true',
                    refsHiddenT2i: refsSection ? getComputedStyle(refsSection).display === 'none' : false,
                    steps: document.getElementById('val-steps').textContent,
                    loraAfter: document.getElementById('selected-lora-text').textContent,
                    modePill: document.getElementById('edit-model-mode-pill').textContent,
                    upscaleVisibleDisabled: (
                      !document.getElementById('upscale-toggle-wrap').classList.contains('hidden')
                      && document.getElementById('upscale-toggle-wrap').classList.contains('is-disabled')
                      && document.getElementById('q-upscale').disabled === true
                    ),
                    maskCropVisibleDisabled: (
                      !document.getElementById('mask-crop-toggle-wrap').classList.contains('hidden')
                      && document.getElementById('mask-crop-toggle-wrap').classList.contains('is-disabled')
                      && document.getElementById('q-mask-crop').disabled === true
                    ),
                    hasImagePreserved: canvas.getCanvasState().hasImage,
                    cfgHintDefault,
                    cfgHintHigh,
                  };

                  // Switch back to Qwen -> image preserved & Base Image expands again
                  document.querySelector('#select-model-menu [data-value="qwen-image-2.1-UC-int8_convrot.safetensors"]').click();
                  const restoredState = {
                    isLocked: mcCard.classList.contains('is-locked'),
                    isCollapsed: mcCard.classList.contains('is-collapsed'),
                    steps: document.getElementById('val-steps').textContent,
                    hasImage: canvas.getCanvasState().hasImage,
                  };

                  return { modelBarVisibleOnEdit, modelBarHiddenOnSettings, loraHiddenInit, loraStrengthVisible, promptTopWithImage, refsInsideMcCard, refsVisibleQwen, enhInPrompt, batchInAdv, initCollapsed, toggleHiddenInit, expandedAfterLoad, toggleVisibleAfterLoad, toggleLabelExpanded, manualCollapsedOk, manualCollapsedTitle, toggleLabelCollapsed, manualReexpandedOk, loraBefore, lockedState, restoredState };
                })()
                """
            )
        self.assertTrue(res["modelBarVisibleOnEdit"])
        self.assertTrue(res["modelBarHiddenOnSettings"])
        self.assertTrue(res["loraHiddenInit"])
        self.assertTrue(res["loraStrengthVisible"])
        self.assertLess(res["promptTopWithImage"], 680)
        self.assertTrue(res["refsInsideMcCard"])
        self.assertTrue(res["refsVisibleQwen"])
        self.assertTrue(res["enhInPrompt"])
        self.assertTrue(res["batchInAdv"])
        self.assertTrue(res["initCollapsed"])
        self.assertTrue(res["toggleHiddenInit"])
        self.assertTrue(res["expandedAfterLoad"])
        self.assertTrue(res["toggleVisibleAfterLoad"])
        self.assertEqual(res["toggleLabelExpanded"], "Collapse")
        self.assertTrue(res["manualCollapsedOk"])
        self.assertIn("Base image loaded", res["manualCollapsedTitle"])
        self.assertEqual(res["toggleLabelCollapsed"], "Expand")
        self.assertTrue(res["manualReexpandedOk"])
        self.assertEqual(res["loraBefore"], "test_lora.safetensors")
        self.assertTrue(res["lockedState"]["isLocked"])
        self.assertTrue(res["lockedState"]["isCollapsed"])
        self.assertEqual(res["lockedState"]["badgeText"], "Not available with this model")
        self.assertIn("preserved", res["lockedState"]["subText"].lower())
        self.assertTrue(res["lockedState"]["refsLocked"])
        self.assertTrue(res["lockedState"]["refsHiddenT2i"])
        self.assertEqual(res["lockedState"]["steps"], "8")
        self.assertEqual(res["lockedState"]["loraAfter"], "(No LoRA)")
        self.assertEqual(res["lockedState"]["modePill"], "T2I only")
        self.assertTrue(res["lockedState"]["upscaleVisibleDisabled"])
        self.assertTrue(res["lockedState"]["maskCropVisibleDisabled"])
        self.assertTrue(res["lockedState"]["hasImagePreserved"])
        self.assertIn("Distilled", res["lockedState"]["cfgHintDefault"])
        self.assertIn("Keep 1.0", res["lockedState"]["cfgHintHigh"])
        self.assertFalse(res["restoredState"]["isLocked"])
        self.assertFalse(res["restoredState"]["isCollapsed"])
        self.assertEqual(res["restoredState"]["steps"], "25")
        self.assertTrue(res["restoredState"]["hasImage"])

    def test_ui_polish_p1_clearance_saved_badge_library_and_settings(self) -> None:
        cdp = self._connect_cdp()
        cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
        try:
            res = cdp.eval_js(
                """
                (async () => {
                  if (document.readyState !== 'complete') {
                    await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
                  }
                  const initDl = Date.now() + 4000;
                  while (!document.getElementById('tab-btn-qwen')?.classList.contains('active') && Date.now() < initDl) {
                    await new Promise(r => setTimeout(r, 40));
                  }
                  const welcomeClose = document.querySelector('[data-action="welcome-close"]');
                  if (welcomeClose && document.getElementById('setup-dialog')?.open) welcomeClose.click();

                  const edit = await import('/js/edit.js');
                  const savedBadge = document.getElementById('result-saved-badge');
                  const savedHiddenInit = savedBadge.classList.contains('hidden');

                  edit.onEditJobDone({
                    gen_id: 'g_p1_test',
                    out_url: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==',
                    seed: 42,
                    elapsed_s: 1.2,
                  });
                  const savedVisibleAfterDone = !savedBadge.classList.contains('hidden');

                  document.getElementById('btn-result-clear').click();
                  const savedHiddenAfterClear = savedBadge.classList.contains('hidden');

                  const queueWrap = document.getElementById('qv3-stack-wrapper');
                  const queuePill = queueWrap.querySelector('.queue-pill-btn');
                  const queueIdleHidden = getComputedStyle(queueWrap).display === 'none';
                  const hdrQueueBtn = document.getElementById('hdr-queue-btn');
                  const hdrQueueVisible = Boolean(hdrQueueBtn && hdrQueueBtn.getBoundingClientRect().width > 0);
                  hdrQueueBtn.click();
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                  const queueOpenFromHeader = queueWrap.classList.contains('expanded') && getComputedStyle(queueWrap).display !== 'none';
                  hdrQueueBtn.click();
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                  const queueClosedFromHeader = !queueWrap.classList.contains('expanded') && getComputedStyle(queueWrap).display === 'none';
                  const queueMod = await import('/js/queue.js');
                  queueMod.renderQueue({ running: true, paused: false, progress_pct: 42, phase: 'Sampling', current_job: { job_id: 'j1', prompt_preview: 'test' }, items: [] });
                  const queueRect = queueWrap.getBoundingClientRect();
                  const pillRect = queuePill.getBoundingClientRect();
                  const queueActiveVisible = getComputedStyle(queueWrap).display !== 'none';
                  queueMod.renderQueue({ running: false, paused: false, progress_pct: 0, phase: '', current_job: null, items: [] });
                  const queueIdleRestored = getComputedStyle(queueWrap).display === 'none';

                  // Library metadata & columns check
                  document.getElementById('tab-btn-library').click();
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                  const colsLabel = document.querySelector('.fs-lib-cols-label')?.textContent?.trim();
                  const colBtns = [8, 6, 4].map(n => document.getElementById(`grid-btn-${n}`)?.textContent?.trim());

                  // Settings -> Performance check
                  document.getElementById('tab-btn-settings').click();
                  document.getElementById('set-nav-performance').click();
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                  const recTexts = Array.from(document.querySelectorAll('.fs-vram-rec-pill')).map(el => el.textContent.trim());
                  const techDetails = document.getElementById('set-vram-tech-details');
                  const techClosedInit = techDetails ? !techDetails.open : false;
                  const resEl = document.getElementById('set-vram-spec-res');
                  const resVisibleInit = Boolean(resEl && resEl.getBoundingClientRect().height > 0);
                  if (techDetails) techDetails.open = true;
                  const comfyVisibleOpen = Boolean(document.getElementById('set-vram-spec-comfy')?.getBoundingClientRect().height > 0);
                  const hintVisibleOpen = Boolean(document.getElementById('set-vram-profile-hint')?.getBoundingClientRect().height > 0);

                  return {
                    savedHiddenInit,
                    savedVisibleAfterDone,
                    savedHiddenAfterClear,
                    queueIdleHidden,
                    hdrQueueVisible,
                    queueOpenFromHeader,
                    queueClosedFromHeader,
                    queueActiveVisible,
                    queueIdleRestored,
                    queueWidth: queueRect.width,
                    pillHeight: pillRect.height,
                    colsLabel,
                    colBtns,
                    recTexts,
                    techClosedInit,
                    resVisibleInit,
                    comfyVisibleOpen,
                    hintVisibleOpen,
                  };
                })()
                """
            )

            overlaps = {}
            for vw, vh in ((1366, 768), (1536, 864), (1600, 900), (1920, 1080)):
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": vw, "height": vh, "deviceScaleFactor": 1, "mobile": False},
                )
                ov = cdp.eval_js(
                    """
                    (async () => {
                      document.getElementById('tab-btn-library').click();
                      window.scrollTo(0, 0);
                      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                      const regen = document.getElementById('btn-lib-regen').getBoundingClientRect();
                      const queue = document.getElementById('qv3-stack-wrapper').getBoundingClientRect();
                      const intersects = queue.width > 0 && queue.height > 0 && !(
                        regen.right <= queue.left ||
                        regen.left >= queue.right ||
                        regen.bottom <= queue.top ||
                        regen.top >= queue.bottom
                      );
                      return {
                        intersects,
                        regenBottom: Math.round(regen.bottom),
                        queueTop: Math.round(queue.top),
                        regenRight: Math.round(regen.right),
                        queueLeft: Math.round(queue.left),
                      };
                    })()
                    """
                )
                overlaps[f"{vw}x{vh}"] = ov
        finally:
            try:
                cdp.call("Emulation.clearDeviceMetricsOverride")
            except Exception:
                pass

        self.assertTrue(res["savedHiddenInit"])
        self.assertTrue(res["savedVisibleAfterDone"])
        self.assertTrue(res["savedHiddenAfterClear"])
        self.assertTrue(res["queueIdleHidden"])
        self.assertTrue(res["hdrQueueVisible"])
        self.assertTrue(res["queueOpenFromHeader"])
        self.assertTrue(res["queueClosedFromHeader"])
        self.assertTrue(res["queueActiveVisible"])
        self.assertTrue(res["queueIdleRestored"])
        self.assertLessEqual(res["queueWidth"], 260)
        self.assertLessEqual(res["pillHeight"], 42)
        self.assertEqual(res["colsLabel"], "Columns")
        self.assertEqual(res["colBtns"], ["8", "6", "4"])
        self.assertTrue(res["recTexts"])
        self.assertTrue(all(t == "Recommended" for t in res["recTexts"]), f"Unexpected rec pills: {res['recTexts']}")
        self.assertTrue(res["techClosedInit"])
        self.assertTrue(res["resVisibleInit"])
        self.assertTrue(res["comfyVisibleOpen"])
        self.assertTrue(res["hintVisibleOpen"])
        for vp, ov in overlaps.items():
            self.assertFalse(ov["intersects"], f"Library regen overlaps queue at {vp}: {ov}")

    def test_ui_polish_p2_studio_preview_tooltips_and_edit_viewports(self) -> None:
        cdp = self._connect_cdp()
        with mock.patch("fs.core.comfy.list_loras", return_value=["test_lora.safetensors"]):
            cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
            try:
                res = cdp.eval_js(
                    """
                    (async () => {
                      if (document.readyState !== 'complete') {
                        await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
                      }
                      const deadline = Date.now() + 8000;
                      while (!document.querySelector('#select-lora-menu [data-value="test_lora.safetensors"]') && Date.now() < deadline) {
                        await new Promise(resolve => setTimeout(resolve, 60));
                      }
                      const welcomeClose = document.querySelector('[data-action="welcome-close"]');
                      if (welcomeClose && document.getElementById('setup-dialog')?.open) welcomeClose.click();

                      // 1. Studio Pill live preview & Exclusive Group label
                      document.getElementById('tab-btn-studio').click();
                      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                      const groupLbl = document.querySelector('label[for="pill-edit-group"]')?.textContent?.trim();
                      document.querySelector('[data-action="pill-new"]')?.click();
                      const fire = (el, val) => {
                        el.value = val;
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                      };
                      fire(document.getElementById('pill-edit-name'), 'Warm sunset');
                      fire(document.getElementById('pill-edit-group'), 'lighting');
                      fire(document.getElementById('pill-edit-snippet'), 'warm golden hour rim light');
                      const pillPreview = {
                        chip: document.getElementById('pill-prev-chip')?.textContent?.trim(),
                        groupVisible: !document.getElementById('pill-prev-group')?.classList.contains('hidden'),
                        groupText: document.getElementById('pill-prev-group')?.textContent?.trim(),
                        snippet: document.getElementById('pill-prev-snippet')?.textContent?.trim(),
                      };

                      // 2. Studio Slider live preview
                      document.getElementById('subtab-sliders').click();
                      document.querySelector('[data-action="slider-new"]')?.click();
                      const slDeadline = Date.now() + 4000;
                      while (
                        (!document.querySelector('#sl-steps-container input[data-step-key="1"]') ||
                          !(document.getElementById('slider-editor-badge')?.textContent || '').includes('New Slider')) &&
                        Date.now() < slDeadline
                      ) {
                        await new Promise(resolve => setTimeout(resolve, 25));
                      }
                      fire(document.getElementById('sl-edit-name'), 'Smile');
                      const step1 = document.querySelector('#sl-steps-container input[data-step-key="1"]');
                      if (step1) fire(step1, 'gentle natural smile');
                      const prevRange = document.getElementById('sl-prev-range');
                      fire(prevRange, '1');
                      const sliderPreview = {
                        label: document.getElementById('sl-prev-label')?.textContent?.trim(),
                        val: document.getElementById('sl-prev-val')?.textContent?.trim(),
                        phrase: document.getElementById('sl-prev-phrase')?.textContent?.trim(),
                      };

                      // 3. Library tooltips
                      document.getElementById('tab-btn-library').click();
                      const tooltips = {
                        ref: document.querySelector('[data-action="lib-send-ref"]')?.getAttribute('title') || '',
                        out: document.querySelector('[data-action="lib-send-out"]')?.getAttribute('title') || '',
                        load: document.querySelector('[data-action="lib-load-editor"]')?.getAttribute('title') || '',
                      };

                      // 4. Prepare Edit tab with image + active LoRA for viewport checks
                      document.getElementById('tab-btn-qwen').click();
                      const canvas = await import('/js/canvas.js');
                      const c = document.createElement('canvas');
                      c.width = 32; c.height = 32;
                      c.getContext('2d').fillStyle = '#446688';
                      c.getContext('2d').fillRect(0, 0, 32, 32);
                      await canvas.loadCanvasImage(c.toDataURL('image/png'));
                      document.querySelector('#select-lora-menu [data-value="test_lora.safetensors"]')?.click();
                      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                      return { groupLbl, pillPreview, sliderPreview, tooltips };
                    })()
                    """
                )

                vp_checks = {}
                for vw, vh in ((1366, 768), (1536, 864), (1920, 1080)):
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": vw, "height": vh, "deviceScaleFactor": 1, "mobile": False},
                    )
                    chk = cdp.eval_js(
                        """
                        (async () => {
                          const intersects = (a, b) => a.width > 0 && a.height > 0 && b.width > 0 && b.height > 0 && !(a.right <= b.left || a.left >= b.right || a.bottom <= b.top || a.top >= b.bottom);
                          window.scrollTo(0, 0);
                          await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                          const modelBar = document.getElementById('edit-model-bar').getBoundingClientRect();
                          const promptTop = document.getElementById('prompt-input').getBoundingClientRect().top;
                          const genRect = document.getElementById('btn-generate').getBoundingClientRect();
                          const qTopRect = document.getElementById('qv3-stack-wrapper').getBoundingClientRect();

                          window.scrollTo(0, document.documentElement.scrollHeight);
                          await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                          const seedRect = document.getElementById('used-seed-row').getBoundingClientRect();
                          const qBotRect = document.getElementById('qv3-stack-wrapper').getBoundingClientRect();
                          return {
                            modelBarRight: Math.round(modelBar.right),
                            promptTop: Math.round(promptTop),
                            genOverlapsQueue: intersects(genRect, qTopRect),
                            seedOverlapsQueueAtBottom: intersects(seedRect, qBotRect),
                            seedBottom: Math.round(seedRect.bottom),
                            queueTopAtBottom: Math.round(qBotRect.top),
                          };
                        })()
                        """
                    )
                    vp_checks[f"{vw}x{vh}"] = chk
            finally:
                try:
                    cdp.call("Emulation.clearDeviceMetricsOverride")
                except Exception:
                    pass

        self.assertEqual(res["groupLbl"], "Exclusive Group (Optional)")
        self.assertEqual(res["pillPreview"]["chip"], "Warm sunset")
        self.assertTrue(res["pillPreview"]["groupVisible"])
        self.assertEqual(res["pillPreview"]["groupText"], "Exclusive: lighting")
        self.assertIn("warm golden hour rim light", res["pillPreview"]["snippet"])
        self.assertEqual(res["sliderPreview"]["label"], "Smile")
        self.assertIn("gentle natural smile", res["sliderPreview"]["phrase"])
        self.assertIn("original source image", res["tooltips"]["ref"].lower())
        self.assertIn("generated result", res["tooltips"]["out"].lower())
        self.assertIn("full generation setup", res["tooltips"]["load"].lower())
        for vp, chk in vp_checks.items():
            vw, vh = (int(x) for x in vp.split("x"))
            self.assertLessEqual(chk["modelBarRight"], vw + 1, f"#edit-model-bar overflows at {vp}: {chk}")
            self.assertLess(chk["promptTop"], vh, f"#prompt-input below fold at {vp}: {chk}")
            self.assertFalse(chk["genOverlapsQueue"], f"#btn-generate overlaps queue at {vp}: {chk}")
            self.assertFalse(chk["seedOverlapsQueueAtBottom"], f"#used-seed-row overlaps queue at bottom {vp}: {chk}")

    def test_models_tab_redesign_unified_families_loras_and_open_in_edit(self) -> None:
        import struct

        def _st_bytes(obj: dict) -> bytes:
            hdr = json.dumps(obj).encode("utf-8")
            return struct.pack("<Q", len(hdr)) + hdr + b"\x00\x00"

        cdp = self._connect_cdp()
        comfy_dir = self._tmp / "ComfyUI_models_redesign"
        for sub in ("diffusion_models", "text_encoders", "vae", "loras"):
            (comfy_dir / "models" / sub).mkdir(parents=True, exist_ok=True)
        (comfy_dir / "models" / "diffusion_models" / "qwen-image-2.1-UC-int8_convrot.safetensors").write_bytes(b"q")
        (comfy_dir / "models" / "text_encoders" / "qwen3vl_8b_w4a8.safetensors").write_bytes(b"qt")
        (comfy_dir / "models" / "vae" / "qwen_image_2.1_vae_bf16.safetensors").write_bytes(b"qv")
        (comfy_dir / "models" / "loras" / "demo_style.safetensors").write_bytes(
            _st_bytes({"diffusion_model.transformer_blocks.0.img_mlp.net.0.lora_A.weight": {"dtype": "BF16", "shape": [8, 4096], "data_offsets": [0, 0]}})
        )
        (comfy_dir / "models" / "loras" / "legacy_sdxl.safetensors").write_bytes(
            _st_bytes({
                "lora_unet_down_blocks_0_attentions_0.lora_down.weight": {"dtype": "BF16", "shape": [16, 320], "data_offsets": [0, 0]},
                "lora_te2_text_model.lora_down.weight": {"dtype": "BF16", "shape": [16, 768], "data_offsets": [0, 0]},
            })
        )

        with (
            mock.patch.object(config, "comfy_dir", return_value=str(comfy_dir)),
            mock.patch.object(config, "comfy_unet", return_value="qwen-image-2.1-UC-int8_convrot.safetensors"),
            mock.patch.object(config, "comfy_clip", return_value="qwen3vl_8b_w4a8.safetensors"),
            mock.patch.object(config, "comfy_vae", return_value="qwen_image_2.1_vae_bf16.safetensors"),
            mock.patch("fs.core.models_manager.is_comfy_engine_installed", return_value=True),
            mock.patch("fs.core.comfy.list_loras", return_value=["demo_style.safetensors", "legacy_sdxl.safetensors"]),
        ):
            cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/#settings/models"})
            res = cdp.eval_js(
                """
                (async () => {
                  const waitSel = async (sel, ms = 8000) => {
                    const dl = Date.now() + ms;
                    while (Date.now() < dl) {
                      const el = document.querySelector(sel);
                      if (el) return el;
                      await new Promise(r => setTimeout(r, 60));
                    }
                    throw new Error('Timed out waiting for ' + sel);
                  };
                  await waitSel('[data-family-card="qwen21"]');
                  const welcomeClose = document.querySelector('[data-action="welcome-close"]');
                  if (welcomeClose && document.getElementById('setup-dialog')?.open) welcomeClose.click();

                  const addBoxHiddenClosed = getComputedStyle(document.getElementById('set-models-add-box')).display === 'none';
                  const noAdvancedSpoilers = (
                    document.querySelectorAll('#set-models-comfy .fs-generator-advanced, #set-models-llm .fs-generator-advanced, #set-models-tools .fs-generator-advanced').length === 0
                  );
                  const storageText = document.getElementById('set-models-storage')?.textContent || '';
                  const storageSegCount = document.querySelectorAll('#set-models-storage .fs-storage-seg').length;
                  const inlineSamMode = Boolean(document.querySelector('#set-models-tools #select-model-slot-sam2'));
                  const qwenDepDelCount = document.querySelectorAll('[data-family-card="qwen21"] .fs-dep-del').length;
                  const qwenDepCardCount = document.querySelectorAll('[data-family-card="qwen21"] .fs-dep-card').length;

                  const famIds = Array.from(document.querySelectorAll('#set-models-comfy [data-family-card]')).map(el => el.dataset.familyCard);
                  const filterLabels = Array.from(document.querySelectorAll('#set-models-filter-tabs [data-filter]')).map(el => [el.dataset.filter, el.textContent.trim()]);
                  const qwenCardText = document.querySelector('[data-family-card="qwen21"]')?.textContent || '';
                  const famLoraLinks = document.querySelectorAll('#set-models-comfy .fs-family-lora-link').length;
                  const lorasText = document.getElementById('set-models-loras')?.textContent || '';
                  const lorasCount = document.getElementById('set-models-loras-count')?.textContent?.trim() || '';
                  const loraBrowseLinks = Array.from(document.querySelectorAll('#set-models-loras .fs-lora-browse-link')).map(a => a.getAttribute('href'));
                  const addInfoText = document.querySelector('#set-models-add-box .fs-model-add-info')?.textContent || '';

                  // Filter to LoRAs only
                  document.querySelector('#set-models-filter-tabs [data-filter="loras"]').click();
                  const qwenHidden = document.querySelector('[data-model-group="qwen"]').classList.contains('hidden');
                  const lorasVisible = !document.querySelector('[data-model-group="loras"]').classList.contains('hidden');
                  document.querySelector('#set-models-filter-tabs [data-filter="all"]').click();

                  // Open Add LoRA -> box opens in Import Local File mode, slot=lora, activate checkbox hidden
                  document.querySelector('[data-action="model-add-open"][data-slot="lora"]').click();
                  const addBoxOpen = document.getElementById('set-models-add-box').open;
                  const addSlotVal = document.getElementById('model-add-slot').value;
                  const importPaneVisibleOnLora = !document.getElementById('model-add-pane-import').classList.contains('hidden');
                  const urlPaneHiddenOnLora = document.getElementById('model-add-pane-url').classList.contains('hidden');
                  const activateHiddenForLora = document.querySelector('.fs-model-add-activate-wrap').classList.contains('hidden');

                  // Switch back to unet -> activate checkbox shown and unchecked by default
                  const slotSel = document.getElementById('model-add-slot');
                  slotSel.value = 'unet';
                  slotSel.dispatchEvent(new Event('change'));
                  const activateShownForUnet = !document.querySelector('.fs-model-add-activate-wrap').classList.contains('hidden');
                  const activateDefaultUnchecked = !document.getElementById('model-custom-activate').checked;

                  // Open in Edit button on ready qwen21 model switches to Edit tab
                  const openEditBtn = document.querySelector('[data-family-card="qwen21"] [data-action="model-open-in-edit"]');
                  const hasOpenEditBtn = Boolean(openEditBtn);
                  if (openEditBtn) openEditBtn.click();
                  await new Promise(r => setTimeout(r, 120));
                  const activeTabAfterOpenEdit = document.getElementById('page-qwen')?.classList.contains('tab-active');

                  // Check Edit LoRA dropdown tags & mismatch warning
                  await waitSel('#select-lora-menu [data-value="legacy_sdxl.safetensors"]');
                  const loraMenuText = document.getElementById('select-lora-menu')?.textContent || '';
                  document.querySelector('#select-lora-menu [data-value="legacy_sdxl.safetensors"]').click();
                  const warnEl = document.getElementById('lora-compat-warn');
                  const warnVisible = Boolean(warnEl && !warnEl.classList.contains('hidden'));
                  const warnText = warnEl?.textContent || '';

                  return {
                    addBoxHiddenClosed, noAdvancedSpoilers, storageText, storageSegCount, inlineSamMode, qwenDepDelCount, qwenDepCardCount,
                    famIds, filterLabels, qwenCardText, famLoraLinks, lorasText, lorasCount, loraBrowseLinks, addInfoText,
                    qwenHidden, lorasVisible,
                    addBoxOpen, addSlotVal, importPaneVisibleOnLora, urlPaneHiddenOnLora, activateHiddenForLora, activateShownForUnet, activateDefaultUnchecked,
                    hasOpenEditBtn, activeTabAfterOpenEdit,
                    loraMenuText, warnVisible, warnText,
                  };
                })()
                """
            )
        self.assertTrue(res["addBoxHiddenClosed"])
        self.assertTrue(res["noAdvancedSpoilers"])
        self.assertIn("Image Models", res["storageText"])
        self.assertIn("LoRAs", res["storageText"])
        self.assertGreaterEqual(res["storageSegCount"], 2)
        self.assertTrue(res["inlineSamMode"])
        self.assertGreaterEqual(res["qwenDepDelCount"], 2)
        self.assertGreaterEqual(res["qwenDepCardCount"], 2)
        self.assertIn("Optional alt", res["qwenCardText"])
        self.assertIn("Delete", res["qwenCardText"])
        self.assertEqual(res["famIds"], ["qwen21", "flux2_klein", "z_image_turbo"])
        self.assertEqual(
            res["filterLabels"],
            [["all", "All"], ["qwen", "Image Models"], ["loras", "LoRAs"], ["llm", "AI Enhancer"], ["tools", "Tools"]],
        )
        self.assertIn("Qwen Image 2.1 Uncensored", res["qwenCardText"])
        self.assertNotIn("Qwen Image 2.1 UC", res["qwenCardText"])
        self.assertEqual(res["famLoraLinks"], 3)
        self.assertIn("demo_style.safetensors", res["lorasText"])
        self.assertIn("Qwen 2.1", res["lorasText"])
        self.assertIn("Unsupported (SDXL)", res["lorasText"])
        self.assertEqual(res["lorasCount"], "2 installed")
        self.assertEqual(len(res["loraBrowseLinks"]), 4)
        self.assertIn("Wi-Fi", res["addInfoText"])
        self.assertTrue(res["qwenHidden"])
        self.assertTrue(res["lorasVisible"])
        self.assertTrue(res["addBoxOpen"])
        self.assertEqual(res["addSlotVal"], "lora")
        self.assertTrue(res["importPaneVisibleOnLora"])
        self.assertTrue(res["urlPaneHiddenOnLora"])
        self.assertTrue(res["activateHiddenForLora"])
        self.assertTrue(res["activateShownForUnet"])
        self.assertTrue(res["activateDefaultUnchecked"])
        self.assertTrue(res["hasOpenEditBtn"])
        self.assertTrue(res["activeTabAfterOpenEdit"])
        self.assertIn("Qwen 2.1", res["loraMenuText"])
        self.assertIn("SDXL", res["loraMenuText"])
        self.assertTrue(res["warnVisible"])
        self.assertIn("SDXL", res["warnText"])

    def test_post_beta3_audit_ui_regressions(self) -> None:
        import struct

        def _st_bytes(obj: dict) -> bytes:
            hdr = json.dumps(obj).encode("utf-8")
            return struct.pack("<Q", len(hdr)) + hdr + b"\x00\x00"

        comfy_dir = self._tmp / "ComfyUI_post_beta3_audit"
        for rel, data in (
            ("models/diffusion_models/qwen-image-2.1-UC-int8_convrot.safetensors", b"q1"),
            ("models/diffusion_models/qwen_image_2.1_int8_convrot.safetensors", b"q2"),
            ("models/diffusion_models/z_image_turbo_int8_convrot.safetensors", b"zi"),
            ("models/text_encoders/qwen_3_4b_fp8_mixed.safetensors", b"te"),
            ("models/vae/ae.safetensors", b"ae"),
            ("models/loras/qwen_only.safetensors", _st_bytes({"transformer_blocks.0.img_mlp.weight": {"dtype": "BF16", "shape": [4, 4], "data_offsets": [0, 0]}})),
        ):
            p = comfy_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

        cdp = self._connect_cdp()
        with (
            mock.patch.object(config, "comfy_dir", return_value=str(comfy_dir)),
            mock.patch.object(config, "comfy_unet", return_value="qwen-image-2.1-UC-int8_convrot.safetensors"),
            mock.patch("fs.core.models_manager.is_comfy_engine_installed", return_value=True),
            mock.patch("fs.core.comfy.list_loras", return_value=["qwen_only.safetensors"]),
        ):
            cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/#settings/models"})
            res = cdp.eval_js(
                """
                (async () => {
                  const waitSel = async (sel) => {
                    const dl = Date.now() + 8000;
                    while (!document.querySelector(sel) && Date.now() < dl) {
                      await new Promise(r => setTimeout(r, 40));
                    }
                    return document.querySelector(sel);
                  };
                  await waitSel('[data-family-card="qwen21"]');

                  // 1. Default / Set Default on Qwen 2.1 UNET rows + Download in Installed view
                  const qwenText = document.querySelector('[data-family-card="qwen21"]')?.textContent || '';
                  const hasDefaultPill = qwenText.includes('Default');
                  const hasSetDefaultBtn = Boolean(
                    document.querySelector('[data-family-card="qwen21"] [data-action="model-select-local"][data-slot="unet"]')
                  );
                  document.querySelector('[data-action="models-view"][data-view="installed"]').click();
                  await new Promise(r => setTimeout(r, 80));
                  const installedMissDlCount = document.querySelectorAll(
                    '[data-family-card="qwen21"] .fs-dep-card.is-miss [data-action="model-download"]'
                  ).length;

                  // 2. No missing .ml-2 class in Tools
                  const hasMl2 = Boolean(document.querySelector('#set-models-tools .ml-2'));

                  // 3. Switch to Z-Image-Turbo (T2I-only) and verify Library->Canvas is blocked
                  document.querySelector('[data-action="switch-tab"][data-tab="qwen"]').click();
                  await waitSel('#select-model-menu [data-value="z_image_turbo_int8_convrot.safetensors"]');
                  document.querySelector('#select-model-menu [data-value="z_image_turbo_int8_convrot.safetensors"]').click();
                  await new Promise(r => setTimeout(r, 80));
                  const editMod = await import('/js/edit.js');
                  const loraTagOnZImage = document.querySelector('#select-lora-menu [data-value="qwen_only.safetensors"] .fs-model-opt-tag')?.className || '';
                  await editMod.sendImageToCanvas('/assets/favicon.png', { toastMsg: 'SHOULD_NOT_LOAD' });
                  const toastTxt = document.getElementById('fs-toast-stack')?.textContent || '';

                  // 4. loadRecordInEditor switching back to Qwen 2.1 updates LoRA menu compatibility tags
                  await editMod.loadRecordInEditor({
                    id: 'gen_qwen_test',
                    seq: 1,
                    prompt: 'test',
                    prompt_raw: 'test',
                    params: { model: 'qwen-image-2.1-UC-int8_convrot.safetensors' },
                    urls: {},
                  });
                  await new Promise(r => setTimeout(r, 60));
                  const loraTagOnQwen = document.querySelector('#select-lora-menu [data-value="qwen_only.safetensors"] .fs-model-opt-tag')?.className || '';

                  return {
                    hasDefaultPill, hasSetDefaultBtn, installedMissDlCount, hasMl2,
                    toastTxt, loraTagOnZImage, loraTagOnQwen,
                  };
                })()
                """
            )
        self.assertTrue(res["hasDefaultPill"])
        self.assertTrue(res["hasSetDefaultBtn"])
        self.assertGreaterEqual(res["installedMissDlCount"], 1)
        self.assertFalse(res["hasMl2"])
        self.assertIn("Text-to-Image only", res["toastTxt"])
        self.assertNotIn("SHOULD_NOT_LOAD", res["toastTxt"])
        self.assertIn("is-miss", res["loraTagOnZImage"])
        self.assertIn("is-match", res["loraTagOnQwen"])

    def test_stage1_header_pills_and_appearance_theme(self) -> None:
        cdp = self._connect_cdp()
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False})
        try:
            cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
            res = cdp.eval_js(
                """
                (async () => {
                  if (document.readyState !== 'complete') {
                    await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
                  }
                  const initDl = Date.now() + 4000;
                  while (!document.getElementById('tab-btn-qwen')?.classList.contains('active') && Date.now() < initDl) {
                    await new Promise(r => setTimeout(r, 40));
                  }
                  const welcomeClose = document.querySelector('[data-action="welcome-close"]');
                  if (welcomeClose && document.getElementById('setup-dialog')?.open) welcomeClose.click();
                  await new Promise(r => setTimeout(r, 200));

                  const comfyLbl = document.getElementById('hdr-comfy-label')?.textContent?.trim() || '';
                  const llmLbl = document.getElementById('hdr-llm-label')?.textContent?.trim() || '';
                  const settingsMod = await import('/js/settings.js');
                  settingsMod.renderSystemStats({ comfy_online: true, llm_online: true, vram_used_gb: 2.0, vram_total_gb: 12.0, vram_pct: 17 });
                  const vramTxt = document.getElementById('hdr-vram-text')?.textContent?.trim() || '';
                  const inStatusStrip = Boolean(document.querySelector('.fs-status-strip #hdr-vram-text'));
                  const stdStripDisp = getComputedStyle(document.querySelector('.fs-status-strip')).display;
                  const stdAnchorDisp = getComputedStyle(document.querySelector('.fs-status-anchor')).display;
                  const stackH = Math.round(document.querySelector('.fs-header-stack').getBoundingClientRect().height);

                  // Appearance section: switch surface, accent & compact header
                  document.getElementById('tab-btn-settings').click();
                  document.getElementById('set-nav-appearance').click();
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                  const initSurface = document.documentElement.dataset.surface;
                  const initHeader = document.documentElement.dataset.header;
                  const stdH = Math.round(document.querySelector('.fs-header-stack').getBoundingClientRect().height);
                  document.querySelector('[data-action="theme-surface"][data-surface="graphite"]').click();
                  const graphSurface = document.documentElement.dataset.surface;
                  document.querySelector('[data-action="theme-accent"][data-accent="sky"]').click();
                  document.querySelector('[data-action="theme-header"][data-header="compact"]').click();
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                  settingsMod.renderSystemStats({ comfy_online: true, llm_online: true, vram_used_gb: 2.0, vram_total_gb: 12.0, vram_pct: 17 });
                  const compactHeader = document.documentElement.dataset.header;
                  const compactH = Math.round(document.querySelector('.fs-header-stack').getBoundingClientRect().height);
                  const compactStripDisp = getComputedStyle(document.querySelector('.fs-status-strip')).display;
                  const statusBtn = document.getElementById('hdr-status-btn');
                  const statusBtnVisible = Boolean(statusBtn && getComputedStyle(statusBtn).display !== 'none' && statusBtn.getBoundingClientRect().width > 0);
                  const statusLabel = document.getElementById('hdr-status-label')?.textContent?.trim() || '';
                  const statusVram = document.getElementById('hdr-status-vram')?.textContent?.trim() || '';

                  // Toggle status popover
                  statusBtn.click();
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                  const pop = document.getElementById('status-popover');
                  const popOpenText = pop && !pop.classList.contains('hidden') ? pop.textContent : '';
                  statusBtn.click();
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                  const popClosed = Boolean(pop && pop.classList.contains('hidden'));

                  // Switch to Edit tab at 1366x768 in Compact mode — must stay single-row without overflow
                  document.getElementById('tab-btn-qwen').click();
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                  const editCompactH = Math.round(document.querySelector('.fs-header-stack').getBoundingClientRect().height);
                  const modelBarRight = Math.round(document.getElementById('edit-model-bar').getBoundingClientRect().right);

                  const skyAcc = getComputedStyle(document.documentElement).getPropertyValue('--fs-acc').trim();
                  const lsSurf = localStorage.getItem('fs_ui_surface_v2');
                  const lsAcc = localStorage.getItem('fs_ui_accent');
                  const lsHdr = localStorage.getItem('fs_ui_header');

                  return {
                    comfyLbl, llmLbl, vramTxt, inStatusStrip, stdStripDisp, stdAnchorDisp, stackH,
                    initSurface, initHeader, stdH, graphSurface, compactHeader, compactH,
                    compactStripDisp, statusBtnVisible, statusLabel, statusVram,
                    popOpenText, popClosed, editCompactH, modelBarRight,
                    skyAcc, lsSurf, lsAcc, lsHdr,
                  };
                })()
                """
            )
            # Check Compact mode at 1280x720 with active download + missing deps pill has no horizontal overflow
            cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 720, "deviceScaleFactor": 1, "mobile": False})
            compact_1280 = cdp.eval_js(
                """
                (async () => {
                  const dlBtn = document.getElementById('transfer-button');
                  const dlLbl = document.getElementById('transfer-btn-label');
                  const miss = document.getElementById('edit-model-missing-banner');
                  const prevLbl = dlLbl ? dlLbl.textContent : '';
                  const prevMissHidden = miss ? miss.classList.contains('hidden') : true;
                  if (dlBtn) dlBtn.classList.add('is-active');
                  if (dlLbl) dlLbl.textContent = 'Downloading 42% · 18 MB/s';
                  if (miss) miss.classList.remove('hidden');
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                  const overflow = document.documentElement.scrollWidth > window.innerWidth;
                  const scrollW = document.documentElement.scrollWidth;
                  const innerW = window.innerWidth;
                  if (dlBtn) dlBtn.classList.remove('is-active');
                  if (dlLbl) dlLbl.textContent = prevLbl;
                  if (miss) miss.classList.toggle('hidden', prevMissHidden);
                  return { overflow, scrollW, innerW };
                })()
                """
            )
            # Check Standard mode narrow viewport hides title below 820px
            cdp.eval_js("document.documentElement.dataset.header = 'standard';")
            cdp.call("Emulation.setDeviceMetricsOverride", {"width": 760, "height": 768, "deviceScaleFactor": 1, "mobile": False})
            narrow = cdp.eval_js(
                """
                (() => {
                  const titleDisp = getComputedStyle(document.querySelector('.fs-hdr-title')).display;
                  const topH = Math.round(document.querySelector('.fs-hdr-top').getBoundingClientRect().height);
                  document.documentElement.dataset.header = 'compact';
                  return { titleDisp, topH };
                })()
                """
            )
        finally:
            try:
                cdp.call("Emulation.clearDeviceMetricsOverride")
            except Exception:
                pass
        self.assertIn("ComfyUI :8188", res["comfyLbl"])
        self.assertIn(":8081", res["llmLbl"])
        self.assertEqual(res["vramTxt"], "2.0 / 12.0 GB VRAM")
        self.assertTrue(res["inStatusStrip"])
        self.assertNotEqual(res["stdStripDisp"], "none")
        self.assertEqual(res["stdAnchorDisp"], "none")
        self.assertLessEqual(res["stackH"], 104, f"Header stack too tall at 1366x768: {res}")
        self.assertEqual(res["initSurface"], "obsidian")
        self.assertEqual(res["initHeader"], "standard")
        self.assertEqual(res["graphSurface"], "graphite")
        self.assertEqual(res["compactHeader"], "compact")
        self.assertLess(res["compactH"], res["stdH"], f"Compact header did not shrink: {res}")
        self.assertLessEqual(res["compactH"], 64, f"Compact header not single-row: {res}")
        self.assertEqual(res["compactStripDisp"], "none")
        self.assertTrue(res["statusBtnVisible"])
        self.assertEqual(res["statusLabel"], "Ready")
        self.assertEqual(res["statusVram"], "2.0/12.0 GB")
        self.assertIn("ComfyUI :8188", res["popOpenText"])
        self.assertIn(":8081", res["popOpenText"])
        self.assertIn("Free VRAM", res["popOpenText"])
        self.assertTrue(res["popClosed"])
        self.assertLessEqual(res["editCompactH"], 64, f"Compact Edit header not single-row at 1366x768: {res}")
        self.assertLessEqual(res["modelBarRight"], 1367, f"Compact #edit-model-bar overflowed at 1366x768: {res}")
        self.assertFalse(compact_1280["overflow"], f"Compact header overflowed at 1280x720 with active download + missing deps: {compact_1280}")
        self.assertEqual(res["skyAcc"], "#56b4e9")
        self.assertEqual(res["lsSurf"], "graphite")
        self.assertEqual(res["lsAcc"], "sky")
        self.assertEqual(res["lsHdr"], "compact")
        self.assertEqual(narrow["titleDisp"], "none")
        self.assertLessEqual(narrow["topH"], 46, f"Row 1 wrapped at 760px: {narrow}")

        # Verify backend persistence survived reload
        cdp.call("Page.reload")
        reloaded = cdp.eval_js(
            """
            (async () => {
              if (document.readyState !== 'complete') {
                await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
              }
              return {
                surface: document.documentElement.dataset.surface,
                header: document.documentElement.dataset.header,
                acc: getComputedStyle(document.documentElement).getPropertyValue('--fs-acc').trim(),
              };
            })()
            """
        )
        self.assertEqual(reloaded["surface"], "graphite")
        self.assertEqual(reloaded["header"], "compact")
        self.assertEqual(reloaded["acc"], "#56b4e9")

    def test_light_themes_daylight_and_paper_contrast_and_persistence(self) -> None:
        cdp = self._connect_cdp()
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False})
        cdp.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]})
        try:
            cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
            res = cdp.eval_js(
                """
                (async () => {
                  if (document.readyState !== 'complete') {
                    await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
                  }
                  const initDl = Date.now() + 4000;
                  while (!document.getElementById('tab-btn-qwen')?.classList.contains('active') && Date.now() < initDl) {
                    await new Promise(r => setTimeout(r, 40));
                  }
                  const welcomeClose = document.querySelector('[data-action="welcome-close"]');
                  if (welcomeClose && document.getElementById('setup-dialog')?.open) welcomeClose.click();
                  await new Promise(r => setTimeout(r, 150));

                  const _colCanvas = document.createElement('canvas');
                  _colCanvas.width = _colCanvas.height = 1;
                  const _colCtx = _colCanvas.getContext('2d', { willReadFrequently: true });
                  const parseRgb = (str) => {
                    const s = String(str || '').trim();
                    if (!s || s === 'transparent') return null;
                    const m = s.match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/);
                    if (m) return { r: +m[1], g: +m[2], b: +m[3], a: m[4] === undefined ? 1 : +m[4] };
                    const sm = s.match(/color\\(srgb\\s+([\\d.]+)\\s+([\\d.]+)\\s+([\\d.]+)(?:\\s*\\/\\s*([\\d.]+))?\\)/);
                    if (sm) return { r: Math.round(+sm[1] * 255), g: Math.round(+sm[2] * 255), b: Math.round(+sm[3] * 255), a: sm[4] === undefined ? 1 : +sm[4] };
                    try {
                      _colCtx.clearRect(0, 0, 1, 1);
                      _colCtx.fillStyle = s;
                      _colCtx.fillRect(0, 0, 1, 1);
                      const d = _colCtx.getImageData(0, 0, 1, 1).data;
                      return { r: d[0], g: d[1], b: d[2], a: d[3] / 255 };
                    } catch { return null; }
                  };
                  const relLum = ({ r, g, b }) => {
                    const f = (v) => {
                      const c = v / 255;
                      return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
                    };
                    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
                  };
                  const contrast = (c1, c2) => {
                    const l1 = relLum(c1), l2 = relLum(c2);
                    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                  };

                  const blendRgb = (fg, bg) => {
                    const a = fg.a;
                    return {
                      r: Math.round(fg.r * a + bg.r * (1 - a)),
                      g: Math.round(fg.g * a + bg.g * (1 - a)),
                      b: Math.round(fg.b * a + bg.b * (1 - a)),
                      a: 1,
                    };
                  };
                  const effectiveBg = (el, fallbackBg) => {
                    const layers = [];
                    let p = el;
                    while (p && p !== document.documentElement) {
                      const c = parseRgb(getComputedStyle(p).backgroundColor);
                      if (c && c.a > 0.01) {
                        layers.push(c);
                        if (c.a >= 0.99) break;
                      }
                      p = p.parentElement;
                    }
                    let acc = fallbackBg || { r: 255, g: 255, b: 255, a: 1 };
                    for (let i = layers.length - 1; i >= 0; i--) {
                      acc = blendRgb(layers[i], acc);
                    }
                    return acc;
                  };
                  const results = {};
                  const settingsBtn = document.getElementById('tab-btn-settings');
                  settingsBtn.click();
                  document.getElementById('set-nav-appearance').click();
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));

                  // Check dark obsidian button contrast across key accents
                  document.querySelector('[data-action="theme-surface"][data-surface="obsidian"]').click();
                  results.obsidianBtns = {};
                  for (const acc of ['olive', 'sky', 'mono']) {
                    document.querySelector(`[data-action="theme-accent"][data-accent="${acc}"]`).click();
                    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    const btn = document.querySelector('#set-sec-appearance .fs-theme-preview .btn-primary');
                    const fg = parseRgb(getComputedStyle(btn).color);
                    const bg = parseRgb(getComputedStyle(btn).backgroundColor);
                    results.obsidianBtns[acc] = {
                      accHex: getComputedStyle(document.documentElement).getPropertyValue('--fs-acc').trim(),
                      ratio: Number(contrast(fg, bg).toFixed(2)),
                    };
                  }
                  results.monoDark = results.obsidianBtns.mono.accHex;

                  // Check daylight and paper surfaces + contrast across key accents
                  for (const surf of ['daylight', 'paper']) {
                    document.querySelector(`[data-action="theme-surface"][data-surface="${surf}"]`).click();
                    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    const bodyBg = parseRgb(getComputedStyle(document.body).backgroundColor);
                    const bodyFg = parseRgb(getComputedStyle(document.body).color);
                    const accChecks = {};
                    for (const acc of ['olive', 'sky', 'mono']) {
                      document.querySelector(`[data-action="theme-accent"][data-accent="${acc}"]`).click();
                      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                      const btn = document.querySelector('#set-sec-appearance .fs-theme-preview .btn-primary');
                      const fg = parseRgb(getComputedStyle(btn).color);
                      const bg = parseRgb(getComputedStyle(btn).backgroundColor);
                      accChecks[acc] = {
                        accHex: getComputedStyle(document.documentElement).getPropertyValue('--fs-acc').trim(),
                        ratio: Number(contrast(fg, bg).toFixed(2)),
                      };
                    }
                    // Visibility sweep across all 4 tabs + all Settings sections (exclude hidden/modal/overlay/tiny)
                    document.querySelector('[data-action="theme-accent"][data-accent="olive"]').click();
                    const lowContrast = [];
                    const sweepContainer = (root, scopeLabel) => {
                      if (!root) return;
                      for (const el of root.querySelectorAll('h1,h2,h3,p,span,label,button,a')) {
                        const rect = el.getBoundingClientRect();
                        if (rect.width < 4 || rect.height < 4) continue;
                        if (el.closest('#viewer-modal,#cmp-modal,.hidden,[aria-hidden="true"]')) continue;
                        const text = (el.childNodes.length === 1 && el.childNodes[0].nodeType === 3) ? el.textContent.trim() : '';
                        if (!text) continue;
                        const st = getComputedStyle(el);
                        if (st.visibility === 'hidden' || Number(st.opacity) < 0.25) continue;
                        let hiddenAnc = false;
                        for (let a = el.parentElement; a && a !== root; a = a.parentElement) {
                          if (Number(getComputedStyle(a).opacity) < 0.25) { hiddenAnc = true; break; }
                        }
                        if (hiddenAnc) continue;
                        if (el.disabled) continue;
                        const fg = parseRgb(st.color);
                        if (!fg || fg.a < 0.5) continue;
                        const bg = effectiveBg(el, bodyBg);
                        const fgEff = fg.a < 0.99 ? blendRgb(fg, bg) : fg;
                        const cr = contrast(fgEff, bg);
                        if (cr < 3.0) {
                          lowContrast.push({ tab: scopeLabel, tag: el.tagName, cls: String(el.className).slice(0, 60), text: text.slice(0, 30), cr: Number(cr.toFixed(2)) });
                        }
                      }
                    };
                    for (const tab of ['qwen', 'library', 'studio', 'settings']) {
                      document.getElementById('tab-btn-' + tab).click();
                      await new Promise(r => setTimeout(r, 80));
                      if (tab === 'settings') {
                        for (const sec of ['services', 'performance', 'models', 'storage', 'appearance', 'paths']) {
                          document.getElementById('set-nav-' + sec)?.click();
                          await new Promise(r => setTimeout(r, 40));
                          sweepContainer(document.getElementById('page-settings'), 'settings:' + sec);
                        }
                      } else {
                        sweepContainer(document.getElementById('page-' + tab), tab);
                      }
                    }
                    // Empty Queue Drawer contrast check
                    document.getElementById('hdr-queue-btn')?.click();
                    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    const qEmptyHeading = document.querySelector('#qv3-reel-empty-state p.font-semibold');
                    const qEmptyRatio = qEmptyHeading
                      ? Number(contrast(parseRgb(getComputedStyle(qEmptyHeading).color), effectiveBg(qEmptyHeading, bodyBg)).toFixed(2))
                      : 0;
                    document.getElementById('hdr-queue-btn')?.click();
                    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    // Library Compare Pick 2 hint bar contrast check
                    document.getElementById('tab-btn-library')?.click();
                    await new Promise(r => setTimeout(r, 60));
                    document.getElementById('btn-lib-cmp2')?.click();
                    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    const cmpHintTxt = document.getElementById('lib-cmp-hint-text');
                    const cmpHintRatio = cmpHintTxt
                      ? Number(contrast(parseRgb(getComputedStyle(cmpHintTxt).color), effectiveBg(cmpHintTxt, bodyBg)).toFixed(2))
                      : 0;
                    document.querySelector('[data-action="lib-cancel-cmp2"]')?.click();
                    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    document.getElementById('tab-btn-settings')?.click();
                    document.getElementById('set-nav-appearance')?.click();
                    results[surf] = {
                      surface: document.documentElement.dataset.surface,
                      theme: document.documentElement.dataset.theme,
                      bgLum: Number(relLum(bodyBg).toFixed(3)),
                      fgLum: Number(relLum(bodyFg).toFixed(3)),
                      accChecks,
                      qEmptyRatio,
                      cmpHintRatio,
                      lowContrastCount: lowContrast.length,
                      lowContrastSample: lowContrast.slice(0, 8),
                    };
                  }

                  // Persist Paper + Olive and reload
                  document.getElementById('tab-btn-settings').click();
                  document.getElementById('set-nav-appearance').click();
                  document.querySelector('[data-action="theme-surface"][data-surface="paper"]').click();
                  document.querySelector('[data-action="theme-accent"][data-accent="olive"]').click();
                  await new Promise(r => setTimeout(r, 150));
                  return results;
                })()
                """
            )
            self.assertEqual(res["monoDark"], "#d4d6dc")
            for acc, ck in res["obsidianBtns"].items():
                self.assertGreaterEqual(ck["ratio"], 4.5, f"obsidian/{acc} primary btn contrast < 4.5: {ck}")
            for surf in ("daylight", "paper"):
                info = res[surf]
                self.assertEqual(info["surface"], surf)
                self.assertEqual(info["theme"], "light")
                self.assertGreater(info["bgLum"], 0.8, f"{surf} body bg not light enough: {info}")
                self.assertLess(info["fgLum"], 0.15, f"{surf} body text not dark enough: {info}")
                self.assertEqual(info["accChecks"]["mono"]["accHex"], "#272930")
                for acc, ck in info["accChecks"].items():
                    self.assertGreaterEqual(ck["ratio"], 4.5, f"{surf}/{acc} primary btn contrast < 4.5: {ck}")
                self.assertGreaterEqual(info["qEmptyRatio"], 4.5, f"{surf} empty queue heading contrast < 4.5: {info}")
                self.assertGreaterEqual(info["cmpHintRatio"], 4.5, f"{surf} library compare hint contrast < 4.5: {info}")
                self.assertEqual(info["lowContrastCount"], 0, f"{surf} had low-contrast text: {info['lowContrastSample']}")

            # Reload preserves Paper light theme
            cdp.call("Page.reload")
            reloaded = cdp.eval_js(
                """
                (async () => {
                  if (document.readyState !== 'complete') {
                    await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
                  }
                  const initDl = Date.now() + 4000;
                  while (!document.getElementById('tab-btn-qwen')?.classList.contains('active') && Date.now() < initDl) {
                    await new Promise(r => setTimeout(r, 40));
                  }
                  const welcomeClose = document.querySelector('[data-action="welcome-close"]');
                  if (welcomeClose && document.getElementById('setup-dialog')?.open) welcomeClose.click();
                  return {
                    surface: document.documentElement.dataset.surface,
                    theme: document.documentElement.dataset.theme,
                    header: document.documentElement.dataset.header,
                  };
                })()
                """
            )
            self.assertEqual(reloaded, {"surface": "paper", "theme": "light", "header": "standard"})

            # Reset restores Obsidian + Standard + Olive
            reset_res = cdp.eval_js(
                """
                (async () => {
                  document.getElementById('tab-btn-settings').click();
                  document.getElementById('set-nav-appearance').click();
                  document.querySelector('[data-action="theme-reset"]').click();
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                  return {
                    surface: document.documentElement.dataset.surface,
                    theme: document.documentElement.dataset.theme,
                    header: document.documentElement.dataset.header,
                    acc: getComputedStyle(document.documentElement).getPropertyValue('--fs-acc').trim(),
                  };
                })()
                """
            )
            self.assertEqual(reset_res, {"surface": "obsidian", "theme": "dark", "header": "standard", "acc": "#a3b350"})
        finally:
            try:
                cdp.call("Emulation.clearDeviceMetricsOverride")
            except Exception:
                pass

    def test_output_dock_aspect_ratios_custom_warnings_and_edit_lock(self):
        cdp = self._connect_cdp()
        cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
        res = cdp.eval_js(
            """
            (async () => {
              if (document.readyState !== 'complete') {
                await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
              }
              await new Promise(r => setTimeout(r, 150));
              const welcomeClose = document.querySelector('[data-action="welcome-close"]');
              if (welcomeClose && document.getElementById('setup-dialog')?.open) welcomeClose.click();
              document.getElementById('tab-btn-qwen').click();
              const pop = document.getElementById('output-popover');
              const btnPop = document.getElementById('btn-output-pop');
              const swapBtn = document.getElementById('btn-aspect-swap');
              const warnEl = document.getElementById('output-pop-size-warn');
              const cw = document.getElementById('input-custom-w');
              const ch = document.getElementById('input-custom-h');
              const advBadge = document.getElementById('badge-adv-summary');
              const editOnlyIds = ['feather-slider-wrap', 'denoise-slider-wrap'];
              const t2iEditOnlyHidden = editOnlyIds.every(id => document.getElementById(id)?.classList.contains('hidden'));
              const t2iQuickTogglesDisabled = (
                !document.getElementById('upscale-toggle-wrap')?.classList.contains('hidden')
                && !document.getElementById('mask-crop-toggle-wrap')?.classList.contains('hidden')
                && document.getElementById('q-upscale')?.disabled === true
                && document.getElementById('q-mask-crop')?.disabled === true
              );
              const t2iAdvNoDen = !advBadge.textContent.includes('den');

              // Batch ×4 must not leak into Advanced Settings badge
              document.querySelector('#edit-batch-seg [data-count="4"]').click();
              const batch4AdvText = advBadge.textContent;
              const batch4AdvActive = advBadge.classList.contains('is-active');
              document.querySelector('#edit-batch-seg [data-count="1"]').click();

              btnPop.click();
              const opened = pop.classList.contains('open');

              // 16:9 -> 1376 x 768
              document.querySelector('#output-pop-t2i-section [data-ratio="16:9"]').click();
              const dims169 = document.getElementById('output-dock-dims').textContent.trim();
              const hero169 = document.getElementById('t2i-aspect-dims').textContent.trim();
              const swapEnabled169 = !swapBtn.disabled;

              // Swap -> 9:16 (768 x 1376)
              swapBtn.click();
              const dims916 = document.getElementById('output-dock-dims').textContent.trim();
              const active916 = document.querySelector('#output-pop-t2i-section [data-ratio="9:16"]').classList.contains('active');

              // Custom warnings
              document.querySelector('#output-pop-t2i-section [data-ratio="custom"]').click();
              cw.value = '256'; ch.value = '1024';
              cw.dispatchEvent(new Event('change', { bubbles: true }));
              const warnSmall = warnEl.textContent;

              cw.value = '2048'; ch.value = '2048';
              cw.dispatchEvent(new Event('change', { bubbles: true }));
              ch.dispatchEvent(new Event('change', { bubbles: true }));
              const warnLarge = warnEl.textContent;
              const vramLarge = document.getElementById('output-pop-vram').textContent;

              cw.value = '1920'; ch.value = '512';
              cw.dispatchEvent(new Event('change', { bubbles: true }));
              ch.dispatchEvent(new Event('change', { bubbles: true }));
              const warnWide = warnEl.textContent;

              // Switching MP keeps popover open, Escape closes it
              document.querySelector('#output-pop-t2i-section [data-ratio="4:3"]').click();
              document.querySelector('#output-pop-mp-grid [data-value="1280"]').click();
              const stillOpenAfterMp = pop.classList.contains('open');
              const dims43High = document.getElementById('output-dock-dims').textContent.trim();
              document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
              const closedOnEsc = !pop.classList.contains('open');

              // Edit mode locks ratio to Match Source & reveals Original MP + edit-only controls
              const canvas = await import('/js/canvas.js');
              const c = document.createElement('canvas');
              c.width = 64; c.height = 32;
              c.getContext('2d').fillStyle = '#445566';
              c.getContext('2d').fillRect(0, 0, 64, 32);
              await canvas.loadCanvasImage(c.toDataURL('image/png'));
              const editRatio = document.getElementById('output-dock-ratio').textContent.trim();
              const editSwapDisabled = swapBtn.disabled;
              const editSecVisible = !document.getElementById('output-pop-edit-section').classList.contains('hidden');
              const origMpVisible = !document.getElementById('output-pop-mp-original').classList.contains('hidden');
              const editOnlyVisibleInEdit = editOnlyIds.every(id => !document.getElementById(id)?.classList.contains('hidden'));
              const editQuickTogglesState = (
                !document.getElementById('upscale-toggle-wrap')?.classList.contains('hidden')
                && !document.getElementById('mask-crop-toggle-wrap')?.classList.contains('hidden')
                && document.getElementById('q-upscale')?.disabled === false
                && document.getElementById('q-mask-crop')?.disabled === true
              );
              const editAdvHasDen = advBadge.textContent.includes('den');

              // Restore clean T2I 1:1
              canvas.clearCanvasAll();
              document.querySelector('#output-pop-mp-grid [data-value="1024"]').click();
              document.querySelector('#output-pop-t2i-section [data-ratio="1:1"]').click();
              const editOnlyHiddenAfterClear = editOnlyIds.every(id => document.getElementById(id)?.classList.contains('hidden'));
              const quickTogglesDisabledAfterClear = (
                !document.getElementById('upscale-toggle-wrap')?.classList.contains('hidden')
                && !document.getElementById('mask-crop-toggle-wrap')?.classList.contains('hidden')
                && document.getElementById('q-upscale')?.disabled === true
                && document.getElementById('q-mask-crop')?.disabled === true
              );
              const t2iAdvNoDenAfterClear = !advBadge.textContent.includes('den');

              // Audit UI consistency checks
              const pillSaveSticky = Boolean(document.getElementById('btn-pill-save')?.parentElement?.classList.contains('fs-sticky-save-bar'));
              const manageModelsBtn = document.querySelector('[data-action="settings-jump"][data-section="models"][data-model-filter="qwen"]')?.textContent?.trim() || '';
              const resetUiDesc = document.querySelector('[data-action="reset-ui-defaults"]')?.parentElement?.textContent || '';

              return {
                t2iEditOnlyHidden, t2iQuickTogglesDisabled, t2iAdvNoDen, batch4AdvText, batch4AdvActive,
                opened, dims169, hero169, swapEnabled169, dims916, active916,
                warnSmall, warnLarge, vramLarge, warnWide,
                stillOpenAfterMp, dims43High, closedOnEsc,
                editRatio, editSwapDisabled, editSecVisible, origMpVisible,
                editOnlyVisibleInEdit, editQuickTogglesState, editAdvHasDen, editOnlyHiddenAfterClear, quickTogglesDisabledAfterClear, t2iAdvNoDenAfterClear,
                pillSaveSticky, manageModelsBtn, resetUiDesc,
              };
            })()
            """
        )
        self.assertTrue(res["t2iEditOnlyHidden"])
        self.assertTrue(res["t2iQuickTogglesDisabled"])
        self.assertTrue(res["editQuickTogglesState"])
        self.assertTrue(res["quickTogglesDisabledAfterClear"])
        self.assertTrue(res["t2iAdvNoDen"])
        self.assertNotIn("×4", res["batch4AdvText"])
        self.assertFalse(res["batch4AdvActive"])
        self.assertTrue(res["opened"])
        self.assertEqual(res["dims169"], "1376 × 768")
        self.assertEqual(res["hero169"], "1376 × 768 px")
        self.assertTrue(res["swapEnabled169"])
        self.assertEqual(res["dims916"], "768 × 1376")
        self.assertTrue(res["active916"])
        self.assertIn("512 px", res["warnSmall"])
        self.assertIn(">2.4 MP", res["warnLarge"])
        self.assertTrue("Heavy" in res["vramLarge"] or "Slower" in res["vramLarge"], res["vramLarge"])
        self.assertIn(">2.5:1", res["warnWide"])
        self.assertTrue(res["stillOpenAfterMp"])
        self.assertEqual(res["dims43High"], "1472 × 1120")
        self.assertTrue(res["closedOnEsc"])
        self.assertEqual(res["editRatio"], "Match")
        self.assertTrue(res["editSwapDisabled"])
        self.assertTrue(res["editSecVisible"])
        self.assertTrue(res["origMpVisible"])
        self.assertTrue(res["editOnlyVisibleInEdit"])
        self.assertTrue(res["editAdvHasDen"])
        self.assertTrue(res["editOnlyHiddenAfterClear"])
        self.assertTrue(res["t2iAdvNoDenAfterClear"])
        self.assertTrue(res["pillSaveSticky"])
        self.assertEqual(res["manageModelsBtn"], "Manage Image Models →")
        self.assertIn("aspect ratio", res["resetUiDesc"].lower())

    def test_stage2_library_and_viewer_redesign(self) -> None:
        from datetime import datetime, timedelta
        from PIL import Image
        from fs.core import history as history_mod

        today_ts = datetime.now().strftime("%Y-%m-%d 12:00:00")
        yest_ts = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d 10:00:00")

        img_dir = self._tmp / "stage2_imgs"
        img_dir.mkdir(parents=True, exist_ok=True)
        paths = {}
        for name, col in (
            ("out", (80, 120, 180)),
            ("raw", (70, 110, 170)),
            ("ref", (120, 90, 90)),
            ("mask", (255, 255, 255)),
            ("ref2", (90, 150, 90)),
            ("ref3", (150, 130, 80)),
        ):
            p = img_dir / f"{name}.png"
            Image.new("RGB", (64, 48), col).save(p, "PNG")
            paths[name] = str(p)

        hdir = self._tmp / "stage2_history"
        with (
            mock.patch.object(config, "history_dir", return_value=str(hdir)),
            mock.patch.object(config, "history_limit", return_value=0),
            mock.patch.object(config, "save_format", return_value="png"),
        ):
            # Log 6 records: 1 oldest with full 6 stages (yesterday), 5 newer today (one T2I)
            r_full = history_mod.log_generation(
                "qwen",
                "full stage prompt",
                {"seed": 111, "steps": 20, "cfg": 1.0, "denoise": 0.9, "model": "qwen.safetensors"},
                ref_path=paths["ref"],
                out_path=paths["out"],
                raw_path=paths["raw"],
                mask_path=paths["mask"],
                ref_files=[paths["ref2"], paths["ref3"]],
            )
            r_t2i = history_mod.log_generation(
                "qwen",
                "t2i prompt only",
                {"seed": 222, "steps": 28, "cfg": 1.5, "denoise": 1.0, "model": "qwen.safetensors"},
                out_path=paths["out"],
            )
            extra_ids = []
            for idx in range(4):
                rec = history_mod.log_generation(
                    "qwen",
                    f"batch item {idx}",
                    {"seed": 300 + idx, "steps": 20, "cfg": 1.0, "denoise": 0.9, "model": "qwen.safetensors"},
                    ref_path=paths["ref"],
                    out_path=paths["out"],
                )
                extra_ids.append(rec["id"])

            # Patch timestamps to Yesterday / Today for date separator verification
            with history_mod._LOCK:
                recs = history_mod.ensure_migrated()
                for rec in recs:
                    rec["ts"] = yest_ts if rec["id"] == r_full["id"] else today_ts
                history_mod._rewrite_unlocked(recs)

            cdp = self._connect_cdp()
            cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False})
            try:
                cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
                res = cdp.eval_js(
                    f"""
                    (async () => {{
                      if (document.readyState !== 'complete') {{
                        await new Promise(resolve => window.addEventListener('load', resolve, {{ once: true }}));
                      }}
                      const welcomeDl = Date.now() + 3000;
                      while (!document.getElementById('setup-dialog')?.open && Date.now() < welcomeDl) {{
                        await new Promise(r => setTimeout(r, 50));
                      }}
                      const welcomeClose = document.querySelector('[data-action="welcome-close"]');
                      if (welcomeClose && document.getElementById('setup-dialog')?.open) welcomeClose.click();

                      document.getElementById('tab-btn-library').click();
                      const waitFor = async (fn, ms = 6000) => {{
                        const dl = Date.now() + ms;
                        while (!fn() && Date.now() < dl) await new Promise(r => setTimeout(r, 40));
                      }};
                      await waitFor(() => document.querySelectorAll('#lib-gallery-grid .lib-card').length === 6);
                      await waitFor(() => document.getElementById('hist-prompt-text')?.value?.length > 0);

                      // Default view is Grid (no date dividers), switch to By Date -> List -> Grid
                      const defaultViewGridActive = document.getElementById('lib-view-grid').classList.contains('active');
                      const dateLabelsInGrid = document.querySelectorAll('.lib-date-sep').length;
                      document.getElementById('lib-view-date').click();
                      await waitFor(() => document.querySelectorAll('.lib-date-sep-label').length === 2);
                      const dateLabels = Array.from(document.querySelectorAll('.lib-date-sep-label')).map(e => e.textContent.trim());
                      document.getElementById('lib-view-list').click();
                      await waitFor(() => document.getElementById('lib-gallery-grid').classList.contains('is-list-mode'));
                      const listRows = document.querySelectorAll('#lib-gallery-grid .lib-list-row').length;
                      const listHasPrompt = (document.querySelector('#lib-gallery-grid .lib-list-prompt')?.textContent || '').trim().length > 0;
                      const colsDisabledInList = document.getElementById('grid-btn-4').disabled;
                      document.getElementById('lib-view-grid').click();
                      await waitFor(() => !document.getElementById('lib-gallery-grid').classList.contains('is-list-mode'));
                      const colsEnabledInGrid = !document.getElementById('grid-btn-4').disabled;
                      const t2iCard = document.querySelector('.lib-card[data-id="{r_t2i["id"]}"]');
                      const t2iTag = t2iCard?.querySelector('.lib-card-tag')?.textContent?.trim() || '';
                      const fullCard = document.querySelector('.lib-card[data-id="{r_full["id"]}"]');
                      const maskTag = fullCard?.querySelector('.lib-card-tag')?.textContent?.trim() || '';

                      // Crop / Fit toggle
                      document.getElementById('lib-fit-fit').click();
                      const fitActive = document.getElementById('lib-gallery-grid').classList.contains('is-fit-mode');
                      document.getElementById('lib-fit-crop').click();

                      // Stage pill hidden on T2I-only record
                      t2iCard.click();
                      await waitFor(() => document.getElementById('hist-meta-gen').textContent.includes('GEN #2'));
                      const stageHiddenOnT2i = document.getElementById('hist-stage-col').classList.contains('hidden');
                      const heroHasStagesOnT2i = document.getElementById('hist-side-container').classList.contains('has-stages');

                      // Stage pill shows all 6 stages on full record
                      fullCard.click();
                      await waitFor(() => document.getElementById('hist-meta-gen').textContent.includes('GEN #1'));
                      const stageVisibleOnFull = !document.getElementById('hist-stage-col').classList.contains('hidden');
                      const heroHasStagesOnFull = document.getElementById('hist-side-container').classList.contains('has-stages');
                      const visibleStages = ['out','raw','ref','mask','ref2','ref3'].filter(
                        k => getComputedStyle(document.getElementById(`hist-fig-${{k}}`)).display !== 'none'
                      );

                      // Stage hotkey 4 selects Mask inside Library tab, 1 returns to Result
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: '4', code: 'Digit4', bubbles: true }}));
                      const hotkeyMaskActive = document.getElementById('hist-fig-mask').classList.contains('active');
                      const hotkeyRef2Mask = document.getElementById('lib-send-ref2-stage').textContent.trim();
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: '1', code: 'Digit1', bubbles: true }}));
                      const hotkeyOutActive = document.getElementById('hist-fig-out').classList.contains('active');

                      // Double-click active card & Enter key both open Viewer
                      fullCard.dispatchEvent(new MouseEvent('dblclick', {{ bubbles: true }}));
                      await waitFor(() => !document.getElementById('cmp-modal').classList.contains('hidden'));
                      const dblClickOpenedViewer = !document.getElementById('cmp-modal').classList.contains('hidden');
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Escape', bubbles: true }}));
                      await waitFor(() => document.getElementById('cmp-modal').classList.contains('hidden'));
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', bubbles: true }}));
                      await waitFor(() => !document.getElementById('cmp-modal').classList.contains('hidden'));
                      const enterOpenedViewer = !document.getElementById('cmp-modal').classList.contains('hidden');
                      document.querySelector('[data-action="viewer-close"]').click();
                      await waitFor(() => document.getElementById('cmp-modal').classList.contains('hidden'));

                      // Dynamic stage labels on Send Ref 2 & top-bar Download after switching to Mask stage
                      document.getElementById('hist-fig-mask').click();
                      const ref2StageMask = document.getElementById('lib-send-ref2-stage').textContent.trim();
                      const dlTitleMask = document.getElementById('hist-download-btn').getAttribute('title') || '';
                      document.getElementById('hist-fig-out').click();
                      const ref2StageOut = document.getElementById('lib-send-ref2-stage').textContent.trim();

                      // Compare (Pick 2) button active state & text
                      document.getElementById('btn-lib-cmp2').click();
                      const cmpActive = document.getElementById('btn-lib-cmp2').classList.contains('is-active');
                      const cmpActiveText = document.getElementById('btn-lib-cmp2-text').textContent.trim();
                      document.getElementById('btn-lib-cmp2').click();
                      const cmpIdleText = document.getElementById('btn-lib-cmp2-text').textContent.trim();

                      // Original HUD Parameters Accordion
                      const hudBox = document.getElementById('hist-params-detailed');
                      const hudStrip = hudBox.querySelector('[data-action="lib-toggle-hud"]');
                      const hudDrawer = document.getElementById('hud-drawer');
                      const paramsClosedInitially = hudDrawer.classList.contains('is-collapsed') && !hudBox.classList.contains('open');
                      hudStrip.click();
                      await new Promise(r => setTimeout(r, 260));
                      const paramsVisible = !hudDrawer.classList.contains('is-collapsed') && hudBox.classList.contains('open');
                      const chevTransformOpen = document.getElementById('hud-chevron').style.transform;
                      const drawerText = hudDrawer.textContent || '';
                      // Clicking copy-seed inside strip must keep drawer open
                      hudStrip.querySelector('[data-action="lib-copy-seed"]').click();
                      const stayedOpenAfterSeedClick = !hudDrawer.classList.contains('is-collapsed') && hudBox.classList.contains('open');
                      hudStrip.click();
                      const paramsClosedAgain = hudDrawer.classList.contains('is-collapsed') && !hudBox.classList.contains('open');

                      // Variant 4: no More menu; all 5 Send: buttons directly visible
                      const hasMoreMenu = Boolean(document.getElementById('lib-more-menu'));
                      const sendActionsVisible = ['lib-send-out','lib-send-ref','lib-send-mask','lib-send-ref2','lib-send-prompt'].every(act => {{
                        const btn = document.querySelector(`.fs-lib-send-group [data-action="${{act}}"]`);
                        return Boolean(btn) && getComputedStyle(btn).display !== 'none' && btn.getBoundingClientRect().width > 0;
                      }});

                      // ArrowUp / ArrowDown row navigation across date divider
                      const cards = Array.from(document.querySelectorAll('#lib-gallery-grid .lib-card'));
                      cards[0].click();
                      await waitFor(() => document.querySelector('#lib-gallery-grid .lib-card.active')?.dataset.id === cards[0].dataset.id);
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'ArrowDown', bubbles: true }}));
                      await waitFor(() => document.querySelector('#lib-gallery-grid .lib-card.active')?.dataset.id !== cards[0].dataset.id, 1200);
                      const afterDownId = document.querySelector('#lib-gallery-grid .lib-card.active')?.dataset.id;
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'ArrowUp', bubbles: true }}));
                      await waitFor(() => document.querySelector('#lib-gallery-grid .lib-card.active')?.dataset.id === cards[0].dataset.id, 1200);
                      const afterUpId = document.querySelector('#lib-gallery-grid .lib-card.active')?.dataset.id;

                      // Shift+Click range select & contextual bar
                      cards[0].click();
                      cards[2].dispatchEvent(new MouseEvent('click', {{ bubbles: true, shiftKey: true }}));
                      const selectBarVisible = !document.getElementById('lib-footer-select').classList.contains('hidden');
                      const selBmText = document.getElementById('btn-lib-sel-bookmark').textContent.trim();
                      document.getElementById('btn-lib-sel-all').click();
                      const selAllText = document.getElementById('btn-lib-sel-delete').textContent.trim();
                      document.getElementById('btn-lib-sel-invert').click();
                      const selInvText = document.getElementById('btn-lib-sel-delete').textContent.trim();
                      document.getElementById('btn-lib-sel-done').click();

                      // Pair Compare (Ctrl+Click) diff strip (compact + expand toggle + Swap A <-> B)
                      t2iCard.click();
                      await waitFor(() => document.getElementById('hist-meta-gen').textContent.includes('GEN #2'));
                      fullCard.dispatchEvent(new MouseEvent('click', {{ bubbles: true, ctrlKey: true }}));
                      await waitFor(() => !document.getElementById('cmp-modal').classList.contains('hidden'));
                      const diffVisible = !document.getElementById('viewer-compare-diff').classList.contains('hidden');
                      const diffText = document.getElementById('viewer-compare-diff').textContent.trim();
                      const swapBtn = document.getElementById('cmp-pair-swap-btn');
                      const swapVisible = Boolean(swapBtn && !swapBtn.classList.contains('hidden'));
                      const lblLeftBefore = document.getElementById('cmp-flt-lbl-left').textContent.trim();
                      const lblRightBefore = document.getElementById('cmp-flt-lbl-right').textContent.trim();
                      swapBtn?.click();
                      const lblLeftAfter = document.getElementById('cmp-flt-lbl-left').textContent.trim();
                      const lblRightAfter = document.getElementById('cmp-flt-lbl-right').textContent.trim();
                      const diffToggleBtn = document.getElementById('viewer-diff-toggle');
                      const hasDiffToggle = Boolean(diffToggleBtn);
                      const diffToggleBefore = diffToggleBtn ? diffToggleBtn.textContent.trim() : '';
                      let diffToggleAfter = '';
                      let diffExpanded = false;
                      if (diffToggleBtn) {{
                        diffToggleBtn.click();
                        diffExpanded = document.getElementById('viewer-compare-diff').classList.contains('is-expanded');
                        diffToggleAfter = document.getElementById('viewer-diff-toggle')?.textContent?.trim() || '';
                      }}
                      document.querySelector('[data-action="viewer-close"]').click();

                      // Viewer B bookmark hotkey
                      fullCard.click();
                      await waitFor(() => document.getElementById('hist-meta-gen').textContent.includes('GEN #1'));
                      document.querySelector('[data-action="lib-open-viewer"]').click();
                      await waitFor(() => !document.getElementById('cmp-modal').classList.contains('hidden'));
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'b', code: 'KeyB', bubbles: true }}));
                      await waitFor(() => document.getElementById('viewer-act-fav').classList.contains('is-fav-active'));
                      const viewerFavActive = document.getElementById('viewer-act-fav').classList.contains('is-fav-active');
                      document.querySelector('[data-action="viewer-close"]').click();

                      return {{
                        defaultViewGridActive, dateLabelsInGrid, dateLabels, listRows, listHasPrompt, colsDisabledInList, colsEnabledInGrid,
                        t2iTag, maskTag, fitActive,
                        hotkeyMaskActive, hotkeyRef2Mask, hotkeyOutActive, dblClickOpenedViewer, enterOpenedViewer,
                        swapVisible, lblLeftBefore, lblRightBefore, lblLeftAfter, lblRightAfter,
                        stageHiddenOnT2i, heroHasStagesOnT2i, stageVisibleOnFull, heroHasStagesOnFull, visibleStages,
                        ref2StageMask, dlTitleMask, ref2StageOut, cmpActive, cmpActiveText, cmpIdleText,
                        paramsClosedInitially, paramsVisible, chevTransformOpen, drawerText, stayedOpenAfterSeedClick, paramsClosedAgain,
                        hasMoreMenu, sendActionsVisible,
                        movedDown: afterDownId !== cards[0].dataset.id,
                        movedBackUp: afterUpId === cards[0].dataset.id,
                        selectBarVisible, selBmText, selAllText, selInvText,
                        diffVisible, diffText, hasDiffToggle, diffToggleBefore, diffToggleAfter, diffExpanded, viewerFavActive,
                      }};
                    }})()
                    """
                )
            finally:
                try:
                    cdp.call("Emulation.clearDeviceMetricsOverride")
                except Exception:
                    pass

        self.assertTrue(res["defaultViewGridActive"])
        self.assertEqual(res["dateLabelsInGrid"], 0)
        self.assertEqual(res["dateLabels"], ["Today", "Yesterday"])
        self.assertEqual(res["listRows"], 6)
        self.assertTrue(res["listHasPrompt"])
        self.assertTrue(res["colsDisabledInList"])
        self.assertTrue(res["colsEnabledInGrid"])
        self.assertTrue(res["hotkeyMaskActive"])
        self.assertEqual(res["hotkeyRef2Mask"], "Mask")
        self.assertTrue(res["hotkeyOutActive"])
        self.assertTrue(res["dblClickOpenedViewer"])
        self.assertTrue(res["enterOpenedViewer"])
        self.assertTrue(res["swapVisible"])
        self.assertEqual(res["lblLeftBefore"], res["lblRightAfter"])
        self.assertEqual(res["lblRightBefore"], res["lblLeftAfter"])
        self.assertEqual(res["t2iTag"], "T2I")
        self.assertEqual(res["maskTag"], "Mask")
        self.assertTrue(res["fitActive"])
        self.assertTrue(res["stageHiddenOnT2i"])
        self.assertFalse(res["heroHasStagesOnT2i"])
        self.assertTrue(res["stageVisibleOnFull"])
        self.assertTrue(res["heroHasStagesOnFull"])
        self.assertEqual(res["visibleStages"], ["out", "raw", "ref", "mask", "ref2", "ref3"])
        self.assertEqual(res["ref2StageMask"], "Mask")
        self.assertIn("Mask", res["dlTitleMask"])
        self.assertEqual(res["ref2StageOut"], "Result")
        self.assertTrue(res["cmpActive"])
        self.assertEqual(res["cmpActiveText"], "Cancel Pick (0/2)")
        self.assertEqual(res["cmpIdleText"], "Compare (Pick 2)")
        self.assertTrue(res["paramsClosedInitially"])
        self.assertTrue(res["paramsVisible"])
        self.assertEqual(res["chevTransformOpen"], "rotate(180deg)")
        self.assertIn("Output Size:", res["drawerText"])
        self.assertIn("Inpaint Mask:", res["drawerText"])
        self.assertIn("Extra Refs:", res["drawerText"])
        self.assertTrue(res["stayedOpenAfterSeedClick"])
        self.assertTrue(res["paramsClosedAgain"])
        self.assertFalse(res["hasMoreMenu"])
        self.assertTrue(res["sendActionsVisible"])
        self.assertTrue(res["movedDown"])
        self.assertTrue(res["movedBackUp"])
        self.assertTrue(res["selectBarVisible"])
        self.assertEqual(res["selBmText"], "Bookmark (3)")
        self.assertEqual(res["selAllText"], "Delete (6)")
        self.assertEqual(res["selInvText"], "Delete (0)")
        self.assertTrue(res["diffVisible"])
        self.assertIn("Seed:", res["diffText"])
        self.assertIn("Steps:", res["diffText"])
        self.assertIn("Prompt:changed", res["diffText"].replace(" ", ""))
        self.assertTrue(res["hasDiffToggle"])
        self.assertIn("more", res["diffToggleBefore"])
        self.assertTrue(res["diffExpanded"])
        self.assertEqual(res["diffToggleAfter"], "Show less")
        self.assertTrue(res["viewerFavActive"])

    def test_stage2_bugfixes_shift_anchor_viewer_space_stage_and_delete_page(self) -> None:
        from PIL import Image
        from fs.core import history as history_mod

        img_dir = self._tmp / "bugfix_imgs"
        img_dir.mkdir(parents=True, exist_ok=True)
        out_p = img_dir / "out.png"
        mask_p = img_dir / "mask.png"
        Image.new("RGB", (64, 48), (70, 100, 150)).save(out_p, "PNG")
        Image.new("RGB", (64, 48), (255, 255, 255)).save(mask_p, "PNG")

        hdir = self._tmp / "bugfix_history"
        with (
            mock.patch.object(config, "history_dir", return_value=str(hdir)),
            mock.patch.object(config, "history_limit", return_value=0),
            mock.patch.object(config, "save_format", return_value="png"),
        ):
            # Log 45 records so items below index 40 require preserveLoadedCount on delete.
            # Records 0, 1 (oldest, seq 1, 2) have masks; record 2 (seq 3) has no mask.
            # Record 44 (newest, seq 45) and 43 (seq 44) have masks; record 42 (seq 43) has no mask.
            created_ids = []
            for i in range(45):
                with_mask = i in (0, 1, 43, 44)
                rec = history_mod.log_generation(
                    "qwen",
                    f"bugfix item {i + 1}",
                    {"seed": 1000 + i, "steps": 20, "cfg": 1.0, "denoise": 0.9, "model": "qwen.safetensors"},
                    out_path=str(out_p),
                    mask_path=str(mask_p) if with_mask else None,
                )
                created_ids.append(rec["id"])

            cdp = self._connect_cdp()
            cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False})
            try:
                cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
                res = cdp.eval_js(
                    f"""
                    (async () => {{
                      const welcomeDl = Date.now() + 3000;
                      while (!document.getElementById('setup-dialog')?.open && Date.now() < welcomeDl) {{
                        await new Promise(r => setTimeout(r, 50));
                      }}
                      const welcomeClose = document.querySelector('[data-action="welcome-close"]');
                      if (welcomeClose && document.getElementById('setup-dialog')?.open) welcomeClose.click();

                      document.getElementById('tab-btn-library').click();
                      const waitFor = async (fn, ms = 6000) => {{
                        const dl = Date.now() + ms;
                        while (!fn() && Date.now() < dl) await new Promise(r => setTimeout(r, 40));
                      }};
                      await waitFor(() => document.querySelectorAll('#lib-gallery-grid .lib-card').length === 40);
                      await waitFor(() => document.getElementById('hist-meta-gen').textContent.includes('GEN #45'));

                      // 1. Shift+Click after ArrowDown uses the arrow-navigated card as anchor
                      const cards = () => Array.from(document.querySelectorAll('#lib-gallery-grid .lib-card'));
                      cards()[0].click();
                      await waitFor(() => document.getElementById('hist-meta-gen').textContent.includes('GEN #45'));
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'ArrowDown', bubbles: true }}));
                      await waitFor(() => document.getElementById('hist-meta-gen').textContent.includes('GEN #41'));
                      // Shift+Click card index 5 (GEN #40) -> should select index 4 & 5 (2 cards, NOT 0..5!)
                      cards()[5].dispatchEvent(new MouseEvent('click', {{ bubbles: true, shiftKey: true }}));
                      const shiftCountAfterArrow = document.querySelectorAll('#lib-gallery-grid .lib-card.is-selected').length;
                      document.getElementById('btn-lib-sel-done').click();

                      // 2. Viewer preserves Mask stage across ArrowRight to masked record, falls back to Result on unmasked
                      cards()[0].click();
                      await waitFor(() => document.getElementById('hist-meta-gen').textContent.includes('GEN #45'));
                      document.querySelector('[data-action="lib-open-viewer"]').click();
                      await waitFor(() => !document.getElementById('cmp-modal').classList.contains('hidden'));
                      document.getElementById('viewer-stage-mask').click();
                      const stageOn45 = document.getElementById('viewer-stage-mask').classList.contains('fs-viewer-stage-active');
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'ArrowRight', bubbles: true }}));
                      await waitFor(() => document.getElementById('viewer-gen-label').textContent.includes('GEN #44'));
                      const stageOn44 = document.getElementById('viewer-stage-mask').classList.contains('fs-viewer-stage-active');
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'ArrowRight', bubbles: true }}));
                      await waitFor(() => document.getElementById('viewer-gen-label').textContent.includes('GEN #43'));
                      const stageFallbackOn43 = document.getElementById('viewer-stage-out').classList.contains('fs-viewer-stage-active');

                      // 3. Space closes at 100% zoom, and holds pan cursor ONLY when zoomed > 100%
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ code: 'Space', key: ' ', bubbles: true }}));
                      await waitFor(() => document.getElementById('cmp-modal').classList.contains('hidden'));
                      const closedBySpaceAt100 = document.getElementById('cmp-modal').classList.contains('hidden');

                      document.querySelector('[data-action="lib-open-viewer"]').click();
                      await waitFor(() => !document.getElementById('cmp-modal').classList.contains('hidden'));
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: '+', code: 'Equal', bubbles: true }}));
                      await waitFor(() => document.getElementById('viewer-zoom-label').textContent !== '100%');
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ code: 'Space', key: ' ', bubbles: true }}));
                      const stayedOpenWhenZoomed = !document.getElementById('cmp-modal').classList.contains('hidden');
                      const cursorWhenZoomed = document.getElementById('cmp-stage-slider').style.cursor;
                      document.dispatchEvent(new KeyboardEvent('keyup', {{ code: 'Space', key: ' ', bubbles: true }}));
                      document.querySelector('[data-action="viewer-close"]').click();

                      // 4. Deleting item below #40 (seq 3, index 42) keeps Viewer/Library on neighbor (seq 2), NOT seq 45
                      const grid = document.getElementById('lib-gallery-grid');
                      grid.scrollTop = grid.scrollHeight;
                      await waitFor(() => document.querySelectorAll('#lib-gallery-grid .lib-card').length === 45);
                      const cardSeq3 = document.querySelector('.lib-card[data-id="{created_ids[2]}"]');
                      cardSeq3.click();
                      await waitFor(() => document.getElementById('hist-meta-gen').textContent.includes('GEN #3'));
                      document.querySelector('[data-action="lib-open-viewer"]').click();
                      await waitFor(() => !document.getElementById('cmp-modal').classList.contains('hidden'));
                      document.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Delete', bubbles: true }}));
                      await waitFor(() => document.getElementById('delete-confirm-modal').classList.contains('is-open'));
                      document.getElementById('del-modal-confirm-btn').click();
                      await waitFor(() => document.querySelectorAll('#lib-gallery-grid .lib-card').length === 44);
                      await waitFor(() => !document.getElementById('viewer-gen-label').textContent.includes('GEN #3'));
                      const viewerLabelAfterDelete = document.getElementById('viewer-gen-label').textContent.trim();
                      const gridCountAfterDelete = document.querySelectorAll('#lib-gallery-grid .lib-card').length;
                      document.querySelector('[data-action="viewer-close"]').click();

                      return {{
                        shiftCountAfterArrow,
                        stageOn45,
                        stageOn44,
                        stageFallbackOn43,
                        closedBySpaceAt100,
                        stayedOpenWhenZoomed,
                        cursorWhenZoomed,
                        viewerLabelAfterDelete,
                        gridCountAfterDelete,
                      }};
                    }})()
                    """
                )
            finally:
                try:
                    cdp.call("Emulation.clearDeviceMetricsOverride")
                except Exception:
                    pass

        self.assertEqual(res["shiftCountAfterArrow"], 2)
        self.assertTrue(res["stageOn45"])
        self.assertTrue(res["stageOn44"])
        self.assertTrue(res["stageFallbackOn43"])
        self.assertTrue(res["closedBySpaceAt100"])
        self.assertTrue(res["stayedOpenWhenZoomed"])
        self.assertEqual(res["cursorWhenZoomed"], "grab")
        self.assertEqual(res["gridCountAfterDelete"], 44)
        self.assertEqual(res["viewerLabelAfterDelete"], "GEN #2")

    def test_ui_layout_and_resilience_matrix(self) -> None:
        long_err_token = "ERR_UNBROKEN_" + ("X" * 180) + "_END"
        self._q._last_error = {
            "job_id": "job_long_err",
            "error": long_err_token,
            "finished_at": time.time(),
        }
        cdp = self._connect_cdp()
        try:
            cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{self._app_port}/"})
            cdp.eval_js(
                """
                (async () => {
                  if (document.readyState !== 'complete') {
                    await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
                  }
                  const dl = Date.now() + 5000;
                  while (!document.getElementById('tab-btn-qwen')?.classList.contains('active') && Date.now() < dl) {
                    await new Promise(r => setTimeout(r, 40));
                  }
                  const setupDl = Date.now() + 1500;
                  while (!document.getElementById('setup-dialog')?.open && Date.now() < setupDl) {
                    await new Promise(r => setTimeout(r, 50));
                  }
                  const dlg = document.getElementById('setup-dialog');
                  if (dlg && dlg.open) dlg.close();
                })()
                """
            )
            viewports = [
                (
                    1920,
                    1080,
                    [
                        ("obsidian", "standard", True),
                        ("graphite", "standard", False),
                        ("daylight", "standard", True),
                        ("paper", "standard", False),
                        ("obsidian", "compact", False),
                        ("daylight", "compact", False),
                    ],
                ),
                (
                    1366,
                    768,
                    [
                        ("obsidian", "standard", False),
                        ("obsidian", "compact", False),
                        ("paper", "standard", False),
                    ],
                ),
            ]
            failures: list[str] = []
            for vw, vh, combos in viewports:
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": vw, "height": vh, "deviceScaleFactor": 1, "mobile": False},
                )
                res = cdp.eval_js(
                    f"""
                    (async () => {{
                      const combos = {json.dumps(combos)};
                      const tabs = ['qwen', 'library', 'studio', 'settings'];
                      const sections = ['services', 'performance', 'models', 'storage', 'appearance', 'paths'];
                      const waitFrames = () => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                      const issues = [];

                      const checkLayout = (label) => {{
                        const sw = document.documentElement.scrollWidth;
                        const iw = window.innerWidth;
                        if (sw > iw + 1) {{
                          issues.push(`${{label}}: horizontal overflow ${{sw}} > ${{iw}}`);
                        }}
                        const hdr = document.querySelector('.fs-header-stack, header, .fs-header');
                        if (hdr) {{
                          const hr = hdr.getBoundingClientRect();
                          if (hr.height <= 0 || hr.right > iw + 1) {{
                            issues.push(`${{label}}: header invalid rect h=${{hr.height}} right=${{hr.right}} iw=${{iw}}`);
                          }}
                        }}
                      }};

                      const closeSetupIfOpen = () => {{
                        const dlg = document.getElementById('setup-dialog');
                        if (dlg && dlg.open) dlg.close();
                      }};

                      for (const [surface, header, deep] of combos) {{
                        closeSetupIfOpen();
                        document.documentElement.dataset.surface = surface;
                        document.documentElement.dataset.theme = (surface === 'daylight' || surface === 'paper') ? 'light' : 'dark';
                        document.documentElement.dataset.header = header;
                        await waitFrames();

                        for (const tab of tabs) {{
                          closeSetupIfOpen();
                          const btn = document.getElementById(`tab-btn-${{tab}}`);
                          if (!btn) {{ issues.push(`missing tab btn ${{tab}}`); continue; }}
                          btn.click();
                          const page = document.getElementById(`page-${{tab}}`);
                          if (!page) {{ issues.push(`missing page ${{tab}}`); continue; }}
                          const tabDl = Date.now() + 1000;
                          while (!page.classList.contains('tab-active') && Date.now() < tabDl) {{
                            await new Promise(r => setTimeout(r, 20));
                          }}
                          await waitFrames();
                          const pr = page.getBoundingClientRect();
                          if (pr.width <= 0 || pr.height <= 0) {{
                            issues.push(`${{surface}}/${{header}}/${{tab}}: page not visible (${{pr.width}}x${{pr.height}})`);
                          }}
                          checkLayout(`${{surface}}/${{header}}/${{tab}}`);

                          if (deep && tab === 'settings') {{
                            for (const sec of sections) {{
                              const sbtn = document.querySelector(`.settings-nav-btn[data-section="${{sec}}"]`);
                              if (sbtn) {{
                                sbtn.click();
                                await waitFrames();
                                checkLayout(`${{surface}}/${{header}}/settings/${{sec}}`);
                              }}
                            }}
                          }}
                        }}

                        if (deep) {{
                          const guideBtn = document.querySelector('[data-action="guide-open"]');
                          const guideModal = document.getElementById('guide-modal');
                          if (guideBtn && guideModal) {{
                            guideBtn.click();
                            await waitFrames();
                            checkLayout(`${{surface}}/${{header}}/guide-modal`);
                            const closeBtn = guideModal.querySelector('[data-action="guide-close"]');
                            if (closeBtn) closeBtn.click();
                            await waitFrames();
                          }}
                        }}
                      }}

                      // Queue drawer stress check with long unbroken error token
                      const qToggle = document.querySelector('[data-action="queue-toggle"]');
                      if (qToggle) {{
                        qToggle.click();
                        const errDl = Date.now() + 3000;
                        while (
                          !document.getElementById('qv3-last-error-banner')?.textContent?.includes('ERR_UNBROKEN_') &&
                          Date.now() < errDl
                        ) {{
                          await new Promise(r => setTimeout(r, 40));
                        }}
                        await waitFrames();
                        checkLayout('queue-drawer-open');
                        const errBanner = document.getElementById('qv3-last-error-banner');
                        if (!errBanner || !errBanner.textContent.includes('ERR_UNBROKEN_')) {{
                          issues.push('queue-drawer-open: #qv3-last-error-banner missing expected long error token');
                        }} else {{
                          const br = errBanner.getBoundingClientRect();
                          if (br.right > window.innerWidth + 1) {{
                            issues.push(`queue-drawer-open: #qv3-last-error-banner overflows viewport (right=${{br.right}} > iw=${{window.innerWidth}})`);
                          }}
                        }}
                        qToggle.click();
                        await waitFrames();
                      }}

                      return issues;
                    }})()
                    """
                )
                for item in res or []:
                    failures.append(f"{vw}x{vh} {item}")

            cdp.drain_events(0.25)
            self.assertEqual(failures, [], f"UI layout matrix issues:\n" + "\n".join(failures))
            self.assertEqual(cdp.exceptions, [], f"JS exceptions: {cdp.exceptions}")
            self.assertEqual(cdp.console_errors, [], f"Console errors: {cdp.console_errors}")
            self.assertEqual(cdp.http_errors, [], f"HTTP >=400 responses: {cdp.http_errors}")
            self.assertEqual(cdp.failed_loads, [], f"Failed resource loads: {cdp.failed_loads}")
        finally:
            try:
                cdp.call("Emulation.clearDeviceMetricsOverride")
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
