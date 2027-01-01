"""v1.7.0 新能力单元测试：戳一戳 / 群动态 / 生命周期事件 / 禁言状态 / 卡片 / 建议 /
被动窗口 / 多适配器 / 分片上传 / 素材管理 / 工具输出。"""

import asyncio
import os
import sys
import time
from types import SimpleNamespace

_sys_path = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _sys_path)
from _env import bridge_root as _BR, core_root as _CORE_ROOT  # noqa: E402

ROOT = _BR()
_CORE = str(_CORE_ROOT("3"))
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
elif sys.path[0] != ROOT:
    sys.path.remove(ROOT)
    sys.path.insert(0, ROOT)

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {extra}")


# --------------------------------------------------------------------------- #
# 1. 戳一戳解析 / 文案 / 转换
# --------------------------------------------------------------------------- #
import nudge as N  # noqa: E402

GROUP_NUDGE = {
    "id": "MSG_1", "group_openid": "GROUP_1", "message_type": 104,
    "content": "小华戳了戳你",
    "author": {"id": "USER_1", "username": "小华", "member_openid": "USER_1",
               "member_nickname": "华哥"},
    "nudge": {
        "from": {"id": "USER_1", "username": "小华", "member_openid": "USER_1",
                 "member_nickname": "华哥"},
        "to": {"id": "BOT_1", "username": "机器人123", "bot": True,
               "member_openid": "BOT_1", "is_you": True, "member_nickname": "机器人123"},
        "action": "戳一戳",
    },
}
C2C_NUDGE = {
    "id": "MSG_DM", "message_type": 104, "content": "小华戳了戳你",
    "author": {"id": "USER_1", "user_openid": "USER_1", "username": "小华"},
    "nudge": {
        "from": {"id": "USER_1", "username": "小华", "user_openid": "USER_1"},
        "to": {"id": "BOT_1", "username": "机器人123", "user_openid": "BOT_1"},
        "action": "戳一戳",
    },
}


def test_nudge_parse():
    print("\n[1] 戳一戳解析")
    info = N.parse_nudge(GROUP_NUDGE, True, ["BOT_1"])
    check("群戳自己：识别", info is not None and info["to_self"])
    check("名字取 username（不是群名片 member_nickname）",
          info["actor_name"] == "小华" and info["actor_card"] == "华哥", str(info))
    check("action 用平台真实字段", info["action"] == "戳一戳")
    text = N.nudge_text(info)
    check("默认正文：真实 action + username",
          text == "[Poke 用户USER_1(小华)戳一戳你]", text)
    check("platform 样式用平台整句",
          N.nudge_text(info, style="platform") == "小华戳了戳你")
    # is_you 反例
    for flag in (False, None, "true", 1):
        body = {**GROUP_NUDGE, "nudge": {**GROUP_NUDGE["nudge"],
                                         "to": {**GROUP_NUDGE["nudge"]["to"], "is_you": flag}}}
        got = N.parse_nudge(body, True, ["BOT_1"])
        check(f"群戳：is_you={flag!r} 不算戳自己",
              got is not None and not got["to_self"], repr(got))
    # 缺 nudge / 非 104
    check("非 104 不认", N.parse_nudge({**GROUP_NUDGE, "message_type": 0}, True, ["BOT_1"]) is None)
    check("缺 nudge 不认", N.parse_nudge({**GROUP_NUDGE, "nudge": None}, True, ["BOT_1"]) is None)
    check("缺 id 时不崩（仍解析，raw_id 空）",
          N.parse_nudge({**GROUP_NUDGE, "id": ""}, True, ["BOT_1"])["raw_id"] == "")
    # 单聊
    dm = N.parse_nudge(C2C_NUDGE, False, ["BOT_1"])
    check("单聊（C2CNudgeUser 无 is_you）：to!=from 视为戳自己", dm is not None and dm["to_self"])
    dm_self = {**C2C_NUDGE, "nudge": {**C2C_NUDGE["nudge"],
                                      "from": {"id": "USER_1", "user_openid": "USER_1"},
                                      "to": {"id": "USER_1", "user_openid": "USER_1"}}}
    check("单聊自己戳自己：忽略", N.parse_nudge(dm_self, False, ["BOT_1"]) is None)
    check("单聊正文", N.nudge_text(dm) == "[Poke 用户USER_1(小华)戳一戳你]",
          N.nudge_text(dm))
    # 机器人发起
    bot_body = {**GROUP_NUDGE, "nudge": {**GROUP_NUDGE["nudge"],
                                         "from": {**GROUP_NUDGE["nudge"]["from"], "bot": True}}}
    bi = N.parse_nudge(bot_body, True, ["BOT_1"])
    check("机器人发起的戳被标记 bot_sender", bi is not None and bi["bot_sender"])
    # 动作缺失兜底
    noaction = {**GROUP_NUDGE, "nudge": {**GROUP_NUDGE["nudge"], "action": ""}}
    ni = N.parse_nudge(noaction, True, ["BOT_1"])
    check("缺 action ⇒ 兜底「戳了戳」",
          N.nudge_text(ni) == "[Poke 用户USER_1(小华)戳了戳你]", N.nudge_text(ni))
    # 戳别人
    other = {**GROUP_NUDGE, "nudge": {**GROUP_NUDGE["nudge"],
                                      "to": {"id": "USER_2", "member_openid": "USER_2",
                                             "username": "小刚", "is_you": False}}}
    oi = N.parse_nudge(other, True, ["BOT_1"])
    check("戳别人：to_self=False",
          oi is not None and not oi["to_self"])
    check("戳别人正文（不叫「你」）",
          N.nudge_text(oi) == "[Poke 用户USER_1(小华)戳一戳 用户USER_2(小刚)]",
          N.nudge_text(oi))


