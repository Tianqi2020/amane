"""差异与决定 (用户 12-28): 拥有口径、七类差异、各动作的本地效果、忽略与重问."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from amane.cloud115.classify import match_key
from amane.config import ForumConfig
from amane.db.cloud115_models import Cloud115File
from amane.db.discard import DiscardRecord
from amane.db.models import TaskStatus, TaskType
from amane.db.repos import RemoteRow
from amane.db.repos.downloads import JL_NONE, JL_PENDING_ADD, JL_PENDING_REMOVE, JL_PREEXISTING, STATUS_ACTIVE
from amane.downloads.service import DownloadService
from amane.javlibrary_sync.diffs import DiffAction, DiffCategory
from amane.javlibrary_sync.review import AccountWrites, decide, local_state, review, sync_all_writes

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

C = DiffCategory


def _service(repo: Repository) -> DownloadService:
    return DownloadService(repo, ForumConfig)


async def _video(repo: Repository, number: str) -> int:
    meta = await repo.upsert_metadata(number)
    assert meta.id is not None
    await repo.create_media_file(1, path=f"/lib/{number}.mp4", number=number, metadata_id=meta.id)
    return meta.id


async def _cloud_file(repo: Repository, number: str) -> None:
    """115 上的一个视频文件."""
    async with repo._write_session() as session:
        session.add(
            Cloud115File(
                id=number,
                parent_id="0",
                path=f"/{number}.mp4",
                name=f"{number}.mp4",
                is_dir=False,
                category="video",
                match_key=match_key(number),
            )
        )
        await session.commit()


async def _categories(repo: Repository, **kw: bool) -> set[tuple[str, DiffCategory]]:
    return {(row.number, row.category) for row in (await review(repo, **kw)).rows}


async def test_metadata_alone_is_not_owned(repo: Repository) -> None:
    await repo.upsert_metadata("ONLY-001")  # 只有资料
    await _video(repo, "VID-002")
    gone = await repo.upsert_metadata("DSC-003")  # 弃置且 115 上有
    assert gone.id is not None
    await repo.apply_metadata_discard(gone.id, DiscardRecord(reasons=["画质差"], comment="", archives=[]), [])
    await _cloud_file(repo, "DSC-003")
    lost = await repo.upsert_metadata("DSC-004")  # 弃置了但 115 上没有
    assert lost.id is not None
    await repo.apply_metadata_discard(lost.id, DiscardRecord(reasons=["画质差"], comment="", archives=[]), [])

    state = await local_state(repo)

    assert sorted(f.number for f in state.films.values() if f.owned) == ["DSC-003", "VID-002"]


async def test_seven_categories(repo: Repository) -> None:
    await _video(repo, "LOC-001")
    await _video(repo, "BOTH-002")
    await repo.watch_marks_set_javlibrary(["SEEN-003"])
    await _service(repo).add(["WNTL-004"], "wanted")
    await repo.download_update("WNTL-004", datetime.now(UTC), jl_state=JL_NONE)
    await repo.javlibrary_remote_replace(
        [
            RemoteRow("CLOUD-005", owned=True),
            RemoteRow("WATCHED-006", watched=True),
            RemoteRow("WNTC-007", wanted=True),
            RemoteRow("BOTH-002", wanted=True),
        ]
    )

    assert await _categories(repo) == {
        ("LOC-001", C.OWNED_LOCAL_ONLY),
        ("BOTH-002", C.OWNED_LOCAL_ONLY),
        ("BOTH-002", C.WANTED_CLOUD_OWNED),
        ("SEEN-003", C.WATCHED_LOCAL_ONLY),
        ("WNTL-004", C.WANTED_LOCAL_ONLY),
        ("CLOUD-005", C.OWNED_CLOUD_ONLY),
        ("WATCHED-006", C.WATCHED_CLOUD_ONLY),
        ("WNTC-007", C.WANTED_CLOUD_ONLY),
    }


async def test_add_to_local_wanted_keeps_the_cloud_mark_and_prescrapes_once(repo: Repository) -> None:
    await repo.javlibrary_remote_replace([RemoteRow("NEW-001", owned=True)])

    result = await decide(repo, _service(repo), DiffAction.WANT, category=C.OWNED_CLOUD_ONLY)

    assert (result.recorded, result.pending) == (1, 0)
    row = await repo.download_get("NEW-001")
    assert row is not None and row.status == STATUS_ACTIVE and row.jl_state == JL_NONE
    tasks = await repo.find_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.SCRAPE])
    assert len(tasks) == 1 and tasks[0].payload["number"] == "NEW-001" and tasks[0].payload["no_organize"] is True
    assert await _categories(repo) == set()
    await _service(repo).cancel(["NEW-001"])
    await _service(repo).add(["NEW-001"], "wanted")
    assert len(await repo.find_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.SCRAPE])) == 1  # 不重复排


async def test_wanted_actions(repo: Repository) -> None:
    service = _service(repo)
    await repo.javlibrary_remote_replace(
        [RemoteRow("IN-001", wanted=True), RemoteRow("OUT-002", "javout", wanted=True)]
    )

    await decide(repo, service, DiffAction.TO_LOCAL, items=[("IN-001", C.WANTED_CLOUD_ONLY)])
    await decide(repo, service, DiffAction.TO_CLOUD, items=[("OUT-002", C.WANTED_CLOUD_ONLY)])

    added = await repo.download_get("IN-001")
    removal = await repo.download_get("OUT-002")
    assert added is not None and added.status == STATUS_ACTIVE and added.jl_state == JL_PREEXISTING
    assert removal is not None and removal.status != STATUS_ACTIVE and removal.jl_state == JL_PENDING_REMOVE
    assert await _categories(repo) == set()


async def test_local_wanted_to_cloud_or_dropped(repo: Repository) -> None:
    service = _service(repo)
    await repo.javlibrary_remote_replace([])
    await service.add(["UP-001", "DROP-002"], "wanted")
    for number in ("UP-001", "DROP-002"):
        await repo.download_update(number, datetime.now(UTC), jl_state=JL_NONE)

    await decide(repo, service, DiffAction.TO_CLOUD, items=[("UP-001", C.WANTED_LOCAL_ONLY)])
    await decide(repo, service, DiffAction.TO_LOCAL, items=[("DROP-002", C.WANTED_LOCAL_ONLY)])

    up = await repo.download_get("UP-001")
    dropped = await repo.download_get("DROP-002")
    assert up is not None and up.jl_state == JL_PENDING_ADD
    assert dropped is not None and dropped.status != STATUS_ACTIVE and dropped.jl_state != JL_PENDING_REMOVE


async def test_bulk_to_cloud_never_unmarks_owned(repo: Repository) -> None:
    """账号拥有、本地没有的要单独选处理方式 (用户 12-28), 「全部同步到账号」不带上它."""
    await repo.javlibrary_remote_replace([RemoteRow("CLOUD-001", owned=True)])

    result = await decide(repo, _service(repo), DiffAction.TO_CLOUD)

    assert (result.recorded, result.not_applicable) == (0, 1)
    assert await _categories(repo) == {("CLOUD-001", C.OWNED_CLOUD_ONLY)}


async def test_sync_all_preview_matches_what_the_decision_queues(repo: Repository) -> None:
    """确认框的部数: 同一部落在两类里只数一次, 账号的「已拥有」只加不撤."""
    await _video(repo, "HAVE-001")  # 账号想要、本地已拥有: 加拥有 (也在「本地拥有账号没标」里, 只数一次), 撤想要
    await _service(repo).add(["WANT-002"], "manual", jl_override=JL_NONE)  # 本地想要、账号没标
    await repo.javlibrary_remote_replace(
        [
            RemoteRow("HAVE-001", wanted=True),
            RemoteRow("SEEN-003", watched=True),
            RemoteRow("MORE-004", wanted=True),
            RemoteRow("OWN-005", owned=True),
        ]
    )

    writes = sync_all_writes((await review(repo, include_skipped=True)).rows)

    assert writes == AccountWrites(owned_add=1, wanted_add=1, watched_remove=1, wanted_remove=2)


async def test_ignore_is_remembered_until_cleared(repo: Repository) -> None:
    await repo.javlibrary_remote_replace([RemoteRow("SEEN-001", watched=True)])
    await decide(repo, _service(repo), DiffAction.IGNORE)
    assert await _categories(repo) == set()
    assert await _categories(repo, include_skipped=True) == {("SEEN-001", C.WATCHED_CLOUD_ONLY)}

    await repo.javlibrary_decisions_delete([d.id for d in await repo.javlibrary_decisions()])

    assert await _categories(repo) == {("SEEN-001", C.WATCHED_CLOUD_ONLY)}


async def test_watched_to_local_records_the_account_as_source(repo: Repository) -> None:
    await repo.javlibrary_remote_replace([RemoteRow("SEEN-001", watched=True)])

    await decide(repo, _service(repo), DiffAction.TO_LOCAL)

    [mark] = await repo.watch_marks()
    assert mark.number == "SEEN-001" and mark.javlibrary_at is not None and not mark.from_emby
    assert await _categories(repo) == set()
