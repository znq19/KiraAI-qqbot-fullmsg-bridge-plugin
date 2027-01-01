"""v1.7.0 工具合并审计：7 个工具 / 合并后行为 / 门禁 / 描述 / 预算。

覆盖：
  1. 默认与全开工具集合（7 个工具名）
  2. get_qq_group_info：include 分段（info / announces / bot_state）、默认只 info、门禁
  3. get_qq_user_info：openid 资料 / keyword 搜人 / 门禁
  4. manage_qq_group_admin：12 个 action 全部可达（报文级）、细项门禁、未知 action
  5. recall_qq_msg：admin_recall_others 门禁（他人消息拦 / 自己的放行 / 未知放行）
  6. qq_button：target 统一解析（#编号 / qqo- / 活动名 / 按钮 id）
  7. <markdown suggest="..."> 折入：MarkdownTag 产出 MarkdownText+SuggestMarker；描述只在开启时追加
  8. 描述审计：无冗余否定/错误码；必要关键词仍在
  9. 体积预算：工具 < 4.5k 字符；标签 < 1.2k 字符
"""

import asyncio
import json
import os
import sys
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

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {extra}")


class FakeHTTP:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    async def request(self, route, **kw):
        self.calls.append({"method": route.method, "path": route.path,
                           "url": route.url, "json": kw.get("json"),
                           "params": kw.get("params")})
        for key, val in self.responses.items():
            if key in route.path:
                if isinstance(val, Exception):
                    raise val
                return val
        return {}


class FakeClient:
    def __init__(self, http):
        self.api = SimpleNamespace(_http=http)
        self._connection = None


class FakeAdapter:
    def __init__(self, http, name="qqo"):
        self.info = SimpleNamespace(name=name, platform="QQ Official")
        self.client = FakeClient(http)
        self._group_reply_ids = {}
        self._direct_reply_ids = {}
        self._sent_message_ids = set()
        self._received_messages = {}
        self.app_id = "APP1"

    def get_client(self):
        return self.client

    def _is_allowed(self, *a, **k):
        return True


class FakeCtx:
    def __init__(self, adapter, plugin=None):
        self.adapter_mgr = SimpleNamespace(get_adapter=lambda n: adapter)
        self._bridge_plugin = plugin
        self._bridge_identities = None


def _plugin(**flags):
    defaults = dict(
        admin_mute=True, admin_mute_state=True, admin_join_approval=True,
        admin_kick=True, admin_member_roster=True, admin_blacklist=True,
        admin_recall_others=False, group_info_enabled=True,
        group_announce_enabled=True, bot_state_enabled=True,
        user_info_enabled=True, member_query_enabled=True,
    )
    defaults.update(flags)
    return SimpleNamespace(**defaults)


def _event(adapter_name="qqo", is_group=True, sid="G1", sender="U1"):
    return SimpleNamespace(
        session=SimpleNamespace(adapter_name=adapter_name, session_type="gm" if is_group else "dm",
                                session_id=sid, peer_id=sid),
        message=SimpleNamespace(sender=SimpleNamespace(user_id=sender)),
        is_group_message=lambda: is_group,
    )


def test_tool_sets():
    print("\n[1] 工具集合")
    import admin_tools as AT
    import button_tools as BT
    default = [t.name for t in AT.build_tools({})]
    check("默认 5 个（qq_button 由 main 单独注入）",
          set(default) == {"recall_qq_msg", "get_qq_group_info", "get_qq_user_info",
                           "read_qq_attached_file", "create_qq_invite_link"}, str(default))
    allcfg = {"recall_enabled": True, "group_info_enabled": True, "member_query_enabled": True,
              "receive_files": True, "bot_state_enabled": True, "user_info_enabled": True,
              "group_announce_enabled": True, "share_link_enabled": True,
              "admin_tools_enabled": True, "mute_enabled": True, "mute_state_enabled": True,
              "join_approval_enabled": True, "kick_enabled": True, "roster_enabled": True,
              "blacklist_enabled": True}
    allnames = [t.name for t in AT.build_tools(allcfg)]
    check("全开 6 个（admin_tools 侧）", len(allnames) == 6, str(allnames))
    btn = [t.name for t in BT.build_button_tools({"button_policy_enabled": True})]
    check("加上 qq_button 共 7 个", set(allnames) | set(btn) == {
        "recall_qq_msg", "get_qq_group_info", "get_qq_user_info", "read_qq_attached_file",
        "create_qq_invite_link", "qq_button", "manage_qq_group_admin"}, str(allnames + btn))
    check("旧工具名已全部移除", not ({"find_qq_group_member", "get_qq_bot_state",
                                  "get_qq_group_announces", "set_qq_group_ban",
                                  "get_group_mute_state", "manage_qq_group_join_request",
                                  "kick_qq_group_member", "get_qq_group_member_roster",
                                  "manage_qq_group_blacklist"} & set(allnames + btn)))
    check("admin 总闸关 → 不注册管理工具",
          "manage_qq_group_admin" not in [t.name for t in AT.build_tools(
              {**allcfg, "admin_tools_enabled": False})])


