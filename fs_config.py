"""Конфігурація шляхів стеку (для переносимості та майбутнього майстра
установки): env-override → app_config.json поруч із застосунком → дефолт.

Пріоритет: FS_<KEY> (env) → app_config.json → default.
app_config.json — машинно-специфічний (у .gitignore), у репо — шаблон
app_config.example.json. Майстер установки створює його автоматично.
"""
import json
import os

APP_DIR = os.path.dirname(os.path.abspath(__file__))
_CONFIG_CACHE = None


def _load():
    global _CONFIG_CACHE
    if _CONFIG_CACHE is None:
        try:
            with open(os.path.join(APP_DIR, "app_config.json"),
                      encoding="utf-8-sig") as f:  # sig: терпить BOM від PowerShell
                _CONFIG_CACHE = json.load(f)
        except Exception:
            _CONFIG_CACHE = {}
    return _CONFIG_CACHE


def cfg(key, default):
    """Значення налаштування: FS_<KEY> (env) → app_config.json → default."""
    env = os.environ.get("FS_" + key.upper())
    if env:
        return env
    return _load().get(key, default)


def comfy_dir():
    return cfg("comfy_dir", r"D:\AI\ComfyUI")


def llm_dir():
    return cfg("llm_dir", r"D:\AI\llm")


def comfy_output():
    return os.path.join(comfy_dir(), "output")


def comfy_input():
    return os.path.join(comfy_dir(), "input")


def comfy_loras():
    return os.path.join(comfy_dir(), "models", "loras")
