"""QQ官方bot兼容与增强补丁 — KiraAI plugin（2.x / 3.0 双世代）。

定位
----
* **2.x**：核心缺东西 ⇒ 补丁型增强（补解析器、接管事件、补发送链）。
* **3.0**：核心已把「全量群消息 / 真昵称 / @ 解析 / 引用收发 / 去重 / 富内容归一化」
  都做完了 ⇒ **纯增强插件**，只做核心没做的部分，绝不重复接管、绝不造事件。
* **同一份代码**靠 `core_profiles.detect()` 自动判世代，用户零配置。

在 2.x 上补什么
------------
  ① `_parser unknown event group_message_create` —— 给 qq-botpy 补群全量消息解析器；
  ② @ 消息与单聊统一接管（昵称取真实 QQ 昵称，而非 32 位 OpenID）；
  ③ `is_mentioned` 按 NapCat 语义判定；④ 同一 msg_id 去重；
  ⑤ 自动记住昵称；⑥ 主动消息兜底（被动窗口失效时）。

两版都做的新增能力（3.0 也没有）
--------------------------
  A. **群名**：`GET /v2/groups/{openid}/info` 后台拉一次 + 本地缓存
     （白名单接口，失败自动降级为 openid，用户无需任何操作）；
  B. **markdown / 键盘**：`<markdown>` / `<keyboard>` 标签 → 发送层分流
     （纯文本消息没有 @ 能力，markdown = 能排版 + 能真 @）；
  C. **互动回调**：INTERACTION_CREATE → 3 秒内回执 → 转成一条消息给模型；
  D. **群管理工具**：撤回 / 禁言 / 禁言查询 / 机器人群内状态（Route 直发，跨世代通用）；
  E. **成员事件**（需 `extra_intents` 开关）：成员进出 / 加群申请；
  F. **3.0 引用唤醒补洞**：核心判据只认内存里"自己发过的消息"，重启即失效。

性能、阻塞与可逆性约定
----------------------
* 消息路径上**没有同步 I/O、没有锁、没有无界循环**；
* 群名拉取一律 `create_task` 后台执行；昵称/群名落盘走 `asyncio.to_thread`；
* 每个异常都被兜住并降级成一条日志，绝不把异常抛回 botpy 的事件循环；
* 所有 KiraAI 私有属性都用 `getattr` 防御式读取；
* **补丁全部可逆**：把 `enabled` 关掉后，下一次巡检会把所有补丁还原成框架原生实现。
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import sys
import time
from collections import OrderedDict

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

if "qqbot_bridge" in sys.modules:
    try:
        importlib.reload(sys.modules["qqbot_bridge"])
    except Exception:
        pass

from core.plugin import BasePlugin, logger

try:  # 钩子装饰器与优先级：老/裁剪过的 core 可能没有 → 降级为"不注入工具与标签"
    from core.plugin import Priority, on

    _HOOKS_AVAILABLE = True
except Exception:  # pragma: no cover
    Priority = None  # type: ignore
    on = None  # type: ignore
    _HOOKS_AVAILABLE = False

try:  # 标签基类：同上
    from core.tag import BaseTag
except Exception:  # pragma: no cover
    class BaseTag:  # type: ignore
        name = None
        description = None
        parent = "msg"

        def __init__(self, ctx=None, **kwargs):
            self.ctx = ctx

        def __init_subclass__(cls, **kw):
            super().__init_subclass__(**kw)

if not _HOOKS_AVAILABLE:
    def _noop_hook(*_a, **_kw):
        def _inner(func):
            return func

        return _inner

    class _OnStub:
        llm_request = staticmethod(_noop_hook)

    on = _OnStub()  # type: ignore

    class _PriorityStub:
        MEDIUM = 0
        SYS_HIGH = 100

    Priority = _PriorityStub  # type: ignore
from core.chat import Group, User
from core.chat.message_elements import At, File, Image, Reply, Text
from core.chat.message_utils import KiraIMMessage, KiraMessageEvent, KiraIMSentResult
from gen3_compat import elements_kw

from core_profiles import (
    GEN_UNKNOWN,
    GEN_V2,
    GEN_V3,
    CoreProfile,
    detect as detect_profile,
    is_allowed as profile_is_allowed,
    message_types_of,
)
from c2c_stream import C2CStreamManager
from llm_stream_bridge import LLMStreamBridge
import sticker_support
from group_names import GroupInfoCache
from rich_content import (
    CARD_TAG_DESCRIPTION,
    CardMarker,
    KEYBOARD_TAG_DESCRIPTION,
    KeyboardMarker,
    MarkdownText,
    MARKDOWN_TAG_DESCRIPTION,
    SuggestMarker,
    SUGGEST_HINT,
    split_outgoing_markers,
    validate_card,
    validate_keyboard,
    validate_suggest,
)
from interactions import InteractionBridge
from api_send import (
    looks_like_md_reject,
    PENDING_CARD,
    PENDING_KB,
    PENDING_KB_SPEC,
    PENDING_MD,
    PENDING_SUGGEST,
    QUOTE_REF,
    ApiSendPatcher,
)
import button_policy
from admin_tools import build_tools as build_admin_tools
from button_tools import build_button_tools
from v3_support import V3Enhancer
from nudge import NudgeEnvStore, parse_nudge, apply_nudge_event, RESULT_DROP
from lifecycle import (
    LIFECYCLE_EVENTS,
    NEEDS_PARSER as LIFECYCLE_NEEDS_PARSER,
    body_of as lifecycle_body_of,
    describe_event as describe_lifecycle_event,
)
from mute_state import MuteStateStore, is_mute_error

from qqbot_bridge import (
    EVENT_C2C_MESSAGE,
    EVENT_GROUP_AT_MESSAGE,
    EVENT_GROUP_MESSAGE,
    KIND_AT,
    KIND_DM,
    KIND_FULL,
    IdentityStore,
    MessageDedup,
    SelfIdentity,
    attach_client_handler,
    build_event,
    check_adapter_capabilities,
    collect_self_ids,
    dedup_key,
    detach_client_handler,
    drop_live_parser,
    at_user_markup,
    at_mode_for,
    collect_self_identity,
    describe_member_event,
    extract_msg_idx,
    extract_sent_ref_idx,
    normalize_outgoing_markup,
    render_plain_at,
    strip_at_markup,
    inject_live_parser,
    install_class_parser,
    install_member_parser,
    build_member_event,
    MEMBER_EVENTS,
    normalize_body,
    normalize_mentions,
    restore_class_parser,
)

_SELF_PLUGIN_ID = "qqbot-fullmsg-bridge"

#: 引用索引兜底表（适配器不支持挂属性时按名字共享）
_REF_STORES_BY_NAME: dict = {}


def ref_store_for(adapter):
    """取「适配器级」共享的引用索引。

    挂在**适配器对象**上而不是插件实例上 —— 热重载/多次加载时，
    负责收消息的实例和负责发消息的实例可能不是同一个，
    各存一份就会出现「明明记过、却查不到」（用户实测踩到）。
    """
    try:
        store = getattr(adapter, "_qqbot_bridge_refs", None)
        if store is None:
            store = OrderedDict()
            adapter._qqbot_bridge_refs = store
        return store
    except Exception:
        pass
    name = str(getattr(getattr(adapter, "info", None), "name", "?"))
    return _REF_STORES_BY_NAME.setdefault(name, OrderedDict())



def _plugin_version() -> str:
    try:
        with open(os.path.join(_PLUGIN_DIR, "manifest.json"), encoding="utf-8") as fh:
            return str(json.load(fh).get("version") or "?")
    except Exception:
        return "?"

#: 15s 巡检：插件与适配器的启动顺序不确定，客户端重建要重新挂载，配置变更要能还原。
#: 每次巡检只是幂等的 dict/getattr 操作，成本可忽略。
_WATCH_INTERVAL = 15.0

#: 能力对象解析结果缓存：`id(adapter) -> 能力对象 | _MISS`
#: （能力对象在适配器生命周期内不变；`id()` 作键足够，适配器对象不会中途回收）
_capability_cache: dict = {}
_MISS = object()


def _resolve_im_capability(adapter):
    """解析 3.0 的 IM 能力对象（**模块级 import，只做一次**）。

    放在模块级是为了避免在热路径（每 15s 巡检）里反复执行 import 语句 ——
    虽然 `sys.modules` 有缓存，但每次仍要付出查表开销，没必要。
    """
    try:
        from core.adapter.capabilities import IMCapability
    except Exception:
        return None
    try:
        return adapter.get_capability(IMCapability)
    except Exception:
        return None

_ALL_EVENTS = (EVENT_GROUP_MESSAGE, EVENT_GROUP_AT_MESSAGE, EVENT_C2C_MESSAGE)
_HANDLERS = ("on_group_message_create", "on_group_at_message_create", "on_c2c_message_create")


def _group_names_path():
    """群名缓存落盘位置（与 identities.json 同目录）。"""
    try:
        from core.utils.path_utils import get_config_path

        return str(get_config_path() / "plugins" / _SELF_PLUGIN_ID / "groups.json")
    except Exception:
        try:
            return os.path.join(_PLUGIN_DIR, "data", "groups.json")
        except Exception:
            return None


#: 横幅只打一次（每次进程）
_BANNER_DONE = False


#: 本进程 import 时，main.py 的指纹 —— 用来发现"磁盘已更新、内存还是旧代码"。
_IMPORT_FINGERPRINT = ""
_IMPORTED_AT = 0.0


def _module_fingerprint(path: str = "") -> str:
    """算 main.py 的 md5（读不到就返回空串）。"""
    try:
        import hashlib

        target = path or os.path.join(_PLUGIN_DIR, "main.py")
        with open(target, "rb") as fh:
            return hashlib.md5(fh.read()).hexdigest()
    except Exception:
        return ""


def _remember_import_fingerprint() -> None:
    global _IMPORT_FINGERPRINT, _IMPORTED_AT
    _IMPORT_FINGERPRINT = _module_fingerprint()
    _IMPORTED_AT = time.time()


def _kb_spec_of(chain) -> Optional[dict]:
    """从消息链里找出键盘元素的**策略声明**（没有就 None）。"""
    try:
        for ele in (chain or []):
            spec = getattr(ele, "kirai_spec", None)
            if isinstance(spec, dict) and spec:
                return spec
    except Exception:
        pass
    return None


def _identity_src_ok(src: str):
    """纯函数：这段源码里有没有"身份改写"（便于被测试反向验证）。

    返回 ``(是否合格, 缺失项列表)``。
    """
    need = {
        "正文带名": "{_nick} 点击了" in src,
        "未知用户占位": "未知用户(" in src,
    }
    return all(need.values()), [k for k, v in need.items() if not v]


def _identity_code_selfcheck() -> str:
    """运行时自检：**内存里真正在跑的**代码 + **磁盘上的文件**，两边都看。

    为什么要两边都看（2026-10-10 实测）：热重载时会出现
    「磁盘已是新版、内存里还挂着旧实例」——只报一个会让人误判。
    两者不一致时，这里会**直接点破该怎么做**。
    """
    # ---- ① 内存里正在跑的（优先；读不到就算了，不报假错）----
    ok_mem = None
    _lines_mem = 0
    cls = globals().get("QQOfficialBridge")
    if cls is None:
        try:
            import sys as _sys

            for _m in list(_sys.modules.values()):
                _c = getattr(_m, "QQOfficialBridge", None)
                if isinstance(_c, type) and hasattr(_c, "publish_synthetic_event"):
                    cls = _c
                    break
        except Exception:                        # noqa: BLE001
            cls = None
    if cls is not None:
        try:
            import inspect

            _src_mem = inspect.getsource(cls.publish_synthetic_event)
            ok_mem, _ = _identity_src_ok(_src_mem)
            _lines_mem = len(_src_mem.splitlines())
        except Exception:                        # noqa: BLE001
            ok_mem = None

    # ---- ② 磁盘上的文件 ----
    _src_disk = ""
    try:
        with open(os.path.join(_PLUGIN_DIR, "main.py"), encoding="utf-8") as _fh:
            _src_disk = _fh.read()
    except Exception:                            # noqa: BLE001
        _src_disk = ""
    ok_disk, _bad_disk = _identity_src_ok(_src_disk) if _src_disk else (None, [])

    # ---- ③ 组合结论 ----
    if ok_mem is True and ok_disk is True:
        return f"✅（内存={_lines_mem} 行 / 磁盘一致）"
    if ok_mem is False and ok_disk is True:
        return ("⚠ 磁盘已是新版，但**内存里还在跑旧代码** ⇒ "
                "禁用再启用插件（或重启核心）即可 —— 这正是「更新了却没变化」的现场")
    if ok_mem is True and ok_disk is False:
        return "⚠ 内存是新版、磁盘却是旧文件（多半装错目录/刚回滚过）"
    if ok_disk is True:
        return (f"✅（磁盘 main.py，{len(_src_disk.splitlines())} 行；"
                "内存源码读不到，通常是文件刚被替换）")
    if ok_mem is True:
        return "✅（内存中的函数；磁盘读不到）"
    _miss = ",".join(_bad_disk) or "读不到 main.py"
    return f"❌ {_miss} ⇒ **装的是旧版 / 装到了别的副本**"


def _log_banner_once() -> None:
    """打一条"信息量大"的启动横幅（**排查问题的第一现场**）。

    为什么要它：用户反馈问题时最常说"我更新了"，但**日志里没有办法确认跑的是哪一版**；
    语音问题又高度依赖两个外部件（silk 编码器 / ffmpeg）。
    ⇒ 每次挂载打一行：版本 + 语音转码依赖 + 图片规范化依赖 + 表情包状态。
    """
    global _BANNER_DONE
    if _BANNER_DONE:
        return
    _BANNER_DONE = True
    try:
        import audio_silk

        enc = audio_silk._silk_encoder()
        ffm = audio_silk._ffmpeg_exe()
        try:
            n_c = len(audio_silk._ffmpeg_candidates())
        except Exception:
            n_c = 1 if ffm else 0
        silk_ok = f"✅{enc}" if enc else "❌未安装（语音条会退化成文件卡片）"
        # ★ 2026-10-10：横幅直接标出**用的是哪个 ffmpeg**（多少个候选）——
        #   Windows 上出现过 imageio 自带 ffmpeg 报 0xC0000142 的现场，
        #   一眼就能知道该换哪个二进制（插件配置 ffmpeg_path / 装系统 ffmpeg）。
        ff_ok = f"✅{ffm}（候选 {n_c} 个）" if ffm else "❌未安装"
    except Exception:
        silk_ok, ff_ok = "?", "?"
    try:
        from PIL import Image as _I  # noqa: F401

        pil_ok = "✅"
    except Exception:
        pil_ok = "❌未安装（GIF/WEBP 图片无法转成平台接受的 PNG）"
    try:
        import audio_silk as _asilk2

        _cap = _asilk2.voice_limit()
        trim_ok = f"✅{_cap:.0f}s" if _cap else "已关闭（超长发文件卡片）"
    except Exception:
        trim_ok = "?"
    logger.info(
        # ★ 2026-10-10：**把"加载自哪个目录"也打出来** —— 线上出现过
        #   "我说更新了、日志却还是旧行为"的情形（合并 PR ≠ 装上了文件）。
        #   有这一行，看一眼就知道跑的是哪一份代码；若日志正文还是
        #   `[按钮] 用户点击了：`（旧文案）而版本显示 >= 1.6.27 ⇒ 装到了别的副本。
        "[QQBOT-BRIDGE] ╔═ 版本 v%s（加载自 %s）｜**身份改写=%s**｜"
        "语音转码：silk 编码器=%s、ffmpeg=%s｜图片规范化(Pillow)=%s｜语音条上限=%s═╗ "
        "想确认问题请先看这一行（日志里搜 QQBOT-BRIDGE）",
        _plugin_version(), _PLUGIN_DIR, _identity_code_selfcheck(),
        silk_ok, ff_ok, pil_ok, trim_ok,
    )


def _split_keywords(value) -> tuple:
    """把配置里的"逗号/空格/顿号分隔"关键词串切成去重小写元组。"""
    import re as _re

    if isinstance(value, (list, tuple)):
        items = [str(v) for v in value]
    else:
        items = _re.split(r"[,，、\s]+", str(value or ""))
    out = []
    for item in items:
        kw = item.strip().lower()
        if kw and kw not in out:
            out.append(kw)
    return tuple(out) or ("sticker",)


def _identity_path():
    """Where to persist the auto-learned nickname directory."""
    try:
        from core.utils.path_utils import get_config_path

        return str(get_config_path() / "plugins" / _SELF_PLUGIN_ID / "identities.json")
    except Exception:
        try:
            return os.path.join(_PLUGIN_DIR, "data", "identities.json")
        except Exception:
            return None



def _find_kirai_plugin(plugin_mgr: Any):
    """从插件注册表里找到 **内置 kira-ai 插件实例**（找不到返回 None）。

    防御式读取（与 sticker_support.plugin_present 同一套思路）：任何异常都当"没有"。
    """
    if plugin_mgr is None:
        return None
    for getter in ("list_plugins", "get_registered_plugins", "get_plugins"):
        fn = getattr(plugin_mgr, getter, None)
        if not callable(fn):
            continue
        try:
            items = fn() or []
        except Exception:
            continue
        entries = list(items.values()) if isinstance(items, dict) else list(items)
        for item in entries:
            try:
                mod = str(getattr(item, "__module__", "") or "")
                cls = str(type(item).__name__)
                if "builtin_plugins" in mod and ("kira" in mod.lower() or cls == "KiraAIPlugin"):
                    return item
            except Exception:
                continue
    return None


#: Notice 补丁的版本戳（改了实现就 +1 —— 保证热重载能替换掉旧实现）
_NOTICE_PATCH_BUILD = "3"


def _patch_notice_identity(plugin: Any, logger_: Any = None) -> bool:
    """把 kira-ai 的 `_format_user_message` 包成"notice 也带名字"。幂等、**绝不搞崩对方**。

    is_notice 语义保持不变（历史里仍标记为 notice），只是**显示给模型的那一行**
    补上 `group_name` / `user_nickname`。

    ★★ 2026-10-10 紧急修正：`plugin` 可能是**类**（插件注册表给的就是类），
      此时 `getattr(类, "方法")` 是**未绑定函数** —— 必须用 `orig_fn(self, msg)` 调用。
      上一版按"已绑定"调 `_orig(msg)` ⇒ 少传 self ⇒ kira-ai 的 `on_llm_req`
      **对每条消息都 TypeError**（线上 ERROR）。现在对"类 / 实例"都正确。
    """
    if plugin is None:
        return False
    raw = getattr(plugin, "_format_user_message", None)
    if not callable(raw):
        return False
    is_cls = isinstance(plugin, type)
    target_cls = plugin if is_cls else type(plugin)
    # 统一取底层函数（未绑定）
    orig_fn = raw if is_cls else getattr(raw, "__func__", raw)
    # ★★★ 2026-10-10 线上第二次事故：**我们自己的旧补丁还在类上**时，
    #   `raw` 拿到的是旧补丁本身 ⇒ 再包一层就成"套娃"（调用链里又走到坏那层）。
    #   ⇒ 一路沿 `_kira_bridge_orig` 剥到**真正的原始函数**。
    _hops = 0
    while getattr(orig_fn, "_kira_bridge_notice_identity", None) and _hops < 8:
        _nxt = getattr(orig_fn, "_kira_bridge_orig", None)
        if not callable(_nxt):
            break
        orig_fn = _nxt
        _hops += 1
    # ★ 版本化标记：热重载时若类上残留的是**旧版**（含已知会崩的那版）就重新包装，
    #   否则坏补丁会一直留在类上、只有完整重启才会好。
    if getattr(orig_fn, "_kira_bridge_notice_identity", None) == _NOTICE_PATCH_BUILD:
        return True
    try:
        from datetime import datetime as _dt

        from core.chat.message_utils import KiraIMMessage as _KIMM

        def _fmt(self, msg, _orig=orig_fn):
            try:
                if isinstance(msg, _KIMM) and getattr(msg, "is_notice", False):
                    ts = msg.timestamp
                    tz = self.ctx.get_timezone()
                    dt = _dt.fromtimestamp(ts, tz=tz) if tz else _dt.fromtimestamp(ts)
                    ds = self._get_current_time_str(dt=dt)
                    if msg.is_group_message():
                        return (f"[{ds}] Notice [group_name: {msg.group.group_name} "
                                f"group_id: {msg.group.group_id} user_nickname: "
                                f"{msg.sender.nickname}, user_id: {msg.sender.user_id}]"
                                f" | {msg.message_str}")
                    return (f"[{ds}] Notice [user_nickname: {msg.sender.nickname}, "
                            f"user_id: {msg.sender.user_id}] | {msg.message_str}")
            except Exception:
                pass
            # ★ 主路：按"未绑定函数"调用（自带 self）；万一对方其实是绑定方法，
            #   这里会 TypeError —— 再按"已绑定"调一次（绝不把 kira-ai 搞崩）。
            try:
                return _orig(self, msg)
            except TypeError:
                return _orig(msg)

        _fmt._kira_bridge_notice_identity = _NOTICE_PATCH_BUILD
        _fmt._kira_bridge_orig = orig_fn
        setattr(target_cls, "_format_user_message", _fmt)
        if logger_ is not None:
            logger_.info(
                "[QQBOT-BRIDGE] 已给 kira-ai 补上「Notice 也显示名字」"
                "（按钮点击/成员事件不再只有裸 openid；普通消息原样）")
        return True
    except Exception as exc:
        if logger_ is not None:
            logger_.debug("[QQBOT-BRIDGE] Notice 名字补丁失败（忽略）: %s", exc)
        return False


def _split_media_and_rest(chain):
    """把消息链拆成 ``(媒体链, 其余链)``；**没有媒体元素就返回 None**。

    ★ 为什么要拆（2026-10-10 用户要求 + 官方限制）：
      官方 Node/Python SDK 原话「**仅 markdown 消息支持消息按钮**」。
      一条消息里既有图片/语音又有键盘时，两者抢同一个 `msg_type`：
      走富媒体（7）按钮不显示，走 markdown（2）媒体发不出去。
      ⇒ 自动拆成两条：① 媒体   ② 带按钮的 markdown（正文 + 键盘），
      由核心分别发送（每条的 `msg_id`/`msg_seq` 由核心统一递增，不会撞重复）。

    返回 ``None`` 表示"不用拆/拆不了"（调用方按原样发一条）。
    """
    try:
        from core.chat.message_elements import File as _File
        from core.chat.message_elements import Image as _Image
    except Exception:
        return None
    try:
        from core.chat.message_utils import MessageChain as _MC
    except Exception:
        try:
            from core.chat import MessageChain as _MC
        except Exception:
            return None
    try:
        items = list(chain)
    except Exception:
        return None
    media = [e for e in items if isinstance(e, (_File, _Image))]
    if not media:
        return None
    rest = [e for e in items if not isinstance(e, (_File, _Image))]
    try:
        return _MC(media), _MC(rest)
    except Exception:
        return None


class QQOfficialGroupBridge(BasePlugin):
    """把 QQ 官方机器人的群/单聊事件对齐成 KiraAI 标准语义。"""

    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)

        basic = cfg.get("section_basic", {}) or {}
        self.enabled = bool(basic.get("enabled", True))
        self.mention_mode = str(basic.get("mention_mode", "auto") or "auto").lower()
        try:
            self.dedup_ttl = max(10.0, float(basic.get("dedup_ttl", 180)))
        except (TypeError, ValueError):
            self.dedup_ttl = 180.0
        self.unify_at = bool(basic.get("unify_at_messages", True))
        self.unify_dm = bool(basic.get("unify_direct_messages", True))
        try:
            self.at_grace = max(0.0, float(basic.get("at_grace_seconds", 0)))
        except (TypeError, ValueError):
            self.at_grace = 0.0
        self.remember_nicknames = bool(basic.get("remember_nicknames", True))
        self.resolve_at = bool(basic.get("resolve_at_markup", True))
        self.learn_self_openid = bool(basic.get("learn_self_openid", True))
        self.reply_to_self_wakes = bool(basic.get("reply_to_self_wakes", True))
        self.quote_reply = bool(basic.get("quote_reply", True))
        self.send_at_mention = bool(basic.get("send_at_mention", True))
        self.enhance_rich = bool(basic.get("enhance_rich_content", True))
        self.at_markup_style = str(basic.get("at_markup_style", "legacy") or "legacy").lower()
        #: 发出的 @ 形态：native = 平台原生 @（可点击），text = 降级成 "@昵称" 纯文本。
        #: 默认 native（保持既有行为）；QQ 客户端在部分版本会把「markdown + 原生 @」的正文
        #: 重复渲染一遍，改成 text 即可规避（见 README v1.6.50）。
        _at_mode = str(basic.get("at_mode", "native") or "native").strip().lower()
        if _at_mode not in ("native", "text"):
            _at_mode = "native"
        if not self.send_at_mention:
            _at_mode = "text"          # 兼容旧配置：send_at_mention=关 等价于纯文本 @
        self.at_mode = _at_mode
        #: 引用回复（消息链里带 Reply）时的 @ 单独控制：
        #: inherit = 跟随 at_mode（默认）；native = 真 @；text = 降级纯文本。
        _reply_at_mode = str(basic.get("reply_at_mode", "inherit") or "inherit").strip().lower()
        if _reply_at_mode not in ("inherit", "native", "text"):
            _reply_at_mode = "inherit"
        self.reply_at_mode = _reply_at_mode
        self.at_markdown = bool(basic.get("at_markdown", True))
        self.pinned_self_openid = str(basic.get("self_openid", "") or "").strip()
        # ---- 新增：群名 / markdown / 键盘 / 互动 / 群管理工具（默认全开） ----
        self.group_name_enabled = bool(basic.get("group_name_enabled", True))
        try:
            self.group_name_ttl_minutes = float(basic.get("group_name_ttl_minutes", 1) or 0)
        except (TypeError, ValueError):
            self.group_name_ttl_minutes = 1.0
        if not (0.0 <= self.group_name_ttl_minutes <= 43200.0):
            self.group_name_ttl_minutes = 1.0
        #: 把**已存在**会话的名字也补成中文（只改名字仍是 openid 的）
        self.backfill_session_titles = bool(basic.get("backfill_session_titles", True))
        self.markdown_enabled = bool(basic.get("markdown_enabled", True))
        self.keyboard_enabled = bool(basic.get("keyboard_enabled", True))
        self.interaction_enabled = bool(basic.get("interaction_enabled", True))
        #: 私聊「输入中…」状态（官方能力，核心没有；见 _maybe_send_typing）
        self.typing_enabled = bool(basic.get("typing_enabled", True))
        #: ★ 每条入站消息最多为它花几帧「输入中」（默认 2）。
        #:   msg_type=6 与真实回复共用「同一 msg_id 最多 4 次被动回复」的额度，
        #:   默认 2 帧 + 1 条回复 = 3，留 1 个余量（长回复/多段回复要用）。
        #: ★ 2026-10-10（对齐 QQ增强 的 `typing_delay_seconds`）：消息刚到后**等几秒**
        #:   再显示「正在输入…」。用户原话："不能用户一发消息就输入中也很怪"，
        #:   默认 2 秒；填 0 = 立刻（旧行为）。模型真正开始跑时不再等，直接发。
        try:
            self.typing_delay_seconds = float(basic.get("typing_delay_seconds", 2.0) or 0.0)
        except Exception:
            self.typing_delay_seconds = 2.0
        if not (0.0 <= self.typing_delay_seconds <= 30.0):
            self.typing_delay_seconds = 2.0
        #: ★ 2026-10-10：防抖（同一会话两次「输入中」的最小间隔）。
        #:   原来写死 50 秒 —— 实测问题：机器人刚回过话，客户端的状态已被清掉，
        #:   而防抖还摁着 ⇒ 用户的新消息再也不显示。现在默认 3 秒、可调、0=关闭；
        #:   并且**机器人一发消息就把防抖清掉**（见 _send_message_inner）。
        try:
            self.typing_debounce_seconds = float(
                basic.get("typing_debounce_seconds", self._TYPING_DEBOUNCE) or 0.0)
        except Exception:
            self.typing_debounce_seconds = self._TYPING_DEBOUNCE
        if not (0.0 <= self.typing_debounce_seconds <= 120.0):
            self.typing_debounce_seconds = self._TYPING_DEBOUNCE
        #: ★ 主动回复（没有被动 msg_id，例如「一段时间没消息就主动找话」）时，
        #:   是否也发一帧「输入中」（不带 msg_id 的**主动状态帧**，占主动消息额度）。
        self.typing_allow_proactive = bool(basic.get("typing_allow_proactive", True))
        try:
            self.typing_max_frames = int(basic.get("typing_max_frames", 2) or 2)
        except Exception:
            self.typing_max_frames = 2
        if not (1 <= self.typing_max_frames <= 3):
            self.typing_max_frames = 2
        #: 私聊流式消息（官方 stream_messages；见 c2c_stream.py）
        self.c2c_stream_enabled = bool(basic.get("c2c_stream_enabled", True))
        #: 表情包标签关键词（逗号分隔；默认 sticker —— 它同时覆盖内置表情包插件
        #: 与第三方「增强表情包」sticker-plus，两家都是看这个词才注册标签）
        self.sticker_tags = _split_keywords(basic.get("sticker_tags", "sticker"))
        #: markdown 消息是否丢掉引用（message_reference）——官方 SDK 让两者互斥，默认开
        self.md_drop_reference = bool(basic.get("md_drop_reference", True))
        #: GIF/动图的发送方式：auto（默认：尽量内嵌显示，被平台拒就按文件发）/
        #: image（只按图片发）/ file（原样按文件发，保留动图）
        self.gif_sticker_mode = str(basic.get("gif_sticker_mode", "auto") or "auto").strip().lower()
        #: ★ 2026-10-10：指令按钮（type=2）默认补 `enter: true` ⇒ **点一下就自动发送**。
        #:   官方默认 false（点击只把 @bot data 插进输入框，用户容易以为坏了）。
        #:   仅单聊 + 手机QQ 8983+ 生效；群里/低版本点也只是插进输入框（不会更糟）。
        self.keyboard_auto_enter = bool(basic.get("keyboard_auto_enter", True))
        #: ★ 2026-10-10：回调按钮（type=1）是否**自动降级**成指令按钮（type=2 + enter）。
        #:   默认**关**；平台推不了互动事件时打开它，按钮立刻"点一下就发"。
        self.keyboard_callback_to_command = bool(
            basic.get("keyboard_callback_to_command", False))
        #: ★★★ 2026-10-10 新增：**语音条超长自动剪裁**（默认开）。
        #:   用户实测：QQ 官方 bot 语音条上限 **5 分钟（300 秒整）**——多 1 秒都失败、
        #:   退回文件卡片。开着它，插件在转语音条（silk）时按上限截断：
        #:   超长语音自动变成"5 分钟整"的语音条，不用再提醒模型注意长度。
        #:   只影响**语音条**路径（<file type="record">）；当普通文件发的音频不动。
        self.voice_auto_trim = bool(basic.get("voice_auto_trim", True))
        try:
            self.voice_max_seconds = float(basic.get("voice_max_seconds", 300) or 300)
        except Exception:
            self.voice_max_seconds = 300.0
        if not (1.0 <= self.voice_max_seconds <= 3600.0):
            self.voice_max_seconds = 300.0
        #: md 里的**动图**怎么发（2026-10-09 新增）：
        #:   auto（默认）= 先试"原始动图直传"（保动画优先）→ 被平台拒则 APNG → 静态 PNG；
        #:   url         = 远程动图**保留原公网地址**（平台自己下载转存，绕开上传接口的
        #:                 png/jpg 限制；本地动图仍走候选链）；
        #:   static      = 直接走转存+APNG/PNG（保险档：一定显示，但动图大概率变静图）。
        #: 背景：平台上传接口只收 png/jpg；APNG 在客户端是否动起来不可控，
        #: 而"原始 GIF"是唯一有机会真动的形态（官方文档把 gif 列进了图片支持格式）。
        self.md_gif_mode = str(basic.get("md_gif_mode", "auto") or "auto").strip().lower()
        if self.md_gif_mode not in ("auto", "url", "static"):
            self.md_gif_mode = "auto"
        #: 自定义 ffmpeg 路径（可选；留空=自动找：配置→环境变量→PATH→imageio 自带）。
        #: 2026-10-10 加：Windows 上 imageio 自带的 ffmpeg 会报
        #: `应用程序无法正常启动(0xC0000142)`（DLL 初始化失败）并弹窗卡住 ——
        #: 给用户一个"填了就优先用"的出口（系统 ffmpeg 更稳）。
        self.ffmpeg_path = str(basic.get("ffmpeg_path", "") or "").strip()
        # ---- v1.3.3：按"是否需要群管理权限"分成两组 ----
        # 原则（用户约定）：不需要权限的默认开；需要权限的默认关。
        # ⚠ 存量用户不受影响：核心只在「配置里没有这个键」时才填默认值
        #   （plugin_registry._ensure_plugin_config），已保存的值一律保留。
        member = cfg.get("section_member", {}) or {}
        admin = cfg.get("section_admin", {}) or {}
        self.group_info_enabled = bool(member.get("group_info_enabled", True))
        self.member_query_enabled = bool(member.get("member_query_enabled", True))
        self.member_notice_enabled = bool(member.get("member_notice_enabled", True))
        # ⚠ 加群申请事件**需要机器人是群管理员**（官方原文：
        #   "只有当机器人是群管理员时才可以收到此事件"）⇒ 归入管理组、默认关。
        self.join_request_notice_enabled = bool(
            admin.get("admin_join_request_notice", False))
        self.receive_files = bool(member.get("receive_files", True))
        #: 名字刷新最短间隔（秒）：按钮点击/成员事件等合成事件里，已知名字多久去官方
        #: 用户资料接口刷一次（0 = 每次都刷；名字永远以最新为准）。
        try:
            self.name_refresh_seconds = float(member.get("name_refresh_seconds", 60) or 0)
        except (TypeError, ValueError):
            self.name_refresh_seconds = 60.0
        if not (0.0 <= self.name_refresh_seconds <= 3600.0):
            self.name_refresh_seconds = 60.0
        # ---- v1.7.0：用户资料 / 群公告 / 头像识别（都无需权限，默认开）----
        self.user_info_enabled = bool(member.get("user_info_enabled", True))
        self.group_announce_enabled = bool(member.get("group_announce_enabled", True))
        self.user_info_lookup = bool(member.get("user_info_lookup", True))
        self.user_avatar_describe = bool(member.get("user_avatar_describe", True))
        try:
            self.avatar_desc_cache_seconds = max(0, int(member.get("avatar_desc_cache_seconds", 60) or 0))
        except (TypeError, ValueError):
            self.avatar_desc_cache_seconds = 60
        try:
            self.avatar_desc_timeout = max(5, min(int(member.get("avatar_desc_timeout", 20) or 20), 60))
        except (TypeError, ValueError):
            self.avatar_desc_timeout = 20
        self.avatar_desc_prompt = str(member.get("avatar_desc_prompt", "") or "").strip()

        # 群管理总闸（默认关）+ 各细项
        self.admin_tools_enabled = bool(admin.get("admin_tools_enabled", False))
        self.admin_mute = bool(admin.get("admin_mute", False))
        self.admin_mute_state = bool(admin.get("admin_mute_state", False))
        self.admin_join_approval = bool(admin.get("admin_join_approval", False))
        self.admin_recall_others = bool(admin.get("admin_recall_others", False))
        self.admin_member_roster = bool(admin.get("admin_member_roster", False))
        self.admin_kick = bool(admin.get("admin_kick", False))
        self.admin_blacklist = bool(admin.get("admin_blacklist", False))
        #: 多订阅两个 intent 位（成员事件 1<<24 / 互动回调 1<<26）。
        #: **默认关**：多订阅若被平台拒绝，botpy 会 _can_reconnect=False 反复失败，
        #: 那会连"能收消息"这个基本盘一起搞挂。单独开关 + 自愈还原。
        self.extra_intents = bool(basic.get("extra_intents", True))

        # ---- v1.7.0：戳一戳 / 生命周期事件 / 官方特有能力 / 禁言感知 ----
        self.nudge_enabled = bool(basic.get("nudge_enabled", True))
        #: 戳一戳触发的那一轮回复不挂被动 msg_id（走主动消息）⇒ QQ 不会自动 @ 戳你的人
        self.nudge_reply_without_anchor = bool(basic.get("nudge_reply_without_anchor", True))
        _nts = str(basic.get("nudge_text_style", "onebot") or "onebot").strip().lower()
        self.nudge_text_style = _nts if _nts in ("onebot", "platform") else "onebot"
        self.nudge_onebot_raw = bool(basic.get("nudge_onebot_raw", True))
        self.nudge_bot_sender_ignore = bool(basic.get("nudge_bot_sender_ignore", True))
        self.nudge_prefer_real_action = bool(basic.get("nudge_prefer_real_action", True))
        _nom = str(basic.get("nudge_others_mode", "env") or "env").strip().lower()
        self.nudge_others_mode = _nom if _nom in ("env", "context", "notice", "ignore") else "env"
        try:
            self.nudge_env_fresh_seconds = max(10.0, float(basic.get("nudge_env_fresh_seconds", 300) or 300))
        except (TypeError, ValueError):
            self.nudge_env_fresh_seconds = 300.0
        try:
            self.nudge_env_max_chars = max(80, int(basic.get("nudge_env_max_chars", 800) or 800))
        except (TypeError, ValueError):
            self.nudge_env_max_chars = 800
        try:
            self.nudge_env_max_events = max(1, int(basic.get("nudge_env_max_events", 20) or 20))
        except (TypeError, ValueError):
            self.nudge_env_max_events = 20
        self.lifecycle_notice_enabled = bool(basic.get("lifecycle_notice_enabled", True))
        _aam = str(basic.get("at_all_markup", "auto") or "auto").strip().lower()
        self.at_all_markup = _aam if _aam in ("auto", "off") else "auto"
        self.card_enabled = bool(basic.get("card_enabled", True))
        self.suggest_enabled = bool(basic.get("suggest_enabled", False))
        self.share_link_enabled = bool(basic.get("share_link_enabled", True))
        self.wakeup_enabled = bool(basic.get("wakeup_enabled", False))
        self.mute_aware_enabled = bool(basic.get("mute_aware_enabled", True))
        try:
            self.mute_unknown_ttl_seconds = max(5.0, min(
                float(basic.get("mute_unknown_ttl_seconds", 60) or 60), 300.0))
        except (TypeError, ValueError):
            self.mute_unknown_ttl_seconds = 60.0
        self.reply_window_align = bool(basic.get("reply_window_align", True))

        proactive = cfg.get("section_proactive", {}) or {}
        self.proactive_enabled = bool(proactive.get("proactive_enabled", True))
        try:
            self.proactive_min_interval = max(0.0, float(proactive.get("proactive_min_interval", 0)))
        except (TypeError, ValueError):
            self.proactive_min_interval = 0.0

        self.dedup = MessageDedup(ttl=self.dedup_ttl)
        self.identities = IdentityStore(path=_identity_path() if self.remember_nicknames else None)
        # 素材管理（qqbot-media，90 天复用）：缓存按内容 md5 落盘
        try:
            import md_media as _mdm

            _mdm.set_material_enabled(bool(self.markdown_enabled))
            _mp = _identity_path()
            if _mp:
                _mdm.set_material_cache_path(
                    _mp.replace("identities.json", "material_cache.json"))
        except Exception:
            pass
        # ★ 2026-10-13：清掉历史污染（例如 `system → 未知用户(system)`）——
        #   判据很保守：**名字等于我们自己的占位** 或 **uid 是哨兵** ⇒ 删；
        #   真人真名一律不动。
        self._purge_junk_identities()
        # ---- 按钮策略记录（v1.6.32）----
        #: 按钮策略段（schema 的 section_button）；旧配置没有该段时退回 basic
        button = cfg.get("section_button") or {}
        if not isinstance(button, dict) or not button:
            button = basic
        self.button_policy_enabled = bool(button.get("button_policy_enabled", True))
        self.button_deliver_default = str(button.get("button_deliver_default") or "all")
        self.button_hard_default = bool(button.get("button_hard_default", True))
        self.button_notify_default = bool(button.get("button_notify_default", False))
        self.button_notify_text = str(button.get("button_notify_text") or "")
        self.button_policy_token = bool(button.get("button_policy_token", False))
        self.button_policies = button_policy.ButtonPolicyStore(
            path=_identity_path().replace("identities.json", "button_policies.json")
            if (self.button_policy_enabled and _identity_path()) else None,
            max_entries=int(button.get("button_max_entries") or 500),
            defaults={
                "deliver": self.button_deliver_default,
                "hard": self.button_hard_default,
                "notify": self.button_notify_default,
                "notify_text": self.button_notify_text,
                "ttl": int(button.get("button_default_ttl") or 0),
                "once": bool(button.get("button_default_once", False)),
            },
        )
        #: 官方「获取群成员信息」接口不可用（11253/内邀）——只提示一次，之后不再重试
        self._member_api_denied = False
        self._member_api_logged = False
        self._user_api_denied = False
        self._stale_warned = False
        #: 学到的昵称只打前几条日志（避免刷屏）
        self._peer_learn_logged: set = set()
        #: 把通讯录挂到 ctx 上，供 L1 的「按名字找人」工具读取
        #   （工具是独立类，只拿得到 ctx；挂载失败不影响主流程）
        try:
            if self.ctx is not None:
                setattr(self.ctx, "_bridge_identities", self.identities)
                setattr(self.ctx, "_bridge_plugin", self)
                setattr(self.ctx, "_bridge_avatar_cfg", {
                    "enabled": bool(self.user_avatar_describe),
                    "ttl": int(self.avatar_desc_cache_seconds),
                    "timeout": int(self.avatar_desc_timeout),
                    "prompt": str(self.avatar_desc_prompt or ""),
                })
        except Exception:
            pass

        #: 能力对象缓存（见 _capability_of / _resolve_im_capability）
        self._capability_cache: dict = {}
        #: 装过媒体类型修正的宿主对象（还原时要用）
        self._media_types_holders: dict = {}
        #: 已提示过「媒体层没装上」的适配器（每台只提示一次，见 _warn_media_install_failed）
        self._media_fail_warned: set = set()
        #: 已挂过「媒体安全网」的 client（还原时要用；按 id 记）
        self._media_guards: dict = {}
        #: 声明过 sticker 支持的宿主对象（还原时要用）
        self._sticker_holders: dict = {}
        #: 群名补拉日志的节流时间（默认 1 分钟 TTL 后每分钟都会补拉，别刷屏）
        self._group_prefetch_log_at = 0.0
        #: ★ 本实例发起的「请重连」任务 —— terminate 时必须全部取消，
        #   否则每次重载都漏一个在跑（会让连接反复重连 ⇒ 消息重复）。
        self._reconnect_tasks: list = []
        #: 私聊「输入中」状态：target -> 上次发送时间（防抖，见 _maybe_send_typing）
        self._typing_sent_at: dict = {}
        #: ★ 配额度保护：(target, 入站 msg_id) -> 已用帧数。
        #:   msg_type=6 走的是**发消息接口**，与真实回复共用
        #:   「同一个入站消息最多 4 次被动回复」的额度（官方文档），
        #:   所以每条消息最多花 typing_max_frames 帧，保证回复永远有额度。
        self._typing_frames: dict = {}
        #: 「为什么没发」的诊断只打一次（每种原因一条）
        self._typing_skip_done: set = set()
        #: ★ 待发中的「输入中」（target -> asyncio.Task）：消息刚到时先等 `typing_delay_seconds`
        self._typing_pending: dict = {}
        self._typing_tasks: list = []
        self._typing_logged = False
        self._typing_seq = 1000
        #: 会话名回填：已处理过的适配器（只做一次）
        self._backfilled: set = set()
        self._backfill_tasks: list = []
        self._task = None
        self._stop = asyncio.Event()
        self._patch_state = {}
        self._sample_logged = False
        self._patched = set()
        self._broken_adapters = set()
        self._patched_sends = {}
        self._restore_reported = False
        self._handled = 0
        #: 观测计数：同一条消息同时以「全量+@」两种事件到达的次数（正常恒为 0）
        self._cross_pairs = 0
        #: (sid, 展示态 message_id) -> REFIDX，用于「引用回复」
        self._api_patched: dict = {}
        self._text_originals: dict = {}
        #: 每个适配器实例 → 机器人自己的身份（OpenID / 昵称）
        self._self_ident = {}
        #: 机器人自己的昵称（adapter → 最新昵称；用于区分同群的其他官方 bot）
        self._robot_names: dict = {}
        self._self_logged = set()
        self._at_sample_logged = False
        self._rich_logged = set()
        self._ref_diag_done = False
        self._ref_miss = 0
        self._quote_miss_logged = False
        self._llm_markup_logged = False
        self._at_md_logged = False
        self._at_md_fallback_logged = False
        self._ref_logged = 0
        self._last_proactive = {}
        #: 仅用于日志观测（今日主动消息条数），不做任何限制——配额由官方判
        self._proactive_day = ""
        self._proactive_count = 0
        self._last_report = ""

        # ---- 新增子系统 ----
        #: 世代档案：适配器名 -> CoreProfile
        self.profiles: dict = {}
        #: 群名缓存（白名单接口，失败自动降级）
        _gn_ttl = max(0.0, self.group_name_ttl_minutes * 60.0)      # 默认 1 分钟
        self.group_names = GroupInfoCache(
            path=_group_names_path() if self.group_name_enabled else None,
            ttl=_gn_ttl,
            # 失败重试与 TTL 解耦：最短 6 小时（避免 11253 时每分钟撞一次接口）
            fail_retry=max(_gn_ttl, 6 * 3600.0),
        )
        #: 私聊流式消息管理器（官方能力；关掉后行为与从前完全一致）
        self.c2c_stream = C2CStreamManager(
            self, logger, enabled=self.c2c_stream_enabled)
        #: 旁听提速器的 chat_stream，把 token 实时投到流式消息上（只观察、不改行为）
        self.llm_stream = LLMStreamBridge(
            self, logger, enabled=self.c2c_stream_enabled)
        #: api 层发送补丁（markdown / keyboard / 引用）
        self.api_send = ApiSendPatcher(self, logger)
        #: 3.0 增量增强（群名 + 引用唤醒补丁）
        self.v3 = V3Enhancer(self, logger)
        #: 群友互戳「群动态」收集器（不唤醒、非持久注入）
        self.nudge_env = NudgeEnvStore(
            fresh_seconds=self.nudge_env_fresh_seconds,
            max_events=self.nudge_env_max_events,
            max_chars=self.nudge_env_max_chars,
        )
        #: 禁言状态（发送失败驱动 + 短 TTL，绝不陈旧）
        self.mute = MuteStateStore(unknown_ttl=self.mute_unknown_ttl_seconds)
        #: (adapter_name, group_id) -> (role, ts)（reply 窗口 50 次判定用）
        self._group_roles: dict = {}
        #: 私聊最近一次入站时间（互动召回窗口判定用）
        self._dm_last_in: dict = {}
        #: 名字刷新时间戳：(adapter, uid) -> monotonic（防按钮连点刷接口）
        self._name_refresh_at: dict = {}
        #: 戳一戳触发的会话（用于"该轮回复不挂引用锚点"）：(adapter, gid) -> 到期 monotonic
        self._poke_turns: dict = {}
        #: 最近一次成员详情接口返回的角色（group_id, member_id, role）
        self._last_member_role = None
        #: 互动召回已用周期：(target, bucket) -> ts
        self._wakeup_used: dict = {}
        #: 用户主动消息开关缓存：openid -> bool（C2C_MSG_RECEIVE/REJECT 事件）
        self._user_proactive: dict = {}
        #: 生命周期事件解析器已装标记（class 级只装一次）
        self._lifecycle_parsers_installed: set = set()
        try:
            if self.ctx is not None:
                setattr(self.ctx, "_bridge_remember_role", self.remember_group_role)
        except Exception:
            pass
        #: 互动回调
        self.interactions = InteractionBridge(self, logger)
        #: 已安装 api 补丁的适配器名
        self._api_send_installed: set = set()
        #: 机器人身份（按群隔离，供 3.0 引用判据用）：target -> {"openid":…, "name":…}
        self._self_ident_by_target: dict = {}
        #: 互动事件计数（仅观测）
        self._interactions_seen = 0
        #: 成员/加群申请事件计数
        self._member_events = 0
        #: intent 自愈：记录最近一次注入时间，用于失败回退
        self._intents_patched_at = 0.0
        self._intents_reverted = False

        # ★ 立刻装 `botpy.Client.start` 补丁（**早于任何 await**）。
        #   核心的启动顺序是「适配器先连、插件后加载」（lifecycle.py:153-233），
        #   等到 initialize() 里的巡检才装就已经晚了 —— 首连拿不到额外订阅位。
        #   这里在构造函数里装，覆盖"插件加载之后才连接"的全部场景。
        if self.extra_intents:
            try:
                self._install_intent_patches()
            except Exception as exc:  # pragma: no cover
                logger.debug("[QQBOT-BRIDGE] 预装 intent 补丁失败（忽略）: %s", exc)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def initialize(self):
        # 无论启用与否都跑巡检：禁用时负责把补丁**还原**干净（可逆，不需要重启）。
        self._task = asyncio.create_task(self._watch_loop(), name="qqbot-fullmsg-bridge")
        await self._tick(report=True)
        if self.enabled:
            logger.info(
                "[QQBOT-BRIDGE] v%s 已启动：全量群消息=开；统一@消息=%s；统一单聊=%s；"
                "@事件等待窗口=%.1fs（0=默认不等待）；引用回复=%s；@标记形态=%s；主动消息通道=%s",
                _plugin_version(),
                "开" if self.unify_at else "关",
                "开" if self.unify_dm else "关",
                self.at_grace,
                "开" if self.quote_reply else "关",
                self.at_markup_style,
                "开" if self.proactive_enabled else "关",
            )
            logger.info(
                "[QQBOT-BRIDGE] 无需权限的能力：群信息=%s；按名字找人=%s；读文件=%s；"
                "成员进出通知=%s（成员进出事件不需要管理员）；额外订阅位=%s",
                "开" if self.group_info_enabled else "关",
                "开" if self.member_query_enabled else "关",
                "开" if self.receive_files else "关",
                "开" if self.member_notice_enabled else "关",
                "开" if self.extra_intents else "关",
            )
            logger.info(
                "[QQBOT-BRIDGE] 需管理员的能力（总闸=%s）：禁言=%s；禁言查询=%s；"
                "加群申请提醒=%s；加群审批=%s；成员名册=%s；踢人=%s；黑名单=%s",
                "开" if self.admin_tools_enabled else "关",
                "开" if self.admin_mute else "关",
                "开" if self.admin_mute_state else "关",
                "开" if self.join_request_notice_enabled else "关",
                "开" if self.admin_join_approval else "关",
                "开" if self.admin_member_roster else "关",
                "开" if self.admin_kick else "关",
                "开" if self.admin_blacklist else "关",
            )
            logger.info(
                "[QQBOT-BRIDGE] 增强能力：群名=%s；markdown=%s；键盘=%s；互动回调=%s；"
                "群管理总闸=%s；成员事件=%s；额外订阅位(需重启+可能被平台拒)=%s",
                "开" if self.group_name_enabled else "关",
                "开" if self.markdown_enabled else "关",
                "开" if self.keyboard_enabled else "关",
                "开" if self.interaction_enabled else "关",
                "开" if self.admin_tools_enabled else "关",
                "开" if self.member_notice_enabled else "关",
                "开" if self.extra_intents else "关",
            )
            if not self.extra_intents or not self._wanted_extra_bits():
                logger.info(
                    "[QQBOT-BRIDGE] 提示：成员进出 / 加群申请 事件需要打开配置项 "
                    "extra_intents（默认关，为避免个别环境下多订阅被平台拒导致连接反复失败）"
                )
        else:
            logger.info("[QQBOT-BRIDGE] 桥接已禁用（section_basic.enabled=false），已还原既有补丁")

    async def terminate(self):
        self._stop.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        # ★★★ 把「请重连」的后台任务也**全部取消**。
        #   不取消的话：每次「卸载 / 重载插件」都漏一个在跑（实测三轮累积 3 个），
        #   它们会反复去 close 网关 socket ⇒ 连接反复重连、
        #   可能多条网关连接并存 ⇒ **同一条消息被重复处理多次**。
        for t in self._reconnect_tasks:
            if not t.done():
                t.cancel()
        for t in self._reconnect_tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._reconnect_tasks = []
        for t in getattr(self, "_backfill_tasks", []):
            if not t.done():
                t.cancel()
        # 「输入中」状态是 fire-and-forget 的小任务，顺手收干净（不留 pending）
        for t in getattr(self, "_typing_tasks", []):
            if not t.done():
                t.cancel()
        # 流式消息：给还没收尾的补一个结束帧（best-effort，绝不抛）
        try:
            await self.c2c_stream.close_all()
        except Exception:
            pass
        # 撤掉 LLM 流式通道的旁听包装（还原成原方法）
        try:
            self.llm_stream.restore()
        except Exception:
            pass
        await self._flush_identities(force=True)
        await self._flush_group_names(force=True)
        await self._flush_button_policies(force=True)
        # ★★★ 2026-10-10 用户实测（"更新后要开关适配器/重载插件才生效"）根因：
        #   核心的加载流程是 `terminate()` → 重新 `initialize()`（manager.py:748）。
        #   旧实现**故意保留补丁**想省事，但补丁闭包里抓的是**旧模块的函数对象** ——
        #   新实例 `_attach()` 一看标记"已装"就跳过 ⇒ **旧代码继续跑**，
        #   只能靠重建适配器（客户端对象被换掉、旧 handler 自然消失）才能刷新。
        #   ⇒ 正确做法：terminate 时**彻底还原**，让新实例用自己的新代码重新挂。
        try:
            self._restore_all()
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] terminate 还原补丁异常（忽略）: %s", exc)
        logger.info(
            "[QQBOT-BRIDGE] 已停止（本次已处理 %d 条消息，其中 %d 条出现「全量+@」双副本，通常为 0；"
            "补丁已**彻底还原**，热重载/重新启用会由新代码重新挂载）",
            self._handled, self._cross_pairs,
        )

    async def _watch_loop(self):
        while not self._stop.is_set():
            try:
                await asyncio.sleep(_WATCH_INTERVAL)
            except asyncio.CancelledError:
                raise
            try:
                await self._tick()
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 巡检异常（忽略）: %s", exc)
            try:
                self._health_check_intents()
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] intent 健康检查异常（忽略）: %s", exc)
            try:
                self._warn_if_stale_module()
            except Exception:
                pass
            try:
                await self._flush_button_policies()
                await self._notify_policy_closes()
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 按钮策略巡检异常（忽略）: %s", exc)
            await self._flush_identities()
            await self._flush_group_names()

    # ------------------------------------------------------------------ #
    # 按钮点击者真名：官方成员详情接口（白名单）
    # ------------------------------------------------------------------ #
    async def _fetch_user_name(self, client, openid: str, timeout: float = 1.5):
        """用官方「获取用户基本信息」接口查昵称（10 QPS；不需要群、不需要内邀）。"""
        if not openid or client is None:
            return None
        if not self.user_info_lookup or getattr(self, "_user_api_denied", False):
            return None
        try:
            api = getattr(client, "api", None)
            http = getattr(api, "_http", None)
            if http is None:
                return None
            from botpy.http import Route
            route = Route("GET", "/v2/users/{user_openid}/info",
                          user_openid=str(openid))
            data = await asyncio.wait_for(http.request(route), timeout=timeout)
        except Exception as exc:
            _detail = str(exc)[:200]
            if "11253" in _detail or "无接口访问权限" in _detail:
                self._user_api_denied = True
                if not getattr(self, "_user_api_denied_logged", False):
                    self._user_api_denied_logged = True
                    logger.info("[QQBOT-BRIDGE] 用户资料接口对当前机器人不可用（11253）"
                                "—— 已停止自动补名查询，回退通讯录")
            else:
                logger.debug("[QQBOT-BRIDGE] 用户资料查询失败（忽略）: %s", _detail)
            return None
        if not isinstance(data, dict):
            return None
        name = data.get("username")
        if isinstance(name, str) and name.strip():
            return name.strip()
        return None

    async def _fetch_member_name(self, client, group_id: str, member_id: str,
                                 timeout: float = 0.8):
        """查一位群成员的真名。成功返回昵称，失败/无权限返回 None。

        ★ 官方原文（/v2/groups/{group_openid}/members/{member_openid}）：
          响应体含 `username`（用户昵称）、`member_role`（member/owner/admin）；
          但页面同时标注"该能力正在内邀接入中"，错误码 **11253 = 仅白名单机器人可用**。
        ⇒ 我们对"没权限"只提示一次，之后不再打扰；有权限的机器人自动受益。
        """
        if getattr(self, "_member_api_denied", False):
            return None
        if client is None or not group_id or not member_id:
            return None
        try:
            api = getattr(client, "api", None)
            http = getattr(api, "_http", None)
            if http is None:
                return None
            from botpy.http import Route          # 延迟导入：没 botpy 也能加载

            route = Route(
                "GET", "/v2/groups/{group_openid}/members/{member_openid}",
                group_openid=str(group_id), member_openid=str(member_id),
            )
            data = await asyncio.wait_for(http.request(route), timeout=timeout)
        except Exception as exc:                  # noqa: BLE001
            detail = str(exc)[:200]
            if "11253" in detail or "无接口访问权限" in detail:
                self._member_api_denied = True
                if not getattr(self, "_member_api_logged", False):
                    self._member_api_logged = True
                    logger.info(
                        "[QQBOT-BRIDGE] 官方「获取群成员信息」接口对当前机器人不可用"
                        "（错误码 11253：**仅白名单/内邀机器人**可用）⇒ 没见过的人只能显示"
                        "「未知用户(<openid>)」；等 TA 在群里说句话，名字会自动补上。"
                        "（若想让机器人拿到真名，可联系平台运营申请该接口白名单）")
            else:
                logger.debug("[QQBOT-BRIDGE] 成员真名查询失败（忽略）: %s", detail)
            return None
        if not isinstance(data, dict):
            return None
        name = data.get("username") or data.get("nickname")
        role = data.get("member_role")
        if role and str(role) in ("owner", "admin", "member"):
            self._last_member_role = (str(group_id), str(member_id), str(role))
        return str(name).strip() if isinstance(name, str) and name.strip() else None

    async def learn_peer_names(self, client, *, is_group: bool, target_id: str,
                               sender_id: str, timeout: float = 0.8) -> None:
        """按钮点击等**合成事件**之前：尽力把"这人是谁、这是哪个群"补全。

        * 群名：交给既有的 `group_names.schedule_fetch`（官方 30 QPS，已做限速）；
        * 人名：通讯录里没有才去查官方成员详情接口（内邀能力，失败即降级）。

        全程 best-effort：任何异常都不影响事件发布（占位兜底）。
        """
        if client is None:
            return
        try:
            adapter = None
            adapter_name = ""
            for name, a in self._find_adapters():
                try:
                    if a.get_client() is client:
                        adapter, adapter_name = a, str(name)
                        break
                except Exception:
                    continue
            if adapter is None:
                for name, a in self._find_adapters():
                    adapter, adapter_name = a, str(name)
                    break
            if adapter is None:
                return
            _kname = str(getattr(getattr(adapter, "info", None), "name", "") or adapter_name)
            if is_group and target_id:
                _gid = str(target_id)
                if (not self.group_names.lookup(adapter_name, _gid)
                        or self.group_names.is_stale(adapter_name, _gid)):
                    self.group_names.schedule_fetch(adapter, adapter_name, _gid,
                                                    client, logger)
            if not sender_id or self._is_non_user_uid(sender_id):
                return
            uid = str(sender_id)
            scope = "gm" if is_group else "dm"
            existing = self.identities.remember(_kname, scope, uid, None)
            # ★ 已知名字也要"保鲜"：按 name_refresh_seconds 节流，去官方用户资料接口
            #   刷一次（每次点击/成员事件都刷最新昵称；0 = 每次都刷）。
            now = time.monotonic()
            key = (_kname, uid)
            last = float(self._name_refresh_at.get(key, 0.0) or 0.0)
            throttle = float(getattr(self, "name_refresh_seconds", 60.0) or 0.0)
            if existing and throttle > 0 and (now - last) < throttle:
                return
            try:
                self._name_refresh_at[key] = now
                while len(self._name_refresh_at) > 2048:
                    self._name_refresh_at.pop(next(iter(self._name_refresh_at)))
            except Exception:
                pass
            # ① 官方「获取用户基本信息」接口（10 QPS，不需要群/内邀；始终是最新昵称）
            name = await self._fetch_user_name(client, uid, timeout=timeout)
            src = "用户资料接口"
            if not name and not existing and is_group:
                # ② 内邀的群成员详情接口（有权限才通）
                self._last_member_role = None
                name = await self._fetch_member_name(client, str(target_id), uid,
                                                     timeout=timeout)
                src = "成员详情接口"
                try:
                    if self._last_member_role:
                        _g, _m, _role = self._last_member_role
                        if _m == uid:
                            self.identities.remember_role(
                                _kname, uid, _role, str(target_id))
                except Exception:
                    pass
            if name:
                self.identities.remember(_kname, scope, uid, name)
                if name != existing:
                    # 日志卫生：改名/更新总记；首次查到的新人最多记 5 条（群成员批量进群不刷屏）
                    _log_it = existing is not None
                    if not _log_it and uid not in self._peer_learn_logged \
                            and len(self._peer_learn_logged) < 5:
                        self._peer_learn_logged.add(uid)
                        _log_it = True
                    if _log_it:
                        logger.info("[QQBOT-BRIDGE] 真名已查到/更新：%s（%s）", name, src)
                    else:
                        logger.debug("[QQBOT-BRIDGE] 真名已查到：%s（%s）", name, src)
        except Exception as exc:              # noqa: BLE001
            logger.debug("[QQBOT-BRIDGE] learn_peer_names 异常（忽略）: %s", exc)

    # ------------------------------------------------------------------ #
    # 按钮策略（v1.6.32）：登记 / 匹配 / 判定 / 截止通知
    # ------------------------------------------------------------------ #
    @staticmethod
    def _policy_sid(target_id: str) -> str:
        """策略记录按**原始会话 id**（群/用户 openid）索引 —— 发送端与点击端一致。"""
        return str(target_id or "")

    def register_button_policy(self, target_id: str, spec: dict, payload: dict,
                               *, is_group: bool = True, adapter: str = ""):
        """发送前登记策略；返回策略 key（没声明则 None）。零 I/O。"""
        if not self.button_policy_enabled or not spec:
            return None
        try:
            btn_ids = list(spec.get("button_ids") or [])
            if not btn_ids:
                btn_ids = [str(b.get("id") or "")
                           for r in ((payload or {}).get("content") or {}).get("rows") or []
                           for b in (r.get("buttons") or []) if isinstance(r, dict)]
            # ★ 会话标签（查看时用来**区分**是哪个群/哪次私聊）
            _sess_label = ""
            try:
                if is_group:
                    _sess_label = (self.group_names.lookup(str(adapter or ""), str(target_id))
                                   or "").strip()
                else:
                    _sess_label = "私聊"
            except Exception:
                _sess_label = ""
            # ★ 拿不到真名就**留空**（渲染时退回完整 openid）——
            #   以前填"被截断的 id"，查看头部就变成 `[D593FBB0F182… · D593FBB0…]` 重复又混淆。
            #   群名是**读时解析**的：事后拿到群名，查看会立刻显示（可回填）。
            pol = self.button_policies.register(
                self._policy_sid(target_id), spec,
                button_ids=[b for b in btn_ids if b],
                token=self.button_policy_token,
                is_group=bool(is_group), adapter=str(adapter or ""),
                session_label=_sess_label,
            )
            if pol is None:
                return None
            if self.button_policy_token and pol.get("token"):
                n = button_policy.embed_token(payload, {b: pol["token"] for b in (pol.get("button_ids") or [])})
                if not n:
                    pol.pop("token", None)
                    self.button_policies._by_token.pop(str(pol.get("token") or ""), None)
            _bits = []
            if pol.get("max"):
                _bits.append(f"共{pol['max']}次")
            if pol.get("per"):
                _bits.append(f"每人{pol['per']}次")
            if pol.get("once"):
                _bits.append("每人1次")
            if pol.get("until"):
                _bits.append("截止" + time.strftime("%m-%d %H:%M", time.localtime(pol["until"])))
            logger.info(
                "[QQBOT-BRIDGE] 按钮策略已登记（%s）：%s｜模式=%s%s%s",
                pol["key"], "、".join(_bits) or "未设限",
                self.button_policies._effective_deliver(pol),
                "｜硬拦截" if pol.get("hard") else "｜软判定",
                "｜截止时告知用户" if pol.get("notify") else "",
            )
            return pol["key"]
        except Exception as exc:                     # noqa: BLE001
            logger.debug("[QQBOT-BRIDGE] 登记按钮策略失败（忽略）: %s", exc)
            return None

    def bind_button_policy(self, key, message_id) -> None:
        if key and message_id:
            try:
                self.button_policies.bind_message(str(key), str(message_id))
            except Exception:
                pass

    def evaluate_button_click(self, *, message_id: str = "", target_id: str = "",
                              button_id: str = "", data: str = "",
                              uid: str = "") -> dict:
        """判定一次点击。返回 ``{"policy":…, "verdict":…, "data":原文, "deliver":bool}``。

        **绝不抛异常、绝不阻塞**（全内存 O(1)）。
        """
        out = {"policy": None, "verdict": None, "data": button_policy.strip_token(data),
               "deliver": True, "note": ""}
        if not self.button_policy_enabled:
            return out
        try:
            pol, clean = self.button_policies.resolve(
                message_id=str(message_id or ""), sid=self._policy_sid(target_id),
                button_id=str(button_id or ""), data=str(data or ""))
            out["data"] = clean
            if pol is None:
                return out
            verdict = self.button_policies.decide(pol, uid, button_id=str(button_id or ""))
            out["policy"], out["verdict"] = pol, verdict
            _names: dict = {}
            try:
                for _u in (verdict.get("names_needed") or []):
                    _names[_u] = self.identities.lookup_any(str(_u)) or ""
                if not _names:
                    _names = {str(uid): self.identities.lookup_any(str(uid)) or ""}
            except Exception:
                _names = {}
            out["note"] = button_policy.render_note(pol, verdict, names=_names)
            mode = self.button_policies._effective_deliver(pol)
            hard = bool(pol.get("hard"))
            accepted = bool(verdict.get("accepted"))
            # ★★ 审计修正（真 bug）：**软模式**（hard=False）下，被拒绝的点击
            #   （超额/过期/重复/连点）原本也被 `accepted` 判成"不转" ⇒ 软判定形同虚设。
            #   正确语义：
            #     * off            ⇒ 都不转；
            #     * last           ⇒ 转"截止那一次"；软模式下被拒的也转（让模型自己接话）；
            #     * all（默认）    ⇒ 硬模式：转"被接受的"；软模式：**全转**（带判定注记）。
            if mode == "off":
                out["deliver"] = False
            elif mode == "last":
                out["deliver"] = bool(verdict.get("closing")) or (not hard and not accepted)
            else:
                out["deliver"] = True if not hard else accepted
            if verdict.get("accepted") and not out["deliver"] and mode == "last":
                logger.debug("[QQBOT-BRIDGE] 按钮 %s 第 %s 次点击按「静默」策略未打扰模型",
                             button_id or "-", verdict.get("total"))
            # 落盘交给 15s 巡检（消息路径零 I/O）；这里只保证 dirty 已置
            return out
        except Exception as exc:                     # noqa: BLE001
            logger.debug("[QQBOT-BRIDGE] 按钮判定异常（按未设策略处理）: %s", exc)
            return out

    def policy_close_notices(self) -> list:
        """巡检：把"到点截止"的策略整理成给模型的一条通知（没人点过的静默）。

        ★ 通知必须回到**这条按钮所在的那个会话**（群/单聊）与**适配器**，
          不能张冠李戴（审计修正：原来固定 is_group=True、且用第一个适配器）。
        """
        if not self.button_policy_enabled:
            return []
        out = []
        try:
            for pol in self.button_policies.due_for_close():
                names = []
                for uid, _rec in (pol.get("users") or {}).items():
                    try:
                        names.append(self.identities.lookup_any(str(uid)) or f"未知用户({uid})")
                    except Exception:
                        names.append(f"未知用户({uid})")
                label = pol.get("label") or "按钮"
                txt = (f"[按钮截止] 「{label}」已到截止时间：共 {int(pol.get('total') or 0)} 次点击"
                       f"、{len(pol.get('users') or {})} 人参与"
                       + ("（" + "、".join(names[:8]) + ("…" if len(names) > 8 else "") + "）"
                          if names else ""))
                out.append({"sid": pol.get("sid"), "text": txt, "policy": pol,
                            "is_group": bool(pol.get("is_group", True)),
                            "adapter": str(pol.get("adapter") or "")})
        except Exception as exc:                     # noqa: BLE001
            logger.debug("[QQBOT-BRIDGE] 截止通知整理失败（忽略）: %s", exc)
        return out

    # ------------------------------------------------------------------ #
    # 昵称学习（★ 2026-10-11 修：3.0 上原来**没人喂通讯录**）
    #
    # 背景：2.x 走"接管消息事件"那条路，学习器在里面；3.0 核心已自带全量群消息与真昵称，
    #       桥接不再接管 ⇒ **学习器没被调用** ⇒ 通讯录一直是空的 ⇒
    #       按钮点击/查看只能显示「未知用户(<openid>)」（用户线上实测到）。
    # 做法：在我们**本来就有的** `on_llm_request(event, …)` 里学 —— 这条钩子每次请求都会跑，
    #       `event.message.sender` 上有核心已经解析好的 user_id 与 nickname（与普通聊天同源）。
    #       另外顺手学 At 元素里的 pid→name（消息里 @ 到的人也能提前记住）。
    # ------------------------------------------------------------------ #
    def _learn_peer_from_event(self, event) -> None:
        if not self.remember_nicknames:
            return
        try:
            msg = getattr(event, "message", None)
            sender = getattr(msg, "sender", None)
            uid = str(getattr(sender, "user_id", "") or "")
            name = str(getattr(sender, "nickname", "") or "")
            # ★ 2026-10-13 线上日志：**我们自己的"截止通知"**（sender_id="system"）也被学了名，
            #   通讯录里多出 `system → 未知用户(system)` 这种垃圾 ⇒ 跳过非用户来源：
            #     * 哨兵 uid（system/unknown/空）；
            #     * 我们自己造的合成消息（message_id == SYNTHETIC_MESSAGE_ID）。
            if self._is_non_user_uid(uid) or \
                    str(getattr(msg, "message_id", "") or "") == self.SYNTHETIC_MESSAGE_ID:
                return
            adapter_name = str(getattr(getattr(event, "adapter", None), "name", "") or "")
            session = getattr(event, "session", None)
            scope = "gm" if str(getattr(session, "session_type", "")) == "gm" else "dm"
            learned = []
            if uid and name and name != uid and not self._is_self_uid(uid):
                # ★ 稳态早退：通讯录里已经是这个名字 ⇒ 不写、不 dirty、不打日志
                #   （这条钩子**每条 IM 消息**都会跑，必须极廉价）
                _known = self.identities.remember(adapter_name, scope, uid, None)
                if _known != name:
                    if self.identities.remember(adapter_name, scope, uid, name):
                        learned.append((uid, name))
            # 消息里 @ 到的人：pid → name（核心给的显示名）
            for ele in (getattr(msg, "chain", None) or []):
                pid = str(getattr(ele, "pid", "") or getattr(ele, "user_id", "") or "")
                # 核心 At 元素的昵称字段是 nickname（旧代码只读 name ⇒ 永远学不到）
                nm = str(getattr(ele, "nickname", "") or getattr(ele, "name", "") or "")
                if pid and nm and not self._is_self_uid(pid):
                    self.identities.remember(adapter_name, "gm", pid, nm)
            # ★ 每个 uid 只打一次（原来"前 5 个之前每条消息都打"⇒ 刷屏 + ~100µs I/O）
            if learned and learned[0][0] not in self._peer_learn_logged \
                    and len(self._peer_learn_logged) < 5:
                self._peer_learn_logged.add(learned[0][0])
                logger.info("[QQBOT-BRIDGE] 已从消息里学到昵称：%s（uid %s…）——"
                            "按钮点击/查看从此能显示真名", learned[0][1], learned[0][0][:12])
        except Exception as exc:                      # noqa: BLE001
            logger.debug("[QQBOT-BRIDGE] 学昵称失败（忽略）: %s", exc)

    #: 非用户来源的哨兵 uid（我们自己的系统通知、占位等）
    _NON_USER_UIDS = ("", "system", "unknown", "none", "null", "0")

    def _is_non_user_uid(self, uid: str) -> bool:
        """是不是"不是人"的来源（系统通知/占位）——这类不该进通讯录、也不该带身份后缀。"""
        u = str(uid or "").strip().lower()
        return (not u) or u in self._NON_USER_UIDS or u.startswith("system")

    def _purge_junk_identities(self) -> None:
        """删掉通讯录里的**历史垃圾**（占位名 / 哨兵 uid）。保守：真人真名不动。"""
        try:
            store = getattr(self.identities, "_store", None)
            if not isinstance(store, dict):
                return
            junk = []
            for k, v in list(store.items()):
                name = str((v or [""])[0] or "")
                uid = str(k).split("|")[-1]
                if name.startswith("未知用户(") or self._is_non_user_uid(uid):
                    junk.append(k)
            for k in junk:
                store.pop(k, None)
            if junk:
                try:
                    self.identities._dirty = True
                except Exception:
                    pass
                logger.info("[QQBOT-BRIDGE] 通讯录清理：删除 %d 条历史脏数据（占位名/系统来源）",
                            len(junk))
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 通讯录清理异常（忽略）: %s", exc)

    def _is_self_uid(self, uid: str) -> bool:
        """是不是机器人自己的 openid（自己的名字没必要学进通讯录）。"""
        key = str(uid or "")
        if not key:
            return False
        try:
            for ident in (getattr(self, "_self_ident", None) or {}).values():
                if str(getattr(ident, "openid", "") or "") == key:
                    return True
        except Exception:
            pass
        try:
            for item in (getattr(self, "_self_ident_by_target", None) or {}).values():
                if str((item or {}).get("openid") or "") == key:
                    return True
        except Exception:
            pass
        #: 适配器名**不写死**（守卫测试盯着这件事）：用探测到的 profile 名 + 空串兜底
        _keys = [""] + [str(k) for k in (getattr(self, "profiles", {}) or {})]
        for adapter_key in _keys:
            try:
                if self.identities.is_self(adapter_key, key):
                    return True
            except Exception:
                continue
        return False

    def _warn_if_stale_module(self) -> None:
        """磁盘上的 main.py 变了、而内存里还是旧代码 ⇒ **明确告诉用户该做什么**。

        为什么要它：线上反复出现"我更新了，行为却没变"（合并 PR ≠ 装文件 ≠ 生效）。
        判定：import 时记下 md5，之后每轮巡检与磁盘比对。
        """
        if getattr(self, "_stale_warned", False):
            return
        now_fp = _module_fingerprint()
        if not now_fp or not _IMPORT_FINGERPRINT or now_fp == _IMPORT_FINGERPRINT:
            return
        self._stale_warned = True
        logger.warning(
            "[QQBOT-BRIDGE] ⚠ 检测到**磁盘上的 main.py 已更新**（md5 %s → %s），"
            "但当前进程里跑的还是**旧代码** ⇒ 你看到的行为不会变。"
            "请「禁用再启用本插件」或重启 KiraAI（本版起：禁用/重载会自动还原旧补丁，"
            "新代码接管后即刻生效，不必再开关适配器）",
            _IMPORT_FINGERPRINT[:8], now_fp[:8],
        )

    async def send_passive_notice(self, client, *, is_group: bool, target_id: str,
                                 text: str, msg_id: str = "") -> bool:
        """用**点击事件 id** 发一条被动消息（官方：事件 id 可用于被动消息发送）。

        只用于"截止提示"这类机械文案，**默认关闭**（机械文案一向不推荐）。
        绝不抛异常、绝不阻塞（3s 超时；失败只记 debug）。
        """
        if not text:
            return False
        try:
            api = getattr(client, "api", None)
            http = getattr(api, "_http", None)
            if http is None:
                return False
            from botpy.http import Route          # 延迟导入

            if is_group:
                route = Route("POST", "/v2/groups/{group_openid}/messages",
                              group_openid=str(target_id))
            else:
                route = Route("POST", "/v2/users/{user_openid}/messages",
                              user_openid=str(target_id))
            body = {"content": str(text)[:200], "msg_type": 0, "msg_seq": 1}
            if msg_id:
                body["msg_id"] = str(msg_id)
            await asyncio.wait_for(http.request(route, json=body), timeout=3.0)
            logger.info("[QQBOT-BRIDGE] 已按策略给用户发截止提示：%s", str(text)[:60])
            return True
        except Exception as exc:                     # noqa: BLE001
            logger.debug("[QQBOT-BRIDGE] 截止提示发送失败（忽略）: %s", str(exc)[:160])
            return False

    async def _flush_button_policies(self, force: bool = False):
        """按钮策略落盘（线程里做，消息路径零 I/O）。"""
        if not self.button_policy_enabled:
            return
        if not force and not self.button_policies.dirty:
            return
        try:
            await asyncio.to_thread(self.button_policies.save)
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 按钮策略落盘失败（忽略）: %s", exc)

    async def _notify_policy_closes(self):
        """到点截止 ⇒ 给模型一条「已截止」通知（只发一次；没人点过不发）。"""
        for item in self.policy_close_notices():
            try:
                if not item.get("sid"):
                    continue
                ok = False
                for name, adapter in self._find_adapters():
                    # 有记录的适配器名时**优先用它**（多适配器不会投错）
                    want = str(item.get("adapter") or "")
                    try:
                        aname = str(getattr(getattr(adapter, "info", None), "name", "") or name)
                    except Exception:
                        aname = str(name)
                    if want and want not in (aname, str(name)):
                        continue
                    ok = self.publish_synthetic_event(
                        target_id=str(item["sid"]), sender_id="system",
                        is_group=bool(item.get("is_group", True)),
                        text=str(item["text"]),
                        adapter=adapter, adapter_name=aname or str(name),
                    ) or ok
                    if ok:
                        break
                if ok:
                    logger.info("[QQBOT-BRIDGE] 已发出按钮截止通知：%s", str(item["text"])[:80])
                elif not getattr(self, "_policy_notice_warned", False):
                    self._policy_notice_warned = True
                    logger.debug("[QQBOT-BRIDGE] 截止通知未发出去（适配器未匹配/未就绪），"
                                 "记录已标记，不重复尝试")
            except Exception as exc:                 # noqa: BLE001
                logger.debug("[QQBOT-BRIDGE] 截止通知发送失败（忽略）: %s", exc)

    async def _flush_group_names(self, force: bool = False):
        """群名缓存落盘 —— 同样走线程，不占事件循环。"""
        if not self.group_name_enabled:
            return
        if not force and not self.group_names.dirty:
            return
        try:
            await asyncio.to_thread(self.group_names.save)
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 群名缓存落盘失败（忽略）: %s", exc)

    async def _flush_identities(self, force: bool = False):
        """落盘昵称通讯录 —— 走线程，绝不占用事件循环。"""
        if not self.remember_nicknames:
            return
        if not force and not self.identities.dirty:
            return
        try:
            await asyncio.to_thread(self.identities.save)
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 昵称通讯录落盘失败（忽略）: %s", exc)

    # ------------------------------------------------------------------ #
    # 巡检 / 补丁安装与还原
    # ------------------------------------------------------------------ #
    async def _tick(self, report: bool = False):
        if not self.enabled:
            self._restore_all()
            return
        # 动图策略同步给 md_media（热改配置也能生效；成本≈0）
        try:
            self._sync_md_gif_mode()
        except Exception:
            pass
        # ffmpeg 自定义路径同步给 audio_silk（同上）
        try:
            self._sync_ffmpeg_path()
        except Exception:
            pass
        # 语音条上限同步给 audio_silk（同上）
        try:
            self._sync_voice_trim()
        except Exception:
            pass
        # 键盘 enter 默认值同步给 rich_content（同上）
        try:
            self._sync_keyboard_enter()
        except Exception:
            pass
        # kira-ai「Notice 也显示名字」补丁（幂等；插件实例可能后于我们加载）
        if not getattr(self, "_notice_identity_patched", False):
            try:
                if _patch_notice_identity(_find_kirai_plugin(
                        getattr(self.ctx, "plugin_mgr", None)), logger):
                    self._notice_identity_patched = True
            except Exception:
                pass
        adapters = self._find_adapters()
        if not adapters:
            if report:
                logger.info("[QQBOT-BRIDGE] 暂未发现 QQ Official 适配器实例（插件可能先于适配器加载）")
            return
        # ⚠ 顺序很重要：**先探测世代**，再决定要不要补 botpy 解析器。
        #   3.0 的核心已自带全量群消息（`_install_message_parsers`），桥接若还在
        #   `ConnectionState` 类上注册解析器，属于多余的全局副作用。
        for name, adapter in adapters:
            profile = detect_profile(adapter)
            if profile.is_known:
                self.profiles[name] = profile
        patches = {}
        if any(getattr(p, "is_v2", False) for p in self.profiles.values()
               if isinstance(p, CoreProfile)):
            patches = self._ensure_class_patch()
        for name, adapter in adapters:
            self._attach(adapter, name, patches)

        # ---- ★★ 群名 / 会话名：**周期性**补拉（2026-10-10 用户提问后修）----
        #
        #   原来只在**挂载时**补一次 ⇒ 之后新出现的群、或首次没拉到的群，
        #   名字永远停在 openid，直到重启/重载（用户实测的疑问）。
        #   现在：每轮巡检（15s）
        #     ① 调 `_prefetch_group_names`（它自带**分批 + 串行 + 失败不再重试**，
        #        官方群名接口限 30 QPS，安全）；
        #     ② 只要期间**学到过新名字**（缓存里的脏标记）⇒ 立刻重跑一次
        #        "会话标题回填"，让 WebUI 会话列表及时变成中文；
        #        仍然只改"标题还是 openid"的会话，用户改过名的一律不碰。
        try:
            _names_changed = self.group_names.consume_title_dirty()
        except Exception:
            _names_changed = False
        # ★ 改名同步：群改名 / 用户改名 ⇒ 会话标题若还等于旧名（我们自动写过的）就跟着改
        try:
            _gre = self.group_names.consume_renames()
            _ire = self.identities.consume_renames()
        except Exception:
            _gre, _ire = [], []
        if _gre or _ire:
            try:
                _mgr = getattr(self.ctx, "session_mgr", None)
                if _mgr is not None:
                    _t = asyncio.get_running_loop().create_task(
                        self._sync_renamed_titles(_gre, _ire, _mgr))
                    try:
                        self._backfill_tasks.append(_t)
                        while len(self._backfill_tasks) > 50:
                            self._backfill_tasks.pop(0)
                    except Exception:
                        pass
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 改名同步会话标题调度失败（忽略）: %s", exc)
        for name, adapter in adapters:
            try:
                self._prefetch_group_names(
                    adapter, name, getattr(adapter, "client", None))
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 周期性群名补拉异常（忽略）: %s", exc)
            if _names_changed:
                try:
                    self._backfill_session_titles(name, adapter, force=True)
                except Exception as exc:
                    logger.debug("[QQBOT-BRIDGE] 会话标题回填异常（忽略）: %s", exc)
        names = ",".join(n for n, _ in adapters)
        if report or self._last_report != names:
            self._last_report = names
            logger.info("[QQBOT-BRIDGE] 已挂载到适配器: %s", ", ".join(n for n, _ in adapters))
            _log_banner_once()

    @staticmethod
    def _connection_state_cls():
        try:
            import botpy.connection as _conn  # noqa: WPS433

            return _conn.ConnectionState
        except Exception:
            return None

    def _ensure_class_patch(self):
        """Register (or restore) the parsers we own on botpy's ConnectionState."""
        cls = self._connection_state_cls()
        if cls is None:
            if self._patch_state.get("_import") != "unavailable":
                self._patch_state["_import"] = "unavailable"
                logger.warning("[QQBOT-BRIDGE] 未安装 qq-botpy，桥接无法工作")
            return {}

        # (event, force_override, wanted)
        plan = [
            (EVENT_GROUP_MESSAGE, False, True),
            (EVENT_GROUP_AT_MESSAGE, True, bool(self.unify_at)),
            (EVENT_C2C_MESSAGE, True, bool(self.unify_dm)),
        ]
        patches = {}
        for event_name, force, wanted in plan:
            if wanted:
                state = install_class_parser(cls, event_name, force=force)
            else:
                state = "restored" if restore_class_parser(cls, event_name) else "untouched"
            patches[event_name] = state
            prev = self._patch_state.get(event_name)
            self._patch_state[event_name] = state
            if state == "patched" and prev != "patched":
                logger.info(
                    "[QQBOT-BRIDGE] 已为 botpy.ConnectionState 注册 parse_%s（%s）",
                    event_name,
                    "这是 `_parser unknown event group_message_create` 的直接修复"
                    if event_name == EVENT_GROUP_MESSAGE
                    else "改用原始 payload 以保留昵称/引用",
                )
            elif state == "foreign" and prev != "foreign":
                logger.info("[QQBOT-BRIDGE] botpy 已自带 %s 解析器且不该覆盖，桥接对该事件让位", event_name)
            elif state == "restored" and prev not in (None, "restored"):
                logger.info("[QQBOT-BRIDGE] 已还原 parse_%s 为框架原生实现", event_name)
        return patches

    def _restore_all(self):
        """Put every patch back (used when the plugin is switched off)."""
        changed = []
        cls = self._connection_state_cls()
        if cls is not None:
            for event_name in _ALL_EVENTS:
                if restore_class_parser(cls, event_name):
                    changed.append("parse_" + event_name)
            for event_name in LIFECYCLE_NEEDS_PARSER:
                if restore_class_parser(cls, event_name):
                    changed.append("parse_" + event_name)
            self._lifecycle_parsers_installed.clear()
        for name, adapter in self._find_adapters():
            try:
                client = adapter.get_client()
            except Exception:
                client = None
            if client is not None:
                state = getattr(getattr(client, "_connection", None), "state", None)
                for attr in _HANDLERS:
                    if detach_client_handler(client, attr):
                        changed.append(f"{name}.{attr}")
                if state is not None:
                    for event_name in _ALL_EVENTS:
                        drop_live_parser(state, event_name)
                    for event_name in LIFECYCLE_NEEDS_PARSER:
                        drop_live_parser(state, event_name)
            original = self._patched_sends.pop(name, None)
            if original is not None:
                adapter._send_message = original
                changed.append(f"{name}._send_message")
            text_orig = self._text_originals.pop(name, None)
            if text_orig is not None:
                for holder in (text_orig if isinstance(text_orig, list) else [adapter]):
                    original = getattr(holder, "_qqbot_bridge_text_orig", None)
                    if callable(original):
                        try:
                            holder._text_content = original
                            changed.append(f"{name}.{type(holder).__name__}._text_content")
                        except Exception:
                            pass
            # 发送增强（api 层）
            for api, method_name, orig in self._api_patched.pop(name, []):
                try:
                    setattr(api, method_name, orig)
                    changed.append(f"{name}.api.{method_name}")
                except Exception:
                    pass
            if self.api_send.restore(name):
                self._api_send_installed.discard(name)
                changed.append(f"{name}.api_send")
            # 发送入口包装
            self._unpatch_send_entry(adapter, name)
            # 表情包支持（sticker）
            _sh = self._sticker_holders.pop(name, None)
            if _sh is not None:
                try:
                    if sticker_support.restore(_sh, self.sticker_tags):
                        changed.append(f"{name}.sticker")
                except Exception:
                    pass
            # 媒体类型修正
            _mh = self._media_types_holders.pop(name, None)
            if _mh is not None:
                try:
                    from media_types import restore as _restore_mt
                    if _restore_mt(_mh):
                        changed.append(f"{name}.media_types")
                except Exception:
                    pass
            # 媒体安全网（HTTP 层）
            try:
                _gc = client if client is not None else adapter.get_client()
                if _gc is not None and self._media_guards.pop(id(_gc), None) is not None:
                    from media_types import restore_http_guard as _restore_guard
                    if _restore_guard(_gc):
                        changed.append(f"{name}.media_guard")
            except Exception:
                pass
            # 互动回调（标记与 qqbot_bridge.attach_client_handler 统一，便于还原）
            current = getattr(client, "on_interaction_create", None)
            if callable(current) and detach_client_handler(client, "on_interaction_create"):
                changed.append(f"{name}.on_interaction_create")
            for _event in MEMBER_EVENTS:
                if detach_client_handler(client, "on_" + _event):
                    changed.append(f"{name}.on_{_event}")
            for _event in LIFECYCLE_EVENTS:
                if detach_client_handler(client, "on_" + _event):
                    changed.append(f"{name}.on_{_event}")
            # 3.0 增量
            if self.v3.restore(name):
                changed.append(f"{name}.v3")
        # LLM 流式通道的旁听包装
        try:
            if self.llm_stream.restore():
                changed.append("llm_stream")
        except Exception:
            pass
        # intent 扩展
        self._revert_extra_intents()
        if changed and not self._restore_reported:
            self._restore_reported = True
            logger.info("[QQBOT-BRIDGE] 已还原 %d 处补丁：%s", len(changed), ", ".join(changed[:6]))

    # ------------------------------------------------------------------ #
    # 插件钩子：工具 / 标签注入（L1 工具层 + markdown & keyboard 标签）
    # ------------------------------------------------------------------ #
    def _profile_for(self, event) -> CoreProfile:
        name = str(getattr(getattr(event, "adapter", None), "name", "") or "")
        profile = self.profiles.get(name)
        if isinstance(profile, CoreProfile):
            return profile
        try:
            adapter = self.ctx.adapter_mgr.get_adapter(name)
        except Exception:
            adapter = None
        profile = detect_profile(adapter)
        if profile.is_known:
            self.profiles[name] = profile
        return profile

    def _is_qq_official_event(self, event) -> bool:
        platform = str(getattr(getattr(event, "adapter", None), "platform", "") or "")
        if platform == "QQ Official":
            return True
        name = str(getattr(getattr(event, "adapter", None), "name", "") or "")
        return name in self.profiles and isinstance(self.profiles.get(name), CoreProfile)

    def _inject_state_prompts(self, event, request) -> None:
        """禁言提示 + 群友互戳「群动态」：非持久、只进 user_prompt（不碰 system）。

        * ``persist=False``：不进历史、不污染后续回合与缓存；
        * 只插到 ``req.user_prompt``（核心会把它放在 system+历史之后）⇒
          system prompt 与历史前缀逐字节不变，**命中缓存不受影响**；
        * 禁言提示只在"当前确实仍处于禁言"时注入（现算到期，绝不陈旧）；
        * 每回合各最多一条；异常静默。
        """
        try:
            from core.prompt_manager import Prompt
        except Exception:
            return
        session = getattr(event, "session", None)
        if session is None:
            return
        sid = str(getattr(session, "sid", "") or "")
        is_group = str(getattr(session, "session_type", "") or "") == "gm"
        adapter_name = str(getattr(getattr(event, "adapter", None), "name", "") or "")
        peer = str(getattr(session, "peer_id", "")
                   or getattr(session, "session_id", "") or "")

        def _insert(text: str, name: str) -> None:
            if not text:
                return
            try:
                for p in request.user_prompt:
                    if getattr(p, "name", None) == name:
                        return
                request.user_prompt.insert(
                    0, Prompt(text, name=name, persist=False, render_template=False))
            except Exception:
                pass

        if self.mute_aware_enabled and is_group and peer:
            try:
                _insert(self.mute.prompt_text(adapter_name, peer), "qqbot_mute_notice")
            except Exception:
                pass
        if is_group and sid:
            try:
                _insert(self.nudge_env.render(sid), "qqbot_social_env")
            except Exception:
                pass

    def inject_tools_and_tags(self, event, request, tag_set) -> None:
        """ON_LLM_REQUEST 钩子体（两版实参一致：event, request, tag_set）。"""
        if not self.enabled or request is None or tag_set is None:
            return
        if not self._is_qq_official_event(event):
            return

        # ---- 禁言提示 / 群友互戳「群动态」（非持久提示；只注入 user_prompt）----
        try:
            self._inject_state_prompts(event, request)
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 注入状态提示失败（忽略）: %s", exc)

        # ---- L1 工具（跨世代通用：Route 直发，不依赖任何补丁）----
        #   分层：不需要权限的始终按开关注入；需要管理员权限的还受总闸约束。
        try:
            tool_set = getattr(request, "tool_set", None)
            if tool_set is not None:
                for cls in build_admin_tools({
                    # 无需权限
                    "recall_enabled": True,
                    "group_info_enabled": self.group_info_enabled,
                    "member_query_enabled": self.member_query_enabled,
                    "receive_files": self.receive_files,
                    "bot_state_enabled": True,
                    "user_info_enabled": self.user_info_enabled,
                    "group_announce_enabled": self.group_announce_enabled,
                    "share_link_enabled": self.share_link_enabled,
                    # 需要管理员（再受总闸约束）
                    "admin_tools_enabled": self.admin_tools_enabled,
                    "mute_enabled": self.admin_mute,
                    "mute_state_enabled": self.admin_mute_state,
                    "join_approval_enabled": self.admin_join_approval,
                    "roster_enabled": self.admin_member_roster,
                    "kick_enabled": self.admin_kick,
                    "blacklist_enabled": self.admin_blacklist,
                }):
                    tool_set.add(cls(ctx=self.ctx))
                # ---- 按钮策略「查看」工具（v1.6.32）----
                #   ★ 2026-10-11：这里加"落地校验"——核心 ToolSet.add 对不认识的对象
                #   是 `continue`（静默丢弃），线上就出现过"bot 说没有这个工具"。
                #   所以加完必须**回查**，没进去就大声报警。
                if self.button_policy_enabled:
                    _btn_cls = build_button_tools({"button_policy_enabled": True})
                    for cls in _btn_cls:
                        try:
                            tool_set.add(cls(ctx=self.ctx))
                        except Exception as exc:
                            logger.warning("[QQBOT-BRIDGE] 注入按钮工具失败：%s", exc)
                    _missing = []
                    for cls in _btn_cls:
                        try:
                            if cls.name not in tool_set:
                                _missing.append(cls.name)
                        except Exception:
                            pass
                    if not getattr(self, "_btn_tools_logged", False):
                        self._btn_tools_logged = True
                        if _missing:
                            logger.warning(
                                "[QQBOT-BRIDGE] ⚠ 按钮查看工具**没能进模型**：%s"
                                "（多半是没继承 BaseTool 或 ToolSet 形状变了）——"
                                "模型会说「手边没有那个工具」", _missing)
                        else:
                            logger.info(
                                "[QQBOT-BRIDGE] 按钮查看工具已进模型：%s",
                                "、".join(c.name for c in _btn_cls))
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 注入 L1 工具失败: %s", exc)

        # ---- markdown / keyboard 标签（description 会进 format 提示词）----
        _md_desc = MARKDOWN_TAG_DESCRIPTION
        if self.suggest_enabled:
            _md_desc = _md_desc + " " + SUGGEST_HINT
        for cls, desc, wanted in (
            (MarkdownTag, _md_desc, self.markdown_enabled),
            (KeyboardTag, KEYBOARD_TAG_DESCRIPTION, self.keyboard_enabled),
            (CardTag, CARD_TAG_DESCRIPTION, self.card_enabled),
        ):
            if not wanted:
                continue
            try:
                tag_set.register(cls(self.ctx, desc))
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 注册标签 %s 失败: %s", cls.__name__, exc)

        # ---- 私聊「输入中…」（官方能力，核心没有；非阻塞、失败无副作用）----
        try:
            self._maybe_send_typing(event)
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 输入中状态调度异常（忽略）: %s", exc)
        # ---- 新一轮开始 ⇒ 把上一轮还没收尾的流式消息补上结束帧 ----
        # ---- 新一轮开始 ⇒ 把上一轮还没收尾的流式消息补上结束帧 ----
        try:
            target = self._c2c_target_of(event)
            if target:
                self.c2c_stream.note_turn_start(target)
                self._register_c2c_turn(event, request, target)
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 流式消息收尾调度异常（忽略）: %s", exc)

        # ---- 3.0 增量（群名 / 引用唤醒补洞），幂等 ----
        profile = self._profile_for(event)
        if profile.is_v3:
            self._attach_v3(event, profile)

    def _attach_v3(self, event, profile: CoreProfile) -> None:
        name = str(getattr(getattr(event, "adapter", None), "name", "") or "")
        if not name:
            return
        holders = self.profiles.setdefault("__inst__", {})
        try:
            adapter = self.ctx.adapter_mgr.get_adapter(name)
        except Exception:
            return
        if adapter is None:
            return
        if holders.get(name) is adapter and self.v3.installed(name):
            return
        holders[name] = adapter
        if self.v3.install(adapter, name, profile):
            logger.info(
                "[QQBOT-BRIDGE] %s：已装好 3.0 增量（群名=%s；引用唤醒补洞=%s）",
                name,
                "开" if self.group_name_enabled else "关",
                "开" if self.reply_to_self_wakes else "关",
            )

    # ------------------------------------------------------------------ #
    # 机器人身份 / 引用索引（供 3.0 判据与引用注入用）
    # ------------------------------------------------------------------ #
    def _self_key(self, target_id: str, adapter_name: str | None = None) -> str:
        """Conversation key for the bot's own identity (adapter-scoped)."""
        target = str(target_id or "")
        adapter = str(adapter_name or "")
        return f"{adapter}|{target}" if adapter else target

    def self_identity_for(self, target_id: str, adapter_name: str | None = None) -> dict:
        key = self._self_key(target_id, adapter_name)
        item = self._self_ident_by_target.get(key)
        if item is None and adapter_name:
            # Backward compatibility with the previous (adapter-less) format.
            item = self._self_ident_by_target.get(str(target_id))
        return item or {}

    def remember_robot_name(self, adapter_name: str, name=None) -> None:
        """Refresh the bot's own nickname (renames are common; latest wins)."""
        if not adapter_name or not name:
            return
        text = str(name).strip()
        if text:
            self._robot_names[str(adapter_name)] = text

    def remember_self_identity(self, target_id: str, openid=None, name=None,
                              ids=None, adapter_name: str | None = None) -> None:
        """Remember the bot's own identities for one conversation.

        ``name`` is **refreshed** on every call (bot renames are common); only the
        two most recent nicknames are kept so a stale name cannot keep matching.
        ``ids`` carries every openid flavour seen in ``is_you`` mentions
        (id / member_openid / user_openid).
        """
        if not target_id:
            return
        key = self._self_key(target_id, adapter_name)
        item = self._self_ident_by_target.setdefault(key, {})
        changed = False
        if openid and not item.get("openid"):
            item["openid"] = str(openid)
            changed = True
        text_name = str(name).strip() if name else ""
        if text_name and item.get("name") != text_name:
            item["name"] = text_name          # latest wins
            changed = True
        bucket = item.setdefault("ids", [])
        for value in ids or ():
            text = str(value or "").strip()
            if text and text not in bucket:
                bucket.append(text)
                changed = True
        while len(bucket) > 6:
            bucket.pop(0)
            changed = True
        names = item.setdefault("names", [])
        if text_name:
            previous = [n for n in names if n != text_name]
            updated = ([text_name] + previous)[:2]
            if updated != names:
                item["names"] = updated
                changed = True
        while len(self._self_ident_by_target) > 500:
            self._self_ident_by_target.pop(next(iter(self._self_ident_by_target)))
            changed = True
        # Keep the current conversation as the newest entry (it may have been the
        # oldest one and just evicted by the cap above).
        self._self_ident_by_target[key] = item
        # Persist through IdentityStore: it only marks itself dirty and the
        # periodic tick flushes it with asyncio.to_thread (never on this path).
        if changed and adapter_name:
            store = getattr(self, "identities", None)
            if store is not None:
                try:
                    for uid in bucket:
                        store.mark_self(adapter_name, uid)
                    if openid:
                        store.mark_self(adapter_name, str(openid))
                    primary = str(openid or (bucket[0] if bucket else ""))
                    if text_name and primary:
                        store.remember(adapter_name, "self", primary, text_name)
                except Exception:
                    pass
        return

    def self_ids_for(self, target_id: str, adapter_name: str | None = None) -> set:
        """Every openid that is known to belong to this bot in this conversation."""
        item = self.self_identity_for(target_id, adapter_name)
        ids = {str(value) for value in (item.get("ids") or []) if value}
        if item.get("openid"):
            ids.add(str(item["openid"]))
        if self.pinned_self_openid:
            ids.add(str(self.pinned_self_openid))
        if adapter_name:
            ident = (self._self_ident or {}).get(adapter_name)
            if getattr(ident, "openid", None):
                ids.add(str(ident.openid))
            try:
                ids.update(str(uid) for uid in self.identities.self_ids(adapter_name))
            except Exception:
                pass
        return ids

    def self_names_for(self, target_id: str, adapter_name: str | None = None) -> set:
        """Every nickname that is known to belong to this bot (latest first, max 2)."""
        item = self.self_identity_for(target_id, adapter_name)
        names = {str(value).strip() for value in (item.get("names") or []) if value}
        if item.get("name"):
            names.add(str(item["name"]).strip())
        if adapter_name:
            ident = (self._self_ident or {}).get(adapter_name)
            if getattr(ident, "name", None):
                names.add(str(ident.name).strip())
            live = (self._robot_names or {}).get(adapter_name)
            if live:
                names.add(str(live).strip())
        names.discard("")
        names.discard(str(target_id))
        return names

    def sent_ref_known(self, adapter, target_id: str, is_group: bool, ref_idx: str) -> bool:
        """True when *ref_idx* is the platform ref index of a message **we** sent."""
        ref = str(ref_idx or "").strip()
        if not ref:
            return False
        sid = f"{getattr(getattr(adapter, 'info', None), 'name', '?')}:{'gm' if is_group else 'dm'}:{target_id}"
        table = getattr(adapter, "_qqbot_bridge_sent_refs", None)
        if isinstance(table, dict) and (sid, ref) in table:
            return True
        return False

    def remember_sent_ref(self, adapter, target_id: str, sent_id: str,
                          ref_idx: str, is_group: bool) -> None:
        """记录机器人自己发出消息的 REFIDX（以后才能引用它），并登记"自己发的"消息 id。"""
        # ★ 先登记 sent id（即使没有 ref_idx 也要记 —— 撤回他人消息的门禁用）
        try:
            table = getattr(adapter, "_qqbot_bridge_sent_ids", None)
            if not isinstance(table, dict):
                table = OrderedDict()
                adapter._qqbot_bridge_sent_ids = table
            table[(bool(is_group), str(target_id), str(sent_id))] = True
            while len(table) > 1024:
                table.popitem(last=False)
        except Exception:
            pass
        if not str(ref_idx or "").strip():
            return
        try:
            display = adapter._display_message_id(str(sent_id))
        except Exception:
            return
        sid = f"{getattr(adapter.info, 'name', '?')}:{'gm' if is_group else 'dm'}:{target_id}"
        self._remember_ref(adapter, sid, display, ref_idx)
        # Reverse index: ref index -> sent message, used to recognise quotes of
        # our own messages even when the platform omits msg_elements[0].msg_idx
        # author data. Only messages we actually sent can land here, so a quote
        # of another bot can never match.
        try:
            table = getattr(adapter, "_qqbot_bridge_sent_refs", None)
            if table is None:
                table = OrderedDict()
                adapter._qqbot_bridge_sent_refs = table
            table[(sid, str(ref_idx))] = display
            while len(table) > 1024:
                table.popitem(last=False)
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # 合成事件（互动回调 / 成员进出）
    # ------------------------------------------------------------------ #
    #: 合成事件（成员通知 / 主动消息）的 `message_id` 占位。
    #:
    #: ⚠ **不能用空串**（真实踩过的坑）：核心 `kira-ai` 插件把每条进来的消息
    #: 渲染进提示词时是**无条件**带 `message_id` 的：
    #:     f"[{date}] [message_id: {msg.message_id}] [...] | {msg.message_str}"
    #: 空串会渲染成 `[message_id: ]`；模型随后写 `<msg message_id="">` 照抄它，
    #: 这个空属性还会**留在历史里**被反复模仿 —— 表现就是"偶尔消息发不出去"。
    #:
    #: 核心自己早就避开了这点：`plugin_context` 用 `"system_message"`、
    #: OneBot 适配器用 `"None"`。我们跟它们一致，用非空占位即可。
    SYNTHETIC_MESSAGE_ID = "system"

    # ------------------------------------------------------------------ #
    # 群内角色缓存 / 禁言 / 互动召回
    # ------------------------------------------------------------------ #
    def remember_group_role(self, adapter_name: str, group_id: str, role: str) -> None:
        """记住机器人在某群的角色（bot_state / 成员事件用；5 分钟有效）。"""
        try:
            if not group_id or not role:
                return
            self._group_roles[(str(adapter_name or ""), str(group_id))] = (
                str(role), time.time())
            while len(self._group_roles) > 512:
                self._group_roles.pop(next(iter(self._group_roles)))
        except Exception:
            pass

    def group_role_for(self, adapter_name: str, group_id: str) -> str:
        try:
            item = self._group_roles.get((str(adapter_name or ""), str(group_id)))
            if not item:
                return ""
            role, ts = item
            if time.time() - ts > 300:
                self._group_roles.pop((str(adapter_name or ""), str(group_id)), None)
                return ""
            return str(role)
        except Exception:
            return ""

    def _note_send_result(self, adapter, target_id: str, is_group: bool, result) -> None:
        """发送结果 → 更新禁言状态（成功清状态；40054002/850018 记禁言）。"""
        try:
            if not is_group or not target_id:
                return
            name = str(getattr(getattr(adapter, "info", None), "name", "") or "")
            ok = bool(getattr(result, "ok", True))
            if ok:
                self.mute.note_success(name, target_id)
                return
            err = str(getattr(result, "err", "") or "")
            if is_mute_error(err):
                self.mute.note_failure(name, target_id)
                if not getattr(self, "_mute_fail_logged", False):
                    self._mute_fail_logged = True
                    logger.warning(
                        "[QQBOT-BRIDGE] 检测到机器人被禁言（%s）—— 已记录状态；"
                        "下一次 LLM 请求会以非持久提示告诉模型（不额外发消息、不唤醒）",
                        err[:80])
        except Exception:
            pass

    def note_mute_from_http(self, adapter_name: str, group_id: str, detail: str = "") -> None:
        """HTTP 层看到「机器人被禁言」错误时调用（核心会吞掉错误码，只有这一层看得到原文）。"""
        try:
            self.mute.note_failure(str(adapter_name), str(group_id))
            if not getattr(self, "_mute_fail_logged", False):
                self._mute_fail_logged = True
                logger.warning(
                    "[QQBOT-BRIDGE] 检测到机器人被禁言（%s）—— 已记录状态；"
                    "下一次 LLM 请求会以非持久提示告诉模型（不额外发消息、不唤醒）",
                    str(detail or "")[:80])
        except Exception:
            pass

    def _note_poke_turn(self, adapter_name: str, group_id: str) -> None:
        """记录"这个群刚被戳了"（该轮回复可按 nudge_reply_without_anchor 走主动消息）。"""
        try:
            if not group_id:
                return
            self._poke_turns[(str(adapter_name or ""), str(group_id))] = time.monotonic() + 600.0
            while len(self._poke_turns) > 512:
                self._poke_turns.pop(next(iter(self._poke_turns)))
        except Exception:
            pass

    def _clear_poke_turn(self, adapter_name: str, group_id: str) -> None:
        try:
            self._poke_turns.pop((str(adapter_name or ""), str(group_id)), None)
        except Exception:
            pass

    def _poke_turn_active(self, adapter, target_id: str) -> bool:
        try:
            name = str(getattr(getattr(adapter, "info", None), "name", "") or "")
            key = (name, str(target_id or ""))
            until = float(self._poke_turns.get(key, 0.0) or 0.0)
            if until <= 0:
                return False
            if time.monotonic() >= until:
                self._poke_turns.pop(key, None)
                return False
            return True
        except Exception:
            return False

    @staticmethod
    def _is_poke_notice(msg) -> bool:
        try:
            if not getattr(msg, "is_notice", False):
                return False
            raw = getattr(msg, "raw_message", None)
            if isinstance(raw, dict) and raw.get("qqbot_nudge"):
                return True
            chain = getattr(msg, "chain", None) or []
            text = "".join(str(getattr(e, "text", "") or "") for e in chain)
            return text.startswith("[Poke ")
        except Exception:
            return False

    def _mark_turn_poke(self, event) -> None:
        """每轮 LLM 请求开始时：按触发消息是不是戳一戳，设置/清除该群"戳一戳轮次"标记。"""
        try:
            session = getattr(event, "session", None)
            if session is None or str(getattr(session, "session_type", "")) != "gm":
                return
            msgs = getattr(event, "messages", None)
            if not isinstance(msgs, (list, tuple)) or not msgs:
                return          # 拿不到消息列表（旧版）→ 保留 apply 时设的标记
            gid = str(getattr(session, "peer_id", "") or getattr(session, "session_id", "") or "")
            aname = str(getattr(getattr(event, "adapter", None), "name", "") or "")
            if gid and self._is_poke_notice(msgs[-1]):
                self._note_poke_turn(aname, gid)
            elif gid:
                self._clear_poke_turn(aname, gid)
        except Exception:
            pass

    async def _send_no_anchor(self, adapter, target_id, is_group, original, chain,
                              *args, pass_is_group: bool = True, **kwargs):
        """群聊回复不挂被动 msg_id（按主动消息发送）⇒ QQ 不会自动 @ 提问者。

        只有 `nudge_reply_without_anchor` 打开、且当前是「戳一戳触发的那一轮」时生效：
        * 临时摘掉核心记着的"最新被动回复 id"，核心就会按主动消息发送（不带 msg_id）；
        * 主动消息失败（如群主关闭了「机器人主动在群聊内发言」）→ 还原并退回被动回复，
          消息绝不丢；
        * 发送结束无论成败都还原，后续被动回复/计数不受影响。
        """
        async def _call():
            if pass_is_group:
                return await original(target_id, chain, is_group, *args, **kwargs)
            return await original(target_id, chain, *args, **kwargs)

        if (not is_group
                or not getattr(self, "nudge_reply_without_anchor", True)
                or not self._poke_turn_active(adapter, target_id)):
            return await _call()
        # 本条是显式引用回复（chain 里有 Reply）：保留被动锚点 —— QQ 的引用要它，
        # 而且"主动消息 + message_reference"平台是否支持没保证（别冒丢消息的险）。
        try:
            if any(isinstance(el, Reply) for el in (chain or [])):
                return await _call()
        except Exception:
            pass
        holders = []
        try:
            cap = self._capability_of(adapter)
            if cap is not None:
                holders.append(cap)
        except Exception:
            pass
        holders.append(adapter)
        saved = []
        for h in holders:
            try:
                d = getattr(h, "_group_reply_ids", None)
                if isinstance(d, dict) and str(target_id) in d:
                    saved.append((d, str(target_id), d.pop(str(target_id))))
            except Exception:
                continue
        if not saved:
            return await _call()

        def _restore():
            for d, k, v in saved:
                try:
                    if k not in d:
                        d[k] = v
                except Exception:
                    pass

        try:
            res = await _call()
        except Exception:
            _restore()
            raise
        if res is not None and bool(getattr(res, "ok", True)):
            _restore()
            return res
        _restore()
        _err = str(getattr(res, "err", "") or "")
        # 只有"主动消息不可用/被拒"才退回被动；网络超时等不确定失败**不重试**
        # （否则可能把已经发出去的再发一遍 ⇒ 重复消息）。
        _retryable = (
            "needs a valid received message" in _err
            or "needs a received message" in _err
            or "proactive messages are disabled" in _err
            or "40034105" in _err or "40034100" in _err
        )
        if not _retryable:
            return res
        logger.debug("[QQBOT-BRIDGE] 群聊无锚点发送失败（%s）→ 退回被动回复", _err[:80])
        return await _call()

    def _note_inbound_dm(self, target_id: str) -> None:
        """记录私聊最近一次入站时间（互动召回窗口判定用）。"""
        try:
            if target_id:
                self._dm_last_in[str(target_id)] = time.time()
                while len(self._dm_last_in) > 1024:
                    self._dm_last_in.pop(next(iter(self._dm_last_in)))
        except Exception:
            pass

    def _wakeup_bucket(self, target_id: str) -> str:
        """互动召回 4 个周期：当天 / 1-3 天 / 3-7 天 / 7-30 天。"""
        try:
            last = self._dm_last_in.get(str(target_id))
            if not last:
                return ""
            age = time.time() - last
            if age < 0 or age > 30 * 86400:
                return ""
            if age < 86400:
                return "d0"
            if age < 3 * 86400:
                return "d1_3"
            if age < 7 * 86400:
                return "d3_7"
            return "d7_30"
        except Exception:
            return ""

    def _wakeup_eligible(self, target_id: str) -> bool:
        if not self.wakeup_enabled:
            return False
        bucket = self._wakeup_bucket(target_id)
        if not bucket:
            return False
        return (str(target_id), bucket) not in self._wakeup_used

    def _mark_wakeup_used(self, target_id: str) -> None:
        try:
            bucket = self._wakeup_bucket(target_id)
            if bucket:
                self._wakeup_used[(str(target_id), bucket)] = time.time()
                while len(self._wakeup_used) > 2048:
                    self._wakeup_used.pop(next(iter(self._wakeup_used)))
        except Exception:
            pass

    def publish_synthetic_event(self, *, target_id: str, sender_id: str, is_group: bool,
                                text: str, is_notice: bool = True,
                                target_holder: dict = None, adapter=None,
                                adapter_name: str = "", wake: bool = True) -> bool:
        """把非消息类事件（按钮点击 / 成员进出）转成一条标准 Kira 事件。

        `is_notice=True` 与核心 `PluginContext.publish_notice` 同语义；内置 kira-ai
        插件对 notice 有专门的消息格式化分支。
        """
        try:
            from core.chat import Group, User, MessageChain
            from core.chat.message_elements import Text
            from core.chat.message_utils import KiraIMMessage, KiraMessageEvent
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 合成事件导入失败: %s", exc)
            return False

        holders = self.profiles.get("__inst__", {})
        candidates = self._find_adapters()
        if adapter is not None:
            _an = str(adapter_name or getattr(getattr(adapter, "info", None), "name", "")
                      or "")
            candidates = [(_an, adapter)]
        elif adapter_name:
            _want = str(adapter_name)
            picked = [
                (n, a) for n, a in candidates
                if str(n) == _want
                or str(getattr(getattr(a, "info", None), "name", "") or "") == _want
            ]
            if picked:
                candidates = picked
        for adapter_name, adapter in candidates:
            adapter = (target_holder or {}).get("adapter") or holders.get(adapter_name) or adapter
            profile = self.profiles.get(adapter_name)
            if not isinstance(profile, CoreProfile):
                profile = detect_profile(adapter)
            types = message_types_of(adapter, profile) or ["text"]
            ts = int(time.time())
            # ★★ 2026-10-10（用户实测）：按钮点击这类**合成事件**以前
            #   `sender.nickname=None`、群名也可能取不到 ⇒ 日志与历史里全是 openid，
            #   模型分不清"是谁、在哪个群"。现在复用与正常消息**同一套来源**：
            #     * 昵称：跨场景通讯录（IdentityStore）→ 兜底 stable_alias(uid)；
            #     * 群名：群名缓存；取不到就**后台补拉一次**（下次点击就有名字）。
            # ★ 通讯录 key 要跟**学习端**一致：学习端用 `adapter.info.name`
            #   （线上实测是 `qq`），而注册名可能是 `qqo` ⇒ 只用注册名会 miss。
            _store_name = str(getattr(getattr(adapter, "info", None), "name", "")
                              or adapter_name)
            _nick = ""
            for _nm in (_store_name, adapter_name):
                try:
                    _nick = self.identities.remember(
                        _nm, "gm" if is_group else "dm", str(sender_id), "") or ""
                except Exception:
                    _nick = ""
                if _nick:
                    break
            if not _nick:
                try:
                    _nick = self.identities.lookup_any(str(sender_id)) or ""
                except Exception:
                    _nick = ""
            # ★★ 真实 vs 占位，要分得清清楚楚（用户明确要求"绝对真实"）：
            #   * 通讯录里查到 ⇒ **真名**（与群聊普通消息同一来源，绝对一致）；
            #   * 查不到（这人从没说过话，官方也没有"按 openid 查昵称"的接口，
            #     成员名册是内邀且只含"机器人见过的成员"）⇒ 只能给**占位**，
            #     所以必须**明确标注"未知用户"**，绝不能让它看起来像真名。
            #   * 查不到 ⇒ 用 **openid 原文**做占位：`未知用户(<openid>)`
            #     （用户指定：openid 是我们**确实拥有**的真实标识、可核对；
            #      比"派生出来的短别名"实在，也绝不会被误认成真名。）
            # ★ 2026-10-13 线上日志：截止通知（sender_id="system"）被当成"某个成员"——
            #   正文末尾多出 `（未知用户(system)）`、日志里还多学了一条垃圾名。
            #   系统来源 ⇒ 昵称就叫「系统」，并且**不追加身份后缀**。
            _sys_sender = self._is_non_user_uid(str(sender_id))
            _from_store = True if _sys_sender else bool(_nick)
            if _sys_sender:
                _nick = "系统"
            elif not _nick:
                _nick = f"未知用户({sender_id})"
            _gname = ""
            if is_group:
                try:
                    _gname = self.group_names.lookup(adapter_name, str(target_id)) or ""
                except Exception:
                    _gname = ""
                if not _gname:
                    try:
                        self._prefetch_group_names(
                            adapter, adapter_name, getattr(adapter, "client", None))
                    except Exception:
                        pass
            if not _from_store and not getattr(self, "_anon_clicker_logged", False):
                self._anon_clicker_logged = True
                logger.info(
                    "[QQBOT-BRIDGE] 有位成员只点了按钮、还没在群里说过话 —— "
                    "官方没有「按 openid 查昵称」的接口，只能显示**占位**"
                    "（形如 `未知用户(1c91a8)`，不是真名）；TA 一发言，名字会自动补上")
            # ★★ 2026-10-10（线上实测）：核心在后续处理里会把 `nickname` 字段丢掉
            #   （它自己的接收日志也是 `None`）⇒ 只填字段不够，**正文里也带上名字**，
            #   模型才一定看得到"是谁"},
            _text2 = str(text)
            if _sys_sender:
                pass                      # 系统通知：正文原样，不加"是谁"
            elif _nick and _nick not in _text2:
                if "用户点击了" in _text2:
                    _text2 = _text2.replace("用户点击了", f"{_nick} 点击了", 1)
                else:
                    _text2 = f"{_text2}（{_nick}）"
            # ★ 每次点击一行诊断（2026-10-10）：把"身份怎么来、正文最终长啥样"
            #   一次性摊开 —— 版本争议/装没装上，看这一行就结束。
            try:
                logger.info(
                    "[QQBOT-BRIDGE] 合成事件身份：uid=%s ⇒ 身份=%s（%s）｜正文=%s",
                    str(sender_id)[:12], _nick,
                    "通讯录" if _from_store else "未知占位",
                    _text2[:60],
                )
            except Exception:
                pass
            try:
                event = KiraMessageEvent(
                    adapter=adapter.info,
                    **elements_kw(KiraMessageEvent, list(types)),
                    message=KiraIMMessage(
                        timestamp=ts,
                        group=Group(
                            group_id=str(target_id),
                            group_name=_gname or str(target_id),
                        ) if is_group else None,
                        sender=User(user_id=str(sender_id), nickname=_nick),
                        is_mentioned=bool(wake),
                        is_notice=is_notice,
                        # ★ 非空占位：空串会被渲染成 `[message_id: ]`，
                        #   模型照抄成 `<msg message_id="">` 并带进历史。
                        message_id=self.SYNTHETIC_MESSAGE_ID,
                        self_id=getattr(adapter, "app_id", None),
                        chain=MessageChain([Text(_text2)]),
                    ),
                    timestamp=ts,
                )
                # ★ message_str 是 init=False 的字段：不显式写，日志/提示词那行末尾
                #   就会是 `| None`（正文丢失）。这里直接补上。
                try:
                    event.message.message_str = str(_text2)
                except Exception:
                    pass
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 构造合成事件失败: %s", exc)
                return False
            try:
                adapter.publish(event)
                return True
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 发布合成事件失败: %s", exc)
                return False
        return False

    def _find_adapters(self):
        found = []
        try:
            adapters = self.ctx.adapter_mgr.get_adapters()
        except Exception:
            return found
        for name, adapter in list(adapters.items()):
            if self._is_qq_official(adapter):
                found.append((str(name), adapter))
        return found

    @staticmethod
    def _is_qq_official(adapter) -> bool:
        cls = type(adapter)
        if "qq_official" in str(getattr(cls, "__module__", "")):
            return True
        if cls.__name__ == "QQOfficialAdapter":
            return True
        # 结构性兜底（框架改了包名也能认出来）
        return all(
            hasattr(adapter, attr)
            for attr in ("app_id", "app_secret", "_group_reply_ids", "get_client", "_handle_group_message")
        )

    def _attach(self, adapter, name: str, patches: dict):
        """把补丁挂到一个适配器上（幂等，按世代选落点）。

        世代分工（详见 core_profiles）：
        * **2.x**：核心缺东西 —— 补解析器 + 接管三条事件 + 补发送链；
        * **3.0**：核心已做完 —— **不接管、不造事件**，只装 api 层发送增强、
          3.0 增量（群名 / 引用补洞）、互动回调和 L1 工具；
        * **unknown**：只装 api 层 + L1 工具（两者都不依赖世代落点）。
        """
        try:
            client = adapter.get_client()
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] %s: get_client() 失败: %s", name, exc)
            return
        if client is None:
            return

        profile = detect_profile(adapter)
        if profile.is_known:
            self.profiles[name] = profile
        # Remember the bot's own nickname (used to tell our messages apart from
        # other official bots in the same group).
        try:
            _, _robot_name = collect_self_identity(client)
            self.remember_robot_name(str(name), _robot_name)
        except Exception:
            pass
        conn = getattr(client, "_connection", None)
        state = getattr(conn, "state", None)

        # ---- L3（发送增强）：无条件安装，两版结构一致 ----
        self._install_api_send(adapter, name, client)
        if self.markdown_enabled or self.keyboard_enabled or self.quote_reply:
            self._patch_send_entry(adapter, name)

        # ---- 互动回调（INTERACTION_CREATE）：两版都需要 ----
        if self.interaction_enabled:
            res = self.interactions.install(client)
            if res == "attached":
                logger.info("[QQBOT-BRIDGE] %s: 已挂载互动回调处理器", name)

        # ---- intent 扩展（成员事件 / 互动回调位）----
        self._apply_extra_intents(adapter, name, client)

        # ---- 群名补拉（★ 解决「适配器已连接时才装插件」的体验问题）----
        #   群名只在**收到该群消息**时才会被拉取，所以刚装插件时：
        #   会话列表里所有群都还是那串 openid，要等到群里有人说话才逐个变中文。
        #   这里在挂载时把**已知会话**的群名补拉一遍。
        #   ⚠ 官方**没有「列出机器人所在的群」的接口**，所以只能从
        #   `_group_reply_ids`（我们见过的群）反推 —— 没来消息的群确实没法补，
        #   这是平台限制，不是我们偷懒。
        self._prefetch_group_names(adapter, name, client)

        # ---- 会话名回填（只做一次；只改名字仍是乱码的会话）----
        self._backfill_session_titles(name, adapter)

        # ---- 成员事件解析器（需要 intent 1<<24；缺解析器时补上）----
        if self.extra_intents and self.member_notice_enabled and state is not None:
            for event_name in MEMBER_EVENTS:
                if inject_live_parser(state, event_name, force=False):
                    logger.info("[QQBOT-BRIDGE] %s: 已为成员事件 %s 注入解析器", name, event_name)
            for event_name in MEMBER_EVENTS:
                attach_client_handler(
                    client, "on_" + event_name,
                    self._make_member_handler(adapter, name, event_name),
                    allow_shadow=False, owner=self,
                )

        # ---- L3-A（发送增强）：两代都要装，且必须在世代分支**之前** ----
        #
        # ★★★ 为什么挪到这里（2026-10-07 运行时审查抓到的真遗漏）：
        #   `_patch_send_path` 原来放在**2.x 段**（`is_v3` 分支之后），
        #   而 3.0 在 `profile.is_v3` 处**提前 return** ⇒ 3.0 上它**从未被调用**。
        #   当时我是"手动调一次"去验证的，所以看着是绿的 —— 实际挂载流程里没跑。
        #   教训：**补丁类改动必须在真实挂载流程里验证**，不能手工调函数自证。
        #
        #   它现在是「世代无关」的：内部自己选落点（3.0 能力对象 / 2.x 适配器实例）。
        if self.proactive_enabled or self.quote_reply or self.send_at_mention:
            self._patch_send_path(adapter, name, client)

        # ---- L3-B：媒体类型修正（视频→2 / 语音→3）—— 同样世代无关 ----
        #
        #   官方 file_type：1=图片 2=视频 3=语音 4=文件；框架写死「非图即 4」
        #   ⇒ 视频/语音会以**文件卡片**发出（要点开下载），不能内嵌播放。
        #   纯插件侧修正（包 `_upload_file`），不动核心。
        #
        # ★ 2026-10-09 加固：多落点安装 + 失败响亮报错 + **HTTP 层安全网**。
        #   线上出现过「媒体层像没装上、日志里却查不到原因」的状况，三管齐下：
        #   ① 多落点（能力对象 / `_capabilities` / 适配器本身，见 _media_holder_for）；
        #   ② 装不上就打 WARNING（每适配器一次），现场一眼可见；
        #   ③ 另挂 HTTP 层安全网（不依赖 ① 的结果）—— GIF/动图与音频的最后防线。
        try:
            from media_types import install as _install_media_types
            holder = self._media_holder_for(adapter)
            if holder is not None and _install_media_types(holder, client, logger, self):
                self._media_types_holders[name] = holder
            else:
                self._warn_media_install_failed(name, holder, adapter, client)
        except Exception as exc:
            logger.warning("[QQBOT-BRIDGE] 安装媒体类型修正异常（不影响其它功能）: %s: %s",
                           type(exc).__name__, exc)
        try:
            from media_types import install_http_guard as _install_guard
            _an = str(getattr(getattr(adapter, "info", None), "name", "") or name)
            if _install_guard(client, logger, self, adapter_name=_an):
                if not self._media_guards:
                    logger.info(
                        "[QQBOT-BRIDGE] 媒体安全网已就位（HTTP 层）：即便上面的媒体包装失效，"
                        "图片（GIF/动图）与音频（语音条）也会在**发出去之前**被正确转换/转换失败可查")
                self._media_guards[id(client)] = client
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 安装媒体安全网失败（不影响其它功能）: %s", exc)

        # ---- L3-C：表情包（`<sticker>` 标签）—— 同样世代无关 ----
        #
        #   内置表情包插件只在 `"sticker" in event.supported_elements` 时才注册
        #   `<sticker>` 标签；而 QQ 官方适配器声明的类型清单里没有 sticker
        #   ⇒ 标签压根不注册（模型看不到、写了也不解析）。
        #   这里把 sticker 补进清单（**只在真的装了表情包时才加**），
        #   发送侧由 media_coerce 把 Sticker 换成等价 Image（file_type=1）。
        try:
            self._ensure_sticker_support(adapter, name)
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 表情包支持安装失败（不影响其它功能）: %s", exc)

        if profile.generation == GEN_UNKNOWN:
            if name not in self._broken_adapters:
                self._broken_adapters.add(name)
                logger.warning(
                    "[QQBOT-BRIDGE] %s: 认不出核心世代（%s）—— 只启用"
                    "「群管理工具 + markdown/键盘 + 引用」这些不依赖核心内部结构的增强；"
                    "事件层与群名显示保持不变。若功能异常请到插件仓库反馈",
                    name, profile.detail,
                )
            return

        # ---- 生命周期 / 权限 / 范围事件（1<<25，两代通用，无需额外订阅位）----
        #   botpy 对其中 5 个事件没有解析器（会被 _parser unknown event 丢弃）⇒
        #   类级 + 运行态双保险补上；其余 6 个 botpy 已有解析器，直接挂 handler。
        if self.lifecycle_notice_enabled:
            try:
                cls = self._connection_state_cls()
                for event_name in LIFECYCLE_NEEDS_PARSER:
                    if cls is not None and event_name not in self._lifecycle_parsers_installed:
                        try:
                            res = install_class_parser(cls, event_name, force=False)
                            if res in ("patched", "already"):
                                self._lifecycle_parsers_installed.add(event_name)
                        except Exception:
                            pass
                    if state is not None:
                        try:
                            inject_live_parser(state, event_name, force=False)
                        except Exception:
                            pass
                for event_name in LIFECYCLE_EVENTS:
                    attach_client_handler(
                        client, "on_" + event_name,
                        self._make_lifecycle_handler(adapter, name, event_name),
                        allow_shadow=False, owner=self,
                    )
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 挂载生命周期事件失败（忽略）: %s", exc)

        if profile.is_v3:
            # 3.0：核心已自带全量群消息/昵称/@/引用/去重 —— 桥接**绝不接管、绝不造事件**
            self.v3.install(adapter, name, profile)
            if name not in self._patched:
                self._patched.add(name)
                logger.info(
                    "[QQBOT-BRIDGE] %s: 桥接就绪（KiraAI %s：核心已自带全量群消息与真昵称，"
                    "桥接只做增量 —— 群名 / markdown / 键盘 / 互动 / 群管理工具）",
                    name, profile.generation,
                )
            return

        # ---- 以下仅 2.x ----
        missing = check_adapter_capabilities(adapter)
        if missing:
            if name not in self._broken_adapters:
                self._broken_adapters.add(name)
                logger.error(
                    "[QQBOT-BRIDGE] %s: 2.x 适配器缺少必要接口 %s —— 事件层停用"
                    "（发送增强与工具层仍可用）。通常是 KiraAI core 版本变动导致，"
                    "请到插件仓库反馈",
                    name, missing,
                )
            return

        # (event, handler attr, kind, is_group, wanted, allow_shadow)
        #
        # ⚠ allow_shadow 的取舍（这里踩过两个方向的坑，说明白）：
        #   * **2.x 必须为 True**：核心自带 on_group_at_message_create /
        #     on_c2c_message_create，但实现是 `nickname = OpenID` —— 顶掉它
        #     正是本插件的核心价值（真昵称修复）。设 False 会静默丢掉这个功能。
        #   * **3.0 必须为 False**：核心实现已完整（真昵称 + @ 解析 + 引用 + 去重），
        #     桥接若顶掉它，就会用 2.x 的字段名造事件 ⇒ 所有 @ 消息静默丢失。
        #   由于 3.0 在上面的分支里已提前 return，不会走到这里；这里再显式限定
        #   为「仅 v2」，双保险。
        allow_shadow_events = profile.is_v2
        plan = [
            (EVENT_GROUP_MESSAGE, "on_group_message_create", KIND_FULL, True,
             True, allow_shadow_events),
            (EVENT_GROUP_AT_MESSAGE, "on_group_at_message_create", KIND_AT, True,
             bool(self.unify_at), allow_shadow_events),
            (EVENT_C2C_MESSAGE, "on_c2c_message_create", KIND_DM, False,
             bool(self.unify_dm), allow_shadow_events),
        ]

        newly_attached = []
        for event_name, attr, kind, is_group, wanted, allow_shadow in plan:
            if not wanted:
                # 关掉某个 unify 开关 -> 把该事件还给框架原生实现（否则原生处理器
                # 会收到原始 dict 而静默丢消息）。
                if detach_client_handler(client, attr):
                    logger.info("[QQBOT-BRIDGE] %s: %s 已还原为框架原生实现", name, attr)
                if state is not None:
                    drop_live_parser(state, event_name)
                continue
            # 顺序很重要：先挂处理器，再强制替换解析器。
            res = attach_client_handler(
                client, attr, self._make_handler(adapter, name, kind, is_group),
                allow_shadow=allow_shadow, owner=self,
            )
            if res == "attached":
                newly_attached.append(attr)
            elif res == "native":
                logger.info("[QQBOT-BRIDGE] %s: %s 已由框架原生实现，桥接让位", name, attr)

        if state is not None:
            # 与上面同一取舍：2.x 要接管（force），其它世代让位
            live_plan = [
                (EVENT_GROUP_MESSAGE, allow_shadow_events, True),
                (EVENT_GROUP_AT_MESSAGE, allow_shadow_events, bool(self.unify_at)),
                (EVENT_C2C_MESSAGE, allow_shadow_events, bool(self.unify_dm)),
            ]
            for event_name, forced, wanted in live_plan:
                if not wanted:
                    continue
                if inject_live_parser(state, event_name, force=forced):
                    logger.info("[QQBOT-BRIDGE] %s: 运行中解析表已注入 %s", name, event_name)

        if newly_attached:
            logger.info("[QQBOT-BRIDGE] %s: 已挂载 %s", name, ", ".join(newly_attached))
        if name not in self._patched and (
            newly_attached or patches.get(EVENT_GROUP_MESSAGE) in ("patched", "already")
        ):
            self._patched.add(name)
            logger.info(
                "[QQBOT-BRIDGE] %s: 桥接就绪（全量群消息%s%s；昵称取真实 QQ 昵称）",
                name,
                " + @消息" if self.unify_at else "",
                " + 单聊" if self.unify_dm else "",
            )
        # 2.x：发送链补丁已经在上面「L3-A」段统一装过了（世代无关）。
        #   ⚠ 不要再在这里装一次 —— `_patch_send_path` 内部虽有幂等，
        #     但重复调用没有意义，更重要的是会掩盖"3.0 是否真的装上"这件事。

    # ------------------------------------------------------------------ #
    # 事件 -> KiraAI
    # ------------------------------------------------------------------ #
    def _make_handler(self, adapter, name: str, kind: str, is_group: bool):
        async def _handler(payload):
            try:
                await self._on_event(adapter, name, payload, kind, is_group)
            except Exception as exc:  # 绝不把异常抛回 botpy 的事件循环
                logger.warning("[QQBOT-BRIDGE] 处理事件失败（%s）: %s: %s", kind, type(exc).__name__, exc)

        return _handler


    def _handle_nudge_v2(self, adapter, name: str, body: dict, is_group: bool) -> bool:
        """2.x 路径：处理一条 message_type=104（戳一戳）。返回是否已处理。"""
        key = dedup_key(body, is_group)
        rich_notes: list = []
        ident = self._self_identity(adapter, name)
        try:
            self_ids = collect_self_ids(adapter.get_client())
        except Exception:
            self_ids = []
        info = parse_nudge(body, is_group, self_ids)
        if info is None:
            return
        if info.get("bot_sender") and self.nudge_bot_sender_ignore:
            return
        # 去重（nudge 同 kind：AT/全量双副本只保留一条）
        if key:
            verdict = self.dedup.classify(key, "nudge")
            if verdict != "new":
                return
        if not info.get("to_self"):
            if self.nudge_others_mode in ("env", "ignore"):
                if self.nudge_others_mode == "env" and is_group:
                    try:
                        gid = str(body.get("group_openid") or "")
                        sid = f"{name}:gm:{gid}" if gid else ""
                        if sid and self.nudge_env.add(sid, info):
                            if not getattr(self, "_nudge_env_logged", False):
                                self._nudge_env_logged = True
                                logger.info(
                                    "[QQBOT-BRIDGE] 收到群友互戳（to 非自己）：已收集进"
                                    "「群动态」摘要（不唤醒；下次进 LLM 时非持久注入）")
                    except Exception:
                        pass
                return
        # 缺 author 时用 nudge.from 兜底
        if not isinstance(body.get("author"), dict):
            _src = (body.get("nudge") or {}).get("from") if isinstance(body.get("nudge"), dict) else None
            if isinstance(_src, dict):
                body = dict(body)
                body["author"] = _src
        group_name = None
        if is_group:
            try:
                group_name = self._fill_group_name_v2(adapter, name, body)
            except Exception:
                group_name = None
        try:
            event, reason = build_event(
                adapter, body, Group=Group, User=User,
                KiraIMMessage=KiraIMMessage, KiraMessageEvent=KiraMessageEvent,
                kind="nudge", is_group=is_group, force_mention=False,
                mention_mode="never", self_ids=self_ids, dedup=None,
                identities=self.identities if self.remember_nicknames else None,
                self_identity=ident, resolve_at=self.resolve_at,
                learn_self=self.learn_self_openid, reply_to_self_wakes=False,
                enhance_rich=False, notes=rich_notes,
                At=At, Text=Text, group_name=group_name,
            )
        except Exception as exc:
            logger.warning("[QQBOT-BRIDGE] 构造戳一戳事件失败: %s: %s",
                           type(exc).__name__, exc)
            return
        if event is None:
            return
        try:
            if self.remember_nicknames and info.get("actor_id") and info.get("actor_name"):
                self.identities.remember(
                    name, "gm" if is_group else "dm",
                    str(info["actor_id"]), str(info["actor_name"]))
        except Exception:
            pass
        try:
            res = apply_nudge_event(
                event, info,
                onebot_raw=self.nudge_onebot_raw,
                text_style=self.nudge_text_style,
                prefer_real_action=self.nudge_prefer_real_action,
                others_mode=self.nudge_others_mode,
                ignore_bots=self.nudge_bot_sender_ignore,
                name_lookup=getattr(self.identities, "lookup_any", None),
                Text=Text,
                event_name=("group_message_create" if is_group else "c2c_message_create"),
                self_id=str(getattr(adapter, "app_id", "") or ""),
            )
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 戳一戳转换失败（忽略）: %s", exc)
            res = ""
        if res == RESULT_DROP:
            return
        self._handled += 1
        try:
            adapter.publish(event)
        except Exception as exc:
            logger.warning("[QQBOT-BRIDGE] 发布戳一戳事件失败: %s", exc)
        try:
            if is_group and info.get("to_self"):
                self._note_poke_turn(str(getattr(getattr(adapter, "info", None), "name", "") or name),
                                     str(info.get("group_id") or ""))
        except Exception:
            pass
        return True

    async def _on_event(self, adapter, name: str, payload, kind: str, is_group: bool):
        if not self.enabled:
            return
        body = normalize_body(payload) or {}
        if not is_group:
            _au = body.get("author") if isinstance(body.get("author"), dict) else {}
            self._note_inbound_dm(str(_au.get("user_openid") or _au.get("id") or ""))
        raw_content = body.get("content")
        rich_notes: list = []
        ident = self._self_identity(adapter, name)
        key = dedup_key(body, is_group)

        if self.nudge_enabled and str(body.get("message_type", "")).strip() == "104":
            try:
                self._handle_nudge_v2(adapter, name, body, is_group)
            except Exception as exc:
                logger.warning("[QQBOT-BRIDGE] 处理戳一戳失败（%s）: %s", type(exc).__name__, exc)
            return

        # 官方文档：全量模式下「群里的每一条消息（不限于@机器人）」都走
        # GROUP_MESSAGE_CREATE；@ 消息在开启全量后不再单独走 AT 事件
        # （AstrBot#8131 的现象也印证：只挂 AT 处理器的适配器在全量模式下连 @ 都收不到）。
        # 所以正常情况下这里**不会**出现跨事件重复。万一真出现（文档没承诺过），
        # 策略是「绝不丢唤醒」：@ 副本照常放行并告警——想消除重复把 at_grace_seconds 设 1.5。
        if kind == KIND_AT and is_group and key and self.dedup.kind_of(key) == KIND_FULL:
            self._cross_pairs += 1
            if self._cross_pairs == 1:
                logger.warning(
                    "[QQBOT-BRIDGE] 检测到同一条消息同时以「全量」和「@」两种事件到达"
                    "（官方文档未说明会这样）。已按「绝不丢唤醒」放行两条；"
                    "若上下文里看到重复，把 at_grace_seconds 设为 1.5 即可消除"
                )

        group_name = None
        if is_group:
            try:
                group_name = self._fill_group_name_v2(adapter, name, body)
            except Exception:
                group_name = None
        try:
            event, reason = build_event(
                adapter,
                body,
                Group=Group,
                User=User,
                KiraIMMessage=KiraIMMessage,
                KiraMessageEvent=KiraMessageEvent,
                kind=kind,
                is_group=is_group,
                force_mention=(kind == KIND_AT or not is_group),
                mention_mode=self.mention_mode,
                self_ids=collect_self_ids(adapter.get_client()),
                dedup=self.dedup,
                identities=self.identities if self.remember_nicknames else None,
                self_identity=ident,
                resolve_at=self.resolve_at,
                learn_self=self.learn_self_openid,
                reply_to_self_wakes=self.reply_to_self_wakes,
                enhance_rich=self.enhance_rich,
                notes=rich_notes,
                At=At,
                Text=Text,
                group_name=group_name,
            )
        except Exception as exc:
            logger.warning("[QQBOT-BRIDGE] 构造事件失败（%s）: %s: %s", kind, type(exc).__name__, exc)
            return

        if event is None:
            if reason != "duplicate":
                logger.debug("[QQBOT-BRIDGE] 事件被丢弃（%s）: %s", kind, reason)
            return

        try:
            if is_group and ident.openid:
                self.remember_self_identity(
                    str(body.get("group_openid") or ""), ident.openid, ident.name,
                    adapter_name=name,
                )
        except Exception:
            pass
        self._log_self_learned(name, ident)
        self._log_at_sample_once(raw_content, body, ident, event)
        for note in rich_notes:
            if note not in self._rich_logged:
                self._rich_logged.add(note)
                logger.info("[QQBOT-BRIDGE] 富内容归一化首次生效: %s", note)
        if self.quote_reply:
            ref = extract_msg_idx(body)
            if ref:
                sid = str(getattr(event.session, "sid", "") or "")
                display = str(event.message.message_id or "")
                self._remember_ref(adapter, sid, display, ref)
                # 模型有时会回原始 id（框架某些路径渲染的是它）——两个键都记
                raw_id = str(body.get("id") or "")
                if raw_id and raw_id != display:
                    self._remember_ref(adapter, sid, raw_id, ref)
            self._log_ref_diag(body, ref)

        # 严格模式（可选，默认关）：全量副本先压住 at_grace 秒，@ 副本随后到达就让位。
        # 代价是每条群消息都晚 at_grace 秒，所以默认 0 不启用。
        if kind == KIND_FULL and is_group and self.unify_at and self.at_grace > 0 and key:
            await asyncio.sleep(self.at_grace)
            if self._stop.is_set():
                return
            if self.dedup.kind_of(key) == KIND_AT:
                self._cross_pairs += 1
                logger.debug("[QQBOT-BRIDGE] 全量副本被随后到达的 @ 事件取代，已丢弃")
                return

        self._handled += 1
        self._log_sample_once(body, reason, kind)
        try:
            adapter.publish(event)
        except Exception as exc:
            logger.warning("[QQBOT-BRIDGE] 发布事件失败: %s", exc)

    def _self_identity(self, adapter, name: str):
        """取（并顺带刷新）机器人自己的身份。"""
        ident = self._self_ident.get(name)
        if ident is None:
            ident = SelfIdentity()
            self._self_ident[name] = ident
        if not ident.openid and self.pinned_self_openid:
            ident.openid = self.pinned_self_openid
            ident.source = "config"
        if not ident.name:
            try:
                _, robot_name = collect_self_identity(adapter.get_client())
            except Exception:
                robot_name = None
            if robot_name:
                ident.name = str(robot_name)
        return ident

    def _log_self_learned(self, name: str, ident) -> None:
        if not ident.openid or name in self._self_logged:
            return
        self._self_logged.add(name)
        logger.info(
            "[QQBOT-BRIDGE] %s: 已认出机器人自己的 OpenID（来源 %s），昵称「%s」——"
            "此后内容里的 <@自己> 会渲染成 [At %s（你）(pid)] 并强制视为被 @",
            name, ident.source, ident.name or "?", ident.name or "你",
        )

    def _log_at_sample_once(self, raw_content, body, ident, event) -> None:
        """第一次遇到 @ 富文本时把原文/mentions/判定结果如实打出来（便于核对）。"""
        if self._at_sample_logged:
            return
        if not (isinstance(raw_content, str) and "<@" in raw_content):
            return
        self._at_sample_logged = True
        try:
            mentions = json.dumps(normalize_mentions(body.get("mentions")),
                                  ensure_ascii=False)[:500]
        except Exception:
            mentions = "<?>"
        resolved = ""
        try:
            for ele in event.message.chain:
                text = getattr(ele, "text", None)
                if isinstance(text, str):
                    resolved += text
                else:
                    resolved += (getattr(ele, "repr", None) or str(ele))
        except Exception:
            resolved = "<?>"
        logger.info(
            "[QQBOT-BRIDGE] 首次遇到 @ 富文本：原文=%r → 解析后=%r；mentions=%s；"
            "机器人 OpenID=%s（来源 %s）",
            raw_content, resolved[:200], mentions, ident.openid, ident.source,
        )

    def _log_sample_once(self, body, source: str, kind: str):
        if self._sample_logged or kind != KIND_FULL:
            return
        self._sample_logged = True
        try:
            sample = json.dumps(body.get("mentions"), ensure_ascii=False)[:400]
        except Exception:
            sample = "<?>"
        author = body.get("author") if isinstance(body.get("author"), dict) else {}
        logger.info(
            "[QQBOT-BRIDGE] 首条全量群消息：@判定来源=%s；昵称=%r；mentions 原文=%s",
            source, author.get("username"), sample,
        )

    # ------------------------------------------------------------------ #
    # 可选：主动消息通道（官方 bot 无被动窗口时兜底）
    # ------------------------------------------------------------------ #
    # ------------------------------------------------------------------ #
    # 发送链路：① 引用回复（message_reference）② 主动消息兜底
    # ------------------------------------------------------------------ #
    _REF_MAX = 1024

    def _remember_ref(self, adapter, sid: str, display_id: str, ref_idx: str) -> None:
        if not display_id or not ref_idx:
            return
        store = ref_store_for(adapter)
        key = (str(sid or ""), str(display_id))
        store[key] = str(ref_idx)
        store.move_to_end(key)
        while len(store) > self._REF_MAX:
            store.popitem(last=False)
        # 头几条打出来：把「记录时的键」和「查找时的键」放一起对比，一眼看出是否同源
        if self._ref_logged < 3:
            self._ref_logged += 1
            logger.info(
                "[QQBOT-BRIDGE] 引用索引 +1：键=(%s, %s) ← %s；当前共 %d 条",
                key[0], key[1], ref_idx, len(store),
            )

    def _quote_ref_for(self, adapter, target_id, chain, is_group):
        """chain 里**显式**带了 Reply 元素时，找出被引用消息的 REFIDX。

        只认显式引用：否则 KiraAI 会把"最后收到的消息"当作回复目标，
        我们若跟着发 message_reference，机器人每条消息都会变成引用上一条 —— 那是刷屏。

        ## ★★★ 3.0 上这里**不负责发送**，只是补位（2026-10-07 修误报）

        实测（`repro_ref_warning.py`）：3.0 的**核心自己**已经有一套引用索引

            im._message_references[(is_group, target_id, raw_id)] = ref_idx
            im._resolve_reference(...)   # 发送时自己填 message_reference

        而桥接在 3.0 上**刻意不接管事件**（核心已自带全量群消息），
        所以**我们这份 store 在 3.0 上必然是空的** —— 这不是故障。

        于是原来的实现会：拿空 store 找不到 ⇒ **误报 WARNING**
        「机器人想引用 xxx 但没找到 REFIDX …… 本条按普通回复发出」，
        可实际上核心那边引用**完全正常**（用户截图里 reply 是成功的）。

        ⇒ 先问核心要（`_resolve_reference`），拿不到再回退到我们这份 store；
        两边都没有，才认为真的找不到（此时日志会指出"核心也没有"）。
        """
        try:
            sid = f"{adapter.info.name}:{'gm' if is_group else 'dm'}:{target_id}"
        except Exception:
            return None

        # ---- ① 先问核心（3.0 自带；2.x 上这个方法不存在，会安静跳过）----
        try:
            cap = self._capability_of(adapter)
            resolver = getattr(cap, "_resolve_reference", None) if cap is not None else None
            if callable(resolver):
                core_ref = resolver(is_group, str(target_id), chain)
                if core_ref:
                    return core_ref
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 问核心要 REFIDX 失败: %s", exc)

        # ---- ② 回退到我们自己的 store（2.x 主力；3.0 上通常为空）----
        store = ref_store_for(adapter)
        for ele in chain:
            if not isinstance(ele, Reply):
                continue
            display_id = str(getattr(ele, "message_id", "") or "")
            ref = store.get((sid, display_id))
            if ref:
                return ref
            # 兜底：sid 对不上时按 id 全局找（map 有上限，扫描很便宜）
            for (_, known_id), known_ref in store.items():
                if known_id == display_id:
                    return known_ref
            if not self._quote_miss_logged:
                self._quote_miss_logged = True
                known = ", ".join(sorted({str(k[1]) for k in store})[:6])
                # ★ 措辞区分：3.0 上我们这份 store 本来就该是空的，
                #   说"没找到"会让用户以为坏了（实测误报过一次）。
                logger.warning(
                    "[QQBOT-BRIDGE] 机器人想引用 %s，但**核心与桥接都没有它的 REFIDX**"
                    "（桥接已知 %d 条：%s）—— 本条按普通回复发出。"
                    "若核心是 3.0，通常说明这条消息不是经核心收到的（或索引尚未建立）；"
                    "如持续如此请把本条连同启动日志一起反馈",
                    display_id, len(store), known or "无",
                )
        return None

    def _log_ref_diag(self, body, ref) -> None:
        """一次性诊断：让用户一眼看出 REFIDX 到底有没有、长什么样。"""
        if self._ref_diag_done:
            return
        if ref:
            self._ref_diag_done = True
            logger.info(
                "[QQBOT-BRIDGE] 引用回复：已记录第 1 个 REFIDX（来自 message_scene.ext.msg_idx）"
                "—— 机器人之后可以引用这条消息"
            )
            return
        self._ref_miss += 1
        if self._ref_miss >= 3:
            self._ref_diag_done = True
            try:
                scene = body.get("message_scene")
            except Exception:
                scene = None
            logger.warning(
                "[QQBOT-BRIDGE] 连续 %d 条消息都没有 message_scene.ext.msg_idx —— "
                "机器人将无法「引用回复」。body 顶层键=%s；message_scene=%s",
                self._ref_miss, list(body)[:14], scene,
            )

    # ------------------------------------------------------------------ #
    # L3：发送增强（api 层，两版通用）
    # ------------------------------------------------------------------ #
    def _install_api_send(self, adapter, name: str, client) -> None:
        """把 markdown / keyboard / 引用补丁挂到 `client.api` 上。

        为什么是 api 层：`adapter._send_message` 在 3.0 不存在，
        而 `client.api.post_group_message` 两版结构一致，且 botpy 用
        `payload = locals()` 组装请求体 —— 多传一个 kwarg 就进 JSON（已实测）。
        """
        if name in self._api_send_installed:
            return
        try:
            if self.api_send.install(adapter, name, client):
                self._api_send_installed.add(name)
                logger.info(
                    "[QQBOT-BRIDGE] %s: 已装好发送增强（markdown=%s；键盘=%s；引用=%s；@自动转md=%s）",
                    name,
                    "开" if self.markdown_enabled else "关",
                    "开" if self.keyboard_enabled else "关",
                    "开" if self.quote_reply else "关",
                    "开" if self.at_markdown else "关",
                )
        except Exception as exc:
            logger.warning("[QQBOT-BRIDGE] %s: 安装发送增强失败: %s: %s",
                           name, type(exc).__name__, exc)

    def _patch_send_entry(self, adapter, name: str) -> None:
        """包装 adapter 的 send_group_message / send_direct_message（幂等）。"""
        holder = self.profiles.setdefault("__send_entry__", set())
        if name in holder:
            return
        ok = False
        for method_name, is_group in (("send_group_message", True),
                                      ("send_direct_message", False)):
            current = getattr(adapter, method_name, None)
            if not callable(current):
                continue
            if getattr(current, "_kira_bridge_entry", False):
                continue
            bridge = self
                        # 把 chain 里的 <markdown>/<keyboard> 提取出来（同步、零 I/O）
            async def wrapped(target_id, chain, _orig=current, _is_group=is_group, _name=name):
                md_text = kb = card = suggest = ref = None
                try:
                    if (bridge.markdown_enabled or bridge.keyboard_enabled
                            or bridge.card_enabled or bridge.suggest_enabled):
                        found_md, found_kb, found_card, found_sug, changed = \
                            split_outgoing_markers(chain)
                        if changed:
                            if bridge.markdown_enabled:
                                md_text = found_md
                            if bridge.keyboard_enabled:
                                kb = found_kb
                            if bridge.card_enabled:
                                card = found_card
                            if bridge.suggest_enabled:
                                suggest = found_sug
                except Exception as exc:
                    logger.debug("[QQBOT-BRIDGE] 提取 markdown/keyboard 失败: %s", exc)
                if bridge.quote_reply:
                    try:
                        ref = bridge._quote_ref_for(adapter, str(target_id), chain, _is_group)
                    except Exception as exc:
                        logger.debug("[QQBOT-BRIDGE] 解析引用失败: %s", exc)

                md_token = PENDING_MD.set(md_text)
                kb_token = PENDING_KB.set(kb)
                card_token = PENDING_CARD.set(card)
                sug_token = PENDING_SUGGEST.set(suggest)
                _spec_token = PENDING_KB_SPEC.set(_kb_spec_of(chain))
                ref_token = QUOTE_REF.set(ref)
                # ★ 核心的 media_elements 白名单只有 (File, Image)，漏掉
                #   Record / Video ⇒ 语音/视频进不了发送链。这里临时换壳成 File
                #   让核心收下（发完还原），不动核心。
                from media_coerce import coerce_media_chain, restore_media_chain
                chain, _swapped = coerce_media_chain(chain, self.sticker_tags)
                try:
                    return await bridge._send_no_anchor(
                        adapter, target_id, _is_group, _orig, chain,
                        pass_is_group=False)
                finally:
                    restore_media_chain(chain, _swapped)
                    try:
                        PENDING_MD.reset(md_token)
                        PENDING_KB.reset(kb_token)
                        PENDING_CARD.reset(card_token)
                        PENDING_SUGGEST.reset(sug_token)
                        PENDING_KB_SPEC.reset(_spec_token)
                        QUOTE_REF.reset(ref_token)
                    except Exception:
                        pass

            setattr(wrapped, "_kira_bridge_entry", True)
            setattr(adapter, method_name, wrapped)
            ok = True
        if ok:
            holder.add(name)

    def _unpatch_send_entry(self, adapter, name: str) -> None:
        holder = self.profiles.get("__send_entry__")
        if not holder or name not in holder:
            return
        for method_name in ("send_group_message", "send_direct_message"):
            current = getattr(adapter, method_name, None)
            if getattr(current, "_kira_bridge_entry", False):
                try:
                    delattr(adapter, method_name)
                except Exception:
                    pass
        holder.discard(name)

    # ------------------------------------------------------------------ #
    # intent 扩展（成员事件 / 互动回调位）—— 走 botpy.Client.start 包一层
    # ------------------------------------------------------------------ #
    def _apply_extra_intents(self, adapter, name: str, client) -> None:
        """给 botpy 客户端多订阅两个 intent 位。

        **为什么不在巡检里改**：`client.start()` 内部先 `_bot_login()`（建 session，把
        `self.intents` 写进 `session["intent"]`）再建连接。巡检晚于 start，只能改
        "下一次重连"用的值 —— 首连注定还是旧 intent。

        所以这里包的是 **`botpy.Client.start`（类级）**：进来时 `self.intents` 已赋值、
        session 还没建，改它是零竞态，而且**两版通用**（2.x/3.0 的 `start` 都是先
        `intents` 后 `_bot_login`）。
        """
        if not self.extra_intents:
            return
        # 装类级补丁（幂等；构造函数里已经装过一次）
        self._install_intent_patches()
        # 对**已经连上**的客户端补救：改它的 intents，让下次重连带上新订阅
        self._upgrade_live_client(adapter, name, client)

    #: 额外订阅位：1<<24 成员事件（GROUP_MEMBER_EVENT）/ 1<<26 互动回调（INTERACTION）
    _EXTRA_BIT_MEMBER = 1 << 24
    _EXTRA_BIT_INTERACTION = 1 << 26
    _EXTRA_INTENT_BITS = (1 << 24) | (1 << 26)

    def _wanted_extra_bits(self) -> int:
        """按**实际开启的功能**算需要哪些位 —— 少订一个位就少一分被平台拒的风险。

        * 互动回调位（1<<26）：按钮点击的**命脉**（interaction_enabled）；
        * 成员事件位（1<<24）：**所有"群成员家族"事件**都要它 —— 不只是"成员进出通知" ✗
          （2026-10-12 复审修正：**加群申请提醒**与**加群审批**同样靠这条事件线，
           原实现只看成员进出 ⇒ 会出现"成员进出关着、加群申请提醒开着 ⇒ 该能力被静默弄没"）。
        """
        bits = 0
        if (self.member_notice_enabled
                or getattr(self, "join_request_notice_enabled", False)
                or getattr(self, "admin_join_approval", False)):
            bits |= self._EXTRA_BIT_MEMBER
        if self.interaction_enabled:
            bits |= self._EXTRA_BIT_INTERACTION
        return bits
    #: 注入后多久开始请重连（给启动流程留时间，避免打扰初始化）
    _RECONNECT_DELAY = 4.0
    #: 还没抓到存活网关时，隔多久再看一次（心跳最长约 45s 一次）
    _RECONNECT_RETRY = 20.0
    _RECONNECT_MAX_WAIT = 300.0

    # ------------------------------------------------------------------ #
    # 补丁安装（三个，都是类级、幂等、可还原）
    # ------------------------------------------------------------------ #
    def _install_intent_patches(self) -> None:
        """装好三个类级补丁：ws_identify（正主）/ send_msg（探针）/ Client.start（顺带）。

        幂等：用函数上的 `_kira_bridge_*` 标记判断是否已装。
        """
        flag = self.profiles.setdefault("__intents__", {})
        if flag.get("patched"):
            return
        try:
            import weakref

            import botpy
            from botpy.gateway import BotWebSocket

            bits = self._wanted_extra_bits()
            #: 真正生效的位（分级降级时会改小 —— 闭包按这里的当前值取，不用重建补丁）
            flag["bits"] = bits
            gateways = flag.setdefault("gateways", [])

            # ---- ① 正主：在 intent 真正发出去之前或上订阅位 ----
            orig_identify = BotWebSocket.ws_identify
            if not getattr(orig_identify, "_kira_bridge_intent", False):
                async def ws_identify(gw, _orig=orig_identify):
                    try:
                        sess = getattr(gw, "_session", None)
                        if isinstance(sess, dict):
                            _now_bits = int(flag.get("bits") or bits)
                            if not _now_bits:
                                return await _orig(gw)
                            sess["intent"] = int(sess.get("intent") or 0) | _now_bits
                            # ★ 2026-10-10：把**真正发出去的** intents 打一次 ——
                            #   这是"平台推不推互动事件"的唯一硬证据：
                            #     这里 ✅ + 点按钮仍无日志 ⇒ 平台没推（去后台看推送方式）；
                            #     这里 ❌ ⇒ 我们没订阅成功（我们的问题）。
                            if not flag.get("identify_logged"):
                                flag["identify_logged"] = True
                                _iv = int(sess.get("intent") or 0)
                                logger.info(
                                    "[QQBOT-BRIDGE] 长连接鉴权 intents=0x%X"
                                    "（互动回调位 %s / 成员事件位 %s）—— 平台只会推送"
                                    "**已订阅**的事件；若这里显示 ✅ 而点按钮仍没有"
                                    "「已接上互动回调」日志，那就是平台没推（去开放平台后台看"
                                    "「消息推送方式」是不是 Webhook 且地址不可达）",
                                    _iv,
                                    "✅" if _iv & (1 << 26) else "❌",
                                    "✅" if _iv & (1 << 24) else "❌",
                                )
                    except Exception:
                        pass
                    return await _orig(gw)

                ws_identify._kira_bridge_intent = True
                ws_identify._kira_bridge_orig = orig_identify
                BotWebSocket.ws_identify = ws_identify

            # ---- ② 探针：借每次心跳/鉴权抓住存活网关（弱引用，不拖住对象） ----
            orig_send = BotWebSocket.send_msg
            if not getattr(orig_send, "_kira_bridge_probe", False):
                async def send_msg(gw, event_json, _orig=orig_send):
                    try:
                        gateways.append(weakref.ref(gw))
                        if len(gateways) > 64:
                            del gateways[:-32]
                    except Exception:
                        pass
                    return await _orig(gw, event_json)

                send_msg._kira_bridge_probe = True
                send_msg._kira_bridge_orig = orig_send
                BotWebSocket.send_msg = send_msg

            # ---- ②.5 ★★ 关键补强（2026-10-10）：**连接建立即登记网关**
            #   botpy 的 `_runner` 里 `BotWebSocket(...)` 是**局部变量**，
            #   ConnectionSession 不留引用 ⇒ 只有心跳（~45s 一次）才会被我们抓到。
            #   刚启动时探针还没触发 ⇒ `_request_reconnect` 只能超时，
            #   留一句"下次连接生效" ⇒ **按钮回调/成员事件的订阅位可能几小时不生效**。
            #   包一层 `ws_connect` 后：只要连上了，我们立刻能关掉它触发重连+重新鉴权。
            orig_connect = BotWebSocket.ws_connect
            if not getattr(orig_connect, "_kira_bridge_reg", False):
                async def ws_connect(gw, _orig=orig_connect):
                    try:
                        gateways.append(weakref.ref(gw))
                        if len(gateways) > 64:
                            del gateways[:-32]
                    except Exception:
                        pass
                    return await _orig(gw)

                ws_connect._kira_bridge_reg = True
                ws_connect._kira_bridge_orig = orig_connect
                BotWebSocket.ws_connect = ws_connect

            # ---- ③ 顺带：新客户端构造/启动时也把 intents 置位，保持状态一致 ----
            orig_start = getattr(botpy.Client, "start", None)
            if callable(orig_start) and not getattr(orig_start, "_kira_bridge_intents", False):
                plugin = self

                async def patched_start(self, appid, secret, ret_coro=False, _orig=orig_start):
                    try:
                        target = getattr(self, "adapter", None)
                        if target is not None and plugin._is_qq_official(target):
                            self.intents = int(getattr(self, "intents", 0) or 0) | bits
                    except Exception as exc:
                        logger.debug("[QQBOT-BRIDGE] 注入 intent 失败: %s", exc)
                    return await _orig(self, appid, secret, ret_coro)

                patched_start._kira_bridge_intents = True
                patched_start._kira_bridge_orig = orig_start
                botpy.Client.start = patched_start

            flag["patched"] = True
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 安装 intent 补丁失败: %s", exc)

    # ------------------------------------------------------------------ #
    # 对"已经连上"的客户端：补状态 + 请一次重连
    # ------------------------------------------------------------------ #
    def _upgrade_live_client(self, adapter, name: str, client) -> None:
        """适配器先于插件连接时，让新订阅位**立刻**生效。

        为什么必须主动重连：`ws_identify` 只在**建连时**发一次 intent，
        当前这条连接早就鉴权过了 ⇒ 不重连就永远收不到成员事件。
        用户会以为"开了开关没用"（实测现象）。
        """
        if client is None or not self.extra_intents:
            return
        try:
            bits = self._EXTRA_INTENT_BITS
            before = int(getattr(client, "intents", 0) or 0)
            if before & bits == bits:
                # ★ 2026-10-10：已经带上就明确说一句 ——
                #   "互动回调到底订阅上没"是用户最常问的（且无法从别处看出）。
                if not getattr(self, "_intent_ok_logged", False):
                    self._intent_ok_logged = True
                    logger.info(
                        "[QQBOT-BRIDGE] %s: 额外订阅已生效 ✅ intents=0x%X"
                        "（互动位(1<<26)=%s / 成员位(1<<24)=%s）—— 互动事件走 **WebSocket 网关**"
                        "（官方 Node SDK：INTERACTION = 1<<26），**不需要 webhook**；"
                        "点按钮若仍无「已接上互动回调」日志，就是平台没推",
                        name, before,
                        "✅" if before & (1 << 26) else "❌",
                        "✅" if before & (1 << 24) else "❌",
                    )
                return                      # 已经带上（说明我们的补丁在首连就生效了）
            client.intents = before | bits
            self._intents_patched_at = time.time()
            logger.info(
                "[QQBOT-BRIDGE] %s: 适配器先于插件连接，正在为其开通额外订阅"
                "（成员进出 / 加群申请 / **按钮回调**）… 当前 intents=0x%X，"
                "互动位(1<<26)=%s，成员位(1<<24)=%s；改好后会请 botpy 重连一次",
                name, before,
                "✅" if before & (1 << 26) else "❌ 待补",
                "✅" if before & (1 << 24) else "❌ 待补",
            )
            self._request_reconnect(name, reason="初始订阅")
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 补写 intent 失败（忽略）: %s", exc)

    def _request_reconnect(self, name: str, reason: str = "") -> None:
        """请 botpy 断一次线，让它带着新订阅位重新鉴权。

        安全性：延迟数秒执行（避开启动高峰）；只做一次；
        失败只记日志。断线后 botpy 自己会重连 ——
        `ws_connect` 循环 break → `on_closed` 把 session 放回列表 →
        `_pool_init` 再跑一轮 `multi_run` → `ws_identify` 带上新位。
        """
        flag = self.profiles.setdefault("__intents__", {})
        if flag.get("reconnect_started"):
            return
        flag["reconnect_started"] = True
        plugin = self

        async def _worker():
            waited = 0.0
            try:
                await asyncio.sleep(plugin._RECONNECT_DELAY)
                while waited < plugin._RECONNECT_MAX_WAIT:
                    gateways = [r() for r in (flag.get("gateways") or [])]
                    gateways = [g for g in gateways if g is not None]
                    alive = [g for g in gateways
                             if not getattr(getattr(g, "_conn", None), "closed", True)]
                    if alive:
                        closed = 0
                        for gw in alive:
                            sess = getattr(gw, "_session", None)
                            if isinstance(sess, dict):
                                sess["intent"] = int(sess.get("intent") or 0) | \
                                    int(flag.get("bits") or plugin._EXTRA_INTENT_BITS)
                                # ★★★ 2026-10-10（用户实测"必须开关一次适配器才生效"）：
                                #   botpy `on_connected` 的逻辑是
                                #       if session_id: ws_resume()   # ← 不重发 intent！
                                #       else:          ws_identify() # ← 才带上我们的订阅位
                                #   只改 `intent` 而保留 session_id ⇒ 重连走 **resume**
                                #   ⇒ 订阅位永远发不出去（所以只有重启/开关适配器这种
                                #   全新 identify 才好）。
                                #   ⇒ 这里**清掉 session_id / last_seq**，强制全新 identify。
                                sess["session_id"] = ""
                                sess["last_seq"] = 0
                            try:
                                await gw._conn.close()
                                closed += 1
                            except Exception:
                                pass
                        if closed:
                            logger.info(
                                "[QQBOT-BRIDGE] %s: 已请 botpy 重连（%s，%d 条连接）—— "
                                "重连后成员进出 / 加群申请 / 按钮回调即可收到",
                                name, reason or "更新订阅", closed,
                            )
                            return
                    await asyncio.sleep(plugin._RECONNECT_RETRY)
                    waited += plugin._RECONNECT_RETRY
                logger.info(
                    "[QQBOT-BRIDGE] %s: 额外订阅位已就位 —— 将在下一次连接时自动生效"
                    "（若此刻收不到成员事件，重启 KiraAI 即可）", name,
                )
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 请求重连失败（忽略）: %s", exc)

        try:
            # ★★★ v1.4.3 修的真 bug：**必须记住这个 task**。
            #   原来 `create_task(_worker())` 的返回值没保存 ⇒ `terminate()` 取消不到它
            #   ⇒ 每次「卸载 / 重载插件」都漏一个在跑。
            #   实测「装→卸载→装→卸载→装」三轮后**累积 3 个**（与用户报的
            #   "同一条消息出现 3 条"数字吻合）；每个都会去 close 网关 socket
            #   ⇒ 反复重连、可能多条网关连接并存 ⇒ 同一条事件被处理多次。
            self._reconnect_tasks.append(
                asyncio.get_running_loop().create_task(_worker()))
        except RuntimeError:
            pass

    # ------------------------------------------------------------------ #
    # 自愈：若额外订阅位把连接搞挂，自动回退
    # ------------------------------------------------------------------ #
    #: 注入后多久才开始判定连接是否健康（给足建连/重连时间）
    _INTENT_PROBE_DELAY = 30.0

    def _health_check_intents(self) -> None:
        """若额外订阅位把连接搞挂了，自动回退（保住「能收消息」这个基本盘）。

        触发条件（同时满足才回退，宁可不回退也不误伤）：
          1. `extra_intents` 开着、补丁已装、还没回退过；
          2. 距上次注入已超过 `_INTENT_PROBE_DELAY`；
          3. 从探针抓到过网关，且它们进入"不可恢复"状态：
             * `_can_reconnect is False` —— botpy **只在** `WS_INVALID_SESSION`
               时这么设（`gateway.py:_is_system_event`），
               这正是"平台拒绝订阅/鉴权失败"的确切信号；或
             * 所有已知网关的 socket 都已关闭（连不上且无存活连接）。
        """
        if not self.extra_intents or self._intents_reverted:
            return
        flag = self.profiles.get("__intents__") or {}
        if not flag.get("patched") or not self._intents_patched_at:
            return
        if time.time() - self._intents_patched_at < self._INTENT_PROBE_DELAY:
            return

        gateways = [r() for r in (flag.get("gateways") or [])]
        gateways = [g for g in gateways if g is not None]
        if not gateways:
            return

        _rejected = any(getattr(g, "_can_reconnect", True) is False for g in gateways)
        _dead = not any(not getattr(getattr(g, "_conn", None), "closed", True)
                        for g in gateways)
        if not (_rejected or _dead):
            return

        # ★★ 2026-10-11 用户定案：**只提醒，不自动动任何东西**。
        #   理由（用户原话）：这类判定本来就可能是误判（换网/休眠/平台例行断线、
        #   甚至 WS_INVALID_SESSION 也常只是"session 过期要重新 identify"），
        #   一旦"自动回退"真的生效，就会把**互动回调位**一起撤掉 ⇒ 按钮静默失效。
        #   "因为一次抖动就悄悄弄丢功能" 比 "多提示一句" 危险得多。
        #   ⇒ 我们只**如实告警 + 告诉用户怎么处理**，撤不撤由人决定。
        if getattr(self, "_intents_warned", False):
            return
        self._intents_warned = True
        _why = ("平台侧判定会话无效（botpy 标记 _can_reconnect=False）"
                if _rejected else "网关 socket 全部关闭且未重连")
        logger.warning(
            "[QQBOT-BRIDGE] 检测到长连接异常（%s）。"
            "**本插件不会自动修改任何订阅位**（避免误判把你的按钮功能弄没）——"
            "如果你确实**收不到消息**，再手动处理：把配置项 extra_intents 关掉后重启 KiraAI 即可"
            "（代价：按钮点击/成员进出通知不再生效）。若收发正常，则无需任何操作。",
            _why)

    def _revert_extra_intents(self) -> None:
        flag = self.profiles.get("__intents__")
        # ★ 原来这里判的是 `done` —— 而全代码**从未给 done 赋过值** ⇒ 恒真 ⇒ 回退永远是空操作。
        #   修好后，它的唯一调用点是"禁用插件/还原"路径（**不再**由巡检自动调用）。
        if not flag or not flag.get("patched"):
            return
        try:
            import botpy

            current = getattr(botpy.Client, "start", None)
            if getattr(current, "_kira_bridge_intents", False):
                delattr(botpy.Client, "start")
            from botpy.gateway import BotWebSocket

            for attr, mark in (("ws_identify", "_kira_bridge_intent"),
                               ("send_msg", "_kira_bridge_probe"),
                               ("__init__", "_kira_bridge_probe")):
                cur = getattr(BotWebSocket, attr, None)
                if getattr(cur, mark, False):
                    original = getattr(cur, "_kira_bridge_orig", None)
                    if original is not None:
                        setattr(BotWebSocket, attr, original)
        except Exception:
            pass
        flag.clear()
        flag["gateways"] = []
        logger.warning(
            "[QQBOT-BRIDGE] 已回退额外订阅位：**互动回调位也没了 ⇒ 按钮点击事件不会再推给我们**"
            "（成员进出通知同理）；普通消息收发与所有发送侧功能不受影响")

    # ------------------------------------------------------------------ #
    # 群名（2.x：构建事件时填；3.0：publish 包装，见 v3_support）
    # ------------------------------------------------------------------ #
    def _prefetch_group_names(self, adapter, name: str, client) -> None:
        """挂载时把**已知会话**的群名补拉一遍（后台，不阻塞）。

        为什么需要：群名原本只在「收到该群消息」时才拉 ⇒ 刚装插件（或刚重启）
        时，会话列表里所有群都还是那串 openid，要等群里有人说话才逐个变中文。
        用户在「实例已在运行」时装插件是**最常见**的场景，那时体验尤其差。

        能拿到哪些群：官方**没有**「列出机器人所在的群」的接口，
        所以只能从我们见过的会话反推：
          * `adapter._group_reply_ids`（收到过消息的群）；
          * 3.0 上同一信息在能力对象上，一并取。
        没来过消息的群确实补不了 —— 这是平台限制，只提示一次、不反复重试。
        """
        if not self.group_name_enabled:
            return
        candidates = set()
        for holder in (adapter, self._capability_of(adapter)):
            if holder is None:
                continue
            ids = getattr(holder, "_group_reply_ids", None)
            if isinstance(ids, dict):
                candidates.update(str(k) for k in ids.keys() if k)
        if not candidates:
            return
        # ★ 节流（官方群名接口限 30 QPS）：
        #   ① 单轮只排队 `_PREFETCH_BATCH` 个（其余交给后续巡检，15s 一轮）；
        #   ② 用一个**跨调用共享的**信号量把实际请求串起来 + 每个之间留间隔，
        #      避免「刚装插件时一次把几十个群全打出去」撞限流。
        todo = [g for g in candidates
                if not self.group_names.has_failed(name, g)
                and not self.group_names.is_pending(name, g)
                and not (self.group_names.lookup(name, g)
                         and not self.group_names.is_stale(name, g))]
        if not todo:
            return
        # 公平：最久没更新的排前面（避免群多时字母序靠前的总是抢先、后面的饿死）
        try:
            todo.sort(key=lambda g: self.group_names.last_updated(name, g))
        except Exception:
            todo.sort()
        batch = todo[: self._PREFETCH_BATCH]
        pulled = 0
        for gid in batch:
            try:
                if self.group_names.schedule_fetch(adapter, name, gid, client, logger):
                    pulled += 1
            except Exception:
                pass
        if pulled:
            _now = time.monotonic()
            if not self._group_prefetch_log_at or (_now - self._group_prefetch_log_at) > 300:
                self._group_prefetch_log_at = _now
                logger.info(
                    "[QQBOT-BRIDGE] %s: 已为 %d 个已知群排队补拉/刷新群名（分批串行，"
                    "避免撞接口限流；新装/重启能看到中文群名，群改名也会按 TTL 跟上）",
                    name, pulled,
                )

    #: 群名接口官方限 **30 QPS**（2026-12 文档）⇒ 实际单飞串行 + 0.05s 间隔
    #: （group_names._MIN_GAP）上限 ≈ 20/s，远低于限流；这里每 15s 巡检最多排队
    #: `_PREFETCH_BATCH` 个（默认 1 分钟 TTL 时，200 个群可在一轮内全部刷新）。
    _PREFETCH_BATCH = 200         # 单轮最多排队多少个（其余留给后续巡检）

    def _capability_of(self, adapter):
        """3.0 的会话级数据（如 `_group_reply_ids`）搬到了能力对象上。

        ⚠ 性能注意：**2.x 根本没有能力对象**，`adapter.get_capability` 不存在 ——
        如果每次都去 import + 调它，就会每轮抛一次 ImportError/AttributeError，
        实测单次约 **176 µs**（异常很贵），而 `_prefetch_group_names` 是
        **每 15 秒巡检都要跑**的 ⇒ 纯属白烧。

        所以这里做两件事：
          ① **先廉价探测**：适配器上没有 `get_capability` 就直接返回 None（2.x）；
          ② **模块级 import + 结果缓存**：能力对象在适配器生命周期内不变，
             同一个适配器只解析一次。
        """
        cached = self._capability_cache.get(id(adapter))
        if cached is not None:
            return cached if cached is not _MISS else None
        cap = None
        if hasattr(adapter, "get_capability"):
            cap = _resolve_im_capability(adapter)
        self._capability_cache[id(adapter)] = cap if cap is not None else _MISS
        return cap

    # ------------------------------------------------------------------ #
    # 媒体层：多落点安装 / 发送路径自愈 / 响亮诊断（2026-10-09 加）
    # ------------------------------------------------------------------ #
    def _media_holder_for(self, adapter):
        """找出「真正带 `_upload_file` 的对象」——多落点兜底。

        2026-10-09：线上出现「媒体层像没装上」但**查不到原因**的状况。
        原来只试 `_capability_of(adapter)` 一处，解析不到就静默失败；
        现在按顺序试：能力对象 → `adapter._capabilities` 里所有带 `_upload_file`
        的对象 → 适配器本身。都找不到返回 None（由调用方响亮报错）。
        """
        seen = set()
        cands = []
        try:
            cap = self._capability_of(adapter)
        except Exception:
            cap = None
        if cap is not None:
            cands.append(cap)
        caps = getattr(adapter, "_capabilities", None)
        if isinstance(caps, dict):
            cands.extend(list(caps.values()))
        caps2 = getattr(adapter, "capabilities", None)
        if isinstance(caps2, dict):
            cands.extend(list(caps2.values()))
        cands.append(adapter)
        for c in cands:
            if c is None or id(c) in seen:
                continue
            seen.add(id(c))
            if callable(getattr(c, "_upload_file", None)):
                return c
        return None

    def _warn_media_install_failed(self, name: str, holder, adapter, client=None) -> None:
        """媒体层没装上 ⇒ 响亮提示一次（每个适配器一次）。

        现场对照（用户 2026-10-09 日志）：贴纸的 GIF 原样直传被 850019 拒、
        语音按 file_type=4 降级成文件卡片，而日志里**一条媒体处理记录都没有**。
        这条日志就是为了让这种状况**下次一眼可见**。
        """
        key = str(name or "?")
        if key in self._media_fail_warned:
            return
        self._media_fail_warned.add(key)
        try:
            cap = self._capability_of(adapter)
        except Exception:
            cap = None
        api = None
        try:
            api = getattr(client if client is not None else adapter.get_client(), "api", None)
        except Exception:
            api = None
        logger.warning(
            "[QQBOT-BRIDGE] ⚠ %s：媒体层（file_type 修正）**没有装上** —— holder=%s，"
            "能力对象=%s，client.api=%s。表现会是：GIF/动图直传被拒（850019）、"
            "语音/视频变文件卡片。HTTP 层安全网若在仍会兜住图片与语音；"
            "请把这条日志连同现场反馈（插件会在发送路径上继续重试安装）",
            key,
            type(holder).__name__ if holder is not None else "None（找不到带 _upload_file 的对象）",
            type(cap).__name__ if cap is not None else "None",
            "有" if api is not None else "无",
        )

    def _ensure_media_layer(self, adapter, client=None, cap=None) -> bool:
        """把媒体层（`_upload_file` 包装）**从发送路径上再保一次**。

        为什么放在发送路径：发送路径（`_patch_send_path` 的包装）在线上被证实
        一定会被调到（它负责「换壳」，贴纸/语音都靠它），所以在这里顺带 ensure，
        就能保证「媒体层万一没装上/被还原掉 ⇒ 这条消息发出前一定被补上，且留痕」。
        幂等；已装好时几乎零成本（一次 dict 查 + 一次标记 getattr）。
        """
        try:
            name = str(getattr(getattr(adapter, "info", None), "name", "") or "")
        except Exception:
            name = ""
        if name:
            # ★ 不能只信 dict 记录 —— 旧实例/错位还原可能已经把包装**拆掉**而
            #   dict 里还留着记录（热重载场景）。每次都验证一下标记还在不在。
            # ★★ 2026-10-09 实锤：光验证"标记在"还不够 —— 旧版本留下的
            #   「僵尸包装」**标记也在**，但世代是老的（没有逐条日志、行为过时，
            #   正是"贴纸/语音没有任何媒体日志"的根因）。所以改成**世代戳比对**：
            #   不是本世代的包装 ⇒ 交给 install() 剥壳重包（它会自动接管）。
            holder0 = self._media_types_holders.get(name)
            if holder0 is not None:
                try:
                    from media_types import installed_current as _cur
                    if _cur(holder0):
                        return True
                except Exception:
                    if getattr(getattr(holder0, "_upload_file", None),
                               "_kira_bridge_ftype", False):
                        return True
                self._media_types_holders.pop(name, None)
        try:
            holder = cap if cap is not None else self._media_holder_for(adapter)
            ok = False
            if holder is not None:
                from media_types import install as _install_media_types
                if client is None:
                    client = adapter.get_client()
                ok = bool(_install_media_types(holder, client, logger, self))
                if ok:
                    self._media_types_holders[name] = holder
            if not ok:
                self._warn_media_install_failed(name, holder, adapter, client)
            return ok
        except Exception as exc:
            logger.warning(
                "[QQBOT-BRIDGE] %s：发送前补装媒体层失败（%s: %s）—— 本条媒体可能以默认方式发送",
                name or "?", type(exc).__name__, exc)
            return False

    def _sync_md_gif_mode(self) -> None:
        """把动图策略同步给 md_media 模块（热改配置也能生效）。"""
        try:
            import md_media as _mdm
            _mdm.set_md_gif_mode(self.md_gif_mode)
        except Exception:
            pass

    def _sync_voice_trim(self) -> None:
        """把「语音条超长自动剪裁」的配置同步给 audio_silk（热改配置也能生效）。

        注入的是**模块默认上限**：元素层 / 安全网还会按需显式传一次（同一份配置）。
        ``voice_auto_trim=False`` ⇒ 传 None = 不剪裁（回退老行为：超长发文件卡片）。
        """
        try:
            import audio_silk as _asilk
            _asilk.configure_trim(self.voice_max_seconds if self.voice_auto_trim else None)
        except Exception:
            pass

    def _sync_keyboard_enter(self) -> None:
        """把 `keyboard_auto_enter` 同步给 rich_content（热改立即生效）。"""
        try:
            import rich_content as _rc
            _rc.set_auto_enter(self.keyboard_auto_enter)
            _rc.set_callback_to_command(self.keyboard_callback_to_command)
        except Exception:
            pass

    def _sync_ffmpeg_path(self) -> None:
        """把插件配置的 `ffmpeg_path` 同步给 audio_silk（热改配置也能生效）。

        留空 ⇒ 清除自定义路径，回到自动查找（配置→环境变量→PATH→imageio）。
        """
        try:
            import audio_silk as _asilk
            _asilk.set_ffmpeg_path(self.ffmpeg_path)
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # 私聊「输入中…」状态（官方能力，KiraAI 核心两代都没有）
    # ------------------------------------------------------------------ #
    #: 官方限制：`input_second` 最大 60 秒（腾讯 Node SDK 默认 30，Hermes 用 60）
    _TYPING_SECONDS = 60
    #: 防抖默认值（秒）。★ 2026-10-10：原来写死 50 秒 —— 实测问题：
    #:   机器人刚回过话，客户端的「正在输入」已被清掉，而防抖还摁着
    #:   ⇒ 用户的新消息再也不显示状态。现在收到 **3 秒**、可在配置里调、0 = 关闭。
    _TYPING_DEBOUNCE = 3.0

    #: 「事件形状」诊断只打一次（用户实测"明明是单聊却报不是单聊"时，一次定位）
    _c2c_shape_dumped = False

    @staticmethod
    def _bare_id_from_session(sid: Any) -> str:
        """从**会话 id**里取出实体 id（群号 / openid）。

        `qq:gm:<gid>` / `qqo:group:<gid>` → `<gid>`；`qq:dm:<openid>` → `<openid>`；
        本来就是裸 id 则原样返回。

        ★ 为什么必须有它（2026-10-10 用户提问顺带挖出的真 bug）：
          群名缓存 / 群名接口 / 通讯录的 key 都是**裸 id**，而会话 id 带场景前缀
          （`qq:gm:…`）⇒ 回填时拿会话 id 去查缓存**永远 miss**，
          会话名一直停在 openid（"补拉"其实一次都没成功过）。
        """
        text = str(sid or "")
        if not text:
            return ""
        parts = [p for p in text.replace("/", ":").split(":") if p]
        if not parts:
            return ""
        for i, p in enumerate(parts):
            if p.lower() in ("gm", "group", "guild", "channel",
                             "dm", "c2c", "direct", "private"):
                return parts[i + 1] if i + 1 < len(parts) else ""
        return parts[-1]

    @staticmethod
    def _event_is_group(event) -> bool:
        """这个事件**明确是群聊**吗？（把"正常跳过"与"认不出形状"分开）

        判据（任一成立即认为是群）：
          * 批次事件自带 `is_group_message()`（核心：`messages[-1].group is not None`）；
          * `message.group` 有非空 `group_id`；
          * 会话 id 形如 `qq:gm:…` / `qq:group:…`；
          * 批次消息里出现过真群。
        """
        try:
            fn = getattr(event, "is_group_message", None)
            if callable(fn):
                try:
                    if fn():
                        return True
                except Exception:
                    pass
            msg = getattr(event, "message", None)
            grp = getattr(msg, "group", None) if msg is not None else None
            if grp is not None and str(getattr(grp, "group_id", "") or ""):
                return True
            for holder in (getattr(event, "session", None), event, msg):
                if holder is None:
                    continue
                sid = getattr(holder, "session_id", None) or getattr(holder, "sid", None)
                if isinstance(sid, str) and sid:
                    parts = [p.lower() for p in sid.replace("/", ":").split(":") if p]
                    if any(p in ("gm", "group", "guild", "channel") for p in parts):
                        return True
            for m in (getattr(event, "messages", None) or []):
                g = getattr(m, "group", None)
                if g is not None and str(getattr(g, "group_id", "") or ""):
                    return True
        except Exception:
            pass
        return False

    def _c2c_target_of(self, event) -> str:
        """这个事件是不是**单聊**？是就返回对方 openid，否则返回空串。

        ★ 2026-10-10 加固（用户实测：单聊会话 `qq:dm:...` 却报「不是单聊会话」）：
          原来的判据**只有一条**（`message.group is None` + `sender.user_id`），
          事件的来源/形状一变（被前置插件重建过、核心换字段、合并/重放路径…）
          就静默失效 —— 日志里只能说"不是单聊"，查无可查。

        现在**多来源兜底**（按可靠性排序）：
          ① 原生形状：`message.group` 为空（或只是空壳）⇒ `sender.user_id`；
             sender 上没有 user_id 时再试 `pid` / `id`；
          ② **会话 id**：`event.session.session_id`（或 `event.sid` / `message.session_id`）
             形如 `qq:dm:<openid>` / `qqo:c2c:<openid>:<...>` ⇒ 取标记段后面那段；
             ⚠ 只有出现 `dm/c2c/direct/private` 标记才认（`qq:gm:<群号>` 绝不误判成群）；
          ③ `message.target_id` / `message.user_id` / `message.chat_id`。
        """
        def _first_str(obj, *attrs) -> str:
            if obj is None:
                return ""
            for a in attrs:
                try:
                    v = getattr(obj, a, None)
                except Exception:
                    v = None
                if isinstance(v, (str, int)) and str(v):
                    return str(v)
            return ""

        def _sid_of() -> str:
            for holder in (getattr(event, "session", None), event,
                           getattr(event, "message", None)):
                if holder is None:
                    continue
                got = _first_str(holder, "session_id", "sid", "session_key", "session")
                if got:
                    return got
                sess = getattr(holder, "session", None)
                inner = _first_str(sess, "session_id", "sid")
                if inner:
                    return inner
            return ""

        def _dm_from_sid(sid: str) -> str:
            parts = [p for p in str(sid or "").replace("/", ":").split(":") if p]
            for i, p in enumerate(parts):
                if p.lower() in ("dm", "c2c", "direct", "private"):
                    return parts[i + 1] if i + 1 < len(parts) else ""
            return ""

        try:
            message = getattr(event, "message", None)
            sender = getattr(message, "sender", None) if message is not None else None
            group = getattr(message, "group", None) if message is not None else None
            group_id = _first_str(group, "group_id", "id") if group is not None else ""
            sid = _sid_of()
            sid_is_group = any(
                p.lower() in ("gm", "group", "guild", "channel")
                for p in str(sid or "").replace("/", ":").split(":")
            )
            # ⓪ 群特征优先：真群（group_id 非空）**或** sid 明确是群
            #   （`qq:gm:` / `qq:group:` …）⇒ 直接判为群。
            #   ⚠ 这一条必须在读 sender 之前 —— 事件被重建过（message.group 丢了、
            #     但 sid 还是 `qq:gm:...`）时，sender 上可能还挂着 id，
            #     若先看 sender 就会把**群**误判成单聊（比"认不出单聊"更糟）。
            if group_id or sid_is_group:
                return ""
            # ⓪.5 ★★ 批次事件（KiraMessageBatchEvent）
            #   实测（2026-10-10 用户日志）：ON_LLM_REQUEST 上拿到的事件是
            #   `KiraMessageBatchEvent`，**没有 `.message`**，消息在 `event.messages`
            #   列表里；核心自带 `is_group_message()`（= messages[-1].group is not None）
            #   —— 这两条都用上，才是批次事件的正确读法。
            batch_msgs = getattr(event, "messages", None)
            if message is None and isinstance(batch_msgs, (list, tuple)) and batch_msgs:
                _is_group_fn = getattr(event, "is_group_message", None)
                if callable(_is_group_fn):
                    try:
                        if _is_group_fn():
                            return ""            # 核心自己的判据：是群 ⇒ 不可能是单聊
                    except Exception:
                        pass
                for _m in reversed(batch_msgs):
                    _g = getattr(_m, "group", None)
                    if _g is not None and _first_str(_g, "group_id", "id"):
                        return ""                # 链里出现过真群 ⇒ 判为群
                    _got = _first_str(getattr(_m, "sender", None),
                                      "user_id", "pid", "user_id_str", "id")
                    if _got:
                        return _got
            # ① 原生形状（message.group 为空 或 只是没有 group_id 的空壳）
            if message is not None:
                got = _first_str(sender, "user_id", "pid", "user_id_str", "id")
                if got:
                    return got
            # ② 会话 id 兜底（`qq:dm:<openid>` / `qqo:c2c:<openid>:...`）
            got = _dm_from_sid(sid)
            if got:
                return got
            # ③ message 上的直接字段
            if message is not None:
                got = _first_str(message, "target_id", "user_id", "chat_id")
                if got:
                    return got
            # ④ 最后兜底：会话 id 是**裸 openid**（批次事件常见）时，
            #    用适配器的两张回复表判场景 —— 在 `_direct_reply_ids` 里就是单聊、
            #    在 `_group_reply_ids` 里就是群。这是最可靠的"事实判据"。
            if sid and not sid_is_group:
                try:
                    _an = _first_str(getattr(event, "adapter", None), "name")
                    _ad = None
                    if _an and getattr(self, "ctx", None) is not None:
                        _ad = self.ctx.adapter_mgr.get_adapter(_an)
                    if _ad is None:
                        for _name, _a in (self._find_adapters() or []):
                            _ad = _a
                            break
                    if _ad is not None:
                        _direct = self._adapter_attr(_ad, "_direct_reply_ids") or {}
                        if isinstance(_direct, dict) and str(sid) in _direct:
                            return str(sid)
                except Exception:
                    pass
            return ""
        except Exception:
            return ""

    @classmethod
    def _dump_c2c_shape_once(cls, event, logger_) -> None:
        """拿不到单聊目标时，**一次性**把现场字段打出来（形状变了也能一次定位）。"""
        if cls._c2c_shape_dumped:
            return
        cls._c2c_shape_dumped = True
        try:
            message = getattr(event, "message", None)
            sender = getattr(message, "sender", None) if message is not None else None
            group = getattr(message, "group", None) if message is not None else None
            session = getattr(event, "session", None)
            logger_.info(
                "[QQBOT-BRIDGE] 【输入中】诊断（只打一次）：event=%s adapter=%r "
                "message=%s group=%r group_id=%r sender=%r user_id=%r pid=%r "
                "session_id=%r message_dirs=%s",
                type(event).__name__,
                getattr(getattr(event, "adapter", None), "name", None),
                type(message).__name__,
                str(group)[:60] if group is not None else None,
                getattr(group, "group_id", None) if group is not None else None,
                type(sender).__name__,
                getattr(sender, "user_id", None) if sender is not None else None,
                getattr(sender, "pid", None) if sender is not None else None,
                getattr(session, "session_id", None) if session is not None else None,
                [a for a in dir(message) if not a.startswith("_")][:14]
                if message is not None else [],
            )
        except Exception:
            pass

    def _register_c2c_turn(self, event, request, target: str) -> None:
        """把"这一轮属于哪个私聊会话"登记给流式观察者（token 预览要用）。

        只有登记过的那个 **LLMRequest 对象**才会被投递 —— 人设生成器等其它
        `chat_stream` 调用不会被误投到用户会话里（按对象身份判等）。
        """
        if not self.c2c_stream_enabled:
            return
        adapter_name = str(getattr(getattr(event, "adapter", None), "name", "") or "")
        adapter = None
        try:
            adapter = self.ctx.adapter_mgr.get_adapter(adapter_name) if adapter_name else None
        except Exception:
            adapter = None
        if adapter is None:
            return
        msg_id = ""
        try:
            reply_ids = self._adapter_attr(adapter, "_direct_reply_ids")
            if isinstance(reply_ids, dict):
                msg_id = str(reply_ids.get(target) or "")
        except Exception:
            msg_id = ""
        if not msg_id:
            return
        client = None
        try:
            getter = getattr(self.ctx, "get_default_llm_client", None)
            client = getter() if callable(getter) else None
        except Exception:
            client = None
        self.llm_stream.begin_turn(request, adapter, target, msg_id, client)

    def _typing_skip(self, reason: str, fmt: str = "", *args) -> None:
        """「输入中状态**为什么没发**」—— 每种原因只打一条 INFO（排查用）。

        ★ 为什么要有它（2026-10-09/10 的教训两次都是同一类）：
          静默 return False 让用户（和排查的人）**查无可查**：
          「我明明开了输入中，怎么没反应」。现在每种原因写一次，
          下一条日志就能定位到底卡在哪一道门。

        原因一览：
          disabled（配置关）/ not_c2c（不是单聊）/ no_adapter / no_client（没连上）/
          no_msg_id（没有入站 msg_id）/ debounced（50 秒防抖）/
          frame_cap（这条消息的输入中帧数已达上限）
        """
        key = "typing_skip_" + str(reason)
        if key in self._typing_skip_done:
            return
        try:
            self._typing_skip_done.add(key)
        except Exception:
            pass
        try:
            logger.info("[QQBOT-BRIDGE] 【输入中】本次未发送：%s%s",
                        (fmt % args) if (fmt and args) else fmt, "")
        except Exception:
            pass

    def _maybe_send_typing(self, event) -> bool:
        """模型开始思考时，给**私聊**会话发一帧「输入中」状态（薄封装）。

        实际门禁与发送**统一在** :meth:`_typing_kick` —— 与「消息刚到时」那条路
        共用同一套：配置开关 / 防抖（`typing_debounce_seconds`）/ 每 msg_id 帧数上限 /
        延时（`typing_delay_seconds`）/ 无 msg_id 时的主动帧（`typing_allow_proactive`）。
        （2026-10-10：原来这里是**另一份独立实现**，与 `_typing_kick` 分叉 ⇒
         改配置不生效、防抖行为不一致，用户实测踩到。现在只剩一份。）
        """
        try:
            if not self.typing_enabled or not self.enabled:
                self._typing_skip("disabled", "配置 typing_enabled=关")
                return False
            target = self._c2c_target_of(event)
            adapter_name = str(getattr(getattr(event, "adapter", None), "name", "") or "")
            if not target:
                # ★ 2026-10-10：**群聊**是"正常跳过"，不该报成"认不出单聊目标"
                #   （用户实测：群里每次 LLM 请求都刷一条假警 + 一份现场诊断）。
                if self._event_is_group(event):
                    self._typing_skip(
                        "not_c2c_group",
                        "这是**群聊**（官方 msg_type=6 只支持单聊）—— 正常跳过，无需处理")
                    return False
                self._typing_skip(
                    "not_c2c",
                    "认不出单聊目标（官方 msg_type=6 只支持单聊）—— 已附带现场诊断，"
                    "请把这条反馈")
                self._dump_c2c_shape_once(event, logger)
                return False
            if not adapter_name:
                self._typing_skip("no_adapter_name",
                                  "事件里没有适配器名（adapter.name 为空）")
                self._dump_c2c_shape_once(event, logger)
                return False
            adapter = self.ctx.adapter_mgr.get_adapter(adapter_name)
            if adapter is None:
                self._typing_skip("no_adapter", "适配器 %s 还没就绪", adapter_name)
                return False
            return self._typing_kick(adapter, target, source="llm")
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 输入中状态调度异常（忽略）: %s", exc)
            return False


    def _typing_kick(self, adapter, target: str, *, source: str = "llm") -> bool:
        """按门禁发一帧「输入中」（**共享实现**：LLM 请求前 / 消息刚到时都用它）。

        ``source``：``"ingest"`` = 消息刚进来（早）；``"llm"`` = 模型开始跑（旧挂点）。
        ★ 2026-10-10 用户要求"更早一点"：核心有**合并缓冲**（等一小会儿把连发的几条
          合成一轮），旧挂点要等缓冲结束、LLM 真正开始才发 ⇒ 用户感觉慢半拍。
          现在在**消息摄入**时也踢一脚（`v3_support` 的 `_handle_message` 旁听处），
          50 秒防抖 + 每条消息的帧数上限保证不会多发。
        """
        try:
            if not self.typing_enabled or not self.enabled:
                self._typing_skip("disabled", "配置 typing_enabled=关")
                return False
            if not target:
                # （调用方已解析出 target；这里兜底，正常不会走到）
                self._typing_skip("not_c2c", "认不出单聊目标（官方 msg_type=6 只支持单聊）")
                return False
            client = adapter.get_client() if adapter is not None else None
            if client is None:
                self._typing_skip("no_client", "适配器还没连上（client 为空）")
                return False
            reply_ids = self._adapter_attr(adapter, "_direct_reply_ids") or {}
            msg_id = str(reply_ids.get(target) or "")
            proactive = False
            if not msg_id:
                # ★ 主动回复（DM Sustain / 主动消息通道）没有被动 msg_id。
                #   官方 msg_type=6 的示意是"挂在收到的消息上"，但主动发一帧状态
                #   实测平台也收（响应 {}）；占主动消息额度，所以可关。
                if not getattr(self, "typing_allow_proactive", True):
                    self._typing_skip("no_msg_id",
                                      "还没有入站 msg_id（被动回复窗口未就绪），"
                                      "且主动状态帧被关掉了（typing_allow_proactive=关）")
                    return False
                proactive = True
            now = time.time()
            _deb = float(getattr(self, "typing_debounce_seconds", 3.0) or 0.0)
            if _deb > 0 and now - self._typing_sent_at.get(target, 0.0) < _deb:
                self._typing_skip("debounced", "同一会话距上次发送不足 %.0f 秒（防抖；"
                                  "可用 typing_debounce_seconds 调整，0=关闭）", _deb)
                return False
            frame_key = (target, msg_id or "proactive")
            used = int(self._typing_frames.get(frame_key, 0))
            if used >= self.typing_max_frames:
                self._typing_skip(
                    "frame_cap",
                    "本条入站消息的输入中帧数已达上限 %d（保护被动回复额度："
                    "同一 msg_id 最多 4 次，留给真实回复）", self.typing_max_frames)
                return False
            if len(self._typing_frames) > 64:
                self._typing_frames.clear()
            self._typing_frames[frame_key] = used + 1
            self._typing_sent_at[target] = now
            delay = float(getattr(self, "typing_delay_seconds", 0.0) or 0.0)
            if source == "ingest" and delay > 0:
                # ★ 消息刚到的路径：**先等 delay 秒**（默认 2s）再发；
                #   期间若模型开始跑（llm 路径）或机器人已经要回复了，会被取消。
                self._typing_cancel_pending(target)
                plugin_self = self

                async def _later(_a=adapter, _c=client, _t=target, _m=msg_id, _d=delay):
                    try:
                        await asyncio.sleep(_d)
                    except asyncio.CancelledError:
                        return
                    try:
                        await plugin_self._send_typing(_a, _c, _t, _m)
                    except Exception:
                        pass

                task = asyncio.ensure_future(_later())
                self._typing_pending[target] = task
                self._typing_tasks.append(task)
                self._typing_tasks = [t for t in self._typing_tasks if not t.done()][-8:]
                return True
            self._typing_cancel_pending(target)     # llm 路径：不再等，立刻发
            task = asyncio.ensure_future(self._send_typing(adapter, client, target, msg_id))
            self._typing_tasks.append(task)
            self._typing_tasks = [t for t in self._typing_tasks if not t.done()][-8:]
            if source == "ingest" and not getattr(self, "_typing_early_logged", False):
                self._typing_early_logged = True
                logger.info(
                    "[QQBOT-BRIDGE] 【输入中】已在**消息刚到时**就发（不等合并缓冲/模型启动）"
                    "—— 觉得还是慢就把本行反馈")
            return True
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 输入中调度失败（忽略）: %s", exc)
            return False

    def _typing_cancel_pending(self, target: str) -> None:
        """取消该会话上"还没到点"的输入中（模型已经开始跑 / 已经要发消息了）。"""
        try:
            pend = getattr(self, "_typing_pending", None)
            if not isinstance(pend, dict):
                return
            task = pend.pop(str(target), None)
            if task is not None and not task.done():
                task.cancel()
        except Exception:
            pass

    def _shared_msg_seq(self, adapter, target: str, msg_id: str) -> int:
        """取该 msg_id 的**下一个**序号，并让框架的下一条从它之后继续（官方同款做法）。

        拿不到框架计数器时（结构变了 / 2.x 形状不同）退回独立编号 1000+，
        行为与 v1.6.2~1.6.7 一致（仍然可用，只是不在同一条序列上）。
        """
        try:
            seqs = self._adapter_attr(adapter, "_reply_msg_seqs")
        except Exception:
            seqs = None
        if isinstance(seqs, dict):
            key = (False, str(target), str(msg_id))
            try:
                used = int(seqs.get(key, 0) or 0)
            except Exception:
                used = 0
            seq = used + 1
            try:
                seqs[key] = seq          # ← 写回：框架的下一条从 seq+1 开始
            except Exception:
                pass
            return seq
        self._typing_seq = (getattr(self, "_typing_seq", 1000) + 1) % 60000
        return self._typing_seq

    async def _send_typing(self, adapter, client, target: str, msg_id: str) -> None:
        """真正发出「输入中」状态。

        ⚠ **不能走 botpy 的 `post_c2c_message`**：它用 `payload = locals()` 组装请求体，
        只包含它自己声明的参数 —— 多传的 `input_notify=` 会被**静默丢掉**
        （消息照发，但不是输入中状态）。所以直接走底层 Route。
        """
        try:
            from botpy.http import Route

            api = getattr(client, "api", None)
            http = getattr(api, "_http", None)
            if http is None:
                return
            # ★★ msg_seq：**接进框架自己的那条序列**（同一个 msg_id 上单调递增）。
            #
            #   为什么不再自己另起一套（v1.6.2~v1.6.7 用的是 1000+ 的独立编号）：
            #   平台对"同一个 msg_id"是有去重的（错误码 40054005「消息被去重，请检查请求
            #   msgseq」）。独立编号虽然**等于**框架的某个值概率极低，但序号语义上
            #   与框架的 1..N 是两套；一旦平台的判定从"相等"变成"必须递增"，
            #   我们前面用过的高位序号就会让框架接下来的回复被判重复。
            #   官方 Node SDK 的做法就是**同一个计数器供所有发送共用**（`getNextMsgSeq`）
            #   ⇒ 这里改成：读框架的计数器、用掉一格、**再写回去**，
            #   这样我们的状态帧与框架的回复处在同一条递增序列里，不可能互相踩。
            route = Route("POST", "/v2/users/{openid}/messages", openid=target)
            if msg_id:
                seq = self._shared_msg_seq(adapter, target, msg_id)
                body = {
                    "msg_type": 6,
                    "msg_id": msg_id,
                    "msg_seq": seq,
                    "input_notify": {"input_type": 1,
                                     "input_second": self._TYPING_SECONDS},
                }
            else:
                # ★ 主动回复：没有被动 msg_id ⇒ 发**主动状态帧**（不带 msg_id/msg_seq）
                seq = "-"
                body = {
                    "msg_type": 6,
                    "input_notify": {"input_type": 1,
                                     "input_second": self._TYPING_SECONDS},
                }
            result = await http.request(route, json=body)
            try:
                self._typing_count = int(getattr(self, "_typing_count", 0)) + 1
            except Exception:
                self._typing_count = 1
            # ★ 前 3 次打 INFO（用户常问"输入中到底发没发"）；之后 DEBUG 留痕。
            if self._typing_count <= 3:
                logger.info(
                    "[QQBOT-BRIDGE] 【输入中】已发出（第 %d 次；msg_type=6，%d 秒，"
                    "msg_seq=%s）—— 单聊里对方可见「正在输入…」，群聊官方不支持；"
                    "平台响应=%s（平台收下即 200/{}；客户端不显示则属客户端侧）",
                    self._typing_count, self._TYPING_SECONDS, seq,
                    str(result)[:120],
                )
            else:
                logger.debug(
                    "[QQBOT-BRIDGE] 输入中状态已发（msg_id=%s…, msg_seq=%s）",
                    str(msg_id)[:18], seq,
                )
        except Exception as exc:
            # ★ 失败要**可见**（原来 debug = 等于没有）：用户截图里"在线状态没有
            #   输入中"时，这行就是答案 —— 要么我们没发出去，要么平台拒了。
            if not getattr(self, "_typing_fail_logged", False):
                self._typing_fail_logged = True
                logger.warning(
                    "[QQBOT-BRIDGE] 【输入中】发送失败（%s: %s）—— 平台拒收了 "
                    "msg_type=6（把原始报错发来即可定位；不影响正常回复）",
                    type(exc).__name__, str(exc)[:160])
            else:
                logger.debug("[QQBOT-BRIDGE] 输入中状态发送失败（忽略）: %s", exc)

    def _adapter_attr(self, adapter, attr: str, default=None):
        """取适配器上的方法/属性 —— **两处都找**（2.x 在实例上，3.0 在能力对象上）。

        ★ 为什么要专门做这个（实测踩过一串）：
        3.0 把一批 QQ 官方专用方法搬到了**能力对象**
        （`QQOfficialIMCapability`）上，适配器实例上**没有**：

            `_text_content`（im.py:186）
            `_result_message_id`（im.py:216）
            `_remember_reply_id`（im.py:273）
            `_reply_id_aliases`（im.py:68）

        ⇒ 只 `getattr(adapter, ...)` 的话，**3.0 上会静默取到 None**，
        表现为「主动兜底整个失效」「返回 id 丢失」这类难查的问题。

        本方法统一两处都找；找不到返回 `default`。
        """
        val = getattr(adapter, attr, None)
        if val is not None:
            return val
        cap = None
        try:
            cap = self._capability_of(adapter)
        except Exception:
            cap = None
        if cap is not None:
            val = getattr(cap, attr, None)
            if val is not None:
                return val
        return default

    # ------------------------------------------------------------------ #
    # 会话名回填（★ 2026-10-12 兼容 3.0 rc1：会话 API 改名 + 变 async）
    #
    # 两代核心的会话接口（字段名相同，`Session` 都有
    # `adapter_name/session_type/session_id/session_title`）：
    #   * 2.x：`mgr.get_session_info()` / `mgr.update_session_info(sid, title=…)` —— **同步**；
    #   * 3.0（alpha 与 rc1 一致）：`await mgr.get_sessions()` /
    #     `await mgr.update_session(sid, title=…)` —— **异步**。
    # ⇒ 用下面两个小助手抹平（同步/异步都兼容），回填逻辑本身不变。
    # ------------------------------------------------------------------ #
    async def _sessions_snapshot(self, mgr):
        """取会话列表（兼容两代）；拿不到返回 None。"""
        for meth in ("get_session_info", "get_sessions"):
            fn = getattr(mgr, meth, None)
            if not callable(fn):
                continue
            try:
                raw = fn()
                if inspect.isawaitable(raw):
                    raw = await raw
            except Exception as exc:
                # ★ 老接口在但**调用失败**（换世代/桩对象/权限）⇒ 继续试下一个，
                #   而不是直接放弃 —— 否则又会变成"某世代静默空转"。
                logger.debug("[QQBOT-BRIDGE] 读取会话列表失败（%s）: %s", meth, exc)
                continue
            return raw if isinstance(raw, list) else None
        # ★ 两个接口都没有 ⇒ 数量为 0 的"静默空转"最难查（本次 rc1 核对就是这么发现的）
        #   ⇒ 打**一次性**告警：未来核心若再改接口名，日志里立刻看得见。
        if not getattr(self, "_session_api_warned", False):
            self._session_api_warned = True
            logger.warning(
                "[QQBOT-BRIDGE] 找不到会话列表接口（既没有 get_session_info，也没有 get_sessions）"
                " ⇒ 会话名回填暂停。若你用的是**新核心**、且这里确实换了接口名，请反馈；"
                "不影响收发消息与其它功能")
        return None

    async def _session_snapshot(self, mgr, sid: str):
        """取单个会话（兼容两代）；拿不到返回 None。"""
        for meth in ("get_session_info", "get_session"):
            fn = getattr(mgr, meth, None)
            if not callable(fn):
                continue
            try:
                raw = fn(sid)
                if inspect.isawaitable(raw):
                    raw = await raw
                return raw
            except Exception:
                continue
        return None

    async def _set_session_title(self, mgr, sid: str, title: str) -> bool:
        """改会话标题（兼容两代 + 同步/异步）。"""
        for meth in ("update_session_info", "update_session"):
            fn = getattr(mgr, meth, None)
            if not callable(fn):
                continue
            try:
                res = fn(sid, title=str(title))
                if inspect.isawaitable(res):
                    await res
                return True
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 写会话标题失败（%s）: %s", meth, exc)
                continue
        return False

    async def _sync_renamed_titles(self, gre: list, ire: list, mgr) -> None:
        """群改名 / 用户改名 ⇒ 把**仍是旧名**的会话标题跟着改（用户自定义标题不动）。

        只在标题 == 旧名时改（说明这个标题是我们/系统自动写的）；
        与 `_backfill_worker`（只补 openid 标题）互补，保证前后端名字一致。
        """
        try:
            sessions = await self._sessions_snapshot(mgr)
            if not sessions:
                return
            fixed = 0
            for adapter_name, gid, old, new in (gre or []):
                for s in sessions:
                    try:
                        if str(getattr(s, "adapter_name", "")) != str(adapter_name):
                            continue
                        if str(getattr(s, "session_type", "")) != "gm":
                            continue
                        sid = str(getattr(s, "session_id", "") or "")
                        bare = self._bare_id_from_session(sid) or sid
                        if str(bare) != str(gid) and sid != str(gid):
                            continue
                        if str(getattr(s, "session_title", "") or "") != str(old):
                            continue
                        key = f"{adapter_name}:gm:{sid}"
                        if await self._set_session_title(mgr, key, new):
                            fixed += 1
                            try:
                                s.session_title = new
                            except Exception:
                                pass
                    except Exception:
                        continue
            for adapter_name, uid, old, new in (ire or []):
                for s in sessions:
                    try:
                        if str(getattr(s, "adapter_name", "")) != str(adapter_name):
                            continue
                        if str(getattr(s, "session_type", "")) != "dm":
                            continue
                        sid = str(getattr(s, "session_id", "") or "")
                        bare = self._bare_id_from_session(sid) or sid
                        if str(bare) != str(uid) and sid != str(uid):
                            continue
                        if str(getattr(s, "session_title", "") or "") != str(old):
                            continue
                        key = f"{adapter_name}:dm:{sid}"
                        if await self._set_session_title(mgr, key, new):
                            fixed += 1
                            try:
                                s.session_title = new
                            except Exception:
                                pass
                    except Exception:
                        continue
            if fixed:
                logger.info("[QQBOT-BRIDGE] 已同步 %d 个会话标题（群/用户改名）", fixed)
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 同步改名会话标题失败（忽略）: %s", exc)

    def _backfill_session_titles(self, name: str, adapter, force: bool = False) -> None:
        """把**已存在**会话的名字补成中文（群名 / 私聊昵称）—— 同步入口，后台执行。

        ★ 数据在哪：会话表/chat_memory 的 `title` 字段（`session_title`）。
        ★ 安全边界（用户明确要求）：
          * **只改「名字还是 openid」的会话** —— 用户自己改过名的一律不碰；
          * **只群聊拉群名**；私聊**只在通讯录里认得这个人**时才补昵称；
          * 拉不到就**保持原样，绝不编造**；
          * 只跑**一次**（`_backfilled` 标记），有新名字时可由巡检 `force=True` 重跑；
          * 全程后台任务 + 复用群名缓存的分批限流，不阻塞、不撞限流。
        """
        if not getattr(self, "backfill_session_titles", True):
            return
        if name in self._backfilled and not force:
            return
        self._backfilled.add(name)
        mgr = getattr(self.ctx, "session_mgr", None)
        if mgr is None:
            return
        try:
            asyncio.get_running_loop().create_task(
                self._backfill_worker(name, adapter, mgr))
        except RuntimeError:
            pass

    async def _backfill_worker(self, name: str, adapter, mgr) -> None:
        """后台把会话名补成中文：群聊走群名缓存，私聊走通讯录。"""
        fixed = 0
        sessions = await self._sessions_snapshot(mgr)
        if not sessions:
            return
        todo = []
        for s in sessions:
            try:
                if str(getattr(s, "adapter_name", "")) != name:
                    continue
                sid = str(getattr(s, "session_id", "") or "")
                if not sid:
                    continue
                stype = str(getattr(s, "session_type", "") or "")
                title = str(getattr(s, "session_title", "") or "")
                # ★ 只碰「名字还是 openid」的：空、或等于 session_id。
                #   用户手动改过名的（title 既非空也不等于 id）⇒ 跳过，绝不覆盖。
                if title and title != sid:
                    continue
                if stype == "gm":
                    todo.append(("gm", sid))
                elif stype == "dm":
                    nick = None
                    try:
                        if self.identities is not None:
                            nick = self.identities.lookup(name, sid)
                    except Exception:
                        nick = None
                    if nick:
                        todo.append(("dm", sid))
            except Exception:
                continue
        if not todo:
            return
        logger.info(
            "[QQBOT-BRIDGE] %s: 发现 %d 个会话的名字还是乱码，开始后台补成中文"
            "（只改这类，已改过名的不动）", name, len(todo),
        )
        client = None
        try:
            client = adapter.get_client()
        except Exception:
            client = None
        for stype, sid in todo:
            try:
                new_title = None
                bare = self._bare_id_from_session(sid) or str(sid)
                if stype == "gm":
                    new_title = (self.group_names.lookup(name, bare)
                                 or self.group_names.lookup(name, sid))
                    if not new_title and client is not None:
                        try:
                            self.group_names.schedule_fetch(
                                adapter, name, bare, client, logger)
                        except Exception:
                            pass
                        continue          # 这次先跳过，等下一轮缓存里有值再写
                else:
                    if self.identities is not None:
                        new_title = (self.identities.lookup(name, bare)
                                     or self.identities.lookup(name, sid))
                if not new_title or str(new_title) == sid:
                    continue
                key = f"{name}:{stype}:{sid}"
                # 二次确认：写之前再看一眼，确保名字仍是 openid（防覆盖用户改动）
                try:
                    cur = await self._session_snapshot(mgr, key)
                    cur_title = str(getattr(cur, "session_title", "") or "")
                    if cur_title and cur_title != sid:
                        continue
                except Exception:
                    pass
                if await self._set_session_title(mgr, key, new_title):
                    fixed += 1
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 会话名回填失败（%s）: %s", sid, exc)
        if fixed:
            logger.info("[QQBOT-BRIDGE] %s: 已把 %d 个会话的名字补成中文", name, fixed)

    def _group_name_for(self, adapter_name: str, adapter, group_id: str, client) -> str:
        """取群名；没有就顺手丢一个后台任务去拉，并保持 openid（不阻塞）。"""
        if not self.group_name_enabled or not group_id:
            return str(group_id)
        cached = self.group_names.lookup(adapter_name, str(group_id))
        if cached and not self.group_names.is_stale(adapter_name, str(group_id)):
            return cached
        try:
            self.group_names.schedule_fetch(adapter, adapter_name, str(group_id), client, logger)
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 排队群名拉取失败: %s", exc)
        return cached or str(group_id)

    # ------------------------------------------------------------------ #
    # 成员事件（1<<24）：成员进出 / 加群申请
    # ------------------------------------------------------------------ #
    def _make_member_handler(self, adapter, name: str, event_name: str):
        async def _handler(payload):
            try:
                await self._on_member_event(adapter, name, payload, event_name)
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 处理成员事件失败（%s）: %s: %s",
                             event_name, type(exc).__name__, exc)

        return _handler

    async def _on_member_event(self, adapter, name: str, payload, event_name: str) -> None:
        """成员事件（1<<24）：成员进出 + 加群申请。

        ⚠ **两个开关是分开的**，因为官方门槛不同：

        | 事件 | 门槛 | 开关 |
        |---|---|---|
        | `GROUP_MEMBER_ADD` / `GROUP_MEMBER_REMOVE` | 无（文档未要求管理员） | `member_notice_enabled`（默认开） |
        | `GROUP_JOIN_REQUEST` | ★ **需要机器人是群管理员** | `admin_join_request_notice`（默认关） |

        官方「用户申请加群事件」文档原文：
        「**1.只有当机器人是群管理员时才可以收到此事件。**」
        所以机器人不是管理员时，平台**根本不会推**这个事件过来 ——
        这个开关打开也收不到，但不该因此把它算作"无需权限"。
        """
        if not self.enabled:
            return
        is_join_request = "join_request" in str(event_name or "")
        if is_join_request:
            if not self.join_request_notice_enabled:
                return
        elif not self.member_notice_enabled:
            return
        body = normalize_body(payload) or {}
        group_id = str(body.get("group_openid") or "")
        member_id = str(body.get("member_openid") or body.get("op_member_openid") or "")
        # ★ 首次见到的人（进群/申请）用官方用户资料接口补真名（最新、10 QPS；
        #   未知才查，已知名字按 name_refresh_seconds 保鲜）
        try:
            if member_id and not self._is_non_user_uid(member_id):
                await self.learn_peer_names(
                    adapter.get_client() if adapter is not None else None,
                    is_group=bool(group_id), target_id=group_id or name,
                    sender_id=member_id, timeout=0.8)
        except Exception:
            pass
        text = describe_member_event(event_name, body, self.group_names, name,
                                     identities=self.identities)
        if not text:
            return
        self._member_events += 1
        if self._member_events <= 3:
            logger.info("[QQBOT-BRIDGE] 成员事件 #%d：%s", self._member_events, text)
        self.publish_synthetic_event(
            target_id=group_id or name,
            sender_id=member_id or "system",
            is_group=bool(group_id),
            text=text,
            adapter=adapter, adapter_name=name,
        )

    # ------------------------------------------------------------------ #
    # 生命周期 / 权限 / 范围事件（1<<25；无需额外订阅位）
    # ------------------------------------------------------------------ #
    def _make_lifecycle_handler(self, adapter, name: str, event_name: str):
        async def _handler(payload):
            try:
                await self._on_lifecycle_event(adapter, name, payload, event_name)
            except Exception as exc:  # noqa: BLE001
                logger.debug("[QQBOT-BRIDGE] 生命周期事件处理失败（%s）: %s",
                             event_name, exc)
        return _handler

    async def _on_lifecycle_event(self, adapter, name: str, payload, event_name: str):
        if not self.enabled or not self.lifecycle_notice_enabled:
            return
        body = lifecycle_body_of(payload)
        # ★ 相关成员/操作者用官方用户资料接口补真名（最新；已知名字按节流保鲜）
        try:
            _gid = str(body.get("group_openid") or "")
            _uids = []
            for _k in ("member_openid", "op_member_openid", "openid"):
                _u = str(body.get(_k) or "")
                if _u and _u not in _uids and not self._is_non_user_uid(_u):
                    _uids.append(_u)
            _client = adapter.get_client() if adapter is not None else None
            for _u in _uids[:2]:
                await self.learn_peer_names(
                    _client, is_group=bool(_gid), target_id=_gid or _u,
                    sender_id=_u, timeout=0.8)
        except Exception:
            pass
        info = describe_lifecycle_event(
            event_name, body, identities=self.identities,
            adapter_name=name, group_names=self.group_names)
        if not info:
            return
        text, is_group, target_id, sender_id, wake = info
        if event_name in ("c2c_msg_receive", "c2c_msg_reject"):
            uid = str(body.get("openid") or "")
            if uid:
                self._user_proactive.pop(uid, None)
                self._user_proactive[uid] = event_name == "c2c_msg_receive"
                while len(self._user_proactive) > 2048:
                    self._user_proactive.pop(next(iter(self._user_proactive)))
        if not target_id:
            return
        self._lifecycle_events = getattr(self, "_lifecycle_events", 0) + 1
        if self._lifecycle_events <= 3:
            logger.info("[QQBOT-BRIDGE] 生命周期事件 #%d：%s",
                        self._lifecycle_events, text[:160])
        self.publish_synthetic_event(
            target_id=target_id,
            sender_id=sender_id or "system",
            is_group=bool(is_group),
            text=text,
            adapter=adapter,
            adapter_name=name,
            wake=bool(wake),
        )

    # ------------------------------------------------------------------ #
    # 2.x：构建事件时把群名填进去
    # ------------------------------------------------------------------ #
    def _fill_group_name_v2(self, adapter, name: str, body: dict) -> str:
        group_id = str(body.get("group_openid") or "")
        try:
            client = adapter.get_client()
        except Exception:
            client = None
        return self._group_name_for(name, adapter, group_id, client)

    def _sticker_count(self) -> int:
        """框架装了几个表情包（没装/没管理器就返回 0）。

        ★ 2026-10-10（适配 v3.0.0-alpha.3）：核心把 `ctx.sticker_manager` 改名为
        `ctx.sticker_mgr`（旧名保留为兼容属性）。这里**优先新名、兼容旧名** ——
        将来核心移除旧别名也不会失联。
        """
        try:
            mgr = getattr(self.ctx, "sticker_mgr", None)
            if mgr is None:
                mgr = getattr(self.ctx, "sticker_manager", None)
            if mgr is None:
                return 0
            data = getattr(mgr, "sticker_dict", None)
            if callable(data):                 # 3.0 是 property，2.x 是普通方法
                data = data()
            return len(data) if isinstance(data, dict) else 0
        except Exception:
            return 0

    def _ensure_sticker_support(self, adapter, name: str) -> bool:
        """让本适配器声明支持 `sticker`（幂等、可还原）。

        ⚠ **只在真的装了表情包时才加**：内置插件不检查清单是否为空，
          清单为空时那段标签说明就是一份空列表，反而会诱导模型去发不存在的 id。
        """
        holders = self._sticker_holders
        holder = holders.get(name)
        if holder is not None:
            return False                       # 已经装过（数量变化不影响"已声明"这件事）
        # 「确实有人在管表情包」才声明：内置管理器里有图，**或者**装了第三方表情包插件
        # （如 kira-ai-plugin-sticker-plus —— 它有自己的图库，内置管理器可能是空的）
        if self._sticker_count() <= 0 and not sticker_support.plugin_present(
                getattr(self.ctx, "plugin_mgr", None), self.sticker_tags):
            return False
        # 落点：3.0 在能力对象（`_supported_elements`），2.x 在适配器（`message_types`）
        target = self._capability_of(adapter)
        if sticker_support.supported_list(target) is None:
            target = adapter
        if sticker_support.install(target, logger, self.sticker_tags):
            holders[name] = target
            return True
        return False

    def _patch_send_path(self, adapter, name: str, client) -> None:
        """把「发送增强」挂到**框架真正走的那个发送入口**上。

        ★★★ 为什么必须区分世代（2026-10-07 线上回归的根因）：

        | 世代 | 框架发送入口 |
        |------|--------------|
        | 2.x  | `adapter._send_message()` —— 在**适配器实例**上 |
        | 3.0  | `capability._send_message()` —— 搬到了**能力对象**上<br>（`QQOfficialIMCapability`，im.py:356），适配器实例上**没有** |

        而 3.0 的 `message_manager.send_message_chain()` 走的是：

            target = adapter.get_capability(IMCapability)
            result = await target.send_group_message(pid, chain)

        ⇒ 只挂 `adapter._send_message` 的话，**3.0 上这个补丁是一个空操作**：
        没人设 `PENDING_MD` ⇒ `api_send._send` 读不到 markdown
        ⇒ 3.0 的能力对象直接 `_text_content(chain)` ⇒ 不认识我们的
        `MarkdownText` ⇒ 拼出 `[Unsupported message element]` **发到群里**。

        实测（`repro_v3_md.py`，模拟框架真实路径）：

            3.0 修复前：msg_type=0  content='[Unsupported message element]'
            3.0 修复后：msg_type=2  content=None  markdown={'content': '…'}

        这与 v1.4.5/1.4.6 修的两条（2.x 路径漏设 contextvar、主动兜底漏提取）
        **是同一个病根的第三个面**：每一处发送入口都要自己提取自定义元素。
        """
        if name in self._patched_sends:
            return
        # ★ 先试 3.0 的能力对象（**同一个补丁函数，两代通用**）：
        #   3.0 上适配器实例没有 `_send_message`，`getattr` 会直接跳过 ——
        #   所以必须显式找能力对象，否则 3.0 永远挂不上（这正是本次的 bug）。
        holders = []
        cap = None
        try:
            cap = self._capability_of(adapter)
        except Exception:
            cap = None
        if cap is not None and getattr(cap, "_send_message", None) is not None:
            holders.append(cap)
        holders.append(adapter)

        original = None
        holder = None
        for h in holders:
            cand = getattr(h, "_send_message", None)
            if callable(cand):
                holder, original = h, cand
                break
        if not callable(original):
            # 两代都没有这个落点：不静默吞掉 —— api 层补丁仍会生效（两版结构一致），
            # 但 markdown 提取会缺一环，所以要留痕，便于以后核心再搬家时定位。
            logger.debug(
                "[QQBOT-BRIDGE] %s: 未找到 _send_message 落点（3.0 应在能力对象上），"
                "markdown 提取交由其它入口处理", name,
            )
            return

        async def _send_message(target_id, send_message_obj, is_group, *args, **kwargs):
            # ★ v1.6.48：签名**原样透传** —— 框架给这个发送落点加参数/换顺序时
            #   不会再 TypeError（acc 那次线上事故就是同一个坑：把签名写死）。
            # ★★★ 核心的 media_elements 白名单只有 (File, Image)，
            #   **漏掉了 Record / Video**（两代都一样）⇒ 语音/视频根本进不了
            #   发送链，还会被 `_text_content` 填成 `[Unsupported message element]`。
            #   这里临时"换壳"成 File 让核心收下（发完还原），不动核心。
            #
            # ★ 2026-10-09 自愈：发送路径**一定会被调到**（换壳就靠它），
            #   顺带把媒体层（_upload_file 包装）再 ensure 一次 ——
            #   万一之前没装上/被还原掉，本条消息发出前一定补上，并留下可见日志。
            try:
                self._ensure_media_layer(adapter, client, cap)
            except Exception as _exc:
                logger.debug("[QQBOT-BRIDGE] 发送前补装媒体层异常（忽略）: %s", _exc)
            # ★★ 语音救援信号（2026-10-09）：把「本条含 <record> 语音」传给
            #   HTTP 安全网 —— 万一媒体包装仍然没装上、核心把语音按文件发，
            #   安全网看到这个信号就能就地救援成语音条（否则它分不清
            #   "故意发文件" 和 "本该是语音条"）。
            _has_record = False
            try:
                for _el in send_message_obj:
                    if type(_el).__name__ == "Record":
                        _has_record = True
                        break
            except Exception:
                pass
            _pr = None
            try:
                from media_types import PENDING_RECORD as _pr  # noqa: PLC0415
            except Exception:
                _pr = None
            _pr_tok = _pr.set(_has_record) if _pr is not None else None
            from media_coerce import coerce_media_chain, restore_media_chain
            send_message_obj, _swapped = coerce_media_chain(
                send_message_obj, self.sticker_tags)
            try:
                _res = await _send_message_inner(target_id, send_message_obj, is_group,
                                                 *args, **kwargs)
                try:
                    self._note_send_result(adapter, str(target_id), is_group, _res)
                except Exception:
                    pass
                return _res
            finally:
                restore_media_chain(send_message_obj, _swapped)
                if _pr is not None and _pr_tok is not None:
                    try:
                        _pr.reset(_pr_tok)
                    except Exception:
                        pass

        async def _send_message_inner(target_id, send_message_obj, is_group, *args, **kwargs):
            # ★ 真要发消息了 ⇒ 取消这条会话上还没到点的「输入中」，
            #   免得"回复都出来了才冒出正在输入"（用户会觉得怪）。
            if not is_group:
                try:
                    self._typing_cancel_pending(str(target_id))
                    # ★ 关键：机器人一发声，客户端那边的「正在输入」就被清掉了
                    #   ⇒ 防抖时间戳也要一起清，否则用户下一条消息会被"防抖"挡住、
                    #     状态再也不显示（用户实测踩到）。
                    self._typing_sent_at.pop(str(target_id), None)
                except Exception:
                    pass
            ref = self._quote_ref_for(adapter, target_id, send_message_obj, is_group) \
                if self.quote_reply else None
            # ★★★ 这里必须把 markdown / keyboard 也提取出来放进 contextvar ——
            #   与 3.0 那条路径（`_patch_send_entry` 里的 wrapped）**保持一致**。
            #
            #   漏了这一步的后果（线上实测）：`api_send._send` 读不到 PENDING_MD
            #   ⇒ 不会走 `msg_type=2 + markdown.content`，
            #   而是把**原链**交给适配器 ⇒ 适配器 `_text_content` 不认识我们的
            #   自定义元素（`MarkdownText`）⇒ 拼出 `[Unsupported message element]`
            #   发给群 ⇒ 用户看到的就是那句占位文本（原本好好的 md 全没了）。
            #
            #   触发条件：**同一条消息里既有 `<reply>` 又有 `<markdown>`**
            #   （模型很喜欢这么写）—— 所以不是每次都出，属于"偶尔全坏"。
            md_text = kb = card = suggest = None
            try:
                if (self.markdown_enabled or self.keyboard_enabled
                        or self.card_enabled or self.suggest_enabled):
                    found_md, found_kb, found_card, found_sug, changed = \
                        split_outgoing_markers(send_message_obj)
                    if changed:
                        if self.markdown_enabled:
                            md_text = found_md
                        if self.keyboard_enabled:
                            kb = found_kb
                        if self.card_enabled:
                            card = found_card
                        if self.suggest_enabled:
                            suggest = found_sug
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 提取 markdown/keyboard 失败: %s", exc)

            md_token = PENDING_MD.set(md_text)
            kb_token = PENDING_KB.set(kb)
            card_token = PENDING_CARD.set(card)
            sug_token = PENDING_SUGGEST.set(suggest)
            # ★ 按钮策略声明（来自 <keyboard> 属性 / JSON kirai）：挂在元素上，
            #   这里转成 contextvar 传给 api_send（**不进载荷**）。
            _spec_token = PENDING_KB_SPEC.set(_kb_spec_of(send_message_obj))
            ref_token = QUOTE_REF.set(ref)
            try:
                # ★★★ 2026-10-10：**富媒体 + 键盘 ⇒ 自动拆成两条发送**
                #   官方只支持 markdown 消息带按钮，一条消息里"图/语音"与"按钮"
                #   抢同一个 msg_type ⇒ 必须拆开才能两者都正常：
                #     ① 媒体那条（不带键盘、不带 markdown）
                #     ② 正文 + 按钮那条（markdown 消息，由 api 层自动升格）
                #   两条都由**核心**发送 ⇒ msg_id/msg_seq 走核心自己的计数器递增，
                #   不会与真实回复或彼此撞重复（官方：同一 msg_id 最多 4 次被动回复）。
                _split = None
                if kb and self.keyboard_enabled:
                    try:
                        _split = _split_media_and_rest(send_message_obj)
                    except Exception as _exc:
                        _split = None
                        logger.debug("[QQBOT-BRIDGE] 拆媒体+键盘失败（按原样发）: %s", _exc)
                if _split is not None:
                    _media_chain, _rest_chain = _split
                    if not getattr(self, "_kb_split_logged", False):
                        self._kb_split_logged = True
                        logger.info(
                            "[QQBOT-BRIDGE] 本条同时有**富媒体与键盘** ⇒ 已自动拆成两条发送："
                            "① 图片/语音  ② 带按钮的 markdown 消息（正文+按钮）。"
                            "官方只支持 markdown 消息带按钮，拆开才能两者都正常")
                    _t1 = PENDING_MD.set(None)
                    _t2 = PENDING_KB.set(None)
                    _t3c = PENDING_CARD.set(None)
                    _t3s = PENDING_SUGGEST.set(None)
                    res_media = None
                    try:
                        res_media = await self._send_no_anchor(
                            adapter, target_id, is_group, original, _media_chain,
                            *args, **kwargs)
                    except Exception as _exc:
                        logger.warning(
                            "[QQBOT-BRIDGE] 拆分后**媒体那条**发送失败（%s: %s）——"
                            "继续发按钮那条（不重复、不丢消息）",
                            type(_exc).__name__, str(_exc)[:120])
                    finally:
                        PENDING_MD.reset(_t1)
                        PENDING_KB.reset(_t2)
                        try:
                            PENDING_CARD.reset(_t3c)
                            PENDING_SUGGEST.reset(_t3s)
                        except Exception:
                            pass
                    # 第二条：正文 + 按钮（不带引用，避免两条都挂同一条引用）
                    _t3 = QUOTE_REF.set(None)
                    try:
                        res_kb = await self._send_no_anchor(
                            adapter, target_id, is_group, original, _rest_chain,
                            *args, **kwargs)
                    finally:
                        QUOTE_REF.reset(_t3)
                    if res_kb is not None and bool(getattr(res_kb, "ok", True)):
                        return res_kb
                    if res_media is not None and bool(getattr(res_media, "ok", True)):
                        return res_media
                    return res_kb if res_kb is not None else res_media
                result = await self._send_no_anchor(
                    adapter, target_id, is_group, original, send_message_obj,
                    *args, **kwargs)
            finally:
                QUOTE_REF.reset(ref_token)
                PENDING_KB_SPEC.reset(_spec_token)   # 审计修复：这条路径原来漏了重置
                PENDING_KB.reset(kb_token)
                PENDING_MD.reset(md_token)
                try:
                    PENDING_CARD.reset(card_token)
                    PENDING_SUGGEST.reset(sug_token)
                except Exception:
                    pass
            if result is not None and bool(getattr(result, "ok", True)):
                return result
            err = str(getattr(result, "err", "") or "")
            # 被动 msg_id 已过期（官方 40034005「回复消息msg_id已过期」）：
            # 缓存的回复 id 已死，先清掉——否则之后每条消息都会先白失败一次。
            # 典型触发：跨会话合并路由来的轮（触发消息是合成控制消息，没有新鲜
            # msg_id，只能用到 5 分钟前的旧 id）。
            expired = "msg_id已过期" in err or "40034005" in err
            if expired:
                self._purge_dead_reply_id(adapter, str(target_id), is_group)
            if self.proactive_enabled and (
                "needs a received message" in err or expired
            ):
                logger.warning(
                    "[QQBOT-BRIDGE] 被动回复不可用（%s），改走主动消息兜底",
                    err[:80],
                )
                return await self._proactive_send(adapter, str(target_id), send_message_obj, is_group)
            return result

        # ★ 挂到**框架真正走的那个对象**上（3.0 = 能力对象，2.x = 适配器实例）——
        #   挂错对象的后果见本函数 docstring：3.0 上会变成一个静默的空操作。
        try:
            holder._send_message = _send_message
        except Exception as exc:  # 能力对象可能用 __slots__，兜一下但要让问题可见
            logger.warning("[QQBOT-BRIDGE] %s: 挂载 _send_message 补丁失败: %s", name, exc)
            return
        self._patched_sends[name] = original
        if self.send_at_mention:
            # @ 渲染补丁同样两代落点不同（2.x 在实例、3.0 在能力对象）——
            # 由 `_patch_text_content` 自己两处都找（它还要用 adapter.info 上报名字，
            # 所以这里仍传 adapter，不传 capability）。
            self._patch_text_content(adapter)

    @staticmethod
    def _purge_dead_reply_id(adapter, target_id: str, is_group: bool) -> None:
        """清掉已过期的被动回复 id（40034005 之后它就是死的，留着只会让后续
        每条消息都先白失败一次）。best-effort，结构对不上就跳过。"""
        try:
            reply_ids = getattr(
                adapter, "_group_reply_ids" if is_group else "_direct_reply_ids", None
            )
            if isinstance(reply_ids, dict) and reply_ids.pop(target_id, None):
                logger.info(
                    "[QQBOT-BRIDGE] 已清除过期的被动回复 id（%s %s）",
                    "群" if is_group else "私聊", target_id,
                )
        except Exception:
            pass

    def _patch_text_content(self, adapter) -> None:
        """Render outgoing ``At`` elements for the platform (KiraAI 2.x / 3.x).

        Two modes (``at_mode``):

        * ``native`` — emit the platform mention markup so the client shows a real,
          clickable @ (``at_markup_style`` picks legacy ``<@id>`` or the documented
          ``<qqbot-at-user id="…" />``).
        * ``text`` — degrade every mention to plain ``@nickname`` text. Some QQ
          clients render a group markdown message that contains a native mention
          twice (the body is painted once as plain text and once as rich text), so
          this mode is the opt-out that never triggers it.

        ``_text_content`` lives on the adapter in KiraAI 2.x but on the IM
        capability in 3.x. Patching only one of them silently disabled the whole
        feature on 3.x, which is why both holders are probed here.
        """
        holders: list = []
        try:
            cap = self._capability_of(adapter)
        except Exception:
            cap = None
        for holder in (cap, adapter):
            if holder is not None and all(holder is not seen for seen in holders):
                holders.append(holder)

        installed = 0
        for holder in holders:
            try:
                if self._install_text_content(holder):
                    installed += 1
            except Exception as exc:                       # noqa: BLE001
                logger.debug(
                    "[QQBOT-BRIDGE] 安装 _text_content 补丁失败（%s）: %s: %s",
                    type(holder).__name__, type(exc).__name__, exc,
                )
        if installed:
            self._text_originals[getattr(adapter.info, "name", "?")] = holders
        else:
            logger.warning(
                "[QQBOT-BRIDGE] %s: 未找到可挂载的 _text_content（3.x 应在能力对象上）——"
                " @ 渲染保持核心默认；请把本条日志反馈给插件作者",
                getattr(adapter.info, "name", "?"),
            )

    def _install_text_content(self, holder) -> bool:
        """Install the At renderer on one holder (idempotent)."""
        current = getattr(holder, "_text_content", None)
        if not callable(current):
            return False
        # Take over any wrapper left behind by a previous plugin instance.
        original = getattr(holder, "_qqbot_bridge_text_orig", None)
        if original is None:
            if getattr(current, "_kira_bridge_at", False):
                original = getattr(current, "_kira_bridge_orig", None) or current
                logger.warning(
                    "[QQBOT-BRIDGE] 检测到 %s 上已存在 @ 补丁层（多为热重载残留），已接管",
                    type(holder).__name__,
                )
            else:
                original = current
        if not callable(original):
            return False
        holder._qqbot_bridge_text_orig = original

        style = self.at_markup_style
        bridge = self

        def _text_content(send_message_obj):
            if bridge._effective_at_mode(send_message_obj) == "text":
                return original(bridge._render_plain_at(send_message_obj))
            return original(bridge._render_native_at(send_message_obj, style))

        _text_content._kira_bridge_at = True
        _text_content._kira_bridge_orig = original
        holder._text_content = _text_content
        return True

    def _effective_at_mode(self, send_message_obj) -> str:
        """Pick the At rendering mode for this message.

        ``reply_at_mode`` only overrides when the message is an explicit quote
        reply (the chain carries a ``Reply`` element); every other message keeps
        following the global ``at_mode``.
        """
        try:
            is_quote = any(isinstance(element, Reply) for element in send_message_obj)
        except Exception:
            is_quote = False
        return at_mode_for(is_quote, self.at_mode,
                           getattr(self, "reply_at_mode", "inherit"))

    def at_display_name(self, pid, fallback=None) -> str:
        """Best available display name for an openid (never raises)."""
        pid = str(pid or "")
        name = str(fallback or "").strip()
        if name and name != pid:
            return name
        try:
            if self.identities is not None:
                found = self.identities.lookup_any(pid)
                if isinstance(found, str) and found.strip():
                    return found.strip()
        except Exception:
            pass
        return "群友"

    def _render_plain_at(self, send_message_obj) -> list:
        """Replace At elements / raw markup with plain ``@name`` text."""
        out = []
        for element in send_message_obj:
            if isinstance(element, At):
                pid = str(getattr(element, "pid", "") or "")
                if pid == "all":
                    out.append(Text("@全体成员 "))
                else:
                    out.append(Text("@" + self.at_display_name(pid, getattr(element, "nickname", None)) + " "))
            elif isinstance(element, Text) and getattr(element, "text", ""):
                fixed, did = render_plain_at(element.text, self.at_display_name)
                if did:
                    if not self._llm_markup_logged:
                        self._llm_markup_logged = True
                        logger.info(
                            "[QQBOT-BRIDGE] 正文里的 @ 标记已降级为纯文本 @昵称"
                            "（at_mode=text：规避 QQ 客户端把含原生 @ 的 markdown 正文画两遍）"
                        )
                    out.append(Text(fixed))
                else:
                    out.append(element)
            else:
                out.append(element)
        return out

    def _render_native_at(self, send_message_obj, style: str) -> list:
        """Render At elements as platform mention markup (original behaviour)."""
        rewritten = []
        for element in send_message_obj:
            if isinstance(element, At):
                pid = str(getattr(element, "pid", "") or "")
                if pid and pid != "all" and pid.isalnum():
                    # Keep the trailing space the core's own At branch adds, so the
                    # rendered text is byte-for-byte what users had before.
                    rewritten.append(Text(at_user_markup(pid, style) + " "))
                elif pid == "all" and getattr(self, "at_all_markup", "auto") != "off":
                    # 官方 2026-10-26 起支持 <qqbot-at-everyone />（群文本/markdown，
                    # 需管理员、每群每天 1 次）；失败时 api 层会回退成纯文本 @全体成员。
                    rewritten.append(Text("<qqbot-at-everyone /> "))
                else:
                    name = getattr(element, "nickname", None) or pid or "全体成员"
                    rewritten.append(Text("@" + name))
            elif isinstance(element, Text) and getattr(element, "text", ""):
                # Model-written markup is a plain string: normalise it, otherwise it
                # reaches the group verbatim as a long tag.
                fixed, did = normalize_outgoing_markup(element.text, style)
                if did:
                    if not self._llm_markup_logged:
                        self._llm_markup_logged = True
                        logger.info(
                            "[QQBOT-BRIDGE] 正文里出现了模型自己写的 @ 标记 —— 已按 "
                            "at_markup_style=%s 归一化（这就是「@ 显示成一串文本」的常见来源）",
                            style,
                        )
                    rewritten.append(Text(fixed))
                else:
                    rewritten.append(element)
            else:
                rewritten.append(element)
        return rewritten

    def _patch_api_quote(self, adapter, name: str, client) -> None:
        """在 botpy 的发送接口上注入 message_reference。

        botpy 的 ``post_group_message``/``post_c2c_message`` 用 ``payload = locals()``
        组装请求体，所以只要多传一个 ``message_reference`` 关键字参数，它就会进 JSON —— 
        不用去复制一遍适配器的发送逻辑。
        """
        api = getattr(client, "api", None)
        if api is None:
            return
        # 原始方法表挂在 api 上：新实例可以**顶掉**旧实例留下的补丁层（热重载残留），
        # 否则一直是旧实例的包装在跑（它的配置/状态可能已经过时）。
        patched = self._api_patched.setdefault(name, [])
        originals = getattr(api, "_qqbot_bridge_api_orig", None)
        if originals is None:
            originals = {}
            try:
                api._qqbot_bridge_api_orig = originals
            except Exception:
                return
        for method_name, is_group in (("post_group_message", True), ("post_c2c_message", False)):
            current = getattr(api, method_name, None)
            if not callable(current):
                continue
            if getattr(current, "_kira_bridge_quote", False):
                orig = originals.get(method_name) or getattr(current, "_kira_bridge_orig", None) or current
            else:
                orig = current
            originals[method_name] = orig
            store = {}

            async def _patched(*args, _orig=orig, _is_group=is_group, _store=store, **kwargs):
                ref = QUOTE_REF.get()
                if ref and not kwargs.get("message_reference"):
                    kwargs["message_reference"] = {"message_id": ref}

                # ★ 纯文本（msg_type=0）**没有 @ 能力** —— 正文里带提到标签时必须走
                #   markdown（msg_type=2），否则客户端只会把标签原样显示成一串文本。
                #   依据：官方《文本交互》页 + bunqq-core 开发文档
                #   （"含 <qqbot-at-user id> 提及标签 → 强制 md（纯文本无 @ 能力）"）。
                md_text = None
                text = kwargs.get("content")
                if self.at_markdown and isinstance(text, str) and (
                    "<@" in text or "qqbot-at-user" in text
                ):
                    md_text = text
                    kwargs = dict(kwargs)
                    kwargs["msg_type"] = 2
                    kwargs["markdown"] = {"content": text}
                    kwargs["content"] = None
                    if not self._at_md_logged:
                        self._at_md_logged = True
                        logger.info(
                            "[QQBOT-BRIDGE] 正文含 @ 标记 → 本条改按 markdown 发送"
                            "（纯文本消息没有 @ 能力，会被显示成文本）"
                        )

                if md_text is None:
                    result = await _orig(*args, **kwargs)
                else:
                    try:
                        result = await _orig(*args, **kwargs)
                    except Exception as md_exc:
                        # markdown 发不出去（例如未获原生 MD 权限）⇒ 退回纯文本，
                        # 但必须剥掉标记，否则又会把标签原样发出去
                        fallback = dict(kwargs)
                        fallback["msg_type"] = 0
                        fallback["markdown"] = None
                        fallback["content"] = strip_at_markup(md_text)
                        if not self._at_md_fallback_logged:
                            self._at_md_fallback_logged = True
                            logger.warning(
                                "[QQBOT-BRIDGE] markdown 发送失败（%s: %s），已退回纯文本并剥掉 @ 标记 —— "
                                "若群里看到的就是这种情况，说明该机器人没有 markdown 消息权限",
                                type(md_exc).__name__, md_exc,
                            )
                        result = await _orig(*args, **fallback)
                try:
                    sent_ref = extract_sent_ref_idx(result)
                    if sent_ref:
                        # 记住"机器人自己发的这条"的 ref_idx，以后才能引用它
                        target = kwargs.get("group_openid") if _is_group else kwargs.get("openid")
                        if target:
                            sent_id = result.get("id") if isinstance(result, dict) else None
                            if sent_id:
                                display = adapter._display_message_id(str(sent_id))
                                sid = f"{adapter.info.name}:{'gm' if _is_group else 'dm'}:{target}"
                                _store.setdefault("adapter", adapter)
                                self._remember_ref(adapter, sid, display, sent_ref)
                except Exception as exc:
                    logger.debug("[QQBOT-BRIDGE] 记录已发送消息的 ref_idx 失败: %s", exc)
                return result

            _patched._kira_bridge_quote = True
            _patched._kira_bridge_orig = orig
            setattr(api, method_name, _patched)
            patched.append((api, method_name, orig))
    async def _proactive_post(self, client: Any, is_group: bool, target_id: str,
                              payload: dict) -> Any:
        """主动消息发送：payload 含 botpy 不认识的字段（card/suggest_prompt/is_wakeup）
        时用 HTTP 直发（botpy 1.2.x 的 post_*_message 是显式参数，传了会 TypeError）。"""
        extra = any(k in payload for k in ("card", "suggest_prompt", "is_wakeup"))
        if extra:
            api = getattr(client, "api", None) if client is not None else None
            http = getattr(api, "_http", None) if api is not None else None
            if http is not None:
                from botpy.http import Route
                if is_group:
                    route = Route("POST", "/v2/groups/{group_openid}/messages",
                                  group_openid=target_id)
                    body = {"group_openid": str(target_id), **payload}
                else:
                    route = Route("POST", "/v2/users/{openid}/messages", openid=target_id)
                    body = {"openid": str(target_id), **payload}
                return await http.request(route, json=body)
        if is_group:
            return await client.api.post_group_message(group_openid=target_id, **payload)
        return await client.api.post_c2c_message(openid=target_id, **payload)

    async def _proactive_send(self, adapter, target_id, send_message_obj, is_group):
        client = adapter.get_client()
        if client is None:
            return KiraIMSentResult(ok=False, err="QQ official bot is not connected")

        today = time.strftime("%Y-%m-%d")
        if today != self._proactive_day:
            self._proactive_day = today
            self._proactive_count = 0
        now = time.time()
        if self.proactive_min_interval > 0 and \
                now - self._last_proactive.get(target_id, 0.0) < self.proactive_min_interval:
            return KiraIMSentResult(ok=False, err="proactive throttled by qqbot bridge")

        # ★ 把消息链转成文本的方法，**两版位置不同**：
        #   * 2.x：在**适配器实例**上（`adapter._text_content`）；
        #   * 3.0：搬到了**能力对象**上（`QQOfficialIMCapability._text_content`，
        #          见 im.py:186），适配器实例上**没有**这个方法。
        #   ⇒ 只查 adapter 的话，3.0 上会取不到 ⇒ content 为空 ⇒
        #     被误判成"消息形状不支持" ⇒ **主动兜底在 3.0 上整个失效**。
        #     （实测：返回 err='qqbot bridge cannot send this message shape'）
        #
        # ★★★ 但**不能直接把原链丢给 `_text_content`**（v1.4.5 修的真回归）：
        #   它**不认识我们的自定义元素**（`MarkdownText` / `KeyboardMarker`），
        #   遇到不认识的就填 `"[Unsupported message element]"` —— 那句占位文本
        #   会被当成正文**真的发到群里**（用户实测：md 全没了，只剩这一句）。
        #   ⇒ 必须先提取 markdown / keyboard，与其它发送路径（2.x `_patch_send_path`、
        #     3.0 `_patch_send_entry`、api 层）**完全一致**。
        text_content = self._adapter_attr(adapter, "_text_content")
        md_text = kb = card = suggest = None
        if (self.markdown_enabled or self.keyboard_enabled
                or self.card_enabled or self.suggest_enabled):
            try:
                found_md, found_kb, found_card, found_sug, changed = \
                    split_outgoing_markers(send_message_obj)
                if changed:
                    if self.markdown_enabled:
                        md_text = found_md
                    if self.keyboard_enabled:
                        kb = found_kb
                    if self.card_enabled:
                        card = found_card
                    if self.suggest_enabled:
                        suggest = found_sug
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 主动兜底：提取 markdown/keyboard 失败: %s", exc)

        if md_text is not None:
            # 有 markdown ⇒ 正文走 markdown，纯文本部分留空（与 api 层同语义）
            content = ""
        else:
            content = text_content(send_message_obj) if callable(text_content) else ""
        media_elements = []
        if not md_text:
            media_elements = [e for e in send_message_obj
                              if isinstance(e, (File, Image))]
        if len(media_elements) > 1 or (not content and not md_text and not media_elements):
            return KiraIMSentResult(ok=False, err="qqbot bridge cannot send this message shape")

        media = None
        if media_elements:
            upload_file = self._adapter_attr(adapter, "_upload_file")
            media_payload = self._adapter_attr(adapter, "_media_payload")
            if not callable(upload_file) or not callable(media_payload):
                return KiraIMSentResult(ok=False, err="qqbot bridge cannot upload media on this core version")
            try:
                upload = await upload_file(target_id, media_elements[0], is_group)
                media = media_payload(upload)
            except Exception as exc:
                return KiraIMSentResult(ok=False, err="proactive media upload failed: %s" % exc)
            if not media:
                return KiraIMSentResult(ok=False, err="proactive media upload returned no file_info")

        payload = {"msg_type": 7 if media else 0, "content": content or None, "msg_seq": 1}
        if media:
            payload["media"] = media
        if isinstance(card, dict) and card.get("content"):
            payload = {"msg_type": 8, "card": card, "msg_seq": 1}
            content = None
            md_text = None
        elif suggest and not is_group and not media:
            try:
                clean = [str(x).strip() for x in suggest if str(x).strip()][:3]
                clean = [x for x in clean if len(x) <= 20]
                if clean:
                    payload["suggest_prompt"] = [{"text": x} for x in clean]
            except Exception:
                pass
        _wake_used = False
        if (not is_group and not media and not card
                and self._wakeup_eligible(str(target_id))):
            payload["is_wakeup"] = True
            _wake_used = True
        # 主动通道同样遵守「纯文本没有 @ 能力」：正文带 @ 标记时改按 markdown 发，
        # 失败（无原生 MD 权限）退回剥掉标记的纯文本 —— 与被动路径（v1.1.9）同一语义
        #
        # ★ md_text 优先于"正文里含 @"的判断：前者是模型显式写了 `<markdown>`，
        #   后者只是正文里恰好有 @ 标记。两者都走 markdown，但显式优先级更高。
        if not media and md_text is not None:
            # ★ 与 api 层补丁同源：md 里的本地图片换成公网地址（结构不动）
            try:
                from md_media import fix_markdown_images
                md_text = await fix_markdown_images(
                    md_text, client=client, target_id=str(target_id),
                    is_group=is_group, logger=logger)
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 主动兜底 md 图片处理失败（原样发送）: %s", exc)
            payload["msg_type"] = 2
            payload["markdown"] = {"content": md_text}
            payload["content"] = None
            if kb:
                payload["keyboard"] = kb
        elif not media and self.at_markdown and isinstance(content, str) and (
            "<@" in content or "qqbot-at-user" in content
        ):
            md_text = content
            payload["msg_type"] = 2
            payload["markdown"] = {"content": content}
            payload["content"] = None
        try:
            result = await self._proactive_post(client, is_group, target_id, payload)
        except Exception as exc:
            try:
                if is_group and is_mute_error(exc):
                    self.mute.note_failure(
                        str(getattr(getattr(adapter, "info", None), "name", "") or ""),
                        str(target_id))
            except Exception:
                pass
            # 超时/连接中断等"不确定失败"**不重试**（消息可能已发出 ⇒ 重试会重复）
            _exc_text = str(exc)
            _timeout_like = (
                "Timeout" in type(exc).__name__
                or "timeout" in _exc_text.lower()
                or "timed out" in _exc_text.lower()
            )
            if payload.get("is_wakeup") and not _timeout_like:
                # 互动召回被拒 → 去掉 is_wakeup 重试一次（退回普通主动消息）
                try:
                    payload.pop("is_wakeup", None)
                    _wake_used = False
                    result = await self._proactive_post(client, is_group, target_id, payload)
                    exc = None
                except Exception as exc3:
                    exc = exc3
            if exc is None:
                pass
            elif isinstance(payload.get("card"), dict) and (
                    "转存失败" in _exc_text
                    or any(c in _exc_text for c in (
                        "304061", "22006", "340069", "304004", "50035007", "40034004"))):
                # 主动卡片被拒/图片转存失败 → 退回纯文本（标题+描述+链接），不丢消息
                try:
                    cc = (payload.get("card") or {}).get("content") or {}
                    txt = "\n".join(str(x) for x in (
                        cc.get("title"), cc.get("description"), cc.get("url")) if x)
                    payload = {"msg_type": 0, "content": txt or "[card]", "msg_seq": 1}
                    result = await self._proactive_post(client, is_group, target_id, payload)
                    logger.warning(
                        "[QQBOT-BRIDGE] 主动图文卡片发送失败（%s），已退回纯文本+链接", _exc_text[:120])
                except Exception as exc2:
                    logger.warning("[QQBOT-BRIDGE] 主动消息发送失败: %s", exc2)
                    return KiraIMSentResult(ok=False, err="proactive send failed: %s" % exc2)
            elif md_text is not None and (
                    looks_like_md_reject(exc)
                    or "qqbot-at-everyone" in str(md_text)):
                try:
                    payload = {"msg_type": 0, "content": strip_at_markup(md_text), "msg_seq": 1}
                    result = await self._proactive_post(client, is_group, target_id, payload)
                    logger.warning(
                        "[QQBOT-BRIDGE] 主动 markdown 发送失败（%s），已退回纯文本并剥掉 @ 标记", exc
                    )
                except Exception as exc2:
                    logger.warning("[QQBOT-BRIDGE] 主动消息发送失败: %s", exc2)
                    return KiraIMSentResult(ok=False, err="proactive send failed: %s" % exc2)
            else:
                logger.warning("[QQBOT-BRIDGE] 主动消息发送失败: %s", exc)
                return KiraIMSentResult(ok=False, err="proactive send failed: %s" % exc)

        self._last_proactive[target_id] = now
        self._proactive_count += 1
        try:
            self.mute.note_success(
                str(getattr(getattr(adapter, "info", None), "name", "") or ""),
                str(target_id))
        except Exception:
            pass
        if _wake_used:
            self._mark_wakeup_used(str(target_id))
        # ★ `_result_message_id` 在 3.0 上也在能力对象上 ⇒ 用统一解析器
        result_id = self._adapter_attr(adapter, "_result_message_id")
        message_id = result_id(result) if callable(result_id) else None
        # ★★★ 关键：返回值必须是**展示态 id**，与适配器正常路径保持一致。
        #
        #   框架 `_add_message_ids` 把这里的 `message_id` **原样贴到 `<msg>` 上**
        #   给模型看；适配器正常路径返回的是 `display_message_id`（`qqo-xxxx`），
        #   而 `result["id"]` 是**原始长 id** —— 两者混用会让模型上下文里的
        #   id 形态前后不一（模型照着历史引用时就会对不上）。
        #
        #   `_remember_reply_id(真实id)` 的语义正是「登记并**返回展示态 id**」
        #   ⇒ 必须用它的**返回值**，不能只调不管（这是 v1.4.0 我引入的 bug：
        #     只调了没接返回值 ⇒ 返回了原始长 id 甚至丢失 id）。
        remember = self._adapter_attr(adapter, "_remember_reply_id")
        display_id = None
        if message_id and callable(remember):
            try:
                display_id = remember(bool(is_group), str(target_id), message_id)
            except Exception as exc:
                logger.debug("[QQBOT-BRIDGE] 登记主动消息 id 失败（忽略）: %s", exc)
        # ★ The normal send path stores ext_info.ref_idx so a later quote of this
        #   message can wake the bot; the proactive path must do the same.
        try:
            sent_ref = extract_sent_ref_idx(result)
            if message_id:
                table = getattr(adapter, "_qqbot_bridge_sent_ids", None)
                if not isinstance(table, dict):
                    table = OrderedDict()
                    adapter._qqbot_bridge_sent_ids = table
                table[(bool(is_group), str(target_id), str(message_id))] = True
                while len(table) > 1024:
                    table.popitem(last=False)
            refs = self._adapter_attr(adapter, "_message_references")
            if isinstance(refs, dict) and sent_ref and message_id:
                refs[(bool(is_group), str(target_id), message_id)] = sent_ref
            index = self._adapter_attr(adapter, "_reference_message_ids")
            if isinstance(index, dict) and sent_ref and message_id:
                index[(bool(is_group), str(target_id), sent_ref)] = message_id
        except Exception as exc:
            logger.debug("[QQBOT-BRIDGE] 记录主动消息 ref_idx 失败（忽略）: %s", exc)
        logger.info("[QQBOT-BRIDGE] 主动消息已发送（今日第 %d 条）", self._proactive_count)
        return KiraIMSentResult(message_id=display_id or message_id)

