"""facet dedup

Revision ID: c5357be46fb2
Revises: f3a91c7d2b46
Create Date: 2026-12-08 20:24:09.316835
"""

import unicodedata
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

from amane.utils import zhconv

# revision identifiers, used by Alembic.
revision: str = "c5357be46fb2"
down_revision: str | None = "f3a91c7d2b46"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 比对键规则的固定快照 (取自 ``amane.utils.name_key.match_key``): 以后规则再改, 旧库重放结果不变; 改规则要另加数据迁移.
# 简繁字形表仍用 ``amane.utils.zhconv`` (随包的词表数据, 不在迁移里复制).
_DELETED = frozenset(
    "・·•‧∙･⋅"  # 中点类
    "'’‘\"“”`´′"  # 引号撇号类
    "."  # 句点
    "-‐‑‒–—―−"  # 连字符 / 破折号类
    "~〜～"  # 波浪线类
    "、，,､﹐﹑"  # 顿号逗号类
    "/／"  # 斜线
)
_BRACKETS: dict[int, str] = {
    **{ord(ch): "(" for ch in "([<{（［＜｛【〈《「『"},
    **{ord(ch): ")" for ch in ")]>}）］＞｝】〉》」』"},
}

_KEYED_TABLES = ("actors", "actor_aliases", "tags", "studios", "publishers", "series")
_BATCH = 5000


def _invisible(ch: str) -> bool:
    return unicodedata.category(ch) == "Cf" or "\ufe00" <= ch <= "\ufe0f" or "\U000e0100" <= ch <= "\U000e01ef"


def _drop_deleted(text: str) -> str:
    return "".join(ch for ch in text if ch not in _DELETED and not ch.isspace() and not _invisible(ch))


def _once(text: str) -> str:
    text = _drop_deleted(unicodedata.normalize("NFKC", _drop_deleted(text))).casefold()
    return zhconv.convert(text.translate(_BRACKETS), "zh-cn")


def _match_key(name: str) -> str:
    key = _once(name)
    while (again := _once(key)) != key:
        key = again
    return key


def _backfill(table: str) -> None:
    """按当前名字算出比对键写回存量行; 键在迁移里用 Python 算 (``_match_key``)."""
    bind = op.get_bind()
    rows = bind.execute(sa.text(f"SELECT id, name FROM {table}")).all()
    update = sa.text(f"UPDATE {table} SET match_key = :key WHERE id = :id")
    for start in range(0, len(rows), _BATCH):
        bind.execute(update, [{"id": row_id, "key": _match_key(name)} for row_id, name in rows[start : start + _BATCH]])


def upgrade() -> None:
    op.create_table(
        "facet_dedup_reviews",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum("ACTOR", "DIRECTOR", "TAG", "STUDIO", "PUBLISHER", "SERIES", "USER_TAG", name="facetkind"),
            nullable=False,
        ),
        sa.Column("names", sa.JSON(), nullable=False),
        sa.Column("counts", sa.JSON(), nullable=False),
        sa.Column("suggested_canonical", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("source", sa.Enum("KEY", "RULE", "LLM", name="facetdedupsource"), nullable=False),
        sa.Column(
            "status",
            sa.Enum("PENDING", "MERGED", "REJECTED", "AUTO_MERGED", "UNDONE", name="facetdedupstatus"),
            nullable=False,
        ),
        sa.Column("decided_canonical", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("affected", sa.JSON(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("decided_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_facet_dedup_reviews_kind"), "facet_dedup_reviews", ["kind"], unique=False)
    op.create_index(op.f("ix_facet_dedup_reviews_status"), "facet_dedup_reviews", ["status"], unique=False)
    for table in _KEYED_TABLES:
        op.add_column(
            table, sa.Column("match_key", sqlmodel.sql.sqltypes.AutoString(), server_default="", nullable=False)
        )
        _backfill(table)
        op.create_index(op.f(f"ix_{table}_match_key"), table, ["match_key"], unique=False)


def downgrade() -> None:
    for table in reversed(_KEYED_TABLES):
        op.drop_index(op.f(f"ix_{table}_match_key"), table_name=table)
        op.drop_column(table, "match_key")
    op.drop_index(op.f("ix_facet_dedup_reviews_status"), table_name="facet_dedup_reviews")
    op.drop_index(op.f("ix_facet_dedup_reviews_kind"), table_name="facet_dedup_reviews")
    op.drop_table("facet_dedup_reviews")
