"""封面 / 海报的来源取舍: 排在 DMM 前面的来源, 图的宽高比要与 DMM 同种图一致才采用 (本 fork 新增, 见 docs/dev/lineage.md「图片来源取舍」).

判定发生在 ``pipeline`` 下载候选的过程中 (候选本来就要下载, 下完就有尺寸), 本模块只给判定与留痕, 不下载整张图:

- 候选是 DMM 的 (站键是 ``dmm``, 或网址在 DMM 图床上: 存档站与 r18.dev 给出的 DMM 图床地址同样算) 直接采用, 不读参照图;
- 否则找参照图: 候选表里按顺序第一张读得出尺寸、且高度不低于 ``MIN_REFERENCE_HEIGHT`` 的 DMM 图 (先量本地已有的文件,
  没有再用 ``WebClient.peek_bytes`` 只读文件头; 某个地址 404 就换下一个). 候选与参照图的宽高比相对差在容差内才采用;
- 没有可用的参照图时与标准比例比: 封面按 ``cover_check.JACKET_RATIO_MIN / MAX`` 的夹页范围, 海报按 ``poster_ratio`` 加海报容差;
- 候选自己读不出尺寸不采用 (``size_unknown``); 参照图碰上网络问题 (没应答 / 5xx) 时无从判断, 候选照原顺序采用并留痕 ``size_unavailable``.

被拒的候选排到后续回退的最后; 合格候选都下载失败时才轮到被拒的 (留痕 ``used_rejected_fallback``).
留痕按最终用上的那张图写 (``RatioTrace.notes``), 进第二层 ``field_values.steps``.
"""

import asyncio
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from io import BytesIO
from typing import TYPE_CHECKING, Protocol

import structlog

from ..crawlers.sites.dmm_cdn import HIGH_RES_CDN, PICS_CDN
from ..enums import SiteName
from ..sources import resource_context as rc
from .cover_check import JACKET_RATIO_MIN, jacket_ratio_max
from .images import probe_oriented_size
from .placeholders import is_placeholder_url
from .resource_store import IMAGE_FETCH_EGRESS, META_PLACEHOLDER

if TYPE_CHECKING:
    from ..net.http import WebClient
    from .resource_store import ResourceStore

logger = structlog.get_logger()

Size = tuple[int, int]

PEEK_BYTES = 64 * 1024
"""读尺寸先取的文件头长度; JPEG 的帧头在 EXIF / 色彩配置之后, 这一段够绝大多数图."""
PEEK_BYTES_RETRY = 1024 * 1024
"""第一段没解析出尺寸且已取满时再取一次的上限 (EXIF 缩略图 / 色彩配置很大的图)."""
PEEK_ATTEMPTS = 2
"""网络问题 (没应答 / 5xx) 时, 同一个地址最多读几次."""
PEEK_RETRY_DELAY = 1.0
MIN_REFERENCE_HEIGHT = 300
"""参照图的最小高度: DMM 的 ps 小图 (147x200 一类) 是 DMM 自己的裁法, 比例不能当标准."""

PEEK_METHOD = "PEEK"
SIZE_PROBE_KIND = "size_probe"
"""读尺寸的第一层记录: ``method`` 与 ``kind`` 都单独设, 逻辑键 ``(url, method)`` 与同网址的 GET / HEAD 行互不取代."""

_DMM = str(SiteName.DMM)
_DMM_CDN_PREFIXES = (f"{PICS_CDN}/", f"{HIGH_RES_CDN}/")


class RatioKind(StrEnum):
    JACKET = "jacket"
    """横版封套图 (``thumb_urls``)."""
    POSTER = "poster"
    """竖版海报 (``poster_urls``)."""


class RejectReason(StrEnum):
    RATIO_MISMATCH = "ratio_mismatch"
    """与 DMM 参照图的宽高比相差超过容差."""
    SIZE_UNKNOWN = "size_unknown"
    """读不出候选的尺寸, 无法确认."""
    NO_DMM_STANDARD_FAIL = "no_dmm_compare_standard_fail"
    """候选表里没有 DMM 的同种图, 与标准比例比不符."""
    DMM_SIZE_UNKNOWN_STANDARD_FAIL = "dmm_size_unknown_standard_fail"
    """有 DMM 的同种图但读不出 (或没有) 它的尺寸, 退而与标准比例比, 不符."""
    DMM_REF_TOO_SMALL_STANDARD_FAIL = "dmm_ref_too_small_standard_fail"
    """DMM 的图太小不作参照, 退而与标准比例比, 不符."""


