"""识别增强：CPU 小模型做聊天语义理解，OCR 模型选择也放这里。

设计原则：
- 只做“理解/标注”，不改写原始聊天文本，避免小模型幻觉污染台账去重。
- 语义模型强制 num_gpu=0，走 CPU，不跟主回复模型抢显存。
- 任何失败都返回 ok=False，由引擎继续使用原始 OCR 结果，不影响回复。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import requests

from . import config

LOG = logging.getLogger("catdesk.recognizer")
BASE_DIR = Path(__file__).resolve().parents[1]
MODEL_DIR = BASE_DIR / "models" / "ocr"

# PP-OCRv5 mobile: 16 MB，CPU 约 2~3 秒读一整块聊天区；比默认 v4 更小更快，
# 对中文标点、表情符号和部分生僻字的识别更稳。
OCR_V5_MODEL = MODEL_DIR / "ch_PP-OCRv5_rec_mobile.onnx"
# PP-OCRv5 server: 精度更高、体积更大；存在时优先用于 OCR 兜底重读。
OCR_V5_SERVER = MODEL_DIR / "ch_PP-OCRv5_rec_server.onnx"

DEFAULT_SEMANTIC_MODEL = "qwen2.5:1.5b"
FALLBACK_SEMANTIC_MODEL = "qwen2.5:0.5b"

_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_LAST: dict[str, Any] = {}
_STATS = {"calls": 0, "errors": 0, "total_ms": 0, "last_ms": 0}
_TAGS_CACHE: tuple[float, list[str]] | None = None
_PS_CACHE: tuple[float, dict[str, dict[str, Any]]] | None = None

_ALLOWED_INTENTS = ("打招呼", "提问", "邀约", "撒娇", "抱怨", "分享", "表达情绪", "媒体", "其他")
_ALLOWED_TONES = ("平静", "俏皮", "开心", "低落", "生气", "热情", "暧昧", "其他")
_INTENT_ALIASES = {
    "问候": "打招呼", "寒暄": "打招呼", "招呼": "打招呼",
    "询问": "提问", "问题": "提问", "求助": "提问", "请教": "提问",
    "邀请": "邀约", "约请": "邀约", "约": "邀约",
    "吐槽": "抱怨", "不满": "抱怨", "指责": "抱怨",
    "分享心情": "表达情绪", "情绪": "表达情绪", "倾诉": "表达情绪",
    "图片": "媒体", "表情": "媒体", "表情包": "媒体", "视频": "媒体",
}
_TONE_ALIASES = {
    "平和": "平静", "温和": "平静", "普通": "平静",
    "高兴": "开心", "愉快": "开心", "兴奋": "开心", "喜悦": "开心",
    "难过": "低落", "疲惫": "低落", "失落": "低落", "沮丧": "低落",
    "愤怒": "生气", "火大": "生气", "恼火": "生气",
    "亲昵": "暧昧", "挑逗": "暧昧", "黏人": "暧昧",
    "无语": "其他", "无奈": "其他", "冷淡": "其他",
}


def ocr_model_info() -> dict[str, Any]:
    """返回当前实际会用的 OCR 识别模型。"""
    override = str(os.environ.get("QQAUTO_OCR_REC_MODEL") or "").strip()
    if override:
        path = Path(override)
        if path.exists():
            return {
                "available": True,
                "name": path.stem,
                "path": str(path),
                "size": path.stat().st_size,
                "engine": "onnxruntime-cpu",
                "note": "环境变量指定",
            }
    if OCR_V5_SERVER.exists():
        return {
            "available": True,
            "name": "PP-OCRv5 server",
            "path": str(OCR_V5_SERVER),
            "size": OCR_V5_SERVER.stat().st_size,
            "engine": "onnxruntime-cpu",
            "note": "高精度模型（OCR 兜底优先）",
        }
    if OCR_V5_MODEL.exists():
        return {
            "available": True,
            "name": "PP-OCRv5 mobile",
            "path": str(OCR_V5_MODEL),
            "size": OCR_V5_MODEL.stat().st_size,
            "engine": "onnxruntime-cpu",
            "note": "高精度轻量模型",
        }
    return {
        "available": False,
        "name": "PP-OCRv4 mobile (内置)",
        "path": "",
        "size": 0,
        "engine": "onnxruntime-cpu",
        "note": "未找到 v5 模型，回退到 RapidOCR 内置模型",
    }


def _base_url(settings: dict[str, Any] | None = None) -> str:
    ai = (settings or config.load_settings()).get("ai") or {}
    return str(ai.get("base_url") or "http://127.0.0.1:11434").rstrip("/")


def _tags(base_url: str) -> list[str]:
    global _TAGS_CACHE
    now = time.time()
    if _TAGS_CACHE and now - _TAGS_CACHE[0] < 4.0:
        return list(_TAGS_CACHE[1])
    try:
        resp = requests.get(base_url.rstrip("/") + "/api/tags", timeout=2.5)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}")
        models = [str(item.get("name") or "") for item in (resp.json().get("models") or [])]
        _TAGS_CACHE = (now, models)
        return models
    except Exception:
        return []


def _ps(base_url: str) -> dict[str, dict[str, Any]]:
    global _PS_CACHE
    now = time.time()
    if _PS_CACHE and now - _PS_CACHE[0] < 2.0:
        return dict(_PS_CACHE[1])
    try:
        resp = requests.get(base_url.rstrip("/") + "/api/ps", timeout=2.5)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}")
        rows = {}
        for item in resp.json().get("models") or []:
            name = str(item.get("name") or "")
            if name:
                rows[name] = {
                    "size": int(item.get("size") or 0),
                    "size_vram": int(item.get("size_vram") or 0),
                    "expires_at": str(item.get("expires_at") or ""),
                }
        _PS_CACHE = (now, rows)
        return rows
    except Exception:
        return {}


def _settings_cfg(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    values = (settings or config.load_settings()).get("recognizer") or {}
    return {
        "enabled": bool(values.get("enabled", True)),
        "model": str(values.get("model") or DEFAULT_SEMANTIC_MODEL).strip(),
        "fallback_model": str(values.get("fallback_model") or FALLBACK_SEMANTIC_MODEL).strip(),
        "timeout": max(3.0, min(30.0, float(values.get("timeout", 8) or 8))),
        "keep_alive": str(values.get("keep_alive") or "10m"),
        "min_chars": max(1, min(40, int(values.get("min_chars", 2) or 2))),
    }


def _choose_model(cfg: dict[str, Any], models: list[str]) -> str:
    wanted = cfg["model"]
    if not models:
        return wanted
    if wanted in models:
        return wanted
    short = wanted.split(":", 1)[0]
    matches = [m for m in models if m.split(":", 1)[0] == short]
    if matches:
        return matches[0]
    fallback = cfg["fallback_model"]
    if fallback in models:
        return fallback
    return wanted


def status(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """给 UI / API 用的识别增强状态。"""
    settings = settings or config.load_settings()
    cfg = _settings_cfg(settings)
    base = _base_url(settings)
    models = _tags(base)
    model = _choose_model(cfg, models)
    loaded = _ps(base)
    info = ocr_model_info()
    load_info = loaded.get(model) or {}
    semantic_available = bool(models) and model in models
    return {
        "ok": True,
        "enabled": cfg["enabled"],
        "ocr": info,
        "semantic": {
            "enabled": cfg["enabled"],
            "model": model,
            "configured_model": cfg["model"],
            "available": semantic_available,
            "cpu_only": True,
            "loaded": bool(load_info),
            "size": int(load_info.get("size") or 0),
            "size_vram": int(load_info.get("size_vram") or 0),
            "expires_at": str(load_info.get("expires_at") or ""),
            "timeout": cfg["timeout"],
            "models": models,
        },
        "stats": dict(_STATS),
        "last": dict(_LAST),
    }


def _clean_json(raw: str) -> dict[str, Any]:
    text = str(raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    data = json.loads(text)
    return data if isinstance(data, dict) else {}


def _bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in ("true", "1", "yes", "y", "需要", "是"):
        return True
    if text in ("false", "0", "no", "n", "不需要", "否"):
        return False
    return default


def _label(value: Any, allowed: tuple[str, ...], aliases: dict[str, str] | None = None,
           default: str = "其他") -> str:
    text = str(value or "").strip()
    if text in allowed:
        return text
    if aliases:
        for key, mapped in aliases.items():
            if text == key or key in text:
                return mapped
        for key, mapped in aliases.items():
            if text in key:
                return mapped
    for item in allowed:
        if item in text:
            return item
    return default


def _prompt(text: str, contact: str, history: list[dict[str, str]] | None = None) -> str:
    body = text.strip()[:1200]
    context = ""
    for row in (history or [])[-5:]:
        who = "我" if str(row.get("role") or "") == "me" else "对方"
        line = re.sub(r"\s+", " ", str(row.get("text") or "")).strip()
        if line and line != text.strip():
            context += f"{who}：{line[:80]}\n"
    context_block = f"\n[最近对话]\n{context}[/最近对话]\n" if context else ""
    return f"""你是聊天语义识别助手，只做理解，不改写原文，不编造事实。