# --------------------------------------------------------------------------- #
# 标签：<markdown> / <keyboard>
#
# 靠核心的 TagSet 机制进提示词（两版一致）：
#   message_manager 在 ON_LLM_REQUEST 阶段 new TagSet() → 逐个 handler 传下去 →
#   tag_set.to_prompt() 拼进 format 提示词的 message_types 段。
# 标签的父级都是 "msg"（与 <text> 同级），所以模型写
#   <msg><markdown>## 标题</markdown><keyboard>{...}</keyboard></msg>
# 即可。真正的渲染由 api 层补丁（api_send）按 msg_type=2 + keyboard 发送。
# --------------------------------------------------------------------------- #
class _BridgeTag(BaseTag):
    """描述文案由插件按配置动态给的标签基类。"""

    def __init__(self, ctx=None, description: str = ""):
        super().__init__(ctx=ctx)
        if description:
            self.description = description

    def _make(self, element):
        return element


class MarkdownTag(_BridgeTag):
    name = "markdown"
    description = MARKDOWN_TAG_DESCRIPTION

    async def handle(self, value: str, **kwargs):
        text = (value or "").strip()
        if not text:
            return []
        out = [MarkdownText(text)]
        # v1.7.0：<markdown suggest="A|B|C"> 附带单聊建议回复（原 <suggest> 标签并入）
        try:
            if isinstance(kwargs, dict) and kwargs.get("suggest"):
                items = validate_suggest(str(kwargs.get("suggest") or ""), kwargs or {})
                if items:
                    out.append(SuggestMarker(items))
        except Exception:
            pass
        return out


