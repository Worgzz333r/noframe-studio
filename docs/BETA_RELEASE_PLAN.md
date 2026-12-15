# План доведення NoFrame Studio (`v0.1.0-beta.1`) до бета-релізу

## Зафіксована база (перевірено 2026-12-06)
- **Гілка / коміт:** `main` @ `e07883f`, GitHub Actions CI run `47656732815` зелений.
- **Тести:** 181 unit/integration тест (`unittest`) + 160 комбінацій `tests/snippet_matrix.py` проходять.
- **HuggingFace URL (`fs/core/models_manager.py`):** усі 11 посилань перевірені через HTTP `HEAD` (`302` + валідний SHA256 `X-Linked-Etag`).
- **Схема конфігу:** усі 19 ключів у `WriteAppConfig` (`installer/NoFrameStudio.iss`) збігаються з `DEFAULT_APP_CONFIG` (`fs/core/config.py`).
- **Локальні інструменти збірки:** `ISCC.exe` (`%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe`) та `uv.exe` (`C:\Users\<USER>\.local\bin\uv.exe`) встановлені.

---

## Фаза 1 — Фікси перед збіркою
- **`start_studio.bat` (L8–13) та `noframe_studio.vbs` (L10–15):**
  - Перевіряти не лише `.venv\Scripts\pythonw.exe`, а й факт встановлених UI-залежностей (наприклад, наявність `.venv\Lib\site-packages\pystray`, щоб не ламати старі dev `.venv` без `.setup_ok`).
  - Якщо залежності недоустановлені — показувати зрозуміле повідомлення з проханням запустити `setup.bat` замість тихого падіння.
- **`frontend/index.html` (L2258):**
  - Виправити текст у Guide: `Queue Pill at bottom-left` → `bottom-right`.
- **`CHANGELOG.md` (L5, L20) та `README.md` (L111):**
  - Оновити дату релізу, додати фікси стабільності та UX із `7310979`, `0573d09`, `e07883f`.
  - Замінити застарілі згадки `Models & Setup` на `Engines & GPU` / `Models`.

---

## Фаза 2 — Збірка та чистий smoke-test Windows-інсталятора
1. Запустити `powershell -ExecutionPolicy Bypass -File installer\build_installer.ps1`:
   - Переконатися, що новий Pascal Script (`GetFileAttributesW`, `SafeDelTree`, `JsonEscape`, `HasVenvReady`) компілюється без помилок і створює `dist\NoFrameStudio-Setup-0.1.0-beta.1.exe`.
2. Згенерувати контрольні суми `dist\SHA256SUMS.txt` (`Get-FileHash -Algorithm SHA256`).
3. **За явним підтвердженням користувача на прибирання тимчасової папки** — прогнати чистий smoke-test установки в шлях із пробілом (наприклад, `%TEMP%\NoFrame Beta Test`):
   - Перевірити створення `.venv` + `.venv\.setup_ok` через `uv.exe`.
   - Перевірити валідність `app_config.json` та авто-визначений профіль VRAM.
   - Запустити `app_comfy.py` на тестовому порту (`FS_PORT=7879`, `FS_ALLOW_NO_TRAY=1`) і перевірити HTTP `200` для `/`, `/api/health`, `/api/system/status`, `/api/system/preflight`.
   - Перевірити тихий деінсталятор (`unins000.exe /VERYSILENT`) і прибрати тестову папку.

---

## Фаза 3 — CI / автоматизація релізу (опційно, рекомендовано)
- Додати `.github/workflows/release.yml` (або окрему джобу компіляції Inno Setup на `windows-latest`), що тригериться на теги `v*` або `workflow_dispatch`, для відтворюваної збірки `NoFrameStudio-Setup-<version>.exe` + `SHA256SUMS.txt`.

---

## Фаза 4 — Скріншоти та GitHub Release `v0.1.0-beta.1` (опційно)
- Оновити `docs/screenshots/{qwen-edit,library,studio,settings}.png` під актуальний інтерфейс.
- Створити Draft (або публічний) GitHub Release `v0.1.0-beta.1`, прикріпити `.exe`, `SHA256SUMS.txt` та нотатки зі змінами.

---

## Відомі ризики
- **Повний 1-клік install ComfyUI + завантаження ~15–20 ГБ моделей** ще не тестувався наживо на «голій» Windows-машині без встановленого ComfyUI (можливі нюанси з драйверами CUDA, кирилицею/пробілами в імені користувача Windows або блокуванням антивірусом).
- **Непідписаний `.exe`:** Windows SmartScreen / антивіруси показуватимуть попередження, тому обов'язково публікувати `SHA256SUMS.txt`.
- **Компіляція `.iss` поза CI:** до впровадження Фази 3 зміни в `installer/NoFrameStudio.iss` не перевіряються автоматично в GitHub Actions.

---

## Перевірка та правила перед тегом
- Прогнати `unittest`, `tests/snippet_matrix.py`, строгу перевірку JS (`node --experimental-vm-modules` + `vm.SourceTextModule`) та перевірку UTF-8 без BOM.
- Не видаляти жодні файли чи папки без явного попереднього підтвердження користувача.

---

## Нотатки з тесту на ноуті (2026-12-06) та pre-release аудиту (2026-12-13)
1. **Виправлено в коді — повільний старт і адаптивний тротлінг завантажень (`aa3fa1e`, `5b401a3`):**
   - Додано slow-start AIMD (`15 → 50 MB/s`), token-bucket без burst-флуду після пауз, зниження капа при slow read / дропах, `THREAD_PRIORITY_BELOW_NORMAL` та компактний інпут `Speed: [ Auto ] MB/s` у `Settings → Models`.
   - Потрібна лише фінальна перевірка наживо на ноуті (чи зник фріз системи / дроп Wi-Fi при скачуванні).
