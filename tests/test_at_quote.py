"""At rendering modes + self-quote detection (multi-bot safe).

Run: python3 tests/test_at_quote.py

These are pure/unit level checks (no network, no framework import): the same
functions the adapter patches use at runtime.
"""

from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from qqbot_bridge import (  # noqa: E402
    at_mode_for,
    render_plain_at,
)
from v3_support import V3Enhancer  # noqa: E402


class _Logger:
    def info(self, *a, **k):
        pass

    warn = warning = debug = error = info


class _Plugin:
    def __init__(self, ids=(), names=(), sent_refs=()):
        self.ids = set(ids)
        self.names = set(names)
        self.sent_refs = set(sent_refs)

    def self_ids_for(self, target_id, adapter_name=None):
        return set(self.ids)

    def self_names_for(self, target_id, adapter_name=None):
        return set(self.names)

    def sent_ref_known(self, adapter, target_id, is_group, ref_idx):
        return str(ref_idx) in self.sent_refs


def enhancer(plugin) -> V3Enhancer:
    item = V3Enhancer(plugin, _Logger())
    item._adapter = object()
    item._im = None
    return item


def quote(author=None, msg_idx=None, content="多说几句嘛"):
    element = {"content": content}
    if author is not None:
        element["author"] = author
    if msg_idx is not None:
        element["msg_idx"] = msg_idx
    return {
        "id": "quote-1",
        "group_openid": "g1",
        "message_type": 103,
        "msg_elements": [element],
    }


def cases():
    ok = []

    def check(name, cond):
        ok.append((name, bool(cond)))

    # ---- render_plain_at -------------------------------------------------
    fixed, changed = render_plain_at(
        '<qqbot-at-user id="ABC12345" /> 你好', lambda pid: "香里"
    )
    check("plain_at: new markup -> @name", changed and fixed == "@香里 你好")
    fixed, changed = render_plain_at("<@ABC12345>你好", lambda pid: "香里")
    check("plain_at: legacy markup -> @name", changed and fixed == "@香里你好")
    fixed, changed = render_plain_at("<qqbot-at-all />", lambda pid: "x")
    check("plain_at: at-all", changed and fixed == "@全体成员")
    fixed, changed = render_plain_at("没有 at", lambda pid: "x")
    check("plain_at: untouched", not changed and fixed == "没有 at")

    # ---- at_mode_for -----------------------------------------------------
    check("mode: quote+text", at_mode_for(True, "native", "text") == "text")
    check("mode: quote+inherit", at_mode_for(True, "native", "inherit") == "native")
    check("mode: normal+reply-text", at_mode_for(False, "native", "text") == "native")
    check("mode: normal+global-text", at_mode_for(False, "text", "inherit") == "text")
    check("mode: bad values", at_mode_for(True, "bad", "bad") == "native")

    # ---- self quote: author is authoritative ------------------------------
    me = _Plugin(ids={"SELF1"}, names={"香里"}, sent_refs={"REF_ME"})
    e = enhancer(me)
    check("self: our bot id",
          e._quoted_is_self(quote({"id": "SELF1", "bot": True}), True, "g1"))
    check("other bot: different id is never ours",
          not e._quoted_is_self(quote({"id": "OTHER", "bot": True}, content="多说几句嘛"), True, "g1"))
    check("other bot: different name",
          not e._quoted_is_self(quote({"id": "OTHER", "username": "别的机器人", "bot": True}), True, "g1"))
    check("human author: never ours",
          not e._quoted_is_self(quote({"id": "U1", "bot": False}, content="多说几句嘛"), True, "g1"))
    same_name = _Plugin(ids=set(), names={"香里"})
    check("our name when no self id known",
          enhancer(same_name)._quoted_is_self(
              quote({"id": "OTHER", "username": "香里", "bot": True}), True, "g1"))
    check("same name but a different known id is not ours",
          not e._quoted_is_self(
              quote({"id": "OTHER", "username": "香里", "bot": True}), True, "g1"))

    # ---- ref index -------------------------------------------------------
    check("self: our ref index",
          e._quoted_is_self(quote(msg_idx="REF_ME", content="完全不同"), True, "g1"))
    check("other ref index is not ours",
          not e._quoted_is_self(quote(msg_idx="REF_OTHER", content="完全不同"), True, "g1"))

    # ---- no provable owner: never guess from the text -------------------
    check("no author, no ref: stays silent even with identical text",
          not e._quoted_is_self(quote(content="多说几句嘛"), True, "g1"))
    check("no author, no ref: other text also silent",
          not e._quoted_is_self(quote(content="完全不同的内容"), True, "g1"))

    # ---- no accidental wake ---------------------------------------------
    check("plain message is not a quote",
          not e._quoted_is_self({"id": "m", "content": "hi"}, True, "g1"))
    return ok


def main() -> int:
    results = cases()
    failed = [name for name, ok in results if not ok]
    for name, ok in results:
        print(("PASS " if ok else "FAIL ") + name)
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
