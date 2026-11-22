# NoFrame Studio — План рефактору v3 (Direct Clean Cut): Gradio → FastAPI + Vanilla HTML/CSS/JS

> [!IMPORTANT]
> **Фінальна версія плану (v3.1)** після технічного рев'ю v1/v2, UX-аудиту та архітектурного аналізу реального кодом `d:\AI\imagegen\`.
> Головний принцип: **фіксуємо старий робочий Gradio-білд в окремій гілці `legacy/gradio`, а в `main` одразу піднімаємо чистий FastAPI + новий фронтенд на `:7860` і поступово, модуль за модулем, рефакторимо й підключаємо бекенд-логіку** (від простого до складного: `System/Settings` → `Studio` → `Library` → `Qwen Edit & Queue`).

---

## 1. Детальний аналіз: на що переходимо і чому саме так

### 1.1 Вибір стеку (і чому інші варіанти відкинуті)

| Шар | На що переходимо | Чому це найкращий вибір для NoFrame Studio | Чому відкинуті альтернативи |
|---|---|---|---|
| **Backend HTTP & Realtime** | **FastAPI + Uvicorn + SSE (`/api/events`)** | Вже встановлені у `.venv` (`fastapi 0.162`, `uvicorn 0.54`). Звичайні `def` роути автоматично виконуються у threadpool (не блокують event loop), а один `async def` роут віддає SSE-потік у браузер з авто-реконектом `EventSource`. | **Gradio 6:** ~3100 рядків костилів (`POOL_SIZE=32`, `_HEAD_P1/_HEAD_P2`, приховані текстові поля-тригери).<br>**Двосторонній WebSocket браузер↔FastAPI:** зайва складність, бо від клієнта йдуть звичайні REST/Multipart-запити, а потік подій односторонній (сервер → браузер). |
| **Зв'язок із ComfyUI** | **HTTP (`/prompt`, `/history`, `/free`) + `websocket-client` (`/ws?clientId=...`)** | Спільний `client_id` у `POST /prompt` і `ws://127.0.0.1:8188/ws` дає точний живий прогрес семплінгу (`value/max`) і поточний `node_id` без сліпого парсингу логів. Якщо WS відпав — прозорий фолбек на полінг `/history/{prompt_id}`. | **Тільки полінг `/queue` + лог-файл:** крихке, залежить від формату stdout ComfyUI, не дає фаз виконання графа. |
| **Frontend JS** | **Нативні ES-модулі (`type="module"`) + Vanilla JS + централізований `state.js` + делегування `data-action`** | **0 кроків збірки JS**, немає Node.js / Vite / npm-залежностей. Модулі ізольовані (немає 168 глобальних функцій у `window`), правка файлу діє одразу по `Ctrl+Shift+R`. | **React / Vue / Svelte + Vite:** вимагають постійного `npm run build` або dev-сервера Node.js; ускладнюють автономний запуск через `start_studio.bat`.<br>**Монолітний скрипт із мокапа (`onclick="..."`):** неможливо підтримувати, вразливий до XSS при `innerHTML` промптів. |
| **CSS & Шрифти** | **Один CSS-стек на базі `--fs-*` токенів (`tokens.css` + `components.css` + `pages.css` + `canvas.css`) + мінімальний статичний `utilities.css`** (або одноразово згенерований Tailwind CLI без JIT-скрипта) + локальні `woff2` (`Inter`, `Space Grotesk`) | **100% offline**. Видаляється зовнішній `tailwindcss.min.js` CDN і Google Fonts CDN. Немає війни специфічності між Tailwind і `#id !important`. | **CDN Tailwind JIT у рантаймі:** ламає UI без інтернету, дає миготіння (FOUC) при старті. |
| **Канвас масок** | **Перенесення бойового ядра з `mask_canvas.py` у `frontend/js/canvas.js` + додавання Magic Wand та Invert** | У `mask_canvas.py` (рядки 113–236) **вже написаний і протестований за `TEST_PLAN.md`** код пензля, гумки, полігонального ласо із заливкою, зуму в точку курсора, `MAXSIDE=2560`, Undo/Redo на 30 кроків і хоткеїв `B/E/L/[/]/Space`. Ми замінюємо лише `toDataURL('image/jpeg', 0.93)` на бінарний `canvas.toBlob(..., 'image/png')` для `FormData`. | **Переписування канваса з мокапа:** у мокапі ласо зламане (малює крапки замість полігону), підсвітка інструментів залипає, немає перевіреного `MAXSIDE`. |

---

### 1.2 Чому гілка `legacy/gradio` + чистий перехід у `main` кращі за гібридний `/legacy`
1. **Чистота коду з першого дня:** ми не тримаємо два фреймворки в одному процесі, не пишемо тимчасових шимів і не тягнемо легасі-костилі в новий код. Старий Gradio-білд назавжди збережений у гілці `legacy/gradio` (перемикання за 2 секунди через `git checkout legacy/gradio`).
2. **Видимий результат із першої години:** ми одразу запускаємо новий FastAPI + чистий фронтенд на `:7860` (сумісно з `fs_tray.py` та `start_studio.bat`) і поступово «оживляємо» вкладку за вкладкою, рефакторячи відповідні модулі в `fs/core/`.
3. **100% зворотна сумісність даних на диску:** оскільки папка `history/`, `pills.json` і `sliders.json` спільні (не трекаються або живуть на диску), нові поля в `history.jsonl` (`id`, `bookmarked`, `source_gen_id`) лише **додаються поруч зі старими**, а новий UI зберігає свої налаштування в `ui_settings_v2.json` (не затираючи старий `ui_settings.json`). Навіть якщо перемкнутися назад на гілку `legacy/gradio` — усе працюватиме без жодної помилки.

---

### 1.3 Виправлення архітектурних і UX-проблем (за результатами рев'ю та аудиту макета)

