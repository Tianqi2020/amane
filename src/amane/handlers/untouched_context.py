"""用户锁定相关的判断 (哪些锁有用户证据、哪些导入留下的锁可解)."""

from collections.abc import Collection, Sequence

from ..db.models import Metadata, NfoFieldReview, NfoReviewStatus
from ..db.repo_types import user_evidence_fields
from ..enums import MetadataField
from .legacy_nfo import FIELD_COLUMN

LockSnapshot = tuple[object, str | None]
"""字段当前的 (值, 来源): 写库事务里再核对一次, 规划之后被改过的不解锁."""


def user_locked(meta: Metadata, reviews: Sequence[NfoFieldReview]) -> set[str]:
    """库里仍锁着、且有用户证据的字段名. 证据任一即可: ``user_locked_fields`` (界面设锁、手改写入随之加锁、选来源时保持锁定),
    ``field_sources`` 记为手动 (手改写入), 该字段有 ``MANUAL`` 判定行 (人工在字段审核里选定); 口径见 ``user_evidence_fields``."""
    manual_rows = {str(row.field) for row in reviews if row.status is NfoReviewStatus.MANUAL}
    evidence = user_evidence_fields(meta.user_locked_fields, meta.field_sources, manual_rows)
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