def test_nudge_apply():
    print("\n[2] 戳一戳转换 / 原生共存")
    Text = lambda t: SimpleNamespace(text=t)  # noqa: E731

    def make_event(text="小华戳了戳你", is_notice=False):
        msg = SimpleNamespace(chain=[Text(text)], is_notice=is_notice,
                              is_mentioned=False, raw_message=None,
                              sender=SimpleNamespace(user_id="USER_1", nickname="小华",
                                                     group_nickname=None))
        return SimpleNamespace(message=msg)

    info = N.parse_nudge(GROUP_NUDGE, True, ["BOT_1"])
    ev = make_event()
    res = N.apply_nudge_event(ev, info, Text=Text)
    check("普通事件 → 转 notice", res == N.RESULT_CONVERTED and ev.message.is_notice
          and ev.message.is_mentioned, res)
    check("正文 = OneBot 同款", ev.message.chain[0].text == "[Poke 用户USER_1(小华)戳一戳你]",
          ev.message.chain[0].text)
    check("raw 带 notify/poke 兼容字段",
          ev.message.raw_message.get("notice_type") == "notify"
          and ev.message.raw_message.get("sub_type") == "poke"
          and ev.message.raw_message.get("user_id") == "USER_1"
          and ev.message.raw_message.get("qqbot_nudge") is True,
          str(ev.message.raw_message)[:120])
    check("group_nickname 来自 member_nickname（不覆盖 nickname）",
          ev.message.sender.group_nickname == "华哥"
          and ev.message.sender.nickname == "小华")
    check("raw 不含 member_nickname 当名字",
          ev.message.raw_message.get("action") == "戳一戳")

    # 原生已处理（PR #602 形态）：硬编码 戳了戳 → 换成真实 action；补 raw；不重发
    nat = make_event("[Poke 用户USER_1(小华)戳了戳你]", is_notice=True)
    nat.message.is_mentioned = True
    res2 = N.apply_nudge_event(nat, info, Text=Text)
    check("原生事件：判定 native（不重复转换）", res2 == N.RESULT_NATIVE)
    check("原生事件：正文换成真实 action",
          nat.message.chain[0].text == "[Poke 用户USER_1(小华)戳一戳你]",
          nat.message.chain[0].text)
    check("原生事件：补上 OneBot 兼容 raw",
          isinstance(nat.message.raw_message, dict)
          and nat.message.raw_message.get("sub_type") == "poke")
    check("原生事件：group_nickname 补上", nat.message.sender.group_nickname == "华哥")

    # 机器人发起：丢弃；原生 notice 则清 mention
    bi = N.parse_nudge({**GROUP_NUDGE, "nudge": {**GROUP_NUDGE["nudge"],
                                                 "from": {**GROUP_NUDGE["nudge"]["from"], "bot": True}}},
                       True, ["BOT_1"])
    evb = make_event()
    check("机器人发起的戳：drop", N.apply_nudge_event(evb, bi, Text=Text) == N.RESULT_DROP)
    evn = make_event("[Poke 用户USER_1(小华)戳了戳你]", is_notice=True)
    evn.message.is_mentioned = True
    N.apply_nudge_event(evn, bi, Text=Text)
    check("原生 + 机器人发起：清掉 mention（不唤醒）", evn.message.is_mentioned is False)

    # 戳别人：env/ignore → drop；context 保持非唤醒普通消息
    oi = N.parse_nudge({**GROUP_NUDGE, "nudge": {**GROUP_NUDGE["nudge"],
                                                  "to": {"id": "USER_2", "member_openid": "USER_2",
                                                         "username": "小刚", "is_you": False}}},
                       True, ["BOT_1"])
    evo = make_event()
    check("戳别人（env 模式）→ drop（只进群动态）",
          N.apply_nudge_event(evo, oi, others_mode="env", Text=Text) == N.RESULT_DROP)
    evc = make_event()
    rc = N.apply_nudge_event(evc, oi, others_mode="context", Text=Text)
    check("戳别人（context）→ 非唤醒普通消息",
          rc == N.RESULT_CONTEXT and not evc.message.is_notice
          and not evc.message.is_mentioned)
    check("context 的 raw 不带 notify/poke（不误报骚扰）",
          "notice_type" not in (evc.message.raw_message or {}))


def test_nudge_env():
    print("\n[3] 群动态（群友互戳）摘要")
    store = N.NudgeEnvStore(fresh_seconds=300, max_events=20, max_chars=800)
    a = {"to_self": False, "actor_id": "A", "actor_name": "阿明", "target_id": "T",
         "target_name": "小刚", "action": "戳一戳", "suffix": "", "bot_sender": False}
    b = {**a, "actor_id": "B", "actor_name": "小红"}
    now = 1000.0
    store.add("qqo:gm:G1", a, now=now)
    store.add("qqo:gm:G1", a, now=now + 1)
    store.add("qqo:gm:G1", a, now=now + 2)
    out = store.render("qqo:gm:G1", now=now + 3)
    check("同人连戳合并 ×3", "×3" in out and "阿明" in out and "小刚" in out, out)
    check("块头 [群动态·截至 HH:MM]", out.startswith("[群动态·截至 "), out)
    store2 = N.NudgeEnvStore()
    store2.add("s", a, now=now)
    store2.add("s", b, now=now + 1)
    store2.add("s", a, now=now + 2)
    out2 = store2.render("s", now=now + 3)
    check("多人戳同一目标列名", "阿明" in out2 and "小红" in out2 and "（共" in out2, out2)
    out3 = store2.render("s", now=now + 400)
    check("新鲜期过后自动消失", out3 == "", out3)
    # 截断：超长内容整条删旧
    store3 = N.NudgeEnvStore(fresh_seconds=300, max_chars=80)
    for i in range(6):
        store3.add("x", {**a, "target_id": f"T{i}", "target_name": f"目标{i}长名字" * 3}, now=now + i)
    out4 = store3.render("x", now=now + 10)
    check("超字数上限：从最旧整条删除", len(out4) <= 80 or out4.count("\n") <= 1, str(len(out4)))


