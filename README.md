# NoFrame Studio (`v0.2.0-beta.1`)

Local Windows image generator & masked editor for **Qwen Image 2.1**, **FLUX.2 Klein 4B**, and **Z-Image-Turbo** — 100% offline UI, built-in **ComfyUI**, **SAM 2.1 Smart Magic Wand**, and optional **Qwen3-VL 4B** prompt enhancer.

**Website & Showcase:** [worgzz333r.github.io/noframe-studio](https://worgzz333r.github.io/noframe-studio/) ([Українська](https://worgzz333r.github.io/noframe-studio/uk/)) · **[Releases](https://github.com/Worgzz333r/noframe-studio/releases)** · **[Install Guide](INSTALL.md)** · **[Changelog](CHANGELOG.md)**

## Download

> **[Download NoFrameStudio-Setup-0.2.0-beta.1.exe (Windows 10/11 64-bit)](https://github.com/Worgzz333r/noframe-studio/releases)**

- Per-user Windows installer — no Python or administrator rights required.
- Download **`NoFrameStudio-Setup-*.exe`** from **Assets** (not `Source code`).
- Unsigned beta: if Windows SmartScreen prompts, click **More info → Run anyway** (verify `SHA256SUMS.txt` on the release page).

![NoFrame Studio — Edit](docs/screenshots/qwen-edit.png)

---

## Quick Start

1. Run the Windows installer. Leave the optional engine paths blank for a clean setup. Allow roughly 25–30 GB for ComfyUI and the base models.
2. Launch NoFrame Studio and follow **Welcome** to install or connect ComfyUI. In **Settings → Models → Catalog**, choose **Install base set**. The AI Enhancer is optional.
3. After the required files are ready, start **ComfyUI**, open **Edit**, and generate.

Initial setup needs an internet connection to download dependencies, engines, and models. Generation and editing run locally once these files are installed.

*Detailed setup & troubleshooting: **[INSTALL.md](INSTALL.md)**.*

---

## System & GPU Requirements

- **OS:** Windows 10 / 11 (64-bit) only
- **GPU:** NVIDIA GPU (CUDA)
- **RAM:** `16 GB+` recommended (`32 GB` recommended when offloading on 4–6 GB GPUs). Keep Windows pagefile set to **System Managed** with free space on `C:` so RAM offload never triggers low-virtual-memory crashes.
- **Disk Space:** `~25–30 GB` free for ComfyUI + required Qwen 2.1 models (`+3.5 GB` for optional LLM sidecar & SAM 2.1)

| GPU VRAM | Profile | Recommended Resolution | Notes |
|---|---|---|---|
| **4–6 GB** | `4–6 GB · Max RAM Offload` (`4gb`) | `768` px or lower | `--disable-pinned-memory --reserve-vram 0.6` + CPU-only LLM (`-ngl 0 --no-mmproj-offload -np 1 -c 6144`), verified on a 4 GB VRAM laptop; LLM auto-start off on `<6.5 GB`. |
| **8 GB** | `8 GB · Balanced Offload` (`8gb`) | `768` – `1024` px | Balanced low-VRAM offload (`--disable-pinned-memory --reserve-vram 2.5`) + hybrid LLM (`-ngl 6 --no-mmproj-offload -np 1 -c 8192`). |
| **12 GB** | `12 GB · VRAM Cached` (`12gb`) | `1024` – `1280` px | Higher capacity (`--reserve-vram 1.5`). |
| **16+ GB** | `16+ GB · Full GPU Speed` (`16gb+`) | `1280` – `1536` px / `Original` | No VRAM cap flags. |

---

## Key Features

- **Multi-Model & Seamless Masked Editing:** **Qwen Image 2.1** (Edit + T2I), **FLUX.2 Klein 4B** (Edit + T2I), and **Z-Image-Turbo** (fast T2I), with LoRA compatibility badges & local/URL import. Brush, Eraser, Lasso, **SAM 2.1 Smart Magic Wand** (CPU ONNX, 0 MB VRAM, with Color Wand fallback), OpenCV/LAB/Laplacian seamless compositing, `#base` / `#ref2` / `#ref3` reference chips, T2I Output Dock (Aspect Ratio presets, Swap, Custom W×H, MP selector), inline Seed lock bar, frosted Live Preview (`Latent2RGB`), persisted Result Preview, and `×1 / ×2 / ×4` batch variations.
- **1-Click Engines & Models Manager:** built-in ComfyUI (`v0.47.0`) & `llama.cpp` installer, **Steam-style `httpx` multi-stream chunked downloader** with adaptive Wi-Fi gateway-RTT pacing, ModelScope mirror fallback, automatic `curl.exe` / `urllib` fallback, Pause/Resume (`.part`), live speed cap (`Auto` or `1–500 MB/s`), `HF_TOKEN` / `CIVITAI_TOKEN` support, and SHA256 verification.
- **Persistent Queue & Zen Borderless Library:** crash-recoverable queue, bookmarks, filters, Zen Borderless Library/Inspector, 6-stage Fullscreen Viewer with split compare (`Pick 2` diff strip, `X` swap, `Ref vs Result`), `Load in Editor`, and `Regenerate`.
- **Prompt Studio & Appearance:** Prompt Pills, Modifier Sliders, Starter Demo Pack, JSON export/import, optional local Qwen3-VL 4B prompt enhancer, plus **Obsidian / Graphite / Daylight / Paper** themes, accent colors, and Standard/Compact header modes.
- **Native Launcher & Local Operation:** native `NoFrameStudio.exe` Windows launcher; generation and editing run locally on your PC with an English UI, zero CDN assets, and zero telemetry.

<details>
<summary><strong>More Screenshots</strong> (Library, Prompt Studio, Settings)</summary>

### Library & Inspector
![NoFrame Studio — Library](docs/screenshots/library.png)

### Prompt Studio
![NoFrame Studio — Prompt Studio](docs/screenshots/studio.png)

### Settings (Engines, VRAM Profiles & Models)
![NoFrame Studio — Settings](docs/screenshots/settings.png)

</details>

---

## Known Limitations (Beta)

- **Windows 10/11 (64-bit) with NVIDIA CUDA only** (no macOS/Linux/AMD builds yet).
- **Unsigned beta installer** — Windows SmartScreen will show a warning; verify `SHA256SUMS.txt` from the release assets.
- The initial required model pack is **~13–16 GB** (fully resumable across restarts).

---

## Updating

1. Quit **NoFrame Studio** cleanly from the system tray (**Quit**).
2. Run the newer **`NoFrameStudio-Setup-<version>.exe`** over the same folder — your `app_config.json`, `ui_settings_v2.json`, `pills.json`, `sliders.json`, models, and `history/` are preserved automatically.

---

## Feedback & Bug Reports

Found a bug or hit a setup issue? Open an issue on **[GitHub Issues](https://github.com/Worgzz333r/noframe-studio/issues)** and paste the output from **Settings → Advanced → Copy Diagnostics** *(local Windows usernames and prompt payloads in logs are automatically masked)*.

If the Windows installer fails during setup, check `logs/setup_log.txt` inside the installation folder.

---

## Content & Responsible Use

- **18+ Notice:** NoFrame Studio supports local uncensored / abliterated models (`qwen-image-2.1-UC` and `Huihui-Qwen3-VL-4B-Instruct-abliterated`). Everything runs 100% locally on your hardware; you are solely responsible for your prompts, downloaded models, and compliance with local laws.

---

<details>
<summary><strong>For Developers</strong> (Architecture, Source Setup, Installer Build & Tests)</summary>

### Architecture

```mermaid
flowchart LR
    Tray["fs_tray.py (Windows Job + HTTP IPC)"] -->|spawns| App["app_comfy.py (Uvicorn :7870)"]
    Tray -->|spawns| Comfy["ComfyUI (:8188)"]
    Tray -->|spawns| LLM["Qwen3-VL 4B (:8081)"]
    Browser["Browser UI (frontend/)"] <-->|REST / SSE| App
    App <-->|HTTP / WS| Comfy
    App -->|HTTP| LLM
```

### Run from Source

1. Run **`setup.bat`** once to create `.venv` and initialize `app_config.json`.
2. Launch with **`start_studio.bat`** or **`noframe_studio.vbs`** (default port `7870`; set `FS_PORT` to override).
3. Update a clean git checkout with **`update.bat`**.

Headless / without tray:
```powershell
$env:FS_ALLOW_NO_TRAY="1"
.venv\Scripts\python.exe app_comfy.py
```

### Build Windows Installer

Requires [Inno Setup 6](https://jrsoftware.org/isinfo.php), [Visual Studio Build Tools (C++ x64 / MSVC)](https://visualstudio.microsoft.com/visual-cpp-build-tools/), and [`uv`](https://docs.astral.sh/uv/):
```powershell
powershell -ExecutionPolicy Bypass -File installer\build_installer.ps1
```
Outputs `dist\NoFrameStudio-Setup-<version>.exe` and `dist\SHA256SUMS.txt`.

### Tests

```powershell
$env:FS_NO_POPUP="1"
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
.venv\Scripts\python.exe -X utf8 tests/snippet_matrix.py
node --test tests/prompt.test.mjs tests/aspect.test.mjs tests/library_helpers.test.mjs tests/model_guards.test.mjs
Get-ChildItem frontend/js/*.js, frontend/js/locales/*.js | ForEach-Object { node --check $_.FullName }
```

</details>

---

## Credits & License

- Built on top of **[ComfyUI](https://github.com/comfyanonymous/ComfyUI)**, **[llama.cpp](https://github.com/ggml-org/llama.cpp)**, **Qwen Image 2.1 / Qwen3-VL**, and **SAM 2.1**.
- Copyright (c) 2026 Worgzz333r. NoFrame Studio source code is released under the [GNU General Public License v3.0 (GPL-3.0)](LICENSE). Third-party engines and downloaded model weights remain subject to their respective upstream licenses.
