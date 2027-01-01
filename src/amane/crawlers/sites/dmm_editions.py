"""DMM 按文件片长找特典版 / 分割版商品 (Q157); ``DmmCrawler.fetch`` 只在末尾调一次 ``resolve_edition``.

选定的页面标称片长与文件对不上时, 同一部片另有内容不同的商品 (cid 后缀 ``v`` / ``ex`` / ``sp`` 或另起番号). 候选来源依次是:

1. 搜索结果里的同号页面 (cid 与选定页只差补零与后缀);
2. r18 镜像里同一部片的商品 (以选定页的 cid 为锚; 搜索结果里没有时用, 例如 SDDE-733 在 DMM 已下架);
3. 镜像没配置或查询失败、且文件比标称长时, 按选定页的 cid 加 ``v`` / ``ex`` / ``sp`` 推导.

版次用 ``crawlers.editions`` 的同一套规则判定 (``classify`` / ``pick_by_duration``): 只接受特典版与分割版, 抓到的页面片长要与文件吻合,
多个不同版次同时贴合时不换. 这里只放 DMM 页面这一侧的流程, 与站点无关的规则都在 ``editions``.
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import SQLAlchemyError

from ... import task_issues  # (fork)
from .. import partial
from ..editions import (
    SPECIAL_SUFFIXES,
    EditionBasis,
    EditionKind,
    EditionPick,
    EditionProduct,
    EditionRef,
    cid_suffix,
    classify,
    edition_ref,
    is_edition_of,
    parse_cid,
    pick_by_duration,
    special_title,
    tight_runtime,
    url_cid,
)
from ..hint import hint_conflict
from ..models import FileDuration, MediaMetadata, SearchQuery
from ..r18dev.database import R18Unavailable, report_read_failure  # (fork)
from ..r18dev.edition_rows import to_product
from ..r18dev.repository import R18Repository

if TYPE_CHECKING:
    from ..r18dev import R18Database

__all__ = ["EditionHooks", "resolve_edition"]

#: 同号候选最多抓几页找片长吻合的版本 (搜索结果里的候选).
_SEARCH_PROBE_LIMIT = 4
#: 镜像给出的 / 推导出的候选最多抓几页.
_EDITION_PROBE_LIMIT = 3


def _digital_url(cid: str) -> str:
    return f"https://video.dmm.co.jp/av/content/?id={cid}"


def _product_url(product: EditionProduct, hooks: EditionHooks) -> str:
    """商品详情页地址: 配信走新版详情页 (GraphQL), 实体走通販页."""
    return hooks.mono_url(product.product_id) if product.service == "mono" else _digital_url(product.product_id)


@dataclass(frozen=True)
class EditionHooks:
    """``DmmCrawler`` 提供给版次流程的能力 (注入, 避免与 ``dmm`` 模块互相导入)."""

    scrape: Callable[[str], Awaitable[MediaMetadata | None]]
    """抓一个详情页 (带本次抓取内的缓存); 出错抛异常."""
    service_of: Callable[[str], str | None]
    """详情页地址的柜台: ``digital`` (可作主来源合并通販页的) / ``mono`` / 其它为 ``None``."""
    merge: Callable[[MediaMetadata, MediaMetadata], MediaMetadata | None]
    """配信页与通販页合并; 不是同一部片时返回 ``None``."""
    mono_url: Callable[[str], str]
    """通販详情页地址 (上游 ``dmm._mono_url``)."""
    r18_db: R18Database | None
    logger: Any


def _product_of(query: SearchQuery, url: str, page: MediaMetadata, hooks: EditionHooks) -> EditionProduct:
    cid = url_cid(url) or ""
    suffix = cid_suffix(query.number, cid)
    return EditionProduct(
        product_id=cid,
        suffix=suffix or "",
        same_number=suffix is not None,
        service="mono" if hooks.service_of(url) == "mono" else "digital",
        runtime=page.runtime,
        title=page.title,
    )


def _annotate_special_page(query: SearchQuery, result: MediaMetadata) -> MediaMetadata:
    """选定的页面本身就是特典版商品 (cid 带 ``v`` / ``ex`` / ``sp`` 后缀或标题带特典标记): 补上版次记录, 其余不动."""
    if result.edition is not None or result.source_url is None:
        return result
    cid = url_cid(result.source_url)
    suffix = cid_suffix(query.number, cid) if cid else None
    if cid is None or suffix is None or not (suffix in SPECIAL_SUFFIXES or (suffix and special_title(result.title))):
        return result
    ref = EditionRef(kind=EditionKind.SPECIAL, product_id=cid, runtime=result.runtime, basis=EditionBasis.FILE_DURATION)
    return result.model_copy(update={"edition": ref})


async def _probe(
    query: SearchQuery, urls: Sequence[str], hooks: EditionHooks, *, limit: int
) -> list[tuple[str, MediaMetadata]]:
    """抓候选页 (至多 ``limit`` 页); 抓不到、没有数据、与 hint 明显不是同一部片的跳过."""
    pages: list[tuple[str, MediaMetadata]] = []
    for url in urls[:limit]:
        try:
            page = await hooks.scrape(url)
        except Exception as exc:
            hooks.logger.warning("edition page failed, skipped", url=url, error=str(exc))
            partial.missed(partial.EDITION, exc)
            continue
        if page is None:
            continue
        if query.hint is not None and (reason := hint_conflict(page, query.hint)) is not None:
            hooks.logger.info("edition page conflicts with hint, skipped", url=url, reason=reason)
            continue
        pages.append((url, page))
    return pages


def _pick_page(
    query: SearchQuery,
    standard: MediaMetadata,
    pages: Sequence[tuple[str, MediaMetadata]],
    file_duration: FileDuration,
    hooks: EditionHooks,
) -> tuple[str, MediaMetadata, EditionPick] | None:
    """抓到的页面按同一套规则选: 特典版 / 分割版里与文件贴合 (或回落到容差内) 的恰好一个版次."""
    standards = [
        EditionProduct(product_id="", service="digital", runtime=standard.runtime),
    ]
    by_product = {
        (p.product_id, p.service): (url, page) for url, page in pages for p in (_product_of(query, url, page, hooks),)
    }
    products = [_product_of(query, url, page, hooks) for url, page in pages]
    pick = pick_by_duration(standards, products, file_duration)
    if pick is None or pick.kind is EditionKind.STANDARD:
        return None
    url, page = by_product[(pick.product.product_id, pick.product.service)]
    return url, page, pick


async def _with_partner(
    url: str, page: MediaMetadata, partner_urls: Sequence[str], hooks: EditionHooks
) -> MediaMetadata:
    """配信页与同版本 (同店铺前缀以外的前缀 / 数字 / 后缀都相同) 的通販页合并; 通販页抓不到或不是同一部片时只用配信页."""
    if hooks.service_of(url) != "digital":
        return page
    me = parse_cid(url_cid(url) or "")
    for partner in partner_urls:
        other = parse_cid(url_cid(partner) or "")
        if me is None or other is None or hooks.service_of(partner) != "mono":
            continue
        if (me.prefix, me.digits, me.suffix) != (other.prefix, other.digits, other.suffix):
            continue
        try:
            partner_page = await hooks.scrape(partner)
        except Exception as exc:
            task_issues.warn("取 DMM 通販页 (只用配信页)", partner, exc)
            hooks.logger.warning("mono page failed, digital only", url=partner, error=str(exc))
            partial.missed(partial.EDITION, exc)
            return page
        merged = hooks.merge(page, partner_page) if partner_page is not None else None
        return merged if merged is not None else page
    return page


def _finish(base: MediaMetadata, page: MediaMetadata, pick: EditionPick, dvd_id: str | None = None) -> MediaMetadata:
    ref = edition_ref(pick, dvd_id=dvd_id)
    return page.model_copy(update={"edition": ref, "number": base.number})


def _worth_fetching(number: str, url: str, products: Sequence[EditionProduct] | None) -> bool:
    """搜索结果里的同号页值不值得抓 (收紧请求数). 镜像可用时: 镜像判为特典版 / 分割版的, 以及镜像里没有的才抓 (镜像里的普通版、包装版、重制版内容相同, 不抓);
    镜像不可用时: 只抓后缀为 ``v`` / ``ex`` / ``sp`` 或单个字母 (分割版 ``a`` / ``b`` 一类) 的."""
    cid = url_cid(url) or ""
    suffix = cid_suffix(number, cid) or ""
    by_suffix = suffix in SPECIAL_SUFFIXES or (len(suffix) == 1 and suffix.isalpha())
    if products is None:
        return by_suffix
    standards = [p for p in products if p.is_standard]
    for product in products:
        if product.product_id.lower() == cid:
            if not product.runtime or product.runtime <= 0:
                # 镜像里没有片长就判不出版次, 退回后缀规则 (与镜像不可用时一致).
                return by_suffix
            return classify(product, standards) in (EditionKind.SPECIAL, EditionKind.SPLIT)
    return True


async def _from_search(
    query: SearchQuery,
    primary: str,
    urls: Sequence[str],
    result: MediaMetadata,
    file_duration: FileDuration,
    hooks: EditionHooks,
    products: Sequence[EditionProduct] | None,
) -> tuple[str, MediaMetadata] | None:
    primary_cid = url_cid(primary)
    if primary_cid is None:
        return None
    related = [
        url
        for url in urls
        if url != primary and (cid := url_cid(url)) is not None and is_edition_of(cid, [primary_cid])
    ]
    related.sort(key=lambda url: 0 if hooks.service_of(url) == "digital" else 1)
    candidates = [u for u in related if url_cid(u) != primary_cid and _worth_fetching(query.number, u, products)]
    pages = await _probe(query, candidates, hooks, limit=_SEARCH_PROBE_LIMIT)
    found = _pick_page(query, result, pages, file_duration, hooks)
    if found is None:
        return None
    url, page, pick = found
    merged = await _with_partner(url, page, related, hooks)
    hooks.logger.info("edition chosen by file duration", url=url, replaced=primary, runtime=page.runtime)
    return url, _finish(result, merged, pick)


async def _mirror_products(
    r18_db: R18Database | None, number: str, anchor_cid: str | None, logger: Any
) -> list[EditionProduct] | None:
    """r18 镜像里这个番号同一部片的全部商品; 镜像未配置或查询失败返回 ``None`` (只记日志, 不影响刮削)."""
    if r18_db is None:
        return None
    # (fork) 总时限按读库的超时与重试设置算; 超时只丢版次判断, 不拖垮整站抓取
    budget = r18_db.lookup_timeout_s
    try:
        async with asyncio.timeout(budget), r18_db.session() as session:
            rows = await R18Repository(session).find_edition_rows(number, anchor_cid=anchor_cid)
    except (
        TimeoutError
    ):  # (fork) 到了总时限: 记「超时」, 不报成连不上 (建连超时已由 ``session()`` 转成 ``R18Unavailable``)
        task_issues.warn("从 r18 查同一部片的各版本", number, f"超时 (超过 {budget:g} 秒)")
        logger.warning("r18 edition lookup timed out", number=number, timeout_s=budget)
        partial.missed(partial.EDITION)
        return None
    except (SQLAlchemyError, OSError, R18Unavailable) as exc:
        report_read_failure("从 r18 查同一部片的各版本", number, exc)  # (fork)
        logger.warning("r18 edition lookup failed", number=number, exc_info=True)
        partial.missed(partial.EDITION)
        return None
    return [to_product(number, row) for row in rows]


def _page_fits(page: MediaMetadata, file_duration: FileDuration) -> bool:
    """抓到的页面片长与文件相符: 贴合或在用户容差内任一."""
    return tight_runtime(page.runtime, file_duration) or file_duration.matches(page.runtime) is True


def _same_edition(first: EditionProduct, other: EditionProduct) -> bool:
    return first.same_number == other.same_number and (
        first.suffix == other.suffix if first.same_number else first.title == other.title
    )


async def _from_mirror(
    query: SearchQuery,
    result: MediaMetadata,
    products: Sequence[EditionProduct],
    file_duration: FileDuration,
    hooks: EditionHooks,
) -> tuple[str, MediaMetadata] | None:
    standards = [p for p in products if p.is_standard]
    pick = pick_by_duration(standards, products, file_duration)
    if pick is None or pick.kind is EditionKind.STANDARD:
        return None
    # 同一版次的配信与实体页都试 (配信优先): SDDE-733 的配信页已下架时, 实体页还可能在.
    same = sorted(
        (p for p in products if not p.evidence_only and _same_edition(p, pick.product)),
        key=lambda p: (
            p.product_id != pick.product.product_id or p.service != pick.product.service,
            p.service != "digital",
        ),
    )
    for product in same[:_EDITION_PROBE_LIMIT]:
        url = _product_url(product, hooks)
        pages = await _probe(query, [url], hooks, limit=1)
        if not pages or not _page_fits(pages[0][1], file_duration):
            continue
        page = pages[0][1]
        partner_dvd = next((p.dvd_id for p in same if p.dvd_id), None)
        hooks.logger.info("edition page matches file", number=query.number, url=url, kind=str(pick.kind))
        return url, _finish(result, page, EditionPick(product, pick.kind), product.dvd_id or partner_dvd)
    return None


async def _from_derived(
    query: SearchQuery, primary: str, result: MediaMetadata, file_duration: FileDuration, hooks: EditionHooks
) -> tuple[str, MediaMetadata] | None:
    """镜像不可用时按选定页的 cid 加 ``v`` / ``ex`` / ``sp`` 推导 (同柜台)."""
    base, service = url_cid(primary), hooks.service_of(primary)
    if base is None or service is None:
        return None
    urls = [
        _digital_url(f"{base}{s}") if service == "digital" else hooks.mono_url(f"{base}{s}")
        for s in sorted(SPECIAL_SUFFIXES)
    ]
    pages = await _probe(query, urls, hooks, limit=_EDITION_PROBE_LIMIT)
    found = _pick_page(query, result, pages, file_duration, hooks)
    if found is None:
        return None
    url, page, pick = found
    # 推导出的页面标题与片长同样要满足版次规则 (``classify`` 在 ``pick_by_duration`` 里已判过).
    hooks.logger.info("derived edition page matches file", number=query.number, url=url, kind=str(pick.kind))
    return url, _finish(result, page, pick)


async def resolve_edition(
    query: SearchQuery,
    primary: str,
    urls: Sequence[str],
    result: MediaMetadata,
    hooks: EditionHooks,
) -> tuple[str, MediaMetadata]:
    """选定页面 ``primary`` / ``result`` 的片长与文件对不上时换成片长吻合的特典版 / 分割版页面; 没有结论原样返回.

    选定的页面本身就是特典版且片长吻合时只补上版次记录.
    """
    file_duration = query.file_duration
    if file_duration is None:
        return primary, result
    verdict = file_duration.matches(result.runtime)
    if verdict is None:
        return primary, result
    # 门槛是「文件与选定页贴合」, 不是用户容差: 默认容差 (10% / 5 分) 下 149 分的普通版也算吻合 163.6 分的文件, 但文件其实是 164 分的特典版.
    if tight_runtime(result.runtime, file_duration):
        return primary, _annotate_special_page(query, result)
    products = await _mirror_products(hooks.r18_db, query.number, url_cid(primary), hooks.logger)
    found = await _from_search(query, primary, urls, result, file_duration, hooks, products)
    if found is None:
        if products is not None:
            found = await _from_mirror(query, result, products, file_duration, hooks)
        elif verdict is False and file_duration.seconds > (result.runtime or 0) * 60:
            # 镜像用不了才推导 (多发请求, 仍用用户容差当门槛); 文件比标称短的不会是特典版 (分割版也只在镜像里有数据时才判).
            found = await _from_derived(query, primary, result, file_duration, hooks)
    if found is not None:
        return found
    # 没找到别的版次: 选定页本身是特典版 (在用户容差内但不贴合) 时仍要补上版次记录, 否则标签丢失.
    return primary, (_annotate_special_page(query, result) if verdict is True else result)
