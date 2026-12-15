# NoFrame Studio (`v0.1.0-beta.1`)

Local image generator and masked editor built for **Qwen Image 2.1**:
**FastAPI + Vanilla HTML/CSS/JS** (`:7870`, 100% offline) → **ComfyUI** (`:8188`) → **Qwen3-VL 4B sidecar** (`:8081`, optional).

> **Platform:** **Windows 10 / 11 (64-bit) only** (uses Windows Job Objects, native system tray via `pystray`/Tkinter, `.bat`/`.vbs` launchers, and Explorer integration).
>
> For step-by-step beta setup on a fresh Windows machine, see **[INSTALL.md](INSTALL.md)**.

![NoFrame Studio — Qwen Edit workspace with Mask Editor, Smart Wand, and Live Preview](docs/screenshots/qwen-edit.png)

---

## Content & Responsible Use

- **18+ Notice:** NoFrame Studio supports local uncensored / abliterated models (`qwen-image-2.1-UC` and `Huihui-Qwen3-VL-4B-Instruct-abliterated`). All generation runs 100% locally on your hardware; you are solely responsible for the prompts you write, the models you download, and complying with local laws.

---

## Screenshots

### Library & Inspector
![NoFrame Studio — Library gallery, bookmarks, comparison, and generation metadata inspector](docs/screenshots/library.png)

### Prompt Studio (Pills & Sliders)
![NoFrame Studio — Prompt Pills & Sliders editor with Qwen3-VL AI autocomplete](docs/screenshots/studio.png)

### Settings (Engines, VRAM Profiles & Models)
![NoFrame Studio — Settings: GPU VRAM profiles, 1-click ComfyUI/llama.cpp management, and Models](docs/screenshots/settings.png)

---

## Architecture

```mermaid
flowchart LR
    Tray["fs_tray.py (Windows Job + Tk IPC)"] -->|spawns| App["app_comfy.py (Uvicorn :7870)"]
    Tray -->|spawns| Comfy["ComfyUI (:8188)"]
    Tray -->|spawns| LLM["Qwen3-VL 4B (:8081)"]

    Browser["Browser UI (frontend/)"] -->|REST JSON / Multipart PNG| API["FastAPI (fs/api/)"]
    Browser <-->|SSE /api/events| API

    API --> Queue["fs/core/queue.py (fs_jobs.json, depth=1)"]
    Queue --> Pipeline["fs/core/pipeline.py (crop/stitch/enhance)"]
    Pipeline -->|HTTP| LLM
    Pipeline -->|HTTP client_id| Comfy
    Queue <-->|WS /ws?clientId=...| Comfy
    Queue --> History["fs/core/history.py"]
    API --> History
    API --> Studio["fs/core/pills.py & sliders.py"]
    API --> Models["fs/core/models_manager.py & sam_wand.py"]
    API --> Config["fs/core/config.py"]
```

### Project Structure

```text
NoFrameStudio/
├── setup.bat                    # Creates .venv, installs UI deps, initializes app_config.json
├── update.bat                   # Safe update (git pull if clean + pip install -r requirements.txt)
├── start_studio.bat             # Main launcher (startup.html + fs_tray.py)
├── noframe_studio.vbs           # Silent tray launcher (no console window)
├── startup.html                 # Local startup splash that redirects to :7870
├── app_comfy.py                 # Thin Uvicorn entrypoint (127.0.0.1:7870, FS_PORT override, tray guard)
├── fs_tray.py                   # System tray manager (Windows Job + IPC for Services & Browse)
├── fs/
│   ├── __init__.py              # APP_VERSION ("0.1.0-beta.1")
│   ├── core/
│   │   ├── config.py            # app_config.json (VRAM profiles, sam_variant, comfy_python auto-detect), ui_settings_v2.json
│   │   ├── comfy.py             # ComfyUI HTTP/WS client, VRAM without torch, /object_info, Qwen 2.1 workflow
│   │   ├── enhancer.py          # Qwen3-VL 4B sidecar client, apply_pills / apply_sliders / slider_uc, autocomplete
│   │   ├── models_manager.py    # Local model scanner, resumable HuggingFace downloader (SHA256 + HF_TOKEN), SAM 2.1 & delete
│   │   ├── env_installer.py     # GPU/CUDA detector (cu130/cu128/cu124) & resumable ComfyUI / llama.cpp installer
│   │   ├── sam_wand.py          # CPU ONNX SAM 2.1 (Base+ / Tiny) Smart Magic Wand inference (0 MB GPU VRAM)
│   │   ├── pipeline.py          # mask_to_binary, OpenCV alignment/LAB/Laplacian stitch, enhance, submit/finish
│   │   ├── queue.py             # Two-layer persistent queue (fs_jobs.json, depth=1 in ComfyUI, WS + HTTP fallback)
│   │   ├── history.py           # history.jsonl, Keep last N, lazy WebP thumbs, orphans scan/import
│   │   ├── pills.py             # CRUD pills.json (unlimited, RLock + atomic write)
│   │   └── sliders.py           # CRUD sliders.json (dict-addressed {id: val}, clean start, RLock + atomic write)
│   ├── api/
│   │   ├── app.py               # FastAPI, Host/Origin CSRF middleware, thread-safe SSE /api/events, static mount
│   │   ├── routes_edit.py       # /api/enhance, /api/generate, /api/models, /api/wand/*, /api/queue/*, /media/queue/*
│   │   ├── routes_env.py        # /api/env/status, /api/env/install/{comfy|llm}, /api/env/install/{target}/cancel
│   │   ├── routes_library.py    # /api/library/*, /api/library/{id}/regenerate, /media/history/*, /api/system/orphans/*
│   │   ├── routes_models.py     # /api/models/inventory|downloads|download|delete, /api/models/sam/*
│   │   ├── routes_studio.py     # /api/pills/*, /api/sliders/*, /api/pack/demo, /api/pack/export|import
│   │   └── routes_system.py     # /api/system/status|preflight|diagnostics, /api/config, /api/ui-settings
│   └── prompts/                 # System prompts for Qwen3-VL 4B
├── frontend/                    # 100% offline UI (0 CDN, 0 build step)
│   └── js/
│       ├── wand_algo.js         # Client-side contiguous Color Wand algorithm
│       └── wand_worker.js       # Web Worker fallback when SAM 2.1 is unavailable or Off
├── installer/                   # Inno Setup 6 script (NoFrameStudio.iss) + build_installer.ps1
├── tests/                       # Unit & integration tests + snippet_matrix
└── history/                     # Local generation library (created at runtime)
```

