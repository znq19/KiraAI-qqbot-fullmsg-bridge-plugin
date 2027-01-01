"""v1.7.0 真核心集成测试：生命周期事件 / 提示词注入 / 群昵称 / 多适配器 / 分片兜底 / 被动窗口。"""

import asyncio
import os
import sys
import tempfile
import time
from types import SimpleNamespace

_sys_path = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _sys_path)
from _env import bridge_root as _BR, core_root as _CORE_ROOT, botpy_parent as _BOTPY_DIR  # noqa: E402

ROOT = _BR()
_CORE = str(_CORE_ROOT("3"))
for p in (ROOT, _CORE, _BOTPY_DIR()):
    if p and p not in sys.path:
        sys.path.insert(0, p)

import smoke_v3 as S  # noqa: E402

PASS = FAIL = 0


def _isolate(plugin):
    """测试隔离：不读写磁盘上共享的群名/通讯录缓存。"""
    try:
        plugin.group_names.path = None
        plugin.group_names._names.clear()
        plugin.group_names._failed.clear()
        plugin.identities.path = None
    except Exception:
        pass


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {extra}")


class FakeBatchEvent:
    def __init__(self, adapter, sid="qqo:gm:G1", session_type="gm", peer_id="G1"):
        self.adapter = adapter
        self.session = SimpleNamespace(
            sid=sid, session_type=session_type, peer_id=peer_id,
            adapter_name=adapter.name if adapter else "qqo")
        self.messages = []


class FakeReq:
    def __init__(self):
        self.tool_set = S.FakeToolSet()
        self.system_prompt = []
        self.user_prompt = []


async def test_lifecycle_runtime():
    print("\n[1] 生命周期事件：解析器注入 / handler / 通知")
    import main as bridge_main  # noqa: F401
    from botpy.connection import ConnectionState

    adapter = S.make_adapter()
    plugin = S.make_plugin(adapter)
    _isolate(plugin)
    await plugin._tick(report=False)
    client = adapter.get_client()

    attrs = ["on_group_member_role_change", "on_group_bot_permission_change",
             "on_group_bot_recv_scope_change", "on_group_bot_proactive_msg_change",
             "on_group_add_robot", "on_group_del_robot", "on_friend_add", "on_friend_del",
             "on_c2c_msg_receive", "on_c2c_msg_reject", "on_subscribe_message_status"]
    missing = [a for a in attrs if not callable(getattr(client, a, None))]
    check("11 个生命周期 handler 都挂上了", not missing, str(missing))
    pmissing = [e for e in ("group_member_role_change", "group_bot_permission_change",
                            "group_bot_recv_scope_change", "group_bot_proactive_msg_change",
                            "subscribe_message_status")
                if not hasattr(ConnectionState, "parse_" + e)]
    check("botpy 缺的 5 个解析器已类级补上", not pmissing, str(pmissing))
    check("botpy 原有的解析器不被覆盖（parse_friend_add 仍在类上）",
          hasattr(ConnectionState, "parse_friend_add"))

    q = adapter.ctx.event_queue
    await client.on_group_bot_recv_scope_change({
        "group_openid": "G1", "op_member_openid": "U1",
        "recv_msg_setting": "only_mention", "previous_recv_msg_setting": "all"})
    evs = []
    while not q.empty():
        evs.append(q.get_nowait())
    check("范围变更 → 通知事件（唤醒）",
          len(evs) == 1 and evs[0].message.is_notice and evs[0].message.is_mentioned
          and "全量桥接能力会失效" in evs[0].message.chain[0].text,
          evs[0].message.chain[0].text if evs else "none")

    from botpy.manage import C2CManageEvent
    obj = C2CManageEvent(api=None, event_id="E1", data={"openid": "U2", "timestamp": 1})
    await client.on_friend_add(obj)
    evs2 = []
    while not q.empty():
        evs2.append(q.get_nowait())
    check("botpy 对象（C2CManageEvent）→ 好友添加通知",
          len(evs2) == 1 and "添加了机器人好友" in evs2[0].message.chain[0].text,
          evs2[0].message.chain[0].text if evs2 else "none")

    await client.on_c2c_msg_reject({"openid": "U1"})
    evs3 = []
    while not q.empty():
        evs3.append(q.get_nowait())
    check("C2C_MSG_REJECT：通知但不唤醒 + 缓存 allow_proactive=False",
          len(evs3) == 1 and evs3[0].message.is_mentioned is False
          and plugin._user_proactive.get("U1") is False,
          str(plugin._user_proactive))
    if hasattr(plugin, "terminate"):
        await plugin.terminate()


