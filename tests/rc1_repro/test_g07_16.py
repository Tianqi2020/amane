"""RC1 G07-16: 撤「我想要」连续失败 5 次后没有重试入口.

前提: 用户取消下载, 之后撤想要的单部写入连续 5 次失败 (例如详情页解析不出) -> ``failed``; 账号上我们写的想要还在
(账号快照里 ``wanted`` 为真, 那是当初写成功时记的).
断言: 程序里还有办法把它重新排进撤想要 (JavLibrary 差异页对「账号想要、本地不想要」选「同步到账号」).
"""

from datetime import UTC, datetime

import pytest

from amane.config import ForumConfig
from amane.db.repos.javlibrary_diff import RemoteRow
from amane.db.repository import Repository
from amane.downloads.service import DownloadService
from amane.javlibrary_sync.diffs import DiffAction, DiffCategory
from amane.javlibrary_sync.errors import ItemFailed
from amane.javlibrary_sync.review import decide, review
from amane.javlibrary_sync.want import MAX_ATTEMPTS
from tests.javlibrary_sync.conftest import writes_verified  # noqa: F401
from tests.javlibrary_sync.test_want import Clock, FakeSite, _executor, _pending, _state

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_a_removal_that_failed_five_times_can_still_be_retried(repo: Repository) -> None:
    await _pending(repo, "ABC-001", "pending_remove", status="canceled", jl_video_code="javabc001")
    # 前 4 次已经失败过, 这次是第 5 次
    await repo.download_update("ABC-001", datetime.now(UTC), jl_attempts=MAX_ATTEMPTS - 1, jl_next_at=None)
    # 同步读过账号: 账号上有我们写的想要 (差异页以账号快照为准)
    await repo.javlibrary_remote_replace([RemoteRow("ABC-001", "javabc001", False, False, True)])
    site = FakeSite({"ABC-001": True})
    site.fail_detail = ItemFailed("parse_error")
    await _executor(repo, site, Clock()).run()
    row = await _state(repo, "ABC-001")
    assert row.jl_state == "failed"

    rows = (await review(repo)).rows
    assert ("ABC-001", DiffCategory.WANTED_CLOUD_ONLY) in [(r.number, r.category) for r in rows], rows
    await decide(
        repo,
        DownloadService(repo, ForumConfig),
        DiffAction.TO_CLOUD,
        items=[("ABC-001", DiffCategory.WANTED_CLOUD_ONLY)],
    )
    row = await _state(repo, "ABC-001")
    assert (row.jl_state, row.jl_attempts) == ("pending_remove", 0)