2. **Виправлено в коді — update-режим інсталятора (`5b401a3` + `build_installer.ps1`):**
   - `installer/NoFrameStudio.iss` пропускає `EnginesPage` при наявному `app_config.json`, показує `vOld -> vNew` у `UpdateReadyMemo` і включає `update.bat`.
   - `installer/build_installer.ps1` переведено на пряме передавання `/DUvExePath=...` без створення тимчасової папки `stage/` та з автогенерацією `dist/SHA256SUMS.txt`.
3. **Виправлено під час pre-release аудиту (2026-12-13):**
   - Прибрано 4 дублікати роута `/api/models/download-pack` у `fs/api/routes_models.py`.
   - `enqueue_pack` тепер автоматично активує вже існуючу на диску модель у `app_config.json`, якщо вона підходить для поточного VRAM-профілю (`reason: activated_existing`).
   - Quick Setup показує `has_qwen21` і помилки встановлення рушіїв, використовує `job.phase`/`job.detail`, а `env_installer.cancel_install` робить м'яке закриття сокета (`_close_response_soft`).
   - Виправлено маскування пробілів і кирилиці в `C:\Users\<USER>\...` у `Copy Diagnostics`.
   - Оновлено `requirements.txt` на Pillow `>=13.0.0` (для Python 3.11+, закрито 62 OSV CVE) і додано `pip-audit` у CI/Release workflows; `fs_tray.py` переведено на `Image.Resampling.LANCZOS`.
   - Додано `tests/test_release_readiness.py` (BOM, ASCII лаунчери, AST, дублікати роутів, офлайн-асети, `--fs-*` токени, i18n, `data-action`, версії, секрети, кириличні шляхи) та `tests/test_browser_e2e.py` (headless Edge/Chrome CDP E2E).
   - **Wave 2 передрелізних доопрацювань:** зафіксовано перевірений тег ComfyUI `v0.47.0` у `env_installer.py`, відновлення недокачаних `.part` при рестарті, 1-клік CTA `Load Starter Pack` в порожніх Pills/Sliders, батч-варіації `×1 / ×2 / ×4`, live sampling preview (`--preview-method auto` + `Latent2RGB`, `0 MB` зайвого VRAM), знижено контекст `-c 4096` + idle VRAM guard для профілю `8gb`, і додано `actions/attest-build-provenance@v2` у `release.yml`.
4. **Залишилось вручну (Release Sign-off):**
   - Прогнати зібраний `dist\NoFrameStudio-Setup-0.1.0-beta.1.exe` на чистій Windows-машині / ноуті (перевірка завантаження з новим pacing, інстал + апдейт + тихий деінстал), прогнати VirusTotal на `.exe`, оновити скріншоти у `docs/screenshots/` за потреби і виставити тег `v0.1.0-beta.1`.
   - **Увага:** локальний `dist\NoFrameStudio-Setup-0.1.0-beta.1.exe` від 14.12 застарів (зібраний до `2e5dc76` і до незакомічених змін 15.12). Для релізу й smoke-тесту брати тільки CI-артефакт, зібраний із тегу.
5. **Оновлення 2026-12-15:**
   - Профіль `4gb` (`4–6 GB · Ultra-Low`) перевірено наживо на ноуті з 4 ГБ VRAM.
   - Дубль перевірки моделей (`routes_system` / `fs_tray`) винесено в `config.missing_comfy_models` / `config.find_comfy_model_file`; SSE-цикл `system_stats` кешує readiness на 10 с.
   - Трей при помилці перевірки моделей тепер fail-closed (автостарт ComfyUI пропускається з логом `[FS] comfy: auto-start skipped (...)`).

---

## Після бети (`v0.2` / Post-Beta Backlog)
- **Нативний тонкий лаунчер `NoFrameStudio.exe` замість `noframe_studio.vbs` / `start_studio.bat`:**
  - **Навіщо:** Microsoft оголосила VBScript deprecated у Windows 11 (поступове вимкнення `wscript.exe` за замовчуванням); ярлик на `wscript.exe` погано закріплюється на панелі завдань, а в корені папки користувач бачить набір `.bat`/`.vbs` замість одного очевидного `.exe`.
  - **Архітектура (без PyInstaller-моноліту):** маленький нативний GUI-бінарник (~50–100 KB, C/C++ під MSVC/MinGW або Rust) із вшитою іконкою `noframe_studio.ico` та `AppUserModelID`. Не пакує Python/пакети всередину — перевіряє `.venv\Scripts\pythonw.exe` та `.venv\.setup_ok` / базові пакети, показує нативний `MessageBoxW` при проблемі, за `--splash` відкриває `startup.html` і тихо запускає `pythonw.exe fs_tray.py`.
  - **Організація кореня:** ярлики в `installer/NoFrameStudio.iss` перевести з `wscript.exe noframe_studio.vbs` на `{app}\NoFrameStudio.exe`; службові `setup.bat` та `update.bat` за потреби винести в `scripts/` (із перевіркою сумісності інсталятора та документації).
  - **Ризики / вимоги до впровадження:** додати збірку лаунчера в локальний `build_installer.ps1` та CI (`ci.yml` / `release.yml`), врахувати перевірку SmartScreen/VirusTotal для другого непідписаного `.exe` (ідеально — поєднати з Code Signing сертифікатом, коли з'явиться).
