"""(fork) 下架片剧照兜底 (下载层): 剧照下载结果的判定, 与「只补剧照」回合里兜底站剧照的下载.

问题台账 Q46 的缺口: 下架片的剧照地址聚合后「不为空」(全是 DMM 地址), 按字段为空触发的第三段兜底不会跑; 下载阶段全部落空后
要能再请求一次只补剧照的兜底来源 (``aggregate/stills_rescue``, 刮削处理器接 ``handlers/scrape_stills``). 这里只管下载:

* ``ExtrafanartReport``: ``ResourceStore.acquire_extrafanart`` 逐张记下每个地址的结果 (下到 / 已下架或不可用 / 瞬时失败),
  回合的触发条件 ``all_gone`` = 一张都没下到 (含存档兜底), 且每个试过的地址都判「已下架 / 占位 / 不可用」, 没有一个是网络错误 /
  超时 / 5xx 一类的瞬时失败 (网络抖动时不乱请求兜底站).
* ``acquire_probe_first``: 回合里一个兜底站的剧照先下第一张, 下不到就弃这个站的全部 (avbase 挂错商品时首张就是 404), 下到了再下其余.
* 带来源水印不采用的剧照 (``VERDICT_STAMPED``, javdb) 不算这个站「已下架」: 探路时跳过它看下一张; 记进 ``stamped``, 物化与回合据此把它从剧照分组里去掉
  (``drop_stamped``), 详情页不再为它留一格「未找到图片」.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import structlog

from .placeholders import extrafanart_kind

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from pathlib import Path

    from ..net.http import WebClient
    from .placeholders import SizePolicy
    from .resource_store import ResourceStore

ARCHIVE_KEY_PREFIX = "https://web.archive.org/web/id_/"
"""存档剧照副本的资源键前缀 (``archive_still.archive_key``): 合成地址, 不能直接请求; 资源表里的这类行只能经存档门 (``SnapshotDownloader``) 下载."""


def is_archive_key(url: str) -> bool:
    """是不是存档副本的合成资源键 (对它发通用 HEAD / GET 没有意义, 通用的核对与还原入口遇到要跳过)."""
    return url.startswith(ARCHIVE_KEY_PREFIX)


logger = structlog.get_logger()

EXTRAFANART_GONE_PROBE = 2
"""整站提前停: 一个站最前面这么多张都按已下架拒收, 就不再请求它的其余同类剧照."""
_SOURCE_GONE = "source_gone"
"""同 ``resource_store.CHECK_SOURCE_GONE`` (测试里核对一致; 这里不能导入它, resource_store 在模块顶部导入本模块)."""

VERDICT_TRANSIENT = "transient"
"""``acquire(verdict_out=)`` 的附加标记: 这次下载失败不是上游答复的「没有」(404 / 410 / 占位), 而是连接失败、超时、5xx 等瞬时错误."""
VERDICT_STAMPED = "stamped"
"""``acquire(verdict_out=)`` 的附加标记: 图带来源水印 (javdb), 不采用 (``cover_watermark.carries_stamp``); 剧照分组里去掉这张."""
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
    archive_ran: bool = False
    """存档兜底跑过 (有候选地址且开着)."""
    archive_stop: str | None = None
    """存档兜底中途停下的原因 (``media.archive_still.STOP_*``); 跑完或没跑为 ``None``."""
    archive_unfinished: int = 0
    """中途停下时没处理完的候选张数 (含停在的那一张); 可补抓."""
    winner: str | None = None
    """实际下到剧照的站 (按站点顺序第一个至少下到一张的); 没有或只靠存档兜底为 ``None``. 物化据此把该站排到 ``extrafanart_urls`` 最前."""
    stamped: list[str] = field(default_factory=list)
    """带来源水印不采用的地址 (也算在 ``gone`` 里)."""
    noted: set[str] = field(default_factory=set)
    """记过结果的地址."""

    def note(self, url: str, path: Path | None, verdicts: Sequence[str]) -> None:
        self.noted.add(url)
        if path is None and VERDICT_STAMPED in verdicts:
            self.stamped.append(url)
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


def drop_stamped(groups: dict[str, list[str]] | None, stamped: Collection[str]) -> dict[str, list[str]] | None:
    """剧照分组去掉带水印不采用的地址, 去空的站键随之去掉; 没有要去的返回 ``None``."""
    gone = set(stamped)
    if not groups or not gone or not any(u in gone for urls in groups.values() for u in urls):
        return None
    kept = {site: [u for u in urls if u not in gone] for site, urls in groups.items()}
    return {site: urls for site, urls in kept.items() if urls}


ROUND_CONCURRENCY = 4

FRAGMENT_MAX = 2
"""一组只列这么多张以内、而别的组是整套时, 它只是片段, 不当作完整一套."""
WHOLE_SET_MIN = 5
"""列到这么多张算整套."""


def is_fragment(urls: Sequence[str], urls_by_site: dict[str, list[str]]) -> bool:
    """这一组只有一两张, 而别的组列着整套."""
    return len(urls) <= FRAGMENT_MAX and max(map(len, urls_by_site.values()), default=0) >= WHOLE_SET_MIN


def with_whole_sets(urls_by_site: dict[str, list[str]], priority: list[str]) -> list[str]:
    """``priority`` 里的组全是片段时, 把整套的组接在后面 (整理时兜底来源的组原本留到最后, 这里让它们参与挑选)."""
    if not all(is_fragment(urls_by_site.get(key, []), urls_by_site) for key in priority):
        return priority
    return [*priority, *(k for k, urls in urls_by_site.items() if k not in priority and len(urls) >= WHOLE_SET_MIN)]


async def acquire_probe_first(
    store: ResourceStore,
    urls: Sequence[str],
    client: WebClient,
    *,
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
    stamped_out: list[str] | None = None,
) -> list[Path]:
    """回合里一个兜底站的剧照: 先下第一张, 下不到 (已下架 / 占位 / 瞬时失败都算) 就整站放弃, 返回空; 下到了再并发下其余.
    第一张只是带水印不采用时不算下不到, 换下一张探路; 带水印的地址记进 ``stamped_out``."""
    urls = list(dict.fromkeys(urls))
    stamped: list[str] = stamped_out if stamped_out is not None else []

    async def one(url: str) -> Path | None:
        verdicts: list[str] = []
        path = await store.acquire(
            url,
            client,
            recheck_hours=recheck_hours,
            kind=extrafanart_kind(url),
            size_policy=size_policy,
            verdict_out=verdicts,
        )
        if path is None and VERDICT_STAMPED in verdicts:
            stamped.append(url)
        return path

    for index, url in enumerate(urls):
        head = await one(url)
        if head is not None:
            break
        if stamped[-1:] != [url]:
            return []  # 不是水印: 这个站下不到
    else:
        return []
    gate = asyncio.Semaphore(ROUND_CONCURRENCY)

    async def gated(url: str) -> Path | None:
        async with gate:
            return await one(url)

    more = await asyncio.gather(*[gated(u) for u in urls[index + 1 :]])
    return [head, *(p for p in more if p is not None)]


async def acquire_still_set(
    store: ResourceStore,
    urls_by_site: dict[str, list[str]],
    priority: list[str],
    client: WebClient,
    recheck_hours: float | None,
    size_policy: SizePolicy | None,
    *,
    report: ExtrafanartReport | None = None,
    concurrency: int,
) -> list[Path]:
    """取一套完整的剧照: 按站点顺序逐站下, 某站一张不缺 (缺的都是已下架 / 不可用) 就停; 没下齐就接着试下一站;
    全部试完取下到张数最多的站 (张数一样取靠前的). javdb 排最后 (样图带水印). 同一网址在几个站里出现时只请求一次."""
    seen: dict[str, tuple[Path | None, list[str]]] = {}
    total = ExtrafanartReport()
    best: list[Path] = []
    winner: str | None = None
    for site in sorted(priority, key=lambda key: key.split(":", 1)[0] == "javdb"):
        urls = urls_by_site.get(site)
        if not urls:
            continue
        one = ExtrafanartReport()
        paths = await acquire_site_extrafanart(
            store, urls, client, recheck_hours, size_policy, report=one, concurrency=concurrency, seen=seen
        )
        if len(paths) > len(best):
            best, winner = paths, site
        for url, (path, verdicts) in seen.items():
            if url in urls and url not in total.noted:
                total.note(url, path, verdicts)
        for url in one.gone:  # 整站提前停跳过的地址没进 seen
            if url not in total.noted:
                total.noted.add(url)
                total.gone.append(url)
        complete = not one.transient and one.obtained + len(one.gone) >= len(urls)
        if paths and complete and not is_fragment(urls, urls_by_site):
            best, winner = paths, site
            break
    if report is not None:
        report.gone.extend(total.gone)
        report.transient.extend(total.transient)
        report.stamped.extend(total.stamped)
        report.obtained += total.obtained
        report.winner = winner
    return best


async def acquire_site_extrafanart(
    store: ResourceStore,
    urls: list[str],
    client: WebClient,
    recheck_hours: float | None,
    size_policy: SizePolicy | None,
    *,
    report: ExtrafanartReport | None = None,
    concurrency: int,
    seen: dict[str, tuple[Path | None, list[str]]] | None = None,
) -> list[Path]:
    """一个站的剧照: 先下最前面的 ``EXTRAFANART_GONE_PROBE`` 张探路, 全部已下架就跳过同类别的其余地址 (见 ``ResourceStore.acquire_extrafanart``).

    给了 ``report`` 时逐张记下结果. 下载经 ``store._gated_acquire`` (与上游同一个信号量与 ``acquire``), 本函数只加提前停与统计.
    """
    gate = asyncio.Semaphore(concurrency)
    memo = seen if seen is not None else {}

    async def get(url: str, verdicts: list[str]) -> Path | None:
        if (known := memo.get(url)) is not None:  # 别的站组刚请求过的同一网址: 沿用结果
            verdicts.extend(known[1])
            return known[0]
        path = await store._gated_acquire(gate, url, client, recheck_hours, size_policy, verdict_out=verdicts)
        memo[url] = (path, verdicts)
        return path

    probe, rest = urls[:EXTRAFANART_GONE_PROBE], urls[EXTRAFANART_GONE_PROBE:]
    verdicts: list[list[str]] = [[] for _ in probe]
    probed = await asyncio.gather(*[get(u, v) for u, v in zip(probe, verdicts, strict=True)])
    if (
        rest
        and len(probe) == EXTRAFANART_GONE_PROBE
        and all(
            p is None and _SOURCE_GONE in v and VERDICT_STAMPED not in v for p, v in zip(probed, verdicts, strict=True)
        )
    ):
        kinds = {extrafanart_kind(u) for u in probe}
        if len(kinds) == 1:
            kept = [u for u in rest if extrafanart_kind(u) not in kinds]
            logger.info(
                "extrafanart site skipped: leading images all taken down",
                probed=len(probe),
                skipped=len(rest) - len(kept),
                host=urlsplit(probe[0]).hostname,
            )
            if report is not None:  # 跳过的地址按已下架计
                report.gone.extend(u for u in rest if u not in kept)
            rest = kept
    rest_verdicts: list[list[str]] = [[] for _ in rest]
    more = await asyncio.gather(*[get(u, v) for u, v in zip(rest, rest_verdicts, strict=True)])
    if report is not None:
        for url, path, verdict in zip((*probe, *rest), (*probed, *more), (*verdicts, *rest_verdicts), strict=True):
            report.note(url, path, verdict)
    return [p for p in (*probed, *more) if p is not None]
