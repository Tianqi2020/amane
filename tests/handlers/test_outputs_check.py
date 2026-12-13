"""OUTPUTS_CHECK 任务: 对清单里的当前行逐个看磁盘, 只读, 按状态汇总, 明细落进清单库."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.handlers import OutputsCheckHandler, OutputsCheckPayload
from amane.handlers.outputs_check import PROBLEM_DETAIL_LIMIT
from amane.library import fsops
from amane.library.outputs import OutputKind, OutputQuery, OutputsStore, output_owner, set_outputs

if TYPE_CHECKING:
    from collections.abc import Iterator

    from amane.db.repository import Repository


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OutputsStore]:
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    created.version_source = lambda: "test-version"
    previous = set_outputs(created)
    yield created
    set_outputs(previous)
    created.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_check_task_reports_each_situation_and_changes_nothing(
    store: OutputsStore, repo: Repository, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    folder = root / "X-1"
    folder.mkdir(parents=True)
    nfo, poster, fanart, thumb = (folder / n for n in ("X-1.nfo", "poster.jpg", "fanart.jpg", "thumb.jpg"))
    with output_owner(metadata_id=3, number="X-1"):
        fsops.create(nfo, lambda: nfo.write_text("<movie><title>A</title></movie>"), library_root=root)
        for image in (poster, fanart, thumb):
            fsops.create(image, lambda image=image: image.write_bytes(b"img" + image.name.encode()), library_root=root)
    nfo.write_text("<movie><title>B</title></movie>")  # 被改了
    poster.unlink()  # 丢了
    target = folder / "other.bin"
    target.write_bytes(b"1")
    fanart.unlink()
    fanart.mkdir()  # 被换成别的东西 (文件变成了目录)
    snapshot = {p: p.stat().st_mtime_ns for p in (nfo, thumb, target)}

    done = await OutputsCheckHandler(repo).handle(OutputsCheckPayload(max_per_second=200))
    assert done.success and done.result is not None
    result = done.result
    assert (result.scanned, result.ok, result.missing, result.modified, result.replaced) == (4, 1, 1, 1, 1)
    by_name = {p.path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]: p for p in result.problems}
    assert by_name["X-1.nfo"].status == "modified" and "<title>B</title>" in (by_name["X-1.nfo"].detail or "")
    assert by_name["poster.jpg"].status == "missing" and by_name["fanart.jpg"].status == "replaced"
    assert result.by_kind["nfo"] == {"modified": 1} and result.unrecorded == 0
    assert {p: p.stat().st_mtime_ns for p in snapshot} == snapshot  # 核对不改任何文件

    rows, total = store.list_rows(OutputQuery(check_status="problem", metadata_id=3))
    assert total == 3 and {r["check_status"] for r in rows} == {"modified", "missing", "replaced"}
    assert all(r["check_task_id"] is None or isinstance(r["check_task_id"], int) for r in rows)

    # 只核对某一类 / 某部片
    only_nfo = await OutputsCheckHandler(repo).handle(OutputsCheckPayload(kind=OutputKind.NFO.value))
    assert only_nfo.result is not None and only_nfo.result.scanned == 1
    other_film = await OutputsCheckHandler(repo).handle(OutputsCheckPayload(metadata_id=999))
    assert other_film.result is not None and other_film.result.scanned == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_check_task_fails_cleanly_when_manifest_disabled(repo: Repository) -> None:
    previous = set_outputs(OutputsStore(None))
    try:
        done = await OutputsCheckHandler(repo).handle(OutputsCheckPayload())
    finally:
        set_outputs(previous)
    assert not done.success


@pytest.mark.asyncio(loop_scope="function")
async def test_check_task_marks_root_unreachable_when_it_vanishes_midway(
    store: OutputsStore, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """核对跑到一半库根没了 (NAS 掉线): 之后的行记 unreadable、库根列入 unreachable_roots, 一条都不报丢了."""
    import shutil

    root = tmp_path / "lib"
    root.mkdir()
    for i in range(4):
        nfo = root / f"{i}.nfo"
        fsops.create(nfo, lambda nfo=nfo: nfo.write_text("x"), library_root=root)

    import amane.library.outputs_check as check_module

    real = check_module.check_row
    calls = [0]

    def vanishing(row, reachable=None):
        calls[0] += 1
        if calls[0] == 2:
            shutil.rmtree(root)
        return real(row, reachable)

    monkeypatch.setattr(check_module, "check_row", vanishing)
    done = await OutputsCheckHandler(repo).handle(OutputsCheckPayload(max_per_second=200))
    assert done.success and done.result is not None
    result = done.result
    assert result.missing == 0 and (result.ok, result.unreadable) == (1, 3)
    assert result.unreachable_roots == [str(root)]


@pytest.mark.asyncio(loop_scope="function")
async def test_task_result_problem_detail_is_short_but_full_detail_stays_in_manifest(
    store: OutputsStore, repo: Repository, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "a.nfo"
    fsops.create(nfo, lambda: nfo.write_text("\n".join(f"line {i} " + "y" * 150 for i in range(50))), library_root=root)
    nfo.write_text("\n".join(f"changed {i} " + "x" * 150 for i in range(50)))
    done = await OutputsCheckHandler(repo).handle(OutputsCheckPayload(max_per_second=200))
    assert done.result is not None
    (problem,) = done.result.problems
    assert problem.detail is not None and len(problem.detail) <= PROBLEM_DETAIL_LIMIT
    rows, _ = store.list_rows(OutputQuery(check_status="problem"))
    assert rows[0]["check_detail"] is not None and len(rows[0]["check_detail"]) > PROBLEM_DETAIL_LIMIT
