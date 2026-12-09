"""QQ 窗口操作层：打开会话、核对标题、读记录、发文字与图片。

识别和坐标计算全部复用 catdesk.vision；这个文件只负责对 QQ 窗口做动作。
"""
from __future__ import annotations

import difflib
import logging
import random
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import vision
from .vision import Row

_SEND_BUTTON_RE = re.compile(r"发送\s*[（(]\s*\d{1,2}\s*[)）]")
LOG = logging.getLogger("catdesk")

# 引擎自动发送和界面手动发送可能同时操作同一个 QQ 窗口；
# 用一把可重入锁把「打开会话 / 发文字 / 发图片」串起来，
# 避免两个线程交替点输入框、抢剪贴板，把消息发串。
_WINDOW_LOCK = threading.RLock()

# 停止自动回复后要立刻罢手：引擎停止时置位全局标记，正在发送的线程在
# 下一次点键盘/抢前台之前自检退出，不会出现“已经停了还在抢控制权”。
_ABORT = threading.Event()
_ABORT_TASK = threading.local()


def arm_abort() -> None:
    _ABORT.set()


def disarm_abort() -> None:
    _ABORT.clear()


def set_task_abort(fn) -> None:
    _ABORT_TASK.fn = fn


def clear_task_abort() -> None:
    _ABORT_TASK.fn = None


def _aborted() -> bool:
    if _ABORT.is_set():
        return True
    fn = getattr(_ABORT_TASK, "fn", None)
    try:
        return bool(fn and fn())
    except Exception:
        return True


def _window_locked(fn):
    def wrapper(self, *args, **kwargs):
        start = time.time()
        with _WINDOW_LOCK:
            waited = time.time() - start
            if waited >= 2.0:
                # 另一个线程（比如上一条消息的发送）卡住时，这里能看出到底等了多久。
                LOG.info("等待 QQ 窗口锁 %.1fs（%s）", waited, fn.__name__)
            return fn(self, *args, **kwargs)
    return wrapper


@contextmanager
def _clipboard_preserved():
    """借用剪贴板发消息后归还用户原来的内容，避免覆盖用户复制的东西。"""
    prev = vision.get_clipboard_text()
    try:
        yield
    finally:
        if prev:
            try:
                vision.set_clipboard(prev)
            except Exception:
                pass


def _norm(name: str) -> str:
    return "".join(str(name or "").split()).lower()


def _similar(a: str, b: str) -> float:
    left, right = _norm(a), _norm(b)
    if not left or not right:
        return 0.0
    if left in right or right in left:
        return 1.0
    return difflib.SequenceMatcher(None, left, right).ratio()


