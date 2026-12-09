"""运行资源快照：系统内存、NVIDIA 显存、Ollama 已加载模型。"""
from __future__ import annotations

import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import psutil
import requests

_LOCK = threading.RLock()
_CACHE: tuple[float, dict[str, Any]] | None = None
_CACHE_SECONDS = 2.5


def _mb(value: Any) -> int:
    try:
        return max(0, int(round(float(value))))
    except Exception:
        return 0


def _query_gpu() -> dict[str, Any]:
    exe = shutil.which("nvidia-smi") or r"C:\Windows\System32\nvidia-smi.exe"
    if not exe or not Path(exe).is_file():
        return {"available": False, "error": "未找到 nvidia-smi"}
    try:
        proc = subprocess.run(
            [
                exe,
                "--query-gpu=name,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu,driver_version",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        return {"available": False, "error": f"读取显存失败：{exc}"}
    if proc.returncode != 0:
        error = (proc.stderr or proc.stdout or "nvidia-smi 返回错误").strip()
        return {"available": False, "error": error[:200]}
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return {"available": False, "error": "nvidia-smi 没有返回数据"}
    parts = [p.strip() for p in lines[0].split(",")]
    if len(parts) < 7:
        return {"available": False, "error": "nvidia-smi 数据格式不完整"}
    total = _mb(parts[1])
    used = _mb(parts[2])
    free = _mb(parts[3])
    try:
        temperature = round(float(parts[5]), 1)
    except (TypeError, ValueError):
        temperature = None
    return {
        "available": True,
        "name": parts[0],
        "total_mb": total,
        "used_mb": used,
        "free_mb": free if free else max(0, total - used),
        "percent": round(used / total * 100, 1) if total else 0,
        "util_percent": _mb(parts[4]),
        "temperature_c": temperature,
        "driver": parts[6],
    }


def _query_ollama(base_url: str) -> dict[str, Any]:
    base = str(base_url or "http://127.0.0.1:11434").rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    try:
        resp = requests.get(base + "/api/ps", timeout=2.5)
        resp.raise_for_status()
        raw = resp.json().get("models", [])
    except Exception as exc:
        return {"available": False, "error": f"连不上 Ollama：{exc}", "models": []}
    models: list[dict[str, Any]] = []
    total_vram = 0
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        size = int(item.get("size") or 0)
        size_vram = int(item.get("size_vram") or 0)
        total_vram += size_vram
        models.append({
            "name": str(item.get("name") or item.get("model") or ""),
            "size": size,
            "size_vram": size_vram,
            "parameter_size": str(details.get("parameter_size") or ""),
            "quantization": str(details.get("quantization_level") or ""),
            "expires_at": str(item.get("expires_at") or ""),
            "context_length": int(item.get("context_length") or 0),
        })
    return {
        "available": True,
        "models": models,
        "total_vram": total_vram,
        "total_size": sum(int(m["size"]) for m in models),
    }


def snapshot(base_url: str = "", force: bool = False) -> dict[str, Any]:
    global _CACHE
    now = time.time()
    with _LOCK:
        if not force and _CACHE and now - _CACHE[0] < _CACHE_SECONDS:
            return _CACHE[1]
        vm = psutil.virtual_memory()
        ram = {
            "total_mb": _mb(vm.total / 1024 / 1024),
            "used_mb": _mb(vm.used / 1024 / 1024),
            "free_mb": _mb(vm.available / 1024 / 1024),
            "percent": round(float(vm.percent), 1),
        }
        result = {
            "ok": True,
            "ts": now,
            "ram": ram,
            "gpu": _query_gpu(),
            "ollama": _query_ollama(base_url),
        }
        _CACHE = (now, result)
        return result
