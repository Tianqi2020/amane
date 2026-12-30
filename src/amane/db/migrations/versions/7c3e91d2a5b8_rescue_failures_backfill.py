"""rescue_failures 存量回填: 从历史刮削任务结果的 rescue_report 补记兜底站失败 (数据步骤, 无结构变化)

台账 Q214. 兜底站 (第三段) 的失败以前只留在任务结果里. 这里按任务编号顺序重放各任务的 ``rescue_report``, 得到与新代码同口径的失败行
(``source = 'backfill'``) 与站点健康. 口径同 ``handlers/rescue_failures.py`` / ``db/repos/rescue_failures.py`` (此处内联一份, 迁移不依赖会变的应用代码):

- 只记带具体失败原因的 ``failed`` / ``timeout``; 没有原因的 (站点 200 返回空 / None, 即「查无此片」) 按有答复算, 不记失败;
- ``cooldown`` / ``queue_timeout`` 没发出请求: 记失败行 (这部片这个站没取到) 但不计入站点连续失败;
- 之后该站有答复 (取到 / 没通过核对 / 查无此片), 或兜底站因「字段都已有值」没请求 (``skipped`` + ``nothing_to_fill``), 就算解决;
- 只回填未解决且影片仍在库的行, ``wanted`` 记通配 ``["*"]`` (当时要补哪些字段没记下来).

可撤销: 降级删除 ``source = 'backfill'`` 的失败行和标了 ``backfill`` 的站点健康行 (之后的真实记录不动).

Revision ID: 7c3e91d2a5b8
Revises: 204d26ba9547
Create Date: 2026-12-15 17:05:00
"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7c3e91d2a5b8"
down_revision: str | None = "204d26ba9547"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FAULT_THRESHOLD = 3  # 同 scraping.rescue_fault_threshold 的默认值
FAILED = {"failed", "timeout"}
ANSWERED = {"accepted", "unused", "discarded", "not_found"}
NO_REQUEST = {"cooldown", "queue_timeout"}
MARK = json.dumps({"backfill": True})


def _replay(conn: sa.engine.Connection) -> tuple[dict[tuple[int, str], dict[str, Any]], dict[str, dict[str, Any]]]:
    failures: dict[tuple[int, str], dict[str, Any]] = {}
    health: dict[str, dict[str, Any]] = {}
    rows = conn.execute(
        sa.text(
            "SELECT id, COALESCE(finished_at, created_at), result FROM tasks WHERE type = 'SCRAPE' AND status = 'DONE' "
            "AND json_extract(result, '$.rescue_report') IS NOT NULL ORDER BY id"
        )
    )
    for task_id, finished_at, text in rows:
        try:
            result = json.loads(text)
        except TypeError, ValueError:
            continue
        meta_id = result.get("metadata_id")
        if not isinstance(meta_id, int):
            continue
        for entry in result.get("rescue_report") or ():
            status, site = str(entry.get("status")), str(entry.get("site", "")).split(":", 1)[0]
            reason = entry.get("reason")
            when = str(finished_at)
            if status in FAILED and not reason:
                status = "not_found"  # 没有失败原因: 站点答复了 (查无此片)
            h = health.setdefault(site, {"consecutive": 0, "last_failure": None, "last_success": None, "faulty": False})
            if status in FAILED:
                failures[(meta_id, site)] = {
                    "status": status,
                    "reason": reason,
                    "task_id": task_id,
                    "costar_only": entry.get("triggers") == ["costar_gap"],
                    "when": when,
                    "resolved": False,
                }
                if reason in NO_REQUEST:
                    continue
                h["consecutive"] += 1
                h["last_failure"] = when
                h["faulty"] = h["faulty"] or h["consecutive"] >= FAULT_THRESHOLD
            elif status in ANSWERED:
                found = failures.get((meta_id, site))
                if found is not None:
                    found["resolved"] = True
                h["faulty"], h["consecutive"], h["last_success"] = False, 0, when
            elif status == "skipped" and reason == "nothing_to_fill":
                found = failures.get((meta_id, site))
                if found is not None:
                    found["resolved"] = True
    return failures, health


def upgrade() -> None:
    conn = op.get_bind()
    failures, health = _replay(conn)
    live = {row[0] for row in conn.execute(sa.text("SELECT id FROM metadata"))}
    now = datetime.now(UTC).isoformat(sep=" ")
    for (meta_id, site), f in failures.items():
        if f["resolved"] or meta_id not in live:
            continue
        conn.execute(
            sa.text(
                "INSERT OR IGNORE INTO rescue_failures (metadata_id, site, status, reason, http_status, wanted, costar_only, "
                "task_id, first_failed_at, last_failed_at, retries, resolved_by, source) VALUES "
                "(:m, :s, :st, :r, NULL, :w, :c, :t, :a, :a, 0, '', 'backfill')"
            ),
            {
                "m": meta_id,
                "s": site,
                "st": f["status"],
                "r": f["reason"],
                "w": json.dumps(["*"]),
                "c": int(f["costar_only"]),
                "t": f["task_id"],
                "a": f["when"],
            },
        )
    for site, h in health.items():
        conn.execute(
            sa.text(
                "INSERT OR IGNORE INTO rescue_site_health (site, consecutive_failures, last_failure_at, last_success_at, "
                "faulty_since, recovery_note) VALUES (:s, :c, :lf, :ls, :f, :n)"
            ),
            {
                "s": site,
                "c": h["consecutive"],
                "lf": h["last_failure"],
                "ls": h["last_success"],
                "f": now if h["faulty"] else None,
                "n": MARK,
            },
        )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text("DELETE FROM rescue_failures WHERE source = 'backfill'"))
    conn.execute(sa.text("DELETE FROM rescue_site_health WHERE json_extract(recovery_note, '$.backfill') = 1"))
