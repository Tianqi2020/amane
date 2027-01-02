"""刮削期按 ``download_resources`` 下载 / 裁剪 / 就地超分, 返回应写入 metadata 的 URL.

与整理到媒体库路径无关. 任一步失败不抛, 仅降级.
"""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..config import DownloadableResource
from ..crawlers.sites.dmm_cdn import is_pics_preview_thumb, same_image_key
from ..parsing import ContentType
from ..sr import get_preset_meta
from ..utils.settle import write_in_thread  # (fork)
from .cover_check import JACKET_RATIO_MAX, CoverKind, assess_cover, is_front_shape
from .cover_orient import (  # (fork) 封面横竖
    HD_BEATS_DVD_TIER,
    Orientation,
    Tier,
    arrange_cover,
    cached_sizes,
    digital_over_dvd_possible,
    hd_first,
    is_dmm_dvd,
    is_dmm_normal,
    is_hd_host,
    is_promo_banner,
    is_wider_than_jacket,
    lift_note,
    orientation_of,
    placeholder_urls,
    sample_jacket,
    usable_portrait,
)
from .cover_ratio import (  # (fork) 来源取舍
    BASIS_USED_REJECTED_FALLBACK,
    RatioGate,
    RatioJudge,
    RatioKind,
    RatioTrace,
    SizeReader,
    is_dmm,
    short_hash,
)
from .cover_watermark import clean_first, is_watermarked_url  # (fork) 封面水印
from .duga_cover import (  # (fork)
    EDITION_NOTE,
    CoverPick,
    clearly_larger,
    larger_cover,
    same_front,
    same_shape,
)
from .images import (
    CropRotation,
    allows_poster_crop,
    crop_box,
    crop_poster,
    format_crop_box_args,
    probe_oriented_size,
    probe_size,
    rotated_size,
    should_crop_poster,
    validate_crop_box,
)
from .placeholders import ResourceKind, extrafanart_kind, is_preview_thumb_url, size_policy_from_config
from .poster_pick import (  # (fork) 海报小图下限 / 高清优先 / 4:3 封套
    PickNotes,
    acquire_front_min_height,
    clean_cover_candidates,
    clean_poster_candidates,
    crop_from_cover,
    hires_upgrade,
    lift_to_min_height,
)
from .rejections import retry_requested, retry_scope  # (fork)
from .resource_store import RESOURCE_URL_PREFIX, VIDEO_KIND, internal_url_hash, is_user_import, unscaled_size
from .still_choice import EditionCompare  # (fork)
from .stills_round import VERDICT_TRANSIENT, ExtrafanartReport, drop_stamped  # (fork) 下架片剧照兜底 + javdb 水印
from .trailer_fallback import find_trailer, trailer_base  # (fork) 预告片备用来源

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from ..config import HotSettings, SrConfig
    from ..net.http import WebClient
    from .placeholders import SizePolicy
    from .resource_store import ResourceStore

logger = structlog.get_logger()


@dataclass
class MaterializedImages:
    # fanart 不是 metadata 字段 (整理时按 JAV 约定取 thumb), 不在此返回.

    poster_urls: list[str]
    thumb_urls: list[str]
    trailer_urls: list[str]
    origins: dict[str, str] = field(default_factory=dict)
    """物化产生的本地地址 -> 它出自的原始网址 (裁切出的海报指回被裁的封面); 原样保留的网址不在里面."""
    ratio_notes: dict[str, list[str]] = field(default_factory=dict)
    """来源取舍留痕: 字段名 (``thumb_urls`` / ``poster_urls``) -> ``RatioTrace.notes()``; 没做取舍判断、或最终用的不是判过的那张的字段不在里面."""
    borrowed_thumbs: dict[str, str] = field(default_factory=dict)  # (fork, Q625)
    """从剧照里认出来当封套用的网址 -> 它出自的站 (``cover_orient.sample_jacket``): 它不在任何来源的封面候选里, 调用方靠这张表认来源."""
    extrafanart_urls: dict[str, list[str]] | None = None  # (fork) 剧照按实际下到的站排序
    """实际下到剧照的站排到最前的分组 (与海报的 ``_winner_first`` 同理: 显示与写 NFO 取首组); 没下载剧照或没有站下到时为 ``None``, 调用方保持原样."""
    extrafanart_report: ExtrafanartReport | None = None  # (fork) 下架片剧照兜底
    """这次剧照下载的逐张结果 (没下载剧照时为 ``None``); 刮削按 ``all_gone`` 决定要不要请求只补剧照的兜底来源."""
    hd_compared: bool = False  # (fork)
    """高清大图的取舍这次做完了 (下不到的高清图里没有一时失败的); 刮削据此记进第二层, 之后不再为此重做图片."""
    cover_missing: bool = False  # (fork) 封面兜底
    """要下封面、封面没锁定, 却一张也没下到 (候选全部失效 / 占位 / 带水印 / 下载失败, 或没有候选); 刮削据此跑只补封面的回合."""
    portrait_cover: bool = False  # (fork) 竖图兜底
    """封套用的是海报那张竖版正面图 (一张横版封套都没拿到). 这时 ``cover_missing`` 仍为真, 兜底回合照样去找横版."""


async def _is_user_import_url(store: ResourceStore, url: str) -> bool:
    """内部 URL 指向用户手动导入的原件 (本 fork)."""
    if (internal := internal_url_hash(url)) is None or (found := await store.get_by_url_hash(internal)) is None:
        return False
    return is_user_import(found[0])


def _internal_url(store: ResourceStore, locator_url: str) -> str:
    return f"{RESOURCE_URL_PREFIX}/{store.url_hash(locator_url)}"


def _winner_first(urls: list[str], winner: str | None, demoted: Collection[str] = ()) -> list[str]:
    """成功者前置, 其余候选 (下载失败与未尝试的) 保序留在尾部, 供来源恢复后重试.
    ``demoted`` (比例不符被换掉的候选) 排在其余候选之后: 后续回退不能让它们抢在合格的候选前面."""
    rest = [u for u in urls if u != winner]
    return ([winner] if winner else []) + [u for u in rest if u not in demoted] + [u for u in rest if u in demoted]


def winner_site_first(groups: dict[str, list[str]] | None, winner: str | None) -> dict[str, list[str]] | None:
    """剧照分组: 实际下到图的站前置, 其余站保序随后. 无需调整 (没有 winner、不在分组里、已是首组) 返回 ``None``."""
    if not groups or winner is None or winner not in groups or next(iter(groups)) == winner:
        return None
    return {winner: groups[winner], **{k: v for k, v in groups.items() if k != winner}}


def _stills_groups(
    groups: dict[str, list[str]] | None, report: ExtrafanartReport | None
) -> dict[str, list[str]] | None:
    """(fork) 物化后的剧照分组: 实际下到图的站前置, 去掉带水印不采用的地址 (``stills_round.drop_stamped``); 都不用改时为 ``None``."""
    ordered = winner_site_first(groups, report.winner if report else None)
    return drop_stamped(ordered or groups, report.stamped if report else ()) or ordered


TRAILER_MAX_BYTES = 2 * 1024**3
"""预告片下载上限. 常见约 65-75 MB; 上限只挡上游谎报或失控的传输, 取远大于实际的 2 GiB."""


async def _acquire_first(
    urls: list[str],
    store: ResourceStore,
    client: WebClient,
    *,
    max_bytes: int | None = None,
    recheck_hours: float | None = None,
    kind: ResourceKind | None = None,
    size_policy: SizePolicy | None = None,
) -> tuple[str | None, Path | None]:
    """按序尝试候选, 命中即停. 候选是同一张图的回退链, 逐个下载只会把它在 Resource 里存成多份.

    视频候选已知「本机文件被主动清掉」(``known_offloaded``) 时同样停在这一条, 返回 ``(url, None)``:
    换下一个候选网址只会再下一份. 调用方按 ``url`` 把它当 winner 前置, 预告片网址原样留着.
    这一条先对全部候选扫一遍再下载: 已知被清的在后面的候选上, 也不能先去下前面那个新网址."""
    if kind == VIDEO_KIND:
        for url in urls:
            if await store.known_offloaded(url, kind=kind):
                logger.info("trailer known offloaded, not downloading again", url=url)
                return url, None
    for url in urls:
        local = await store.acquire(
            url, client, max_bytes=max_bytes, recheck_hours=recheck_hours, kind=kind, size_policy=size_policy
        )
        if local:
            return url, local
    return None, None


# 首选候选不是封套扫描图时的退路, 靠前的优先: 只有正面的还能当海报, 不是封套的至少还能当 fanart.
_COVER_FALLBACK_ORDER: tuple[CoverKind, ...] = (
    CoverKind.FRONT,
    CoverKind.JACKET_PADDED,  # (fork) 4:3 封套: 比不是封套的更有用 (可裁切)
    CoverKind.NOT_JACKET,
    CoverKind.UNREADABLE,
)