async def test_prompt_injection():
    print("\n[2] 提示词注入（禁言/群动态）：非持久、user_prompt、每回合一次")
    from core.prompt_manager import Prompt

    adapter = S.make_adapter()
    plugin = S.make_plugin(adapter)
    _isolate(plugin)
    await plugin._tick(report=False)
    info = adapter.info

    ev = FakeBatchEvent(info, sid="qqo:gm:G1")
    req = FakeReq()
    tagset = S.FakeTagSet()
    await plugin.on_llm_request(ev, req, tagset)

    names = [t.name for t in tagset.tags]
    check("默认注册 markdown/keyboard/card（suggest 默认关）",
          {"markdown", "keyboard", "card"} <= set(names) and "suggest" not in names,
          str(names))
    tools = [t.name for t in req.tool_set.tools]
    check("默认注入新工具（用户资料/群信息/分享链接）",
          {"get_qq_user_info", "get_qq_group_info",
           "create_qq_invite_link"} <= set(tools), str(tools))
    check("没有禁言/群动态时不多注入 prompt",
          all(getattr(p, "name", "") not in ("qqbot_mute_notice", "qqbot_social_env")
              for p in req.user_prompt), str(req.user_prompt))

    plugin.nudge_env.add("qqo:gm:G1", {
        "to_self": False, "actor_id": "A", "actor_name": "阿明",
        "target_id": "T", "target_name": "小刚", "action": "戳一戳",
        "suffix": "", "bot_sender": False})
    plugin.mute.note_failure("qqo", "G1")
    req2 = FakeReq()
    await plugin.on_llm_request(ev, req2, S.FakeTagSet())
    by_name = {getattr(p, "name", ""): p for p in req2.user_prompt if isinstance(p, Prompt)}
    check("群动态作为非持久 Prompt 注入 user_prompt（不碰 system_prompt）",
          "qqbot_social_env" in by_name and by_name["qqbot_social_env"].persist is False
          and not req2.system_prompt, str(list(by_name)))
    check("禁言提示作为非持久 Prompt 注入",
          "qqbot_mute_notice" in by_name and by_name["qqbot_mute_notice"].persist is False
          and "被禁言" in by_name["qqbot_mute_notice"].content
          and by_name["qqbot_mute_notice"].render_template is False)
    await plugin.on_llm_request(ev, req2, S.FakeTagSet())
    check("同一请求重复调用不重复插入",
          sum(1 for p in req2.user_prompt
              if getattr(p, "name", "") == "qqbot_mute_notice") == 1)

    plugin.mute._state[("qqo", "G1")]["until"] = time.monotonic() - 1
    req3 = FakeReq()
    await plugin.on_llm_request(ev, req3, S.FakeTagSet())
    check("禁言到期后不再注入（不陈旧）",
          all(getattr(p, "name", "") != "qqbot_mute_notice" for p in req3.user_prompt))
    if hasattr(plugin, "terminate"):
        await plugin.terminate()


async def test_group_nickname_and_usernames():
    print("\n[3] 正常消息的名字：username / group_nickname / group_name")
    from core.adapter.capabilities import IMCapability

    adapter = S.make_adapter()
    plugin = S.make_plugin(adapter)
    _isolate(plugin)
    plugin.group_names.remember("qqo", "G1", "测试群")
    await plugin._tick(report=False)
    im = adapter.get_capability(IMCapability)
    await im._handle_group_message({
        "id": "M1", "group_openid": "G1", "message_type": 0,
        "content": "你好", "timestamp": S._now_iso(),
        "author": {"id": "U1", "member_openid": "U1", "username": "小华",
                   "member_nickname": "华哥"},
        "mentions": [],
    }, force_mention=False)
    ev = adapter.ctx.event_queue.get_nowait()
    check("sender.nickname = username（不是群名片）", ev.message.sender.nickname == "小华")
    check("sender.group_nickname = member_nickname",
          ev.message.sender.group_nickname == "华哥")
    check("group_name = 中文群名", ev.message.group.group_name == "测试群")
    if hasattr(plugin, "terminate"):
        await plugin.terminate()


