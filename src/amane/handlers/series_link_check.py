"""(fork) 已有系列-清单关联的核对: 关联的 DMM 系列 ID 要出现在影片来源快照给出的 ID 里.

r18 镜像按番号查系列, 同一番号有两部片时会取到另一部的系列, 名字又未必能看出来 (``crawlers/series_link.py`` 只在清单另有本地系列时判联动作品).
影片自己的快照 (DMM / r18dev, 身份已核对) 与库里的系列同名时, 它给的系列 ID 才是这个系列的:

- 快照没有同名系列的 ID, 或关联的 ID 在其中: 关联成立;
- 不在其中, 快照给的 ID 只有一个, 且不是联动作品错挂: 改关联到它;
- 不在其中而定不下改到哪个: 保留原关联, 原因记在关联的 ``error`` 里, 总览「未找到系列 ID」一栏列出.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..aggregate.unmask import wildcard_either
from ..utils.name_key import match_key

if TYPE_CHECKING:
    from collections.abc import Collection

    from ..db.repos import SeriesLinkEvidence
    from ..db.repository import Repository

__all__ = ["recheck_links", "same_series_name"]

logger = structlog.get_logger()


def same_series_name(name: str | None, series: str | None) -> bool:
    """来源给的系列名就是库里这个系列: 写法相同, 或一方是另一方的打码写法 (DMM 系列名被和谐, 库里存的是还原后的)."""
    if not name or not series:
        return False
    left, right = match_key(name), match_key(series)
    return left == right or wildcard_either(left, right)


def film_series_ids(link: SeriesLinkEvidence) -> list[str]:
    """影片快照里与这个本地系列同名的 DMM 系列 ID (去重, 排好序)."""
    return sorted({series_id for name, series_id in link.named_ids if same_series_name(name, link.series_name)})


async def recheck_links(
    repo: Repository, catalog_ids: Collection[int] | None = None, *, series_id: int | None = None
) -> list[int]:
    """核对这些清单 (缺省全部) 的关联, 返回改关联后的清单 id; ``series_id`` 只核对这一个本地系列. 只读写库, 不联网."""
    moved: list[int] = []
    for link in await repo.list_series_link_evidence(catalog_ids):
        if series_id is not None and link.series_id != series_id:
            continue
        found = film_series_ids(link)
        if not found or link.dmm_series_id in found:
            if link.error is not None:
                await repo.set_series_link_doubt(link.series_id, None)
            continue
        doubt = f"影片给出的 DMM 系列 ID ({', '.join(found)}) 与关联的清单 ({link.dmm_series_id}) 不符, 暂时保留原关联"
        conflict = (
            await repo.series_link_conflict(link.series_name, found[0], link.series_name)
            if len(found) == 1
            else "影片给出的 ID 不止一个"
        )
        if conflict is not None:
            await repo.set_series_link_doubt(link.series_id, f"{doubt}: {conflict}")
            logger.info("series link doubted", series=link.series_name, linked=link.dmm_series_id, found=found)
            continue
        catalog = await repo.link_series_catalog(link.series_id, found[0], link.series_name)
        if catalog.id is None:
            continue
        if link.subscribed:
            await repo.set_series_catalogs_subscribed([catalog.id], True)
        logger.info("series link moved", series=link.series_name, linked=link.dmm_series_id, found=found[0])
        moved.append(catalog.id)
    return moved