async def _hd_candidates_first(
    urls: list[str],
    store: ResourceStore,
    client: WebClient,
    *,
    kind: ResourceKind,
    size_policy: SizePolicy,
    excluded: Collection[str],
    front_ratio: float,
    jacket_tolerance: float,
    normal_long: Mapping[Tier, int] | None = None,
    unsettled: list[str] | None = None,
) -> list[str]:
    """(fork) 挑图之前把高清大图排到同档最前 (``cover_orient.hd_first``). 要比尺寸, 高清图与 DMM 普通图先下下来;
    高清图本来就排首位、或没有可比的普通图时不为此下载. 现用图是标准封套时换掉它之前要比对正面是同一幅画 (``same_front``).
    一时没下到的高清图记进 ``unsettled`` (这次不算比过); 作参照的 DMM 普通图 (没有 ``normal_long`` 兜底时) 一时没下到的也记;
    要与 DVD 封套比时, 配信版首张与 DVD 封套 (含普通尺寸) 一时没下到的也记."""
    hd_comparable = any(is_hd_host(u) for u in urls[1:]) and bool(normal_long or any(map(is_dmm_normal, urls)))
    dvd_check = digital_over_dvd_possible(urls)  # (fork) 配信版首张与 DVD 封套比正面
    if not hd_comparable and not dvd_check:
        return urls
    # 首张是现在用的图, 一并下下来比大小; 它本来就不提前 (降级 / 带水印) 时不当门槛, 不为此下载.
    # 别的来源只看缓存里已有的尺寸. (宣传横幅要下到尺寸才认得出, 照下.)
    front = [] if urls[0] in excluded else urls[:1]
    for url in dict.fromkeys([*front, *(u for u in urls if is_hd_host(u) or is_dmm_normal(u) or is_dmm_dvd(u))]):
        verdicts: list[str] = []
        await store.acquire(url, client, recheck_hours=None, kind=kind, size_policy=size_policy, verdict_out=verdicts)
        compared = (  # 缺了它比不成
            is_hd_host(url)
            or (hd_comparable and not normal_long and is_dmm_normal(url))
            or (dvd_check and (url == urls[0] or is_dmm_dvd(url)))
        )
        if unsettled is not None and compared and VERDICT_TRANSIENT in verdicts:
            unsettled.append(url)
    sizes = await cached_sizes(store, urls)
    files = {url: store.full_path(row) for url, row in (await store.rows_for(urls)).items()}

    def same_picture(current: str, candidate: str) -> bool:
        return (
            current in files
            and candidate in files
            and same_front(files[current], files[candidate], front_ratio=front_ratio)
        )

    return await asyncio.to_thread(
        hd_first,
        urls,
        sizes,
        excluded=excluded,
        normal_long=normal_long,
        same_picture=same_picture,
        jacket_tolerance=jacket_tolerance,
    )


async def _keep_current_cover(
    current: str,
    winner: tuple[str, Path],
    store: ResourceStore,
    client: WebClient,
    *,
    front_ratio: float,
    tolerance: float,
    recheck_hours: float | None,
    size_policy: SizePolicy,
    listed: bool,
) -> Path | None:
    """(fork) 现用封面 ``current`` 与新挑出的 ``winner`` 是同一画面 (宽高比相近、``duga_cover.same_front``: 背面打码、角标等小差别不算)、
    而新的不明显更大 (``clearly_larger``) 时返回现用图的本地文件; 否则 ``None`` (照换).
    ``listed`` 为假 (现用网址已掉出候选): 只认本地还在的文件, 不再向那个网址发请求."""
    local = (
        await store.acquire(current, client, recheck_hours=recheck_hours, kind="cover", size_policy=size_policy)
        if listed
        else await store.resolve(current)
    )
    if local is None:
        return None
    new_url, new_local = winner
    size = await _sizes_unscaled(store, current, local)
    new_size = await _sizes_unscaled(store, new_url, new_local)
    if size is None or new_size is None or clearly_larger(new_size, size) or is_promo_banner(current, size):
        return None
    if not same_shape(new_size, size, tolerance=tolerance):
        return None
    if not await asyncio.to_thread(same_front, local, new_local, front_ratio=front_ratio):
        return None
    logger.info("current cover kept, same picture and not clearly smaller", kept=current, over=new_url, size=size)
    return local


async def _downgrades_poster(
    store: ResourceStore, current: str, new: str, *, front_ratio: float, tolerance: float
) -> bool:
    """(fork) ``new`` 换掉现用海报 ``current`` 是不是降级: 两张本地都在、同一画面 (宽高比相近、``same_front``)、现用的明显更大.

    只读本地缓存, 不发请求; 任一张读不到、或画面不同 (换的是别的图) 返回假."""
    paths: list[Path] = []
    sizes: list[tuple[int, int]] = []
    for url in (current, new):
        if (internal := internal_url_hash(url)) is not None:
            found = await store.get_by_url_hash(internal)
            url = found[0].url if found else url
        local = await store.resolve(url)
        size = await _sizes_unscaled(store, url, local) if local is not None else None
        if local is None or size is None:
            return False
        paths.append(local)
        sizes.append(size)
    current_size, new_size = sizes
    if not clearly_larger(current_size, new_size) or is_promo_banner(current, current_size):
        return False
    if not same_shape(new_size, current_size, tolerance=tolerance):
        return False
    if not await asyncio.to_thread(same_front, paths[0], paths[1], front_ratio=front_ratio):
        return False
    logger.info("current poster kept, the new pick is the same picture but smaller", kept=current, over=new)
    return True


async def _acquire_cover(
    urls: list[str],
    store: ResourceStore,
    client: WebClient,
    *,
    poster_ratio: float,
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
    judge: RatioJudge | None = None,
    trace: RatioTrace | None = None,
    relaxed: bool = False,
    padded: bool = True,
) -> tuple[str | None, Path | None, CoverKind | None]:
    """按序找封套扫描图, 命中即停; 都不是时按 ``_COVER_FALLBACK_ORDER`` 退回.

    来源偶尔把剧照或宣传图当封面给出, 首张能下载就收下会让 fanart 与裁出的海报一起出错.
    只有首张不合格才会继续下载后面的候选, 合格的封面不多花请求.
    ``judge`` 给定时 (本 fork), 封套扫描图还要过宽高比取舍 (``cover_ratio``): 被拒的排在后续回退里非封套图之前、合格候选之后,
    合格候选都没下到才用它 (留痕 ``used_rejected_fallback``); 判定与最终采用的记进 ``trace``.
    例外: 有比封套更宽、且与 DMM 同种图比例一致的非封套图时 (DMM 自己给的就是 16:9 宣传图, 只在流媒体上架的片), 它排在被拒的封套图前面:
    与 DMM 比例不符的「封套」此时多半是别站拼出来的 (MGSTAGE 在正面图左边补标志凑成封套比例) 或别的商品 (DOD 光盘) 的封套.
    """
    fallback: tuple[str, Path, CoverKind] | None = None
    ratio_rejected: tuple[str, Path, tuple[int, int] | None] | None = None
    wide_matching: tuple[str, Path, tuple[int, int], str] | None = None  # (fork) 与 DMM 比例一致的宽图, 见上
    judged_images: set[str] = set()  # (fork) 已判不合格的 DMM 图的共同键: 另一个图床上的同一张图不再下载
    for url in urls:
        twin = same_image_key(url)
        if twin is not None and twin in judged_images:
            logger.debug("cover twin of a rejected image skipped", url=url)
            continue
        local = await store.acquire(url, client, recheck_hours=recheck_hours, kind="cover", size_policy=size_policy)
        if local is None:
            continue
        kind = await asyncio.to_thread(
            assess_cover, local, poster_ratio=poster_ratio, relaxed=relaxed, padded=padded
        )  # (fork) 封套放宽
        # 只在判出确定形状时记 (读不出来的 aws 图换标准图床也许能读): 否则会把本可用的同图跳过.
        if twin is not None and kind is not CoverKind.UNREADABLE:
            judged_images.add(twin)
        if kind is CoverKind.JACKET:
            if judge is not None and trace is not None:
                size = await asyncio.to_thread(probe_oriented_size, local)
                verdict = await judge.judge(url, size)
                if not verdict.accept:
                    trace.reject(judge, url, size, verdict)
                    logger.info(
                        "cover rejected by ratio", url=url, reason=verdict.reason, size=size, ref=verdict.ref_size
                    )
                    if ratio_rejected is None:
                        ratio_rejected = (url, local, size)
                    continue
                trace.use(judge, url, size, verdict.basis or "")
            if fallback is not None:
                logger.info("cover replaced", rejected=fallback[0], rejected_kind=fallback[2], chosen=url, kind=kind)
            return url, local, kind
        logger.info("cover is not a jacket scan", url=url, kind=kind)
        if judge is not None and trace is not None:
            # 本来就不合格的封面也留一条取舍记录 (参照 DMM 比例不符); 过了比例的 (DMM 自己也不是夹页) 不记
            size = await asyncio.to_thread(probe_oriented_size, local)
            verdict = await judge.judge(url, size)
            if not verdict.accept:
                trace.reject(judge, url, size, verdict)
            elif (
                wide_matching is None
                and kind is CoverKind.NOT_JACKET
                and size is not None
                and size[0] / size[1] > JACKET_RATIO_MAX
            ):
                wide_matching = (url, local, size, verdict.basis or "")
        if fallback is None or _COVER_FALLBACK_ORDER.index(kind) < _COVER_FALLBACK_ORDER.index(fallback[2]):
            fallback = (url, local, kind)
    if ratio_rejected is not None and wide_matching is not None and judge is not None and trace is not None:
        url, local, size, basis = wide_matching
        logger.info("rejected jacket loses to a wide cover matching dmm", rejected=ratio_rejected[0], chosen=url)
        trace.use(judge, url, size, basis)
        return url, local, CoverKind.NOT_JACKET
    if ratio_rejected is not None and judge is not None and trace is not None:
        url, local, size = ratio_rejected
        trace.use(judge, url, size, BASIS_USED_REJECTED_FALLBACK)
        return url, local, CoverKind.JACKET
    if fallback is None:
        return None, None, None
    if judge is not None and trace is not None:
        trace.use_rejected(judge, fallback[0])
    return fallback


