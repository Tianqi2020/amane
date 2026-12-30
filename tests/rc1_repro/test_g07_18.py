"""RC1 G07-18: 115 复制做成了但应答丢了, 目标里一时列不到, 会重发出一份「名字(1)」.

前提: ``copy`` 的应答丢失 (``Unreachable``), 新文件 30 秒后才列得出 (115 要多久没实测; 代码自己在收尾核对时按 1 分钟等,
见 tests/cloud115/test_resume.py 的 60 秒). 断言: 目标文件夹里只有一份复制品.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.cloud115.api import Page, Unreachable
from amane.cloud115.apply import Applier
from amane.cloud115.classify import Classifier
from amane.cloud115.scope import Scope
from amane.config.manager import Cloud115Config
from tests.cloud115.fake import FakeCloud115, file_row

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

SHOWS_AFTER_S = 30.0


class LostAnswer(FakeCloud115):
    clock = 0.0
    hidden_until = 0.0
    hidden: set[str]
    lost = True

    async def copy(self, file_id: str, to_dir_id: str) -> None:
        before = set(self.nodes)
        await super().copy(file_id, to_dir_id)
        if self.lost:
            self.lost = False
            self.hidden = set(self.nodes) - before
            self.hidden_until = self.clock + SHOWS_AFTER_S
            raise Unreachable("应答没回来")

    async def list_page(self, dir_id: str, offset: int, limit: int) -> Page:
        page = await super().list_page(dir_id, offset, limit)
        if self.clock >= self.hidden_until:
            return page
        entries = [e for e in page.entries if e.id not in self.hidden]
        return Page(entries=entries, total=page.total - (len(page.entries) - len(entries)), trail=page.trail)


async def test_a_copy_whose_answer_was_lost_is_not_sent_twice(repo: Repository) -> None:
    fake = LostAnswer()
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

    copies = [n.name for n in fake.nodes.values() if n.parent_id == target]
    assert len(copies) == 1, f"目标里多出一份: {copies} (发了 {fake.calls.count('copy')} 次复制)"
