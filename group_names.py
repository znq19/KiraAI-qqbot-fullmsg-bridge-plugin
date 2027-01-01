"""群名缓存（两版核心通用，自动维护、不阻塞、失败自动降级）。

背景（必须诚实说明）
------------------
`GET /v2/groups/{group_openid}/info` 是**白名单（内邀）接口**：非白名单机器人调用返回
`11253 应用无接口访问权限`。三方独立实现（gd-goqbot / qq-official-bot / AstrBot）口径一致，
官方文档那一页虽没写"内邀"，但错误码表写了。

所以这里的设计是 **"试一次 + 自动降级"**：

* 成功 → 记住中文群名，写 `groups.json`，WebUI 会话标题随之变成中文；
* 失败（`11253`）→ **保持 openid**（= 核心原生行为），只打**一次** INFO，之后不再骚扰；
* 用户**不需要做任何事**；哪天平台把该机器人加白，无需改代码就自动生效。

不阻塞的三条铁律
--------------
1. 消息路径上**绝不发 HTTP**：`lookup()` 只读内存字典；
2. 拉取一律 `asyncio.create_task` 丢后台，且有超时；
3. 落盘走 `asyncio.to_thread`，且只在"脏了"的时候写。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import OrderedDict
from typing import Any, Optional

#: 接口频率限制 30 QPS（2026-12 文档）—— 本地串行，避免并发拉同一个群
_FETCH_TIMEOUT = 8.0

#: 官方群名接口限 **30 QPS**（2026-12 文档）。这里做**本地串行 + 间隔**：
#: 同一时间只允许 1 个请求在飞，且每个之间至少间隔 `_MIN_GAP` 秒（≈ 20/s 上限内）。
#: 目的：即使上层一次排队几十个群（如刚装插件时补拉），也只是"慢慢拉完"，
#: 绝不会撞平台限流被整分钟拒绝。
_MIN_GAP = 0.05
_DEFAULT_MAX = 2000


class _NullSem:
    """信号量兜底：拿不到 asyncio.Semaphore 时不加锁（退化为原行为）。"""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _NoopLogger:
    def debug(self, *a, **k):
        pass

    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass


class GroupInfoCache:
    """``(adapter, group_openid) -> 群名`` 的有界缓存 + 后台拉取。"""

    def __init__(self, path: Optional[str] = None, max_entries: int = _DEFAULT_MAX,
                 ttl: float = 0.0, fail_retry: float = 0.0):
        self.path = path
        self.max_entries = int(max_entries)
        #: 回访 TTL（秒）：超过后仍显示旧名字（不丢），但下次消息会**后台刷新一次**。
        #: 0 = 永不刷新（只在首次/入群事件时拉一次）。
        self.ttl = float(ttl)
        #: 拉取失败（如 11253）后多久允许再试；0 = 永不再试。
        #: 主程序默认与 ttl 同值（一天试一次，白名单开通后能自动恢复）。
        self.fail_retry = float(fail_retry)
        self._failed_at: dict = {}
        self._names: "OrderedDict[str, tuple]" = OrderedDict()   # key -> (name, ts)
        self._pending: set = set()
        #: 串行门闸（惰性创建：构造时可能还没事件循环）
        self._fetch_sem = None
        self._failed: set = set()
        #: 改名记录：(adapter, gid) -> (旧名, 新名, ts)（会话标题同步用；有界）
        self._renames: "OrderedDict[tuple, tuple]" = OrderedDict()
        self._dirty = False
        #: 「有新群名学到」的信号：由 `_tick` 消费，用来重跑"会话标题回填"
        #: （否则 `_backfilled` 的"只跑一次"闸会让新名字永远进不了 WebUI 会话名）
        self._title_dirty = False
        self._notified = False
        self._ok_logged = False
        if path:
            self.load()

    # ------------------------------------------------------------------ #
    # 只读查询（消息路径上唯一会被调用的方法）
    # ------------------------------------------------------------------ #
    @staticmethod
    def _key(adapter: str, group_id: str) -> str:
        return f"{adapter}|{group_id}"

    def lookup(self, adapter: str, group_id: str) -> Optional[str]:
        """取缓存里的群名；没有就返回 None（调用方保持 openid）。

        ★ 过期的名字**仍然返回**（显示上一次知道的真名，不退回 openid）；
        是否该后台刷新由 `is_stale()` 判断 —— 刷新失败也不会把名字弄丢。
        """
        item = self._names.get(self._key(adapter, group_id))
        if item is None:
            return None
        name, _ts = item
        self._names.move_to_end(self._key(adapter, group_id))
        return name

    def is_pending(self, adapter: str, group_id: str) -> bool:
        """该群是否已经有一个在排队/进行中的拉取任务（补拉去重/公平排队用）。"""
        return self._key(adapter, group_id) in self._pending

    def last_updated(self, adapter: str, group_id: str) -> float:
        """上次写入/刷新时间戳（没有记录返回 0.0）——补拉排队用它做公平排序。"""
        item = self._names.get(self._key(adapter, group_id))
        try:
            return float(item[1]) if item else 0.0
        except Exception:
            return 0.0

    def is_stale(self, adapter: str, group_id: str) -> bool:
        """缓存里的群名是否超过 TTL（需要后台刷新一次）。没有缓存返回 False。"""
        if self.ttl <= 0:
            return False
        item = self._names.get(self._key(adapter, group_id))
        if item is None:
            return False
        try:
            return (time.time() - float(item[1])) > self.ttl
        except Exception:
            return False

    # ------------------------------------------------------------------ #
    # 写入 / 拉取
    # ------------------------------------------------------------------ #
    def remember(self, adapter: str, group_id: str, name: Any) -> None:
        if not group_id or not isinstance(name, str) or not name.strip():
            return
        key = self._key(adapter, group_id)
        clean = name.strip()
        prev = self._names.get(key)
        if prev is not None and prev[0] == clean:
            # ★ 同名刷新也要更新时间戳（TTL 判断用），但不置脏/不回填标题
            #   —— 否则 1 分钟 TTL 下每次刷新都被当成"没变"，永远 stale ⇒ 每次巡检重复刷。
            self._names[key] = (clean, time.time())
            self._names.move_to_end(key)
            return
        if prev is not None and prev[0]:
            try:
                self._renames[(str(adapter), str(group_id))] = (prev[0], clean, time.time())
                while len(self._renames) > 200:
                    self._renames.popitem(last=False)
            except Exception:
                pass
        self._names[key] = (clean, time.time())
        self._names.move_to_end(key)
        self._title_dirty = True          # ★ 有新名字 ⇒ 让巡检回填一次会话标题
        while len(self._names) > self.max_entries:
            self._names.popitem(last=False)
        self._dirty = True

    def consume_renames(self) -> list:
        """取出并清空群改名记录：[(adapter, gid, 旧名, 新名), ...]（会话标题同步用）。"""
        out = []
        try:
            for (adapter, gid), (old, new, _ts) in list(self._renames.items()):
                out.append((adapter, gid, old, new))
            self._renames.clear()
        except Exception:
            pass
        return out

    def consume_title_dirty(self) -> bool:
        """有新的群名学到吗？（读一次即清 —— 供巡检决定要不要回填会话标题）"""
        if not self._title_dirty:
            return False
        self._title_dirty = False
        return True

    def mark_failed(self, adapter: str, group_id: str) -> None:
        """标记该群拉取失败（白名单限制）—— 之后不再重试，避免无谓调用。

        若配置了 `fail_retry`（>0），到期后会允许再试一次（白名单后来开通能自动恢复）。
        """
        key = self._key(adapter, group_id)
        self._failed.add(key)
        self._failed_at[key] = time.time()

    def has_failed(self, adapter: str, group_id: str) -> bool:
        key = self._key(adapter, group_id)
        if key not in self._failed:
            return False
        if self.fail_retry > 0:
            ts = float(self._failed_at.get(key) or 0.0)
            if ts and (time.time() - ts) > self.fail_retry:
                self._failed.discard(key)
                self._failed_at.pop(key, None)
                return False
        return True

    def clear_failed(self, adapter: str, group_id: str) -> None:
        """清掉"该群拉取失败过"的记忆（接口恢复/测试用）。"""
        key = self._key(adapter, group_id)
        self._failed.discard(key)
        self._failed_at.pop(key, None)

    def schedule_fetch(self, adapter: Any, adapter_name: str, group_id: str,
                       client: Any, logger: Any, force: bool = False) -> bool:
        """丢一个后台任务去拉群名。返回是否真的排队了（用于日志只打一次）。

        绝不阻塞调用方：连 `create_task` 都是同步的。
        """
        if not group_id or client is None:
            return False
        if logger is None:
            logger = _NoopLogger()
        if not force:
            if self.has_failed(adapter_name, group_id):
                return False
            if (self.lookup(adapter_name, group_id)
                    and not self.is_stale(adapter_name, group_id)):
                return False
        key = self._key(adapter_name, group_id)
        if key in self._pending:
            return False
        self._pending.add(key)
        # 惰性建信号量（首次真正排队时才有事件循环）
        if self._fetch_sem is None:
            try:
                self._fetch_sem = asyncio.Semaphore(1)
            except Exception:
                self._fetch_sem = None

        async def _worker():
            # ★ 速率控制（官方群名接口限 **30 QPS**（2026-12 文档））：
            #   同一时间只允许 1 个在飞；**且只有"确实还有别的在排队"时才留间隔**
            #   （说明这是批量补拉场景）。正常路径（收到一条消息、拉一个群名）
            #   前面没人排队 ⇒ 零延迟，不拖慢任何东西。
            _sem = self._fetch_sem or _NullSem()
            async with _sem:
                # ★ 间隔必须放在**锁内**：放锁外的话，N 个任务会**并行**睡完
                #   再一起抢锁，间隔等于没生效（实测踩过：间隔仍是 0.02s）。
                #   锁内间隔 ⇒ 天然串行排队。
                #   只在"除了我还有别人在排"时才等 —— 单发路径（收到一条消息、
                #   拉一个群名）零延迟，不拖慢任何东西。
                if len(self._pending) - 1 > 0:
                    try:
                        await asyncio.sleep(_MIN_GAP)
                    except Exception:
                        pass
                try:
                    info = await asyncio.wait_for(
                        self._fetch(client, group_id), timeout=_FETCH_TIMEOUT
                    )
                except Exception as exc:
                    info = None
                    reason = f"{type(exc).__name__}"
                    detail = str(exc)[:120]
                    if "11253" not in detail:
                        logger.debug("[QQBOT-BRIDGE] 群名拉取异常（%s %s）: %s",
                                     adapter_name, group_id, detail)
                    else:
                        reason = "11253"
                finally:
                    self._pending.discard(key)


            if isinstance(info, dict):
                name = info.get("group_name")
                if isinstance(name, str) and name.strip():
                    self.remember(adapter_name, group_id, name)
                    if not self._ok_logged:
                        self._ok_logged = True
                        logger.info("[QQBOT-BRIDGE] 群名获取成功：%s → %r（会话标题将显示中文）",
                                    group_id[:12] + "…", name.strip())
                    return
            # 失败：记住，不再重试；只提示一次（11253 = 白名单限制，属正常）
            self.mark_failed(adapter_name, group_id)
            if not self._notified:
                self._notified = True
                logger.info(
                    "[QQBOT-BRIDGE] 群名接口不可用（非白名单机器人返回 11253），"
                    "已自动降级为显示群 OpenID —— 这是 QQ 平台的权限限制，"
                    "插件与用户都无需做任何事；若日后平台为该机器人开通白名单，"
                    "无需改配置即会自动显示中文群名"
                )

        try:
            asyncio.get_running_loop().create_task(_worker())
            return True
        except RuntimeError:
            # 没有事件循环（例如单元测试里同步调用）—— 直接放弃，不影响主流程
            self._pending.discard(key)
            return False

    @staticmethod
    async def _fetch(client: Any, group_id: str) -> Any:
        """`GET /v2/groups/{group_openid}/info`。

        botpy 的 `http.request(route, **kwargs)` 会把 kwargs 直接交给 aiohttp，
        所以 `params=` 对 GET 完全可用（已实测）。
        """
        api = getattr(client, "api", None)
        http = getattr(api, "_http", None)
        if http is None:
            return None
        from botpy.http import Route  # 延迟导入：没有 botpy 时不影响插件加载

        route = Route("GET", "/v2/groups/{group_openid}/info", group_openid=group_id)
        return await http.request(route)

    # ------------------------------------------------------------------ #
    # 持久化（与 IdentityStore 同款：脏标记 + to_thread）
    # ------------------------------------------------------------------ #
    @property
    def dirty(self) -> bool:
        return self._dirty

    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return
        except Exception:
            return
        if not isinstance(data, dict):
            return
        names = data.get("names") if isinstance(data.get("names"), dict) else data
        try:
            for k, v in names.items():
                if isinstance(v, str):
                    self._names[str(k)] = (v, 0.0)
                elif isinstance(v, list) and len(v) >= 1 and isinstance(v[0], str):
                    ts = float(v[1]) if len(v) > 1 and isinstance(v[1], (int, float)) else 0.0
                    self._names[str(k)] = (v[0], ts)
            self._dirty = False
        except Exception:
            pass

    def save(self) -> bool:
        """阻塞式落盘 —— 调用方负责丢到线程里。"""
        if not self.path or not self._dirty:
            return False
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            payload = {"names": {k: [v[0], v[1]] for k, v in self._names.items()}}
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
            self._dirty = False
            return True
        except Exception:
            return False
