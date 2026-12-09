"""新版本地 HTTP API + 静态界面服务。"""
from __future__ import annotations

import base64
import json
import logging
import logging.handlers
import mimetypes
import os
import platform
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import config, model_tools, recognizer, rules, sticker_ai, system_info, vision
from .brain import Brain, BrainError
from .config import APP_DIR
from .engine import AutoEngine

UI_DIR = APP_DIR / "desktop" / "ui"
LOG_DIR = APP_DIR / "logs"


def _setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / "app.log", maxBytes=2 * 1024 * 1024, backupCount=4, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    # 第三方库的 DEBUG 是 COM 指针级洪水（每秒数百行），会把引擎拖到分钟级卡顿；
    # 无论开发者把级别调成什么，这两个库永远只记 WARNING 以上。
    logging.getLogger("uiautomation").setLevel(logging.WARNING)
    logging.getLogger("comtypes").setLevel(logging.WARNING)
    handler.setLevel(logging.DEBUG)
    if not any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers):
        root.addHandler(handler)


_ENGINE = AutoEngine()
_SERVER: ThreadingHTTPServer | None = None
_START_TS = time.time()


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _pkg_version(name: str) -> str | None:
    try:
        module = __import__(name)
        return str(getattr(module, "__version__", "") or "已安装")
    except Exception:
        return None


def _path_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _jsonable(value: Any) -> Any:
    """探针结果里的 tuple / Path 等统一转成能 JSON 序列化的值。"""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, set):
        return sorted(str(v) for v in value)
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _dev_env() -> dict[str, Any]:
    """开发者诊断：进程、路径、引擎内部状态一次看全。"""
    engine = _ENGINE
    root = logging.getLogger()
    now = time.time()
    return {
        "app": "猫助手 4.0",
        "python": platform.python_version(),
        "system": f"{platform.system()} {platform.release()}",
        "pid": os.getpid(),
        "port": _SERVER.server_address[1] if _SERVER else None,
        "uptime_sec": round(now - _START_TS, 1),
        "threads_alive": threading.active_count(),
        "log_level": logging.getLevelName(root.level),
        "settings_bytes": _path_size(config.SETTINGS_PATH),
        "paths": {
            "settings": str(config.SETTINGS_PATH),
            "stats": str(config.STATS_PATH),
            "ledger": str(config.REPLY_STATE_PATH),
            "logs": str(LOG_DIR),
        },
        "packages": {name: _pkg_version(name) for name in
                     ("psutil", "requests", "onnxruntime", "numpy", "PIL")},
        "engine": {
            "running": engine._running,
            "dry_run": engine._dry_run,
            "generation": engine._generation,
            "threads": {str(k): v for k, v in engine._thread_generations.items()},
            "pending": len(engine._pending),
            "armed": sorted(engine._armed),
            "active_name": engine._active_name,
            "started_at": engine._started_at,
            "cooldown_left": {k: round(max(0.0, v - now), 1) for k, v in engine._cooldown.items()},
            "last_scan": dict(engine._last_scan),
            "last_recognition": dict(engine._last_recognition),
        },
        "ledger_entries": len(getattr(engine._ledger, "data", {}) or {}),
    }


