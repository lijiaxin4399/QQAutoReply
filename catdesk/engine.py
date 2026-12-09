"""自动回复引擎：轮询会话列表 → 找未回复消息 → 调 AI → 发送 → 记账。

默认补回名单里还没回复的消息（包括启动前、引擎停止期间和最后一条是自己发的
情况）；用“最近一次自动回复的位置 + 持久化台账”去重，避免把同一段聊天重复回。
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import random
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config, recognizer, rules, sticker_ai, vision
from .brain import Brain, BrainError
from .chat import (
    ChatWindow, _norm, arm_abort, clear_task_abort, disarm_abort, set_task_abort,
)
from .stats import Stats
from .vision import Row

LOG = logging.getLogger("catdesk")
SENDER_PREFIX_RE = re.compile(r"^[^：:\s]{1,20}[：:]")


class ReplyLedger:
    """持久化回复台账，判断“这条是不是已经回过了”。"""

    def __init__(self, path=None) -> None:
        self.path = Path(path) if path else config.REPLY_STATE_PATH
        self._lock = threading.RLock()
        self.data: dict[str, dict] = {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.data = raw
        except Exception:
            self.data = {}

    def _save(self) -> None:
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:
            pass

    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            return json.loads(json.dumps(self.data, ensure_ascii=False))

    def clear(self) -> None:
        with self._lock:
            self.data = {}
            self._save()

    def last_reply_index(self, name: str, history: list[dict[str, str]]) -> int:
        """找出聊天记录里“最近一次自动回复”的位置。

        这个位置之后收到的对方消息，才算还没补发的消息；
        之前的消息即使没有逐条记账，也已经被那轮回复覆盖。
        """
        with self._lock:
            rec = self.data.get(name)
            if not isinstance(rec, dict):
                return -1
            reply = str(rec.get("reply", "") or "").strip()
            if not reply or not history:
                return -1
            indexes = [
                i for i, msg in enumerate(history)
                if msg.get("role") == "me"
                and vision._reply_matches(str(msg.get("text", "") or ""), reply)
            ]
            return max(indexes) if indexes else -1

    @staticmethod
    def _rec_ts(rec: dict) -> float:
        try:
            return float(rec.get("ts") or 0)
        except (TypeError, ValueError):
            return 0.0

    def already(self, name: str, text: str, history: list[dict[str, str]] | None = None,
                texts: list[str] | None = None) -> bool:
        with self._lock:
            rec = self.data.get(name)
            if not isinstance(rec, dict):
                return False
            items = [str(t or "").strip() for t in (texts or []) if str(t or "").strip()]
            if not items:
                items = [str(text or "").strip()]
            recorded = [str(rec.get("text", "") or "")]
            recorded.extend(str(t or "") for t in (rec.get("texts") or []))
            recorded = [t for t in recorded if t]
            if not recorded:
                return False
            if not all(any(vision._same_message(it, rt) for rt in recorded) for it in items):
                return False
            if rec.get("baseline"):
                if history:
                    last_idx = -1
                    for i, m in enumerate(history):
                        if m.get("role") == "them" and any(
                                vision._same_message(str(m.get("text", "") or ""), it) for it in items):
                            last_idx = i
                    if last_idx >= 0 and any(m.get("role") == "me" for m in history[last_idx + 1:]):
                        return True
                return False
            reply = str(rec.get("reply", "") or "")
            if not reply:
                return time.time() - self._rec_ts(rec) < 6 * 3600
            if history:
                last_idx = -1
                for i, m in enumerate(history):
                    if m.get("role") != "them":
                        continue
                    mt = str(m.get("text", "") or "").strip()
                    if mt and any(vision._same_message(mt, it) for it in items):
                        last_idx = i
                if last_idx >= 0:
                    reply_idxs = [i for i, m in enumerate(history)
                                  if m.get("role") == "me"
                                  and vision._reply_matches(str(m.get("text", "") or ""), reply)]
                    if any(i > last_idx for i in reply_idxs):
                        return True
                    if any(i < last_idx for i in reply_idxs):
                        return False
                    if any(m.get("role") == "them"
                           and str(m.get("text", "") or "").strip()
                           and not any(vision._same_message(str(m.get("text", "") or ""), it) for it in items)
                           for m in history[last_idx + 1:]):
                        return False
            if time.time() - self._rec_ts(rec) < 300:
                return True
            if history:
                recent = history[-4:]
                if any(m.get("role") == "me"
                       and vision._reply_matches(str(m.get("text", "") or ""), reply)
                       for m in recent):
                    return True
            return False

    @staticmethod
    def _sig(text: str, ordinal: int = 0) -> str:
        s = re.sub(r"\s+", "", str(text or "")).lower()
        # 媒体占位（[动画表情] 等）每条都长一样，靠出现序号区分第几张；
        # 空文本同理。普通文本本身足够唯一，不加序号。
        # [语音] 不在 _MEDIA_TOKENS 里，但它同样是“每条长得一样”的占位：
        # 不按序号区分的话，回过第一条语音后，后面每条语音都会被误判成已回过。
        placeholder = bool(re.fullmatch(r"\[[^\[\]]{1,6}\]", s))
        if not s or s in vision._MEDIA_TOKENS or placeholder:
            s = f"{s}#{ordinal}"
        return s

    def unclaimed(self, name: str, items: list[str],
                  ordinals: list[int] | None = None) -> list[int]:
        """消息级去重：返回还没回过的对方消息的下标。

        只记「最后一条回复」不够：批次会随历史增量长大（先回语音、下一轮
        语音+表情一起又算未回），靠比对整批文本判重会漏。逐条签名认领才稳。
        """
        with self._lock:
            rec = self.data.get(name)
            claimed = set()
            if isinstance(rec, dict):
                for entry in rec.get("claims") or []:
                    if isinstance(entry, dict):
                        claimed.add(str(entry.get("sig") or ""))
                    else:
                        claimed.add(str(entry or ""))
                # 升级前的旧台账没有 claims：把最后回过的那批也算已认领，
                # 避免升级后第一轮把旧消息再回一遍。
                for old in [rec.get("text")] + list(rec.get("texts") or []):
                    if old:
                        claimed.add(self._sig(old))
                        claimed.add(self._sig(old, 0))
            out = []
            for i, it in enumerate(items):
                ordinal = ordinals[i] if ordinals and i < len(ordinals) else 0
                sig = self._sig(it, ordinal)
                if sig and sig not in claimed:
                    out.append(i)
            return out

    def claim(self, name: str, items: list[str],
              ordinals: list[int] | None = None) -> None:
        with self._lock:
            rec = self.data.get(name)
            if not isinstance(rec, dict):
                rec = {}
                self.data[name] = rec
            claims = rec.get("claims")
            if not isinstance(claims, list):
                claims = []
            now = time.time()
            have = {str(e.get("sig") or "") for e in claims if isinstance(e, dict)}
            for i, it in enumerate(items):
                ordinal = ordinals[i] if ordinals and i < len(ordinals) else 0
                sig = self._sig(it, ordinal)
                if sig and sig not in have:
                    claims.append({"sig": sig, "ts": now})
                    have.add(sig)
            rec["claims"] = claims[-80:]
            self._save()

    def mark(self, name: str, text: str, reply: str, texts: list[str] | None = None) -> None:
        with self._lock:
            items = [str(t or "").strip() for t in (texts or []) if str(t or "").strip()]
            if not items:
                items = [str(text or "").strip()]
            old = self.data.get(name)
            claims = old.get("claims") if isinstance(old, dict) else None
            self.data[name] = {
                "text": str(text or "").strip(),
                "texts": items[:12],
                "reply": reply,
                "ts": time.time(),
                "baseline": False,
                "claims": claims if isinstance(claims, list) else [],
            }
            cutoff = time.time() - 7 * 86400
            # 手改台账写坏 ts 时只跳过清理，不能让 mark 抛异常——
            # 否则消息已发出却没记账，下一轮会重复回复。
            cleaned = {}
            for key, value in self.data.items():
                if not isinstance(value, dict):
                    continue
                try:
                    stamp = float(value.get("ts") or 0)
                except (TypeError, ValueError):
                    stamp = time.time()
                    value["ts"] = stamp
                if stamp > cutoff:
                    claims = value.get("claims")
                    if isinstance(claims, list):
                        value["claims"] = [
                            e for e in claims
                            if isinstance(e, dict) and float(e.get("ts") or 0) > cutoff
                        ][-80:]
                    cleaned[key] = value
            self.data = cleaned
            self._save()


class AutoEngine:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._dry_run = True
        self._logs: deque[dict] = deque(maxlen=600)
        self._seq = 0
        self._stats = Stats()
        self._ledger = ReplyLedger()
        self._settings: dict[str, Any] = config.load_settings()
        self._brain = Brain(self._settings.get("ai", {}))
        self._rules = rules.Rules(self._settings.get("rules") or [])
        self._chat = ChatWindow()
        self._baseline: dict[str, str] | None = None
        self._armed: set[str] = set()
        self._pending: dict[str, Row] = {}
        self._backfill_names: set[str] = set()
        self._last_change = 0.0
        self._last_active_check = 0.0
        self._active_name = ""
        self._cooldown: dict[str, float] = {}
        self._dry_seen: set[str] = set()
        self._last_window_warn = 0.0
        self._last_empty_log: dict[str, float] = {}
        self._active_seen: dict[str, str] = {}
        self._last_scan: dict[str, Any] = {}
        self._last_recognition: dict[str, Any] = {}
        self._attempts: dict[tuple[str, str], int] = {}
        self._generation = 0
        self._thread_generations: dict[int, int] = {}
        self._started_at = ""
        self._cycle_n = 0
        self._session_source = ""
        self._inflight: set[str] = set()
        self._dispatch_lock = threading.Lock()
        # 发送失败不放弃：按退避时间一直再试，直到把这句话真的发出去。
        self._retry_after: dict[str, float] = {}
        self._retry_gap: dict[str, int] = {}
        self._retry_rows: dict[str, Row] = {}

    # ---------- 对外状态 ----------
    def reload(self, settings: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._settings = settings or config.load_settings()
            self._brain = Brain(self._settings.get("ai", {}))
            self._rules = rules.Rules(self._settings.get("rules") or [])
            self._chat = ChatWindow()

    def start(self, dry_run: bool = True) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return {"ok": True, "already": True}
            settings = config.load_settings()
            names = config.reply_names(settings)
            if not names:
                raise ValueError("请先在「运行」页添加至少一位联系人")
            chat = ChatWindow()
            if not chat.hwnd():
                raise ValueError("没找到 QQ 主窗口，请先登录并打开聊天主界面")
            brain = Brain(settings.get("ai", {}))
            status = brain.status(force=True)
            if not status.get("ready"):
                raise ValueError(status.get("error") or "AI 模型未就绪，请先在「AI 大脑」页检查")
            self.reload(settings)
            self._dry_run = bool(dry_run)
            self._stop.clear()
            disarm_abort()
            self._baseline = None
            self._armed.clear()
            self._pending.clear()
            self._backfill_names.clear()
            self._cooldown.clear()
            self._dry_seen.clear()
            self._last_change = 0
            self._active_name = ""
            self._active_seen.clear()
            self._attempts.clear()
            self._inflight.clear()
            self._retry_after.clear()
            self._retry_gap.clear()
            self._retry_rows.clear()
            self._running = True
            self._started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._generation += 1
            generation = self._generation
            self._thread = threading.Thread(
                target=self._loop, args=(generation,), name="catdesk-engine", daemon=True)
            self._thread.start()
            threading.Thread(
                target=self._prewarm_models, name="catdesk-prewarm", daemon=True).start()
            self._log("info", f"引擎已启动（{'演练' if self._dry_run else '正式'}模式），处理未回复消息", contact="")
            return {"ok": True, "dry_run": self._dry_run}

    def _prewarm_models(self) -> None:
        """后台预热大脑与识别助手：冷加载实测可达两分钟，会让第一条消息看起来“不回复”。"""
        try:
            self._brain.warm()
        except Exception as exc:
            LOG.debug("brain prewarm failed: %s", exc)
        try:
            recognizer.warm(self._settings)
        except Exception as exc:
            LOG.debug("recognizer prewarm failed: %s", exc)
        self._log("debug", "模型预热完成", contact="")

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if not self._running and not (self._thread and self._thread.is_alive()):
                return {"ok": True, "already": True}
            self._stop.set()
            self._running = False
            # 立刻作废这一代线程，并让 chat 层每个界面动作先自检：
            # 用户点了停止，就不许再抢前台、点输入框、按回车。
            self._generation += 1
            arm_abort()
            thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=3)
        # 扫描线程收尾后解除全局阻断，界面上的手动发消息不受影响；
        # 残留的回复线程还有自己的代次检查，同样不会再动 QQ。
        disarm_abort()
        self._log("info", "引擎已停止")
        return {"ok": True}

    def state(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            logs = [item for item in self._logs if int(item.get("id") or 0) > int(since or 0)]
            window = self._window_info(probe=True)
            return {
                "running": self._running,
                "dry_run": self._dry_run,
                "contacts": config.contact_names(self._settings),
                "groups": list(self._settings.get("group_names") or []),
                "ignored": list(self._settings.get("ignore_contacts") or []),
                "rules_count": len((self._settings.get("rules") or [])),
                "kitten_mode": bool((self._settings.get("ai") or {}).get("kitten_mode")),
                "brain": self._brain.describe(),
                "stats": self._stats.snapshot(),
                "logs": logs[-120:],
                "seq": self._seq,
                "window": window,
                "started_at": self._started_at,
                "pending": len(self._pending),
                "recognition": dict(self._last_recognition),
                "session_source": self._session_source,
            }

    def stats(self) -> dict[str, Any]:
        return self._stats.snapshot()

    def scan_contacts(self) -> list[str]:
        return self._chat.scan_names()

    def _window_info(self, probe: bool = False) -> dict[str, Any]:
        if not probe:
            return self._last_scan
        try:
            chat = ChatWindow()
            hwnd = chat.hwnd()
            if not hwnd:
                return {"found": False, "title": "", "label": "QQ"}
            return {
                "found": True,
                "hwnd": int(hwnd),
                "title": self._window_title_text(hwnd),
                "label": "QQ",
            }
        except Exception as exc:
            return {"found": False, "title": "", "error": str(exc)}

    @staticmethod
    def _window_title_text(hwnd: int) -> str:
        try:
            import ctypes
            user32 = ctypes.windll.user32
            n = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            return buf.value
        except Exception:
            return ""

    def _log(self, level: str, message: str, contact: str = "", **extra: Any) -> None:
        with self._lock:
            self._seq += 1
            item = {
                "id": self._seq,
                "ts": datetime.now().strftime("%H:%M:%S"),
                "level": level,
                "message": str(message),
                "contact": contact,
            }
            item.update(extra)
            self._logs.append(item)
        message = str(message)
        if level == "warn":
            LOG.warning(message)
        elif level == "error":
            LOG.error(message)
        else:
            LOG.info(message)

    def _thread_current(self) -> bool:
        """当前线程是否仍是这一代引擎线程。

        停止时 AI 可能还在生成；如果用户马上重启，旧线程不能因为 _stop 被
        clear 就继续把上一轮旧回复发出去。
        """
        if not self._running or self._stop.is_set():
            return False
        gen = self._thread_generations.get(threading.get_ident())
        return gen is None or gen == self._generation

    def _retry_key(self, name: str, row: Row, signature: str = "") -> tuple[str, str]:
        """把重试计数绑定到具体消息，而不是联系人。

        否则上一条消息失败 2 次后，新来的消息会继承这个计数，只剩 1 次机会。
        """
        sig = str(signature or row.preview or "").strip()
        return (name, f"{sig[:160]}\x1f{row.clock}\x1f{row.fingerprint}")

    def _retry_later(self, name: str, row: Row, reason: str, signature: str = "") -> bool:
        if not self._thread_current():
            return False
        key = self._retry_key(name, row, signature)
        attempts = self._attempts.get(key, 0) + 1
        if attempts > 3:
            self._attempts.pop(key, None)
            if self._pending.get(name) is row:
                self._pending.pop(name, None)
            self._log("warn", f"{reason}，已重试 3 次仍未完成", contact=name)
            return False
        self._attempts[key] = attempts
        self._pending[name] = row
        self._last_change = time.time()
        # 重试要让用户看得见：以前这条是 debug，失败几次后静默放弃，
        # 表面现象就是“看到消息不回”。
        self._log("info", f"{reason}，第 {attempts}/3 次重试", contact=name)
        return True

    _FALLBACK_TEXT = "唔……刚刚脑子卡了一下，没接上话，你再说一遍好不好？"

    def _fallback_reply(self, name: str, row: Row, reason: str, text: str,
                        items: list[str], ordinals: list[int]) -> bool:
        """重试用尽也要回一句：宁可回得笨一点，也不能让人一直干等。"""
        if self._dry_run or not self._thread_current():
            return False
        reply_cfg = self._settings.get("reply", {}) or {}
        line = str(reply_cfg.get("fallback_reply") or self._FALLBACK_TEXT).strip()
        if not line:
            return False
        if not self._chat.send_text(name, line, typing=reply_cfg.get("typing_delay")):
            self._log("warn", f"{reason}，兜底回复也没发出去", contact=name)
            if self._thread_current():
                self._schedule_retry(name, row, reason)
            return False
        self._ledger.mark(name, text, line, items)
        self._ledger.claim(name, list(items), list(ordinals))
        self._cooldown[name] = time.time()
        self._stats.record(name)
        self._backfill_names.discard(name)
        self._clear_attempts(name)
        self._log("info", f"兜底回复「{line}」（{reason}）",
                 contact=name, reply=line, input=text)
        return True

    def _clear_attempts(self, name: str) -> None:
        for key in [key for key in self._attempts if key[0] == name]:
            self._attempts.pop(key, None)
        self._retry_after.pop(name, None)
        self._retry_gap.pop(name, None)
        self._retry_rows.pop(name, None)

    def _schedule_retry(self, name: str, row: Row, reason: str) -> None:
        """发送暂时失败就排个下次时间，绝不把消息丢掉。"""
        gap = int(self._retry_gap.get(name, 0) or 0)
        gap = min(60, gap * 2) if gap else 20
        self._retry_gap[name] = gap
        self._retry_after[name] = time.time() + gap
        # 存进 _retry_rows，由扫描循环到点重新塞回 pending；
        # 只写 pending 会被本轮的 _cycle 取走后再被 retry_after 挡掉，消息就丢了。
        self._retry_rows[name] = row
        self._log("info", f"{reason}，{gap} 秒后再试（不会放弃这条消息）", contact=name)

    # ---------- 手动动作 ----------
    def send_now(self, name: str, text: str) -> dict[str, Any]:
        text = str(text or "").strip()
        if not text:
            raise ValueError("消息不能为空")
        chat = ChatWindow()
        if not chat.send_text(name, text, typing=self._settings.get("reply", {}).get("typing_delay")):
            raise RuntimeError(f"发送失败：没能打开或定位「{name}」的输入框")
        self._log("info", f"手动消息已发送：{text[:60]}", contact=name)
        self._stats.record(name)
        return {"ok": True}

    def draft(self, name: str, intent: str) -> dict[str, Any]:
        intent = str(intent or "").strip()
        if not intent:
            raise ValueError("先写一句想表达的意思")
        opt = config.contact_option(self._settings, name)
        text = self._brain.compose(
            name, intent,
            tone=str(opt.get("tone") or ""),
            persona_override=str(opt.get("persona") or ""),
        )
        return {"ok": True, "text": text, "contact": name}

    def test_brain(self, text: str = "") -> dict[str, Any]:
        reply = self._brain.test(text)
        return {"ok": True, "text": reply, "brain": self._brain.describe()}

    # ---------- 引擎主循环 ----------
    def _loop(self, generation: int) -> None:
        self._thread_generations[threading.get_ident()] = generation
        while self._thread_current():
            try:
                self._cycle()
            except Exception as exc:
                LOG.exception("engine cycle failed")
                self._log("error", f"引擎异常：{exc}")
                self._stop.wait(2.0)
                continue
            self._stop.wait(0.6)
        self._thread_generations.pop(threading.get_ident(), None)

    def _cross_check(self, hwnd: int, uia_rows: list[Row] | None = None) -> None:
        """可见时周期性对比 UIA 与 OCR 的会话列表，不一致留痕（以 UIA 为准）。"""
        try:
            img, _ = self._chat.capture(hwnd)
            layout = self._chat.layout(hwnd, img)
            if not layout:
                return
            ocr_rows, _ = self._chat.recognizer.read_sessions(hwnd, img, layout.list_box)
            if uia_rows is None:
                uia_rows, _ = self._chat.recognizer.read_sessions(hwnd)
            if not ocr_rows or not uia_rows:
                return
            uia_map = {r.name: r.preview for r in uia_rows}
            ocr_map = {r.name: r.preview for r in ocr_rows}
            miss = [n for n in uia_map if n not in ocr_map]
            diff = [n for n in uia_map
                    if n in ocr_map and _norm(uia_map[n]) != _norm(ocr_map[n])]
            if miss or diff:
                self._log("info",
                          f"识别交叉校验：UIA {len(uia_map)} 会话 / OCR {len(ocr_map)}；"
                          f"OCR 漏 {len(miss)}、预览不一致 {len(diff)}（以 UIA 为准）")
        except Exception:
            pass

    @staticmethod
    def _fingerprint(row: Row) -> str:
        # preview 为空（纯表情）或同一分钟重复消息时，加入视觉指纹防止漏检。
        return f"{row.name}\x1f{row.preview}\x1f{row.clock}\x1f{row.fingerprint}"

    def _cycle(self) -> None:
        if not self._thread_current():
            return
        hwnd = self._chat.hwnd()
        if not hwnd:
            now = time.time()
            if now - self._last_window_warn > 30:
                self._last_window_warn = now
                self._log("warn", "没找到 QQ 窗口，等待客户端打开")
            return
        minimized = vision.is_minimized(hwnd)
        # 会话列表优先 UIA：名字/预览精确，且最小化时也能读，不必抢前台还原窗口。
        rows, source = self._chat.recognizer.read_sessions(hwnd)
        if not rows:
            # UIA 读不到才退回像素层；此时最小化必须先还原才能截图。
            if minimized:
                self._log("info", "QQ 最小化且 UIA 会话列表为空，还原后走 OCR 兜底")
                if not self._thread_current():
                    return
                vision.activate(hwnd)  # 扫描线程不参与“停止后不许再动 QQ”的发送，只还原窗口
                time.sleep(0.35)
            try:
                img, _ = self._chat.capture(hwnd)
                layout = self._chat.layout(hwnd, img)
            except Exception as exc:
                self._log("warn", f"截图失败：{exc}")
                return
            if not layout:
                self._log("warn", "没能识别窗口布局，先跳过这一轮")
                return
            rows, source = self._chat.recognizer.read_sessions(hwnd, img, layout.list_box)
            if not rows:
                return
        else:
            self._session_source = source
            self._cycle_n += 1
            if not minimized and self._cycle_n % 15 == 0:
                # 交叉校验要截图+OCR，放后台做，别挡住扫描循环发现新消息。
                threading.Thread(
                    target=self._cross_check, args=(hwnd, rows),
                    name="catdesk-crosscheck", daemon=True).start()
        if not self._thread_current():
            return
        current = {row.name: self._fingerprint(row) for row in rows if row.name}
        if self._baseline is None:
            self._baseline = dict(current)
            backlog = bool((self._settings.get("reply") or {}).get("reply_backlog"))
            if backlog:
                names = config.reply_names(self._settings)
                for row in rows:
                    if row.name in names:
                        self._pending[row.name] = row
                        self._armed.add(row.name)
                        self._backfill_names.add(row.name)
                if self._pending:
                    self._last_change = time.time()
                self._log("info", f"已建立启动基线：{len(current)} 个会话；启动补回开启，检查 {len(self._pending)} 位联系人")
            else:
                self._log("info", f"已建立启动基线：{len(current)} 个会话，旧消息不会被回复")
            self._check_active(force=False)
            return
        now = time.time()
        allowed = set(config.reply_names(self._settings))
        changed = False
        for row in rows:
            name = row.name
            if not name or name not in allowed or config.is_ignored(self._settings, name):
                continue
            old = self._baseline.get(name)
            if old is None or old != self._fingerprint(row):
                self._pending[name] = row
                self._armed.add(name)
                self._last_change = now
                changed = True
        self._baseline = current
        # 到点的失败重试重新入队：不依赖会话列表指纹变化，消息不会因为一次失败被丢掉。
        for name, retry_row in list(self._retry_rows.items()):
            if now >= float(self._retry_after.get(name, 0) or 0):
                self._pending[name] = retry_row
                self._last_change = now
                changed = True
        if not changed and not self._pending:
            self._check_active(force=False)
            return
        wait = self._settings.get("reply", {}).get("batch_wait", 1.0)
        try:
            wait = float(wait) if wait is not None else 1.0
        except (TypeError, ValueError):
            wait = 1.0
        if self._pending and now - self._last_change >= max(0.2, min(5.0, wait)):
            pending = list(self._pending.values())
            self._pending.clear()
            for row in pending:
                self._dispatch(row, reason="new")
        self._check_active(force=False)

    def _dispatch(self, row: Row, reason: str) -> None:
        """把回复派给独立线程：扫描循环永远不被 AI 生成/发送校验阻塞，
        别人发消息时能秒级发现；同一联系人同时只允许一个在途回复。"""
        name = str(row.name or "").strip()
        if not name:
            return
        with self._dispatch_lock:
            if name in self._inflight:
                # 在途回复期间又来了新消息：记回 pending，等它结束立刻再查。
                self._pending[name] = row
                return
            self._inflight.add(name)
        generation = self._generation
        threading.Thread(
            target=self._reply_worker, args=(row, reason, generation),
            name=f"catdesk-reply-{name}", daemon=True).start()

    def _reply_worker(self, row: Row, reason: str, generation: int) -> None:
        self._thread_generations[threading.get_ident()] = generation
        # 停止后线程代次就不匹配了：chat 每次点键盘/抢前台之前都会问一句。
        set_task_abort(lambda: not self._thread_current())
        name = str(row.name or "").strip()
        try:
            self._handle_row(row, reason=reason)
        except Exception as exc:
            LOG.exception("reply worker failed")
            self._log("error", f"回复线程异常：{exc}", contact=name)
        finally:
            clear_task_abort()
            with self._dispatch_lock:
                self._inflight.discard(name)
            self._thread_generations.pop(threading.get_ident(), None)

    def _check_active(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_active_check < 4.0:
            return
        self._last_active_check = now
        title = ""
        try:
            title = self._chat.current_title()
        except Exception:
            return
        if not title:
            return
        names = config.reply_names(self._settings)
        active = ""
        for name in names:
            if config.is_ignored(self._settings, name):
                continue
            if _norm(name) and _norm(name) in _norm(title):
                active = name
                break
        if not active:
            best = None
            for name in names:
                if config.is_ignored(self._settings, name):
                    continue
                ratio = difflib.SequenceMatcher(None, _norm(name), _norm(title)).ratio()
                if ratio >= 0.72 and (best is None or ratio > best[0]):
                    best = (ratio, name)
            if best:
                active = best[1]
        if not active:
            return
        self._active_name = active
        opt = config.contact_option(self._settings, active)
        if not opt.get("enabled", True) or config.is_muted(opt):
            return
        history = self._chat.read_history(int(self._settings.get("reply", {}).get("history_limit", 12) or 12))
        if not history:
            return
        last = str(history[-1].get("text") or "").strip()
        if active not in self._armed:
            backlog = bool((self._settings.get("reply") or {}).get("reply_backlog"))
            has_ledger = active in self._ledger.data
            if not has_ledger and not backlog:
                prev = self._active_seen.get(active)
                if prev is None:
                    # 会话列表里没有这个活跃聊天（例如临时会话/新朋友），
                    # 不能把启动前的旧消息当新消息回；先记录当前末尾。
                    self._active_seen[active] = last
                    self._log("debug", "活跃聊天不在会话列表，先记录末尾基线", contact=active)
                    return
                if last == prev:
                    return
            self._armed.add(active)
            if not has_ledger and backlog:
                self._backfill_names.add(active)
            self._log("info", "接管会话列表外的活跃聊天", contact=active)
        self._active_seen[active] = last
        if not last:
            return
        # 最后一条可能是自己发的手动消息；_candidate 会继续往前找未回复的内容。
        self._dispatch(Row(active, last, "", 0, 0), reason="active")

    # ---------- 单条处理 ----------
    def _handle_row(self, row: Row, reason: str = "new") -> None:
        if not self._thread_current():
            return
        started = time.time()
        name = str(row.name or "").strip()
        if not name:
            return
        is_backfill = name in self._backfill_names
        settings = self._settings
        contacts = config.reply_names(settings)
        if name not in contacts:
            return
        if config.is_ignored(settings, name):
            self._log("info", f"跳过「{name}」：在黑名单里", contact=name)
            return
        opt = config.contact_option(settings, name)
        if not opt.get("enabled", True) or config.is_muted(opt):
            self._log("info", f"跳过「{name}」：已单独关闭/静音", contact=name)
            return
        reply_cfg = settings.get("reply", {})
        if vision.in_quiet_hours(reply_cfg):
            quiet_reply = str((reply_cfg.get("quiet_hours") or {}).get("reply") or "").strip()
            if quiet_reply and reason == "new":
                if self._dry_run:
                    self._log("info", f"演练：安静时段会回「{quiet_reply}」", contact=name, reply=quiet_reply)
                    return
                if not self._thread_current():
                    return
                try:
                    if not self._chat.open_contact(name):
                        self._retry_later(name, row, "安静时段打不开这个聊天")
                        return
                    if not self._chat.send_text(name, quiet_reply, typing=reply_cfg.get("typing_delay")):
                        self._retry_later(name, row, "安静时段消息没发出去")
                        return
                    self._ledger.mark(name, row.preview, quiet_reply, [row.preview])
                    self._ledger.claim(name, [row.preview])
                    self._cooldown[name] = time.time()
                    self._stats.record(name)
                    self._clear_attempts(name)
                    self._log("info", f"安静时段自动回复：{quiet_reply}", contact=name, reply=quiet_reply)
                except Exception as exc:
                    self._retry_later(name, row, "安静时段回复失败")
                    self._log("warn", f"安静时段回复失败：{exc}", contact=name)
            else:
                self._log("debug", "安静时段，跳过", contact=name)
            return
        cooldown = reply_cfg.get("cooldown", 1.0)
        try:
            cooldown = float(cooldown) if cooldown is not None else 1.0
        except (TypeError, ValueError):
            cooldown = 1.0
        cooldown = max(0.0, min(30.0, cooldown))
        if time.time() < float(self._retry_after.get(name, 0) or 0):
            return
        if time.time() - self._cooldown.get(name, 0) < cooldown:
            return
        t_open = time.time()
        if not self._chat.open_contact(name):
            if not self._thread_current():
                return
            self._log("info", f"打不开这个聊天（耗时 {time.time() - t_open:.1f}s）", contact=name)
            self._retry_later(name, row, "打不开这个聊天")
            return
        open_s = time.time() - t_open
        if not self._thread_current():
            return
        t_hist = time.time()
        history = self._chat.read_history(int(reply_cfg.get("history_limit", 12) or 12))
        hist_s = time.time() - t_hist
        text, items, ordinals = self._candidate(name, row, history)
        # 语音转文字会改写 items，但历史里仍是「[语音]」占位；
        # 认领时把原文和转写都记上，避免下一轮把同一条语音再回一遍。
        orig_items, orig_ordinals = list(items), list(ordinals)

        def _fail(reason: str) -> None:
            """先按消息重试；三次都失败就回一句兜底，绝不晾着人。"""
            if self._retry_later(name, row, reason, text):
                return
            self._fallback_reply(name, row, reason, text, items, ordinals)
        if reply_cfg.get("voice_to_text") and any("[语音]" in str(item) for item in items):
            try:
                hwnd = self._chat.hwnd()
                transcript = vision.read_voice_text(hwnd) if hwnd else ""
                if transcript:
                    text = transcript
                    # 不要把整批 items 都替换成语音文字：同一批里可能还有表情包，
                    # 后面还要用它判断 is_sticker_media、读取表情画面。
                    items = [transcript if "[语音]" in str(it) else it for it in items]
                    self._log("info", f"语音转文字：{transcript}", contact=name)
            except Exception as exc:
                self._log("warn", f"语音转文字失败：{exc}", contact=name)
        if not text:
            self._backfill_names.discard(name)
            self._clear_attempts(name)
            # 活跃聊天每 4 秒检查一次；没有新内容时不要反复刷屏。
            now = time.time()
            if now - float(self._last_empty_log.get(name, 0) or 0) >= 60:
                self._last_empty_log[name] = now
                self._log("debug", "没有未回复消息，跳过", contact=name)
            return
        # 消息级去重：只回还没认领过的对方消息。批次会随历史增量长大
        # （先回语音、下一轮语音+表情又一起算未回），逐条认领才不会重回旧消息。
        fresh_idx = self._ledger.unclaimed(name, items, ordinals)
        if not fresh_idx:
            self._backfill_names.discard(name)
            self._clear_attempts(name)
            self._log("debug", "这些消息都已回过（消息级去重）", contact=name)
            return
        if len(fresh_idx) != len(items):
            items = [items[i] for i in fresh_idx]
            ordinals = [ordinals[i] for i in fresh_idx]
            text = "\n".join(items)
        is_group = config.is_group(settings, name)
        if is_group and not settings.get("group_reply", False):
            self._backfill_names.discard(name)
            self._log("info", "判定为群消息，跳过", contact=name)
            return
        is_media = bool(items and all(vision._is_media_token(it) for it in items))
        is_sticker_media = bool(items and any(vision.is_sticker_text(it) for it in items))
        if is_media:
            text = "对方发来一个媒体消息：" + "、".join(items)
        if self._ledger.already(name, text, history, items):
            self._backfill_names.discard(name)
            self._clear_attempts(name)
            self._log("debug", "这条已经回过，跳过（台账）", contact=name)
            return
        # 小模型只给“真正要回的新消息”做语义标注；不改写原文，台账仍用 OCR 原文。
        recognition = None
        if not is_media and not bool((settings.get("ai") or {}).get("kitten_mode")):
            result = recognizer.analyze(text, name, history, settings)
            if result.get("ok"):
                recognition = result
                self._last_recognition = dict(result, contact=name, ts=time.time())
                self._log(
                    "debug",
                    f"识别助手：{result.get('intent')}/{result.get('tone')} · "
                    f"{result.get('summary')}（{result.get('latency_ms')}ms）",
                    contact=name,
                )
        dry_key = f"{name}\x1f{text}\x1f{'|'.join(items)}"
        if self._dry_run and dry_key in self._dry_seen:
            return
        # 表情包先看懂再回：OCR（带字表情）→ 本地视觉模型 → 联网查梗。
        # 放在台账/演练去重之后，已经回过的旧表情不会重复调用模型。
        media_info = None
        media_context = ""
        if is_sticker_media:
            try:
                hwnd = self._chat.hwnd()
                media_info = sticker_ai.analyze_latest_sticker(hwnd, settings, contact=name)
                if media_info.get("ok"):
                    desc = str(media_info.get("description") or "").strip()
                    emotion = str(media_info.get("emotion") or "其他").strip()
                    source = str(media_info.get("source") or "").strip()
                    if desc:
                        media_context = f"画面：{desc}"
                        if emotion and emotion != "其他":
                            media_context += f"\n情绪：{emotion}"
                        if media_info.get("search_context"):
                            media_context += (
                                "\n网络释义参考（可能有误）："
                                + str(media_info.get("search_context") or "")[:500]
                            )
                        if not recognition:
                            recognition = {
                                "ok": True,
                                "intent": "媒体",
                                "tone": emotion if emotion != "其他" else "平静",
                                "summary": desc[:60],
                                "source": source,
                            }
                        else:
                            recognition["media"] = desc[:60]
                        extra = ""
                        if media_info.get("search_query"):
                            extra = f"；查梗：{media_info.get('search_query')}"
                        self._log(
                            "info",
                            f"表情包识别：{source or '未知'} · {desc}"
                            f"（{media_info.get('latency_ms', 0)}ms{extra}）",
                            contact=name,
                        )
                    else:
                        self._log("debug", "表情包识别没有给出画面描述", contact=name)
                else:
                    self._log(
                        "debug",
                        f"表情包识别未完成：{media_info.get('error') or media_info.get('source') or '未知'}",
                        contact=name,
                    )
            except Exception as exc:
                self._log("debug", f"表情包识别异常：{exc}", contact=name)
                media_info = None
        is_meow = bool(items) and any(vision.is_meow(it) for it in items) and all(
            vision.is_meow(it) or vision._is_media_token(it) for it in items
        )
        kitten = bool((settings.get("ai") or {}).get("kitten_mode"))
        scope = "group" if is_group else "private"
        rule_match = None if is_meow or kitten else self._rules.reply_for(text, scope, name)
        ai_mode = str((settings.get("ai") or {}).get("mode") or "always").lower()
        reply_text = ""
        rule_name = ""
        # 补发旧消息时不把带有“测试/自动回复/sB”等字眼的旧上下文喂给模型，
        # 否则它容易把话题带回测试，或被旧脏话触发嘴毒保护；待回复内容本身已足够。
        prompt_history = [] if is_backfill else history
        if kitten:
            try:
                reply_text = self._brain.reply(
                    name, text, prompt_history,
                    tone=str(opt.get("tone") or ""),
                    persona_override=str(opt.get("persona") or ""),
                    max_chars=int(opt.get("max_chars") or 0),
                    abuse_guard=str(opt.get("abuse_guard") or ""),
                )
            except BrainError as exc:
                self._log("warn", f"小猫模式没生成猫语：{exc}", contact=name)
                _fail("小猫模式没生成猫语")
                return
        elif rule_match and ai_mode == "fallback":
            reply_text, rule_name = rule_match
        elif is_meow:
            reply_text = random.choice(("喵呜～", "喵？", "喵喵喵～"))
        else:
            try:
                reply_text = self._brain.reply(
                    name, text, prompt_history,
                    tone=str(opt.get("tone") or ""),
                    persona_override=str(opt.get("persona") or ""),
                    max_chars=int(opt.get("max_chars") or 0),
                    abuse_guard=str(opt.get("abuse_guard") or ""),
                    backfill=is_backfill,
                    recognition=recognition,
                    media_context=media_context,
                )
            except BrainError as exc:
                if rule_match:
                    reply_text, rule_name = rule_match
                else:
                    self._log("warn", f"AI 没给出可用回复：{exc}", contact=name)
                    _fail("AI 没给出可用回复")
                    return
            except Exception as exc:
                self._log("error", f"AI 调用失败：{exc}", contact=name)
                _fail("AI 调用失败")
                return
        if not kitten and not is_meow:
            reply_text = self._apply_cute_tail(reply_text, settings)
        reply_text = str(reply_text or "").strip()
        if not reply_text:
            self._log("warn", "AI 返回了空回复，先不发送", contact=name)
            _fail("空回复")
            return
        # 用户在这期间按了停止：不再发送，避免“停了还在回”。
        if not self._thread_current():
            return
        if self._dry_run:
            tag = f"（规则：{rule_name}）" if rule_name else ""
            self._log("info", f"演练：会回「{reply_text}」{tag}", contact=name, reply=reply_text, input=text)
            self._dry_seen.add(dry_key)
            # 演练去重集合长期运行会一直涨；到上限就清空，宁可偶尔重复演练也不吃内存。
            if len(self._dry_seen) > 4000:
                self._dry_seen.clear()
            self._cooldown[name] = time.time()
            self._backfill_names.discard(name)
            self._clear_attempts(name)
            return
        t_send = time.time()
        if not self._chat.send_text(name, reply_text, typing=reply_cfg.get("typing_delay")):
            if not self._thread_current():
                return
            self._log("info", f"发送失败（耗时 {time.time() - t_send:.1f}s）", contact=name)
            _fail("发送失败")
            return
        send_s = time.time() - t_send
        self._clear_attempts(name)
        self._cooldown[name] = time.time()
        self._ledger.mark(name, text, reply_text, items)
        self._ledger.claim(name, orig_items + items, orig_ordinals + ordinals)
        self._stats.record(name)
        self._backfill_names.discard(name)
        self._log("info", f"已回复「{reply_text}」{('（规则：' + rule_name + '）') if rule_name else ''}"
                          f"（打开 {open_s:.1f}s / 记录 {hist_s:.1f}s / 发送 {send_s:.1f}s / "
                          f"总计 {time.time() - started:.1f}s）",
                 contact=name, reply=reply_text, input=text)
        # 表情包只给普通 QQ 联系人，且默认关闭；“我的手机”会自动弹文件确认框，绝不附图。
        try:
            self._maybe_sticker(
                name, text, row, settings,
                is_media=bool(items and all(vision._is_media_token(it) for it in items)),
                is_sticker=is_sticker_media,
                media_info=media_info,
            )
        except Exception as exc:
            self._log("debug", f"表情包跳过：{exc}", contact=name)

    def _maybe_sticker(self, name: str, text: str, row: Row, settings: dict[str, Any],
                       is_media: bool = False, is_sticker: bool = False,
                       media_info: dict[str, Any] | None = None) -> None:
        if not self._thread_current():
            return
        if name == "我的手机":
            return
        reply = settings.get("reply", {})
        media_cfg = reply.get("sticker") or {}
        text_cfg = reply.get("reply_sticker") or {}
        cfg = media_cfg if (is_media or is_sticker) else text_cfg
        # 兼容旧配置：只开了“文字回复补表情”时，纯表情包也应该能回一张；
        # 以前这里只看 reply.sticker，导致用户明明开了表情开关却没有反应。
        if (is_media or is_sticker) and not cfg.get("enabled") and text_cfg.get("enabled"):
            cfg = text_cfg
        if not cfg.get("enabled"):
            self._log("debug", "表情包开关关闭，跳过", contact=name)
            return
        raw_chance = cfg.get("chance", 0.25)
        try:
            chance = float(raw_chance) if raw_chance is not None else 0.25
        except (TypeError, ValueError):
            chance = 0.25
        chance = max(0.0, min(1.0, chance))
        if random.random() > chance:
            self._log("debug", f"表情包概率未命中（{chance:.2f}）", contact=name)
            return

        preferred = ""
        if media_info and media_info.get("ok"):
            preferred = str(media_info.get("tag") or "").strip()
            if not preferred:
                preferred = sticker_ai.EMOTION_TO_TAG.get(
                    str(media_info.get("emotion") or ""), ""
                )
        prefer = bool(reply.get("prefer_qq_sticker", True))
        custom_chance = (0.35 if preferred else 0.55) if prefer else 0.0
        tag = vision.pick_sticker(
            text, media=is_media, custom_chance=custom_chance, preferred=preferred
        )
        if not tag:
            self._log("debug", "没有可发送的表情包文件", contact=name)
            return
        sticker_name = vision.sticker_name(tag)
        path = vision.sticker_path(sticker_name, for_send=True)
        if not path:
            self._log("debug", f"表情包文件不存在：{sticker_name}", contact=name)
            return
        if self._dry_run:
            self._log("info", f"演练：会补发表情包「{sticker_name}」", contact=name)
            return
        if self._chat.send_image(name, path):
            self._log("info", f"已补发表情包：{sticker_name}", contact=name)
        else:
            self._log("warn", f"表情包发送失败：{sticker_name}", contact=name)

    @staticmethod
    def _apply_cute_tail(text: str, settings: dict[str, Any]) -> str:
        cfg = (settings.get("reply") or {}).get("cute_tail") or {}
        if not cfg.get("enabled"):
            return text
        raw_chance = cfg.get("chance", 0.3)
        try:
            chance = float(raw_chance) if raw_chance is not None else 0.3
        except (TypeError, ValueError):
            chance = 0.3
        chance = max(0.0, min(1.0, chance))
        if random.random() > chance:
            return text
        body = str(text or "").rstrip()
        if not body or body.endswith(("喵～", "喵", "～", "~")):
            return body
        return body + random.choice(("喵～", "呜喵…", "欸嘿～"))

    def _candidate(self, name: str, row: Row,
                   history: list[dict[str, str]]) -> tuple[str, list[str], list[int]]:
        """取还没补发的对方消息；不要求对方消息必须紧贴在最后一条。

        第三个返回值是每条消息的「同文本出现序号」，供消息级去重区分
        第几张表情/第几条重复文本；按历史从头计数，追加新消息不会改变旧序号。
        """
        if history:
            cutoff = self._ledger.last_reply_index(name, history)
            seen: dict[str, int] = {}
            ordinals_all: list[int] = []
            for msg in history:
                if msg.get("role") != "them":
                    continue
                base = re.sub(r"\s+", "", str(msg.get("text") or "")).lower()
                seen[base] = seen.get(base, 0) + 1
                ordinals_all.append(seen[base])
            them_positions = [i for i, m in enumerate(history) if m.get("role") == "them"]
            items: list[str] = []
            ordinals: list[int] = []
            for k, pos in enumerate(them_positions):
                if pos <= cutoff:
                    continue
                body = str(history[pos].get("text") or "").strip()
                if body:
                    items.append(body)
                    ordinals.append(ordinals_all[k])
            if items:
                return "\n".join(items), items, ordinals

            # UIA 偶尔会漏掉最新的纯表情/图片行，历史最后可能停在自己上一条。
            # 此时用会话列表 preview 兜底，但排除“预览就是我方最后一句”的情况。
            preview = str(row.preview or "").strip()
            # 系统灰条（已在其他设备处理/撤回/群提示等）不是对方消息，不能回。
            if preview and not any(k in preview for k in vision._HISTORY_JUNK):
                last = history[-1]
                last_text = str(last.get("text") or "").strip()
                base = re.sub(r"\s+", "", preview).lower()
                ordinal = seen.get(base, 0) + 1
                if last.get("role") == "them":
                    return preview, [preview], [ordinal]
                if last.get("role") == "me":
                    # 两边都是媒体占位时，只把完全相同的占位当成“自己刚发的”；
                    # [图片] / [动画表情] 不同类型说明很可能是对方新发的。
                    same = preview == last_text
                    if not (vision._is_media_token(preview) and vision._is_media_token(last_text)):
                        same = vision._same_message(preview, last_text)
                    if not same:
                        return preview, [preview], [ordinal]
            return "", [], []
        # 历史完全读不到时不拿会话预览硬回：无法判断最后一条是谁，
        # 宁可这一轮跳过，也不冒“回复自己上一条”的风险。
        return "", [], []
