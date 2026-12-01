# AGENTS.md — інструкція для AI-агентів у проєкті NoFrame Studio

Локальний генератор і редактор зображень (**NoFrame Studio**) на базі **FastAPI + Vanilla HTML/CSS/JS** (`:7870`), **ComfyUI** (`:8188`) та **Qwen3-VL 4B sidecar** (`:8081`).
Старий Gradio-білд архівовано в гілці `legacy/gradio`; у `main` Gradio відсутній повністю.

---

## 1. Карта проєкту

| Шлях | Призначення |
|---|---|
| `app_comfy.py` | Entrypoint Uvicorn на `127.0.0.1:7870` (`FS_PORT`), UTF-8 stdout/stderr, перевірка зайнятості порту, tray mutex/Windows Job guard (`FS_ALLOW_NO_TRAY=1` для dev/тестів) |
| `fs_tray.py` | Системний трей (власник Windows Job `NoFrameStudioJob` + локальний IPC `FS_TRAY_PORT`/`FS_TRAY_TOKEN` для керування сервісами й діалогу Browse) |
| `fs/core/config.py` | `ROOT_DIR`, `app_config.json` (`reload_config` + атомарний запис, `sam_variant`), `ui_settings_v2.json` |
| `fs/core/comfy.py` | ComfyUI HTTP/WS клієнт (`submit_prompt`, `get_history`, `get_comfy_queue`, `comfy_ws_url`, `NODE_PHASES`), VRAM без `torch`, `free_vram()`, `list_loras()`, `fit_dimensions()` (за площею, кратність 32), `build_qwen_workflow()` (`TextEncodeQwenImage21` + `QwenImage21Cache`) |
| `fs/core/enhancer.py` | Qwen3-VL 4B sidecar клієнт (`-c 8192`), `build_enhancer_system_prompt`, `enhancer_mode` (`strict`/`balanced`/`rich`), `enhance_prompt`, `complete_pill`, `complete_slider`, `apply_pills`, `apply_sliders`, `slider_uc` |
| `fs/core/models_manager.py` | Сканер локальних моделей, каталог HF із докачкою (`.part`), перевіркою `X-Linked-Etag` SHA256, `HF_TOKEN`, видаленням моделей та завантаженням SAM 2.1 |
| `fs/core/sam_wand.py` | CPU ONNX SAM 2.1 (`Base+` / `Tiny`) для Smart Magic Wand (`encode_image` + `segment_point`/`segment_prompt`, 0 МБ GPU VRAM) |
| `fs/core/pipeline.py` | `validate_mask_dimensions`, `mask_to_binary`, `resolve_inputs`, `prepare_masked_qwen_crop`, `apply_crop_stitch` (OpenCV alignment + LAB + Laplacian blend), `enhance_edit_prompt`, `prepare_and_submit`, `check_and_finish`, `build_regenerate_spec` |
| `fs/core/queue.py` | Двошарова персистентна черга `JobQueue` (`fs_jobs.json`, depth=1 у ComfyUI, WS-прогрес + HTTP fallback, чесна пауза, `stop_all` скидає `paused`, crash recovery) |
| `fs/core/history.py` | `history.jsonl` (міграція `id`/`bookmarked`/`source_gen_id`), `Keep last N` із захистом закладок і спільних файлів, ліниві WebP-мініатюри, `scan_orphans`/`import_orphans`, `cleanup_temp_and_logs` |
| `fs/core/pills.py` | CRUD `pills.json` (без ліміту кількості, `RLock` + атомарний запис) |
| `fs/core/sliders.py` | CRUD `sliders.json` (словникова адресація `{id: val}`, `RLock` + атомарний запис) |
| `fs/prompts/*.txt` | Системні промпти Qwen3-VL 4B (`qwen_pill_prompt.txt`, `qwen_pill_complete_prompt.txt`, `qwen_slider_complete_prompt.txt`) |
| `fs/api/app.py` | FastAPI app, Host/Origin CSRF middleware, thread-safe `broadcast_event()` (`call_soon_threadsafe`), SSE `/api/events`, легкий `lifespan` (<50 мс) |
| `fs/api/routes_*.py` | `routes_edit.py`, `routes_library.py`, `routes_models.py`, `routes_studio.py`, `routes_system.py` |
| `frontend/index.html` | Чиста розмітка 4 вкладок + модалки + Queue Pill/Drawer (0 inline `onclick`, 0 зовнішніх CDN) |
| `frontend/css/*.css` | `tokens.css`, `components.css`, `canvas.css`, `pages.css`, `fonts.css`, `tailwind.min.css` |
| `frontend/js/*.js` | Нативні ES-модулі: `main.js`, `state.js`, `api.js`, `dom.js`, `i18n.js`, `canvas.js`, `wand_algo.js`, `wand_worker.js`, `edit.js`, `queue.js`, `library.js`, `viewer.js`, `studio.js`, `settings.js` |

