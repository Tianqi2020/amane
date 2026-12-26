"""(fork) 一次性核对以前经脚本写进库的「人工」分类映射 (启动时跑一次, 记号在分类修改记录里).

用现行规则 (类别表、内置种子、规则与大模型的映射行) 重判每一条手工映射: 结论相同的改记成规则来源; 类别表或种子另有结论的
(含种子定为待判的) 按规则走 (删手工行后种子重铺, 待判的回到待审列表), 原行先记进可撤销的记录; 表里没有结论的原样保留.
之后用户在界面上新判的不再核对.
"""

import structlog

from ..db.models import GenreMapping
from ..db.repos.genre_changes import LOG_AUDIT, mapping_row
from ..db.repository import Repository
from ..enums import GenreMappingOrigin, Language
from ..parsing.genre_canon import (
    Decision,
    GenreCanonicalizer,
    GenreKind,
    MappingRef,
    Outcome,
    genre_key,
    learned_genre,
    load_seed,
)

logger = structlog.get_logger()


def _ref(row: GenreMapping) -> MappingRef:
    return MappingRef(row.action, row.code, row.keep_name, row.origin, row.reason)


def _result(decision: Decision) -> tuple[Outcome, str | None]:
    return decision.outcome, decision.name


async def settle_manual_genre_mappings(repo: Repository, target: Language) -> dict[str, int]:
    """返回 ``same`` / ``rejudged`` / ``kept`` 各几条; 已经核对过返回空字典."""
    if await repo.genre_manual_audit_done():
        return {}
    rows = await repo.list_genre_mappings()
    if not any(r.origin is GenreMappingOrigin.MANUAL for r in rows):
        await repo.mark_genre_manual_audit_done()
        return {}
    learned = [
        learned_genre(r.code, r.name, GenreKind(r.kind))
        for r in await repo.list_learned_genres()
        if r.kind in {k.value for k in GenreKind}
    ]

    def canon(mappings: dict[str, MappingRef]) -> GenreCanonicalizer:
        built = GenreCanonicalizer(target, mappings=mappings, overrides=overrides)
        for genre in learned:
            built.add_learned(genre)
        return built

    overrides = await repo.list_genre_name_overrides()
    manual = [r for r in rows if r.origin is GenreMappingOrigin.MANUAL]
    rule = canon({r.match_key: _ref(r) for r in rows if r.origin is not GenreMappingOrigin.MANUAL})
    seeded = {genre_key(s.alias) for s in load_seed()}
    counts = {"same": 0, "rejudged": 0, "kept": 0}
    for row in manual:
        now = canon({row.match_key: _ref(row)}).decide(row.source_name)
        new = rule.decide(row.source_name)
        if new.outcome in (Outcome.UNKNOWN, Outcome.PLAIN):
            counts["kept"] += 1
            continue
        before = mapping_row(row)
        if _result(now) == _result(new):
            origin = GenreMappingOrigin.SEED if row.match_key in seeded else GenreMappingOrigin.RULE
            after = {**before, "origin": str(origin)}
            counts["same"] += 1
        else:
            after = None
            counts["rejudged"] += 1
        # 先记后改: 中途停下时记录里已经有原行
        await repo.record_genre_change(LOG_AUDIT, "program", row.source_name, before, after)
        await repo.restore_genre_mapping(row.match_key, after)
    await repo.seed_genre_mappings(load_seed())
    await repo.mark_genre_manual_audit_done()
    logger.info("manual genre mappings settled", **counts)
    return counts