BASIS_IS_DMM = "is_dmm"
BASIS_DMM_RATIO = "dmm_ratio_match"
BASIS_STANDARD = "standard_match"
BASIS_SIZE_UNAVAILABLE = "size_unavailable"
BASIS_USED_REJECTED_FALLBACK = "used_rejected_fallback"


def is_dmm(site: str | None, url: str | None = None) -> bool:
    """DMM 的同种图: 站键是 ``dmm`` (可带版次后缀 ``dmm:xxx``), 或网址在 DMM 图床 (``dmm_cdn``) 上.
    按网址认, 所以存档站 (``wayback_dmm``) 与 r18.dev 给出的 DMM 图床地址同样算, 不论它们的站键是什么."""
    if site is not None and site.split(":", 1)[0] == _DMM:
        return True
    return url is not None and url.startswith(_DMM_CDN_PREFIXES)


def ratio_of(size: Size) -> float:
    return size[0] / size[1]


def within(a: float, b: float, tolerance: float) -> bool:
    """``a`` 相对 ``b`` 的相对差不超过 ``tolerance``."""
    return b > 0 and abs(a / b - 1) <= tolerance


def meets_standard(kind: RatioKind, size: Size, *, poster_ratio: float, tolerance: float) -> bool:
    ratio = ratio_of(size)
    if kind is RatioKind.JACKET:
        return JACKET_RATIO_MIN <= ratio <= jacket_ratio_max()
    return within(ratio, poster_ratio, tolerance)


def _size_text(size: Size | None) -> str:
    return f"{size[0]}x{size[1]}" if size else "?"


def short_hash(url: str) -> str:
    """网址的短哈希, 留痕里区分同一个站的多张图."""
    return hashlib.sha256(url.encode()).hexdigest()[:8]


# --- 读尺寸 ---


class SizeStatus(StrEnum):
    OK = "ok"
    UNREADABLE = "unreadable"
    """拿到了字节 (或终址是占位图) 但读不出尺寸."""
    MISSING = "missing"
    """上游回了 4xx: 这张图不在那里."""
    UNAVAILABLE = "unavailable"
    """没拿到应答 (连接 / 超时 / 出站被拒 / 闸门不放行) 或 5xx: 网络问题, 无从判断."""


@dataclass(frozen=True)
class SizeResult:
    size: Size | None
    status: SizeStatus
    source: str | None = None
    """``local`` (资源库里已有的本地文件) / ``peek`` (只读文件头)."""
    http_status: int | None = None
    final_url: str | None = None


class SizeSource(Protocol):
    async def read(self, url: str) -> SizeResult: ...


