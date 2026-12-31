"""image reviews: 封面待审 (各站封面差别太大、只有低清图、与已有本地图片不同), 每部每种问题一行 (落盘前确认, Q194);
演员字段待审加候选指纹与结案记录.

Revision ID: a5e18c3d7b92
Revises: c7a3e5b19d40
Create Date: 2026-12-13 23:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a5e18c3d7b92"
down_revision: str | None = "c7a3e5b19d40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "image_reviews",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum("COVER_MISMATCH", "LOW_RESOLUTION", "LOCAL_DIFFERS", name="imagereviewkind"),
            nullable=False,
        ),
        sa.Column("status", sa.Enum("PENDING", "PROCESSING", "RESOLVED", name="imagereviewstatus"), nullable=False),
        sa.Column(
            "resolution",
            sa.Enum("CHOSEN", "KEPT", "KEEP_LOCAL", "SUPERSEDED", "CLEARED", name="imagereviewresolution"),
            nullable=True,
        ),
        sa.Column("candidates", sa.JSON(), nullable=False),
        sa.Column("fingerprint", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("chosen_url", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("note", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("superseded_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("resolved_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("metadata_id", "kind", name="uq_image_reviews_metadata_kind"),
    )
    with op.batch_alter_table("actor_field_reviews") as batch_op:
        batch_op.add_column(
            sa.Column("fingerprint", sqlmodel.sql.sqltypes.AutoString(), server_default="", nullable=False)
        )
        batch_op.add_column(sa.Column("resolution", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
        batch_op.add_column(sa.Column("resolved_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))
    with op.batch_alter_table("actors") as batch_op:
        batch_op.add_column(sa.Column("last_scraped_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))
    # 已有演员: 有 sougouwiki 以外的站点快照、或做过演员刮削任务 (成功失败都算) 的, 记为刮削过.
    op.execute(
        "UPDATE actors SET last_scraped_at = CURRENT_TIMESTAMP WHERE "
        "EXISTS (SELECT 1 FROM json_each(actors.raw) j WHERE j.key != 'sougouwiki') "
        "OR id IN (SELECT json_extract(payload, '$.actor_id') FROM tasks "
        "WHERE upper(type) = 'ACTOR_SCRAPE' AND upper(status) IN ('DONE', 'FAILED') "
        "AND json_extract(payload, '$.actor_id') IS NOT NULL)"
    )
    # 时间换成真实的 (记成升级时刻会让按规则重跑把它们当成已处理过): 先取任务的完成时刻, 有快照的再取快照里最新的 fetched_at.
    op.execute(
        "UPDATE actors SET last_scraped_at = t.at FROM ("
        "SELECT json_extract(payload, '$.actor_id') AS actor_id, "
        "max(strftime('%Y-%m-%d %H:%M:%f', finished_at)) AS at FROM tasks "
        "WHERE upper(type) = 'ACTOR_SCRAPE' AND upper(status) IN ('DONE', 'FAILED') GROUP BY 1"
        ") AS t WHERE t.actor_id = actors.id AND t.at IS NOT NULL"
    )
    op.execute(
        "UPDATE actors SET last_scraped_at = s.at FROM ("
        "SELECT a.id AS actor_id, max(strftime('%Y-%m-%d %H:%M:%f', CASE WHEN j.type = 'object' "
        "THEN json_extract(j.value, '$.fetched_at') END)) AS at "
        "FROM actors AS a, json_each(a.raw) AS j WHERE j.key != 'sougouwiki' GROUP BY a.id"
        ") AS s WHERE s.actor_id = actors.id AND s.at IS NOT NULL"
    )
    op.create_index(op.f("ix_image_reviews_metadata_id"), "image_reviews", ["metadata_id"], unique=False)
    op.create_index(op.f("ix_image_reviews_status"), "image_reviews", ["status"], unique=False)
    op.create_table(
        "organize_gate_overrides",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("note", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("metadata_id"),
    )


def downgrade() -> None:
    op.drop_table("organize_gate_overrides")
    with op.batch_alter_table("actors") as batch_op:
        batch_op.drop_column("last_scraped_at")
    with op.batch_alter_table("actor_field_reviews") as batch_op:
        batch_op.drop_column("resolved_at")
        batch_op.drop_column("resolution")
        batch_op.drop_column("fingerprint")
    op.drop_index(op.f("ix_image_reviews_status"), table_name="image_reviews")
    op.drop_index(op.f("ix_image_reviews_metadata_id"), table_name="image_reviews")
    op.drop_table("image_reviews")
