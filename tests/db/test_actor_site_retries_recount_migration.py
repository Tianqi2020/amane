"""迁移: 演员站点重试次数一律从 0 重新数, 行与上次排的时刻不动."""

from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, text

from tests.helpers import alembic_config

_PREVIOUS = "2af7dbe95511"
_TARGET = "bc86ae35b9d2"
_AT = "2026-12-20 08:00:00"


def test_retry_counts_restart_and_rows_stay(tmp_path: Path) -> None:
    cfg = alembic_config(tmp_path / "migrate.db")
    command.upgrade(cfg, _PREVIOUS)
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        for actor_id, retries in ((1, 0), (2, 2), (3, 3)):
            conn.execute(
                text(
                    "INSERT INTO actor_site_retries (actor_id, site, retries, last_retry_at) VALUES (:i, 's', :r, :t)"
                ),
                {"i": actor_id, "r": retries, "t": _AT},
            )

    command.upgrade(cfg, _TARGET)
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT actor_id, retries, last_retry_at FROM actor_site_retries ORDER BY actor_id"))
        assert [tuple(row) for row in rows] == [(1, 0, _AT), (2, 0, _AT), (3, 0, _AT)]