---

## 2. Критичні інваріанти (НЕ ламати)

1. **Кодування UTF-8 без BOM** для всіх `.py`, `.js`, `.css`, `.html`, `.json`, `.bat` файлів.
2. **100% offline фронтенд:** жодних зовнішніх CDN (шрифтів, Tailwind, іконок); усе живе локально в `frontend/assets/` і `frontend/css/`.
3. **Безпека localhost (`fs/api/app.py`):**
   - `Host ∈ {"127.0.0.1:7870", "localhost:7870"}` (або `FS_PORT`) для всіх запитів.
   - `Origin ∈ {"http://127.0.0.1:7870", "http://localhost:7870"}` (або `FS_PORT`) для всіх `POST`/`PUT`/`DELETE`/`PATCH`.
   - Увесь динамічний HTML у JS екранувати через `esc()` з `frontend/js/dom.js`; обробники кліків — тільки через делегування `data-action` у `main.js` (0 inline `onclick`).
4. **Не блокувати asyncio event loop FastAPI:**
   - Блокуючі HTTP/файлові виклики в `async def` роутах (наприклад `/api/enhance`, `/api/generate`) запускати через `await asyncio.to_thread(...)`.
   - `lifespan` при старті має віддавати керування за <50 мс (`recover_async=True`, очищення логів у фоні, мініатюри генеруються ліниво).
   - Пуш SSE з фонового потоку `JobQueue` іде тільки через thread-safe `broadcast_event()`.
5. **Не імпортувати `torch` у процесі UI:** VRAM читається через ComfyUI `/system_stats` із фолбеком на `nvidia-smi`.
6. **Інваріанти пайплайна і черги:**
   - `canvas.js` експортує **lossless PNG `Blob`** (`exportCanvasBlobs()`); сервер перевіряє `mask.size == image.size` (інакше `400`).
   - `check_and_finish()` перевіряє `entry["status"]["status_str"] == "error"` **до** `outputs` (інакше перервані задачі зависають назавжди).
   - `work_image` для `mask_crop` зберігається в `history/queue_staging/{job_id}/`, а не в `%TEMP%`, щоб пережити рестарт.
   - У ComfyUI одночасно подається не більше **1** задачі; `stop_all()` скидає `paused = False`.
   - `build_qwen_workflow()` і `NODE_PHASES` синхронізовані та покриті golden-тестом `tests/test_workflow.py`.
7. **Три правила пріоритету промптів і референсів:**
   - Порожній канвас + `Ref 2` → `Ref 2` стає базовим кадром, `Ref 3` — першим референсом, маска скидається.
   - `Enhance Prompt` перегенерує з `Prompt` (`Instruction`), якщо `Final Prompt` не редагувався вручну, і бере `Final Prompt`, якщо його правили вручну або коли `Prompt` порожній; передає маску в Qwen VL та ідемпотентно додає пігулки й слайдери.
   - `Generate`: при непорожньому `Final Prompt` або коли обидва поля порожні — `auto_enhance` пропускається.
8. **Захист даних користувача:**
   - `history/` і `history.jsonl` — ніколи не видаляти записи без явного запиту користувача; `bookmarked: true` захищені від ротації `Keep last N`; спільні файли перевіряються перед видаленням; `Regenerate` не підмінює `out` замість відсутнього `ref` (`t2i` з `ref=None` лишається `t2i`, видалений `ref` повертає `409 source_missing`).
   - `state.isDirty` (активна маска або штрих) блокує сліпий `location.reload()` при зміні `build_id` по SSE, показуючи банер-тост.

---

## 3. Відомі пастки при правках UI/UX та логіки (ОБОВ'ЯЗКОВО ЧИТАТИ ПЕРЕД ПРАВКАМИ)

1. **`tailwind.min.css` — це статичний зріз без JIT-компілятора:**
   - **НЕ використовуй** у `frontend/index.html` або в JS нові arbitrary/opacity Tailwind-класи на кшталт `hover:bg-white/[0.06]`, `bg-[var(--fs-card)]/95`, `border-amber-400/25` тощо — їх немає у `frontend/css/tailwind.min.css`, і стилі просто не застосуються.
   - Усі нові візуальні стани, кольори, бейджі, ховери й анімації пиши звичайним CSS у `frontend/css/components.css` або `frontend/css/pages.css` через змінні `var(--fs-*)` з `tokens.css`.
