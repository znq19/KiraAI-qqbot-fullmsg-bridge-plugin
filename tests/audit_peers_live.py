"""Live coexistence audit: load the real peer plugins in one process.

This is NOT a source-text check. Each peer module is imported from its real
checkout, its plugin class is instantiated and ``initialize()`` is awaited, then
one real message is pushed through the real QQ Official adapter with OUR plugin
also installed. Finally every plugin is terminated and we assert the adapter is
back to the core implementation.

Run:
    KIRA_CORE=/var/minis/shared/kira_up python3 tests/audit_peers_live.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import pathlib
import sys
import tempfile
import traceback
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
try:
    from _env import core_root as _CORE_ROOT, peers as _PEERS_DIR, peers_dir as _PEERS2_DIR
    CORE = pathlib.Path(str(_CORE_ROOT("3")))
    _PD = _PEERS_DIR()
    _PD2 = _PEERS2_DIR()
except Exception:
    CORE = pathlib.Path("/var/minis/shared/kira357")
    _PD = pathlib.Path("/var/minis/shared/peers")
    _PD2 = pathlib.Path("/var/minis/shared/peers2")
for path in (str(CORE), str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

(ROOT / "data").mkdir(parents=True, exist_ok=True)

PEERS = [
    ("accelerator", _PD / "compat_accelerator"),
    ("xml_tag_fixer", _PD / "compat_xml_tag_fixer"),
    ("session_merger", _PD / "compat_session_merger"),
    ("sustained", _PD / "compat_sustained_chat"),
    ("zchat", (_PD2 / "zchat") if (_PD2 / "zchat").exists() else (_PD2 / "sustained")),
]

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {extra}")


class _Node(dict):
    def __missing__(self, key):
        value = _Node()
        self[key] = value
        return value

    def get(self, key, default=None):
        return dict.get(self, key, default)


def snapshot(obj, names):
    out = {}
    for name in names:
        try:
            value = getattr(obj, name)
            # Bound methods are re-created on every access; compare the
            # underlying function so the diff reflects real patch targets.
            out[name] = id(getattr(value, "__func__", value))
        except Exception:
            out[name] = None
    return out


def diff(before, after):
    return sorted(k for k in before if before[k] != after[k])


class _Config:
    def __init__(self):
        self.values = _Node()

    def __getitem__(self, key):
        return self.values[key]

    def get(self, key, default=None):
        return self.values.get(key, default)

    def get_config(self, key, default=None):
        return self.values.get(key, default)

    def set_config(self, key, value):
        self.values[key] = value


def make_ctx(adapter):
    tmp = tempfile.mkdtemp(prefix="peer_data_")

    class Ctx:
        config = _Config()
        provider_mgr = MagicMock()
        plugin_mgr = MagicMock()
        session_mgr = MagicMock()
        message_processor = MagicMock()
        event_bus = MagicMock()

        class _Adapters:
            def get_adapters(self):
                return {"qqo": adapter}

            def get_adapter(self, name):
                return adapter if name == "qqo" else None

        adapter_mgr = _Adapters()

        def get_plugin_data_dir(self, *a, **k):
            return tmp

        def get_plugin_inst(self, *a, **k):
            return None

        def get_buffer(self, *a, **k):
            buf = MagicMock()
            buf.get_length.return_value = 0
            return buf

        async def send_message_chain(self, *a, **k):
            return None

    return Ctx()


def load_peer(label: str, directory: pathlib.Path):
    """Import <directory>/main.py as a synthetic package so relative imports work."""
    pkg_name = f"peer_{label}"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(directory)]
    pkg.__package__ = pkg_name
    sys.modules[pkg_name] = pkg
    spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", directory / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def find_plugin_class(module):
    from core.plugin import BasePlugin

    candidates = []
    for value in vars(module).values():
        if (
            isinstance(value, type)
            and issubclass(value, BasePlugin)
            and value is not BasePlugin
            and getattr(value, "__module__", "") == module.__name__
        ):
            candidates.append(value)
    return candidates[-1] if candidates else None


async def main() -> int:
    from core.adapter.adapter_info import AdapterInfo
    from core.adapter.context import AdapterContext
    from core.adapter.src.qq_official.qq_official import QQOfficialAdapter
    from core.chat import MessageChain
    from core.chat.message_elements import At, Reply, Text

    info = AdapterInfo(
        adapter_id="t", enabled=True, name="qqo", platform="QQ Official",
        config={"app_id": "a", "app_secret": "b", "permission_mode": "allow_list",
                "group_allow_list": ["G1"], "user_allow_list": ["U1"]},
    )
    adapter = QQOfficialAdapter(AdapterContext(info=info, event_queue=asyncio.Queue()))
    adapter.client = SimpleNamespace(
        api=SimpleNamespace(post_group_message=AsyncMock(return_value={"id": "sent"}),
                            post_c2c_message=AsyncMock(return_value={"id": "sent"})),
        robot=SimpleNamespace(id="bot-id", name="香里"),
        _connection=None,
    )
    adapter._client_task = SimpleNamespace(done=lambda: False)
    ctx = make_ctx(adapter)

    # ---- our plugin first (it patches the adapter/capability) ----
    import importlib.util as _ilu

    spec = _ilu.spec_from_file_location("live_bridge_main", ROOT / "main.py")
    bridge_mod = _ilu.module_from_spec(spec)
    sys.modules[spec.name] = bridge_mod
    spec.loader.exec_module(bridge_mod)
    bridge = bridge_mod.QQOfficialGroupBridge(ctx, {})
    await bridge._tick(report=False)

    cap = adapter.im
    check("bridge: _text_content patched on the capability",
          getattr(cap._text_content, "_kira_bridge_at", False))
    check("bridge: api send patched",
          getattr(adapter.client.api.post_group_message, "_kira_bridge_send", False))

    # ---- load every peer and initialize it in the same process ----
    from core.adapter.base import BaseAdapter
    from core.provider.provider_manager import ProviderManager
    from core.workflow.src.im.message_delivery import MessageDeliveryService

    targets = {
        "adapter": (adapter, ["send_group_message", "send_direct_message", "publish"]),
        "capability": (cap, ["_send_message", "_handle_message", "_text_content",
                             "_message_chain", "_remember_reply_id", "_is_self_quote"]),
        "api": (adapter.client.api, ["post_group_message", "post_c2c_message"]),
        "delivery": (MessageDeliveryService, ["send_message_chain"]),
        "provider": (ProviderManager, ["get_model_client"]),
    }
    before = {key: snapshot(obj, names) for key, (obj, names) in targets.items()}
    instances = []
    by_label = {}
    for label, directory in PEERS:
        if not (directory / "main.py").is_file():
            print(f"  skip  {label} 对照源码不在 {directory}（跳过）")
            continue
        try:
            module = load_peer(label, directory)
            cls = find_plugin_class(module)
            check(f"{label}: plugin class found", cls is not None, str(cls))
            if cls is None:
                continue
            inst = cls(ctx, {})
            instances.append((label, inst))
            by_label[label] = inst
            await inst.initialize()
            changed = []
            for key, (obj, names) in targets.items():
                changed.extend(f"{key}.{name}" for name in diff(before[key], snapshot(obj, names)))
            check(f"{label}: initialize() completed", True)
            print(f"       patches: {', '.join(changed) or '(none)'}")
            before = {key: snapshot(obj, names) for key, (obj, names) in targets.items()}
        except Exception as exc:
            check(f"{label}: initialize() completed", False,
                  f"{type(exc).__name__}: {exc}\n{traceback.format_exc()[-800:]}")

    # ---- our patch must still be the outermost and still work ----
    check("after peers: _text_content still ours",
          getattr(cap._text_content, "_kira_bridge_at", False))
    content = cap._text_content(MessageChain([At("PID123456", "香里"), Text("牛肉丸")]))
    check("after peers: @ renders exactly once", content.count("@") == 1, repr(content))
    check("after peers: no duplicated body", content.count("牛肉丸") == 1, repr(content))

    # ---- a real send goes through the real api wrapper ----
    wrapper = adapter.client.api.post_group_message
    send = getattr(wrapper, "_kira_bridge_orig", wrapper)
    send.return_value = {"id": "sent", "ext_info": {"ref_idx": "REF_X"}}
    send.side_effect = None
    await cap._send_message(
        "G1", MessageChain([Reply("qqo-x"), At("PID123456", "香里"), Text("牛肉丸")]), True)
    kwargs = send.await_args.kwargs
    check("after peers: real send used markdown for the native @",
          kwargs.get("msg_type") == 2, repr(kwargs.get("msg_type")))
    check("after peers: markdown contains one mention",
          str(kwargs.get("markdown")).count("qqbot-at-user") == 1,
          repr(kwargs.get("markdown")))

    # ---- real inbound path with every peer active ----
    await cap._handle_message(
        {"id": "human-1", "content": "hi", "group_openid": "G1",
         "author": {"member_openid": "U1", "username": "周武"},
         "message_scene": {"ext": ["msg_idx=REFIDX_HUMAN"]}, "attachments": []},
        is_group=True, force_mention=False)
    adapter.ctx.event_queue.get_nowait()
    await cap._handle_message(
        {"id": "quote-1", "content": "111", "group_openid": "G1", "message_type": 103,
         "author": {"member_openid": "U1", "username": "周武"},
         "msg_elements": [{"content": "牛肉丸", "msg_idx": "REF_X",
                           "author": {"id": "U1", "bot": False}}],
         "attachments": []},
        is_group=True, force_mention=False)
    event = adapter.ctx.event_queue.get_nowait()
    check("after peers: quote of our message still wakes",
          bool(event.message.is_mentioned), repr(event.message.is_mentioned))
    check("after peers: reply id still resolved",
          event.message.chain.message_list[0].message_id != "",
          repr(event.message.chain.message_list[0].message_id))

    # ---- cross-plugin functional checks (real code paths, not just loading) ----
    from core.tag import TagSet

    ts = TagSet()
    try:
        ts.register(bridge_mod.MarkdownTag(bridge.ctx, "md"))
        ts.register(bridge_mod.KeyboardTag(bridge.ctx, "kb"))
    except Exception as exc:
        check("our tags register into a real TagSet", False, str(exc))

    fixer = by_label.get("xml_tag_fixer")
    if fixer is not None:
        try:
            await fixer.cache_registered_tags(None, None, ts)
            raw = ('<msg><markdown>## 标题\n**粗** < b & c</markdown>'
                   '<keyboard>{"content":{"rows":[]}}</keyboard></msg>')
            fixed = fixer.fix_xml(raw)
            # fix_xml returns XML: `&lt;` there is correct escaping and the
            # downstream ElementTree parse turns it back into `<`. Verify the
            # real end state the model/message chain sees, not the raw string.
            import xml.etree.ElementTree as ET

            parsed = ET.fromstring(f"<root>{fixed}</root>")
            md = parsed.find(".//markdown")
            kb = parsed.find(".//keyboard")
            check("xml_fixer: markdown body round-trips",
                  md is not None and md.text == "## 标题\n**粗** < b & c",
                  repr(md.text if md is not None else None))
            check("xml_fixer: keyboard JSON survives",
                  kb is not None and '"content"' in (kb.text or ""),
                  repr(kb.text if kb is not None else None))
        except Exception as exc:
            check("xml_fixer: functional check", False, f"{type(exc).__name__}: {exc}")

    sustained = by_label.get("sustained")
    if sustained is not None and hasattr(sustained, "_render_chain_for_jev"):
        try:
            rendered = sustained._render_chain_for_jev(event.message.chain)
            check("S chat: quoted reply is visible to its judge",
                  "[引用回复]" in rendered, rendered)
        except Exception as exc:
            check("S chat: quoted reply is visible to its judge", False, str(exc))

    zchat = by_label.get("zchat")
    if zchat is not None and getattr(zchat, "enhance", None) is not None:
        try:
            kind = zchat.enhance._detect_kind(event)
            check("Z chat: quote classified as reply (unchanged by us)",
                  kind == "reply", repr(kind))
        except Exception as exc:
            check("Z chat: quote classified as reply (unchanged by us)", False, str(exc))

    # ---- terminate in reverse order and verify no residue ----
    for label, inst in reversed(instances):
        try:
            await inst.terminate()
        except Exception as exc:
            check(f"{label}: terminate()", False, f"{type(exc).__name__}: {exc}")
    try:
        await bridge.terminate()
    except Exception as exc:
        check("bridge: terminate()", False, str(exc))

    check("after terminate: core _text_content restored",
          not getattr(cap._text_content, "_kira_bridge_at", False))
    restored = cap._text_content(MessageChain([At("PID123456", "香里"), Text("牛肉丸")]))
    check("after terminate: core format back", "qqbot-at-user" in restored, repr(restored))

    print()
    print("PASSED" if not FAIL else f"{FAIL} FAILED")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
