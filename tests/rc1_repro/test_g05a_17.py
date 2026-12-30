"""RC1 G05a-17: 整理只带类别, 执行时重算清单, 不核用户看到的预览.

前提: 用户开着整理清单页看预览; 点「执行」之前索引变了 (另一次盘点做完, 或别处改了来源规则).
界面发出的请求体只有 ``kinds`` / ``until_done`` (web/src/components/cloud115/plan-tab.tsx), 处理器拿最新索引重算.
断言: 执行删掉的只能是用户预览里列出的文件.
"""

from pathlib import Path

import pytest

from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.session_store import save_session
from amane.config.manager import Cloud115Config, Cloud115FolderRule
from amane.db.repository import Repository
from amane.handlers.cloud115 import current_plan
from amane.handlers.models import Cloud115ApplyPayload, Cloud115ScanPayload
from tests.cloud115.test_handlers import SESSION, _drive, _handlers

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_apply_deletes_only_what_the_preview_showed(repo: Repository, tmp_path: Path) -> None:
    cfg = Cloud115Config(
        include_paths=["/下载"],
        trusted_paths=["/下载"],
        folder_rules=[Cloud115FolderRule(path="/下载", version="DMM")],
        junk_keyword_max_mb=0,
        archive_mode="move",
    )
    fake = _drive()
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake)
    assert (await scan.handle(Cloud115ScanPayload())).success
    preview = await current_plan(repo, cfg, await repo.cloud115_library_films())
    shown = {step.file.path.rsplit("/", 1)[-1] for step in preview.deletes if not step.kept}
    assert shown == {"最新地址.url"}

    # 预览之后、点执行之前: 又盘点了一次, 多出一个会被判成垃圾的文件
    fake.add("/下载/SSIS-002/SSIS-002.mp4", size=11, sha1="B" * 40)
    fake.add("/下载/SSIS-002/发布页.url", size=1)
    assert (await scan.handle(Cloud115ScanPayload())).success

    await apply.handle(Cloud115ApplyPayload(archive_mode="move", kinds=[Cloud115PlanKind.JUNK]))

    deleted = {node.name for _, node, _ in fake.recycle}
    assert deleted <= shown, f"删掉了预览里没有的文件: {sorted(deleted - shown)}"
