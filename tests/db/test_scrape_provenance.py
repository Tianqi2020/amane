"""scrape_provenance: 迁移、合并写入、级联删除、计数与过期列表."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

from amane.db.repos import StageEntry
from tests.helpers import alembic_config

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository


def test_migration_single_head_and_creates_table(tmp_path: Path) -> None:
    cfg = alembic_config(tmp_path / "m.db")
    assert len(ScriptDirectory.from_config(cfg).get_heads()) == 1
    command.upgrade(cfg, "06c77c47af29")
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    assert "scrape_provenance" not in inspect(engine).get_table_names()
    command.upgrade(cfg, "head")
    inspector = inspect(engine)
    assert {c["name"] for c in inspector.get_columns("scrape_provenance")} == {
        "metadata_id",
        "code_version",
        "task_id",
        "updated_at",
        "stages",
        "values",
    }
    fks = inspector.get_foreign_keys("scrape_provenance")
    assert fks[0]["referred_table"] == "metadata"
    assert fks[0].get("options", {}).get("ondelete") == "CASCADE"
    command.downgrade(cfg, "06c77c47af29")
    assert "scrape_provenance" not in inspect(engine).get_table_names()
    engine.dispose()


def _entry(fp: str, **values: object) -> StageEntry:
    return StageEntry(fingerprint=fp, values=dict(values))


@pytest.mark.asyncio(loop_scope="function")
async def test_record_merges_stages_independently(repo: Repository) -> None:
    meta = await repo.upsert_metadata("ABC-001")
    assert meta.id is not None
    await repo.record_provenance(
        meta.id, code_version="v1", task_id=1, stages={"aggregate": _entry("a1", k=1), "translate": _entry("t1")}
    )
    await repo.record_provenance(meta.id, code_version="v2", task_id=2, stages={"aggregate": _entry("a2", k=2)})

    row = await repo.get_provenance(meta.id)
    assert row is not None
    assert row.code_version == "v2"
    assert row.task_id == 2
    assert row.stages["aggregate"]["fingerprint"] == "a2"
    assert row.stages["aggregate"]["code_version"] == "v2"
    assert row.stages["aggregate"]["task_id"] == 2
    assert row.stages["translate"]["fingerprint"] == "t1"
    assert row.stages["translate"]["code_version"] == "v1"
    assert row.values == {"aggregate": {"k": 2}, "translate": {}}


@pytest.mark.asyncio(loop_scope="function")
async def test_record_drop_removes_stage_entries(repo: Repository) -> None:
    meta = await repo.upsert_metadata("ABC-003")
    assert meta.id is not None
    stages = {"aggregate": _entry("a1"), "translate": _entry("t1", k=1), "images": _entry("i1")}
    await repo.record_provenance(meta.id, code_version="v1", task_id=1, stages=stages)
    # 写入与删除同时给: 删的是旧记录, 没提到的步骤原样保留; 只给 drop 也会执行; 删不存在的步骤无事发生.
    await repo.record_provenance(
        meta.id, code_version="v2", task_id=2, stages={"aggregate": _entry("a2")}, drop=["translate", "legacy_nfo"]
    )
    row = await repo.get_provenance(meta.id)
    assert row is not None and set(row.stages) == {"aggregate", "images"} and set(row.values) == {"aggregate", "images"}
    await repo.record_provenance(meta.id, code_version="v3", task_id=3, stages={}, drop=["images"])
    row = await repo.get_provenance(meta.id)
    assert row is not None and set(row.stages) == {"aggregate"}
    assert row.stages["aggregate"]["fingerprint"] == "a2"


@pytest.mark.asyncio(loop_scope="function")
async def test_record_ignores_missing_metadata_and_empty_stages(repo: Repository) -> None:
    await repo.record_provenance(9999, code_version="v1", task_id=None, stages={"aggregate": _entry("a")})
    assert await repo.get_provenance(9999) is None
    meta = await repo.upsert_metadata("ABC-002")
    assert meta.id is not None
    await repo.record_provenance(meta.id, code_version="v1", task_id=None, stages={})
    assert await repo.get_provenance(meta.id) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_counts_and_stale_list(repo: Repository) -> None:
    ids: list[int] = []
    for number in ("ABC-010", "ABC-011", "ABC-012", "ABC-013"):
        meta = await repo.upsert_metadata(number)
        assert meta.id is not None
        ids.append(meta.id)
    # 10: 全部当前; 11: aggregate 指纹过期 + 旧代码; 12: 只有 translate 过期; 13: 没有任何记录.
    await repo.record_provenance(
        ids[0], code_version="cur", task_id=1, stages={"aggregate": _entry("a"), "translate": _entry("t")}
    )
    await repo.record_provenance(ids[1], code_version="old", task_id=2, stages={"aggregate": _entry("a-old", x=1)})
    await repo.record_provenance(ids[2], code_version="cur", task_id=3, stages={"translate": _entry("t-old", y=1)})

    assert await repo.recorded_stage_values("aggregate") == {"a": {}, "a-old": {"x": 1}}
    assert await repo.recorded_stage_values("images") == {}
    counts = await repo.provenance_counts({"aggregate": {"a-old"}, "translate": {"t-old"}, "images": set()}, "cur")
    assert counts.total == 4
    assert counts.without_row == 1
    assert (counts.stages["aggregate"].recorded, counts.stages["aggregate"].stale_settings) == (2, 1)
    assert counts.stages["aggregate"].stale_code == 1
    assert (counts.stages["translate"].recorded, counts.stages["translate"].stale_settings) == (2, 1)
    assert counts.stages["translate"].stale_code == 0
    assert (counts.stages["images"].recorded, counts.stages["images"].stale_settings) == (0, 0)

    rows, total = await repo.list_stale_provenance("aggregate", {"a-old"}, limit=10, offset=0)
    assert total == 1
    assert [(r.metadata_id, r.number, r.fingerprint, r.task_id, r.values) for r in rows] == [
        (ids[1], "ABC-011", "a-old", 2, {"x": 1})
    ]
    rows, total = await repo.list_stale_provenance("translate", {"t-old"}, limit=1, offset=1)
    assert (rows, total) == ([], 1)
    assert await repo.list_stale_provenance_ids("translate", {"t-old", "unknown"}) == [ids[2]]
    assert await repo.list_stale_provenance_ids("translate", set()) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_counts_on_empty_tables(repo: Repository) -> None:
    """(fork) 没有任何记录、没有过期指纹、没有步骤时计数都是 0, 不是空值."""
    counts = await repo.provenance_counts({"aggregate": set(), "translate": {"t"}}, "cur")
    assert (counts.total, counts.without_row) == (0, 0)
    for stage in counts.stages.values():
        assert (stage.recorded, stage.stale_settings, stage.stale_code) == (0, 0, 0)
    meta = await repo.upsert_metadata("ABC-020")
    assert meta.id is not None
    await repo.record_provenance(meta.id, code_version="old", task_id=1, stages={"aggregate": _entry("a")})
    counts = await repo.provenance_counts({"aggregate": set(), "translate": {"t"}}, "cur")
    assert (counts.total, counts.without_row) == (1, 0)
    aggregate, translate = counts.stages["aggregate"], counts.stages["translate"]
    assert (aggregate.recorded, aggregate.stale_settings, aggregate.stale_code) == (1, 0, 1)
    assert (translate.recorded, translate.stale_settings, translate.stale_code) == (0, 0, 0)
    assert (await repo.provenance_counts({}, "cur")).stages == {}
