"""(fork) 海报挑选的补充规则: 小图下限、高清来源优先、封套放宽后的裁切. 接入点在 ``pipeline._materialize_images``.

``pipeline`` 里原来有三条取海报的路, 其中两条只按候选顺序取第一张能用的, 不看大小 (封面被判不是封套时的 ``_acquire_front``;
类型不允许自动裁切时的 ``_acquire_first``), 预览缩略图 (147x200) 因此被物化成海报. 本模块给这几处补上:

- 候选清理 (``clean_poster_candidates``): 标准图床 (pics) 的 ``ps.jpg`` 和 javbus 的 ``/pics/thumb/`` 一律丢掉.
  高清图床 (aws) 的 ps 不按网址判小: 新作是 1032x1468 的真海报, 老作才是 147x200, 只能下载后量高度;
- 下限 (``scraping.poster_min_height``): 下载后高度不足就不当选, 继续往后找; 只有都不够高又不能裁切时才用小图兜底;
- 高清优先 (``scraping.poster_prefer_hires``): 当选的来源海报不到 ``HIRES_HEIGHT`` 时多试一张没试过的 aws ps;
- 书脊较厚或 4:3 的封套扫描图 (``CoverKind.JACKET_PADDED``) 只在找不到够高的来源海报时, 取右半面裁切 (``crop_padded_front``).
"""

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from PIL import Image

from .. import task_issues  # (fork)
from ..crawlers.sites.dmm_cdn import HIGH_RES_CDN, is_pics_preview_thumb
from .cover_check import is_front_shape
from .cover_ratio import short_hash
from .images import _save_jpeg, crop_poster, probe_oriented_size, probe_size
from .placeholders import extrafanart_kind, is_placeholder_url, is_preview_thumb_url
from .resource_store import unscaled_size

if TYPE_CHECKING:
    from collections.abc import Collection

    from ..net.http import WebClient
    from .cover_ratio import RatioJudge, RatioTrace
    from .placeholders import SizePolicy
    from .resource_store import ResourceStore

logger = structlog.get_logger()

HIRES_HEIGHT = 1000
"""当选的来源海报高度达到它就认为已经是高清, 不再多试 aws 的 ps."""
HIRES_GAIN = 1.5
"""换成高清候选要求: 它的高度至少是当选者的这么多倍."""
PREVIEW_HEIGHT = 200
"""站点预览缩略图的固定高度 (147x200)."""
SPINE_FRONT_SHARE = 0.47
"""厚书脊 / 4:3 封套扫描图里正面占整图宽度的比例: (宽 - 书脊) / 2. 不能按 0.7 × 高去裁, 那样会带进书脊."""

Size = tuple[int, int]


def _is_javbus_thumb(url: str) -> bool:
    return "javbus.com/pics/thumb/" in url.lower()


def is_aws_ps(url: str) -> bool:
    """高清图床上的 ``ps.jpg``: 可能是 1032x1468 的海报, 也可能是 147x200 的预览."""
    return url.startswith(f"{HIGH_RES_CDN}/") and url.lower().endswith("ps.jpg")


def clean_cover_candidates(urls: list[str]) -> list[str]:
    """网址一看就是「无图」占位 (``placeholders.is_placeholder_url``) 的候选不参与, 也不留在返回的候选里; 存量由下次刮削自然去掉."""
    return [u for u in urls if not is_placeholder_url(u)]


def clean_poster_candidates(urls: list[str], *, min_height: int) -> list[str]:
    """占位网址一律丢掉; ``min_height`` 大于 0 时再丢掉 pics 图床的 ps (固定 147x200) 和 javbus 的预览缩略图 (小预览图不下载, 清单 G146 / Q585)."""
    kept = clean_cover_candidates(urls)
    if min_height <= 0:
        return kept
    return [u for u in kept if not is_pics_preview_thumb(u) and not _is_javbus_thumb(u)]


def size_text(size: Size | None) -> str:
    return f"{size[0]}x{size[1]}" if size else "?"