# --------------------------------------------------------------------------- #
# 2. 生命周期事件
# --------------------------------------------------------------------------- #
import lifecycle as L  # noqa: E402


def test_lifecycle():
    print("\n[4] 生命周期事件描述")
    cases = [
        (L.EVENT_GROUP_MEMBER_ROLE_CHANGE,
         {"group_openid": "G", "member_openid": "U", "op_member_openid": "O",
          "member_role": "admin", "previous_member_role": "member"}, True, "管理员", True),
        (L.EVENT_GROUP_BOT_PERMISSION_CHANGE,
         {"group_openid": "G", "op_member_openid": "O",
          "changes": [{"permission": "recall_others_message", "enabled": True}]},
         True, "撤回他人消息 开启", True),
        (L.EVENT_GROUP_BOT_RECV_SCOPE_CHANGE,
         {"group_openid": "G", "op_member_openid": "O",
          "recv_msg_setting": "only_mention", "previous_recv_msg_setting": "all"},
         True, "全量桥接能力会失效", True),
        (L.EVENT_GROUP_BOT_PROACTIVE_MSG_CHANGE,
         {"group_openid": "G", "allow_proactive_msg": False,
          "previous_allow_proactive_msg": True}, True, "允许 → 禁止", True),
        (L.EVENT_GROUP_ADD_ROBOT, {"group_openid": "G", "op_member_openid": "O"},
         True, "添加到本群", True),
        (L.EVENT_GROUP_DEL_ROBOT, {"group_openid": "G", "op_member_openid": "O"},
         True, "移出本群", True),
        (L.EVENT_FRIEND_ADD, {"openid": "U", "scene": 1003, "scene_param": "abc"},
         False, "添加了机器人好友", True),
        (L.EVENT_FRIEND_DEL, {"openid": "U"}, False, "删除了机器人好友", True),
        (L.EVENT_C2C_MSG_RECEIVE, {"openid": "U"}, False, "开启了接收机器人的主动消息", False),
        (L.EVENT_C2C_MSG_REJECT, {"openid": "U"}, False, "关闭了", False),
        (L.EVENT_SUBSCRIBE_MESSAGE_STATUS,
         {"openid": "U", "result": [{"template_id": 1, "op": 1, "subscribe_id": "sub"}]},
         False, "允许订阅", False),
    ]
    for name, body, is_group, needle, wake in cases:
        info = L.describe_event(name, body)
        ok = info is not None and (needle in info[0]) and info[1] == is_group \
            and info[4] == wake
        check(f"{name}: 文案/群否/唤醒", ok, repr(info))
    obj = SimpleNamespace(timestamp=1, group_openid="G", op_member_openid="O")
    check("body_of 把 botpy 对象转 dict",
          L.body_of(obj).get("group_openid") == "G")
    check("NEEDS_PARSER 是 botpy 缺失的那 5 个",
          set(L.NEEDS_PARSER) == {
              "group_member_role_change", "group_bot_permission_change",
              "group_bot_recv_scope_change", "group_bot_proactive_msg_change",
              "subscribe_message_status"})


# --------------------------------------------------------------------------- #
# 3. 禁言状态（不陈旧）
# --------------------------------------------------------------------------- #
import mute_state as M  # noqa: E402


def test_mute():
    print("\n[5] 禁言状态（绝不陈旧）")
    st = M.MuteStateStore(unknown_ttl=60, max_ttl=600)
    st.note_failure("qqo", "G1", now=100.0)
    check("失败后记录禁言", st.is_muted("qqo", "G1", now=101.0))
    check("提示文本含剩余时间",
          "被禁言" in st.prompt_text("qqo", "G1", now=101.0)
          and "约剩" in st.prompt_text("qqo", "G1", now=101.0))
    check("到期后自动不再提示（不陈旧）",
          not st.is_muted("qqo", "G1", now=161.0)
          and st.prompt_text("qqo", "G1", now=161.0) == "")
    st.note_failure("qqo", "G2", now=200.0)
    st.note_success("qqo", "G2")
    check("发送成功立即清除", not st.is_muted("qqo", "G2", now=201.0))
    st.note_failure("qqo", "G3", expire_at="2099-01-01T00:00:00+08:00", now=300.0)
    check("API 到期时间封顶（不会一小时以上还提醒）",
          st.is_muted("qqo", "G3", now=300.0) and not st.is_muted("qqo", "G3", now=300.0 + 601))
    check("错误码识别", M.is_mute_error("Failed (40054002)") and M.is_mute_error("x 850018 y"))


# --------------------------------------------------------------------------- #
# 4. 卡片 / 自动建议 / 标记提取
# --------------------------------------------------------------------------- #
import rich_content as R  # noqa: E402


