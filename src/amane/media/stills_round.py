"""(fork) 下架片剧照兜底 (下载层): 剧照下载结果的判定, 与「只补剧照」回合里兜底站剧照的下载.

问题台账 Q46 的缺口: 下架片的剧照地址聚合后「不为空」(全是 DMM 地址), 按字段为空触发的第三段兜底不会跑; 下载阶段全部落空后
要能再请求一次只补剧照的兜底来源 (``aggregate/stills_rescue``, 刮削处理器接 ``handlers/scrape_stills``). 这里只管下载:

* ``ExtrafanartReport``: ``ResourceStore.acquire_extrafanart`` 逐张记下每个地址的结果 (下到 / 已下架或不可用 / 瞬时失败),
  回合的触发条件 ``all_gone`` = 一张都没下到 (含存档兜底), 且每个试过的地址都判「已下架 / 占位 / 不可用」, 没有一个是网络错误 /
  超时 / 5xx 一类的瞬时失败 (网络抖动时不乱请求兜底站).
* ``acquire_probe_first``: 回合里一个兜底站的剧照先下第一张, 下不到就弃这个站的全部 (avbase 挂错商品时首张就是 404), 下到了再下其余.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .placeholders import extrafanart_kind

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from ..net.http import WebClient
    from .placeholders import SizePolicy
    from .resource_store import ResourceStore

VERDICT_TRANSIENT = "transient"
"""``acquire(verdict_out=)`` 的附加标记: 这次下载失败不是上游答复的「没有」(404 / 410 / 占位), 而是连接失败、超时、5xx 等瞬时错误."""
_GONE_CHECKS = frozenset({"source_gone", "changed_unfetched"})
"""``meta.remote.check`` 里算「不可用」的结论: 已下架 / 占位图, 或下到了但不采用 (疑似占位、尺寸太小、不是图片); 后者不带瞬时标记才算."""


def classify(path: Path | None, verdicts: Sequence[str]) -> str:
    """一个地址的下载结果: ``obtained`` / ``gone`` (已下架、占位、不可用) / ``transient`` (瞬时失败, 或没有任何结论)."""
    if path is not None:
        return "obtained"
    if not verdicts or VERDICT_TRANSIENT in verdicts:
        return "transient"
    return "gone" if any(v in _GONE_CHECKS for v in verdicts) else "transient"


@dataclass
class ExtrafanartReport:
    """一次 ``acquire_extrafanart`` 的结果统计 (各站逐张; 整站提前停跳过的地址按已下架计)."""

    gone: list[str] = field(default_factory=list)
    transient: list[str] = field(default_factory=list)
    obtained: int = 0
    """下到的张数 (含缓存命中与存档兜底)."""
    archived: int = 0
    """其中来自存档兜底的张数."""

    def note(self, url: str, path: Path | None, verdicts: Sequence[str]) -> None:
        match classify(path, verdicts):
            case "obtained":
                self.obtained += 1
            case "gone":
                self.gone.append(url)
            case _:
                self.transient.append(url)

    @property
    def attempted(self) -> list[str]:
        """试过 (或按整站提前停跳过) 却没下到的地址."""
        return [*self.gone, *self.transient]

    @property
    def all_gone(self) -> bool:
        """「只补剧照」回合的触发条件: 一张都没下到, 试过的地址全部判已下架 / 占位 / 不可用, 没有瞬时失败."""
        return self.obtained == 0 and bool(self.gone) and not self.transient


ROUND_CONCURRENCY = 4


async def acquire_probe_first(
    store: ResourceStore,
    urls: Sequence[str],
    client: WebClient,
    *,
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
) -> list[Path]:
    """回合里一个兜底站的剧照: 先下第一张, 下不到 (已下架 / 占位 / 瞬时失败都算) 就整站放弃, 返回空; 下到了再并发下其余."""
    if not urls:
        return []
    first, rest = urls[0], list(dict.fromkeys(u for u in urls[1:] if u != urls[0]))
    head = await store.acquire(
        first, client, recheck_hours=recheck_hours, kind=extrafanart_kind(first), size_policy=size_policy
    )
    if head is None:
        return []
    gate = asyncio.Semaphore(ROUND_CONCURRENCY)

    async def one(url: str) -> Path | None:
        async with gate:
            return await store.acquire(
                url, client, recheck_hours=recheck_hours, kind=extrafanart_kind(url), size_policy=size_policy
            )

    more = await asyncio.gather(*[one(u) for u in rest])
    return [head, *(p for p in more if p is not None)]