def test_group_info_merged():
    print("\n[2] get_qq_group_info（三合一）")
    import admin_tools as AT
    http = FakeHTTP({
        "/info": {"group_name": "读书会", "group_member_num": 42, "owner_openid": "OWN1"},
        "/announces": {"announces": [{"content": "公告A", "type": "announcement"}],
                       "next_cursor": "C2"},
        "/bot_state": {"recv_msg_setting": "all", "allow_proactive_msg": True,
                       "member_role": "admin", "joined_at": "2026-01-01"},
    })
    adapter = FakeAdapter(http)
    tool = AT.GetQQGroupInfoMergedTool(ctx=FakeCtx(adapter, _plugin()))
    ev = _event()
    loop = asyncio.new_event_loop()

    r = loop.run_until_complete(tool.execute(ev))
    check("默认只查 info（不额外发公告/状态请求）",
          "读书会" in r and "42" in r and "OWN1" in r and "公告A" not in r
          and not any("announces" in c["path"] or "bot_state" in c["path"] for c in http.calls),
          str([c["path"] for c in http.calls]))
    check("默认输出带【群基本信息】段头", "【群基本信息】" in r, r[:80])

    http.calls.clear()
    r2 = loop.run_until_complete(tool.execute(ev, include=["announces", "bot_state"]))
    check("include 公告+状态：两段都出来",
          "【群公告与入群须知】" in r2 and "公告A" in r2 and "下一页游标：C2" in r2
          and "【机器人群内状态】" in r2 and "全部消息" in r2 and "管理员" in r2, r2)
    check("include 时没查 info", not any(c["path"].endswith("/info") for c in http.calls))

    r3 = loop.run_until_complete(tool.execute(ev, include=["nope"]))
    check("未知 section 明确提示", "未知部分" in r3, r3)

    # 门禁：group_info_enabled 关 → 段内提示未开启
    tool_off = AT.GetQQGroupInfoMergedTool(ctx=FakeCtx(adapter, _plugin(group_info_enabled=False)))
    r4 = loop.run_until_complete(tool_off.execute(ev, include=["info"]))
    check("group_info_enabled=关：返回未开启", "未开启" in r4, r4)
    # 默认在 info 关闭时自动退到其它已开 section
    r5 = loop.run_until_complete(tool_off.execute(ev))
    check("默认 section 自动退到已开项（announces）", "【群公告与入群须知】" in r5, r5[:80])