async def test_multi_adapter_routing():
    print("\n[4] 多适配器：publish_synthetic_event 投对适配器")
    a1 = S.make_adapter()
    a2 = S.make_adapter()
    a2.info.name = "qqo2"
    plugin = S.make_plugin(a1)
    plugin.ctx.adapter_mgr._a["qqo2"] = a2
    ok = plugin.publish_synthetic_event(
        target_id="G1", sender_id="U1", is_group=True, text="hi", adapter=a2)
    check("只投到指定适配器（a2）",
          ok and a2.ctx.event_queue.qsize() == 1 and a1.ctx.event_queue.qsize() == 0,
          f"a1={a1.ctx.event_queue.qsize()} a2={a2.ctx.event_queue.qsize()}")
    ev = a2.ctx.event_queue.get_nowait()
    check("事件的 adapter 是 a2", ev.adapter.name == "qqo2", ev.adapter.name)
    if hasattr(plugin, "terminate"):
        await plugin.terminate()


async def test_reply_window_real_core():
    print("\n[5] 真核心：被动回复窗口补丁 & 可逆")
    import main as bridge_main  # noqa: F401
    from core.adapter.capabilities import IMCapability

    adapter = S.make_adapter()
    plugin = S.make_plugin(adapter)
    await plugin._tick(report=False)
    im = adapter.get_capability(IMCapability)
    fn = im._reply_is_valid
    check("核心 im 已打上被动窗口补丁", getattr(fn, "_kira_bridge_reply_window", False) is True)
    im._reply_received_at[(True, "G1", "OLD")] = time.monotonic() - 600
    check("10 分钟前的群消息仍可被动回复", fn(True, "G1", "OLD") is True)
    if hasattr(plugin, "terminate"):
        await plugin.terminate()
    check("终止后补丁已还原（_reply_is_valid 回到原方法）",
          getattr(im, "_reply_is_valid", None) is not None
          and not getattr(im._reply_is_valid, "_kira_bridge_reply_window", False))


async def test_chunked_wrapper():
    print("\n[6] 媒体上传包装：>4.5MB 走分片（Image/File 也覆盖）")
    import media_types as MT

    class FakeHolder:
        async def _upload_file(self, target_id, media_element, is_group):
            return {"orig": True}

    holder = FakeHolder()
    ok = MT.install(holder, FakeClientStub(), logger=None)
    check("媒体包装安装成功", ok is True)

    calls = []

    async def fake_chunk(api, target_id, is_group, data, name, file_type, logger=None):
        calls.append((len(data), name, file_type))
        return {"file_info": "CHUNKED"}

    orig_chunk = MT._chunked_upload
    MT._chunked_upload = fake_chunk
    fd, big = tempfile.mkstemp(prefix="qqbot_big_")
    os.write(fd, b"0" * (MT._CHUNK_THRESHOLD + 10))
    os.close(fd)
    fd2, small = tempfile.mkstemp(prefix="qqbot_small_")
    os.write(fd2, b"0" * 100)
    os.close(fd2)
    try:
        class File:
            def __init__(self, path):
                self.file = path
                self.file_type = "path"

            async def to_path(self):
                return self.file

        res = await holder._upload_file("G1", File(big), True)
        check("大本地 File → 走分片上传", res == {"file_info": "CHUNKED"}
              and calls and calls[0][2] == 4, str(calls))
        res2 = await holder._upload_file("G1", File(small), True)
        check("小文件 → 交回核心原实现", res2 == {"orig": True})
    finally:
        MT._chunked_upload = orig_chunk
        os.unlink(big)
        os.unlink(small)


class FakeClientStub:
    class api:
        _http = SimpleNamespace(request=None)