class ChatWindow:
    def __init__(self) -> None:
        self.recognizer = vision.get_recognizer()

    # ---------- 基础 ----------
    def hwnd(self) -> int | None:
        return vision.find_window(vision.qq_window_title())

    def profile(self):
        return vision.get_profile()

    def capture(self, hwnd: int):
        return vision.capture_window(hwnd)

    def layout(self, hwnd: int, img=None):
        img = img or self.capture(hwnd)[0]
        return vision.detect_window_layout(hwnd, img=img)

    def rows(self, hwnd: int | None = None) -> list[Row]:
        hwnd = hwnd or self.hwnd()
        if not hwnd:
            return []
        # 会话名单优先 UIA（精确、最小化可用）；读不到再截图走 OCR。
        try:
            rows, _src = self.recognizer.read_sessions(hwnd)
            if rows:
                return rows
        except Exception:
            pass
        img, _ = self.capture(hwnd)
        layout = self.layout(hwnd, img)
        if not layout:
            return []
        try:
            return self.recognizer.parse_rows(img.crop(layout.list_box))
        except Exception:
            return []

    def scan_names(self, limit: int = 40) -> list[str]:
        names: list[str] = []
        for row in self.rows()[:limit]:
            name = str(row.name or "").strip()
            if name and name not in names:
                names.append(name)
        return names

    def aliases(self, name: str) -> list[str]:
        raw = str(name or "").strip()
        variants = [raw, raw.replace(" ", ""), raw.replace("　", "")]
        out: list[str] = []
        for item in variants:
            if item and item not in out:
                out.append(item)
        return out

    def match_contact(self, name: str, rows: list[Row] | None = None) -> Row | None:
        rows = rows if rows is not None else self.rows()
        target = _norm(name)
        if not target:
            return None
        for row in rows:
            if _norm(row.name) == target:
                return row
        candidates = [r for r in rows if len(_norm(r.name)) >= 2 and
                      (target in _norm(r.name) or _norm(r.name) in target)]
        if len(candidates) == 1:
            return candidates[0]
        best = None
        for row in rows:
            ratio = difflib.SequenceMatcher(None, target, _norm(row.name)).ratio()
            if ratio >= 0.72 and (best is None or ratio > best[0]):
                best = (ratio, row)
        return best[1] if best else None

    # ---------- 打开会话 ----------
    def title_matches(self, hwnd: int, title_box, name: str, retries: int = 1) -> bool:
        targets = [t.replace(" ", "") for t in self.aliases(name)]
        try:
            uia_title = vision.uia_chat_title(hwnd).replace(" ", "")
        except Exception:
            uia_title = ""
        if uia_title:
            for target in targets:
                ratio = difflib.SequenceMatcher(None, target, uia_title).ratio()
                if target in uia_title or ratio >= 0.5:
                    return True
        for i in range(max(1, retries)):
            try:
                img, _ = self.capture(hwnd)
                w, h = img.size
                layout = self.layout(hwnd, img)
                base_title = layout.title_box if layout else title_box
                tw = max(1, base_title[2] - base_title[0])
                focus_right = min(base_title[2], base_title[0] + max(300, int(tw * 0.55)))
                focus = (base_title[0], base_title[1], focus_right, base_title[3])
                pad_x = max(12, int(w * 0.015))
                pad_y = max(6, int(h * 0.008))
                broad = (max(0, focus[0] - pad_x), max(0, focus[1] - pad_y),
                         min(w, focus[2] + pad_x), min(h, focus[3] + pad_y))
                for box in (focus, broad):
                    crop = img.crop(box)
                    for scale in (1, 2):
                        piece = crop.resize((crop.width * scale, crop.height * scale)) if scale > 1 else crop
                        title_text = "".join(t for _, t, _ in vision.ocr(piece)).replace(" ", "")
                        if not title_text:
                            continue
                        for target in targets:
                            ratio = difflib.SequenceMatcher(None, target, title_text).ratio()
                            if target in title_text or ratio >= 0.5:
                                return True
            except Exception:
                pass
            if i + 1 < retries:
                time.sleep(0.35)
        return False

    def open_chat(self, hwnd: int, rect, list_box, title_box, row: Row) -> bool:
        if self.title_matches(hwnd, title_box, row.name, retries=2):
            return True
        click_x = rect[0] + list_box[0] + int((list_box[2] - list_box[0]) * 0.5)
        click_y = rect[1] + list_box[1] + row.y
        vision.click(click_x, click_y)
        time.sleep(0.55)
        if self.title_matches(hwnd, title_box, row.name):
            return True
        vision.click(click_x, click_y, count=2)
        time.sleep(0.65)
        return self.title_matches(hwnd, title_box, row.name, retries=3)

    def open_by_search(self, name: str, hwnd: int, rect, title_box) -> bool:
        with _clipboard_preserved():
            return self._open_by_search_impl(name, hwnd, rect, title_box)

    def _open_by_search_impl(self, name: str, hwnd: int, rect, title_box) -> bool:
        if _aborted():
            return False
        if not vision.activate(hwnd):
            return False
        if _aborted():
            return False
        left, top, right, bottom = rect
        w, h = max(1, right - left), max(1, bottom - top)
        layout = self.layout(hwnd)
        search_box = layout.search_box if layout else None
        list_box = layout.list_box if layout else None
        aliases = [a.replace(" ", "") for a in self.aliases(name) if len(a.replace(" ", "")) >= 2]
        if not aliases:
            return False
        queries = self.aliases(name)[:3]
        for query in queries:
            if search_box:
                search_x = (search_box[0] + search_box[2]) // 2
                search_y = (search_box[1] + search_box[3]) // 2
            else:
                search_x = min(220, max(120, int(w * 0.16)))
                search_y = min(78, max(70, int(h * 0.098)))
            vision.click(left + search_x, top + search_y)
            time.sleep(0.3)
            vision.set_clipboard(query)
            vision.key_combo(vision.VK_CTRL, vision.VK_A)
            time.sleep(0.05)
            vision.key_combo(vision.VK_CTRL, vision.VK_BACK)
            time.sleep(0.05)
            vision.key_combo(vision.VK_CTRL, vision.VK_V)
            time.sleep(1.8)
            try:
                img, _ = self.capture(hwnd)
            except Exception:
                return False
            best = None
            for box, text, _score in vision.ocr(img):
                norm = text.replace(" ", "")
                if not any(a and a in norm for a in aliases):
                    continue
                ys = [p[1] for p in box]
                xs = [p[0] for p in box]
                cy = sum(ys) / 4
                floor = (search_box[3] + 4) if search_box else 100
                ceiling = min(h * 0.75, floor + h * 0.55)
                if not (floor < cy < ceiling):
                    continue
                if best is None or cy < best[0]:
                    best = (cy, sum(xs) / 4)
            if not best:
                continue
            click_x = max(list_box[0] + 12, min(int(best[1]), list_box[2] - 12)) if list_box else \
                max(120, min(int(best[1]), int(w * 0.30)))
            vision.click(left + click_x, top + int(best[0]))
            time.sleep(1.0)
            if self.title_matches(hwnd, title_box, name, retries=3):
                # 清掉搜索框，否则会话列表会一直被搜索词过滤，漏掉其他联系人。
                vision.key_combo(0x1B)
                return True
        vision.key_combo(0x1B)
        return False

    @_window_locked
    def open_contact(self, name: str) -> bool:
        hwnd = self.hwnd()
        if not hwnd:
            return False
        if _aborted():
            return False
        # 已经在这个会话里就别再抢前台：省掉 1~3 秒，也不打断用户正在做的事。
        try:
            title = self.current_title()
            if title and _similar(title, name) >= 0.5:
                return True
        except Exception:
            pass
        if not vision.activate(hwnd, _aborted):
            return False
        if _aborted():
            return False
        rect = vision.window_rect(hwnd)
        img, _ = self.capture(hwnd)
        layout = self.layout(hwnd, img)
        if not layout:
            return False
        row = self.match_contact(name)
        if row and self.open_chat(hwnd, rect, layout.list_box, layout.title_box, row):
            return True
        if self.title_matches(hwnd, layout.title_box, name, retries=2):
            return True
        return self.open_by_search(name, hwnd, rect, layout.title_box)

    # ---------- 读取 ----------
    def read_history(self, limit: int = 12) -> list[dict[str, str]]:
        hwnd = self.hwnd()
        if not hwnd:
            return []
        try:
            return self.recognizer.read_history(hwnd, limit)
        except Exception:
            return []

    def current_title(self) -> str:
        hwnd = self.hwnd()
        if not hwnd:
            return ""
        # 优先读无障碍树：PrintWindow 截到的标题在窗口没置顶或动画帧里容易 OCR 为空。
        try:
            uia_title = vision.uia_chat_title(hwnd)
            if uia_title:
                return uia_title.replace(" ", "")
        except Exception:
            pass
        try:
            img, _ = self.capture(hwnd)
            layout = self.layout(hwnd, img)
            if not layout:
                return ""
            x0, y0, x1, y1 = layout.title_box
            tw = max(1, x1 - x0)
            crop = img.crop((x0, y0, min(x1, x0 + max(300, int(tw * 0.6))), y1))
            text = "".join(t for _, t, _ in vision.ocr(crop)).strip()
            return text.replace(" ", "")
        except Exception:
            return ""

    def latest_uia(self) -> tuple[str, str]:
        hwnd = self.hwnd()
        if not hwnd:
            return "", ""
        try:
            return vision._latest_uia_message(hwnd)
        except Exception:
            return "", ""

    # ---------- 发送 ----------
    @staticmethod
    def _input_point(layout) -> tuple[int, int]:
        x0, y0, x1, y1 = layout.input_box
        return (x0 + x1) // 2, (y0 + y1) // 2

    def _own_count(self, text: str) -> int:
        """最近聊天里自己发出、内容与 text 相近的条数。"""
        try:
            history = self.read_history(12)
        except Exception:
            return 0
        return sum(1 for msg in history
                   if msg.get("role") == "me" and _similar(text, msg.get("text") or "") >= 0.5)

    def _media_count(self) -> int:
        try:
            history = self.read_history(10)
        except Exception:
            return 0
        return sum(1 for msg in history
                   if msg.get("role") == "me" and vision._is_media_token(str(msg.get("text") or "")))

    def _verify_own_message(self, text: str, baseline: int = 0, timeout: float = 1.8) -> bool:
        """发送后核对最后一条是否真的是自己刚发的内容。

        UIA 不可用/读不到时返回 True；能读时用“发送前相同回复的条数”做基线，
        连续重发同一句也不会把上一条旧回复误判成本次发送成功。
        """
        deadline = time.time() + max(0.8, timeout)
        saw_any = False
        while time.time() < deadline:
            role, latest = self.latest_uia()
            if role == "me":
                saw_any = True
                if not latest:
                    return True
                if _similar(text, latest) >= 0.42:
                    if baseline <= 0:
                        return True
                    if self._own_count(text) > baseline:
                        return True
            elif role == "them":
                saw_any = True
                # 发出后 UIA 可能还没刷新，继续等一会儿；到超时仍是对方消息才算失败。
            time.sleep(0.25)
        return not saw_any

    @_window_locked
    def send_text(self, name: str, text: str, *, typing: dict[str, Any] | None = None) -> bool:
        with _clipboard_preserved():
            return self._send_text_impl(name, text, typing=typing)

    def _send_text_impl(self, name: str, text: str, *, typing: dict[str, Any] | None = None) -> bool:
        def _bail(stage: str) -> bool:
            # 停止导致的放弃不算失败，不必报警；其它原因要留下痕迹，方便查“为什么不回”。
            if not _aborted():
                LOG.warning("发送文字失败：%s（%s）", stage, name)
            return False

        text = str(text or "").strip()
        if not text or _aborted():
            return False
        hwnd = self.hwnd()
        if not hwnd:
            return _bail("没找到 QQ 窗口")
        if not vision.activate(hwnd, _aborted):
            return _bail("抢不到前台")
        if _aborted():
            return False
        img, rect = self.capture(hwnd)
        layout = self.layout(hwnd, img)
        if not layout:
            return _bail("窗口布局识别失败")
        if not self.title_matches(hwnd, layout.title_box, name, retries=2):
            if not self.open_contact(name):
                return _bail("打不开会话")
            # 切换会话后输入框位置可能变化，重新取一次布局。
            img, rect = self.capture(hwnd)
            layout = self.layout(hwnd, img)
            if not layout:
                return _bail("切换会话后布局识别失败")
        input_point = self._input_point(layout)
        baseline = self._own_count(text)
        if _aborted():
            return False
        try:
            vision.set_clipboard(text)
        except Exception:
            return _bail("写剪贴板失败")
        time.sleep(0.06)
        if _aborted():
            return False
        vision.click(rect[0] + input_point[0], rect[1] + input_point[1])
        time.sleep(0.15)
        vision.key_combo(vision.VK_CTRL, vision.VK_A)
        time.sleep(0.04)
        vision.key_combo(vision.VK_CTRL, vision.VK_V)
        time.sleep(0.15)
        typing = typing or {}
        if typing.get("enabled"):
            raw_lo, raw_hi = typing.get("min", 0.6), typing.get("max", 2.0)
            try:
                lo = float(raw_lo) if raw_lo is not None else 0.6
            except (TypeError, ValueError):
                lo = 0.6
            try:
                hi = float(raw_hi) if raw_hi is not None else 2.0
            except (TypeError, ValueError):
                hi = 2.0
            lo, hi = max(0.0, lo), max(0.0, hi)
            if hi < lo:
                lo, hi = hi, lo
            time.sleep(max(0.0, min(6.0, random.uniform(lo, hi))))
        if _aborted():
            return False
        vision.key_combo(vision.VK_RETURN)
        time.sleep(0.45)
        if self._verify_own_message(text, baseline):
            return True
        return _bail("发出后没在会话里看到这条消息")

    @_window_locked
    def send_image(self, name: str, path: Path | str) -> bool:
        with _clipboard_preserved():
            return self._send_image_impl(name, path)

    def _send_image_impl(self, name: str, path: Path | str) -> bool:
        hwnd = self.hwnd()
        if not hwnd or not Path(path).exists() or _aborted():
            return False
        if not vision.activate(hwnd, _aborted):
            return False
        if _aborted():
            return False
        img, rect = self.capture(hwnd)
        layout = self.layout(hwnd, img)
        if not layout:
            return False
        if not self.title_matches(hwnd, layout.title_box, name, retries=1):
            if not self.open_contact(name):
                return False
            img, rect = self.capture(hwnd)
            layout = self.layout(hwnd, img)
            if not layout:
                return False
        input_point = self._input_point(layout)
        before_role, before_text = self.latest_uia()
        media_baseline = self._media_count()
        if _aborted():
            return False
        try:
            vision.set_clipboard_image(Path(path))
        except Exception:
            return False
        time.sleep(0.06)
        vision.click(rect[0] + input_point[0], rect[1] + input_point[1])
        time.sleep(0.15)
        vision.key_combo(vision.VK_CTRL, vision.VK_A)
        vision.key_combo(vision.VK_BACK)
        vision.key_combo(vision.VK_CTRL, vision.VK_V)
        time.sleep(0.62)
        # 粘贴图片可能弹「发送给… / 发送(1)」确认框，点掉才真正发出；
        # 没有弹窗时用回车直接发送。
        if not self._confirm_image_dialog(hwnd, rect, layout):
            vision.key_combo(vision.VK_RETURN)
        time.sleep(0.6)
        # 图片没有文字可核对：只有看到新出现的己方媒体占位才算成功，
        # 不能拿发送前就已经存在的“最后一条是自己”蒙混过关。
        deadline = time.time() + 2.2
        saw_any = False
        while time.time() < deadline:
            role, latest = self.latest_uia()
            if role == "me":
                saw_any = True
                if latest and (vision._is_media_token(latest) or "图片" in latest or "表情" in latest):
                    if media_baseline <= 0 or self._media_count() > media_baseline:
                        return True
                elif latest and latest != before_text and before_role == "them":
                    # 少数版本图片气泡没有文字，但会话末尾会换成己方占位。
                    return True
            elif role == "them":
                saw_any = True
            time.sleep(0.25)
        return not saw_any

    def _confirm_image_dialog(self, hwnd: int, rect, layout=None) -> bool:
        """只在聊天区中下部找「发送(1)」确认按钮，避免误点普通聊天文字。"""
        if _aborted():
            return False
        try:
            img, _ = self.capture(hwnd)
        except Exception:
            return False
        layout = layout or self.layout(hwnd, img)
        split_x = layout.split_x if layout else int(img.width * 0.38)
        for box, text, _score in vision.ocr(img):
            if _aborted():
                return False
            if not _SEND_BUTTON_RE.search(text.replace(" ", "")):
                continue
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
            if cx < max(split_x + 20, img.width * 0.42):
                continue
            if not (img.height * 0.45 < cy < img.height * 0.97):
                continue
            vision.click(rect[0] + int(cx), rect[1] + int(cy))
            time.sleep(0.55)
            return True
        return False
