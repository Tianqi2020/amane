"""115 复制做成了但应答丢了、目标里一时列不到时, 不重发出一份「名字(1)」 (G07-18)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.cloud115.api import Page, Unreachable
from amane.cloud115.apply import Applier
from amane.cloud115.classify import Classifier
from amane.cloud115.scope import Scope
from amane.config.manager import Cloud115Config

from .fake import FakeCloud115, file_row

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_SHOWS_AFTER_S = 30.0


class _SlowToList(FakeCloud115):
    """第一次复制做成了, 新文件过一会儿才列得出; ``lost``: 应答没回来, 否则是之后第一次列目录没应答."""

    def __init__(self, *, lost: bool) -> None:
        super().__init__()
        self.lose_copy = lost
        self.clock = 0.0
        self.hidden_until = 0.0
        self.hidden: set[str] = set()
        self.copied = False
        self.fail_listing = False

    async def copy(self, file_id: str, to_dir_id: str) -> None:
        before = set(self.nodes)
        await super().copy(file_id, to_dir_id)
        if not self.copied:
            self.copied = True
            self.hidden = set(self.nodes) - before
            self.hidden_until = self.clock + _SHOWS_AFTER_S
            if self.lose_copy:
                raise Unreachable("应答没回来")
            self.fail_listing = True

    async def list_page(self, dir_id: str, offset: int, limit: int) -> Page:
        if self.fail_listing:
            self.fail_listing = False
            raise Unreachable("应答没回来")
        page = await super().list_page(dir_id, offset, limit)
        if self.clock >= self.hidden_until:
            return page
        entries = [e for e in page.entries if e.id not in self.hidden]
        return Page(entries=entries, total=page.total - (len(page.entries) - len(entries)), trail=page.trail)


@pytest.mark.parametrize("lost", [True, False])
async def test_a_copy_that_was_made_is_not_sent_twice(repo: Repository, lost: bool) -> None:
    fake = _SlowToList(lost=lost)
    source = fake.add("/下载/SSIS-001.mp4", size=10, sha1="A" * 40)
    target = fake.add("/原档/")
    cfg = Cloud115Config(include_paths=["/下载"], archive_root="原档", archive_mode="copy")

    async def sleep(seconds: float) -> None:
        fake.clock += seconds

    applier = Applier(
        fake,
        repo,
        Classifier.from_config(cfg),
        batch=1,
        scan_id=1,
        scope=Scope.from_config(cfg),
        step_limit=None,
        page_size=100,
        sleep=sleep,
        read_only=lambda _path: False,
    )
    await applier._send_copy(file_row(source, "/下载/SSIS-001.mp4", size=10, sha1="A" * 40), target, set())

    assert [n.name for n in fake.nodes.values() if n.parent_id == target] == ["SSIS-001.mp4"]
    assert fake.calls.count("copy") == 1


async def test_a_copy_that_never_reached_115_is_sent_again(repo: Repository) -> None:
    fake = FakeCloud115()
    source = fake.add("/下载/SSIS-001.mp4", size=10, sha1="A" * 40)
    target = fake.add("/原档/")
    fake.fail["copy"] = Unreachable("请求没发到")
    cfg = Cloud115Config(include_paths=["/下载"], archive_root="原档", archive_mode="copy")
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    applier = Applier(
        fake,
        repo,
        Classifier.from_config(cfg),
        batch=1,
        scan_id=1,
        scope=Scope.from_config(cfg),
        step_limit=None,
        page_size=100,
        sleep=sleep,
        read_only=lambda _path: False,
    )
    await applier._send_copy(file_row(source, "/下载/SSIS-001.mp4", size=10, sha1="A" * 40), target, set())

    assert [n.name for n in fake.nodes.values() if n.parent_id == target] == ["SSIS-001.mp4"]
    assert fake.calls.count("copy") == 2 and sum(waited) == 60.0
