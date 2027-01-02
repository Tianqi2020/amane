"""(fork) 全流程验收, 正向部分: 下载 → 刮削 → 待处理 (采纳 / 驳回) → 落盘预演 → 整理 → 弃置.

撤销部分见 ``test_full_flow_undo.py``. 假世界与两处替身 (站点爬虫、网络) 见 ``world.py``.
条目号指《刮削与整理要求清单》.
"""

import csv
from pathlib import Path
from xml.etree import ElementTree

import pytest
from PIL import Image

from amane.db.models import MediaFileStatus, TaskType
from tests.api.conftest import as_script
from tests.e2e.world import (
    ACTOR,
    BBB_IN_STOCK,
    CONFLICT,
    STUDIO,
    World,
    arrive,
    lineage_rows,
    organized,
    pending,
    video_bytes,
)

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _organize_tasks(world: World) -> int:
    return len(await world.repo.list_tasks(task_types=(TaskType.ORGANIZE,), limit=10))


async def test_download_lands_scrapes_and_never_organizes(world: World) -> None:
    """D-01、D-21: 下载的文件落进源库, 扫描后刮削, 下载列表记完成; 两个来源认成两部片的进身份待审; 全程不排整理."""
    await arrive(world)

    for number in ("AAA-001", "BBB-002", CONFLICT):
        row = await world.media(f"src/{number}.mp4")
        assert row is not None and row.status == MediaFileStatus.SCRAPED and row.number == number
    film = await world.repo.get_metadata_by_number("AAA-001")
    assert film is not None
    assert (film.title, film.studio) == ("テスト作品 AAA-001 の長い題名です", STUDIO)
    assert film.actors == [ACTOR]
    for number in ("AAA-001", CONFLICT):
        request = (await world.json(f"downloads/by-number/{number}"))["download"]
        assert request is not None and request["status"] == "done", request
    # 库里早就有的 BBB-002 不算下载请求
    assert (await world.json("downloads/by-number/BBB-002"))["download"] is None
    review = await pending(world, "identity-reviews")
    assert (review["number"], review["difference_reasons"]) == (CONFLICT, ["source_conflict"])
    assert await _organize_tasks(world) == 0


async def test_organize_is_refused_to_scripts(world: World) -> None:
    """D-01: 整理只由用户本人发起. 不带界面凭据的请求被拒, 不排任务, 文件不动."""
    await arrive(world)
    before = world.tree()
    as_script(world.client)

    response = await world.client.post("tasks", json={"type": "organize", "library_id": world.src_id})

    assert response.status_code == 403, response.text
    await world.drain()
    assert await _organize_tasks(world) == 0
    assert world.tree() == before


async def test_preflight_shows_everything_pending_and_writes_nothing(world: World) -> None:
    """D-21: 「落盘前确认」一次看到会挡整理的项 (身份待审、同名); 它和「重新整理」预演都不写库、不动文件."""
    await arrive(world)
    before = world.tables(), world.tree()

    overview = await world.json("reviews/unresolved")
    preview = await world.post("reviews/unresolved/requeue-organize")

    gates = {(hit["gate"], hit["number"]) for hit in overview["summary"]["gate_hits"]}
    assert gates == {("identity", CONFLICT), ("duplicate", "BBB-002")}
    assert (overview["summary"]["ready_films"], overview["summary"]["held_back_films"]) == (1, 2)
    assert preview["dry_run"] is True and preview["media_file_ids"] == []
    await world.drain()
    assert (world.tables(), world.tree()) == before


async def test_organize_writes_video_nfo_and_pictures_and_holds_the_pending(world: World) -> None:
    """D-21、D-11: 没有未决项的落到 ``片商/番号/``, 带 NFO 与图片; 身份待审和同名的留在源库, 不影响其余."""
    await arrive(world)

    result = (await world.organize()).result

    assert (result["organized"], result["conflicted"], result["failed"]) == (1, 2, 0)
    assert {Path(c["path"]).name: c["reason"] for c in result["conflicts"]} == {
        "BBB-002.mp4": "duplicate",
        f"{CONFLICT}.mp4": "identity_unconfirmed",
    }
    target = world.files / organized("AAA-001")
    assert target.read_bytes() == video_bytes("src/AAA-001.mp4")
    assert not (world.src / "AAA-001.mp4").exists()
    assert (await world.media(organized("AAA-001"))).library_id == world.dst_id
    nfo = ElementTree.parse(target.with_suffix(".nfo")).getroot()
    assert nfo.findtext("num") == "AAA-001"
    assert nfo.findtext("studio") == STUDIO
    assert "AAA-001" in (nfo.findtext("title") or "") or "テスト作品" in (nfo.findtext("title") or "")
    assert [a.findtext("name") for a in nfo.findall("actor")] == [ACTOR]
    for name, size in (("thumb.jpg", (800, 538)), ("poster.jpg", (379, 538))):
        with Image.open(target.parent / name) as picture:
            assert picture.size == size, name
    # 被挡的原样, 库里原有的那份原样
    for number in ("BBB-002", CONFLICT):
        assert (world.src / f"{number}.mp4").read_bytes() == video_bytes(f"src/{number}.mp4")
    assert (world.files / BBB_IN_STOCK).read_bytes() == video_bytes("old-bbb")


