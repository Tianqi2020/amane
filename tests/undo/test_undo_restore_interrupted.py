"""(fork) 撤销与恢复中途被打断、重刮之后再撤销."""

import asyncio
import contextlib
import importlib
import json
import os
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import SQLModel

from amane.db.models import (
    ActorFieldReview,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    FacetKind,
    MediaFile,
)
from amane.db.repo_types import WriteMode
from amane.db.repository import Repository
from amane.db.undo_models import UndoRecord
from amane.media.discard_data import DeleteStores, delete_discarded_data, discard_film_resources
from amane.undo import RestoreBlocked, read_archive, undo_dir
from amane.undo.store import write_archive

pytestmark = pytest.mark.asyncio(loop_scope="function")

R = importlib.import_module("amane.undo.restore")


async def _sql(repo: Repository, sql: str, **params: object) -> list[tuple]:
    from tests.undo.test_undo_restore_partial import _sql as run

    return await run(repo, sql, **params)


async def _records(repo: Repository) -> list[UndoRecord]:
    """新的在前."""
    records, _ = await repo.list_undo_records(limit=200)
    return records


async def _restore(repo: Repository, record: UndoRecord):
    result = await repo.restore_undo(record.id or 0)
    assert result is not None
    return result


async def _snapshot(repo: Repository) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for table in SQLModel.metadata.sorted_tables:
        if table.name in ("undo_records", "tasks", "task_groups", "facet_rule_changes", "actor_name_index"):
            continue
        if table.name.startswith("_"):  # 别的用例登记的试验表, 库里没有
            continue
        columns = [c.name for c in table.columns if c.name not in ("updated_at", "next_run")]
        if table.name in ("actor_aliases", "comments"):
            columns.remove("id")
        rows = await _sql(repo, f'select {", ".join(f'"{c}"' for c in columns)} from "{table.name}"')
        out[table.name] = sorted(json.dumps(r, default=str) for r in rows)
    return out


async def _aliases(repo: Repository, name: str) -> list[str]:
    sql = "select l.name from actor_aliases l join actors a on a.id = l.actor_id where a.name = :n order by l.position"
    return [r[0] for r in await _sql(repo, sql, n=name)]


@pytest.mark.parametrize(
    "edited",
    [["甲1", "甲2", "甲3"], ["甲2", "甲3"], ["甲1"], ["甲2", "甲1"], []],
    ids=["加", "换", "删", "倒序", "清空"],
)
async def test_alias_edit_is_undone_in_one_click(repo: Repository, edited: list[str]) -> None:
    await repo.upsert_metadata("TST-001", actors=["甲", "乙"])
    ids = dict(await _sql(repo, "select name, id from actors"))
    await repo.update_actor(ids["甲"], mode=WriteMode.MANUAL, aliases=["甲1", "甲2"])
    await repo.update_actor(ids["乙"], mode=WriteMode.MANUAL, aliases=["乙1"])  # 别名编号比甲的大
    before = await _snapshot(repo)
    await repo.update_actor(ids["甲"], mode=WriteMode.MANUAL, aliases=edited)
    after = await _snapshot(repo)
    record = (await _records(repo))[0]

    result = await _restore(repo, record)

    assert not result.missing and not result.skipped
    assert await _aliases(repo, "甲") == ["甲1", "甲2"]
    assert await _aliases(repo, "乙") == ["乙1"]
    assert await _snapshot(repo) == before
    assert (await _restore(repo, record)).already
    assert await _aliases(repo, "甲") == ["甲1", "甲2"]
    # 撤回恢复, 再恢复
    undo = (await _records(repo))[0]
    await _restore(repo, undo)
    assert await _snapshot(repo) == after
    await _restore(repo, (await _records(repo))[0])
    assert await _snapshot(repo) == before


class _Boom(Exception):
    pass


def _arm(monkeypatch: pytest.MonkeyPatch, n: int) -> list[int]:
    seen = [0]

    def wrap(real):
        async def call(*args, **kwargs):
            seen[0] += 1
            if seen[0] == n:
                raise _Boom
            return await real(*args, **kwargs)

        return call

    for name in ("insert_row", "update_row", "delete_row", "delete_rows"):
        monkeypatch.setattr(R, name, wrap(getattr(R, name)))
    return seen


