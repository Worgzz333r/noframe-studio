# NoFrame Studio — Beta Installation Guide

NoFrame Studio is a local image generation and masked editing studio powered by **ComfyUI** and an optional **Qwen3-VL 4B** prompt-enhancing sidecar.

---

## 1. System Requirements

- **OS:** Windows 10 / Windows 11 (64-bit)
- **GPU:** NVIDIA GPU with **8 GB+ VRAM** (12 GB+ recommended for higher resolutions)
- **Python:** Python **3.10+** installed and available in `PATH` (`python` or `py -3`)
- **ComfyUI:** Local ComfyUI installation with native **Qwen Image 2.1** nodes (`TextEncodeQwenImage21`, `QwenImage21Cache`)

---

## 2. Required ComfyUI Models

Place the following files in your ComfyUI `models/` folders (or configure `extra_model_paths.yaml` in ComfyUI):

| Component | Exact Filename | ComfyUI Folder | Required |
|---|---|---|---|
| Diffusion UNET | `qwen-image-2.1-UC-Q6_K-int8.safetensors` | `ComfyUI/models/diffusion_models/` (or `models/unet/`) | Yes |
| Text / Vision Encoder | `qwen3vl_8b_w4a8.safetensors` | `ComfyUI/models/text_encoders/` (or `models/clip/`) | Yes |
| VAE | `qwen_image_2.1_vae_bf16.safetensors` | `ComfyUI/models/vae/` | Yes |
| Upscaler | `4x-UltraSharp.pth` | `ComfyUI/models/upscale_models/` | Optional (only if using `4x-UltraSharp` upscale) |

---

## 3. Optional LLM Sidecar (Prompt Enhancer & Studio Autocomplete)

NoFrame Studio works without the LLM sidecar in manual prompt mode. To enable **Auto-enhance**, **Enhance Prompt**, and **Studio AI Complete**, place `llama.cpp` (`llama-server.exe` + CUDA/CPU DLLs) in a folder (e.g. `..\llm` next to `NoFrameStudio`) with the following model files inside `models/`:

- `llm/llama-server.exe`
- `llm/models/Qwen3-VL-4B-Q4_K_M.gguf`
- `llm/models/mmproj-F16.gguf`

---

## 4. Installation & First Launch

1. Extract or clone NoFrame Studio into a folder, for example:
   ```text
   D:\AI\
   ├── ComfyUI\
   ├── llm\             (optional)
   └── NoFrameStudio\   (this repository)
   ```
2. Double-click **`setup.bat`**.
   - Creates `.venv` inside the NoFrame Studio folder.
   - Installs lightweight UI/tray dependencies from `requirements.txt` (does not touch your ComfyUI Python environment or install PyTorch).
   - Creates `app_config.json` from `app_config.example.json` if it does not exist yet.
3. Launch NoFrame Studio via **`start_studio.bat`** (shows startup status splash) or **`noframe_studio.vbs`** (silent tray launch).
   - The system tray icon manages **ComfyUI** (`:8188`), **LLM Sidecar** (`:8081`), and **NoFrame UI** (`:7860`).
   - Closing/quitting from the tray cleanly stops all child services.

---

## 5. First-Time Configuration (`Settings` Tab)

1. Open **`Settings`** in the top navigation bar.
2. Under **Paths & Endpoints**, set or **Browse** your `ComfyUI Directory` (and `LLM Sidecar Directory` if used).
   - ComfyUI Python is auto-detected (`python_embeded\python.exe`, `.venv`, `venv`). If you use a custom Python environment, expand **Advanced Launch Options** and set `ComfyUI Python`.
3. Select the **VRAM Profile** matching your GPU:
   - `8 GB · Low VRAM` (`--cache-none --disable-cuda-malloc --disable-async-offload --reserve-vram 2.5`, LLM `-ngl 6`)
   - `12 GB · Balanced` (`--reserve-vram 1.5`, LLM `-ngl 16`)
   - `16+ GB · Full Speed` (no VRAM cap flags, LLM `-ngl 99`)
   - `Custom` (uses your `Extra ComfyUI Args`)
4. Click **Save Config** and restart ComfyUI / LLM if they were already running.
5. Check **Environment Check** in **Settings -> Services & GPU**:
   - Click **Re-check** once ComfyUI is online to verify models and native `Qwen 2.1` nodes.

---

## 6. Optional: Load Starter Demo Pack

New installations start with empty `pills.json` and `sliders.json`. If you want ready-made neutral examples right away:
- Go to **Studio -> Export / Import** (or click **Load Starter Demo Pack** in the empty Pills/Sliders list) to safely merge 3 sample Prompt Pills and 2 Modifier Sliders.

---

## 7. Troubleshooting & Reporting Bugs

- **Service fails to start:** Look directly below the service row in **Settings -> Services & GPU** for the startup error, or click **Open Logs** (`logs/ui_log.txt`, `logs/comfy_log.txt`, `logs/llm_log.txt`).
- **Out of VRAM:** Click **Free VRAM** in Settings, lower Resolution in **Qwen Edit**, or switch **VRAM Profile** to `8 GB · Low VRAM`.
- **Sharing a bug report:** Click **Copy Diagnostics** in **Settings -> Services & GPU** and paste the report (it contains environment checks, sanitized config, and recent log tails).
