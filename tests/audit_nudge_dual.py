"""戳一戳双世界测试：KiraAI 3.5.7 原版 vs + PR #602（原生戳一戳）。

* 世界 A（原版）：桥接在 publish 包装器里原地转 notice（单事件、真实 action、raw、群昵称）。
* 世界 B（原生已处理，PR #602 语义）：事件已是 notice（硬编码「戳了戳」、无 raw）→
  桥接**不转换、不重发**，只做同事件增强（真实 action / raw / 群昵称 / bot 过滤）。
* 两个世界都断言：事件数=1、无重复唤醒、戳别人不唤醒（只进群动态）、
  C2C 正常且不误触发「输入中」。
"""

import asyncio
import datetime
import os
import sys
import time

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


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {extra}")


def _iso():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat()


def group_nudge(mid="N1", to_is_you=True, to_id="BOT_1", action="戳一戳",
                username="小华", card="华哥", bot_sender=False):
    return {
        "id": mid, "group_openid": "G1", "message_type": 104,
        "content": "小华戳了戳你", "timestamp": _iso(),
        "author": {"id": "USER_1", "member_openid": "USER_1", "username": username,
                   "member_nickname": card},
        "nudge": {
            "from": {"id": "USER_1", "member_openid": "USER_1", "username": username,
                     "member_nickname": card, **({"bot": True} if bot_sender else {})},
            "to": {"id": to_id, "member_openid": to_id, "username": "机器人",
                   "member_nickname": "机器人", "bot": True, "is_you": to_is_you},
            "action": action,
        },
        "mentions": [],
    }


def c2c_nudge(mid="N-DM"):
    return {
        "id": mid, "message_type": 104, "content": "小华戳了戳你",
        "timestamp": _iso(),
        "author": {"id": "U1", "user_openid": "U1", "username": "小华"},
        "nudge": {
            "from": {"id": "U1", "user_openid": "U1", "username": "小华"},
            "to": {"id": "BOT_1", "user_openid": "BOT_1", "username": "机器人"},
            "action": "戳一戳",
        },
    }


async def _drain(queue):
    out = []
    while True:
        try:
            out.append(queue.get_nowait())
        except Exception:
            break
    return out


