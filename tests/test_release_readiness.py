# -*- coding: utf-8 -*-
"""Pre-release static, hygiene, route-integrity, i18n, CSS-token, and Cyrillic/space-path readiness tests."""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fs import APP_VERSION
from fs.api import app as app_mod, routes_system
from fs.core import config, env_installer, models_manager

ROOT_DIR = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".venv", ".git", "node_modules", "history", "logs", "dist", "__pycache__", "models"}


class TestReleaseReadiness(unittest.TestCase):
    def test_zero_bom_and_valid_utf8_across_repo(self) -> None:
        exts = {
            ".py", ".js", ".css", ".html", ".json", ".md",
            ".iss", ".ps1", ".bat", ".vbs", ".yml", ".txt",
        }
        bom_files: list[str] = []
        decode_errors: list[str] = []
        for dirpath, dirnames, filenames in os.walk(ROOT_DIR):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            dp = Path(dirpath)
            for fn in filenames:
                p = dp / fn
                if p.suffix.lower() not in exts:
                    continue
                rel = str(p.relative_to(ROOT_DIR))
                raw = p.read_bytes()
                if raw.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
                    bom_files.append(rel)
                try:
                    raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    decode_errors.append(f"{rel}: {exc}")
        self.assertEqual(bom_files, [], f"BOM found in: {bom_files}")
        self.assertEqual(decode_errors, [], f"UTF-8 decode errors: {decode_errors}")

    def test_launchers_are_pure_ascii(self) -> None:
        for rel in ("setup.bat", "update.bat", "start_studio.bat", "start_dev.bat", "noframe_studio.vbs"):
            raw = (ROOT_DIR / rel).read_bytes()
            bad = [(idx, b) for idx, b in enumerate(raw) if b > 127]
            self.assertEqual(bad, [], f"Non-ASCII byte(s) in {rel}: {bad[:5]}")

        setup_txt = (ROOT_DIR / "setup.bat").read_text(encoding="utf-8")
        self.assertIn(":need_setup", setup_txt)
        self.assertIn('if /i not "%CUR_REQ_HASH%"=="%OLD_REQ_HASH%" goto need_setup', setup_txt)

    def test_python_ast_no_duplicates_no_deprecated_pillow_and_clean_imports(self) -> None:
        req_text = (ROOT_DIR / "requirements.txt").read_text(encoding="utf-8")
        self.assertGreater(len(req_text.strip()), 0)

        allowed_3p = {
            "fastapi", "starlette", "uvicorn", "pydantic", "multipart", "python_multipart",
            "PIL", "numpy", "psutil", "pystray", "websocket", "httpx", "cv2", "onnxruntime",
        }
        stdlib = sys.stdlib_module_names | {"fs", "app_comfy", "fs_tray", "tests"}

        dups: list[str] = []
        deprecated_pil: list[str] = []
        unlisted_imports: list[str] = []
        deprecated_rx = re.compile(r"\bImage\.(LANCZOS|BILINEAR|BICUBIC|NEAREST|ANTIALIAS)\b")

        for dirpath, dirnames, filenames in os.walk(ROOT_DIR):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            dp = Path(dirpath)
            for fn in filenames:
                if not fn.endswith(".py"):
                    continue
                p = dp / fn
                rel = str(p.relative_to(ROOT_DIR))
                src = p.read_text(encoding="utf-8")
                tree = ast.parse(src, filename=rel)

                def _check_scope(body: list[ast.stmt], prefix: str = "") -> None:
                    seen: dict[str, int] = {}
                    for node in body:
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            is_setter = any(
                                isinstance(d, ast.Attribute) and d.attr in ("setter", "deleter")
                                for d in node.decorator_list
                            )
                            if not is_setter:
                                if node.name in seen:
                                    dups.append(f"{rel}:{node.lineno} {prefix}{node.name} (prev {seen[node.name]})")
                                seen[node.name] = node.lineno
                            if isinstance(node, ast.ClassDef):
                                _check_scope(node.body, prefix=f"{prefix}{node.name}.")

                _check_scope(tree.body)

                mods: set[str] = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for a in node.names:
                            mods.add(a.name.split(".")[0])
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        mods.add(node.module.split(".")[0])
                extra = sorted(mods - stdlib - allowed_3p)
                if extra:
                    unlisted_imports.append(f"{rel}: {extra}")

                for m in deprecated_rx.finditer(src):
                    line_no = src[: m.start()].count("\n") + 1
                    deprecated_pil.append(f"{rel}:{line_no} {m.group(0)}")

        self.assertEqual(dups, [], f"Duplicate Python definitions: {dups}")
        self.assertEqual(deprecated_pil, [], f"Deprecated Pillow constants: {deprecated_pil}")
        self.assertEqual(unlisted_imports, [], f"Unlisted third-party imports: {unlisted_imports}")

    def test_fastapi_has_no_duplicate_routes(self) -> None:
        def _flatten_routes(routes, prefix: str = ""):
            out = []
            for r in routes:
                orig = getattr(r, "original_router", None)
                if orig is not None and hasattr(orig, "routes"):
                    ctx = getattr(r, "include_context", None)
                    sub_prefix = prefix + (getattr(ctx, "prefix", "") or "")
                    out.extend(_flatten_routes(orig.routes, sub_prefix))
                elif getattr(r, "path", None):
                    out.append(
                        (
                            prefix + r.path,
                            getattr(r, "methods", None) or set(),
                            getattr(r, "endpoint", None),
                        )
                    )
            return out

        seen: dict[tuple[str, str], str] = {}
        dups: list[str] = []
        for path, methods, endpoint in _flatten_routes(app_mod.app.routes):
            ep_name = getattr(endpoint, "__name__", repr(endpoint))
            for method in methods:
                if method in ("HEAD", "OPTIONS"):
                    continue
                key = (method, path)
                if key in seen:
                    dups.append(f"{method} {path}: {ep_name} vs {seen[key]}")
                seen[key] = ep_name
        self.assertEqual(dups, [], f"Duplicate FastAPI routes: {dups}")
        self.assertGreaterEqual(len(seen), 50, "Expected flattened sub-router API routes")

    def test_frontend_offline_tokens_ids_i18n_and_action_routing(self) -> None:
        fe_dir = ROOT_DIR / "frontend"
        index_html = (fe_dir / "index.html").read_text(encoding="utf-8")
        startup_html = (ROOT_DIR / "startup.html").read_text(encoding="utf-8")

        # 1. Zero external http/https assets in HTML/CSS (allow local 127.0.0.1/localhost <a> links only)
        ext_links: list[str] = []
        for label, html_txt in (("index.html", index_html), ("startup.html", startup_html)):
            for m in re.finditer(r'(?:src|href)=["\'](https?://[^"\']+)["\']', html_txt, re.I):
                url = m.group(1)
                if not re.match(r"^https?://(?:127\.0\.0\.1|localhost)(?::\d+)?(?:/|$)", url, re.I):
                    ext_links.append(f"{label}: {url}")
        for css_p in (fe_dir / "css").glob("*.css"):
            css_txt = css_p.read_text(encoding="utf-8")
            for m in re.finditer(r'url\(\s*["\']?(https?://[^"\')]+)["\']?\s*\)', css_txt, re.I):
                ext_links.append(f"{css_p.name}: {m.group(1)}")
        self.assertEqual(ext_links, [], f"External asset URLs found: {ext_links}")

        # 2. Zero duplicate DOM ids in index.html
        ids = re.findall(r'\bid="([^"]+)"', index_html)
        dup_ids = sorted({x for x in ids if ids.count(x) > 1})
        self.assertEqual(dup_ids, [], f"Duplicate DOM IDs in index.html: {dup_ids}")

        # 3. Every var(--fs-*) without fallback is defined
        all_fe_files = list((fe_dir / "css").glob("*.css")) + [fe_dir / "index.html"] + list((fe_dir / "js").glob("*.js"))
        defined_vars: set[str] = set()
        for p in all_fe_files:
            txt = p.read_text(encoding="utf-8")
            defined_vars.update(re.findall(r"(--fs-[a-zA-Z0-9_-]+)\s*:", txt))
            defined_vars.update(re.findall(r"""setProperty\(\s*['"](--fs-[a-zA-Z0-9_-]+)['"]""", txt))

        undefined_vars: dict[str, list[str]] = {}
        for p in all_fe_files:
            txt = p.read_text(encoding="utf-8")
            for m in re.finditer(r"var\(\s*(--fs-[a-zA-Z0-9_-]+)\s*(,|\))", txt):
                if m.group(2) == ")" and m.group(1) not in defined_vars:
                    undefined_vars.setdefault(m.group(1), []).append(p.name)
        self.assertEqual(undefined_vars, {}, f"Undefined CSS vars: {undefined_vars}")

        # 4. 1:1 data-action routing parity across HTML, module files, and main.js
        main_js = (fe_dir / "js" / "main.js").read_text(encoding="utf-8")
        handled_in_main = set(re.findall(r"case\s+'([^']+)'\s*:", main_js))

        emitted_actions: set[str] = set(re.findall(r'data-action="([^"]+)"', index_html))
        for js_p in (fe_dir / "js").glob("*.js"):
            js_txt = js_p.read_text(encoding="utf-8")
            emitted_actions.update(re.findall(r'data-action="([a-z0-9_-]+)"', js_txt))
        unhandled = sorted(emitted_actions - handled_in_main)
        self.assertEqual(unhandled, [], f"Emitted data-actions missing in main.js: {unhandled}")

        unrouted_cases: dict[str, list[str]] = {}
        for mod_name in ("settings.js", "edit.js", "studio.js", "library.js", "viewer.js", "canvas.js", "queue.js", "theme.js"):
            mod_txt = (fe_dir / "js" / mod_name).read_text(encoding="utf-8")
            mod_cases = set(re.findall(r"case\s+'([^']+)'\s*:", mod_txt))
            missing = sorted(mod_cases - handled_in_main)
            if missing:
                unrouted_cases[mod_name] = missing
        self.assertEqual(unrouted_cases, {}, f"Dead module action cases not routed in main.js: {unrouted_cases}")

        # 4b. Static data-tab / data-section / data-subtab / data-guide-tab values match valid targets
        bad_targets: list[str] = []
        valid_targets = {
            "data-tab": {"qwen", "library", "studio", "settings"},
            "data-section": {"services", "performance", "models", "storage", "appearance", "paths"},
            "data-subtab": {"pills", "sliders", "export"},
            "data-guide-tab": {"workflow", "recipes", "shortcuts"},
        }
        for fe_p in [fe_dir / "index.html", *(fe_dir / "js").glob("*.js")]:
            fe_txt = fe_p.read_text(encoding="utf-8")
            for attr, allowed_vals in valid_targets.items():
                for m in re.finditer(rf'{attr}="([^"]+)"', fe_txt):
                    val = m.group(1)
                    if "${" in val:
                        continue
                    if val not in allowed_vals:
                        bad_targets.append(f'{fe_p.name}: {attr}="{val}"')
        self.assertEqual(bad_targets, [], f"Invalid static UI target attributes: {bad_targets}")

        # 4c. Every Tailwind-style utility class used in HTML/JS exists in bundled CSS
        css_all = "\n".join(p.read_text(encoding="utf-8") for p in (fe_dir / "css").glob("*.css"))
        css_norm = re.sub(r"\\([0-9a-fA-F]{1,6})\s?", lambda m: "\\" + chr(int(m.group(1), 16)), css_all)
        util_prefixes = (
            "sm:", "md:", "lg:", "xl:", "hover:", "focus:", "focus-within:", "disabled:",
            "placeholder:", "!", "bg-", "text-", "border-", "flex", "grid", "gap-",
            "p-", "px-", "py-", "pt-", "pb-", "pl-", "pr-", "m-", "mt-", "mb-", "mx-", "my-",
            "w-", "h-", "min-", "max-", "rounded", "items-", "justify-", "z-", "shadow",
            "opacity-", "cursor-", "pointer-events-", "select-", "truncate", "shrink-",
            "animate-", "space-", "inset-", "top-", "left-", "right-", "bottom-",
            "object-", "overflow-", "aspect-", "font-", "tracking-", "leading-",
        )
        missing_utils: dict[str, set[str]] = {}
        for fe_p in [fe_dir / "index.html", *(fe_dir / "js").glob("*.js")]:
            fe_txt = fe_p.read_text(encoding="utf-8")
            for m in re.finditer(r'class(?:Name)?\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|`([^`]*)`)', fe_txt):
                raw_cls = next(g for g in m.groups() if g is not None)
                raw_cls = re.sub(r"\$\{[^}]*\}", " ", raw_cls)
                for tok in raw_cls.split():
                    if not tok or (any(ch in tok for ch in "{}$<>=;&?()") and "[" not in tok):
                        continue
                    if tok.startswith(("is-", "has-")) and tok.endswith("-"):
                        continue
                    if tok.startswith(util_prefixes):
                        esc_cls = re.sub(r"([^A-Za-z0-9_-])", lambda x: "\\" + x.group(1), tok)
                        if not re.search(r"\." + re.escape(esc_cls) + r"(?![A-Za-z0-9_-])", css_norm):
                            missing_utils.setdefault(tok, set()).add(fe_p.name)
        self.assertEqual(
            {k: sorted(v) for k, v in missing_utils.items()},
            {},
            f"Tailwind utility classes missing from offline CSS bundle: {missing_utils}",
        )

        # 5. Locale key coverage via Node (skip gracefully only if node binary unavailable)
        node_exe = shutil.which("node")
        if node_exe:
            script = r"""
import fs from 'fs';
import path from 'path';
import en from './frontend/js/locales/en.js';

const enKeys = new Set(Object.keys(en));
const html = fs.readFileSync('frontend/index.html', 'utf8');
const used = new Set();
for (const m of html.matchAll(/data-i18n(?:-[a-z-]+)?="([^"]+)"/g)) used.add(m[1]);
for (const f of fs.readdirSync('frontend/js').filter(x => x.endsWith('.js'))) {
  const code = fs.readFileSync(path.join('frontend/js', f), 'utf8');
  for (const m of code.matchAll(/\bt\(\s*['"]([^'"]+)['"]/g)) used.add(m[1]);
}
const missingUsedEn = [...used].filter(k => !enKeys.has(k));
console.log(JSON.stringify({ enCount: enKeys.size, missingUsedEn }));
"""
            res = subprocess.run(
                [node_exe, "--input-type=module", "-e", script],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            report = json.loads(res.stdout.strip())
            self.assertGreater(report["enCount"], 0)
            self.assertEqual(report["missingUsedEn"], [])

    def test_version_parity_and_no_accidental_secrets_or_dev_paths(self) -> None:
        iss_txt = (ROOT_DIR / "installer" / "NoFrameStudio.iss").read_text(encoding="utf-8")
        readme_txt = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
        changelog_txt = (ROOT_DIR / "CHANGELOG.md").read_text(encoding="utf-8")

        self.assertIn(f'#define MyAppVersion "{APP_VERSION}"', iss_txt)
        self.assertIn("RedirectionGuard=no", iss_txt)
        self.assertIn(APP_VERSION, env_installer._USER_AGENT)
        self.assertIn(f"(`v{APP_VERSION}`)", readme_txt)
        self.assertIn(f"## [{APP_VERSION}]", changelog_txt)

        secret_rx = re.compile(
            r"(hf_[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|[A-Za-z]:[\\/]Users[\\/](?!<USER>|Demo\b|SecretUserName\b)[A-Za-z0-9._-]+[\\/]|d:[\\/]AI[\\/]imagegen)",
            re.IGNORECASE,
        )
        hits: list[str] = []
        for dirpath, dirnames, filenames in os.walk(ROOT_DIR):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            dp = Path(dirpath)
            for fn in filenames:
                p = dp / fn
                if p.suffix.lower() not in {".py", ".js", ".css", ".html", ".json", ".md", ".iss", ".ps1", ".bat", ".vbs", ".yml"}:
                    continue
                if p.name in ("app_config.json", "ui_settings_v2.json", "fs_jobs.json", "AGENTS.md", "test_release_readiness.py"):
                    continue
                txt = p.read_text(encoding="utf-8", errors="replace")
                for i, line in enumerate(txt.splitlines(), 1):
                    if secret_rx.search(line):
                        hits.append(f"{p.relative_to(ROOT_DIR)}:{i}")
        self.assertEqual(hits, [], f"Accidental secrets or developer paths found: {hits}")

    def test_cyrillic_and_space_paths_diagnostics_and_pack_activation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fs_cyr_test_") as tmp_root:
            base = Path(tmp_root) / "Іван Петренко Studio"
            comfy_dir = base / "Comfy UI"
            llm_dir = base / "LLM Sidecar"
            hist_dir = base / "Історія Рендерів"
            py_exe = comfy_dir / ".venv" / "Scripts" / "python.exe"
            cfg_file = base / "app_config.json"

            (comfy_dir / "models" / "diffusion_models").mkdir(parents=True)
            (comfy_dir / "models" / "text_encoders").mkdir(parents=True)
            (comfy_dir / "models" / "vae").mkdir(parents=True)
            (comfy_dir / "comfy_extras").mkdir(parents=True)
            (comfy_dir / "main.py").write_text("# ok\n", encoding="utf-8")
            (comfy_dir / "comfy_extras" / "nodes_qwen.py").write_text("class TextEncodeQwenImage21: pass\n", encoding="utf-8")
            py_exe.parent.mkdir(parents=True, exist_ok=True)
            py_exe.write_text("", encoding="utf-8")
            llm_dir.mkdir(parents=True)
            hist_dir.mkdir(parents=True)

            # Put models on disk with 16gb+ CLIP (inactive initially because config has w4a8)
            (comfy_dir / "models" / "diffusion_models" / "qwen-image-2.1-UC-int8_convrot.safetensors").write_bytes(b"unet")
            (comfy_dir / "models" / "text_encoders" / "qwen3vl_8b_int8_convrot.safetensors").write_bytes(b"clip")
            (comfy_dir / "models" / "vae" / "qwen_image_2.1_vae_bf16.safetensors").write_bytes(b"vae")

            with (
                mock.patch.object(config, "APP_CONFIG_PATH", cfg_file),
                mock.patch.object(config, "ROOT_DIR", base),
                mock.patch("fs.core.comfy.check_comfy_online", return_value=False),
                mock.patch("fs.core.comfy.check_llm_online", return_value=False),
                mock.patch.object(routes_system, "_python_has_torch", return_value=True),
            ):
                config.reload_config()
                config.save_app_config(
                    {
                        "comfy_dir": str(comfy_dir),
                        "llm_dir": str(llm_dir),
                        "output_dir": str(hist_dir),
                        "vram_profile": "16gb+",
                        "comfy_clip": "qwen3vl_8b_w4a8.safetensors",
                    }
                )

                inv_before = models_manager.build_inventory()
                self.assertFalse(inv_before["slots"]["clip"]["active_exists"])

                mgr = models_manager.ModelDownloadManager()
                res = mgr.enqueue_pack("required")
                self.assertEqual(res["downloads"], [])
                reasons = {s["slot"]: s["reason"] for s in res["skipped"]}
                self.assertEqual(reasons["clip"], "activated_existing")

                preflight = routes_system.collect_preflight()
                self.assertTrue(preflight["summary"]["ready"])

            # Verify diagnostics masks Windows usernames containing spaces & Cyrillic
            raw_diag = (
                "Path1: C:\\Users\\Іван Петренко\\AppData\\Local\\NoFrameStudio\n"
                "Path2: C:\\\\Users\\\\Іван Петренко\\\\ComfyUI\n"
                "Path3: D:/Users/Maria Ivanova/docs/file.txt\n"
                "=== ui_log.txt (last 1 lines) ===\n"
                '{"prompt": "secret user prompt"}\n'
            )
            masked = routes_system.sanitize_diagnostics_text(raw_diag)
            self.assertNotIn("Іван", masked)
            self.assertNotIn("Петренко", masked)
            self.assertNotIn("Maria", masked)
            self.assertNotIn("Ivanova", masked)
            self.assertNotIn("secret user prompt", masked)
            self.assertIn("C:\\Users\\<USER>\\AppData", masked)
            self.assertIn("C:\\\\Users\\\\<USER>\\\\ComfyUI", masked)
            self.assertIn("D:/Users/<USER>/docs/file.txt", masked)

    def test_frontend_api_routes_and_local_assets_integrity(self) -> None:
        def _flatten_paths(routes, prefix: str = "") -> list[str]:
            out: list[str] = []
            for r in routes:
                orig = getattr(r, "original_router", None)
                if orig is not None and hasattr(orig, "routes"):
                    ctx = getattr(r, "include_context", None)
                    sub_prefix = prefix + (getattr(ctx, "prefix", "") or "")
                    out.extend(_flatten_paths(orig.routes, sub_prefix))
                elif getattr(r, "path", None):
                    out.append(prefix + r.path)
            return out

        def _compile_route(route_path: str) -> re.Pattern[str]:
            parts = re.split(r"(\{[^}]+\})", route_path)
            rx = "".join("[^/]+" if p.startswith("{") else re.escape(p) for p in parts)
            return re.compile(rf"^{rx}$")

        prod_regexes = [_compile_route(p) for p in _flatten_paths(app_mod.app.routes)]
        dev_paths: list[str] = []
        try:
            from fs.api import routes_dev

            dev_paths = _flatten_paths(routes_dev.router.routes)
        except ImportError:
            pass
        dev_regexes = [_compile_route(p) for p in dev_paths]

        call_rx = re.compile(
            r"""\b(?:apiFetch|fetch|EventSource)\s*\(\s*(?P<q>['"`])(?P<url>/(?:api|media)/[^'"`]*)(?P=q)(?P<tail>\s*\+)?"""
        )
        fe_dir = ROOT_DIR / "frontend"
        mismatches: list[str] = []
        for js_p in sorted((fe_dir / "js").glob("*.js")):
            txt = js_p.read_text(encoding="utf-8")
            allowed_rxs = (prod_regexes + dev_regexes) if js_p.name == "dev_panel.js" else prod_regexes
            for m in call_rx.finditer(txt):
                raw_url = m.group("url")
                if m.group("tail") and raw_url.endswith("/"):
                    raw_url += "X"
                clean = raw_url.split("?", 1)[0].split("#", 1)[0]
                clean = re.sub(r"\$\{[^}]+\}", "X", clean)
                if clean.endswith("/") and len(clean) > 1:
                    clean = clean.rstrip("/")
                candidates = [clean]
                if clean == "/api/env/install/X":
                    candidates = ["/api/env/install/comfy", "/api/env/install/llm"]
                if not all(any(rx.match(c) for rx in allowed_rxs) for c in candidates):
                    line_no = txt[: m.start()].count("\n") + 1
                    mismatches.append(f"{js_p.name}:{line_no} -> {clean} (raw: {m.group('url')})")
        self.assertEqual(mismatches, [], f"Frontend API calls missing matching FastAPI routes: {mismatches}")

        # Verify local static asset references exist on disk
        missing_assets: list[str] = []

        def _check_asset(source_label: str, base_dir: Path, raw_ref: str) -> None:
            ref = raw_ref.strip()
            if not ref or "${" in ref or ref.startswith(("data:", "#", "http://", "https://", "blob:")):
                return
            ref = ref.split("?", 1)[0].split("#", 1)[0]
            if ref == "/favicon.ico":
                target = fe_dir / "assets" / "favicon.png"
            elif ref.startswith(("/assets/", "/css/", "/js/")):
                target = fe_dir / ref.lstrip("/")
            elif ref.startswith(("assets/", "../assets/", "css/", "js/")):
                target = (base_dir / ref).resolve()
            else:
                return
            if not target.is_file():
                missing_assets.append(f"{source_label}: {raw_ref} -> {target}")

        index_html = (fe_dir / "index.html").read_text(encoding="utf-8")
        for m in re.finditer(r'(?:src|href)=["\']([^"\']+)["\']', index_html, re.I):
            _check_asset("index.html", fe_dir, m.group(1))
        startup_html_p = ROOT_DIR / "startup.html"
        if startup_html_p.is_file():
            startup_html = startup_html_p.read_text(encoding="utf-8")
            for m in re.finditer(r'(?:src|href)=["\']([^"\']+)["\']', startup_html, re.I):
                _check_asset("startup.html", fe_dir, m.group(1))
        for css_p in sorted((fe_dir / "css").glob("*.css")):
            css_txt = css_p.read_text(encoding="utf-8")
            for m in re.finditer(r'url\(\s*["\']?([^"\')]+)["\']?\s*\)', css_txt, re.I):
                _check_asset(css_p.name, css_p.parent, m.group(1))
        self.assertEqual(missing_assets, [], f"Missing local static assets: {missing_assets}")

    def test_dev_tools_disabled_by_default_and_excluded_from_installer(self) -> None:
        from fastapi.testclient import TestClient

        dev_routes = [
            getattr(r, "path", "")
            for r in app_mod.app.routes
            if str(getattr(r, "path", "")).startswith("/api/dev")
        ]
        self.assertEqual(dev_routes, [], f"Dev routes must not be mounted by default: {dev_routes}")

        port = os.environ.get("FS_PORT", "7870").strip() or "7870"
        client = TestClient(app_mod.app, base_url=f"http://127.0.0.1:{port}")
        r_health = client.get("/api/health")
        self.assertEqual(r_health.status_code, 200)
        self.assertFalse(bool(r_health.json().get("dev_tools")))

        r_dev = client.get("/api/dev/status")
        self.assertEqual(r_dev.status_code, 404)

        iss_txt = (ROOT_DIR / "installer" / "NoFrameStudio.iss").read_text(encoding="utf-8")
        self.assertIsNotNone(re.search(r"Excludes:[^\r\n]*routes_dev\.py", iss_txt))
        self.assertIsNotNone(re.search(r"Excludes:[^\r\n]*dev_panel\.js", iss_txt))


if __name__ == "__main__":
    unittest.main()
