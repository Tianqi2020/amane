"""identity review prior_findings: 结案为「重新核对通过」时旧结论不再留在行里, 改记进 prior_findings.

- ``identity_reviews.verdict`` 改为可空: 结案为 ``RECHECKED`` 的行清空判定 / 把握 / 理由 / 差别, 不再冒充现状.
- ``identity_reviews.prior_findings`` (JSON, 可空): 被清掉的旧结论按结案先后追加留痕 (处理留记录, 不覆盖原始).
- 存量: 已经是 ``RECHECKED`` 且还带着旧结论的行, 一并搬进 ``prior_findings`` 再清空 (旧值原样保留, 不丢).

downgrade: 空 verdict 补回 ``UNDECIDED`` (旧版本这一列不可空), 再删 ``prior_findings`` (其中的旧结论随之丢失).

Revision ID: c7a3e5b19d40
Revises: 191de1bfc67b
Create Date: 2026-12-13 20:00:00.000000
"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7a3e5b19d40"
down_revision: str | None = "191de1bfc67b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_VERDICT = sa.Enum("NO", "UNDECIDED", "LOW_CONFIDENCE", "UNAVAILABLE", "DURATION", name="identityverdict")


def _loads(value: object, default: object) -> object:
    if value is None:
        return default
    return json.loads(value) if isinstance(value, str) else value


def upgrade() -> None:
    with op.batch_alter_table("identity_reviews") as batch_op:
        batch_op.add_column(sa.Column("prior_findings", sa.JSON(), nullable=True))
        batch_op.alter_column("verdict", existing_type=_VERDICT, nullable=True)
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, verdict, confidence, reason, file_duration, difference_reasons, differences, updated_at "
            "FROM identity_reviews WHERE resolution = 'RECHECKED' AND verdict IS NOT NULL"
        )
    ).fetchall()
    for row_id, verdict, confidence, reason, file_duration, reasons, differences, updated_at in rows:
        entry = {
            "verdict": str(verdict).lower(),
            "confidence": confidence,
            "reason": reason,
            "file_duration": file_duration,
            "difference_reasons": _loads(reasons, []),
            "differences": _loads(differences, []),
            "settled_at": str(updated_at) if updated_at else datetime.now(UTC).isoformat(),
        }
        conn.execute(
            sa.text(
                "UPDATE identity_reviews SET prior_findings = :prior, verdict = NULL, confidence = NULL, "
                "reason = '', file_duration = NULL, difference_reasons = '[]', differences = '[]' WHERE id = :id"
            ),
            {"prior": json.dumps([entry], ensure_ascii=False), "id": row_id},
        )


def downgrade() -> None:
    op.execute(sa.text("UPDATE identity_reviews SET verdict = 'UNDECIDED' WHERE verdict IS NULL"))
    with op.batch_alter_table("identity_reviews") as batch_op:
        batch_op.alter_column("verdict", existing_type=_VERDICT, nullable=False)
        batch_op.drop_column("prior_findings")
