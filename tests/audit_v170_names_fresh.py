"""v1.7.0 名字保鲜审计：群聊/私聊/按钮点击/成员事件/群名，是否总是最新且不陈旧。"""

import asyncio
import datetime
import os
import sys
import time
from types import SimpleNamespace

_sys_path = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _sys_path)
from _env import bridge_root as _BR, core_root as _CORE_ROOT, botpy_parent as _BOTPY_DIR  # noqa: E402

ROOT = _BR()
_CORE = str(_CORE_ROOT("3"))
for p in (_CORE, ROOT, _BOTPY_DIR()):
    if p and p not in sys.path:
        sys.path.insert(0, p)

import smoke_v3 as S  # noqa: E402

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {extra}")


class H:
    """可编程 HTTP：按路径关键字返回，并记录调用。"""

    def __init__(self, routes=None, error=None):
        self.routes = routes or {}
        self.error = error
        self.calls = []

    async def request(self, route, **kw):
        self.calls.append(route.path)
        if self.error:
            raise self.error
        for key, val in self.routes.items():
            if key in route.path:
                return val
        return {}


def _iso():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat()


def _fresh_plugin():
    a = S.make_adapter()
    p = S.make_plugin(a)
    p.group_names.path = None
    p.group_names._names.clear()
    p.group_names._failed.clear()
    p.identities.path = None
    p.identities._store.clear()
    return a, p


async def test_button_and_lifecycle_names():
    print("\n[1] 按钮点击者 / 成员事件 / 生命周期事件：用官方用户资料接口拿最新名字")
    a, p = _fresh_plugin()
    http = H({"/v2/users/": {"username": "真名小明"}})
    a.client.api._http = http
    client = a.get_client()

    # 1) 未知点击者（首次）→ 用户资料接口 → 记住
    await p.learn_peer_names(client, is_group=True, target_id="G1", sender_id="NEW1")
    check("首次点击者：调用户资料接口拿真名",
          p.identities.lookup("qqo", "NEW1") == "真名小明"
          and any("/v2/users/" in c for c in http.calls), str(http.calls))

    # 2) 节流期内再点 → 不重复查
    http.calls.clear()
    await p.learn_peer_names(client, is_group=True, target_id="G1", sender_id="NEW1")
    check("节流期内不重复请求", not http.calls, str(http.calls))

    # 3) 节流到期 → 刷新到最新名字（改名跟上）
    http.routes["/v2/users/"] = {"username": "改名后的小明"}
    p._name_refresh_at[("qqo", "NEW1")] = time.monotonic() - 999
    await p.learn_peer_names(client, is_group=True, target_id="G1", sender_id="NEW1")
    check("节流到期后刷新到最新昵称（改名自动跟上）",
          p.identities.lookup("qqo", "NEW1") == "改名后的小明"
          and any("/v2/users/" in c for c in http.calls), str(http.calls))

    # 4) name_refresh_seconds=0 → 每次都刷
    p.name_refresh_seconds = 0
    http.calls.clear()
    http.routes["/v2/users/"] = {"username": "又改名了"}
    await p.learn_peer_names(client, is_group=True, target_id="G1", sender_id="NEW1")
    check("刷新间隔=0：每次都刷最新", p.identities.lookup("qqo", "NEW1") == "又改名了")

    # 5) 接口失败：保留旧名（不丢）
    p.name_refresh_seconds = 0
    http.fail = True
    http.error = RuntimeError("network down")
    await p.learn_peer_names(client, is_group=True, target_id="G1", sender_id="NEW1")
    check("接口失败：旧名保留不丢", p.identities.lookup("qqo", "NEW1") == "又改名了")
    http.fail = False
    http.error = None

    # 6) system 哨兵不查
    http.calls.clear()
    await p.learn_peer_names(client, is_group=True, target_id="G1", sender_id="system")
    check("system 哨兵不查接口", not http.calls)

    # 7) 用户资料接口不可用（11253）→ 未知者回退内邀成员详情接口（并记住角色）
    a2, p2 = _fresh_plugin()
    class H2:
        def __init__(self):
            self.calls = []

        async def request(self, route, **kw):
            self.calls.append(route.path)
            if "/members/" in route.path:
                return {"username": "成员真名", "member_role": "admin"}
            raise RuntimeError("11253 无接口访问权限")

    h2 = H2()
    a2.client.api._http = h2
    await p2.learn_peer_names(a2.get_client(), is_group=True, target_id="G1", sender_id="U9")
    check("用户资料接口 11253 → 回退成员详情接口拿到名字",
          p2.identities.lookup("qqo", "U9") == "成员真名", str(h2.calls))
    check("顺带记住角色（管理员）",
          p2.identities.role_of("qqo", "U9", "G1") == "管理员",
          p2.identities.role_of("qqo", "U9", "G1"))

    # 8) 成员进群事件：未知成员 → 事件正文带真名
    a3, p3 = _fresh_plugin()
    h3 = H({"/v2/users/": {"username": "新成员阿花"}})
    a3.client.api._http = h3
    await p3._tick(report=False)
    await p3._on_member_event(a3, "qqo", {"group_openid": "G1",
                                          "member_openid": "NEWM3"}, "group_member_add")
    txt = ""
    if not a3.ctx.event_queue.empty():
        ev = a3.ctx.event_queue.get_nowait()
        txt = str(ev.message.chain[0].text) if ev.message.chain else ""
    check("成员进群事件：自动补真名（最新接口）", "新成员阿花" in txt, txt[:120])

    # 9) 生命周期事件（接收范围变更的操作者）→ 补真名
    a4, p4 = _fresh_plugin()
    a4.client.api._http = H({"/v2/users/": {"username": "操作者老王"}})
    await p4._tick(report=False)
    await p4._on_lifecycle_event(
        a4, "qqo",
        {"group_openid": "G1", "op_member_openid": "OP4",
         "recv_msg_setting": "all", "previous_recv_msg_setting": "only_mention"},
        "group_bot_recv_scope_change")
    txt4 = ""
    if not a4.ctx.event_queue.empty():
        ev4 = a4.ctx.event_queue.get_nowait()
        txt4 = str(ev4.message.chain[0].text)
    check("生命周期事件：操作者名字自动补上", "操作者老王" in txt4, txt4[:140])
    return


