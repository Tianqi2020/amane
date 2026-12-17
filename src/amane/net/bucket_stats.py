"""(fork) 限速桶的运行统计: 每个 (主机, 出口) 现在有几个请求在排队、近 1 小时 / 24 小时发出了多少个.

限速按 (站点, 账号, 出口) 算 (见 ``docs/dev/proxy-pool.md``「限速桶」): 账号站 (javdb / javlibrary) 一个账号固定一个出口,
无账号站每个出口一份. 这里只做观测, 不参与限速判断: ``WebClient._send`` 在排队段开头 ``enter_wait``, 拿到限速许可后 ``sent``,
中途失败或取消时 ``exit_wait``. 会话级对象 (挂在 ``ExitHealth.extra`` 上), 热重载重建网络栈时保留, 重启清零.

出口只记标签 (出口名 / ``direct`` / ``site`` / ``global``), 不记代理地址.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

BUCKET_STATS_KEY = "bucket_stats"
"""``ExitHealth.extra`` 里的名字."""

_MINUTE = 60
_DAY_MINUTES = 24 * 60
_HOUR_MINUTES = 60


@dataclass(frozen=True, slots=True)
class BucketRow:
    """一个限速桶的现状 (状态接口用)."""

    host: str
    exit: str
    waiting: int
    sent_1h: int
    sent_24h: int


@dataclass(slots=True)
class _Bucket:
    waiting: int = 0
    minutes: dict[int, int] = field(default_factory=dict)
    """分钟序号 → 这一分钟发出的请求数; 只留最近 24 小时."""


class BucketStats:
    """各限速桶的排队数与发出数. 时钟可注入 (测试用), 返回 Unix 秒."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._buckets: dict[tuple[str, str], _Bucket] = {}

    def _bucket(self, host: str, exit_label: str) -> _Bucket:
        return self._buckets.setdefault((host, exit_label), _Bucket())

    def enter_wait(self, host: str, exit_label: str) -> None:
        self._bucket(host, exit_label).waiting += 1

    def exit_wait(self, host: str, exit_label: str) -> None:
        bucket = self._buckets.get((host, exit_label))
        if bucket is not None and bucket.waiting > 0:
            bucket.waiting -= 1

    def sent(self, host: str, exit_label: str) -> None:
        """拿到许可、真正发出一个请求 (重试、换指纹、换出口重发各算一次)."""
        bucket = self._bucket(host, exit_label)
        minute = int(self._clock() // _MINUTE)
        bucket.minutes[minute] = bucket.minutes.get(minute, 0) + 1
        if len(bucket.minutes) > _DAY_MINUTES:
            self._prune(bucket, minute)

    @staticmethod
    def _prune(bucket: _Bucket, now_minute: int) -> None:
        oldest = now_minute - _DAY_MINUTES
        bucket.minutes = {m: n for m, n in bucket.minutes.items() if m > oldest}

    def snapshot(self) -> list[BucketRow]:
        """排队多的在前, 再按近 1 小时发出数; 排队为 0 且 24 小时内没发过的桶不列."""
        now_minute = int(self._clock() // _MINUTE)
        rows: list[BucketRow] = []
        for (host, exit_label), bucket in list(self._buckets.items()):
            self._prune(bucket, now_minute)
            hour = sum(n for m, n in bucket.minutes.items() if m > now_minute - _HOUR_MINUTES)
            day = sum(bucket.minutes.values())
            if bucket.waiting == 0 and day == 0:
                del self._buckets[(host, exit_label)]
                continue
            rows.append(BucketRow(host, exit_label, bucket.waiting, hour, day))
        rows.sort(key=lambda r: (-r.waiting, -r.sent_1h, r.host, r.exit))
        return rows
