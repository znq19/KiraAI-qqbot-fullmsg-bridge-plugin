"""QQ 官方 bot 的「生命周期 / 权限 / 范围」事件 → 可读通知文本。

这些事件都在 ``GROUP_AND_C2C_EVENT (1<<25)`` 里（botpy 的 public_messages=True
已订阅），**不需要额外订阅位**。其中：

* botpy 没有解析器的（会被 ``_parser unknown event`` 丢弃）：
  GROUP_MEMBER_ROLE_CHANGE / GROUP_BOT_PERMISSION_CHANGE /
  GROUP_BOT_RECV_SCOPE_CHANGE / GROUP_BOT_PROACTIVE_MSG_CHANGE /
  SUBSCRIBE_MESSAGE_STATUS —— 由桥接补解析器（install_class_parser / inject_live_parser）。
* botpy 已有解析器的（派发的是对象而不是 dict）：
  GROUP_ADD_ROBOT / GROUP_DEL_ROBOT / FRIEND_ADD / FRIEND_DEL /
  C2C_MSG_RECEIVE / C2C_MSG_REJECT —— 桥接挂 handler，并在本模块把对象统一成 dict。

本模块**纯逻辑**（不 import KiraAI）。
"""

from __future__ import annotations

EVENT_GROUP_MEMBER_ROLE_CHANGE = "group_member_role_change"
EVENT_GROUP_BOT_PERMISSION_CHANGE = "group_bot_permission_change"
EVENT_GROUP_BOT_RECV_SCOPE_CHANGE = "group_bot_recv_scope_change"
EVENT_GROUP_BOT_PROACTIVE_MSG_CHANGE = "group_bot_proactive_msg_change"
EVENT_GROUP_ADD_ROBOT = "group_add_robot"
EVENT_GROUP_DEL_ROBOT = "group_del_robot"
EVENT_FRIEND_ADD = "friend_add"
EVENT_FRIEND_DEL = "friend_del"
EVENT_C2C_MSG_RECEIVE = "c2c_msg_receive"
EVENT_C2C_MSG_REJECT = "c2c_msg_reject"
EVENT_SUBSCRIBE_MESSAGE_STATUS = "subscribe_message_status"

#: 需要桥接补解析器的事件（botpy 1.2.1 没有 parse_<name>）
NEEDS_PARSER = (
    EVENT_GROUP_MEMBER_ROLE_CHANGE,
    EVENT_GROUP_BOT_PERMISSION_CHANGE,
    EVENT_GROUP_BOT_RECV_SCOPE_CHANGE,
    EVENT_GROUP_BOT_PROACTIVE_MSG_CHANGE,
    EVENT_SUBSCRIBE_MESSAGE_STATUS,
)

#: 全部要挂 handler 的事件
LIFECYCLE_EVENTS = NEEDS_PARSER + (
    EVENT_GROUP_ADD_ROBOT,
    EVENT_GROUP_DEL_ROBOT,
    EVENT_FRIEND_ADD,
    EVENT_FRIEND_DEL,
    EVENT_C2C_MSG_RECEIVE,
    EVENT_C2C_MSG_REJECT,
)

_ROLE_CN = {"member": "普通成员", "admin": "管理员", "owner": "群主"}
_PERM_CN = {
    "remove_member": "移除成员",
    "recall_others_message": "撤回他人消息",
    "at_all_members": "@全体成员",
}
_RECV_CN = {
    "all": "全部消息（全量）",
    "only_mention": "仅 @ 机器人",
    "mention_and_context": "@机器人及其上下文",
}


def _s(value) -> str:
    return "" if value is None else str(value)


def _field(value, name, default=None):
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def body_of(payload) -> dict:
    """把 botpy 事件对象 / 网关 dict 统一成扁平 dict。"""
    if isinstance(payload, dict):
        inner = payload.get("d")
        return inner if isinstance(inner, dict) else payload
    if payload is None:
        return {}
    out = {}
    for name in (
        "timestamp", "group_openid", "op_member_openid", "member_openid",
        "openid", "scene", "scene_param", "short_code", "bot_openid",
        "recv_msg_setting", "previous_recv_msg_setting", "member_role",
        "previous_member_role", "allow_proactive_msg",
        "previous_allow_proactive_msg", "permission", "enabled", "changes",
        "admin_permissions", "result", "author", "union_group_openid",
    ):
        try:
            value = getattr(payload, name, None)
        except Exception:
            value = None
        if value is not None:
            out[name] = value
    try:
        eid = getattr(payload, "event_id", None)
        if eid:
            out.setdefault("id", eid)
    except Exception:
        pass
    return out


def _who(uid: str, identities=None, adapter_name: str = "", group_id: str = "") -> str:
    uid = _s(uid)
    if not uid:
        return "?"
    name = ""
    if identities is not None:
        try:
            name = identities.lookup_any(uid) or ""
        except Exception:
            name = ""
        if not name and group_id:
            try:
                name = identities.remember(adapter_name, "gm", uid, None) or ""
            except Exception:
                name = ""
    return f"用户{uid}({name})" if name and name != uid else f"用户{uid}"


