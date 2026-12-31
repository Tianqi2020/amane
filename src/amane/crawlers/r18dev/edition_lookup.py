"""r18.dev 镜像里同一部片的商品查询与按文件片长重选 (Q157): ``R18Repository`` 只在 ``find_edition_rows`` 与 ``get_detail`` 里各调一处.

规则 (版次判定、选择) 在 ``crawlers.editions``, 行的拼法与严格过滤在 ``edition_rows``; 这里只放要连接的查询.
"""

import datetime
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..editions import EditionKind, EditionRef, cid_suffix, dvd_id_suffix, edition_ref, pick_by_duration, sibling_refs
from .edition_cache import cached_edition_rows  # (fork) 一次刮削内共用查询结果
from .edition_rows import (
    BODY_LIMIT,
    EVIDENCE_ONLY_KEY,
    candidate_keys,
    cid_regex,
    dvd_id_bounds,
    other_number_specials,
    sorted_rows,
    to_product,
)
from .repository import _VIDEO_COLS as VIDEO_COLS
from .repository import _row_year as row_year
from .repository import _same_film as same_film

if TYPE_CHECKING:
    from ..models import FileDuration

__all__ = ["EditionLookup"]

logger = structlog.get_logger(__name__)

#: 另起番号的特典版只在参照行发行日前后这么多天里找.
_OTHER_NUMBER_WINDOW = datetime.timedelta(days=60)