async def test_proactive_extra_fields():
    print("\n[7] 主动消息：card/suggest_prompt/is_wakeup 走 HTTP 直发（botpy 不支持这些字段）")
    import smoke_v3 as S

    a = S.make_adapter()
    p = S.make_plugin(a)

    class Http:
        def __init__(self):
            self.reqs = []

        async def request(self, route, **kw):
            self.reqs.append({"url": route.url, "json": kw.get("json")})
            return {"id": "P-HTTP"}

    class StrictApi:
        def __init__(self, http):
            self._http = http
            self.calls = []

        async def post_group_message(self, group_openid=None, msg_type=0, content=None,
                                     embed=None, ark=None, message_reference=None, media=None,
                                     msg_id=None, msg_seq=1, event_id=None, markdown=None,
                                     keyboard=None):
            self.calls.append({"group_openid": group_openid, "msg_type": msg_type,
                               "content": content})
            return {"id": "P-API"}

        async def post_c2c_message(self, openid=None, msg_type=0, content=None,
                                   embed=None, ark=None, message_reference=None, media=None,
                                   msg_id=None, msg_seq=1, event_id=None, markdown=None,
                                   keyboard=None):
            self.calls.append({"openid": openid, "msg_type": msg_type, "content": content})
            return {"id": "P-API"}

    http = Http()
    client = SimpleNamespace(api=StrictApi(http))

    r1 = await p._proactive_post(client, True, "G1",
                                 {"msg_type": 8, "card": {"type": "tuwen", "content": {}},
                                  "msg_seq": 1})
    j1 = http.reqs[-1]["json"] if http.reqs else {}
    check("主动卡片：走 HTTP 直发（不把 card 传给 botpy）",
          r1.get("id") == "P-HTTP" and "/v2/groups/G1/messages" in http.reqs[-1]["url"]
          and j1.get("card") and j1.get("group_openid") == "G1" and not client.api.calls,
          f"{j1} / api={client.api.calls}")

    n = len(http.reqs)
    r2 = await p._proactive_post(client, True, "G1", {"msg_type": 0, "content": "hi", "msg_seq": 1})
    check("主动普通文本：仍走 botpy 方法",
          r2.get("id") == "P-API" and len(http.reqs) == n and client.api.calls, str(client.api.calls))

    await p._proactive_post(client, False, "U1",
                            {"msg_type": 0, "content": "hi", "msg_seq": 1,
                             "suggest_prompt": [{"text": "A"}]})
    j3 = http.reqs[-1]["json"]
    check("主动建议（C2C）：HTTP 直发带 suggest_prompt",
          j3.get("suggest_prompt") == [{"text": "A"}] and j3.get("openid") == "U1", str(j3))

    await p._proactive_post(client, True, "G1", {"msg_type": 0, "content": "hi",
                                                  "msg_seq": 1, "is_wakeup": True})
    j4 = http.reqs[-1]["json"]
    check("互动召回：HTTP 直发带 is_wakeup", j4.get("is_wakeup") is True, str(j4))



