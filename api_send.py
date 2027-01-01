"""发送层解耦（api 层补丁）—— markdown / keyboard / 引用 / @ 的唯一注入点。

为什么必须从 `adapter._send_message` 挪到这里
-------------------------------------------
* **2.x**：框架调 `adapter.send_group_message()` → `adapter._send_message()` → `client.api.post_group_message()`。
* **3.0**：框架调 `adapter.send_group_message()` → `capability.send_group_message()` →
  `capability._send_message()` → `client.api.post_group_message()`。

`adapter._send_message` 在 3.0 上**根本不存在**（实测：`callable=True` 在 2.x、`False` 在 3.0），
所以挂在那一层的补丁在 3.0 上会**整条提前 return**，主动兜底 / 引用注入 / @markdown 全部失效。

而 `client.api.post_group_message` **两版结构完全一致**，且 botpy 用
``payload = locals()`` 组装请求体 —— 多传一个 kwarg 就会进 JSON（已实测）。
⇒ 把补丁挂在这里，代码只写一份，两边都生效。

补丁职责（按优先级）
------------------
1. **markdown**：正文里出现 `<markdown>`（由 rich_content 提取）→ `msg_type=2` + `markdown.content`；
   失败按错误码白名单退回纯文本（剥掉标记）。
2. **keyboard**：把 `keyboard` kwarg 塞进去（官方 `keyboard` 字段）。
3. **引用**：`message_reference`（contextvar 传入的 REFIDX）。
4. **@ 自动转 md**：正文含平台 @ 标记时按 markdown 发（2.x 原有行为，保留）。
5. **记录自己发的消息的 ref_idx**：以后才能引用自己。

作用域保护
--------
`BotAPI` 上没有反指 client 的引用，所以用 `id(api)` 建白名单，
只对**我们登记过的** QQ 官方 client 的 api 生效，避免误伤同进程里的其它 botpy 客户端。
"""

from __future__ import annotations

import contextvars
from typing import Any, Optional

#: 这一次发送要引用哪条消息（REFIDX）。用 contextvar 传给 api 层包装，
#: 避免为了注入 message_reference 去复制一遍适配器的发送逻辑。
QUOTE_REF: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "qqbot_bridge_quote_ref", default=None)

#: 这一次发送的 markdown / keyboard（同样用 contextvar，逐条传递，互不串味）
PENDING_MD: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "qqbot_bridge_pending_md", default=None)
#: 这一条消息的**按钮策略声明**（从 `<keyboard>` 属性 / JSON 的 kirai 解析得到）。
#  用 contextvar 传递而不是塞进键盘载荷 —— 载荷必须**只有官方字段**
#  （任何路径（含第三方插件的"抢先发"）拿到的载荷都得是干净的）。
PENDING_KB_SPEC: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "qqbot_bridge_kb_spec", default=None)

PENDING_KB: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "qqbot_bridge_pending_kb", default=None)

#: 图文卡片（msg_type=8 / type=tuwen）
PENDING_CARD: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "qqbot_bridge_pending_card", default=None)
#: 单聊自动建议（suggest_prompt）
PENDING_SUGGEST: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar(
    "qqbot_bridge_pending_suggest", default=None)

#: markdown 被拒时的错误码（= 可以安全退回纯文本的信号）。
#: 只有这些码才回退 —— 其它异常必须原样抛出，否则会吞掉真问题。
MD_REJECT_CODES = ("304036", "40034127", "40034011", "40034008", "40034009",
                   "40034124", "40034010", "22006", "340069")


def looks_like_md_reject(exc: Any) -> bool:
    text = str(exc)
    if any(code in text for code in MD_REJECT_CODES):
        return True
    # 没有错误码、只有平台原文的场合（如 "markdown not allowed"）
    low = text.lower()
    if "markdown" in low and any(w in low for w in (
            "not allowed", "no permission", "permission denied", "not support",
            "unsupported", "无权限", "不支持")):
        return True
    return False