class SizeReader:
    """网址 -> 尺寸: 先量资源库里已有的本地文件, 没有再只读文件头. 同一个读取器内同一网址只读一次; 读文件头的结果记进第一层."""

    def __init__(self, store: ResourceStore, client: WebClient) -> None:
        self._store = store
        self._client = client
        self._cache: dict[str, SizeResult] = {}

    async def read(self, url: str) -> SizeResult:
        if url not in self._cache:
            try:
                self._cache[url] = await self._read(url)
            except Exception as e:  # 读尺寸只是取舍的依据: 任何失败都按「无从判断」处理, 不能拖垮取图
                logger.warning("image size read failed", url=url, error=f"{type(e).__name__}: {e}")
                self._cache[url] = SizeResult(None, SizeStatus.UNAVAILABLE)
        return self._cache[url]

    async def _read(self, url: str) -> SizeResult:
        record = await self._store.get_by_url(url)
        # 本地那份是已知占位图 (打过标记或内容哈希命中) 时不拿来量尺寸, 改读远端
        if record is not None and not isinstance((record.meta or {}).get(META_PLACEHOLDER), dict):
            path = await self._store.resolve(url)
            if path is not None and path.is_file():
                size = await asyncio.to_thread(probe_oriented_size, path)
                if size is not None:
                    return SizeResult(size, SizeStatus.OK, "local")
        result = await self._peek(url)
        await self._note(url, result)
        return result

    async def _peek_once(self, url: str, limit: int) -> tuple[bytes | None, int | None, str | None]:
        data: bytes | None = None
        status: int | None = None
        final_url: str | None = None
        for attempt in range(PEEK_ATTEMPTS):
            peeked = await self._client.peek_bytes(url, limit, egress=IMAGE_FETCH_EGRESS)
            data, status, final_url = peeked.data, peeked.status, peeked.final_url
            if status is not None and status < 500:
                break
            if attempt + 1 < PEEK_ATTEMPTS:
                await asyncio.sleep(PEEK_RETRY_DELAY)
        return data, status, final_url

    async def _peek(self, url: str) -> SizeResult:
        data, status, final_url = await self._peek_once(url, PEEK_BYTES)
        if status is None or status >= 500:
            return SizeResult(None, SizeStatus.UNAVAILABLE, "peek", status, final_url)
        if data is None:
            return SizeResult(None, SizeStatus.MISSING, "peek", status, final_url)
        if final_url is not None and is_placeholder_url(final_url):
            logger.info("size probe landed on a placeholder", url=url, final_url=final_url)
            return SizeResult(None, SizeStatus.UNREADABLE, "peek", status, final_url)
        size = probe_oriented_size(BytesIO(data))
        if size is None and len(data) >= PEEK_BYTES:
            data, status, final_url = await self._peek_once(url, PEEK_BYTES_RETRY)
            if data is None:
                unavailable = status is None or status >= 500
                return SizeResult(
                    None, SizeStatus.UNAVAILABLE if unavailable else SizeStatus.MISSING, "peek", status, final_url
                )
            size = probe_oriented_size(BytesIO(data))
        if size is None:
            logger.info("image size unreadable from header", url=url)
            return SizeResult(None, SizeStatus.UNREADABLE, "peek", status, final_url)
        return SizeResult(size, SizeStatus.OK, "peek", status, final_url)

    @staticmethod
    async def _note(url: str, result: SizeResult) -> None:
        outcome = {
            SizeStatus.OK: rc.OUTCOME_SIZE_READ,
            SizeStatus.UNREADABLE: rc.OUTCOME_SIZE_UNREADABLE,
            SizeStatus.MISSING: rc.OUTCOME_SIZE_MISSING,
            SizeStatus.UNAVAILABLE: rc.OUTCOME_SIZE_UNAVAILABLE,
        }[result.status]
        await rc.note_resource_fetch(
            url,
            outcome,
            method=PEEK_METHOD,
            kind=SIZE_PROBE_KIND,
            http_status=result.http_status,
            detail={
                "width": result.size[0] if result.size else None,
                "height": result.size[1] if result.size else None,
                "status": result.status,
                "final_url": result.final_url,
            },
        )


# --- 判定与留痕 ---


@dataclass(frozen=True)
class Verdict:
    accept: bool
    basis: str | None = None
    reason: RejectReason | None = None
    ref_url: str | None = None
    ref_size: Size | None = None


@dataclass(frozen=True)
class _Reference:
    url: str | None = None
    size: Size | None = None
    unavailable: bool = False
    why: RejectReason = RejectReason.NO_DMM_STANDARD_FAIL
    """没有参照图时落到标准比例的理由 (仅标准比例不符时写进被拒原因)."""


class RatioJudge:
    """一种图 (封面或海报) 的判定器: 候选表固定, 参照图只找一次."""

    def __init__(
        self,
        kind: RatioKind,
        candidates: Sequence[str],
        sources: Mapping[str, str],
        reader: SizeSource,
        *,
        tolerance: float,
        poster_ratio: float,
    ) -> None:
        self.kind = kind
        self.sources = sources
        self._candidates = list(dict.fromkeys(u for u in candidates if u))
        self._reader = reader
        self._tolerance = tolerance
        self._poster_ratio = poster_ratio
        self._reference: _Reference | None = None

    def source_of(self, url: str) -> str | None:
        return self.sources.get(url)

    async def _find_reference(self) -> _Reference:
        if self._reference is not None:
            return self._reference
        dmm_urls = [u for u in self._candidates if is_dmm(self.sources.get(u), u)]
        unavailable = small = False
        found: _Reference | None = None
        for url in dmm_urls:
            res = await self._reader.read(url)
            if res.status is SizeStatus.UNAVAILABLE:
                unavailable = True
            elif res.status is SizeStatus.OK and res.size is not None:
                if res.size[1] < MIN_REFERENCE_HEIGHT:
                    small = True
                else:
                    found = _Reference(url, res.size)
                    break
        if found is None:
            if unavailable:
                found = _Reference(unavailable=True)
            elif small:
                found = _Reference(why=RejectReason.DMM_REF_TOO_SMALL_STANDARD_FAIL)
            elif dmm_urls:
                found = _Reference(why=RejectReason.DMM_SIZE_UNKNOWN_STANDARD_FAIL)
            else:
                found = _Reference()
        self._reference = found
        return found

    async def judge(self, url: str, size: Size | None) -> Verdict:
        """``size`` 是候选下载后量出的尺寸 (读不出为 ``None``)."""
        if is_dmm(self.sources.get(url), url):
            return Verdict(True, BASIS_IS_DMM)
        if size is None:
            return Verdict(False, reason=RejectReason.SIZE_UNKNOWN)
        ref = await self._find_reference()
        if ref.unavailable:
            return Verdict(True, BASIS_SIZE_UNAVAILABLE)
        if ref.size is not None:
            if within(ratio_of(size), ratio_of(ref.size), self._tolerance):
                return Verdict(True, BASIS_DMM_RATIO, ref_url=ref.url, ref_size=ref.size)
            return Verdict(False, reason=RejectReason.RATIO_MISMATCH, ref_url=ref.url, ref_size=ref.size)
        if meets_standard(self.kind, size, poster_ratio=self._poster_ratio, tolerance=self._tolerance):
            return Verdict(True, BASIS_STANDARD)
        return Verdict(False, reason=ref.why)


