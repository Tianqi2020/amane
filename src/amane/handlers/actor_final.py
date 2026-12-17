"""演员判定行的留痕 (刮削与审核页重试共用): 旧 NFO 演员筛选 (``screen_legacy_actors``) 与最终名单收口 (``tidy_actor_decision``) 的结论
写进判定行的 ``evidence`` / ``nfo_value`` / ``reason``. 两条路径调同一个函数, 同样的输入得到同样的证据与理由."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

from .actor_online import ONLINE_ONLY_KEY, OnlineOnly
from .conflict_rules import adopted_extras
from .legacy_nfo import (
    ADOPTED_KEY,
    ADOPTED_MALE_KEY,
    DROPPED_ACTORS_KEY,
    MERGED_ACTORS_KEY,
    SUSPECT_ACTORS_KEY,
    WRITTEN_BY_KEY,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from ..db.models import NfoFieldReview
    from .conflict_rules import ActorTidy, LegacyActorScreen

TIDY_EVIDENCE_KEYS = (
    ADOPTED_KEY,
    ADOPTED_MALE_KEY,
    DROPPED_ACTORS_KEY,
    WRITTEN_BY_KEY,
    MERGED_ACTORS_KEY,
    SUSPECT_ACTORS_KEY,
    ONLINE_ONLY_KEY,
)
"""演员判定行证据里由筛选 / 收口写的键: 重算时先清掉, 再按这次的结论写 (不让上一次的留痕串进来)."""


def record_online_only(review: NfoFieldReview, decision: OnlineOnly | None) -> None:
    """「名单按网上定」的整理说明 (括号旧名、取多数改写、没拆的括号、名单为空的原因) 写进判定行证据 (``ONLINE_ONLY_KEY``);
    刮削 / 重试 / 重审三条路径调同一个函数, 内容与第二层 ``steps`` 里的 ``decision.notes`` 一致."""
    if decision is None or not decision.notes:
        return
    review.evidence = {**review.evidence, ONLINE_ONLY_KEY: list(decision.notes)}


def clear_tidy_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in evidence.items() if key not in TIDY_EVIDENCE_KEYS}


def merge_tidy(tidy: ActorTidy, male_removed: Sequence[str]) -> ActorTidy:
    """筛选之前就去掉的男演员并进收口结果 (两条路径都是先去男演员再比对, 留痕要一起写)."""
    if not male_removed:
        return tidy
    return dataclasses.replace(tidy, removed=[*male_removed, *tidy.removed], males=[*male_removed, *tidy.males])


NOTE_ADOPTED = "adopted"
"""写进 ``field_notes["actors"]`` (第二层 ``steps``) 的前缀, 后面接 ``:<名字>``: 因为用户采纳过才在最终名单里的人."""


def adopted_in_list(
    adopted: Collection[str],
    nfo_names: Sequence[str],
    males: Collection[str],
    online: Sequence[str],
    final: Sequence[str],
) -> list[str]:
    """最终名单里因为用户采纳才在的旧 NFO 演员 (网上名单里没有他): 并集时没被去重 / 筛掉的, 或取值之后补进来的."""
    return [n for n in adopted_extras(adopted, nfo_names, males, online)[0] if n in final]


def record_adopted(review: NfoFieldReview | None, notes: list[str] | None, names: Sequence[str]) -> None:
    """因为用户采纳才在最终名单里的人 (``adopted_in_list``): 写进判定行证据 (``ADOPTED_KEY``) 与第二层 ``steps``
    (``adopted:<名字>``, 刮削路径给 ``notes``)."""
    if not names:
        return
    if review is not None:
        review.evidence = {**review.evidence, ADOPTED_KEY: [f"{n}: 用户采纳过 (另一个人), 收进名单" for n in names]}
    if notes is not None:
        notes.extend(f"{NOTE_ADOPTED}:{n}" for n in names)


def record_adopted_male(review: NfoFieldReview, names: Sequence[str]) -> None:
    """用户采纳过、但有男性证据而没补进名单的人: 写进证据 (``ADOPTED_MALE_KEY``) 与理由 (理由只在原本就有理由时追加)."""
    if not names:
        return
    review.evidence = {**review.evidence, ADOPTED_MALE_KEY: [f"{n}: 采纳过, 但有男性证据, 不补入" for n in names]}
    if review.reason:
        review.reason = f"{review.reason} [采纳过的 {'、'.join(names)} 有男性证据, 不补入]"


def record_screen_evidence(review: NfoFieldReview, screen: LegacyActorScreen) -> None:
    """旧 NFO 独有演员的筛选结论留进已有的演员判定行: 各人的写过情况, 去掉了人时旧 NFO 完整名单与被去掉的人, 理由追加原因."""
    if not screen.unsupported:
        return
    written = [f"{name}: {note}" for name, note in screen.written_notes.items()]
    review.evidence = {**review.evidence, WRITTEN_BY_KEY: written}
    if screen.dropped:
        review.nfo_value = list(screen.original)
        review.evidence[DROPPED_ACTORS_KEY] = list(screen.unsupported)
        if review.reason:
            review.reason = f"{review.reason} [{screen.reason}]"


def record_tidy_evidence(review: NfoFieldReview, tidy: ActorTidy, original: Sequence[str]) -> None:
    """最终名单收口去掉的旧 NFO 演员 (男演员 / 同一人的另一种写法 / 没过筛选被去掉的) 留进判定行: 判定行存旧 NFO 的完整名单,
    被去掉的人记在证据里 (重算时按它还原比对值, 审核选「保留 NFO」整份恢复); 强证据去重与疑似各记一类; 理由只在原本就有理由时追加."""
    prior = review.evidence.get(DROPPED_ACTORS_KEY)
    before = [str(n) for n in prior] if isinstance(prior, list) else []
    removed = [*before, *(n for n in tidy.removed if n not in before)]
    review.nfo_value = list(original)
    review.evidence = {**review.evidence, DROPPED_ACTORS_KEY: removed}
    if tidy.merged:
        review.evidence[MERGED_ACTORS_KEY] = [f"{n} = {o} ({kind})" for n, (o, kind) in tidy.merged.items()]
    if tidy.suspects:
        review.evidence[SUSPECT_ACTORS_KEY] = [f"{n} ≈ {o}" for n, o in tidy.suspects.items()]
    notes = []
    if tidy.males:
        notes.append(f"男演员 {'、'.join(tidy.males)} 不收")
    if tidy.merged:
        notes.append(f"{'、'.join(tidy.merged)} 与网上名单是同一人 (强证据), 只留网上的写法")
    if tidy.suspects:
        notes.append(
            f"{'、'.join(tidy.suspects)} 疑似与网上名单是同一人 (只有别名表), 先只写网上的写法 (旧 NFO 不是可靠来源, 不进共演待审)"
        )
    others = [n for n in tidy.removed if n not in tidy.males and n not in tidy.merged and n not in tidy.suspects]
    if others:
        notes.append(f"{'、'.join(others)} 没过「写过」筛选, 不并入")
    if review.reason and notes:
        review.reason = f"{review.reason} [{'; '.join(notes)}]"