def test_user_info_merged():
    print("\n[3] get_qq_user_info（查资料 + 搜人）")
    import admin_tools as AT
    from identity_shared import IdentityStore
    http = FakeHTTP({"/v2/users/": {"username": "小华", "allow_proactive_msg": True,
                                            "avatar": "https://a.b/x.png"}})
    adapter = FakeAdapter(http)
    ctx = FakeCtx(adapter, _plugin())
    store = IdentityStore(path=None)
    store.remember_from_mentions("qqo", [
        {"member_openid": "AAA", "username": "小明", "member_role": "admin"}], group_id="G1")
    ctx._bridge_identities = store
    tool = AT.GetQQUserInfoMergedTool(ctx=ctx)
    ev = _event(sender="U1")
    loop = asyncio.new_event_loop()

    r = loop.run_until_complete(tool.execute(ev))
    check("不传参数：查当前发消息的人（U1）",
          "小华" in r and "编号：U1" in r and "允许主动消息：是" in r, r)

    r2 = loop.run_until_complete(tool.execute(ev, user_openid="U1"))
    check("传 user_openid：查指定用户", "小华" in r2, r2)

    r3 = loop.run_until_complete(tool.execute(ev, keyword="小"))
    check("传 keyword：走本地通讯录搜人", "小明" in r3 and "管理员" in r3, r3)

    ctx_off = FakeCtx(adapter, _plugin(member_query_enabled=False))
    tool2 = AT.GetQQUserInfoMergedTool(ctx=ctx_off)
    r4 = loop.run_until_complete(tool2.execute(ev, keyword="小"))
    check("member_query_enabled=关：搜人被拦", "未开启" in r4, r4)
    ctx_off2 = FakeCtx(adapter, _plugin(user_info_enabled=False))
    r5 = loop.run_until_complete(AT.GetQQUserInfoMergedTool(ctx=ctx_off2).execute(ev))
    check("user_info_enabled=关：查资料被拦", "未开启" in r5, r5)


def test_admin_merged():
    print("\n[4] manage_qq_group_admin（12 个 action）")
    import admin_tools as AT
    http = FakeHTTP({
        "/restrict_chat_setting": {"global_rule": {"mode": "none"}, "members": []},
        "/members": {"members": [{"username": "小明", "member_openid": "M1",
                                  "member_role": "member"}], "next_cursor": ""},
        "/blacklist": {"blacklist": [], "next_cursor": ""},
        "/approval_join_request": {"list": [], "next_cursor": ""},
        "/bot_state": {"recv_msg_setting": "all", "member_role": "admin"},
    })
    adapter = FakeAdapter(http)
    tool = AT.ManageQQGroupAdminTool(ctx=FakeCtx(adapter, _plugin()))
    ev = _event()
    loop = asyncio.new_event_loop()

    cases = [
        ("mute_status", {}, "全员禁言"),
        ("mute", {"user_id": "M1", "duration": 600}, "已禁言"),
        ("lift", {"user_id": "M1"}, "已解除禁言"),
        ("roster", {}, "成员"),
        ("member_info", {"user_id": "M1"}, "成员资料"),
        ("kick", {"member_ids": ["M1"]}, "移出"),
        ("blacklist_list", {}, ""),
        ("blacklist_add", {"member_ids": ["M1"]}, ""),
        ("blacklist_remove", {"member_ids": ["M1"]}, ""),
        ("join_list", {}, ""),
        ("join_approve", {"user_id": "M1"}, ""),
        ("join_decline", {"user_id": "M1", "reason": "不符"}, ""),
    ]
    for action, kw, needle in cases:
        r = loop.run_until_complete(tool.execute(ev, action=action, **kw))
        ok = (isinstance(r, str) and r and ("未知 action" not in r)
              and ("该功能未开启" not in r))
        if needle:
            ok = ok and needle in r
        check(f"action={action} 可达", ok, r[:120])

    r = loop.run_until_complete(tool.execute(ev, action="bogus"))
    check("未知 action 给出可用列表", "未知 action" in r and "mute_status" in r, r)
    r = loop.run_until_complete(tool.execute(ev, action="mute"))
    check("mute 缺 user_id 明确报错", "user_id" in r, r)
    r = loop.run_until_complete(tool.execute(ev, action="kick"))
    check("kick 缺 member_ids 明确报错", "member_ids" in r, r)

    # 细项门禁
    gates = [
        ("mute", {"user_id": "M1"}, "admin_mute"),
        ("mute_status", {}, "admin_mute_state"),
        ("roster", {}, "admin_member_roster"),
        ("kick", {"member_ids": ["M1"]}, "admin_kick"),
        ("blacklist_list", {}, "admin_blacklist"),
        ("join_list", {}, "admin_join_approval"),
    ]
    for action, kw, key in gates:
        t = AT.ManageQQGroupAdminTool(ctx=FakeCtx(adapter, _plugin(**{key: False})))
        r = loop.run_until_complete(t.execute(ev, action=action, **kw))
        check(f"{action} 门禁（{key}=关）→ 未开启", "未开启" in r and key in r, r)


