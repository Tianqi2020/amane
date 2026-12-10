"""``legacy_nfo.import_untouched`` 比值要用的上下文: 标签收敛后的集合与打码还原记录 (取库, 故放在处理器层)."""

from collections.abc import Collection, Sequence

import structlog

from ..db.models import Metadata, NfoFieldReview, NfoReviewStatus
from ..db.repo_types import MANUAL_FIELD_SOURCE
from ..db.repos.nfo_reviews import is_rule_decided
from ..db.repository import Repository
from ..enums import Language, MetadataField
from ..llm.protocol import TranslationOutputs, Translator
from ..parsing.generated_tags import NfoTagRules
from .genre_canon import GenreCanonService
from .legacy_nfo import FIELD_COLUMN, UntouchedContext, import_untouched, union_values

logger = structlog.get_logger()


async def build_untouched_context(
    repo: Repository,
    meta: Metadata,
    reviews: Sequence[NfoFieldReview],
    rule_sets: Sequence[NfoTagRules],
    tag_target: Language,
    translator: Translator | None = None,
) -> UntouchedContext:
    """备好比对用的上下文. 标签按刮削的口径收敛 (映射、清洗、查译名表), 但不问翻译器、不记未识别标签;
    译名表里没有的保留原名, 失败时退回原始集合 (比不上就算动过). 给了带缓存的翻译器时, 再查标题 / 简介的当前值是不是缓存里的译文."""
    tag_sets: dict[tuple[str, ...], frozenset[str]] = {}
    tag_rows = [r for r in reviews if r.field is MetadataField.TAGS]
    if tag_rows and meta.id is not None:
        lists: list[list[str]] = [list(meta.tags or [])]
        for row in tag_rows:
            nfo, online = row.nfo_value, row.online_value
            lists.extend(list(value) for value in (nfo, online) if isinstance(value, list))
            if isinstance(nfo, list) and isinstance(online, list):
                lists.append(union_values(online, nfo))
        try:
            service = GenreCanonService(repo, tag_target, rule_sets, record_unknown=False, lookup_only=True)
            for tags in lists:
                key = tuple(tags)
                if key not in tag_sets:
                    tag_sets[key] = frozenset((await service.canonicalize(tags, meta.number)).tags)
        except Exception as e:
            logger.warning("untouched tag canonicalization failed, comparing raw tags", error=str(e))
            tag_sets = {}
    restored: dict[MetadataField, tuple[str, str]] = {}
    if meta.id is not None:
        for record in await repo.list_unmask_records(meta.id):
            restored[record.field] = (record.original, record.restored)
    translated = await _cached_translations(meta, reviews, translator)
    return UntouchedContext(tag_sets=tag_sets, restored=restored, translated=translated)


async def _cached_translations(
    meta: Metadata, reviews: Sequence[NfoFieldReview], translator: Translator | None
) -> frozenset[MetadataField]:
    """判定行涉及的标题 / 简介里, 当前值是翻译缓存里某条译文且来源是站点或旧 NFO (非手改) 的字段. 没有翻译缓存时为空."""
    if not isinstance(translator, TranslationOutputs):
        return frozenset()
    sources = meta.field_sources or {}
    found: set[MetadataField] = set()
    for name, value in ((MetadataField.TITLE, meta.title), (MetadataField.PLOT, meta.plot)):
        source = sources.get(str(name))
        if (
            value
            and source
            and source != MANUAL_FIELD_SOURCE
            and any(row.field is name for row in reviews)
            and await translator.is_cached_output(value, name)
        ):
            found.add(name)
    return frozenset(found)


LockSnapshot = tuple[object, str | None]
"""字段当前的 (值, 来源): 写库事务里再核对一次, 规划之后被改过的不解锁."""


def plan_lock_release(
    meta: Metadata,
    reviews: Sequence[NfoFieldReview],
    fields: Collection[MetadataField],
    ctx: UntouchedContext,
) -> tuple[dict[MetadataField, LockSnapshot], set[MetadataField]]:
    """本次由规则定值的字段 ``fields`` 里, 库里仍锁着的: 锁来自旧导入的可解开 (连同规划时的值与来源), 其余要保持. 只读.

    可解开: 该字段有判定行, 没有 ``MANUAL`` 行, 都不是规则定值的行 (规则行当初没加锁, 锁是用户加的),
    且 ``import_untouched`` 对每一行为真. 没有行 / 拿不准一律保持锁定. 解锁随 ``upsert_metadata(release_locks=...)`` 写库.
    """
    released: dict[MetadataField, LockSnapshot] = {}
    kept: set[MetadataField] = set()
    locked = set(meta.locked_fields or [])
    for name in fields:
        if str(name) not in locked:
            continue
        mine = [row for row in reviews if row.field is name]
        if (
            mine
            and all(row.status is not NfoReviewStatus.MANUAL for row in mine)
            and not any(is_rule_decided(row) for row in mine)
            and all(import_untouched(meta, row, ctx) for row in mine)
        ):
            released[name] = (_column_value(meta, name), (meta.field_sources or {}).get(str(name)))
        else:
            kept.add(name)
    return released, kept


def _column_value(meta: Metadata, name: MetadataField) -> object:
    return meta.model_dump(include={FIELD_COLUMN.get(str(name), str(name))}).get(FIELD_COLUMN.get(str(name), str(name)))