@pytest.mark.parametrize("edited", [["甲2", "甲3"], ["甲2", "甲1"], ["甲1", "甲2", "甲3"]], ids=["换", "倒序", "加"])
async def test_alias_restore_resumes_after_any_interruption(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, edited: list[str]
) -> None:
    monkeypatch.setattr(R, "HOLD_SECONDS", 0)
    monkeypatch.setattr(R, "YIELD_SECONDS", 0)
    await repo.upsert_metadata("TST-001", actors=["甲", "乙"])
    ids = dict(await _sql(repo, "select name, id from actors"))
    await repo.update_actor(ids["甲"], mode=WriteMode.MANUAL, aliases=["甲1", "甲2"])
    await repo.update_actor(ids["乙"], mode=WriteMode.MANUAL, aliases=["乙1"])
    before = await _snapshot(repo)
    for n in range(1, 30):
        await repo.update_actor(ids["甲"], mode=WriteMode.MANUAL, aliases=edited)
        record = (await _records(repo))[0]
        with monkeypatch.context() as patch:
            seen = _arm(patch, n)
            with contextlib.suppress(_Boom):
                await _restore(repo, record)
        interrupted = seen[0] >= n
        if interrupted:
            await _restore(repo, record)
        assert await _snapshot(repo) == before, n
        assert (await _restore(repo, record)).already, n
        if not interrupted:
            break