async def test_organize_leaves_a_work_log_and_can_continue(world: World) -> None:
    """D-13: 去向库根写整理记录与进度文件, 库里记来源; 处理完待审再点一次整理, 接着做剩下的."""
    await arrive(world)
    await world.organize()

    def log() -> dict[str, list[str]]:
        with (world.dst / "_amane整理记录.csv").open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))[1:]
        found: dict[str, list[str]] = {}
        for row in rows:
            found.setdefault(row[2], []).append(row[4])
        return found

    assert log() == {"AAA-001": ["已整理"], "BBB-002": ["重复待审"], CONFLICT: ["身份待审"]}
    progress = (world.dst / "_amane整理进度.txt").read_text(encoding="utf-8-sig")
    assert "BBB-002.mp4" in progress and f"{CONFLICT}.mp4" in progress and "AAA-001.mp4" not in progress
    moved = await world.media(organized("AAA-001"))
    history = await world.repo.list_organize_history(media_file_id=moved.id)
    assert [(h.source_path, h.dest_path) for h in history] == [
        (str(world.src / "AAA-001.mp4"), str(world.files / organized("AAA-001")))
    ]

    review = await pending(world, "identity-reviews")
    await world.post(f"identity-reviews/{review['id']}/resolve", {"action": "online"})
    await world.drain()
    result = (await world.organize()).result

    assert (result["organized"], result["conflicted"]) == (1, 1)
    assert (world.files / organized(CONFLICT)).read_bytes() == video_bytes(f"src/{CONFLICT}.mp4")
    assert log()[CONFLICT] == ["身份待审", "已整理"]
    assert f"{CONFLICT}.mp4" not in (world.dst / "_amane整理进度.txt").read_text(encoding="utf-8-sig")


async def test_identity_adopted_by_the_user_is_saved_and_kept_in_history(world: World) -> None:
    """D-21、C-05: 采纳身份待审写对库 (已处理、按「是网上那部」), 之后按缓存重刮也不把用户的结论从历史里抹掉."""
    await arrive(world)
    review = await pending(world, "identity-reviews")

    answer = await world.post(f"identity-reviews/{review['id']}/resolve", {"action": "online"})
    await world.drain()

    assert (answer["review"]["status"], answer["review"]["resolution"]) == ("resolved", "online")
    assert answer["organize_task_ids"] == [] and answer["organize_ready"] is True
    assert (await world.json("identity-reviews", status="pending"))["items"] == []
    rows = lineage_rows(world, CONFLICT)
    assert [r["decided_by"] for r in rows if r["decided_by"] != "system"] == ["ui"], rows
    assert await _organize_tasks(world) == 0


async def test_same_name_asks_the_user_first(world: World) -> None:
    """D-11: 库里已有同番号同版本的, 整理时停下等用户确认, 两份文件都不动."""
    await arrive(world)
    await world.organize()

    review = await pending(world, "duplicate-reviews")

    assert review["number"] == "BBB-002"
    assert (review["file"]["version"], review["other"]["version"]) == ("normal", "normal")
    assert review["keep_both_names"] == {"original": "BBB-002.mp4", "second": "BBB-002 - 版本2.mp4"}
    assert (world.src / "BBB-002.mp4").exists() and (world.files / BBB_IN_STOCK).exists()


async def test_duplicate_rejected_goes_to_the_library_trash(world: World) -> None:
    """D-11、D-10、C-05: 「保留旧的」(驳回新来的): 新文件进 ``.amane_trash``, 库里那份不动, 结论与修改记录都在."""
    await arrive(world)
    await world.organize()
    review = await pending(world, "duplicate-reviews")

    answer = await world.post(f"duplicate-reviews/{review['id']}/resolve", {"action": "keep_old"})
    await world.drain()

    assert (answer["review"]["status"], answer["review"]["resolution"]) == ("resolved", "keep_old")
    assert not (world.src / "BBB-002.mp4").exists()
    trashed = list((world.src / ".amane_trash").rglob("BBB-002.mp4"))
    assert [p.read_bytes() for p in trashed] == [video_bytes("src/BBB-002.mp4")]
    assert (world.files / BBB_IN_STOCK).read_bytes() == video_bytes("old-bbb")
    assert await world.media("src/BBB-002.mp4") is None
    records = (await world.json("undo"))["items"]
    assert [(r["kind"], r["entity"]) for r in records] == [("media_delete", "media_files")]
    history = (await world.json("duplicate-reviews", status="resolved"))["items"]
    assert [r["resolution"] for r in history] == ["keep_old"]


