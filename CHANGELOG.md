# Changelog

All notable changes to **NoFrame Studio** are documented in this file.

## [0.1.0-beta.1] - 2026-12-20

Initial Open Beta release for **Windows 10 / 11 (64-bit)**.

### Highlights
- **100% Offline FastAPI + Vanilla JS UI (`:7870`):** zero external CDNs, zero build step, live SSE updates, and bilingual **English / Ukrainian** interface.
- **Qwen Image 2.1 Generation & Seamless Masked Editing:** native `TextEncodeQwenImage21` + `QwenImage21Cache` workflow, OpenCV alignment, LAB boundary tone matching, multi-band Laplacian pyramid compositing, `#base` / `#ref2` / `#ref3` reference chips, inline Seed lock bar, frosted Live Preview (`Latent2RGB`), persisted Result Preview, and `×1 / ×2 / ×4` batch variations.
- **Smart Magic Wand (SAM 2.1 CPU ONNX):** `SAM 2.1 Hiera Base+` and `SAM 2.1 Hiera Tiny` running on CPU (0 MB GPU VRAM) with automatic fallback to a client-side Color Wand Web Worker.
- **Persistent Queue & Library:** crash-recoverable job queue (`fs_jobs.json` + staging folder) with WebSocket progress, pause/resume/reorder, crash recovery, lazy WebP thumbnails, filters, search, split compare (`Pick 2` and `Ref vs Result`), `Load in Editor`, and `Regenerate (new seed)`.
- **Prompt Studio *(Experimental)*:** reusable Prompt Pills and Modifier Sliders, Starter Demo Pack loader, optional local **Qwen3-VL 4B** autocomplete with field locks, and JSON Pack Export/Import.

### Engines, Installer & Model Downloads
- **Per-User Windows Installer (`NoFrameStudio-Setup-0.1.0-beta.1.exe`):** Inno Setup 6 installer with bundled `uv` (isolated Python 3.12, no admin rights required), optional existing-engine connector, smart Update Mode preserving settings/models/history, auto-detected VRAM profile, and selective cleanup on uninstall.
- **1-Click Engine Installer (`Settings → Engines & GPU`):** GPU/driver detection (`cu130` / `cu128` / `cu124` / `cpu`) and resumable installation of pinned ComfyUI (`v0.47.0`) and `llama.cpp`.
- **VRAM Profiles (`4gb` / `8gb` / `12gb` / `16gb+` / `custom`):** includes `4–6 GB · Ultra-Low` (`--reserve-vram 0.6`, CPU-only LLM `-ngl 0 --no-mmproj-offload -c 4096`), verified on a 4 GB VRAM laptop, plus cached `nvidia-smi` polling (skipped during active transfers) to prevent Optimus dGPU wake-ups.
- **Steam-Style `httpx` Chunked Model Downloader:** sequential 8 MB disk writes (`IoPriorityLow`), in-RAM SHA256 verification on fresh downloads and resume integrity checks, adaptive Wi-Fi gateway-RTT pacing, automatic fallback to native Windows `curl.exe` / Python `urllib`, live `Speed` cap (`Auto` or `1–500 MB/s`), `HF_TOKEN` support, and automatic activation of matching local models.

### Safety, Diagnostics & Reliability
- **Readiness Guards & Local Security:** Host/Origin CSRF and `CORP: same-origin` headers, `/api/health` app identity verification, port `7870` conflict detection, `409` guards when engines/models are missing or transfers are active, fail-closed tray auto-start, and atomic JSON/config writes.
- **3-Step Quick Setup & Sanitized Diagnostics:** guided onboarding (`Engines` → `Required Models` → `Launch`), Environment Check preflight, startup splash recovery, and `Copy Diagnostics` that automatically masks local Windows usernames (including spaces and Cyrillic) and prompt payloads in logs.
- **Tooling:** `update.bat` for clean source checkouts, Windows CI & Draft Release workflows with `pip-audit` dependency scanning and headless Chromium CDP E2E tests.

### Known Limitations
- Windows 10/11 (64-bit) with NVIDIA CUDA GPUs only.
- Unsigned beta installer — Windows SmartScreen may show a prompt (verify `SHA256SUMS.txt` on the release page).
- Prompt Studio (Prompt Pills & Modifier Sliders) is marked **Experimental**.