class EditionLookup:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def find_rows(self, number: str, *, anchor: dict | None = None, anchor_cid: str | None = None) -> list[dict]:
        """同一部片的全部商品行 (普通版、特典版、分割版、包装版...), 最早发行的在前, 至多 ``BODY_LIMIT`` 条. 全部走索引 (见 ``edition_rows``).

        1. 同号商品: 品番前缀范围 (``SDDE-733`` 含 ``SDDE-733-V``) 找到实体商品, 再按它们的厂商代码与后缀拼出配信商品
           (配信行带店铺前缀又没有品番, ``find_video_rows`` 找不到) 与通用后缀 ``v`` / ``ex`` / ``sp`` 的去零 cid 键, 等值查询;
           查回来的行用 ``cid_suffix`` 严格过滤, 并要求与参照行是同一部片 (同一品番会被不同年代的作品复用).
        2. 另起番号的特典版: 同片商、参照行发行日前后 60 天的行里, 标题带特典标记且标题核心与参照行相同的; 其中与这部片 (参照行与同一部片
           已知各行的演员并集) 有交集、去掉标记后整题与参照行相似度 >= 0.8 且片长比参照行长的才是确认的 (可被选), 其余行带 ``EVIDENCE_ONLY_KEY`` 只作证据.

        ``anchor`` 是调用方已选中的主行, 作同一部片的参照; DMM 一侧只有选定页的 cid (``anchor_cid``), 取镜像里 cid 相同的行; 都没给时取品番精确命中的行.
        """
        if anchor is None and anchor_cid is not None:
            # (fork) DMM 一侧只有 cid: 先查出锚点行, 再与 r18dev (整行锚点) 走同一条路径, 两边结果一致 (Q179).
            # 查不到锚点行时照旧只按品番找, 但不写共用缓存 (否则 r18dev 之后拿到的是没有锚点的结果).
            anchor = await self._anchor_row(anchor_cid)
            if anchor is None:
                return await self._find_rows(number, anchor=None, anchor_cid=anchor_cid)
        anchor_key = anchor["content_id"] if anchor is not None else None
        return await cached_edition_rows(
            number, anchor_key, lambda: self._find_rows(number, anchor=anchor, anchor_cid=None)
        )

    async def _anchor_row(self, content_id: str) -> dict | None:
        """镜像里 cid 相同的行 (配信与实体同 cid 时取最早发行的)."""
        result = await self.session.execute(
            text(
                f"SELECT {VIDEO_COLS} FROM derived_video WHERE content_id = :cid "
                "ORDER BY release_date ASC NULLS LAST, service_code LIMIT 1"
            ),
            {"cid": content_id},
        )
        row = next(iter(result.mappings().all()), None)
        return dict(row) if row is not None else None

    async def _find_rows(self, number: str, *, anchor: dict | None, anchor_cid: str | None) -> list[dict]:
        bounds = dvd_id_bounds(number)
        if not bounds:
            return []
        clause = " OR ".join(f"(upper(dvd_id) >= :lo{i} AND upper(dvd_id) < :hi{i})" for i in range(len(bounds)))
        params: dict[str, object] = {}
        for i, (low, high) in enumerate(bounds):
            params[f"lo{i}"], params[f"hi{i}"] = low, high
        by_dvd = await self.session.execute(
            text(
                f"SELECT {VIDEO_COLS} FROM derived_video WHERE {clause} "
                "ORDER BY release_date ASC NULLS LAST, content_id, service_code LIMIT 60"
            ),
            params,
        )
        found = [dict(row) for row in by_dvd.mappings().all() if dvd_id_suffix(number, row.get("dvd_id")) is not None]
        seeds = [*found, *([anchor] if anchor is not None else [])]
        keys = candidate_keys(number, seeds)
        by_key = await self.session.execute(
            text(
                f"SELECT {VIDEO_COLS} FROM derived_video "
                "WHERE lower(replace(replace(content_id, '0', ''), '-', '')) = ANY(:keys) "
                "AND content_id ~* :pattern "
                "ORDER BY release_date ASC NULLS LAST, content_id, service_code LIMIT 100"
            ),
            {"keys": keys, "pattern": cid_regex(number)},
        )
        rows = {
            (row["content_id"], row["service_code"]): dict(row)
            for row in by_key.mappings().all()
            if cid_suffix(number, row["content_id"]) is not None
        }
        for row in found:
            rows.setdefault((row["content_id"], row["service_code"]), row)
        if anchor is None and anchor_cid is not None:
            anchor = next((r for r in rows.values() if r["content_id"] == anchor_cid), None)
        reference = anchor or next((r for r in found if dvd_id_suffix(number, r.get("dvd_id")) == ""), None)
        if reference is None:
            reference = next(iter(sorted_rows(list(rows.values()))), None)
        if reference is not None:
            # 同号商品要与参照行是同一部片: 品番被不同年代 / 不同片商的作品复用时, 别片的商品不能混进来.
            rows = {key: row for key, row in rows.items() if row is reference or same_film(reference, row)}
        ordered = sorted_rows(list(rows.values()))
        if reference is not None:
            ordered.extend(await self._other_number_specials(number, reference, ordered))
        return ordered[:BODY_LIMIT]

    async def _other_number_specials(self, number: str, reference: dict, known: list[dict]) -> list[dict]:
        """另起番号的特典版 (``CAWB-078`` 对 ``CAWD-077``): 同片商、参照行发行日前后 60 天内的行, 再按标题 / 演员 / 片长判定 (见 ``other_number_specials``)."""
        maker = reference.get("maker_id")
        released = reference.get("release_date")
        if maker is None or not isinstance(released, datetime.date):
            return []
        stmt = text(
            f"SELECT {VIDEO_COLS} FROM derived_video WHERE maker_id = :maker "
            "AND release_date >= :since AND release_date <= :until AND title_ja IS NOT NULL "
            "ORDER BY release_date ASC NULLS LAST, content_id, service_code"  # (fork) 时间窗已限定范围, 不按行数截
        )
        result = await self.session.execute(
            stmt,
            {"maker": maker, "since": released - _OTHER_NUMBER_WINDOW, "until": released + _OTHER_NUMBER_WINDOW},
        )
        candidates = [dict(r) for r in result.mappings().all()]
        known_ids = [str(r["content_id"]) for r in known]
        # 先只按标题找出候选, 有候选才查演员 (多数番号没有另起番号的特典版, 不多发查询).
        confirmed, evidence = other_number_specials(reference, candidates, number, known=known_ids)
        possible = [*confirmed, *evidence]
        if not possible:
            return []
        reference_id = str(reference["content_id"])
        cast = await self._cast_ids([reference_id, *known_ids, *(str(r["content_id"]) for r in possible)])
        # 这部片的演员取参照行与同一部片已知各行 (配信、实体) 的并集: 任一行带演员资料就够.
        cast[reference_id] = frozenset().union(*(cast.get(cid, frozenset()) for cid in {reference_id, *known_ids}))
        confirmed, evidence = other_number_specials(reference, candidates, number, known=known_ids, cast=cast)
        return sorted_rows(confirmed) + sorted_rows([{**row, EVIDENCE_ONLY_KEY: True} for row in evidence])

    async def _cast_ids(self, content_ids: list[str]) -> dict[str, frozenset[int]]:
        """商品 → 演员 id 集合."""
        stmt = text("SELECT content_id, actress_id FROM derived_video_actress WHERE content_id = ANY(:cids)")
        rows = (await self.session.execute(stmt, {"cids": content_ids})).all()
        cast: dict[str, set[int]] = {}
        for content_id, actress_id in rows:
            cast.setdefault(str(content_id), set()).add(int(actress_id))
        return {cid: frozenset(ids) for cid, ids in cast.items()}

    async def reselect(
        self, number: str, row: dict, mono_row: dict | None, file_duration: FileDuration, year: int | None = None
    ) -> tuple[dict, dict | None, EditionRef | None, list[EditionRef]]:
        """按文件片长在同一部片的全部商品里重选主行; 通販伙伴取同后缀、同一部片的实体行 (配不上就没有). 没有结论时主行不变.
        第四项是同一部片里内容不同的商品 (特典版 / 分割版) 的记录, 无论有没有换商品都带出.
        给了 ``year`` (hint 的年份) 时只在发行年份相差不超过一年的商品里选: 同号的别的年代作品不能因为片长吻合被选中."""
        found = await self.find_rows(number, anchor=row)
        if year is not None:
            found = [r for r in found if (y := row_year(r)) is None or abs(y - year) <= 1]
        products = {(p.product_id, p.service): (p, r) for r in found for p in (to_product(number, r),)}
        standards = [p for p, _ in products.values() if p.is_standard]
        others = [p for p, _ in products.values() if not p.is_standard]
        pick = pick_by_duration(standards, others, file_duration)
        siblings = sibling_refs(standards, others)
        if pick is None or (pick.product.product_id, pick.product.service) == (
            row["content_id"],
            row.get("service_code"),
        ):
            return row, mono_row, None, siblings
        if pick.kind is EditionKind.STANDARD and file_duration.matches(row.get("runtime_mins")) is True:
            # 原主行在用户容差内: 只为特典版 / 分割版而换, 不在普通版之间来回 (配信 149 与实体 145 都吻合 143 分的文件时保持原主行).
            return row, mono_row, None, siblings
        chosen = products[(pick.product.product_id, pick.product.service)][1]
        partner: dict | None = None
        if chosen.get("service_code") == "digital":
            partner = next(
                (
                    r
                    for p, r in products.values()
                    if p.service == "mono"
                    and p.same_number == pick.product.same_number
                    and p.suffix == pick.product.suffix
                    and same_film(chosen, r)
                ),
                None,
            )
        ref = edition_ref(pick, dvd_id=chosen.get("dvd_id") or (partner or {}).get("dvd_id"))
        logger.info(
            "edition chosen by file duration",
            number=number,
            content_id=chosen.get("content_id"),
            kind=str(ref.kind),
            replaced=row.get("content_id"),
            runtime=chosen.get("runtime_mins"),
        )
        return chosen, partner, ref, siblings