async def test_duplicate_adopted_keeps_both_under_a_second_name(world: World) -> None:
    """D-11、C-05: 「两个都留」(采纳新来的): 结论写库、进修改记录; 下次整理用第二个文件名落盘, 原有那份不动."""
    await arrive(world)
    await world.organize()
    review = await pending(world, "duplicate-reviews")

    answer = await world.post(f"duplicate-reviews/{review['id']}/resolve", {"action": "keep_both"})

    assert (answer["review"]["status"], answer["review"]["resolution"]) == ("resolved", "keep_both")
    assert answer["organize_task_ids"] == [] and answer["organize_manual"] is True  # D-01
    assert len((await world.json("undo"))["items"]) == 1
    result = (await world.organize()).result
    assert result["organized"] == 1
    second = (world.files / BBB_IN_STOCK).with_name("BBB-002 - 版本2.mp4")
    assert second.read_bytes() == video_bytes("src/BBB-002.mp4")
    assert (world.files / BBB_IN_STOCK).read_bytes() == video_bytes("old-bbb")
    history = (await world.json("duplicate-reviews", status="resolved"))["items"]
    assert [r["resolution"] for r in history] == ["keep_both"]


@pytest.mark.parametrize("marker", ["流出", "破解", "无码"])
async def test_version_markers_decide_what_counts_as_the_same(world: World, marker: str) -> None:
    """A-37: 版本不同 (普通对流出 / 破解 / 无码) 不当成重复; 两边版本相同才提醒."""
    world.put(BBB_IN_STOCK, "old-bbb")
    await world.scan(world.dst_id)
    world.put(f"src/BBB-002-{marker}.mp4")
    await world.scan(world.src_id)

    result = (await world.organize()).result

    assert (await world.json("duplicate-reviews"))["items"] == [], result
    assert (world.files / BBB_IN_STOCK).read_bytes() == video_bytes("old-bbb")
    kept = [p for p in world.files.rglob("*.mp4") if p.read_bytes() == video_bytes(f"src/BBB-002-{marker}.mp4")]
    assert len(kept) == 1, result


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Q628: 只有文件夹名写着「AI破解版」时判成普通版, 和库里普通版被当成同名重复",
)
async def test_version_folder_decides_the_version(world: World) -> None:
    """A-37: 以文件夹为主; 文件夹写着破解的, 和库里普通版不是同一版本."""
    world.put(BBB_IN_STOCK, "old-bbb")
    await world.scan(world.dst_id)
    world.put("src/AI破解版/BBB-002.mp4")
    await world.scan(world.src_id)

    await world.organize()

    assert (await world.json("duplicate-reviews"))["items"] == []


async def test_same_marker_on_both_sides_is_the_same_version(world: World) -> None:
    """A-37、D-11: 两边都标着「流出」是同一版本, 要提醒确认."""
    world.put(f"dst/{STUDIO}/BBB-002/BBB-002-流出.mp4", "old-leak")
    await world.scan(world.dst_id)
    world.put("src/BBB-002-流出.mp4")
    await world.scan(world.src_id)

    await world.organize()

    review = await pending(world, "duplicate-reviews")
    assert (review["file"]["version"], review["other"]["version"]) == ("leaked", "leaked")


async def test_discard_packs_the_video_and_keeps_a_record(world: World) -> None:
    """D-10、D-16: 弃置一部已整理的片: 视频打包进等待上传文件夹后从库里移走, NFO 与图片留下, 原因与记录可查."""
    await arrive(world)
    await world.organize()
    film = await world.repo.get_metadata_by_number("AAA-001")
    assert film is not None and film.id is not None
    folder = (world.files / organized("AAA-001")).parent

    task = await world.post(f"metadata/{film.id}/discard", {"reasons": ["不喜欢"], "comment": "评价"}, status=202)
    await world.drain()

    done = await world.repo.get_task(task["task_id"])
    assert done is not None and done.error is None
    assert not (folder / "AAA-001.mp4").exists()
    assert (folder / "AAA-001.nfo").is_file() and (folder / "thumb.jpg").is_file()
    packs = list(world.upload.rglob("*.rar"))
    assert [p.name for p in packs] == ["AAA-001.rar"]
    assert await world.media(organized("AAA-001")) is None
    after = await world.repo.get_metadata(film.id)
    assert after is not None and after.discarded_at is not None and after.discard is not None
    assert (after.discard["reasons"], after.discard["comment"]) == (["不喜欢"], "评价")
    assert [a["archive_path"] for a in after.discard["archives"]] == [str(packs[0])]
    assert after.title == film.title
    assert await world.repo.list_tasks(task_types=(TaskType.DISCARD,), limit=5)