class KeyboardTag(_BridgeTag):
    name = "keyboard"
    description = KEYBOARD_TAG_DESCRIPTION

    async def handle(self, value: str, **kwargs):
        _stats: dict = {}
        # ★ v1.6.32：策略声明（标签属性 + JSON 里的 kirai）在这里被**剥离**，
        #   藏进载荷的私有键 `__kirai__` 里，随消息走到发送层再取出登记。
        #   平台永远看不到它（发送层会 pop 掉 + 深度清理兜底）。
        _spec: dict = {}
        try:
            payload = validate_keyboard(value or "", stats=_stats)
            payload, _spec = button_policy.split_keyboard_declaration(payload, kwargs or {})
        except Exception as exc:
            logger.warning("[QQBOT-BRIDGE] <keyboard> 内容不合法，已丢弃：%s", exc)
            return []
        # ★ 策略**不进载荷**（载荷必须只有官方字段，任何路径拿到的都得干净）：
        #   挂在 KeyboardMarker 元素上，由发送侧通过 contextvar 取用。
        _marker = KeyboardMarker(payload)
        if _spec:
            try:
                _btn_ids = [str(b.get("id") or "")
                            for r in ((payload.get("content") or {}).get("rows") or [])
                            for b in (r.get("buttons") or []) if isinstance(r, dict)]
                _spec["button_ids"] = [b for b in _btn_ids if b]
                _marker.kirai_spec = _spec
            except Exception:
                pass
        # ★ 2026-10-10：官方 style 只有 0/1/3/4；其它值可能被平台按 305007 拒或按默认渲染。
        #   我们**不改**模型给的值（避免"插件改坏"），只提示一次。
        if _stats.get("bad_style") and not getattr(self, "_kb_style_warned", False):
            self._kb_style_warned = True
            logger.warning(
                "[QQBOT-BRIDGE] 本条键盘有 %d 个按钮的 render_data.style 不是官方值"
                "（官方只有 0 灰线框 / 1 蓝线框 / 3 白底红字 / 4 蓝底白字）——"
                "已原样发送；若客户端显示异常，检查模型给的样式值",
                _stats["bad_style"])
        return [_marker]


