"""``legacy_nfo.import_untouched`` 比值要用的上下文: 标签收敛后的集合与打码还原记录 (取库, 故放在处理器层)."""

from collections.abc import Collection, Sequence

import structlog

from ..db.models import Metadata, NfoFieldReview, NfoReviewStatus
from ..db.repo_types import MANUAL_FIELD_SOURCE
from ..db.repository import Repository
from ..enums import Language, MetadataField
from ..llm.protocol import TranslationOutputs, Translator
from ..parsing.generated_tags import NfoTagRules
from .genre_canon import GenreCanonService
from .legacy_nfo import FIELD_COLUMN, UntouchedContext, union_values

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


def user_locked(meta: Metadata, reviews: Sequence[NfoFieldReview]) -> set[str]:
    """库里仍锁着、且有用户证据的字段名. 证据任一即可: ``user_locked_fields`` (界面设锁、手改写入随之加锁、选来源时保持锁定),
    ``field_sources`` 记为手动 (手改写入), 该字段有 ``MANUAL`` 判定行 (人工在字段审核里选定)."""
    manual_rows = {str(row.field) for row in reviews if row.status is NfoReviewStatus.MANUAL}
    manual_sources = {name for name, source in (meta.field_sources or {}).items() if source == MANUAL_FIELD_SOURCE}
    evidence = {*(meta.user_locked_fields or []), *manual_rows, *manual_sources}
    return {name for name in meta.locked_fields or [] if name in evidence}


def plan_lock_release(
    meta: Metadata, reviews: Sequence[NfoFieldReview], fields: Collection[MetadataField]
) -> tuple[dict[MetadataField, LockSnapshot], set[MetadataField]]:
    """范围 ``fields`` 内库里仍锁着的字段: 没有用户证据的是导入留下的锁, 可解开 (连同规划时的值与来源); 有证据的保持. 只读.

    旧 NFO 只是排在最后的第一层来源, 导入不加锁, 只有用户加的锁才算数. 不认识的锁名 (旧版本遗留) 不动.
    解锁随 ``upsert_metadata(release_locks=...)`` 写库 (写库时值与来源仍是规划时的才解).
    """
    mine = user_locked(meta, reviews)
    released: dict[MetadataField, LockSnapshot] = {}
    held: set[MetadataField] = set()
    locked = set(meta.locked_fields or [])
    for name in fields:
        if str(name) not in locked:
            continue
        if str(name) in mine:
            held.add(name)
        else:
            released[name] = (_column_value(meta, name), (meta.field_sources or {}).get(str(name)))
    return released, held


def _column_value(meta: Metadata, name: MetadataField) -> object:
    return meta.model_dump(include={FIELD_COLUMN.get(str(name), str(name))}).get(FIELD_COLUMN.get(str(name), str(name)))