2. **Синхронізація пігулок/слайдерів із `Final Prompt` (`frontend/js/edit.js` та `fs/core/enhancer.py`):**
   - Коли `Final Prompt` (`#final-prompt`) заповнений, вмикання/вимикання пігулок і рух слайдерів у `edit.js` викликають `syncAddonsInFinalPrompt()`, яка спочатку вичищає (`stripAddonsFromText`) усі відомі сніпети пігулок і фрази/lock слайдерів, а потім додає активні (`applyActiveAddonsToText`).
   - На бекенді `enhancer.strip_addons()` обов'язково викликається перед передачею тексту в `Qwen3-VL 4B`, щоб вимкнені пігулки не «запікалися» повторно у відповіді LLM.
   - `enhancer.enhance_prompt()` працює ізольовано лише з базовою інструкцією (системний промпт забороняє фіксувати нецільовий одяг, гладкість/чистоту шкіри, зачіску чи пропорції тіла), а активні пігулки й слайдери завжди додаються детерміновано після LLM через `assemble_prompt()` (`apply_pills()` та `apply_sliders()`).
3. **`Load in Editor` з Library (`applyParamsToEditor` у `frontend/js/edit.js`):**
   - Заповнює обидва поля: `#prompt-input` (`detail.prompt_raw || ''`) і `#final-prompt` (`detail.prompt || ''`, через `preserveFinal: true`) зі скиданням `finalPromptManuallyEdited = false`. Щоб повернутися до перегенерації через `Auto-enhance`, користувач очищає `#final-prompt` кнопкою `Clear`.
4. **Слайдери в Qwen Edit (`frontend/css/components.css` та `frontend/js/edit.js`):**
   - Слайдери в `Advanced Settings` (`#slider-denoise`, `#slider-steps`, `#slider-cfg`, `#slider-lora-s`, `#slider-feather`) мають ліве акцентне заповнення через CSS-змінну `--p` (`updateAdvSliderFill()`), селектор `.slider-box input[type=range]:not(.edit-mod-slider)`.
   - Модифікаторні слайдери `.edit-mod-slider` (біполярні відносно нейтрального значення) **не повинні** мати лівого заповнення.
5. **Акордеони на вкладці Qwen Edit (`frontend/index.html`):**
   - Усі 4 акордеони (`#wrap-pills`, `#wrap-sliders`, `#wrap-refs`, `#wrap-adv`) за замовчуванням у HTML мають бути **згорнутими** (без класів `open` / `open settled`). Чекбокс `Keep style` повністю видалений з проєкту — не повертати його.
6. **Автозаповнення пігулок у Studio (`complete_pill` в `enhancer.py` та `autocompletePillForm` у `studio.js`):**
   - Мова `LABEL` і `TOOLTIP` визначається автоматично: якщо у введених полях є кирилиця → `Ukrainian`, інакше → `English` (`SNIPPET` завжди англійською).
   - У `studio.js` множини `pillTouchedFields` і `pillAiFields` визначають, яке поле є джерелом правди (контекстом) при повторному кліку на `Complete with Qwen 4B`, коли всі поля вже заповнені. Не ламати цю логіку і не блокувати кнопку, коли всі 3 поля заповнені.
7. **Клавіатурні скорочення та модалки (`main.js`, `canvas.js`, `library.js`, `viewer.js`):**
   - Для літерних хоткеїв використовуй фізичний `ev.code` (`KeyB`, `KeyE`, `KeyL`, `KeyW`, `KeyI`, `BracketLeft`, `BracketRight`, `KeyC`, `KeyS`), щоб вони працювали на українській розкладці.
   - Коли відкрита будь-яка модалка (`isConfirmModalOpen()`, `isDeleteModalOpen()`, `state.guideOpen`, `isViewerOpen()`), фонові хоткеї вкладки мають бути повністю заблоковані.
8. **PowerShell і `py_compile`:**
   - У PowerShell нативний `.venv\Scripts\python.exe -m py_compile fs/api/*.py` падає з `[Errno 22] Invalid argument`, бо PowerShell не розгортає `*` для `.exe`. Використовуй `Get-ChildItem` (див. команду нижче).

---

