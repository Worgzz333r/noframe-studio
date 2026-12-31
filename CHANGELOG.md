# Changelog

All notable changes to **NoFrame Studio** are documented in this file.

## [0.2.0-beta.1]

- **Appearance & Themes (`Settings → Appearance`):** added `Obsidian`, `Graphite`, `Daylight`, and `Paper` surfaces with 6 accent presets plus a custom color picker, unified tactile buttons and controls, and WCAG-verified light-theme contrast across tabs, Settings sections, empty Queue Drawer, and Library compare hint.
- **Compact Single-Row Header & Queue Trigger:** added an optional Compact header mode with a live System Status & VRAM popover (`Free VRAM` and quick jumps to `Engines` / `Performance`) and moved the idle queue trigger into the header (the floating bottom-right Queue Pill now appears only while jobs are active or paused).
- **Text-to-Image Aspect Ratio Controls:** added preset pills (`1:1`, `5:4`, `4:3`, `3:2`, `16:9`, `21:9`, `4:5`, `3:4`, `2:3`, `9:16`), `Custom` `W × H` (`256–2048`, multiple of 32), orientation `Swap`, and a live Result Preview aspect guide across Qwen Image 2.1, FLUX.2 Klein 4B, and Z-Image-Turbo.
- **Pipeline, Queue, SAM 2.1 & Prompt UX Hardening:** added SIFT full-frame alignment fallback, large-image LAB LUT and crop-bounded seamless compositing, lightweight crop-paste fallback, recovered-job prompt freezing, staging directory containment checks, concurrent SAM session-load synchronization, non-native prompt script warnings, and expandable VLM observed scene descriptions.
- **Multi-Model Support (`FLUX.2 Klein 4B` & `Z-Image-Turbo`) + Unified Models & LoRA Catalog:** declarative model catalog with SHA256 verification, safe multi-source resumable downloader, local model import, LoRA compatibility badges & slot, and T2I-only editor guards.
- **Zen Borderless `Library` & Upgraded `Viewer` / `Compare`:** 44/56 split layout, `Grid` / `By Date` / `List` views, floating 6-stage switcher (`Result / Pre-up / Ref / Mask / Ref 2 / Ref 3`, hotkeys `1–6`), HUD parameters accordion, 1-row action bar with segmented `Send:` controls, batch bookmarking, real-extension downloads, `Viewer` quick actions (`B`, `Del`, `Copy`, `Load in Editor`), and Pair Compare diff bar + `Swap A ⇄ B`.
- **Native Win32 Launcher (`NoFrameStudio.exe`), Security & Stability Hardening:** native `longPathAware` launcher integrated into Inno Setup, authenticated `llama-server` (`LLAMA_API_KEY`, `--no-webui --no-slots`), graceful UI shutdown (`/api/internal/shutdown`), `%LOCALAPPDATA%\NoFrameStudio\tray_ipc.json`, and `comfy_extra_args` prefix/UNC import guards.
- **Pre-Release Audit Hardening:** bypassed Windows system proxies for loopback ComfyUI/LLM/IPC calls, switched ComfyUI error parsing to structured `execution_error`/`execution_interrupted` events with Windows pagefile (`WinError 1455`) guidance, added cancelable Studio autocomplete with `lock_steps`/`regenerate_steps`, added corrupt `ui_settings_v2.json` backup recovery, tightened staging-root containment & diagnostics token/username redaction, improved WCAG light-theme contrast & keyboard/ARIA accessibility, and expanded uninstaller cleanup (`tray_ipc.json*`, atomic `.tmp`, `.bak`).

## [0.1.0-beta.3]