@dataclass
class PickNotes:
    """海报取舍留痕: 追加进 ``ratio_notes["poster_urls"]``. 只在最终结果受到这些规则影响时才有内容."""

    items: list[str] = field(default_factory=list)

    def skipped_small(self, url: str, size: Size | None) -> None:
        self.items.append(f"poster_pick:skip_small:{size_text(size)}:{short_hash(url)}")

    def below_min_fallback(self, url: str, size: Size | None) -> None:
        self.items.append(f"poster_pick:below_min_fallback:{size_text(size)}:{short_hash(url)}")

    def hires(self, url: str, size: Size | None, old_url: str, old_size: Size | None) -> None:
        self.items.append(
            f"poster_pick:hires:{size_text(size)}:{short_hash(url)}:from:{size_text(old_size)}:{short_hash(old_url)}"
        )

    def cropped(self, mode: str, cover: str | None) -> None:
        self.items.append(f"poster_pick:crop_{mode}:{short_hash(cover) if cover else '-'}")


async def sizes_unscaled(store: ResourceStore, url: str, local: Path | None) -> Size | None:
    """已下载资源的尺寸 (超分过的按原始尺寸); 与 ``pipeline._sizes_unscaled`` 同口径."""
    if local is None:
        return None
    resource = await store.get_by_url(url)
    if resource is None:
        return probe_size(local)
    return unscaled_size(resource, local)


async def acquire_front_min_height(
    urls: list[str],
    store: ResourceStore,
    client: WebClient,
    *,
    poster_ratio: float,
    min_height: int,
    notes: PickNotes,
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
    sample_urls: Collection[str] = (),
) -> tuple[str | None, bool]:
    """``pipeline._acquire_front`` 加高度下限: 第一张竖版且高度不低于 ``min_height`` 的图; 找不到时返回第一张竖版小图 (兜底).

    返回 ``(url, below_min)``: ``below_min`` 为真表示返回的是不够高的兜底, 调用方有裁切路可走时应改裁切."""
    low: tuple[str, Size | None] | None = None
    for url in urls:
        local = await store.acquire(
            url,
            client,
            recheck_hours=recheck_hours,
            kind=extrafanart_kind(url) if url in sample_urls else "poster",
            size_policy=size_policy,
        )
        if local is None:
            continue
        shape = await asyncio.to_thread(probe_oriented_size, local)
        if shape is None or not is_front_shape(shape, poster_ratio=poster_ratio):
            continue
        size = await sizes_unscaled(store, url, local)
        if min_height <= 0 or (size is not None and size[1] >= min_height):
            return url, False
        notes.skipped_small(url, size)
        logger.info("poster below min height, trying next", url=url, size=size, min_height=min_height)
        # (fork, Q585) 按网址就认得出、量出来也确实是预览图的 (老作的 aws ps), 不拿来兜底
        preview = is_preview_thumb_url(url) and size is not None and size[1] <= PREVIEW_HEIGHT
        if low is None and not preview:
            low = (url, size)
    if low is None:
        return None, False
    return low[0], True


async def lift_to_min_height(
    urls: list[str],
    store: ResourceStore,
    client: WebClient,
    *,
    min_height: int,
    current: tuple[str, Size | None],
    notes: PickNotes,
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
    failed: set[str] | None = None,
) -> tuple[str, Size | None]:
    """``current`` (按顺序取到的第一张) 不够高时, 往后找第一张高度不低于 ``min_height`` 的候选; 都不够高时返回 ``current``."""
    winner, size = current
    if min_height <= 0 or (size is not None and size[1] >= min_height):
        return current
    notes.skipped_small(winner, size)
    for url in urls[urls.index(winner) + 1 :]:
        if failed is not None and url in failed:
            continue
        local = await store.acquire(url, client, recheck_hours=recheck_hours, kind="poster", size_policy=size_policy)
        if local is None:
            if failed is not None:
                failed.add(url)
            continue
        cand = await sizes_unscaled(store, url, local)
        if cand is not None and cand[1] >= min_height:
            return url, cand
        notes.skipped_small(url, cand)
    return current


