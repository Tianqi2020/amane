"""(fork, Q501 / Q505) 界面专属凭据与无人模式的表; 修改记录记下审批是怎么过的

Revision ID: c501a7d2e9f4
Revises: b357e1c9a2f4
Create Date: 2026-12-31 00:00:00

三张新表, ``operation_log`` 加两个可空列, 不改任何旧行.
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c501a7d2e9f4"
down_revision: str | None = "b357e1c9a2f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STR = sqlmodel.sql.sqltypes.AutoString
_TIME = sqlmodel.sql.sqltypes.UTCDateTime


def upgrade() -> None:
    op.create_table(
        "ui_session",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("secret_hash", _STR(), nullable=False),
        sa.Column("via", _STR(), nullable=False),
        sa.Column("label", _STR(), nullable=False),
        sa.Column("client", _STR(), nullable=True),
        sa.Column("issued_at", _TIME(), nullable=False),
        sa.Column("last_seen_at", _TIME(), nullable=False),
        sa.Column("renewed_at", _TIME(), nullable=False),
        sa.Column("expires_at", _TIME(), nullable=False),
        sa.Column("revoked_at", _TIME(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_ui_session_secret_hash"), "ui_session", ["secret_hash"], unique=True)
    op.create_table(
        "unattended_grant",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("enabled_at", _TIME(), nullable=False),
        sa.Column("expires_at", _TIME(), nullable=True),
        sa.Column("enabled_by", sa.Integer(), nullable=True),
        sa.Column("ended_at", _TIME(), nullable=True),
        sa.Column("end_reason", _STR(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "access_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("generation", _STR(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.add_column("operation_log", sa.Column("consent", _STR(), nullable=True))
    op.add_column("operation_log", sa.Column("ui_session_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("operation_log", "ui_session_id")
    op.drop_column("operation_log", "consent")
    op.drop_table("access_state")
    op.drop_table("unattended_grant")
    op.drop_index(op.f("ix_ui_session_secret_hash"), table_name="ui_session")
    op.drop_table("ui_session")