@dataclass(frozen=True)
class Rejection:
    url: str
    source: str | None
    size: Size | None
    reason: RejectReason
    ref_source: str | None = None
    ref_size: Size | None = None


@dataclass(frozen=True)
class Used:
    url: str
    source: str | None
    basis: str
    size: Size | None


@dataclass
class RatioTrace:
    """一种图的取舍记录: 被拒的候选与最终用上的那张."""

    kind: RatioKind
    rejected: list[Rejection] = field(default_factory=list)
    used: Used | None = None

    @property
    def rejected_urls(self) -> set[str]:
        return {r.url for r in self.rejected}

    def reject(self, judge: RatioJudge, url: str, size: Size | None, verdict: Verdict) -> None:
        if verdict.reason is None:
            raise ValueError("rejection without a reason")
        ref_source = judge.source_of(verdict.ref_url) if verdict.ref_url else None
        if verdict.ref_url and ref_source is None and is_dmm(None, verdict.ref_url):
            ref_source = _DMM
        self.rejected.append(Rejection(url, judge.source_of(url), size, verdict.reason, ref_source, verdict.ref_size))

    def use(self, judge: RatioJudge, url: str, size: Size | None, basis: str) -> None:
        self.used = Used(url, judge.source_of(url), basis, size)

    def use_rejected(self, judge: RatioJudge, url: str) -> bool:
        """最终用上的是一张被拒的候选 (合格的都没下到): 记 ``used_rejected_fallback``. 这张没被拒过时返回 False."""
        for item in self.rejected:
            if item.url == url:
                self.use(judge, url, item.size, BASIS_USED_REJECTED_FALLBACK)
                return True
        return False

    def notes(self, final_url: str | None) -> list[str]:
        """第二层 ``field_values.steps`` 追加的字符串, 只在最终用上的就是 ``used`` 那张时写 (走了裁切或别的来源就不写).

        ``ratio_gate:used:<站>:<依据>:<宽x高>:<网址短哈希>`` 与每个被换掉的
        ``ratio_gate:rejected:<站>:<原因>:<宽x高>:vs:<对照站>:<宽x高>:<网址短哈希>``. 没有任何被拒、且用的是 DMM 时没做过取舍, 不写."""
        used = self.used
        if used is None or final_url is None or used.url != final_url:
            return []
        if not self.rejected and used.basis == BASIS_IS_DMM:
            return []
        out = [f"ratio_gate:used:{used.source or '?'}:{used.basis}:{_size_text(used.size)}:{short_hash(used.url)}"]
        out.extend(
            f"ratio_gate:rejected:{r.source or '?'}:{r.reason}:{_size_text(r.size)}"
            f":vs:{r.ref_source or '-'}:{_size_text(r.ref_size)}:{short_hash(r.url)}"
            for r in self.rejected
        )
        return out


@dataclass(frozen=True)
class RatioGate:
    """``materialize_images`` 的取舍参数: 候选网址 -> 来源站键 (封面与海报各一张) 与两种容差. ``reader`` 留空用 ``SizeReader``."""

    thumb_sources: Mapping[str, str]
    poster_sources: Mapping[str, str]
    jacket_tolerance: float
    poster_tolerance: float
    reader: SizeSource | None = None
    demoted_sites: frozenset[str] = frozenset()
    """(本 fork) 身份核对里降级的站 (另一个商品): 它们的封面只在别的站都没有时兜底, 不能被提成主选 (``media.cover_orient``)."""