async def world(stock: bool):
    """一个世界：stock=True 原版 3.5.7；False = 模拟 PR #602 原生戳一戳。"""
    from core.adapter.capabilities import IMCapability
    from core.adapter.src.qq_official.im import QQOfficialIMCapability, field, message_timestamp
    from core.chat import Group, KiraIMMessage, KiraMessageEvent, User

    orig_handle = QQOfficialIMCapability._handle_message
    if not stock:
        async def _native_handle(self, message, is_group, force_mention):
            if str(field(message, "message_type", "")) != "104":
                return await orig_handle(self, message, is_group, force_mention)
            # ---- PR #602 语义（逐行对照）----
            author = field(message, "author")
            user_id = str(field(author, "member_openid" if is_group else "user_openid")
                          or field(author, "id", "") or "")
            target_id = str(field(message, "group_openid", "") or "") if is_group else user_id
            permission = "im.group.receive" if is_group else "im.direct.receive"
            if not target_id or not user_id or not self.is_allowed(target_id, permission=permission):
                return
            recipient = field(field(message, "nudge"), "to")
            if field(recipient, "is_you", not is_group) is not True:
                return
            received = self._accept_message(message, is_group, target_id, force_mention)
            if received is None:
                return
            robot = getattr(self.adapter.client, "robot", None)
            robot_id = str(getattr(robot, "id", "") or "")
            message_id = str(field(message, "id", "") or "")
            display_id = ""
            timestamp = message_timestamp(message, int(time.time()))
            if message_id:
                reply_ids = self._group_reply_ids if is_group else self._direct_reply_ids
                reply_ids[target_id] = message_id
                display_id = self._remember_reply_id(is_group, target_id, message_id)
                age = max(0, time.time() - timestamp)
                self._reply_received_at[(is_group, target_id, message_id)] = (
                    time.monotonic() - age)
            nickname = self._parser.nickname(is_group, target_id, author, user_id)
            event = KiraMessageEvent(
                adapter=self.adapter.info,
                supported_elements=list((await self.get_message_metadata()).supported_elements),
                message=KiraIMMessage(
                    timestamp=timestamp,
                    group=Group(group_id=target_id, group_name=target_id) if is_group else None,
                    sender=User(user_id=user_id, nickname=nickname),
                    is_notice=True,
                    is_mentioned=True,
                    message_id=display_id or message_id,
                    self_id=robot_id or self.adapter.app_id,
                    bot=self.bot,
                    chain=__import__("core.chat", fromlist=["MessageChain"]).MessageChain(
                        [__import__("core.chat.message_elements",
                                    fromlist=["Text"]).Text(
                            f"[Poke 用户{user_id}({nickname})戳了戳你]")]),
                ),
                timestamp=int(time.time()),
            )
            received.message = None
            self.publish(event)

        QQOfficialIMCapability._handle_message = _native_handle
    try:
        adapter = S.make_adapter()
        plugin = S.make_plugin(adapter)
        # 测试隔离：不读写磁盘上共享的群名/通讯录缓存
        plugin.group_names.path = None
        plugin.group_names._names.clear()
        plugin.group_names._failed.clear()
        plugin.identities.path = None
        plugin.group_names.remember("qqo", "G1", "测试群")
        await plugin._tick(report=False)
        im = adapter.get_capability(IMCapability)
        q = adapter.ctx.event_queue
        tag = "原版" if stock else "PR602"

        # 1) 群戳自己 → 恰好 1 个事件
        await im._handle_group_message(group_nudge("N1"), force_mention=False)
        events = await _drain(q)
        ok = len(events) == 1
        check(f"[{tag}] 群戳自己：恰好 1 个事件", ok, str(len(events)))
        if not ok:
            return
        ev = events[0]
        check(f"[{tag}] is_notice / is_mentioned",
              ev.message.is_notice is True and ev.message.is_mentioned is True)
        check(f"[{tag}] 正文含真实 action + username",
              ev.message.chain[0].text == "[Poke 用户USER_1(小华)戳一戳你]",
              ev.message.chain[0].text)
        check(f"[{tag}] 群名被换成中文",
              ev.message.group.group_name == "测试群", ev.message.group.group_name)
        check(f"[{tag}] group_nickname 来自 member_nickname（不覆盖 nickname）",
              ev.message.sender.group_nickname == "华哥"
              and ev.message.sender.nickname == "小华")
        raw = ev.message.raw_message or {}
        check(f"[{tag}] raw 带 OneBot notify/poke 兼容字段",
              raw.get("notice_type") == "notify" and raw.get("sub_type") == "poke"
              and raw.get("user_id") == "USER_1" and raw.get("qqbot_nudge") is True,
              str(raw)[:100])
        check(f"[{tag}] 被动回复 id 已登记",
              getattr(im, "_group_reply_ids", {}).get("G1") == "N1")

        # 2) 同 id 重复投递 → 不再出第二个事件
        await im._handle_group_message(group_nudge("N1"), force_mention=False)
        check(f"[{tag}] 重复投递被去重", len(await _drain(q)) == 0)

        # 3) 同一人再戳（新 id）→ 再来一个事件
        await im._handle_group_message(group_nudge("N2", action="拍了拍"), force_mention=False)
        evs2 = await _drain(q)
        check(f"[{tag}] 新 id 正常再来一条（真实 action 跟着变）",
              len(evs2) == 1
              and evs2[0].message.chain[0].text == "[Poke 用户USER_1(小华)拍了拍你]",
              evs2[0].message.chain[0].text if evs2 else "none")

        # 4) 戳别人（to 不是自己）→ 不投递；进「群动态」摘要
        await im._handle_group_message(
            group_nudge("N3", to_is_you=False, to_id="USER_2"), force_mention=False)
        check(f"[{tag}] 戳别人：不投递事件", len(await _drain(q)) == 0)
        env_text = plugin.nudge_env.render("qqo:gm:G1")
        check(f"[{tag}] 戳别人：进「群动态」摘要",
              "群动态" in env_text and "用户USER_1(小华)" in env_text, env_text[:80])

        # 5) 机器人发起的戳 → 不唤醒（原版丢弃；原生世界保留 notice 但清 mention）
        await im._handle_group_message(
            group_nudge("N4", bot_sender=True), force_mention=False)
        evs4 = await _drain(q)
        check(f"[{tag}] 机器人发起的戳：不唤醒",
              all(e.message.is_mentioned is False for e in evs4), str(len(evs4)))

        # 6) 单聊戳 → notice；不误发「输入中」
        before_frames = dict(plugin._typing_frames)
        await im._handle_direct_message(c2c_nudge())
        evs6 = await _drain(q)
        check(f"[{tag}] 单聊戳：1 个 notice 事件",
              len(evs6) == 1 and evs6[0].message.is_notice
              and evs6[0].message.chain[0].text == "[Poke 用户U1(小华)戳一戳你]",
              evs6[0].message.chain[0].text if evs6 else "none")
        check(f"[{tag}] 单聊戳不触发「输入中」", plugin._typing_frames == before_frames)
        check(f"[{tag}] 单聊戳 raw 也有 notify/poke",
              (evs6[0].message.raw_message or {}).get("sub_type") == "poke")

        # 7) 不在白名单的群 → 不投递（核心权限检查在 publish 前）
        body_bad = group_nudge("N5")
        body_bad["group_openid"] = "G-NOT-ALLOWED"
        await im._handle_group_message(body_bad, force_mention=False)
        check(f"[{tag}] 不在白名单的群：不投递", len(await _drain(q)) == 0)

        # 8) 事件总数核对：一次戳 = 一个事件（无重复）
        await plugin.terminate() if hasattr(plugin, "terminate") else None
    finally:
        QQOfficialIMCapability._handle_message = orig_handle


async def main():
    await world(stock=True)
    await world(stock=False)
    print()
    print(f"PASSED ({PASS})" if not FAIL else f"{FAIL} FAILED (ok={PASS})")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
