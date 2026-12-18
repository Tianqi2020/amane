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

from ..aggregate.stale import current_sources, needs_refetch_mark
from ..crawlers.editions import tight_runtime
from ..crawlers.hint import hint_conflict
from ..aggregate.identity import FileWitness, WitnessDecision, build_views, judge_sites, protected_first_site
from ..aggregate.product_pick import PickSettings
from ..config.manager import VideoInfoConfig
from ..crawlers.models import FileDuration, MediaMetadata
from ..crawlers.preferred_id import (
    CID_SITES,
    PREFERRED_SITES,
    cid_key,
    cid_of,
    edition_compatible,
    is_physical_page,
    same_cid,
)
from ..db.models import IdentityResolution, IdentityReviewStatus
from ..db.raw_archive import payload_sha256
from ..lineage import runtime as lineage_runtime
from ..lineage.store import JUDGMENTS, VALUES, VERDICTS
from .file_witness import build_file_witness
from .legacy_nfo import NFO_SOURCE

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
_DOUBTED_WITNESS = frozenset({"held", "discredited", "vote"})
"""第二层判定的文件证据结论: 被质疑 (``discredited``)、扣着 (``held``)、来源在投票 (``vote``) 时, 选中的商品本身还没定, 不给偏好."""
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
    if hint is not None and not hint.weak:
        try:
            meta = MediaMetadata(**snap)
        except TypeError:
            return False
        if hint_conflict(meta, hint) is not None:
            return False
    return True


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
) -> dict[str, VerifiedId]:
    """站名 (``r18dev`` / ``dmm``) -> 已核实的 content_id 与依据; 判据见模块说明. 纯函数."""
    if identity_doubted or manual_external_ids or "external_ids" in locked_fields:
        return {}
    if judgment is not None and judgment.get("witness_decision") in _DOUBTED_WITNESS:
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
        by_identity = duration is not None and any(
            by_key.get(k) is not None
            and by_key[k].get("verdict") in _TRUSTED_VERDICTS
            and tight_runtime(by_key[k].get("site_runtime"), duration)
            and by_key[k].get("payload_sha256") == payload_sha256(usable[k])
            for k in keys
        )
        value = next((str(usable[k]["external_id"]).strip() for k in keys if usable[k].get("external_id")), cid)
        if is_physical_page(value):
            continue  # 钉在通販页上会让配信页再也合并不进来: 通販页只能当多源一致的证据, 不当偏好
        if by_identity:
            out[site] = VerifiedId(value, BASIS_IDENTITY)
        elif (ck := cid_key(cid)) is not None and len(agreed.get(ck, ())) >= 2:
            out[site] = VerifiedId(value, BASIS_MULTI_SOURCE)
    return out


def pin_counter_evidence(
    witness: FileWitness | None, raw: Mapping[str, Any]
) -> tuple[WitnessDecision, str | None] | None:
    """纯函数: 用见证规则 (``judge_sites``) 重判 ``raw`` 里的站点快照, 见 ``_counter_evidence``."""
    if witness is None or witness.view is None or witness.nfo is None:
        return None
    items: list[tuple[str, MediaMetadata]] = []
    for key, snap in current_sources(raw).items():
        if _base(key) == NFO_SOURCE or not isinstance(snap, Mapping):
            continue
        try:
            items.append((key, MediaMetadata.model_validate({k: v for k, v in snap.items() if not k.startswith("_")})))
        except ValueError:
            continue
    views = build_views(items)
    if not views:
        return None
    judgement = judge_sites(views, protected_first_site(views, lambda _site: False), witness)
    report = judgement.witness
    if report is None or report.decision in (WitnessDecision.NONE, WitnessDecision.DISCREDITED):
        return None
    return report.decision, cid_of(witness.nfo.source_url)


async def _counter_evidence(
    repo: Repository,
    meta: Metadata,
    *,
    bound: MediaFile,
    copy_seconds: float,
    video_info: VideoInfoConfig,
    pick: PickSettings | None,
) -> tuple[WitnessDecision, str | None] | None:
    """已核实的 cid 的反证复核 (同号撞片): 文件片长 / 所在目录名 / 旧 NFO 商品链接与独立站点组互相印证地指向另一部商品时, 钉住的 cid 不再可信.

    用与刮削同一套见证规则 (``judge_sites``) 重判库里这部片现有的站点快照: 返回 (判定, 旧 NFO 商品链接的 cid); 没有旧 NFO / 没有可比的站 /
    没有对立站时为 ``None`` (没有反证, 照常用钉住的 cid). 判定是 ``FILE`` / ``USER`` / ``VOTE`` / ``DURATION`` 为旧 NFO 那部胜出, ``HELD`` 为定不下 (证据矛盾)."""
    witness = await build_file_witness(
        repo,
        number=meta.number,
        variant=meta.variant or "",
        bound=bound,
        copy_seconds=copy_seconds,
        duration_percent=video_info.duration_tolerance_percent,
        duration_minutes=video_info.duration_tolerance_minutes,
        allow_disk=False,
        pick=pick,
    )
    return pin_counter_evidence(witness, meta.raw)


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
    pick: PickSettings | None = None,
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
    except Exception:  # 第二层是旁路, 读不到就不给偏好
        logger.warning("preferred content_id: lineage unreadable, skipped", metadata_id=meta.id, exc_info=True)
        return {}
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
    )
    ids = {site: verified.content_id for site, verified in found_ids.items()}
    if bound is None or not copy_seconds or video_info is None:
        return ids
    # 反证复核: 钉住的 cid 本身可能就是错的 (多源一致只说明镜像站抄了同一个商品, 不说明它是这个文件). 已核实 / 钉选也要接受复核.
    try:
        counter = await _counter_evidence(
            repo, meta, bound=bound, copy_seconds=copy_seconds, video_info=video_info, pick=pick
        )
    except Exception:  # 复核是旁路, 出错就照原样
        logger.warning("preferred content_id: counter evidence failed, skipped", metadata_id=meta.id, exc_info=True)
        return ids
    if counter is None:
        return ids
    decision, nfo_cid = counter
    if decision is WitnessDecision.HELD:
        logger.info("preferred content_id dropped: file evidence conflicts", metadata_id=meta.id, number=meta.number)
        return {}
    pinned = {site: cid for site, cid in ids.items() if cid_of(cid) is not None}
    if nfo_cid is None or (pinned and all(same_cid(cid_of(v), nfo_cid) for v in pinned.values())):
        return ids
    logger.info(
        "preferred content_id replaced by the film the file evidence points to",
        metadata_id=meta.id,
        number=meta.number,
        dropped=sorted(pinned),
        content_id=nfo_cid,
    )
    # 钉的是另一个商品: 换成旧 NFO 商品链接的 cid (r18dev 按 cid 挑; DMM 通販页不钉, 由来源按文件片长在候选里挑)
    return {"r18dev": nfo_cid} if "r18dev" in {_base(s) for s in sites} else {}
