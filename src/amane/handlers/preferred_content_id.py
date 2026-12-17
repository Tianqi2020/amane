"""(fork) 刮削选商品时优先用库里已核实的 content_id (``SearchQuery.preferred_ids``).

r18dev / DMM 同一个番号常有几条商品 (配信、通販、蓝光...), 来源按年份线索 / 片长挑一条; 库里这部片 (同一条目 ``(番号, variant)``) 已经有
content_id 时, 日常刮削却不参考它, 年份线索落在另一版的年份就会改选. 这里从库里现有的、可追溯的记录判断一个 content_id 能不能当偏好:

1. 对得上: 规范化后番号一致, 版次后缀与条目一致 (``crawlers.preferred_id.edition_compatible``).
2. 有核实依据, 满足其一:
   - 身份核对: 第二层当前判定里这个站的逐站结论是 ``accepted`` / ``released`` 且与文件片长 ``match``, 并且结论针对的就是库里这份快照 (``payload_sha256`` 相同);
   - 多源一致: 库里有效快照 (去掉 ``_stale`` 与 ``_identity`` 的) 里至少两个不同的来源指向同一个 cid (``CID_SITES``; r18dev 的 jp / zh_cn 算一个来源).
3. 没被否定: 该站快照没有 ``_identity`` / ``_stale`` 标记, 第二层当前判定里该站不是 excluded / held / disputed / demoted; 这部片没有待确认的身份审核、
   也没有结案为「是旧 NFO 那部」的 (网上的站被判成另一部); ``external_ids`` 没被锁定、第二层没有人工写入记录、库里 ``external_ids`` 没被改得与快照不同;
   用户这次点名强制重刮 (``fresh_sites``) 的站不用.

不满足就不给偏好, 来源照原选法. 不加开关: 这是默认行为.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog

from ..aggregate.stale import current_sources
from ..crawlers.preferred_id import CID_SITES, PREFERRED_SITES, cid_key, cid_of, edition_compatible
from ..db.models import IdentityResolution, IdentityReviewStatus
from ..db.raw_archive import payload_sha256
from ..lineage import runtime as lineage_runtime
from ..lineage.store import VALUES, VERDICTS

if TYPE_CHECKING:
    from ..db.models import IdentityReview, Metadata
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["VerifiedId", "library_preferred_ids", "verified_content_ids"]

BASIS_IDENTITY = "identity_match"
BASIS_MULTI_SOURCE = "multi_source"
_DOUBTED_VERDICTS = frozenset({"excluded", "held", "disputed", "demoted"})
_TRUSTED_VERDICTS = frozenset({"accepted", "released"})
_YEAR_KEYS = ("release", "release_physical", "release_digital")
_YEAR = re.compile(r"(?<!\d)(\d{4})(?!\d)")


@dataclass(frozen=True)
class VerifiedId:
    content_id: str
    basis: str
    """``identity_match`` (身份核对) / ``multi_source`` (多源一致)."""


def _base(site_key: str) -> str:
    return site_key.split(":", 1)[0]


def _years(snapshot: Mapping[str, Any]) -> list[int]:
    """快照里的发行年份 (发行日 / 实体版发售日 / 配信日, 与 ``crawlers.hint.release_years`` 同口径)."""
    found = (_YEAR.search(str(snapshot.get(key) or "")) for key in _YEAR_KEYS)
    return [int(m.group(1)) for m in found if m is not None]


def _doubted(identity_reviews: Sequence[IdentityReview]) -> bool:
    """这部片的身份被质疑过: 有待确认的审核 (旧 NFO 对不上 / 片长不符), 或用户结案为「是旧 NFO 那部」."""
    return any(
        review.status is IdentityReviewStatus.PENDING or review.resolution is IdentityResolution.NFO
        for review in identity_reviews
    )


def verified_content_ids(
    *,
    number: str,
    variant: str,
    raw: Mapping[str, Any],
    external_ids: Mapping[str, str],
    locked_fields: Collection[str],
    verdicts: Sequence[Mapping[str, Any]],
    manual_external_ids: bool,
    identity_doubted: bool,
    fresh_sites: Collection[str] = (),
) -> dict[str, VerifiedId]:
    """站名 (``r18dev`` / ``dmm``) -> 已核实的 content_id 与依据; 判据见模块说明. 纯函数."""
    if identity_doubted or manual_external_ids or "external_ids" in locked_fields:
        return {}
    usable = current_sources(raw)
    doubted_sites = {str(v["site_key"]) for v in verdicts if v.get("verdict") in _DOUBTED_VERDICTS}
    agreed: dict[tuple[str, str, str, str], set[str]] = {}
    for key, snap in usable.items():
        cid = cid_of(snap.get("external_id")) if isinstance(snap, Mapping) else None
        ck = cid_key(cid) if cid else None
        if ck is not None and _base(key) in CID_SITES:
            agreed.setdefault(ck, set()).add(_base(key))
    out: dict[str, VerifiedId] = {}
    for site in sorted(PREFERRED_SITES):
        keys = [k for k in usable if _base(k) == site]
        if not keys or site in fresh_sites or any(k in fresh_sites for k in keys):
            continue
        cids = {cid_of(usable[k].get("external_id")) for k in keys}
        if len(cids) != 1 or None in cids:  # 同一来源的几个语言快照指向不同商品: 自己都不一致, 不当偏好
            continue
        (cid,) = cids
        assert cid is not None
        if any(k in doubted_sites or (external_ids.get(k) not in (None, usable[k].get("external_id"))) for k in keys):
            continue
        years = [y for k in keys for y in _years(usable[k])]
        if not edition_compatible(
            number, variant, cid, source_url=next((usable[k].get("source_url") for k in keys), None), years=years
        ):
            continue
        by_identity = any(
            v.get("site_key") in keys
            and v.get("verdict") in _TRUSTED_VERDICTS
            and v.get("duration_relation") == "match"
            and v.get("payload_sha256") == payload_sha256(usable[str(v["site_key"])])
            for v in verdicts
        )
        if by_identity:
            out[site] = VerifiedId(cid, BASIS_IDENTITY)
        elif (ck := cid_key(cid)) is not None and len(agreed.get(ck, ())) >= 2:
            out[site] = VerifiedId(cid, BASIS_MULTI_SOURCE)
    return out


async def library_preferred_ids(
    repo: Repository, meta: Metadata | None, *, fresh_sites: Collection[str] = ()
) -> dict[str, str]:
    """库里这部片 (同一条目) 已核实的 content_id: ``{站名: cid}``, 交给 ``SearchQuery.preferred_ids``; 没有 / 读第二层失败时为空."""
    if meta is None or meta.id is None or not meta.raw:
        return {}
    verdicts: list[dict[str, Any]] = []
    manual = False
    store = lineage_runtime.get_store()
    if store is not None:
        try:
            if meta.lineage_judgment_id is not None:
                verdicts = await store.rows(VERDICTS, {"judgment_id": meta.lineage_judgment_id})
            values = await store.rows(VALUES, {"metadata_id": meta.id, "field": "external_ids"})
            manual = any(row.get("origin") == "manual" for row in values)
        except (
            Exception
        ):  # 第二层是旁路: 读不到就按没有身份核对依据处理 (多源一致仍可用), 但人工改值无从排除 -> 保守起见不给偏好
            logger.warning("preferred content_id: lineage unreadable, skipped", metadata_id=meta.id, exc_info=True)
            return {}
    reviews = await repo.list_identity_reviews_of_metadata(meta.id)
    found = verified_content_ids(
        number=meta.number,
        variant=meta.variant,
        raw=meta.raw,
        external_ids=meta.external_ids,
        locked_fields=meta.locked_fields,
        verdicts=verdicts,
        manual_external_ids=manual,
        identity_doubted=_doubted(reviews),
        fresh_sites=fresh_sites,
    )
    return {site: verified.content_id for site, verified in found.items()}
