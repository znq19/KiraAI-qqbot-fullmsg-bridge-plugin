"""禁言状态感知（官方平台没有禁言/解禁事件，只能"发送失败驱动 + 查询"）。

硬规则（防止 bot 误以为自己还在被禁言）：
* 状态只存在内存（不落盘、重启即清）；
* 每条状态有**单调时钟到期时间**；每次注入前现算 ``now < until``，过期立刻不再注入；
* 未知到期时间 → 保守短 TTL（默认 60 秒，可配，上限 300 秒）；
* 平台 API 给了 ``mute_expire_at`` → 用剩余时间，但**封顶**（默认 600 秒）避免
  提前解禁后长时间误报；之后若仍被禁言，下一次发送失败会重新武装；
* 任何一次发送成功 / 查询确认未禁言 → 立刻清状态；
* 只做**非持久提示注入**（不额外发消息、不发布事件、不唤醒）。
"""

from __future__ import annotations

import time
from datetime import datetime


class MuteStateStore:
    def __init__(self, *, unknown_ttl: float = 60.0, max_ttl: float = 600.0,
                 max_entries: int = 256):
        try:
            self.unknown_ttl = max(5.0, min(float(unknown_ttl or 60.0), 300.0))
        except (TypeError, ValueError):
            self.unknown_ttl = 60.0
        try:
            self.max_ttl = max(self.unknown_ttl, min(float(max_ttl or 600.0), 3600.0))
        except (TypeError, ValueError):
            self.max_ttl = 600.0
        self.max_entries = max(8, int(max_entries or 256))
        self._state: dict = {}   # (adapter, group) -> {"until": mono, "wall_until": ts or 0}

    # ------------------------------------------------------------------ #
    def _key(self, adapter: str, group_id: str) -> tuple:
        return (str(adapter or ""), str(group_id or ""))

    def _prune(self, now_mono: float) -> None:
        dead = [k for k, v in self._state.items() if v["until"] <= now_mono]
        for k in dead:
            self._state.pop(k, None)
        while len(self._state) > self.max_entries:
            # 丢掉最早到期的
            oldest = min(self._state.items(), key=lambda kv: kv[1]["until"])[0]
            self._state.pop(oldest, None)

    def note_failure(self, adapter: str, group_id: str, *, expire_at=None,
                     now: float | None = None) -> None:
        """记录一次"发送失败（机器人被禁言）"。"""
        if not group_id:
            return
        now_mono = time.monotonic() if now is None else float(now)
        ttl = self.unknown_ttl
        wall_until = 0.0
        exp_ts = _parse_rfc3339(expire_at)
        if exp_ts:
            remain = exp_ts - time.time()
            if remain > 0:
                ttl = min(max(remain, 5.0), self.max_ttl)
                wall_until = exp_ts
        self._state[self._key(adapter, group_id)] = {
            "until": now_mono + ttl,
            "wall_until": wall_until,
        }
        self._prune(now_mono)

    def note_success(self, adapter: str, group_id: str) -> None:
        """发送成功 ⇒ 一定没被禁言，立刻清状态。"""
        if group_id:
            self._state.pop(self._key(adapter, group_id), None)

    def clear(self, adapter: str, group_id: str) -> None:
        self.note_success(adapter, group_id)

    def clear_all(self) -> None:
        self._state.clear()

    def is_muted(self, adapter: str, group_id: str, *, now: float | None = None) -> bool:
        if not group_id:
            return False
        now_mono = time.monotonic() if now is None else float(now)
        item = self._state.get(self._key(adapter, group_id))
        if not item:
            return False
        if now_mono >= item["until"]:
            self._state.pop(self._key(adapter, group_id), None)
            return False
        return True

    def remaining(self, adapter: str, group_id: str, *, now: float | None = None) -> float:
        if not self.is_muted(adapter, group_id, now=now):
            return 0.0
        now_mono = time.monotonic() if now is None else float(now)
        item = self._state[self._key(adapter, group_id)]
        return max(0.0, item["until"] - now_mono)

    def prompt_text(self, adapter: str, group_id: str, *, now: float | None = None) -> str:
        """生成非持久提示文本；不在禁言状态返回空串。"""
        if not self.is_muted(adapter, group_id, now=now):
            return ""
        item = self._state[self._key(adapter, group_id)]
        remain = max(1, int(round(item["until"] - (time.monotonic() if now is None else float(now)))))
        wall = item.get("wall_until") or 0.0
        if wall and wall > time.time() + 5:
            try:
                when = datetime.fromtimestamp(wall).strftime("%H:%M")
                tail = f"约至 {when} 解禁"
            except Exception:
                tail = f"约剩 {remain} 秒"
        elif remain >= 90:
            tail = f"约剩 {int(round(remain / 60))} 分钟"
        else:
            tail = f"约剩 {remain} 秒"
        return (f"[System 你在这个群被禁言了，暂时无法发言（{tail}）。"
                f"不要重复尝试发送，等解禁后再说话。]")


def _parse_rfc3339(value) -> float:
    if not value:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.timestamp()
    except (ValueError, OverflowError):
        return 0.0


#: 官方错误码：机器人被禁言 / 群被禁言或机器人被禁言
MUTE_ERROR_CODES = ("40054002", "850018")
#: 有些地方（核心把异常转成 `Failed to send ... (ServerError)`）只剩平台原文，
#: 没有错误码 —— 用文案兜底识别（botpy ServerError 的 str 就是「消息发送失败, 机器人被禁言」）。
MUTE_ERROR_TEXTS = ("机器人被禁言", "群被禁言", "被禁言")


def is_mute_error(err: object) -> bool:
    text = str(err or "")
    if any(code in text for code in MUTE_ERROR_CODES):
        return True
    return any(mark in text for mark in MUTE_ERROR_TEXTS)
