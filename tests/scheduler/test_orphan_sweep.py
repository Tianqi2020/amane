"""(fork) 没有影片用的空条目定期清理: 只删整类清理判定为空的, 删前备份并留档."""

from pathlib import Path

import pytest
from sqlmodel import col, select

from amane.db.models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    CostarRecord,
    CostarStatus,
    Publisher,
    Series,
    SeriesCatalog,
    SeriesCatalogLink,
    Studio,
    TaskType,
)
from amane.db.orphan_requests import request_orphan_sweep, take_orphan_sweep_request
from amane.db.repos import OrphanCleanupBusy
from amane.db.repository import Repository
from amane.scheduler.orphan_sweep import BLOCKING_TYPES, DAILY_SECONDS, OrphanSweep, request_on_groups


@pytest.fixture(autouse=True)
def _no_pending_request() -> None:
    take_orphan_sweep_request()


class _Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def _sweep(repo: Repository, tmp_path: Path, clock: _Clock) -> OrphanSweep:
    fk = tmp_path / "amane-fk.db"  # fk_repo 的库文件
    return OrphanSweep(repo, fk if fk.exists() else tmp_path / "amane.db", tmp_path, clock=clock)


async def _add(repo: Repository, *rows: object) -> None:
    async with repo._write_session() as session:
        session.add_all(rows)
        await session.commit()


async def _names(repo: Repository, model: type[Actor | Studio | Publisher | Series]) -> set[str]:
    async with repo._session() as session:
        return set((await session.exec(select(col(model.name)))).all())


@pytest.mark.asyncio(loop_scope="function")
async def test_empty_entries_are_removed_and_archived(repo: Repository, tmp_path: Path) -> None:
    await _add(repo, Studio(name="空商"), Publisher(name="空牌"), Actor(name="空人"))
    assert await _sweep(repo, tmp_path, _Clock()).tick() == 3
    assert await _names(repo, Studio) == set()
    assert await _names(repo, Publisher) == set()
    assert await _names(repo, Actor) == set()
    assert list((tmp_path / "backups").glob("*orphan-sweep*.bak"))
    records = (await repo.list_undo_records(kind="orphan_cleanup"))[0]
    assert sorted(r.title for r in records) == [
        "清掉空条目: 发行商 空牌",
        "清掉空条目: 演员 空人",
        "清掉空条目: 片商 空商",
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_touched_and_referenced_entries_survive(repo: Repository, tmp_path: Path) -> None:
    film = await repo.upsert_metadata("AAA-001", studio="有片商", series="有片系", actors=["有片人"])
    assert film.id is not None
    await _add(
        repo,
        Studio(name="收藏商", is_favorite=True),
        Actor(name="锁定人", locked_fields=["image_urls"]),
        Actor(name="待审人"),
        CostarRecord(metadata_id=film.id, name="待审人", status=CostarStatus.PENDING),
        Series(name="清单系"),
        SeriesCatalog(dmm_series_id="1", name="清单"),
    )
    async with repo._write_session() as session:
        series = (await session.exec(select(Series).where(col(Series.name) == "清单系"))).one()
        catalog = (await session.exec(select(SeriesCatalog))).one()
        assert series.id is not None
        session.add(SeriesCatalogLink(series_id=series.id, catalog_id=catalog.id))
        await session.commit()
    assert await _sweep(repo, tmp_path, _Clock()).tick() == 0
    assert await _names(repo, Studio) == {"有片商", "收藏商"}
    assert await _names(repo, Actor) == {"有片人", "锁定人", "待审人"}
    assert await _names(repo, Series) == {"有片系", "清单系"}
    assert not (tmp_path / "backups").exists()  # 没有可删的不备份


@pytest.mark.asyncio(loop_scope="function")
async def test_runs_daily_or_on_request(repo: Repository, tmp_path: Path) -> None:
    clock = _Clock()
    sweep = _sweep(repo, tmp_path, clock)
    assert await sweep.tick() == 0
    await _add(repo, Studio(name="甲"))
    assert await sweep.tick() == 0  # 当天查过、没有请求
    request_orphan_sweep()
    assert await sweep.tick() == 1
    await _add(repo, Studio(name="乙"))
    clock.now = DAILY_SECONDS
    assert await sweep.tick() == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_waits_only_for_tasks_that_change_references(repo: Repository, tmp_path: Path) -> None:
    await _add(repo, Studio(name="甲"))
    await repo.create_task(TaskType.CLEANUP, {})  # 不改引用: 不挡
    assert await _sweep(repo, tmp_path, _Clock()).tick() == 1
    await _add(repo, Studio(name="乙"))
    await repo.create_task(TaskType.ORGANIZE, {})
    held = _sweep(repo, tmp_path, _Clock())
    held._held_types = lambda: {TaskType.ORGANIZE}
    assert await held.tick() == 1  # 扣住的排队任务不挡
    await _add(repo, Studio(name="丙"))
    await repo.create_task(TaskType.SCRAPE, {})
    assert await _sweep(repo, tmp_path, _Clock()).tick() == 0
    assert await _names(repo, Studio) == {"丙"}
    with pytest.raises(OrphanCleanupBusy):  # 事务内同样复查
        await repo.delete_orphan_facets(blocking={TaskType.SCRAPE}, held=set())


@pytest.mark.asyncio(loop_scope="function")
async def test_held_actor_scrape_keeps_the_actor(repo: Repository, tmp_path: Path) -> None:
    """扣住的排队任务不挡整次清理, 但它要刮的演员还没刮完, 不删."""
    await _add(repo, Actor(id=7, name="还在刮"), Actor(id=8, name="空人"))
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 7})
    sweep = _sweep(repo, tmp_path, _Clock())
    sweep._held_types = lambda: {TaskType.ACTOR_SCRAPE}
    assert await sweep.tick() == 1
    assert await _names(repo, Actor) == {"还在刮"}


