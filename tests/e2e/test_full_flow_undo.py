"""(fork) 全流程验收, 撤销部分: 对待处理、整理、弃置的每一次修改撤销 / 放回, 库与文件逐表逐文件复原.

比对口径 (RC1 H-05): 放过撤销账本自身与任务日志的行、行号换新、时间列、JSON 键序、operator / updated_by 审计列、
meta 里的 history 与 local 记录键、task_id. 别的差异都算没复原 (``world.World.tables``).
整理没有修改记录条目, 它的撤销是测试模式「全部还原」, 按 D-02 只退文件, amane 自己的库不整体退回.
"""

import pytest

from amane.db.models import TaskStatus, TaskType
from tests.e2e.world import (
    BBB_IN_STOCK,
    World,
    arrive,
    changed_tables,
    organized,
    pending,
)

pytestmark = pytest.mark.asyncio(loop_scope="function")

TEST_MODE = pytest.mark.parametrize("app", [True], indirect=True)


async def _restore(world: World) -> None:
    """放回修改记录里唯一的那一条."""
    (record,) = (await world.json("undo"))["items"]
    answer = await world.post(f"undo/{record['id']}/restore")
    assert (answer["missing"], answer["skipped"]) == ([], []), answer
    await world.drain()


async def _resolved_duplicate(world: World, action: str) -> tuple[dict, dict]:
    """整理拦下同名 → 用户处理 → 返回处理前的库与文件快照."""
    await arrive(world)
    await world.organize()
    review = await pending(world, "duplicate-reviews")
    before = world.tables(), world.tree()
    await world.post(f"duplicate-reviews/{review['id']}/resolve", {"action": action})
    await world.drain()
    return before


@pytest.mark.parametrize("action", ["keep_old", "keep_both"])
async def test_undo_duplicate_decision(world: World, action: str) -> None:
    """D-10、D-11: 从「修改记录」放回一次同名处理: 审核回到待处理, 库与文件逐项复原."""
    tables, tree = await _resolved_duplicate(world, action)

    await _restore(world)

    assert world.tree() == tree
    assert changed_tables(tables, world.tables()) == {}
    assert (await pending(world, "duplicate-reviews"))["number"] == "BBB-002"


async def test_undo_identity_choice_reopens_the_review(world: World) -> None:
    """D-21、C-05: 撤销「是网上那部」: 待审回到待处理, 影片资料与来源放行状态回到点击前."""
    await arrive(world)
    review = await pending(world, "identity-reviews")
    tables, tree = world.tables(), world.tree()
    await world.post(f"identity-reviews/{review['id']}/resolve", {"action": "online"})
    await world.drain()

    await world.post(f"identity-reviews/{review['id']}/resolve", {"action": "undo"})
    await world.drain()

    assert (await pending(world, "identity-reviews"))["id"] == review["id"]
    assert world.tree() == tree
    assert changed_tables(tables, world.tables()) == {}


@TEST_MODE
async def test_undo_organize_puts_every_file_back(world: World) -> None:
    """D-02、D-10、D-13: 测试模式「全部还原」把整理挪走和写出的文件逐个退回, 文件记录指回源库."""
    await arrive(world)
    tree = world.tree()
    rows = {m.id: (m.path, m.library_id) for m in await world.repo.list_media_files(limit=None)}
    await world.organize()
    assert (world.files / organized("AAA-001")).is_file()
    status = await world.json("test-mode")
    assert status["entries"] > 0

    await world.post("test-mode/undo", {"through_seq": status["through_seq"]}, status=202)
    await world.drain()

    assert (
        await world.repo.list_tasks(statuses=(TaskStatus.FAILED,), task_types=(TaskType.TEST_MODE_UNDO,), limit=1) == []
    )
    assert world.tree() == tree
    assert {m.id: (m.path, m.library_id) for m in await world.repo.list_media_files(limit=None)} == rows
    assert (await world.json("test-mode"))["entries"] == 0


async def _discarded(world: World) -> tuple[int, dict, dict]:
    await arrive(world)
    await world.organize()
    film = await world.repo.get_metadata_by_number("AAA-001")
    assert film is not None and film.id is not None
    before = world.tables(), world.tree()
    await world.post(f"metadata/{film.id}/discard", {}, status=202)
    await world.drain()
    assert not (world.files / organized("AAA-001")).exists()
    return film.id, *before


