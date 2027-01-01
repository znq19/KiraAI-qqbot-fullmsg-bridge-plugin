"""KiraAI 3.x 专属的增量增强（不重复造核心已有的事件）。

3.x 已把"全量群消息 / 真昵称 / @ 解析 / 引用收发 / 去重 / 富内容归一化"全做完，
这里只做核心没做的部分，且都在事件发布前的一瞬间完成：

1. **群名**：核心写 ``group_name=openid``；这里命中缓存就换成中文名（miss 时立刻
   排队补拉，非阻塞），并把 ``session.session_title`` 同步改掉。
2. **引用机器人自己发的消息 = 被唤醒**（3.x 原判据只认内存里发过的消息）。
3. **私聊昵称**：核心 ``parser.nickname()`` 只读 ``author.username``，取不到就退回
   openid；这里在事件没带名字时查通讯录（只存 username）。
4. **戳一戳（message_type=104）**：把官方 nudge 原地转成 OneBot 同款 notice；
   若核心已原生处理（事件已是 notice，如 PR #602）→ **不转换、不重发**，只做
   同事件增强（OneBot 兼容 raw / 真实 action / group_nickname / bot 过滤）。
5. **群昵称**：把 ``author.member_nickname`` 填进 ``sender.group_nickname``
   （独立字段，绝不覆盖 ``nickname``）。
6. **被动回复窗口**：官方已 60 分钟 / 管理员 50 次；核心还是 300 秒 / 5 次 ——
   仅在核心仍是旧值时打补丁（自检让位）。

所有状态按适配器隔离（多官 bot 部署不会串号）；所有补丁可逆。
"""

from __future__ import annotations

import contextvars
import inspect
import time
from typing import Any

from nudge import (
    RESULT_CONVERTED,
    RESULT_DROP,
    RESULT_NATIVE,
    RESULT_SKIP,
    apply_nudge_event,
    parse_nudge,
)

_PUBLISH_MARK = "_kira_bridge_publish"
_QUOTE_MARK = "_kira_bridge_selfquote"
_HANDLE_MARK = "_kira_bridge_handle"
_NICK_MARK = "_kira_bridge_nickname"
_REPLY_MARK = "_kira_bridge_reply_window"

#: 当前正在处理的原始入站消息（供 publish 包装器读 nudge / member_nickname）
_PENDING_MSG: "contextvars.ContextVar[dict | None]" = contextvars.ContextVar(
    "qqbot_bridge_pending_msg", default=None)


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _guess_event_name(message: Any, is_group: bool, force_mention: bool) -> str:
    if not is_group:
        return "c2c_message_create"
    return "group_at_message_create" if force_mention else "group_message_create"


