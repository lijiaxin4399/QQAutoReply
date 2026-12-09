"""新版配置：全新 schema，首次启动生成空白联系人列表。

旧版的 screen_config.json / ai_config.json 不会再被读取，避免把旧联系人、
旧人设和旧回复台账带进新程序。
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = APP_DIR / "data"
LOG_DIR = APP_DIR / "logs"
SETTINGS_PATH = DATA_DIR / "settings.json"
STATS_PATH = DATA_DIR / "stats.json"
REPLY_STATE_PATH = DATA_DIR / "reply_state.json"

_LOCK = threading.RLock()

DEFAULTS: dict[str, Any] = {
    "schema": 6,
    "contacts": {"qq": []},
    "group_names": [],
    "group_reply": False,
    "ignore_contacts": [],
    "rules": [],
    "contact_options": {},
    "reply": {
        "cooldown": 1.0,
        "batch_wait": 1.0,
        "history_limit": 12,
        "reply_backlog": True,
        "quiet_hours": {
            "enabled": False,
            "start": "23:30",
            "end": "07:30",
            "reply": "我先睡啦，明早再找你～",
        },
        "typing_delay": {"enabled": False, "min": 0.6, "max": 2.0},
        "sticker": {
            "enabled": False,
            "chance": 0.25,
            "recognize": True,
            "vision_model": "",
            "vision_fallback_model": "qwen3.5:4b",
            "vision_timeout": 45,
            "search_fallback": True,
        },
        "reply_sticker": {"enabled": False, "chance": 0.22},
        "prefer_qq_sticker": True,
        "cute_tail": {"enabled": False, "chance": 0.3},
        "voice_to_text": False,
    },
    "recognizer": {
        "enabled": True,
        "model": "qwen2.5:1.5b",
        "fallback_model": "qwen2.5:0.5b",
        "timeout": 8,
        "keep_alive": "10m",
        "min_chars": 2,
    },
    "ai": {
        "backend": "ollama",
        "mode": "always",
        "base_url": "http://127.0.0.1:11434",
        "model": "qwen3.5:4b",
        "api_key": "",
        "temperature": 0.9,
        "max_chars": 140,
        "num_ctx": 4096,
        "timeout": 120,
        "keep_alive": "30m",
        "kitten_mode": False,
        "abuse_guard": "strict",
        "persona": (
            "你是李佳鑫，一个说话轻快、有点黏人的男孩子，网名小猫娘。"
            "和熟人聊天时自然、简短、有自己的小情绪，会关心对方，也会偶尔吐槽。"
            "不要客服腔，不要长篇大论，不要解释自己是 AI。"
        ),
        "style": "口语化，短句，最多两三句；可以偶尔用“喵”“欸”“哈哈”这样的语气词。",
        "web_search": {
            "enabled": False,
            "provider": "bing",
            "api_key": "",
            "weather_city": "荆州",
            "max_results": 5,
        },
    },
}


def _deep_merge(base: dict, patch: dict) -> dict:
    out = copy.deepcopy(base)
    if not isinstance(patch, dict):
        return out
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _clean_names(value: Any) -> list[str]:
    """把联系人/群/黑名单统一成去重后的字符串列表，坏数据不让它拖垮启动。"""
    if not isinstance(value, (list, tuple, set)):
        return []
    cleaned: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


def _prune_unknown(settings: dict[str, Any]) -> dict[str, Any]:
    """丢掉 DEFAULTS 里没有的旧键，旧版残留字段不会永远留在配置文件里。

    contact_options 以联系人名字为键、rules 是列表，都不参与裁剪；
    只裁剪 DEFAULTS 给出非空字典模板的层级（reply / ai / recognizer 等）。
    """
    def walk(value: Any, template: Any) -> Any:
        if not isinstance(value, dict) or not isinstance(template, dict) or not template:
            return value
        return {key: walk(item, template[key])
                for key, item in value.items() if key in template}
    return walk(settings, DEFAULTS)


def _ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)


def load_settings() -> dict[str, Any]:
    _ensure_dirs()
    with _LOCK:
        if not SETTINGS_PATH.exists():
            settings = copy.deepcopy(DEFAULTS)
            _write_json(SETTINGS_PATH, settings)
            return settings
        try:
            raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raw = {}
        except Exception:
            raw = {}
        settings = _deep_merge(DEFAULTS, raw)
        settings["schema"] = 6
        # 只保留 QQ 联系人；旧配置里的其他平台键在加载时丢弃。
        contacts = settings.get("contacts")
        qq_names = contacts.get("qq") if isinstance(contacts, dict) else None
        settings["contacts"] = {"qq": _clean_names(qq_names)}
        for field in ("group_names", "ignore_contacts"):
            settings[field] = _clean_names(settings.get(field))
        return _prune_unknown(settings)


def save_settings(settings: dict[str, Any]) -> dict[str, Any]:
    _ensure_dirs()
    with _LOCK:
        merged = _deep_merge(DEFAULTS, settings or {})
        merged["schema"] = 6
        contacts = merged.get("contacts")
        qq_names = contacts.get("qq") if isinstance(contacts, dict) else None
        merged["contacts"] = {"qq": _clean_names(qq_names)}
        for field in ("group_names", "ignore_contacts"):
            merged[field] = _clean_names(merged.get(field))
        merged = _prune_unknown(merged)
        _write_json(SETTINGS_PATH, merged)
        return merged


def _write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def contact_key(name: str) -> str:
    return "".join(str(name or "").split()).lower()


def contact_names(settings: dict[str, Any]) -> list[str]:
    return list((settings.get("contacts") or {}).get("qq", []))


def reply_names(settings: dict[str, Any]) -> list[str]:
    """引擎实际会看的对象：QQ 白名单 + 已开启群回复时的群名单。"""
    names = contact_names(settings)
    if settings.get("group_reply"):
        for name in settings.get("group_names") or []:
            text = str(name or "").strip()
            if text and text not in names:
                names.append(text)
    return names


def is_ignored(settings: dict[str, Any], name: str) -> bool:
    target = str(name or "").strip()
    if not target:
        return False
    for item in settings.get("ignore_contacts") or []:
        text = str(item or "").strip()
        if text and text in target:
            return True
    return False


def is_group(settings: dict[str, Any], name: str) -> bool:
    return str(name or "").strip() in (settings.get("group_names") or [])


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("0", "false", "off", "no", "none", ""):
            return False
        if text in ("1", "true", "on", "yes"):
            return True
    return bool(value)


def contact_option(settings: dict[str, Any], name: str) -> dict[str, Any]:
    """单人设置：enabled / muted / tone / persona。"""
    options = settings.get("contact_options", {})
    key = contact_key(name)
    raw = options.get(key) or options.get(name) or {}
    default = {
        "enabled": True,
        "muted": False,
        "mute_until": 0,
        "tone": "",
        "persona": "",
        "note": "",
        "max_chars": 0,
        "abuse_guard": "",
    }
    default.update(raw if isinstance(raw, dict) else {})
    # 手改配置文件时布尔值可能是字符串；"false" 不能被当成 True。
    default["enabled"] = _as_bool(default.get("enabled"), True)
    default["muted"] = _as_bool(default.get("muted"), False)
    try:
        default["mute_until"] = float(default.get("mute_until") or 0)
    except Exception:
        default["mute_until"] = 0
    try:
        default["max_chars"] = max(0, int(default.get("max_chars") or 0))
    except Exception:
        default["max_chars"] = 0
    return default


def is_muted(option: dict[str, Any]) -> bool:
    if _as_bool(option.get("muted"), False):
        return True
    try:
        return float(option.get("mute_until") or 0) > time.time()
    except Exception:
        return False


def set_contact_option(settings: dict[str, Any], name: str, patch: dict[str, Any]) -> dict[str, Any]:
    key = contact_key(name)
    options = settings.setdefault("contact_options", {})
    current = dict(options.get(key) or {})
    for field in ("enabled", "muted", "mute_until", "tone", "persona", "note", "max_chars", "abuse_guard"):
        if field in patch:
            value = patch[field]
            if field in ("enabled", "muted"):
                value = _as_bool(value, False)
            elif field == "mute_until":
                try:
                    value = float(value or 0)
                except Exception:
                    value = 0
            elif field == "max_chars":
                try:
                    value = max(0, int(value or 0))
                except Exception:
                    value = 0
            current[field] = value
    options[key] = current
    return current


def add_contact(settings: dict[str, Any], name: str) -> bool:
    text = str(name or "").strip()
    if not text:
        return False
    names = settings.setdefault("contacts", {}).setdefault("qq", [])
    if text in names:
        return False
    names.append(text)
    return True


def remove_contact(settings: dict[str, Any], name: str) -> bool:
    names = settings.setdefault("contacts", {}).setdefault("qq", [])
    if name not in names:
        return False
    names.remove(name)
    settings.get("contact_options", {}).pop(contact_key(name), None)
    return True