async def test_message_names_fresh():
    print("\n[2] 群聊/私聊消息：每次都是事件里的最新昵称（不用旧缓存）")
    from core.adapter.capabilities import IMCapability

    a, p = _fresh_plugin()
    p.group_names.remember("qqo", "G1", "测试群")
    await p._tick(report=False)
    im = a.get_capability(IMCapability)
    q = a.ctx.event_queue

    async def send(uname, card, mid):
        await im._handle_group_message({
            "id": mid, "group_openid": "G1", "message_type": 0, "content": "hi",
            "timestamp": _iso(),
            "author": {"id": "U1", "member_openid": "U1", "username": uname,
                       "member_nickname": card},
            "mentions": [],
        }, force_mention=False)
        return q.get_nowait()

    ev1 = await send("昵称A", "名片A", "MA1")
    check("群消息：userNickname 用 username", ev1.message.sender.nickname == "昵称A")
    check("群消息：群名片用 member_nickname（独立字段）",
          ev1.message.sender.group_nickname == "名片A")
    ev2 = await send("昵称B", "名片B", "MA2")
    check("改名后下一条消息立刻是新昵称/新名片（不陈旧）",
          ev2.message.sender.nickname == "昵称B"
          and ev2.message.sender.group_nickname == "名片B"
          and p.identities.lookup("qqo", "U1") == "昵称B",
          f"{ev2.message.sender.nickname}/{ev2.message.sender.group_nickname}")

    # 私聊：事件带 username → 直接用最新
    await im._handle_direct_message({
        "id": "DM1", "message_type": 0, "content": "hi", "timestamp": _iso(),
        "author": {"id": "U1", "user_openid": "U1", "username": "私聊新名"},
    })
    ev3 = q.get_nowait()
    check("私聊：username 直接用最新（20261116 起事件自带）",
          ev3.message.sender.nickname == "私聊新名", ev3.message.sender.nickname)

    # 私聊：事件没带 username（旧/异常）→ 用通讯录里的最新（刚才已更新为 昵称B）
    await im._handle_direct_message({
        "id": "DM2", "message_type": 0, "content": "hi", "timestamp": _iso(),
        "author": {"id": "U2", "user_openid": "U1", "username": ""},
    })
    ev4 = q.get_nowait()
    check("私聊缺 username：回退通讯录最新名字",
          ev4.message.sender.nickname == "私聊新名", ev4.message.sender.nickname)

    # 私聊缺 username 且通讯录里没有 → 自动用官方用户资料接口补最新名字
    a2, p2 = _fresh_plugin()
    h2 = H({"/v2/users/": {"username": "接口补的最新名"}})
    a2.client.api._http = h2
    await p2._tick(report=False)
    im2 = a2.get_capability(IMCapability)
    await im2._handle_direct_message({
        "id": "DM3", "message_type": 0, "content": "hi", "timestamp": _iso(),
        "author": {"id": "U1", "user_openid": "U1", "username": ""},
    })
    ev5 = a2.ctx.event_queue.get_nowait()
    check("私聊缺 username 且未知：自动调用户资料接口补最新名",
          ev5.message.sender.nickname == "接口补的最新名"
          and any("/v2/users/" in c for c in h2.calls),
          f"{ev5.message.sender.nickname} / {h2.calls}")

    # 再发一条（节流期内）→ 不再请求接口
    h2.calls.clear()
    await im2._handle_direct_message({
        "id": "DM4", "message_type": 0, "content": "hi2", "timestamp": _iso(),
        "author": {"id": "U1", "user_openid": "U1", "username": ""},
    })
    ev6 = a2.ctx.event_queue.get_nowait()
    check("节流期内直接用刚补到的名字（不重复请求）",
          ev6.message.sender.nickname == "接口补的最新名" and not h2.calls,
          f"{ev6.message.sender.nickname} / {h2.calls}")
    return