def test_extras_rich():
    print("\n[6] 图文卡片 / 自动建议")
    card = R.validate_card("", {"title": "标题", "description": "描述",
                                "url": "https://a.example/x",
                                "pic_url": "https://a.example/p.png"})
    check("卡片校验通过", card and card["type"] == "tuwen"
          and card["content"]["title"] == "标题")
    check("卡片：http 链接拒绝", R.validate_card("", {"title": "t", "description": "d",
                                                      "url": "http://a.b"}) is None)
    check("卡片：标题超长拒绝", R.validate_card("", {"title": "x" * 51, "description": "d",
                                                     "url": "https://a.b"}) is None)
    check("建议：切片校验（≤3 条、≤20 字）",
          R.validate_suggest("a|b|c|d") == ["a", "b", "c"]
          and R.validate_suggest("x" * 21 + "|ok") == ["ok"])
    chain = [R.CardMarker(card), R.SuggestMarker(["A", "B"])]
    md, kb, got_card, got_sug, changed = R.split_outgoing_markers(chain)
    check("split_outgoing_markers 提取卡片与建议",
          changed and got_card == card and got_sug == ["A", "B"] and md is None and kb is None)
    check("标记元素都是 Text 子类（不会吐 Unsupported）",
          isinstance(chain[0], R.Text) and isinstance(chain[1], R.Text))


# --------------------------------------------------------------------------- #
# 5. api_send：卡片 / 建议
# --------------------------------------------------------------------------- #
import api_send as A  # noqa: E402