@pytest.mark.asyncio(loop_scope="function")
async def test_film_delete_and_settled_groups_request_a_sweep(repo: Repository) -> None:
    meta = await repo.upsert_metadata("AAA-001", studio="商")
    assert meta.id is not None
    take_orphan_sweep_request()
    await request_on_groups([])
    assert not take_orphan_sweep_request()
    await request_on_groups([1])
    assert take_orphan_sweep_request()
    assert await repo.delete_metadata(meta.id)
    assert take_orphan_sweep_request()


@pytest.mark.asyncio(loop_scope="function")
async def test_hand_typed_ids_count_as_touched(repo: Repository, tmp_path: Path) -> None:
    await _add(repo, Actor(id=7, name="手填人"))
    await _add(repo, ActorCorrection(batch_id="b", actor_id=7, kind="manual_id", target="javdb"))

    assert await _sweep(repo, tmp_path, _Clock()).tick() == 0
    assert await _names(repo, Actor) == {"手填人"}


async def _record(repo: Repository) -> int:
    [record] = (await repo.list_undo_records(kind="orphan_cleanup"))[0]
    assert record.id is not None and record.origin == "system"
    return record.id


@pytest.mark.asyncio(loop_scope="function")
async def test_cascaded_rows_are_recorded_and_restore_stays(fk_repo: Repository, tmp_path: Path) -> None:
    repo = fk_repo  # 连带删除要开外键 (与生产一致)
    await _add(repo, Actor(id=8, name="空人"))
    await _add(repo, ActorCorrection(batch_id="b", actor_id=8, kind="alias", target="旧名"))
    assert await _sweep(repo, tmp_path, _Clock()).tick() == 1

    result = await repo.restore_undo(await _record(repo))

    assert result is not None and not result.missing
    async with repo._session() as session:
        assert [c.target for c in (await session.exec(select(ActorCorrection))).all()] == ["旧名"]
    request_orphan_sweep()
    assert await _sweep(repo, tmp_path, _Clock()).tick() == 0
    assert await _names(repo, Actor) == {"空人"}


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_writes_linked_rows_whose_ids_were_reused(fk_repo: Repository, tmp_path: Path) -> None:
    repo = fk_repo  # 连带删除要开外键 (与生产一致)
    await _add(repo, Actor(id=8, name="空人"))
    await _add(
        repo,
        ActorAlias(actor_id=8, name="旧名"),
        ActorCorrection(batch_id="b", actor_id=8, kind="alias", target="旧名"),
    )
    assert await _sweep(repo, tmp_path, _Clock()).tick() == 1
    # 新演员的别名与纠正行占用了刚腾出的行号
    await _add(repo, Actor(id=9, name="新人"))
    await _add(
        repo,
        ActorAlias(actor_id=9, name="新名"),
        ActorCorrection(batch_id="c", actor_id=9, kind="alias", target="新名"),
    )

    result = await repo.restore_undo(await _record(repo))

    assert result is not None and not result.missing
    async with repo._session() as session:
        aliases = (await session.exec(select(ActorAlias))).all()
        notes = (await session.exec(select(ActorCorrection))).all()
    assert sorted((a.actor_id, a.name) for a in aliases) == [(8, "旧名"), (9, "新名")]
    assert sorted((n.actor_id, n.target) for n in notes) == [(8, "旧名"), (9, "新名")]


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_reports_a_name_that_is_back_already(fk_repo: Repository, tmp_path: Path) -> None:
    repo = fk_repo
    await _add(repo, Actor(id=8, name="空人"))
    await _add(repo, ActorAlias(actor_id=8, name="旧名"))
    assert await _sweep(repo, tmp_path, _Clock()).tick() == 1
    await _add(repo, Actor(id=8, name="空人"))

    result = await repo.restore_undo(await _record(repo))

    assert result is not None and result.restored == 0
    assert [m["table"] for m in result.missing] == ["actors", "actor_aliases"]


@pytest.mark.asyncio(loop_scope="function")
async def test_unwritable_archive_rolls_back_and_backs_off(repo: Repository, tmp_path: Path) -> None:
    await _add(repo, Studio(name="空商"))
    (tmp_path / "archive").write_text("占住目录名", encoding="utf-8")
    clock = _Clock()
    sweep = _sweep(repo, tmp_path, clock)

    assert await sweep.tick() == 0
    assert await _names(repo, Studio) == {"空商"}

    (tmp_path / "archive").unlink()
    clock.now = 600.0  # 还没到 1 小时: 不备份也不删
    assert await sweep.tick() == 0
    assert len(list((tmp_path / "backups").glob("*orphan-sweep*.bak"))) == 1
    clock.now = 3600.0
    assert await sweep.tick() == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_backup_wasted_by_a_new_task_waits_an_hour(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(repo, Studio(name="甲"))
    clock = _Clock()
    sweep = _sweep(repo, tmp_path, clock)
    calls: list[int] = []

    async def busy(**_: object) -> None:
        calls.append(1)
        raise OrphanCleanupBusy

    monkeypatch.setattr(repo, "delete_orphan_facets", busy)
    assert await sweep.tick() == 0
    clock.now = 600.0
    assert await sweep.tick() == 0 and len(calls) == 1
    clock.now = 3600.0
    assert await sweep.tick() == 0 and len(calls) == 2


@pytest.mark.parametrize("task_type", [TaskType.REVIEW_REJUDGE, TaskType.COMPILATION_SYNC])
def test_blocking_types(task_type: TaskType) -> None:
    assert task_type in BLOCKING_TYPES