async def test_group_name_ttl():
    print("\n[3] 群名：TTL 保鲜（过期仍显示旧名 + 后台刷新；失败不丢名）")
    from group_names import GroupInfoCache

    cache = GroupInfoCache(path=None, ttl=0.05, fail_retry=0.05)
    cache.remember("qqo", "G1", "旧群名")
    check("刚记住：不是 stale", not cache.is_stale("qqo", "G1"))
    time.sleep(0.07)
    check("过期：is_stale=True 但 lookup 仍返回旧名",
          cache.is_stale("qqo", "G1") and cache.lookup("qqo", "G1") == "旧群名")

    class Cli:
        class api:
            class _http:
                @staticmethod
                async def request(route, **kw):
                    return {"group_name": "新群名"}

    ok = cache.schedule_fetch(SimpleNamespace(), "qqo", "G1", Cli(), None)
    check("过期后可再次排队刷新", ok is True)
    for _ in range(30):
        await asyncio.sleep(0.02)
        if cache.lookup("qqo", "G1") == "新群名":
            break
    check("刷新后变成新群名且不再 stale",
          cache.lookup("qqo", "G1") == "新群名" and not cache.is_stale("qqo", "G1"),
          cache.lookup("qqo", "G1"))

    # 失败：标记 failed，到期后可重试（白名单后来开通能恢复）
    cache.mark_failed("qqo", "G2")
    check("失败被记住", cache.has_failed("qqo", "G2"))
    cache._failed_at["qqo|G2"] = time.time() - 1.0
    check("失败到期后自动允许重试", not cache.has_failed("qqo", "G2"))

    # 同名刷新也要刷新时间戳（否则 1 分钟 TTL 下永远 stale ⇒ 每次巡检重复刷）
    c4 = GroupInfoCache(path=None, ttl=0.05)
    c4.remember("qqo", "GD", "同名群")
    c4._names["qqo|GD"] = ("同名群", time.time() - 10)
    c4._dirty = False
    check("同名旧时间戳：stale", c4.is_stale("qqo", "GD"))
    c4.remember("qqo", "GD", "同名群")
    check("同名刷新：时间戳更新、不再 stale、不置脏",
          not c4.is_stale("qqo", "GD") and not c4.dirty)

    # 过期 + 刷新失败：旧名仍显示（不退回 openid）
    cache.remember("qqo", "G3", "老三")
    cache._names["qqo|G3"] = ("老三", time.time() - 999)
    cache.mark_failed("qqo", "G3")
    check("刷新失败时旧群名仍显示（不丢）",
          cache.lookup("qqo", "G3") == "老三" and cache.is_stale("qqo", "G3"))