def test_recall_gate():
    print("\n[5] recall_qq_msg：admin_recall_others 门禁")
    import admin_tools as AT
    http = FakeHTTP({"/messages/": {}})
    adapter = FakeAdapter(http)
    # 核心 3.x 形态：_received_messages 里有一条别人发的消息；_sent_message_ids 有一条自己的
    adapter._received_messages[(True, "G1", "RAW_OTHER", "")] = object()
    adapter._sent_message_ids.add((True, "G1", "RAW_OWN"))
    ev = _event()
    loop = asyncio.new_event_loop()

    tool_off = AT.RecallQQMsgTool(ctx=FakeCtx(adapter, _plugin(admin_recall_others=False)))
    r = loop.run_until_complete(tool_off.execute(ev, message_id="RAW_OTHER"))
    check("他人消息 + 开关关：拒绝并说明", "未开启" in r and "admin_recall_others" in r, r)
    check("被拦时没发请求", not http.calls, str(http.calls))

    r2 = loop.run_until_complete(tool_off.execute(ev, message_id="RAW_OWN"))
    check("自己的消息：照常成功", "成功" in r2, r2)

    r3 = loop.run_until_complete(tool_off.execute(ev, message_id="RAW_UNKNOWN"))
    check("无法判断归属（裸 id）：照常尝试（平台判定）", "成功" in r3, r3)

    tool_on = AT.RecallQQMsgTool(ctx=FakeCtx(adapter, _plugin(admin_recall_others=True)))
    r4 = loop.run_until_complete(tool_on.execute(ev, message_id="RAW_OTHER"))
    check("开关开：他人消息放行", "成功" in r4, r4)


def test_button_target():
    print("\n[6] qq_button：target 统一解析")
    import button_tools as BT

    class FakeStore:
        def __init__(self):
            self.entries = [
                {"label": "报名", "message_id": "qqo-abc", "button_id": "b1", "ref": "2",
                 "sid": "G1", "session": "测试群", "created": 1, "total": 1, "closed": False},
            ]
            self.calls = []

        def find(self, sid, button_id="", message_id="", label="", scope="session",
                 sid_prefix="", ref=""):
            self.calls.append(dict(button_id=button_id, message_id=message_id, label=label,
                                   ref=ref))
            hit = None
            if ref and str(ref).lstrip("#") == "2":
                hit = self.entries[0]
            elif message_id and message_id == "qqo-abc":
                hit = self.entries[0]
            elif label and label == "报名":
                hit = self.entries[0]
            elif button_id and button_id == "b1":
                hit = self.entries[0]
            return hit, ([] if hit else [])

        def list_for(self, sid, all_sessions=False):
            return list(self.entries)

    class Plugin:
        button_policy_enabled = True

        def __init__(self):
            self.button_policies = FakeStore()

        def get_plugin_inst(self, pid):
            return self

    plugin = Plugin()
    ctx = SimpleNamespace(get_plugin_inst=lambda pid: plugin)
    tool = BT.QQButtonTool(ctx=ctx)
    ev = SimpleNamespace(session=SimpleNamespace(session_id="G1", session_type="gm"))
    loop = asyncio.new_event_loop()

    for target, key, val in (("#2", "ref", "2"), ("qqo-abc", "message_id", "qqo-abc"),
                              ("报名", "label", "报名"), ("b1", "button_id", "b1")):
        got = tool._resolve_target(ev, target, "session", "")
        check(f"target={target!r} 解析为 {key}", got == {key: val}, str(got))
    # 旧参数仍兼容：直接带 label 也能走通 _locate（FakeStore.find 返回命中）
    hit, cands, head = tool._locate(ev, label="报名")
    check("旧参数 label= 仍兼容", hit is not None, str(head))


