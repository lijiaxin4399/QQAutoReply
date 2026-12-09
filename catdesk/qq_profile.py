"""QQ 窗口的布局与识别参数。

程序只维护 QQ 一条链路；这里不再保留多平台配置和分支。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class QQProfile:
    label: str
    window_title: str
    window_classes: tuple[str, ...]

    # 联系人列表 / 聊天区分界
    split_default: float
    split_scan_lo: float
    split_scan_hi: float
    split_min_fraction: float

    # 联系人列表区域
    list_left: float
    list_top: float
    list_bottom: float

    # 聊天标题区域
    title_left_pad: float
    title_right_fixed: float | None
    title_right_pad: float
    title_right_max: float
    title_top: float
    title_bottom: float

    # 聊天内容区域
    chat_top: float
    chat_bottom: float
    chat_left_min: float
    chat_left_pad: float
    chat_right: float
    chat_left_static: float

    # 历史读取默认走 UIA
    use_uia_history: bool = True

    def list_box(self, w: int, h: int, split: float) -> tuple[int, int, int, int]:
        return (int(w * self.list_left), int(h * self.list_top),
                int(w * split), int(h * self.list_bottom))

    def title_box(self, w: int, h: int, split: float) -> tuple[int, int, int, int]:
        right = self.title_right_fixed
        if right is None:
            right = min(self.title_right_max, split + self.title_right_pad)
        return (int(w * (split + self.title_left_pad)), int(h * self.title_top),
                int(w * right), int(h * self.title_bottom))

    def chat_box(self, w: int, h: int, split: float) -> tuple[int, int, int, int]:
        return (int(w * max(self.chat_left_min, split + self.chat_left_pad)),
                int(h * self.chat_top), int(w * self.chat_right), int(h * self.chat_bottom))

    def chat_box_static(self, w: int, h: int) -> tuple[int, int, int, int]:
        return (int(w * self.chat_left_static), int(h * self.chat_top),
                int(w * self.chat_right), int(h * self.chat_bottom))


QQ_PROFILE = QQProfile(
    label="QQ",
    window_title="QQ",
    window_classes=("TXGuiFoundation", "Chrome_WidgetWin"),
    split_default=0.38,
    split_scan_lo=0.27,
    split_scan_hi=0.46,
    split_min_fraction=0.50,
    list_left=0.03,
    list_top=0.13,
    list_bottom=0.93,
    title_left_pad=0.005,
    title_right_fixed=None,
    title_right_pad=0.37,
    title_right_max=0.95,
    title_top=0.09,
    title_bottom=0.15,
    chat_top=0.155,
    chat_bottom=0.675,
    chat_left_min=0.18,
    chat_left_pad=0.002,
    chat_right=0.985,
    chat_left_static=0.355,
    use_uia_history=True,
)


def get_profile() -> QQProfile:
    return QQ_PROFILE
