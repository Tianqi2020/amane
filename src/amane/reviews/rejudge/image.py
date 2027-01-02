"""封面待审的重审 (``image_reviews``).

只用审核行里存的候选图宽高与距离、``MISMATCH_DISTANCE`` / ``LOW_RESOLUTION_SHORT_SIDE``、影片现在的主选封面网址和
「保留已有图片」设置、影片番号 (主选封面网址带着本片番号就自证身份, 见 ``cover_review``); 不联网. 「保留已有图片」是用户有意关着的 (按现配置判, 不替用户改设置).
处理中 (``PROCESSING``) 的行不动.

横竖规则 (``media/cover_orient``): 比对只算与主选同类 (横 / 竖 / 方) 的候选, 同类的不够就撤回; 本地图与主选不同类也撤回.
主选是竖图而候选表里有横图时, 按新规则把第一张横图调到主选 (``thumb_urls`` 重排, 竖图不删), 这部片的待审行一并自动结案、
日志记原顺序 (撤销连顺序一起还原). 调整的前提在影片这一层判: 封面字段没锁、新主选与同类候选 (含本地图) 对得上 (距离用资源缓存里
已有的文件算, 本地图读库目录下的文件, 都不联网), 且这部片所有待审行都能因此结案; 否则不调整、行不动.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ... import task_issues
from ...aggregate.actor_merge import site_group
from ...crawlers.editions import cid_edition_kind, image_cid, url_names_number
from ...db.models import (
    ImageReview,
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
    Metadata,
)
from ...enums import MetadataField
from ...handlers.cover_review import NOT_COMPARABLE_NOTE, POSTER_LOW_KEY, SELF_IDENTIFIED_NOTE, UNVERIFIED_KEY
from ...lineage import runtime as lineage_runtime
from ...lineage.guard import lineage_write, note_source
from ...lineage.image_drift import duga_was_compared
from ...lineage.store import VALUES
from ...media.cover_hash import LOW_RESOLUTION_SHORT_SIDE, CoverFacts, distance, mismatch_distance, read_cover
from ...media.cover_orient import Lift, Size, cached_sizes, comparable, find_lift, is_promo_banner
from ...media.cover_ratio import short_hash
from ...media.cover_watermark import is_watermarked_url
from ...media.dmm_dvd_cover import film_edition_suffix, names_edition_product
from ...media.duga_cover import identity_cover, is_duga
from ...media.placeholders import is_placeholder_url
from .base import RowRejudger
from .protocol import ApplyResult, RejudgeContext, RejudgeKind, RejudgeOutcome, RejudgeVerdict

if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from ...db.repository import Repository
    from ...media.resource_store import ResourceStore

logger = structlog.get_logger()

ONLY_PLACEHOLDERS_NOTE = "其他站只有占位图, 没有可对照的封面"
"""封面对不上的待审里, 别的站的候选全是「没有图」占位图 (``media.placeholders.is_placeholder_url``): 没有可对照的封面, 撤回."""

WITHDRAW_PREFIX = "重审撤回: "
AUTO_PREFIX = "重审自动结案: "
UNDO_COVER_ORDER = "image_cover_order"
"""日志 ``follow_ups`` 里改了封面顺序的标记 (撤销时连 ``thumb_urls`` 一起还原)."""


def _primary(review: ImageReview) -> dict[str, Any] | None:
    return next((c for c in review.candidates if c.get("role") == "primary"), None)


def _short_side(candidate: dict[str, Any]) -> int | None:
    width, height = candidate.get("width"), candidate.get("height")
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        return min(width, height)
    return None


def _size_of(candidate: dict[str, Any] | None) -> Size | None:
    if candidate is None:
        return None
    width, height = candidate.get("width"), candidate.get("height")
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        return (width, height)
    return None


@dataclass(frozen=True)
class LiftPlan:
    """一部片的主选调整: 第一张横图提前; 已核对过这部片所有待审行都能因此结案."""

    lift: Lift
    reason: str

    def detail(self) -> dict[str, Any]:
        return {
            "url": self.lift.url,
            "front": self.lift.front,
            "size": list(self.lift.size),
            "front_size": list(self.lift.front_size),
        }


@dataclass(frozen=True)
class LiftBlocked:
    """主选是竖图而后面有横图, 但调整的前提不成立 (封面锁着、对不上、缓存里没有…): 行不动, 留给人."""

    reason: str


def judge_image(
    review: ImageReview,
    *,
    thumb_urls: Sequence[str] | None,
    keep_existing: bool,
    number: str | None = None,
    edition_suffix: str | None = None,
    plan: LiftPlan | LiftBlocked | None = None,
    duga_compared: bool = False,
) -> tuple[RejudgeOutcome, str]:
    """一条封面待审的离线判定: (结果, 理由). ``thumb_urls`` 为 ``None`` 表示影片已不存在.

    ``plan`` 是影片层的主选调整结论 (``ImageRejudger`` 按整部片算好传入): 能调整就自动结案, 不能调整就留着."""
    if thumb_urls is None:
        return RejudgeOutcome.KEEP, "影片已不存在"
    primary = _primary(review)
    if primary is None:
        return RejudgeOutcome.KEEP, "待审行没有主选封面的记录, 离线无法重判"
    if thumb_urls and str(primary.get("url")) != thumb_urls[0]:
        return RejudgeOutcome.NEEDS_RESCRAPE, "影片现在的主选封面已不是判定时那张, 要重刮才能重新比对"
    if not thumb_urls:
        return RejudgeOutcome.WITHDRAW, "影片已没有封面网址, 这条待审已无对象"
    if isinstance(plan, LiftPlan):
        return RejudgeOutcome.AUTO, plan.reason
    if isinstance(plan, LiftBlocked):
        return RejudgeOutcome.KEEP, plan.reason
    if review.kind is ImageReviewKind.LOW_RESOLUTION:
        # 低清的是海报的裁切来源图 (主选已是横图): 按标记里的尺寸重判, 仍低就留着
        poster_low = primary.get(POSTER_LOW_KEY)
        if (
            isinstance(poster_low, dict)
            and (poster_side := _short_side(poster_low)) is not None
            and poster_side < LOW_RESOLUTION_SHORT_SIDE
        ):
            return (
                RejudgeOutcome.KEEP,
                f"海报的裁切来源图短边 {poster_side} 像素, 仍低于阈值 {LOW_RESOLUTION_SHORT_SIDE}",
            )
        side = _short_side(primary)
        if side is None:
            return RejudgeOutcome.KEEP, "候选没有记尺寸, 离线无法重判"
        if side >= LOW_RESOLUTION_SHORT_SIDE:
            return RejudgeOutcome.WITHDRAW, f"主选封面短边 {side} 像素, 不低于现行阈值 {LOW_RESOLUTION_SHORT_SIDE}"
        return RejudgeOutcome.KEEP, f"主选封面短边 {side} 像素, 仍低于阈值 {LOW_RESOLUTION_SHORT_SIDE}"
    # 探测来的封面身份没有依据 (刮削时标了 ``unverified``): 不自证, 照常按距离重判
    # (与刮削时的自证同口径, 见 ``handlers/cover_review``: 封面网址带番号, 或是这部片这个版次的 DMM 商品图 ``names_edition_product``)
    identity_url = identity_cover(thumb_urls, compared=duga_compared)  # 主选就是 ``thumb_urls`` 第一张 (见上)
    self_identified = (
        bool(number)
        and (
            url_names_number(identity_url, number or "")
            or names_edition_product(identity_url, number or "", edition_suffix)
        )
        and not primary.get(UNVERIFIED_KEY)
    )
    if self_identified and review.kind in (ImageReviewKind.COVER_MISMATCH, ImageReviewKind.LOCAL_DIFFERS):
        return RejudgeOutcome.WITHDRAW, SELF_IDENTIFIED_NOTE
    if review.kind is ImageReviewKind.COVER_MISMATCH:
        # 只比与主选同类 (横 / 竖 / 方) 的候选; 候选没记尺寸时按旧口径 (全部算)
        primary_size = _size_of(primary)
        all_others = [c for c in review.candidates if c.get("role") == "other"]
        # 占位图 (javdb 的 noimage 等) 不是封面, 不拿来对照; 去掉后没有别的站可比就撤回
        others = [c for c in all_others if not is_placeholder_url(str(c.get("url")))]
        if all_others and not others:
            return RejudgeOutcome.WITHDRAW, ONLY_PLACEHOLDERS_NOTE
        if primary_size is not None:
            others = [c for c in others if (size := _size_of(c)) is None or comparable(primary_size, size)]
            if not others:
                return RejudgeOutcome.WITHDRAW, NOT_COMPARABLE_NOTE
        known = [d for c in others if isinstance(d := c.get("distance"), int)]
        if not known:
            return RejudgeOutcome.KEEP, "候选没有记比对距离, 离线无法重判"
        if not all(d >= mismatch_distance() for d in known):
            return (
                RejudgeOutcome.WITHDRAW,
                f"有别的站的封面与主选足够接近 (距离小于 {mismatch_distance()}), 不再算对不上",
            )
        return RejudgeOutcome.KEEP, "各站封面与主选仍都对不上"
    # LOCAL_DIFFERS
    if keep_existing:
        return RejudgeOutcome.WITHDRAW, "「保留已有图片」已开启, 整理不会换掉本地图"
    local = next((c for c in review.candidates if c.get("role") == "local"), None)
    local_size, primary_size = _size_of(local), _size_of(primary)
    if local_size is not None and primary_size is not None and not comparable(primary_size, local_size):
        return RejudgeOutcome.WITHDRAW, "本地图与主选封面横竖不同, 不比对"
    dist = local.get("distance") if local is not None else None
    if isinstance(dist, int) and dist < mismatch_distance():
        return RejudgeOutcome.WITHDRAW, f"本地图与新图已足够接近 (距离 {dist} 小于 {mismatch_distance()})"
    return RejudgeOutcome.KEEP, "本地图与新图仍差别很大, 「保留已有图片」仍关着"


async def _facts_of(store: ResourceStore | None, url: str) -> CoverFacts | None:
    """资源缓存里这张图的比较依据; 没缓存 / 读不出为 ``None`` (不联网)."""
    if store is None:
        return None
    path = await store.resolve(url)
    return await asyncio.to_thread(read_cover, path) if path is not None else None


async def lift_exclusions(meta: Metadata) -> set[str] | None:
    """第二层记录里不能提成主选的封面网址: 降级站 (``demoted_fallback``)、被禁用站 (``barred:``) 和比例被换掉的 (``ratio_gate:rejected:``).

    ``thumb_urls`` 里没有第二层记录的网址也算不能提 (来历不明); 读不到第二层或这个字段没有记录时返回 ``None`` (不提前)."""
    store = lineage_runtime.get_store()
    if store is None or meta.id is None:
        return None
    try:
        rows = await store.rows(
            VALUES,
            {"metadata_id": meta.id, "variant": meta.variant or "", "field": str(MetadataField.THUMB_URLS)},
        )
    except Exception as exc:  # 第二层读失败不挡重审, 只是不提前
        logger.warning("cover rejudge: lineage read failed, lift skipped", metadata_id=meta.id, exc_info=True)
        task_issues.warn("封面重审读第二层记录", meta.number, exc)  # (fork)
        return None
    if not rows:
        return None
    known: set[str] = set()
    out: set[str] = set()
    rejected: set[str] = set()
    for row in rows:
        url = row.get("resource_url")
        steps = [str(x) for x in json.loads(row["steps"])] if row.get("steps") else []
        for step in steps:
            if step.startswith("ratio_gate:rejected:"):
                rejected.add(step.rsplit(":", 1)[-1])
        if isinstance(url, str):
            known.add(url)
            if any(x == "demoted_fallback" or x.startswith("barred:") for x in steps):
                out.add(url)
    out.update(u for u in meta.thumb_urls if u not in known or short_hash(u) in rejected)
    return out


async def _rows_blocked(
    head: str,
    rows: Sequence[ImageReview],
    lift: Lift,
    *,
    keep_existing: bool,
    store: ResourceStore | None,
    self_identified: bool,
) -> LiftBlocked | None:
    """把 ``lift.url`` 调为主选后, 这部片的待审行是不是都能结案; 有一行结不了就返回拦住的理由."""
    for row in rows:
        if row.kind is ImageReviewKind.LOW_RESOLUTION and any(c.get(POSTER_LOW_KEY) for c in row.candidates):
            return LiftBlocked(f"{head}; 低清待审里有海报的裁切来源图, 提前主选解决不了")
        if row.kind is ImageReviewKind.LOW_RESOLUTION and min(lift.size) < LOW_RESOLUTION_SHORT_SIDE:
            return LiftBlocked(f"{head}; 调整后的主选短边仍低于 {LOW_RESOLUTION_SHORT_SIDE} 像素")
        if row.kind is ImageReviewKind.LOCAL_DIFFERS and not keep_existing and not self_identified:
            local = next((c for c in row.candidates if c.get("role") == "local"), None)
            local_size = _size_of(local)
            if local is None or local_size is None or not comparable(lift.size, local_size):
                continue
            new = await _facts_of(store, lift.url)
            old = await asyncio.to_thread(read_cover, Path(str(local.get("url"))))
            if new is None or old is None:
                return LiftBlocked(f"{head}; 读不到本地图或新主选的缓存, 离线无法核对本地图")
            if distance(new, old) >= mismatch_distance():
                return LiftBlocked(f"{head}; 调整后的主选与本地图差别很大, 留给人看")
    return None


async def plan_majority_cover(
    rows: Sequence[ImageReview],
    meta: Metadata,
    *,
    keep_existing: bool,
    store: ResourceStore | None,
) -> LiftPlan | LiftBlocked | None:
    """少数服从多数: 主选封面是孤例 (所有别的封面都与它差别很大), 而别的封面 (含本地图) 里有两张以上彼此一致时, 把多数那张调为主选.

    只在能核对时才有结论 (否则 ``None``, 各行照常判): 主选是 ``thumb_urls`` 第一张且封面字段没锁、主选的商品编号不带特典 / 重制后缀
    (特典版自己的封面本来就与普通版不同)、两方的文件缓存里都有 (不联网)、新主选在 ``thumb_urls`` 里且第二层没记它是降级 / 被换掉的图.
    复用现有的差异阈值 ``MISMATCH_DISTANCE`` 与横竖同类规则. 票按独立站点组数 (``site_group``) 算: 本地图不是独立来源, 不单独计票, 多数一方至少要有
    两个站点组的远端图; 多数不唯一 (两簇票数一样) 不调整; 赢家选多数里第一张干净图, 只有带水印的 javdb 图加本地副本时不调整
    (``media.cover_watermark``)."""
    urls = list(meta.thumb_urls)
    if len(urls) < 2 or any(str(p.get("url")) != urls[0] for r in rows if (p := _primary(r)) is not None):
        return None
    mismatch_rows = [r for r in rows if r.kind in (ImageReviewKind.COVER_MISMATCH, ImageReviewKind.LOCAL_DIFFERS)]
    if not mismatch_rows:
        return None
    front = urls[0]
    front_cid = image_cid(front)
    if front_cid is not None and cid_edition_kind(front_cid) is not None:
        return None  # 特典版 / 重制版自己的封面: 与普通版不同是正常的
    primary = next((p for r in mismatch_rows if (p := _primary(r)) is not None), None)
    front_size = _size_of(primary)
    if primary is None or front_size is None:
        return None
    # 投票的图: 别的站的封面 (去重) 与本地图; 只算与主选同类 (横 / 竖 / 方) 的. 本地图不是独立来源 (多半就是从某个站下载的), 自己不算票
    voters: dict[str, Size] = {}
    sites: dict[str, str] = {}
    local_urls: set[str] = set()
    for row in mismatch_rows:
        for cand in row.candidates:
            role = cand.get("role")
            size = _size_of(cand)
            if role not in ("other", "local") or size is None or not comparable(front_size, size):
                continue
            url = str(cand.get("url"))
            if role == "other" and is_placeholder_url(url):
                continue  # 「没有图」占位图不是封面, 不参加表决
            voters.setdefault(url, size)
            if role == "local":
                local_urls.add(url)
            else:
                sites.setdefault(url, str(cand.get("site") or ""))
    if len(voters) < 2:
        return None
    front_facts = await _facts_of(store, front)
    if front_facts is None:
        return None
    facts: dict[str, CoverFacts] = {}
    for url in voters:
        got = await asyncio.to_thread(read_cover, Path(url)) if url in local_urls else await _facts_of(store, url)
        if got is None:
            return None  # 有一张读不到就不下结论 (票数不全)
        facts[url] = got
    if any(distance(front_facts, f) < mismatch_distance() for f in facts.values()):
        return None  # 主选不是孤例
    clusters: list[list[str]] = []
    for url, fact in facts.items():
        for cluster in clusters:
            if distance(facts[cluster[0]], fact) < mismatch_distance():
                cluster.append(url)
                break
        else:
            clusters.append([url])

    def votes(cluster: list[str]) -> int:
        """一簇的票数 = 其中远端图所在的独立站点组数 (本地图与同簇的站只算一票, 本地图自己没有票)."""
        return len({site_group(sites[u]) for u in cluster if u not in local_urls})

    clusters.sort(key=votes, reverse=True)
    best = clusters[0]
    if votes(best) < 2 or (len(clusters) > 1 and votes(clusters[1]) == votes(best)):
        return None
    # 赢家取多数里第一张干净的远端图 (javdb 的封面中央压着水印); 只有带水印的图 + 本地副本时不调整
    winner = next((u for u in urls[1:] if u in best and u not in local_urls and not is_watermarked_url(u)), None)
    if winner is None:
        return None
    excluded = await lift_exclusions(meta)
    if excluded is None or winner in excluded or is_promo_banner(winner, voters[winner]):
        return None
    locked = {*meta.locked_fields, *meta.user_locked_fields}
    head = f"主选封面 ({front_size[0]}x{front_size[1]}) 与别的 {len(voters)} 张封面 (含本地图) 都对不上"
    if str(MetadataField.THUMB_URLS) in locked:
        return LiftBlocked(f"{head}; 封面字段已锁定, 不替用户调整")
    lift = Lift(url=winner, front=front, index=urls.index(winner), size=voters[winner], front_size=front_size)
    blocked = await _rows_blocked(head, rows, lift, keep_existing=keep_existing, store=store, self_identified=False)
    if blocked is not None:
        return blocked
    reason = (
        f"{head}, 其中 {len(best)} 张彼此一致 (差异均小于 {mismatch_distance()}, 来自 {votes(best)} 个独立站点组, 本地图不单独计票): "
        f"按少数服从多数把它们当中的一张调为主选封面, 原主选保留在候选表里, 这部片的封面待审随之结案"
    )
    return LiftPlan(lift, reason)


async def plan_cover_lift(
    rows: Sequence[ImageReview],
    meta: Metadata,
    *,
    keep_existing: bool,
    store: ResourceStore | None,
) -> LiftPlan | LiftBlocked | None:
    """一部片的主选调整: 主选是竖图而候选表里有横图才有结论 (否则 ``None``, 各行照常判)."""
    urls = list(meta.thumb_urls)
    if len(urls) < 2 or any(str(p.get("url")) != urls[0] for r in rows if (p := _primary(r)) is not None):
        return None
    sizes: dict[str, Size | None] = {}
    for row in rows:
        for cand in row.candidates:
            if cand.get("role") in ("primary", "other") and (size := _size_of(cand)) is not None:
                sizes.setdefault(str(cand.get("url")), size)
    if store is not None:
        sizes.update(await cached_sizes(store, [u for u in urls if u not in sizes]))
    excluded = await lift_exclusions(meta)
    if excluded is None:
        return None
    excluded |= {u for u in urls if is_placeholder_url(u)}  # 占位图不能提成主选
    lift = find_lift(urls, sizes, excluded)
    if lift is None:
        return None
    locked = {*meta.locked_fields, *meta.user_locked_fields}
    if str(MetadataField.THUMB_URLS) in locked:
        return LiftBlocked("主选封面是竖图, 后面有横图; 封面字段已锁定, 不替用户调整")
    head = f"主选封面是竖图 ({lift.front_size[0]}x{lift.front_size[1]}), 后面有横图"
    # 新主选与同类候选 (别站封面) 要对得上; 没有同类候选就无从比, 不拦
    unverified = {str(c.get("url")) for r in rows for c in r.candidates if c.get(UNVERIFIED_KEY)}
    self_identified = (
        bool(meta.number)
        and (
            url_names_number(lift.url, meta.number)
            or names_edition_product(lift.url, meta.number, film_edition_suffix(meta.number, meta.raw))
        )
        and lift.url not in unverified
    )
    peers = {
        str(c.get("url")): size
        for r in rows
        for c in r.candidates
        if c.get("role") == "other"
        and str(c.get("url")) != lift.url
        and not is_placeholder_url(str(c.get("url")))
        and (size := _size_of(c)) is not None
    }
    peers = {u: sz for u, sz in peers.items() if comparable(lift.size, sz)}
    if peers and not self_identified:
        front = await _facts_of(store, lift.url)
        near = False
        for url in peers:
            other = await _facts_of(store, url)
            if front is None or other is None:
                return LiftBlocked(f"{head}; 缓存里没有它们的文件, 离线无法核对, 要重刮")
            near = near or distance(front, other) < mismatch_distance()
        if not near:
            return LiftBlocked(f"{head}; 横图候选之间也都对不上, 留给人看")
    blocked = await _rows_blocked(
        head, rows, lift, keep_existing=keep_existing, store=store, self_identified=self_identified
    )
    if blocked is not None:
        return blocked
    reason = (
        f"{head}: 按横竖规则把横图 ({lift.size[0]}x{lift.size[1]}) 调为主选封面, "
        f"竖图保留在候选表里, 这部片的封面待审随之结案"
    )
    return LiftPlan(lift, reason)


class ImageRejudger(RowRejudger):
    kind = RejudgeKind.IMAGE
    table = "image_reviews"
    version_columns = ("status", "resolution", "fingerprint", "candidates", "updated_at", "metadata_id")
    change_columns = ("status", "resolution", "note", "resolved_at")

    def __init__(self, repo: Repository, hot: Any, store: ResourceStore | None = None) -> None:
        super().__init__(repo, hot)
        self._store = store

    def pending_where(self) -> list[Any]:
        return [ImageReview.status == ImageReviewStatus.PENDING]

    async def judge_rows(self, rows: Sequence[ImageReview]) -> list[RejudgeVerdict]:
        keep_existing = self._hot.scraping.keep_existing_images
        metas: dict[int, Metadata | None] = {}
        for metadata_id in {r.metadata_id for r in rows}:
            metas[metadata_id] = await self._repo.get_metadata(metadata_id)
        # 主选调整按整部片判 (这部片的待审行必须全部能结案), 行集合取库里这部片全部待审行, 不只本次范围内的
        plans: dict[int, LiftPlan | LiftBlocked | None] = {}
        for metadata_id, meta in metas.items():
            if meta is None:
                continue
            film_rows = await self._repo.rejudge_rows(
                self.table, where=self.pending_where(), metadata_ids=[metadata_id]
            )
            plan = await plan_cover_lift(film_rows, meta, keep_existing=keep_existing, store=self._store)
            if plan is None:
                plan = await plan_majority_cover(film_rows, meta, keep_existing=keep_existing, store=self._store)
            plans[metadata_id] = plan
        out: list[RejudgeVerdict] = []
        for row in rows:
            assert row.id is not None
            meta = metas.get(row.metadata_id)
            plan = plans.get(row.metadata_id)
            primary_url = meta.thumb_urls[0] if meta is not None and meta.thumb_urls else None
            compared = (
                primary_url is not None
                and is_duga(primary_url)
                and await duga_was_compared(lineage_runtime.get_store(), row.metadata_id, primary_url)
            )
            outcome, reason = judge_image(
                row,
                duga_compared=compared,
                thumb_urls=list(meta.thumb_urls) if meta is not None else None,
                keep_existing=keep_existing,
                number=meta.number if meta is not None else None,
                edition_suffix=film_edition_suffix(meta.number, meta.raw) if meta is not None else None,
                plan=plan,
            )
            detail: dict[str, Any] = {"kind": row.kind.value, "metadata_id": row.metadata_id}
            if outcome is RejudgeOutcome.AUTO and isinstance(plan, LiftPlan):
                detail["lift"] = plan.detail()
            out.append(
                RejudgeVerdict(
                    row_id=row.id,
                    outcome=outcome,
                    subject=f"{meta.number if meta else row.metadata_id} · {row.kind.value}",
                    reason=reason,
                    detail=detail,
                    snapshot=self.row_snapshot(row),
                    metadata_id=row.metadata_id,
                )
            )
        return out

    def mutate_for(self, verdict: RejudgeVerdict) -> Callable[[ImageReview], None]:
        from ...db.repo_types import _utcnow

        prefix = AUTO_PREFIX if verdict.outcome is RejudgeOutcome.AUTO else WITHDRAW_PREFIX

        def mutate(row: ImageReview) -> None:
            now = _utcnow()
            row.status = ImageReviewStatus.RESOLVED
            row.resolution = ImageReviewResolution.CLEARED
            row.note = f"{prefix}{verdict.reason}"
            row.resolved_at = now
            row.updated_at = now

        return mutate

    def in_transaction_for(
        self, verdict: RejudgeVerdict, ctx: RejudgeContext
    ) -> Callable[[AsyncSession], Awaitable[Sequence[dict[str, Any]]]] | None:
        """AUTO (主选调整): ``thumb_urls`` 的重排与审核行结案、日志同一个写事务; 同一部片的第二行起顺序已经调好, 不再重排."""
        lift = verdict.detail.get("lift")
        if verdict.outcome is not RejudgeOutcome.AUTO or not isinstance(lift, dict) or verdict.metadata_id is None:
            return None
        metadata_id = verdict.metadata_id
        lift_url, lift_front = str(lift["url"]), str(lift["front"])

        async def write(session: AsyncSession) -> Sequence[dict[str, Any]]:
            from ...db.repo_types import _utcnow

            meta = await session.get(Metadata, metadata_id)
            if meta is None or not meta.thumb_urls or meta.thumb_urls[0] != lift_front:
                return []
            before = list(meta.thumb_urls)
            after = [lift_url, *(u for u in before if u != lift_url)]
            meta.thumb_urls = after
            meta.updated_at = _utcnow()
            session.add(meta)
            note_source(meta.number, meta.variant or "", "thumb_urls", origin="cover_rejudge", steps=[verdict.reason])
            return [{"undo": UNDO_COVER_ORDER, "metadata_id": metadata_id, "before": before, "after": after}]

        return write

    async def apply(self, verdict: RejudgeVerdict, ctx: RejudgeContext) -> ApplyResult:
        # 封面顺序是影片的值列: 改动要在第二层记录范围里 (记前后值与这次重审的原因)
        async with lineage_write("cover_rejudge", note=verdict.reason):
            result = await super().apply(verdict, ctx)
        if result.applied and result.log_ids and verdict.metadata_id is not None:
            log = await ctx.repo.get_rejudge_log(result.log_ids[0])
            if log is not None and any(f.get("undo") == UNDO_COVER_ORDER for f in log.follow_ups):
                result.follow_ups.extend(log.follow_ups)
                await ctx.repo.notify_media_changed(verdict.metadata_id)
        return result
