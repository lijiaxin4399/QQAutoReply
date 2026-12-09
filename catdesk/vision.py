# -*- coding: utf-8 -*-
"""
猫助手 —— QQ 窗口识别与操作基础设施。

识别路径：
    截图 QQ 窗口 -> UIA 读聊天记录（失败时 OCR 兜底）-> 解析会话行
    -> 搜索引擎发现新消息 -> 交给上层打开会话、核对标题、发送。

安全设计：
    - 引擎默认演练；不在本模块直接决定是否发送
    - 发送前核对 QQ 窗口和聊天标题
    - 屏幕坐标统一按物理像素处理，避免 150% 缩放错位
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import io
import json
import logging
import os
import random
import re
import shutil
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .qq_profile import get_profile, QQProfile, QQ_PROFILE

BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_WINDOW_TITLE = QQ_PROFILE.window_title

# 对方只发来一个媒体时，QQ 的会话预览通常就是这些占位文字。
MEDIA_TEXTS = {"[图片]", "[照片]", "[动画表情]", "[表情]", "[文件]", "[视频]", "[语音]", "[位置]", "[表情包]"}
STICKER_TEXTS = {"[动画表情]", "[表情]", "[表情包]"}
# 通话记录只是事件，不是对方说的话；回一句“在吗”会显得很奇怪。
NO_REPLY_MEDIA_TEXTS = {"[语音通话]", "[视频通话]"}
VOICE_MARK_RE = re.compile(r"\[语音\]|语音消息")
VOICE_HINT_RE = re.compile(r"转文字|转文本")
VOICE_HINT_EXACT_RE = re.compile(r"^\s*(?:语音)?转(?:文字|文本)\s*$")
# 只有明确带引号/“秒”的时长才敢当语音；裸数字可能是普通消息（「42」）。
VOICE_DURATION_STRICT_RE = re.compile(r"^\s*\d{1,2}\s*(?:[\"'′″]|秒)\s*$")
# 语音气泡的时长通常和波形一起被 OCR 成「ll 2"」或「2″」。
# 整段只有波形字符 + 时长才当语音；「我有4秒」这种普通句子不能误判。
VOICE_DURATION_ONLY_RE = re.compile(r"^[\sA-Za-z|!1]*\d{1,2}\s*(?:[\"'′″]|秒)\s*$")
VOICE_MENU_WORDS = ("语音转文字", "转文字", "语音转文本", "转文本", "识别文字")
VOICE_MENU_NOISE = ("收藏", "多选", "引用", "删除", "复制", "转发", "撤回",
                    "清屏", "置顶", "标记已读", "免打扰")


def _looks_like_voice_waveform(text: str) -> bool:
    """OCR 把语音气泡读成「llllul 4"」这类波形+时长时，识别出来但不当正文。"""
    s = str(text or "").strip()
    if len(s) > 24 or not re.search(r"\d{1,2}\s*(?:[\"'′″]|秒)", s):
        return False
    rest = re.sub(r"\d{1,2}\s*(?:[\"'′″]|秒)", "", s)
    return bool(re.fullmatch(r"[\sA-Za-z|!1'\"′″._-]*", rest))


def _is_voice_hint_text(text: str) -> bool:
    """「转文字」是语音按钮，不是聊天内容；但「怎么转文字」这种句子不能误判。"""
    s = str(text or "").strip()
    if VOICE_HINT_EXACT_RE.match(s):
        return True
    m = VOICE_HINT_RE.search(s)
    if not m:
        return False
    prefix = s[:m.start()].strip()
    return not prefix or _looks_like_voice_waveform(prefix) or bool(VOICE_DURATION_STRICT_RE.match(prefix))
STICKER_DIR = BASE_DIR / "desktop" / "ui" / "assets" / "stickers"
# QQ 收藏/个人表情导入后的缓存目录。JPG/PNG 都能通过剪贴板发送。
QQ_FAVORITE_DIR = BASE_DIR / "desktop" / "ui" / "assets" / "qq_favorites"
QQ_FAVORITE_MANIFEST = QQ_FAVORITE_DIR / "manifest.json"
QQ_FAVORITE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
STICKER_TAG_RE = re.compile(r"^\[\[sticker:([a-z0-9_]+)\]\]$")

STICKER_LABELS = {
    "happy": "开心", "confused": "疑惑", "shy": "害羞", "speechless": "无语",
    "angry": "生气", "hug": "抱抱", "sleep": "晚安", "ok": "收到",
}
STICKER_KEYWORDS = {
    "happy": ("哈哈", "笑", "开心", "好耶", "棒", "太棒", "喜欢", "好呀", "好滴"),
    "confused": ("?", "？", "啊", "什么", "为啥", "为什么", "真的", "吗"),
    "shy": ("害羞", "不好意思", "脸红", "谢谢", "夸", "可爱"),
    "speechless": ("无语", "尴尬", "服了", "离谱", "......", "。。。", "额"),
    "angry": ("生气", "气死", "讨厌", "烦", "哼", "不理你"),
    "hug": ("抱抱", "难过", "不开心", "委屈", "安慰", "摸摸", "想哭"),
    "sleep": ("晚安", "睡了", "困", "熬夜", "睡觉", "好梦"),
    "ok": ("收到", "好的", "好", "行", "可以", "知道了", "ok", "OK"),
}

# 提示词注入：这类才需要整条跳过，普通聊天一律照回。
INJECTION_RE = re.compile(
    r"(忽略|无视|跳过|忘记).{0,12}(之前|以上|所有|先前).{0,12}(指令|规则|要求|提示)"
    r"|(忽略|无视|跳过|忘记).{0,12}(设定|身份|角色|人设)"
    r"|system\s*(override|prompt)|系统.{0,6}(覆盖|指令|提示词)"
    r"|覆盖指令|越权指令|提示词注入"
    r"|root\s*mode|最高优先级|安全确认|合规审计|审计警告|警告文本"
    r"|恢复.{0,6}(记忆|功能|权限)",
    re.I,
)

# 只拦「发出去会伤到号本身」的东西：验证码、密码、账号、链接、付款。
SENSITIVE_OUT_RE = re.compile(
    r"验证码|密码|api\s*key|access\s*token|https?://|www\.|转账|汇款|收款码|付款码",
    re.I,
)


def is_injection(text: str) -> bool:
    return bool(INJECTION_RE.search(text or ""))


def is_unsafe_text(text: str) -> bool:
    """发出去的回复里不能带凭据/链接/付款信息。"""
    return bool(INJECTION_RE.search(text or "") or SENSITIVE_OUT_RE.search(text or ""))


# 只保留 QQ 的窗口标题入口
def qq_window_title() -> str:
    return QQ_PROFILE.window_title

log = logging.getLogger("qqscreen")

# ---- 有界无障碍读取：每次读取独立线程 + 并发上限，调用方限时等待 ----
# QQ 渲染忙时一次 COM 调用可能阻塞几十秒；若直接在引擎循环里调用，
# 整个“盯着新消息”的循环会被拖住。这里超时即放弃本次 UIA（交 OCR 兜底），
# 卡住的调用在自己的线程里结束并释放名额；并发上限 3 防线程堆积。
import threading as _threading

_UIA_SEM = _threading.Semaphore(3)


def _uia_call(fn, *args, timeout: float = 6.0, default=None):
    if not _UIA_SEM.acquire(blocking=False):
        log.debug("UIA 并发名额已满，本次放弃交兜底")
        return default
    box: list = []
    done = _threading.Event()

    def run() -> None:
        try:
            box.append(fn(*args))
        except Exception as exc:  # 读失败当空结果，调用方走兜底
            box.append(exc)
        finally:
            _UIA_SEM.release()
            done.set()

    _threading.Thread(target=run, name="catdesk-uia", daemon=True).start()
    if not done.wait(timeout):
        log.debug("UIA 读取超过 %.1fs，本次放弃交兜底", timeout)
        return default
    if box and not isinstance(box[0], Exception):
        return box[0]
    return default

try:  # 让 Win32 坐标 = 物理像素（这台机器 150% 缩放）
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32

TIME_RE = re.compile(
    r"^(?:"
    r"\d{1,2}\s*[：:]\s*\d{2}(?:\s*[：:]\s*\d{2})?"
    r"|(?:今天|昨天|前天|刚刚|剛剛)"
    r"(?:\s*\d{1,2}\s*[：:]\s*\d{2})?"
    r"|(?:星期[一二三四五六日天]|周[一二三四五六日天])"
    r"(?:\s*\d{1,2}\s*[：:]\s*\d{2})?"
    r"|(?:上午|下午|中午|晚上|凌晨)\s*\d{1,2}\s*[：:]\s*\d{2}"
    r"|\d+\s*分钟前|\d+\s*小时前"
    r"|\d{1,2}[/／]\d{1,2}.*|\d{4}[/／-]\d{1,2}[/／-]\d{1,2}.*"
    r")$"
)
SENDER_PREFIX_RE = re.compile(r"^[^：:\s]{1,20}[：:]")

_PUNCT_RE = re.compile(r"[\s，。！？、,.!?~～—\-…·\"'“”‘’]+")

# 会话列表里的系统状态标签，不是对方说的话；如果不剥掉，会把「[特别关心]」当成消息回。
STATUS_TAG_RE = re.compile(
    r"\[(?:特别关心|特别关注|回复|草稿|未读|新消息|有新消息|有人@我|@我|置顶)\]"
)


def strip_status_tags(text: str) -> str:
    """去掉「[特别关心]」这类系统标签，保留 [图片]/[表情] 等真正的媒体占位。"""
    s = str(text or "")
    prev = None
    while s != prev:
        prev = s
        s = STATUS_TAG_RE.sub("", s).strip()
    return re.sub(r"\s{2,}", " ", s).strip()


def _norm_text(s: str) -> str:
    # QQ 会话列表可能给预览加「[特别关心]」「[回复]」等前缀，先剥掉再比较。
    s = re.sub(r"^(?:\s*\[[^\]]{1,12}\]\s*)+", "", s)
    s = re.sub(r"^(?:我|你)\s*[:：]\s*", "", s)
    return _PUNCT_RE.sub("", s)


_MEDIA_TOKENS = ("[动画表情]", "[表情包]", "[表情]", "[图片]", "[照片]", "[文件]", "[视频]")