def describe_event(event_name: str, body: dict, *, identities=None,
                   adapter_name: str = "", group_names=None):
    """返回 ``(text, is_group, target_id, sender_id, wake)`` 或 None。

    * ``target_id``：群事件=group_openid；私聊事件=用户 openid；
    * ``sender_id``：触发者（没有则 system）；
    * ``wake``：是否值得唤醒模型（低频且与机器人直接相关 → True；
      纯信息类如主动消息开关通知 → False）。
    """
    if not isinstance(body, dict):
        return None
    gid = _s(body.get("group_openid"))

    def who(uid, group=gid):
        return _who(uid, identities, adapter_name, group)

    if event_name == EVENT_GROUP_MEMBER_ROLE_CHANGE:
        member = _s(body.get("member_openid"))
        op = _s(body.get("op_member_openid"))
        new = _s(body.get("member_role"))
        old = _s(body.get("previous_member_role"))
        text = (f"[System 群成员角色变更] {who(member)} 的角色由 "
                f"{_ROLE_CN.get(old, old or '?')} 变为 {_ROLE_CN.get(new, new or '?')}"
                f"（操作者：{who(op) if op else '系统'}）")
        return text, True, gid, op or member or "system", True

    if event_name == EVENT_GROUP_BOT_PERMISSION_CHANGE:
        op = _s(body.get("op_member_openid"))
        changes = body.get("changes")
        parts = []
        if isinstance(changes, list):
            for item in changes:
                if not isinstance(item, dict):
                    continue
                perm = _s(item.get("permission"))
                state = "开启" if item.get("enabled") is True else "关闭"
                parts.append(f"{_PERM_CN.get(perm, perm)} {state}")
        detail = "；".join(parts) if parts else "（未提供明细）"
        text = (f"[System 机器人管理员权限变更] {detail}"
                f"（操作者：{who(op) if op else '系统'}）")
        return text, True, gid, op or "system", True

    if event_name == EVENT_GROUP_BOT_RECV_SCOPE_CHANGE:
        op = _s(body.get("op_member_openid"))
        new = _s(body.get("recv_msg_setting"))
        old = _s(body.get("previous_recv_msg_setting"))
        text = (f"[System 机器人接收消息范围变更] "
                f"{_RECV_CN.get(old, old or '?')} → {_RECV_CN.get(new, new or '?')}"
                f"（操作者：{who(op) if op else '系统'}）")
        if new and new != "all":
            text += "\n注意：当前不是「全部消息」——群里不 @ 机器人的消息将收不到，全量桥接能力会失效。"
        return text, True, gid, op or "system", True

    if event_name == EVENT_GROUP_BOT_PROACTIVE_MSG_CHANGE:
        op = _s(body.get("op_member_openid"))
        new = body.get("allow_proactive_msg")
        old = body.get("previous_allow_proactive_msg")
        text = (f"[System 机器人主动消息开关变更] "
                f"{'允许' if old else '禁止'} → {'允许' if new else '禁止'}"
                f"（操作者：{who(op) if op else '系统'}）")
        return text, True, gid, op or "system", True

    if event_name == EVENT_GROUP_ADD_ROBOT:
        op = _s(body.get("op_member_openid"))
        text = f"[System 机器人被 {who(op) if op else '某成员'} 添加到本群]"
        return text, True, gid, op or "system", True

    if event_name == EVENT_GROUP_DEL_ROBOT:
        op = _s(body.get("op_member_openid"))
        text = f"[System 机器人被 {who(op) if op else '某成员'} 移出本群]"
        return text, True, gid, op or "system", True

    if event_name == EVENT_FRIEND_ADD:
        uid = _s(body.get("openid"))
        scene = body.get("scene")
        param = _s(body.get("scene_param"))
        extra = ""
        if scene is not None:
            extra = f"（来源场景 {scene}"
            if param:
                extra += f"，callback_data={param[:40]}"
            extra += "）"
        text = f"[System {who(uid, '')} 添加了机器人好友]{extra}"
        return text, False, uid, uid or "system", True

    if event_name == EVENT_FRIEND_DEL:
        uid = _s(body.get("openid"))
        text = f"[System {who(uid, '')} 删除了机器人好友]"
        return text, False, uid, uid or "system", True

    if event_name in (EVENT_C2C_MSG_RECEIVE, EVENT_C2C_MSG_REJECT):
        uid = _s(body.get("openid"))
        on = event_name == EVENT_C2C_MSG_RECEIVE
        text = (f"[System {who(uid, '')} "
                f"{'开启了' if on else '关闭了'}接收机器人的主动消息]")
        return text, False, uid, uid or "system", False

    if event_name == EVENT_SUBSCRIBE_MESSAGE_STATUS:
        results = body.get("result")
        parts = []
        if isinstance(results, list):
            for item in results:
                if not isinstance(item, dict):
                    continue
                tpl = item.get("custom_template_id") or item.get("template_id")
                op = item.get("op")
                state = "允许订阅" if op == 1 else ("拒绝订阅" if op == 2 else f"op={op}")
                sid = _s(item.get("subscribe_id"))
                parts.append(f"模板 {tpl} {state}" + (f"（subscribe_id={sid}）" if sid else ""))
        detail = "；".join(parts) if parts else "（未提供明细）"
        gid2 = _s(body.get("group_openid"))
        uid = _s(body.get("openid"))
        if gid2:
            text = f"[System 订阅消息授权状态变更] {detail}（群 {gid2}）"
            return text, True, gid2, "system", False
        text = f"[System 订阅消息授权状态变更] {detail}"
        return text, False, uid, uid or "system", False

    return None
