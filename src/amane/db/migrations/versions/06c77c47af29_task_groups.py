"""task groups: 一次请求一组

新增 ``task_groups`` 与 ``tasks.group_id``; 存量任务回填到一个「历史任务」组 (不按旧链根拆分:
旧任务没有请求归属信息, 单一历史组最简单也最可靠), 并预置常驻的「零散任务」组.

同时给三张审核表 (identity / duplicate / series_folder) 加可空的 ``group_id`` (拦下整理时记下所属组, 任务页
据此聚合「等审核」), 并让 ``task_groups`` 用 AUTOINCREMENT (清空的组 id 不复用).

Revision ID: 06c77c47af29
Revises: f139729271a5
Create Date: 2026-12-09 00:11:42.997277
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "06c77c47af29"
down_revision: str | None = "f139729271a5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 回填按 id 区间分批 UPDATE: 单条语句持写锁的时间与 WAL 增量都有上限, 几万行也不会一次占满.
_BACKFILL_CHUNK = 5000


_REVIEW_TABLES = ("identity_reviews", "duplicate_reviews", "series_folder_reviews")


def upgrade() -> None:
    op.create_table(
        "task_groups",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "SCAN",
                "SUBMIT",
                "BATCH_SUBMIT",
                "RESUME",
                "RETRY",
                "READJUDICATE",
                "RETRANSLATE",
                "SCHEDULE",
                "LOOSE",
                "HISTORY",
                name="taskgroupkind",
            ),
            nullable=False,
        ),
        sa.Column("title", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("status", sa.Enum("ACTIVE", "FINISHED", name="taskgroupstatus"), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sqlite_autoincrement=True,
    )
    op.create_index(op.f("ix_task_groups_created_at"), "task_groups", ["created_at"], unique=False)
    op.create_index(op.f("ix_task_groups_kind"), "task_groups", ["kind"], unique=False)
    op.create_index(op.f("ix_task_groups_status"), "task_groups", ["status"], unique=False)
    op.add_column("tasks", sa.Column("group_id", sa.Integer(), nullable=True))
    # 整理被审核拦下时记下所属请求分组: 任务页据此按组聚合「等审核」.
    for table in _REVIEW_TABLES:
        op.add_column(table, sa.Column("group_id", sa.Integer(), nullable=True))
        op.create_index(op.f(f"ix_{table}_group_id"), table, ["group_id"], unique=False)

    bind = op.get_bind()
    groups = sa.table(
        "task_groups",
        sa.column("kind", sa.String()),
        sa.column("title", sa.String()),
        sa.column("params", sa.JSON()),
        sa.column("status", sa.String()),
        sa.column("created_at", sqlmodel.sql.sqltypes.UTCDateTime()),
    )
    now = datetime.now(UTC)
    has_tasks = bind.execute(sa.text("SELECT 1 FROM tasks LIMIT 1")).first() is not None
    history_id: int | None = None
    if has_tasks:
        # 历史组的创建时间取最早任务的时间, 排在列表末尾.
        earliest = bind.execute(sa.text("SELECT MIN(created_at) FROM tasks")).scalar()
        history_created = now
        if isinstance(earliest, str):
            try:
                history_created = datetime.fromisoformat(earliest).replace(tzinfo=UTC)
            except ValueError:
                history_created = now
        result = bind.execute(
            sa.insert(groups).values(kind="HISTORY", title="", params={}, status="FINISHED", created_at=history_created)
        )
        history_id = int(result.lastrowid or 0)
    bind.execute(sa.insert(groups).values(kind="LOOSE", title="", params={}, status="FINISHED", created_at=now))

    if history_id is not None:
        max_id = int(bind.execute(sa.text("SELECT MAX(id) FROM tasks")).scalar() or 0)
        for start in range(0, max_id + 1, _BACKFILL_CHUNK):
            bind.execute(
                sa.text("UPDATE tasks SET group_id = :g WHERE id >= :a AND id < :b AND group_id IS NULL"),
                {"g": history_id, "a": start, "b": start + _BACKFILL_CHUNK},
            )
        # 历史组里仍有排队 / 运行中的任务 (升级时的残留) 时标为活跃.
        active = bind.execute(
            sa.text("SELECT 1 FROM tasks WHERE group_id = :g AND status IN ('QUEUED', 'RUNNING') LIMIT 1"),
            {"g": history_id},
        ).first()
        if active is not None:
            bind.execute(sa.text("UPDATE task_groups SET status = 'ACTIVE' WHERE id = :g"), {"g": history_id})

    op.create_index(op.f("ix_tasks_group_id"), "tasks", ["group_id"], unique=False)
    op.create_index("ix_tasks_group_status_finished", "tasks", ["group_id", "status", "finished_at"], unique=False)


def downgrade() -> None:
    for table in _REVIEW_TABLES:
        op.drop_index(op.f(f"ix_{table}_group_id"), table_name=table)
        op.drop_column(table, "group_id")
    op.drop_index("ix_tasks_group_status_finished", table_name="tasks")
    op.drop_index(op.f("ix_tasks_group_id"), table_name="tasks")
    op.drop_column("tasks", "group_id")
    op.drop_index(op.f("ix_task_groups_status"), table_name="task_groups")
    op.drop_index(op.f("ix_task_groups_kind"), table_name="task_groups")
    op.drop_index(op.f("ix_task_groups_created_at"), table_name="task_groups")
    op.drop_table("task_groups")