async def test_adopted_source_can_be_returned_after_a_rescrape(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", actors=["甲"])
    [(actor,)] = await _sql(repo, "select id from actors")
    await _sql(
        repo,
        "insert into actor_identity_records (actor_id, site, evidence, status, common_films, listed_films, reason,"
        " detail, assessed_at) values (:a, 's', 'none', 'held', 0, 0, '旧', '{\"page\": 1}', '2026-01-01')",
        a=actor,
    )
    async with repo._session() as session:
        review = ActorFieldReview(
            actor_id=actor,
            field="source:s",
            kind=ActorFieldReviewKind.UNVERIFIED,
            status=ActorFieldReviewStatus.PENDING,
            candidates={"甲": ["s"]},
            reason="r",
        )
        session.add(review)
        await session.commit()
        await session.refresh(review)
    assert await repo.adopt_actor_source(review.id or 0) is not None
    record = (await _records(repo))[0]
    # 之后的演员刮削重写了身份判定
    await _sql(repo, "update actor_identity_records set detail = '{\"page\": 2, \"adopted\": true}', reason = '重判'")

    await _restore(repo, record)

    [(detail,)] = await _sql(repo, "select detail from actor_identity_records")
    assert json.loads(detail) == {"page": 2}
    assert (await _sql(repo, "select status from actor_field_reviews")) == [("PENDING",)]


async def _library(repo: Repository, count: int) -> int:
    library = await repo.create_library(name="库", path="/lib")
    film = await repo.upsert_metadata("TST-001", studio="片商", actors=["甲"], tags=["A"])
    async with repo._session() as session:
        for i in range(count):
            session.add(
                MediaFile(
                    path=f"/lib/{i}.mp4", path_key=f"/lib/{i}.mp4", library_id=library.id or 0, metadata_id=film.id
                )
            )
        await session.commit()
    return library.id or 0


@pytest.mark.parametrize("stage", ["恢复", "撤回恢复"])
async def test_interrupted_at_every_write_the_partial_record_can_be_undone(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    monkeypatch.setattr(R, "HOLD_SECONDS", 0)
    monkeypatch.setattr(R, "YIELD_SECONDS", 0)
    library = await _library(repo, 3)
    full = await _snapshot(repo)
    await repo.delete_library(library)
    gone = await _snapshot(repo)
    record = (await _records(repo))[0]
    if stage == "撤回恢复":
        await _restore(repo, record)
        record = (await _records(repo))[0]
    wanted, start = (gone, full) if stage == "撤回恢复" else (full, gone)
    for n in range(1, 50):
        with monkeypatch.context() as patch:
            _arm(patch, n)
            try:
                await _restore(repo, record)
                break
            except _Boom:
                pass
        partial = (await _records(repo))[0]
        if partial.id != record.id:
            await _restore(repo, partial)  # 撤回中断了一半的那次
        assert await _snapshot(repo) == start, n
        await _sql(repo, "update undo_records set restored_at = null, restored_note = null where id = :i", i=record.id)
    else:
        pytest.fail("中断点没走完")
    assert await _snapshot(repo) == wanted


async def test_half_written_archive_is_still_restorable(repo: Repository) -> None:
    """以前留下的半成品: 删除那一步没提交, 留档里只有前像没有 ``after``."""
    film = await repo.upsert_metadata("TST-001")
    await repo.create_comment(film.id or 0, "留着的")
    await repo.create_comment(film.id or 0, "要删的")
    await repo.delete_comment(2)
    record = (await _records(repo))[0]
    async with repo._session() as session:
        directory = undo_dir(session)
    body = read_archive(directory, record.file)
    [(row,)] = await _sql(
        repo,
        "select json_object('id', id, 'metadata_id', metadata_id, 'body', body,"
        " 'created_at', created_at, 'updated_at', updated_at) from comments",
    )
    body["entries"].append({"t": "comments", "before": json.loads(row), "root": False})
    write_archive(directory, record.file, body)

    await _restore(repo, record)

    assert sorted(await _sql(repo, "select body from comments")) == [("留着的",), ("要删的",)]


async def test_undoing_a_restore_writes_the_archive_once(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    library = await _library(repo, 60)
    await repo.delete_library(library)
    await _restore(repo, (await _records(repo))[0])
    undo = (await _records(repo))[0]
    capture = importlib.import_module("amane.undo.capture")
    calls: list[str] = []
    real = capture.write_archive
    monkeypatch.setattr(capture, "write_archive", lambda *a: calls.append(a[1]) or real(*a))

    await _restore(repo, undo)

    assert len(calls) == 1
    assert await _sql(repo, "select count(*) from media_files") == [(0,)]


@pytest.mark.parametrize(
    ("kind", "table"),
    [(FacetKind.STUDIO, "studios"), (FacetKind.PUBLISHER, "publishers"), (FacetKind.SERIES, "series")],
)
async def test_undoing_a_restore_keeps_a_name_still_in_use(repo: Repository, kind: FacetKind, table: str) -> None:
    field = {"studios": "studio", "publishers": "publisher", "series": "series"}[table]
    await repo.upsert_metadata("TST-001", **dict[str, Any]({field: "名"}))
    [(facet,)] = await _sql(repo, f'select id from "{table}"')
    await repo.batch_delete_facets(kind, [facet])
    await _restore(repo, (await _records(repo))[0])
    undo = (await _records(repo))[0]
    await repo.upsert_metadata("TST-002", **dict[str, Any]({field: "名"}))

    await _restore(repo, undo)

    assert await _sql(repo, f'select name from "{table}"') == [("名",)]
    assert await _sql(repo, f"select {field} from metadata where number = 'TST-002'") == [("名",)]


async def test_unused_name_is_still_removed_when_undoing_a_restore(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", studio="名")
    [(facet,)] = await _sql(repo, "select id from studios")
    await repo.batch_delete_facets(FacetKind.STUDIO, [facet])
    await _restore(repo, (await _records(repo))[0])

    await _restore(repo, (await _records(repo))[0])

    assert await _sql(repo, "select name from studios") == []
    assert await _sql(repo, "select studio from metadata") == [(None,)]


@pytest.mark.parametrize("kind", [FacetKind.TAG, FacetKind.ACTOR])
async def test_chained_merges_must_be_undone_newest_first(repo: Repository, kind: FacetKind) -> None:
    field, table = ("tags", "tags") if kind == FacetKind.TAG else ("actors", "actors")
    for i, name in enumerate(["甲", "乙", "丙"]):
        await repo.upsert_metadata(f"TST-00{i}", **dict[str, Any]({field: [name]}))
    ids = dict(await _sql(repo, f'select name, id from "{table}"'))
    before = await _sql(repo, f"select number, {field} from metadata order by number")
    await repo.merge_facets_change(kind, ids["乙"], [ids["甲"]])
    first = (await _records(repo))[0]
    await repo.merge_facets_change(kind, ids["丙"], [ids["乙"]])
    second = (await _records(repo))[0]

    with pytest.raises(RestoreBlocked, match="丙"):
        await repo.restore_undo(first.id or 0)
    await _restore(repo, second)
    await _restore(repo, first)

    assert await _sql(repo, f"select number, {field} from metadata order by number") == before


async def test_discard_keeps_files_it_cannot_move(tmp_path, repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.db import raw_archive
    from amane.lineage.store import LineageStore
    from amane.media import ResourceStore
    from amane.sources.pages import RawPageStore
    from amane.sources.store import SourcesStore
    from amane.undo import discard
    from tests.media.test_discard_data import COVER, _gone, _put

    store = ResourceStore(engine=repo._engine, base_dir=tmp_path / "resources")
    lineage = LineageStore(tmp_path / "lineage.db")
    sources = SourcesStore(tmp_path / "sources.db", RawPageStore(tmp_path / "pages.db"))
    raw_archive.set_archive_dir(tmp_path / "archive")
    try:
        meta = await _gone(repo)
        await _put(store, COVER, b"cover")
        await discard_film_resources(repo, store, meta)
        row = await store.get_by_url(COVER)
        assert row is not None
        cached = store.full_path(row)

        def busy(*_args: object) -> None:
            raise PermissionError("busy")

        monkeypatch.setattr(discard, "shutil", SimpleNamespace(move=busy, rmtree=shutil.rmtree))
        report = await delete_discarded_data(repo, store, DeleteStores(lineage, sources), metadata_id=meta.id)

        assert report.resource_failures == 1
        assert cached.read_bytes() == b"cover" and await store.get_by_url(COVER) is not None
    finally:
        raw_archive.set_archive_dir(None)
        await lineage.close()
        await sources.close()


async def test_rows_that_were_never_deleted_count_as_already_there(repo: Repository) -> None:
    """断电正好落在「留档已写、事务没提交」之间: 编号和入库时间都相同的行还在, 不算冲突, 评论也不写第二份."""
    film = await repo.upsert_metadata("TST-001", actors=["甲"])
    await repo.create_comment(film.id or 0, "一直在的")
    await repo.create_comment(film.id or 0, "真删了的")
    await repo.delete_comment(2)
    record = (await _records(repo))[0]
    async with repo._session() as session:
        directory = undo_dir(session)
    body = read_archive(directory, record.file)
    for table in ("metadata", "actors", "comments"):
        columns = [c.name for c in SQLModel.metadata.tables[table].columns]
        pairs = ", ".join(f"'{c}', \"{c}\"" for c in columns)
        [(row,)] = await _sql(repo, f'select json_object({pairs}) from "{table}" order by id limit 1')
        body["entries"].append({"t": table, "before": json.loads(row), "after": None, "root": False})
    write_archive(directory, record.file, body)

    result = await _restore(repo, record)

    assert not result.missing
    assert sorted(await _sql(repo, "select body from comments")) == [("一直在的",), ("真删了的",)]
    assert await _sql(repo, "select count(*) from metadata") == [(1,)]
    assert await _sql(repo, "select count(*) from metadata_actors") == [(1,)]


@pytest.mark.parametrize("new_size", [3, 4], ids=["另一个文件", "同一个大小"])
async def test_a_different_file_at_the_old_place_is_not_reported_restored(
    repo: Repository, tmp_path, new_size: int
) -> None:
    library = await repo.create_library(name="库", path=str(tmp_path))
    video = tmp_path / "a.mp4"
    async with repo._session() as session:
        media = MediaFile(path=str(video), path_key=str(video), library_id=library.id or 0, size=4)
        session.add(media)
        await session.commit()
        await session.refresh(media)
    stored = tmp_path / "recycle" / "a.mp4"  # 回收目录里的已经被清掉
    await repo.delete_media_file(media.id or 0, moved=[(video, stored)])
    video.write_bytes(b"x" * new_size)
    record = (await _records(repo))[0]

    result = await _restore(repo, record)

    restored = await _sql(repo, "select count(*) from media_files")
    again = await _records(repo)
    if new_size == 4:
        assert not result.missing and restored == [(1,)]
    else:
        assert restored == [(0,)] and "另一个文件" in result.missing[0]["reason"]
        assert next(r for r in again if r.id == record.id).restored_at is None


@pytest.mark.parametrize("taken", [1, 2, 3])
async def test_rows_written_together_all_come_back_when_their_ids_are_partly_taken(
    repo: Repository, taken: int
) -> None:
    """同一时刻写入的几行: 换了新编号的前一行落在后一行的旧编号上, 不能当成后一行「已经在」."""
    film = await repo.upsert_metadata("TST-001")
    add = (
        "insert into costar_records (metadata_id, name, status, sources, groups, written, reason, created_at, updated_at)"
        " values (:m, :n, 'PENDING', '[]', '[]', '{}', '', '2026-01-01 00:00:00.000000', '2026-01-01 00:00:00.000000')"
    )
    for n in range(4):
        await _sql(repo, add, m=film.id, n=f"共演{n}")
    await repo.delete_metadata(film.id or 0)
    record = (await _records(repo))[0]
    other = await repo.upsert_metadata("TST-002")
    for n in range(taken):
        await _sql(repo, add, m=other.id, n=f"别人{n}")

    result = await _restore(repo, record)

    assert not result.missing
    sql = "select c.name from costar_records c join metadata m on m.id = c.metadata_id where m.number = 'TST-001'"
    assert sorted(await _sql(repo, sql)) == [(f"共演{n}",) for n in range(4)]


async def _deleted_file(repo: Repository, tmp_path, *, recorded: int):
    library = await repo.create_library(name="库", path=str(tmp_path))
    film = await repo.upsert_metadata("TST-001")
    video = tmp_path / "a.mp4"
    async with repo._session() as session:
        media = MediaFile(
            path=str(video), path_key=str(video), library_id=library.id or 0, metadata_id=film.id, size=recorded
        )
        session.add(media)
        await session.commit()
        await session.refresh(media)
    stored = tmp_path / "recycle" / "a.mp4"
    stored.parent.mkdir()
    stored.write_bytes(b"x" * 4)
    await repo.delete_media_file(media.id or 0, moved=[(video, stored)])
    return library, film, video, (await _records(repo))[0]


async def test_clicking_again_after_the_file_was_moved_back_and_the_power_failed(
    repo: Repository, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """库里记的大小本来就旧了: 上次自己搬回原位的文件, 再点时不比大小."""
    *_, record = await _deleted_file(repo, tmp_path, recorded=9)
    with monkeypatch.context() as patch:
        _arm(patch, 1)
        with pytest.raises(_Boom):
            await _restore(repo, record)
    assert (tmp_path / "a.mp4").is_file()

    result = await _restore(repo, record)

    assert not result.missing
    assert await _sql(repo, "select count(*) from media_files") == [(1,)]


async def test_a_better_copy_already_scanned_at_the_old_place_gets_its_film_back(repo: Repository, tmp_path) -> None:
    library, film, video, record = await _deleted_file(repo, tmp_path, recorded=4)
    (tmp_path / "recycle" / "a.mp4").unlink()
    video.write_bytes(b"x" * 8)
    async with repo._session() as session:
        session.add(MediaFile(path=str(video), path_key=str(video), library_id=library.id or 0, size=8))
        await session.commit()

    result = await _restore(repo, record)

    assert not result.missing
    assert await _sql(repo, "select metadata_id, size from media_files") == [(film.id, 8)]


async def test_restore_looks_at_files_off_the_event_loop(
    repo: Repository, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复看新 4: 盘断线时探测文件要等很久, 不能在事件循环里做."""
    *_, video, record = await _deleted_file(repo, tmp_path, recorded=4)
    stored = tmp_path / "recycle" / "a.mp4"
    stored.unlink()  # 原件已清掉, 原位另有一份: 三处探测都走到
    video.write_bytes(b"x" * 4)
    watched = {str(video), str(stored)}
    loop_thread = threading.get_ident()
    on_loop: list[str] = []
    real_lexists, real_stat = os.path.lexists, Path.stat

    def note(path: object) -> None:
        if str(path) in watched and threading.get_ident() == loop_thread:
            on_loop.append(str(path))

    def lexists(path: Any) -> bool:
        note(path)
        return real_lexists(path)

    def stat(path: Path, **kwargs: Any) -> os.stat_result:
        note(path)
        return real_stat(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "lexists", lexists)
        patch.setattr(Path, "stat", stat)
        result = await _restore(repo, record)

    assert not result.missing
    assert not on_loop


@pytest.mark.parametrize("probe", ["_probe_moves", "move_back", "why_absent"])
async def test_a_hung_drive_does_not_block_other_writes(
    repo: Repository, tmp_path, monkeypatch: pytest.MonkeyPatch, probe: str
) -> None:
    """(fork, Q421) 恢复时看 / 搬文件卡住 (网络盘没响应), 别的写入照常进行."""
    *_, video, record = await _deleted_file(repo, tmp_path, recorded=4)
    loop = asyncio.get_running_loop()
    hung, release = asyncio.Event(), threading.Event()
    real = getattr(R, probe)

    def slow(*args: Any) -> Any:
        loop.call_soon_threadsafe(hung.set)
        release.wait(30)
        return real(*args)

    monkeypatch.setattr(R, probe, slow)
    restoring = asyncio.create_task(_restore(repo, record))
    try:
        await asyncio.wait_for(hung.wait(), 10)
        await asyncio.wait_for(repo.upsert_metadata("TST-002"), 10)
        assert not restoring.done()
    finally:
        release.set()
    result = await restoring

    assert not result.missing
    assert video.is_file()
    assert await _sql(repo, "select count(*) from media_files") == [(1,)]


@pytest.mark.parametrize("bound_elsewhere", [False, True])
async def test_a_scan_between_the_move_and_the_write(
    repo: Repository, tmp_path, monkeypatch: pytest.MonkeyPatch, bound_elsewhere: bool
) -> None:
    """(fork, Q421) 文件已搬回、库行还没写时扫描登记了同一路径: 没绑片的绑回原片, 绑了别的片的保留现状."""
    library, film, video, record = await _deleted_file(repo, tmp_path, recorded=4)
    other = await repo.upsert_metadata("TST-002")
    undo_repo = importlib.import_module("amane.db.repos.undo")
    real = undo_repo.return_files

    async def then_scan(*args: Any) -> Any:
        files = await real(*args)
        async with repo._session() as session:
            session.add(
                MediaFile(
                    path=str(video),
                    path_key=str(video),
                    library_id=library.id or 0,
                    metadata_id=other.id if bound_elsewhere else None,
                    size=4,
                )
            )
            await session.commit()
        return files

    monkeypatch.setattr(undo_repo, "return_files", then_scan)
    result = await _restore(repo, record)

    wanted = other.id if bound_elsewhere else film.id
    assert await _sql(repo, "select metadata_id from media_files") == [(wanted,)]
    assert bool(result.skipped) is bound_elsewhere
    original = next(r for r in await _records(repo) if r.id == record.id)  # 放回会另记一条, 新的排在前
    assert (original.restored_at is None) is bound_elsewhere


async def test_two_clicks_at_once_move_the_file_once(repo: Repository, tmp_path) -> None:
    *_, video, record = await _deleted_file(repo, tmp_path, recorded=4)
    results = await asyncio.gather(_restore(repo, record), _restore(repo, record))
    assert sorted(r.already for r in results) == [False, True]
    assert video.is_file()
    assert await _sql(repo, "select count(*) from media_files") == [(1,)]


async def test_clicking_again_after_the_write_failed(
    repo: Repository, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    *_, video, record = await _deleted_file(repo, tmp_path, recorded=4)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise _Boom

    with monkeypatch.context() as patch:
        patch.setattr(importlib.import_module("amane.db.repos.undo"), "restore", boom)
        with pytest.raises(_Boom):
            await _restore(repo, record)
    assert video.is_file()
    assert await _sql(repo, "select count(*) from media_files") == [(0,)]

    result = await _restore(repo, record)

    assert not result.missing
    assert await _sql(repo, "select count(*) from media_files") == [(1,)]


async def test_an_archive_briefly_unreadable_says_so(
    repo: Repository, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    *_, video, record = await _deleted_file(repo, tmp_path, recorded=4)

    def locked(*_args: object) -> object:
        raise PermissionError("locked")

    with monkeypatch.context() as patch:
        patch.setattr(R, "read_archive", locked)
        with pytest.raises(RestoreBlocked, match="暂时读不了"):
            await _restore(repo, record)
    assert not video.exists()
    await _restore(repo, record)
    assert video.is_file()