async def test_mute_from_http_guard():
    print("\n[8] 禁言感知：核心吞掉错误码时由 HTTP 层识别（ServerError 原文）")
    from botpy.http import Route

    adapter = S.make_adapter()
    plugin = S.make_plugin(adapter)
    _isolate(plugin)

    class Http:
        def __init__(self):
            self.mode = "mute"

        async def request(self, route, **kw):
            if self.mode == "mute":
                raise RuntimeError("消息发送失败, 机器人被禁言")
            if self.mode == "muted_group":
                raise RuntimeError("群被禁言或者机器人被禁言")
            return {"id": "OK"}

    http = Http()
    client = SimpleNamespace(api=SimpleNamespace(_http=http))
    import media_types
    ok = media_types.install_http_guard(client, None, plugin, adapter_name="qqo")
    check("HTTP 安全网已安装", ok)

    raised = False
    try:
        await http.request(
            Route("POST", "/v2/groups/{group_openid}/messages", group_openid="G1"),
            json={"msg_type": 0, "content": "x"})
    except RuntimeError:
        raised = True
    check("真实异常原样上抛（不吞、不重发）", raised)
    check("HTTP 层识别「机器人被禁言」并记录状态", plugin.mute.is_muted("qqo", "G1"))

    ev = FakeBatchEvent(adapter.info, sid="qqo:gm:G1")
    req = FakeReq()
    await plugin.on_llm_request(ev, req, S.FakeTagSet())
    by_name = {getattr(p, "name", ""): p for p in req.user_prompt}
    check("下一次 LLM 请求注入禁言非持久提示",
          "qqbot_mute_notice" in by_name
          and "被禁言" in by_name["qqbot_mute_notice"].content
          and by_name["qqbot_mute_notice"].persist is False,
          str(list(by_name)))

    http.mode = "muted_group"
    try:
        await http.request(
            Route("POST", "/v2/groups/{group_openid}/messages", group_openid="G2"),
            json={"msg_type": 0, "content": "x"})
    except RuntimeError:
        pass
    check("「群被禁言或者机器人被禁言」也能识别", plugin.mute.is_muted("qqo", "G2"))

    # 发送成功 → 清状态
    plugin._note_send_result(adapter, "G1", True, SimpleNamespace(ok=True, err=""))
    check("发送成功后清除禁言状态", not plugin.mute.is_muted("qqo", "G1"))
    if hasattr(plugin, "terminate"):
        await plugin.terminate()



