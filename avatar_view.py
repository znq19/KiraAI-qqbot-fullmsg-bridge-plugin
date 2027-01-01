"""用户头像 → 视觉描述（VLM），带两级缓存（与 QQ增强2 同款思路）。

* L1：进程内 URL→(desc, ts)（默认 60 秒，可配）；
* L2：框架 ``ctx.image_desc_cache``（按图片内容 MD5 落库，换头像自动失效）；
* VLM：``ctx.provider_mgr.get_default_vlm()`` + ``core.utils.common_utils.desc_img``。

任何一步失败都不抛异常：返回 (desc="", reason="…")，调用方只展示 URL 与原因。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
import time
from collections import OrderedDict

try:
    from core.logging_manager import get_logger

    logger = get_logger("qqbot_bridge.avatar", "cyan")
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger("qqbot_bridge.avatar")

_L1: "OrderedDict[str, tuple[str, float]]" = OrderedDict()
_L1_MAX = 128
_WARNED: "OrderedDict[str, float]" = OrderedDict()
DOWNLOAD_TIMEOUT = 10.0


def clear_l1_cache() -> None:
    _L1.clear()
    _WARNED.clear()


def _warn_once(reason: str) -> None:
    if reason in _WARNED:
        return
    _WARNED[reason] = time.time()
    while len(_WARNED) > 64:
        _WARNED.popitem(last=False)
    logger.warning("[QQBOT-BRIDGE] 头像识别失败: %s", reason)


def _l1_get(url: str, ttl: float) -> str:
    if ttl <= 0:
        return ""
    item = _L1.get(url)
    if not item:
        return ""
    desc, ts = item
    if time.time() - ts >= ttl:
        _L1.pop(url, None)
        return ""
    _L1.move_to_end(url)
    return desc


def _l1_put(url: str, desc: str, ttl: float) -> None:
    if ttl <= 0 or not desc:
        return
    _L1[url] = (desc, time.time())
    _L1.move_to_end(url)
    while len(_L1) > _L1_MAX:
        _L1.popitem(last=False)


def _avatar_candidates(url: str) -> list:
    out = [url]
    m = re.match(r"^(https?)://q([1-4])\.qlogo\.cn/(.*)$", url)
    if m:
        scheme, cur, rest = m.group(1), m.group(2), m.group(3)
        for idx in "1234":
            if idx != cur:
                out.append(f"{scheme}://q{idx}.qlogo.cn/{rest}")
    return out


async def _download(url: str) -> bytes:
    import aiohttp

    last_exc = None
    for cand in _avatar_candidates(url):
        for attempt in range(2):
            try:
                timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
                async with aiohttp.ClientSession(timeout=timeout) as sess:
                    async with sess.get(cand) as resp:
                        if resp.status >= 300:
                            raise RuntimeError(f"HTTP {resp.status}")
                        data = await resp.read()
                if data:
                    return data
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                await asyncio.sleep(0.2)
    raise RuntimeError(f"下载失败（{type(last_exc).__name__}: {last_exc}）")


def _framework_cache(ctx):
    cache = getattr(ctx, "image_desc_cache", None) if ctx is not None else None
    if cache is None or not hasattr(cache, "get") or not hasattr(cache, "set"):
        return None
    return cache


async def describe_avatar_ex(url: str, *, ctx=None, prompt: str = "",
                             timeout: float = 20.0, ttl: float = 60.0,
                             max_len: int = 300) -> tuple[str, str]:
    """下载头像并用 VLM 生成描述。返回 (描述, 失败原因)。"""
    url = str(url or "").strip()
    if not url:
        return "", "头像 URL 为空"
    cached = _l1_get(url, ttl)
    if cached:
        return cached, ""

    if ctx is None:
        return "", "缺少插件上下文"
    try:
        vlm = ctx.provider_mgr.get_default_vlm()
    except Exception as exc:  # noqa: BLE001
        reason = f"未配置默认视觉模型（models.default_vlm：{type(exc).__name__}）"
        _warn_once(reason)
        return "", reason
    if vlm is None:
        reason = "未配置默认视觉模型（models.default_vlm 为空）"
        _warn_once(reason)
        return "", reason

    try:
        data = await _download(url)
    except Exception as exc:  # noqa: BLE001
        reason = f"头像下载失败（{exc}）"
        _warn_once(reason)
        return "", reason

    md5 = hashlib.md5(data).hexdigest()
    fw_cache = _framework_cache(ctx) if ttl > 0 else None
    if fw_cache is not None:
        try:
            desc = await fw_cache.get(md5)
            if desc:
                desc = str(desc).strip()
                _l1_put(url, desc, ttl)
                return desc, ""
        except Exception as exc:  # noqa: BLE001
            logger.debug("[QQBOT-BRIDGE] 读 ImageDescCache 失败: %s", exc)

    path = ""
    try:
        fd, path = tempfile.mkstemp(prefix="qqbot_avatar_", suffix=".img")
        os.close(fd)
        await asyncio.to_thread(_write_bytes, path, data)
        try:
            from core.chat.message_elements import Image as _Image
        except Exception as exc:  # noqa: BLE001
            return "", f"框架缺少 Image 元素（{type(exc).__name__}）"
        try:
            from core.utils.common_utils import desc_img as _desc_img
        except Exception:
            _desc_img = None
        if _desc_img is None:
            return "", "框架缺少 desc_img（core.utils.common_utils 不兼容）"
        img = _Image(path)
        lang = None
        try:
            if hasattr(ctx, "get_lang"):
                lang = ctx.get_lang()
        except Exception:
            lang = None
        custom_prompt = (prompt or "").strip() or None
        try:
            desc = await asyncio.wait_for(
                _desc_img(client=vlm, image=img, prompt=custom_prompt, lang=lang),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            reason = f"识别超时（>{timeout:g}s）"
            _warn_once(reason)
            return "", reason
        except Exception as exc:  # noqa: BLE001
            reason = f"识别失败（{type(exc).__name__}: {exc}）"
            _warn_once(reason)
            return "", reason
        desc = str(desc or "").strip()
        if not desc:
            reason = "模型返回空描述"
            _warn_once(reason)
            return "", reason
        if max_len and len(desc) > max_len:
            desc = desc[:max_len] + "…"
        if ttl > 0:
            _l1_put(url, desc, ttl)
            if fw_cache is not None:
                try:
                    await fw_cache.set(md5, desc)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[QQBOT-BRIDGE] 写 ImageDescCache 失败: %s", exc)
        return desc, ""
    finally:
        if path:
            try:
                os.unlink(path)
            except Exception:
                pass


def _write_bytes(path: str, data: bytes) -> None:
    with open(path, "wb") as fh:
        fh.write(data)


async def describe_avatar(url: str, **kwargs) -> str:
    desc, _reason = await describe_avatar_ex(url, **kwargs)
    return desc
