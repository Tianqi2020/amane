"""执行整理只做提交时看到的项: 看过预览以后索引变了 (又盘点了一次), 多出来的文件不删, 在结果里列出 (G05a-17)."""

from pathlib import Path

import pytest

from amane.cloud115.api import LoginLost
from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.session_store import save_session
from amane.db.repository import Repository
from amane.handlers.models import Cloud115ScanPayload

from .fake import FakeCloud115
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


async def test_a_file_moved_or_added_after_the_preview_is_not_moved(repo: Repository, tmp_path: Path) -> None:
    fake = _drive()
    video = next(node for node in fake.nodes.values() if node.name == "SSIS-001.mp4")
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake)
    assert (await scan.handle(Cloud115ScanPayload())).success
    payload = await _payload(repo, [Cloud115PlanKind.ORGANIZE_OTHER])

    # 看过以后: 原来那个挪到了别的文件夹 (算出来的目标不变), 又多了一部
    elsewhere = fake.add("/下载/别处/SSIS-001/")
    await fake.move(video.id, elsewhere)
    fake.add("/下载/SSIS-002/SSIS-002.mp4", size=11, sha1="B" * 40)
    assert (await scan.handle(Cloud115ScanPayload())).success
    before = fake.tree()

    result = await apply.handle(payload)

    assert fake.tree() == before
    assert result.result is not None and (result.result.moved, result.result.unseen) == (0, 2)


async def test_a_file_replaced_under_the_same_name_is_not_deleted(repo: Repository, tmp_path: Path) -> None:
    fake = _drive()
    old = next(node for node in fake.nodes.values() if node.name == "最新地址.url")
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake)
    assert (await scan.handle(Cloud115ScanPayload())).success
    payload = await _payload(repo, [Cloud115PlanKind.JUNK])

    del fake.nodes[old.id]
    fake.add("/下载/SSIS-001/最新地址.url", size=1)
    assert (await scan.handle(Cloud115ScanPayload())).success

    result = await apply.handle(payload)

    assert fake.recycle == [] and result.result is not None and result.result.unseen == 1


@pytest.mark.parametrize("retry_batch", [5, 6], ids=["same_task", "retried"])
async def test_a_copy_cut_before_its_rename_is_finished(repo: Repository, tmp_path: Path, retry_batch: int) -> None:
    fake = FakeCloud115()
    fake.add("/下载/SSIS-001/正片.mp4", size=10, sha1="A" * 40)
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake, mode="copy")
    assert (await scan.handle(Cloud115ScanPayload())).success
    payload = await _payload(repo, [Cloud115PlanKind.ORGANIZE_OTHER], mode="copy")

    fake.fail["rename"] = LoginLost("掉线")
    assert not (await apply.handle(payload)).success
    assert next(path for path in fake.tree() if path.startswith("/Amane/")).endswith("/正片.mp4")

    save_session(tmp_path, SESSION)
    _, again = _handlers(repo, tmp_path, fake, batch=retry_batch, mode="copy")
    result = await again.handle(payload)

    assert result.success and result.result is not None and result.result.unseen == 0
    archived = [path for path in fake.tree() if path.startswith("/Amane/")]
    assert len(archived) == 1 and archived[0].endswith("/SSIS-001 正片.mp4")
    assert "/下载/SSIS-001/正片.mp4" in fake.tree()
