"""按钮「记录」工具（v1.6.37：**四个合一**，用 `action` 传参）。

设计取舍（用户要求：省 token + 描述精简但语义完整）
--------------------------------------------------
四个独立工具合计约 **1914 字符** schema（≈950 tokens），而工具 schema 会进**每一轮**
提示词（agent loop 多步时成倍放大）⇒ 合并成一个 `qq_button`：
一次 700 字符左右，**省掉约 2/3**，且动作语义集中、模型更不易选错工具。

定位规则（"查对应记录"）
--------------------
优先 `message_id`（精确到某一条消息），其次 `label`（活动名），再 `button_id`；
**命中不唯一时绝不乱猜** —— 返回候选列表让模型自己选（再次调用时带上 label 即可）。

本模块只读内存记录（O(1)），不发网络请求、不写盘（落盘由插件巡检负责）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

try:
    from core.plugin import logger  # noqa: F401
except Exception:  # pragma: no cover
    import logging as _logging

    logger = _logging.getLogger("qqbot_bridge")  # type: ignore

# ★★ 2026-10-11 线上实测（bot 说「手边没有那个工具」）：
#   核心 `ToolSet.add()` 的判定是
#       if isinstance(tool, type): tool_inst = tool()
#       elif isinstance(tool, BaseTool): tool_inst = tool
#       else: continue          ← **静默丢弃**
#   ⇒ 工具类**必须继承** `core.utils.tool_utils.BaseTool`，否则永远进不了模型。
try:
    from core.utils.tool_utils import BaseTool
except Exception:  # pragma: no cover
    class BaseTool:  # type: ignore
        def __init__(self, *a, **kw):
            pass

PLUGIN_ID = "qqbot-fullmsg-bridge"

#: 可选的定位参数（三个动作共用，写在 properties 里只占一份体积）
_SELECTORS = {
    "label": {"type": "string", "description": "活动名（优先用它定位）"},
    "button_id": {"type": "string", "description": "按钮 id（如 b1）"},
    "message_id": {"type": "string", "description": "所在消息 id（最精确）"},
}


class QQButtonTool(BaseTool):
    """按钮管理：查看 / 截止 / 重开 / 加名额（一个工具，`action` 传参）。"""

    name = "qq_button"
    description = (
        "按钮管理：stats 查看点击（谁点了/剩多少名额/是否截止）｜close 截止｜reset 重开｜"
        "extend 加名额或延时。target 定位按钮（活动名 / #编号 / 消息 id / 按钮 id），不唯一会列候选。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["stats", "close", "reset", "extend"],
                "description": "要做的操作",
            },
            "target": {
                "type": "string",
                "description": "活动名、#编号（如 #2）、消息 id（qqo-…）或按钮 id（如 b1）",
            },
            "limit": {"type": "integer", "description": "stats 最多列几人，默认 20"},
            "add_slots": {"type": "integer", "description": "extend 加几个名额"},
            "minutes": {"type": "integer", "description": "extend 延时多少分钟"},
            "reason": {"type": "string", "description": "close 原因（可省）"},
            "scope": {"type": "string", "enum": ["session", "all"],
                      "description": "session=当前会话（默认）；all=所有会话"},
            "session": {"type": "string", "description": "scope=all 时按会话 openid 前缀过滤（可省）"},
        },
        "required": ["action"],
    }

    def __init__(self, *args, ctx=None, **kwargs):
        try:
            super().__init__(*args, ctx=ctx, **kwargs)
        except Exception:
            self.ctx = ctx
        self.ctx = ctx if ctx is not None else getattr(self, "ctx", None)

    # ------------------------------------------------------------------ #
    # 插件 / 记录 / 定位
    # ------------------------------------------------------------------ #
    def _plugin(self, event=None):
        ctx = self.ctx
        if ctx is None and event is not None:
            ctx = getattr(event, "ctx", None) or getattr(
                getattr(event, "session", None), "ctx", None)
        if ctx is None:
            return None
        try:
            return ctx.get_plugin_inst(PLUGIN_ID)
        except Exception:
            return None

    def _store(self, event=None):
        plugin = self._plugin(event)
        if plugin is None:
            return None, None
        store = getattr(plugin, "button_policies", None)
        if store is None or not getattr(plugin, "button_policy_enabled", True):
            return plugin, None
        return plugin, store

    @staticmethod
    def _sids(event) -> List[str]:
        """会话 id 候选（发送端按**原始 openid** 记录；事件里是 `qq:gm:<openid>`）。"""
        out: List[str] = []
        session = getattr(event, "session", None)
        sid = str(getattr(session, "session_id", "") or "")
        if sid:
            out.append(sid)
            tail = sid.rsplit(":", 1)[-1]
            if tail and tail not in out:
                out.append(tail)
        return out

    def _locate(self, event, *, button_id: str = "", message_id: str = "",
                label: str = "", scope: str = "session",
                sid_prefix: str = "", ref: str = "") -> Tuple[Optional[Any], List[Any], str]:
        """定位一条记录。`scope=all` 时可跨会话（候选会带会话标签，便于区分）。"""
        plugin, store = self._store(event)
        if store is None:
            return None, [], "按钮管理未启用（或插件未加载）。"
        _scope = str(scope or "session").lower()
        for sid in self._sids(event):
            hit, cands = store.find(sid, button_id=button_id, message_id=message_id,
                                    label=label, scope=_scope, sid_prefix=sid_prefix,
                                    ref=ref)
            if hit is not None:
                return hit, cands, ""
            if cands:
                return None, cands, ""
        recent = []
        for sid in self._sids(event):
            recent = store.list_for(sid)[:5]
            if recent:
                break
        if recent:
            return None, recent, "当前会话下没找到匹配的按钮记录，这是最近的几条："
        if _scope == "all":
            _all = []
            try:
                _all = store.list_for("", all_sessions=True)[:8]
            except Exception:
                _all = []
            if _all:
                return None, _all, "当前会话没有；这是**其它会话**里的按钮记录（看方括号里的会话名）："
        return None, [], "当前会话下没有按钮记录（这个会话还没发过带策略的按钮？）"

    @staticmethod
    def _candidate_text(cands: List[Any], head: str = "") -> str:
        import time as _t

        lines = [head or "命中不唯一，从下面挑一个（下次带上 target 或 scope=all）："]
        for p in cands:
            lab = p.get("label") or "（无名字）"
            sess = str(p.get("session") or "").strip() or (str(p.get("sid") or "")[:12] + "…")
            when = _t.strftime("%m-%d %H:%M", _t.localtime(float(p.get("created") or 0)))
            _sid_short = str(p.get("sid") or "")[:8]
            _sess2 = f"{sess} · {_sid_short}" if sess and _sid_short else (sess or _sid_short)
            lines.append(f"- [{_sess2}] {lab}｜已点 {int(p.get('total') or 0)} 次"
                         f"｜{'已截止' if p.get('closed') else '进行中'}｜{when}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    def _resolve_target(self, event, target: str, scope: str, session: str) -> dict:
        """把统一的 target 解析成 label / button_id / message_id / ref 之一。"""
        tgt = str(target or "").strip()
        if not tgt:
            return {}
        if tgt.startswith("#"):
            return {"ref": tgt[1:].strip() or tgt}
        if tgt.startswith("qqo-"):
            return {"message_id": tgt}
        # 先当活动名找（命中或有候选都走 label 路径）；找不到再当按钮 id
        try:
            _plugin, store = self._store(event)
            if store is not None:
                for sid in self._sids(event):
                    hit, cands = store.find(sid, label=tgt, scope=scope,
                                            sid_prefix=session)
                    if hit is not None or cands:
                        return {"label": tgt}
        except Exception:
            pass
        return {"button_id": tgt}

    async def execute(self, event, *args, action: str = "stats", label: str = "",
                      button_id: str = "", message_id: str = "", limit: int = 20,
                      add_slots: int = 0, minutes: int = 0, reason: str = "",
                      scope: str = "session", session: str = "", ref: str = "",
                      target: str = "", **kwargs) -> str:
        act = str(action or "stats").strip().lower()
        if act not in ("stats", "close", "reset", "extend"):
            return f"未知 action={action}（可用：stats / close / reset / extend）"
        if target and not (label or button_id or message_id or ref):
            try:
                _t = self._resolve_target(event, target, scope, session)
                label = _t.get("label", label)
                button_id = _t.get("button_id", button_id)
                message_id = _t.get("message_id", message_id)
                ref = _t.get("ref", ref)
            except Exception:
                label = str(target)
        try:
            if act == "stats":
                return self._stats(event, label=label, button_id=button_id,
                                   message_id=message_id, limit=limit, scope=scope, sid_prefix=session, ref=ref)
            if act == "close":
                return self._close(event, label=label, button_id=button_id,
                                   message_id=message_id, reason=reason, scope=scope, sid_prefix=session, ref=ref)
            if act == "reset":
                return self._reset(event, label=label, button_id=button_id,
                                   message_id=message_id)
            return self._extend(event, label=label, button_id=button_id,
                                message_id=message_id, add_slots=add_slots, minutes=minutes)
        except Exception as exc:                      # noqa: BLE001
            logger.debug("[QQBOT-BRIDGE] qq_button 执行异常: %s", exc)
            return f"执行失败：{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------------ #
    def _stats(self, event, *, label, button_id, message_id, limit, scope="session",
               sid_prefix="", ref="") -> str:
        plugin, store = self._store(event)
        if store is None:
            return "查看失败：按钮管理未启用。"
        hit, cands, head = self._locate(event, button_id=button_id,
                                        message_id=message_id, label=label, scope=scope,
                sid_prefix=sid_prefix)
        if hit is None:
            return self._candidate_text(cands, head) if cands else head
        import button_policy as BP

        lim = max(1, min(50, int(limit or 20)))

        def _name(uid: str) -> str:
            try:
                return plugin.identities.lookup_any(str(uid)) or ""
            except Exception:
                return ""

        st = store.stats(hit, limit=lim)
        # ★ 会话名**读时解析**（群名可能后来才有 ⇒ 这样能回填；私聊显示对方名字）
        return BP.render_stats_text(st, name_of=_name,
                                    session_name=self._session_label(event, hit, plugin))

    def _session_label(self, event, pol, plugin) -> str:
        """会话标签：群 ⇒ 群名（拿不到就空，交给短 id）；私聊 ⇒ 对方昵称。"""
        try:
            sid = str(pol.get("sid") or "")
            if not sid:
                return ""
            if pol.get("is_group", True):
                # 适配器名可能取不到 / 与写入端不一致 ⇒ 逐个候选试（含跨适配器兜底）
                _names = []
                _ev_name = str(getattr(getattr(event, "session", None),
                                       "adapter_name", "") or "")
                if _ev_name:
                    _names.append(_ev_name)
                try:
                    _names += [str(k) for k in (getattr(plugin, "profiles", {}) or {})]
                except Exception:
                    pass
                try:
                    _names += [str(n) for n, _a in plugin._find_adapters()]
                except Exception:
                    pass
                _names.append("")
                nm = None
                for _an in _names:
                    try:
                        nm = plugin.group_names.lookup(_an, sid)
                    except Exception:
                        nm = None
                    if nm:
                        adapter_name = _an
                        break
                else:
                    adapter_name = _ev_name or (_names[1] if len(_names) > 1 else "")
                if not nm:
                    # 顺手排队拉一次（官方 30 QPM、后台任务、失败不重试）
                    try:
                        ada = plugin.ctx.adapter_mgr.get_adapter(adapter_name)
                        plugin.group_names.schedule_fetch(ada, adapter_name, sid,
                                                          ada.get_client(), __import__("logging").getLogger("plugin"))
                    except Exception:
                        pass
                return str(nm or "")
            # 私聊：会话 id 就是对方的 user_openid
            try:
                nm = plugin.identities.lookup_any(sid) or ""
            except Exception:
                nm = ""
            return f"私聊·{nm}" if nm else "私聊"
        except Exception:
            return ""

    def _close(self, event, *, label, button_id, message_id, reason, scope="session",
               sid_prefix="", ref="") -> str:
        plugin, store = self._store(event)
        if store is None:
            return "截止失败：按钮管理未启用。"
        hit, cands, head = self._locate(event, button_id=button_id,
                                        message_id=message_id, label=label, scope=scope,
                sid_prefix=sid_prefix)
        if hit is None:
            return self._candidate_text(cands, head) if cands else head
        store.close(hit["key"], str(reason or "manual"))
        return (f"已截止「{hit.get('label') or hit['key']}」：共被点 "
                f"{int(hit.get('total') or 0)} 次、{len(hit.get('users') or {})} 人参与。")

    def _reset(self, event, *, label, button_id, message_id, scope="session",
               sid_prefix="", ref="") -> str:
        plugin, store = self._store(event)
        if store is None:
            return "重置失败：按钮管理未启用。"
        hit, cands, head = self._locate(event, button_id=button_id,
                                        message_id=message_id, label=label, scope=scope,
                sid_prefix=sid_prefix)
        if hit is None:
            return self._candidate_text(cands, head) if cands else head
        old = int(hit.get("total") or 0)
        store.reset(hit["key"])
        return f"已重置「{hit.get('label') or hit['key']}」（原计数 {old} 已清空，按钮重新可用）。"

    def _extend(self, event, *, label, button_id, message_id, add_slots, minutes,
                scope="session", sid_prefix="", ref="") -> str:
        plugin, store = self._store(event)
        if store is None:
            return "调整失败：按钮管理未启用。"
        hit, cands, head = self._locate(event, button_id=button_id,
                                        message_id=message_id, label=label, scope=scope,
                sid_prefix=sid_prefix)
        if hit is None:
            return self._candidate_text(cands, head) if cands else head
        if not add_slots and not minutes:
            return "调整失败：请至少给 add_slots（加名额）或 minutes（延时）之一。"
        store.extend(hit["key"], max_add=int(add_slots or 0), minutes=int(minutes or 0))
        st = store.stats(hit, limit=1)
        bits = []
        if add_slots:
            bits.append(f"加 {int(add_slots)} 个名额（现共 {st.get('max')} 个）")
        if minutes:
            import time as _t

            bits.append("延时到 " + _t.strftime(
                "%m-%d %H:%M", _t.localtime(float(hit.get("until") or 0))))
        return f"已调整「{hit.get('label') or hit['key']}」：" + "；".join(bits) + "。"


def build_button_tools(cfg: dict) -> list:
    """按开关注入工具（**只有一个** —— 四合一，省 token）。"""
    if not (cfg or {}).get("button_policy_enabled", True):
        return []
    return [QQButtonTool]


__all__ = ["build_button_tools", "QQButtonTool"]
