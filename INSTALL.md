# NoFrame Studio — Beta Installation Guide

NoFrame Studio is a local **Windows** image generation and masked editing studio powered by **ComfyUI** and an optional **Qwen3-VL 4B** prompt-enhancing sidecar.

---

## 1. System Requirements

- **OS:** Windows 10 / Windows 11 (64-bit)
- **GPU:** NVIDIA GPU with **8 GB+ VRAM** (12 GB+ recommended for higher resolutions)
- **Python:** Python **3.10+** installed and available in `PATH` (`python` or `py -3`)
- **ComfyUI:** **ComfyUI 0.43+** (or a recent `main` checkout) with native **Qwen Image 2.1** nodes (`TextEncodeQwenImage21` and `QwenImage21Cache` in `comfy_extras/nodes_qwen.py`). Older ComfyUI builds must be updated before launching.

---

## 2. Installation & First Launch

1. Extract or clone NoFrame Studio next to your ComfyUI folder (or anywhere on disk), for example:
   ```text
   D:\AI\
   ├── ComfyUI\         (ComfyUI 0.43+)
   ├── llm\             (optional llama.cpp sidecar)
   └── NoFrameStudio\   (this repository)
   ```
2. Double-click **`setup.bat`**.
   - Creates `.venv` inside the NoFrame Studio folder.
   - Installs lightweight UI/tray/SAM CPU dependencies from `requirements.txt` (does not touch your ComfyUI Python environment or install PyTorch).
   - Creates `app_config.json` from `app_config.example.json` if it does not exist yet.
3. Launch NoFrame Studio via **`start_studio.bat`** (shows startup splash) or **`noframe_studio.vbs`** (silent tray launch).
   - The web UI runs on **`http://127.0.0.1:7870/`** (override via `FS_PORT` if needed).
   - The system tray icon manages **ComfyUI** (`:8188`), **LLM Sidecar** (`:8081`), and **NoFrame UI** (`:7870`).
   - Clicking **Quit** in the tray cleanly stops all child services.

---

## 3. First-Time Configuration (`Settings` Tab)

1. Open **`Settings`** in the top navigation bar (or click **Services & Paths** / **Models & Setup** in the first-run onboarding banner).
2. Under **Paths & Endpoints**, set or **Browse** your `ComfyUI Directory` (and `LLM Sidecar Directory` if used).
   - ComfyUI Python is auto-detected (`python_embeded\python.exe`, `.venv`, `venv`). If you use a custom Python environment, expand **Advanced Launch Options** and set `ComfyUI Python`.
3. Select the **VRAM Profile** matching your GPU:
   - `8 GB · Low VRAM` (`--cache-none --disable-cuda-malloc --disable-async-offload --reserve-vram 2.5`, LLM `-ngl 6`)
   - `12 GB · Balanced` (`--reserve-vram 1.5`, LLM `-ngl 16`)
   - `16+ GB · Full Speed` (no VRAM cap flags, LLM `-ngl 99`)
   - `Custom` (uses your `Extra ComfyUI Args`)
4. Click **Save Config** and start/restart ComfyUI from **Services & GPU**.

---

## 4. Installing Models (Recommended: 1-Click in `Settings → Models & Setup`)

You do **not** need to place files manually unless you already have them:

1. Open **Settings → Models & Setup**.
2. Click **Download** next to each required slot (**Diffusion UNET**, **Text / Vision Encoder**, **VAE**) and optional slots (**Upscaler**, **LLM**, **SAM 2.1**).
   - Downloads support **Pause / Resume** (`.part` files), verify HuggingFace **`X-Linked-Etag` SHA256** integrity automatically, and can be deleted cleanly from the UI.
   - If you hit HuggingFace rate limits (HTTP 429) or use gated repos, set the `HF_TOKEN` (or `HUGGINGFACE_HUB_TOKEN`) environment variable before launching.

### Manual Model Paths (if you already downloaded files)

