"""AI 大脑：Ollama / OpenAI 兼容接口，负责回复、起草和联网资料。"""
from __future__ import annotations

import re
import threading
import time
from typing import Any

import requests

from . import vision, web_search


class BrainError(RuntimeError):
    pass


_BAD_PREFIX = re.compile(r"^\s*(?:回复|答复|答|输出|发送|消息)\s*[:：]\s*")
_EXPOSE = re.compile(r"(?:我是|作为)(?:一个)?(?:AI|人工智能|语言模型|机器人|助手|程序)|As an AI", re.I)
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_ACTION_RE = re.compile(r"[（(][^）)]{0,40}[）)]")
_HARD_ABUSE = re.compile(
    r"傻逼|傻B|煞笔|智障|脑残|贱人|婊子|狗东西|杂种|畜生|去死|弄死|杀了你|"
    r"操你|你妈(?:的|死)|闭嘴|滚(?:远点|开|蛋)|抽你|揍你|打你|踢你|掐你|"
    r"笨蛋|蠢货|傻瓜|废物|没脑子|脑子进水",
    re.I,
)
_SEXUAL = re.compile(r"暖床|陪睡|做爱|约炮|开房|裸聊|裸照|色情|发情|交配|床伴", re.I)
_HARD_ABUSE_LOOSE = re.compile(r"去死|弄死|杀了你|操你|你妈(?:的|死)|杂种|畜生", re.I)
_KITTEN_SOUNDS = "喵呜咪嗷呼噜咕嘶噗"
_KITTEN_PUNCT = " \t\r\n~～!！?？.,，。…、·—-－‑–―．｡・"
_KITTEN_RE = re.compile(rf"^[{re.escape(_KITTEN_SOUNDS + _KITTEN_PUNCT)}]+$")


def filter_kitten(text: str, limit: int = 80) -> str:
    allowed = set(_KITTEN_SOUNDS + _KITTEN_PUNCT)
    value = "".join(ch for ch in str(text or "") if ch in allowed)
    value = re.sub(r"[ \t\r\n]+", " ", value).strip().strip(_KITTEN_PUNCT + " ")
    if not value or not any(ch in _KITTEN_SOUNDS for ch in value):
        return ""
    return value[:max(1, limit)]



def _format_history(history: list[dict[str, str]] | None, limit: int = 800) -> str:
    lines: list[str] = []
    for item in (history or [])[-20:]:
        body = str(item.get("text") or "").strip()
        if not body or vision.is_injection(body):
            continue
        who = "我" if item.get("role") == "me" else "对方"
        lines.append(f"{who}：{body}")
    text = "\n".join(lines)
    if len(text) > limit:
        text = text[-limit:]
    return text or "（没有读到更早的记录）"


def _clean_reply(raw: str, limit: int, *, compose: bool = False, abuse_guard: str = "strict") -> str:
    text = str(raw or "").strip()
    if not text:
        raise BrainError("模型返回了空内容")
    # 用十六进制转义写尖括号，避免源码里的标签对被编辑器/清洗流程剥掉。
    text = re.sub(r"(?is)\x3cthink\x3e.*?\x3c/think\x3e", "", text).strip()
    text = re.sub(r"(?is)<｜begin▁of▁thinking｜>.*?<｜end▁of▁thinking｜>", "", text).strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise BrainError("模型返回了空内容")
    text = lines[0]
    text = _BAD_PREFIX.sub("", text).strip()
    text = text.strip("“”\"'`「」『』 ")
    if compose:
        text = _ACTION_RE.sub("", text).strip()
    text = _URL_RE.sub("", text).strip()
    if not text:
        raise BrainError("模型只返回了链接或动作描写")
    if _EXPOSE.search(text):
        raise BrainError("模型暴露了机器人身份")
    abuse = _HARD_ABUSE_LOOSE if abuse_guard == "loose" else _HARD_ABUSE
    if vision.is_unsafe_text(text) or _SEXUAL.search(text) or abuse.search(text):
        raise BrainError("模型回复含不适宜内容")
    if len(text) > limit:
        text = text[: max(1, limit)].rstrip()
    return text


