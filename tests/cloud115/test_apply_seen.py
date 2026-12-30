"""执行整理只做提交时看到的项: 看过预览以后索引变了 (又盘点了一次), 多出来的文件不删, 在结果里列出 (G05a-17)."""

from pathlib import Path

import pytest

from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.session_store import save_session
from amane.db.repository import Repository
from amane.handlers.models import Cloud115ScanPayload

from .test_handlers import SESSION, _drive, _handlers, _payload

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_apply_deletes_only_what_the_preview_showed(repo: Repository, tmp_path: Path) -> None:
    fake = _drive()
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake)
    assert (await scan.handle(Cloud115ScanPayload())).success
    payload = await _payload(repo, [Cloud115PlanKind.JUNK])

    # 预览之后、点执行之前: 又盘点了一次, 多出一个会被判成垃圾的文件
    fake.add("/下载/SSIS-002/SSIS-002.mp4", size=11, sha1="B" * 40)
    fake.add("/下载/SSIS-002/发布页.url", size=1)
    assert (await scan.handle(Cloud115ScanPayload())).success

    result = await apply.handle(payload)

    assert [node.name for _, node, _ in fake.recycle] == ["最新地址.url"]
    assert result.success and result.result is not None
    assert (result.result.unseen, result.result.unseen_paths) == (1, ["/下载/SSIS-002/发布页.url"])