- First-run Welcome lets you choose a ComfyUI folder, then select models in Settings. Guide can reopen Welcome and the editor tour.
- Models includes a recommended base set and an optional AI Enhancer. Discover shows the catalog and Installed lets you select compatible local weights.
- Settings organizes engines, performance presets (with plain-English breakdowns and inline Custom flags), models & downloads, storage, and advanced diagnostics. The header collapses downloads to an icon when idle and expands with live progress when active.
- The editor guides you through setup and generation based on engine and model readiness.
- Single-pass multilingual Prompt Enhancer preserves verbatim quoted inscriptions (including CJK), flexible prose measurements, and `#refN` attribute bindings across EN, UK, PL, DE, ES, and mixed-language prompts without introducing unrequested reference attributes.
- Stability fixes: SSE reconnect recovery (`last_done` snapshot), stopping recovered queue jobs when ComfyUI is offline, model download destination refresh after folder changes, ComfyUI Python validation before model downloads, `mmproj` filename validation for custom GGUF downloads, auth-requeue loop handling in the chunked downloader, readable API error messages, Windows Reveal in Explorer paths with spaces, history retention after confirmed `output_dir` changes, and tray `Stop All` port tracking.
- Additional audit hardening: non-blocking install cancellation on shutdown, clearing `#final-prompt` deactivates appended pills/sliders, CSS dot colors for download status, rapid Color Magic Wand click handling (`wandEpoch`), capturing editor state & canvas/mask blobs at `Generate`/`Enhance` click while awaiting pending Smart Wand masks, ComfyUI check before `Regenerate`, Studio autocomplete validation/key normalization, strict relative subfolder model matching, EXIF orientation preservation in Library copies, downloader `os.replace` retries, log trimming, and strict input validation (`bool`/non-finite dimensions).
- Pre-Beta-3 review fixes: restored `wandEpoch` propagation in `wand_worker.js` for Color Magic Wand; preserved quoted inscriptions containing `.`, `!`, `?`, or `;` (and English `sign`/`signage`) in `enhancer.inscription_spans()`; isolated external ComfyUI and `llama-server` processes in tray management, switched `/api/models` to live ComfyUI `/object_info` choices when online, and made installer running-process checks unconditional across target folders; rejected 0-byte downloads and required non-empty model files across readiness checks (ComfyUI, LLM, SAM 2.1); preserved user-entered slider steps and aborted background Studio autocomplete on form change/`Discard` instead of saving unconfirmed edits; kept `base_prompt` empty for empty-prompt batches with modifiers; preserved historical phrases on `Load in Editor` after catalog drift; exposed `last_error` and matched SSE reconnect recovery by `queue_job_id`; added service error sequence tracking for repeated failed starts and waited for `serviceTransitionSawDown` during service restarts.

## [0.1.0-beta.2]

This update improves prompt editing, generation queue reliability, and Library recovery.

- **Final Prompt preserves your wording.** Turning off a pill or slider removes its automatic wording while keeping your own text, including phrases that match a catalog entry. If you rewrite an automatically added phrase, the editor keeps your edit and the surrounding modifiers remain removable. Older Library entries retain their saved text.
- **Stop controls target NoFrame Studio jobs.** Stop Current leaves later jobs queued. Stop All clears the Studio queue, and cancelled jobs stay cancelled after a restart. On ComfyUI servers without targeted interruption, Studio can still remove its pending jobs by ID.
- **Regenerate preserves the original inputs.** Saved masks and references are reused in their original slots, including Ref 3 when Ref 2 is empty. If an input file is missing, Studio identifies the missing slot.
- **Batch queue updates are saved together.** A batch enters the queue after every job’s inputs are staged and the queue is saved. If saving fails, the previous queue state is retained.
- **Recovery avoids duplicate Library results.** A job whose result was saved before an interruption reuses that Library record when finalization resumes.
- **Undo and Redo work across image replacements.** In the current editor session, Undo restores the previous image, mask, and canvas dimensions. Redo restores the replacement.
- **Setup instructions clarify local operation.** Initial dependencies, engines, and models require an internet connection. Generation and editing run locally after setup. The interface is currently English, and installer troubleshooting points to `logs/setup_log.txt`.
- **Published release downloads are protected.** Rerunning the release workflow can refresh the installer and checksums while a release is still a draft.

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
