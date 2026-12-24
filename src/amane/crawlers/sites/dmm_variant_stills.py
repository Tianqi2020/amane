"""(fork) DMM 分卷剧照合并, 对应上游 PR #921 (``merge_variant_stills``).

正片页只放一部分剧照, 同番号的分卷商品 (正片 cid 加一个字母, ``1sgki00013`` 的 ``...13a`` / ``...13b``) 各带一组正片页没有的剧照.
分卷从已筛过的检索结果里取, 不额外搜索; 组装顺序: 正片全部剧照 → 各卷 (该卷整张封面 + 剧照), 封面领头能看出分卷边界.

上游在 ``dmm.py::fetch`` 里内联; fork 的 ``fetch`` 先按 hint / 片长 / 钉选挑商品并过滤商品家族, 因此只在这一切之后合并,
候选只用过滤后的网址 (别的片的商品不进来). 按文件片长换成某一卷时, 以那一卷为准, 不再合并别的卷.
"""

from collections.abc import Awaitable, Callable, Sequence

import structlog
from pydantic import ValidationError

from ... import task_issues  # (fork)
from ...net.errors import SourceError
from .. import partial
from ..editions import cid_format_kind
from ..models import MediaMetadata

Scrape = Callable[[str], Awaitable[MediaMetadata | None]]
"""抓一页详情 (调用方带上本次抓取内的缓存, 版次查询抓过的分卷不重抓)."""


def variant_urls(
    primary: str, urls: Sequence[str], content_id: Callable[[str], str | None], digital: Callable[[str], bool]
) -> list[str]:
    """``urls`` 里正片 ``primary`` 的分卷: 同为配信页、cid = 正片 cid + 一个字母; 蓝光 / 租赁商品 (``...r`` 一类) 不算. 按 cid 排序去重."""
    base = content_id(primary)
    if not base or not digital(primary):
        return []
    found: dict[str, str] = {}
    for url in urls:
        cid = content_id(url)
        if (
            cid is not None
            and len(cid) == len(base) + 1
            and cid.startswith(base)
            and cid[-1].isalpha()
            and digital(url)
            and cid_format_kind(cid, url) is None
        ):
            found.setdefault(cid, url)
    return [found[cid] for cid in sorted(found)]


async def merge_variant_stills(
    result: MediaMetadata, variants: Sequence[str], scrape: Scrape, logger: structlog.stdlib.BoundLogger
) -> MediaMetadata:
    """把各分卷的封面 (``thumb_urls`` 第一张, 配信页的 pl) 与剧照依次接在正片剧照后面, 去重. 单个分卷失败只跳过它."""
    merged = list(result.extrafanart)
    for url in variants:
        try:
            page = await scrape(url)
        except (SourceError, ValidationError) as e:
            task_issues.warn("取分卷剧照", url, e)
            logger.debug("variant stills failed", url=url, error=str(e))
            partial.missed(partial.STILLS, e)
            continue
        if page is None:
            continue
        merged.extend(img for img in [*page.thumb_urls[:1], *page.extrafanart] if img not in merged)
    if len(merged) == len(result.extrafanart):
        return result
    logger.info("variant stills merged", variants=len(variants), added=len(merged) - len(result.extrafanart))
    return result.model_copy(update={"extrafanart": merged})
