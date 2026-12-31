# NoFrame Studio — Beta Installation Guide

NoFrame Studio is a local **Windows** image generation and masked editing studio powered by **ComfyUI** and an optional **Qwen3-VL 4B** prompt-enhancing sidecar.

---

## 1. System Requirements

- **OS:** Windows 10 / Windows 11 (64-bit)
- **Runtime:** [Microsoft Visual C++ 2015–2022 Redistributable (x64)](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist) (already present on most PCs; checked in **Settings → Advanced**)
- **GPU:** NVIDIA GPU with **8 GB+ VRAM** (12 GB+ recommended for higher resolutions). GPUs under 8 GB VRAM (e.g., 4–6 GB laptops) use the `4–6 GB · Max RAM Offload` VRAM profile (verified on a 4 GB VRAM laptop) and rely heavily on RAM offload — the optional LLM Sidecar runs CPU-only in this profile, and on `<6.5 GB` GPUs its auto-start is disabled by default.
- **RAM:** **16 GB+** system RAM (`32 GB` recommended when offloading on 4–6 GB VRAM GPUs).
- **Disk Space:** **~25–30 GB** free for ComfyUI + required Qwen Image 2.1 models (`+3.5 GB` if you also install the optional LLM sidecar and SAM 2.1).
- **Python:** Not required for the Windows installer (bundles `uv` and an isolated Python 3.12 runtime). Only needed for manual source/ZIP installs (Python **3.10+** in `PATH`).
- **ComfyUI:** **ComfyUI 0.43+** (or a recent `main` checkout) with native **Qwen Image 2.1** nodes (`TextEncodeQwenImage21` and `QwenImage21Cache` in `comfy_extras/nodes_qwen.py`). You can install ComfyUI in 1 click directly from **Settings → Engines** inside NoFrame Studio.

---

## 2. Installation & First Launch

### Option A — Windows Installer (Recommended)