async def test_group_name_refresh_in_publish():
    print("\n[4] 3.x 发布包装：群名 stale → 后台排队刷新（先用旧名显示）")
    from core.adapter.capabilities import IMCapability

    a, p = _fresh_plugin()
    p.group_names.remember("qqo", "G1", "旧群名")
    p.group_names._names["qqo|G1"] = ("旧群名", time.time() - 10 * 86400)
    calls = []
    p.group_names.schedule_fetch = lambda *args, **kw: calls.append(args) or True
    await p._tick(report=False)
    im = a.get_capability(IMCapability)
    await im._handle_group_message({
        "id": "GN1", "group_openid": "G1", "message_type": 0, "content": "hi",
        "timestamp": _iso(), "author": {"id": "U1", "member_openid": "U1",
                                        "username": "小华"}, "mentions": [],
    }, force_mention=False)
    ev = a.ctx.event_queue.get_nowait()
    check("stale 群名：仍显示旧名", ev.message.group.group_name == "旧群名",
          ev.message.group.group_name)
    check("stale 群名：已排队后台刷新", bool(calls), str(calls))


async def test_user_info_tool_updates_store():
    print("\n[5] get_qq_user_info：实时查接口并更新通讯录")
    import admin_tools as AT

    a, p = _fresh_plugin()
    a.client.api._http = H({"/v2/users/": {"username": "资料里的新名",
                                            "allow_proactive_msg": True}})
    tool = AT.GetQQUserInfoTool(ctx=p.ctx)
    check("工具执行前通讯录为空", p.identities.lookup("qqo", "U1") is None)

    class Ev:
        class session:
            adapter_name = "qqo"
            session_type = "gm"
            session_id = "G1"

        class message:
            class sender:
                user_id = "U1"

        def is_group_message(self):
            return True

    r = await tool.execute(Ev(), user_openid="U1")
    check("返回最新资料名", "资料里的新名" in r, r[:80])
    check("顺带写回通讯录（最新）", p.identities.lookup("qqo", "U1") == "资料里的新名")


async def test_group_name_defaults_and_fair_queue():
    print("\n[6] 群名 TTL 默认 1 分钟 / 补拉公平排序")
    a, p = _fresh_plugin()
    check("默认 group_name_ttl_minutes=1（1 分钟）", p.group_name_ttl_minutes == 1.0,
          str(p.group_name_ttl_minutes))
    check("群名缓存 ttl=60 秒", p.group_names.ttl == 60.0, str(p.group_names.ttl))
    check("失败重试与 TTL 解耦（≥6 小时）", p.group_names.fail_retry >= 6 * 3600,
          str(p.group_names.fail_retry))

    # 三个群：G1 最久没更新，G2 新，G3 中等 → 排队顺序应是 G1, G3, G2
    now = time.time()
    p.group_names.remember("qqo", "G2", "群2")
    p.group_names.remember("qqo", "G3", "群3")
    p.group_names.remember("qqo", "G1", "群1")
    p.group_names._names["qqo|G1"] = ("群1", now - 300)
    p.group_names._names["qqo|G3"] = ("群3", now - 100)
    p.group_names._names["qqo|G2"] = ("群2", now - 10)
    # 让它们都 stale（把 ttl 临时调到 1 秒）
    p.group_names.ttl = 1.0
    order = []
    p.group_names.schedule_fetch = lambda adapter, an, gid, client, logger, force=False: (
        order.append(gid) or True)
    a._group_reply_ids = {"G1": "x", "G2": "x", "G3": "x"}
    p._prefetch_group_names(a, "qqo", a.client)
    check("补拉按最久未更新优先（不饿死后面的群）", order == ["G1", "G3", "G2"], str(order))