def _dev_probe(include_history: bool = True) -> dict[str, Any]:
    """只读探针：看引擎此刻到底从 QQ 窗口读到了什么，绝不发送。"""
    chat = _ENGINE._chat
    hwnd = chat.hwnd()
    if not hwnd:
        return {"found": False}
    rect = vision.window_rect(hwnd)
    minimized = vision.is_minimized(hwnd)
    try:
        title_uia = vision.uia_chat_title(hwnd)
    except Exception as exc:
        title_uia = f"读取失败：{exc}"
    img, _cap_rect = chat.capture(hwnd)
    layout = chat.layout(hwnd, img)
    rows: list[dict[str, Any]] = []
    if layout:
        try:
            parsed = chat.recognizer.parse_rows(img.crop(layout.list_box))
            rows = [{"name": r.name, "preview": r.preview, "clock": r.clock, "y": r.y}
                    for r in parsed[:40]]
        except Exception as exc:
            rows = [{"error": str(exc)}]
    history: list[dict[str, Any]] = []
    if include_history:
        try:
            history = list(vision.read_history(hwnd, 10))
        except Exception as exc:
            history = [{"error": str(exc)}]
    try:
        s_rows, s_source = chat.recognizer.read_sessions(hwnd)
    except Exception as exc:
        s_rows, s_source = [], f"error:{exc}"
    sessions = {
        "source": s_source,
        "count": len(s_rows),
        "rows": [{"name": r.name, "preview": r.preview, "clock": r.clock}
                 for r in s_rows[:40]],
    }
    return _jsonable({
        "found": True,
        "hwnd": hwnd,
        "rect": rect,
        "capture_size": list(img.size),
        "minimized": minimized,
        "title_uia": title_uia,
        "layout": None if not layout else {
            "source": layout.source,
            "split_x": layout.split_x,
            "list_box": layout.list_box,
            "title_box": layout.title_box,
            "chat_box": layout.chat_box,
            "input_box": layout.input_box,
            "search_box": layout.search_box,
        },
        "input_point": chat._input_point(layout) if layout else None,
        "sessions": sessions,
        "rows_source": "ocr",
        "rows": rows,
        "history": history,
    })