| Component | Default / Recommended Filename | ComfyUI / LLM Folder | Required |
|---|---|---|---|
| Diffusion UNET | `qwen-image-2.1-UC-int8_convrot.safetensors` *(or `qwen_image_2.1_int8_convrot.safetensors`)* | `ComfyUI/models/diffusion_models/` (or `models/unet/`) | Yes |
| Text / Vision Encoder | `qwen3vl_8b_w4a8.safetensors` *(8 GB+)* or `qwen3vl_8b_int8_convrot.safetensors` *(12 GB+)* | `ComfyUI/models/text_encoders/` (or `models/clip/`) | Yes |
| VAE | `qwen_image_2.1_vae_bf16.safetensors` | `ComfyUI/models/vae/` | Yes |
| Upscaler | `4x-UltraSharp.pth` | `ComfyUI/models/upscale_models/` | Optional (Lanczos needs no file) |
| LLM Sidecar Model | `Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf` | `llm/models/` | Optional (Auto-enhance & Studio AI) |
| LLM Vision MMProj | `mmproj-F16.gguf` | `llm/models/` | Optional (Required for LLM Vision) |

### Optional LLM Sidecar (`llama.cpp`)

NoFrame Studio works without the LLM sidecar in manual prompt mode. To enable **Auto-enhance**, **Enhance Prompt**, and **Studio AI Complete**, place `llama.cpp` (`llama-server.exe` + CUDA/CPU DLLs) in your `llm/` folder alongside the GGUF models above.

### Optional Smart Magic Wand (`SAM 2.1 ONNX`)

For AI object selection with Magic Wand (`W`), download **SAM 2.1 Hiera Tiny** (`~148 MB`) or **SAM 2.1 Hiera Base+** (`~327 MB`) directly from **Settings → Models & Setup → Smart Magic Wand · SAM 2.1**. Both run strictly on **CPU** (`0 MB` GPU VRAM) and fall back to the built-in Color Wand Web Worker if not installed or set to `Off`.

---

## 5. Verify & Load Starter Demo Pack

1. Check **Environment Check** in **Settings → Services & GPU**: click **Re-check** once ComfyUI is online to confirm all models and native `Qwen 2.1` nodes (`TextEncodeQwenImage21`, `QwenImage21Cache`).
2. New installations start with empty `pills.json` and `sliders.json`. To load 3 sample Prompt Pills and 2 Modifier Sliders right away, go to **Studio → Export / Import** and click **Load Starter Demo Pack**.

---

## 6. Updating an Existing Installation

1. Quit NoFrame Studio from the system tray.
2. Run **`update.bat`** (pulls clean git updates when available and runs `pip install -r requirements.txt` without overwriting `app_config.json`, `ui_settings_v2.json`, `pills.json`, `sliders.json`, `history/`, or `models/`).
3. Start the studio and press **`Ctrl+Shift+R`** in the browser.

---

## 7. Troubleshooting & Reporting Bugs

- **Port `7870` conflict:** If another app uses port `7870`, the tray shows a **Port Conflict** warning and logs the error under **Settings → Services & GPU**. Close the conflicting app or set `FS_PORT` (e.g. `set FS_PORT=7875`) before launching.
- **Missing Qwen 2.1 nodes:** Update ComfyUI to `0.43+` so `TextEncodeQwenImage21` and `QwenImage21Cache` are present.
- **Service fails to start:** Look directly below the service row in **Settings → Services & GPU** for the startup error, or click **Open Logs** (`logs/ui_log.txt`, `logs/comfy_log.txt`, `logs/llm_log.txt`).
- **Out of VRAM:** Click **Free VRAM** in Settings, lower Resolution in **Qwen Edit**, or switch **VRAM Profile** to `8 GB · Low VRAM`.
- **Sharing a bug report:** Click **Copy Diagnostics** in **Settings → Services & GPU** and paste the report (usernames in local paths and prompt payloads in logs are automatically masked).