class ApiSendPatcher:
    """把发送增强挂到 `client.api.post_group_message` / `post_c2c_message` 上。"""

    #: 只对我们登记过的 api 生效（id 白名单）
    _OWNED: set = set()

    def __init__(self, plugin: Any, logger: Any):
        self.plugin = plugin
        self.logger = logger
        self._originals: dict = {}      # name -> [(api, method_name, orig)]
        self._flags: dict = {}          # name -> dict（一次性日志标记）

    # ------------------------------------------------------------------ #
    def install(self, adapter: Any, name: str, client: Any) -> bool:
        """安装补丁（幂等）。返回是否新装上了。

        行为开关（markdown / 键盘 / 引用 / @自动转md）统一由插件实例上的
        配置决定 —— 见 `_send`，**不接受 per-install 参数**，避免"装了一套行为、
        跑的时候又按另一套行为"的双份配置漂移。
        """
        api = getattr(client, "api", None)
        if api is None:
            return False
        self._OWNED.add(id(api))

        patched = self._originals.setdefault(name, [])
        flags = self._flags.setdefault(name, {})
        installed = False

        originals = self._originals_of(api)
        for method_name, is_group in (("post_group_message", True),
                                      ("post_c2c_message", False)):
            current = getattr(api, method_name, None)
            if not callable(current):
                continue
            if getattr(current, "_kira_bridge_send", False):
                # 已有我们（或旧实例）的补丁 —— 取回真正的原始实现
                orig = originals.get(method_name) or getattr(current, "_kira_bridge_orig", None)
                if not callable(orig):
                    continue
            else:
                orig = current
            originals[method_name] = orig

            bridge = self

            async def _patched(*args, _orig=orig, _is_group=is_group, _flags=flags,
                               _api=api, _cli=client, **kwargs):
                # 作用域保护：只对我们**当前登记**的 api 生效。
                # 还原（restore）会把 id 从白名单摘掉 —— 之后即使函数引用还残留在
                # 某个对象上（热重载/多实例），也只会原样透传，绝不误伤别的 botpy 客户端。
                if not bridge.owns(_api):
                    return await _orig(*args, **kwargs)
                return await bridge._send(adapter, _orig, _is_group, _flags,
                                          *args, _client=_cli, **kwargs)

            setattr(_patched, "_kira_bridge_send", True)
            setattr(_patched, "_kira_bridge_orig", orig)
            setattr(api, method_name, _patched)
            patched.append((api, method_name, orig))
            installed = True
        return installed

    @staticmethod
    def _originals_of(api: Any) -> dict:
        originals = getattr(api, "_qqbot_bridge_api_orig", None)
        if not isinstance(originals, dict):
            originals = {}
            try:
                api._qqbot_bridge_api_orig = originals
            except Exception:
                pass
        return originals

    def restore(self, name: str) -> int:
        """还原某适配器的全部 api 补丁。"""
        count = 0
        for api, method_name, orig in self._originals.pop(name, []):
            try:
                setattr(api, method_name, orig)
                self._OWNED.discard(id(api))
                count += 1
            except Exception:
                pass
        self._flags.pop(name, None)
        return count

    def owns(self, api: Any) -> bool:
        return id(api) in self._OWNED

    # ------------------------------------------------------------------ #
    # ------------------------------------------------------------------ #
    async def _fix_md_images(self, md_text: str, flags: dict, client: Any,
                             target_id: str, is_group: bool) -> str:
        """把 md 里的图片地址换成 QQ 能真正下载到的公网地址（**不改 md 结构**）。

        * 本地路径 → 走官方「分片上传」拿 `raw_url`（COS 预签名 GET URL）；
        * 公网 URL → 验真（跟随跳转 / 查 Content-Type），
          不是可下载的图片就**原样保留**并告警（不静默改动用户内容）。

        任何失败都**原样返回**，绝不因为图片转存失败而丢掉整条消息。
        """
        if not md_text or "![" not in md_text:
            return md_text
        try:
            from md_media import fix_markdown_images
            out = await fix_markdown_images(
                md_text,
                client=client,
                target_id=str(target_id),
                is_group=is_group,
                logger=self.logger,
            )
            if out != md_text and not flags.get("md_img_logged"):
                flags["md_img_logged"] = True
                self.logger.info(
                    "[QQBOT-BRIDGE] markdown 内图片已换成公网可访问地址"
                    "（QQ 只认公网 URL，本地路径会退化成 alt 文字）"
                )
            # ★ 诊断：把**最终要发出去的 markdown** 原样记一条（图片相关时才记）。
            #   线上排查图片问题时，"我们到底发了什么"是最关键的信息，
            #   而之前日志里完全没有 —— 只能靠猜（2026-10-08 教训）。
            if "![" in out and not flags.get("md_final_logged"):
                flags["md_final_logged"] = True
                self.logger.info(
                    "[QQBOT-BRIDGE] 本条 markdown 实际内容（含图片地址）：\n%s", out)
            return out
        except Exception as exc:
            self.logger.debug("[QQBOT-BRIDGE] markdown 图片处理失败（原样发送）: %s", exc)
            return md_text

    @staticmethod
    def _target_of(args: tuple, kwargs: dict, is_group: bool) -> str:
        """从 botpy 的调用参数里取出目标 id。

        `post_group_message(group_openid=..., ...)` / `post_c2c_message(openid=..., ...)`，
        也可能按位置传。取不到就返回空串（图片转存会跳过，不影响发送）。
        """
        key = "group_openid" if is_group else "openid"
        v = kwargs.get(key)
        if not v and args:
            v = args[0]
        return str(v or "")

    #: botpy 的 post_*_message 不认识的新字段（必须走 HTTP 直发，不能当 kwargs 传给 botpy）
    _EXTRA_FIELDS = ("card", "suggest_prompt", "is_wakeup")

    async def _raw_post(self, client: Any, is_group: bool, target: str, kwargs: dict):
        """用官方 HTTP 接口直发（payload 含 botpy 不支持的字段时用）。

        botpy 1.2.x 的 `post_group_message/post_c2c_message` 是**显式参数**签名
        （没有 **kwargs，也没有 card/suggest_prompt/is_wakeup）—— 直接传这些关键字
        会抛 TypeError（用户线上实测：`unexpected keyword argument 'card'`）。
        这里按 botpy 自己的 payload 形状（locals() 全字段）拼好，再补上新字段。
        """
        api = getattr(client, "api", None) if client is not None else None
        http = getattr(api, "_http", None) if api is not None else None
        if http is None or not target:
            return None
        try:
            from botpy.http import Route
        except Exception:
            return None
        body = {
            "msg_type": kwargs.get("msg_type", 0),
            "content": kwargs.get("content"),
            "embed": kwargs.get("embed"),
            "ark": kwargs.get("ark"),
            "message_reference": kwargs.get("message_reference"),
            "media": kwargs.get("media"),
            "msg_id": kwargs.get("msg_id"),
            "msg_seq": kwargs.get("msg_seq", 1),
            "event_id": kwargs.get("event_id"),
            "markdown": kwargs.get("markdown"),
            "keyboard": kwargs.get("keyboard"),
        }
        for k in self._EXTRA_FIELDS:
            if k in kwargs:
                body[k] = kwargs[k]
        if is_group:
            body["group_openid"] = target
            route = Route("POST", "/v2/groups/{group_openid}/messages", group_openid=target)
        else:
            body["openid"] = target
            route = Route("POST", "/v2/users/{openid}/messages", openid=target)
        return await http.request(route, json=body)

    async def _send(self, adapter: Any, orig: Any, is_group: bool, flags: dict,
                    *args, _client: Any = None, **kwargs):
        # 作用域由 install 时的白名单（id(api)）保证 —— 补丁只挂在登记过的 api 上。
        # ① 引用（只在有明确引用意图时注入）
        ref = QUOTE_REF.get()
        if ref and not kwargs.get("message_reference"):
            kwargs = dict(kwargs)
            kwargs["message_reference"] = {"message_id": ref}

        # ② 显式 markdown / keyboard / 卡片 / 自动建议（由 rich_content 提取）
        md_text = PENDING_MD.get()
        keyboard = PENDING_KB.get()
        card = PENDING_CARD.get()
        suggest = PENDING_SUGGEST.get()

        # 目标 id + 统一发送入口：含 botpy 不认识的字段（card/suggest_prompt/is_wakeup）
        # 时走 HTTP 直发，其余仍走原来的 botpy 方法（零行为变化）。
        target = self._target_of(args, kwargs, is_group)

        async def _do_send(payload_kwargs):
            if _client is not None and any(k in payload_kwargs for k in self._EXTRA_FIELDS):
                res = await self._raw_post(_client, is_group, target, payload_kwargs)
                if res is not None:
                    return res
            return await orig(*args, **payload_kwargs)

        # ③ 兼容原有行为：正文含 @ 标记 → 自动走 markdown
        auto_md = None
        content = kwargs.get("content")
        if (md_text is None and isinstance(content, str)
                and ("<@" in content or "qqbot-at-user" in content
                     or "qqbot-at-everyone" in content)):
            auto_md = content

        # ③.1 图文卡片（msg_type=8）：独立消息类型，不混 markdown / 键盘
        if isinstance(card, dict) and card.get("content"):
            kwargs = dict(kwargs)
            kwargs.pop("markdown", None)
            kwargs.pop("keyboard", None)
            kwargs["msg_type"] = 8
            kwargs["card"] = card
            kwargs["content"] = None
            if not flags.get("card_logged"):
                flags["card_logged"] = True
                self.logger.info("[QQBOT-BRIDGE] 首次发送图文卡片（<card> 标签生效，msg_type=8）")
            try:
                result = await _do_send(kwargs)
            except Exception as exc:
                _ce = str(exc)
                _transfer_fail = (("转存失败" in _ce) or ("50035007" in _ce)
                                  or ("40034004" in _ce))
                _card_reject = _transfer_fail or any(code in _ce for code in (
                    "304061", "22006", "340069", "304004"))
                # 只有"卡片被平台拒绝"这类明确错误才回退；其它异常（网络超时等）
                # 必须原样抛出 —— 否则可能把"已经发出去但响应失败"的卡片再发一遍纯文本。
                if not _card_reject:
                    raise
                _retried = None
                if _transfer_fail:
                    # 图片转存失败：先试一次"我们自己转存 pic_url"（下载→上传到 QQ 的
                    # COS），成功就用新地址重发卡片（平台拉 QQ 自己的 COS 必然成功）。
                    try:
                        _cc = card.get("content") or {}
                        _pic = str(_cc.get("pic_url") or "").strip()
                        if _pic and _client is not None and target:
                            from md_media import upload_remote_to_public_url
                            _new_pic = await upload_remote_to_public_url(
                                _client, target, is_group, _pic,
                                logger=self.logger, timeout=10.0)
                            if _new_pic:
                                _card2 = dict(card)
                                _cc2 = dict(_cc)
                                _cc2["pic_url"] = _new_pic
                                _card2["content"] = _cc2
                                _kw2 = dict(kwargs)
                                _kw2["card"] = _card2
                                self.logger.info(
                                    "[QQBOT-BRIDGE] 卡片图片转存失败，已改用自己转存的地址重发卡片")
                                _retried = await _do_send(_kw2)
                                card = _card2
                    except Exception as _exc2:
                        self.logger.debug(
                            "[QQBOT-BRIDGE] 卡片图片自行转存失败（走纯文本回退）: %s",
                            str(_exc2)[:120])
                if _retried is not None:
                    result = _retried
                else:
                    # 卡片被拒（如链接/pic 不合法/图片拉不到）→ 退回纯文本 + 链接，绝不丢消息
                    try:
                        cc = card.get("content") or {}
                        fallback_text = "\n".join(
                            str(x) for x in (cc.get("title"), cc.get("description"),
                                             cc.get("url")) if x)
                        fb = dict(kwargs)
                        fb.pop("card", None)
                        fb["msg_type"] = 0
                        fb["content"] = fallback_text or "[card]"
                        self.logger.warning(
                            "[QQBOT-BRIDGE] 图文卡片发送失败（%s），已退回纯文本+链接",
                            _ce[:120])
                        result = await _do_send(fb)
                    except Exception:
                        raise exc
            # 记住自己发的卡片消息（撤回门禁 / 引用识别）
            try:
                sent_id = result.get("id") if isinstance(result, dict) else None
                if sent_id and target:
                    self.plugin.remember_sent_ref(
                        adapter, target, str(sent_id), _extract_ref_idx(result) or "", is_group)
            except Exception:
                pass
            return result

        # ③.2 单聊自动建议（suggest_prompt）：只挂 C2C 文本/Markdown
        if suggest and not is_group and not kwargs.get("media"):
            try:
                clean = [str(x).strip() for x in suggest if str(x).strip()][:3]
                clean = [x for x in clean if len(x) <= 20]
                if clean:
                    kwargs = dict(kwargs)
                    kwargs["suggest_prompt"] = [{"text": x} for x in clean]
                    if not flags.get("suggest_logged"):
                        flags["suggest_logged"] = True
                        self.logger.info(
                            "[QQBOT-BRIDGE] 首次携带自动建议 suggest_prompt（%d 条，仅单聊）",
                            len(clean))
            except Exception:
                pass

        target_md = md_text or auto_md
        _at_mode = getattr(self.plugin, "at_mode", "native")
        _reply_at_mode = getattr(self.plugin, "reply_at_mode", "inherit")
        if _reply_at_mode in ("native", "text") and kwargs.get("message_reference"):
            _at_mode = _reply_at_mode
        if target_md and _at_mode == "text":
            # at_mode=text: never ship native mention markup inside markdown either.
            try:
                from qqbot_bridge import render_plain_at as _render_plain_at

                fixed, changed = _render_plain_at(target_md, self.plugin.at_display_name)
                if changed:
                    target_md = fixed
                    if md_text is not None:
                        md_text = fixed
                    if auto_md is not None:
                        auto_md = fixed
            except Exception as exc:
                self.logger.debug("[QQBOT-BRIDGE] markdown 内 @ 降级失败（原样发送）: %s", exc)
        if target_md:
            # ★★★ 图片修复：markdown 里的图片必须是**公网可访问的地址**，
            #   本地路径（data/temp/x.jpg）QQ 根本下不到 ⇒ 会渲染成 alt 文字
            #   （用户实测：`![香香](data/temp/...)` 显示成「[香香]」）。
            #   这里只替换 `(...)` 里的 URL，**md 结构一字不动**
            #   （标题/列表/引用/链接/代码块全部保留，行数也不变）。
            target_md = await self._fix_md_images(
                target_md, flags, _client, self._target_of(args, kwargs, is_group),
                is_group)

            kwargs = dict(kwargs)
            kwargs["msg_type"] = 2
            kwargs["markdown"] = {"content": target_md}
            kwargs["content"] = None
            # ★★★ markdown 与 message_reference **互斥**（2026-10-09 官方源码定案）
            #
            #   腾讯官方 Node SDK `dist/protocol/api/messages.js`：
            #
            #       if (messageReference && !this.markdownSupport) {
            #           body.message_reference = { message_id: messageReference };
            #       }
            #       ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^ 只有"非 markdown"时才带引用
            #
            #   而 KiraAI 核心**不看 msg_type 一律填 message_reference**
            #   （`im.py`: `reference = self._resolve_reference(...)`；
            #     2.x 适配器同理）⇒ 只要模型同时写了 `<reply>` 和 `<markdown>`，
            #   本条就会带上引用 ⇒ **QQ 里 markdown 渲染不正常（图不显示等）**。
            #   用户实测：同样内容**不带 reply 就一切正常** ✓
            #
            #   ⇒ 发 markdown 时**丢掉 message_reference**（保留 msg_id：
            #     仍是被动回复，配额/时效完全不变），行为与官方 SDK 一致。
            if self.plugin.md_drop_reference and kwargs.get("message_reference"):
                dropped = kwargs.pop("message_reference", None)
                if not flags.get("md_ref_dropped_logged"):
                    flags["md_ref_dropped_logged"] = True
                    self.logger.info(
                        "[QQBOT-BRIDGE] 本条是 markdown，已**去掉引用**（message_reference=%s）——"
                        "官方 Node SDK 明确让两者互斥（markdown 时绝不带引用），"
                        "实测带引用会让 QQ 的 md 渲染不正常（图片不显示）。"
                        "被动回复锚点 msg_id 保留，配额与时效不受影响",
                        str(dropped)[:60],
                    )
            if auto_md and not flags.get("at_md_logged"):
                flags["at_md_logged"] = True
                self.logger.info(
                    "[QQBOT-BRIDGE] 正文含 @ 标记 → 本条改按 markdown 发送"
                    "（纯文本消息没有 @ 能力，会被显示成文本）"
                )
            elif md_text and not flags.get("md_logged"):
                flags["md_logged"] = True
                self.logger.info("[QQBOT-BRIDGE] 首次按 markdown 发送（<markdown> 标签生效）")

        # ★ 观测（用户 2026-10-09 反馈"reply + md 渲染不正常"）：
        #   把"引用 + markdown 同条发出"的报文形状如实记一条 —— 以后不用猜。
        try:
            if target_md and kwargs.get("message_reference") and not flags.get("md_ref_logged"):
                flags["md_ref_logged"] = True
                self.logger.info(
                    "[QQBOT-BRIDGE] 本条**同时带引用与 markdown**：msg_type=2、"
                    "message_reference=%s、markdown 长度=%d 字符；图片数=%d。"
                    "（官方接口允许两者共存；若客户端显示出问题，请把这条连同"
                    "「本条 markdown 实际内容」一起发来）",
                    str(kwargs.get("message_reference"))[:64], len(str(target_md)),
                    str(target_md).count("!["),
                )
        except Exception:
            pass

        # ★★ v1.6.32：按钮策略声明（标签属性 / JSON 里的 kirai）随载荷藏着，
        #   在这里取出来登记成账本，**然后从载荷里删掉** —— 平台永远看不到它。
        #   同时做一次深度兜底清理：任何残留的 kirai 键都不许进入出站报文。
        _policy_key = None
        if isinstance(keyboard, dict):
            _spec = PENDING_KB_SPEC.get()
            if not isinstance(_spec, dict):
                # 兼容：万一载荷里被塞了私有键（旧路径/第三方），也取出来用
                _spec = keyboard.pop("__kirai__", None) or keyboard.pop("kirai", None)
            if isinstance(_spec, dict) and _spec:
                try:
                    _target = kwargs.get("group_openid") if is_group else kwargs.get("openid")
                    _adapter_name = str(getattr(getattr(adapter, "info", None), "name", "") or "")
                    _policy_key = self.plugin.register_button_policy(
                        str(_target or ""), _spec, keyboard,
                        is_group=is_group, adapter=_adapter_name)
                except Exception as exc:                     # noqa: BLE001
                    self.logger.debug("[QQBOT-BRIDGE] 登记按钮策略失败（忽略）: %s", exc)
            try:
                _purge_private_keys(keyboard)
            except Exception:
                pass

        if keyboard:
            kwargs = dict(kwargs)
            kwargs["keyboard"] = keyboard
            # ★★★ 官方硬要求：**仅 markdown 消息支持消息按钮**
            #   （官方 Node/Python SDK 的「发送带有按钮的消息」原话）。
            #   纯文本（msg_type=0）+ keyboard ⇒ 平台不渲染按钮，
            #   用户只看到文字（2026-10-10 用户实测截图实证）。
            #   ⇒ 有键盘但本条不是 markdown 时，**就地升格成 markdown 消息**：
            #     纯文本本身是合法 markdown，按钮才挂得上去。
            #     `content` 必须留空（官方：传了 markdown 后 content 必须为空）。
            _kb_reason = ""
            if not target_md and not kwargs.get("media") \
                    and int(kwargs.get("msg_type") or 0) != 7:
                try:
                    from rich_content import strip_kb_placeholder as _strip_kb

                    _kb_md = _strip_kb(content if isinstance(content, str) else "")
                except Exception:
                    _kb_md = str(content or "").strip()
                if not _kb_md:
                    _kb_md = "\u200b"      # 只有键盘、没有正文：不可见占位
                kwargs["msg_type"] = 2
                kwargs["markdown"] = {"content": _kb_md}
                kwargs["content"] = None
                target_md = _kb_md          # 后面失败回退时也有正文可用
                if self.plugin.md_drop_reference and kwargs.get("message_reference"):
                    kwargs.pop("message_reference", None)
                _kb_reason = "upgraded"
            elif kwargs.get("media") or int(kwargs.get("msg_type") or 0) == 7:
                _kb_reason = "with_media"
            # ★ 2026-10-10：本条含**回调按钮**（type=1）时给一次说明 ——
            #   回调按钮要平台能把互动事件推给机器人（长连接已订阅 INTERACTION）。
            #   若开放平台后台把"消息推送方式"设成 Webhook 而地址不可达，
            #   用户点按钮会看到「请求第三方失败」。点一下就发的替代方案是
            #   type=2 指令按钮（插件默认已加 enter:true）。
            try:
                _kb_rows = ((keyboard or {}).get("content") or {}).get("rows") or []
                _cb = 0
                for _row in _kb_rows:
                    for _btn in ((_row or {}).get("buttons") or []):
                        _act = (_btn or {}).get("action") or {}
                        try:
                            if int(_act.get("type")) == 1:
                                _cb += 1
                        except Exception:
                            pass
                if _cb and not flags.get("kb_cb_logged"):
                    flags["kb_cb_logged"] = True
                    # ★ 2026-10-10：回调按钮现在是**推荐**用法（插件已订阅 INTERACTION 位、
                    #   3 秒内回执、把点击转成一条消息）⇒ 从 WARNING 降为 INFO，
                    #   只在真出问题时才需要看它。
                    self.logger.info(
                        "[QQBOT-BRIDGE] 本条含 %d 个回调按钮（action.type=1）：点击后平台把"
                        "互动事件推给我们（长连接已订阅 INTERACTION 位），我们 3 秒内回执、"
                        "再转成一条消息给模型。若客户端点按钮提示「请求第三方失败」，"
                        "通常是开放平台后台的「消息推送方式」设成了 Webhook 且地址不可达",
                        _cb)
            except Exception:
                pass
            if not flags.get("kb_logged"):
                flags["kb_logged"] = True
                if _kb_reason == "upgraded":
                    self.logger.info(
                        "[QQBOT-BRIDGE] 首次发送内联键盘：本条原本是纯文本，已**自动升格成 "
                        "markdown 消息**（官方：仅 markdown 消息支持消息按钮）—— "
                        "正文 %d 字，按钮在下方",
                        len(target_md or ""))
                elif _kb_reason == "with_media":
                    self.logger.warning(
                        "[QQBOT-BRIDGE] 本条同时有**富媒体与键盘**：官方只支持 markdown "
                        "消息带按钮（msg_type=7 的富媒体消息按钮可能不显示）。"
                        "想要按钮稳显示，请让模型把键盘与图片/语音分成两条发")
                else:
                    self.logger.info(
                        "[QQBOT-BRIDGE] 首次发送内联键盘（<keyboard> 标签生效，挂在 markdown 消息上）")

        # ③.5 ★ C2C 流式消息（官方 stream_messages）
        #
        #     把**同一轮私聊回复的多个分段**写成同一条会生长的消息（见 c2c_stream.py）。
        #     只在"纯文本私聊 + 有被动 msg_id"时接管；**返回 None 就照常发送** ——
        #     所以任何不确定/失败都不会丢消息，也不会改变群聊和富媒体的既有行为。
        if not is_group and not keyboard and not kwargs.get("markdown") \
                and int(kwargs.get("msg_type") or 0) == 0:
            try:
                manager = getattr(self.plugin, "c2c_stream", None)
                if manager is not None:
                    # 流式收尾帧不支持 suggest_prompt：有建议时先把预览收尾（正文照常），
                    # 没在预览就返回 None → 下面用 HTTP 直发带建议的消息。
                    _skw = kwargs
                    if kwargs.get("suggest_prompt"):
                        _skw = {k: v for k, v in kwargs.items() if k != "suggest_prompt"}
                    streamed = await manager.maybe_stream(
                        adapter, _client, target, _skw)
                    if streamed is not None:
                        return streamed
            except Exception as exc:
                self.logger.debug("[QQBOT-BRIDGE] 流式消息接管失败（回退普通发送）: %s", exc)

        # ④ 发送（markdown 失败 → 退纯文本；suggest_prompt 被拒 → 去掉建议重试）
        if not target_md:
            try:
                result = await _do_send(kwargs)
            except Exception as exc:
                _e = str(exc)
                _is_sug_reject = ("suggest" in _e.lower()
                                  or any(c in _e for c in ("304061", "22006", "340069")))
                if kwargs.get("suggest_prompt") and _is_sug_reject:
                    fb = dict(kwargs)
                    fb.pop("suggest_prompt", None)
                    self.logger.warning(
                        "[QQBOT-BRIDGE] suggest_prompt 被平台拒绝（%s），已去掉建议重试",
                        str(exc)[:120])
                    result = await _do_send(fb)
                else:
                    raise
        else:
            try:
                result = await _do_send(kwargs)
            except Exception as exc:
                _at_all = isinstance(target_md, str) and "qqbot-at-everyone" in target_md
                if not looks_like_md_reject(exc) and not _at_all:
                    raise
                fallback = dict(kwargs)
                fallback["msg_type"] = 0
                fallback["markdown"] = None
                fallback["content"] = strip_at_markup(target_md)
                fallback.pop("keyboard", None)   # 键盘依赖 markdown 的消息类型，一并放弃
                if not flags.get("md_fallback_logged"):
                    flags["md_fallback_logged"] = True
                    self.logger.warning(
                        "[QQBOT-BRIDGE] markdown 发送失败（%s），已退回纯文本%s —— "
                        "若群里看到的就是这种情况，说明该机器人没有 markdown 消息权限",
                        str(exc)[:120],
                        "并剥掉 @ 标记" if auto_md else "",
                    )
                result = await _do_send(fallback)

        # ⑤ 记住"机器人自己发的这条"的 ref_idx（以后才能引用它）
        try:
            sent_ref = _extract_ref_idx(result)
            sent_id = result.get("id") if isinstance(result, dict) else None
            if target and sent_id:
                # ★ 即使没有 ref_idx 也要登记 sent id（撤回他人消息门禁 / 引用识别都要用）
                self.plugin.remember_sent_ref(adapter, str(target), str(sent_id),
                                              sent_ref or "", is_group)
            # ★ v1.6.32：把"发送回执的消息 id"绑到按钮策略上 ⇒ 点击可精确匹配
            if _policy_key and sent_id:
                try:
                    self.plugin.bind_button_policy(_policy_key, str(sent_id))
                except Exception:
                    pass
        except Exception as exc:
            self.logger.debug("[QQBOT-BRIDGE] 记录已发送消息的 ref_idx 失败: %s", exc)

        return result