class Handler(BaseHTTPRequestHandler):
    server_version = "CatDesk/4.0"
    # HTTP/1.1 + keep-alive：界面每 1.8s 轮询一次，复用连接省掉反复握手。
    protocol_version = "HTTP/1.1"
    # 僵死连接最多占线程 60 秒，不会无限挂着。
    timeout = 60

    def log_message(self, fmt, *args):  # noqa: D401
        logging.getLogger("catdesk.http").debug(fmt, *args)

    # ---------- 工具 ----------
    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            # 表情上传最大 8MB（base64 约 11MB）；再大的请求体直接拒绝，
            # 避免恶意/异常请求把内存吃满。
            if length > 12 * 1024 * 1024:
                raise ApiError("请求体太大", 413)
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError(f"请求格式不对：{exc}") from exc

    def _error(self, exc: Exception) -> None:
        # 出错后不再复用这条连接，防止半截响应被下一个请求读到。
        self.close_connection = True
        try:
            if isinstance(exc, (ApiError, ValueError, RuntimeError, BrainError)):
                self._send_json({"ok": False, "error": str(exc)}, getattr(exc, "status", 400))
            else:
                logging.getLogger("catdesk").exception("api failed")
                self._send_json({"ok": False, "error": f"内部错误：{exc}"}, 500)
        except Exception:
            pass

    def _file(self, path: Path) -> None:
        if not path.exists() or not path.is_file():
            self._send_json({"ok": False, "error": "文件不存在"}, 404)
            return
        data = path.read_bytes()
        mime = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", mime + ("; charset=utf-8" if mime.startswith("text/") or mime in
                                                  ("application/javascript", "application/json") else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # ---------- GET ----------
    def do_GET(self):  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if path == "/api/ping":
                self._send_json({"ok": True, "app": "猫助手 4.0"})
                return
            if path == "/api/state":
                try:
                    since = int((query.get("since") or ["0"])[0])
                except (TypeError, ValueError):
                    raise ApiError("since 参数要是整数") from None
                self._send_json({"ok": True, **_ENGINE.state(since)})
                return
            if path == "/api/settings":
                self._send_json({"ok": True, "settings": config.load_settings()})
                return
            if path == "/api/recognizer":
                self._send_json(recognizer.status(config.load_settings()))
                return
            if path == "/api/models":
                brain = Brain(config.load_settings().get("ai", {}))
                self._send_json({"ok": True, **brain.status(force=True)})
                return
            if path == "/api/memory":
                ai = config.load_settings().get("ai", {})
                self._send_json({"ok": True, "memory": system_info.snapshot(
                    str(ai.get("base_url") or ""), force=bool((query.get("force") or ["0"])[0] == "1")
                )})
                return
            if path == "/api/contacts/scan":
                names = _ENGINE.scan_contacts()
                self._send_json({"ok": True, "names": names})
                return
            if path == "/api/stats":
                self._send_json({"ok": True, "stats": _ENGINE.stats()})
                return
            if path == "/api/history":
                self._send_json({"ok": True, "history": _ENGINE._ledger.snapshot()})
                return
            if path == "/api/rules":
                self._send_json({"ok": True, "rules": config.load_settings().get("rules") or []})
                return
            if path == "/api/stickers":
                self._send_json({"ok": True, "items": vision.qq_favorite_items(),
                                 "builtin": len(vision.STICKER_LABELS)})
                return
            if path == "/api/sticker/status":
                self._send_json(sticker_ai.status(config.load_settings()))
                return
            if path == "/api/models/pull/status":
                self._send_json({"ok": True, **model_tools.pull_status()})
                return
            if path == "/api/logs/open":
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                os.startfile(str(LOG_DIR))  # type: ignore[attr-defined]
                self._send_json({"ok": True})
                return
            if path == "/api/dev/env":
                self._send_json({"ok": True, **_dev_env()})
                return
            if path.startswith("/api"):
                self._send_json({"ok": False, "error": "接口不存在"}, 404)
                return
            self._static(path)
        except Exception as exc:
            self._error(exc)

    def _static(self, path: str) -> None:
        rel = path.lstrip("/") or "index.html"
        target = (UI_DIR / rel).resolve()
        if UI_DIR.resolve() not in target.parents and target != UI_DIR.resolve():
            self._send_json({"ok": False, "error": "路径不允许"}, 403)
            return
        self._file(target)

    # ---------- POST ----------
    def do_POST(self):  # noqa: N802
        try:
            # 只接受本应用界面发来的请求：浏览器跨域网页带不上这个自定义头
            # （会触发预检，而我们不响应预检），挡住恶意网页借 127.0.0.1
            # 伪造发送消息、改设置等写操作。
            if self.headers.get("X-Cat-Client") != "1":
                raise ApiError("缺少客户端标识，请求被拒绝", 403)
            parsed = urlparse(self.path)
            path = parsed.path
            body = self._body()
            if path == "/api/start":
                result = _ENGINE.start(bool(body.get("dry_run", True)))
                self._send_json({"ok": True, **result, "state": _ENGINE.state(0)})
                return
            if path == "/api/stop":
                self._send_json({"ok": True, **_ENGINE.stop(), "state": _ENGINE.state(0)})
                return
            if path == "/api/settings":
                self._save_settings(body.get("settings") or body)
                return
            if path == "/api/contact":
                self._contact(body)
                return
            if path == "/api/rules":
                raw = body.get("rules") if "rules" in body else body
                cleaned = rules.validate_rules(raw if isinstance(raw, list) else [])
                settings = config.load_settings()
                settings["rules"] = cleaned
                settings = config.save_settings(settings)
                _ENGINE.reload(settings)
                self._send_json({"ok": True, "rules": cleaned})
                return
            if path == "/api/list":
                self._list(body)
                return
            if path == "/api/stickers/sync":
                result = vision.sync_qq_favorites()
                self._send_json({"ok": True, **result, "items": vision.qq_favorite_items()})
                return
            if path == "/api/stickers/add":
                self._sticker_add(body)
                return
            if path == "/api/stickers/delete":
                name = str(body.get("name") or "").strip()
                if not name:
                    raise ApiError("缺少表情文件名")
                vision.delete_qq_favorite(name)
                self._send_json({"ok": True, "items": vision.qq_favorite_items()})
                return
            if path == "/api/recognizer/test":
                text = str(body.get("text") or "").strip()
                if not text:
                    raise ApiError("先写一句聊天内容")
                result = recognizer.analyze(
                    text, str(body.get("contact") or "测试联系人"),
                    settings=config.load_settings(), force=True
                )
                self._send_json({"ok": True, **result})
                return
            if path == "/api/recognizer/warm":
                self._send_json({"ok": True, **recognizer.warm(config.load_settings())})
                return
            if path == "/api/models/import":
                result = model_tools.import_gguf(str(body.get("path") or ""), str(body.get("name") or ""))
                self._send_json({"ok": True, **result})
                return
            if path == "/api/models/pull":
                result = model_tools.start_pull(str(body.get("name") or ""))
                self._send_json({"ok": True, **result})
                return
            if path == "/api/models/switch":
                model = str(body.get("model") or "").strip()
                if not model:
                    raise ApiError("先选择模型")
                settings = config.load_settings()
                ai = dict(settings.get("ai") or {})
                backend = str(ai.get("backend") or "ollama").lower()
                old = str(ai.get("model") or "").strip()
                if backend == "ollama":
                    probe = Brain(ai)
                    status = probe.status(force=True)
                    models = status.get("models") or []
                    if model not in models and not any(
                            str(m).split(":")[0] == model for m in models):
                        raise ApiError(f"本机没有模型「{model}」，先下载或导入")
                    if old and old != model:
                        try:
                            old_ai = dict(ai)
                            old_ai["model"] = old
                            Brain(old_ai).unload()
                        except Exception:
                            pass
                ai["model"] = model
                settings["ai"] = ai
                saved = config.save_settings(settings)
                _ENGINE.reload(saved)
                brain = Brain(saved.get("ai", {}))
                warm = brain.warm() if backend == "ollama" else {"ok": True, "model": model}
                logging.info("模型切换：%s -> %s，预热=%s", old or "(无)", model, warm.get("ok"))
                self._send_json({
                    "ok": True,
                    "model": model,
                    "old": old,
                    "warm": warm,
                    "status": brain.status(force=True),
                    "settings": saved,
                    "memory": system_info.snapshot(
                        str(saved.get("ai", {}).get("base_url") or ""), force=True),
                })
                return
            if path == "/api/send":
                name = str(body.get("name") or "").strip()
                text = str(body.get("text") or "").strip()
                if not name:
                    raise ApiError("先选一位联系人")
                self._send_json({"ok": True, **_ENGINE.send_now(name, text)})
                return
            if path == "/api/draft":
                name = str(body.get("name") or "").strip()
                intent = str(body.get("intent") or "").strip()
                if not name:
                    raise ApiError("先选一位联系人")
                self._send_json({"ok": True, **_ENGINE.draft(name, intent)})
                return
            if path == "/api/test":
                self._send_json({"ok": True, **_ENGINE.test_brain(str(body.get("text") or ""))})
                return
            if path == "/api/models/warm":
                brain = Brain(config.load_settings().get("ai", {}))
                result = brain.warm()
                self._send_json({"ok": True, **result, "status": brain.status(force=True)})
                return
            if path == "/api/models/unload":
                brain = Brain(config.load_settings().get("ai", {}))
                self._send_json({"ok": True, **brain.unload()})
                return
            if path == "/api/history/clear":
                _ENGINE._ledger.clear()
                self._send_json({"ok": True})
                return
            if path == "/api/quit":
                self._send_json({"ok": True})
                threading.Thread(target=self._shutdown, daemon=True).start()
                return
            if path == "/api/dev/probe":
                result = _dev_probe(bool(body.get("history", True)))
                self._send_json({"ok": True, "probe": result})
                return
            if path == "/api/dev/log-level":
                self._set_log_level(body)
                return
            if path == "/api/dev/clear-ledger":
                self._clear_ledger()
                return
            if path == "/api/dev/capture":
                self._dev_capture()
                return
            self._send_json({"ok": False, "error": "接口不存在"}, 404)
        except Exception as exc:
            self._error(exc)

    def _save_settings(self, incoming: dict[str, Any]) -> None:
        if "rules" in incoming:
            incoming["rules"] = rules.validate_rules(incoming.get("rules") or [])
        settings = config.save_settings(incoming)
        _ENGINE.reload(settings)
        self._send_json({"ok": True, "settings": settings})

    def _sticker_add(self, body: dict[str, Any]) -> None:
        filename = str(body.get("filename") or "").strip()
        suffix = Path(filename).suffix.lower()
        if suffix not in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
            raise ApiError("只支持 png / jpg / gif / webp 图片")
        raw = str(body.get("data") or "")
        if "," in raw and raw.split(",", 1)[0].startswith("data:"):
            raw = raw.split(",", 1)[1]
        try:
            data = base64.b64decode(raw, validate=True)
        except Exception as exc:
            raise ApiError(f"图片数据不对：{exc}") from exc
        if len(data) > 8 * 1024 * 1024:
            raise ApiError("图片超过 8MB")
        name = vision.add_qq_favorite(data, suffix)
        self._send_json({"ok": True, "name": name, "items": vision.qq_favorite_items()})

    def _list(self, body: dict[str, Any]) -> None:
        field = str(body.get("field") or "")
        if field not in ("group_names", "ignore_contacts"):
            raise ApiError("名单类型不对")
        value = str(body.get("value") or "").strip()
        action = str(body.get("action") or "add")
        settings = config.load_settings()
        values = list(settings.get(field) or [])
        if action == "add":
            if not value:
                raise ApiError("名单内容不能为空")
            if value in values:
                raise ApiError(f"「{value}」已经在名单里了")
            values.append(value)
        elif action == "remove":
            values = [v for v in values if v != value]
        else:
            raise ApiError("未知操作")
        settings[field] = values
        settings = config.save_settings(settings)
        _ENGINE.reload(settings)
        self._send_json({"ok": True, "settings": settings})

    def _contact(self, body: dict[str, Any]) -> None:
        settings = config.load_settings()
        name = str(body.get("name") or "").strip()
        action = str(body.get("action") or "add")
        if not name:
            raise ApiError("联系人名字不能为空")
        if action == "add":
            if not config.add_contact(settings, name):
                raise ApiError(f"「{name}」已经在列表里了")
        elif action == "remove":
            config.remove_contact(settings, name)
        elif action == "update":
            config.set_contact_option(settings, name, body.get("options") or {})
        else:
            raise ApiError("未知操作")
        settings = config.save_settings(settings)
        _ENGINE.reload(settings)
        self._send_json({"ok": True, "settings": settings, "contacts": config.contact_names(settings)})

    @staticmethod
    def _shutdown() -> None:
        try:
            _ENGINE.stop()
        finally:
            if _SERVER:
                _SERVER.shutdown()

    # ---------- 开发者工具 ----------
    def _set_log_level(self, body: dict[str, Any]) -> None:
        level = str(body.get("level") or "").upper()
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ApiError("日志级别只能是 DEBUG / INFO / WARNING / ERROR")
        # 只调 catdesk 自己的日志级别：root 保持 INFO，避免第三方库 DEBUG 洪水拖慢引擎。
        for name in ("catdesk", "qqscreen"):
            logging.getLogger(name).setLevel(level)
        logging.getLogger("catdesk").info("日志级别已切换为 %s", level)
        self._send_json({"ok": True, "level": level})

    def _clear_ledger(self) -> None:
        ledger = _ENGINE._ledger
        with ledger._lock:
            ledger.data = {}
            ledger._save()
        logging.getLogger("catdesk").info("回复台账已由开发者选项清空")
        self._send_json({"ok": True, "entries": 0})

    def _dev_capture(self) -> None:
        hwnd = _ENGINE._chat.hwnd()
        if not hwnd:
            raise ApiError("没找到 QQ 窗口，先打开 QQ 主界面")
        img, _rect = vision.capture_window(hwnd)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LOG_DIR / f"dev-capture-{datetime.now():%Y%m%d-%H%M%S}.png"
        img.save(path)
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
        except Exception:
            pass
        self._send_json({"ok": True, "path": str(path), "size": list(img.size)})


def run(port: int = 47830) -> None:
    global _SERVER
    _setup_logging()
    if not UI_DIR.exists():
        raise SystemExit(f"界面目录不存在：{UI_DIR}")
    _SERVER = ThreadingHTTPServer(("127.0.0.1", int(port)), Handler)
    logging.getLogger("catdesk").info("API listening on http://127.0.0.1:%s", port)
    try:
        _SERVER.serve_forever()
    finally:
        _ENGINE.stop()
        _SERVER.server_close()


if __name__ == "__main__":
    p = 47830
    if "--port" in sys.argv:
        p = int(sys.argv[sys.argv.index("--port") + 1])
    run(p)
