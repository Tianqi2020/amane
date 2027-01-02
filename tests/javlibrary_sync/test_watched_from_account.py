"""账号同步来的「看过」能「云端→本地」清掉, 来自 Emby 的写明原因 (Q542). 只从差异清单与决定两个入口进."""

from typing import TYPE_CHECKING

import pytest

from amane.config import ForumConfig
from amane.downloads.service import DownloadService
from amane.javlibrary_sync.diffs import DiffAction, DiffCategory
from amane.javlibrary_sync.review import decide, review

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_an_account_only_watched_mark_is_cleared_and_an_emby_one_says_why(repo: Repository) -> None:
    """(Q542) 只来自 JavLibrary 的本地看过可清; 来自 Emby 的留着, 清单上带原因."""
    await repo.javlibrary_remote_replace([])
    await repo.watch_marks_set_javlibrary(["SEEN-001"])
    await repo.watch_marks_set_emby({"EMBY-002": None}, {"EMBY-002"})
    notes = {row.number: row.notes for row in (await review(repo)).rows}
    assert "watched_from_emby" in notes["EMBY-002"]
    assert "watched_from_emby" not in notes["SEEN-001"]

    await decide(
        repo,
        DownloadService(repo, ForumConfig),
        DiffAction.TO_LOCAL,
        items=[("SEEN-001", DiffCategory.WATCHED_LOCAL_ONLY)],
    )

    assert [mark.number for mark in await repo.watch_marks()] == ["EMBY-002"]
