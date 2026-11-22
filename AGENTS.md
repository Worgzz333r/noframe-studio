# AGENTS.md — інструкція для AI-агентів у проєкті NoFrame Studio

Локальний генератор і редактор зображень (**NoFrame Studio**) на базі **FastAPI + Vanilla HTML/CSS/JS** (`:7860`), **ComfyUI** (`:8188`) та **Qwen3-VL 4B sidecar** (`:8081`).
Старий Gradio-білд архівовано в гілці `legacy/gradio`; у `main` Gradio відсутній повністю.

---

## 1. Карта проєкту

| Шлях | Призначення |
|---|---|
| `app_comfy.py` | Entrypoint Uvicorn на `127.0.0.1:7860`, UTF-8 stdout/stderr, tray mutex/Windows Job guard (`FS_ALLOW_NO_TRAY=1` для dev/тестів) |
| `fs_tray.py` | Системний трей (власник Windows Job `FilthyStudiosJob` + локальний IPC `FS_TRAY_PORT`/`FS_TRAY_TOKEN` для керування сервісами й діалогу Browse) |
| `fs/core/config.py` | `ROOT_DIR`, `app_config.json` (`reload_config` + атомарний запис), `ui_settings_v2.json` |
| `fs/core/comfy.py` | ComfyUI HTTP/WS клієнт (`submit_prompt`, `get_history`, `get_comfy_queue`, `comfy_ws_url`, `NODE_PHASES`), VRAM без `torch`, `free_vram()`, `list_loras()`, `build_qwen_workflow()` |
| `fs/core/enhancer.py` | Qwen3-VL 4B sidecar клієнт (`-c 8192`), `enhance_prompt`, `complete_pill`, `complete_slider`, `apply_pills`, `apply_sliders`, `slider_uc` |
| `fs/core/pipeline.py` | `validate_mask_dimensions`, `mask_to_binary`, `resolve_inputs`, `prepare_masked_qwen_crop`, `apply_crop_stitch`, `enhance_edit_prompt`, `prepare_and_submit`, `check_and_finish`, `build_regenerate_spec` |
| `fs/core/queue.py` | Двошарова персистентна черга `JobQueue` (`fs_jobs.json`, depth=1 у ComfyUI, WS-прогрес + HTTP fallback, чесна пауза, `stop_all` скидає `paused`, crash recovery) |
| `fs/core/history.py` | `history.jsonl` (міграція `id`/`bookmarked`/`source_gen_id`), `Keep last N` із захистом закладок і спільних файлів, ліниві WebP-мініатюри, `scan_orphans`/`import_orphans`, `cleanup_temp_and_logs` |
| `fs/core/pills.py` | CRUD `pills.json` (без ліміту кількості, `RLock` + атомарний запис) |
| `fs/core/sliders.py` | CRUD `sliders.json` (словникова адресація `{id: val}`, `RLock` + атомарний запис) |
| `fs/prompts/*.txt` | Системні промпти Qwen3-VL 4B (`qwen_enhancer_prompt.txt`, `qwen_pill_prompt.txt`, `qwen_pill_complete_prompt.txt`, `qwen_slider_complete_prompt.txt`) |
| `fs/api/app.py` | FastAPI app, Host/Origin CSRF middleware, thread-safe `broadcast_event()` (`call_soon_threadsafe`), SSE `/api/events`, легкий `lifespan` (<50 мс) |
| `fs/api/routes_*.py` | `routes_edit.py`, `routes_library.py`, `routes_studio.py`, `routes_system.py` |
| `frontend/index.html` | Чиста розмітка 4 вкладок + модалки + Queue Pill/Drawer (0 inline `onclick`, 0 зовнішніх CDN) |
| `frontend/css/*.css` | `tokens.css`, `components.css`, `canvas.css`, `pages.css`, `fonts.css`, `tailwind.min.css` |
| `frontend/js/*.js` | Нативні ES-модулі: `main.js`, `state.js`, `api.js`, `dom.js`, `i18n.js`, `canvas.js`, `edit.js`, `queue.js`, `library.js`, `viewer.js`, `studio.js`, `settings.js` |

---

## 2. Критичні інваріанти (НЕ ламати)

1. **Кодування UTF-8 без BOM** для всіх `.py`, `.js`, `.css`, `.html`, `.json`, `.bat` файлів.
2. **100% offline фронтенд:** жодних зовнішніх CDN (шрифтів, Tailwind, іконок); усе живе локально в `frontend/assets/` і `frontend/css/`.
3. **Безпека localhost (`fs/api/app.py`):**
   - `Host ∈ {"127.0.0.1:7860", "localhost:7860"}` для всіх запитів.
   - `Origin ∈ {"http://127.0.0.1:7860", "http://localhost:7860"}` для всіх `POST`/`PUT`/`DELETE`/`PATCH`.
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
   - `Enhance Prompt` бере `Final Prompt` (якщо непорожній), інакше `Prompt`, передає маску в Qwen VL та ідемпотентно додає пігулки й слайдери.
   - `Generate`: при непорожньому `Final Prompt` або коли обидва поля порожні — `auto_enhance` пропускається.
8. **Захист даних користувача:**
   - `history/` і `history.jsonl` — ніколи не видаляти записи без явного запиту користувача; `bookmarked: true` захищені від ротації `Keep last N`; спільні файли перевіряються перед видаленням; `Regenerate` не підмінює `out` замість відсутнього `ref` (`t2i` з `ref=None` лишається `t2i`, видалений `ref` повертає `409 source_missing`).
   - `state.isDirty` (активна маска або штрих) блокує сліпий `location.reload()` при зміні `build_id` по SSE, показуючи банер-тост.

---

## 3. Верифікація після змін

Перед комітом обов'язково прогнати:

```powershell
# 1. Компіляція Python
.venv\Scripts\python.exe -m py_compile app_comfy.py fs_tray.py fs/api/*.py fs/core/*.py

# 2. Юніт- та інтеграційні тести
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"

# 3. Матриця сніпетів (160 комбінацій)
.venv\Scripts\python.exe tests/snippet_matrix.py

# 4. Синтаксис усіх JS-модулів
Get-ChildItem frontend/js/*.js | ForEach-Object { node --check $_.FullName }
```