def test_suggest_fold():
    print("\n[7] <suggest> 折入 <markdown suggest>")
    import main as bridge_main  # noqa: F401
    import rich_content as R

    md = R.MarkdownTag(ctx=None, description="x") if hasattr(R, "MarkdownTag") else None
    # MarkdownTag 在 main 里
    Tag = bridge_main.MarkdownTag
    t = Tag(ctx=None, description="x")
    out = asyncio.new_event_loop().run_until_complete(
        t.handle("你好", suggest="A|B|C"))
    types_ = [type(x).__name__ for x in out]
    check("markdown 标签带 suggest 属性 → 产出 MarkdownText + SuggestMarker",
          types_ == ["MarkdownText", "SuggestMarker"], str(types_))
    out2 = asyncio.new_event_loop().run_until_complete(t.handle("你好"))
    check("无 suggest 属性只产出 MarkdownText", [type(x).__name__ for x in out2] == ["MarkdownText"])
    check("SUGGEST_HINT 文案存在且短（含“只在最后一条有效”）",
          "suggest" in R.SUGGEST_HINT and len(R.SUGGEST_HINT) < 120
          and "最后一条" in R.SUGGEST_HINT,
          R.SUGGEST_HINT)
    check("不再有独立 SuggestTag 类", not hasattr(bridge_main, "SuggestTag"))


def test_descriptions():
    print("\n[8] 描述审计（无冗余/过时/错误码）")
    import admin_tools as AT
    import button_tools as BT
    import rich_content as R

    all_tools = [t(ctx=None) for t in AT.build_tools({
        "admin_tools_enabled": True, "mute_enabled": True, "mute_state_enabled": True,
        "join_approval_enabled": True, "kick_enabled": True, "roster_enabled": True,
        "blacklist_enabled": True})] + [t(ctx=None) for t in BT.build_button_tools(
            {"button_policy_enabled": True})]
    banned = ["无需管理员", "不需要管理员", "官方拿不到", "11253", "白名单", "内邀接入",
              "不是展示用的 qqo", "通常直接可用", "请如实告诉用户", "**"]
    bad = []
    for t in all_tools:
        text = str(getattr(t, "description", "")) + json.dumps(
            getattr(t, "parameters", {}), ensure_ascii=False)
        for b in banned:
            if b in text:
                bad.append(f"{t.name}:{b}")
    check("工具描述不含冗余否定/错误码/内部词", not bad, str(bad))

    by_name = {t.name: t for t in all_tools}
    check("get_qq_group_info 描述覆盖三块",
          all(x in by_name["get_qq_group_info"].description
              for x in ("基本信息", "公告", "机器人群内状态")))
    check("get_qq_user_info 描述写清默认目标与搜索范围",
          "当前发消息的人" in by_name["get_qq_user_info"].description
          and "发过言" in json.dumps(by_name["get_qq_user_info"].parameters, ensure_ascii=False))
    check("recall 参数描述修正为 qqo- 也可用",
          "qqo-" in json.dumps(by_name["recall_qq_msg"].parameters, ensure_ascii=False)
          and "不是展示用" not in json.dumps(by_name["recall_qq_msg"].parameters, ensure_ascii=False))
    check("admin 工具描述标出需管理员/内邀/确认",
          "需管理员" in by_name["manage_qq_group_admin"].description
          and "内邀" in by_name["manage_qq_group_admin"].description
          and "请先确认" in by_name["manage_qq_group_admin"].description)
    check("qq_button 描述提到 target", "target" in by_name["qq_button"].description)

    # 标签
    check("markdown 描述：必须包住/不支持 HTML/直链/图片/@/指令标签",
          all(x in R.MARKDOWN_TAG_DESCRIPTION for x in (
              "必须用 <markdown> 包住", "不支持 HTML", "直链", "![描述](地址)",
              "@ 标记", "qqbot-cmd-enter", "qqbot-cmd-input")))
    check("keyboard 描述：同 <msg>/完整 markdown/回调按钮/visited_label/click_limit 提示/策略属性",
          all(x in R.KEYBOARD_TAG_DESCRIPTION for x in (
              "同一个 <msg>", "完整 markdown", "回调按钮", "action.type=1",
              "visited_label", "不能写进 md 正文", "click_limit", "max", "per", "ttl",
              "deliver", "hard", "qq_button")))
    check("card 描述保留限制与互斥", all(x in R.CARD_TAG_DESCRIPTION for x in (
        "1-50", "1-200", "https", "不要再混")))

    # 配置项显示名：每个字段都要有中文名（不能直接拿英文 key 当标题）
    import json as _json
    import re as _re
    import pathlib as _pl
    _sch = _json.loads((_pl.Path(ROOT) / "schema.json").read_text(encoding="utf-8"))
    _bad_names = []
    for _sec in _sch.values():
        for _k, _f in (_sec.get("fields") or {}).items():
            _nm = str(_f.get("name") or "")
            if (not _nm) or _nm == _k or not _re.search(r"[\u4e00-\u9fff]", _nm):
                _bad_names.append(f"{_k}={_nm!r}")
    check("配置项都有中文显示名（不拿 key 当标题）", not _bad_names, str(_bad_names[:6]))


