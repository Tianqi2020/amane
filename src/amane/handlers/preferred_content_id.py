"""(fork) 刮削选商品时优先用库里已核实的 content_id (``SearchQuery.preferred_ids``).

r18dev / DMM 同一个番号常有几条商品 (配信、通販、蓝光...), 来源按年份线索 / 片长挑一条; 库里这部片 (同一条目 ``(番号, variant)``) 已经有
content_id 时, 日常刮削却不参考它, 年份线索落在另一版的年份就会改选. 这里从库里现有的、可追溯的记录判断一个 content_id 能不能当偏好
(给的值: r18dev 是 cid, DMM 是详情页地址, 配信 / 通販要分开). 偏好是软的, 不满足下面任一条就不给, 来源照原选法:

1. 先决条件: 这次读了库里的元数据缓存 (强制重刮 / 拆分后重刮不带偏好, 由调用方判断); 路由里有 r18dev 或 dmm; 第二层可读 (没有 / 出错都不给);
   第二层当前判定的 ``witness_decision`` 不是 ``held`` / ``discredited`` / ``vote`` (文件证据被质疑或来源在投票); 这部片没有待确认的身份审核,
   没有结案为 ``confirmed`` (只放行整理, 不是判定) 或 ``nfo`` (网上的站被判成另一部); ``external_ids`` 没被锁定、没有人工写入记录、
   库里 ``external_ids`` 没被改得与快照不同.
2. 对得上: 规范化后番号一致, cid 后缀与条目一致 (普通番号必须为空), 快照自己标的版次是普通版 (``crawlers.preferred_id.edition_compatible``).
3. 可用的快照 (``usable``): 去掉 ``_stale`` / ``_identity`` / 带 demoted、disputed 记录的; 第二层逐站结论不是 excluded / held / disputed / demoted、
   与文件片长不是 near / far; 与强线索没有冲突 (``hint_conflict``); 不是这次点名强制重刮 (``fresh_sites``) 的站.
4. 核实依据, 满足其一:
   - 身份核对: 逐站结论是 ``accepted`` / ``released``, 与文件片长贴合 (``editions.tight_runtime``: 差 3 分钟或 3% 以内, 不是用户设的宽容差),
     并且结论针对的就是库里这份快照 (``payload_sha256`` 相同);
   - 多源一致: 至少两个不同的来源的可用快照指向同一个 cid (``CID_SITES``; r18dev 的 jp / zh_cn 算一个来源).

不加开关: 这是默认行为.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog

from .. import task_issues  # (fork)
from ..aggregate.stale import current_sources, needs_refetch_mark
from ..config.manager import VideoInfoConfig
from ..crawlers.editions import tight_runtime
from ..crawlers.hint import hint_conflict
from ..crawlers.models import FileDuration, MediaMetadata
from ..crawlers.preferred_id import (
    CID_SITES,
    PREFERRED_SITES,
    cid_key,
    cid_of,
    edition_compatible,
    is_physical_page,
)
from ..db.models import IdentityResolution, IdentityReviewStatus
from ..db.raw_archive import payload_sha256
from ..enums import SiteName
from ..lineage import runtime as lineage_runtime
from ..lineage.first_layer import FirstLayer, match_first_layer
from ..lineage.store import JUDGMENTS, VALUES, VERDICTS
from ..sources import runtime as sources_runtime

if TYPE_CHECKING:
    from ..crawlers.models import SearchHint
    from ..db.models import IdentityReview, MediaFile, Metadata
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["VerifiedId", "library_preferred_ids", "verified_content_ids"]

BASIS_IDENTITY = "identity_match"
BASIS_MULTI_SOURCE = "multi_source"
_DOUBTED_VERDICTS = frozenset({"excluded", "held", "disputed", "demoted"})
_TRUSTED_VERDICTS = frozenset({"accepted", "released"})
_OFF_DURATION = frozenset({"near", "far"})
_CLEARED_RESOLUTIONS = frozenset({IdentityResolution.ONLINE, IdentityResolution.RECHECKED})
_YEAR_KEYS = ("release", "release_physical", "release_digital")
_YEAR = re.compile(r"(?<!\d)(\d{4})(?!\d)")


@dataclass(frozen=True)
class VerifiedId:
    content_id: str
    """r18dev 为 cid, DMM 为详情页地址 (配信 / 通販要分开)."""
    basis: str
    """``identity_match`` (身份核对) / ``multi_source`` (多源一致)."""


def _base(site_key: str) -> str:
    return site_key.split(":", 1)[0]


def _years(snapshot: Mapping[str, Any]) -> list[int]:
    """快照里的发行年份 (发行日 / 实体版发售日 / 配信日, 与 ``crawlers.hint.release_years`` 同口径)."""
    found = (_YEAR.search(str(snapshot.get(key) or "")) for key in _YEAR_KEYS)
    return [int(m.group(1)) for m in found if m is not None]


def _edition_kind(snapshot: Mapping[str, Any]) -> str | None:
    edition = snapshot.get("edition")
    kind = edition.get("kind") if isinstance(edition, Mapping) else None
    return str(kind) if kind else None


def _doubted(identity_reviews: Sequence[IdentityReview]) -> bool:
    """这部片的身份被质疑过: 有待确认的审核, 或结案结论不是「网上那部 / 重刮后一致」 (``confirmed`` 只放行整理, 没有改变身份判定; ``nfo`` 是旧 NFO 那部)."""
    return any(
        review.status is IdentityReviewStatus.PENDING or review.resolution not in _CLEARED_RESOLUTIONS
        for review in identity_reviews
    )


def _file_duration(judgment: Mapping[str, Any] | None) -> FileDuration | None:
    """第二层判定当时的文件时长与容差; 没记录为 ``None``."""
    if judgment is None:
        return None
    seconds = judgment.get("file_duration_s")
    if not isinstance(seconds, int | float) or seconds <= 0:
        return None
    return FileDuration(
        float(seconds), float(judgment.get("tol_percent") or 0), float(judgment.get("tol_minutes") or 0)
    )


def _snapshot_ok(
    key: str, snap: Any, verdict: Mapping[str, Any] | None, *, fresh_sites: Collection[str], hint: SearchHint | None
) -> bool:
    """这份快照能当证据 / 偏好: 不是点名重刮的站, 没被质疑, 与文件片长不是 near / far, 与强线索没有冲突."""
    if not isinstance(snap, Mapping) or key in fresh_sites or _base(key) in fresh_sites or needs_refetch_mark(snap):
        return False
    if verdict is not None and (
        verdict.get("verdict") in _DOUBTED_VERDICTS or verdict.get("duration_relation") in _OFF_DURATION
    ):
        return False
    if hint is not None:
        try:
            meta = MediaMetadata(**snap)
        except TypeError:
            return False
        if hint_conflict(meta, hint) is not None:
            return False
    return True


def _trusted_online_sites(verdicts: Sequence[Mapping[str, Any]]) -> set[str]:
    """当前判定里认过身份的网上来源 (站名; 旧 NFO 不是网上来源)."""
    return {
        site
        for verdict in verdicts
        if verdict.get("verdict") in _TRUSTED_VERDICTS
        and (site := _base(str(verdict.get("site_key") or ""))) != SiteName.LOCAL_NFO
    }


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
    judgment: Mapping[str, Any] | None = None,
    hint: SearchHint | None = None,
    first_layer: Mapping[str, str] | None = None,
) -> dict[str, VerifiedId]:
    """站名 (``r18dev`` / ``dmm``) -> 已核实的 content_id 与依据; 判据见模块说明. 纯函数."""
    if identity_doubted or manual_external_ids or "external_ids" in locked_fields:
        return {}
    usable = current_sources(raw)
    by_key = {str(v["site_key"]): v for v in verdicts}
    qualified = {
        k: s for k, s in usable.items() if _snapshot_ok(k, s, by_key.get(k), fresh_sites=fresh_sites, hint=hint)
    }
    duration = _file_duration(judgment)
    agreed: dict[tuple[str, str, str, str], set[str]] = {}
    for key, snap in qualified.items():
        cid = cid_of(snap.get("external_id"))
        ck = cid_key(cid) if cid else None
        if ck is not None and _base(key) in CID_SITES:
            agreed.setdefault(ck, set()).add(_base(key))
    out: dict[str, VerifiedId] = {}
    corroborated = len(_trusted_online_sites(verdicts)) >= 2  # 只有一个网上来源时无从核对身份
    for site in sorted(PREFERRED_SITES):
        keys = [k for k in usable if _base(k) == site]
        # 这个站的每份快照都要可用: 有一份被质疑 / 点名重刮 / 与线索冲突, 这个站这次就不给偏好
        if not keys or site in fresh_sites or any(k not in qualified for k in keys):
            continue
        cids = {cid_of(usable[k].get("external_id")) for k in keys}
        if len(cids) != 1 or None in cids:  # 同一来源的几个语言快照指向不同商品: 自己都不一致, 不当偏好
            continue
        (cid,) = cids
        assert cid is not None
        if any(external_ids.get(k) not in (None, usable[k].get("external_id")) for k in keys):
            continue
        years = [y for k in keys for y in _years(usable[k])]
        source_url = next((usable[k].get("source_url") for k in keys), None)
        if not all(
            edition_compatible(
                number, variant, cid, source_url=source_url, years=years, edition_kind=_edition_kind(usable[k])
            )
            for k in keys
        ):
            continue
        by_identity = (
            corroborated
            and duration is not None
            and any(
                by_key.get(k) is not None
                and by_key[k].get("verdict") in _TRUSTED_VERDICTS
                and tight_runtime(by_key[k].get("site_runtime"), duration)
                # 第二层记的是第一层原来那份的哈希 (``lineage/first_layer.py``), 旧记录是按 ``raw`` 现算的
                and by_key[k].get("payload_sha256") in (payload_sha256(usable[k]), (first_layer or {}).get(k))
                for k in keys
            )
        )
        value = next((str(usable[k]["external_id"]).strip() for k in keys if usable[k].get("external_id")), cid)
        if is_physical_page(value):
            continue  # 钉在通販页上会让配信页再也合并不进来: 通販页只能当多源一致的证据, 不当偏好
        if by_identity:
            out[site] = VerifiedId(value, BASIS_IDENTITY)
        elif (ck := cid_key(cid)) is not None and len(agreed.get(ck, ())) >= 2:
            out[site] = VerifiedId(value, BASIS_MULTI_SOURCE)
    return out


async def library_preferred_ids(
    repo: Repository,
    meta: Metadata | None,
    *,
    sites: Collection[str],
    fresh_sites: Collection[str] = (),
    hint: SearchHint | None = None,
    bound: MediaFile | None = None,
    copy_seconds: float | None = None,
    video_info: VideoInfoConfig | None = None,
    pinned: Collection[str] = (),
) -> dict[str, str]:
    """库里这部片 (同一条目) 已核实的 content_id: ``{站名: 编号或地址}``, 交给 ``SearchQuery.preferred_ids``.

    ``sites``: 这次路由里的来源; 没有 r18dev / dmm 时整段跳过 (不查第二层). 没有库里元数据、没有第二层、读第二层失败时为空
    (人工改值与身份核对都无从核对, 保守起见不给偏好)."""
    if meta is None or meta.id is None or not meta.raw or not {_base(s) for s in sites} & PREFERRED_SITES:
        return {}
    store = lineage_runtime.get_store()
    if store is None:
        return {}
    variant = meta.variant or ""
    judgment: dict[str, Any] | None = None
    verdicts: list[dict[str, Any]] = []
    try:
        if meta.lineage_judgment_id is not None:
            found = await store.rows(JUDGMENTS, {"id": meta.lineage_judgment_id}, current=False)
            judgment = found[0] if found else None
            verdicts = await store.rows(VERDICTS, {"judgment_id": meta.lineage_judgment_id})
        values = await store.rows(VALUES, {"number": meta.number, "variant": variant, "field": "external_ids"})
    except Exception as exc:  # 第二层是旁路, 读不到就不给偏好
        task_issues.warn("读已核实的编号 (这次没有版本偏好)", meta.number, exc)  # (fork)
        logger.warning("preferred content_id: lineage unreadable, skipped", metadata_id=meta.id, exc_info=True)
        return {}
    try:
        matched = await match_first_layer(
            sources_runtime.get_store(), meta.raw, metadata_id=meta.id, number=meta.number, by_number=False
        )
    except Exception:
        logger.warning("preferred content_id: sources unreadable", metadata_id=meta.id, exc_info=True)
        matched = FirstLayer()
    manual = any(row.get("origin") == "manual" for row in values)
    reviews = await repo.list_identity_reviews_of_metadata(meta.id)
    found_ids = verified_content_ids(
        number=meta.number,
        variant=meta.variant,
        raw=meta.raw,
        external_ids=meta.external_ids,
        locked_fields=meta.locked_fields,
        verdicts=verdicts,
        manual_external_ids=manual,
        identity_doubted=_doubted(reviews),
        fresh_sites=fresh_sites,
        judgment=judgment,
        hint=hint,
        first_layer=matched.resolved,
    )
    # (fork, A1) 以前这里还有「反证复核」: 用旧 NFO 的商品链接当另一方, 判定旧 NFO 那部胜出时把钉住的 cid 换成 NFO 链接里的编号.
    # 旧 NFO 不是可信来源 (用户 2026-12-19), 这段已删; 钉住的编号只由已核实的网上证据决定.
    if SiteName.DMM in pinned:  # 用户指定了 DMM 的详情页: r18dev (DMM 的镜像) 不再按旧的核实结果钉商品
        found_ids.pop(SiteName.R18DEV.value, None)
    return {site: verified.content_id for site, verified in found_ids.items()}
