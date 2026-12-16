"""按主机的全局请求间隔: 同一出站通道上同一主机的请求串行, 相邻两次至少隔 ``interval`` 秒.

站点设置里的限速是按站名各算各的; 同一个主机上有几个来源 (如 seesaawiki.jp 上的演员资料与作品 wiki、みんなのAV 的演员页与作品页)
时, 用这个门让它们合计也不超过约定的频率. 门的做法与 ``archive`` 的存档门相同, 跨任务共享.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from .archive import ArchiveGate

if TYPE_CHECKING:
    from .http import HttpClient

SEESAAWIKI_HOST = "seesaawiki.jp"
SEESAAWIKI_INTERVAL = 3.0
"""seesaawiki.jp (素人系総合 wiki 的演员资料与作品两个来源合计) 相邻请求的最小间隔 (秒)."""
MINNANO_HOST = "www.minnano-av.com"
MINNANO_INTERVAL = 6.0
"""みんなのAV (演员页与作品页两个来源合计) 相邻请求的最小间隔 (秒)."""

SLOT_PACED_HOSTS = frozenset({SEESAAWIKI_HOST})
"""(fork) 按「发出时刻间隔」限速的主机: 相邻两次请求的发出至少隔 interval 秒, 但不等上一个响应回来 (seesaawiki.jp 单次响应约 3~4 秒,
串行等响应时合计每次要 7 秒, 几个演员任务并发时在门前排成长队). 其余主机仍是串行且从上一次结束算起."""

INTERVAL_SCALE = 1.0
"""间隔的整体倍率 (测试里置 0 免等待)."""

_GATES: WeakKeyDictionary[Any, dict[str, ArchiveGate]] = WeakKeyDictionary()


def gate_for(client: HttpClient, host: str) -> ArchiveGate:
    """同一出站通道 (``WebClient``) 上同一主机共用一个门."""
    per_host = _GATES.setdefault(client.web_client, {})
    gate = per_host.get(host)
    if gate is None:
        gate = per_host[host] = ArchiveGate()
    return gate


async def paced[T](client: HttpClient, host: str, interval: float, call: Callable[[], Awaitable[T]]) -> T:
    """在主机门里执行 ``call``: 与上一次该主机的请求至少相隔 ``interval`` 秒."""
    return await gate_for(client, host).run(interval * INTERVAL_SCALE, call, slot_paced=host in SLOT_PACED_HOSTS)
