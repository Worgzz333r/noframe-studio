# AGENTS.md — інструкція для AI-агентів у проєкті NoFrame Studio

Локальний генератор і редактор зображень (**NoFrame Studio**) на базі **FastAPI + Vanilla HTML/CSS/JS** (`:7870`), **ComfyUI** (`:8188`) та **Qwen3-VL 4B sidecar** (`:8081`).
Старий Gradio-білд архівовано в гілці `legacy/gradio`; у `main` Gradio відсутній повністю.

---

## 1. Карта проєкту

| Шлях | Призначення |
|---|---|
| `app_comfy.py` | Entrypoint Uvicorn на `127.0.0.1:7870` (`FS_PORT`), UTF-8 stdout/stderr, перевірка зайнятості порту, `_HealthAccessFilter`, `register_uvicorn_server()`, tray mutex/Windows Job guard (`FS_ALLOW_NO_TRAY=1` для dev/тестів) |
| `fs_tray.py` | Системний трей (власник Windows Job `NoFrameStudioJob` + локальний IPC `FS_TRAY_PORT`/`FS_TRAY_TOKEN` у `%LOCALAPPDATA%\NoFrameStudio\tray_ipc.json`, graceful UI shutdown перед `TerminateProcess`) |
| `NoFrameStudio.exe` / `launcher/` | Нативний Win32 лаунчер (`NoFrameStudio.c`, `longPathAware` маніфест) |
| `fs/core/config.py` | `ROOT_DIR`, `app_config.json` (`reload_config` + атомарний запис, `sam_variant`, `sanitized_subprocess_env()`, блоклист префіксів `comfy_extra_args`), `ui_settings_v2.json` |
| `fs/core/comfy.py` | ComfyUI HTTP/WS клієнт (`submit_prompt`, `get_history`, `get_comfy_queue`, `comfy_ws_url`, `NODE_PHASES`), `llm_auth_headers()`, `build_llm_server_cmd()`, VRAM без `torch`, `free_vram()`, `list_loras()`, `fit_dimensions()` (за площею, кратність 32), `build_qwen_workflow()`, `build_flux2_klein_workflow()`, `build_z_image_workflow()` |
| `fs/core/enhancer.py` | Qwen3-VL 4B sidecar клієнт (`-c 6144` на 4gb / `-c 8192` на 8gb+, `LLAMA_API_KEY`, `--no-webui --no-slots --no-cors-credentials`), `build_enhancer_system_prompt`, `enhancer_mode`, `enhance_prompt`, `complete_pill`, `complete_slider`, `apply_pills`, `apply_sliders`, `slider_uc` |
| `fs/core/env_installer.py` | Інспектор та інсталятор/апдейтер середовищ ComfyUI і `llama.cpp` (з `curl.exe` + 3xx валідацією + rollback папки при збої) |
| `fs/core/models_manager.py` | Сканер локальних моделей, каталог HF/ModelScope із докачкою (`.part`), перевіркою `X-Linked-Etag`/каталожного SHA256, `HF_TOKEN`, видаленням моделей та завантаженням SAM 2.1 |
| `fs/data/model_catalog.json` | Каталог сімейств `qwen21` / `flux2_klein` / `z_image_turbo` / `qwen3vl_enhancer` / `tools` із перевіреними SHA256-хешами |
| `fs/core/sam_wand.py` | CPU ONNX SAM 2.1 (`Base+` / `Tiny`) для Smart Magic Wand (`encode_image` + `segment_point`/`segment_prompt`, 0 МБ GPU VRAM) |
| `fs/core/pipeline.py` | `validate_mask_dimensions`, `mask_to_binary`, `resolve_inputs`, `prepare_masked_qwen_crop`, `apply_crop_stitch` (OpenCV alignment + LAB + Laplacian blend), `enhance_edit_prompt`, `prepare_and_submit`, `check_and_finish`, `build_regenerate_spec` |
| `fs/core/queue.py` | Двошарова персистентна черга `JobQueue` (`fs_jobs.json`, depth=1 у ComfyUI, WS-прогрес + HTTP fallback, чесна пауза, `stop_all` скидає `paused`, crash recovery з requeue) |
| `fs/core/history.py` | `history.jsonl` (міграція `id`/`bookmarked`/`source_gen_id`), `Keep last N` із захистом закладок і спільних файлів, ліниві WebP-мініатюри, `scan_orphans`/`import_orphans`, `cleanup_temp_and_logs` |
| `fs/core/pills.py` | CRUD `pills.json` (без ліміту кількості, `RLock` + атомарний запис) |
| `fs/core/sliders.py` | CRUD `sliders.json` (словникова адресація `{id: val}`, `RLock` + атомарний запис) |
| `fs/prompts/*.txt` | Системні промпти Qwen3-VL 4B (`qwen_pill_prompt.txt`, `qwen_pill_complete_prompt.txt`, `qwen_slider_complete_prompt.txt`) |
| `fs/api/app.py` | FastAPI app, Host/Origin CSRF middleware, `POST /api/internal/shutdown`, thread-safe `broadcast_event()` (`call_soon_threadsafe`), SSE `/api/events`, легкий `lifespan` (<50 мс) |
| `fs/api/routes_*.py` | `routes_edit.py`, `routes_env.py`, `routes_library.py`, `routes_models.py`, `routes_studio.py`, `routes_system.py` |
| `frontend/index.html` | Чиста розмітка 4 вкладок + модалки + Queue Pill/Drawer (0 inline `onclick`, 0 зовнішніх CDN) |
| `frontend/css/*.css` | `tokens.css`, `components.css`, `canvas.css`, `pages.css`, `fonts.css`, `tailwind.min.css` |
| `frontend/js/*.js` | Нативні ES-модулі: `main.js`, `state.js`, `api.js`, `dom.js`, `i18n.js`, `prompt.js`, `setup.js`, `canvas.js`, `wand_algo.js`, `wand_worker.js`, `edit.js`, `queue.js`, `library.js`, `viewer.js`, `studio.js`, `settings.js` |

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