1. **Компонування вкладки `Qwen Edit` (промпт і `Generate` завжди на першому екрані):**
   - Обмежуємо висоту робочої зони канваса/результату через `clamp(380px, 50vh, 580px)`, а кнопку `Generate with Qwen` + `Enhance Prompt` тримаємо у видимій зоні без примусового скролу на `1440×900`.
   - Під `Result Preview` прибираємо суперечливий стан (ніяких `Ready · 4.2s` + `Used seed` при порожньому плейсхолдері). Вводимо чітку матрицю станів: `idle` → `enhancing` → `queued` → `running (phase + %)` → `done` / `error`.
   - Слоти референсів явно підписуємо **`Ref 2`** та **`Ref 3`**.
2. **Пігулка черги (`Queue Pill`) ніколи не перекриває кнопки:**
   - Розміщуємо плаваючу пігулку **внизу по центру (або зліва)** + додаємо глобальний `padding-bottom: 76px` усім вкладкам. Кнопки `Generate with Qwen`, `Load in Editor` і `↺ Regenerate` (які стоять справа) залишаються 100% відкритими на `1440px` і `1024px`.
3. **Чесна семантика двошарової черги (`fs/core/queue.py`):**
   - Уся черга очікування живе в локальному `fs_jobs.json`, а в ComfyUI одночасно відправляється **не більше 1 задачі** (глибина 1).
   - **Пауза (`Pause Queue`):** чесно ставить на паузу подачу *наступних* задач. Якщо задача вже рендериться в ComfyUI — статус показує `Paused · finishing current job (68%)`, і прогрес-бар продовжує рухатися до завершення поточного прогону.
   - **Зупинка (`Stop`):** викликає `/interrupt` у ComfyUI (з підтвердженням) і коректно чистить активну задачу без зависання у вічному `running`.
4. **Безпечна міграція історії та `Keep last N`:**
   - При першому старті одноразова міграція додає кожному запису в `history.jsonl` стабільний `id` (`gen_0001`.. або `ts_hash`), поле `bookmarked: false` і зберігає `history.jsonl.bak`.
   - Початковий `history_limit` автоматично виставляється як **`max(100, current_records_count)`** (або `0 = Unlimited`), щоб при першому запуску **не видалився жоден із 229+ існуючих записів користувача**.
   - Закладки (`bookmarked: true`) ніколи не видаляються ротацією і не зменшують ліміт звичайних записів. Спільні `ref`-файли перевіряються за посиланнями інших записів перед видаленням з диска.
5. **Коректне відновлення «сиріт» (`Orphan Recovery`) з урахуванням `mask_crop`:**
   - Задачі, які були відправлені нашим UI до рестарту, зберігають повний контекст (`crop_ctx`, `work_image_path`, `prompt_raw`, `params`) у `fs_jobs.json`. При старті вони відновлюються через `pipeline.finish(ctx)` **разом із масковим стичем (`_apply_crop_stitch`)**.
   - Ручний `Scan Output` у Settings імпортує тільки повнокадрові результати `qwen_*` (ігноруючи проміжні `qwen_raw_*` та темпові кропи) і **копіює** їх у `history/out/`.
6. **Захист від втрати маски при `build_id` автооновленні:**
   - Якщо при реконекті SSE змінився `build_id` (сервер перезапущено з трею), але на канвасі є намальована маска або незбережена правка (`isDirty === true`), UI **не робить сліпий `location.reload()`**, а показує ненав'язливий тост-банер `UI updated — click to reload` (якщо ж редактор чистий — перезавантажує автоматично, як раніше `fsCheck`).
7. **Мапа фаз прогресу ComfyUI WS:**
   - Оскільки ComfyUI у WS-події `executing` шле тільки `node` (`"1"`, `"20"`, `"21"`, `"22"`, `"42"` тощо), у `fs/core/comfy.py` задається явна таблиця вузлів `build_qwen_workflow`:
     - вузли `1`, `2`, `3`, `3b`, `4` → `"Loading model"`
     - вузли `10..17`, `20`, `25`, `26`, `30..36` → `"Encoding prompt & refs"`
     - вузол `21` (`KSampler`) → `"Sampling {step}/{total}"` (з WS-події `progress`)
     - вузол `22`, `40` → `"Decoding latent"`
     - вузли `41`, `42`, `43` → `"Upscaling"`
     - вузли `23`, `24` → `"Saving result"`
   - Ця таблиця покривається тим самим golden-тестом, що й `build_qwen_workflow()`.
