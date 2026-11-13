# Дизайн Filthy Studios — карта файлів

## theme/ — СТИЛІ (живі)

- `studio.css` — уся тема (оливковий редизайн: CSS-змінні `--fs-*` вгорі файлу,
  шапка, вкладки з іконками, картки `.fs-card`, поля, кнопки, слайдери,
  канвас маски, адаптив).
  Правиш → перезапуск app → бачиш.

## markup/ — знімки верстки (референс)

`markup_header.html`, `markup_tab-*.html`, `app_rendered.css`.
Знято до редизайну — класи там частково застарілі; актуальні класи дивись
у `studio.css`.

## Компоненти редизайну (у корені imagegen/)

- `mask_canvas.py` — канвас маски (gr.HTML-компонент: пензель/гумка/ласо,
  зум, фулскрін, undo/redo; значення — JSON `{image, mask, w, h}`,
  `decode_canvas(value)` → (PIL img, PIL mask)).
- `qwen_tab.py` — складання вкладки Qwen Edit (`build_qwen_tab(...)`).

## Що НЕ в css (в app_comfy.py)

- Структура полів — `build_ui()`; текст шапки — `HEADER_HTML` (біля `_logo_data_uri`)
- Логотип — `static/logo_256.png` (підхоплюється при старті)
- Шрифти — `HEAD`, підключаються в `launch(head=HEAD, css=CSS)`

## Скоуп вкладок

`#tab-qwen` та інші elem_id на панелях вкладок.