# (fork) 来源取舍的海报判定, 见 ``cover_ratio``
async def _judged_poster(
    urls: list[str],
    winner: str,
    store: ResourceStore,
    client: WebClient,
    judge: RatioJudge,
    trace: RatioTrace,
    *,
    winner_size: tuple[int, int] | None = None,
    winner_measured: bool = False,
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
    front_ratio: float | None = None,
    thumb_height: int | None = None,
    skip_ratio: float = 0.9,
    failed: set[str] | None = None,
) -> tuple[str | None, tuple[int, int] | None]:
    """不裁切时要用的来源海报 (本 fork): 从前面挑出的 ``winner`` 起判宽高比, 合格就保留; 不合格只往后面的候选找, 不回头.

    - ``winner_measured``: ``winner_size`` 已经量过 (前面的挑选下载过它), 不再 acquire 它;
    - ``thumb_height`` 给定表示开着裁切、没找到合格的就会从封面裁: 后面的候选还要与 ``_tall_poster_candidate`` 同一口径够高
      (高度 / 封面高度 >= ``skip_ratio``), 都找不到时返回 ``(None, None)`` 让调用方裁切; 不给 (不能裁切) 时都不合格就用第一张被拒的;
    - ``front_ratio`` 给定时只收竖版正面图 (封面不是封套扫描图的路径);
    - ``failed`` 是本轮已下载失败的地址, 不再请求 (只是保险: 按 acquire 的缓存与失败记忆, 重复请求本来就不多发, 这里再挡一道).
    """
    failed = failed if failed is not None else set()
    rejected: tuple[str, tuple[int, int] | None] | None = None
    for url in urls[urls.index(winner) :]:
        if url in failed:
            continue
        if url == winner and winner_measured:
            size = winner_size
        else:
            local = await store.acquire(
                url, client, recheck_hours=recheck_hours, kind="poster", size_policy=size_policy
            )
            if local is None:
                failed.add(url)
                continue
            size = await _sizes_unscaled(store, url, local)
        if front_ratio is not None and not (size is not None and is_front_shape(size, poster_ratio=front_ratio)):
            continue
        if thumb_height and (size is None or size[1] / thumb_height < skip_ratio):
            continue
        verdict = await judge.judge(url, size)
        if verdict.accept:
            trace.use(judge, url, size, verdict.basis or "")
            return url, size
        trace.reject(judge, url, size, verdict)
        logger.info("poster rejected by ratio", url=url, reason=verdict.reason, size=size, ref=verdict.ref_size)
        if rejected is None:
            rejected = (url, size)
    if rejected is None or thumb_height:
        return None, None
    trace.use(judge, rejected[0], rejected[1], BASIS_USED_REJECTED_FALLBACK)
    return rejected


async def _acquire_front(
    urls: list[str],
    store: ResourceStore,
    client: WebClient,
    *,
    poster_ratio: float,
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
    sample_urls: Collection[str] = (),
) -> tuple[str | None, Path | None]:
    """按序找第一张竖版、可直接当海报的图; 横版的跳过. ``sample_urls`` 是借来当海报候选的剧照首张:
    它们按剧照的类别判大小 (DMM 的 ``-N.jpg`` 小样图本来就小), 其余按海报."""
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
        size = probe_oriented_size(local)
        if size is not None and is_front_shape(size, poster_ratio=poster_ratio):
            return url, local
    return None, None


def first_samples(extrafanart_urls: dict[str, list[str]] | None) -> list[str]:
    """各站剧照的第一张, 按站点优先级, 只取 DMM 的图 (``cover_ratio.is_dmm``: 站键是 dmm 或网址在 DMM 图床).
    封面不规范的条目, DMM 常把正面图放在剧照首位 (jp-1). (fork) 别的站的首张不是正面: MGS 的 ``cap_e_0`` 是演员定妆照,
    它的正面另有来源海报 (``pf_e``), 借来会让海报成了一张和封面无关的人像."""
    if not extrafanart_urls:
        return []
    return [urls[0] for site, urls in extrafanart_urls.items() if urls and is_dmm(site, urls[0])]


def sr_args_dict(cfg: SrConfig) -> dict:
    pm = get_preset_meta(cfg.preset)
    # scale 是实际放大倍数 (判裁切按它从盘上尺寸除回), 不是模型原生倍率.
    return {
        "preset": cfg.preset,
        "tool": pm.tool,
        "model": pm.model,
        "scale": cfg.outscale,
        "outscale": cfg.outscale,
        "native_scale": pm.scale,
        "output_format": cfg.output_format,
        "jpeg_quality": cfg.jpeg_quality,
    }


async def _sizes_unscaled(store: ResourceStore, locator: str | None, local: Path | None) -> tuple[int, int] | None:
    """取判裁切用的尺寸: 超分过的资源按记下的原始尺寸, 否则当场量盘上那份."""
    if locator is None or local is None:
        return None
    resource = await store.get_by_url(locator)
    if resource is None:
        return probe_size(local)
    return unscaled_size(resource, local)


async def _tall_poster_candidate(
    urls: list[str],
    store: ResourceStore,
    client: WebClient,
    *,
    thumb_height: int,
    skip_ratio: float,
    current: tuple[str | None, tuple[int, int] | None],
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
    failed: set[str] | None = None,
) -> tuple[str | None, tuple[int, int] | None]:
    """首位候选不够高时按优先级继续找, 命中即停, 返回选中的候选与尺寸.

    判据与 ``should_crop_poster`` 同一口径: 候选高度相对封面高度达到 ``skip_ratio`` 就不必裁切.
    返回 ``(url, size)``; 全部偏矮时返回原本的 ``current``, 由调用方裁切.
    """
    winner, size = current
    if thumb_height <= 0:
        return winner, size
    if size is not None and size[1] / thumb_height >= skip_ratio:
        return winner, size
    # winner 为 None 时 _acquire_first 已经把整张表试过一遍, 再走一遍只会让死链的请求数翻倍.
    if winner is None:
        return winner, size
    for url in urls[urls.index(winner) + 1 :]:
        local = await store.acquire(url, client, recheck_hours=recheck_hours, kind="poster", size_policy=size_policy)
        if local is None:
            if failed is not None:
                failed.add(url)  # (fork) 本轮下载失败的地址, 来源取舍的海报判定不再请求
            continue
        candidate = await _sizes_unscaled(store, url, local)
        if candidate is not None and candidate[1] / thumb_height >= skip_ratio:
            return url, candidate
    return winner, size


async def _larger_poster(
    url: str,
    current: str,
    store: ResourceStore,
    client: WebClient,
    recheck_hours: float | None,
    size_policy: SizePolicy,
) -> tuple[int, int] | None:
    """(fork) ``url`` 比现在要用的海报 ``current`` 明显大且宽高比相近时返回它的尺寸."""
    sizes: list[tuple[int, int]] = []
    for item in (current, url):
        local = await store.acquire(item, client, recheck_hours=recheck_hours, kind="poster", size_policy=size_policy)
        size = await _sizes_unscaled(store, item, local)
        if size is None:
            return None
        sizes.append(size)
    old, new = sizes
    return new if clearly_larger(new, old) and same_shape(new, old) else None


