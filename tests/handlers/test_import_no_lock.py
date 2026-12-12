"""旧 NFO 导入不加锁; 重导与带旧 NFO 的刮削只解开没有用户证据的锁 (旧版本导入留下的), 用户加的锁保留."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import RULE_REASON_PREFIX, Metadata, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.db.repo_types import WriteMode
from amane.enums import MetadataField
from amane.lineage.guard import lineage_write
from amane.llm.adjudicator import Choice
from tests.handlers.test_legacy_nfo_import import DatesCrawler, FakeAdjudicator, OnlineCrawler, _handler, _media
from tests.handlers.test_reimport_reset import _first_import, _payload, legacy_lock
from tests.handlers.test_reimport_scope import _locked_release_case, _snapshot

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [None, Choice.NFO, Choice.ONLINE], ids=["pending", "nfo", "online"])
async def test_import_adds_no_locks(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, choice: Choice | None
) -> None:
    """NFO_ONLY (简介: 网上没有) 与 CONFLICT (标题: 待人工 / 选旧 NFO / 选网上) 导入后都不带锁; 值、来源、判定行照旧."""
    media_id = await _media(repo, tmp_path)
    adjudicator = FakeAdjudicator(choice) if choice is not None else None

    await _handler(repo, resource_store, OnlineCrawler(), adjudicator).handle(_payload(media_id, reset=False))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert meta.locked_fields == [] and meta.user_locked_fields == []
    assert meta.plot == "旧简介" and meta.field_sources["plot"] == "local_nfo"
    assert meta.title == ("日本語タイトル" if choice is Choice.ONLINE else "中文标题")
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    [title] = [r.review for r in rows if r.review.field is F.TITLE]
    assert title.status is (NfoReviewStatus.PENDING if choice is None else NfoReviewStatus.LLM)


@pytest.mark.asyncio
async def test_reimport_releases_legacy_lock_left_beside_a_rule_row(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """上一轮留下规则定值行 (发行日期) 与旧版本的导入锁: 没有用户证据, 重导解开并按规则写入实体发售日."""
    media_id = await _locked_release_case(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert "release" in meta.locked_fields and meta.release == "2025-06-17"
    rule_row = NfoFieldReview(
        metadata_id=0,
        field=F.RELEASE,
        status=NfoReviewStatus.LLM,
        choice=NfoReviewChoice.ONLINE,
        nfo_value="2025-06-17",
        online_value="2025-07-24",
        reason=f"{RULE_REASON_PREFIX} 取实体日",
    )
    await repo.replace_nfo_reviews(meta.id, [rule_row])  # 上一轮重导留下的规则定值行

    await _handler(repo, resource_store, DatesCrawler(), None).handle(_payload(media_id, reset=True))

    after = await repo.get_metadata_by_number("ABC-123")
    assert after is not None
    assert after.release == "2025-07-24" and "release" not in after.locked_fields


@pytest.mark.asyncio
async def test_legacy_scrape_without_reset_releases_legacy_lock_too(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """带旧 NFO 的普通重刮 (不「重新开始」) 同样解开导入锁."""
    media_id = await _locked_release_case(repo, resource_store, tmp_path)

    await _handler(repo, resource_store, DatesCrawler(), None).handle(_payload(media_id, reset=False))

    after = await repo.get_metadata_by_number("ABC-123")
    assert after is not None and after.release == "2025-07-24" and "release" not in after.locked_fields


@pytest.mark.asyncio
async def test_plain_scrape_without_legacy_nfo_leaves_locks_alone(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """不带旧 NFO 的刮削遇到锁: 行为不变, 锁与锁住的值都不动."""
    media_id = await _locked_release_case(repo, resource_store, tmp_path)
    plain = _payload(media_id, reset=False).model_copy(update={"legacy_nfo": False})

    await _handler(repo, resource_store, DatesCrawler(), None).handle(plain)

    after = await repo.get_metadata_by_number("ABC-123")
    assert after is not None and "release" in after.locked_fields and after.release == "2025-06-17"


async def _user_lock_title(repo: Repository, meta_id: int, how: str) -> None:
    if how == "edit":
        await repo.update_metadata(meta_id, mode=WriteMode.MANUAL, title="手改标题")
    elif how == "ui_lock":
        await repo.set_metadata_locks(meta_id, {F.TITLE})
    else:
        await repo.choose_field_source(meta_id, F.TITLE, "javdb", "站点标题", payload_sha256=None, keep_locked=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("how", "expected"), [("edit", "手改标题"), ("ui_lock", "中文标题"), ("choose_source", "站点标题")]
)
async def test_user_locks_survive_reimport_with_value_unchanged(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, how: str, expected: str
) -> None:
    media_id = await _first_import(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    await _user_lock_title(repo, meta.id, how)
    before, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.ONLINE))

    await handler.handle(_payload(media_id, reset=True))

    after = await repo.get_metadata(meta.id)
    assert after is not None
    assert after.title == expected and "title" in after.locked_fields and "title" in after.user_locked_fields
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    # 锁住字段的判定行原样保留 (待审行只补一句「已锁定」的原因).
    assert [(str(r.review.field), r.review.status, r.review.nfo_value, r.review.online_value) for r in rows] == [
        (str(r.review.field), r.review.status, r.review.nfo_value, r.review.online_value) for r in before
    ]


@pytest.mark.asyncio
async def test_second_reimport_changes_nothing(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    """幂等: 旧导入锁 (标题) 与用户锁 (简介) 并存, 第一次重导解开前者、保留后者, 第二次重导零变化."""
    media_id = await _first_import(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    await legacy_lock(repo, meta.id, "title", sources={"title": "local_nfo"})
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, plot="手改简介")
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.ONLINE))

    await handler.handle(_payload(media_id, reset=True))
    first = await repo.get_metadata(meta.id)
    first_rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert first is not None
    assert first.title == "日本語タイトル" and first.plot == "手改简介" and first.locked_fields == ["plot"]

    await handler.handle(_payload(media_id, reset=True))
    second = await repo.get_metadata(meta.id)
    second_rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert second is not None
    for name in ("title", "plot", "locked_fields", "user_locked_fields", "field_sources", "actors", "release"):
        assert getattr(second, name) == getattr(first, name), name
    assert _snapshot(second_rows) == _snapshot(first_rows)


@pytest.mark.asyncio
async def test_full_reimport_releases_actors_and_release_locks(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """重导范围为空 (全部字段): 演员与发行日期上的导入锁也解开, 照原来的规则重新取值; 手改过的演员锁保留."""
    media_id = await _locked_release_case(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    async with lineage_write("manual"), repo._session() as session:
        row = await session.get(Metadata, meta.id)
        assert row is not None
        row.actors = ["旧演员"]
        await session.commit()
    await legacy_lock(repo, meta.id, "actors", sources={"actors": "local_nfo"})

    await _handler(repo, resource_store, DatesCrawler(), None).handle(_payload(media_id, reset=True))

    after = await repo.get_metadata_by_number("ABC-123")
    assert after is not None
    assert after.locked_fields == [] and after.release == "2025-07-24"
    assert "旧演员" not in after.actors


@pytest.mark.asyncio
async def test_full_reimport_keeps_user_edited_actors_lock(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _locked_release_case(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, actors=["手改演员"])

    await _handler(repo, resource_store, DatesCrawler(), None).handle(_payload(media_id, reset=True))

    after = await repo.get_metadata_by_number("ABC-123")
    assert after is not None
    assert after.actors == ["手改演员"] and "actors" in after.locked_fields
    assert after.release == "2025-07-24" and "release" not in after.locked_fields  # 其余字段的导入锁照解


@pytest.mark.asyncio
async def test_lock_records_follow_user_actions(repo: Repository) -> None:
    """用户加锁的几条途径都留记录; 程序加锁 / 解锁不留, 锁被去掉记录跟着去."""
    meta = await repo.upsert_metadata("REC-001", title="t", plot="p", studio="s")
    assert meta.id is not None
    got = await repo.set_metadata_locks(meta.id, {F.TITLE})  # 界面设锁
    assert got is not None and got.user_locked_fields == ["title"]
    got = await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, plot="手改")  # 手改随之加锁
    assert got is not None and set(got.user_locked_fields) == {"title", "plot"}
    # 界面整体替换时把现有锁连同新锁发回来: 只有新增的记为用户锁.
    got = await repo.set_metadata_locks(meta.id, {F.TITLE, F.PLOT, F.STUDIO})
    assert got is not None and set(got.user_locked_fields) == {"title", "plot", "studio"}
    got = await repo.set_metadata_locks(meta.id, {F.PLOT})  # 去掉的锁记录跟着去
    assert got is not None and got.locked_fields == ["plot"] and got.user_locked_fields == ["plot"]
    got = await repo.set_metadata_locks(meta.id, {F.PLOT, F.RUNTIME}, by_user=False)  # 程序加的不记
    assert got is not None and got.user_locked_fields == ["plot"]
    got = await repo.choose_field_source(meta.id, F.STUDIO, "dmm", "片商", payload_sha256=None, keep_locked=True)
    assert got is not None and set(got.user_locked_fields) == {"plot", "studio"}
    got = await repo.choose_field_source(meta.id, F.STUDIO, "dmm", "片商", payload_sha256=None, keep_locked=False)
    assert got is not None and "studio" not in got.locked_fields and got.user_locked_fields == ["plot"]
