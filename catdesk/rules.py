"""回复规则：关键词 / 完全相等 / 前缀 / 正则 / 全命中，命中优先于 AI。

规则是纯本地文本，不依赖模型。界面保存前会调用 validate_rules，
非法正则或空关键词会直接报错，不会把坏规则写进配置。
"""
from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

MATCH_TYPES = {"keyword": "包含", "exact": "完全相等", "prefix": "开头", "regex": "正则", "always": "全命中"}
SCOPES = {"both": "私聊+群", "private": "仅私聊", "group": "仅群聊"}
PLACEHOLDER_RE = re.compile(r"\{(nick|msg|time|group|qq)\}")


@dataclass
class Rule:
    name: str
    scope: str
    replies: list[str]
    at_sender: bool
    matcher: Callable[[str], bool]
    match: str = "keyword"
    patterns: list[str] | None = None
    case_sensitive: bool = False

    def applies_to(self, scope: str) -> bool:
        return self.scope == "both" or self.scope == scope


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value]


def build_matcher(spec: dict[str, Any]) -> Callable[[str], bool]:
    match = str(spec.get("match") or "keyword").strip().lower()
    if match not in MATCH_TYPES:
        raise ValueError(f"不支持的匹配方式：{match}")
    patterns = _as_list(spec.get("patterns") or spec.get("pattern"))
    if match != "always":
        patterns = [p for p in patterns if p.strip()]
        if not patterns:
            raise ValueError(f"规则「{spec.get('name') or '?'}」还没有写关键词")
    case_sensitive = bool(spec.get("case_sensitive", False))
    if case_sensitive:
        norm = lambda s: s  # noqa: E731
    else:
        norm = lambda s: s.lower()  # noqa: E731

    if match == "keyword":
        lowered = [p.lower() if not case_sensitive else p for p in patterns]
        return lambda text: any(p in norm(text) for p in lowered)
    if match == "exact":
        exact = {p.strip() if case_sensitive else p.strip().lower() for p in patterns}
        return lambda text: (text if case_sensitive else text.lower()).strip() in exact
    if match == "prefix":
        return lambda text: any(norm(text).strip().startswith(p if case_sensitive else p.lower())
                                for p in patterns)
    if match == "regex":
        flags = 0 if case_sensitive else re.IGNORECASE
        compiled = []
        for p in patterns:
            try:
                compiled.append(re.compile(p, flags))
            except re.error as exc:
                raise ValueError(f"规则「{spec.get('name') or '?'}」正则写错了：{p} -> {exc}") from exc
        return lambda text: any(c.search(text) for c in compiled)
    return lambda text: True


def normalize_rule(spec: dict[str, Any], index: int = 1) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise ValueError(f"第 {index} 条规则格式不对")
    name = str(spec.get("name") or f"规则 {index}").strip()[:60] or f"规则 {index}"
    match = str(spec.get("match") or "keyword").strip().lower()
    if match not in MATCH_TYPES:
        raise ValueError(f"规则「{name}」的匹配方式不支持")
    scope = str(spec.get("scope") or "both").strip().lower()
    if scope not in SCOPES:
        raise ValueError(f"规则「{name}」的适用范围不对")
    patterns = [str(p).strip() for p in _as_list(spec.get("patterns") or spec.get("pattern")) if str(p).strip()]
    replies = [str(r).strip() for r in _as_list(spec.get("replies") or spec.get("reply")) if str(r).strip()]
    if match != "always" and not patterns:
        raise ValueError(f"规则「{name}」还没有写关键词")
    if not replies:
        raise ValueError(f"规则「{name}」还没有写回复")
    case_sensitive = bool(spec.get("case_sensitive", False))
    item = {
        "name": name,
        "match": match,
        "patterns": patterns,
        "replies": replies[:8],
        "scope": scope,
        "case_sensitive": case_sensitive,
        "at_sender": bool(spec.get("at_sender", scope in ("group", "both"))),
        "enabled": bool(spec.get("enabled", True)),
    }
    build_matcher(item)
    return item


def validate_rules(raw: list[Any] | None) -> list[dict[str, Any]]:
    return [normalize_rule(item, i) for i, item in enumerate(raw or [], 1)]


class Rules:
    def __init__(self, raw: list[dict[str, Any]] | None = None) -> None:
        # 单条坏规则（例如手改 settings.json 写错正则）只跳过这一条，
        # 不能让整个后端在启动时崩掉。保存接口仍会严格校验并报错。
        self.items: list[dict[str, Any]] = []
        for index, item in enumerate(raw or [], 1):
            try:
                self.items.append(normalize_rule(item, index))
            except ValueError as exc:
                logging.getLogger("catdesk").warning("跳过无效规则 %s：%s", index, exc)
        self._rules: list[Rule] = []
        for item in self.items:
            if not item.get("enabled", True):
                continue
            self._rules.append(Rule(
                name=item["name"],
                scope=item["scope"],
                replies=item["replies"],
                at_sender=item["at_sender"],
                matcher=build_matcher(item),
                match=item["match"],
                patterns=item["patterns"],
                case_sensitive=item["case_sensitive"],
            ))

    def reply_for(self, text: str, scope: str = "private", name: str = "") -> tuple[str, str] | None:
        for rule in self._rules:
            if not rule.applies_to(scope) or not rule.matcher(text):
                continue
            template = random.choice(rule.replies)
            ctx = {"nick": name, "msg": text, "time": time.strftime("%H:%M"), "qq": "", "group": name if scope == "group" else ""}
            reply = PLACEHOLDER_RE.sub(lambda m: str(ctx.get(m.group(1), "")), template).strip()
            if reply:
                return reply, rule.name
        return None