async def test_undo_discard_brings_the_video_back(world: World) -> None:
    """D-10、D-16: 撤销弃置: 视频按原样放回原位置, 影片不再是弃置状态, 文件记录回来; 库里原有那份不受影响."""
    film_id, _, tree = await _discarded(world)

    await world.post(f"metadata/{film_id}/discard/restore", {}, status=202)
    await world.drain()

    target = world.files / organized("AAA-001")
    assert target.is_file()
    after = world.tree()["files"]
    for path in (organized("AAA-001"), BBB_IN_STOCK):
        assert after[path] == tree["files"][path]
    film = await world.repo.get_metadata(film_id)
    assert film is not None and film.discarded_at is None and film.discard is None
    row = await world.media(organized("AAA-001"))
    assert row is not None and row.metadata_id == film_id


async def test_undo_discard_restores_everything(world: World) -> None:
    """D-10: 撤销弃置后两个媒体库里的文件和库里各表与弃置前一样.

    不比的两处: 等待上传文件夹里写出的包与它们的登记 (``discard_packs``) 按设计留着, 下次弃置沿用或移进回收目录
    (``handlers/discard_leftovers.py``); 整理来源记录指向的文件行号单独一例 (下一个用例)."""
    film_id, tables, tree = await _discarded(world)

    await world.post(f"metadata/{film_id}/discard/restore", {}, status=202)
    await world.drain()

    after = world.tree()
    assert _libraries_only(after) == _libraries_only(tree)
    assert any(p.endswith("AAA-001.rar") for p in after["files"])
    changed = changed_tables(tables, world.tables())
    assert changed.pop("discard_packs", {}).get("lost", []) == []  # 只多不少
    changed.pop("organize_history", None)
    assert changed == {}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="新缺口: 撤销弃置后文件记录换了行号, 整理来源记录 organize_history 仍指旧号",
)
async def test_undo_discard_keeps_the_organize_source_record(world: World) -> None:
    """D-10、D-13: 撤销弃置后, 放回的文件仍查得到它是从哪里整理来的."""
    film_id, _, _ = await _discarded(world)

    await world.post(f"metadata/{film_id}/discard/restore", {}, status=202)
    await world.drain()

    row = await world.media(organized("AAA-001"))
    history = await world.repo.list_organize_history(media_file_id=row.id)
    assert [h.source_path for h in history] == [str(world.src / "AAA-001.mp4")]


def _libraries_only(tree: dict) -> dict:
    return {kind: {k: v for k, v in entries.items() if k.split("/")[0] != "upload"} for kind, entries in tree.items()}


async def _interrupted(world: World, relative: str) -> None:
    """模拟整理挪文件时被打断: 意图记录还在 (D-13 靠它在启动时补提交路径)."""
    row = await world.media(relative)
    await world.repo.begin_organize_intent(
        row.id,
        source_path=row.path,
        dest_path=str(world.files / "dst" / "elsewhere.mp4"),
        library_root=str(world.dst),
        dest_library_id=world.dst_id,
    )


async def test_undo_deleted_record_brings_its_organize_intent_back(world: World) -> None:
    """D-10、D-13: 「保留旧的」删掉文件记录与放回, 它的整理意图记录 (中断续做用) 都原样在."""
    await arrive(world)
    await world.organize()
    await _interrupted(world, "src/BBB-002.mp4")
    review = await pending(world, "duplicate-reviews")
    before = world.tables(only=["organize_intents"])
    assert before["organize_intents"]
    await world.post(f"duplicate-reviews/{review['id']}/resolve", {"action": "keep_old"})
    await world.drain()
    assert len(world.tables(only=["organize_intents"])["organize_intents"]) == 1  # Q626: 删文件记录不带走意图记录

    await _restore(world)

    assert world.tables(only=["organize_intents"]) == before


@pytest.mark.xfail(
    strict=True, raises=AssertionError, reason="Q626: 弃置删掉 organize_intents 且不记撤销记录, 撤销弃置不带回"
)
async def test_undo_discard_brings_the_organize_intent_back(world: World) -> None:
    """D-10、D-13: 弃置时带走的整理意图记录, 撤销弃置后跟着回来."""
    await arrive(world)
    await world.organize()
    await _interrupted(world, organized("AAA-001"))
    before = world.tables(only=["organize_intents"])
    assert before["organize_intents"]
    film = await world.repo.get_metadata_by_number("AAA-001")
    assert film is not None and film.id is not None
    await world.post(f"metadata/{film.id}/discard", {}, status=202)
    await world.drain()

    await world.post(f"metadata/{film.id}/discard/restore", {}, status=202)
    await world.drain()

    assert world.tables(only=["organize_intents"]) == before