async def test_rename_title_sync():
    print("\n[7] 改名后会话标题同步（前后端一致，用户自定义标题不动）")
    a, p = _fresh_plugin()
    p.group_names.remember("qqo", "G1", "旧群名")
    p.group_names.remember("qqo", "G1", "新群名")
    p.identities.remember("qqo", "dm", "U1", "旧昵称")
    p.identities.remember("qqo", "dm", "U1", "新昵称")
    gre = p.group_names.consume_renames()
    ire = p.identities.consume_renames()
    check("群改名被记录", gre == [("qqo", "G1", "旧群名", "新群名")], str(gre))
    check("用户改名被记录", ire == [("qqo", "U1", "旧昵称", "新昵称")], str(ire))
    check("consume 后清空", p.group_names.consume_renames() == []
          and p.identities.consume_renames() == [])

    class Mgr:
        def __init__(self):
            self.sessions = [
                SimpleNamespace(adapter_name="qqo", session_type="gm", session_id="G1",
                                session_title="旧群名"),
                SimpleNamespace(adapter_name="qqo", session_type="gm", session_id="G2",
                                session_title="用户自己改的群名"),
                SimpleNamespace(adapter_name="qqo", session_type="dm", session_id="U1",
                                session_title="旧昵称"),
                SimpleNamespace(adapter_name="qqo", session_type="dm", session_id="U2",
                                session_title="自定义备注"),
            ]
            self.updated = []

        def get_session_info(self):
            return self.sessions

        def update_session_info(self, sid, title=None):
            self.updated.append((sid, title))

    mgr = Mgr()
    await p._sync_renamed_titles(gre, ire, mgr)
    got = dict(mgr.updated)
    check("群改名：旧群名标题跟着改", got.get("qqo:gm:G1") == "新群名", str(mgr.updated))
    check("私聊改名：旧昵称标题跟着改", got.get("qqo:dm:U1") == "新昵称", str(mgr.updated))
    check("用户自定义标题不动", "qqo:gm:G2" not in got and "qqo:dm:U2" not in got,
          str(mgr.updated))


async def test_at_nickname_learning():
    print("\n[8] @ 元素的昵称也学进通讯录（核心 At.nickname）")
    a, p = _fresh_plugin()

    class At:
        pid = "AAA111"
        nickname = "阿明"

    ev = SimpleNamespace(
        adapter=SimpleNamespace(name="qqo"),
        session=SimpleNamespace(session_type="gm"),
        message=SimpleNamespace(
            sender=SimpleNamespace(user_id="U1", nickname="小华"),
            message_id="M1", chain=[At()]),
    )
    p._learn_peer_from_event(ev)
    check("sender 昵称被学进通讯录", p.identities.lookup("qqo", "U1") == "小华")
    check("At.nickname 被学进通讯录（之前读错属性学不到）",
          p.identities.lookup("qqo", "AAA111") == "阿明",
          str(p.identities.lookup("qqo", "AAA111")))

    # 昵称 == uid（核心在没名字时会回退成 user_id）→ 不该把 openid 当名字写进通讯录
    ev2 = SimpleNamespace(
        adapter=SimpleNamespace(name="qqo"),
        session=SimpleNamespace(session_type="dm"),
        message=SimpleNamespace(
            sender=SimpleNamespace(user_id="RAWUID9", nickname="RAWUID9"),
            message_id="M2", chain=[]),
    )
    p._learn_peer_from_event(ev2)
    check("昵称==uid 不写进通讯录（不把 openid 当名字）",
          p.identities.lookup("qqo", "RAWUID9") is None,
          str(p.identities.lookup("qqo", "RAWUID9")))


async def main():
    await test_button_and_lifecycle_names()
    await test_message_names_fresh()
    await test_group_name_ttl()
    await test_group_name_refresh_in_publish()
    await test_user_info_tool_updates_store()
    await test_group_name_defaults_and_fair_queue()
    await test_rename_title_sync()
    await test_at_nickname_learning()
    print()
    print(f"PASSED ({PASS})" if not FAIL else f"{FAIL} FAILED (ok={PASS})")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