async def materialize_images(
    poster_urls: list[str],
    thumb_urls: list[str],
    trailer_urls: list[str],
    store: ResourceStore,
    client: WebClient,
    config: HotSettings,
    data_dir: Path,
    *,
    content_type: ContentType,
    extrafanart_urls: dict[str, list[str]] | None = None,
    fallback_poster_urls: Sequence[str] = (),
    ratio_gate: RatioGate | None = None,
    pin_thumb: bool = False,
    pin_poster: bool = False,
    revalidate_remote: bool = True,
    duga_covers: Sequence[str] = (),
    edition_covers: Sequence[str] = (),
    edition_posters: Mapping[str, str] | None = None,
    javdb_preview: Callable[[], Awaitable[str | None]] | None = None,  # (fork) javdb 预告按需取
    stills_other_edition: Collection[str] = (),  # (fork) 版次与文件不同的剧照组 (``still_choice.other_edition_keys``)
    stills_redrawn: Collection[str] | None = None,  # (fork) 其中画面会改的版次 (比不了画面时照样让位)
    current_cover: str | None = None,  # (fork) 库里现用的封面首张: 同一画面又不明显更小就留用
    current_stills: Sequence[str] = (),  # (fork) 库里现用那组剧照: 同一批画面又没有明显更好就留用
    current_poster: str | None = None,  # (fork) 库里现用的海报: 新挑的是同一画面但明显更小就留用
) -> MaterializedImages:
    """见 ``_materialize_images``. ``revalidate_remote`` 为假 (用缓存重刮, Q235) 时已下载的图不发 HEAD 核对远端, 本地有同网址的完好文件就直接复用. (fork) 预告片与剧照和封面 / 海报的挑选互不依赖, 开头就并行取:
    之前整条串行, 一部片约一半的时间在等预告片; 各主机的限速器照常约束 (不绕过), 剧照自身最多 ``EXTRAFANART_CONCURRENCY`` 张并发,
    预告片 1 个, 主流程出错时取消它们."""
    kinds = set(config.scraping.download_resources)
    recheck = config.scraping.resource_recheck_hours if revalidate_remote else None
    policy = size_policy_from_config(config.scraping)

    async def acquire_trailer() -> str | None:

        async def first_hit(urls: list[str]) -> str | None:
            winner, _ = await _acquire_first(urls, store, client, max_bytes=TRAILER_MAX_BYTES, kind=VIDEO_KIND)
            return winner

        # (fork) 备用来源: 其它清晰度 → 网页存档 → javdb
        return await find_trailer(
            trailer_urls, store, client, first_hit, max_bytes=TRAILER_MAX_BYTES, javdb_preview=javdb_preview
        )

    want_fanart = DownloadableResource.extrafanart in kinds and bool(extrafanart_urls)
    extrafanart_report = ExtrafanartReport() if want_fanart else None  # (fork) 下架片剧照兜底

    async def acquire_extrafanart() -> None:
        assert extrafanart_urls is not None
        await store.acquire_extrafanart(
            extrafanart_urls,
            list(extrafanart_urls.keys()),
            client,
            recheck_hours=recheck,
            size_policy=policy,
            archive_fallback=config.scraping.extrafanart_archive_fallback,  # (fork) 下架片剧照存档兜底
            report=extrafanart_report,  # (fork) 下架片剧照兜底
            other_edition=stills_other_edition,  # (fork)
            edition_compare=EditionCompare(
                redrawn=stills_redrawn,
                distance=config.scraping.stills_same_picture_distance,
                count=config.scraping.stills_compare_count,
            ),
            current=current_stills,  # (fork)
        )

    # 注意: 封面 / 海报挑选 (``_acquire_front`` 借用剧照首张当海报候选) 与剧照任务可能同时取同一网址; ``ResourceStore`` 按网址串行写入,
    # 后到的命中缓存, 不会重复下载或写坏.
    refetch = revalidate_remote or retry_requested()  # (fork) 外层 (用户要求重取图片) 已经开着的不关掉
    with retry_scope(refetch):  # (fork) 重新取图时不沿用拒收记录 (任务创建时带上当前上下文)
        trailer_task = asyncio.create_task(acquire_trailer()) if DownloadableResource.trailer in kinds else None
        fanart_task = asyncio.create_task(acquire_extrafanart()) if want_fanart else None
    try:
        with retry_scope(refetch):  # (fork)
            return await _materialize_images(
                poster_urls,
                thumb_urls,
                trailer_urls,
                store,
                client,
                config,
                data_dir,
                content_type=content_type,
                extrafanart_urls=extrafanart_urls,
                fallback_poster_urls=fallback_poster_urls,
                ratio_gate=ratio_gate,
                pin_thumb=pin_thumb,
                pin_poster=pin_poster,
                revalidate_remote=revalidate_remote,
                trailer_task=trailer_task,
                fanart_task=fanart_task,
                extrafanart_report=extrafanart_report,
                duga_covers=duga_covers,  # (fork)
                edition_covers=edition_covers,
                edition_posters=edition_posters,
                current_cover=current_cover,
                current_poster=current_poster,
            )
    except BaseException:
        background = [task for task in (trailer_task, fanart_task) if task is not None]
        for task in background:
            task.cancel()  # 已结束的无副作用
        # 全部收回 (含已带异常结束的), 免得「Task exception was never retrieved」
        await asyncio.gather(*background, return_exceptions=True)
        raise


