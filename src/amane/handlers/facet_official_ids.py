"""(fork) 导演、厂牌「是不是同一个」的待审按官方资料库 (r18dev 本地库) 的编号与作品定:

- 两个名字各有自己的编号、两边都有自己的作品 -> 是两个, 记「不是同一个」(与用户点的同效果, 可撤销);
- 只有一边有作品, 另一边在库里有条目但作品数为 0 -> 另一个是写法变体, 并入有作品的那个; 另一边连条目都没有的留着
  (官方资料库没收录的小厂牌、导演不能因为名字相近就并给别人);
- 导演的「头衔 + 名字」(``<…OB / …監督> 名字``) 与单独的名字是同一个人, 并入单独的名字;
- 两边都没有作品、或两个名字指向同一个编号: 留着. 三个以上名字逐对判, 结论一致才动.

没配置或连不上官方资料库时保持待审, 不猜."""

from __future__ import annotations

import itertools
import re
import unicodedata
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import bindparam, text

from ..crawlers.r18dev.database import report_read_failure  # (fork)
from ..db.models import FacetKind
from ..reviews.rejudge.protocol import RejudgeOutcome

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.models import FacetDedupReview
    from ..db.repository import Repository

logger = structlog.get_logger()

OFFICIAL_ID_KINDS = frozenset({FacetKind.DIRECTOR, FacetKind.PUBLISHER})

Works = Mapping[str, Mapping[int, int]]
"""名字 -> {官方编号: 该编号的作品数}; 查不到的名字是空表."""

_TITLE_PREFIX = re.compile(r"^\S*(?:OB|監督)\s+(?P<name>\S.*)$")

_QUERIES = {
    FacetKind.DIRECTOR: (
        "SELECT d.name_kanji, NULL, d.id, COUNT(v.content_id) FROM derived_director d "
        "LEFT JOIN derived_video_director v ON v.director_id = d.id "
        "WHERE d.name_kanji IN :names GROUP BY d.id, d.name_kanji"
    ),
    FacetKind.PUBLISHER: (
        "SELECT l.name_ja, l.name_en, l.id, COUNT(v.content_id) FROM derived_label l "
        "LEFT JOIN derived_video v ON v.label_id = l.id "
        "WHERE l.name_ja IN :names OR l.name_en IN :names GROUP BY l.id, l.name_ja, l.name_en"
    ),
}


class Pair(StrEnum):
    SAME = "same"
    DIFFERENT = "different"
    UNKNOWN = "unknown"


def judge_pair(kind: FacetKind, a: str, b: str, works: Works) -> tuple[Pair, str, str]:
    """``(结论, 依据, 同一个时保留的名字)``."""
    if kind is FacetKind.DIRECTOR:
        for titled, bare in ((a, b), (b, a)):
            if (found := _TITLE_PREFIX.match(titled)) and found["name"] == bare:
                return Pair.SAME, f"「{titled}」是「{bare}」加了头衔的写法", bare
    ids_a = {i: n for i, n in works.get(a, {}).items() if n > 0}
    ids_b = {i: n for i, n in works.get(b, {}).items() if n > 0}
    if ids_a and ids_b:
        if ids_a.keys() & ids_b.keys():
            return Pair.UNKNOWN, f"「{a}」「{b}」在官方资料库指向同一个编号", ""
        return (
            Pair.DIFFERENT,
            f"官方资料库里是两个编号、各有自己的作品 (「{a}」{sum(ids_a.values())} 部, 「{b}」{sum(ids_b.values())} 部)",
            "",
        )
    if ids_a or ids_b:
        kept, other = (a, b) if ids_a else (b, a)
        if not works.get(other):
            return Pair.UNKNOWN, f"官方资料库里查不到「{other}」, 不能认定它是「{kept}」的写法变体", ""
        return Pair.SAME, f"官方资料库里只有「{kept}」有作品, 「{other}」是写法变体", kept
    return Pair.UNKNOWN, f"官方资料库里「{a}」「{b}」都没有作品", ""


def judge_names(kind: FacetKind, names: Sequence[str], works: Works) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
    judged = [judge_pair(kind, a, b, works) for a, b in itertools.combinations(names, 2)]
    reason = "; ".join(dict.fromkeys(why for _, why, _ in judged))
    verdicts = {pair for pair, _, _ in judged}
    if verdicts == {Pair.DIFFERENT}:
        return RejudgeOutcome.AUTO, f"不是同一个: {reason}", {"decline": True}
    kept = {name for _, _, name in judged if name}
    if verdicts == {Pair.SAME} and len(kept) == 1:
        return RejudgeOutcome.AUTO, f"是同一个: {reason}", {"names": list(names), "canonical": kept.pop()}
    return RejudgeOutcome.KEEP, reason, {}


async def official_works(hot: HotSettings, kind: FacetKind, names: Sequence[str]) -> Works | None:
    """官方资料库里这些名字的编号与作品数; 没配置或查询失败返回 ``None``."""
    from ..app.runtime import build_r18_db  # 惰性导入: 运行时装配反过来依赖本包

    db = build_r18_db(hot.r18)
    if db is None:
        return None
    wanted = {form: name for name in names for form in (name, unicodedata.normalize("NFKC", name))}
    out: dict[str, dict[int, int]] = {name: {} for name in names}
    try:
        async with db.session() as session:
            query = text(_QUERIES[kind]).bindparams(bindparam("names", expanding=True))
            for first, second, entity_id, count in (await session.execute(query, {"names": list(wanted)})).all():
                for found in (first, second):
                    if found in wanted:
                        out[wanted[found]][int(entity_id)] = int(count)
    except Exception as exc:
        logger.warning("official facet ids lookup failed", kind=str(kind), exc_info=True)
        report_read_failure("查官方资料库编号", str(kind), exc)  # (fork)
        return None
    finally:
        await db.close()
    return out


async def judge_official(row: FacetDedupReview, hot: HotSettings) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
    works = await official_works(hot, row.kind, row.names)
    if works is None:
        return RejudgeOutcome.KEEP, "官方资料库没配置或连不上, 不猜", {}
    return judge_names(row.kind, row.names, works)


async def settle_pending(repo: Repository, hot: HotSettings, kind: FacetKind) -> None:
    """分类查重落库后, 把这类的待审按现行规则重审一遍 (存量与新提出的同一口径; 记重审日志, 可撤销)."""
    if kind not in OFFICIAL_ID_KINDS:
        return
    from ..db.models import FacetDedupReview, FacetDedupStatus  # 惰性导入: 重审模块反过来依赖本模块
    from ..reviews.rejudge import service
    from ..reviews.rejudge.facet_dedup import FacetDedupRejudger
    from ..reviews.rejudge.protocol import RejudgeContext, RejudgeScope

    rows = await repo.rejudge_rows(
        "facet_dedup_reviews",
        where=[FacetDedupReview.status == FacetDedupStatus.PENDING, FacetDedupReview.kind == kind],
    )
    ids = [r.id for r in rows if r.id is not None]
    if ids:
        await service.run(FacetDedupRejudger(repo, hot), RejudgeContext(repo=repo, hot=hot), RejudgeScope(ids=ids))