阅读下面这条（或多条）来自聊天窗口的消息，判断对方的意思和语气。
只输出 JSON，字段固定：
{{"intent":"...","tone":"...","need_reply":true,"summary":"..."}}

意图判断规则：
- 打招呼：寒暄、问“在吗/忙吗/你好”，没有提出具体事情。
- 提问：在问一个具体问题、要一个答案。
- 邀约：明确提出见面、约会、一起做某事或约时间；只问“在吗”不算邀约。
- 撒娇：带亲昵、求关注、故意黏人的表达。
- 抱怨：对某人/某事表达不满或指责；单纯说自己累、难过算“表达情绪”。
- 分享：讲自己发生的事、发见闻、转述内容。
- 表达情绪：主要是在表达开心、难过、生气、无语等情绪，不针对具体人提要求。
- 媒体：只有图片、表情包、视频等，没有可读文字。
- 其他：无法归入以上类别。

语气判断规则：
- 平静：普通陈述、没有明显情绪。
- 俏皮：玩笑、调侃、轻松打趣。
- 开心：明确高兴、兴奋。
- 低落：疲惫、难过、没精神。
- 生气：不满、指责、发火。
- 热情：积极、主动、期待。
- 暧昧：亲昵、试探、带恋爱意味。
- 其他：无法判断。