def _purge_private_keys(payload: Any, _depth: int = 0) -> None:
    """深度删掉**私有键**（`kirai` / `__kirai__` / `_kirai*`）——出站报文必须只含官方字段。

    这是"官方 keyboard 兼容性"的最后一道保险：即便上游漏删，这里也一定清干净
    （官方 schema 里没有这些字段，带上可能报 40034029 键盘参数错误）。
    """
    if _depth > 8 or not isinstance(payload, (dict, list)):
        return
    if isinstance(payload, list):
        for item in payload:
            _purge_private_keys(item, _depth + 1)
        return
    for key in list(payload.keys()):
        if isinstance(key, str) and (key.startswith("_kirai") or key.startswith("__kirai")
                                     or key == "kirai"):
            payload.pop(key, None)
            continue
        _purge_private_keys(payload[key], _depth + 1)


def _extract_ref_idx(result: Any) -> Optional[str]:
    # 容错：`qqbot_bridge` 会 import 核心，拿不到就当"这条响应没有 ref_idx"
    # （只影响"以后能不能引用这条消息"这一项增强，绝不影响发送本身）。
    try:
        from qqbot_bridge import extract_sent_ref_idx
    except Exception:
        return None
    return extract_sent_ref_idx(result)


def strip_at_markup(text: str) -> str:
    """把正文里的平台 @ 标记整个去掉（markdown 发不出去时的兜底）。"""
    if not text or ("<@" not in text and "qqbot-at-user" not in text):
        return text
    from qqbot_bridge import strip_at_markup as _strip

    return _strip(text)
