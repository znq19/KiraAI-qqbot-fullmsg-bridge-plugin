"""QQ 官方 bot「戳一戳」（message_type=104 + nudge）解析与事件转换。

设计要点（与 KiraAI OneBot 适配器 / QQ增强2 对齐）
------------------------------------------------
* **判定只认结构**：``message_type == 104`` 且 ``nudge`` 是 dict；绝不靠 ``content``
  文案、昵称、``mentions`` 或 ``to.bot`` 推断。
* **名字只用 username**（用户昵称），**不用 member_nickname（群名片）**：
  OneBot 的 poke 文本取 ``get_user_info.nickname``（QQ 昵称）；QQ增强2 的
  name_resolver 也优先 nickname；KiraAI 原生 PR #602 用 ``parser.nickname()``
  （读 ``author.username``）。``member_nickname`` 只进 ``sender.group_nickname``。
* **文案取真实字段**：``nudge.action`` 原样使用（缺失才兜底「戳了戳」），
  ``suffix`` 若平台以后下发就原样拼在「你」后面；``content`` 永远保留在
  ``raw_message`` 里。不做「戳一戳 → 戳了戳」的改写。
* **单事件原地转换**：只改 ``event.message``，不 publish 第二个事件。
* **原生让位**：若事件已是 ``is_notice=True``（KiraAI 原生已处理），不转换、
  不重发，只做同事件增强（raw / 真实 action / group_nickname / bot 过滤）。
* 本模块**纯逻辑**：不 import KiraAI（Text / MessageChain 由调用方传入）。
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from datetime import datetime

#: 戳一戳的默认动作文案（平台字段缺失时的兜底；对齐框架/QQ增强2 的缺省）
DEFAULT_ACTION = "戳了戳"

#: nudge 转换结果
RESULT_NATIVE = "native"        # 原生已处理（只做了增强）
RESULT_CONVERTED = "converted"  # 我们转换成了 notice
RESULT_CONTEXT = "context"      # 戳别人：保留为非唤醒普通消息
RESULT_DROP = "drop"            # 丢弃（不投递）
RESULT_SKIP = "skip"            # 不是戳一戳 / 无需处理

_CTRL_RE = re.compile(
    "[\x00-\x1f\x7f"
    "\u200b\u200c\u200e\u200f"
    "\u202a-\u202e"
    "\u2066-\u2069]"
)
_ANGLE_MAP = str.maketrans({"<": "\u2039", ">": "\u203a"})


def _field(value, name, default=None):
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _s(value) -> str:
    return "" if value is None else str(value)


def sanitize_name(name, max_len: int = 32) -> str:
    """净化昵称：去控制字符 / 换行 / 零宽字符，尖括号换等价字符，截断。"""
    text = _CTRL_RE.sub("", _s(name)).replace("\n", " ").replace("\r", " ").strip()
    text = text.translate(_ANGLE_MAP)
    if max_len and len(text) > max_len:
        text = text[:max_len] + "…"
    return text


def _parse_message_type(body) -> int | None:
    if not isinstance(body, dict):
        return None
    raw = body.get("message_type")
    if raw == 104:          # 快速路径（绝大多数普通消息在这里就返回，零开销）
        return 104
    if isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def parse_nudge(body, is_group: bool, self_ids=()):
    """解析一条 104 消息。

    Returns:
        dict 或 None。dict 字段：
        ``to_self`` (bool) / ``bot_sender`` (bool) / ``actor_id`` / ``actor_name`` /
        ``actor_card`` / ``target_id`` / ``target_name`` / ``target_card`` /
        ``action`` / ``suffix`` / ``content`` / ``raw_id`` / ``group_id`` /
        ``is_group`` / ``event_kind``。
        ``bot_sender=True`` 时不直接返回 None —— 由调用方按配置决定是否过滤
        （原生路径下也要能识别"机器人发起的戳"）。
    """
    if _parse_message_type(body) != 104:
        return None
    nudge = body.get("nudge")
    if not isinstance(nudge, dict):
        return None
    src = nudge.get("from")
    dst = nudge.get("to")
    if not isinstance(src, dict) or not isinstance(dst, dict):
        return None

    self_set = {str(x) for x in (self_ids or ()) if x}
    _author = body.get("author")
    bot_sender = (
        src.get("bot") is True
        or src.get("is_you") is True
        or (isinstance(_author, dict) and _author.get("bot") is True)
    )

    if is_group:
        group_id = _s(body.get("group_openid"))
        actor_id = _s(src.get("member_openid") or src.get("id"))
        target_id = _s(dst.get("member_openid") or dst.get("id"))
        if not group_id or not actor_id:
            return None
        # 群聊必须明确指向自己：is_you 严格 True；is_you 显式为假/字符串/1 一律不认；
        # 只有字段缺失时才用"id 命中已知自身 openid"兜底。
        if "is_you" in dst:
            to_self = dst.get("is_you") is True
        else:
            to_self = bool(target_id) and target_id in self_set
    else:
        group_id = ""
        actor_id = _s(src.get("user_openid") or src.get("id"))
        target_id = _s(dst.get("user_openid") or dst.get("id"))
        if not actor_id:
            return None
        # 单聊 C2CNudgeUser 通常没有 is_you：接收方就是当前机器人（to != from 即戳自己）
        if "is_you" in dst:
            to_self = dst.get("is_you") is True
        else:
            to_self = (
                (bool(target_id) and target_id in self_set)
                or (bool(target_id) and target_id != actor_id)
            )

    # 自己戳自己：无意义，忽略
    if actor_id and target_id and actor_id == target_id:
        return None

    action = _s(nudge.get("action")).strip()
    suffix = _s(nudge.get("suffix") or nudge.get("action_suffix")).strip()
    content = _s(body.get("content")).strip()
    raw_id = _s(body.get("id"))
    return {
        "to_self": bool(to_self),
        "bot_sender": bool(bot_sender),
        "actor_id": actor_id,
        "actor_name": sanitize_name(src.get("username")),
        "actor_card": sanitize_name(src.get("member_nickname")),
        "target_id": target_id,
        "target_name": sanitize_name(dst.get("username")),
        "target_card": sanitize_name(dst.get("member_nickname")),
        "action": action,
        "suffix": suffix,
        "content": content,
        "raw_id": raw_id,
        "group_id": group_id,
        "is_group": bool(is_group),
        "event_kind": "group_at" if (is_group and body.get("__event_name") == "group_at_message_create")
        else ("group" if is_group else "c2c"),
    }


def nudge_text(info: dict, *, style: str = "onebot", name_lookup=None,
               action_text: bool = True) -> str:
    """生成戳一戳的正文。

    * ``style="platform"`` 且平台给了 ``content`` → 直接用平台原文；
    * 否则（默认 ``onebot``）→ ``[Poke 用户{openid}({username}){action}你{suffix}]``；
    * 戳别人 → ``[Poke 用户{actor}({name}){action} {target}({tname}){suffix}]``。
    """
    info = info or {}
    content = _s(info.get("content")).strip()
    if style == "platform" and content:
        return sanitize_name(content, max_len=200)

    actor_id = _s(info.get("actor_id"))
    target_id = _s(info.get("target_id"))
    name = sanitize_name(info.get("actor_name"))
    if not name and callable(name_lookup):
        try:
            name = sanitize_name(name_lookup(actor_id))
        except Exception:
            name = ""
    if not name or name == actor_id:
        name = actor_id
    action = _s(info.get("action")).strip()
    if not action or not action_text:
        action = action or DEFAULT_ACTION
    suffix = _s(info.get("suffix")).strip()

    if info.get("to_self"):
        return f"[Poke 用户{actor_id}({name}){action}你{suffix}]"

    tname = sanitize_name(info.get("target_name"))
    if not tname and callable(name_lookup):
        try:
            tname = sanitize_name(name_lookup(target_id))
        except Exception:
            tname = ""
    target_label = f"用户{target_id}({tname})" if tname and tname != target_id else f"用户{target_id}"
    return f"[Poke 用户{actor_id}({name}){action} {target_label}{suffix}]"


def nudge_raw(body: dict, info: dict, *, is_group: bool, self_id: str = "",
              event_name: str = "", onebot_compat: bool = True) -> dict:
    """构造 raw_message：OneBot notify/poke 兼容字段 + 原始 nudge 数据。

    ``onebot_compat=False``（戳别人的 context 模式）时不带 notify/poke 键，
    避免 S/Z 把"A 戳 B"当成对 bot 的骚扰/互动。
    """
    ts = int(time.time())
    raw_ts = body.get("timestamp")
    if isinstance(raw_ts, str):
        try:
            ts = int(datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).timestamp())
        except (ValueError, OverflowError):
            ts = int(time.time())
    else:
        try:
            ts = int(float(raw_ts or ts))
        except (TypeError, ValueError):
            pass
    out = {
        "qqbot_nudge": True,
        "qqbot_message_type": 104,
        "qqbot_event": event_name or "",
        "message_id": _s(body.get("id")),
        "content": _s(body.get("content")),
        "nudge": body.get("nudge") if isinstance(body.get("nudge"), dict) else {},
        "group_openid": _s(body.get("group_openid")),
        "author": body.get("author") if isinstance(body.get("author"), dict) else {},
    }
    if not onebot_compat:
        return out
    actor = _s(info.get("actor_id"))
    target = _s(info.get("target_id"))
    out.update({
        "post_type": "notice",
        "notice_type": "notify",
        "sub_type": "poke",
        "user_id": actor,
        "sender_id": actor,
        "target_id": target,
        "time": ts,
        "action": _s(info.get("action")) or DEFAULT_ACTION,
        "suffix": _s(info.get("suffix")),
    })
    if is_group:
        out["group_id"] = _s(info.get("group_id") or body.get("group_openid"))
    if self_id:
        out["self_id"] = str(self_id)
    return out


def _native_text_matches(event_msg) -> str:
    """返回原生事件的正文（用于判断是否需要替换成真实 action）。"""
    try:
        chain = getattr(event_msg, "chain", None) or []
        for ele in chain:
            text = getattr(ele, "text", None)
            if isinstance(text, str) and text.strip():
                return text.strip()
    except Exception:
        pass
    return ""


def _chain_has_poke(event_msg) -> bool:
    try:
        for ele in getattr(event_msg, "chain", None) or []:
            if type(ele).__name__ == "Poke":
                return True
            text = getattr(ele, "text", None)
            if isinstance(text, str) and text.lstrip().startswith("[Poke "):
                return True
    except Exception:
        pass
    return False


_MC_CLS = None
_MC_TRIED = False


def _get_mc():
    """缓存 MessageChain 类（避免每次转换都走 import 机制，热路径提速 ~10×）。"""
    global _MC_CLS, _MC_TRIED
    if not _MC_TRIED:
        _MC_TRIED = True
        try:
            from core.chat import MessageChain as _MC
            _MC_CLS = _MC
        except Exception:
            _MC_CLS = None
    return _MC_CLS


def _make_chain(Text, text: str):
    """构造 KiraAI MessageChain（拿不到核心时退化为 list）。"""
    mc = _get_mc()
    if mc is not None:
        try:
            return mc([Text(text)])
        except Exception:
            pass
    try:
        return [Text(text)]
    except Exception:
        return []


def apply_nudge_event(
    event,
    info: dict,
    *,
    onebot_raw: bool = True,
    text_style: str = "onebot",
    prefer_real_action: bool = True,
    others_mode: str = "env",
    ignore_bots: bool = True,
    name_lookup=None,
    Text=None,
    event_name: str = "",
    self_id: str = "",
    body: dict | None = None,
) -> str:
    """把 nudge 应用到已构造好的 event 上（**原地修改，不产生第二个事件**）。

    Returns:
        ``native`` / ``converted`` / ``context`` / ``drop`` / ``skip``
        - ``native``：事件已是 notice（KiraAI 原生已处理）→ 只做增强；
        - ``converted``：我们转成了 notice；
        - ``context``：戳别人，保留为非唤醒普通消息（已改写正文）；
        - ``drop``：应丢弃（调用方不要 publish）；
        - ``skip``：不是戳一戳或无事可做。
    """
    if not isinstance(info, dict):
        return RESULT_SKIP
    msg = getattr(event, "message", None)
    if msg is None:
        return RESULT_SKIP

    # 机器人/自己发起的戳：默认忽略（不唤醒；原生事件也清掉 mention）
    if info.get("bot_sender") and ignore_bots:
        try:
            if getattr(msg, "is_notice", False):
                msg.is_mentioned = False
                return RESULT_SKIP
        except Exception:
            pass
        return RESULT_DROP

    # ---- 原生已处理（is_notice=True）：只增强，不重发 ----
    if getattr(msg, "is_notice", False):
        try:
            if not info.get("to_self"):
                return RESULT_SKIP
            # 1) 补 OneBot 兼容 raw（原生 PR 不设置 raw_message）
            if onebot_raw and not isinstance(getattr(msg, "raw_message", None), dict):
                _src = body if isinstance(body, dict) else {}
                if not isinstance(_src.get("nudge"), dict):
                    _src = {
                        "id": info.get("raw_id"), "content": info.get("content"),
                        "group_openid": info.get("group_id"),
                        "nudge": {
                            "from": {"member_openid": info.get("actor_id"),
                                     "user_openid": info.get("actor_id"),
                                     "username": info.get("actor_name"),
                                     "member_nickname": info.get("actor_card")},
                            "to": {"member_openid": info.get("target_id"),
                                   "user_openid": info.get("target_id"),
                                   "username": info.get("target_name"),
                                   "member_nickname": info.get("target_card"),
                                   "is_you": True},
                            "action": info.get("action")},
                    }
                msg.raw_message = nudge_raw(
                    _src, info, is_group=bool(info.get("is_group")), self_id=self_id,
                    event_name=event_name, onebot_compat=True)
            # 2) 原生硬编码「戳了戳」→ 换成真实 action（只在能确定是原生默认文本时）
            if prefer_real_action and Text is not None:
                action = _s(info.get("action")).strip()
                cur = _native_text_matches(msg)
                if action and action != DEFAULT_ACTION and cur and cur.endswith("戳了戳你]"):
                    new_text = nudge_text(
                        info, style="onebot", name_lookup=name_lookup)
                    try:
                        msg.chain = _make_chain(Text, new_text)
                    except Exception:
                        pass
            # 3) 群昵称（独立字段，不覆盖 nickname）
            _fill_group_nickname(msg, info)
        except Exception:
            pass
        return RESULT_NATIVE

    # ---- 戳别人：按配置处理 ----
    if not info.get("to_self"):
        mode = str(others_mode or "env").lower()
        if mode in ("env", "ignore"):
            return RESULT_DROP
        if Text is None:
            return RESULT_SKIP
        text = nudge_text(info, style="onebot", name_lookup=name_lookup)
        try:
            msg.chain = _make_chain(Text, text)
        except Exception:
            pass
        if mode == "notice":
            msg.is_notice = True
            msg.is_mentioned = False
            try:
                msg.raw_message = nudge_raw(
                    {"id": info.get("raw_id"), "content": info.get("content"),
                     "nudge": {}, "group_openid": info.get("group_id")},
                    info, is_group=bool(info.get("is_group")), self_id=self_id,
                    event_name=event_name, onebot_compat=False)
            except Exception:
                pass
            return "notice"
        # context：非唤醒普通消息，不带 notify/poke 兼容键
        msg.is_mentioned = False
        try:
            msg.raw_message = nudge_raw(
                {"id": info.get("raw_id"), "content": info.get("content"),
                 "nudge": {}, "group_openid": info.get("group_id")},
                info, is_group=bool(info.get("is_group")), self_id=self_id,
                event_name=event_name, onebot_compat=False)
        except Exception:
            pass
        return RESULT_CONTEXT

    # ---- 戳自己：转成 notice（OneBot 同款语义）----
    if Text is None:
        return RESULT_SKIP
    text = nudge_text(info, style=text_style, name_lookup=name_lookup)
    try:
        msg.is_notice = True
        msg.is_mentioned = True
        msg.chain = _make_chain(Text, text)
        _raw_src = body if isinstance(body, dict) else {
            "id": info.get("raw_id"), "content": info.get("content"),
            "group_openid": info.get("group_id")}
        msg.raw_message = nudge_raw(
            _raw_src, info, is_group=bool(info.get("is_group")), self_id=self_id,
            event_name=event_name, onebot_compat=onebot_raw)
        _fill_group_nickname(msg, info)
    except Exception:
        return RESULT_SKIP
    return RESULT_CONVERTED


def _fill_group_nickname(msg, info: dict) -> None:
    """把 member_nickname 填到 sender.group_nickname（独立字段，不覆盖 nickname）。"""
    try:
        sender = getattr(msg, "sender", None)
        if sender is None:
            return
        card = sanitize_name(info.get("actor_card"))
        if card and not getattr(sender, "group_nickname", None):
            sender.group_nickname = card
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 群友互戳「群动态」环境摘要（QQ增强2 同款，不唤醒、非持久注入）
# --------------------------------------------------------------------------- #
def _fmt_clock(ts: float, now: float | None = None, *, with_seconds: bool = True) -> str:
    now = time.time() if now is None else now
    fmt = "%H:%M:%S" if with_seconds else "%H:%M"
    try:
        dt = datetime.fromtimestamp(ts)
        today = datetime.fromtimestamp(now).date()
        delta = (today - dt.date()).days
        if delta == 0:
            return dt.strftime(fmt)
        if delta == 1:
            return "昨天 " + dt.strftime(fmt)
        return dt.strftime(("%m-%d " + fmt) if with_seconds else "%m-%d %H:%M")
    except Exception:
        return ""


class NudgeEnvStore:
    """按会话收集「其他用户之间」的戳一戳，渲染成 [群动态] 摘要。

    - 只收 to != self 且 from != self 的戳（调用方已过滤）；
    - 同目标 + 同动作 + 同后缀合并：同人 ×N、多人列名；
    - 新鲜期（默认 300s）、每会话最多 20 条、总字符上限 800（超限整条删最旧）；
    - 纯内存、有界、无 I/O（重启丢失可接受；不写盘 ⇒ 不会出现过期脏数据）。
    """

    def __init__(self, *, fresh_seconds: float = 300.0, max_events: int = 20,
                 max_chars: int = 800, max_sessions: int = 256):
        self.fresh_seconds = float(fresh_seconds or 300.0)
        self.max_events = max(1, int(max_events or 20))
        self.max_chars = max(80, int(max_chars or 800))
        self.max_sessions = max(8, int(max_sessions or 256))
        self._data: "OrderedDict[str, list]" = OrderedDict()
        self._events: "OrderedDict[str, list]" = OrderedDict()

    def clear(self) -> None:
        self._data.clear()
        self._events.clear()

    def add(self, sid: str, info: dict, *, now: float | None = None) -> bool:
        if not sid or not isinstance(info, dict) or info.get("to_self"):
            return False
        if info.get("bot_sender"):
            return False
        actor = _s(info.get("actor_id"))
        target = _s(info.get("target_id"))
        if not actor or not target or actor == target:
            return False
        now = time.time() if now is None else float(now)
        self._prune(sid, now)
        events = self._events.get(sid)
        if events is None:
            events = []
            self._events[sid] = events
        action = _s(info.get("action")).strip() or DEFAULT_ACTION
        suffix = _s(info.get("suffix")).strip()
        # 合并：同 actor+target+action+suffix 且仍在新鲜期内 → 计数 +1
        for ev in events:
            if (ev["actor"] == actor and ev["target"] == target
                    and ev["action"] == action and ev["suffix"] == suffix
                    and now - ev["ts"] <= self.fresh_seconds):
                ev["count"] += 1
                ev["ts"] = now
                ev["actor_name"] = info.get("actor_name") or ev["actor_name"]
                ev["target_name"] = info.get("target_name") or ev["target_name"]
                self._touch(sid)
                return True
        events.append({
            "actor": actor, "actor_name": sanitize_name(info.get("actor_name")),
            "target": target, "target_name": sanitize_name(info.get("target_name")),
            "action": action, "suffix": suffix, "ts": now, "count": 1,
        })
        # 有界：超出丢弃最旧
        while len(events) > self.max_events:
            events.pop(0)
        self._touch(sid)
        return True

    def _touch(self, sid: str) -> None:
        try:
            self._events.move_to_end(sid)
        except Exception:
            pass
        while len(self._events) > self.max_sessions:
            old, _ = self._events.popitem(last=False)
            self._data.pop(old, None)

    def _prune(self, sid: str, now: float) -> None:
        events = self._events.get(sid)
        if not events:
            return
        cutoff = now - self.fresh_seconds
        kept = [ev for ev in events if ev["ts"] >= cutoff]
        if len(kept) != len(events):
            self._events[sid] = kept

    def render(self, sid: str, *, now: float | None = None) -> str:
        now = time.time() if now is None else float(now)
        self._prune(sid, now)
        events = self._events.get(sid) or []
        if not events:
            return ""
        # 按 (target, action, suffix) 合并（与 QQ增强2 一致）
        groups: "OrderedDict[tuple, dict]" = OrderedDict()
        for ev in events:
            key = (ev["target"], ev["action"], ev["suffix"])
            g = groups.get(key)
            if g is None:
                g = groups[key] = {"actors": OrderedDict(), "ts": ev["ts"],
                                   "target": ev["target"],
                                   "target_name": ev["target_name"],
                                   "action": ev["action"], "suffix": ev["suffix"]}
            g["actors"][ev["actor"]] = g["actors"].get(ev["actor"], 0) + ev["count"]
            g["ts"] = max(g["ts"], ev["ts"])
            if ev["target_name"]:
                g["target_name"] = ev["target_name"]
        header = f"[群动态·截至 {_fmt_clock(now, now, with_seconds=False)}]"
        while True:
            text = header + "\n" + "\n".join(
                self._render_group_line(g, events, now) for g in groups.values())
            if len(text) <= self.max_chars or len(groups) <= 1:
                return text
            groups.popitem(last=False)   # 超预算：从最旧整组删掉（不截断字符串）

    @staticmethod
    def _actor_label(actor: str, events: list) -> str:
        aname = ""
        for ev in events:
            if ev["actor"] == actor and ev["actor_name"]:
                aname = ev["actor_name"]
                break
        return (f"用户{actor}({aname})" if aname and aname != actor
                else f"用户{actor}")

    def _render_group_line(self, g: dict, events: list, now: float) -> str:
        tname = g["target_name"]
        target_label = (f"用户{g['target']}({tname})"
                        if tname and tname != g["target"] else f"用户{g['target']}")
        items = list(g["actors"].items())
        act, suf = g["action"], g["suffix"]
        if len(items) == 1:
            actor, cnt = items[0]
            line = f"{self._actor_label(actor, events)} {act} {target_label}{suf}"
            if cnt > 1:
                line += f"×{cnt}"
        else:
            names = [self._actor_label(a, events) for a, _c in items[:3]]
            more = f"等{len(items)}人" if len(items) > 3 else ""
            total = sum(c for _a, c in items)
            line = f"{'、'.join(names)}{more} {act} {target_label}{suf}"
            if total > len(items):
                line += f"（共{total}次）"
        t = _fmt_clock(g["ts"], now)
        return f"· {t} {line}" if t else f"· {line}"