async def hires_upgrade(
    urls: list[str],
    winner: str,
    winner_size: Size | None,
    store: ResourceStore,
    client: WebClient,
    *,
    poster_ratio: float,
    judge: RatioJudge | None,
    trace: RatioTrace | None,
    notes: PickNotes,
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
    failed: set[str] | None = None,
) -> tuple[str, Size | None]:
    """当选的来源海报不到 ``HIRES_HEIGHT`` 时, 最多再试一张 aws 的 ps: 高度 >= 当选者 × ``HIRES_GAIN``、竖版正面、过得了宽高比取舍才换.

    返回 ``(url, size)``; 不换时原样返回 ``(winner, winner_size)`` (尺寸量不出时不换)."""
    if winner_size is None or winner_size[1] >= HIRES_HEIGHT:
        return winner, winner_size
    candidate = next((u for u in urls if u != winner and is_aws_ps(u) and (failed is None or u not in failed)), None)
    if candidate is None:
        return winner, winner_size
    local = await store.acquire(candidate, client, recheck_hours=recheck_hours, kind="poster", size_policy=size_policy)
    if local is None:
        if failed is not None:
            failed.add(candidate)
        return winner, winner_size
    size = await sizes_unscaled(store, candidate, local)
    if size is None or size[1] < winner_size[1] * HIRES_GAIN or not is_front_shape(size, poster_ratio=poster_ratio):
        return winner, winner_size
    if judge is not None and trace is not None:
        verdict = await judge.judge(candidate, size)
        if not verdict.accept:
            trace.reject(judge, candidate, size, verdict)
            return winner, winner_size
        trace.use(judge, candidate, size, verdict.basis or "")
    notes.hires(candidate, size, winner, winner_size)
    logger.info("poster upgraded to hires", url=candidate, size=size, old=winner, old_size=winner_size)
    return candidate, size


def padded_front_box(width: int, height: int, *, poster_ratio: float) -> tuple[int, int, int, int]:
    """4:3 / 厚书脊封套扫描图里正面的裁切框 (左, 上, 右, 下): 取右侧 ``SPINE_FRONT_SHARE`` 的宽度、整张高度,
    再按 ``poster_ratio`` 居中收边 (太窄收上下, 太宽收左右). 只收不补."""
    front_w = max(1, round(width * SPINE_FRONT_SHARE))
    left = width - front_w
    right = width
    top = 0
    bottom = height
    if front_w / height < poster_ratio:
        target_h = max(1, min(height, round(front_w / poster_ratio)))
        top = (height - target_h) // 2
        bottom = top + target_h
    else:
        target_w = max(1, min(front_w, round(height * poster_ratio)))
        left = left + (front_w - target_w) // 2
        right = left + target_w
    return left, top, right, bottom


def crop_padded_front(thumb_path: Path, poster_path: Path, *, poster_ratio: float, jpeg_quality: int) -> bool:
    """见 ``padded_front_box``."""
    try:
        with Image.open(thumb_path) as img:
            width, height = img.size
            box = padded_front_box(width, height, poster_ratio=poster_ratio)
            poster_path.parent.mkdir(parents=True, exist_ok=True)
            _save_jpeg(img.crop(box), poster_path, jpeg_quality)
        return True
    except Exception as e:
        task_issues.warn("裁补边海报", thumb_path.name, e)
        logger.warning("padded poster crop failed", path=str(thumb_path), error=str(e))
        return False


def crop_from_cover(
    thumb_path: Path, poster_path: Path, *, padded: bool, poster_ratio: float, jpeg_quality: int
) -> bool:
    if padded:
        return crop_padded_front(thumb_path, poster_path, poster_ratio=poster_ratio, jpeg_quality=jpeg_quality)
    return crop_poster(thumb_path, poster_path, poster_ratio=poster_ratio, jpeg_quality=jpeg_quality)