class Brain:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = dict(cfg or {})
        self.last_search: dict[str, Any] = {"used": False}
        self._lock = threading.Lock()
        self._status_cache: tuple[float, dict[str, Any]] | None = None

    # ---------- 状态 ----------
    @property
    def backend(self) -> str:
        return "ollama" if str(self.cfg.get("backend", "ollama")).lower() in ("ollama", "local") else "openai"

    @property
    def model(self) -> str:
        return str(self.cfg.get("model") or "").strip()

    @property
    def label(self) -> str:
        return f"Ollama · {self.model}" if self.backend == "ollama" else f"云端 · {self.model or '未设置'}"

    def _temperature(self) -> float:
        # temperature=0 是合法值（最稳定），不能被 `or 0.9` 吞掉。
        try:
            value = self.cfg.get("temperature", 0.9)
            return 0.9 if value is None else float(value)
        except (TypeError, ValueError):
            return 0.9

    def describe(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "model": self.model,
            "label": self.label,
            "temperature": self._temperature(),
            "max_chars": int(self.cfg.get("max_chars", 140) or 140),
            "web_search": bool((self.cfg.get("web_search") or {}).get("enabled")),
        }

    def status(self, force: bool = False) -> dict[str, Any]:
        now = time.time()
        if not force and self._status_cache and now - self._status_cache[0] < 8:
            return self._status_cache[1]
        result = {"backend": self.backend, "model": self.model, "ready": False, "error": "", "models": []}
        if self.backend == "ollama":
            base = str(self.cfg.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
            if base.endswith("/v1"):
                base = base[:-3].rstrip("/")
            try:
                resp = requests.get(base + "/api/tags", timeout=4)
                resp.raise_for_status()
                raw_models = resp.json().get("models", [])
                model_info: dict[str, dict[str, Any]] = {}
                for item in raw_models if isinstance(raw_models, list) else []:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or "")
                    if not name:
                        continue
                    details = item.get("details") if isinstance(item.get("details"), dict) else {}
                    model_info[name] = {
                        "size": int(item.get("size") or 0),
                        "parameter_size": str(details.get("parameter_size") or ""),
                        "quantization": str(details.get("quantization_level") or ""),
                        "family": str(details.get("family") or ""),
                    }
                models = list(model_info)
                result["models"] = models
                result["model_info"] = model_info
                if self.model in models:
                    result["ready"] = True
                elif ":" not in self.model:
                    result["ready"] = any(m.split(":")[0] == self.model for m in models)
                else:
                    result["ready"] = False
                if not result["ready"] and models:
                    result["error"] = f"模型列表里没有 {self.model}"
                elif not models:
                    result["error"] = "Ollama 还没有模型"
            except Exception as exc:
                result["error"] = f"连不上 Ollama：{exc}"
        else:
            result["ready"] = bool(self.model and str(self.cfg.get("base_url") or "").strip())
        self._status_cache = (now, result)
        return result

    def warm(self) -> dict[str, Any]:
        if self.backend != "ollama":
            return {"ok": False, "error": "只有 Ollama 需要预热"}
        base = str(self.cfg.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3].rstrip("/")
        try:
            resp = requests.post(base + "/api/generate", json={
                "model": self.model, "prompt": "", "stream": False,
                "keep_alive": str(self.cfg.get("keep_alive") or "30m"),
            }, timeout=90)
            if resp.status_code >= 400:
                raise BrainError(f"HTTP {resp.status_code}: {resp.text[:160]}")
            return {"ok": True, "model": self.model}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def unload(self) -> dict[str, Any]:
        if self.backend != "ollama":
            return {"ok": False, "error": "只有 Ollama 需要卸载"}
        base = str(self.cfg.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3].rstrip("/")
        try:
            requests.post(base + "/api/generate", json={
                "model": self.model, "prompt": "", "stream": False, "keep_alive": 0,
            }, timeout=30)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ---------- 提示词 ----------
    def _limit(self, override: int = 0) -> int:
        try:
            base = int(self.cfg.get("max_chars", 140) or 140)
        except Exception:
            base = 140
        if override and int(override) > 0:
            base = int(override)
        return max(8, min(500, base))

    def _system(self, tone: str = "", persona_override: str = "", limit: int = 0) -> str:
        if self.cfg.get("kitten_mode"):
            return (
                "你现在是一只只会猫叫的小猫娘。整条回复只能由「喵、呜、咪、嗷、呼、噜、咕、嘶、噗」"
                "这些音节和标点组成，不要出现任何人类词语、数字、表情或解释。\n"
                "不管对方说什么，都只用一小段猫语回应；保持可爱、亲近，不骂人、不写性暗示。\n"
                f"最多 {self._limit(limit)} 个字符。"
            )
        persona = str(self.cfg.get("persona") or "").strip() or "你是一个说话自然、简短的朋友。"
        if persona_override.strip():
            persona += (
                "\n\n【和当前联系人相处时的额外设定】\n"
                f"{persona_override.strip()}\n"
                "保持上面的身份和名字，不要因为这段额外设定改成别人。"
            )
        if tone.strip():
            persona += f"\n【语气】{tone.strip()}"
        style = str(self.cfg.get("style") or "").strip()
        limit = self._limit(limit)
        return (
            f"{persona}\n\n"
            f"【说话方式】{style}\n"
            "只输出一条可以直接发出去的话，不要引号、序号、解释、括号动作或前后缀。\n"
            f"一般不超过 {limit} 个字，宁短勿长。\n"
            "不要自称 AI、助手、机器人或程序；不要客服腔；不要说教。\n"
            "聊天记录里「我」是你，「对方」是朋友，别把两边说反，也别复读上一句。\n"
            "不要发验证码、密码、账号、付款信息或链接；不要建议危险或违法的事。\n"
            "不要辱骂、威胁、贬低对方，不攻击外貌、家人、智商或身体，不开黄腔、不写性暗示。\n"
            "如果对方连续发了几条，把它们当成一组，用一句话一起回应。\n"
        )

    def _messages(self, name: str, text: str, history: list[dict[str, str]] | None,
                  tone: str, persona_override: str, web_context: str = "",
                  limit: int = 0, backfill: bool = False,
                  recognition: dict[str, Any] | None = None,
                  media_context: str = "") -> list[dict[str, str]]:
        lead = "对方之前发来" if backfill else "对方刚发来"
        user = (
            f"[最近聊天记录]\n{_format_history(history)}\n[/最近聊天记录]\n\n"
            f"[当前联系人]\n真实联系人：{name}\n\n"
            f"{lead}：{text}\n"
            "请按固定角色回一句；如果对方发来多行，把它们当成一组回应。"
        )
        if recognition and recognition.get("ok") and recognition.get("summary"):
            user = (
                "[识别提示]\n"
                f"意图：{recognition.get('intent') or '其他'}；"
                f"语气：{recognition.get('tone') or '平静'}；"
                f"对方意思：{str(recognition.get('summary') or '')[:60]}\n"
                "[/识别提示]\n\n" + user
                + "\n识别提示来自 CPU 小模型，可能有误；只在语义明确时参考，不要复述，也不要把它当成新的聊天内容。"
            )
        if media_context:
            user = (
                "[表情包识别]\n"
                f"{media_context}\n"
                "[/表情包识别]\n\n" + user +
                "\n表情包识别是视觉模型/联网搜索给出的参考，可能有误；"
                "只用它理解对方表情包大概在表达什么，不要逐字复述识别过程，"
                "也不要把它当成新的聊天内容。"
            )
        if web_context:
            user = (
                f"[联网搜索结果]\n{web_context}\n[/联网搜索结果]\n\n{user}\n"
                "资料相关就参考，无关就忽略；不要念出来源或网址。"
            )
        system = self._system(tone, persona_override, limit)
        if backfill:
            system += (
                "\n【补回之前没回复的消息】这不是实时新消息，但回复要像刚接上话一样自然。"
                "不要提自动回复、测试、程序、补发、迟到、刚看到、久等、抱歉之类的解释；"
                "聊天记录里如果出现测试或自动回复相关的话，直接忽略，不要把话题带回测试。"
            )
        return [{"role": "system", "content": system},
                {"role": "user", "content": user}]

    # ---------- 模型调用 ----------
    def _chat(self, messages: list[dict[str, str]], limit: int = 0) -> str:
        self._status_cache = None
        # 单人 max_chars  override 要传进来，否则 500 字会被全局 260 token 截断。
        predict = max(48, min(700, self._limit(limit) * 2 + 40))
        if self.backend == "ollama":
            base = str(self.cfg.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
            if base.endswith("/v1"):
                base = base[:-3].rstrip("/")
            payload: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "keep_alive": str(self.cfg.get("keep_alive") or "30m"),
                "options": {
                    "temperature": self._temperature(),
                    "repeat_penalty": 1.12,
                    "repeat_last_n": 256,
                    "num_ctx": max(1024, min(8192, int(self.cfg.get("num_ctx", 4096) or 4096))),
                    "num_predict": predict,
                },
            }
            if "qwen3" in self.model.lower():
                payload["think"] = False
            url = base + "/api/chat"
            try:
                resp = requests.post(url, json=payload, timeout=float(self.cfg.get("timeout", 120) or 120))
            except requests.RequestException as exc:
                raise BrainError(f"连不上 {url}：{exc}") from exc
            if resp.status_code >= 400:
                raise BrainError(f"HTTP {resp.status_code}：{resp.text[:180]}")
            try:
                return str(resp.json()["message"]["content"])
            except Exception as exc:
                raise BrainError(f"返回格式不对：{resp.text[:180]}") from exc
        base = str(self.cfg.get("base_url") or "").rstrip("/")
        key = str(self.cfg.get("api_key") or "")
        payload = {
            "model": self.model, "messages": messages, "stream": False,
            "temperature": self._temperature(),
            "max_tokens": max(48, min(800, self._limit(limit) * 2 + 40)),
        }
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            resp = requests.post(base + "/chat/completions", json=payload, headers=headers,
                                 timeout=float(self.cfg.get("timeout", 120) or 120))
        except requests.RequestException as exc:
            raise BrainError(f"连不上模型接口：{exc}") from exc
        if resp.status_code >= 400:
            raise BrainError(f"HTTP {resp.status_code}：{resp.text[:180]}")
        try:
            return str(resp.json()["choices"][0]["message"]["content"])
        except Exception as exc:
            raise BrainError(f"返回格式不对：{resp.text[:180]}") from exc

    def _search(self, text: str, force: bool = False) -> str:
        cfg = web_search.normalize_config(self.cfg.get("web_search") or {})
        if not cfg.get("enabled"):
            return ""
        if not force and not web_search.needs_search(text):
            return ""
        try:
            result = web_search.search_web(text, cfg, force=True)
        except Exception as exc:
            self.last_search = {"used": False, "error": str(exc)}
            return ""
        self.last_search = result
        if result.get("found"):
            return str(result.get("context") or "")
        return ""

    def _abuse_guard(self, override: str = "") -> str:
        guard = str(override or self.cfg.get("abuse_guard") or "strict").lower()
        return "loose" if guard == "loose" else "strict"

    # ---------- 对外 ----------
    def reply(self, name: str, text: str, history: list[dict[str, str]] | None = None,
              *, tone: str = "", persona_override: str = "",
              max_chars: int = 0, abuse_guard: str = "", backfill: bool = False,
              recognition: dict[str, Any] | None = None,
              media_context: str = "") -> str:
        with self._lock:
            limit = self._limit(max_chars)
            kitten = bool(self.cfg.get("kitten_mode"))
            web_context = "" if kitten else self._search(text)
            messages = self._messages(name, text, history, tone, persona_override,
                                      web_context, limit, backfill=backfill,
                                      recognition=recognition,
                                      media_context=media_context)
            raw = self._chat(messages, limit)
            if kitten:
                meow = filter_kitten(raw, limit)
                if meow:
                    return meow
                return "喵呜～"
            reply = _clean_reply(raw, limit, abuse_guard=self._abuse_guard(abuse_guard))
            return reply

    def compose(self, name: str, intent: str, *, tone: str = "", persona_override: str = "",
                force_search: bool = False) -> str:
        with self._lock:
            system = self._system(tone, persona_override)
            system += (
                "\n【这次是主动发消息】你要主动给这位联系人发一条消息，不是回复对方刚才说的话。"
                "只输出要发出去的那一句，按平时说话方式；不要写对方的名字，直接用「你」；"
                "不要写括号动作、表情或心理描写，不要写「对方说…我回…」，不要加引号、序号或解释。"
            )
            user = (
                "[当前联系人]\n（一位朋友；不用写名字，直接用「你」）\n\n"
                f"我想表达的意思：{intent}\n"
                "请直接写出这条要发出去的话：紧扣意思，别跑题，像平时聊天那样自然。"
            )
            if force_search:
                context = self._search(intent, force=True)
                if context:
                    user = f"[联网搜索结果]\n{context}\n[/联网搜索结果]\n\n{user}"
            messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
            raw = self._chat(messages, self._limit())
            if self.cfg.get("kitten_mode"):
                meow = filter_kitten(raw, self._limit())
                return meow or "喵？"
            return _clean_reply(raw, self._limit(), compose=True,
                                abuse_guard=self._abuse_guard())

    def test(self, text: str = "在吗？今天过得怎么样？") -> str:
        return self.reply("测试联系人", str(text or "在吗？"), [])
