"""JavLibrary 同步账本与想要清单两张表: 迁移能从上一版升到 head, 主键与默认值落库."""

from pathlib import Path

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_PREVIOUS = "a5e18c3d7b92"
_TARGET = "64785162b6ad"


def test_upgrade_creates_both_tables_and_has_single_head(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _PREVIOUS)
    engine = create_engine(f"sqlite:///{db_path}")
    assert "javlibrary_sync_entries" not in inspect(engine).get_table_names()

    command.upgrade(cfg, "head")

    inspector = inspect(engine)
    assert {"javlibrary_sync_entries", "javlibrary_wanted"} <= set(inspector.get_table_names())
    assert inspector.get_pk_constraint("javlibrary_sync_entries")["constrained_columns"] == ["number"]
    assert inspector.get_pk_constraint("javlibrary_wanted")["constrained_columns"] == ["number"]
    ledger_columns = {c["name"] for c in inspector.get_columns("javlibrary_sync_entries")}
    assert {
        "number",
        "video_code",
        "ajax_id",
        "page_number",
        "owned",
        "watched",
        "synced_at",
        "last_error",
        "delete_confirmed",
    } <= ledger_columns
    heads = ScriptDirectory.from_config(cfg).get_heads()  # (fork) 之后又有 fork 迁移: 只要求单 head, 且目标在它的祖先里
    assert len(heads) == 1
    assert _TARGET in {r.revision for r in ScriptDirectory.from_config(cfg).iterate_revisions(heads[0], "base")}
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO javlibrary_sync_entries (number, updated_at) VALUES ('ABC-001', '2026-01-01 00:00:00')")
        )
        row = conn.execute(
            text("SELECT owned, watched, ajax_id, page_number, delete_confirmed FROM javlibrary_sync_entries")
        ).one()
    assert tuple(row) == (None, None, None, None, 0)


def test_downgrade_drops_both_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _TARGET)

    command.downgrade(cfg, _PREVIOUS)

    names = set(inspect(create_engine(f"sqlite:///{db_path}")).get_table_names())
    assert not ({"javlibrary_sync_entries", "javlibrary_wanted"} & names)
