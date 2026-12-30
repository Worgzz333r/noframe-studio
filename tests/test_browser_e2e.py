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
              await canvas.refreshSamAvailability();
              document.querySelector('#mc-sam-wrap [data-action="mc-wand-mode"][data-mode="color"]').click();
              const switchedToColorTopVisible = !el('mc-wand-mode-group-top')?.classList.contains('hidden');
              document.querySelector('#mc-wand-mode-group-top [data-action="mc-wand-mode"][data-mode="sam"]').click();
              const switchedBackToSamHidden = el('mc-wand-mode-group-top')?.classList.contains('hidden');
              el('prompt-input').value = 'initial snapshot prompt';
              el('final-prompt').value = '';
              stage.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, button: 0, clientX: cx, clientY: cy, pointerId: 2 }));
              stage.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, button: 0, clientX: cx, clientY: cy, pointerId: 2 }));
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
                  const batchInAdv = Boolean(document.getElementById('edit-batch-seg')?.closest('#wrap-adv'));
                  const initCollapsed = mcCard.classList.contains('is-collapsed');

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
                    upscaleHidden: document.getElementById('upscale-toggle-wrap').classList.contains('hidden'),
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

                  return { modelBarVisibleOnEdit, modelBarHiddenOnSettings, loraHiddenInit, loraStrengthVisible, promptTopWithImage, refsInsideMcCard, refsVisibleQwen, enhInPrompt, batchInAdv, initCollapsed, expandedAfterLoad, loraBefore, lockedState, restoredState };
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
        self.assertTrue(res["expandedAfterLoad"])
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
        self.assertTrue(res["lockedState"]["upscaleHidden"])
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
                  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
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
                    // Visibility sweep across all 4 tabs (exclude hidden/modal/overlay/tiny)
                    document.querySelector('[data-action="theme-accent"][data-accent="olive"]').click();
                    const lowContrast = [];
                    for (const tab of ['qwen', 'library', 'studio', 'settings']) {
                      document.getElementById('tab-btn-' + tab).click();
                      await new Promise(r => setTimeout(r, 80));
                      const root = document.getElementById('page-' + tab);
                      if (!root) continue;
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
                        let bg = null, p = el;
                        while (p && p !== document.documentElement) {
                          const c = parseRgb(getComputedStyle(p).backgroundColor);
                          if (c && c.a >= 0.85) { bg = c; break; }
                          p = p.parentElement;
                        }
                        if (!bg) bg = bodyBg;
                        const cr = contrast(fg, bg);
                        if (cr < 2.2) {
                          lowContrast.push({ tab, tag: el.tagName, cls: String(el.className).slice(0, 60), text: text.slice(0, 30), cr: Number(cr.toFixed(2)) });
                        }
                      }
                    }
                    results[surf] = {
                      surface: document.documentElement.dataset.surface,
                      theme: document.documentElement.dataset.theme,
                      bgLum: Number(relLum(bodyBg).toFixed(3)),
                      fgLum: Number(relLum(bodyFg).toFixed(3)),
                      accChecks,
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
                self.assertEqual(info["lowContrastCount"], 0, f"{surf} had low-contrast text: {info['lowContrastSample']}")

            # Reload preserves Paper light theme
            cdp.call("Page.reload")
            reloaded = cdp.eval_js(
                """
                (async () => {
                  if (document.readyState !== 'complete') {
                    await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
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


if __name__ == "__main__":
    unittest.main()