---

## Key Features

- **Qwen Edit + Mask Canvas Editor (`frontend/js/canvas.js`):**
  - Brush (`B`), Eraser (`E`), polygonal Lasso (`L`, `Alt+drag` erases), **Smart Magic Wand** (`W`) powered by **SAM 2.1 Hiera Base+ / Tiny** on CPU ONNX (0 MB GPU VRAM, selectable/downloadable/deletable in Settings, with automatic fallback to client-side Color Wand Web Worker), Grow/Shrink/Peek, Invert (`I`).
  - Zoom to cursor (`wheel`, `1:1`, `+`/`-`, `0`/`Fit`), `Space`/MMB pan, `MAXSIDE=2560`, 30-step Undo/Redo, fullscreen (`Esc`), drag&drop and `Ctrl+V`.
  - Auto-persisted session in `IndexedDB` (`noframe_studio_db`), lossless PNG `Blob` uploads, and seamless OpenCV alignment + LAB boundary tone match + Laplacian pyramid compositing.
- **Two-Layer Queue (`fs/core/queue.py`):**
  - Persistent `fs_jobs.json` + `history/queue_staging/{job_id}/`, depth=1 in ComfyUI, `×1 / ×2 / ×4` batch seed variations, live `Latent2RGB` sampling preview (`--preview-method auto`, 0 MB extra VRAM), WebSocket progress (`NODE_PHASES` + `Sampling step/total`) with HTTP fallback, honest pause, reorder, and crash recovery.
- **Library & Unified Viewer:** filters (`All`, `Bookmarked`, `Model`, `LoRA`), text/seed search, `8x/6x/4x` grid, infinite scroll, lazy WebP thumbs, `Keep last N` protecting bookmarks and shared files, Lightbox Zoom/Pan + Split Compare (`Pick 2` and `Ref vs Result`), `Load in Editor`, `Regenerate (new seed)`.
- **Studio & Quick-Start Presets:** unlimited Prompt Pills and Modifier Sliders (clean start with 1-click **Load Starter Pack** right in Qwen Edit or Studio), AI autocomplete with field locks, Export/Import packs (`Merge`/`Replace`).
- **Models Manager (`fs/core/models_manager.py`, `Settings → Models`):**
  - Built-in resumable HuggingFace downloads (`.part` preserved and re-hydrated as `Paused` across restarts), slow-start AIMD + adaptive speed governor with live `Speed` cap (`Auto` or `1–500 MB/s`), `X-Linked-Etag` SHA256 integrity verification, optional `HF_TOKEN` / `HUGGINGFACE_HUB_TOKEN` support, 1-click batch packs (`Download Required Pack`), 1-click deletion of local models, SAM 2.1 Base+/Tiny management, and live sync between active UNET and **Qwen Edit → Diffusion Model**.
- **First-Run Onboarding, Diagnostics & Settings:**
  - Startup onboarding banner when required paths/models are missing, live header status pills, VRAM telemetry without `torch`, tray-backed service controls and native `Browse` dialogs, **VRAM Profiles**, **Environment Check**, **Open Logs**, and **Sanitized Copy Diagnostics** (automatically masks local Windows usernames and log prompt payloads).

---

## GPU & VRAM Guide