class CardTag(_BridgeTag):
    name = "card"
    description = CARD_TAG_DESCRIPTION

    async def handle(self, value: str, **kwargs):
        card = validate_card(value or "", kwargs or {})
        if not card:
            return []
        return [CardMarker(card)]


# --------------------------------------------------------------------------- #
# 插件钩子注册
#
# ⚠⚠ 这里有一个**必须遵守的硬约束**（核心 `plugin_registry.py` 的
#    `_register_plugin_hooks_for` 决定的）：
#
#        if plugin_instance is not None and hasattr(plugin_instance, bound_handler.__name__):
#            bound_handler = getattr(plugin_instance, bound_handler.__name__)
#
#    框架**只按函数 `__name__` 去插件实例上找同名属性**来绑定 self。
#    因此「注册用的函数名」必须与「绑到类上的属性名」**完全一致** ——
#    否则框架会注册一个**未绑定的裸函数**，调用时 self 错位（self 变成 event、
#    event 变成 request…），每次都抛异常并被 `exec_handler` 吞掉 ——
#    表现就是**工具与标签永远注入不进去**，而日志里只有一行 traceback。
#    （这个坑本次复审实测踩到：函数名 `_hook_llm_request` vs 属性名 `on_llm_request`。）
#
#    另外：装饰器 `on.llm_request` 靠 `inspect.getmodule(func)` 的模块名查
#    `_module_to_plugin` 映射来判定插件归属，模块级函数能正确定位到本插件。
# --------------------------------------------------------------------------- #
async def on_llm_request(self, event, request, tag_set, *_, **__):
    # ★ 顺手学昵称（3.0 上桥接不接管消息事件，这里是唯一能看到"谁来消息了"的地方）
    try:
        self._learn_peer_from_event(event)
    except Exception:
        pass
    # ★ 按本轮触发消息标记/清除"戳一戳轮次"（决定回复要不要挂引用锚点）
    try:
        self._mark_turn_poke(event)
    except Exception:
        pass
    """ON_LLM_REQUEST：注入 L1 工具 + markdown/keyboard 标签 + 3.0 增量。

    注意：函数名 `on_llm_request` **必须**与下面绑到类上的属性名一致（见上方说明）。
    """
    try:
        self.inject_tools_and_tags(event, request, tag_set)
    except Exception as exc:
        logger.debug("[QQBOT-BRIDGE] 注入失败（忽略）: %s: %s", type(exc).__name__, exc)


on.llm_request(priority=Priority.MEDIUM)(on_llm_request)
QQOfficialGroupBridge.on_llm_request = on_llm_request


# --------------------------------------------------------------------------- #
# 昵称学习（3.0 主线）：`on_im_message` 每条 IM 消息都会跑（核心 receive 阶段
# `await handler.exec_handler(event)`），比 on_llm_request 覆盖更全 ——
# 连"没吵醒 bot"的消息也能学到。★ 只读事件、只写我们自己的通讯录：
#   绝不修改 event、绝不设置 event.is_stopped（否则会把消息吃掉 ⇒ 与核心冲突）。
# --------------------------------------------------------------------------- #
async def on_im_message(self, event, *_, **__):
    try:
        self._learn_peer_from_event(event)
    except Exception:
        pass


try:
    on.im_message(priority=Priority.LOW)(on_im_message)
    QQOfficialGroupBridge.on_im_message = on_im_message
except Exception:                     # 2.x 没这个钩子 ⇒ 用 on_llm_request + 事件接管学习
    pass
