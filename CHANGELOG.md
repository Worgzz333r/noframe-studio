# Changelog

All notable changes to **NoFrame Studio** are documented in this file.

## [0.1.0-beta.1] - 2026-12-06

Initial Open Beta release for Windows 10/11 (64-bit).

### Added
- **FastAPI + 100% Offline Vanilla JS UI (`:7870`):** zero external CDNs, zero build step, SSE live state updates, Host/Origin CSRF protection.
- **Qwen Image 2.1 Generation & Seamless Masked Editing:** native `TextEncodeQwenImage21` + `QwenImage21Cache` workflow, OpenCV phase/ECC background alignment, LAB boundary tone matching, and multi-band Laplacian pyramid compositing.
- **Smart Magic Wand (SAM 2.1 CPU ONNX):** supports `SAM 2.1 Hiera Base+` and `SAM 2.1 Hiera Tiny` on CPU (0 MB GPU VRAM) with automatic fallback to a client-side Color Wand Web Worker, plus UI controls to select, download, disable (`Off`), or delete variants.
- **Two-Layer Persistent Queue:** `fs_jobs.json` + `history/queue_staging/` with ComfyUI WebSocket progress, HTTP fallback, pause/resume, reorder, stop-current/stop-all, and crash recovery.
- **Library & Lightbox Viewer:** lazy WebP thumbnails, filters (`All`, `Bookmarked`, `Model`, `LoRA`), text/seed search, split compare (`Pick 2` and `Ref vs Result`), `Load in Editor`, and `Regenerate (new seed)`.
- **Studio:** unlimited Prompt Pills and Modifier Sliders, Starter Demo Pack loader, AI autocomplete with field locks, and JSON Pack Export/Import.
- **Models Manager (`Settings → Models`):** resumable HuggingFace downloads (`.part`), `X-Linked-Etag` SHA256 verification, `HF_TOKEN` support, local model deletion, and live sync between active UNET and **Qwen Edit → Diffusion Model**.
- **First-Run Onboarding & Diagnostics:** startup setup banner when required paths/models are missing, Environment Check preflight, VRAM Profiles (`8gb` / `12gb` / `16gb+` / `custom`), and sanitized `Copy Diagnostics` (masks local Windows usernames and prompt payloads in logs).
- **Port `7870` + Conflict Detection:** moved default UI port from `7860` to `7870` (configurable via `FS_PORT`) with tray conflict alert (`NoFrame Studio — Port Conflict`) and `/api/health` identity check.
- **Windows Installer & Selective Uninstaller (`NoFrameStudio-Setup-0.1.0-beta.1.exe`):** per-user Inno Setup 6 installer with bundled `uv` (isolated Python 3.12, no admin required), optional existing-engine selector, auto-detected initial VRAM profile, running-tray guard, and post-uninstall selective cleanup dialog (settings / local engines & models / `history/`).
- **In-App ComfyUI & `llama.cpp` Installer (`Settings → Engines & GPU`):** GPU/driver detection (`cu130`/`cu128`/`cu124`/`cpu`) and 1-click resumable installation.
- **Update & CI Tooling:** added `update.bat`, GitHub Actions Windows CI workflow, and bug report issue template.

### Fixed & Hardened
- **`#base` / `#ref2` / `#ref3` Reference Chips & Inline Seed Bar:** clickable reference token chips under Prompt and inline Seed lock/unlock controls directly under Result Preview.
- **Backend & Data Safety Hardening:** strict config/URL validation, security headers, atomic JSON writes, normalized PNG uploads, queue/pipeline/SAM edge-case fixes, and expanded regression test suite.
- **Frontend Polish:** improved modal focus/close behavior, clean session reset, canvas paste/mask/zoom fixes, and Guide/Settings updates.
- **Tray Lifecycle & Windows Packaging Hardening:** log rotation, launcher dependency validation in `start_studio.bat` and `noframe_studio.vbs`, Inno Setup `SafeDelTree` reparse-point safety and `JsonEscape`, `setup.bat`/`update.bat` robustness, and CI ES-module syntax checks.