| GPU VRAM | Recommended Profile | CLIP / Text Encoder | Comfortable Resolution | Notes |
|---|---|---|---|---|
| **4–6 GB** | `4–6 GB · Ultra-Low` | `qwen3vl_8b_w4a8.safetensors` | `768` px or lower | Passes `--cache-none --disable-cuda-malloc --disable-async-offload --reserve-vram 0.6`; LLM runs CPU-only (`-ngl 0 --no-mmproj-offload -c 4096`). Auto-selected for GPUs under 7000 MB. |
| **8 GB** | `8 GB · Low VRAM` | `qwen3vl_8b_w4a8.safetensors` | `768` – `1024` px | Passes `--cache-none --disable-cuda-malloc --disable-async-offload --reserve-vram 2.5`; LLM `-ngl 6 -c 4096`. |
| **12 GB** | `12 GB · Balanced` | `qwen3vl_8b_w4a8.safetensors` or `qwen3vl_8b_int8_convrot.safetensors` | `1024` – `1280` px | Passes `--reserve-vram 1.5`; LLM `-ngl 16`. |
| **16+ GB** | `16+ GB · Full Speed` | `qwen3vl_8b_int8_convrot.safetensors` | `1280` – `1536` px / `Original` | No VRAM cap flags; LLM `-ngl 99`. |

> **Note (`<8 GB` GPUs):** 4–6 GB GPUs (e.g., laptop RTX 3050 Ti) use the `4–6 GB · Ultra-Low` profile (verified on a 4 GB VRAM laptop) and rely heavily on RAM offload — keep resolution at `768` px or lower. The optional LLM Sidecar runs on CPU in this profile, and its auto-start is disabled by default on `<6.5 GB` GPUs.

---

## Quick Start

### Option A — Windows Installer (Recommended)

1. Download **`NoFrameStudio-Setup-<version>.exe`** from **[GitHub Releases](https://github.com/Worgzz333r/noframe-studio/releases)** and run it (per-user install, no admin rights or system Python required; bundles `uv` for an isolated Python 3.12 runtime).
   - *SmartScreen note:* the beta `.exe` is unsigned, so Windows may prompt *More info → Run anyway*. Verify the SHA256 checksum on the GitHub Release page.
2. During setup, optionally point to existing **ComfyUI** / **`llama.cpp`** folders, or leave them blank to install directly inside the app.
3. Launch **NoFrame Studio** from the Start Menu or Desktop shortcut (default UI port `7870`, silent tray launcher with no console window).
4. Open **Settings → Engines & GPU** and follow the **3-step Quick Setup** card:
   - Step 1: Install **ComfyUI** (auto-detects GPU/driver and selects `cu130`, `cu128`, `cu124`, or `cpu`) and optional **`llama.cpp`** with 1 click if you left them blank.
   - Step 2: Click **Download Required Pack** (or customize individual slots in **Settings → Models**; set a manual `Speed` cap in `MB/s` or leave on `Auto`).
   - Step 3: Click **Start ComfyUI**, then open **Qwen Edit** and generate!

> **Building the installer from source** (requires [Inno Setup 6](https://jrsoftware.org/isinfo.php) and [`uv`](https://docs.astral.sh/uv/)):
> ```powershell
> powershell -ExecutionPolicy Bypass -File installer\build_installer.ps1
> ```
> Outputs `dist\NoFrameStudio-Setup-<version>.exe`.

### Option B — From Source / Portable ZIP

1. Run **`setup.bat`** once to create `.venv` (uses bundled `tools\uv.exe` if present, otherwise system Python 3.10+), install UI dependencies, and initialize `app_config.json`.
2. Launch with **`start_studio.bat`** or **`noframe_studio.vbs`** (default UI port is `7870`; set `FS_PORT` if `7870` is busy).
3. If the onboarding banner appears, open **Settings → Engines & GPU** or **Models** to configure or install **ComfyUI**, **`llama.cpp`**, and models.
4. Click **Re-check** until ComfyUI is ready, then open **Qwen Edit** and generate!

> **Dev / headless without tray:**
> ```powershell
> $env:FS_ALLOW_NO_TRAY="1"
> .venv\Scripts\python.exe app_comfy.py
> ```
> Open `http://127.0.0.1:7870/`.

---

## Updating

To update an existing installation without touching your `app_config.json`, `ui_settings_v2.json`, `pills.json`, `sliders.json`, `history/`, or `models/`:

1. Quit NoFrame Studio cleanly from the system tray (**Quit**).
2. If installed via the Windows installer, run the newer **`NoFrameStudio-Setup-<version>.exe`** over the same folder; for source/ZIP installs, run **`update.bat`** (pulls clean git updates if `.git` is present, and updates `.venv` packages from `requirements.txt`).
3. Start the studio again and press **`Ctrl+Shift+R`** in your browser if needed.

---

## Tests

```powershell
# Unit & integration tests
$env:FS_NO_POPUP="1"
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"

# Pill & slider snippet matrix (160 combinations)
.venv\Scripts\python.exe tests/snippet_matrix.py

# JS syntax check
Get-ChildItem frontend/js/*.js, frontend/js/locales/*.js | ForEach-Object { node --check $_.FullName }
```

---

## License

Copyright (c) 2026 Worgzz333r. NoFrame Studio source code is released under the [GNU General Public License v3.0 (GPL-3.0)](LICENSE). Third-party engines (ComfyUI, `llama.cpp`) and downloaded model weights remain subject to their respective upstream licenses.