**Реалізуй спільну поведінку через дані та наявні компоненти.** Для однотипних станів, дій і переходів використовуй одне правило для всіх підтримуваних елементів. У Models визначай наявність файлів, стан завантаження й доступні варіанти за інвентарем і каталогом. Перевіряй логіку на кількох типах моделей, зокрема коли елемент відсутній, встановлений або завантажується.

1. **`tailwind.min.css` — це статичний зріз без JIT-компілятора:**
   - **НЕ використовуй** у `frontend/index.html` або в JS нові arbitrary/opacity Tailwind-класи на кшталт `hover:bg-white/[0.06]`, `bg-[var(--fs-card)]/95`, `border-amber-400/25` тощо — їх немає у `frontend/css/tailwind.min.css`, і стилі просто не застосуються.
   - Усі нові візуальні стани, кольори, бейджі, ховери й анімації пиши звичайним CSS у `frontend/css/components.css` або `frontend/css/pages.css` через змінні `var(--fs-*)` з `tokens.css`.
2. **Синхронізація пігулок/слайдерів із `Final Prompt` (`frontend/js/edit.js` та `fs/core/enhancer.py`):**
   - `prompt.js` зберігає базовий текст окремо від `Final Prompt` з автоматично доданими фразами. При зміні модифікатора `syncAddonsInFinalPrompt()` збирає текст заново з відомої бази.
   - Після правки всередині автоматичного суфікса редактор зберігає неоднозначний текст як авторський. Старі записи без `base_prompt` також зберігаються дослівно. Збіг із каталогом не дає підстав вирізати фразу.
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

### Альтернативні локальні генератори зображень (дослідження для v0.2)

Після робіт Beta 3 над першим запуском порівняти інші генератори з **Qwen Image 2.1 UC INT8, 25 кроків** на RTX 5060 8 ГБ. У локальному прогоні Beta 2 перехід до 40 кроків виправив один напис із двох і збільшив медіанний час з 50,4 до 70,8 с. Official INT8 на 25 кроках дав близькі результати до UC. Для повтору є [галерея 24 рендерів](../noframe-quality-beta2/gallery.html) у локальній робочій папці.