async def _materialize_images(
    poster_urls: list[str],
    thumb_urls: list[str],
    trailer_urls: list[str],
    store: ResourceStore,
    client: WebClient,
    config: HotSettings,
    data_dir: Path,
    *,
    content_type: ContentType,
    extrafanart_urls: dict[str, list[str]] | None = None,
    fallback_poster_urls: Sequence[str] = (),
    ratio_gate: RatioGate | None = None,
    pin_thumb: bool = False,
    pin_poster: bool = False,
    revalidate_remote: bool = True,
    trailer_task: asyncio.Task[str | None] | None = None,
    fanart_task: asyncio.Task[None] | None = None,
    extrafanart_report: ExtrafanartReport | None = None,
    duga_covers: Sequence[str] = (),
    edition_covers: Sequence[str] = (),
    edition_posters: Mapping[str, str] | None = None,
    current_cover: str | None = None,  # (fork)
    current_poster: str | None = None,  # (fork)
) -> MaterializedImages:
    """仅下载集合内的类型; 未选中的保留聚合 URL.

    只能经 ``materialize_images`` 调用: 预告片 / 剧照的后台任务由它创建与收回, 直接调用时这两类不会下载.
    候选按序尝试, 命中即停; 未命中的候选保序留在尾部, 供来源恢复后重试.
    extrafanart 仅下载到 Resource; 站点分组里实际下到图的站由返回值的 ``extrafanart_urls`` 前置 (``winner_site_first``), 其余站保序随后.
    海报裁切只对 ``allows_poster_crop`` 放行的类型执行; 开启 ``verify_cover`` 时封面按
    ``_acquire_cover`` 挑选, 选不出封套扫描图就不裁切, 海报改取剧照首张或来源海报中的竖版图.
    ``fallback_poster_urls`` 是降级站 (同作品、不同商品) 的海报: 只在上面的流程走完海报仍是空的 (没有来源海报, 且裁切没成功、
    关了 ``crop_poster`` 或没开海报下载) 时作为最后的候选, 开着海报下载时按序下载, 没开时原样给地址; 裁切成功就不用.
    ``ratio_gate`` (本 fork) 给定且 ``verify_cover`` 生效时, 封面在下载挑选的过程里、海报在确定不裁切后按宽高比取舍来源
    (``cover_ratio``): 被换掉的候选排到表尾, 留痕按最终用上的那张写进返回值的 ``ratio_notes``. 没开该类下载时不判.
    """
    kinds = set(config.scraping.download_resources)
    crop_enabled = config.scraping.crop_poster and allows_poster_crop(content_type)
    verify_cover = config.scraping.verify_cover and allows_poster_crop(content_type)
    recheck = config.scraping.resource_recheck_hours if revalidate_remote else None
    policy = size_policy_from_config(config.scraping)
    min_height = config.scraping.poster_min_height  # (fork) 海报小图下限, 0 为关
    # (fork) 用户锁定的封面 / 海报 (手动导入或选定): 只用首张、原样保留顺序, 不清洗、不判比例、不换图、海报不裁
    pinned_thumbs = list(thumb_urls) if pin_thumb and thumb_urls else None
    pinned_posters = list(poster_urls) if pin_poster and poster_urls else None
    had_preview = any(map(is_pics_preview_thumb, poster_urls))  # (fork) 147x200 的 DMM 普通图, 下面会丢掉
    # (fork, Q585) 有没有下面会丢掉的小预览图: 只有它们时, 完整封套仍可裁
    dropped_preview = any(is_pics_preview_thumb(u) or is_preview_thumb_url(u) for u in poster_urls)
    if pinned_posters is None:
        poster_urls = clean_poster_candidates(
            poster_urls, min_height=min_height
        )  # (fork) 丢 pics 的 ps 和 javbus 预览缩略图
    thumb_urls = clean_cover_candidates(thumb_urls)  # (fork) 占位网址不当候选
    first_before = thumb_urls[0] if thumb_urls else None
    thumb_urls = clean_first(thumb_urls)  # (fork) 带水印的来源 (javdb) 排在干净候选后面, 先下干净的
    watermark_deferred = first_before if thumb_urls and thumb_urls[0] != first_before else None
    if pinned_thumbs is not None:
        thumb_urls, watermark_deferred = pinned_thumbs, None
    # (fork) 高清大图排同档最前: 挑封套、裁海报、挑来源海报都照这个顺序. 降级站与带水印的不提前.
    demoted_sites = ratio_gate.demoted_sites if ratio_gate is not None else frozenset()

    def not_promotable(urls: list[str], sources: Mapping[str, str]) -> set[str]:
        return {u for u in urls if is_watermarked_url(u) or sources.get(u, "").split(":", 1)[0] in demoted_sites}

    hd_unsettled: list[str] = []  # (fork) 一时没下到、这次比不成的封面
    hd_checked = False
    if pinned_thumbs is None and (DownloadableResource.thumb in kinds or DownloadableResource.poster in kinds):
        hd_checked = True
        thumb_urls = await _hd_candidates_first(
            thumb_urls,
            store,
            client,
            kind="cover",
            size_policy=policy,
            excluded=not_promotable(thumb_urls, ratio_gate.thumb_sources if ratio_gate is not None else {}),
            front_ratio=config.scraping.poster_ratio,
            jacket_tolerance=config.scraping.cover_ratio_tolerance,
            unsettled=hd_unsettled,
        )
    if pinned_posters is None and DownloadableResource.poster in kinds:
        poster_urls = await _hd_candidates_first(
            poster_urls,
            store,
            client,
            kind="poster",
            size_policy=policy,
            excluded=not_promotable(poster_urls, ratio_gate.poster_sources if ratio_gate is not None else {}),
            front_ratio=config.scraping.poster_ratio,
            jacket_tolerance=config.scraping.cover_ratio_tolerance,
            normal_long={Tier.PORTRAIT: 200} if had_preview else None,
        )
    thumb_candidates = thumb_urls[:1] if pinned_thumbs is not None else thumb_urls
    pick_notes = PickNotes()  # (fork)

    # (fork) 来源取舍: 封面在 ``_acquire_cover`` 里判, 海报在确定不裁切后判 (``_judged_poster``)
    thumb_judge: RatioJudge | None = None
    poster_judge: RatioJudge | None = None
    thumb_trace = RatioTrace(RatioKind.JACKET)
    poster_trace = RatioTrace(RatioKind.POSTER)
    if ratio_gate is not None and verify_cover:
        reader = ratio_gate.reader or SizeReader(store, client)
        poster_ratio = config.scraping.poster_ratio
        if DownloadableResource.thumb in kinds and pinned_thumbs is None:
            thumb_judge = RatioJudge(
                RatioKind.JACKET,
                thumb_urls,
                ratio_gate.thumb_sources,
                reader,
                tolerance=ratio_gate.jacket_tolerance,
                poster_ratio=poster_ratio,
            )
        if DownloadableResource.poster in kinds and pinned_posters is None:
            poster_judge = RatioJudge(
                RatioKind.POSTER,
                poster_urls,
                ratio_gate.poster_sources,
                reader,
                tolerance=ratio_gate.poster_tolerance,
                poster_ratio=poster_ratio,
            )

    async def acquire_thumb(judge: RatioJudge | None = None) -> tuple[str | None, Path | None, CoverKind | None]:
        # (fork) 锁定的图手上有就照用, 不做远端核对: 同网址换了内容也不自动替换 (D-18)
        thumb_recheck = None if pinned_thumbs is not None else recheck
        if verify_cover:
            return await _acquire_cover(
                thumb_candidates,
                store,
                client,
                poster_ratio=config.scraping.poster_ratio,
                recheck_hours=thumb_recheck,
                size_policy=policy,
                judge=judge,
                trace=thumb_trace if judge is not None else None,
                relaxed=min_height > 0,  # (fork) 封套放宽
                padded=content_type is ContentType.CENSORED,  # (fork) 4:3 封套 (宽高比 1.25~1.40) 只对有码片认
            )
        url, local = await _acquire_first(
            thumb_candidates, store, client, recheck_hours=thumb_recheck, kind="cover", size_policy=policy
        )
        return url, local, None

    # 下载 thumb. 裁切判据用超分前的尺寸: 超分就地放大盘上字节, 拿放大后的高度比会把来源海报一概判矮.
    want_thumb = DownloadableResource.thumb in kinds
    thumb_winner: str | None = None
    thumb_src: str | None = None
    thumb_local: Path | None = None
    thumb_kind: CoverKind | None = None
    if want_thumb:
        thumb_src, thumb_local, thumb_kind = await acquire_thumb(thumb_judge)
        thumb_winner = thumb_src
    # 裁剪需要 thumb 本地文件; 未选 thumb 下载时只为裁切临时 acquire. 判据要 poster 一起参与, 否则这一步
    # 下载的 thumb 没有任何消费者.
    if thumb_local is None and thumb_urls and crop_enabled and DownloadableResource.poster in kinds:
        thumb_src, thumb_local, thumb_kind = await acquire_thumb()
    # 封面不是封套扫描图时仍可当 fanart, 但从它右侧裁出的不是海报; 来源的海报候选多半也由它缩出.
    # 读不出的封面无从判断形状, 照旧走原流程 (裁切会自行失败降级).
    # (fork) 库里现用的封面与新挑出的是同一画面、新的又不明显更大: 留用现用这张 (只换网址没有意义). 在比更大同图之前做,
    # 之后 DUGA / 版次官网照常拿它比: 明显更大的同图仍会换上.
    kept_current: str | None = None
    if (
        current_cover is not None
        and pinned_thumbs is None
        and thumb_winner is not None
        and thumb_local is not None
        and current_cover != thumb_winner
        and current_cover
        not in not_promotable([current_cover], ratio_gate.thumb_sources if ratio_gate is not None else {})
    ):
        kept = await _keep_current_cover(
            current_cover,
            (thumb_winner, thumb_local),
            store,
            client,
            front_ratio=config.scraping.poster_ratio,
            tolerance=config.scraping.cover_ratio_tolerance,
            recheck_hours=recheck,
            size_policy=policy,
            listed=current_cover in (*thumb_urls, *edition_covers, *duga_covers),
        )
        if kept is not None:
            thumb_urls = _winner_first(thumb_urls, thumb_winner, thumb_trace.rejected_urls)  # 新挑的紧跟在它后面
            thumb_src = thumb_winner = kept_current = current_cover
            thumb_local = kept
    cover_rejected = thumb_kind in (CoverKind.NOT_JACKET, CoverKind.JACKET_PADDED)  # (fork) 4:3 封套同样不直接裁切
    padded_cover = thumb_kind is CoverKind.JACKET_PADDED and thumb_local is not None and config.scraping.crop_poster
    low_pick: tuple[str, tuple[int, int] | None] | None = None  # (fork) 不够高又没得换时兜底用的小图, 没裁切时留痕
    force_crop: str | None = None  # (fork) 来源海报全是小图时改从封面裁: "padded" 右半面 / "jacket" 整套封套
    if cover_rejected:
        crop_enabled = False
        logger.warning("no jacket scan among covers, poster not cropped", cover=thumb_src, kind=thumb_kind)
    thumb_size = await _sizes_unscaled(store, thumb_src, thumb_local)
    # (fork) 同一张封面有更大的版次官网图 / DUGA 图: 换成它, 海报要裁时也从它裁. 先官网后 DUGA (换上官网图后 DUGA 要更大才再换).
    # ``thumb_size`` 仍是原来那张的: 海报用来源的还是裁的, 取舍不因此改变.
    ratio_thumb = thumb_winner
    larger_notes: list[str] = []
    edition_pick: str | None = kept_current if kept_current in edition_covers else None

    async def larger_picks(current: tuple[str, Path, tuple[int, int]]) -> list[tuple[str, CoverPick]]:
        """(fork) 先版次官网后 DUGA, 返回依次换上的 (留痕前缀, 图); 比对留痕并进 ``larger_notes``."""
        picks: list[tuple[str, CoverPick]] = []
        for note, covers in ((EDITION_NOTE, edition_covers), ("duga_cover", duga_covers)):
            if not covers:
                continue
            pick, notes = await larger_cover(
                covers, current, store, client, recheck_hours=recheck, size_policy=policy, note=note
            )
            larger_notes.extend(notes)
            if pick is not None:
                picks.append((note, pick))
                current = (pick.url, pick.local, pick.size)
        return picks

    if pinned_thumbs is None and thumb_winner and thumb_local and thumb_size:
        for note, pick in await larger_picks((thumb_winner, thumb_local, thumb_size)):
            thumb_urls = _winner_first(thumb_urls, thumb_winner, thumb_trace.rejected_urls)  # 原封面紧跟在它后面
            thumb_src = thumb_winner = pick.url
            thumb_local = pick.local
            if note == EDITION_NOTE:
                edition_pick = pick.url
    # (fork) 锁定的封面是用户手动导入的而海报没锁: 海报一律从这张封面裁, 不用来源海报 (能裁时).
    # 选定的来源封面不强制: 来源海报可能比裁出的清晰, 照常按高度取舍.
    crop_from_pinned = bool(
        pinned_thumbs is not None
        and pinned_posters is None
        and crop_enabled
        and thumb_local
        and await _is_user_import_url(store, pinned_thumbs[0])
    )

    origins: dict[str, str] = {}
    # 下载 poster; 候选偏矮则从 thumb 裁剪.
    poster_winner: str | None = None
    poster_candidate_local: Path | None = None
    result_poster_urls = list(poster_urls)
    cand_size: tuple[int, int] | None = None
    poster_failed: set[str] = set()
    crop_fallback_winner: str | None = None  # 来源海报都不合格改走裁切、裁切又失败时放回首位的那张
    sizes_measured = False
    if crop_from_pinned:
        pass
    elif pinned_posters is not None and DownloadableResource.poster in kinds:
        poster_winner, _ = await _acquire_first(  # (fork) 锁定: 不做远端核对 (D-18)
            poster_urls[:1], store, client, recheck_hours=None, kind="poster", size_policy=policy
        )
    elif DownloadableResource.poster in kinds and cover_rejected:
        # 剧照首张在前: 来源的海报候选通常是从同一张不规范封面缩出的.
        samples = first_samples(extrafanart_urls)
        if min_height > 0:  # (fork) 带高度下限
            poster_winner, front_below_min = await acquire_front_min_height(
                samples + poster_urls,
                store,
                client,
                poster_ratio=config.scraping.poster_ratio,
                min_height=min_height,
                notes=pick_notes,
                recheck_hours=recheck,
                size_policy=policy,
                sample_urls=frozenset(samples),
            )
            if front_below_min and padded_cover:
                crop_fallback_winner, poster_winner, force_crop = poster_winner, None, "padded"
            elif front_below_min and poster_winner is not None:
                low_pick = (poster_winner, None)
        else:
            poster_winner, _ = await _acquire_front(
                samples + poster_urls,
                store,
                client,
                poster_ratio=config.scraping.poster_ratio,
                recheck_hours=recheck,
                size_policy=policy,
                sample_urls=frozenset(samples),
            )
        if poster_winner is None and force_crop is None and padded_cover and min_height > 0:
            force_crop = "padded"  # (fork) 没有可用的来源海报: 4:3 封套取右半面
        if poster_winner is None and force_crop is None:
            logger.warning("no portrait poster found", cover=thumb_src)
    elif DownloadableResource.poster in kinds:
        poster_winner, poster_candidate_local = await _acquire_first(
            poster_urls, store, client, recheck_hours=recheck, kind="poster", size_policy=policy
        )
        cand_size = await _sizes_unscaled(store, poster_winner, poster_candidate_local)
        sizes_measured = True
        # 首位偏矮时按优先级继续找够高的候选: 字段优先级只决定尝试顺序, 不保证首位就是这批里最高的.
        if crop_enabled and thumb_size is not None:
            poster_winner, cand_size = await _tall_poster_candidate(
                poster_urls,
                store,
                client,
                thumb_height=thumb_size[1],
                skip_ratio=config.scraping.poster_crop_skip_ratio,
                current=(poster_winner, cand_size),
                recheck_hours=recheck,
                size_policy=policy,
                failed=poster_failed,
            )
        if min_height > 0 and poster_winner is not None and cand_size is not None and cand_size[1] < min_height:
            # (fork) 来源海报偏小 (预览缩略图 / 小图): 往后找够高的; 没有时能裁就裁, 不能裁才用小图兜底
            poster_winner, cand_size = await lift_to_min_height(
                poster_urls,
                store,
                client,
                min_height=min_height,
                current=(poster_winner, cand_size),
                notes=pick_notes,
                recheck_hours=recheck,
                size_policy=policy,
                failed=poster_failed,
            )
            if (
                cand_size is not None
                and cand_size[1] < min_height
                and not crop_enabled
                and config.scraping.crop_poster
                and thumb_local is not None
                and await asyncio.to_thread(
                    assess_cover, thumb_local, poster_ratio=config.scraping.poster_ratio, relaxed=True
                )
                is CoverKind.JACKET
            ):
                crop_fallback_winner, poster_winner, cand_size, force_crop = poster_winner, None, None, "jacket"
            elif cand_size is not None and cand_size[1] < min_height:
                low_pick = (poster_winner, cand_size)
        # (fork, Q585) 候选只有小预览图 (已丢掉) 或都没下到: 封面是完整封套就从它裁, 和以前「来源海报全是小图」一样
        if (
            poster_winner is None
            and force_crop is None
            and dropped_preview
            and min_height > 0
            and not crop_enabled
            and config.scraping.crop_poster
            and thumb_local is not None
            and await asyncio.to_thread(
                assess_cover, thumb_local, poster_ratio=config.scraping.poster_ratio, relaxed=True
            )
            is CoverKind.JACKET
        ):
            force_crop = "jacket"

    # (fork) 确定不裁切、要用来源海报之后才判宽高比 (会裁切的不判、不读参照图). 从前面挑出的那张起判, 合格就保留, 不合格只往后找
    # (开着裁切时后面的还要够高), 都找不到就裁切; 改走裁切时留痕在输出时丢掉.
    crop_possible = bool(crop_enabled and thumb_local and thumb_size is not None and thumb_size[1] > 0)
    if (
        poster_judge is not None
        and not crop_from_pinned
        and poster_winner is not None
        and poster_winner in poster_urls
        and force_crop is None  # (fork)
        and not (
            crop_enabled
            and thumb_local
            and should_crop_poster(thumb_size, cand_size, skip_ratio=config.scraping.poster_crop_skip_ratio)
        )
    ):
        judged_url, judged_size = await _judged_poster(
            poster_urls,
            poster_winner,
            store,
            client,
            poster_judge,
            poster_trace,
            winner_size=cand_size,
            winner_measured=sizes_measured,
            recheck_hours=recheck,
            size_policy=policy,
            front_ratio=config.scraping.poster_ratio if cover_rejected else None,
            thumb_height=thumb_size[1] if crop_possible and thumb_size is not None else None,
            skip_ratio=config.scraping.poster_crop_skip_ratio,
            failed=poster_failed,
        )
        if judged_url is not None:
            poster_winner, cand_size = judged_url, judged_size
        elif crop_possible:
            crop_fallback_winner = poster_winner
            poster_winner, cand_size = None, None  # 来源海报都不合格: 改从封面裁切

    # (fork) 封面本身就是竖版正面图: 不从它上面裁. 来源海报比它矮 (原本会裁) 时, 它够高就直接当海报, 不够就留来源海报.
    front_cover = thumb_kind is CoverKind.FRONT and not crop_from_pinned and pinned_posters is None
    if (
        front_cover
        and DownloadableResource.poster in kinds
        and crop_enabled
        and thumb_src
        and thumb_size
        and should_crop_poster(thumb_size, cand_size, skip_ratio=config.scraping.poster_crop_skip_ratio)
        and (poster_winner is None or thumb_size[1] >= min_height)
    ):
        poster_winner, cand_size, low_pick = thumb_src, thumb_size, None
    if front_cover:
        crop_enabled = False

    will_crop = bool(
        pinned_posters is None
        and thumb_local
        and (
            crop_from_pinned
            or force_crop is not None
            or (
                crop_enabled
                and should_crop_poster(thumb_size, cand_size, skip_ratio=config.scraping.poster_crop_skip_ratio)
            )
        )
    )
    if (  # (fork) 当选的来源海报不到 1000 高时, 多试一张没试过的 aws ps
        config.scraping.poster_prefer_hires
        and pinned_posters is None
        and not will_crop
        and poster_winner is not None
        and poster_winner in poster_urls
        and DownloadableResource.poster in kinds
    ):
        poster_winner, cand_size = await hires_upgrade(
            poster_urls,
            poster_winner,
            cand_size,
            store,
            client,
            poster_ratio=config.scraping.poster_ratio,
            judge=poster_judge,
            trace=poster_trace if poster_judge is not None else None,
            notes=pick_notes,
            recheck_hours=recheck,
            size_policy=policy,
            failed=poster_failed,
        )
        if low_pick is not None and cand_size is not None and cand_size[1] >= min_height:
            low_pick = None

    # (fork) 换上了版次官网封面、而要用的来源海报明显比同一快照的官网海报小: 改用官网那张 (同一封套的正面). 要裁时从大封面裁, 不用换.
    official_poster = (edition_posters or {}).get(edition_pick) if edition_pick is not None else None
    if (
        official_poster is not None
        and DownloadableResource.poster in kinds
        and pinned_posters is None
        and not will_crop
        and poster_winner is not None
        and poster_winner != official_poster
    ):
        larger = await _larger_poster(official_poster, poster_winner, store, client, recheck, policy)
        if larger is not None:
            poster_winner, cand_size, low_pick = official_poster, larger, None

    if DownloadableResource.poster in kinds:
        if will_crop and thumb_local:
            ratio = config.scraping.poster_ratio
            padded = force_crop == "padded"
            args = f"{ratio:.4f}:padded" if padded else f"{ratio:.4f}"
            local_thumb = thumb_local

            async def crop_producer(dest: Path) -> bool:
                # (fork) 整张解码再编码, 放线程做; 取消时等线程写完, 临时文件才不会删在它前面
                if force_crop is None:
                    return await write_in_thread(crop_poster)(
                        local_thumb, dest, poster_ratio=ratio, jpeg_quality=config.scraping.jpeg_quality
                    )
                return await write_in_thread(crop_from_cover)(
                    local_thumb, dest, padded=padded, poster_ratio=ratio, jpeg_quality=config.scraping.jpeg_quality
                )

            crop_src = thumb_src or ""
            if (internal := internal_url_hash(crop_src)) is not None and (
                found := await store.get_by_url_hash(internal)
            ):
                crop_src = found[
                    0
                ].url  # (fork) 内部 URL (用户导入 / 选定的封面) 按底层 locator 记派生, 与手动裁切同一份缓存
            crop_res = await store.acquire_derived(crop_src, "crop", args, crop_producer)
            if crop_res:
                result_poster_urls = [_internal_url(store, crop_res.url)]
                origins[result_poster_urls[0]] = thumb_src or ""
                if force_crop is not None:
                    pick_notes.cropped(force_crop, thumb_src)
            else:
                result_poster_urls = _winner_first(
                    poster_urls, poster_winner or crop_fallback_winner, poster_trace.rejected_urls
                )
        else:
            result_poster_urls = _winner_first(poster_urls, poster_winner, poster_trace.rejected_urls)
        if not result_poster_urls and fallback_poster_urls:
            fallback = list(fallback_poster_urls)
            fallback_winner, _ = await _acquire_first(
                fallback, store, client, recheck_hours=recheck, kind="poster", size_policy=policy
            )
            result_poster_urls = _winner_first(fallback, fallback_winner)
    elif not result_poster_urls and fallback_poster_urls:
        result_poster_urls = list(fallback_poster_urls)  # 没开海报下载: 不下载, 原样给地址 (与没物化成的路径一致)

    # 预告片与剧照在 ``materialize_images`` 开头已并行启动, 这里只等结果 (剧照: 按站点优先级, 有结果即停).
    trailer_winner = await trailer_task if trailer_task is not None else None
    # (fork) 备用来源用上的地址不在表里: 记下出自哪个原址
    if (
        trailer_winner is not None
        and trailer_winner not in trailer_urls
        and (base := trailer_base(trailer_winner, trailer_urls))
    ):
        origins[trailer_winner] = base
    if fanart_task is not None:
        await fanart_task

    ordered_thumbs = (
        list(pinned_thumbs)
        if pinned_thumbs is not None
        else _winner_first(thumb_urls, thumb_winner, thumb_trace.rejected_urls)
    )
    orient_notes: list[str] = []  # (fork)
    no_cover = False  # (fork) 只有竖图, 封套留空
    if want_thumb and ordered_thumbs and pinned_thumbs is None:
        # (fork) 竖图不当封套 (``cover_orient.arrange_cover``): 有横图提到最前; 一张都没有时封套留空, 最大的竖图当海报.
        # 16:9 这类比 DVD 封套宽的排在 DVD 封套后面, 这条只在验封面时做 (没有封套的类型、关了封面校验的照旧首张即用).
        sizes = await cached_sizes(store, ordered_thumbs[:1])
        front = sizes[ordered_thumbs[0]]
        if (
            is_promo_banner(ordered_thumbs[0], front)
            or orientation_of(front) is Orientation.PORTRAIT
            or (verify_cover and (is_wider_than_jacket(front) or HD_BEATS_DVD_TIER))
        ):
            # 类型不验封面时只下过首张: 其余的补下了才知道横竖 (下过的直接用缓存)
            for url in ordered_thumbs[1:]:
                await store.acquire(url, client, recheck_hours=None, kind="cover", size_policy=policy)
            sizes = await cached_sizes(store, ordered_thumbs)
            posters_open = DownloadableResource.poster in kinds and pinned_posters is None
            real = [u for u in ordered_thumbs if not is_promo_banner(u, sizes.get(u))]  # 宣传横幅不算横图封套
            if (
                posters_open
                and real
                and orientation_of(sizes.get(real[0])) is Orientation.PORTRAIT
                and not any(orientation_of(sizes.get(u)) is Orientation.LANDSCAPE for u in real)
            ):
                for url in result_poster_urls:
                    await store.acquire(url, client, recheck_hours=None, kind="poster", size_policy=policy)
                sizes = {**await cached_sizes(store, result_poster_urls), **sizes}
            sources = ratio_gate.thumb_sources if ratio_gate is not None else {}
            poster_sources = ratio_gate.poster_sources if ratio_gate is not None else {}
            demoted = ratio_gate.demoted_sites if ratio_gate is not None else frozenset()
            barred = thumb_trace.rejected_urls | {
                u for u in ordered_thumbs if sources.get(u, "").split(":", 1)[0] in demoted
            }
            # (fork) 带水印的来源 (javdb): 有干净的图可用时提前也不提它 (见 ``cover_watermark``)
            have = {u for u, size in sizes.items() if size is not None}
            if any(u in have and not is_watermarked_url(u) for u in ordered_thumbs):
                barred |= {u for u in ordered_thumbs if is_watermarked_url(u)}
            arranged = arrange_cover(
                ordered_thumbs,
                result_poster_urls,
                sizes,
                thumb_barred=barred,
                poster_barred=barred
                | poster_trace.rejected_urls
                | set(fallback_poster_urls)
                | {u for u in result_poster_urls if poster_sources.get(u, "").split(":", 1)[0] in demoted}
                | {u for u in result_poster_urls if is_watermarked_url(u)},
                # 占位图, 以及没有本地文件且判定不采用的 (首次下载就拒收的没有资源行, 占位标记查不到)
                placeholders=await placeholder_urls(store, ordered_thumbs)
                | {u for u in ordered_thumbs if sizes.get(u) is None and store.not_adopted(u)},
            )
            ordered_thumbs, no_cover = arranged.thumbs, arranged.no_cover
            if arranged.posters is not None and posters_open:
                result_poster_urls = arranged.posters
            if (lift := arranged.lift) is not None:
                orient_notes.append(lift_note(lift, source=sources.get(lift.url), url_hash=short_hash(lift.url)))
                logger.info("cover lifted to jacket", url=lift.url, over=lift.front, size=lift.size)
            elif arranged.posters is not None:
                logger.info("no landscape cover, portraits not used as cover", poster=result_poster_urls[:1])
    # (fork, Q625) 没有横版封套候选, 或首张是比 DVD 封套宽的 (16:9 排在 DVD 封套后面): DMM 剧照首张是本片的封套扫描图就用它
    # (正面要与竖版封面是同一幅画). 借到的照常再比版次官网 / DUGA 的大图.
    borrowed: dict[str, str] = {}
    if want_thumb and pinned_thumbs is None:
        wide_first = False
        if verify_cover and ordered_thumbs:
            wide_first = is_wider_than_jacket((await cached_sizes(store, ordered_thumbs[:1]))[ordered_thumbs[0]])
        if no_cover or thumb_winner is None or wide_first:
            jacket = await sample_jacket(
                store,
                first_samples(extrafanart_urls),
                [*result_poster_urls, *thumb_urls],
                front_ratio=config.scraping.poster_ratio,
                client=client,
                size_policy=policy,
                notes=orient_notes,
            )
            if jacket is not None:
                url, size = jacket
                # 按剧照的站点顺序认来源: 几个站首张相同时记排在前面的那个
                site = next(site for site, urls in (extrafanart_urls or {}).items() if urls[:1] == [url])
                ordered_thumbs = [url, *(u for u in ordered_thumbs if u != url)]
                thumb_winner, no_cover = url, False
                borrowed[url] = site
                orient_notes.append(f"cover_orient:sample_jacket:{site}:{size[0]}x{size[1]}:{short_hash(url)}")
                logger.info("sample picture used as jacket", url=url, site=site, size=size)
                if (local := await store.resolve(url)) is not None:
                    larger_notes.clear()  # 换成借来的封套重比, 拿原来那张比出的留痕作废
                    edition_upgrade: str | None = None
                    for note, pick in await larger_picks((url, local, size)):
                        ordered_thumbs = [pick.url, *(u for u in ordered_thumbs if u != pick.url)]
                        thumb_winner = pick.url
                        if note == EDITION_NOTE:
                            edition_upgrade = pick.url
                    # 借来的封套换成了版次官网图: 海报照上面 ``official_poster`` 那条办 (海报已经挑完, 在这里补比一次); 裁出来的海报不换
                    official_poster = (edition_posters or {}).get(edition_upgrade) if edition_upgrade else None
                    if (
                        official_poster is not None
                        and DownloadableResource.poster in kinds
                        and pinned_posters is None
                        and result_poster_urls
                        and result_poster_urls[0] != official_poster
                        and result_poster_urls[0] not in origins
                        and await _larger_poster(official_poster, result_poster_urls[0], store, client, recheck, policy)
                    ):
                        result_poster_urls = [official_poster, *(u for u in result_poster_urls if u != official_poster)]
                        low_pick = None
    # (fork) 现用海报是同一画面、新挑出的 (含裁出来的) 明显更小: 留用现用这张, 不用小图换掉大图
    if (
        current_poster is not None
        and DownloadableResource.poster in kinds
        and pinned_posters is None
        and result_poster_urls
        and result_poster_urls[0] != current_poster
        and current_poster not in poster_trace.rejected_urls
        and not is_watermarked_url(current_poster)
        and (
            ratio_gate is None
            or ratio_gate.poster_sources.get(current_poster, "").split(":", 1)[0] not in demoted_sites
        )
        and await _downgrades_poster(
            store,
            current_poster,
            result_poster_urls[0],
            front_ratio=config.scraping.poster_ratio,
            tolerance=config.scraping.cover_ratio_tolerance,
        )
    ):
        result_poster_urls = [current_poster, *(u for u in result_poster_urls if u != current_poster)]
    # (fork, 清单 A-10) 一张横版 / 方形封套都没拿到: 用海报那张竖版正面图当封套 (优先级最低, 有横版了自然换掉). 小图不用.
    portrait_cover = False
    if want_thumb and pinned_thumbs is None and DownloadableResource.thumb in kinds and result_poster_urls:
        have = await cached_sizes(store, ordered_thumbs)
        front_url = result_poster_urls[0]
        wide = any(
            orientation_of(size) not in (None, Orientation.PORTRAIT) and not is_promo_banner(url, size)
            for url, size in have.items()
        )
        if not wide and await usable_portrait(store, result_poster_urls):
            ordered_thumbs = [front_url, *(u for u in ordered_thumbs if u != front_url)]
            portrait_cover = True
            orient_notes.append(f"cover_orient:portrait_cover:{short_hash(front_url)}")
            logger.info("portrait used as cover, no landscape cover", url=front_url)
    # (fork) 取舍留痕: 只写最终用上的那张
    ratio_notes: dict[str, list[str]] = {}
    if thumb_judge is not None and (notes := thumb_trace.notes(ratio_thumb)):
        ratio_notes["thumb_urls"] = notes
    if larger_notes:  # (fork)
        ratio_notes["thumb_urls"] = [*ratio_notes.get("thumb_urls", []), *larger_notes]
    if poster_judge is not None and (
        notes := poster_trace.notes(result_poster_urls[0] if result_poster_urls else None)
    ):
        ratio_notes["poster_urls"] = notes
    if low_pick is not None and not origins and result_poster_urls and result_poster_urls[0] == low_pick[0]:
        # (fork) 只剩小图可用、又不能裁切: 兜底用它, 留痕
        logger.warning(
            "poster below min height",
            url=low_pick[0],
            size=low_pick[1],
            min_height=min_height,
            reason="no taller candidate",
        )
        pick_notes.below_min_fallback(*low_pick)
    if pick_notes.items:
        ratio_notes["poster_urls"] = [
            *ratio_notes.get("poster_urls", []),
            *pick_notes.items,
        ]  # (fork) 海报小图下限 / 高清优先
    if orient_notes:  # (fork)
        ratio_notes["thumb_urls"] = [*ratio_notes.get("thumb_urls", []), *orient_notes]
    if watermark_deferred is not None and want_thumb and ordered_thumbs and ordered_thumbs[0] != watermark_deferred:
        sources = ratio_gate.thumb_sources if ratio_gate is not None else {}
        ratio_notes["thumb_urls"] = [
            *ratio_notes.get("thumb_urls", []),
            f"cover_watermark:deferred:{sources.get(watermark_deferred, '?')}:{short_hash(watermark_deferred)}",
        ]
    out = MaterializedImages(
        poster_urls=result_poster_urls,
        thumb_urls=ordered_thumbs,
        trailer_urls=_winner_first(trailer_urls, trailer_winner),
        extrafanart_urls=_stills_groups(extrafanart_urls, extrafanart_report),
        origins=origins,
        borrowed_thumbs=borrowed,  # (fork, Q625)
        ratio_notes=ratio_notes,
        hd_compared=hd_checked and not hd_unsettled,  # (fork)
        extrafanart_report=extrafanart_report,  # (fork) 下架片剧照兜底
        cover_missing=want_thumb
        and pinned_thumbs is None
        and (thumb_winner is None or no_cover or portrait_cover),  # (fork) 封面兜底
        portrait_cover=portrait_cover,  # (fork)
    )
    logger.debug(
        "images materialized",
        kinds=sorted(kinds),
        poster=out.poster_urls[:1],
        thumb=out.thumb_urls[:1],
        trailer=out.trailer_urls[:1],
    )
    return out


