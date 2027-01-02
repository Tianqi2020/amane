"""系列补全页的本地图片缓存: 数据目录 ``series-catalog/``, 数据管理里单独一类 (``series_catalog_cache``).

缺片不在片库里, 封面原来由浏览器直接外链加载. 下架片的配信封面会被 DMM 换成「NOW PRINTING」占位图
(原网址 302 到 ``now_printing.jpg``, 回 200), 页面就显示占位图; 同号通販行的封面往往还在.
刷新系列清单时这里把每部作品的封面与剧照下到本地:

- 封面按来源给的候选顺序试 (``SeriesWork.covers``: DMM 配信 → r18 镜像的配信 / 通販行), 取第一张真图; 都确定没有时再试 DVD 封套候选
  (``SeriesWork.dvd_covers``), 最后到自存封面的兜底站找 (``more_covers``, 见 ``handlers/series_cover_rescue.py``);
- 取到的是竖图时接着试其余封面候选与同一部片的 DVD 封套 (``SeriesWork.dvd_covers``), 有横图就换成它 (存成 ``jacket``: 文件名变了, 浏览器不会继续用
  旧封面); 都没有就留竖图, ``info.json`` 的 ``landscape`` 记假, 隔 ``JACKET_RETRY_AFTER`` 再找. 没记过横竖的旧缓存下次刷新时量一次, 横图只补记;
- 剧照按组试 (``SeriesWork.still_sets``), 取第一组能下到的; 组内遇到第一张下不到或是占位图就停 (DMM 的剧照张数未知, 按序号推导);
- 占位图的判据与片库图片相同 (``media/placeholders.py``): 重定向终址标记、已知哈希与用户确认的占位哈希、
  已下架状态码, 以及实测校准过的主机上低于类别下限的小图;
- 每部作品 (封面加剧照) 不超过 ``MAX_WORK_BYTES``, 封面优先;
- 结果与作品信息写进该作品目录的 ``info.json``. 所有封面候选都是「上游确实没有」(占位图、非图片、404 等 4xx) 时记 ``not_found``,
  页面显示「未找到图片」; 只要有候选遇到临时失败 (连接错误、超时、5xx、429 等) 而没拿到封面, 记 ``failed``, 隔 ``FAILED_RETRY_AFTER`` 再试;
- 封面拿到后剧照遇到临时失败, 已下到的照常保留, ``info.json`` 记 ``stills_incomplete``, 同样再补; 补剧照时已有封面不重下;
- 「确定没有」含: 占位图、非图片、404 等 4xx (含 403: Cloudflare 质询类 403 多半是临时的, 7 天后的重试会再试)、超过预算上限 (封面超限记
  ``not_found``, 剧照超限就停在那张, 不算不全)、TLS 证书校验失败与重定向超限 (``failure_out`` 的 ``permanent``);
  主机名被 DNS 答成内网地址被出站策略拒绝不算 (``net/egress.py``), 按临时失败再试;
- 新结果是 ``failed`` / ``not_found`` 而旧结果是 ``cached`` 时保留旧的 ``info.json`` 与文件, 只更新 ``fetched_at`` 与失败次数.

已有 ``info.json`` 的作品不再下载; ``not_found`` 隔 ``RETRY_AFTER`` (发售前后的隔 ``NEW_RELEASE_RETRY_AFTER``, 兜底站没答复的按连续次数退避), 判定口径早于 ``NOT_FOUND_RULE`` 的立即重试一次; ``failed`` 与剧照不全的从 ``FAILED_RETRY_AFTER`` 起按连续失败次数指数退避, 封顶 ``RETRY_AFTER``. 图片只按作品番号存, 与片库的
``resources`` (``Resource`` 表, 由清理任务按影片引用回收) 无关, 清掉整个目录只是下次刷新时重下 (已下架的可能下不回来).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

import structlog

from ..net.egress import EgressPolicy
from ..net.errors import SourceError
from ..net.http import FAILURE_PERMANENT, FAILURE_SIZE_CAP
from ..utils.dates import normalize_calendar_date
from .file_type import detect_media_type, is_image_mime
from .images import probe_oriented_size
from .placeholders import SizePolicy, is_placeholder_sha256, is_placeholder_url, size_calibrated

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable

    from ..crawlers.models import SeriesWork
    from ..net.http import WebClient

logger = structlog.get_logger()

SERIES_CATALOG_DIRNAME = "series-catalog"
MAX_WORK_BYTES = 5 * 1024 * 1024
"""每部作品封面加剧照的总字节上限 (用户 2026-12 定「每部片大约不超过 5 MB, 含剧照」)."""
RETRY_AFTER = timedelta(days=7)
"""``not_found`` 的作品隔多久再试."""
NEW_RELEASE_RETRY_AFTER = timedelta(days=1)
"""上次试的时候还没发售、或发售不满 ``NEW_RELEASE_WINDOW`` 的 ``not_found`` 作品隔多久再试: 图多在发售前后才上."""
NEW_RELEASE_WINDOW = timedelta(days=14)
FAILED_RETRY_AFTER = timedelta(hours=1)
"""``failed`` (临时失败没拿到封面) 与剧照没下全的作品首次隔多久再试; 之后每连续失败一次翻倍, 封顶 ``RETRY_AFTER``."""
JACKET_RETRY_AFTER = timedelta(days=30)
"""只有竖版封面的作品隔多久再找一次 DVD 封套 (配信在先、DVD 后出的作品)."""
LANDSCAPE_MIN_RATIO = 1.2
"""宽高比低于它的封面算竖图; 与 ``web/src/components/series/series-work-cover.tsx`` 的同名常量一致."""
INFO_NAME = "info.json"
NOT_FOUND_RULE = 3
"""「确定没有」的判定口径版本, 写进 ``info.json`` 的 ``rule``; 口径收紧时加一, 旧口径记的 ``not_found`` 不等 ``RETRY_AFTER`` 立即重试.
2: DNS 答成内网的出站拒绝改按临时失败 (1 时记成了 ``not_found``). 3: 没有封面候选或候选都没有时, 还试 DVD 封套候选与自存封面的兜底站."""

ImageStatus = Literal["cached", "not_found", "failed", "pending"]

_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")
_FILE_NAME = re.compile(r"(cover|jacket|still-\d{2})\.(jpg|png|webp|gif)")
_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
_EGRESS = EgressPolicy()
_SIZES = SizePolicy()


def work_dir_name(number: str) -> str:
    """作品目录名: 番号里文件名不能用的字符换成 ``_``; 以点开头的 (含 ``..``) 前面加 ``_``, 不会指到目录外;
    Windows 会去掉结尾的点, 同样去掉. 清洗后与原番号不同的, 后面加原番号的 sha1 前 8 位, 免得不同番号清洗后撞名."""
    name = _SAFE_NAME.sub("_", number).rstrip(".")
    if not name or name.startswith("."):
        name = f"_{name}"
    if name != number:
        name = f"{name}-{hashlib.sha1(number.encode('utf-8'), usedforsecurity=False).hexdigest()[:8]}"
    return name


def is_cache_file_name(name: str) -> bool:
    """接口只直出这几种文件名, 防止借番号或文件名读到目录外."""
    return bool(_FILE_NAME.fullmatch(name))


@dataclass(frozen=True)
class CachedWork:
    """一部作品的缓存结果 (``info.json``)."""

    status: Literal["cached", "not_found", "failed"]
    cover: str | None = None
    """封面文件名; ``not_found`` / ``failed`` 时为 None."""
    stills: tuple[str, ...] = ()
    stills_incomplete: bool = False
    """剧照下载中途遇到临时失败, 已下到的保留, 稍后再补."""
    still_set: int = 0
    """剧照取自 ``SeriesWork.still_sets`` 的第几组; 补剧照时接着这一组往下下."""
    failures: int = 0
    """连续临时失败的次数 (``failed``、剧照不全, 或 ``not_found`` 而有兜底站没答复); 下全或确定没有时清零, 重试间隔据此退避."""
    cover_source: str | None = None
    fetched_at: datetime | None = None
    sources_tried: tuple[str, ...] = field(default=())
    landscape: bool | None = None
    """封面是横图; 假是找过 DVD 封套仍只有竖图; None 是没量过 (旧缓存) 或找封套时遇到临时失败, 下次刷新再找."""
    rule: int = NOT_FOUND_RULE
    """写这份结果时的判定口径 (``NOT_FOUND_RULE``); 没写这个键的旧文件按 1."""
    release: str | None = None
    """清单里的发售日, 只用来定重试间隔; 写入时取作品自己的."""


@dataclass(frozen=True)
class ExtraCovers:
    """一个兜底站给的封面候选; ``transient`` 是该站这次没答复, ``client`` 是下这些图要用的通道 (缺省用缓存自己的)."""

    urls: tuple[str, ...] = ()
    transient: bool = False
    client: WebClient | None = None


type MoreCovers = Callable[[SeriesWork], AsyncIterator[ExtraCovers]]


@dataclass(frozen=True)
class _Fetch:
    """一张图的下载结果: 成功时有 ``name``; 失败时 ``transient`` 表示临时失败 (值得稍后重试)."""

    name: str | None = None
    size: int = 0
    transient: bool = False
    source: str | None = None


def _is_transient_status(status: int) -> bool:
    """5xx、408、429 过一阵可能就好; 其余 4xx 是上游确实没有 (或不给)."""
    return status >= 500 or status in (408, 429)


def retry_delay(failures: int) -> timedelta:
    """临时失败后的重试间隔: 1 小时起, 每连续失败一次翻倍, 封顶 ``RETRY_AFTER``."""
    return min(FAILED_RETRY_AFTER * 2 ** min(max(failures - 1, 0), 16), RETRY_AFTER)


def _not_found_delay(cached: CachedWork, fetched_at: datetime) -> timedelta:
    """``not_found`` 的重试间隔."""
    release = normalize_calendar_date(cached.release)
    fresh = release is not None and fetched_at.date() < date.fromisoformat(release) + NEW_RELEASE_WINDOW
    delay = NEW_RELEASE_RETRY_AFTER if fresh else RETRY_AFTER
    return min(delay, retry_delay(cached.failures)) if cached.failures else delay


def _now() -> datetime:
    return datetime.now(UTC)


def _is_landscape(path: Path) -> bool:
    """量不出尺寸的 (能下到但解不开的图) 按横图处理, 不为它反复找封套."""
    size = probe_oriented_size(path)
    return size is None or size[1] <= 0 or size[0] / size[1] >= LANDSCAPE_MIN_RATIO


class SeriesCatalogImageCache:
    """系列作品的封面与剧照缓存. 读 (``read``) 是同步小文件读, 接口逐部调用; 写 (``fill``) 由刷新任务调用, 各部作品的目录互不相干, 可几部同时写."""

    def __init__(
        self,
        base_dir: Path,
        client: WebClient | None,
        *,
        confirmed_placeholder: Callable[[], frozenset[str]] = frozenset,
        max_work_bytes: int = MAX_WORK_BYTES,
        more_covers: MoreCovers | None = None,
    ) -> None:
        self._base = base_dir
        self._client = client
        self._confirmed = confirmed_placeholder
        self._max = max_work_bytes
        self._more_covers = more_covers

    @property
    def base_dir(self) -> Path:
        return self._base

    def work_dir(self, number: str) -> Path:
        return self._base / work_dir_name(number)

    def read(self, number: str) -> CachedWork | None:
        """读作品的 ``info.json``; 没有或读不出来返回 None (按「还没缓存」处理)."""
        try:
            data = json.loads((self.work_dir(number) / INFO_NAME).read_text(encoding="utf-8"))
        except OSError, ValueError:
            return None
        if not isinstance(data, dict) or data.get("status") not in ("cached", "not_found", "failed"):
            return None
        cover = data.get("cover")
        stills = data.get("stills")
        fetched = data.get("fetched_at")
        failures = data.get("failures")
        still_set = data.get("still_set")
        rule = data.get("rule")
        tried = data.get("sources_tried")
        try:
            fetched_at = datetime.fromisoformat(fetched) if isinstance(fetched, str) else None
        except ValueError:
            fetched_at = None
        return CachedWork(
            status=data["status"],
            cover=cover if isinstance(cover, str) and is_cache_file_name(cover) else None,
            stills=tuple(s for s in stills if isinstance(s, str) and is_cache_file_name(s))
            if isinstance(stills, list)
            else (),
            stills_incomplete=data.get("stills_incomplete") is True,
            still_set=still_set if isinstance(still_set, int) and still_set > 0 else 0,
            failures=failures if isinstance(failures, int) and failures > 0 else 0,
            cover_source=data.get("cover_source") if isinstance(data.get("cover_source"), str) else None,
            fetched_at=fetched_at,
            sources_tried=tuple(u for u in tried if isinstance(u, str)) if isinstance(tried, list) else (),
            landscape=landscape if isinstance(landscape := data.get("landscape"), bool) else None,
            rule=rule if isinstance(rule, int) and not isinstance(rule, bool) and rule > 0 else 1,
            release=release if isinstance(release := data.get("release"), str) else None,
        )

    def status(self, number: str) -> tuple[ImageStatus, CachedWork | None]:
        cached = self.read(number)
        if cached is None:
            return "pending", None
        if cached.status == "cached" and cached.cover is None:
            return "pending", cached
        return cached.status, cached

    def file(self, number: str, name: str) -> Path | None:
        """接口直出的文件: 名字须是缓存文件名且 ``info.json`` 列着它."""
        if not is_cache_file_name(name):
            return None
        cached = self.read(number)
        if cached is None or name not in (cached.cover, *cached.stills):
            return None
        path = self.work_dir(number) / name
        return path if path.is_file() else None

    def due(self, number: str, *, now: datetime | None = None) -> bool:
        """这部作品要不要 (再) 下载: 没缓存过; 或没找到已过 ``_not_found_delay`` (旧口径记的立即); 或临时失败 / 剧照不全已过 ``retry_delay``;
        或封面没量过横竖, 或只有竖图已过 ``JACKET_RETRY_AFTER``."""
        cached = self.read(number)
        if cached is None:
            return True
        if cached.status == "cached" and cached.cover is not None and not cached.stills_incomplete:
            if cached.landscape is not False or cached.fetched_at is None:
                return cached.landscape is not True
            return (now or _now()) - cached.fetched_at >= JACKET_RETRY_AFTER
        if cached.status == "not_found" and cached.rule < NOT_FOUND_RULE:
            return True
        if cached.fetched_at is None:
            return True
        retry = (
            _not_found_delay(cached, cached.fetched_at)
            if cached.status == "not_found"
            else retry_delay(cached.failures)
        )
        return (now or _now()) - cached.fetched_at >= retry

    def _prepare(self, number: str, force: bool) -> tuple[Path, CachedWork | None, str | None] | None:
        """(fork) ``fill`` 开头的同步部分: 不到时间返回 None, 否则建好目录并返回 (目录, 旧结果, 可沿用的封面)."""
        if not force and not self.due(number):
            return None
        target = self.work_dir(number)
        target.mkdir(parents=True, exist_ok=True)
        prev = self.read(number)
        keep_cover = (
            prev.cover
            if prev is not None
            and prev.status == "cached"
            and prev.cover is not None
            and (target / prev.cover).is_file()
            else None
        )
        return target, prev, keep_cover

    async def fill(
        self, work: SeriesWork, *, force: bool = False, pause: Callable[[], Awaitable[None]] | None = None
    ) -> CachedWork | None:
        """下载一部作品的封面与剧照并写 ``info.json``; 不到时间、没有客户端时返回 None 不动. ``pause`` 在每张图发请求前等待."""
        if self._client is None:
            return None
        # (fork) 开头的小文件读写放线程: 整批「不用下」时逐部在事件循环上读会把循环占住十秒以上.
        prepared = await asyncio.to_thread(self._prepare, work.number, force)
        if prepared is None:
            return None
        target, prev, keep_cover = prepared
        if keep_cover is not None and prev is not None and not prev.stills_incomplete and not force:
            return await self._recheck_cover(work, target, prev, keep_cover, pause)
        budget = self._max
        tried: list[str] = []
        cover: str | None = None
        cover_source: str | None = None
        transient = unanswered = False
        if keep_cover is not None and prev is not None and not force:
            cover, cover_source = keep_cover, prev.cover_source
            budget -= (target / keep_cover).stat().st_size
        else:
            got = await self._first_cover(work.covers(), target, budget, pause, tried)
            transient = got.transient
            if got.name is None and not transient:
                got, unanswered = await self._rescue_cover(work, target, budget, pause, tried)
                transient = got.transient
            cover, cover_source = got.name, got.source
            budget -= got.size
        if cover is None:
            if keep_cover is not None and prev is not None:
                # 旧的已缓存, 这次没拿到: 保留旧文件与旧信息, 只记下这次的时间与失败次数.
                kept = replace(
                    prev,
                    fetched_at=_now(),
                    failures=prev.failures + 1 if transient else prev.failures,
                    rule=NOT_FOUND_RULE,
                )
                self._write_info(target, work, kept)
                return kept
            failed = transient
            result = CachedWork(
                status="failed" if failed else "not_found",
                failures=(prev.failures if prev is not None else 0) + 1 if failed or unanswered else 0,
                fetched_at=_now(),
                sources_tried=tuple(tried),
            )
            self._write_info(target, work, result)
            self._remove_stale(target, {INFO_NAME})
            logger.info("series work image not found", number=work.number, tried=len(tried), status=result.status)
            return result
        landscape = prev.landscape if keep_cover is not None and prev is not None and not force else None
        if landscape is None:
            jacket, landscape = await self._find_jacket(work, target, cover, cover_source, budget, pause, tried)
            if jacket is not None:
                cover, cover_source = jacket.name or cover, jacket.source
                budget -= jacket.size
        stills: list[str] = []
        stills_incomplete = False
        candidates = list(enumerate(work.still_sets))
        used_set = 0
        if (
            prev is not None
            and prev.stills_incomplete
            and prev.stills
            and not force
            and prev.still_set < len(candidates)
        ):
            # 补剧照: 上次列着且文件还在的直接沿用 (大小算进预算), 接着上次那一组往下下.
            for name in prev.stills:
                path = target / name
                if not path.is_file():
                    break
                stills.append(name)
                budget -= path.stat().st_size
            if len(stills) == len(prev.stills):
                used_set = prev.still_set
                candidates = [candidates[used_set]]
            else:
                stills, budget = [], self._max - (target / cover).stat().st_size
        skip = len(stills)
        for index, still_set in candidates:
            for url in still_set[skip:]:
                got = await self._download(url, target, f"still-{len(stills) + 1:02d}", "fanart", budget, pause)
                if got.name is None:
                    stills_incomplete = got.transient
                    break
                stills.append(got.name)
                budget -= got.size
                used_set = index
            if stills or stills_incomplete:
                break
        if prev is not None and len(stills) < len(prev.stills) and stills_incomplete:
            # 这次没下到旧的那么多 (中途临时失败): 旧剧照文件还在, 沿用旧列表, 不让重试把已有的删掉.
            stills = [n for n in prev.stills if (target / n).is_file()]
        prior = prev.failures if prev is not None else 0
        result = CachedWork(
            status="cached",
            cover=cover,
            stills=tuple(stills),
            stills_incomplete=stills_incomplete,
            still_set=used_set,
            failures=prior + 1 if stills_incomplete else 0,
            cover_source=cover_source,
            fetched_at=_now(),
            landscape=landscape,
            sources_tried=tuple(tried),
        )
        self._write_info(target, work, result)
        self._remove_stale(target, {INFO_NAME, *(n for n in (cover, *stills) if n)})
        return result

    async def _first_cover(
        self,
        urls: Iterable[str],
        target: Path,
        budget: int,
        pause: Callable[[], Awaitable[None]] | None,
        tried: list[str],
        client: WebClient | None = None,
    ) -> _Fetch:
        """依次试 ``urls`` 里没试过的, 返回第一张真图; 都没有时 ``transient`` 表示其中有临时失败的."""
        transient = False
        for url in urls:
            if url in tried:
                continue
            tried.append(url)
            got = await self._download(url, target, "cover", "cover", budget, pause, client)
            if got.name is not None:
                return replace(got, source=url)
            transient = transient or got.transient
        return _Fetch(transient=transient)

    async def _rescue_cover(
        self,
        work: SeriesWork,
        target: Path,
        budget: int,
        pause: Callable[[], Awaitable[None]] | None,
        tried: list[str],
    ) -> tuple[_Fetch, bool]:
        """来源给的封面候选都确定没有: 试 DVD 封套候选, 再逐个问兜底站. 返回 (下载结果, 有兜底站没答复).
        兜底站自己的失败不算作品的临时失败, 免得一个站断线时误判成网络不通而停掉整批下图."""
        got = await self._first_cover(work.dvd_covers, target, budget, pause, tried)
        if got.name is not None or got.transient or self._more_covers is None:
            return got, False
        unanswered = False
        async for extra in self._more_covers(work):
            got = await self._first_cover(extra.urls, target, budget, pause, tried, extra.client)
            if got.name is not None:
                logger.info("series work cover rescued", number=work.number, url=got.source)
                return got, False
            unanswered = unanswered or extra.transient or got.transient
        return _Fetch(), unanswered

    async def _find_jacket(
        self,
        work: SeriesWork,
        target: Path,
        cover: str,
        cover_source: str | None,
        budget: int,
        pause: Callable[[], Awaitable[None]] | None,
        tried: list[str],
    ) -> tuple[_Fetch | None, bool | None]:
        """封面是竖图时在其余封面候选与 DVD 封套候选里找第一张横图, 返回 (横图或 None, 该记的 ``landscape``).
        遇到临时失败就停 (网络不通时不逐个候选等超时), 下次刷新再找."""
        if _is_landscape(target / cover):
            return None, True
        skip = {*tried, cover_source}
        for url in dict.fromkeys(u for u in (*work.covers(), *work.dvd_covers) if u not in skip):
            tried.append(url)
            got = await self._download(url, target, "jacket", "cover", budget, pause)
            if got.transient:
                return None, None
            if got.name is None:
                continue
            if _is_landscape(target / got.name):
                logger.info("series work jacket found", number=work.number, url=url)
                return replace(got, source=url), True
            with suppress(OSError):
                (target / got.name).unlink()
        return None, False

    async def _recheck_cover(
        self,
        work: SeriesWork,
        target: Path,
        prev: CachedWork,
        cover: str,
        pause: Callable[[], Awaitable[None]] | None,
    ) -> CachedWork | None:
        """图都下全的作品只看封面横竖: 竖图找 DVD 封套, 找到就换上并返回结果; 没有换图返回 None. 剧照不动."""
        tried: list[str] = []
        used = sum(path.stat().st_size for name in prev.stills if (path := target / name).is_file())
        jacket, landscape = await self._find_jacket(
            work, target, cover, prev.cover_source, self._max - used, pause, tried
        )
        all_tried = tuple(dict.fromkeys((*prev.sources_tried, *tried)))
        if jacket is None:
            looked = prev if landscape else replace(prev, fetched_at=_now(), sources_tried=all_tried)
            self._write_info(target, work, replace(looked, landscape=landscape))
            return None
        result = replace(
            prev,
            cover=jacket.name,
            cover_source=jacket.source,
            landscape=True,
            fetched_at=_now(),
            sources_tried=all_tried,
        )
        self._write_info(target, work, result)
        self._remove_stale(target, {INFO_NAME, *(n for n in (result.cover, *result.stills) if n)})
        return result

    async def _download(
        self,
        url: str,
        target: Path,
        stem: str,
        kind: str,
        budget: int,
        pause: Callable[[], Awaitable[None]] | None = None,
        client: WebClient | None = None,
    ) -> _Fetch:
        """下一张图, 是真图就改名成 ``{stem}.{ext}`` 并返回文件名与字节数; 否则 ``name`` 为 None, ``transient`` 区分
        临时失败 (连接 / 超时 / 5xx / 429 / 写盘出错, 过一阵再试有希望) 与确定没有 (占位图、非图片、4xx、超预算)."""
        client = client or self._client
        assert client is not None
        if budget <= 0:
            return _Fetch()
        if pause is not None:
            await pause()
        tmp = target / f".{stem}.{uuid4().hex}.part"
        statuses: list[int] = []
        failures: list[str] = []
        rejected: list[str] = []

        def reject(final_url: str) -> bool:
            if is_placeholder_url(final_url):
                rejected.append(final_url)
                return True
            return False

        try:
            ok = await client.download(
                url,
                tmp,
                egress=_EGRESS,
                max_bytes=budget,
                reject_final_url=reject,
                status_out=statuses,
                failure_out=failures,
            )
            if not ok:
                if rejected or FAILURE_SIZE_CAP in failures or FAILURE_PERMANENT in failures:
                    return _Fetch()
                return _Fetch(transient=not statuses or any(_is_transient_status(c) for c in statuses))
            mime, data = await asyncio.to_thread(_read_image, tmp)  # (fork, Q248) 读盘不占事件循环
            if data is None:
                return _Fetch()
            if is_placeholder_sha256(hashlib.sha256(data).hexdigest(), self._confirmed()):
                return _Fetch()
            original = url.split("id_/", 1)[-1]  # 网页存档的副本按原址的主机判大小
            if _SIZES.suspect_reason(kind, len(data), None, check_floor=size_calibrated(original)) is not None:
                return _Fetch()
            name = f"{stem}.{_EXT.get(mime or '', 'jpg')}"
            tmp.replace(target / name)
            return _Fetch(name=name, size=len(data))
        except SourceError as exc:  # 存档站的下载通道限速后抛出
            logger.warning("series work image source unavailable", url=url, error=str(exc))
            return _Fetch(transient=True)
        except OSError:
            logger.warning("series work image write failed", url=url, exc_info=True)
            return _Fetch(transient=True)
        finally:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)

    @staticmethod
    def _write_info(target: Path, work: SeriesWork, result: CachedWork) -> None:
        info = {
            "number": work.number,
            "content_id": work.content_id,
            "title": work.title,
            "release": work.release,
            "actors": work.actors,
            "status": result.status,
            "cover": result.cover,
            "cover_source": result.cover_source,
            "landscape": result.landscape,
            "stills": list(result.stills),
            "stills_incomplete": result.stills_incomplete,
            "still_set": result.still_set,
            "failures": result.failures,
            "sources_tried": list(result.sources_tried),
            "fetched_at": result.fetched_at.isoformat() if result.fetched_at else None,
            "rule": result.rule,
        }
        tmp = target / f".{INFO_NAME}.{uuid4().hex}.part"
        tmp.write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(target / INFO_NAME)

    @staticmethod
    def _remove_stale(target: Path, keep: set[str]) -> None:
        """重下后上一次留下、这次没用上的图 (例如剧照变少) 删掉, 目录里只留 ``info.json`` 列着的."""
        with suppress(OSError), os.scandir(target) as entries:
            for entry in entries:
                if entry.name not in keep and is_cache_file_name(entry.name):
                    with suppress(OSError):
                        Path(entry.path).unlink()


def _read_image(path: Path) -> tuple[str | None, bytes | None]:
    """(fork, Q248) 下好的临时文件: 是图片就整份读回来 (核哈希与大小), 否则内容为 None."""
    mime = detect_media_type(path)
    return mime, (path.read_bytes() if is_image_mime(mime) else None)
