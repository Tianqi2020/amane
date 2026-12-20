"""下载请求表: 迁移能从上一版升到 head、降回去, 主键与默认值落库, 模型与迁移一致."""

from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_REVISION = "c16d0a1b2e3f"
_PREVIOUS = "b7cdf2d06e6f"


def test_upgrade_creates_the_table_with_defaults_and_downgrade_drops_it(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _PREVIOUS)
    engine = create_engine(f"sqlite:///{db_path}")
    assert "download_requests" not in inspect(engine).get_table_names()

    command.upgrade(cfg, _REVISION)

    inspector = inspect(engine)
    assert inspector.get_pk_constraint("download_requests")["constrained_columns"] == ["number"]
    columns = {c["name"] for c in inspector.get_columns("download_requests")}
    assert {"number", "kind", "status", "search_mode", "jl_state", "jl_next_at", "discard_archives"} <= columns
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO download_requests (number, kind, status, search_mode, source, jl_state, jl_attempts, "
                "created_at, updated_at) VALUES ('ABC-001', 'download', 'active', 'listed', 'series', 'none', 0, "
                "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
        )
        row = conn.execute(text("SELECT kind, status, search_mode, jl_state, jl_attempts FROM download_requests")).one()
    assert tuple(row) == ("download", "active", "listed", "none", 0)  # 业务默认值由模型给, 表里没有隐含默认

    command.downgrade(cfg, _PREVIOUS)

    assert "download_requests" not in inspect(create_engine(f"sqlite:///{db_path}")).get_table_names()


def test_jl_intent_column_is_added_and_dropped(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _REVISION)
    engine = create_engine(f"sqlite:///{db_path}")
    assert "jl_intent" not in {c["name"] for c in inspect(engine).get_columns("download_requests")}

    command.upgrade(cfg, "d3b8f1a6c9e2")
    assert "jl_intent" in {
        c["name"] for c in inspect(create_engine(f"sqlite:///{db_path}")).get_columns("download_requests")
    }

    command.downgrade(cfg, _REVISION)
    assert "jl_intent" not in {
        c["name"] for c in inspect(create_engine(f"sqlite:///{db_path}")).get_columns("download_requests")
    }
