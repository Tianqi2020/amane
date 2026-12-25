"""封面核对: 刮削时对主选封面做三项检查, 结果记成封面待审 (``image_reviews``), 是落盘前确认的一类未决项.

- 各站封面差别太大: 有两个以上站给了封面时, 主选封面与别的站的封面 (每站取第一张) 都对不上, 多半是别的片的图.
  只比同类图 (``media/cover_orient``: 横 / 竖 / 方各算一类, 类别不同的构图不同, 距离没有意义): 与主选同类的别站封面一张都没有
  (含类别不同的都不计) 就无从比, 不报.
- 只有低清图: 主选封面短边低于 ``LOW_RESOLUTION_SHORT_SIDE``.
- 与已有本地图片不同: 视频旁已有封面, 与新图差别很大, 且「保留已有图片」关着 (整理会换掉它); 本地图与新图类别不同时不比.

主选封面网址本身带着本片番号 (商品图) 时视为自证身份: 别的站对不上只是版本 / 设计不同 (实体封套对配信封面),
不报「各站封面差别太大」; 「保留已有图片」关着是用户要换成新图, 也不报「与已有本地图片不同」.

别站的「没有图」占位图 (``media.placeholders.is_placeholder_url``, 如 javdb 的 ``noimage_600x404.jpg``) 不是封面: 不下载、不比对、不进候选;
封面重审 (``reviews/rejudge/image.py``) 对存量待审同样先去掉占位图候选, 去掉后没有别的站可比就撤回.

下载走调用方给的 ``fetch`` (资源缓存与抓取通道, 同主选封面一样命中缓存); 判定只读. 存量片不重跑, 要重刮才有.
"""

import asyncio
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from ..crawlers.editions import image_cid, url_names_number
from ..db.models import ImageReviewKind
from ..db.repos.image_reviews import ImageFinding
from ..media.cover_hash import (
    LOW_RESOLUTION_SHORT_SIDE,
    MISMATCH_DISTANCE,
    CoverFacts,
    distance,
    read_cover,
)
from ..media.cover_orient import comparable
from ..media.cover_watermark import has_watermark, is_watermarked_copy, is_watermarked_url
from ..media.dmm_dvd_cover import names_edition_product
from ..media.duga_cover import cover_identity, is_duga
from ..media.placeholders import is_placeholder_url

logger = structlog.get_logger()

MAX_OTHER_SITES = 4
"""最多拿几个别的站的封面来比 (每站第一张); 再多只是多下载."""


@dataclass
class CoverCheck:
    findings: list[ImageFinding] = field(default_factory=list)
    checked: set[ImageReviewKind] = field(default_factory=set)
    """这次实际检查过的类别: 其中没发现问题的, 旧待审行会自动结案."""
    notes: dict[ImageReviewKind, str] = field(default_factory=dict)
    """某类别旧待审行自动结案时写的原因 (没有就用通用文字)."""


UNVERIFIED_KEY = "unverified"
"""主选候选上的标记键: 真值表示主选是按规则探测来的、身份没有依据的封面 (``media/dmm_dvd_cover``), 重审也不让它自证身份."""

POSTER_LOW_KEY = "poster_source_low"
"""主选候选上的标记键: 值是低清的海报裁切来源图 ``{url, width, height}``."""


WATERMARKED_LOCAL_NOTE = "本地封面是带水印的 javdb 图, 新主选是干净的图, 整理换成它, 自动结案"


SELF_IDENTIFIED_NOTE = "主选封面网址就是本片的商品图, 别的站 / 本地图对不上是版本或设计不同, 自动结案"


NOT_COMPARABLE_NOTE = "与主选封面同类 (横 / 竖 / 方) 的别站封面不足, 无从比对, 自动结案"


def _confirmed_watermarked_copy(local: Path, remote: Path, references: Sequence[Path]) -> bool:
    """``local`` 是带水印的 ``remote`` 的副本, 而且 ``remote`` 的水印得到一张干净图对照确认 (不是每张 javdb 封面都有水印)."""
    return is_watermarked_copy(local, remote) and any(has_watermark(remote, ref) for ref in references)


def _candidate(url: str, site: str, role: str, size: tuple[int, int], dist: int | None = None) -> dict[str, Any]:
    return {"url": url, "site": site, "role": role, "width": size[0], "height": size[1], "distance": dist}


