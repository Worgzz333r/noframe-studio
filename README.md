# NoFrame Studio

Local image generator and masked editor built for **Qwen Image 2.1 UC int8**:
**FastAPI + Vanilla HTML/CSS/JS** (`:7860`, 100% offline) → **ComfyUI** (`:8188`) → **Qwen3-VL 4B sidecar** (`:8081`, optional).

For step-by-step beta setup on a fresh Windows machine, see **[INSTALL.md](INSTALL.md)**.

---

## Architecture

```mermaid
flowchart LR
    Tray["fs_tray.py (Windows Job + Tk IPC)"] -->|spawns| App["app_comfy.py (Uvicorn :7860)"]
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
    API --> Config["fs/core/config.py"]
```

### Project Structure

```text
NoFrameStudio/
├── setup.bat                    # Creates .venv, installs UI deps, initializes app_config.json
├── start_studio.bat             # Main launcher (startup.html + fs_tray.py)
├── noframe_studio.vbs           # Silent tray launcher (no console window)
├── startup.html                 # Local startup splash that redirects to :7860
├── app_comfy.py                 # Thin Uvicorn entrypoint (127.0.0.1:7860, tray mutex/job guard)
├── fs_tray.py                   # System tray manager (Windows Job + IPC for Services & Browse)
├── fs/
│   ├── core/
│   │   ├── config.py            # app_config.json (VRAM profiles, comfy_python auto-detect), ui_settings_v2.json
│   │   ├── comfy.py             # ComfyUI HTTP/WS client, VRAM without torch, /object_info, Qwen 2.1 workflow
│   │   ├── enhancer.py          # Qwen3-VL 4B sidecar client, apply_pills / apply_sliders / slider_uc, autocomplete
│   │   ├── pipeline.py          # mask_to_binary, crop/stitch, enhance, prepare_and_submit, check_and_finish, friendly errors
│   │   ├── queue.py             # Two-layer persistent queue (fs_jobs.json, depth=1 in ComfyUI, WS + HTTP fallback)
│   │   ├── history.py           # history.jsonl, Keep last N, lazy WebP thumbs, orphans scan/import
│   │   ├── pills.py             # CRUD pills.json (unlimited, RLock + atomic write)
│   │   └── sliders.py           # CRUD sliders.json (dict-addressed {id: val}, clean start, RLock + atomic write)
│   ├── api/
│   │   ├── app.py               # FastAPI, Host/Origin CSRF middleware, thread-safe SSE /api/events, static mount
│   │   ├── routes_edit.py       # /api/enhance, /api/generate, /api/models, /api/queue/*, /media/queue/*
│   │   ├── routes_library.py    # /api/library/*, /api/library/{id}/regenerate, /media/history/*, /api/system/orphans/*
│   │   ├── routes_studio.py     # /api/pills/*, /api/sliders/*, /api/pack/demo, /api/pack/export|import
│   │   └── routes_system.py     # /api/system/status|preflight|diagnostics, /api/config, /api/ui-settings
│   └── prompts/                 # System prompts for Qwen3-VL 4B
├── frontend/                    # 100% offline UI (0 CDN, 0 build step)
├── tests/                       # Unit & integration tests + snippet_matrix
└── history/                     # Local generation library (created at runtime)
```

---

## Key Features

- **Qwen Edit + Mask Canvas Editor (`frontend/js/canvas.js`):**
  - Brush (`B`), Eraser (`E`), polygonal Lasso (`L`, `Alt+drag` erases), Magic Wand (`W`, `Alt+click` subtracts, tolerance `1..128`), Grow/Shrink/Peek, Invert (`I`).
  - Zoom to cursor (`wheel`, `1:1`, `+`/`-`, `0`/`Fit`), `Space`/MMB pan, `MAXSIDE=2560`, 30-step Undo/Redo, fullscreen (`Esc`), drag&drop and `Ctrl+V`.
  - Auto-persisted session in `IndexedDB` (`noframe_studio_db`) and lossless PNG `Blob` uploads.
- **Two-Layer Queue (`fs/core/queue.py`):**
  - Persistent `fs_jobs.json` + `history/queue_staging/{job_id}/`, depth=1 in ComfyUI, live WebSocket progress (`NODE_PHASES` + `Sampling step/total`) with HTTP fallback, honest pause, reorder, and crash recovery.
- **Library & Unified Viewer:** filters (`All`, `Bookmarked`, `Model`, `LoRA`), text/seed search, `8x/6x/4x` grid, infinite scroll, lazy WebP thumbs, `Keep last N` protecting bookmarks and shared files, Lightbox Zoom/Pan + Split Compare (`Pick 2` and `Ref vs Result`), `Load in Editor`, `Regenerate (new seed)`.
- **Studio:** unlimited Prompt Pills and Modifier Sliders (clean start with 1-click **Load Starter Demo Pack**), AI autocomplete with field locks, Export/Import packs (`Merge`/`Replace`).
- **Settings & Diagnostics:** live header status pills, VRAM telemetry without `torch`, tray-backed service controls and native `Browse` dialogs, **VRAM Profiles** (`8gb` / `12gb` / `16gb+` / `custom`), **Environment Check** (preflight), **Open Logs**, and **Copy Diagnostics**.

---

## Quick Start

1. Run **`setup.bat`** once to create `.venv`, install UI dependencies, and initialize `app_config.json`.
2. Start with **`start_studio.bat`** or **`noframe_studio.vbs`**.
3. Dev / headless without tray:
   ```powershell
   $env:FS_ALLOW_NO_TRAY="1"
   .venv\Scripts\python.exe app_comfy.py
   ```
   Open `http://127.0.0.1:7860/`.

---

## Tests

```powershell
# Unit & integration tests
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"

# Pill & slider snippet matrix (160 combinations)
.venv\Scripts\python.exe tests/snippet_matrix.py

# JS syntax check
Get-ChildItem frontend/js/*.js, frontend/js/locales/*.js | ForEach-Object { node --check $_.FullName }
```