1. Download **`NoFrameStudio-Setup-<version>.exe`** from **[GitHub Releases](https://github.com/Worgzz333r/noframe-studio/releases)** and run it (per-user install, no administrator rights required).
   - *Note:* Because the beta installer is unsigned, Windows SmartScreen may show a warning — click **More info → Run anyway** (verify the SHA256 checksum on the GitHub Release page).
2. Choose an installation folder (default: `%LOCALAPPDATA%\NoFrameStudio`).
3. Optionally point to existing **ComfyUI** / **`llama.cpp`** folders, or leave them blank to install both inside NoFrame Studio after launch.
4. During setup, an isolated Python 3.12 environment is created via bundled `uv`, and your initial **VRAM Profile** is auto-detected from your GPU.
5. Launch **NoFrame Studio** from the Start Menu or Desktop shortcut (native `NoFrameStudio.exe` silent system-tray launcher with no console window, web UI at `http://127.0.0.1:7870/`).

### Option B — From Source / Portable ZIP

1. Extract or clone NoFrame Studio next to your ComfyUI folder (or anywhere on disk), for example:
   ```text
   D:\AI\
   ├── ComfyUI\         (ComfyUI 0.43+)
   ├── llm\             (optional llama.cpp sidecar)
   └── NoFrameStudio\   (this repository)
   ```
2. Double-click **`setup.bat`**.
   - Creates `.venv` inside the NoFrame Studio folder (using bundled `tools\uv.exe` if present, otherwise system Python 3.10+).
   - Installs lightweight UI/tray/SAM CPU dependencies from `requirements.txt` (does not touch your ComfyUI Python environment or install PyTorch).
   - Creates `app_config.json` from `app_config.example.json` if it does not exist yet and auto-detects the initial **VRAM Profile**.
3. Launch NoFrame Studio via **`start_studio.bat`** (shows startup splash) or **`noframe_studio.vbs`** (silent tray launch).
   - The web UI runs on **`http://127.0.0.1:7870/`** (override via `FS_PORT` if needed).
   - The system tray icon manages **ComfyUI** (`:8188`), **LLM Sidecar** (`:8081`), and **NoFrame UI** (`:7870`).
   - Clicking **Quit** in the tray cleanly stops all child services.

---

## 3. First-Time Configuration (`Settings` Tab)

1. Follow **Welcome** on first launch to install or connect ComfyUI. You can reopen Welcome from **Guide**.
2. In **Settings → Engines**, install **ComfyUI** (and optionally **`llama.cpp`**) in 1 click, or click **Use Existing…** / **Change Folder** to link existing directories.
   - If you use a custom Python environment or URL/extra flags, set them under **Settings → Advanced → Advanced Launch & Path Overrides**.
3. In **Settings → Performance**, verify the **VRAM Profile** (auto-detected from GPU memory on first install; changeable anytime):
   - `4–6 GB · Max RAM Offload` (`--cache-none --disable-cuda-malloc --disable-async-offload --disable-pinned-memory --reserve-vram 0.6`, CPU-only LLM `-ngl 0 --no-mmproj-offload -np 1 -c 6144`)
   - `8 GB · Balanced Offload` (`--cache-none --disable-cuda-malloc --disable-async-offload --disable-pinned-memory --reserve-vram 2.5`, LLM `-ngl 6 --no-mmproj-offload -np 1 -c 8192`)
   - `12 GB · VRAM Cached` (`--reserve-vram 1.5`, LLM `-ngl 16 -np 1 -c 8192`)
   - `16+ GB · Full GPU Speed` (no VRAM cap flags, LLM `-ngl 99 -np 1 -c 8192`)
   - `Custom` (uses your `Extra ComfyUI Args`)
4. Start or restart ComfyUI directly from its card in **Settings → Engines** once the required models are ready.

---

## 4. Installing Models

1. Open **Settings → Models → Catalog** and choose **Install base set**, or download the components individually. The AI Enhancer is optional. If you already have compatible files, use **Installed** to open their folders and click **Re-check** after placing them there.
   - Downloads use a Steam-style **`httpx` multi-stream chunked downloader** with adaptive Wi-Fi gateway-RTT pacing, ModelScope mirror fallback, automatic fallback to native Windows `curl.exe` / Python `urllib`, **Pause / Resume** (`.part` files), a live **`Speed`** cap (`Auto` or `1–500 MB/s`), automatic HuggingFace **`X-Linked-Etag` SHA256** integrity verification, and clean UI deletion.
   - Optional image model families (**FLUX.2 Klein 4B** for Edit + T2I, **Z-Image-Turbo** for fast T2I) and custom **LoRA adapters** (with automatic compatibility badges and local/URL import) are managed in **Settings → Models**.
   - If you hit HuggingFace rate limits (HTTP 429) or use gated repos, set the `HF_TOKEN` (or `HUGGINGFACE_HUB_TOKEN`) environment variable before launching. For Civitai downloads, set `CIVITAI_TOKEN`.

### Manual Model Paths (if you already downloaded files)

| Component | Default / Recommended Filename | ComfyUI / LLM Folder | Required |
|---|---|---|---|
| Diffusion UNET | `qwen-image-2.1-UC-int8_convrot.safetensors` *(or `qwen_image_2.1_int8_convrot.safetensors`)* | `ComfyUI/models/diffusion_models/` (or `models/unet/`) | Yes |
| Text / Vision Encoder | `qwen3vl_8b_w4a8.safetensors` *(8 GB+)* or `qwen3vl_8b_int8_convrot.safetensors` *(12 GB+)* | `ComfyUI/models/text_encoders/` (or `models/clip/`) | Yes |
| VAE | `qwen_image_2.1_vae_bf16.safetensors` | `ComfyUI/models/vae/` | Yes |
| Upscaler | `4x-UltraSharp.pth` | `ComfyUI/models/upscale_models/` | Optional (Lanczos needs no file) |
| LLM Sidecar Model | `Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf` | `llm/models/` | Optional (Auto-enhance & Studio AI) |
| LLM Vision MMProj | `mmproj-F16.gguf` | `llm/models/` | Optional (Required for LLM Vision) |

### Optional ComfyUI & LLM Sidecar (`llama.cpp`)

If you didn't link existing folders during setup, open **Settings → Engines** to install them in 1 click:
- **Install ComfyUI:** downloads the pinned verified ComfyUI release (`v0.47.0`), auto-detects your NVIDIA GPU/driver, and selects the optimal PyTorch wheel (`cu130`, `cu128`, `cu124`, or `cpu`).
- **Install llama.cpp:** downloads the `llama-server.exe` Windows release (`cuda-12.4` or `cpu`) into your `llm/` folder. NoFrame Studio also works without the LLM sidecar in manual prompt mode.

### Optional Smart Magic Wand (`SAM 2.1 ONNX`)

For AI object selection with Magic Wand (`W`), download **SAM 2.1 Hiera Tiny** (`~148 MB`) or **SAM 2.1 Hiera Base+** (`~327 MB`) directly from **Settings → Models → Tools**. Both run strictly on **CPU** (`0 MB` GPU VRAM) and fall back to the built-in Color Wand Web Worker if not installed or set to `Off`.

---

## 5. Verify & Load Starter Demo Pack

1. Check **Environment Check** in **Settings → Advanced**: click **Re-check** once ComfyUI is online to confirm all models and native `Qwen 2.1` nodes (`TextEncodeQwenImage21`, `QwenImage21Cache`).
2. New installations start with empty `pills.json` and `sliders.json`. To load 3 sample Prompt Pills and 2 Modifier Sliders right away, go to **Studio → Export / Import** and click **Load Starter Demo Pack**.

---

## 6. Updating & Uninstalling

### Updating an Existing Installation

1. Quit NoFrame Studio from the system tray (**Quit**).
2. **Windows Installer:** run the newer **`NoFrameStudio-Setup-<version>.exe`** over the same installation folder (preserves `app_config.json`, `ui_settings_v2.json`, `pills.json`, `sliders.json`, `history/`, and `models/`).
3. **Source / Git:** run **`update.bat`** (pulls clean git updates when `.git` is present and updates `.venv` packages from `requirements.txt`).
4. Start the studio and press **`Ctrl+Shift+R`** in the browser.

### Uninstalling (Windows Installer)

1. Quit NoFrame Studio from the system tray (**Quit** — the uninstaller checks the running tray mutex and prevents uninstall while active).
2. Open **Windows Settings → Apps → Installed apps** and uninstall **NoFrame Studio**.
3. After uninstalling the application files, a **Remove NoFrame Studio Data** dialog lets you optionally delete (all unchecked by default):
   - settings, pills & sliders (`app_config.json`, `pills.json`, `sliders.json`);
   - local AI engines & models inside the installation folder (`ComfyUI`, `llm`, `models/`; external folders are never touched);
   - generated images & history (`history/`).

---

## 7. Troubleshooting & Reporting Bugs

- **Port `7870` conflict:** If another app uses port `7870`, the tray shows a **Port Conflict** warning and logs the error under **Settings → Engines**. Close the conflicting app or set `FS_PORT` (e.g. `set FS_PORT=7875`) before launching.
- **Missing Qwen 2.1 nodes:** Update ComfyUI to `0.43+` so `TextEncodeQwenImage21` and `QwenImage21Cache` are present.
- **Service fails to start:** Look directly inside the engine card in **Settings → Engines** for the startup error, or click **Open Logs** (`logs/ui_log.txt`, `logs/comfy_log.txt`, `logs/llm_log.txt`).
- **Out of VRAM:** Click **Free VRAM** in **Settings → Performance**, lower Resolution in **Edit**, switch **VRAM Profile** to `8 GB · Balanced Offload` or `4–6 GB · Max RAM Offload`, and turn off **Auto-enhance** on 4–6 GB GPUs. After a CUDA allocation error (`AcceleratorError`), click **Restart** on ComfyUI in **Settings → Engines** because Dynamic VRAM can stay stuck until restarted. Keep Windows pagefile set to **System Managed** with free space on `C:` when offloading on 4–8 GB GPUs.
- **Sharing a bug report:** Click **Copy Diagnostics** in **Settings → Advanced** and paste the report (usernames in local paths and prompt payloads in logs are automatically masked).
