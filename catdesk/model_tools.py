"""Ollama 模型管理：导入本地 GGUF、后台 pull、状态查询。"""
from __future__ import annotations

import copy
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

from .config import APP_DIR

MODEL_IMPORT_DIR = APP_DIR / "models" / "imports"
_PULL_LOCK = threading.Lock()
_PULL_STATE: dict[str, Any] = {"running": False, "name": "", "message": "", "ok": False, "error": ""}


def ollama_bin() -> str:
    for candidate in (
        Path(r"D:\Apps\Ollama\ollama.exe"),
        Path.home() / "AppData" / "Local" / "Programs" / "Ollama" / "ollama.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("ollama")
    if found:
        return found
    raise RuntimeError("找不到 ollama.exe，请确认 Ollama 安装在 D:\\Apps\\Ollama")


def safe_model_name(raw: str, fallback: str = "imported-model") -> str:
    text = re.sub(r"\.gguf$", "", str(raw or "").strip(), flags=re.I)
    text = re.sub(r"[^A-Za-z0-9._/:\-]+", "-", text).strip("-.:/")
    return text or fallback


def import_gguf(path: str, name: str = "") -> dict[str, Any]:
    src = Path(str(path or "")).expanduser()
    if not src.is_file():
        raise RuntimeError("找不到要导入的 .gguf 文件")
    if src.suffix.lower() != ".gguf":
        raise RuntimeError("目前支持导入单个 .gguf 文件")
    candidate = safe_model_name(name or src.stem)
    exe = ollama_bin()
    MODEL_IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    modelfile = MODEL_IMPORT_DIR / (re.sub(r"[^A-Za-z0-9._-]+", "_", candidate) + ".Modelfile")
    modelfile.write_text(f'FROM "{src.as_posix()}"\n', encoding="utf-8")
    proc = subprocess.run(
        [exe, "create", candidate, "-f", str(modelfile)],
        cwd=str(APP_DIR), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=900,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "ollama create 失败").strip()[:500])
    return {"ok": True, "model": candidate, "path": str(src), "output": (proc.stdout or "").strip()[:500]}


def start_pull(name: str) -> dict[str, Any]:
    model = safe_model_name(name, "")
    if not model:
        raise RuntimeError("先写要下载的模型名，例如 qwen3.5:4b")
    with _PULL_LOCK:
        if _PULL_STATE.get("running"):
            raise RuntimeError(f"正在下载 {_PULL_STATE.get('name')}，等它完成")
        _PULL_STATE.update({"running": True, "name": model, "message": "准备下载…", "ok": False, "error": ""})
    threading.Thread(target=_pull_worker, args=(model,), name="ollama-pull", daemon=True).start()
    return {"ok": True, "name": model}


def _pull_worker(model: str) -> None:
    proc = None
    try:
        exe = ollama_bin()
        proc = subprocess.Popen(
            [exe, "pull", model], cwd=str(APP_DIR),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        tail = ""
        assert proc.stdout is not None
        for line in proc.stdout:
            tail = line.strip() or tail
            with _PULL_LOCK:
                _PULL_STATE["message"] = tail[-300:]
        code = proc.wait(timeout=3600)
        with _PULL_LOCK:
            _PULL_STATE["ok"] = code == 0
            _PULL_STATE["error"] = "" if code == 0 else f"ollama pull 退出码 {code}"
            _PULL_STATE["message"] = "下载完成" if code == 0 else _PULL_STATE["error"]
            _PULL_STATE["running"] = False
    except Exception as exc:
        with _PULL_LOCK:
            _PULL_STATE.update({"running": False, "ok": False, "error": str(exc), "message": str(exc)})
    finally:
        # 超时或读输出异常时子进程可能还在下载；杀掉，不留孤儿进程。
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


def pull_status() -> dict[str, Any]:
    with _PULL_LOCK:
        return copy.deepcopy(_PULL_STATE)