其它要求：
- need_reply 是布尔值：对方明显在等回应为 true；纯通知、媒体、已结束的话题可为 false。
- summary 不超过 30 个字，概括对方意思，不要逐字复述。
- 不要解释，不要输出 JSON 以外的任何文字。

[联系人]
对方（正在和你聊天的人）：{contact or "对方"}
{context_block}
[消息]
{body}

摘要要用“对方……”的口吻，不要写联系人的名字，也不要把联系人写成被邀请的人。
"""


def _cache_key(text: str, model: str, contact: str = "",
               history: list[dict[str, str]] | None = None) -> str:
    context = "|".join(
        f"{row.get('role')}:{str(row.get('text') or '')[:80]}"
        for row in (history or [])[-5:]
    )
    raw = f"{model}\x1f{contact}\x1f{text.strip()}\x1f{context}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def analyze(text: str, contact: str = "", history: list[dict[str, str]] | None = None,
            settings: dict[str, Any] | None = None, force: bool = False) -> dict[str, Any]:
    """用 CPU 小模型识别聊天语义。失败时静默返回错误，不抛异常。"""
    cfg = _settings_cfg(settings)
    value = str(text or "").strip()
    if not force and not cfg["enabled"]:
        return {"ok": False, "skipped": True, "error": "识别增强未开启"}
    if len(value) < cfg["min_chars"]:
        # 纯标点（？/！/……）也是完整消息，语义识别不该因“太短”跳过。
        from .vision import _is_punct_only
        if not _is_punct_only(value):
            return {"ok": False, "skipped": True, "error": "消息太短，跳过"}
    if len(value) > 1600:
        value = value[:1600]

    base = _base_url(settings)
    models = _tags(base)
    model = _choose_model(cfg, models)
    if models and model not in models:
        return {"ok": False, "error": f"本机没有语义模型 {model}"}

    key = _cache_key(value, model, contact, history)
    now = time.time()
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and now - cached[0] < 300 and not force:
            return dict(cached[1])

    prompt = _prompt(value, contact, history)
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "你是聊天语义识别助手，只输出严格 JSON，不编造内容。"},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "format": "json",
        "keep_alive": cfg["keep_alive"],
        "options": {
            "temperature": 0,
            "num_ctx": 2048,
            "num_predict": 160,
            "num_gpu": 0,          # 强制 CPU，避免和主模型抢显存
            "num_thread": max(2, min(8, (os.cpu_count() or 4) // 2)),
        },
    }
    started = time.time()
    try:
        resp = requests.post(base.rstrip("/") + "/api/chat", json=payload, timeout=cfg["timeout"])
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:160]}")
        raw = str(resp.json().get("message", {}).get("content") or "")
        data = _clean_json(raw)
        intent = _label(data.get("intent"), _ALLOWED_INTENTS, _INTENT_ALIASES)
        tone = _label(data.get("tone"), _ALLOWED_TONES, _TONE_ALIASES)
        summary = re.sub(r"\s+", " ", str(data.get("summary") or "")).strip().strip("“”\"'")
        summary = re.sub(r"^(摘要|总结)[:：]\s*", "", summary)
        if contact and contact in summary:
            summary = summary.replace(contact, "你")
        if summary and not summary.startswith("对方"):
            summary = "对方：" + summary
        summary = summary[:40]
        if not summary:
            raise RuntimeError("模型没有给出摘要")
        result = {
            "ok": True,
            "model": model,
            "cpu_only": True,
            "intent": intent,
            "tone": tone,
            "need_reply": _bool(data.get("need_reply"), True),
            "summary": summary,
            "latency_ms": int((time.time() - started) * 1000),
        }
        with _LOCK:
            _CACHE[key] = (time.time(), result)
            if len(_CACHE) > 240:
                for old_key in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:60]:
                    _CACHE.pop(old_key, None)
            _STATS["calls"] += 1
            _STATS["last_ms"] = result["latency_ms"]
            _STATS["total_ms"] += result["latency_ms"]
            _LAST.clear()
            _LAST.update(result)
        LOG.debug("识别助手：%s / %s / %sms / %s", intent, tone, result["latency_ms"], summary)
        return result
    except Exception as exc:
        with _LOCK:
            _STATS["errors"] += 1
            _LAST.clear()
            _LAST.update({"ok": False, "error": str(exc), "model": model, "ts": time.time()})
        LOG.debug("识别助手失败：%s", exc)
        return {"ok": False, "model": model, "error": str(exc)}


def warm(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """预热 CPU 语义模型；用最短输出，只为了让 Ollama 把它加载进内存。"""
    result = analyze("你好，今天怎么样？", "预热", settings=settings, force=True)
    return {"ok": bool(result.get("ok")), **result}