class V3Enhancer:
    """3.x 下的增量补丁（幂等、可还原、按适配器隔离状态）。"""

    def __init__(self, plugin: Any, logger: Any):
        self.plugin = plugin
        self.logger = logger
        self._patched: dict = {}      # name -> state dict
        self._logged = {
            "group": False, "quote": False, "nudge_native": False,
            "reply_window": False, "group_fetch": False,
        }

    # ------------------------------------------------------------------ #
    def install(self, adapter: Any, name: str, profile: Any) -> bool:
        im = profile.im_capability
        if im is None:
            return False
        enhancer = self
        state = self._patched.get(name)
        if state is not None and state.get("adapter") is adapter:
            return False
        if state is not None:
            self.restore(name)

        adapter_name = str(getattr(getattr(adapter, "info", None), "name", "") or name)
        self._adapter = adapter
        self._im = im
        self._adapter_name = adapter_name
        st: dict = {
            "adapter": adapter,
            "im": im,
            "adapter_name": adapter_name,
            "name": name,
        }

        # ---- ① publish：群名 / 群昵称 / 戳一戳 ----
        original_publish = getattr(adapter, "publish", None)
        if callable(original_publish) and not getattr(original_publish, _PUBLISH_MARK, False):
            def publish(event, _orig=original_publish, _st=st):
                try:
                    enhancer._fill_group_name(_st, event)
                except Exception:
                    pass
                try:
                    enhancer._fill_group_nickname(event)
                except Exception:
                    pass
                drop = False
                try:
                    drop = enhancer._apply_nudge(_st, event) == RESULT_DROP
                except Exception:
                    drop = False
                if drop:
                    return None
                return _orig(event)

            setattr(publish, _PUBLISH_MARK, True)
            adapter.publish = publish
            st["publish"] = publish
        else:
            st["publish"] = original_publish

        # ---- ② _is_self_quote：引用机器人 = 被唤醒（重启后仍成立）----
        original_quote = getattr(im, "_is_self_quote", None)
        if callable(original_quote) and not getattr(original_quote, _QUOTE_MARK, False):
            def is_self_quote(message, is_group, target_id, _orig=original_quote, _st=st):
                try:
                    if _orig(message, is_group, target_id):
                        return True
                except Exception:
                    return False
                try:
                    result = enhancer._quoted_is_self(_st, message, is_group, target_id)
                    if result and not enhancer._logged["quote"]:
                        enhancer._logged["quote"] = True
                        enhancer.logger.info(
                            "[QQBOT-BRIDGE] 已补上「引用机器人的消息 = 被唤醒」的持久判据"
                            "（KiraAI 3.0 原判据只认内存里发过的消息，重启后失效）"
                        )
                    return result
                except Exception:
                    return False

            setattr(is_self_quote, _QUOTE_MARK, True)
            im._is_self_quote = is_self_quote
            st["quote"] = is_self_quote
        else:
            st["quote"] = original_quote

        # ---- ③ _handle_message：旁听（学昵称 / 记 nudge / 群友互戳 env）----
        original_handle = getattr(im, "_handle_message", None)
        if callable(original_handle) and not getattr(original_handle, _HANDLE_MARK, False):
            async def handle(message, is_group, force_mention, *args,
                             _orig=original_handle, _st=st, **kwargs):
                # ★ 签名原样透传（核心给 _handle_message 加参数也不会炸）
                info = None
                # 先做极便宜的 104 判断（普通消息在此返回，零额外开销）
                if (getattr(enhancer.plugin, "nudge_enabled", True)
                        and _field(message, "message_type") in (104, "104")):
                    try:
                        self_ids = enhancer._self_ids(_st, message, is_group)
                        info = parse_nudge(message, is_group, self_ids)
                    except Exception:
                        info = None
                token = _PENDING_MSG.set({
                    "message": message,
                    "nudge": info,
                    "is_group": bool(is_group),
                    "event_name": _guess_event_name(message, is_group, bool(force_mention)),
                })
                try:
                    try:
                        enhancer._learn_nickname(_st, message, is_group)
                    except Exception:
                        pass
                    if not is_group:
                        try:
                            _au = _field(message, "author") or {}
                            _uid = str(_field(_au, "user_openid") or _field(_au, "id") or "")
                            if _uid:
                                enhancer.plugin._note_inbound_dm(_uid)
                            # ★ 单聊事件没带 username（旧版/异常）→ 先用官方用户资料接口
                            #   补一次最新昵称（节流），再交给核心构造事件（核心读通讯录）
                            _raw_n = _field(_au, "username")
                            if (_uid and not info
                                    and not (isinstance(_raw_n, str) and _raw_n.strip())):
                                await enhancer._refresh_missing_dm_name(_st, _uid)
                        except Exception:
                            pass
                    # C2C 戳一戳不踢「输入中」（它不是"用户在打字"）
                    try:
                        if not is_group and not info:
                            enhancer._typing_early(_st, message)
                    except Exception:
                        pass
                    # 群友互戳：在核心之前收集（原生可能直接丢弃该事件）
                    # 仅 env 模式收集（context/notice 模式会自己投递消息，避免重复）
                    try:
                        if (info and not info.get("to_self") and not info.get("bot_sender")
                                and str(getattr(enhancer.plugin, "nudge_others_mode",
                                                "env") or "env").lower() == "env"):
                            enhancer._collect_others_nudge(_st, message, info, is_group)
                    except Exception:
                        pass
                    return await _orig(message, is_group, force_mention, *args, **kwargs)
                finally:
                    try:
                        _PENDING_MSG.reset(token)
                    except Exception:
                        pass

            setattr(handle, _HANDLE_MARK, True)
            im._handle_message = handle
            st["handle"] = handle
        else:
            st["handle"] = original_handle

        # ---- ④ parser.nickname：私聊显示真昵称 ----
        parser = getattr(im, "_parser", None)
        original_nick = getattr(parser, "nickname", None) if parser is not None else None
        if (parser is not None and callable(original_nick)
                and not getattr(original_nick, _NICK_MARK, False)):
            def nickname(is_group, target_id, author, user_id, _orig=original_nick, _st=st):
                try:
                    raw = _field(author, "username")
                    if not (isinstance(raw, str) and raw.strip()):
                        store = getattr(enhancer.plugin, "identities", None)
                        if store is not None:
                            learned = store.lookup(_st["adapter_name"], str(user_id or ""))
                            if learned and str(learned).strip() != str(user_id):
                                if not enhancer._logged.get("nick_display"):
                                    enhancer._logged["nick_display"] = True
                                    enhancer.logger.info(
                                        "[QQBOT-BRIDGE] 私聊昵称已恢复真名（%s）："
                                        "QQ 单聊事件的 author.username 为空时，"
                                        "改用通讯录里同一 openid 在群里学到过的昵称",
                                        learned,
                                    )
                                return _orig(is_group, target_id,
                                             {"username": learned}, user_id)
                except Exception:
                    pass
                return _orig(is_group, target_id, author, user_id)

            setattr(nickname, _NICK_MARK, True)
            try:
                parser.nickname = nickname
                st["nick"] = nickname
                st["parser"] = parser
            except Exception:
                st["nick"] = None
                st["parser"] = None
        else:
            st["nick"] = None
            st["parser"] = parser

        # ---- ⑤ 被动回复窗口对齐（60 分钟 / 管理员 50 次；自检让位）----
        if getattr(self.plugin, "reply_window_align", True):
            try:
                self._install_reply_window(st)
            except Exception as exc:
                self.logger.debug("[QQBOT-BRIDGE] 被动回复窗口补丁安装失败（忽略）: %s", exc)

        self._patched[name] = st
        return True

    def restore(self, name: str) -> int:
        st = self._patched.pop(name, None)
        if not st:
            return 0
        count = 0
        adapter = st.get("adapter")
        im = st.get("im")
        pub = st.get("publish")
        if adapter is not None and pub is not None and getattr(adapter, "publish", None) is pub:
            try:
                del adapter.publish
                count += 1
            except Exception:
                pass
        quote = st.get("quote")
        if im is not None and quote is not None and getattr(im, "_is_self_quote", None) is quote:
            try:
                del im._is_self_quote
                count += 1
            except Exception:
                pass
        handle = st.get("handle")
        if im is not None and handle is not None and getattr(im, "_handle_message", None) is handle:
            try:
                del im._handle_message
                count += 1
            except Exception:
                pass
        parser = st.get("parser")
        nick = st.get("nick")
        if parser is not None and nick is not None and getattr(parser, "nickname", None) is nick:
            try:
                del parser.nickname
                count += 1
            except Exception:
                pass
        rw = st.get("reply_valid")
        if im is not None and rw is not None and getattr(im, "_reply_is_valid", None) is rw:
            try:
                del im._reply_is_valid
                count += 1
            except Exception:
                pass
        self._logged["quote"] = False
        return count

    def installed(self, name: str) -> bool:
        return name in self._patched

    # ------------------------------------------------------------------ #
    # 群名 / 群昵称
    # ------------------------------------------------------------------ #
    def _state_default(self, st):
        if isinstance(st, dict) and "adapter_name" in st:
            return st
        for state in self._patched.values():
            return state
        return {"adapter": getattr(self, "_adapter", None), "im": None,
                "adapter_name": str(getattr(self, "_adapter_name", "") or ""),
                "name": ""}

    def _fill_group_name(self, st, event: Any = None) -> bool:
        """命中缓存就改；miss 时排队补拉（非阻塞、自带限速/去重）。"""
        if event is None:
            event = st
            st = self._state_default(st)
        msg = getattr(event, "message", None)
        group = getattr(msg, "group", None)
        if group is None:
            return False
        gid = str(getattr(group, "group_id", "") or "")
        if not gid:
            return False
        adapter_name = str(getattr(getattr(event, "adapter", None), "name", "")
                           or st.get("adapter_name") or "")
        name = self.plugin.group_names.lookup(adapter_name, gid)
        try:
            _stale = bool(name) and self.plugin.group_names.is_stale(adapter_name, gid)
        except Exception:
            _stale = False
        if not name or _stale:
            # ★ 2026-12-31：miss 时立刻排队补拉（对齐 2.x _group_name_for）——
            #   原来只靠 15s 巡检，新群第一条消息可能显示 openid 最多 15 秒。
            # ★ 2026-01-01：名字超 TTL（群改名）也在这里后台刷新一次（显示先用旧名）。
            try:
                if getattr(self.plugin, "group_name_enabled", True):
                    adapter = st.get("adapter")
                    client = adapter.get_client() if adapter is not None else None
                    if self.plugin.group_names.schedule_fetch(
                            adapter, adapter_name, gid, client, self.logger):
                        if not self._logged["group_fetch"]:
                            self._logged["group_fetch"] = True
                            self.logger.info(
                                "[QQBOT-BRIDGE] 新群首条消息：已立刻排队补拉群名"
                                "（之前要等 15s 巡检）")
            except Exception:
                pass
            if not name:
                return False
        if getattr(group, "group_name", None) != name:
            group.group_name = name
        session = getattr(event, "session", None)
        if session is not None:
            try:
                session.session_title = name
            except Exception:
                pass
        if not self._logged["group"]:
            self._logged["group"] = True
            self.logger.info(
                "[QQBOT-BRIDGE] 已在 3.0 上把会话标题换成中文群名：%s → %r",
                gid[:12] + "…", name,
            )
        return True

    def _fill_group_nickname(self, event: Any) -> bool:
        """把原始消息里的 member_nickname 填进 sender.group_nickname（独立字段）。"""
        pending = _PENDING_MSG.get()
        if not isinstance(pending, dict):
            return False
        body = pending.get("message")
        if not isinstance(body, dict) or not pending.get("is_group"):
            return False
        msg = getattr(event, "message", None)
        sender = getattr(msg, "sender", None) if msg is not None else None
        if sender is None:
            return False
        if getattr(sender, "group_nickname", None):
            return False
        author = _field(body, "author")
        card = _field(author, "member_nickname")
        if isinstance(card, str) and card.strip():
            try:
                sender.group_nickname = card.strip()
                return True
            except Exception:
                return False
        return False

    # ------------------------------------------------------------------ #
    # 戳一戳
    # ------------------------------------------------------------------ #
    def _apply_nudge(self, st: dict, event: Any) -> str:
        pending = _PENDING_MSG.get()
        if not isinstance(pending, dict):
            return RESULT_SKIP
        info = pending.get("nudge")
        if not isinstance(info, dict):
            return RESULT_SKIP
        plugin = self.plugin
        try:
            from core.chat.message_elements import Text as _Text
        except Exception:
            _Text = None
        name_lookup = None
        try:
            store = getattr(plugin, "identities", None)
            if store is not None:
                name_lookup = store.lookup_any
        except Exception:
            name_lookup = None
        result = apply_nudge_event(
            event, info,
            onebot_raw=bool(getattr(plugin, "nudge_onebot_raw", True)),
            text_style=str(getattr(plugin, "nudge_text_style", "onebot") or "onebot"),
            prefer_real_action=bool(getattr(plugin, "nudge_prefer_real_action", True)),
            others_mode=str(getattr(plugin, "nudge_others_mode", "env") or "env"),
            ignore_bots=bool(getattr(plugin, "nudge_bot_sender_ignore", True)),
            name_lookup=name_lookup,
            Text=_Text,
            event_name=str(pending.get("event_name") or ""),
            self_id=self._self_id_str(st, event),
            body=pending.get("message") if isinstance(pending.get("message"), dict) else None,
        )
        if result == RESULT_NATIVE and not self._logged["nudge_native"]:
            self._logged["nudge_native"] = True
            self.logger.info(
                "[QQBOT-BRIDGE] 检测到核心已原生处理戳一戳（事件已是 notice）——"
                "桥接不重复转换、不重发，只做同事件增强（raw/真实 action/群昵称/过滤）")
        # ★ 戳一戳触发的这一轮：记下"该群刚被戳"（回复可按配置不挂引用锚点，避免 QQ 自动 @）
        try:
            if (result in (RESULT_CONVERTED, RESULT_NATIVE)
                    and info.get("to_self") and info.get("is_group")):
                gid = str(info.get("group_id") or "")
                if not gid and isinstance(pending.get("message"), dict):
                    gid = str(pending["message"].get("group_openid") or "")
                if gid:
                    plugin._note_poke_turn(str(st.get("adapter_name") or ""), gid)
        except Exception:
            pass
        return result

    def _self_id_str(self, st: dict, event: Any) -> str:
        msg = getattr(event, "message", None)
        sid = str(getattr(msg, "self_id", "") or "")
        if sid:
            return sid
        return str(getattr(st.get("adapter"), "app_id", "") or "")

    def _self_ids(self, st: dict, message: Any, is_group: bool) -> set:
        ids: set = set()
        plugin = self.plugin
        try:
            author = _field(message, "author")
            target = ""
            if is_group:
                target = str(_field(message, "group_openid", "") or "")
            else:
                target = str(_field(author, "user_openid") or _field(author, "id") or "")
            if target:
                ids |= {str(x) for x in plugin.self_ids_for(target, st["adapter_name"]) if x}
        except Exception:
            pass
        try:
            adapter = st.get("adapter")
            robot = getattr(adapter, "client", None)
            if robot is not None:
                rid, _name = None, None
                try:
                    from qqbot_bridge import collect_self_identity as _csi
                    rid, _name = _csi(robot)
                except Exception:
                    rid = None
                if rid:
                    ids.add(str(rid))
        except Exception:
            pass
        return ids

    def _collect_others_nudge(self, st: dict, message: Any, info: dict, is_group: bool) -> None:
        plugin = self.plugin
        try:
            gid = str(info.get("group_id") or _field(message, "group_openid", "") or "")
            sid = f"{st['adapter_name']}:gm:{gid}" if is_group else ""
            if not sid:
                return
            store = getattr(plugin, "nudge_env", None)
            if store is None:
                return
            if store.add(sid, info):
                if not getattr(plugin, "_nudge_env_logged", False):
                    plugin._nudge_env_logged = True
                    self.logger.info(
                        "[QQBOT-BRIDGE] 收到群友互戳（to 非自己）：已收集进「群动态」摘要"
                        "（不唤醒；下次进 LLM 时以非持久提示注入）")
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    def _typing_early(self, st, message: Any = None) -> None:
        if message is None:
            message = st
            st = self._state_default(st)
        plugin = self.plugin
        adapter = st.get("adapter") if isinstance(st, dict) else getattr(self, "_adapter", None)
        if plugin is None or adapter is None:
            return
        author = _field(message, "author")
        uid = str(_field(author, "user_openid") or _field(author, "id") or "")
        if not uid:
            return
        plugin._typing_kick(adapter, uid, source="ingest")

    async def _refresh_missing_dm_name(self, st: dict, uid: str) -> None:
        """单聊缺 username 时：用官方用户资料接口（10 QPS）补一次最新昵称（节流）。

        失败静默；成功写入通讯录 ⇒ 核心随后的 `parser.nickname()` 就能读到最新名字。
        """
        try:
            plugin = self.plugin
            adapter = st.get("adapter")
            client = adapter.get_client() if adapter is not None else None
            if client is None or not uid:
                return
            key = (st.get("adapter_name", ""), str(uid))
            now = time.monotonic()
            last = float(getattr(plugin, "_name_refresh_at", {}).get(key, 0.0) or 0.0)
            throttle = float(getattr(plugin, "name_refresh_seconds", 60.0) or 0.0)
            if throttle > 0 and (now - last) < throttle:
                return
            try:
                plugin._name_refresh_at[key] = now
                while len(plugin._name_refresh_at) > 2048:
                    plugin._name_refresh_at.pop(next(iter(plugin._name_refresh_at)))
            except Exception:
                pass
            name = await plugin._fetch_user_name(client, str(uid), timeout=0.8)
            if name:
                plugin.identities.remember(st.get("adapter_name", ""), "dm", str(uid), name)
        except Exception:
            pass

    def _learn_nickname(self, st, message: Any = None, is_group: bool = True) -> None:
        """从原始 payload 里学 **username**（绝不学 member_nickname）。"""
        if message is None:
            message = st
            st = self._state_default(st)
        store = getattr(self.plugin, "identities", None)
        if store is None:
            return
        adapter_name = st["adapter_name"]
        scope = ""
        if is_group:
            scope = str(_field(message, "group_openid", "") or "")

        def _remember(uid: Any, name: Any) -> bool:
            if not uid or not isinstance(name, str) or not name.strip():
                return False
            name = name.strip()
            if name == str(uid):
                return False
            return bool(store.remember(adapter_name, scope, str(uid), name))

        learned = 0
        try:
            author = _field(message, "author")
            if author is not None:
                uid = (_field(author, "member_openid") or _field(author, "user_openid")
                       or _field(author, "id"))
                learned += 1 if _remember(uid, _field(author, "username")) else 0
            nudge = _field(message, "nudge")
            if isinstance(nudge, dict):
                src = nudge.get("from")
                if isinstance(src, dict):
                    uid = src.get("member_openid") or src.get("user_openid") or src.get("id")
                    learned += 1 if _remember(uid, src.get("username")) else 0
            mentions = _field(message, "mentions", [])
            if isinstance(mentions, list):
                for item in mentions:
                    if _field(item, "is_you") is True:
                        self._learn_self(st, item, message, is_group)
                        continue
                    uid = (_field(item, "member_openid") or _field(item, "user_openid")
                           or _field(item, "id"))
                    learned += 1 if _remember(uid, _field(item, "username")) else 0
            elements = _field(message, "msg_elements", [])
            if isinstance(elements, list):
                for elem in elements:
                    quoted = _field(elem, "author")
                    if quoted is None:
                        continue
                    uid = (_field(quoted, "member_openid")
                           or _field(quoted, "user_openid") or _field(quoted, "id"))
                    learned += 1 if _remember(uid, _field(quoted, "username")) else 0
        except Exception:
            pass

        if learned and not self._logged.get("nick"):
            self._logged["nick"] = True
            self.logger.info(
                "[QQBOT-BRIDGE] 已补上跨场景昵称共享：群里的真昵称会带给私聊"
                "（KiraAI 3.0 原实现只认 author.username，私聊为空时显示 hex）"
            )

    def _learn_self(self, st: dict, item: Any, message: Any, is_group: bool) -> None:
        """Remember the bot's own openids/name from an is_you mention."""
        try:
            ids = [
                str(item.get(key))
                for key in ("id", "member_openid", "user_openid")
                if item.get(key)
            ]
            name = str(_field(item, "username") or "").strip() or None
            target = str(_field(message, "group_openid", "") or "") if is_group else ""
            if not target:
                author = _field(message, "author") or {}
                target = str(_field(author, "user_openid") or _field(author, "id") or "")
            if not target:
                return
            self.plugin.remember_self_identity(
                target,
                openid=ids[0] if ids else None,
                name=name,
                ids=ids,
                adapter_name=st["adapter_name"],
            )
            self.plugin.remember_robot_name(st["adapter_name"], name)
            store = getattr(self.plugin, "identities", None)
            if store is not None:
                for uid in ids:
                    try:
                        store.mark_self(st["adapter_name"], uid)
                    except Exception:
                        pass
                if name and ids:
                    try:
                        store.remember(st["adapter_name"], "self", ids[0], name)
                    except Exception:
                        pass
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # 引用自判据（保持原逻辑，改成按 state）
    # ------------------------------------------------------------------ #
    def _quoted_is_self(self, st, message: Any = None, is_group: bool = True,
                        target_id: str = "") -> bool:
        if message is None:
            message = st
            st = self._state_default(st)
        try:
            mtype = int(_field(message, "message_type", 0) or 0)
        except (TypeError, ValueError):
            mtype = 0
        if mtype != 103 and not _field(message, "message_reference"):
            return False
        elements = _field(message, "msg_elements", [])
        if not isinstance(elements, list) or not elements:
            return False
        first = elements[0]
        if self._ref_is_ours(st, is_group, target_id, _field(first, "msg_idx")):
            return True
        verdict = self._author_verdict(st, _field(first, "author"), target_id)
        if verdict is not None:
            return verdict
        return False

    def _ref_is_ours(self, st: dict, is_group: bool, target_id: str, ref_idx: Any) -> bool:
        ref = str(ref_idx or "").strip()
        if not ref:
            return False
        adapter = st.get("adapter")
        try:
            if adapter is not None and self.plugin.sent_ref_known(
                    adapter, target_id, is_group, ref):
                return True
        except Exception:
            pass
        im = st.get("im")
        refs = getattr(im, "_message_references", None)
        sent = getattr(im, "_sent_message_ids", None)
        if isinstance(refs, dict) and isinstance(sent, set):
            for (group, target, raw_id), value in refs.items():
                if group == is_group and target == target_id and value == ref:
                    return (group, target, raw_id) in sent
        return False

    def _author_verdict(self, st: dict, author: Any, target_id: str) -> bool | None:
        if not isinstance(author, dict):
            return None
        oid = str(
            author.get("id")
            or author.get("member_openid")
            or author.get("user_openid")
            or ""
        )
        name = str(author.get("username") or "").strip()
        is_bot = author.get("bot")
        self_ids = self.plugin.self_ids_for(target_id, st["adapter_name"])
        self_names = self.plugin.self_names_for(target_id, st["adapter_name"])

        if oid and self_ids:
            return oid in self_ids
        if is_bot is True:
            if name and self_names:
                return name in self_names
            return False
        if is_bot is False:
            return bool(name and self_names and name in self_names)
        if name and self_names and name in self_names:
            return True
        return None

    # ------------------------------------------------------------------ #
    # 被动回复窗口：官方 60 分钟 / 5 次（管理员 50 次）
    # ------------------------------------------------------------------ #
    def _install_reply_window(self, st: dict) -> None:
        im = st.get("im")
        orig = getattr(im, "_reply_is_valid", None)
        if not callable(orig) or getattr(orig, _REPLY_MARK, False):
            return
        try:
            src = inspect.getsource(orig)
        except Exception:
            src = ""
        # 自检让位：核心已改（不再出现旧的 300 秒常量）→ 不碰
        if src and "300" not in src:
            return
        plugin = self.plugin
        adapter_name = st["adapter_name"]

        def _reply_is_valid(is_group, target_id, message_id, _orig=orig):
            try:
                if not is_group:
                    return _orig(is_group, target_id, message_id)
                key = (is_group, target_id, message_id)
                received_at = getattr(im, "_reply_received_at", {}).get(key)
                seqs = getattr(im, "_reply_msg_seqs", {})
                role = ""
                try:
                    role = plugin.group_role_for(adapter_name, str(target_id))
                except Exception:
                    role = ""
                max_replies = 50 if role in ("admin", "owner") else 5
                max_age = 3600.0
                return ((received_at is None or time.monotonic() - received_at < max_age)
                        and seqs.get(key, 0) < max_replies)
            except Exception:
                return _orig(is_group, target_id, message_id)

        setattr(_reply_is_valid, _REPLY_MARK, True)
        try:
            im._reply_is_valid = _reply_is_valid
            st["reply_valid"] = _reply_is_valid
            if not self._logged["reply_window"]:
                self._logged["reply_window"] = True
                self.logger.info(
                    "[QQBOT-BRIDGE] 已对齐官方被动回复窗口：群 60 分钟 / 5 次"
                    "（机器人是管理员/群主时 50 次；核心仍是 300 秒/5 次）")
        except Exception:
            st["reply_valid"] = None