## 4. Верифікація після змін

Перед комітом обов'язково прогнати:

```powershell
# 1. Компіляція Python (через розгортання шляхів у PowerShell)
$pyFiles = @("app_comfy.py", "fs_tray.py") + (Get-ChildItem fs/api/*.py, fs/core/*.py, tests/*.py | ForEach-Object { $_.FullName })
.venv\Scripts\python.exe -m py_compile $pyFiles

# 2. Юніт- та інтеграційні тести
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"

# 3. Матриця сніпетів (160 комбінацій)
.venv\Scripts\python.exe tests/snippet_matrix.py

# 4. Синтаксис усіх JS-модулів
Get-ChildItem frontend/js/*.js, frontend/js/locales/*.js | ForEach-Object { node --check $_.FullName }
```

---

## 5. План / Roadmap

### Qwen Inpainting ControlNet (безшовна маска на рівні нейромережі)
* **Мета:** справжній нейромережевий inpainting без артефактів і з точним продовженням текстури/патерну шкіри (тон, бруд, піт, засмага, світло) на межі маски замість простого pixel-composite після декодування.
* **Модель:** `Qwen-Image-InstantX-ControlNet-Inpainting` (~2–3 ГБ на диску + додаткова VRAM під час семплінгу; при нестачі VRAM ComfyUI робитиме offload у RAM зі сповільненням ~30–60%).
* **Що треба перевірити й продумати перед впровадженням:**
  1. Сумісність обраного ControlNet із `qwen-image-2.1-UC-Q6_K-int8` та наявність потрібних нод у локальному `D:\AI\ComfyUI`.
  2. Інтерфейс у `Qwen Edit` / `Advanced Settings`: перемикач режиму маски (`Standard` vs `ControlNet Inpaint`), слайдер сили (`strength`), fallback на стандартний режим, якщо файл ControlNet не встановлено.
  3. Відображення статусу моделі в `Settings` (чи знайдено файл у `ComfyUI/models/controlnet/`).

### VRAM-моніторинг та попередження перед генерацією
* **Мета:** перед стартом генерації оцінювати залишок вільної VRAM і, якщо сторонні процеси займають критичний обсяг на 8 ГБ GPU, показувати м'яке попередження з переліком топ-споживачів VRAM (без примусового закриття чужих програм).
* **Технічна примітка:** на Windows WDDM `nvidia-smi` повертає `[N/A]` для пам'яті окремих процесів, тому для точного списку споживачів варто використовувати Windows PDH (`\GPU Process Memory(*)\Dedicated Usage`).

### План після тестування бети (2026-11-26)
* **Uncensored / Abliterated LLM Sidecar GGUF:** замінити стоковий `Qwen3-VL-4B-Q4_K_M.gguf` на abliterated-збірку (наприклад `Huihui-Qwen3-VL-4B-Instruct-abliterated` + сумісний `mmproj`) через `Settings → Advanced Launch Options → LLM Model` (короткий текст помилки відмови в `fs/core/enhancer.py` вже зроблено).
* **[x] Переривання `Enhance Prompt` (Cancel / Abort):** кнопка `Cancel Enhance` через `AbortController` у `frontend/js/edit.js` + переривання HTTP-з'єднання до `llama-server` у `fs/core/enhancer.py` та `fs/api/routes_edit.py` (`499`).
* **Magic Wand по контуру (edge-aware / сегментація):** поточний Wand робить лише колірний flood-fill і криво виділяє складні межі; дослідити edge-aware бар'єр (градієнт/контраст) або легку клік-сегментацію (GrabCut / MobileSAM).
* **Стабільність результатів Masked Edit:** виправлено композитинг при `Upscale` (спочатку апскейлиться рендер, потім маска накладається на недоторканий оригінал `["10", 0]`), прибрано подвійний композитинг і надмірне роздування маски в `mask_crop`; за потреби додатково перевірити вплив `QwenImage21Cache` (`int8` vs `default`/`off`) на серійні запуски.
* **Дотестити наступного разу (залишок чеклиста бети):**
  * [x] генерація без LLM Sidecar (`Stop` sidecar + вимкнений `Auto-enhance`);
  * [x] `Library` (`Bookmark`, `Load in Editor`, `Regenerate`);
  * чистий smoke-тест у новій теці без `.venv` та конфігів (`setup.bat` автоматично перевірено; лишився опціональний живий запуск `start_studio.bat` → `Environment Check` → `Load Starter Demo Pack` → 1 генерація → `Quit`).
