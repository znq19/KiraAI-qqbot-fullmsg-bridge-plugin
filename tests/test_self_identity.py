"""Self identity freshness / adapter isolation + quoted-reply At mode.

Run (needs KiraAI core on sys.path):
    KIRA_CORE=/var/minis/shared/kira_up python3 tests/test_self_identity.py
"""

from __future__ import annotations

import os
import sys
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
CORE = os.environ.get("KIRA_CORE", "/var/minis/shared/kira_up")
for path in (ROOT, CORE, HERE):
    if path not in sys.path:
        sys.path.insert(0, path)

import smoke_v3  # noqa: E402
from core.chat import MessageChain  # noqa: E402
from core.chat.message_elements import At, Reply, Text  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f"  {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main() -> int:
    plugin = smoke_v3.make_plugin(smoke_v3.make_adapter())
    suffix = uuid.uuid4().hex[:8]
    target = f"G-{suffix}"
    other_target = f"G2-{suffix}"
    id_a, mem_a, id_b, id_c = (f"ID_{name}_{suffix}" for name in ("A", "MEM_A", "B", "C"))

    # 1) learn self id + name
    plugin.remember_self_identity(
        target, id_a, "香里", ids=[id_a, mem_a], adapter_name="qqo"
    )
    check("self ids learned", {id_a, mem_a} <= plugin.self_ids_for(target, "qqo"))
    check("self name learned", plugin.self_names_for(target, "qqo") == {"香里"},
          repr(plugin.self_names_for(target, "qqo")))

    # 2) rename is picked up immediately, only two names retained
    plugin.remember_self_identity(target, None, "香子", adapter_name="qqo")
    check("rename: newest name wins", "香子" in plugin.self_names_for(target, "qqo"))
    plugin.remember_self_identity(target, None, "香香", adapter_name="qqo")
    names = plugin.self_names_for(target, "qqo")
    check("rename: stale name dropped (max 2)", names == {"香香", "香子"}, repr(names))

    # 3) adapter isolation: another bot's identity must not leak
    plugin.remember_self_identity(
        target, id_b, "别的机器人", ids=[id_b], adapter_name="qqo2"
    )
    check("adapter isolation: ids", id_b not in plugin.self_ids_for(target, "qqo"))
    check("adapter isolation: names", "别的机器人" not in plugin.self_names_for(target, "qqo"))
    check("adapter isolation: own view", id_b in plugin.self_ids_for(target, "qqo2"))

    # 4) self ids are adapter-scoped, not conversation-scoped: every id in the
    #    set belongs to this bot account, so recognising it in another group is
    #    correct (and prevents a missed wake after a restart).
    plugin.remember_self_identity(
        other_target, id_c, "香里", ids=[id_c], adapter_name="qqo"
    )
    check("self ids are adapter-scoped", id_c in plugin.self_ids_for(target, "qqo"))

    # 5) at mode: quote replies are controlled separately
    plugin.at_mode = "native"
    plugin.reply_at_mode = "inherit"
    check("mode: inherit follows native",
          plugin._effective_at_mode(MessageChain([Reply("x"), Text("hi")])) == "native")
    plugin.reply_at_mode = "text"
    check("mode: quote -> text",
          plugin._effective_at_mode(MessageChain([Reply("x"), At("p"), Text("hi")])) == "text")
    check("mode: non-quote stays native",
          plugin._effective_at_mode(MessageChain([At("p"), Text("hi")])) == "native")
    plugin.at_mode = "text"
    plugin.reply_at_mode = "native"
    check("mode: quote can opt back in",
          plugin._effective_at_mode(MessageChain([Reply("x"), At("p")])) == "native")
    check("mode: non-quote follows global text",
          plugin._effective_at_mode(MessageChain([At("p")])) == "text")

    print()
    print("PASSED" if not FAILS else f"{len(FAILS)} FAILED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
