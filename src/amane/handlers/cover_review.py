"""封面核对: 刮削时对主选封面做三项检查, 结果记成封面待审 (``image_reviews``), 是落盘前确认的一类未决项.

- 各站封面差别太大: 有两个以上站给了封面时, 主选封面与别的站的封面 (每站取第一张) 都对不上, 多半是别的片的图.
- 只有低清图: 主选封面短边低于 ``LOW_RESOLUTION_SHORT_SIDE``.
- 与已有本地图片不同: 视频旁已有封面, 与新图差别很大, 且「保留已有图片」关着 (整理会换掉它).

下载走调用方给的 ``fetch`` (资源缓存与抓取通道, 同主选封面一样命中缓存); 判定只读. 存量片不重跑, 要重刮才有.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from ..db.models import ImageReviewKind
from ..db.repos.image_reviews import ImageFinding
from ..media.cover_hash import (
    LOW_RESOLUTION_SHORT_SIDE,
    MISMATCH_DISTANCE,
    CoverFacts,
    distance,
    read_cover,
)

logger = structlog.get_logger()

MAX_OTHER_SITES = 4
"""最多拿几个别的站的封面来比 (每站第一张); 再多只是多下载."""


@dataclass
class CoverCheck:
    findings: list[ImageFinding] = field(default_factory=list)
    checked: set[ImageReviewKind] = field(default_factory=set)
    """这次实际检查过的类别: 其中没发现问题的, 旧待审行会自动结案."""


def _candidate(url: str, site: str, role: str, facts: CoverFacts | None, dist: int | None = None) -> dict[str, Any]:
    return {
        "url": url,
        "site": site,
        "role": role,
        "width": facts.width if facts else None,
        "height": facts.height if facts else None,
        "distance": dist,
    }


async def check_covers(
    thumb_urls: Sequence[str],
    sources: Mapping[str, str],
    fetch: Callable[[str], Awaitable[Path | None]],
    *,
    local_cover: Path | None = None,
    keep_existing: bool = True,
) -> CoverCheck:
    """``thumb_urls[0]`` 是主选封面, ``sources`` 是网址 -> 来源站. 主选封面取不到 / 读不出时什么也不判 (不清旧待审)."""
    out = CoverCheck()
    if not thumb_urls:
        return out
    primary_url = thumb_urls[0]
    primary_site = sources.get(primary_url, "")
    primary_path = await fetch(primary_url)
    primary = await asyncio.to_thread(read_cover, primary_path) if primary_path is not None else None
    if primary is None:
        return out

    out.checked.add(ImageReviewKind.LOW_RESOLUTION)
    if primary.short_side < LOW_RESOLUTION_SHORT_SIDE:
        out.findings.append(
            ImageFinding(
                ImageReviewKind.LOW_RESOLUTION,
                f"主选封面只有 {primary.width}x{primary.height}, 低于 {LOW_RESOLUTION_SHORT_SIDE} 像素",
                [_candidate(primary_url, primary_site, "primary", primary)],
            )
        )

    # 别的站的封面: 每站第一张, 不与主选同站、同网址.
    seen_sites = {primary_site}
    others: list[tuple[str, str]] = []
    for url in thumb_urls[1:]:
        site = sources.get(url, "")
        if url == primary_url or site in seen_sites:
            continue
        seen_sites.add(site)
        others.append((url, site))
        if len(others) >= MAX_OTHER_SITES:
            break
    if others:
        measured: list[tuple[str, str, CoverFacts, int]] = []
        for url, site in others:
            path = await fetch(url)
            facts = await asyncio.to_thread(read_cover, path) if path is not None else None
            if facts is not None:
                measured.append((url, site, facts, distance(primary, facts)))
        if measured:
            out.checked.add(ImageReviewKind.COVER_MISMATCH)
            if all(dist >= MISMATCH_DISTANCE for _, _, _, dist in measured):
                candidates = [_candidate(primary_url, primary_site, "primary", primary, 0)]
                candidates += [_candidate(u, s, "other", f, d) for u, s, f, d in measured]
                out.findings.append(
                    ImageFinding(
                        ImageReviewKind.COVER_MISMATCH,
                        "主选封面与其他站的封面差别都很大, 可能是别的片的图",
                        candidates,
                    )
                )

    if not keep_existing:
        out.checked.add(ImageReviewKind.LOCAL_DIFFERS)
        local = await asyncio.to_thread(read_cover, local_cover) if local_cover is not None else None
        if local is not None and local_cover is not None:
            dist = distance(primary, local)
            if dist >= MISMATCH_DISTANCE:
                out.findings.append(
                    ImageFinding(
                        ImageReviewKind.LOCAL_DIFFERS,
                        "已有本地封面与新图差别很大, 而「保留已有图片」已关闭: 整理会换掉它",
                        [
                            _candidate(primary_url, primary_site, "primary", primary, dist),
                            _candidate(str(local_cover), "", "local", local, dist),
                        ],
                    )
                )
    return out