async def manual_crop_image(
    source_url: str,
    box: tuple[int, int, int, int],
    store: ResourceStore,
    client: WebClient,
    config: HotSettings,
    data_dir: Path,
    *,
    subject: str,
    rotation: CropRotation = 0,
) -> str:
    """手动裁切源图, 返回内部 URL. 源可为外部 http(s) 或 ``/api/resources/{hash}``.

    先按 EXIF 转正、再顺时针旋转 ``rotation``, 之后按 ``box`` 裁切; 失败抛 ``ValueError``
    (消息可直接作 API detail); ``subject`` 组装提示文案 (如「封面图」「头像」).
    """
    source = await store.resolve_source(source_url, client)
    if source is None:
        raise ValueError(f"无法获取{subject}")

    size = probe_oriented_size(source.path)
    if size is None:
        raise ValueError(f"{subject}无法读取")
    if not validate_crop_box(box, rotated_size(size, rotation)):
        raise ValueError("裁切区域无效")

    args = format_crop_box_args(*box, rotation=rotation)
    jpeg_quality = config.scraping.jpeg_quality

    async def producer(dest: Path) -> bool:
        return await write_in_thread(crop_box)(  # (fork)
            source.path, dest, box, rotation=rotation, jpeg_quality=jpeg_quality
        )

    crop_res = await store.acquire_derived(source.locator, "crop", args, producer)
    if crop_res is None:
        raise ValueError("裁切失败")

    return _internal_url(store, crop_res.url)


