"""/duplicate-reviews: 列出被拦下的文件, 三种处理."""

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.api.routes import duplicate_reviews as duplicate_reviews_route
from amane.db.models import DuplicateResolution, DuplicateReviewStatus, TaskType
from amane.handlers.models import CacheKind, ScrapePayload
from amane.organize import duplicates as duplicates_module
from amane.organize.duplicates import is_amane_nfo as real_is_amane_nfo
from amane.parsing.nfo_files import is_nfo_backup

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

NUMBER = "AIAV-001"


@pytest.fixture(autouse=True)
def amane_nfo(monkeypatch: pytest.MonkeyPatch) -> None:
    """视频旁的 (非备份) NFO 当成 Amane 写的: 本文件用例读 NFO 的版本 / 摘要 / 年份; 旧 NFO 不读的行为在 ``test_old_nfo_is_ignored`` 里单测."""
    monkeypatch.setattr(duplicates_module, "is_amane_nfo", lambda path: not is_nfo_backup(path))


class Seed:
    def __init__(self, review_id: int, meta_id: int, lib_id: int, new_id: int, old_id: int, root: Path) -> None:
        self.review_id = review_id
        self.meta_id = meta_id
        self.lib_id = lib_id
        self.new_id = new_id
        self.old_id = old_id
        self.root = root
        self.new = root / "inbox" / f"{NUMBER} a.mp4"
        self.old = root / "old" / f"{NUMBER}.mp4"
        self.new_sub = self.new.with_suffix(".srt")
        self.old_sub = self.old.with_suffix(".srt")

    @property
    def url(self) -> str:
        return f"duplicate-reviews/{self.review_id}/resolve"


async def _seed(repo: Repository, tmp_path: Path, variant: str = "", *, auto_organize: bool = True) -> Seed:
    """库里已有 ``old/AIAV-001.mp4`` (带字幕), 新文件 ``inbox/AIAV-001 a.mp4`` (带字幕) 被拦下."""
    root = tmp_path / "lib"
    meta = await repo.upsert_metadata(NUMBER, title="标题", variant=variant)
    library = await repo.create_library(name="主库", path=str(root), auto_organize=auto_organize)
    assert meta.id is not None and library.id is not None
    paths = [root / "old" / f"{NUMBER}.mp4", root / "inbox" / f"{NUMBER} a.mp4"]
    ids: list[int] = []
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"video")
        path.with_suffix(".srt").write_text("sub", encoding="utf-8")
        media = await repo.create_media_file(library.id, path=str(path), metadata_id=meta.id, number=NUMBER, size=5)
        assert media.id is not None
        ids.append(media.id)
    old_id, new_id = ids
    review = await repo.hold_duplicate(new_id, old_id, meta.id, str(paths[1]), str(paths[0]))
    assert review.id is not None
    return Seed(review.id, meta.id, library.id, new_id, old_id, root)


def _trashed(root: Path) -> list[str]:
    """回收目录里除批次清单外的文件, 相对库根回收目录 (去掉批次名), `/` 分隔."""
    trash = root / ".amane_trash"
    if not trash.is_dir():
        return []
    return sorted(
        "/".join(p.relative_to(trash).parts[1:])
        for p in trash.rglob("*")
        if p.is_file() and p.name != ".amane-batch.json"
    )


async def _queued(repo: Repository, body: dict, media_id: int) -> None:
    assert len(body["organize_task_ids"]) == 1
    task = await repo.get_task(body["organize_task_ids"][0])
    assert task is not None and task.type is TaskType.ORGANIZE
    assert task.payload["media_file_ids"] == [media_id]


