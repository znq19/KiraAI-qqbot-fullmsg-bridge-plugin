"""v1.7.0 性能 / 内存有界审计：戳一戳热路径、群动态、禁言状态。"""

import os
import sys
import time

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


def bench(fn, n=20000):
    for _ in range(3):          # 预热（排除首次 import / 缓存构建成本）
        fn()
    t0 = time.perf_counter()
    for _ in range(n):
        fn()
    return (time.perf_counter() - t0) / n * 1e6  # µs/op


def main():
    import nudge as N
    import mute_state as M

    plain = {"message_type": 0, "content": "你好", "author": {"member_openid": "U1"}}
    nudge_body = {
        "id": "N1", "group_openid": "G1", "message_type": 104, "content": "小华戳了戳你",
        "author": {"member_openid": "U1", "username": "小华"},
        "nudge": {"from": {"member_openid": "U1", "username": "小华"},
                  "to": {"member_openid": "B1", "is_you": True}, "action": "戳一戳"},
    }
    us_plain = bench(lambda: N.parse_nudge(plain, True, ["B1"]))
    check("普通消息 parse_nudge 快路径 < 2µs", us_plain < 2.0, f"{us_plain:.2f}µs")
    us_nudge = bench(lambda: N.parse_nudge(nudge_body, True, ["B1"]), 5000)
    check("戳一戳 parse_nudge < 40µs", us_nudge < 40.0, f"{us_nudge:.2f}µs")

    info = N.parse_nudge(nudge_body, True, ["B1"])
    us_text = bench(lambda: N.nudge_text(info), 5000)
    check("nudge_text < 30µs", us_text < 30.0, f"{us_text:.2f}µs")

    class T:
        def __init__(self, t):
            self.text = t

    from types import SimpleNamespace
    us_apply = bench(lambda: N.apply_nudge_event(
        SimpleNamespace(message=SimpleNamespace(
            chain=[T("x")], is_notice=False, is_mentioned=False, raw_message=None,
            sender=SimpleNamespace(user_id="U1", nickname="小华", group_nickname=None))),
        info, Text=T), 3000)
    check("戳一戳转换（原地改 event）< 120µs", us_apply < 120.0, f"{us_apply:.2f}µs")

    store = N.NudgeEnvStore()
    a = {"to_self": False, "actor_id": "A", "actor_name": "阿明", "target_id": "T",
         "target_name": "小刚", "action": "戳一戳", "suffix": "", "bot_sender": False}
    t0 = time.perf_counter()
    for i in range(100000):
        store.add(f"sid{i % 300}", a)
    dt = time.perf_counter() - t0
    check("群动态 10 万次 add < 2s（有界、无泄漏）", dt < 2.0, f"{dt:.2f}s")
    check("群动态会话数封顶（≤256）", len(store._events) <= 256, str(len(store._events)))
    sid = next(iter(store._events))
    check("群动态每会话事件数封顶（≤20）", len(store._events[sid]) <= 20,
          str(len(store._events[sid])))
    us_render = bench(lambda: store.render(sid), 2000)
    check("群动态 render < 200µs", us_render < 200.0, f"{us_render:.2f}µs")

    ms = M.MuteStateStore()
    for i in range(10000):
        ms.note_failure("qqo", f"G{i}")
        ms.is_muted("qqo", f"G{i}")
    check("禁言状态表封顶（≤256）", len(ms._state) <= 256, str(len(ms._state)))
    us_mute = bench(lambda: ms.is_muted("qqo", "G-none"), 20000)
    check("禁言判断 < 1µs", us_mute < 1.0, f"{us_mute:.2f}µs")

    import lifecycle as L
    body = {"group_openid": "G1", "op_member_openid": "U1", "member_openid": "U2",
            "member_role": "admin", "previous_member_role": "member"}
    us_lc = bench(lambda: L.describe_event(L.EVENT_GROUP_MEMBER_ROLE_CHANGE, body), 5000)
    check("生命周期事件描述 < 60µs", us_lc < 60.0, f"{us_lc:.2f}µs")

    print()
    print(f"PASSED ({PASS})" if not FAIL else f"{FAIL} FAILED (ok={PASS})")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