def test_budget():
    print("\n[9] 体积预算")
    import admin_tools as AT
    import button_tools as BT
    import rich_content as R

    tools = [t(ctx=None) for t in AT.build_tools({
        "admin_tools_enabled": True, "mute_enabled": True, "mute_state_enabled": True,
        "join_approval_enabled": True, "kick_enabled": True, "roster_enabled": True,
        "blacklist_enabled": True})] + [t(ctx=None) for t in BT.build_button_tools(
            {"button_policy_enabled": True})]
    total = sum(len(json.dumps({"type": "function", "function": {
        "name": t.name, "description": t.description, "parameters": t.parameters}},
        ensure_ascii=False)) for t in tools)
    check("7 个工具 schema 总字符 < 4500", total < 4500, str(total))
    tags = len(R.MARKDOWN_TAG_DESCRIPTION) + len(R.KEYBOARD_TAG_DESCRIPTION) + len(R.CARD_TAG_DESCRIPTION)
    check("标签描述总字符 < 1350（不含 suggest 提示，含 keyboard JSON 示例）", tags < 1350, str(tags))
    print(f"   工具 {len(tools)} 个 / {total} 字符；标签 {tags} 字符")




def test_plugin_wiring():
    print("\n[10] 插件接线：ctx._bridge_plugin / suggest 描述动态")
    import smoke_v3 as S
    import rich_content as R

    adapter = S.make_adapter()
    plugin = S.make_plugin(adapter)
    check("ctx 上挂了 _bridge_plugin（工具门禁读实时配置）",
          getattr(plugin.ctx, "_bridge_plugin", None) is plugin)

    req = S.FakeReq()
    tags = S.FakeTagSet()
    plugin.inject_tools_and_tags(S.FakeEvent(adapter.info), req, tags)
    md_tag = next(t for t in tags.tags if getattr(t, "name", "") == "markdown")
    tag_names = [getattr(t, "name", "") for t in tags.tags]
    check("默认：markdown 描述不含 suggest 提示", "suggest=" not in md_tag.description)
    check("默认：标签只有 markdown/keyboard/card",
          tag_names == ["markdown", "keyboard", "card"], str(tag_names))
    tool_names = sorted(t.name for t in req.tool_set.tools)
    check("默认注入 6 个工具（无权限 5 + qq_button；管理工具默认关）",
          len(tool_names) == 6 and "manage_qq_group_admin" not in tool_names, str(tool_names))

    plugin.suggest_enabled = True
    req2 = S.FakeReq()
    tags2 = S.FakeTagSet()
    plugin.inject_tools_and_tags(S.FakeEvent(adapter.info), req2, tags2)
    md_tag2 = next(t for t in tags2.tags if getattr(t, "name", "") == "markdown")
    check("suggest 开：markdown 描述追加 SUGGEST_HINT",
          R.SUGGEST_HINT in md_tag2.description, md_tag2.description[-80:])
    check("suggest 开：不注册独立 suggest 标签",
          [getattr(t, "name", "") for t in tags2.tags] == ["markdown", "keyboard", "card"])
    if hasattr(plugin, "terminate"):
        asyncio.get_event_loop().run_until_complete(plugin.terminate())


def main():
    test_tool_sets()
    test_group_info_merged()
    test_user_info_merged()
    test_admin_merged()
    test_recall_gate()
    test_button_target()
    test_suggest_fold()
    test_descriptions()
    test_budget()
    test_plugin_wiring()
    print()
    print(f"PASSED ({PASS})" if not FAIL else f"{FAIL} FAILED (ok={PASS})")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
