"""directors.match_key: 导演接入分类重名查重

Revision ID: d7a41c9e5b28
Revises: d7a3e9b1c4f6
Create Date: 2026-12-09 23:00:00.000000
"""

import unicodedata
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

from amane.utils import zhconv

# revision identifiers, used by Alembic.
revision: str = "d7a41c9e5b28"
down_revision: str | None = "d7a3e9b1c4f6"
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


def upgrade() -> None:
    op.add_column(
        "directors", sa.Column("match_key", sqlmodel.sql.sqltypes.AutoString(), server_default="", nullable=False)
    )
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, name FROM directors")).all()
    update = sa.text("UPDATE directors SET match_key = :key WHERE id = :id")
    for start in range(0, len(rows), _BATCH):
        bind.execute(update, [{"id": row_id, "key": _match_key(name)} for row_id, name in rows[start : start + _BATCH]])
    op.create_index(op.f("ix_directors_match_key"), "directors", ["match_key"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_directors_match_key"), table_name="directors")
    op.drop_column("directors", "match_key")
