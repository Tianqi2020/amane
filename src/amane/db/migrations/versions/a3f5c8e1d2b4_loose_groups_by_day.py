"""loose groups by day: (fork) 常驻的「零散任务」组按本地日期拆成每天一组

Revision ID: a3f5c8e1d2b4
Revises: a2d4c7e19b30
Create Date: 2026-12-20 18:00:00.000000
"""

from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a3f5c8e1d2b4"
down_revision: str | None = "a2d4c7e19b30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHUNK = 500
# 系统自动排的任务类型: 迁移时归当天的「系统任务」组, 其余归「零散任务」组.
_SYSTEM_TYPES = ("PERFORMER_FLAG_RECOMPUTE",)


def _local_day(created_at: object) -> str:
    """库里的创建时间是不带时区的 UTC 文本; 转成本机时区的日期 (``YYYY-MM-DD``). 读不出来的归 ``0000-00-00``."""
    if isinstance(created_at, datetime):
        stamp = created_at
    else:
        try:
            stamp = datetime.fromisoformat(str(created_at))
        except ValueError:
            return "0000-00-00"
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.astimezone().date().isoformat()


def upgrade() -> None:
    bind = op.get_bind()
    legacy = [
        int(row[0])
        for row in bind.execute(
            sa.text("SELECT id FROM task_groups WHERE kind = 'LOOSE' AND json_extract(params, '$.day') IS NULL")
        )
    ]
    for legacy_id in legacy:
        rows = bind.execute(
            sa.text("SELECT id, created_at, type, status FROM tasks WHERE group_id = :g"), {"g": legacy_id}
        ).all()
        # (种类, 日期) -> [任务 id]; 同时记组的最早创建时间与是否还有排队 / 运行中的任务.
        buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
        earliest: dict[tuple[str, str], object] = {}
        busy: set[tuple[str, str]] = set()
        for task_id, created_at, task_type, status in rows:
            key = ("SYSTEM" if task_type in _SYSTEM_TYPES else "LOOSE", _local_day(created_at))
            buckets[key].append(int(task_id))
            if key not in earliest or str(created_at) < str(earliest[key]):
                earliest[key] = created_at
            if status in ("QUEUED", "RUNNING"):
                busy.add(key)
        for (kind, day), ids in sorted(buckets.items(), key=lambda item: (item[0][1], item[0][0])):
            existing = bind.execute(
                sa.text("SELECT id FROM task_groups WHERE kind = :k AND json_extract(params, '$.day') = :d LIMIT 1"),
                {"k": kind, "d": day},
            ).first()
            if existing is not None:
                group_id = int(existing[0])
            else:
                result = bind.execute(
                    sa.text(
                        "INSERT INTO task_groups (kind, title, params, status, created_at) VALUES (:k, :t, :p, :s, :c)"
                    ),
                    {
                        "k": kind,
                        "t": day[5:],
                        "p": f'{{"day": "{day}"}}',
                        "s": "ACTIVE" if (kind, day) in busy else "FINISHED",
                        "c": earliest[(kind, day)],
                    },
                )
                group_id = int(result.lastrowid or 0)
            for start in range(0, len(ids), _CHUNK):
                chunk = ids[start : start + _CHUNK]
                bind.execute(
                    sa.text("UPDATE tasks SET group_id = :g WHERE id IN :ids").bindparams(
                        sa.bindparam("ids", expanding=True)
                    ),
                    {"g": group_id, "ids": chunk},
                )
        if not bind.execute(sa.text("SELECT 1 FROM tasks WHERE group_id = :g LIMIT 1"), {"g": legacy_id}).first():
            bind.execute(sa.text("DELETE FROM task_groups WHERE id = :g"), {"g": legacy_id})


def downgrade() -> None:
    """按天的零散 / 系统任务组并回一个常驻零散组; 旧版不认识的 SYSTEM / RECOMPUTE 种类一并并入."""
    bind = op.get_bind()
    day_groups = [
        int(row[0])
        for row in bind.execute(sa.text("SELECT id FROM task_groups WHERE kind IN ('LOOSE', 'SYSTEM', 'RECOMPUTE')"))
    ]
    if not day_groups:
        return
    keep = day_groups[0]
    bind.execute(sa.text("UPDATE task_groups SET kind = 'LOOSE', title = '', params = '{}' WHERE id = :g"), {"g": keep})
    for other in day_groups[1:]:
        bind.execute(sa.text("UPDATE tasks SET group_id = :k WHERE group_id = :o"), {"k": keep, "o": other})
        bind.execute(sa.text("DELETE FROM task_groups WHERE id = :o"), {"o": other})
    active = bind.execute(
        sa.text("SELECT 1 FROM tasks WHERE group_id = :g AND status IN ('QUEUED', 'RUNNING') LIMIT 1"), {"g": keep}
    ).first()
    bind.execute(
        sa.text("UPDATE task_groups SET status = :s WHERE id = :g"),
        {"s": "ACTIVE" if active is not None else "FINISHED", "g": keep},
    )