def test_api_send_extras():
    print("\n[7] api_send：卡片 / 建议")

    class FakeOrig:
        def __init__(self, fail_once=False):
            self.calls = []
            self.fail_once = fail_once

        async def __call__(self, *args, **kwargs):
            self.calls.append(kwargs)
            if self.fail_once and len(self.calls) == 1 and kwargs.get("card"):
                raise RuntimeError("304061 卡片被拒")
            return {"id": "MID-1"}

    class Log:
        def __getattr__(self, name):
            return lambda *a, **k: None

    patcher = A.ApiSendPatcher(SimpleNamespace(md_drop_reference=True, at_mode="native",
                                               reply_at_mode="inherit", markdown_enabled=True),
                               Log())
    orig = FakeOrig(fail_once=True)
    tok = A.PENDING_CARD.set({"type": "tuwen", "content": {"title": "T", "description": "D",
                                                           "url": "https://x.y"}})
    try:
        asyncio.get_event_loop().run_until_complete(
            patcher._send(None, orig, True, {}, _client=None, group_openid="G1",
                          content="x", msg_type=0))
    finally:
        A.PENDING_CARD.reset(tok)
    check("卡片：先按 msg_type=8 发", orig.calls[0].get("msg_type") == 8
          and orig.calls[0].get("card"), str(orig.calls))
    check("卡片被拒：退回纯文本+链接（不丢消息）",
          orig.calls[-1].get("msg_type") == 0 and "https://x.y" in str(orig.calls[-1].get("content")))

    # 非"卡片被拒"类异常（如网络超时）必须原样抛出，不能回退成第二条纯文本（防重复发送）
    class BoomOrig:
        def __init__(self):
            self.calls = []

        async def __call__(self, *args, **kwargs):
            self.calls.append(kwargs)
            raise RuntimeError("50055001 消息发送异常，请稍后重试")

    boom = BoomOrig()
    tok = A.PENDING_CARD.set({"type": "tuwen", "content": {"title": "T", "description": "D",
                                                           "url": "https://x.y"}})
    try:
        _raised = False
        try:
            asyncio.get_event_loop().run_until_complete(
                patcher._send(None, boom, True, {}, _client=None, group_openid="G1",
                              content="x", msg_type=0))
        except RuntimeError:
            _raised = True
    finally:
        A.PENDING_CARD.reset(tok)
    check("卡片遇网络/平台异常：原样抛出、不重复发纯文本",
          _raised and len(boom.calls) == 1, f"raised={_raised} calls={len(boom.calls)}")

    # 图片转存失败（50035007 / 文案"图片转存失败"）：自行转存失败 → 回退纯文本+链接
    import md_media as MDM

    class TransferOrig:
        def __init__(self):
            self.calls = []

        async def __call__(self, *args, **kwargs):
            self.calls.append(kwargs)
            if kwargs.get("card"):
                raise RuntimeError("图片转存失败，请稍后重试")
            return {"id": "TXT-OK"}

    _old_upload = MDM.upload_remote_to_public_url
    _calls_rehost = []

    async def _rehost_none(client, target, is_group, url, logger=None, timeout=30.0):
        _calls_rehost.append(url)
        return None

    MDM.upload_remote_to_public_url = _rehost_none
    tr = TransferOrig()
    tok = A.PENDING_CARD.set({"type": "tuwen", "content": {
        "title": "T", "description": "D", "url": "https://x.y",
        "pic_url": "https://img.example/a.png"}})
    try:
        asyncio.get_event_loop().run_until_complete(
            patcher._send(None, tr, True, {}, _client=object(), group_openid="G1",
                          content="x", msg_type=0))
    finally:
        A.PENDING_CARD.reset(tok)
        MDM.upload_remote_to_public_url = _old_upload
    check("卡片图片转存失败：试过自行转存 → 失败后回退纯文本+链接",
          _calls_rehost == ["https://img.example/a.png"]
          and len(tr.calls) == 2 and tr.calls[-1].get("msg_type") == 0
          and "https://x.y" in str(tr.calls[-1].get("content")),
          f"rehost={_calls_rehost} calls={len(tr.calls)}")

    # 自行转存成功 → 用新 pic_url 重发卡片（不回退纯文本）
    class TransferThenOk:
        def __init__(self):
            self.calls = []

        async def __call__(self, *args, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                raise RuntimeError("图片转存失败，请稍后重试")
            return {"id": "CARD-OK"}

    async def _rehost_ok(client, target, is_group, url, logger=None, timeout=30.0):
        return "https://cos.example/new.png"

    MDM.upload_remote_to_public_url = _rehost_ok
    tr2 = TransferThenOk()
    tok = A.PENDING_CARD.set({"type": "tuwen", "content": {
        "title": "T", "description": "D", "url": "https://x.y",
        "pic_url": "https://img.example/a.png"}})
    try:
        res2 = asyncio.get_event_loop().run_until_complete(
            patcher._send(None, tr2, True, {}, _client=object(), group_openid="G1",
                          content="x", msg_type=0))
    finally:
        A.PENDING_CARD.reset(tok)
        MDM.upload_remote_to_public_url = _old_upload
    got2 = tr2.calls[-1] if tr2.calls else {}
    check("卡片图片转存失败：自行转存成功 → 用新地址重发卡片",
          len(tr2.calls) == 2 and got2.get("msg_type") == 8
          and (got2.get("card") or {}).get("content", {}).get("pic_url")
          == "https://cos.example/new.png" and res2.get("id") == "CARD-OK",
          str(got2)[:160])
    # 建议：只 C2C
    orig2 = FakeOrig()
    tok = A.PENDING_SUGGEST.set(["聊聊天气", "长" * 30, "看书"])
    try:
        asyncio.get_event_loop().run_until_complete(
            patcher._send(None, orig2, False, {}, _client=None, openid="U1",
                          content="hi", msg_type=0))
    finally:
        A.PENDING_SUGGEST.reset(tok)
    got = orig2.calls[0].get("suggest_prompt")
    check("建议：C2C 挂 suggest_prompt，超长丢弃",
          got == [{"text": "聊聊天气"}, {"text": "看书"}], repr(got))
    orig3 = FakeOrig()
    tok = A.PENDING_SUGGEST.set(["A"])
    try:
        asyncio.get_event_loop().run_until_complete(
            patcher._send(None, orig3, True, {}, _client=None, group_openid="G1",
                          content="hi", msg_type=0))
    finally:
        A.PENDING_SUGGEST.reset(tok)
    check("建议：群聊忽略", "suggest_prompt" not in orig3.calls[0])

    # ---- 真实 botpy 1.2.x 签名兼容：card / suggest_prompt 必须走 HTTP 直发 ----
    class StrictOrig:
        """模拟 botpy 的 post_*_message：显式参数，不接受 card/suggest_prompt。"""
        def __init__(self):
            self.calls = []

        async def __call__(self, group_openid=None, openid=None, msg_type=0, content=None,
                           embed=None, ark=None, message_reference=None, media=None,
                           msg_id=None, msg_seq=1, event_id=None, markdown=None,
                           keyboard=None):
            self.calls.append({"group_openid": group_openid, "openid": openid,
                               "msg_type": msg_type, "content": content})
            return {"id": "MID-STRICT"}

    class FakeHTTP:
        def __init__(self):
            self.reqs = []

        async def request(self, route, **kw):
            self.reqs.append({"url": route.url, "json": kw.get("json")})
            return {"id": "MID-HTTP"}

    class FakeClient:
        def __init__(self):
            self.http = FakeHTTP()
            self.api = SimpleNamespace(post_group_message=StrictOrig(),
                                       post_c2c_message=StrictOrig(),
                                       _http=self.http)

    client = FakeClient()
    strict = client.api.post_group_message
    tok = A.PENDING_CARD.set({"type": "tuwen", "content": {"title": "T", "description": "D",
                                                           "url": "https://x.y"}})
    try:
        res = asyncio.get_event_loop().run_until_complete(
            patcher._send(None, strict, True, {}, _client=client, group_openid="G1",
                          content="x", msg_type=0))
    finally:
        A.PENDING_CARD.reset(tok)
    req = client.http.reqs[-1] if client.http.reqs else {}
    body = req.get("json") or {}
    check("卡片：botpy 签名下走 HTTP 直发（不把 card 传给 botpy）",
          not strict.calls and "/v2/groups/G1/messages" in str(req.get("url"))
          and body.get("msg_type") == 8 and body.get("card")
          and body.get("group_openid") == "G1", f"{req} / strict={strict.calls}")
    check("卡片：HTTP 直发返回结果被原样带回", isinstance(res, dict) and res.get("id") == "MID-HTTP",
          str(res))

    # 建议（C2C）也必须走 HTTP 直发
    strict2 = client.api.post_c2c_message
    tok = A.PENDING_SUGGEST.set(["聊聊天气"])
    try:
        asyncio.get_event_loop().run_until_complete(
            patcher._send(None, strict2, False, {}, _client=client, openid="U1",
                          content="hi", msg_type=0))
    finally:
        A.PENDING_SUGGEST.reset(tok)
    body2 = (client.http.reqs[-1].get("json") if client.http.reqs else {}) or {}
    check("建议：botpy 签名下走 HTTP 直发并带 suggest_prompt",
          not strict2.calls and "/v2/users/U1/messages" in str(client.http.reqs[-1].get("url"))
          and body2.get("suggest_prompt") == [{"text": "聊聊天气"}]
          and body2.get("openid") == "U1", str(body2))

    # 无额外字段时仍走原 botpy 方法（零行为变化）
    n_before = len(client.http.reqs)
    strict3 = client.api.post_group_message
    asyncio.get_event_loop().run_until_complete(
        patcher._send(None, strict3, True, {}, _client=client, group_openid="G1",
                      content="plain", msg_type=0))
    check("普通文本：仍走原 botpy 方法（不走 HTTP 直发）",
          len(strict3.calls) == 1 and len(client.http.reqs) == n_before,
          f"strict={len(strict3.calls)} http={len(client.http.reqs)}")


# --------------------------------------------------------------------------- #
# 6. 被动回复窗口补丁（自检让位 / 5 vs 50）
# --------------------------------------------------------------------------- #
def test_reply_window():
    print("\n[8] 被动回复窗口对齐")
    import v3_support as V3

    class FakeIm:
        def __init__(self):
            self._reply_received_at = {}
            self._reply_msg_seqs = {}

        def _reply_is_valid(self, is_group, target_id, message_id):
            received_at = self._reply_received_at.get((is_group, target_id, message_id))
            max_age, max_replies = (300, 5) if is_group else (3600, 4)
            return (received_at is None or time.monotonic() - received_at < max_age) \
                and self._reply_msg_seqs.get((is_group, target_id, message_id), 0) < max_replies

    class FakePlugin:
        def __init__(self):
            self.roles = {}

        def group_role_for(self, adapter, gid):
            return self.roles.get((adapter, gid), "")

    class Log:
        def __getattr__(self, name):
            return lambda *a, **k: None

    plugin = FakePlugin()
    enh = V3.V3Enhancer(plugin, Log())
    im = FakeIm()
    im._reply_received_at[(True, "G1", "M1")] = time.monotonic() - 600  # 10 分钟前
    check("核心旧判据：10 分钟前判过期", im._reply_is_valid(True, "G1", "M1") is False)
    enh._install_reply_window({"im": im, "adapter_name": "qqo"})
    check("打补丁后：10 分钟内仍可被动回复（60 分钟窗口）",
          im._reply_is_valid(True, "G1", "M1") is True)
    im._reply_msg_seqs[(True, "G1", "M1")] = 5
    check("普通机器人群：第 6 次判过期（5 次上限）", im._reply_is_valid(True, "G1", "M1") is False)
    plugin.roles[("qqo", "G1")] = "admin"
    check("管理员群：第 6 次仍有效（50 次上限）", im._reply_is_valid(True, "G1", "M1") is True)
    im._reply_msg_seqs[(True, "G1", "M1")] = 50
    check("管理员群：第 51 次判过期", im._reply_is_valid(True, "G1", "M1") is False)
    check("单聊规则不动（4 次）",
          (im._reply_msg_seqs.__setitem__((False, "U1", "D1"), 4) or True)
          and im._reply_is_valid(False, "U1", "D1") is False)


# --------------------------------------------------------------------------- #
# 7. 多适配器：V3Enhancer 状态隔离
# --------------------------------------------------------------------------- #
def test_multi_adapter():
    print("\n[9] 多适配器状态隔离")
    import v3_support as V3

    class Log:
        def __getattr__(self, name):
            return lambda *a, **k: None

    class FakePlugin:
        pass

    enh = V3.V3Enhancer(FakePlugin(), Log())

    class FakeAdapter:
        def __init__(self, name):
            self.info = SimpleNamespace(name=name)
            self.published = []

        def publish(self, event):
            self.published.append(event)

    class FakeIm:
        def __init__(self):
            self._parser = SimpleNamespace(nickname=lambda *a: "x")
            self._handle_direct_message = None

        async def _handle_message(self, *a, **k):
            return None

    for n, nm in (("a", "q1"), ("b", "q2")):
        ad = FakeAdapter(nm)
        prof = SimpleNamespace(im_capability=FakeIm())
        enh.install(ad, n, prof)
    check("两个适配器各有一份状态",
          set(enh._patched) == {"a", "b"}
          and enh._patched["a"]["adapter"] is not enh._patched["b"]["adapter"])
    check("adapter_name 各自正确",
          enh._patched["a"]["adapter_name"] == "q1"
          and enh._patched["b"]["adapter_name"] == "q2")
    _restored = enh.restore("a")
    check("restore 只还原指定适配器", _restored >= 1, str(_restored))
    check("restore 后另一个仍在", "b" in enh._patched and "a" not in enh._patched)


# --------------------------------------------------------------------------- #
# 8. 工具输出（用户资料 / 群公告 / 分享链接 / bot_state 权限）
# --------------------------------------------------------------------------- #
def test_tools():
    print("\n[10] 新工具输出格式")
    import admin_tools as AT

    def make_tool(cls, responses, identities=None):
        ctx = SimpleNamespace(_bridge_identities=identities, _bridge_avatar_cfg={"enabled": False})
        t = cls(ctx=ctx)

        async def _request(event, method, path, _params=None, _json=None, **kw):
            for key, val in responses.items():
                if key in path:
                    return val
            return {}

        t._request = _request
        return t

    ev_group = SimpleNamespace(
        session=SimpleNamespace(session_id="G1", session_type="gm", adapter_name="qqo"),
        message=SimpleNamespace(sender=SimpleNamespace(user_id="U1")),
        is_group_message=lambda: True,
    )
    t = make_tool(AT.GetQQUserInfoTool, {"/v2/users/": {
        "username": "小华", "avatar": "https://a.b/x.png",
        "allow_proactive_msg": True, "union_openid": "UNION1"}})
    out = asyncio.get_event_loop().run_until_complete(t.execute(ev_group))
    check("用户资料：昵称/编号/头像/主动消息/统一标识",
          "昵称：小华" in out and "编号：U1" in out and "头像：https://a.b/x.png" in out
          and "允许主动消息：是" in out and "统一标识：UNION1" in out, out)

    t2 = make_tool(AT.GetQQGroupAnnouncesTool, {"/announces": {"announces": [
        {"content": "入群须知1", "type": "instruction", "pinned": False},
        {"content": "周末活动", "type": "announcement", "pinned": True,
         "publisher_name": "群主", "publish_time": "2026-12-01T00:00:00+08:00",
         "read_count": 12}], "next_cursor": "CUR2"}})
    out2 = asyncio.get_event_loop().run_until_complete(t2.execute(ev_group))
    check("群公告：须知/公告/置顶/游标",
          "入群须知" in out2 and "【置顶】公告：周末活动" in out2 and "下一页游标：CUR2" in out2, out2)

    t3 = make_tool(AT.CreateQQShareLinkTool, {"/v2/generate_url_link": {
        "data": {"url": "https://qun.qq.com/x"}}})
    ev_dm = SimpleNamespace(session=SimpleNamespace(session_id="U1", session_type="dm",
                                                    adapter_name="qqo"),
                            is_group_message=lambda: False)
    out3 = asyncio.get_event_loop().run_until_complete(
        t3.execute(ev_dm, callback_data="abc"))
    check("分享链接：返回 URL", "https://qun.qq.com/x" in out3, out3)

    t4 = make_tool(AT.GetQQBotStateTool, {"/bot_state": {
        "recv_msg_setting": "all", "allow_proactive_msg": True, "member_role": "admin",
        "admin_permissions": [{"permission": "remove_member", "group_authorized": True},
                              {"permission": "at_all_members", "group_authorized": False}],
        "joined_at": "2026-10-01"}})
    calls = []
    t4.ctx._bridge_remember_role = lambda *a: calls.append(a)
    out4 = asyncio.get_event_loop().run_until_complete(t4.execute(ev_group))
    check("bot_state：展示管理员权限项",
          "管理员权限项" in out4 and "移除成员 ✅" in out4 and "@全体成员 ❌" in out4, out4)
    check("bot_state：顺带记住群角色", calls and calls[0][2] == "admin", str(calls))

    names = [c.name for c in AT.build_tools({
        "recall_enabled": True, "group_info_enabled": True, "member_query_enabled": True,
        "receive_files": False, "bot_state_enabled": True,
        "user_info_enabled": True, "group_announce_enabled": True, "share_link_enabled": True,
        "admin_tools_enabled": False})]
    check("需要权限的开关关闭时不注册管理工具",
          "get_qq_user_info" in names and "get_qq_group_info" in names
          and "create_qq_invite_link" in names and "manage_qq_group_admin" not in names, str(names))


# --------------------------------------------------------------------------- #
# 9. 分片上传 / 素材管理（mock）
# --------------------------------------------------------------------------- #
def test_chunked_and_material():
    print("\n[11] 分片上传 / 素材管理")
    import media_types as MT
    check("分片阈值 4.5MB", MT._CHUNK_THRESHOLD == 4_500_000)
    check("分片 Content-Type 映射",
          MT._mime_for_upload(1, b"\x89PNG\r\n\x1a\n" + b"0" * 16, "a.png") == "image/png"
          and MT._mime_for_upload(2, b"", "a.mp4") == "video/mp4"
          and MT._mime_for_upload(3, b"", "a.silk") == "audio/silk"
          and MT._mime_for_upload(4, b"", "a.bin") == "application/octet-stream")

    class FakeHTTP:
        def __init__(self):
            self.calls = []

        async def request(self, route, **kw):
            self.calls.append((route.method, route.path, kw.get("json")))
            if "upload_prepare" in route.path:
                return {"upload_id": "UP1", "parts": [
                    {"index": 0, "block_size": 6, "presigned_url": "https://cos/p0"},
                    {"index": 1, "block_size": 4, "presigned_url": "https://cos/p1"}]}
            if "/files" in route.path:
                return {"file_info": "FI", "id": "MID"}
            return {}

    class FakeApi:
        def __init__(self):
            self._http = FakeHTTP()

    api = FakeApi()
    orig_sess = None
    try:
        import aiohttp
        orig_sess = aiohttp.ClientSession

        class _Resp:
            def __init__(self, status=200):
                self.status = status

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _Sess:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def put(self, url, data=None, headers=None):
                return _Resp(200)

        aiohttp.ClientSession = _Sess
        res = asyncio.get_event_loop().run_until_complete(
            MT._chunked_upload(api, "G1", True, b"0123456789", "big.bin", 4))
        check("分片上传：返回合并结果", res == {"file_info": "FI", "id": "MID"}, repr(res))
        paths = [c[1] for c in api._http.calls]
        check("分片上传：prepare → part_finish×2 → 合并",
              any("upload_prepare" in p for p in paths)
              and sum("upload_part_finish" in p for p in paths) == 2
              and any(p.endswith("/files") for p in paths), str(paths))
    finally:
        if orig_sess is not None:
            import aiohttp
            aiohttp.ClientSession = orig_sess

    # 素材管理
    import md_media as MD
    MD._MATERIAL_CACHE.clear()
    MD._MATERIAL_CACHE_PATH = None

    class MatHTTP:
        def __init__(self):
            self.calls = []

        async def request(self, route, **kw):
            self.calls.append((route.method, route.path, kw.get("json")))
            if "prepare" in route.path:
                return {"upload_id": "U1", "presigned_url": "https://cos/m", "expires_in": 60}
            if "complete" in route.path:
                return {"image_id": "I1", "url": "qqbot-media://image/v1/TOKEN",
                        "ttl": 7776000}
            return {}

    class MatApi:
        def __init__(self):
            self._http = MatHTTP()

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    try:
        import aiohttp
        orig_sess = aiohttp.ClientSession

        class _Resp2:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _Sess2:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def put(self, url, data=None, headers=None):
                return _Resp2()

        aiohttp.ClientSession = _Sess2
        mat_api = MatApi()
        url1 = asyncio.get_event_loop().run_until_complete(
            MD._material_try_upload(SimpleNamespace(api=mat_api), png, "a.png"))
        n_calls = len(mat_api._http.calls)
        url2 = asyncio.get_event_loop().run_until_complete(
            MD._material_try_upload(SimpleNamespace(api=mat_api), png, "a.png"))
        check("素材管理：上传得到 qqbot-media:// 引用",
              url1 == "qqbot-media://image/v1/TOKEN", repr(url1))
        check("素材管理：同内容第二次命中缓存（不再上传）",
              url2 == url1 and len(mat_api._http.calls) == n_calls)
    finally:
        if orig_sess is not None:
            import aiohttp
            aiohttp.ClientSession = orig_sess
        MD._MATERIAL_CACHE.clear()


# --------------------------------------------------------------------------- #
# 10. @全体 / 戳一戳提示词文案
# --------------------------------------------------------------------------- #
def test_at_all_and_prompts():
    print("\n[12] @全体 / 提示词")
    import qqbot_bridge as B
    check("strip_at_markup 把 <qqbot-at-everyone /> 换成 @全体成员",
          B.strip_at_markup("a <qqbot-at-everyone /> b") == "a @全体成员 b")
    fixed, changed = B.render_plain_at("a <qqbot-at-everyone /> b", lambda p: p)
    check("render_plain_at 同样降级", changed and "@全体成员" in fixed, fixed)
    import rich_content as RC
    check("markdown 描述含官方指令标签说明",
          "qqbot-cmd-enter" in RC.MARKDOWN_TAG_DESCRIPTION
          and "qqbot-cmd-input" in RC.MARKDOWN_TAG_DESCRIPTION)
    check("卡片/建议标签描述存在",
          "card" in RC.CARD_TAG_DESCRIPTION and "suggest" in RC.SUGGEST_TAG_DESCRIPTION)



def test_2x_nudge_path():
    print("\n[13] 2.x 路径的戳一戳（_handle_nudge_v2）")
    import main as bridge_main  # noqa: F401
    import smoke_v3 as S

    a = S.make_adapter()
    plugin = S.make_plugin(a)

    class StubInfo:
        name = "qqo"
        platform = "QQ Official"

    class StubText:
        def __init__(self, text):
            self.text = text
            self.repr = text

    class StubAdapter:
        def __init__(self, allow=True):
            self.info = StubInfo()
            self.app_id = "102000001"
            self._group_reply_ids = {}
            self._direct_reply_ids = {}
            self.published = []
            self.allow = allow

        def publish(self, event):
            self.published.append(event)

        def _is_allowed(self, target_id, is_group):
            return self.allow

        def _remember_reply_id(self, is_group, target_id, message_id):
            return "qqo-" + str(message_id)[:6]

        def _message_chain(self, body, is_group, target_id):
            return [StubText(body.get("content") or "")]

    stub = StubAdapter()
    body = {
        "id": "N1", "group_openid": "G1", "message_type": 104, "content": "小华戳了戳你",
        "author": {"id": "U1", "member_openid": "U1", "username": "小华",
                   "member_nickname": "华哥"},
        "nudge": {"from": {"id": "U1", "member_openid": "U1", "username": "小华",
                           "member_nickname": "华哥"},
                  "to": {"id": "B1", "member_openid": "B1", "is_you": True,
                         "username": "机器人"},
                  "action": "戳一戳"},
    }
    plugin._handle_nudge_v2(stub, "qqo", body, True)
    check("2.x：发布 1 个 notice 事件", len(stub.published) == 1
          and stub.published[0].message.is_notice
          and stub.published[0].message.is_mentioned)
    ev = stub.published[0]
    check("2.x：正文用真实 action + username",
          ev.message.chain[0].text == "[Poke 用户U1(小华)戳一戳你]",
          ev.message.chain[0].text)
    check("2.x：raw 兼容字段 + group_nickname",
          (ev.message.raw_message or {}).get("sub_type") == "poke"
          and ev.message.sender.group_nickname == "华哥")
    plugin._handle_nudge_v2(stub, "qqo", body, True)
    check("2.x：同 id 重复 → 不重复发布", len(stub.published) == 1)

    # 戳别人（env）：不发布，进群动态
    other = {**body, "id": "N2",
             "nudge": {**body["nudge"],
                       "to": {"id": "U2", "member_openid": "U2", "is_you": False,
                              "username": "小刚"}}}
    plugin._handle_nudge_v2(stub, "qqo", other, True)
    check("2.x：戳别人不发布", len(stub.published) == 1)
    check("2.x：戳别人进群动态",
          "小华" in plugin.nudge_env.render("qqo:gm:G1"))

    # 缺 author 时用 nudge.from 兜底
    no_author = {k: v for k, v in body.items() if k != "author"}
    no_author["id"] = "N3"
    plugin._handle_nudge_v2(stub, "qqo", no_author, True)
    check("2.x：缺 author 用 nudge.from 兜底",
          len(stub.published) == 2
          and stub.published[1].message.sender.user_id == "U1")


def main():
    test_nudge_parse()
    test_nudge_apply()
    test_nudge_env()
    test_lifecycle()
    test_mute()
    test_extras_rich()
    test_api_send_extras()
    test_reply_window()
    test_multi_adapter()
    test_tools()
    test_chunked_and_material()
    test_at_all_and_prompts()
    test_2x_nudge_path()
    print()
    print(f"PASSED ({PASS})" if not FAIL else f"{FAIL} FAILED (ok={PASS})")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
