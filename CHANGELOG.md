# Changelog

All notable changes to **NoFrame Studio** are documented in this file.

## [0.1.0-beta.1] - 2026-12-15

Initial Open Beta release for Windows 10/11 (64-bit).

### Added
- **FastAPI + 100% Offline Vanilla JS UI (`:7870`):** zero external CDNs, zero build step, SSE live state updates, Host/Origin CSRF protection.
- **Qwen Image 2.1 Generation & Seamless Masked Editing:** native `TextEncodeQwenImage21` + `QwenImage21Cache` workflow, OpenCV phase/ECC background alignment, LAB boundary tone matching, and multi-band Laplacian pyramid compositing.
- **Smart Magic Wand (SAM 2.1 CPU ONNX):** supports `SAM 2.1 Hiera Base+` and `SAM 2.1 Hiera Tiny` on CPU (0 MB GPU VRAM) with automatic fallback to a client-side Color Wand Web Worker, plus UI controls to select, download, disable (`Off`), or delete variants.
- **Two-Layer Persistent Queue:** `fs_jobs.json` + `history/queue_staging/` with ComfyUI WebSocket progress, HTTP fallback, pause/resume, reorder, stop-current/stop-all, and crash recovery.
- **Library & Lightbox Viewer:** lazy WebP thumbnails, filters (`All`, `Bookmarked`, `Model`, `LoRA`), text/seed search, split compare (`Pick 2` and `Ref vs Result`), `Load in Editor`, and `Regenerate (new seed)`.
- **Studio:** unlimited Prompt Pills and Modifier Sliders, Starter Demo Pack loader, AI autocomplete with field locks, and JSON Pack Export/Import.
- **Models Manager (`Settings → Models`):** resumable HuggingFace downloads (`.part`), `X-Linked-Etag` SHA256 verification, `HF_TOKEN` support, local model deletion, and live sync between active UNET and **Qwen Edit → Diffusion Model**.
- **First-Run Onboarding, Quick Setup & Diagnostics:** 3-step Quick Setup card (`Engines` -> `Required Models` -> `Launch`) with 1-click batch model packs (`/api/models/download-pack`), VRAM-aware CLIP selection, automatic activation of existing local models, Qwen 2.1 node readiness checks, startup setup banner, Environment Check preflight, VRAM Profiles (`4gb` / `8gb` / `12gb` / `16gb+` / `custom`), and sanitized `Copy Diagnostics` (masks local Windows usernames including space/Cyrillic profiles and prompt payloads in logs).
- **Adaptive Download Governor & Speed Limiter:** slow-start AIMD + token-bucket pacing, CPU/read-stall backoff, automatic transient retries, responsive streaming `read1` pause/cancel, and live `Speed` input (`Auto` or `1–500 MB/s`) in **Settings → Models**.
- **Port `7870` + Conflict Detection:** moved default UI port from `7860` to `7870` (configurable via `FS_PORT`) with tray conflict alert (`NoFrame Studio — Port Conflict`) and `/api/health` identity check.
- **Windows Installer & Selective Uninstaller (`NoFrameStudio-Setup-0.1.0-beta.1.exe`):** per-user Inno Setup 6 installer with bundled `uv` (isolated Python 3.12, no admin required), optional existing-engine selector, smart Update Mode (auto-skips engine selection when `app_config.json` exists and shows `vOld -> vNew` preservation summary), auto-detected initial VRAM profile, running-tray guard, and post-uninstall selective cleanup dialog (settings / local engines & models / `history/`).
- **In-App ComfyUI & `llama.cpp` Installer (`Settings → Engines & GPU`):** GPU/driver detection (`cu130`/`cu128`/`cu124`/`cpu`) and 1-click resumable installation.
- **Update & CI Tooling:** added `update.bat`, GitHub Actions Windows CI & Draft Release workflows (`pip-audit` CVE scanning, headless Chromium CDP E2E + release-readiness static suite), and bug report issue template.
- **4–6 GB Ultra-Low VRAM Profile (`4gb`):** `--reserve-vram 0.6` + low-VRAM flags, CPU-only LLM Sidecar (`-ngl 0 --no-mmproj-offload -c 4096`), auto-selected for GPUs under 7000 MB, Settings card; verified on a 4 GB VRAM laptop.
- **Native `curl.exe` Downloads on Windows:** model and engine downloads via built-in `curl.exe` (Schannel, `-C -` resume, live Speed changes, HTTPS-only redirects) with automatic fallback to Python urllib; Auto mode re-probes speed for every download (no fixed Wi-Fi start cap).
- **Engine & Model Readiness Guards:** `comfy_ready`/`comfy_missing` and `llm_ready`/`llm_missing` in system status; ComfyUI / LLM Sidecar start (`409`) and tray auto-start are blocked when the engine or required model files are missing; model downloads and packs return `409 missing_engine` until the engine is installed; engine installs and model transfers are coordinated; changing `comfy_dir`/`llm_dir` during an active install or download returns `409 install_or_download_active`.
- **Experimental Badges:** on Prompt Pills, Modifier Sliders and the Studio tab.

### Fixed & Hardened
- **`#base` / `#ref2` / `#ref3` Reference Chips & Inline Seed Bar:** clickable reference token chips under Prompt and inline Seed lock/unlock controls directly under Result Preview.
- **Backend & Data Safety Hardening:** strict config/URL validation, security headers, atomic JSON writes, normalized PNG uploads, queue/pipeline/SAM edge-case fixes, and expanded regression test suite.
- **Frontend Polish:** improved modal focus/close behavior, clean session reset, canvas paste/mask/zoom fixes, and Guide/Settings updates.
- **Tray Lifecycle & Windows Packaging Hardening:** log rotation, launcher dependency validation in `start_studio.bat` and `noframe_studio.vbs`, Inno Setup `SafeDelTree` reparse-point safety and `JsonEscape`, `setup.bat`/`update.bat` robustness, Pillow 13 compatibility on Python 3.11+, and CI ES-module syntax checks.
- **Pre-Release Audit Fixes:** removed duplicate `/api/models/download-pack` route registrations, fixed Quick Setup `has_qwen21` / error reporting and auto-activation of existing local models, added soft socket shutdown on `env_installer` cancel, and fixed full space/Cyrillic username masking in diagnostics.
- **Beta Usability & Safety Polish:** pinned verified ComfyUI `v0.47.0` tag for 1-click installs (`--preview-method auto`), added live `Latent2RGB` sampling previews (`GET /api/queue/preview` + `job_preview` SSE), added `×1 / ×2 / ×4` batch variations with shared auto-enhance, added 1-click `Load Starter Pack` CTA in empty **Qwen Edit** Pills/Sliders, hydrated leftover `.part` downloads across restarts, lowered `8gb` LLM context (`-c 4096`) + idle ComfyUI VRAM relief, and added GitHub Build Provenance attestation to release builds.
- **Release Polish (Dec 14–15):** faster VL prompt enhancement (768 px JPEG q88 input), Quick Setup no longer reappears on configured installs, frosted Live Preview, Result Preview persisted across restarts (IndexedDB), Inno Setup RedirectionGuard disabled for per-user `uv` Python junctions (WinError 448), `setup.bat` requirements hash check fix, cleanup of partial SAM 2.1 bundles on cancel, `auto_enhance` metadata preserved across batch variations, and shared ComfyUI model readiness check (`config.missing_comfy_models`) with fail-closed tray auto-start.