async def check_covers(
    thumb_urls: Sequence[str],
    sources: Mapping[str, str],
    fetch: Callable[[str], Awaitable[Path | None]],
    *,
    fetch_other: Callable[[str], Awaitable[Path | None]] | None = None,
    unscaled: Callable[[str, Path, CoverFacts], Awaitable[tuple[int, int]]] | None = None,
    local_cover: Path | None = None,
    keep_existing: bool = True,
    number: str | None = None,
    edition_suffix: str | None = None,
    unverified_cids: Collection[str] = (),
    poster_source: str | None = None,
    swapped: bool = False,
) -> CoverCheck:
    """``thumb_urls[0]`` 是主选封面, ``sources`` 是网址 -> 来源站. 主选封面取不到 / 读不出时什么也不判 (不清旧待审).

    ``fetch_other`` 取别的站的封面 (默认同 ``fetch``): 调用方应给不进占位图待审清单的取法, 这些图只用来比对, 不是要用的封面.
    ``number`` 是影片番号: 主选封面网址带着它就自证身份 (见模块说明). ``unverified_cids`` 是身份没有依据的探测封面的 cid (``media/dmm_dvd_cover``), 主选是它们时不自证.
    ``edition_suffix`` 是影片版次的商品编号后缀 (特典版 ``v``, 普通版空串,
    来源没标版次为 ``None``): 主选是这个版次的 DMM 商品图 (``1sdde733v``) 也自证身份.
    ``poster_source`` 是海报的裁切来源图 (竖的正面图): 主选提成横图之后它不再是主选, 低清也要查它.
    ``swapped``: 主选是比对过、从原封面换上来的 DUGA 大图 (``media/duga_cover``), 按原封面认身份; 没比对过的 DUGA 图不能自证.
    ``unscaled`` 给出超分之前的尺寸 (超分就地放大盘上文件, 低清要按原图判); 默认取盘上尺寸."""
    out = CoverCheck()
    if not thumb_urls:
        return out
    fetch_other = fetch_other or fetch
    primary_url = thumb_urls[0]
    primary_site = sources.get(primary_url, "")
    identity_url = cover_identity(thumb_urls) if swapped else primary_url
    self_identified = (
        bool(number)
        and (
            url_names_number(identity_url, number or "")
            or names_edition_product(identity_url, number or "", edition_suffix)
        )
        and image_cid(identity_url) not in unverified_cids  # 只靠同厂牌规律拼出的 cid 不能自证, 照常与别站的图比对
    )
    primary_path = await fetch(primary_url)
    primary = await asyncio.to_thread(read_cover, primary_path) if primary_path is not None else None
    if primary is None or primary_path is None:
        return out
    primary_size = await unscaled(primary_url, primary_path, primary) if unscaled else (primary.width, primary.height)

    # 别的站的封面: 每站第一张, 不与主选同站、同网址.
    seen_sites = {primary_site}
    others: list[tuple[str, str]] = []
    for url in thumb_urls[1:]:
        site = sources.get(url, "")
        if url == primary_url or site in seen_sites or is_placeholder_url(url):
            continue  # 占位图 (「没有图」) 不是别站的封面, 不拿来比, 也不占这个站的名额
        seen_sites.add(site)
        others.append((url, site))
        if len(others) >= MAX_OTHER_SITES:
            break
    measured: list[tuple[str, str, CoverFacts, tuple[int, int], int | None]] = []
    watermarked_paths: list[Path] = []  # 带水印来源 (javdb) 的封面文件, 判本地图是不是它的副本用
    clean_paths: list[Path] = [primary_path]  # 干净来源的封面文件, 对照确认水印用
    for url, site in others:
        path = await fetch_other(url)
        facts = await asyncio.to_thread(read_cover, path) if path is not None else None
        if facts is not None and path is not None:
            if is_watermarked_url(url):
                watermarked_paths.append(path)
            else:
                clean_paths.append(path)
            size = await unscaled(url, path, facts) if unscaled else (facts.width, facts.height)
            # 横竖不同的图不比: 距离记 ``None`` (候选里仍列出, 供人看)
            same_kind = comparable(primary_size, size)
            measured.append((url, site, facts, size, distance(primary, facts) if same_kind else None))

    def candidates() -> list[dict[str, Any]]:
        found = [_candidate(primary_url, primary_site, "primary", primary_size, 0)]
        if image_cid(identity_url) in unverified_cids or (is_duga(primary_url) and not swapped):
            found[0][UNVERIFIED_KEY] = True
        if poster_low is not None:
            found[0][POSTER_LOW_KEY] = poster_low  # 结构化标记: 低清的是海报的裁切来源图 (重审据此不靠换主选结案)
        found += [_candidate(u, s, "other", size, d) for u, s, _, size, d in measured]
        return found

    out.checked.add(ImageReviewKind.LOW_RESOLUTION)
    low: list[str] = []
    poster_low: dict[str, Any] | None = None
    if min(primary_size) < LOW_RESOLUTION_SHORT_SIDE:
        low.append(f"主选封面只有 {primary_size[0]}x{primary_size[1]}")
    if poster_source and poster_source != primary_url:
        poster_path = await fetch_other(poster_source)
        poster_facts = await asyncio.to_thread(read_cover, poster_path) if poster_path is not None else None
        if poster_facts is not None and poster_path is not None:
            poster_size = (
                await unscaled(poster_source, poster_path, poster_facts)
                if unscaled
                else (poster_facts.width, poster_facts.height)
            )
            if min(poster_size) < LOW_RESOLUTION_SHORT_SIDE:
                low.append(f"海报的裁切来源图只有 {poster_size[0]}x{poster_size[1]}")
                poster_low = {"url": poster_source, "width": poster_size[0], "height": poster_size[1]}
    if low:
        out.findings.append(
            ImageFinding(
                ImageReviewKind.LOW_RESOLUTION,
                f"{'; '.join(low)}, 低于 {LOW_RESOLUTION_SHORT_SIDE} 像素"
                + ("; 下面列出别的站的封面供换用" if measured else ""),
                candidates(),
            )
        )

    # 比对: 只拿同类图比. 没有别的站给封面 / 同类的一张都没有时无从比 (旧待审结案); 有别站但都没取到时不动旧待审.
    same_class = [dist for *_, dist in measured if dist is not None]
    if not others or measured:
        out.checked.add(ImageReviewKind.COVER_MISMATCH)
    if measured and not same_class:
        out.notes[ImageReviewKind.COVER_MISMATCH] = NOT_COMPARABLE_NOTE
    if self_identified:
        out.notes[ImageReviewKind.COVER_MISMATCH] = SELF_IDENTIFIED_NOTE
    elif same_class and all(dist >= MISMATCH_DISTANCE for dist in same_class):
        out.findings.append(
            ImageFinding(
                ImageReviewKind.COVER_MISMATCH, "主选封面与其他站的同类封面差别都很大, 可能是别的片的图", candidates()
            )
        )

    out.checked.add(ImageReviewKind.LOCAL_DIFFERS)  # 「保留已有图片」开着时没有这个问题, 旧待审随之结案
    if self_identified:
        out.notes[ImageReviewKind.LOCAL_DIFFERS] = SELF_IDENTIFIED_NOTE
    elif not keep_existing and local_cover is not None:
        local = await asyncio.to_thread(read_cover, local_cover)
        if local is not None and comparable(primary_size, (local.width, local.height)):
            dist = distance(primary, local)
            if dist >= MISMATCH_DISTANCE and not is_watermarked_url(primary_url):
                # 本地图就是带水印的 javdb 图 (连水印一起复制), 新主选是干净图: 整理换掉它是想要的, 不必人工确认
                for wm_path in watermarked_paths:
                    if await asyncio.to_thread(_confirmed_watermarked_copy, local_cover, wm_path, clean_paths):
                        out.notes[ImageReviewKind.LOCAL_DIFFERS] = WATERMARKED_LOCAL_NOTE
                        dist = 0
                        break
            if dist >= MISMATCH_DISTANCE:
                out.findings.append(
                    ImageFinding(
                        ImageReviewKind.LOCAL_DIFFERS,
                        "已有本地封面与新图差别很大, 而「保留已有图片」已关闭: 整理会换掉它",
                        [
                            _candidate(primary_url, primary_site, "primary", primary_size, dist),
                            _candidate(str(local_cover), "", "local", (local.width, local.height), dist),
                        ],
                    )
                )
    return out
