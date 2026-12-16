"""封面待审的重审 (``image_reviews``).

只用审核行里存的候选图宽高与距离、``MISMATCH_DISTANCE`` / ``LOW_RESOLUTION_SHORT_SIDE``、影片现在的主选封面网址和
「保留已有图片」设置、影片番号 (主选封面网址带着本片番号就自证身份, 见 ``cover_review``); 不读本地图、不联网. 「保留已有图片」是用户有意关着的 (按现配置判, 不替用户改设置).
处理中 (``PROCESSING``) 的行不动.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from ...crawlers.editions import url_names_number
from ...db.models import (
    ImageReview,
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
    Metadata,
)
from ...handlers.cover_review import SELF_IDENTIFIED_NOTE
from ...media.cover_hash import LOW_RESOLUTION_SHORT_SIDE, MISMATCH_DISTANCE
from .base import RowRejudger
from .protocol import RejudgeKind, RejudgeOutcome, RejudgeVerdict

WITHDRAW_PREFIX = "重审撤回: "


def _primary(review: ImageReview) -> dict[str, Any] | None:
    return next((c for c in review.candidates if c.get("role") == "primary"), None)


def _short_side(candidate: dict[str, Any]) -> int | None:
    width, height = candidate.get("width"), candidate.get("height")
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        return min(width, height)
    return None


def judge_image(
    review: ImageReview, *, thumb_urls: Sequence[str] | None, keep_existing: bool, number: str | None = None
) -> tuple[RejudgeOutcome, str]:
    """一条封面待审的离线判定: (结果, 理由). ``thumb_urls`` 为 ``None`` 表示影片已不存在."""
    if thumb_urls is None:
        return RejudgeOutcome.KEEP, "影片已不存在"
    primary = _primary(review)
    if primary is None:
        return RejudgeOutcome.KEEP, "待审行没有主选封面的记录, 离线无法重判"
    if thumb_urls and str(primary.get("url")) != thumb_urls[0]:
        return RejudgeOutcome.NEEDS_RESCRAPE, "影片现在的主选封面已不是判定时那张, 要重刮才能重新比对"
    if not thumb_urls:
        return RejudgeOutcome.WITHDRAW, "影片已没有封面网址, 这条待审已无对象"
    if review.kind is ImageReviewKind.LOW_RESOLUTION:
        side = _short_side(primary)
        if side is None:
            return RejudgeOutcome.KEEP, "候选没有记尺寸, 离线无法重判"
        if side >= LOW_RESOLUTION_SHORT_SIDE:
            return RejudgeOutcome.WITHDRAW, f"主选封面短边 {side} 像素, 不低于现行阈值 {LOW_RESOLUTION_SHORT_SIDE}"
        return RejudgeOutcome.KEEP, f"主选封面短边 {side} 像素, 仍低于阈值 {LOW_RESOLUTION_SHORT_SIDE}"
    self_identified = bool(number) and url_names_number(str(primary.get("url")), number or "")
    if self_identified and review.kind in (ImageReviewKind.COVER_MISMATCH, ImageReviewKind.LOCAL_DIFFERS):
        return RejudgeOutcome.WITHDRAW, SELF_IDENTIFIED_NOTE
    if review.kind is ImageReviewKind.COVER_MISMATCH:
        distances = [c.get("distance") for c in review.candidates if c.get("role") == "other"]
        known = [d for d in distances if isinstance(d, int)]
        if not known:
            return RejudgeOutcome.KEEP, "候选没有记比对距离, 离线无法重判"
        if not all(d >= MISMATCH_DISTANCE for d in known):
            return RejudgeOutcome.WITHDRAW, f"有别的站的封面与主选足够接近 (距离小于 {MISMATCH_DISTANCE}), 不再算对不上"
        return RejudgeOutcome.KEEP, "各站封面与主选仍都对不上"
    # LOCAL_DIFFERS
    if keep_existing:
        return RejudgeOutcome.WITHDRAW, "「保留已有图片」已开启, 整理不会换掉本地图"
    local = next((c for c in review.candidates if c.get("role") == "local"), None)
    dist = local.get("distance") if local is not None else None
    if isinstance(dist, int) and dist < MISMATCH_DISTANCE:
        return RejudgeOutcome.WITHDRAW, f"本地图与新图已足够接近 (距离 {dist} 小于 {MISMATCH_DISTANCE})"
    return RejudgeOutcome.KEEP, "本地图与新图仍差别很大, 「保留已有图片」仍关着"


class ImageRejudger(RowRejudger):
    kind = RejudgeKind.IMAGE
    table = "image_reviews"
    version_columns = ("status", "resolution", "fingerprint", "candidates", "updated_at", "metadata_id")
    change_columns = ("status", "resolution", "note", "resolved_at")

    def pending_where(self) -> list[Any]:
        return [ImageReview.status == ImageReviewStatus.PENDING]

    async def judge_rows(self, rows: Sequence[ImageReview]) -> list[RejudgeVerdict]:
        keep_existing = self._hot.scraping.keep_existing_images
        metas: dict[int, Metadata | None] = {}
        for metadata_id in {r.metadata_id for r in rows}:
            metas[metadata_id] = await self._repo.get_metadata(metadata_id)
        out: list[RejudgeVerdict] = []
        for row in rows:
            assert row.id is not None
            meta = metas.get(row.metadata_id)
            outcome, reason = judge_image(
                row,
                thumb_urls=list(meta.thumb_urls) if meta is not None else None,
                keep_existing=keep_existing,
                number=meta.number if meta is not None else None,
            )
            out.append(
                RejudgeVerdict(
                    row_id=row.id,
                    outcome=outcome,
                    subject=f"{meta.number if meta else row.metadata_id} · {row.kind.value}",
                    reason=reason,
                    detail={"kind": row.kind.value, "metadata_id": row.metadata_id},
                    snapshot=self.row_snapshot(row),
                    metadata_id=row.metadata_id,
                )
            )
        return out

    def mutate_for(self, verdict: RejudgeVerdict) -> Callable[[ImageReview], None]:
        from ...db.repo_types import _utcnow

        def mutate(row: ImageReview) -> None:
            now = _utcnow()
            row.status = ImageReviewStatus.RESOLVED
            row.resolution = ImageReviewResolution.CLEARED
            row.note = f"{WITHDRAW_PREFIX}{verdict.reason}"
            row.resolved_at = now
            row.updated_at = now

        return mutate
