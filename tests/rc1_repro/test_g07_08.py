"""RC1 G07-08: 已点下载、保存失败, 本次运行的次数计数要加 1. 真的 ForumBrowser (假页面) + 真的执行器."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from amane.forum.gateway import Downloaded
from amane.forum.parse import ResourcePage
from tests.forum.test_browser import RESOURCE_HTML, FakeDownload, FakePage, make_browser, make_hub
from tests.forum.test_executor import FakeGateway, Post, add_manual, make

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Broken(FakeDownload):
    async def save_as(self, path: str) -> None:
        raise OSError(28, "No space left on device")


async def test_a_click_whose_file_cannot_be_saved_is_still_counted(repo: Any, tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": RESOURCE_HTML})
    page.download = _Broken("a.zip", b"")
    hub, _ = make_hub(tmp_path / "profile", page)
    browser = make_browser(hub)

    class Real(FakeGateway):
        async def download(
            self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]
        ) -> Downloaded:
            return await browser.download(resource_id, dest_dir, allow=allow)

    await add_manual(repo, "SSIS-961")
    executor, _ = make(repo, Real({"SSIS-961": [("r1", Post("SSIS-961"))]}), tmp_path)
    try:
        report = await executor.run()
    finally:
        await browser.aclose()

    assert len(page.clicks) == 1 and report.failures == {"download_failed": 1}
    assert report.boards[0].used == 1, f"点了一次下载, 板块已用次数记的是 {report.boards[0].used}"