async def crop_poster_from_cover(
    cover_url: str, store: ResourceStore, client: WebClient, config: HotSettings, content_type: ContentType
) -> str | None:
    """按设置里的海报比例从封面自动裁出海报 (同刮削时的裁切, 同一份派生缓存), 返回内部 URL.

    沿用刮削时的判断: 关了 ``scraping.crop_poster``、类型不是 ``allows_poster_crop`` 放行的、开着 ``verify_cover`` 而封面
    不是封套扫描图 (``NOT_JACKET``) 时都不裁; 取不到图或裁不出也返回 ``None``."""
    if not (config.scraping.crop_poster and allows_poster_crop(content_type)):
        return None
    source = await store.resolve_source(cover_url, client)
    if source is None:
        return None
    ratio = config.scraping.poster_ratio
    quality = config.scraping.jpeg_quality
    if config.scraping.verify_cover and await asyncio.to_thread(assess_cover, source.path, poster_ratio=ratio) is (
        CoverKind.NOT_JACKET
    ):
        return None

    async def producer(dest: Path) -> bool:
        return await write_in_thread(crop_poster)(source.path, dest, poster_ratio=ratio, jpeg_quality=quality)  # (fork)

    crop_res = await store.acquire_derived(source.locator, "crop", f"{ratio:.4f}", producer)
    return _internal_url(store, crop_res.url) if crop_res else None