1. **FLUX.3 Image Klein Distilled — перший кандидат для генерації й фоторедагування.** Почати з INT8 ConvRot, для якого BFL вказує підтримку карт на 8 ГБ. NVFP4 перевірити окремо на RTX 50 за швидкістю та використанням пам’яті. Нативна підтримка з’явилася в ComfyUI v0.41.0. Наш v0.47.0 новіший, а сумісність конкретного шаблону й локальних залежностей треба підтвердити прогоном. Ваги INT8 генератора, енкодера та VAE займають разом близько 11 ГБ на диску. Рекомендований BFL INT8-модуль розширення промпта додає 9,8 ГБ. Для контрольного прогону можна подати готовий детальний опис і виміряти генерацію окремо від роботи цього модуля. [Ваги та workflow BFL](https://huggingface.co/black-forest-labs/flux-3-image-klein-comfy) · [Історія версій ComfyUI](https://docs.comfy.org/changelog)
2. **FLUX.2 Klein 4B Distilled NVFP4 — кандидат на швидкий режим генерації й редагування.** Є офіційна збірка під Apache 2.0. У картці BFL наведено близько 13 ГБ VRAM для Klein 4B, тому на RTX 5060 окремо перевірити, як квантований workflow працює з вивантаженням у RAM і чи зберігає перевагу в часі. [Картка NVFP4](https://huggingface.co/black-forest-labs/FLUX.2-klein-4b-nvfp4)
3. **Z-Image-Turbo — кандидат для генерації з тексту.** Оцінювати портрети й сцени, якщо є потреба в окремому швидкому режимі. Стандартний шаблон ComfyUI описано для 16 ГБ, тому для нашої карти спочатку перевірити меншу точність або вивантаження в RAM. [Шаблон ComfyUI](https://docs.comfy.org/tutorials/image/z-image/z-image-turbo)

**Перший прогін.** Ізольований ComfyUI з офіційним шаблоном. Повторити портрет і «Кав’ярня №7» на 1024 × 1024. Додати щонайменше два реальні фото для локальної правки, наприклад перефарбувати одяг та прибрати дрібний дефект. Використати однакові джерела й кілька фіксованих сідів на задачу, рекомендовані параметри кожної моделі та зберегти фактичний промпт. Для правок із маскою порівняти результат моделі до композиції, результат після композиції Studio та окремий inpainting workflow, якщо він доступний. Рамки FLUX.3 задають розташування, а точне збереження пікселів за їх межами треба оцінювати окремо.

**Рішення про інтеграцію.** Порівняти виконання інструкції, точність напису, збереження обличчя, фактури й фону, час холодного та повторного рендерів, пікові VRAM/RAM і збої на 8 ГБ. Якщо є відтворювана перевага в конкретному режимі, оцінити окремий workflow, перевірку готовності ваг і відтворення генерацій з Library. Перед публічним додаванням FLUX.3 звірити умови FLUX Kommunity License для способу доставки ваг і сценаріїв використання. [Ліцензія FLUX.3](https://huggingface.co/black-forest-labs/flux-3-image-klein/blob/main/LICENSE.md)

### LaMa для дії «Прибрати» (дослідження для v0.2)

Порівняти LaMa з поточним Qwen Masked Edit на RTX 5060 8 ГБ. LaMa заповнює позначену ділянку за контекстом зображення й працює без текстового промпта. У першому прогоні дати обом підходам однакові фото й маски для трьох задач: подряпина на фактурній поверхні, тонкий дріт і дрібний сторонній предмет.

Оцінити, чи залишилися сліди об’єкта, як продовжується фактура на межі маски, що змінилося за її межами та скільки часу й пам’яті потребує правка. За відтворюваного виграшу оцінити окрему дію «Прибрати» з наявною маскою полотна. [Проєкт LaMa та приклади](https://advimman.github.io/lama-project/)

### Qwen Inpainting ControlNet (безшовна маска на рівні нейромережі)
* **Мета:** справжній нейромережевий inpainting без артефактів і з точним продовженням текстури/патерну шкіри (тон, бруд, піт, засмага, світло) на межі маски замість простого pixel-composite після декодування.
* **Модель:** `Qwen-Image-InstantX-ControlNet-Inpainting` (~2–3 ГБ на диску + додаткова VRAM під час семплінгу; при нестачі VRAM ComfyUI робитиме offload у RAM зі сповільненням ~30–60%).
* **Що треба перевірити й продумати перед впровадженням:**
  1. Сумісність обраного ControlNet із `qwen-image-2.1-UC-Q6_K-int8` та наявність потрібних нод у локальному `ComfyUI/`.
  2. Інтерфейс у `Qwen Edit` / `Advanced Settings`: перемикач режиму маски (`Standard` vs `ControlNet Inpaint`), слайдер сили (`strength`), fallback на стандартний режим, якщо файл ControlNet не встановлено.
  3. Відображення статусу моделі в `Settings` (чи знайдено файл у `ComfyUI/models/controlnet/`).

### VRAM-моніторинг та попередження перед генерацією
* **Мета:** перед стартом генерації оцінювати залишок вільної VRAM і, якщо сторонні процеси займають критичний обсяг на 8 ГБ GPU, показувати м'яке попередження з переліком топ-споживачів VRAM (без примусового закриття чужих програм).
* **Технічна примітка:** на Windows WDDM `nvidia-smi` повертає `[N/A]` для пам'яті окремих процесів, тому для точного списку споживачів варто використовувати Windows PDH (`\GPU Process Memory(*)\Dedicated Usage`).

### План після тестування бети (2026-11-26)
* **[x] Uncensored / Abliterated LLM Sidecar GGUF:** реалізовано у `v0.1.0-beta.1` (`Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf` + `mmproj-F16.gguf`).
* **[x] Переривання `Enhance Prompt` (Cancel / Abort):** кнопка `Cancel Enhance` через `AbortController` у `frontend/js/edit.js` + переривання HTTP-з'єднання до `llama-server` у `fs/core/enhancer.py` та `fs/api/routes_edit.py` (`499`).
* **[x] Magic Wand по контуру (сегментація):** реалізовано **SAM 2.1 Smart Magic Wand** (CPU ONNX, `Base+` / `Tiny`, 0 МБ GPU VRAM) з фолбеком на Color Wand Web Worker.
* **Стабільність результатів Masked Edit:** виправлено композитинг при `Upscale` (спочатку апскейлиться рендер, потім маска накладається на недоторканий оригінал `["10", 0]`), прибрано подвійний композитинг і надмірне роздування маски в `mask_crop`; за потреби додатково перевірити вплив `QwenImage21Cache` (`int8` vs `default`/`off`) на серійні запуски.
* **Подальший backlog (`v0.2`):**
  * Нативний тонкий лаунчер `NoFrameStudio.exe` замість `noframe_studio.vbs` / `start_studio.bat` (Microsoft оголосила VBScript deprecated у Windows 11).
  * Завершити живий smoke-тест чистого інсталу `NoFrameStudio-Setup-0.1.0-beta.1.exe` на чистій Windows-машині.

### Просування бети (`v0.1.0-beta.1`)
* **Демо-відео (20–25 с, 1080p H.264 MP4 + GIF):** згенерувати/взяти чистий `1024×1024` SFW AI-портрет (пальто/куртка на спокійному фоні) → реальний 1-клік **SAM 2.1 Smart Wand** → коротка інструкція → Live Preview (прискорений у 4×) → результат + плавна шторка **Compare**.
* **Чистий smoke-тест інсталятора:** прогнати фінальний `NoFrameStudio-Setup-0.1.0-beta.1.exe` у новій тестовій папці перед публічним анонсом.
* **Хвиля 1:** пост у `r/comfyui` + ComfyUI Discord (`#showcase` / `#tools`) — наперед згадати `GPL-3.0`, GitHub **Build Provenance attestation** і запуск із вихідників через `setup.bat` → зібрати перші Issues → випустити швидкий хотфікс `v0.1.0-beta.2`.
* **Хвиля 2:** `r/StableDiffusion`, Civitai та HuggingFace Discussions біля моделей `Qwen-Image-2.1`.
* **Після перших зірок/релізів:** податися на безкоштовний open-source Code Signing у **SignPath Foundation** (`signpath.org`), щоб прибрати Windows SmartScreen і 3/69 false-positive на VirusTotal без розкриття ПІБ.
