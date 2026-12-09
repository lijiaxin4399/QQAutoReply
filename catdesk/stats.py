"""回复统计。按自然日归零，同时保留累计。"""
from __future__ import annotations

import json
import os
import threading
from datetime import date
from typing import Any

from . import config


class Stats:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.data = self._load()

    @staticmethod
    def _blank() -> dict[str, Any]:
        return {"date": date.today().isoformat(), "today": 0, "today_by": {}, "total": 0, "total_by": {}}

    def _load(self) -> dict[str, Any]:
        try:
            raw = json.loads(config.STATS_PATH.read_text(encoding="utf-8"))
            return self._normalize(raw)
        except Exception:
            return self._blank()

    @staticmethod
    def _normalize(raw: Any) -> dict[str, Any]:
        data = Stats._blank()
        if not isinstance(raw, dict):
            return data
        today = date.today().isoformat()
        # 累计总数跨天保留；只有“今日”在换日时归零。
        for key in ("today", "total"):
            try:
                data[key] = max(0, int(raw.get(key) or 0))
            except Exception:
                data[key] = 0
        for key in ("today_by", "total_by"):
            bucket = raw.get(key)
            if isinstance(bucket, dict):
                data[key] = {}
                for name, count in bucket.items():
                    try:
                        value = int(count or 0)
                    except Exception:
                        continue
                    if value > 0:
                        data[key][str(name)] = value
        if str(raw.get("date") or "") != today:
            data["today"] = 0
            data["today_by"] = {}
        data["date"] = today
        return data

    def _save(self) -> None:
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = config.STATS_PATH.with_suffix(config.STATS_PATH.suffix + ".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, config.STATS_PATH)
        except Exception:
            pass

    def _rollover(self) -> None:
        today = date.today().isoformat()
        if self.data.get("date") == today:
            return
        self.data["date"] = today
        self.data["today"] = 0
        self.data["today_by"] = {}
        self._save()

    def record(self, contact: str, count: int = 1) -> None:
        with self._lock:
            self._rollover()
            self.data["today"] = int(self.data.get("today", 0)) + count
            self.data["total"] = int(self.data.get("total", 0)) + count
            for bucket in ("today_by", "total_by"):
                mapping = self.data.setdefault(bucket, {})
                if not isinstance(mapping, dict):
                    mapping = {}
                    self.data[bucket] = mapping
                mapping[contact] = int(mapping.get(contact, 0)) + count
            self._save()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._rollover()
            return json.loads(json.dumps(self.data, ensure_ascii=False))