async def test_nudge_reply_without_anchor():
    print("\n[9] 戳一戳回复不挂引用锚点（nudge_reply_without_anchor，默认开）")
    adapter = S.make_adapter()
    plugin = S.make_plugin(adapter)

    check("默认开启 nudge_reply_without_anchor", bool(plugin.nudge_reply_without_anchor) is True)

    # ① 不是戳一戳触发的普通回复 → 照旧被动回复（不耗主动额度）
    adapter._group_reply_ids = {"G1": "RID1"}
    calls = []

    async def orig_ok(target, chain, is_group, *a, **k):
        calls.append(adapter._group_reply_ids.get(target))
        return SimpleNamespace(ok=True, err="")

    res0 = await plugin._send_no_anchor(adapter, "G1", True, orig_ok, [])
    check("普通回复：仍带 msg_id（被动回复，不耗额度）",
          calls == ["RID1"] and res0.ok, str(calls))

    # ② 戳一戳触发的这一轮 → 摘掉 reply id（主动消息，不带 msg_id → 无自动 @）
    calls.clear()
    plugin._note_poke_turn("qqo", "G1")
    res = await plugin._send_no_anchor(adapter, "G1", True, orig_ok, [])
    check("戳一戳轮次：发送时临时摘掉 reply id（主动消息）",
          calls == [None] and res.ok, str(calls))
    check("发送后还原 reply id（后续被动回复不受影响）",
          adapter._group_reply_ids.get("G1") == "RID1")

    # ③ 主动消息被拒 → 自动退回被动回复（消息不丢）
    adapter._group_reply_ids = {"G2": "RID2"}
    calls2 = []

    async def orig_reject(target, chain, is_group, *a, **k):
        rid = adapter._group_reply_ids.get(target)
        calls2.append(rid)
        if rid is None:
            return SimpleNamespace(ok=False, err="40034105 主动消息无权限")
        return SimpleNamespace(ok=True, err="")

    plugin._note_poke_turn("qqo", "G2")
    res2 = await plugin._send_no_anchor(adapter, "G2", True, orig_reject, [])
    check("主动被拒 → 退回被动回复（第二次带 msg_id）",
          calls2 == [None, "RID2"] and res2.ok and adapter._group_reply_ids.get("G2") == "RID2",
          str(calls2))

    # ③.0 旧核心提示 "needs a received message..."（2.x 措辞）也回退被动
    adapter._group_reply_ids = {"G2A": "RID2A"}
    calls2a = []

    async def orig_old_core(target, chain, is_group, *a, **k):
        rid = adapter._group_reply_ids.get(target)
        calls2a.append(rid)
        if rid is None:
            return SimpleNamespace(
                ok=False, err="QQ official bot needs a received message before replying to this conversation")
        return SimpleNamespace(ok=True, err="")

    plugin._note_poke_turn("qqo", "G2A")
    res2a = await plugin._send_no_anchor(adapter, "G2A", True, orig_old_core, [])
    check("旧核心 needs a received message → 也回退被动",
          calls2a == [None, "RID2A"] and res2a.ok, str(calls2a))

    # ③.1 不确定失败（超时/ServerError 无码）→ 不退回被动（防重复发送）
    adapter._group_reply_ids = {"G2B": "RID2B"}
    calls2b = []

    async def orig_timeout(target, chain, is_group, *a, **k):
        rid = adapter._group_reply_ids.get(target)
        calls2b.append(rid)
        return SimpleNamespace(ok=False, err="Failed to send QQ official message (TimeoutError)")

    plugin._note_poke_turn("qqo", "G2B")
    res2b = await plugin._send_no_anchor(adapter, "G2B", True, orig_timeout, [])
    check("超时等不确定失败：不重试（防重复发送）",
          calls2b == [None] and not res2b.ok and adapter._group_reply_ids.get("G2B") == "RID2B",
          str(calls2b))

    # ④ 普通消息到达 → 清除戳一戳标记（后续回复恢复被动）
    plugin._clear_poke_turn("qqo", "G1")
    adapter._group_reply_ids = {"G1": "RID1"}
    calls3 = []

    async def orig_plain(target, chain, is_group, *a, **k):
        calls3.append(adapter._group_reply_ids.get(target))
        return SimpleNamespace(ok=True, err="")

    await plugin._send_no_anchor(adapter, "G1", True, orig_plain, [])
    check("清除标记后恢复被动回复", calls3 == ["RID1"], str(calls3))

    # ⑤ 开关关闭：戳一戳轮次也走被动回复
    plugin.nudge_reply_without_anchor = False
    plugin._note_poke_turn("qqo", "G1")
    calls4 = []

    async def orig_off(target, chain, is_group, *a, **k):
        calls4.append(adapter._group_reply_ids.get(target))
        return SimpleNamespace(ok=True, err="")

    await plugin._send_no_anchor(adapter, "G1", True, orig_off, [])
    check("开关关：戳一戳轮次也走被动回复", calls4 == ["RID1"], str(calls4))

    # ③.2 带显式引用（<reply>）的消息：保留被动锚点（不摘 id）
    from core.chat.message_elements import Reply as _Reply
    plugin._note_poke_turn("qqo", "G2C")
    adapter._group_reply_ids = {"G2C": "RID2C"}
    calls2c = []

    async def orig_quote(target, chain, is_group, *a, **k):
        calls2c.append(adapter._group_reply_ids.get(target))
        return SimpleNamespace(ok=True, err="")

    await plugin._send_no_anchor(adapter, "G2C", True, orig_quote, [_Reply("qqo-x")])
    check("戳一戳轮次里的显式引用回复：仍带 msg_id（不破坏引用）",
          calls2c == ["RID2C"], str(calls2c))

    # ⑦ 每轮按触发消息标记（on_llm_request 调 _mark_turn_poke）
    plugin._clear_poke_turn("qqo", "G1")
    ev_poke = FakeBatchEvent(adapter.info, sid="qqo:gm:G1")
    ev_poke.messages = [SimpleNamespace(is_notice=True,
                                         raw_message={"qqbot_nudge": True}, chain=[])]
    plugin._mark_turn_poke(ev_poke)
    check("触发消息是戳一戳 → 标记本轮", plugin._poke_turn_active(adapter, "G1"))
    ev_norm = FakeBatchEvent(adapter.info, sid="qqo:gm:G1")
    ev_norm.messages = [SimpleNamespace(is_notice=False, raw_message=None, chain=[])]
    plugin._mark_turn_poke(ev_norm)
    check("下一轮普通消息 → 清除标记（后续回复恢复被动）",
          not plugin._poke_turn_active(adapter, "G1"))

    # ⑥ 私聊不受影响（不碰 _direct_reply_ids）
    plugin.nudge_reply_without_anchor = True
    adapter._direct_reply_ids = {"U1": "DRID1"}
    calls5 = []

    async def orig_dm(target, chain, is_group, *a, **k):
        calls5.append(adapter._direct_reply_ids.get(target))
        return SimpleNamespace(ok=True, err="")

    await plugin._send_no_anchor(adapter, "U1", False, orig_dm, [])
    check("私聊不适用（_direct_reply_ids 原样保留）",
          calls5 == ["DRID1"] and adapter._direct_reply_ids.get("U1") == "DRID1",
          str(calls5))
    if hasattr(plugin, "terminate"):
        await plugin.terminate()