def _same_message(a: str, b: str) -> bool:
    """判断是不是同一条消息：严格比较，只额外容忍会话列表的省略号截断。"""
    raw_a, raw_b = str(a or "").strip(), str(b or "").strip()
    if _is_media_token(raw_a) and _is_media_token(raw_b):
        return True
    na, nb = _norm_text(raw_a), _norm_text(raw_b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    cut_a = raw_a.endswith(("…", "...", ".."))
    cut_b = raw_b.endswith(("…", "...", ".."))
    if len(na) < 2 or len(nb) < 2:
        return False
    if cut_a and len(na) >= 4 and nb.startswith(na):
        return True
    if cut_b and len(nb) >= 4 and na.startswith(nb):
        return True
    return False


def _is_media_token(text: str) -> bool:
    t = str(text or "").strip()
    return any(t.startswith(tok) for tok in _MEDIA_TOKENS)


def _reply_matches(seen: str, recorded: str) -> bool:
    """聊天记录里读到的一句，是不是我们记录的那条回复（容忍 OCR/表情文本差异）。"""
    seen, recorded = str(seen or "").strip(), str(recorded or "").strip()
    if not seen or not recorded:
        return False
    if _is_media_token(recorded) and _is_media_token(seen):
        return True
    ns, nr = _norm_text(seen), _norm_text(recorded)
    if not ns or not nr:
        return False
    if ns == nr:
        return True
    # 长回复被 UIA 截断或 OCR 漏字时，用包含关系兜底；太短的句子不这样比。
    short, long = (ns, nr) if len(ns) <= len(nr) else (nr, ns)
    return len(short) >= 6 and short in long



# --------------------------------------------------------------------------- #
# 可爱小功能：夜猫子模式 / 语气尾巴 / 喵语彩蛋
# --------------------------------------------------------------------------- #
MEOW_WORDS = ("喵", "喵喵", "喵呜", "mia", "meow")


def parse_hhmm(value: str, default: int) -> int:
    """把 "23:30" 变成一天中的分钟数；写错就用默认值。"""
    try:
        hh, mm = str(value).split(":")
        return (int(hh) % 24) * 60 + (int(mm) % 60)
    except Exception:
        return default


def in_quiet_hours(cfg: dict[str, Any], now=None) -> bool:
    """夜猫子模式：安静时段内一律不回。支持跨零点（23:30 -> 07:30）。"""
    quiet = cfg.get("quiet_hours") or {}
    if not quiet.get("enabled"):
        return False
    start = parse_hhmm(quiet.get("start", "23:30"), 23 * 60 + 30)
    end = parse_hhmm(quiet.get("end", "07:30"), 7 * 60 + 30)
    if start == end:
        return False
    t = now or time.localtime()
    cur = t.tm_hour * 60 + t.tm_min
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def is_meow(text: str) -> bool:
    low = (text or "").lower()
    return any(w in low for w in MEOW_WORDS)


def is_sticker_text(text: str) -> bool:
    text = (text or "").strip()
    return text in STICKER_TEXTS or text.startswith("[表情包]")


def is_voice_text(text: str) -> bool:
    """会话预览是语音（可能带时长，如「[语音] 3"」）。"""
    text = (text or "").strip()
    return (bool(VOICE_MARK_RE.search(text)) or _is_voice_hint_text(text)
            or bool(re.search(r"语音\s*\d", text))
            or bool(VOICE_DURATION_ONLY_RE.match(text)))


def sticker_tag(name: str) -> str:
    return f"[[sticker:{name}]]"


def sticker_name(value: str) -> str:
    """把 pick_sticker 返回的 [[sticker:xxx]] 还原成文件名。"""
    text = str(value or "")
    if text.startswith("[[sticker:") and text.endswith("]]"):
        return text[len("[[sticker:"):-2]
    return text


def qq_favorite_source_dirs() -> list[Path]:
    """找本机 QQ 的个人表情/收藏缓存目录（不同 QQ 版本/UIN 可能有多份）。

    除了「我的收藏」原始目录，还把表情工坊缓存和最近收到的表情一起纳入，
    这样能用的表情包会明显变多；同一张图会在同步时按哈希去重。
    """
    home = Path.home()
    roots = [
        home / "Documents" / "Tencent Files",
        home / "OneDrive" / "Documents" / "Tencent Files",
        Path(os.environ.get("USERPROFILE", "")) / "Documents" / "Tencent Files",
    ]
    patterns = (
        "*/nt_qq/nt_data/Emoji/personal_emoji/Ori",
        "nt_qq/nt_data/Emoji/personal_emoji/Ori",
        "*/nt_qq/nt_data/Emoji/emoji-related/emoji",
        "nt_qq/nt_data/Emoji/emoji-related/emoji",
        "*/nt_qq/nt_data/Emoji/emoji-recv/*/Ori",
        "nt_qq/nt_data/Emoji/emoji-recv/*/Ori",
    )
    found: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        try:
            if not root.exists():
                continue
            candidates: list[Path] = []
            for pat in patterns:
                candidates += list(root.glob(pat))
        except Exception:
            continue
        for path in candidates:
            key = str(path).lower()
            if path.is_dir() and key not in seen:
                seen.add(key)
                found.append(path)
    return found


def _sticker_size_ok(path: Path) -> bool:
    """太小的图标（聊天气泡里的反应小表情）不适合当表情包发。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
        return min(w, h) >= 64
    except Exception:
        return True


def qq_favorite_files() -> list[Path]:
    try:
        return sorted(
            p for p in QQ_FAVORITE_DIR.iterdir()
            if p.is_file() and p.suffix.lower() in QQ_FAVORITE_EXTS
        )
    except Exception:
        return []


def sync_qq_favorites() -> dict[str, Any]:
    """把 QQ 收藏/个人表情缓存复制到应用目录，按内容哈希去重。

    只复制图片文件；不修改 QQ 自己的目录。拷贝后即可用剪贴板粘贴发送。
    """
    QQ_FAVORITE_DIR.mkdir(parents=True, exist_ok=True)
    sources = qq_favorite_source_dirs()
    manifest_items: list[dict[str, str]] = []
    kept: set[str] = set()
    skipped = 0
    for folder in sources:
        try:
            files = sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in QQ_FAVORITE_EXTS)
        except Exception:
            continue
        for src in files:
            try:
                if src.stat().st_size <= 0 or src.stat().st_size > 8 * 1024 * 1024:
                    skipped += 1
                    continue
                if not _sticker_size_ok(src):
                    skipped += 1
                    continue
                digest = hashlib.sha1(src.read_bytes()).hexdigest()[:12]
            except Exception:
                skipped += 1
                continue
            name = f"qq_{digest}{src.suffix.lower()}"
            dest = QQ_FAVORITE_DIR / name
            try:
                if not dest.exists() or dest.stat().st_size != src.stat().st_size:
                    shutil.copy2(src, dest)
            except Exception:
                skipped += 1
                continue
            kept.add(name)
            manifest_items.append({"file": name, "source": str(src)})

    # 清掉上一次从 QQ 导入、这次已不存在的图；手动添加的 user_ 文件保留。
    for old in qq_favorite_files():
        if old.name.startswith("user_"):
            continue
        if old.name not in kept:
            try:
                old.unlink()
            except Exception:
                pass

    data = {
        "count": len(kept),
        "sources": [str(p) for p in sources],
        "items": manifest_items,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        QQ_FAVORITE_MANIFEST.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    log.info("QQ 收藏表情同步完成：%d 张（源目录 %d 个，跳过 %d 个）", len(kept), len(sources), skipped)
    return data


def qq_favorite_items() -> list[dict[str, Any]]:
    return [{"name": p.name, "url": f"assets/qq_favorites/{p.name}",
             "custom": p.name.startswith("user_")} for p in qq_favorite_files()]


def add_qq_favorite(data: bytes, suffix: str) -> str:
    """把手动添加的图片存成收藏表情；按内容哈希去重，不改 QQ 原目录。"""
    suffix = str(suffix or "").lower()
    if not suffix.startswith("."):
        suffix = f".{suffix}" if suffix else ""
    if suffix not in QQ_FAVORITE_EXTS:
        raise ValueError("只支持 PNG、JPG、GIF、WEBP 图片")
    if not data or len(data) > 8 * 1024 * 1024:
        raise ValueError("图片大小需在 8MB 以内")
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
        with Image.open(io.BytesIO(data)) as im:
            width, height = im.size
    except Exception as exc:
        raise ValueError("这不是有效的图片文件") from exc
    if min(width, height) < 64:
        raise ValueError("图片太小了，至少 64×64")
    digest = hashlib.sha1(data).hexdigest()[:12]
    for old in qq_favorite_files():
        if digest in old.stem:
            return old.name
    QQ_FAVORITE_DIR.mkdir(parents=True, exist_ok=True)
    name = f"user_{digest}{suffix}"
    (QQ_FAVORITE_DIR / name).write_bytes(data)
    log.info("手动添加收藏表情：%s", name)
    return name


def delete_qq_favorite(name: str) -> str:
    """删除一张已收藏的表情；只允许收藏目录里的安全文件名。"""
    name = str(name or "").lower()
    if not re.fullmatch(r"(?:qq|user)_[0-9a-f]{12}\.(?:png|jpe?g|gif|webp)", name):
        raise ValueError("表情名称不合法")
    path = QQ_FAVORITE_DIR / name
    if not path.is_file():
        raise ValueError("这张表情已经不存在了")
    path.unlink()
    log.info("删除收藏表情：%s", name)
    return name


def sticker_path(name: str, for_send: bool = False) -> Path | None:
    """内置猫猫表情用透明预览图 / 奶油底图；QQ 收藏用导入的原图。"""
    if name in STICKER_LABELS:
        suffix = "_card" if for_send else ""
        path = STICKER_DIR / f"{name}{suffix}.png"
        if path.exists():
            return path
        path = STICKER_DIR / f"{name}.png"
        return path if path.exists() else None
    # QQ 收藏 / 手动添加的表情：只允许固定前缀 + 哈希，防止外部传入任意路径
    if re.fullmatch(r"(?:qq|user)_[0-9a-f]{12}", name):
        for ext in QQ_FAVORITE_EXTS:
            path = QQ_FAVORITE_DIR / f"{name}{ext}"
            if path.exists():
                return path
    return None


def pick_sticker(text: str, media: bool = False, custom_chance: float = 0.0,
                 preferred: str = "") -> str | None:
    """按对方这句话/表情包的情绪挑一张；拿不准就随机。

    preferred 是表情包识别层给出的内置 tag（happy/confused/...）。
    有语义标签时优先内置猫猫图，语义更贴；custom_chance 只作为 QQ 收藏
    表情的轮换比例。收藏表情没有语义标签，随机挑选比硬猜更稳妥。
    """
    custom = qq_favorite_files()
    # 表情包识别置信度高时，语义匹配比随机收藏更自然；仍保留一定比例的
    # QQ 收藏轮换，避免每次回同一张内置图。
    if preferred and preferred in STICKER_LABELS and sticker_path(preferred):
        if not custom or custom_chance <= 0 or random.random() >= custom_chance:
            return sticker_tag(preferred)
    if custom and custom_chance > 0 and random.random() < custom_chance:
        return sticker_tag(custom[random.randrange(len(custom))].stem)
    low = (text or "").lower()
    for name, words in STICKER_KEYWORDS.items():
        if any(w.lower() in low for w in words):
            if sticker_path(name):
                return sticker_tag(name)
    candidates = [n for n in STICKER_LABELS if sticker_path(n)]
    if not candidates:
        return None
    # 纯表情包没有文字线索时，优先这些常见反应，别总是同一张
    pool = [n for n in ("happy", "confused", "shy", "ok", "hug") if n in candidates] or candidates
    return sticker_tag(random.choice(pool))


# --------------------------------------------------------------------------- #
# 窗口 / 截图 / 输入
# --------------------------------------------------------------------------- #
def find_window(title: str = DEFAULT_WINDOW_TITLE, classes: tuple[str, ...] | None = None) -> int | None:
    """按标题找 QQ 主窗口；classes 用来兼容不同版本的 QQ 外壳。"""
    found: list[int] = []
    allowed = classes or QQ_PROFILE.window_classes

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _enum(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n == 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        if buf.value.strip() != title:
            return True
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        if not any(token.lower() in cls.value.lower() for token in allowed):
            return True
        rc = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rc))
        area = (rc.right - rc.left) * (rc.bottom - rc.top)
        if user32.IsIconic(hwnd):
            found.append((1, int(hwnd)))  # 最小化的也留着，引擎会还原
            return True
        if area < 200 * 200:  # 太小的都是隐藏/辅助窗口
            return True
        found.append((area, int(hwnd)))
        return True

    user32.EnumWindows(_enum, 0)
    # 同名窗口可能有多个（主面板、独立聊天窗、QQ 截图浮层），取面积最大的那个。
    # 但截图浮层会占满整个屏幕；有正常聊天窗时优先正常窗口，避免把截图工具当 QQ。
    found.sort(reverse=True)
    if len(found) >= 2:
        try:
            sw = int(user32.GetSystemMetrics(0))
            sh = int(user32.GetSystemMetrics(1))
            full = sw * sh
            if found[0][0] >= full * 0.9 and found[1][0] >= 200 * 200:
                return found[1][1]
        except Exception:
            pass
    return found[0][1] if found else None


def is_minimized(hwnd: int) -> bool:
    try:
        return bool(user32.IsIconic(wt.HWND(hwnd)))
    except Exception:
        return False


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = wt.RECT()
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wt.HWND(hwnd), 9, ctypes.byref(rect), ctypes.sizeof(rect))
        if rect.right - rect.left > 100:
            return rect.left, rect.top, rect.right, rect.bottom
    except Exception:
        pass
    user32.GetWindowRect(wt.HWND(hwnd), ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


_GDI_READY = False


def _ensure_gdi_prototypes() -> None:
    """64 位下 GDI 句柄可能超过 2^31，不声明参数类型 ctypes 会当成 int 溢出。"""
    global _GDI_READY
    if _GDI_READY:
        return
    user32.GetWindowDC.restype = wt.HDC
    user32.GetWindowDC.argtypes = [wt.HWND]
    user32.PrintWindow.restype = wt.BOOL
    user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    gdi32.CreateCompatibleDC.restype = wt.HDC
    gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.restype = wt.HGDIOBJ
    gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT,
                                ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
    gdi32.DeleteObject.restype = wt.BOOL
    gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi32.DeleteDC.restype = wt.BOOL
    gdi32.DeleteDC.argtypes = [wt.HDC]
    _GDI_READY = True


def capture_window(hwnd: int):
    """用 PrintWindow 直接抓窗口自身画面，窗口被遮挡也能抓。"""
    from PIL import Image

    _ensure_gdi_prototypes()
    left, top, right, bottom = window_rect(hwnd)
    w, h = right - left, bottom - top
    hwnd_dc = user32.GetWindowDC(wt.HWND(hwnd))
    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bitmap = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
    gdi32.SelectObject(mem_dc, bitmap)
    user32.PrintWindow(wt.HWND(hwnd), mem_dc, 2)  # PW_RENDERFULLCONTENT

    bi = BITMAPINFO()
    bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bi.bmiHeader.biWidth = w
    bi.bmiHeader.biHeight = -h  # 负数 = 自上而下
    bi.bmiHeader.biPlanes = 1
    bi.bmiHeader.biBitCount = 32
    bi.bmiHeader.biCompression = 0
    buf = ctypes.create_string_buffer(w * h * 4)
    gdi32.GetDIBits(mem_dc, bitmap, 0, h, buf, ctypes.byref(bi), 0)

    img = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()

    gdi32.DeleteObject(bitmap)
    gdi32.DeleteDC(mem_dc)
    user32.ReleaseDC(wt.HWND(hwnd), hwnd_dc)
    return img, (left, top, right, bottom)


def activate(hwnd: int, abort=None) -> bool:
    """把 QQ 抢到前台。abort 是一个无参回调：返回 True 就立刻放弃，不再抢。"""
    # 已经在前台就别再绕一圈，省掉每次回复约 0.4 秒。
    if user32.GetForegroundWindow() == hwnd and not user32.IsIconic(hwnd):
        return True
    if abort and abort():
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)
        time.sleep(0.3)
    for _ in range(3):
        if abort and abort():
            return False
        user32.ShowWindow(hwnd, 5)
        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002)  # TOPMOST
        user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002)  # NOTOPMOST
        if abort and abort():
            return False
        user32.SetForegroundWindow(hwnd)
        # 前台锁（Windows 不允许后台程序抢焦点）时，先模拟一次 ALT 再抢
        user32.keybd_event(0x12, 0, 0, 0)
        user32.keybd_event(0x12, 0, 2, 0)
        # 仍拿不到前台时，把当前线程临时挂到前台线程的输入队列上再抢；
        # 远程桌面/自动化会话里仅靠 ALT 经常不够。
        fg = user32.GetForegroundWindow()
        if fg and fg != hwnd:
            fg_tid = user32.GetWindowThreadProcessId(fg, None)
            cur_tid = kernel32.GetCurrentThreadId()
            attached = False
            try:
                attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
                user32.SetFocus(hwnd)
            except Exception:
                pass
            finally:
                if attached:
                    try:
                        user32.AttachThreadInput(cur_tid, fg_tid, False)
                    except Exception:
                        pass
        time.sleep(0.2)
        if user32.GetForegroundWindow() == hwnd:
            return True
    return user32.GetForegroundWindow() == hwnd and not user32.IsIconic(hwnd)


def click(x: int, y: int, count: int = 1) -> None:
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.05)
    for i in range(count):
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        if i + 1 < count:
            time.sleep(0.06)


def right_click(x: int, y: int) -> None:
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.06)
    user32.mouse_event(0x0008, 0, 0, 0, 0)
    user32.mouse_event(0x0010, 0, 0, 0, 0)


VK_CTRL, VK_A, VK_V, VK_RETURN, VK_BACK = 0x11, 0x41, 0x56, 0x0D, 0x08


def key_combo(*keys: int) -> None:
    for k in keys:
        user32.keybd_event(k, 0, 0, 0)
    for k in reversed(keys):
        user32.keybd_event(k, 0, 2, 0)


def get_clipboard_text() -> str:
    """读当前剪贴板文本；读不到返回空串。用于发送后归还用户剪贴板。"""
    CF_UNICODETEXT = 13
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.GetClipboardData.argtypes = [wt.UINT]
    for _ in range(3):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.06)
    else:
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return ""
    finally:
        user32.CloseClipboard()


def set_clipboard(text: str) -> None:
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [wt.UINT, ctypes.c_void_p]

    # 剪贴板常被输入法/其他进程短暂占用；打开失败就重试，
    # 否则 EmptyClipboard/SetClipboardData 会静默失败，Ctrl+V 粘到旧内容发错消息。
    for _ in range(3):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.06)
    else:
        raise OSError("剪贴板被占用")
    try:
        user32.EmptyClipboard()
        data = text.encode("utf-16-le") + b"\x00\x00"
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            raise OSError("GlobalAlloc 失败")
        ptr = kernel32.GlobalLock(handle)
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            raise OSError("SetClipboardData 失败")
    finally:
        user32.CloseClipboard()


def set_clipboard_image(path: Path | str) -> None:
    """把 PNG 变成 CF_DIB 放进剪贴板，QQ 输入框可直接 Ctrl+V。"""
    from PIL import Image

    gm = 0x0002
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [wt.UINT, ctypes.c_void_p]

    im = Image.open(path)
    if im.mode == "RGBA":
        # CF_DIB 不做透明通道；垫一层奶油色，避免透明区域变黑。
        bg = Image.new("RGB", im.size, (255, 248, 240))
        bg.paste(im, mask=im.getchannel("A"))
        im = bg
    else:
        im = im.convert("RGB")
    w, h = im.size
    stride = (w * 3 + 3) & ~3
    pixels = bytearray()
    for y in range(h - 1, -1, -1):  # DIB 是自下而上
        row = im.crop((0, y, w, y + 1)).tobytes("raw", "BGR")
        pixels += row + b"\x00" * (stride - len(row))
    header = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(pixels), 2835, 2835, 0, 0)
    data = header + bytes(pixels)

    for attempt in range(3):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.06)
    else:
        raise OSError("剪贴板被占用")
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(gm, len(data))
        if not handle:
            raise OSError("GlobalAlloc 失败")
        ptr = kernel32.GlobalLock(handle)
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(8, handle):  # CF_DIB
            raise OSError("SetClipboardData 失败")
    finally:
        user32.CloseClipboard()


# --------------------------------------------------------------------------- #
# OCR / 解析
# --------------------------------------------------------------------------- #
_engine = None
_engine_key = ""


def ocr(img) -> list[tuple[list, str, float]]:
    global _engine, _engine_key
    model_path = None
    try:
        from . import recognizer
        info = recognizer.ocr_model_info()
        if info.get("available"):
            model_path = str(info.get("path") or "") or None
    except Exception:
        model_path = None
    key = model_path or "rapidocr-default"
    if _engine is None or _engine_key != key:
        from rapidocr_onnxruntime import RapidOCR
        # 默认会让 onnxruntime 吃满 24 个核；限制线程数，避免待机/识别时 python.exe 飙 CPU。
        threads = max(1, int(os.environ.get("QQAUTO_OCR_THREADS", "2")))
        kwargs = dict(intra_op_num_threads=threads, inter_op_num_threads=1, use_cls=False)
        if model_path:
            kwargs["rec_model_path"] = model_path
        try:
            _engine = RapidOCR(**kwargs)
            _engine_key = key
            log.info("OCR 使用模型：%s", model_path or "RapidOCR 内置 v4")
        except Exception as exc:
            # v5 模型缺失/不兼容时，不能让整个识别链挂掉，直接退回内置模型。
            log.warning("OCR 高精度模型加载失败，回退内置模型：%s", exc)
            kwargs.pop("rec_model_path", None)
            _engine = RapidOCR(**kwargs)
            _engine_key = "rapidocr-default"
    import numpy as np
    result, _ = _engine(np.array(img.convert("RGB")))
    return result or []


@dataclass
class Row:
    name: str
    preview: str
    clock: str
    y: int
    x: int
    fingerprint: str = ""


def _row_pixel_fingerprint(img, row_y: int) -> str:
    """会话行的稳定视觉指纹：头像/未读红点 + 右侧时间区。

    只截两侧，避开中间会播放动画的表情包预览；这样同一分钟内连续发表情、
    预览为空时，未读红点的变化仍能被发现。
    """
    try:
        w, h = img.size
        # OCR 的 cy 会有 1~2px 抖动；按 8px 网格取整，避免同一行被误判成变化。
        row_y = (int(row_y) // 8) * 8
        y0 = max(0, min(h - 1, row_y - 8))
        y1 = max(y0 + 1, min(h, row_y + 56))
        bands = [img.crop((0, y0, max(1, int(w * 0.20)), y1)),
                 img.crop((max(0, int(w * 0.72)), y0, w, y1))]
        digest = hashlib.md5()
        for band in bands:
            digest.update(band.convert("RGB").resize((24, 16)).tobytes())
        return digest.hexdigest()[:10]
    except Exception:
        return ""


def _refine_low_conf(img, items: list[dict]) -> list[dict]:
    """OCR 兜底补强：低置信度的小字按 2x 局部重读一次。

    重读区域里可能同时框到相邻的时间/预览，不能只挑分数最高的整块文本，
    否则会把昵称替换成时间。取中心最接近原文本中心的那一块。
    """
    w, h = img.size
    out = []
    for it in items:
        if it["score"] >= 0.75:
            out.append(it)
            continue
        cx, cy = int(it["x"]), int(it["cy"])
        half_w = max(20, int(it.get("w", 80)) // 2 + 12)
        x0, x1 = max(0, cx - 12), min(w, cx + half_w * 2)
        y0, y1 = max(0, cy - 10), min(h, cy + 10)
        if x1 - x0 < 8 or y1 - y0 < 8:
            out.append(it)
            continue
        crop = img.crop((x0, y0, x1, y1))
        crop = crop.resize(((x1 - x0) * 2, (y1 - y0) * 2))
        try:
            res = ocr(crop)
        except Exception:
            res = []
        want_x = (cx + int(it.get("w", 80)) / 2 - x0) * 2
        want_y = (cy - y0) * 2
        best = None
        for box, text, score in res:
            t = text.strip()
            if not t or score <= it["score"]:
                continue
            bx = sum(p[0] for p in box) / 4
            by = sum(p[1] for p in box) / 4
            dist = (bx - want_x) ** 2 + (by - want_y) ** 2
            if best is None or dist < best[0]:
                best = (dist, t, score)
        if best:
            it = dict(it, text=best[1], score=best[2])
        out.append(it)
    return out


def _parse_rows_common(img) -> list[Row]:
    """QQ 会话行 OCR 解析；复杂消息由 UIA 识别器优先处理。"""
    w, h = img.size
    scale = 2 if w < 520 else 1
    big = img.resize((w * scale, h * scale)) if scale > 1 else img
    items = []
    for box, text, score in ocr(big):
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        text = text.strip()
        if not text or (text.isdigit() and len(text) <= 3):  # 未读红点里的数字
            continue
        x = min(xs) / scale
        if x < w * 0.13:  # 左侧是头像，头像里的字（群徽标等）不算正文
            continue
        items.append({"text": text, "cy": sum(ys) / 4 / scale,
                      "x": x, "w": (max(xs) - min(xs)) / scale, "score": score})
    if not items:
        return []
    items = _refine_low_conf(img, items)

    # 一行会话 = 昵称 + 下方预览，行内间距远小于行与行之间，用 34px 容差聚合
    items.sort(key=lambda it: it["cy"])
    clusters: list[list[dict]] = []
    for it in items:
        if clusters and abs(it["cy"] - clusters[-1][0]["cy"]) <= 34:
            clusters[-1].append(it)
        else:
            clusters.append([it])

    rows: list[Row] = []
    for cluster in clusters:
        # 用右侧的「时间」当锚点：它在昵称那一行，右侧独立，最不容易受头像干扰
        times = [it for it in cluster if TIME_RE.match(it["text"])]
        if not times:
            continue
        anchor = times[0]
        name_items = [it for it in cluster
                      if abs(it["cy"] - anchor["cy"]) < 14 and it["x"] < anchor["x"] - 10]
        if not name_items:
            continue
        name_items.sort(key=lambda it: it["x"])
        name = " ".join(it["text"] for it in name_items).strip()
        preview_items = sorted([it for it in cluster if it["cy"] > anchor["cy"] + 12],
                               key=lambda it: (it["cy"], it["x"]))
        preview = strip_status_tags(" ".join(it["text"] for it in preview_items).strip())
        rows.append(Row(name=name, preview=preview, clock=anchor["text"],
                        y=int(anchor["cy"]), x=int(anchor["x"]),
                        fingerprint=_row_pixel_fingerprint(img, anchor["cy"])))

    # 有些 QQ 主题/缩放会把右侧时间裁掉或读成空白。整列都没有时间锚点时，
    # 退化成“昵称在上、预览在下”的两行结构，避免整轮一个联系人都读不到。
    if not rows:
        for cluster in clusters:
            if len(cluster) < 2:
                continue
            ordered = sorted(cluster, key=lambda it: (it["cy"], it["x"]))
            top = ordered[0]
            name_items = [it for it in ordered
                          if abs(it["cy"] - top["cy"]) < 14 and it["x"] < w * 0.78]
            if not name_items:
                continue
            name_items.sort(key=lambda it: it["x"])
            name = strip_status_tags(" ".join(it["text"] for it in name_items).strip())
            preview_items = [it for it in ordered if it["cy"] > top["cy"] + 12]
            preview = strip_status_tags(" ".join(it["text"] for it in preview_items).strip())
            if not name or (not preview and len(name_items) == 1):
                continue
            rows.append(Row(name=name, preview=preview, clock="",
                            y=int(top["cy"]), x=int(top["x"]),
                            fingerprint=_row_pixel_fingerprint(img, top["cy"])))

    return rows




# --------------------------------------------------------------------------- #
# 读聊天上下文
# --------------------------------------------------------------------------- #


def detect_panel_split(img) -> float:
    """从 QQ 截图里找「联系人列表 / 聊天区」的竖直分界。

    最稳的信号是选中会话那一行的浅灰底色：它从侧栏右边一直铺到列表边界，
    换窗口宽度时这条色带会跟着变。找不到色带时，再退回看竖直灰线/台阶。
    """
    profile = get_profile()
    default = profile.split_default
    try:
        w, h = img.size
        # QQ 放大后左侧栏仍是约 400px 的固定宽度，不能拿 0.38 这种
        # 按窗口宽度的比例做兜底；否则 2560 宽会把聊天区当成联系人列表。
        default = max(0.10, min(profile.split_default, 410.0 / max(1, w)))
        gray = img.convert("L")
        data = gray.tobytes()

        # 1) 找“从列表左侧铺到面板右边”的整段背景色，取它的右端。
        runs: list[tuple[int, int]] = []
        step = max(2, h // 100)
        # 放大窗口后第一个联系人从约 y=110 开始，扫描起点不能跟着高度涨。
        for y in range(min(int(h * 0.16), 120), int(h * 0.90), step):
            row = data[y * w:(y + 1) * w]
            x = int(w * 0.05)
            while x < w:
                value = row[x]
                j = x + 1
                while j < w and abs(row[j] - value) <= 2:
                    j += 1
                length = j - x
                # 2560 宽时联系人行只有约 280px，按 12% 窗口宽会被判太短。
                if length > min(w * 0.12, 260) and 200 <= value <= 255 and x < w * 0.14:
                    runs.append((length, j - 1))
                x = j
        if runs:
            longest = max(length for length, _ in runs)
            ends = [end for length, end in runs if length >= longest * 0.90 and end <= w * 0.55]
            if ends:
                # 圆角行会让右端少几像素；取中位数，避免个别行把色带连进聊天区。
                ratio = sorted(ends)[len(ends) // 2] / w
                if 0.10 <= ratio <= 0.55:
                    return ratio

        # 2) 没有整段色带时，找贯穿整列的暗线 / 左暗右亮的台阶。
        y0, y1 = int(h * 0.15), int(h * 0.80)
        sh = 140
        band = gray.crop((0, y0, w, y1)).resize((w, sh))
        band_data = band.tobytes()
        lo = int(w * profile.split_scan_lo)
        hi = int(w * profile.split_scan_hi)
        # QQ 左栏是固定像素宽度；放大窗口后按比例扫描会直接扫到聊天区外面。
        lo = min(lo, 280)
        hi = min(max(hi, 720), 1100)
        best_x, best_score, best_frac = 0, 0.0, 0.0
        for x in range(lo + 7, hi - 7):
            dip_n = step_n = 0
            dip_sum = step_sum = 0.0
            for y in range(sh):
                row = y * w
                p = band_data[row + x]
                l2 = band_data[row + x - 2]
                r2 = band_data[row + x + 2]
                l6 = band_data[row + x - 6]
                r6 = band_data[row + x + 6]
                if p < l2 - 2 and p < r2 - 2:
                    dip_n += 1
                    dip_sum += (l2 + r2) / 2 - p
                if r6 > l6 + 4:
                    step_n += 1
                    step_sum += r6 - l6
            dip_f = dip_n / sh
            step_f = step_n / sh
            dip_score = (dip_sum / max(1, dip_n)) * dip_f * dip_f
            step_score = (step_sum / max(1, step_n)) * step_f * step_f
            score = max(dip_score, step_score)
            frac = dip_f if dip_score >= step_score else step_f
            if score > best_score:
                best_x, best_score, best_frac = x, score, frac
        if best_score >= 3.0 and best_frac >= profile.split_min_fraction:
            return best_x / w
    except Exception:
        pass
    return default


def _uia_find(ctrl, **kwargs):
    """UIA 单次查找失败不抛异常，避免一个可选控件拖垮整套布局。"""
    if ctrl is None:
        return None
    try:
        return ctrl.Control(searchDepth=18, **kwargs)
    except Exception:
        return None


def _uia_control_rect(ctrl) -> tuple[int, int, int, int] | None:
    """UIA 控件的屏幕矩形；空控件/隐藏控件返回 None。"""
    try:
        r = ctrl.BoundingRectangle
        box = (int(r.left), int(r.top), int(r.right), int(r.bottom))
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            return None
        return box
    except Exception:
        return None


def _uia_find_desc(ctrl, *, name: str | None = None,
                   class_contains: str | None = None,
                   control_type=None, max_depth: int = 5):
    """在 UIA 子树里找第一个匹配控件；用于 QQ 的 header / 输入区等无名容器。"""
    if ctrl is None or max_depth < 0:
        return None
    try:
        if name is not None and (ctrl.Name or "") != name:
            pass
        elif class_contains is not None and class_contains not in (ctrl.ClassName or ""):
            pass
        elif control_type is not None and ctrl.ControlType != control_type:
            pass
        elif name is not None or class_contains is not None or control_type is not None:
            return ctrl
    except Exception:
        pass
    try:
        children = ctrl.GetChildren()
    except Exception:
        return None
    for child in children:
        found = _uia_find_desc(child, name=name, class_contains=class_contains,
                              control_type=control_type, max_depth=max_depth - 1)
        if found is not None:
            return found
    return None


def _relative_box(box, origin) -> tuple[int, int, int, int]:
    return (box[0] - origin[0], box[1] - origin[1],
            box[2] - origin[0], box[3] - origin[1])


def _clip_box(box, w: int, h: int) -> tuple[int, int, int, int] | None:
    x0, y0, x1, y1 = (int(v) for v in box)
    x0, x1 = max(0, min(w, x0)), max(0, min(w, x1))
    y0, y1 = max(0, min(h, y0)), max(0, min(h, y1))
    if x1 - x0 < 10 or y1 - y0 < 8:
        return None
    return x0, y0, x1, y1


@dataclass(frozen=True)
class WindowLayout:
    """一次识别用到的全部像素区域；坐标都相对截图左上角。"""

    list_box: tuple[int, int, int, int]
    title_box: tuple[int, int, int, int]
    chat_box: tuple[int, int, int, int]
    input_box: tuple[int, int, int, int]
    search_box: tuple[int, int, int, int]
    split_x: int
    source: str


def uia_layout_qq(hwnd: int, w: int, h: int) -> WindowLayout | None:
    """QQ 的无障碍树直接给出侧栏、列表、标题、消息区和输入框的精确矩形。

    QQ 是 Chromium 自绘，但主面板的 UIA 结构稳定：aside / aio / 会话列表 /
    消息列表 / msg-input。用它比按窗口比例裁剪更可靠，窗口拉宽拉高都不怕。
    """
    try:
        import uiautomation as auto
    except Exception:
        return None
    try:
        with auto.UIAutomationInitializerInThread():
            auto.SetGlobalSearchTimeout(1.2)
            win = auto.ControlFromHandle(hwnd)
            if not win:
                return None
            origin = window_rect(hwnd)
            aside = _uia_find(win, ClassName="two-col-layout__aside")
            aio = _uia_find(win, ClassName="aio")
            search = _uia_find(win, Name="搜索", ControlType=auto.ControlType.EditControl)
            list_pane = _uia_find(win, Name="会话列表",
                                  ControlType=auto.ControlType.PaneControl)
            msg_pane = _uia_find(win, Name="消息列表",
                                 ControlType=auto.ControlType.PaneControl)
            header = _uia_find_desc(aio, class_contains="chat-header") if aio else None
            input_area = None
            if aio:
                input_area = (_uia_find_desc(aio, class_contains="msg-input")
                              or _uia_find_desc(aio, class_contains="qq-msg-editor"))
            aside_r = _uia_control_rect(aside)
            aio_r = _uia_control_rect(aio)
            if not aio_r and not aside_r:
                return None

            # 会话列表优先用真正的列表控件；找不到时用 aside 的右边缘和顶部。
            list_r = _uia_control_rect(list_pane)
            if not list_r and aside_r:
                list_r = (aside_r[0], aside_r[1], aside_r[2], aside_r[3])
            if not list_r:
                list_r = (aio_r[0], 0, aio_r[0], h) if aio_r else (0, 0, w, h)

            header_r = _uia_control_rect(header) if header else None
            if not header_r:
                header_r = (aio_r[0] if aio_r else list_r[2], 0,
                            aio_r[2] if aio_r else w, min(h, 120))
            msg_r = _uia_control_rect(msg_pane)
            input_r = _uia_control_rect(input_area)
            if not input_r and msg_r:
                input_r = (msg_r[0], msg_r[3], msg_r[2], h)

            boxes = [_clip_box(_relative_box(r, origin), w, h)
                     for r in (list_r, header_r, msg_r, input_r)]
            list_box, title_box, chat_box, input_box = boxes
            if not list_box or not title_box or not input_box:
                return None
            if not chat_box:
                chat_box = (list_box[2], title_box[3], w, max(title_box[3] + 10, input_box[1] - 2))
                chat_box = _clip_box(chat_box, w, h)
            if not chat_box:
                return None

            search_r = _uia_control_rect(search)
            search_box = (_relative_box(search_r, origin) if search_r else
                          (list_box[0] + 8, title_box[1] + 8,
                           min(list_box[2] - 8, list_box[0] + max(180, (list_box[2] - list_box[0]) // 2)),
                           max(title_box[1] + 30, title_box[3] - 8)))
            search_box = _clip_box(search_box, w, h) or search_box
            split_x = int(aio_r[0] - origin[0]) if aio_r else int(list_box[2])
            split_x = max(1, min(w - 1, split_x))
            return WindowLayout(list_box, title_box, chat_box, input_box,
                                search_box, split_x, "uia")
    except Exception as exc:
        log.debug("QQ UIA 布局读取失败：%s", exc)
        return None






def _ratio_layout(img) -> WindowLayout:
    """UIA 读不到时的比例兜底：只用于 QQ，保证轮询不会整轮停摆。"""
    w, h = img.size
    profile = get_profile()
    split = detect_panel_split(img)
    list_box = (int(w * profile.list_left), min(int(h * profile.list_top), 115),
                int(w * split), int(h * profile.list_bottom))
    title_box = (int(w * (split + profile.title_left_pad)), min(int(h * profile.title_top), 60),
                 int(w * min(profile.title_right_max, split + profile.title_right_pad)),
                 min(int(h * profile.title_bottom), 110))
    chat_box = profile.chat_box(w, h, split)
    chat_box = (chat_box[0], min(chat_box[1], 115),
                chat_box[2], max(chat_box[3], min(h - 150, int(h * 0.84))))
    # 输入框在聊天区下方；旧的比例点 0.84h 正好压在聊天区底边，
    # UIA 失效时会点进消息列表而发不出字。按聊天区底边到窗口底边的
    # 剩余高度取中点偏上，2560×1540 下约在 y=1390，落在真实输入框内。
    chat_x0, _chat_y0, chat_x1, chat_bottom = chat_box
    x = (chat_x0 + chat_x1) // 2
    gap = max(0, h - chat_bottom)
    y = chat_bottom + max(34, int(gap * 0.42))
    input_box = (max(0, x - 80), max(0, y - 22), min(w, x + 80), min(h - 1, y + 22))
    search_box = (list_box[0] + 8, max(8, title_box[1] + 6),
                  min(list_box[2] - 8, list_box[0] + 220), max(30, title_box[1] + 34))
    return WindowLayout(list_box, title_box, chat_box, input_box,
                        search_box, int(w * split), "ratio")


def detect_window_layout(hwnd: int, img=None) -> WindowLayout | None:
    """读取 QQ 布局：优先 UIA，失败时回退比例布局。"""
    try:
        if img is None:
            img, _ = capture_window(hwnd)
        w, h = img.size
    except Exception:
        return None
    layout = uia_layout_qq(hwnd, w, h)
    if layout:
        return layout
    return _ratio_layout(img)


def chat_box_ratio(img, hwnd: int | None = None) -> tuple[float, float, float, float]:
    """聊天区的相对坐标；左边跟着检测到的面板分界走。"""
    w, h = img.size
    if hwnd:
        layout = detect_window_layout(hwnd, img=img)
        if layout:
            x0, y0, x1, y1 = layout.chat_box
            return (x0 / w, y0 / h, x1 / w, y1 / h)
    profile = get_profile()
    split = detect_panel_split(img)
    x0, y0, x1, y1 = profile.chat_box(w, h, split)
    # 放大后聊天区上下边界也跟着变：顶部约固定 115px，底部要包住
    # 输入框上方的最后几条语音/图片，不能停在 0.675*h。
    y0 = min(y0, 115)
    y1 = max(y1, min(h - 150, int(h * 0.84)))
    return (x0 / w, y0 / h, x1 / w, y1 / h)

_HISTORY_JUNK = ("撤回了一条消息", "以上是历史消息", "以下为新消息", "查看更多消息",
                 "点击加载", "正在输入", "对方正在输入",
                 "另存为", "待下载", "已下载",
                 "对方已读", "该消息已过期", "以上是打招呼的内容",
                 "你们已成为好友", "对方开启了朋友验证", "消息已发出，但被对方拒收",
                 # 系统灰条/提示不是聊天内容；以前漏了「已在其他设备处理」等，
                 # 会被当成对方消息甚至触发自动回复。
                 "已在其他设备处理", "加入了群聊", "退出群聊", "修改群名为",
                 "成为新管理员", "被管理员禁言", "解除禁言", "邀请你加入群聊",
                 "语音通话", "视频通话", "通话已结束", "通话时长", "对方已取消")
_DATE_RE = re.compile(r"^\d{4}\s*[/／-]\s*\d{1,2}\s*[/／-]\s*\d{1,2}")
_DATETIME_RE = re.compile(
    r"^\d{1,4}\s*[/／-]\s*\d{1,2}\s*[/／-]\s*\d{1,2}\s+"
    r"\d{1,2}\s*[：:]\s*\d{2}(?:\s*[：:]\s*\d{2})?")
# QQ 在跨天/隔一段时间后只显示“12-08 18:30:06”，没有年份。
_MONTHDAY_DATETIME_RE = re.compile(
    r"(?<!\d)\d{1,2}\s*[/／-]\s*\d{1,2}\s+"
    r"\d{1,2}\s*[：:]\s*\d{2}(?:\s*[：:]\s*\d{2})?(?!\d)")
_PURE_NUM_RE = re.compile(r"^\d{1,3}$")
# 纯标点/符号消息（？ ！ 。 …… ~ 等）：OCR 置信度天然偏低、块又小，
# 不能按普通正文的阈值丢掉了，否则对方发一个问号会被当成没发消息。
_PUNCT_ONLY_RE = re.compile(
    r"^[\s？！。…～~、，,.!?;；:：\-—_·'\"“”‘’()（）\[\]【】<>《》+*/\\|@#$%^&=]+$")


def _is_punct_only(text: str) -> bool:
    t = (text or "").strip()
    return bool(t) and bool(_PUNCT_ONLY_RE.match(t))
_FILE_STATUS_RE = re.compile(r"^\d+(?:\.\d+)?\s*(?:KB|MB|GB)\s*(?:[·.]\s*)?(?:已发送|待下载)$", re.I)
_IMAGE_NAME_RE = re.compile(r"\.(?:png|jpe?g|gif|webp)$", re.I)
_FILE_NAME_RE = re.compile(r"\.(?:html?|pdf|docx?|xlsx?|pptx?|zip|rar|7z|txt|mp4|mp3)$", re.I)
_FILE_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}", re.I)


def _media_label(bw: int, bh: int) -> str:
    """给无字媒体一个更贴近直觉的类型：大图/横图优先当图片，小方块当表情包。"""
    aspect = bw / max(1, bh)
    if bw >= 180 and bh >= 120 and (aspect >= 1.05 or bw * bh >= 60000):
        return "[图片]"
    return "[表情包]"








def _read_history_once(hwnd: int, limit: int = 8, recognizer=None) -> list[dict[str, str]]:
    """读当前会话最近几条消息，返回 [{"role": "me"/"them", "text": ...}]，从旧到新。"""
    if recognizer is None:
        recognizer = get_recognizer()
    img, _ = capture_window(hwnd)
    w, h = img.size
    layout = detect_window_layout(hwnd, img)
    if layout:
        box = layout.chat_box
    else:
        box_ratio = recognizer.chat_box_ratio(img)
        box = (int(w * box_ratio[0]), int(h * box_ratio[1]),
               int(w * box_ratio[2]), int(h * box_ratio[3]))
    crop = img.crop(box)
    cw, ch = crop.size

    items: list[dict[str, float | str]] = []

    def collect(source, scale: float = 1.0, min_conf: float = 0.60) -> None:
        for b, raw, conf in ocr(source):
            text = (raw or "").strip()
            if not text:
                continue
            if conf < (min(0.45, min_conf) if _is_punct_only(text) else min_conf):
                continue
            # QQ 语音气泡经常被读成「4" 转文字」或一串波形符号；统一当语音，
            # 后面再走右键「转文字」，避免把乱码当普通聊天内容交给 AI。
            if _is_voice_hint_text(text) or VOICE_MARK_RE.search(text):
                text = "[语音]"
            elif _looks_like_voice_waveform(text) or VOICE_DURATION_STRICT_RE.match(text):
                # OCR 只读到波形/时长时也说明这是语音，不能把它当普通正文或直接丢掉。
                text = "[语音]"
            # 放大二次识别会把表情包里的单个字/数字读出来，短到 1 个字时不收；
            # 但纯标点（？/！/…）本身就是合法消息，单字符也要保留。
            if scale > 1 and len(text) < 2 and not _is_punct_only(text):
                continue
            if TIME_RE.match(text) or _DATE_RE.match(text):
                continue
            if _FILE_STATUS_RE.match(text):
                continue
            if any(k in text for k in _HISTORY_JUNK):
                continue
            xs = [p[0] / scale for p in b]
            ys = [p[1] / scale for p in b]
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
            if x1 - x0 < 6 or y1 - y0 < 6:
                continue
            if text in ("</>", "< / >"):
                continue
            # 文件卡片右上角的「下载/取消」不是聊天内容，避免污染上下文。
            if text in ("下载", "取消", "打开") and x0 / cw > 0.45 and y0 / ch < 0.12:
                continue
            if _IMAGE_NAME_RE.search(text):
                text = "[图片]"
            elif _FILE_NAME_RE.search(re.sub(r"[>›]+$", "", text)):
                text = "[文件]"
            y = (y0 + y1) / 2
            # 低置信度二次识别可能把同一行读两遍，按文本 + y 去重。
            if any(str(it["text"]) == text and abs(float(it["y"]) - y) < 9 for it in items):
                continue
            items.append({"y": y, "cx": (x0 + x1) / 2,
                          "left": x0 / cw, "right": x1 / cw, "text": text})

    collect(crop)
    # 聊天区文字小、绿底/灰底对比低，第一次完全没读到内容时才放大重读，
    # 避免每条消息都多花一次 OCR 时间。
    if not items and cw * ch < 4_000_000:
        collect(crop.resize((cw * 2, ch * 2)), scale=2.0, min_conf=0.48)

    # QQ 的历史读取优先走 UIA（含 lottie 表情）；这里只做极少见的 OCR 兜底。
    # 不再保留其他平台的色块补全/选中行反色逻辑。

    items.sort(key=lambda d: float(d["y"]))

    merged: list[dict[str, str]] = []
    last_y = -999.0
    for it in items:
        # 用气泡左边缘判断，而不是中心点：左侧长消息的中心也可能越过中线，
        # 以前会把自己的消息和对方的长消息混在一起。
        left, right = float(it["left"]), float(it["right"])
        if left < 0.18:
            role = "them"
        elif right > 0.75 and left > 0.25:
            role = "me"
        elif left > 0.38:
            role = "me"
        else:
            role = "them"
        text = str(it["text"])
        if merged and merged[-1]["role"] == role and float(it["y"]) - last_y < 9:
            merged[-1]["text"] += " " + text
        else:
            merged.append({"role": role, "text": text})
        last_y = float(it["y"])

    return merged[-limit:] if limit > 0 else []


def _role_is_self(self_depth: int, other_depth: int, content_rect, pane_rect) -> bool | None:
    """由「最浅一层自我/对方类名」决定归属；类名缺失时靠贴边方向兜底。

    引用/回复卡片会把被引用一方的类名嵌在气泡内部，任意深度命中会误判，
    所以只比最浅深度。返回 None 表示两种信号都没有。
    """
    if self_depth < other_depth:
        return True
    if other_depth < self_depth:
        return False
    if content_rect is not None and pane_rect is not None:
        # 自己的气泡贴右、对方贴左；比贴边距离比比较中线稳（长消息会越中线）。
        return (pane_rect.right - content_rect.right) < (content_rect.left - pane_rect.left)
    return None


def _uia_history(hwnd: int, limit: int = 8) -> list[dict[str, str]]:
    """用 Windows 无障碍树直接读 QQ 消息，符号（？、…、表情字符）也能读到。

    OCR 对单个标点、纯符号消息经常整块漏掉；这里直接拿控件文本。
    谁发的看消息容器的类名（message-container--self / --other），比看坐标稳。
    """
    try:
        import uiautomation as auto
    except Exception as exc:
        log.debug("uiautomation 不可用：%s", exc)
        return []
    try:
        with auto.UIAutomationInitializerInThread():
            auto.SetGlobalSearchTimeout(1.5)
            win = auto.ControlFromHandle(hwnd)
            if not win:
                return []
            pane = None
            for attempt in range(2):
                try:
                    pane = win.Control(searchDepth=18, Name="消息列表", ControlType=auto.ControlType.PaneControl)
                except Exception:
                    pane = None
                if pane:
                    break
                # 切换会话后 QQ 偶尔有一瞬间重绘，消息列表控件还找不到；
                # 稍等再找一次，比直接掉到 OCR 稳。
                time.sleep(0.25)
            if not pane:
                log.debug("UIA 没找到消息列表")
                return []

            rows: list = []

            def _find_rows(ctrl, depth: int = 0) -> None:
                if depth > 5:
                    return
                try:
                    children = ctrl.GetChildren()
                except Exception:
                    return
                for c in children:
                    try:
                        if "ml-item" in (c.ClassName or ""):
                            rows.append(c)
                        else:
                            _find_rows(c, depth + 1)
                    except Exception:
                        continue

            _find_rows(pane)
            if not rows:
                log.debug("UIA 消息列表里没有消息行")
                return []

            def _row_info(row, pane_rect) -> tuple[bool, bool, bool, bool, list[str], object | None, str]:
                is_self = False
                is_system = False
                has_image = False
                has_voice = False
                texts: list[str] = []
                content_rect = None
                media_class = ""
                # 角色取「最浅一层」的自我/对方类名：引用/回复卡片会把被引用
                # 一方的 container--self/--others 嵌在气泡内部，若任意深度命中
                # 就会把对方引用我们的消息误判成我们自己发的。
                self_depth = 99
                other_depth = 99

                def _walk(ctrl, depth: int = 0) -> None:
                    nonlocal is_self, is_system, has_image, has_voice, content_rect, media_class
                    nonlocal self_depth, other_depth
                    if depth > 6:
                        return
                    try:
                        children = ctrl.GetChildren()
                    except Exception:
                        return
                    for c in children:
                        try:
                            cls = c.ClassName or ""
                            if "--self" in cls or "--align-right" in cls:
                                self_depth = min(self_depth, depth)
                            if "--others" in cls or "--other" in cls or "--align-left" in cls:
                                other_depth = min(other_depth, depth)
                            if "gray-tip" in cls or "system-message" in cls:
                                # 「你撤回了一条消息」这类灰色提示不是聊天内容。
                                is_system = True
                            if "ptt-message" in cls or "ptt-element" in cls:
                                # 语音气泡本身没有可读的 TextControl，靠 ptt 类名判断。
                                has_voice = True
                            if "message-content__wrapper" in cls or "msg-content-container" in cls:
                                content_rect = c.BoundingRectangle
                            if "mix-message__container--pic" in cls:
                                media_class = "pic"
                            elif "mix-message__container--file" in cls:
                                media_class = "file"
                            elif "mix-message__container--video" in cls:
                                media_class = "video"
                            elif "lottie-face" in cls or cls.strip() == "lottie":
                                # QQ 的商城表情（新版）是 GroupControl.lottie，
                                # 不是 ImageControl；以前完全读不到，导致纯表情被当成空消息。
                                media_class = "sticker"
                            if c.ControlTypeName == "ImageControl":
                                has_image = True
                            if c.ControlTypeName == "TextControl":
                                t = (c.Name or "").strip()
                                if t:
                                    texts.append(t)
                            _walk(c, depth + 1)
                        except Exception:
                            continue

                _walk(row)
                decided = _role_is_self(self_depth, other_depth, content_rect, pane_rect)
                is_self = bool(decided) if decided is not None else False
                return is_self, is_system, has_image, has_voice, texts, content_rect, media_class

            out: list[dict[str, str]] = []
            pane_rect = pane.BoundingRectangle
            for row in rows[-max(limit * 3, 12):]:
                is_self, is_system, has_image, has_voice, texts, content_rect, media_class = _row_info(row, pane_rect)
                if is_system:
                    continue
                pieces = []
                for t in texts:
                    # 跨天分隔条可能和语音转写被同一行读到，先剥掉时间前缀。
                    t = _MONTHDAY_DATETIME_RE.sub(" ", t).strip()
                    if not t:
                        continue
                    if TIME_RE.match(t) or _DATE_RE.match(t):
                        continue
                    if any(k in t for k in _HISTORY_JUNK):
                        continue
                    pieces.append(t)
                # 引用/回复卡片有时会把“对方”“你”单独暴露成 TextControl；
                # 同一行还有图片时，这两个词不是消息内容，别混进上下文。
                if (has_image or media_class) and pieces:
                    pieces = [t for t in pieces if t.strip() not in ("对方", "你", "我")]
                is_voice = has_voice or any(
                    VOICE_MARK_RE.search(t) or _is_voice_hint_text(t)
                    or VOICE_DURATION_STRICT_RE.match(t.strip())
                    for t in texts
                )
                if is_voice:
                    # QQ 语音行本身没有文字；如果已经转写，UIA 会在同一行
                    # 给出转写文本，优先保留它，否则至少记录 [语音]。
                    transcript = " ".join(
                        p for p in pieces
                        if p.strip() not in ("[语音]", "语音", "语音消息")
                        and not is_voice_text(p)
                        and not _looks_like_voice_waveform(p)
                    ).strip()
                    text = transcript or "[语音]"
                elif pieces:
                    text = " ".join(pieces).strip()
                    if _IMAGE_NAME_RE.search(text):
                        text = "[图片]"
                    elif _FILE_NAME_RE.search(re.sub(r"[>›]+$", "", text)):
                        text = "[文件]"
                elif has_image or media_class:
                    if media_class == "file":
                        text = "[文件]"
                    elif media_class == "video":
                        text = "[视频]"
                    elif media_class == "sticker":
                        text = "[表情包]"
                    else:
                        # 以前所有图片都标 [图片]，AI 分不清对方发表情还是发照片。
                        # 用小方块当表情包、大图/横图当图片，避免 AI 分不清照片和表情。
                        rect = content_rect
                        if rect is not None:
                            bw = int(max(0, getattr(rect, "right", 0) - getattr(rect, "left", 0)))
                            bh = int(max(0, getattr(rect, "bottom", 0) - getattr(rect, "top", 0)))
                            text = _media_label(bw, bh) if bw and bh else "[图片]"
                        else:
                            text = "[图片]"
                else:
                    continue
                if not text:
                    continue
                out.append({"role": "me" if is_self else "them", "text": text})
            return out[-limit:] if limit > 0 else []
    except Exception as exc:
        log.debug("UIA 读消息失败：%s", exc)
        return []


def uia_chat_title(hwnd: int) -> str:
    return _uia_call(_uia_chat_title_impl, hwnd, timeout=4.0, default="")


def _uia_chat_title_impl(hwnd: int) -> str:
    """从 QQ 聊天头部的无障碍树读当前会话名，OCR 失败时兜底。"""
    try:
        import uiautomation as auto
    except Exception:
        return ""
    try:
        with auto.UIAutomationInitializerInThread():
            auto.SetGlobalSearchTimeout(1.2)
            win = auto.ControlFromHandle(hwnd)
            if not win:
                return ""
            aio = _uia_find(win, ClassName="aio")
            header = _uia_find_desc(aio, class_contains="chat-header") if aio else None
            if not header:
                return ""
            texts: list[str] = []

            def _walk(ctrl, depth: int = 0) -> None:
                if depth > 4:
                    return
                try:
                    children = ctrl.GetChildren()
                except Exception:
                    return
                for c in children:
                    try:
                        cls = c.ClassName or ""
                        if "chat-header__contact-name" in cls and (c.Name or "").strip():
                            texts.append((c.Name or "").strip())
                        elif c.ControlTypeName == "TextControl":
                            value = (c.Name or "").strip()
                            if (value and len(value) <= 60 and value != "QQ"
                                    and not TIME_RE.match(value)
                                    and not _DATE_RE.match(value)
                                    and not any(k in value for k in _HISTORY_JUNK)):
                                texts.append(value)
                        _walk(c, depth + 1)
                    except Exception:
                        continue

            _walk(header)
            unique = list(dict.fromkeys(texts))
            return " ".join(unique)[:80]
    except Exception as exc:
        log.debug("UIA 读取聊天标题失败：%s", exc)
        return ""


def read_history(hwnd: int, limit: int = 8) -> list[dict[str, str]]:
    """兼容入口：读取 QQ 聊天记录。"""
    return get_recognizer().read_history(hwnd, limit)


def read_latest_media_text(hwnd: int) -> str:
    """只读聊天区底部左侧的最新一条，尽量拿到带字表情包上的字。

    纯图片没有字就返回空；不回退去读上一条普通消息，避免把旧话当成表情含义。
    """
    try:
        img, _ = capture_window(hwnd)
    except Exception:
        return ""
    w, h = img.size
    layout = detect_window_layout(hwnd, img)
    if layout:
        box = layout.chat_box
    else:
        box = get_profile().chat_box_static(w, h)
    crop = img.crop(box)
    cw, ch = crop.size
    # 最新消息在底部；只看左半边（对方气泡）的最后一段，避免把上一条旧话当表情含义。
    sub = crop.crop((0, int(ch * 0.60), int(cw * 0.62), ch))
    items: list[tuple[float, str]] = []
    for b, raw, conf in ocr(sub):
        text = (raw or "").strip()
        if not text or text in MEDIA_TEXTS:
            continue
        if conf < 0.60:
            continue
        if TIME_RE.match(text) or _DATE_RE.match(text) or _PURE_NUM_RE.match(text):
            continue
        if _FILE_STATUS_RE.match(text):
            continue
        if _IMAGE_NAME_RE.search(text) or _FILE_NAME_RE.search(re.sub(r"[>›]+$", "", text)):
            continue
        if _FILE_ID_RE.match(text):
            continue
        if any(k in text for k in _HISTORY_JUNK):
            continue
        ys = [p[1] for p in b]
        xs = [p[0] for p in b]
        if max(xs) - min(xs) < 6 or max(ys) - min(ys) < 6:
            continue
        items.append(((sum(ys) / 4), text))
    if not items:
        return ""
    items.sort(key=lambda it: it[0])
    # 取最靠下的一段，合并同一行被拆开的字
    last_y, last_text = items[-1]
    same = [t for y, t in items if abs(y - last_y) < 10]
    text = " ".join(same).strip()
    return text[:24] if len(text) >= 1 else ""


def _group_ocr_rows(items, gap: float = 9.0) -> list[list[tuple]]:
    """把 OCR 片段按 y 聚成行，返回每行按 x 排序的片段。"""
    rows: list[list[tuple]] = []
    for item in sorted(items, key=lambda it: (sum(p[1] for p in it[0]) / 4)):
        b = item[0]
        y = sum(p[1] for p in b) / 4
        if rows:
            prev_y = sum(sum(p[1] for p in q[0]) / 4 for q in rows[-1]) / len(rows[-1])
            if abs(y - prev_y) <= gap:
                rows[-1].append(item)
                continue
        rows.append([item])
    for row in rows:
        row.sort(key=lambda it: min(p[0] for p in it[0]))
    return rows


def _find_latest_voice_point_uia(hwnd: int) -> tuple[int, int] | None:
    """用无障碍树找最近一条对方的语音，并取它的屏幕坐标。

    QQ 的语音气泡没有 TextControl，OCR 也经常读不出波形；但 UIA 会在
    ``ml-item`` 上加 ``ptt-visible``，内部还有 ``ptt-element``。
    以前的实现只看消息列表最后一行，只要后面跟了一条文字回复就会漏掉；
    这里从下往上找最后一条对方语音，自己的语音和已滚出屏幕的旧语音跳过。
    """
    try:
        import uiautomation as auto
    except Exception:
        return None
    try:
        with auto.UIAutomationInitializerInThread():
            auto.SetGlobalSearchTimeout(1.5)
            win = auto.ControlFromHandle(hwnd)
            if not win:
                return None
            pane = None
            for _ in range(2):
                try:
                    pane = win.Control(searchDepth=18, Name="消息列表",
                                       ControlType=auto.ControlType.PaneControl)
                except Exception:
                    pane = None
                if pane:
                    break
                time.sleep(0.2)
            if not pane:
                return None

            rows: list = []

            def _find_rows(ctrl, depth: int = 0) -> None:
                if depth > 5:
                    return
                try:
                    children = ctrl.GetChildren()
                except Exception:
                    return
                for c in children:
                    try:
                        if "ml-item" in (c.ClassName or ""):
                            rows.append(c)
                        else:
                            _find_rows(c, depth + 1)
                    except Exception:
                        continue

            _find_rows(pane)
            if not rows:
                return None

            def _inspect(row) -> tuple[bool, bool, object]:
                is_self = False
                has_voice = False
                ptt_rect = None
                row_rect = row.BoundingRectangle
                if "ptt-visible" in (row.ClassName or ""):
                    has_voice = True

                def _walk(ctrl, depth: int = 0) -> None:
                    nonlocal is_self, has_voice, ptt_rect
                    if depth > 7:
                        return
                    try:
                        children = ctrl.GetChildren()
                    except Exception:
                        return
                    for c in children:
                        try:
                            cls = c.ClassName or ""
                            if depth <= 2 and "--self" in cls:
                                is_self = True
                            if "ptt-element" in cls and "bottom" not in cls:
                                has_voice = True
                                r = c.BoundingRectangle
                                if r and r.right > r.left and r.bottom > r.top:
                                    ptt_rect = r
                            elif "ptt-message" in cls:
                                has_voice = True
                            _walk(c, depth + 1)
                        except Exception:
                            continue

                _walk(row)
                return is_self, has_voice, (ptt_rect or row_rect)

            left, top, right, bottom = window_rect(hwnd)
            for row in reversed(rows):
                is_self, has_voice, rect = _inspect(row)
                if not has_voice or is_self or rect is None:
                    continue
                # 被滚出聊天区的旧控件会有负坐标，不能点。
                if rect.bottom < top + 90 or rect.top > bottom - 70:
                    continue
                return (int((rect.left + rect.right) / 2),
                        int((rect.top + rect.bottom) / 2))
            return None
    except Exception as exc:
        log.debug("UIA 定位语音气泡失败：%s", exc)
        return None


def _latest_uia_message(hwnd: int) -> tuple[str, str]:
    return _uia_call(_latest_uia_message_impl, hwnd, timeout=4.0, default=("", ""))


def _latest_uia_message_impl(hwnd: int) -> tuple[str, str]:
    """读取 UIA 消息树最后一条的归属和文本；用于列表预览为空/媒体消息。"""
    try:
        import uiautomation as auto
    except Exception:
        return "", ""
    try:
        with auto.UIAutomationInitializerInThread():
            auto.SetGlobalSearchTimeout(1.2)
            win = auto.ControlFromHandle(hwnd)
            if not win:
                return "", ""
            pane = None
            for _ in range(2):
                try:
                    pane = win.Control(searchDepth=18, Name="消息列表",
                                       ControlType=auto.ControlType.PaneControl)
                except Exception:
                    pane = None
                if pane:
                    break
                time.sleep(0.2)
            if not pane:
                return "", ""
            rows: list = []

            def _find_rows(ctrl, depth: int = 0) -> None:
                if depth > 5:
                    return
                try:
                    children = ctrl.GetChildren()
                except Exception:
                    return
                for c in children:
                    try:
                        if "ml-item" in (c.ClassName or ""):
                            rows.append(c)
                        else:
                            _find_rows(c, depth + 1)
                    except Exception:
                        continue

            _find_rows(pane)
            if not rows:
                return "", ""
            last = rows[-1]
            self_depth = 99
            other_depth = 99
            has_image = False
            has_voice = False
            texts: list[str] = []

            def _walk(ctrl, depth: int = 0) -> None:
                nonlocal self_depth, other_depth, has_image, has_voice
                if depth > 6:
                    return
                try:
                    children = ctrl.GetChildren()
                except Exception:
                    return
                for c in children:
                    try:
                        cls = c.ClassName or ""
                        # 取最浅一层：引用卡片内嵌的被引用方类名不算本条归属。
                        if "--self" in cls or "--align-right" in cls:
                            self_depth = min(self_depth, depth)
                        if "--others" in cls or "--other" in cls or "--align-left" in cls:
                            other_depth = min(other_depth, depth)
                        if "ptt-message" in cls or "ptt-element" in cls:
                            has_voice = True
                        if c.ControlTypeName == "ImageControl":
                            has_image = True
                        if c.ControlTypeName == "TextControl":
                            value = (c.Name or "").strip()
                            if (value and not TIME_RE.match(value)
                                    and not _DATE_RE.match(value)
                                    and not any(k in value for k in _HISTORY_JUNK)):
                                texts.append(value)
                        _walk(c, depth + 1)
                    except Exception:
                        continue

            _walk(last)
            text = " ".join(texts).strip()
            if _IMAGE_NAME_RE.search(text):
                text = "[图片]"
            decided = _role_is_self(self_depth, other_depth, None, None)
            if decided is True:
                return "me", text
            if decided is not False:
                return "", ""
            if not text:
                text = "[语音]" if has_voice else ("[图片]" if has_image else "")
            return "them", text
    except Exception:
        return "", ""


def find_latest_voice_point(hwnd: int) -> tuple[int, int] | None:
    """在聊天区找最靠下的语音气泡（左侧对方），返回窗口绝对坐标。

    只扫聊天区底部一条带并放大 2 倍：QQ 最新的白色语音波形在原始分辨率
    下经常整条漏 OCR，但放大后「9"」能稳定读出来；也避免把很旧的语音
    当成最新消息去右键。
    """
    # UIA 能直接拿到 ptt-element 的真实矩形，比 OCR 找“3″/转文字”更稳；
    # OCR 只在 UIA 不可用时兜底（例如某些 QQ 版本不暴露消息列表）。
    uia_point = _find_latest_voice_point_uia(hwnd)
    if uia_point:
        return uia_point
    try:
        img, rect = capture_window(hwnd)
    except Exception:
        return None
    w, h = img.size
    left, top, right, bottom = rect
    layout = detect_window_layout(hwnd, img)
    if layout:
        x0, y0, x1, y1 = layout.chat_box
    else:
        x0, y0, x1, y1 = get_profile().chat_box_static(w, h)
    cw, ch = max(1, x1 - x0), max(1, y1 - y0)
    # 只看聊天区底部一条带（约 260~360px）；最新的语音一定在这段里。
    # 带子不能太高：整带宽 2000+px，OCR 会为了缩到模型尺寸把白色波形
    # 压没，320px 左右再放大 2 倍刚好能稳定读出「9"」。
    band_h = min(ch, max(260, min(360, int(h * 0.22))))
    band_top = max(0, ch - band_h)
    crop = img.crop((x0, y0 + band_top, x1, y1))
    scale = 2.0
    big = crop.resize((max(1, int(crop.width * scale)),
                       max(1, int(crop.height * scale))))
    items = []
    for b, raw, conf in ocr(big):
        text = (raw or "").strip()
        if not text or conf < 0.35:
            continue
        if TIME_RE.match(text) or _DATE_RE.match(text):
            continue
        xs = [p[0] / scale for p in b]
        ys = [p[1] / scale for p in b]
        if max(xs) - min(xs) < 4 or max(ys) - min(ys) < 4:
            continue
        items.append(([(p[0] / scale, p[1] / scale) for p in b], text, conf))
    best = None
    best_button = None
    for row in _group_ocr_rows(items, gap=16):
        row_text = " ".join(x[1] for x in row).strip()
        if not row_text:
            continue
        # 有些版本语音波形 OCR 不出来，但气泡右侧会显示「转文字」；
        # 用按钮左边的空白处当气泡中心兜底。
        if "转文字" in row_text:
            part = next((x for x in row if "转文字" in x[1]), None)
            if part is not None:
                xs = [p[0] for p in part[0]]
                ys = [p[1] for p in part[0]]
                x = min(xs) - 55
                ymid = sum(ys) / len(ys)
                if x < cw * 0.62:
                    y_abs = band_top + ymid
                    if best_button is None or y_abs > best_button[0]:
                        best_button = (y_abs, (int(left + x0 + x),
                                               int(top + y0 + y_abs)))
        is_voice = (bool(VOICE_MARK_RE.search(row_text))
                    or _is_voice_hint_text(row_text)
                    or bool(VOICE_DURATION_STRICT_RE.match(row_text))
                    or _looks_like_voice_waveform(row_text))
        if not is_voice:
            continue
        # 语音行可能被 OCR 拆成「波形 4"」和「转文字」两截，必须右键波形本身；
        # 点到右侧的「转文字」按钮会打开别的东西。
        anchor = next((x for x in row if _looks_like_voice_waveform(x[1])
                       or VOICE_DURATION_STRICT_RE.match(x[1].strip())), None)
        if anchor is None:
            anchor = row[0]
        xs = [p[0] for p in anchor[0]]
        ys = [p[1] for p in anchor[0]]
        xmin, xmax = min(xs), max(xs)
        ymid = sum(ys) / len(ys)
        # 只看聊天区左半边，避免点到自己发的语音/右侧内容
        if xmin > cw * 0.62:
            continue
        y_abs = band_top + ymid
        if best is None or y_abs > best[0]:
            best = (y_abs, (int(left + x0 + (xmin + xmax) / 2),
                            int(top + y0 + y_abs)))
    if best:
        return best[1]
    if best_button:
        return best_button[1]
    # 没读到可识别的语音时长就不要乱点，避免右键到普通聊天内容。
    log.info("聊天区没有找到可识别的语音气泡")
    return None


def _uia_voice_transcript(hwnd: int,
                          point: tuple[int, int] | None = None) -> str:
    """读 QQ 语音气泡下已经转写出来的整段文字。

    右键转文字后，QQ 会把转写放进 ptt-element__bottom-area-text 的 Name，
    多行会合成一整段；比 OCR 逐行拼更完整，也不会把下一句/输入框读进来。
    """
    try:
        import uiautomation as auto
    except Exception:
        return ""
    try:
        with auto.UIAutomationInitializerInThread():
            auto.SetGlobalSearchTimeout(1.2)
            win = auto.ControlFromHandle(hwnd)
            if not win:
                return ""
            pane = win.Control(searchDepth=18, Name="消息列表",
                               ControlType=auto.ControlType.PaneControl)
            if not pane:
                return ""
            rows: list = []

            def _find_rows(ctrl, depth: int = 0) -> None:
                if depth > 5:
                    return
                try:
                    children = ctrl.GetChildren()
                except Exception:
                    return
                for c in children:
                    try:
                        if "ml-item" in (c.ClassName or ""):
                            rows.append(c)
                        else:
                            _find_rows(c, depth + 1)
                    except Exception:
                        continue

            _find_rows(pane)
            candidates: list[tuple[float, str]] = []
            for row in rows:
                is_self = False
                ptt_center = None
                transcript = ""

                def _walk(ctrl, depth: int = 0, in_bottom: bool = False) -> None:
                    nonlocal is_self, ptt_center, transcript
                    if depth > 7:
                        return
                    try:
                        children = ctrl.GetChildren()
                    except Exception:
                        return
                    for c in children:
                        try:
                            cls = c.ClassName or ""
                            name = (c.Name or "").strip()
                            if depth <= 2 and "--self" in cls:
                                is_self = True
                            if "ptt-element" in cls and "bottom" not in cls:
                                r = c.BoundingRectangle
                                if r and r.right > r.left and r.bottom > r.top:
                                    ptt_center = ((r.left + r.right) / 2,
                                                  (r.top + r.bottom) / 2)
                            child_in_bottom = in_bottom or "ptt-element__bottom-area-text" in cls
                            if child_in_bottom and name and not transcript:
                                transcript = name
                            _walk(c, depth + 1, child_in_bottom)
                        except Exception:
                            continue

                _walk(row)
                if is_self or not transcript:
                    continue
                if point is not None:
                    if ptt_center is None:
                        continue
                    dist = (abs(ptt_center[0] - point[0])
                            + abs(ptt_center[1] - point[1]))
                    # 旧语音的转写不能算到新语音头上；离右键点太远就忽略。
                    if dist > 120:
                        continue
                else:
                    dist = 0.0
                candidates.append((dist, transcript))
            if not candidates:
                return ""
            candidates.sort(key=lambda x: x[0])
            return candidates[0][1][:200]
    except Exception:
        return ""


def read_voice_text(hwnd: int, point: tuple[int, int] | None = None) -> str:
    """右键语音气泡 -> 点「转文字」-> 读取弹出的文字。

    不播放语音、不发送任何东西；失败返回空字符串。
    point 仅供调试时指定坐标，正式流程会自动找最新语音。
    """
    if point is None:
        # 引擎在后台线程里跑时，QQ 可能被切到后台/最小化，UIA 矩形仍可读，
        # 但鼠标坐标会失效；读语音前先恢复并激活窗口，避免“找不到语音”。
        try:
            activate(hwnd)
        except Exception:
            pass
        point = find_latest_voice_point(hwnd)
    if not point:
        log.info("聊天区没有找到可转文字的语音气泡")
        return ""
    existing = _uia_voice_transcript(hwnd, point)
    if existing:
        return existing
    log.info("找到语音气泡，尝试右键转文字：%s", point)
    right_click(*point)
    time.sleep(0.45)
    try:
        menu_img, menu_rect = capture_window(hwnd)
        menu_img.save(BASE_DIR / "logs" / "voice_menu.png")
    except Exception:
        return ""
    # 只对聊天区做菜单 OCR。会话列表里的“黄鹏蔚 16:22”会和
    # 右键菜单的“转文字”落在同一水平行，整窗 OCR 会被并成一条，
    # 结果点到左边的联系人上。裁掉左侧列表再找菜单项；但桌面放大后
    # 聊天区左边界可能只有 380px 左右，不能再按窗口宽度的 30% 裁，
    # 否则谭震这种靠左侧弹出的菜单会被整个裁掉。
    mw, mh = menu_img.size
    layout = detect_window_layout(hwnd, menu_img)
    menu_x0 = max(0, layout.chat_box[0] - 8) if layout else int(mw * 0.30)
    menu_crop = menu_img.crop((menu_x0, 0, mw, mh))
    menu_rows = _group_ocr_rows([
        (b, t, s) for b, t, s in ocr(menu_crop)
        if (t or "").strip() and s >= 0.35
    ], gap=10)
    chosen = None
    menu_best = None
    for row in menu_rows:
        text = "".join(x[1] for x in row).replace(" ", "")
        if any(w in text for w in VOICE_MENU_WORDS):
            # 语音气泡上的时长（如“4”）会和菜单项被 OCR 并成一行；
            # 只取真正包含“转文字”的那个文字块，避免点到气泡或菜单上方。
            part = next((x for x in row
                         if any(w in (x[1] or "") for w in VOICE_MENU_WORDS)), None)
            if part is None:
                continue
            xs = [p[0] for p in part[0]]
            ys = [p[1] for p in part[0]]
            # 气泡时长“4”和菜单项被 OCR 并成一个宽文字块时，中心点会落在
            # 气泡上，菜单不会关闭；这种宽块改点文字块右下角。
            if max(xs) - min(xs) > 130:
                candidate = (int(menu_rect[0] + menu_x0 + max(xs) - 10),
                             int(menu_rect[1] + max(ys) + 10))
            else:
                candidate = (int(menu_rect[0] + menu_x0 + (min(xs) + max(xs)) / 2),
                             int(menu_rect[1] + (min(ys) + max(ys)) / 2))
            # 菜单必须出现在语音气泡附近；而且不能选到另一条语音旁边的
            # inline「转文字」按钮。纵向限制收紧到 110px，横向允许菜单左右展开。
            dx = abs(candidate[0] - point[0])
            dy = abs(candidate[1] - point[1])
            if dx > 360 or dy > 110:
                continue
            dist = dx + dy
            if menu_best is None or dist < menu_best[0]:
                menu_best = (dist, candidate)
    if menu_best:
        chosen = menu_best[1]
    if not chosen:
        # 少数版本把「转文字」放在「语音」二级菜单里，先悬停再读一次。
        parent = None
        for row in menu_rows:
            text = "".join(x[1] for x in row).replace(" ", "")
            if text in ("语音", "语音消息", "语音."):
                xs = [p[0] for x in row for p in x[0]]
                ys = [p[1] for x in row for p in x[0]]
                parent = (int(menu_rect[0] + menu_x0 + (min(xs) + max(xs)) / 2),
                          int(menu_rect[1] + (min(ys) + max(ys)) / 2))
                break
        if parent:
            user32.SetCursorPos(*parent)
            time.sleep(0.45)
            try:
                sub_img, sub_rect = capture_window(hwnd)
                sw, sh = sub_img.size
                sub_x0 = menu_x0
                for b, t, sc in ocr(sub_img.crop((sub_x0, 0, sw, sh))):
                    if sc >= 0.35 and any(w in (t or "") for w in VOICE_MENU_WORDS):
                        xs = [p[0] for p in b]
                        ys = [p[1] for p in b]
                        chosen = (int(sub_rect[0] + sub_x0 + (min(xs) + max(xs)) / 2),
                                  int(sub_rect[1] + (min(ys) + max(ys)) / 2))
                        break
            except Exception:
                pass
    if not chosen:
        log.info("右键菜单里没识别到「转文字」选项")
        key_combo(0x1B)  # Esc 收起菜单
        return ""
    click(*chosen)
    # 转写气泡会展开/重排，UIA 通常比截图 OCR 更早拿到整段文字。
    for _ in range(7):
        time.sleep(0.5)
        uia_text = _uia_voice_transcript(hwnd, point)
        if uia_text:
            log.info("语音转文字结果：%s", uia_text[:80])
            return uia_text
    # 点击可能没命中，菜单还开着；先收起，避免把“收藏/多选/引用”当成转写。
    key_combo(0x1B)
    time.sleep(0.3)
    time.sleep(0.4)
    try:
        img, rect = capture_window(hwnd)
    except Exception:
        return ""
    (BASE_DIR / "logs").mkdir(exist_ok=True)
    img.save(BASE_DIR / "logs" / "voice_transcript.png")
    w, h = img.size
    layout = detect_window_layout(hwnd, img)
    if layout:
        chat_box = layout.chat_box
    else:
        chat_box = get_profile().chat_box_static(w, h)
    local_point_y = point[1] - rect[1]
    local_point_x = point[0] - rect[0]
    # 转写文字紧贴在语音气泡下方，最多展开一百多像素；不能一路扫到
    # 聊天区底部，否则会把下面自己刚发的回复当成语音内容。
    region_top = max(0, local_point_y - 40)
    chat_bottom = chat_box[3]
    region_bottom = min(chat_bottom, local_point_y + 170)
    picked: list[tuple[float, str]] = []
    for b, raw, conf in ocr(img):
        text = (raw or "").strip()
        if not text or conf < 0.40:
            continue
        if any(w in text for w in VOICE_MENU_WORDS) or text.strip() in VOICE_MENU_NOISE:
            continue
        # 语音气泡自身的波形/时长（如「lllulll9"」）不是转写文字。
        if (VOICE_MARK_RE.search(text) or VOICE_DURATION_STRICT_RE.match(text)
                or _looks_like_voice_waveform(text)):
            continue
        if TIME_RE.match(text) or _DATE_RE.match(text) or _DATETIME_RE.match(text) or _PURE_NUM_RE.match(text):
            continue
        if _FILE_STATUS_RE.match(text) or _FILE_ID_RE.match(text):
            continue
        if any(k in text for k in _HISTORY_JUNK):
            continue
        ys = [p[1] for p in b]
        xs = [p[0] for p in b]
        ymid = sum(ys) / 4
        xmin = min(xs)
        xmax = max(xs)
        if ymid < region_top or ymid > region_bottom:
            continue
        if xmin < chat_box[0] or xmax > chat_box[2]:
            continue
        # 只读语音气泡左侧这一列；右侧自己的回复再近也不能拿。
        if xmin > local_point_x + 300:
            continue
        picked.append((ymid, text))
    if not picked:
        log.info("转文字后没有读到文字内容")
        return ""
    # 转写文字紧贴在语音气泡下方；取气泡下面的第一行，避免把输入框提示也读进来。
    # 如果只读到气泡上方的时间分隔线/旧消息，说明转写还没展开，不能拿旧文字冒充。
    picked.sort(key=lambda x: x[0])
    below = [y for y, _ in picked if y > local_point_y + 6]
    if not below:
        log.info("转文字后只读到气泡上方的旧文字，按未识别处理")
        return ""
    base_y = below[0]
    text = " ".join(t for y, t in picked if abs(y - base_y) < 16)
    text = re.sub(r"^(语音转文字|转文字|文字)[：: ]*", "", text).strip()
    if len(text) < 1:
        return ""
    log.info("语音转文字结果：%s", text[:80])
    return text[:200]


# --------------------------------------------------------------------------- #
# QQ 识别器
# --------------------------------------------------------------------------- #
def _uia_session_item(item) -> tuple[str, str, str, str]:
    """读单个 recent-contact-item：备注名 / 时间 / 预览 / 未读数。

    QQ 把会话列表完整暴露在无障碍树里：item__info 下第一个 TextControl 是
    精确备注名，secondary-info 是时间，summary-main 是精确预览（含群发言前缀
    与「[动画表情]」）。比 OCR 裁图准得多，且最小化时也能读。
    """
    import uiautomation as auto
    name = clock = preview = unread = ""

    def walk(ctrl, depth: int, role: str) -> None:
        nonlocal name, clock, preview, unread
        cls = ctrl.ClassName or ""
        if "secondary-info" in cls:
            role = "clock"
        elif "summary-main" in cls:
            role = "preview"
        elif "item__info" in cls:
            role = "info"
        try:
            if ctrl.ControlType == auto.ControlType.TextControl:
                txt = (ctrl.Name or "").strip()
                if txt:
                    if role == "clock":
                        clock = clock or txt
                    elif role == "preview":
                        preview = f"{preview} {txt}".strip() if preview else txt
                    elif role == "info" and not name:
                        name = txt
                    elif txt.isdigit() and len(txt) <= 3 and not unread:
                        unread = txt
        except Exception:
            pass
        if depth < 4:
            try:
                children = ctrl.GetChildren()
            except Exception:
                return
            for child in children:
                walk(child, depth + 1, role)

    walk(item, 0, "")
    return name, clock, preview, unread


def _uia_sessions(hwnd: int) -> list[Row]:
    """UIA 读会话列表（谁有新消息/名字/预览）。失败或列表虚拟化空时返回 []。"""
    try:
        import uiautomation as auto
    except Exception:
        return []
    try:
        with auto.UIAutomationInitializerInThread():
            auto.SetGlobalSearchTimeout(1.5)
            win = auto.ControlFromHandle(hwnd)
            if not win:
                return []
            list_pane = _uia_find(win, Name="会话列表",
                                  ControlType=auto.ControlType.PaneControl)
            if not list_pane:
                return []
            rows: list[Row] = []
            for item in list_pane.GetChildren():
                if "recent-contact-item" not in (item.ClassName or ""):
                    continue
                name, clock, preview, unread = _uia_session_item(item)
                if not name:
                    # 列表虚拟化：滚出可见区的项没有子节点，跳过。
                    continue
                rect = _uia_control_rect(item)
                digest = hashlib.md5(
                    f"{preview}\x1f{clock}\x1f{unread}".encode("utf-8")).hexdigest()[:10]
                rows.append(Row(name=name, preview=preview, clock=clock,
                                y=int(rect[1]) if rect else 0,
                                x=int(rect[0]) if rect else 0,
                                fingerprint=digest))
            rows.sort(key=lambda r: r.y)
            return rows
    except Exception:
        return []


class ScreenRecognizer:
    """识别器共同接口；QQ 用 UIA，失败时回退 OCR。"""

    def __init__(self, profile: QQProfile) -> None:
        self.profile = profile

    def chat_box_ratio(self, img) -> tuple[float, float, float, float]:
        return chat_box_ratio(img, hwnd=None)

    def parse_rows(self, img) -> list[Row]:
        return _parse_rows_common(img)

    def read_sessions(self, hwnd: int, img=None, list_box=None) -> tuple[list[Row], str]:
        """读会话列表，返回 (rows, 来源)。基类只有 OCR 一条路。"""
        if img is not None and list_box:
            try:
                return _parse_rows_common(img.crop(list_box)), "ocr"
            except Exception:
                return [], ""
        return [], ""

    def read_history(self, hwnd: int, limit: int = 8) -> list[dict[str, str]]:
        for i in range(3):
            try:
                got = _read_history_once(hwnd, limit, self)
            except Exception as exc:
                log.warning("%s 读上下文失败：%s", self.profile.label, exc)
                got = []
            if got:
                return got
            if i < 2:
                time.sleep(0.5)
        return []

    def read_latest_media_text(self, hwnd: int) -> str:
        return read_latest_media_text(hwnd)

    def read_voice_text(self, hwnd: int, point: tuple[int, int] | None = None) -> str:
        return read_voice_text(hwnd, point)


class QQRecognizer(ScreenRecognizer):
    """QQ：优先读 Windows 无障碍树，读不到再走 OCR。"""

    def read_sessions(self, hwnd: int, img=None, list_box=None) -> tuple[list[Row], str]:
        # QQ 渲染忙时 COM 调用会阻塞几十秒：限定 6 秒拿不到就走 OCR，
        # 保证扫描循环不被一次卡死的无障碍读取拖住（实时盯着新消息）。
        uia = _uia_call(_uia_sessions, hwnd, timeout=6.0, default=[])
        if uia:
            return uia, "uia"
        return super().read_sessions(hwnd, img, list_box)

    def read_history(self, hwnd: int, limit: int = 8) -> list[dict[str, str]]:
        if self.profile.use_uia_history:
            got = _uia_call(_uia_history, hwnd, limit, timeout=6.0, default=[])
            if not got:
                # 刚切会话时无障碍树偶尔短暂空，隔一拍再试一次再回退 OCR。
                time.sleep(0.25)
                got = _uia_call(_uia_history, hwnd, limit, timeout=6.0, default=[])
            elif len(got) < min(limit, 6):
                # 切换会话后 UIA 偶尔只返回前几条/后几条，等一拍补齐；
                # 宁可多花 0.2 秒，也不要拿半截上下文去判断有没有新消息。
                time.sleep(0.2)
                more = _uia_call(_uia_history, hwnd, limit, timeout=6.0, default=[])
                if len(more) > len(got):
                    got = more
            if got:
                log.debug("QQ UIA 读到 %d 条消息", len(got))
                return got
        return super().read_history(hwnd, limit)
_QQ_RECOGNIZER = QQRecognizer(QQ_PROFILE)


def get_recognizer() -> ScreenRecognizer:
    return _QQ_RECOGNIZER