async def _no_organize(repo: Repository) -> None:
    assert await repo.list_tasks(task_types=[TaskType.ORGANIZE]) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_list_has_both_files(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    seed = await _seed(repo, tmp_path)
    body = (await client.get("duplicate-reviews", params={"status": "pending"})).json()
    assert body["total"] == 1
    item = body["items"][0]
    assert (item["number"], item["title"], item["status"], item["resolution"]) == (NUMBER, "标题", "pending", None)
    assert (item["path"], item["other_path"]) == (str(seed.new), str(seed.old))
    assert item["file"]["media_file_id"] == seed.new_id and item["other"]["media_file_id"] == seed.old_id
    assert (item["other"]["library_name"], item["other"]["size"], item["other"]["cd"]) == ("主库", 5, None)
    assert (item["other"]["version"], item["other"]["version_source"]) == ("normal", "none")
    assert (await client.get("duplicate-reviews", params={"status": "resolved"})).json()["total"] == 0
    assert (await client.get("duplicate-reviews", params={"status": "bogus"})).status_code == 422
    assert (await client.get("duplicate-reviews", params={"limit": 0})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_list_shows_nfo_version(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    """版本取自 Amane 写的 NFO, 并标明来源; 两份同为流出版时仍重复, 处理不报 409."""
    seed = await _seed(repo, tmp_path)
    for video in (seed.new, seed.old):
        video.with_suffix(".nfo").write_text("<movie><genre>流出</genre></movie>", encoding="utf-8")
    item = (await client.get("duplicate-reviews", params={"status": "pending"})).json()["items"][0]
    assert [(f["version"], f["version_source"]) for f in (item["file"], item["other"])] == [("leaked", "nfo")] * 2
    assert (await client.post(seed.url, json={"action": "keep_both"})).status_code == 200


@pytest.mark.asyncio(loop_scope="function")
async def test_replace_trashes_existing_and_queues_new(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    resp = await client.post(seed.url, json={"action": "replace"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["review"]["status"], body["review"]["resolution"]) == ("resolved", "replace")
    await _queued(repo, body, seed.new_id)
    # 已有视频与它的字幕进回收目录 (保留相对库根的路径), 行删除; 被拦下的文件不动.
    assert not seed.old.exists() and not seed.old_sub.exists()
    assert _trashed(seed.root) == [f"old/{NUMBER}.mp4", f"old/{NUMBER}.srt"]
    assert await repo.get_media_file(seed.old_id) is None
    assert seed.new.exists() and seed.new_sub.exists()
    assert body["review"]["other"] is None and body["review"]["other_path"].endswith(f"{NUMBER}.mp4")
    assert ".amane_trash" in body["review"]["other_path"]


@pytest.mark.asyncio(loop_scope="function")
async def test_replace_without_auto_organize_only_hints(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    """库没开自动整理 (Q130): 替换照做, 不排整理, 回 ``organize_manual`` 让界面提示用户自己发起."""
    seed = await _seed(repo, tmp_path, auto_organize=False)
    resp = await client.post(seed.url, json={"action": "replace"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["review"]["resolution"] == "replace"
    assert body["organize_task_ids"] == [] and body["organize_manual"] is True
    await _no_organize(repo)
    assert not seed.old.exists() and seed.new.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_replace_trashes_number_folder_whole(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    """已有文件在番号文件夹里 (没有别的视频) 时, 整个文件夹连同 NFO、图片一起进回收目录."""
    seed = await _seed(repo, tmp_path)
    folder = seed.root / "Series" / NUMBER
    folder.mkdir(parents=True)
    old_media = await repo.get_media_file(seed.old_id)
    assert old_media is not None
    video = folder / f"{NUMBER}.mp4"
    seed.old.replace(video)
    seed.old_sub.unlink()
    (folder / f"{NUMBER}.nfo").write_text("<movie/>", encoding="utf-8")
    (folder / "extrafanart").mkdir()
    (folder / "extrafanart" / "1.jpg").write_bytes(b"x")
    await repo.update_media_file(seed.old_id, path=str(video))

    resp = await client.post(seed.url, json={"action": "replace"})
    assert resp.status_code == 200, resp.text
    assert not folder.exists() and not folder.parent.exists()
    assert _trashed(seed.root) == [
        f"Series/{NUMBER}/{NUMBER}.mp4",
        f"Series/{NUMBER}/{NUMBER}.nfo",
        f"Series/{NUMBER}/extrafanart/1.jpg",
    ]
    assert resp.json()["review"]["other_path"].endswith(f"{NUMBER}.mp4")
    assert seed.new.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_keep_old_trashes_new_and_keeps_record(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    resp = await client.post(seed.url, json={"action": "keep_old"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["organize_task_ids"] == []
    assert (body["review"]["resolution"], body["review"]["file"]) == ("keep_old", None)
    assert not seed.new.exists() and not seed.new_sub.exists()
    assert _trashed(seed.root) == [f"inbox/{NUMBER} a.mp4", f"inbox/{NUMBER} a.srt"]
    assert seed.old.exists() and seed.old_sub.exists()
    assert await repo.get_media_file(seed.new_id) is None
    await _no_organize(repo)
    # 已处理列表里仍能看到, 路径取自快照.
    listed = (await client.get("duplicate-reviews", params={"status": "resolved"})).json()
    assert listed["total"] == 1
    item = listed["items"][0]
    assert item["file"] is None and ".amane_trash" in item["path"] and item["other"]["media_file_id"] == seed.old_id


@pytest.mark.asyncio(loop_scope="function")
async def test_keep_both_records_approval_and_queues(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    resp = await client.post(seed.url, json={"action": "keep_both"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["review"]["resolution"] == "keep_both"
    await _queued(repo, body, seed.new_id)
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None and review.approved_other_ids == [seed.old_id]
    assert seed.old.exists() and seed.new.exists() and _trashed(seed.root) == []


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("action", ["replace", "keep_old", "keep_both"])
async def test_existing_file_row_gone_marks_source_changed(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, action: str
) -> None:
    seed = await _seed(repo, tmp_path)
    await repo.delete_media_file(seed.old_id)
    resp = await client.post(seed.url, json={"action": action})
    assert resp.status_code == 409
    assert resp.json()["detail"] == "已无重复"
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None
    assert (review.status, review.resolution) == (DuplicateReviewStatus.RESOLVED, DuplicateResolution.SOURCE_CHANGED)
    assert seed.new.exists() and seed.old.exists() and _trashed(seed.root) == []
    await _no_organize(repo)


@pytest.mark.asyncio(loop_scope="function")
async def test_existing_file_missing_on_disk_marks_source_changed(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    seed.old.unlink()
    resp = await client.post(seed.url, json={"action": "replace"})
    assert resp.status_code == 409 and resp.json()["detail"] == "已无重复"
    assert _trashed(seed.root) == []
    await _no_organize(repo)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("action", ["replace", "keep_both"])
async def test_new_file_missing_on_disk_rejects_without_touching_old(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, action: str
) -> None:
    """被拦下的新文件已不在磁盘 (行还在): 不能把唯一的好拷贝移进回收目录, 审核记录保持待确认."""
    seed = await _seed(repo, tmp_path)
    seed.new.unlink()
    resp = await client.post(seed.url, json={"action": action})
    assert resp.status_code == 409
    assert "已不在磁盘上" in resp.json()["detail"]
    assert seed.old.exists() and seed.old_sub.exists() and _trashed(seed.root) == []
    assert await repo.get_media_file(seed.old_id) is not None
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None and review.status is DuplicateReviewStatus.PENDING
    await _no_organize(repo)


@pytest.mark.asyncio(loop_scope="function")
async def test_new_file_row_gone_marks_source_changed(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    await repo.delete_media_file(seed.new_id)
    resp = await client.post(seed.url, json={"action": "keep_both"})
    assert resp.status_code == 409 and resp.json()["detail"] == "文件已不在库中"
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None and review.resolution is DuplicateResolution.SOURCE_CHANGED
    await _no_organize(repo)


@pytest.mark.asyncio(loop_scope="function")
async def test_other_candidate_changed_refreshes_review(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    # 记录里的已有文件被删, 但库里还有另一份重复: 刷新为新的候选, 不处理.
    third = seed.root / "third" / f"{NUMBER} c.mp4"
    third.parent.mkdir()
    third.write_bytes(b"v")
    media = await repo.create_media_file(seed.lib_id, path=str(third), metadata_id=seed.meta_id, number=NUMBER)
    assert media.id is not None
    await repo.delete_media_file(seed.old_id)
    resp = await client.post(seed.url, json={"action": "replace"})
    assert resp.status_code == 409
    body = resp.json()
    assert body["detail"] == "情况已变化, 请重新确认"
    assert body["review"]["status"] == "pending" and body["review"]["other"]["media_file_id"] == media.id
    assert seed.old.exists() and third.exists() and _trashed(seed.root) == []
    await _no_organize(repo)


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_review_rejects_everything(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    await repo.resolve_duplicate(seed.review_id, DuplicateResolution.KEEP_BOTH, [seed.old_id])
    for action in ("replace", "keep_old", "keep_both"):
        resp = await client.post(seed.url, json={"action": action})
        assert resp.status_code == 409 and resp.json()["detail"] == "该项已处理"
        assert resp.json()["review"]["resolution"] == "keep_both"
    assert seed.old.exists() and seed.new.exists() and _trashed(seed.root) == []
    await _no_organize(repo)


@pytest.mark.asyncio(loop_scope="function")
async def test_library_lock_held_returns_409(
    app: FastAPI,
    client: AsyncClient,
    repo: Repository,
    tmp_path: Path,
    stop_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(duplicate_reviews_route, "_LOCK_WAIT_SECONDS", 0.05)
    seed = await _seed(repo, tmp_path)
    lock = await app.state.runtime.library_locks.get(seed.lib_id)
    async with lock:
        resp = await client.post(seed.url, json={"action": "replace"})
    assert resp.status_code == 409
    assert seed.old.exists() and _trashed(seed.root) == []
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None and review.status is DuplicateReviewStatus.PENDING


@pytest.mark.asyncio(loop_scope="function")
async def test_waits_for_library_lock_release(
    app: FastAPI, client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    """上一条入队的整理短暂持锁时, 处理稍等而不是立刻 409."""
    seed = await _seed(repo, tmp_path)
    lock = await app.state.runtime.library_locks.get(seed.lib_id)
    await lock.acquire()

    async def release_soon() -> None:
        await asyncio.sleep(0.1)
        lock.release()

    releaser = asyncio.create_task(release_soon())
    resp = await client.post(seed.url, json={"action": "keep_both"})
    await releaser
    assert resp.status_code == 200
    assert resp.json()["review"]["resolution"] == "keep_both"


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_rejects_invalid(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    cases = [
        (999999, {"action": "keep_both"}, 404),
        (seed.review_id, {"action": "bogus"}, 422),
        (seed.review_id, {}, 422),
    ]
    for rid, body, status in cases:
        resp = await client.post(f"duplicate-reviews/{rid}/resolve", json=body)
        assert resp.status_code == status, (rid, body, resp.text)
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None and review.status is DuplicateReviewStatus.PENDING
    await _no_organize(repo)


@pytest.mark.asyncio(loop_scope="function")
async def test_list_compares_content(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    """Amane 写的 NFO 的摘要随文件给出 (只展示); 不符的项只看实测时长, 「内容明显不同」按两边时长比对."""
    seed = await _seed(repo, tmp_path)
    item = (await client.get("duplicate-reviews", params={"status": "pending"})).json()["items"][0]
    assert (item["file"]["nfo"], item["other"]["nfo"]) == (None, None)
    assert (item["differences"], item["looks_different"]) == ([], False)

    seed.new.with_suffix(".nfo").write_text(
        "<movie><title>新</title><premiered>2021-01-02</premiered><studio>S1</studio>"
        "<actor><name>甲</name></actor></movie>",
        encoding="utf-8",
    )
    seed.old.with_suffix(".nfo").write_text(
        "<movie><premiered>2019-05-06</premiered><studio>S2</studio><actor><name>甲</name></actor></movie>",
        encoding="utf-8",
    )
    item = (await client.get("duplicate-reviews", params={"status": "pending"})).json()["items"][0]
    assert item["file"]["nfo"] == {
        "title": "新",
        "year": 2021,
        "actors": ["甲"],
        "studio": "S1",
        "publisher": None,
        "runtime": None,
        "product_ids": {},
        "source_url": None,
    }
    assert item["other"]["nfo"]["year"] == 2019
    # NFO 里年份 / 片商不同不算内容不同
    assert (item["differences"], item["looks_different"]) == ([], False)
    await repo.update_media_file(seed.new_id, duration=7200.0)
    await repo.update_media_file(seed.old_id, duration=3000.0)
    item = (await client.get("duplicate-reviews", params={"status": "pending"})).json()["items"][0]
    assert (item["differences"], item["looks_different"]) == (["duration"], True)


@pytest.mark.asyncio(loop_scope="function")
async def test_old_nfo_is_ignored(
    client: AsyncClient, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧 NFO (成果清单里没有的) 与 .nfo.bak 不读: 版本、摘要都不取, 分别录入也不用它的年份."""
    monkeypatch.setattr(duplicates_module, "is_amane_nfo", real_is_amane_nfo)
    seed = await _seed(repo, tmp_path)
    seed.new.with_suffix(".nfo").write_text(
        "<movie><genre>流出</genre><premiered>2009-01-01</premiered></movie>", encoding="utf-8"
    )
    (seed.new.parent / f"{NUMBER} a.nfo.bak").write_text("<movie><genre>破解</genre></movie>", encoding="utf-8")
    item = (await client.get("duplicate-reviews", params={"status": "pending"})).json()["items"][0]
    assert (item["file"]["version"], item["file"]["version_source"], item["file"]["nfo"]) == ("normal", "none", None)
    resp = await client.post(seed.url, json={"action": "different_films"})
    assert resp.status_code == 409  # 年份只能手填: 旧 NFO 的 2009 不用


@pytest.mark.asyncio(loop_scope="function")
async def test_split_year_comes_from_web_data_not_the_nfo_beside_the_file(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    """请求没给 year: 取网上资料里片长与被拦文件吻合的那个商品的发行年 (旁边 Amane NFO 的年份多半按同一条目写的, 不当独立证据)."""
    seed = await _seed(repo, tmp_path)
    seed.new.with_suffix(".nfo").write_text(
        "<movie><title>t</title><premiered>2001-01-01</premiered></movie>", encoding="utf-8"
    )
    await repo.update_media_file(seed.new_id, duration=7200.0)  # 120 分钟
    await repo.update_media_file(seed.old_id, duration=5400.0)  # 已在库那份 90 分钟 (对上另一个商品)
    await repo.upsert_metadata(
        NUMBER,
        raw={
            "dmm": {"runtime": 120, "release": "2009-05-01", "title": "a"},
            "mgstage": {"runtime": 90, "release": "2005-01-01", "title": "a"},
        },
        merge_raw=False,
    )
    resp = await client.post(seed.url, json={"action": "different_films"})
    assert resp.status_code == 200, resp.text
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == ["", "2009"]


@pytest.mark.asyncio(loop_scope="function")
async def test_split_year_is_not_taken_from_the_product_the_library_file_matches(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    """被拦文件与已在库文件都对上同一个商品: 不返回它的年份 (会选回原片), 409 让用户补年份; 被拦文件独有吻合的商品才给年份."""
    seed = await _seed(repo, tmp_path)
    await repo.update_media_file(seed.new_id, duration=7200.0)
    await repo.update_media_file(seed.old_id, duration=7260.0)
    await repo.upsert_metadata(
        NUMBER, raw={"dmm": {"runtime": 120, "release": "2009-05-01", "title": "a"}}, merge_raw=False
    )
    resp = await client.post(seed.url, json={"action": "different_films"})
    assert resp.status_code == 409
    await repo.update_media_file(seed.old_id, duration=5400.0)  # 已在库那份是另一个商品的片长
    await repo.upsert_metadata(
        NUMBER,
        raw={
            "dmm": {"runtime": 90, "release": "2005-01-01", "title": "a"},
            "mgstage": {"runtime": 120, "release": "2009-05-01", "title": "a", "_identity": {"state": "demoted"}},
        },
        merge_raw=False,
    )
    resp = await client.post(seed.url, json={"action": "different_films"})
    assert resp.status_code == 200, resp.text
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == ["", "2009"]


@pytest.mark.asyncio(loop_scope="function")
async def test_different_films_creates_sibling_and_rescrapes_both(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    resp = await client.post(seed.url, json={"action": "different_films", "year": 2009})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["review"]["status"], body["review"]["resolution"]) == ("resolved", "different_films")
    assert body["organize_task_ids"] == []

    # 被拦下的文件绑到新建的兄弟条目 (variant 取旧 NFO 年份), 库里已有的文件仍在主条目.
    rows = await repo.list_metadata_by_number(NUMBER)
    assert [m.variant for m in rows] == ["", "2009"]
    new_media, old_media = await repo.get_media_file(seed.new_id), await repo.get_media_file(seed.old_id)
    assert new_media is not None and old_media is not None
    assert (new_media.metadata_id, old_media.metadata_id) == (rows[1].id, seed.meta_id)
    assert (rows[1].number, rows[1].content_type) == (NUMBER, rows[0].content_type)

    # 两个文件都入队重刮, 不复用旧 raw 快照; 文件没被动过.
    assert len(body["scrape_task_ids"]) == 2
    payloads = []
    for task_id in body["scrape_task_ids"]:
        task = await repo.get_task(task_id)
        assert task is not None and task.type is TaskType.SCRAPE
        payloads.append(task.payload)
    assert {p["media_file_id"] for p in payloads} == {seed.new_id, seed.old_id}
    assert all(p["use_cache"] == ["trans"] and p["number"] == NUMBER for p in payloads)
    await _no_organize(repo)
    assert seed.new.exists() and seed.old.exists()
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None and review.resolution is DuplicateResolution.DIFFERENT_FILMS

    # 已处理的项再提交返回 409.
    again = await client.post(seed.url, json={"action": "different_films", "year": 2009})
    assert again.status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_different_films_reuses_existing_sibling(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    existing = await repo.upsert_metadata(NUMBER, variant="2009", title="已有的兄弟")
    resp = await client.post(seed.url, json={"action": "different_films", "year": 2009})
    assert resp.status_code == 200, resp.text
    assert len(await repo.list_metadata_by_number(NUMBER)) == 2
    new_media = await repo.get_media_file(seed.new_id)
    assert new_media is not None and new_media.metadata_id == existing.id


@pytest.mark.asyncio(loop_scope="function")
async def test_different_films_without_any_year_is_rejected(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    """旁边读不出年份且请求没给 year: 409, 不建条目、不改绑定、不入队, 审核项仍待处理."""
    seed = await _seed(repo, tmp_path)
    resp = await client.post(seed.url, json={"action": "different_films"})
    assert resp.status_code == 409, resp.text
    assert "年份" in resp.json()["detail"]
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == [""]
    new_media = await repo.get_media_file(seed.new_id)
    assert new_media is not None and new_media.metadata_id == seed.meta_id
    assert await repo.list_tasks(task_types=[TaskType.SCRAPE]) == []
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None and review.status is DuplicateReviewStatus.PENDING


@pytest.mark.asyncio(loop_scope="function")
async def test_different_films_uses_requested_year(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    """请求给了 year: variant 用它 (旁边的旧 NFO 年份不同时以请求为准)."""
    seed = await _seed(repo, tmp_path)
    resp = await client.post(seed.url, json={"action": "different_films", "year": 2003})
    assert resp.status_code == 200, resp.text
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == ["", "2003"]


@pytest.mark.asyncio(loop_scope="function")
async def test_different_films_year_out_of_range_rejected(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    seed = await _seed(repo, tmp_path)
    resp = await client.post(seed.url, json={"action": "different_films", "year": 12})
    assert resp.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_different_films_failure_midway_can_be_retried(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """入队刮削中途失败: 文件绑回原条目, 审核项仍待处理; 再点一次从头做完, 兄弟条目按年份复用."""
    seed = await _seed(repo, tmp_path)
    real = repo.submit_scrape_tasks
    calls = {"n": 0}

    async def flaky(*args: object, **kwargs: object):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(repo, "submit_scrape_tasks", flaky)
    with pytest.raises(RuntimeError, match="boom"):
        await client.post(seed.url, json={"action": "different_films", "year": 2009})
    new_media = await repo.get_media_file(seed.new_id)
    assert new_media is not None and new_media.metadata_id == seed.meta_id
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None and review.status is DuplicateReviewStatus.PENDING
    # 这次新建的空兄弟条目也撤掉了, 之后的新文件不会被自动归进去.
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == [""]

    resp = await client.post(seed.url, json={"action": "different_films", "year": 2009})
    assert resp.status_code == 200, resp.text
    rows = await repo.list_metadata_by_number(NUMBER)
    assert [m.variant for m in rows] == ["", "2009"]
    new_media = await repo.get_media_file(seed.new_id)
    assert new_media is not None and new_media.metadata_id == rows[1].id
    assert len(resp.json()["scrape_task_ids"]) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_different_films_reuses_queued_scrape(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    """文件已有排队中的刮削任务时, 分别录入覆盖它的载荷, 不另建任务."""
    seed = await _seed(repo, tmp_path)
    [(queued, _)] = await repo.submit_scrape_tasks(
        [ScrapePayload(number=NUMBER, media_file_id=seed.old_id, use_cache={CacheKind.metadata})]
    )
    resp = await client.post(seed.url, json={"action": "different_films", "year": 2009})
    assert resp.status_code == 200, resp.text
    assert queued.id is not None and queued.id in resp.json()["scrape_task_ids"]
    task = await repo.get_task(queued.id)
    assert task is not None and task.payload["use_cache"] == ["trans"]


@pytest.mark.asyncio(loop_scope="function")
async def test_different_films_failure_after_queueing_revokes_tasks_and_sibling(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """实测 D: 入队已提交后才失败 (入队调用自己抛出, 不知道做到哪一步): 按入队前后的差别认, 这次建的任务撤掉,
    被覆盖的排队任务恢复原载荷, 新建的空兄弟条目删掉, 审核项回到待处理."""
    seed = await _seed(repo, tmp_path)
    [(queued, _)] = await repo.submit_scrape_tasks(
        [ScrapePayload(number=NUMBER, media_file_id=seed.old_id, use_cache={CacheKind.metadata})]
    )
    original = dict((await repo.get_task(queued.id or 0)).payload)  # type: ignore[union-attr]
    before = await repo.get_duplicate_review(seed.review_id)
    assert before is not None
    real = repo.submit_scrape_tasks

    async def commits_then_fails(*args: object, **kwargs: object):
        await real(*args, **kwargs)  # type: ignore[arg-type]
        raise RuntimeError("boom")

    monkeypatch.setattr(repo, "submit_scrape_tasks", commits_then_fails)
    with pytest.raises(RuntimeError, match="boom"):
        await client.post(seed.url, json={"action": "different_films", "year": 2009})
    tasks = await repo.find_tasks(task_types=[TaskType.SCRAPE])
    assert [t.id for t in tasks] == [queued.id]
    assert dict(tasks[0].payload) == original
    new_media = await repo.get_media_file(seed.new_id)
    assert new_media is not None and new_media.metadata_id == seed.meta_id
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == [""]
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None and review.status is DuplicateReviewStatus.PENDING
    assert (review.resolution, review.updated_at) == (None, before.updated_at)


@pytest.mark.asyncio(loop_scope="function")
async def test_different_films_tasks_exist_only_after_review_resolved(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """排刮削任务时审核项已经标成已处理: worker 认领到任务时, 审核结论已定 (刮削侧凭「审核未结」挡空兄弟条目)."""
    seed = await _seed(repo, tmp_path)
    real = repo.submit_scrape_tasks
    seen: list[object] = []

    async def spy(*args: object, **kwargs: object):
        review = await repo.get_duplicate_review(seed.review_id)
        assert review is not None
        seen.append((review.status, review.resolution))
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(repo, "submit_scrape_tasks", spy)
    resp = await client.post(seed.url, json={"action": "different_films", "year": 2009})
    assert resp.status_code == 200, resp.text
    assert seen == [(DuplicateReviewStatus.RESOLVED, DuplicateResolution.DIFFERENT_FILMS)]


@pytest.mark.asyncio(loop_scope="function")
async def test_different_films_review_failure_touches_nothing(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """标记审核项本身失败: 还没建条目、没改绑定、没排任务, 什么都不用撤."""
    seed = await _seed(repo, tmp_path)

    async def broken(*args: object, **kwargs: object):
        raise RuntimeError("boom")

    async def never(*args: object, **kwargs: object):
        raise AssertionError("审核结论未定前不该入队")

    monkeypatch.setattr(repo, "resolve_duplicate", broken)
    monkeypatch.setattr(repo, "submit_scrape_tasks", never)
    with pytest.raises(RuntimeError, match="boom"):
        await client.post(seed.url, json={"action": "different_films", "year": 2009})
    assert await repo.find_tasks(task_types=[TaskType.SCRAPE]) == []
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == [""]
    new_media = await repo.get_media_file(seed.new_id)
    assert new_media is not None and new_media.metadata_id == seed.meta_id
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None and review.status is DuplicateReviewStatus.PENDING


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("broken_step", ["undo_scrape_submission", "rebind", "delete_metadata", "reopen_duplicate"])
async def test_different_films_undo_keeps_going_past_a_failed_step(
    client: AsyncClient,
    repo: Repository,
    tmp_path: Path,
    stop_worker: None,
    monkeypatch: pytest.MonkeyPatch,
    broken_step: str,
) -> None:
    """撤回的某一步自己也失败: 记日志, 后面的步骤照做; 返回 500, 写明原始原因与没撤成的步骤."""
    seed = await _seed(repo, tmp_path)
    real_submit = repo.submit_scrape_tasks

    async def commits_then_fails(*args: object, **kwargs: object):
        await real_submit(*args, **kwargs)  # type: ignore[arg-type]
        raise RuntimeError("boom")

    async def undo_failure(*args: object, **kwargs: object):
        raise OSError("undo step failed")

    monkeypatch.setattr(repo, "submit_scrape_tasks", commits_then_fails)
    if broken_step == "rebind":
        real_update = repo.update_media_file

        async def rebind_fails(media_id: int, **kwargs: object):
            if kwargs.get("metadata_id") == seed.meta_id:
                raise OSError("undo step failed")
            return await real_update(media_id, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(repo, "update_media_file", rebind_fails)
    else:
        monkeypatch.setattr(repo, broken_step, undo_failure)

    resp = await client.post(seed.url, json={"action": "different_films", "year": 2009})
    assert resp.status_code == 500, resp.text
    assert "boom" in resp.json()["detail"] and "没做成" in resp.json()["detail"]

    tasks = await repo.find_tasks(task_types=[TaskType.SCRAPE])
    assert (tasks != []) is (broken_step == "undo_scrape_submission")
    new_media = await repo.get_media_file(seed.new_id)
    assert new_media is not None
    rows = await repo.list_metadata_by_number(NUMBER)
    if broken_step == "rebind":
        # 文件还绑在兄弟条目上, 兄弟条目因此不是空的, 留着.
        assert [m.variant for m in rows] == ["", "2009"]
        assert new_media.metadata_id == rows[1].id
    else:
        assert new_media.metadata_id == seed.meta_id
        expected = ["", "2009"] if broken_step == "delete_metadata" else [""]
        assert [m.variant for m in rows] == expected
    review = await repo.get_duplicate_review(seed.review_id)
    assert review is not None
    expected_status = (
        DuplicateReviewStatus.RESOLVED if broken_step == "reopen_duplicate" else DuplicateReviewStatus.PENDING
    )
    assert review.status is expected_status


@pytest.mark.asyncio(loop_scope="function")
async def test_different_films_retry_does_not_pile_up_ordinal_siblings(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """variant 落成序号 (年份已被占用) 时, 失败重试不会再多建一个条目."""
    seed = await _seed(repo, tmp_path, variant="2009")
    real = repo.submit_scrape_tasks
    calls = {"n": 0}

    async def flaky(*args: object, **kwargs: object):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(repo, "submit_scrape_tasks", flaky)
    with pytest.raises(RuntimeError, match="boom"):
        await client.post(seed.url, json={"action": "different_films", "year": 2009})
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == ["2009"]
    resp = await client.post(seed.url, json={"action": "different_films", "year": 2009})
    assert resp.status_code == 200, resp.text
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == ["2009", "2"]