async def test_proactive_no_duplicate():
    print("\n[10] 主动消息：超时等不确定失败不重试（防重复）；明确被拒才回退")
    from rich_content import MarkdownText

    adapter = S.make_adapter()
    plugin = S.make_plugin(adapter)
    calls = []

    async def boom(**kw):
        calls.append(kw)
        raise TimeoutError("timed out")

    adapter.client.api.post_group_message = boom
    res = await plugin._proactive_send(adapter, "G1", [MarkdownText("hi")], True)
    check("主动 md 超时：只请求一次、不退回纯文本重发",
          len(calls) == 1 and not res.ok, f"calls={len(calls)} ok={getattr(res,'ok',None)}")

    # 明确被拒（304036 无 markdown 权限）→ 回退纯文本（这是预期行为）
    calls2 = []

    async def reject_md(**kw):
        calls2.append(kw)
        if kw.get("msg_type") == 2:
            raise RuntimeError("304036 no markdown permission")
        return {"id": "OK1"}

    adapter.client.api.post_group_message = reject_md
    res2 = await plugin._proactive_send(adapter, "G1", [MarkdownText("hi")], True)
    check("主动 md 被拒（304036）：回退纯文本一次",
          len(calls2) == 2 and res2.ok and calls2[-1].get("msg_type") == 0,
          f"calls={len(calls2)}")

    # 互动召回（is_wakeup）超时 → 不重试
    calls3 = []

    async def c2c_timeout(**kw):
        calls3.append(kw)
        raise TimeoutError("timed out")

    adapter.client.api.post_c2c_message = c2c_timeout
    adapter.client.api._http = None      # 走 botpy 方法分支（模拟真实 c2c 调用）
    plugin._dm_last_in["U1"] = time.time()
    plugin.wakeup_enabled = True
    from core.chat.message_elements import Text as _Text
    res3 = await plugin._proactive_send(adapter, "U1", [_Text("hi")], False)
    check("主动召回超时：只请求一次（不重试）", len(calls3) == 1, f"calls={len(calls3)}")

    # 主动卡片：图片转存失败 → 退回纯文本+链接（不丢消息）
    from rich_content import CardMarker
    calls4 = []

    async def card_transfer_fail(**kw):
        calls4.append(kw)
        if kw.get("msg_type") == 8:
            raise RuntimeError("图片转存失败，请稍后重试")
        return {"id": "CARD-TXT"}

    adapter.client.api.post_group_message = card_transfer_fail
    card_chain = [CardMarker({"type": "tuwen", "content": {
        "title": "标题A", "description": "描述B", "url": "https://x.y",
        "pic_url": "https://img.example/a.png"}})]
    res4 = await plugin._proactive_send(adapter, "G9", card_chain, True)
    check("主动卡片图片转存失败：退回纯文本+链接",
          res4.ok and len(calls4) == 2 and calls4[-1].get("msg_type") == 0
          and "标题A" in str(calls4[-1].get("content"))
          and "https://x.y" in str(calls4[-1].get("content")),
          f"calls={[(c.get('msg_type')) for c in calls4]}")
    if hasattr(plugin, "terminate"):
        await plugin.terminate()


async def main():
    await test_lifecycle_runtime()
    await test_prompt_injection()
    await test_group_nickname_and_usernames()
    await test_multi_adapter_routing()
    await test_reply_window_real_core()
    await test_chunked_wrapper()
    await test_proactive_extra_fields()
    await test_mute_from_http_guard()
    await test_nudge_reply_without_anchor()
    await test_proactive_no_duplicate()
    print()
    print(f"PASSED ({PASS})" if not FAIL else f"{FAIL} FAILED (ok={PASS})")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
