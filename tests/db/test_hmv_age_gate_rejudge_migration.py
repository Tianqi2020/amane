"""hmv 年龄门失败行重判 (迁移里的数据步骤): 未解决的转回暂时失败并清零补抓次数, 已解决的与别的站 / 别的原因的不动."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from amane.db.rescue_failure_models import RescueFailure

migration = importlib.import_module("amane.db.migrations.versions.a2d4c7e19b30_hmv_age_gate_rejudge")
_T = datetime(2026, 12, 16, tzinfo=UTC)


@pytest.fixture
def conn():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as c:
        RescueFailure.__table__.create(c)  # type: ignore[attr-defined]
        yield c
    engine.dispose()


def _row(c: sa.Connection, meta: int, site: str, status: str, reason: str, resolved: bool = False) -> None:
    c.execute(
        sa.insert(RescueFailure.__table__),  # type: ignore[attr-defined]
        {
            "metadata_id": meta,
            "site": site,
            "status": status,
            "reason": reason,
            "wanted": [],
            "costar_only": False,
            "first_failed_at": _T,
            "last_failed_at": _T,
            "retries": 2,
            "last_retry_at": _T,
            "resolved_at": _T if resolved else None,
            "resolved_by": "answered" if resolved else "",
            "source": "scrape",
        },
    )


def test_unresolved_hmv_age_gate_rows_are_rejudged(conn: sa.Connection) -> None:
    _row(conn, 1, "hmv", "failed", "age_verification")
    _row(conn, 2, "hmv", "permanent", "age_verification")
    _row(conn, 3, "hmv", "failed", "age_verification", resolved=True)
    _row(conn, 4, "hmv", "failed", "network")
    _row(conn, 5, "minnano_film", "failed", "age_verification")

    with Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()

    rows = {
        r[0]: r[1:]
        for r in conn.execute(sa.text("SELECT metadata_id, status, retries, last_retry_at FROM rescue_failures"))
    }
    assert rows[1] == ("failed", 0, None) and rows[2] == ("failed", 0, None)
    assert rows[3][1] == 2 and rows[4][1] == 2 and rows[5][1] == 2  # 已解决 / 别的原因 / 别的站不动
    assert rows[5][0] == "failed"