8. **Внутрішні мікро-фічі поточного коду, які обов'язково зберігаються при рефакторі:**
   - **Фонове прибирання темпів і логів (`cleanup_temp_and_logs`):** окремо від ротації бібліотеки (`Keep last N`), при старті сервера обов'язково зберігається очищення `ComfyUI/input/edit_*` (старших за 7 днів) та обрізка `logs/comfy_log.txt` і `logs/ui_log.txt` (якщо > 10 МБ або старші 7 днів), щоб диск не забивався.
   - **Взаємовиключні групи пігулок (`pill.group`):** у `edit.js` та `studio.js` зберігається логіка поля `group` із `pills.json` — увімкнення однієї пігулки з групи автоматично вимикає інші пігулки тієї ж групи (як `auth ↔ film` або драбина `skin`).
   - **Живий розрахунок розміру рендера (`resolution_preview`):** у блоці `Advanced Settings` (та біля вибору роздільності) у реальному часі показується рядок `Source: W × H px → Qwen render: outW × outH px` (з урахуванням `AUTO_MAX_SIDE = 1024`, кратності 16 та фолбеку на розмір `Ref 2`, якщо канвас порожній).
   - **Маска в `POST /api/enhance`:** при натисканні `Enhance Prompt` на бекенд передається не лише базове зображення, а й `mask` (якщо намальована), бо `enhance_prompt(..., mask_path=...)` у `enhancer.py` використовує маску для точного опису зони редагування.
   - **Завантаження задачі з черги (`GET /api/queue/{job_id}`) разом із картинками:** для активних та очікуючих задач у `fs_jobs.json` зберігаються шляхи до вхідних файлів у робочій папці черги (`history/queue_staging/{job_id}/`), тому клік по задачі в черзі відновлює в редакторі не лише промпт і слайдери, а й базове фото, маску та `Ref 2 / Ref 3`.
   - **Авто-сесійний слот кадру і маски (пункт 9 із `TEST_PLAN.md`):** поточний кадр + намальована маска на канвасі автоматично кешуються в `IndexedDB` браузера при кожному штриху, тому випадкове оновлення вкладки (`F5`) або рестарт UI відновлює і фото, і маску без жодної кнопки «Зберегти кадр».
   - **Гард власності трею (`FilthyStudiosTrayMutex` + `FilthyStudiosJob`) та UTF-8 stdout у `app_comfy.py`:** новий `app_comfy.py` обов'язково зберігає реконфігурацію `sys.stdout/stderr` у `utf-8` (інакше редірект у `logs/ui_log.txt` падає на кирилиці в CP1251), перевірку м'ютекса трею (`FS_ALLOW_NO_TRAY=1` для тестів), самоприв'язку до Windows Job `FilthyStudiosJob` та повагу до `FS_STARTUP_BROWSER=1`.
   - **Зняття ліміту `SLIDER_POOL_SIZE = 12` та нова функція `complete_slider()`:** у поточному `sliders.py` зашитий Gradio-ліміт на 12 слайдерів (прибираємо разом із `POOL_SIZE = 32` у `pills.py`), а в `enhancer.py` зараз є лише `complete_pill()`, але **немає `complete_slider()`** — додаємо її та системний промпт `qwen_slider_complete_prompt.txt` для кнопки `Complete with Qwen 4B` у реєстрі слайдерів.
   - **Узгодження `ensure_sidecar()` із `fs_tray.py` (`-c 8192` vs `-c 16384`):** зараз `fs_tray.py` запускає `llama-server.exe` з `-c 8192` і логом у `logs/llm_log.txt`, а `enhancer.ensure_sidecar()` при автостарті спавнить його з `-c 16384` (що з'їдає зайвий VRAM на 8 ГБ карті) і без логу. У `fs/core/enhancer.py` автостарт має йти через IPC трею або з тими самими параметрами (`-c 8192`, `llm_log.txt`).
   - **Три правила пріоритету промптів і референсів (`app_comfy.py` рядки 215–224, 318, 653–677):**
     1. Якщо канвас порожній, а `Ref 2` завантажено — `Ref 2` стає базовим кадром (`image_paths[0]`), а `Ref 3` зсувається на місце першого референса.
     2. Кнопка `Enhance Prompt` бере за основу `Final Prompt` (якщо він уже не порожній), інакше `Prompt`, і одразу дописує в результат активні пігулки й слайдери (`apply_pills`/`apply_sliders` ідемпотентні).
     3. Кнопка `Generate`: якщо `Final Prompt` заповнений — бере його як є (пропускаючи `auto_enhance`); якщо і `Final Prompt`, і `Prompt` порожні — теж пропускає `auto_enhance` (генерація суто за активними пігулками/слайдерами без галюцинацій LLM).
   - **Інструменти `Magic Wand` та `Invert Mask` у `canvas.js`:** у бойовому `mask_canvas.py` є `Brush`, `Eraser`, `Lasso`, але немає `Magic Wand` та `Invert` (вони з'явилися лише в тулбарі нового макета) — дописуємо чесний flood-fill за толерантністю кольору на `base`-канвасі та інверсію альфа-каналу маски поверх ядра `mask_canvas.py`.
   - **Фікс розсинхрону заголовка вікна в `fs_tray.py` (`_focus_ui_window`, рядок 299):** після ребренду в `NoFrame Studio` (`app_comfy.py` має `title="NoFrame Studio — Qwen Edit"`, а мокап — `"NoFrame Studio — Creative Image Suite"`), функція `_focus_ui_window()` у `fs_tray.py` досі шукає `"filthy studios"` у заголовку вікна браузера. Через це після рестарту UI або кліку «Відкрити у браузері» трей не знаходить відкриту вкладку і відкриває дублікат! В Етапі 0 оновлюємо умову в `fs_tray.py` на `("noframe studio" in t or "filthy studios" in t)` та фіксуємо `<title>NoFrame Studio — Qwen Edit</title>` у `frontend/index.html`.
   - **Реконструкція `negative_prompt` (`slider_uc`) та легасі `breast_size` при `Regenerate` і `Load in Editor`:** у `history.jsonl` поле `prompt` вже містить позитивні фрази пігулок і слайдерів, але **`negative_prompt` у JSONL не зберігається**. Тому `POST /api/library/{id}/regenerate` має читати `params["sliders"]` (а для старих записів до 18.11 — мапити `params["breast_size"]` на пресет-слайдер за збігом ключів `BSIZE_SNIPPETS`) і обов'язково генерувати `negative_prompt` через `slider_uc()`. Крім того, `Regenerate` має розрізняти чистий `t2i`-запис (`rec["ref"] is None` → генерувати без бази, а не підставляти `rec["out"]`, як робив старий `_reroll_base_img`) та запис із втраченим файлом референса (`rec["ref"]` був, але файл видалено → `409 source_missing`).
   - **Правильний розподіл `prompt_raw` vs `prompt` при `Load in Editor`:** щоб у верхнє поле короткої інструкції (`Prompt`) не вставлялося величезне полотно розгорнутого промпта, `Load in Editor` записує `rec["prompt_raw"]` у поле `Prompt`, а `rec["prompt"]` — у поле `Final Prompt` (якщо він відрізняється від `prompt_raw`), плюс відновлює `rec["ref"]` на канвас, `rec["mask_file"]` у шар маски та `rec["refs_files"]` у слоти `Ref 2 / Ref 3`.
   - **Зворотна сумісність `POST /api/pack/import` у Studio:** імпорт має підтримувати всі 3 формати зі `studio_tab.py` (спільний об'єкт `{"pills": [...], "sliders": [...]}`, частковий об'єкт тільки з одним ключем та старий легасі-формат простого списку `[...]` як пігулок) у режимах `merge` та `replace`.
   - **Починка запасного `start.bat` (пункт 1.5 із `TEST_PLAN.md`):** прибрати UTF-8 BOM із першого рядка `start.bat` і додати `FS_ALLOW_NO_TRAY=1` (або перевести його на запуск `fs_tray.py`), бо зараз прямий виклик `app_comfy.py` зі `start.bat` падає на м'ютекс-гарді трею.
   - **Повернення загублених у HTML-мокапі контролів вкладки `Qwen Edit`:**
     1. Чекбокс **`Keep style`** (`keep_style` / `q_keep` — «Preserve source lighting & colors») був випадково пропущений у `Quick Toggles Row` мокапа (там лишилися тільки `Auto-enhance prompt` і `Upscale`) — повертаємо його третім чекбоксом у цей рядок.
     2. Рядок прев'ю розміру рендера **`#res-preview-text`** (`Source: W × H px → Qwen render: outW × outH px`) був відсутній у верстці `Advanced Settings` мокапа — додаємо його під вибором `Resolution Preset`.
     3. У мокапі в дропдауні `LoRA Adapter` дефолтом зашита видалена `chatrlabs-omni` — ставимо дефолтом `(No LoRA)` і автоматично ховаємо/дизейблимо слайдер `LoRA strength`, коли вибрано `(No LoRA)` (як `_lora_s_visible` у `qwen_tab.py`).
     4. У картках `Ref 2` та `Ref 3` мокапа прибираємо фейкову кнопку `Webcam / Snapshot` (артефакт старого Gradio) і додаємо повноцінний контейнер прев'ю `<img>` + кнопку очищення слота `✕`.
   - **Виправлення щодо поля `Category` у `Studio` (самокорекція після перевірки HTML):** у `mockup_all_pages.html` (рядки 2481, 2614) поле `Category` — це **вільний текстовий `<input type="text" list="...">` з `<datalist>`-підказками**, а не закритий `<select>`. Перетворювати його на закритий custom dropdown **не можна**, інакше користувач не зможе вписати власну категорію (наприклад, `"Тіло"` у реальному `sliders.json`) або залишити поле порожнім (`""` у `pills.json`). Залишаємо текстовий `<input>` і динамічно наповнюємо його `<datalist>` наявними категоріями.
   - **Реальна прив'язка нових налаштувань вкладки `Settings` (`Auto-start`, `Save Format`, `VRAM` без PyTorch у процесі UI):**
     1. Чекбокси `Auto-start ComfyUI` та `Auto-start Qwen VL Sidecar` записуються в `app_config.json` (`auto_start_comfy`, `auto_start_llm`) і читаються в `fs_tray.py` (`FSTray.run()`), щоб трей при старті піднімав лише дозволені сервіси.
     2. Дропдаун `Save Format` (`PNG (Lossless)` / `WebP (95%)`) реально керує збереженням `out` та `raw` у `fs/core/history.py` (`log_generation()` конвертує в `.webp` з `quality=95`, якщо вибрано WebP).
     3. Назва GPU та VRAM (`5.4 / 8.0 GB VRAM`) беруться **без імпорту `torch` у процес FastAPI** (щоб UI не їв VRAM): коли ComfyUI онлайн — миттєвим запитом до `GET http://127.0.0.1:8188/system_stats`, а коли ComfyUI офлайн — легким викликом `nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv,noheader,nounits`.
   - **Три фінальні деталі з модалок та автодоповнення Studio (`studio_tab.py` рядок 594, `mockup_all_pages.html` рядки 8096, 8213):**
     1. **Правило неруйнівного `Complete with Qwen 4B` (для пігулок і слайдерів):** автодоповнення заповнює **виключно порожні** поля форми (`label`, `snippet`, `tip` або порожні сходинки `steps` / `lock` / `uc`) і **ніколи не перезаписує** те, що користувач уже ввів руками; якщо всі поля вже заповнені або всі порожні — показує тост без виклику LLM.
     2. **`object-contain` замість `object-cover` у Fullscreen Compare (`#cmp-img-left / #cmp-img-right`):** у мокапі на картинках порівняння стоїть `object-cover`, який обрізає краї при порівнянні двох генерацій з різними пропорціями (`Pick 2`, наприклад портрет vs квадрат). Замінюємо на `object-contain` (як було у `fsShowCompare`), щоб жоден піксель не обрізався.
     3. **Помилка в тексті Global Help (`?` → `Recipes & Tips`, рядок 8096):** у підказці написано *«Raise Mask Feathering to 10–15%»*, тоді як реальна шкала слайдера `Mask edge feather` у коді та ComfyUI — **`1.0% .. 6.0%`**. Виправляємо текст підказки на `5.0–6.0%`.

---

## 2. Цільова архітектура і структура файлів

```mermaid
flowchart LR
    Tray["fs_tray.py (Windows Job + Tk IPC)"] -->|spawns| App["app_comfy.py (Uvicorn :7860)"]
    Tray -->|spawns| Comfy["ComfyUI (:8188)"]
    Tray -->|spawns| LLM["Qwen VL 4B (:8081)"]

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

```text
d:\AI\imagegen\
├── app_comfy.py                # Тонкий Uvicorn entrypoint на 127.0.0.1:7860 (сумісний з fs_tray.py)
├── fs_tray.py                  # Системний трей (власник Windows Job + локальний IPC для Services і browse-dir)
├── fs/
│   ├── __init__.py
│   ├── core/
│   │   ├── config.py           # ROOT_DIR, app_config.json (reload + atomic write), ui_settings.json (v2 schema)
│   │   ├── comfy.py            # ComfyUI HTTP + WS клієнт (client_id, NODE_PHASES), /free, VRAM stats, orphan scan
│   │   ├── enhancer.py         # Qwen VL 4B sidecar client + apply_pills/apply_sliders (за id)
│   │   ├── pipeline.py         # Весь пайплайн генерації з app_comfy.py: crop, mask, stitch, collect, finish
│   │   ├── queue.py            # Двошарова черга (fs_jobs.json, pause/resume/reorder/stop) + SSE broadcaster
│   │   ├── history.py          # history.jsonl (міграція id, bookmarked, source_gen_id), Keep last N, ліниві thumbs
│   │   ├── pills.py            # CRUD pills.json (без ліміту 32, RLock + atomic write)
│   │   └── sliders.py          # CRUD sliders.json (за id, RLock + atomic write)
│   └── api/
│       ├── app.py              # FastAPI, Host/Origin CSRF middleware, static mount, легкий lifespan, build_id
│       ├── routes_edit.py      # /api/enhance, /api/generate, /api/queue/*, /api/models, /api/events (SSE)
│       ├── routes_library.py   # /api/library/*, /media/history/{id}/{kind}
│       ├── routes_studio.py    # /api/pills/*, /api/sliders/*, /api/pack/export|import
│       └── routes_system.py    # /api/system/*, /api/config, /api/ui-settings
├── frontend/
│   ├── index.html              # Чиста розмітка 4 вкладок + модалки (0 inline onclick, 0 зовнішніх CDN)
│   ├── assets/                 # Локальні шрифти (Inter, Space Grotesk woff2) + SVG лого/іконки
│   ├── css/
│   │   ├── tailwind.min.css    # Локально зібраний CSS утиліт layout/spacing (0 зовнішніх запитів)
│   │   ├── tokens.css          # :root змінні (--fs-*)
│   │   ├── components.css      # Кнопки, .fs-check, єдиний dropdown із шевроном, слайдери, непрозора модалка Help
│   │   ├── canvas.css          # Mask Canvas Editor
│   │   └── pages.css           # Qwen Edit, Library grid/HUD, Studio tables (sticky footer), Queue pill/drawer
│   └── js/
│       ├── i18n.js             # Словник t('key') + locales/en.js та locales/uk.js
│       ├── dom.js              # esc(), делегування data-action, єдиний custom dropdown, toast, confirm modal
│       ├── api.js              # fetch-клієнт + SSE EventSource (resync стану при реконекті, smart build_id reload)
│       ├── state.js            # Єдиний клієнтський store + матриця станів Qwen Edit
│       ├── main.js             # Ініціалізація, навігація вкладок, глобальні хоткеї (?, Esc, Ctrl+Enter)
│       ├── canvas.js           # Ядро з mask_canvas.py (Brush/Eraser/Lasso polygon/Zoom/Undo/MAXSIDE) + Wand/Invert + PNG Blob
│       ├── edit.js             # Вкладка Qwen Edit (промпти, піли, слайдери, Ref 2/3, Advanced, Result/Compare)
│       ├── queue.js            # Queue Pill & Drawer (чесна пауза, reorder, stop, клік по активному → load in editor)
│       ├── library.js          # Галерея, фільтри, Select/Pick-2, HUD, Load in Editor, Regenerate
│       ├── viewer.js           # Unified Fullscreen Lightbox (з кнопками ‹ › для миші) + Split Compare Slider
│       ├── studio.js           # Prompt Pills, Sliders Registry (sticky-футер, disabled bulk при 0), Export/Import
│       └── settings.js         # Services & GPU, Orphan Recovery, Paths, Retention (Keep last N), Defaults
└── tests/
    ├── test_history.py         # Розширені тести (міграція id, Keep last N, захист bookmarked і спільних ref)
    ├── test_pills.py           # CRUD без ліміту 32
    ├── test_sliders.py         # Словникова адресація {id: val}
    ├── test_workflow.py        # НОВИЙ: Golden snapshot build_qwen_workflow() + перевірка NODE_PHASES
    ├── test_queue.py           # НОВИЙ: Юніт-тести двошарової черги (pause, reorder, crash recovery) з моком ComfyUI
    └── snippet_matrix.py       # 160 комбінацій сніпетів
```

---

## 3. API-контракт та інженерні інваріанти

### 3.1 Безпека та продуктивність сервера (`fs/api/app.py`)
1. **CSRF & DNS-Rebinding захист (15 рядків middleware):**
   - Для **всіх** запитів (включно з `GET /media/*` та `/api/*`) перевіряється `Host ∈ {"127.0.0.1:7860", "localhost:7860"}`.
   - Для **всіх мутуючих методів (`POST`, `PUT`, `DELETE`)** обов'язкова перевірка заголовка `Origin` (`http://127.0.0.1:7860` або `http://localhost:7860`); за його відсутності або невідповідності — `403 Forbidden`.
2. **Миттєвий старт для `startup.html` і `fs_tray.py`:**
   - `lifespan` при старті лише запускає фоновий потік черги та завантажує індекс історії в пам'ять (< 50 мс). Жодна генерація мініатюр чи сканування диска не блокує старт Uvicorn.
   - Мініатюри (`thumb.webp`, ~320px) для старих записів генеруються **ліниво** при запиті `GET /media/history/{id}/thumb` і кешуються в `history/thumbs/`.
3. **Чистий Shutdown без зависання SSE:**
   - `uvicorn.run(..., timeout_graceful_shutdown=2)` + heartbeat кожні 15 с у `/api/events` + вихід із циклу по `await request.is_disconnected()` або глобальному `shutdown_event.is_set()`.

### 3.2 Передача зображень без втрати якості (`POST /api/generate` та `POST /api/enhance`)
- На відміну від Gradio, де канвас переганяв зображення у `base64 JPEG 93..95%` (що давало ~1% зсув пікселів поза маскою), новий `canvas.js` відправляє `image` та `mask` як **бінарні PNG `Blob` через `multipart/form-data`**.
- Сервер перевіряє `mask.size == image.size` (інакше `400 Bad Request`), бінаризує маску (`alpha/luma > 8 → 255`, поріг `≥ 100` активних пікселів, інакше вважається порожньою) і передає в `pipeline.py` / `enhancer.py`.

### 3.3 Повний перелік ендпоінтів (`REST + SSE`)

#### Real-Time SSE (`GET /api/events`)
- При підключенні одразу відправляє:
  - `hello`: `{ build_id }` (якщо `build_id` змінився після реконекту і `isDirty === false` — авто-перезавантаження сторінки; якщо `isDirty === true` — тост `UI updated — click to reload`).
  - `queue_state`: `{ running, paused, finishing_current, current_job, progress_pct, phase, items: [...] }`.
- Під час роботи пушить:
  - `queue_state` (при кожній зміні фази з `NODE_PHASES`, кроку `KSampler` або списку черги).
  - `job_done`: `{ job_id, gen_id, source_gen_id, elapsed_s, seed, out_url, raw_url, ref_url }`.
  - `job_error`: `{ job_id, interrupted: bool, message }`.
  - `system_stats`: `{ comfy_online, llm_online, gpu_name, vram_used_gb, vram_total_gb }` (раз на 4 с або при зміні).

#### Qwen Edit & Queue (`fs/api/routes_edit.py`)
- `POST /api/enhance` — `multipart/form-data` (`image` optional PNG, `mask` optional PNG, `ref2`, `ref3`, JSON-поле `params`: `{ prompt, final_prompt, keep_style, pills: [id,...], sliders: {id: val} }`) → `{ final_prompt }`. (Джерело: `final_prompt` якщо непорожній, інакше `prompt`; у кінці ідемпотентно додає `apply_pills` + `apply_sliders`).
- `POST /api/generate` — `multipart/form-data` (`image` PNG, `mask` PNG, `ref2`, `ref3`, JSON-поле `params`: `{ prompt, final_prompt, auto_enhance, keep_style, mask_crop, upscale, upscale_method, pills: [id,...], sliders: {id: val}, model, lora, lora_strength, resolution, seed, steps, denoise, feathering, source_gen_id }`) → `{ job_id, position }`. (Вхідні файли зберігаються в `history/queue_staging/{job_id}/` до завершення задачі).
- `GET /api/queue` — поточний знімок черги (`queue_state`).
- `GET /api/queue/{job_id}` — повні параметри та URL стейджинг-файлів (`image`, `mask`, `ref2`, `ref3`) активної або очікуючої задачі для підвантаження в редактор по кліку на рядок черги.
- `POST /api/queue/pause` / `POST /api/queue/resume` — чесна пауза (поточна задача в ComfyUI домальовується зі статусом `finishing_current`, наступна не подається).
- `POST /api/queue/stop-current` (`/interrupt` у ComfyUI) / `POST /api/queue/stop-all` (очищення очікуючих + `/interrupt`).
- `POST /api/queue/reorder` — `{ order: [job_id, ...] }`.
- `POST /api/queue/{job_id}/cancel` — видалити конкретну очікуючу задачу (разом із її `queue_staging/{job_id}/`).
- `GET /api/models` — `{ models: [{id: "uc_int8", label: "UC int8 (Q6) — Uncensored"}], loras: [...] }` (реальний скан `ComfyUI/models/loras`, дефолт `null` / `"(No LoRA)"`).

#### Library (`fs/api/routes_library.py`)
- `GET /api/library?offset=0&limit=40&bookmarked=0&model=all&lora=all` → `{ total, total_all, bookmarked_count, models, loras, items: [...] }`.
- `GET /api/library/{id}` — повні метадані запису (`prompt_raw`, `prompt`, `params` із автоматичним мапінгом легасі `breast_size` → `{slider_id: val}` та `"(без LoRA)"` → `null`, наявність стадій `out`, `raw`, `ref`, `mask`, `ref2`, `ref3`).
- `POST /api/library/{id}/bookmark` — toggle поля `bookmarked: bool` у `history.jsonl` → `{ id, bookmarked }`.
- `POST /api/library/{id}/regenerate` — ставить у чергу нову задачу з тими ж параметрами та новим `seed` (`enhance=False`, позитивний `prompt` береться як є, а **`negative_prompt` реконструюється через `slider_uc()`**; якщо запис мав `ref != null`, але файл видалено з диска — повертає `409 Conflict {"error": "source_missing"}`; якщо запис був чистим `t2i` з `ref == null` — запускає чистий `t2i`).
- `POST /api/library/delete` — `{ ids: [...] }` (видаляє записи; файли `out`, `raw`, `mask_file`, `refs_files` видаляє лише якщо на них не посилаються інші записи; оригінальні `ref` зберігає).
- `GET /media/history/{id}/{kind}` — роздача `out`, `raw`, `ref`, `mask`, `ref2`, `ref3`, `thumb` (лінива генерація `thumb.webp`, захист від path traversal, підтримка старих абсолютних шляхів).

#### Studio (`fs/api/routes_studio.py`)
- `GET /api/pills`, `POST /api/pills`, `PUT /api/pills/{id}`, `POST /api/pills/delete` (`{ ids }`), `POST /api/pills/visibility` (`{ ids, hidden }`).
- `POST /api/pills/autocomplete` — `{ label, text, tip }` → викликає `complete_pill()`, повертає заповненими **лише ті поля, які були порожніми**.
- `GET /api/sliders`, `POST /api/sliders`, `PUT /api/sliders/{id}`, `POST /api/sliders/delete` (`{ ids }`), `POST /api/sliders/visibility` (`{ ids, hidden }`).
- `POST /api/sliders/autocomplete` — `{ label, tip, min, max, step, default, steps, lock, uc }` → викликає `complete_slider()`, генерує **лише порожні** сходинки `steps` (крім нейтрального `default`) та порожні `lock` / `uc` / `tip`.
- `GET /api/pack/export?pills=1&sliders=1&hidden=0` — віддає JSON-пакет.
- `POST /api/pack/import` — `{ mode: "merge" | "replace", data: ... }` (розуміє спільний об'єкт `{"pills": [...], "sliders": [...]}`, частковий об'єкт і легасі-список `[...]`).

#### Settings & System (`fs/api/routes_system.py`)
- `GET /api/system/status` — статус ComfyUI, Qwen VL, GPU/VRAM (`/system_stats` з фолбеком на `nvidia-smi`), обсяг `history/`, `tray_ipc_available`.
- `POST /api/system/free-vram` — викликає `POST /free` (`{"unload_models": true, "free_memory": true}`) на ComfyUI.
- `GET /api/system/orphans/scan` → `{ count, files: [...] }` / `POST /api/system/orphans/import` → `{ imported_count }`.
- `POST /api/system/open-folder` — `{ target: "history" | "comfy" }` (`os.startfile` на Windows).
- `POST /api/system/browse-dir` — викликає нативний діалог вибору папки через IPC у головному Tk-потоці `fs_tray.py` (фолбек: окремий `subprocess` з `-topmost`).
- `GET /api/config`, `PUT /api/config` (`reload_config()`; при зменшенні `history_limit` без прапорця `confirm: true` повертає `{ requires_confirm: true, will_delete_count: K }`), `POST /api/config/test`.
- `GET /api/ui-settings`, `PUT /api/ui-settings` (пише в `ui_settings_v2.json`, на клієнті debounce 400 мс), `POST /api/ui-settings/reset`.
- `POST /api/system/service/{comfy|llm}/{start|stop|restart}` — проксіюється через локальний IPC (`FS_TRAY_PORT`, `FS_TRAY_TOKEN`) у `fs_tray.py` (`_cb_start`, `_cb_stop`, `_cb_restart`), синхронно оновлюючи крапки трею.

---

## 4. Поетапний план виконання (Чистий UI → поступовий рефактор логіки, ~8–11 днів)

> [!TIP]
> **Стратегія:** спочатку фіксуємо старий Gradio у гілці `legacy/gradio`, піднімаємо на `:7860` чистий FastAPI з новим фронтендом, і далі поступово, вкладка за вкладкою, рефакторимо бекенд-модулі в `fs/core/` та підключаємо їх до живого UI. Кожен етап завершується робочою вкладкою і зеленими тестами.

### Етап 0 — Гілка `legacy/gradio` + Чистий FastAPI-каркас і офлайн-фронтенд на `:7860` (1–1.5 дня)
- Зафіксувати поточний робочий стан у гілці **`legacy/gradio`** (`git branch legacy/gradio`) та зробити `.bak`-копії `history.jsonl`, `pills.json`, `sliders.json`, `ui_settings.json`.
- Встановити `websocket-client` у `.venv`.
- Підняти `fs/api/app.py` (FastAPI, Host/Origin CSRF middleware, SSE `/api/events` з heartbeat і `build_id`, `timeout_graceful_shutdown=2`) та переключити `app_comfy.py` на запуск `uvicorn` на `127.0.0.1:7860`.
- Перенести в `frontend/` чисту розмітку `index.html` (без inline `onclick` та без зовнішніх CDN), локальні шрифти (`Inter`, `Space Grotesk` woff2), CSS (`tokens.css`, `components.css`, `canvas.css`, `pages.css`, `tailwind.min.css`) і базові JS-модулі (`i18n.js`, `dom.js`, `api.js`, `state.js`, `main.js`).
- Одразу виправити візуальні баги макета:
  - непрозора модалка Help (`?`) з індикатором скролу;
  - плаваюча пігулка черги зліва/по центру + `padding-bottom: 76px` на вкладках (0 перекриттів із кнопками);
  - компактна висота `Canvas / Result` (`clamp(380px, 50vh, 580px)`) на `Qwen Edit` + підписи `Ref 2` / `Ref 3`.
- **DoD Етапу 0:** `start_studio.bat` і `fs_tray.py` відкривають новий чистий інтерфейс на `:7860` (100% offline), навігація між 4 вкладками та SSE-з'єднання працюють.

### Етап 1 — Рефактор `config.py` + `comfy.py` (статус/VRAM) → Оживлення вкладки `Settings` (1.5 дня)
- Рефакторити `fs_config.py` → **`fs/core/config.py`**: єдиний `ROOT_DIR`, `reload_config()` (зняти вічний кеш), атомарний запис `app_config.json` та `ui_settings_v2.json` (не затираючи старий `ui_settings.json` для сумісності з `legacy/gradio`).
- Рефакторити базову частину `comfy_api.py` → **`fs/core/comfy.py`**: динамічні шляхи з конфігу, перевірка статусу ComfyUI / Qwen VL, читання VRAM, `free_vram()` (`POST /free`), ` list_loras()`, `build_qwen_workflow()` + покрити граф **golden-тестом `tests/test_workflow.py`**.
- Підключити `routes_system.py` та `frontend/js/settings.js`:
  - живі статус-піли в хедері (`ComfyUI :8188`, `Qwen VL :8081`, `VRAM`);
  - `Free VRAM`, `Open Folder`, `Test Connection`, `Save Config`, `Reset UI Defaults`;
  - легкий IPC із `fs_tray.py` (`FS_TRAY_PORT` + `FS_TRAY_TOKEN`) для кнопок `Start / Restart / Stop` сервісів та нативного вибору папки `Browse`.
- **DoD Етапу 1:** хедер показує реальний статус сервісів і VRAM, вкладка `Settings` повністю керує конфігом і сервісами, `test_workflow.py` зелений.

### Етап 2 — Рефактор `pills.py` + `sliders.py` + `enhancer.py` → Оживлення вкладки `Studio` (1.5–2 дні)
- Рефакторити `pills.py` → **`fs/core/pills.py`** (прибрати `POOL_SIZE = 32`, додати `RLock` + атомарний запис) і `sliders.py` → **`fs/core/sliders.py`** (перехід на адресацію за `id` зі збереженням сумісності формату `sliders.json`).
- Рефакторити `enhancer.py` → **`fs/core/enhancer.py`** (динамічний `llm_url`, автодоповнення пігулок і слайдерів через Qwen 4B, `apply_pills`, `apply_sliders`).
- Оновити та прогнати `tests/test_pills.py`, `test_sliders.py`, `snippet_matrix.py`.
- Підключити `routes_studio.py` та `frontend/js/studio.js`:
  - реальний CRUD пігулок і слайдерів, текстовий `<input list>` для `Category` з динамічним `<datalist>`, disabled bulk-кнопки при 0 вибраних, `sticky`-футер збереження слайдера;
  - робоча кнопка `Complete with Qwen 4B` та `Export / Import Pack` (`Merge` / `Replace`).
- **DoD Етапу 2:** вкладка `Studio` повністю жива, редагує реальні `pills.json` та `sliders.json`, усі тести сніпетів зелені.

### Етап 3 — Рефактор `history.py` → Оживлення вкладки `Library` та `Lightbox/Compare` (2 дні)
- Рефакторити `history.py` → **`fs/core/history.py`**:
  - зворотньо-сумісна міграція `history.jsonl` (дописує `id`, `bookmarked`, `source_gen_id`, не ламаючи старі поля для `legacy/gradio`);
  - ротація `Keep last N` (дефолт `max(100, current_count)` — жоден із 229+ записів не видаляється при старті) із захистом `bookmarked` та спільних `ref`-файлів;
  - лінива генерація і кешування мініатюр `thumb.webp` + сканер/імпорт «сиріт» (`scan_orphans`, `import_orphan`).
- Оновити та прогнати `tests/test_history.py`.
- Підключити `routes_library.py`, `frontend/js/library.js` та `viewer.js`:
  - миттєве відображення 229+ записів, фільтри (`All`, `Bookmarked`, `Model`, `LoRA`), `8x/6x/4x`, infinite scroll, масове видалення, HUD з читабельними параметрами;
  - Fullscreen Lightbox зі стрілками `‹ ›` та режим `Compare (Pick 2)` зі split-слайдером;
  - підключити `Scan Output` / `Import` у `Settings`.
- **DoD Етапу 3:** уся існуюча бібліотека відкривається, фільтрується, порівнюється й керується в новому UI, `test_history.py` зелений.

### Етап 4 — Рефактор `pipeline.py` + `queue.py` + `canvas.js` → Оживлення `Qwen Edit` та Фінал (3–4 дні)
- Винести пайплайн генерації з `app_comfy.py` у **`fs/core/pipeline.py`** (`qwen_generate`, кроп за маскою `_prepare_masked_qwen_crop`, стич `_apply_crop_stitch`, `_mask_to_binary`, `_qwen_collect`, `_qwen_finish`).
- Реалізувати двошарову чергу **`fs/core/queue.py`** (`fs_jobs.json`, глибина 1 у ComfyUI, WS-прогрес і `NODE_PHASES`, чесна пауза `Paused · finishing current job`, reorder, stop, відновлення незавершених задач після рестарту) + написати `tests/test_queue.py`.
- Перенести перевірене ядро канваса з `mask_canvas.py` у **`frontend/js/canvas.js`** (Brush, Eraser, полігональне Lasso з заливкою, Zoom, Pan, Undo/Redo, `MAXSIDE=2560`, `Ctrl+V` при hover) + додати Magic Wand, Invert та бінарний експорт PNG `Blob`.
- Підключити `routes_edit.py`, `frontend/js/edit.js` та `queue.js`:
  - `POST /api/enhance`, `POST /api/generate`, живі пігулки й слайдери зі `Studio`, `Result → Canvas`, `Compare`;
  - `Load in Editor` та `↺ Regenerate` з вкладки `Library`;
  - клік по активній задачі в черзі → підвантаження її параметрів у редактор.
- Видалити з `main` старі Gradio-файли (`qwen_tab.py`, `studio_tab.py`, `mask_canvas.py`, `ui_history.py`, `fs_common.py`, `design/theme/studio.css`) і прогнати повний чекліст [TEST_PLAN.md](file:///d:/AI/imagegen/tests/TEST_PLAN.md).
- **DoD Етапу 4:** повний цикл генерації та редагування працює на 100%, 0 залежностей від Gradio в `main`, чекліст `TEST_PLAN.md` закритий.

---

## 5. Нотатки та follow-up (помічені під час рефактору)

### Після 4a (`frontend/js/canvas.js`)
- **Перевірити `exportCanvasBlobs()` end-to-end у 4c:** у браузерному тесті 4a не було прямого `page.evaluate`, тому бінарні PNG `Blob` (`image` + `mask`, збіг `mask.size == image.size`) обов'язково прогнати наживо проти `POST /api/generate` та `POST /api/enhance`.
- **Magic Wand продуктивність / режими:** зараз 4-зв'язний contiguous BFS працює синхронно на головному потоці (на 2560×2560 повна заливка ~30–60 мс); за потреби пізніше винести в Web Worker або додати перемикач Contiguous / Global.
- **IndexedDB `canvas_current` при кількох вкладках і великих фото:** дві одночасно відкриті вкладки `:7860` пишуть у спільний ключ і перезаписують сесію одна одної; lossless PNG 2560×2560 займає ~8–15 МБ у IDB (потенційно додати quota-обробку / попередження або WebP-кеш для прев'ю, якщо вилізе на слабкому диску).
- **Чистка легасі-тесту в 4c:** старий `tests/test_history.py` звертається до `app_comfy._HIST_CACHE` і падає на 18 кейсах (замінений на `tests/test_history_v2.py`) — прибрати разом із легасі Gradio-файлами в 4c.

### Після 4b (`fs/core/pipeline.py` + `fs/core/queue.py`)
- **`mask_crop=True` + `upscale=True` + `raw`-кадр:** `apply_crop_stitch` зшиває лише вузол `23` (`out`); вузол `24` (`raw`, до апскейлу) лишається кропом (як у легасі) — за бажанням пізніше можна стичити й `raw`.
- **Абсолютні шляхи у `fs_jobs.json`:** зміна `history_dir` у Settings при активній черзі залишає старі стейджинг-шляхи у вже поставлених задачах до їх завершення/скасування.
- **Зовнішній запуск у ComfyUI:** WS-події `progress` без `prompt_id` (у старих версіях ComfyUI) можуть короткочасно підмішувати прогрес стороннього прогону, якщо він іде паралельно.

### Після 4c (`routes_edit.py` + `edit.js` + `queue.js`)
- ✅ **Бойовий GPU smoke-тест пройдено:** `Enhance Prompt` з маскою (`8.4 с`), маскова генерація (`28.7 с`, зовнішній піксельний diff = `0`, `Compare`, `Library`), `Pause` (`PAUSED · FINISHING CURRENT`) + двоклік `Stop All`.
- ✅ **Фікс `stop_all()` (`paused` reset):** `stop_all()` тепер скидає `paused = False` (покрито тестом у `tests/test_queue.py`).
- ✅ **Кореневі не-Gradio дублікати прибрано:** `fs_tray.py`, `test_pills.py`, `test_sliders.py`, `snippet_matrix.py` переведені на `fs.core.*`, видалено `fs_config.py`, `pills.py`, `sliders.py`, `enhancer.py`, `history.py`, `comfy_api.py`.
- ✅ **Flush `ui_settings_v2.json` при закритті вкладки:** додано `pagehide` / `visibilitychange` flush із `keepalive: true` у `frontend/js/edit.js`.
- За бажанням пізніше: оновити `requirements.txt` (прибрати старий запис `gradio`).
