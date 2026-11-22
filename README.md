# NoFrame Studio

Локальний генератор і редактор зображень на базі **Qwen Image 2.1 UC int8** (8 ГБ VRAM):
**FastAPI + Vanilla HTML/CSS/JS** (`:7860`, 100% offline) → **ComfyUI** (`:8188`) → **Qwen3-VL 4B sidecar** (`:8081`).

---

## Архітектура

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

### Структура проєкту

```text
d:\AI\imagegen\
├── app_comfy.py                 # Тонкий Uvicorn entrypoint (127.0.0.1:7860, tray mutex/job guard)
├── fs_tray.py                   # Системний трей (власник Windows Job + локальний IPC для Services і Browse)
├── start_studio.bat             # Основний запуск (startup.html + fs_tray.py)
├── start.bat                    # Запасний прямий запуск UI (FS_ALLOW_NO_TRAY=1)
├── startup.html                 # Екран завантаження з авто-переходом на :7860
├── fs/
│   ├── core/
│   │   ├── config.py            # ROOT_DIR, app_config.json (reload + atomic write), ui_settings_v2.json
│   │   ├── comfy.py             # ComfyUI HTTP/WS хелпери, VRAM без torch, list_loras, build_qwen_workflow, NODE_PHASES
│   │   ├── enhancer.py          # Qwen3-VL 4B клієнт, apply_pills / apply_sliders / slider_uc, autocomplete
│   │   ├── pipeline.py          # Пайплайн: mask_to_binary, crop/stitch, enhance, prepare_and_submit, check_and_finish
│   │   ├── queue.py             # Двошарова черга (fs_jobs.json, depth=1 у ComfyUI, WS + HTTP fallback, recovery)
│   │   ├── history.py           # history.jsonl (міграція id/bookmarked/source_gen_id), Keep last N, lazy WebP thumbs, orphans
│   │   ├── pills.py             # CRUD pills.json (необмежена кількість, RLock + atomic write)
│   │   └── sliders.py           # CRUD sliders.json (словникова адресація {id: val}, RLock + atomic write)
│   ├── api/
│   │   ├── app.py               # FastAPI, Host/Origin CSRF middleware, thread-safe SSE /api/events, static mount
│   │   ├── routes_edit.py       # /api/enhance, /api/generate, /api/models, /api/queue/*, /media/queue/*
│   │   ├── routes_library.py    # /api/library/*, /api/library/{id}/regenerate, /media/history/*, /api/system/orphans/*
│   │   ├── routes_studio.py     # /api/pills/*, /api/sliders/*, /api/pack/export|import
│   │   └── routes_system.py     # /api/system/*, /api/config, /api/ui-settings
│   └── prompts/                 # Системні промпти для Qwen3-VL 4B (enhancer, pills, sliders)
├── frontend/                    # 100% offline UI (0 CDN, 0 build step)
│   ├── index.html               # 4 вкладки + Queue Pill/Drawer + Help/Lightbox/Delete модалки
│   ├── assets/                  # Локальні woff2 шрифти (Inter, Space Grotesk) + лого/іконка
│   ├── css/                     # tokens.css, components.css, canvas.css, pages.css, fonts.css, tailwind.min.css
│   └── js/                      # Нативні ES-модулі: main, state, api, dom, i18n, canvas, edit, queue, library, viewer, studio, settings
├── tests/                       # Автотести: queue, edit API, workflow golden, history v2, studio v2, pills, sliders, snippet_matrix
├── history/                     # Локальна бібліотека генерацій (history.jsonl, out/, raw/, refs/, masks/, thumbs/, queue_staging/)
└── design/                      # Макети та план рефактору (refactor-plan.md)
```

---

## Основні можливості

- **Qwen Edit + Mask Canvas Editor (`frontend/js/canvas.js`):**
  - Brush (`B`), Eraser (`E`), полігональне Lasso (`L`, `Alt+drag` стирає), Magic Wand (`W`, `Alt+click` віднімає, толерантність `1..128`), Invert (`I`).
  - Зум у точку курсора (`wheel`, `1:1`, `+`/`−`, `0`/`Fit`), `Space`/СКМ pan, `MAXSIDE=2560`, Undo/Redo (30 кроків, 1-байтні альфа-зліпки), фулскрін (`Esc`), drag&drop і `Ctrl+V`.
  - Авто-сесія в `IndexedDB` (`noframe_studio_db`): кадр і маска відновлюються після `F5` або рестарту UI.
  - Передача зображення й маски на сервер як **бінарні lossless PNG `Blob`** через `multipart/form-data` — при масковому кропі зовнішні пікселі збігаються **біт-у-біт** (diff = `0`).
- **Двошарова черга (`fs/core/queue.py`):**
  - Очікуючі задачі зберігаються у `fs_jobs.json`, вхідні файли — у `history/queue_staging/{job_id}/`, у ComfyUI одночасно подається не більше **1** задачі.
  - Живий прогрес через WebSocket `/ws?clientId=...` (`NODE_PHASES` + `Sampling step/total`) із прозорим фолбеком на HTTP-полінг.
  - Чесна пауза (`Paused · finishing current`), двоклік-підтвердження `Stop` / `Stop All`, перевпорядкування (`↑`/`↓`), клік по активній або очікуючій задачі завантажує її параметри та картинки в редактор.
  - Відновлення після крашу/рестарту UI разом зі стичем маски (`work_image` у `queue_staging/`).
- **Library & Unified Viewer:** фільтри (`All`, `Bookmarked`, `Model`, `LoRA`), сітка `8x/6x/4x`, infinite scroll, ліниві WebP-мініатюри, `Keep last N` із захистом закладок і спільних файлів, Fullscreen Lightbox + Split Compare (`Pick 2` і `Ref vs Result`), `Load in Editor`, `Regenerate (new seed)`.
- **Studio:** необмежені Prompt Pills (із взаємовиключними групами `group`) і Modifier Sliders (адресація `{id: val}`, drift-lock і negative `uc`), неруйнівне автодоповнення `Complete with Qwen 4B`, Export/Import пакетів (`Merge`/`Replace`).
- **Settings & Tray IPC:** живі статус-піли в хедері, VRAM без `torch`, керування сервісами (`Start`/`Restart`/`Stop`) і нативний `Browse` через локальний IPC трею, `Free VRAM`, `Scan/Import Orphans`, `Save Format (PNG/WebP)`.

---

## Запуск

- **Рекомендовано:** подвійний клік по `start_studio.bat` або `filthy_studios.vbs` (піднімає `fs_tray.py` → `app_comfy.py`, `ComfyUI`, `Qwen3-VL 4B` під єдиним Windows Job).
- **Dev / без трею:**
  ```powershell
  $env:FS_ALLOW_NO_TRAY="1"
  .venv\Scripts\python.exe app_comfy.py
  ```
  Відкрити `http://127.0.0.1:7860/`.

---

## Тести

```powershell
# Юніт- та інтеграційні тести (70 кейсів)
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"

# Матриця сніпетів пігулок і слайдерів (160 комбінацій)
.venv\Scripts\python.exe tests/snippet_matrix.py

# Перевірка синтаксису JS-модулів
Get-ChildItem frontend/js/*.js | ForEach-Object { node --check $_.FullName }
```

> Старий Gradio-білд збережено в окремій гілці `legacy/gradio` для аварійного відкату.
