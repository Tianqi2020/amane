"""封面 / 海报的来源取舍: 排在 DMM 前面的来源, 图的宽高比要与 DMM 同种图一致才采用 (本 fork 新增, 见 docs/dev/lineage.md「图片来源取舍」).

候选链来自引擎 (按字段来源顺序拼出的网址表), 取舍发生在下载之前:

- 候选的来源不是 DMM、且表里有 DMM 的同种图: 两张图的宽高比相对差在 ``tolerance`` 内才采用, 否则退回下一个来源 (通常就是 DMM);
- 表里没有 DMM 的同种图 (或读不到它的尺寸): 与标准比例比 -- 封面按 ``cover_check.JACKET_RATIO_MIN / MAX`` 的夹页范围,
  海报按 ``poster_ratio`` 加同一容差;
- 读不到候选的尺寸一律不采用 (``size_unknown``);
- DMM 自己排在前面时不判, 行为与原来一致.

读尺寸先看资源库里已有的本地文件, 没有再用 ``WebClient.peek_bytes`` 只取文件头 (走现有网络层: 限速、按站点闸门、证书校验、出站检查).
本模块只做取舍与留痕, 不下载整张图; 取舍结果以 ``steps`` 字符串进第二层 (``RatioChoice.notes``), 可直接按它统计.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from io import BytesIO
from typing import TYPE_CHECKING

import structlog

from ..enums import SiteName
from .cover_check import JACKET_RATIO_MAX, JACKET_RATIO_MIN
from .images import probe_oriented_size
from .resource_store import IMAGE_FETCH_EGRESS

if TYPE_CHECKING:
    from ..net.http import WebClient
    from .resource_store import ResourceStore

logger = structlog.get_logger()

Size = tuple[int, int]
Sizer = Callable[[str], Awaitable[Size | None]]

PEEK_BYTES = 64 * 1024
"""读尺寸先取的文件头长度; JPEG 的帧头在 EXIF / 色彩配置之后, 这一段够绝大多数图."""
PEEK_BYTES_RETRY = 1024 * 1024
"""第一段没解析出尺寸且已取满时再取一次的上限 (EXIF 缩略图 / 色彩配置很大的图)."""

_DMM = str(SiteName.DMM)


class RatioKind(StrEnum):
    JACKET = "jacket"
    """横版封套图 (``thumb_urls``)."""
    POSTER = "poster"
    """竖版海报 (``poster_urls``)."""


class RejectReason(StrEnum):
    RATIO_MISMATCH = "ratio_mismatch"
    """与 DMM 同种图的宽高比相差超过容差."""
    SIZE_UNKNOWN = "size_unknown"
    """读不到候选的尺寸, 无法确认."""
    NO_DMM_STANDARD_FAIL = "no_dmm_compare_standard_fail"
    """表里没有 DMM 的同种图, 与标准比例比不符."""
    DMM_SIZE_UNKNOWN_STANDARD_FAIL = "dmm_size_unknown_standard_fail"
    """有 DMM 的同种图但读不到它的尺寸, 退而与标准比例比, 不符."""


BASIS_FIRST_IS_DMM = "first_is_dmm"
BASIS_IS_DMM = "is_dmm"
BASIS_DMM_RATIO = "dmm_ratio_match"
BASIS_STANDARD = "standard_match"
BASIS_ALL_REJECTED = "all_rejected_kept_order"
BASIS_UNJUDGED = "unjudged"


def is_dmm(site: str | None) -> bool:
    """站键可带版次后缀 (``dmm:xxx``); 只认 DMM 本站, 存档站 (``wayback_dmm``) 不算."""
    return site is not None and site.split(":", 1)[0] == _DMM


def ratio_of(size: Size) -> float:
    return size[0] / size[1]


def within(a: float, b: float, tolerance: float) -> bool:
    """``a`` 相对 ``b`` 的相对差不超过 ``tolerance``."""
    return b > 0 and abs(a / b - 1) <= tolerance


def meets_standard(kind: RatioKind, size: Size, *, poster_ratio: float, tolerance: float) -> bool:
    ratio = ratio_of(size)
    if kind is RatioKind.JACKET:
        return JACKET_RATIO_MIN <= ratio <= JACKET_RATIO_MAX
    return within(ratio, poster_ratio, tolerance)


def _size_text(size: Size | None) -> str:
    return f"{size[0]}x{size[1]}" if size else "?"


@dataclass(frozen=True)
class Rejection:
    url: str
    source: str | None
    size: Size | None
    reason: RejectReason
    ref_url: str | None = None
    ref_source: str | None = None
    ref_size: Size | None = None


@dataclass
class RatioChoice:
    kind: RatioKind
    urls: list[str]
    """重排后的候选: 采用的在最前, 被换掉的移到尾部 (保序, 来源恢复后还能重试)."""
    chosen_url: str | None = None
    chosen_source: str | None = None
    chosen_size: Size | None = None
    basis: str = BASIS_UNJUDGED
    rejected: list[Rejection] = field(default_factory=list)

    def notes(self) -> list[str]:
        """第二层 ``field_values.steps`` 追加的字符串 (只在发生了取舍判断时有):

        ``ratio_gate:chosen:<站>:<依据>:<宽x高>`` 与每个被换掉的 ``ratio_gate:rejected:<站>:<原因>:<宽x高>:vs:<对照站>:<宽x高>``."""
        if self.basis in (BASIS_FIRST_IS_DMM, BASIS_UNJUDGED) and not self.rejected:
            return []
        out = [f"ratio_gate:chosen:{self.chosen_source or '?'}:{self.basis}:{_size_text(self.chosen_size)}"]
        out.extend(
            f"ratio_gate:rejected:{r.source or '?'}:{r.reason}:{_size_text(r.size)}:vs:{r.ref_source or '-'}:{_size_text(r.ref_size)}"
            for r in self.rejected
        )
        return out


async def choose_by_ratio(
    kind: RatioKind,
    urls: Sequence[str],
    sources: Mapping[str, str],
    sizer: Sizer,
    *,
    tolerance: float,
    poster_ratio: float,
) -> RatioChoice:
    """按候选顺序挑第一张合格的图; 只在需要时读尺寸 (首位就是 DMM、或空表时一次也不读)."""
    ordered = list(dict.fromkeys(u for u in urls if u))
    choice = RatioChoice(kind=kind, urls=ordered)
    if not ordered:
        return choice
    dmm_url = next((u for u in ordered if is_dmm(sources.get(u))), None)
    if is_dmm(sources.get(ordered[0])):
        choice.chosen_url, choice.chosen_source, choice.basis = ordered[0], sources.get(ordered[0]), BASIS_FIRST_IS_DMM
        return choice

    ref_size: Size | None = None
    ref_loaded = False
    for index, url in enumerate(ordered):
        source = sources.get(url)
        if is_dmm(source):
            choice.chosen_url, choice.chosen_source, choice.basis = url, source, BASIS_IS_DMM
            choice.chosen_size = ref_size if ref_loaded else None
            choice.urls = ordered[index:] + ordered[:index]
            return choice
        size = await sizer(url)
        if dmm_url is not None and size is not None and not ref_loaded:
            ref_size, ref_loaded = await sizer(dmm_url), True
        ref = (dmm_url, sources.get(dmm_url), ref_size) if dmm_url is not None else (None, None, None)
        reason: RejectReason | None
        basis = BASIS_STANDARD
        if size is None:
            reason = RejectReason.SIZE_UNKNOWN
        elif dmm_url is not None and ref_size is not None:
            reason = None if within(ratio_of(size), ratio_of(ref_size), tolerance) else RejectReason.RATIO_MISMATCH
            basis = BASIS_DMM_RATIO
        elif meets_standard(kind, size, poster_ratio=poster_ratio, tolerance=tolerance):
            reason = None
        else:
            reason = (
                RejectReason.DMM_SIZE_UNKNOWN_STANDARD_FAIL
                if dmm_url is not None
                else RejectReason.NO_DMM_STANDARD_FAIL
            )
        if reason is None:
            choice.chosen_url, choice.chosen_source, choice.chosen_size, choice.basis = url, source, size, basis
            choice.urls = ordered[index:] + ordered[:index]
            return choice
        choice.rejected.append(Rejection(url, source, size, reason, ref[0], ref[1], ref[2]))
    # 没有一张合格 (表里没有 DMM): 不丢候选, 保持原顺序由下游照旧处理, 留痕说明没有取舍依据.
    choice.chosen_url, choice.chosen_source, choice.basis = ordered[0], sources.get(ordered[0]), BASIS_ALL_REJECTED
    choice.chosen_size = choice.rejected[0].size
    return choice


@dataclass(frozen=True)
class RatioGate:
    """``materialize_images`` 的取舍参数: 候选网址 -> 来源站键 (封面与海报各一张) 与容差. ``sizer`` 留空用 ``SizeReader``."""

    thumb_sources: Mapping[str, str]
    poster_sources: Mapping[str, str]
    tolerance: float
    sizer: Sizer | None = None


class SizeReader:
    """网址 -> 尺寸: 先量资源库里已有的本地文件, 没有再只读文件头. 同一次取舍内同一网址只读一次."""

    def __init__(self, store: ResourceStore, client: WebClient) -> None:
        self._store = store
        self._client = client
        self._cache: dict[str, Size | None] = {}

    async def __call__(self, url: str) -> Size | None:
        if url not in self._cache:
            try:
                self._cache[url] = await self._read(url)
            except Exception as e:  # 读尺寸只是取舍的依据: 任何失败都按「读不到」处理, 不能拖垮取图
                logger.warning("image size read failed", url=url, error=f"{type(e).__name__}: {e}")
                self._cache[url] = None
        return self._cache[url]

    async def _read(self, url: str) -> Size | None:
        record = await self._store.get_by_url(url)
        if record is not None:
            path = self._store.full_path(record)
            if path.is_file():
                size = probe_oriented_size(path)
                if size is not None:
                    return size
        data = await self._client.peek_bytes(url, PEEK_BYTES, egress=IMAGE_FETCH_EGRESS)
        if data is None:
            return None
        size = probe_oriented_size(BytesIO(data))
        if size is None and len(data) >= PEEK_BYTES:
            data = await self._client.peek_bytes(url, PEEK_BYTES_RETRY, egress=IMAGE_FETCH_EGRESS)
            size = probe_oriented_size(BytesIO(data)) if data else None
        if size is None:
            logger.info("image size unreadable from header", url=url)
        return size
