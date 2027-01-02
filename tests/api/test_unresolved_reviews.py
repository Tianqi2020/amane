"""/reviews: 落盘前确认的汇总、封面待审的处理、演员字段待审的确认."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import col, select

from amane.api.routes import unresolved_reviews
from amane.compilation.kinds import OverlapBasis, OverlapPresence, OverlapRelation
from amane.compilation.models import Judgment, Overlap
from amane.db.models import (
    Actor,
    ActorFieldReview,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
    Library,
    MediaFileStatus,
    NfoFieldReview,
    NfoReviewStatus,
    UnresolvedKind,
)
from amane.db.repos import ActorFieldReviewDraft, ImageFinding
from amane.enums import MetadataField
from tests.helpers import NUMBER_ONLY_TEMPLATE

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient, Response

    from amane.db.repository import Repository


async def _film(repo: Repository, number: str, **fields) -> int:
    meta = await repo.upsert_metadata(number=number, **fields)
    assert meta.id is not None
    return meta.id


async def _scraped(repo: Repository) -> None:
    """演员都当作刮削过, 免得 ``actor_unscraped`` 干扰别的断言."""
    async with repo._write_session() as session:
        for actor in (await session.exec(select(Actor))).all():
            actor.last_scraped_at = datetime.now(UTC)
            session.add(actor)
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_unresolved_list_and_summary(client: AsyncClient, repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"])
    b = await _film(repo, "AAA-002")
    c = await _film(repo, "AAA-003")
    await _scraped(repo)
    # 只用番号的模板: 缺字段也是整理的一道门, 这里只看待审项这一道.
    lib = await repo.create_library(name="l", path="/l", video_template=NUMBER_ONLY_TEMPLATE)
    assert lib.id is not None
    for number, meta_id in (("AAA-001", a), ("AAA-002", b), ("AAA-003", c)):
        await repo.create_media_file(
            lib.id, path=f"/l/{number}.mp4", number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta_id
        )
    await repo.replace_nfo_reviews(
        a,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="x",
                online_value="y",
            )
        ],
    )
    await repo.replace_image_reviews(
        a,
        [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "低清", [{"url": "u", "site": "dmm", "role": "primary"}])],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    body = (await client.get("reviews/unresolved")).json()
    assert body["summary"]["blocked_films"] == 1 and body["summary"]["ready_films"] == 2
    assert body["summary"]["by_kind"] == {"nfo_field": 1, "image": 1}
    assert set(body["summary"]["gate_kinds"]) == {k.value for k in UnresolvedKind} - {
        "actor_unverified",
        "actor_field",
    }  # 只作提示, 不挡
    assert body["total"] == 1
    film = body["films"][0]
    assert (film["number"], film["metadata_id"]) == ("AAA-001", a)
    assert {(i["kind"], i["tab"]) for i in film["items"]} == {("nfo_field", "nfo"), ("image", "images")}
    assert all(i["ref_id"] is not None for i in film["items"])


@pytest.mark.asyncio(loop_scope="function")
async def test_image_review_choose_locks_cover(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="IMG-001", thumb_urls=["http://a/1.jpg", "http://b/2.jpg"])
    assert meta.id is not None
    await repo.replace_image_reviews(
        meta.id,
        [
            ImageFinding(
                ImageReviewKind.COVER_MISMATCH,
                "差别大",
                [
                    {"url": "http://a/1.jpg", "site": "a", "role": "primary", "distance": 0},
                    {"url": "http://b/2.jpg", "site": "b", "role": "other", "distance": 40},
                ],
            )
        ],
        checked=[ImageReviewKind.COVER_MISMATCH],
    )
    listing = (await client.get("reviews/images")).json()
    assert listing["total"] == 1 and listing["items"][0]["number"] == "IMG-001"
    review_id = listing["items"][0]["id"]

    assert (await client.post(f"reviews/images/{review_id}/resolve", json={"action": "choose"})).status_code == 422
    resp = await client.post(f"reviews/images/{review_id}/resolve", json={"action": "choose", "url": "http://x/9.jpg"})
    assert resp.status_code == 422
    resp = await client.post(f"reviews/images/{review_id}/resolve", json={"action": "choose", "url": "http://b/2.jpg"})
    assert resp.status_code == 200 and resp.json()["resolution"] == "chosen"
    after = await repo.get_metadata(meta.id)
    assert after is not None
    assert after.thumb_urls == ["http://b/2.jpg", "http://a/1.jpg"] and "thumb_urls" in after.locked_fields
    # 结案后不再出现在待审里, 重复处理 409.
    assert (await client.get("reviews/images")).json()["total"] == 0
    assert (await client.post(f"reviews/images/{review_id}/resolve", json={"action": "keep"})).status_code == 409
    assert (await client.get("reviews/unresolved")).json()["total"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_image_review_keep_and_missing(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="IMG-002", thumb_urls=["http://a/1.jpg"])
    assert meta.id is not None
    await repo.replace_image_reviews(
        meta.id,
        [
            ImageFinding(
                ImageReviewKind.LOW_RESOLUTION, "低清", [{"url": "http://a/1.jpg", "site": "a", "role": "primary"}]
            )
        ],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    review_id = (await client.get("reviews/images")).json()["items"][0]["id"]
    resp = await client.post(f"reviews/images/{review_id}/resolve", json={"action": "keep"})
    assert resp.status_code == 200 and resp.json()["resolution"] == "kept"
    after = await repo.get_metadata(meta.id)
    assert after is not None and "thumb_urls" not in after.locked_fields
    assert (await client.post("reviews/images/9999/resolve", json={"action": "keep"})).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_field_resolve(client: AsyncClient, repo: Repository) -> None:
    film = await _film(repo, "AAA-001", actors=["甲"])
    await _scraped(repo)
    lib = await repo.create_library(name="l", path="/l")
    assert lib.id is not None
    await repo.create_media_file(
        lib.id, path="/l/AAA-001.mp4", number="AAA-001", status=MediaFileStatus.SCRAPED, metadata_id=film
    )
    async with repo._session() as session:
        actor_id = (await session.exec(select(Actor.id).where(col(Actor.name) == "甲"))).one()
    assert actor_id is not None
    await repo.replace_actor_field_reviews(
        actor_id,
        [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, {"1990-01-01": ["a"]}, None, "分歧")],
    )
    # 演员字段待审只作提示, 不进「落盘前确认」; 待审行仍在演员字段审核里, 照旧能处理
    assert (await client.get("reviews/unresolved")).json()["total"] == 0
    review = (await repo.list_actor_field_reviews(status=ActorFieldReviewStatus.PENDING))[0]
    item = {"ref_id": review.id}
    resp = await client.post(f"reviews/actor-field/{item['ref_id']}/resolve")
    assert resp.status_code == 200 and resp.json()["status"] == "resolved"
    assert (await client.post("reviews/actor-field/9999/resolve")).status_code == 404
    assert (await client.post(f"reviews/actor-field/{item['ref_id']}/resolve")).status_code == 409


@pytest.fixture(autouse=True)
def _no_crop(monkeypatch: pytest.MonkeyPatch):
    """默认当场裁不出海报 (不去真请求假网址); 要裁出来的用例自己再改."""

    async def none(*args, **kwargs):
        return None

    monkeypatch.setattr("amane.api.routes.unresolved_reviews.crop_poster_from_cover", none)


def _finding(kind: ImageReviewKind, *urls: str) -> ImageFinding:
    return ImageFinding(
        kind, "r", [{"url": u, "site": "s", "role": "primary" if i == 0 else "other"} for i, u in enumerate(urls)]
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_choose_drops_posters_derived_from_old_cover_and_settles_siblings(
    client: AsyncClient, repo: Repository
) -> None:
    derived = "/api/resources/abcdef0123456789"  # 旧封面裁出来的内部海报
    remote = "http://site/poster.jpg"
    meta = await repo.upsert_metadata(
        number="IMG-003", thumb_urls=["http://a/1.jpg", "http://b/2.jpg"], poster_urls=[derived, remote]
    )
    assert meta.id is not None
    await repo.replace_image_reviews(
        meta.id,
        [
            _finding(ImageReviewKind.COVER_MISMATCH, "http://a/1.jpg", "http://b/2.jpg"),
            _finding(ImageReviewKind.LOW_RESOLUTION, "http://a/1.jpg", "http://b/2.jpg"),
        ],
        checked=[ImageReviewKind.COVER_MISMATCH, ImageReviewKind.LOW_RESOLUTION],
    )
    items = (await client.get("reviews/images")).json()["items"]
    first = next(i for i in items if i["kind"] == "cover_mismatch")
    resp = await client.post(
        f"reviews/images/{first['id']}/resolve", json={"action": "choose", "url": "http://b/2.jpg"}
    )
    assert resp.status_code == 200
    after = await repo.get_metadata(meta.id)
    assert after is not None
    assert after.poster_urls == [remote]  # 内部派生的海报清掉, 整理时从新封面重裁
    assert "poster_urls" not in after.locked_fields
    # 同一部片的另一条待审随之结案, 记原因
    assert (await client.get("reviews/images")).json()["total"] == 0
    other = await repo.get_image_review(next(i["id"] for i in items if i["kind"] == "low_resolution"))
    assert other is not None and other.resolution is ImageReviewResolution.SUPERSEDED and other.note


@pytest.mark.asyncio(loop_scope="function")
async def test_local_differs_actions(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="IMG-004", thumb_urls=["http://a/1.jpg"])
    assert meta.id is not None
    await repo.replace_image_reviews(
        meta.id,
        [_finding(ImageReviewKind.LOCAL_DIFFERS, "http://a/1.jpg", "/local/fanart.jpg")],
        checked=[ImageReviewKind.LOCAL_DIFFERS],
    )
    review_id = (await client.get("reviews/images")).json()["items"][0]["id"]
    # 「保持现状」对这一类意思含糊 (整理会换掉本地图), 不再接受; 低清等别的类不能选保留本地图
    assert (await client.post(f"reviews/images/{review_id}/resolve", json={"action": "keep"})).status_code == 422
    resp = await client.post(f"reviews/images/{review_id}/resolve", json={"action": "keep_local"})
    assert resp.status_code == 200 and resp.json()["resolution"] == "keep_local"
    assert await repo.keeps_local_image(meta.id)
    other = await repo.upsert_metadata(number="IMG-005", thumb_urls=["http://a/1.jpg"])
    assert other.id is not None
    await repo.replace_image_reviews(
        other.id, [_finding(ImageReviewKind.LOW_RESOLUTION, "http://a/1.jpg")], checked=[ImageReviewKind.LOW_RESOLUTION]
    )
    rid = (await client.get("reviews/images")).json()["items"][0]["id"]
    assert (await client.post(f"reviews/images/{rid}/resolve", json={"action": "keep_local"})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_choose_crops_and_locks_poster_from_new_cover(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    cropped_from: list[str] = []

    async def crop(url, *args, **kwargs):
        cropped_from.append(url)
        return "/api/resources/cropped0123456789"

    monkeypatch.setattr("amane.api.routes.unresolved_reviews.crop_poster_from_cover", crop)
    meta = await repo.upsert_metadata(
        number="IMG-006",
        thumb_urls=["http://a/1.jpg", "http://b/2.jpg"],
        poster_urls=["/api/resources/oldoldold0123456", "http://a/p.jpg", "http://c/p.jpg"],
        raw={"a": {"poster_urls": ["http://a/p.jpg"]}},
    )
    assert meta.id is not None
    await repo.replace_image_reviews(
        meta.id,
        [_finding(ImageReviewKind.COVER_MISMATCH, "http://a/1.jpg", "http://b/2.jpg")],
        checked=[ImageReviewKind.COVER_MISMATCH],
    )
    rid = (await client.get("reviews/images")).json()["items"][0]["id"]
    resp = await client.post(f"reviews/images/{rid}/resolve", json={"action": "choose", "url": "http://b/2.jpg"})
    assert resp.status_code == 200 and cropped_from == ["http://b/2.jpg"]
    after = await repo.get_metadata(meta.id)
    assert after is not None
    assert after.poster_urls == ["/api/resources/cropped0123456789"]
    assert {"poster_urls", "thumb_urls"} <= set(after.locked_fields)


@pytest.mark.asyncio(loop_scope="function")
async def test_choose_fallback_drops_posters_of_the_old_primary_site(client: AsyncClient, repo: Repository) -> None:
    """当场裁不了: 丢掉旧封面派生的海报和与原主选封面同站的外链海报, 别站的保留."""
    meta = await repo.upsert_metadata(
        number="IMG-007",
        thumb_urls=["http://a/1.jpg", "http://b/2.jpg"],
        poster_urls=["/api/resources/oldoldold0123456", "http://s/p.jpg", "http://c/p.jpg"],
        raw={"s": {"poster_urls": ["http://s/p.jpg"]}},
    )
    assert meta.id is not None
    review = _finding(ImageReviewKind.COVER_MISMATCH, "http://a/1.jpg", "http://b/2.jpg")
    review.candidates[0]["site"] = "s"
    await repo.replace_image_reviews(meta.id, [review], checked=[ImageReviewKind.COVER_MISMATCH])
    rid = (await client.get("reviews/images")).json()["items"][0]["id"]
    await client.post(f"reviews/images/{rid}/resolve", json={"action": "choose", "url": "http://b/2.jpg"})
    after = await repo.get_metadata(meta.id)
    assert after is not None and after.poster_urls == ["http://c/p.jpg"]
    assert "poster_urls" not in after.locked_fields


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_apply_reopens_the_claimed_review(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """先认领再写影片; 写影片失败时这条退回待审 (不能留下「已结案但封面没换」)."""
    meta = await repo.upsert_metadata(number="IMG-008", thumb_urls=["http://a/1.jpg", "http://b/2.jpg"])
    assert meta.id is not None
    await repo.replace_image_reviews(
        meta.id,
        [
            _finding(ImageReviewKind.COVER_MISMATCH, "http://a/1.jpg", "http://b/2.jpg"),
            _finding(ImageReviewKind.LOW_RESOLUTION, "http://a/1.jpg", "http://b/2.jpg"),
        ],
        checked=[ImageReviewKind.COVER_MISMATCH, ImageReviewKind.LOW_RESOLUTION],
    )

    async def boom(*args, **kwargs):
        raise RuntimeError("write failed")

    monkeypatch.setattr("amane.api.routes.unresolved_reviews._apply_chosen_cover", boom)
    items = (await client.get("reviews/images")).json()["items"]
    with pytest.raises(RuntimeError):
        await client.post(
            f"reviews/images/{items[0]['id']}/resolve", json={"action": "choose", "url": "http://b/2.jpg"}
        )
    assert (await client.get("reviews/images")).json()["total"] == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_confirm_computes_missing_fingerprint(client: AsyncClient, repo: Repository) -> None:
    """旧行指纹为空: 确认时按当前候选当场算出来存上."""
    await _film(repo, "AAA-009", actors=["甲"])
    await _scraped(repo)
    async with repo._session() as session:
        actor_id = (await session.exec(select(Actor.id).where(col(Actor.name) == "甲"))).one()
    assert actor_id is not None
    await repo.replace_actor_field_reviews(
        actor_id, [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, {"1990-01-01": ["a"]}, None, "x")]
    )
    review = (await repo.list_actor_field_reviews(status=ActorFieldReviewStatus.PENDING))[0]
    async with repo._write_session() as session:
        row = await session.get(ActorFieldReview, review.id)
        assert row is not None
        row.fingerprint = ""
        session.add(row)
        await session.commit()
    assert review.id is not None
    assert (await client.post(f"reviews/actor-field/{review.id}/resolve")).status_code == 200
    async with repo._session() as session:
        stored = await session.get(ActorFieldReview, review.id)
    assert stored is not None and stored.fingerprint != ""


async def _blocked_film(repo: Repository, number: str, *, with_file: bool = True) -> tuple[int, int | None]:
    """一部有「NFO 字段冲突」待审的影片; 返回 (影片 id, 文件 id)."""
    meta_id = await _film(repo, number)
    await repo.replace_nfo_reviews(
        meta_id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="x",
                online_value="y",
            )
        ],
    )
    if not with_file:
        return meta_id, None
    async with repo._session() as session:
        lib = (await session.exec(select(Library).where(col(Library.name) == "l"))).first()
    lib_id = lib.id if lib is not None else (await repo.create_library(name="l", path="/l")).id
    assert lib_id is not None
    media = await repo.create_media_file(
        lib_id, path=f"/l/{number}.mp4", number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta_id
    )
    return meta_id, media.id


@pytest.mark.asyncio(loop_scope="function")
async def test_release_gate_and_reblock_on_new_item(client: AsyncClient, repo: Repository) -> None:
    from amane.handlers.unresolved import unresolved_gate

    a, _ = await _blocked_film(repo, "REL-001")
    kinds = frozenset(UnresolvedKind)
    assert await unresolved_gate(repo, a, kinds) != []
    long = await client.post("reviews/unresolved/release", json={"metadata_ids": [a], "note": "长" * 201})
    assert long.status_code == 422  # (fork) 备注限 200 字
    r = await client.post("reviews/unresolved/release", json={"metadata_ids": [a], "note": "看过了"})
    assert r.json() == {"released": [a], "skipped": []}
    assert await unresolved_gate(repo, a, kinds) == []  # 放行
    body = (await client.get("reviews/unresolved")).json()
    assert body["summary"]["blocked_films"] == 0 and body["summary"]["released_films"] == 1
    film = body["films"][0]
    assert (film["release"], film["release_note"]) == ("released", "看过了")
    assert (await client.get("reviews/unresolved", params={"release": "blocked"})).json()["total"] == 0
    assert (await client.get("reviews/unresolved", params={"release": "released"})).json()["total"] == 1
    # 放行后出现新的未决项: 照样挡下, 界面标出新出现的
    await repo.replace_image_reviews(
        a,
        [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "低清", [{"url": "u", "site": "dmm", "role": "primary"}])],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    assert [i.kind for i in await unresolved_gate(repo, a, kinds)] == [UnresolvedKind.NFO_FIELD, UnresolvedKind.IMAGE]
    body = (await client.get("reviews/unresolved", params={"release": "blocked"})).json()
    assert body["total"] == 1 and body["films"][0]["release"] == "reopened"
    assert {i["kind"]: i["after_release"] for i in body["films"][0]["items"]} == {"nfo_field": False, "image": True}
    # 再放行一次换成新快照
    assert (await client.post("reviews/unresolved/release", json={"metadata_ids": [a]})).json()["released"] == [a]
    assert await unresolved_gate(repo, a, kinds) == []
    # 撤销放行: 又挡下
    assert (await client.delete(f"reviews/unresolved/release/{a}")).status_code == 200
    assert await unresolved_gate(repo, a, kinds) != []
    assert (await client.delete(f"reviews/unresolved/release/{a}")).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_release_many_at_once(client: AsyncClient, repo: Repository) -> None:
    a, _ = await _blocked_film(repo, "REL-001")
    b, _ = await _blocked_film(repo, "REL-002")
    clean = await _film(repo, "REL-003")
    r = await client.post("reviews/unresolved/release", json={"metadata_ids": [a, b, clean, 99999]})
    assert r.json() == {"released": [a, b], "skipped": sorted([clean, 99999])}
    body = (await client.get("reviews/unresolved")).json()
    assert (body["summary"]["blocked_films"], body["summary"]["released_films"]) == (0, 2)


async def _record_blocked_organize(repo: Repository, *paths: str) -> None:
    from amane.db.models import Task, TaskStatus, TaskType

    conflicts = [{"path": p, "target": "", "reason": "unresolved_reviews", "detail": "x"} for p in paths]
    async with repo._write_session() as session:
        session.add(Task(type=TaskType.ORGANIZE, status=TaskStatus.DONE, payload={}, result={"conflicts": conflicts}))
        await session.commit()


async def _queued_files(repo: Repository) -> list[int]:
    from amane.db.models import TaskStatus, TaskType

    tasks = await repo.list_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.ORGANIZE])
    return sorted(i for t in tasks for i in t.payload["media_file_ids"])


async def _requeue_seen(client: AsyncClient) -> Response:
    """界面的两步: 预演, 再带着预演给出的文件真排; 预演为空时界面不再发请求, 这里带一个不存在的 id."""
    preview = (await client.post("reviews/unresolved/requeue-organize")).json()
    return await client.post(
        "reviews/unresolved/requeue-organize",
        params={"dry_run": "false", "confirm": "true"},
        json={"media_file_ids": preview["media_file_ids"] or [0]},
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_requeue_leaves_files_released_after_preview(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """预演之后才放行的片不在用户确认过的那一批里, 不排; 不带文件清单的真排返回 422."""
    await client.post("tasks/worker/hold", json={"types": ["organize"]})
    a, fa = await _blocked_film(repo, "SEEN-001")
    b, fb = await _blocked_film(repo, "SEEN-002")
    await _record_blocked_organize(repo, "/l/SEEN-001.mp4", "/l/SEEN-002.mp4")
    await client.post("reviews/unresolved/release", json={"metadata_ids": [a]})
    preview = (await client.post("reviews/unresolved/requeue-organize")).json()
    assert preview["media_file_ids"] == [fa]
    await client.post("reviews/unresolved/release", json={"metadata_ids": [b]})
    real = {"dry_run": "false", "confirm": "true"}
    assert (await client.post("reviews/unresolved/requeue-organize", params=real)).status_code == 422
    r = await client.post(
        "reviews/unresolved/requeue-organize", params=real, json={"media_file_ids": preview["media_file_ids"]}
    )
    assert r.json()["queued_files"] == 1
    assert await _queued_files(repo) == [fa] and fb != fa


@pytest.mark.asyncio(loop_scope="function")
async def test_requeue_after_settings_change_and_manual_release(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """改设置关掉一类后、或人工放行后, 点「重新整理」排上被挡过的文件; 仍被挡的不排; 重复点不重复排; 不看库的自动整理开关."""
    await client.post("tasks/worker/hold", json={"types": ["organize"]})  # 排进去的整理留在队列里, 不被 worker 认领
    a, fa = await _blocked_film(repo, "REQ-001")
    _, fb = await _blocked_film(repo, "REQ-002")
    assert fa is not None and fb is not None
    await _record_blocked_organize(repo, "/l/REQ-001.mp4", "/l/REQ-002.mp4")
    r = await _requeue_seen(client)
    assert r.json()["queued_files"] == 0 and await _queued_files(repo) == []  # 都还挡着
    # 人工放行 a
    await client.post("reviews/unresolved/release", json={"metadata_ids": [a]})
    r = await _requeue_seen(client)
    assert r.json()["queued_files"] == 1 and await _queued_files(repo) == [fa]
    assert (await _requeue_seen(client)).json()["queued_files"] == 0  # 去重
    # 改设置关掉「NFO 字段冲突」: b 也放行
    assert (await client.patch("config", json={"nfo": {"gate_disabled_kinds": ["nfo_field"]}})).status_code == 200
    r = await _requeue_seen(client)
    assert r.json()["queued_files"] == 1 and await _queued_files(repo) == sorted([fa, fb])


@pytest.mark.asyncio(loop_scope="function")
async def test_requeue_reports_held_organize(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    """整理被搁置 (held_types 含 organize) 时照样排进队列, 但提示要到任务页放行."""
    a, fa = await _blocked_film(repo, "REQ-001")
    await _record_blocked_organize(repo, "/l/REQ-001.mp4")
    await client.post("reviews/unresolved/release", json={"metadata_ids": [a]})
    await client.post("tasks/worker/hold", json={"types": ["organize"]})
    body = (await _requeue_seen(client)).json()
    assert body["queued_files"] == 1 and body["organize_held"] is True
    assert await _queued_files(repo) == [fa]
    await client.post("tasks/worker/release", json={"types": ["organize"]})
    assert (await _requeue_seen(client)).json()["organize_held"] is False


@pytest.mark.asyncio(loop_scope="function")
async def test_release_survives_rescan_but_not_content_change(client: AsyncClient, repo: Repository) -> None:
    """放行的身份按内容定: 重刮 / 重新扫描换了审核行 id, 同样的问题仍然放行; 取值变了就是新问题, 重新挡住."""
    from amane.handlers.unresolved import unresolved_gate

    a, _ = await _blocked_film(repo, "KEY-001")
    kinds = frozenset(UnresolvedKind)
    await client.post("reviews/unresolved/release", json={"metadata_ids": [a]})
    assert await unresolved_gate(repo, a, kinds) == []

    def review(online: str) -> NfoFieldReview:
        return NfoFieldReview(
            metadata_id=0, field=MetadataField.TITLE, status=NfoReviewStatus.PENDING, nfo_value="x", online_value=online
        )

    for _ in range(2):  # 重刮: 旧行删掉重建, 行 id 变了
        await repo.replace_nfo_reviews(a, [review("y")])
        assert await unresolved_gate(repo, a, kinds) == []
    await repo.replace_nfo_reviews(a, [review("z")])  # 网上取值变了
    assert [i.kind for i in await unresolved_gate(repo, a, kinds)] == [UnresolvedKind.NFO_FIELD]


@pytest.mark.asyncio(loop_scope="function")
async def test_release_reblocks_when_in_place_review_changes(client: AsyncClient, repo: Repository) -> None:
    """封面待审是原地更新同一行: 放行后候选变了 (指纹变了) 要重新挡住."""
    from amane.handlers.unresolved import unresolved_gate

    film = await _film(repo, "KEY-002", actors=["甲"])
    await _scraped(repo)
    kinds = frozenset(UnresolvedKind)
    kind = ImageReviewKind.LOW_RESOLUTION
    await repo.replace_image_reviews(film, [_finding(kind, "a", "b")], checked=[kind])
    assert len(await unresolved_gate(repo, film, kinds)) == 1
    await client.post("reviews/unresolved/release", json={"metadata_ids": [film]})
    assert await unresolved_gate(repo, film, kinds) == []
    # 同一行候选变了
    await repo.replace_image_reviews(film, [_finding(kind, "a", "c")], checked=[kind])
    assert {i.kind for i in await unresolved_gate(repo, film, kinds)} == {UnresolvedKind.IMAGE}
    state = (await repo.organize_gate_states([film], kinds))[film]
    assert [i.kind for i in state.new_items] == [UnresolvedKind.IMAGE]


@pytest.mark.asyncio(loop_scope="function")
async def test_requeue_dry_run_only_counts(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    await client.post("tasks/worker/hold", json={"types": ["organize"]})
    a, _ = await _blocked_film(repo, "DRY-001")
    await _record_blocked_organize(repo, "/l/DRY-001.mp4")
    await client.post("reviews/unresolved/release", json={"metadata_ids": [a]})
    body = (await client.post("reviews/unresolved/requeue-organize", params={"dry_run": "true"})).json()
    assert (body["queued_files"], body["films"], body["dry_run"], body["organize_held"]) == (1, 1, True, True)
    assert await _queued_files(repo) == []  # 只数, 没排
    assert (await _requeue_seen(client)).json()["queued_files"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_requeue_defaults_to_preview_and_real_run_needs_confirm(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """排整理只由用户发起: 空请求只预演不排; 只传 dry_run=false 不带 confirm 返回 422, 也不排."""
    a, _ = await _blocked_film(repo, "CNF-001")
    await _record_blocked_organize(repo, "/l/CNF-001.mp4")
    await client.post("reviews/unresolved/release", json={"metadata_ids": [a]})
    body = (await client.post("reviews/unresolved/requeue-organize")).json()
    assert (body["queued_files"], body["dry_run"]) == (1, True)
    assert await _queued_files(repo) == []
    r = await client.post("reviews/unresolved/requeue-organize", params={"dry_run": "false"})
    assert r.status_code == 422
    assert await _queued_files(repo) == []


_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478"
    "9c6360606060000000050001a5f645400000000049454e44ae426082"
)


async def _local_review(repo: Repository, path: str) -> int:
    meta = await repo.upsert_metadata("LOCAL-1", thumb_urls=["http://x/a.jpg"])
    assert meta.id is not None
    await repo.replace_image_reviews(
        meta.id,
        [
            ImageFinding(
                ImageReviewKind.LOCAL_DIFFERS,
                "已有本地封面与新图差别很大",
                [
                    {"url": "http://x/a.jpg", "site": "dmm", "role": "primary", "width": 800, "height": 538},
                    {"url": path, "site": "", "role": "local", "width": 1, "height": 1},
                ],
            )
        ],
        checked=[ImageReviewKind.LOCAL_DIFFERS],
    )
    rows, _ = await repo.page_image_reviews(metadata_id=meta.id)
    assert rows[0].review.id is not None
    return rows[0].review.id


@pytest.mark.asyncio(loop_scope="function")
async def test_local_image_is_served_only_from_library_roots(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    """本地已有的图经后端只读返回 (浏览器打不开本地 / UNC 路径); 库根目录外、非图片、请求给路径都不行."""
    root = tmp_path / "lib"
    folder = root / "ABC-001"
    folder.mkdir(parents=True)
    await repo.create_library(name="lib", path=str(root))
    cover = folder / "ABC-001-fanart.jpg"
    cover.write_bytes(_PNG)  # 扩展名是 jpg, 内容按文件头判定
    ok = await client.get(f"reviews/images/{await _local_review(repo, str(cover))}/local")
    assert ok.status_code == 200 and ok.content == _PNG
    assert ok.headers["content-type"] == "image/png" and ok.headers["x-content-type-options"] == "nosniff"

    outside = tmp_path / "secret.jpg"
    outside.write_bytes(_PNG)
    assert (await client.get(f"reviews/images/{await _local_review(repo, str(outside))}/local")).status_code == 403
    # ``..`` 绕出库根目录
    sneaky = str(folder / ".." / ".." / "secret.jpg")
    assert (await client.get(f"reviews/images/{await _local_review(repo, sneaky)}/local")).status_code == 403
    text = folder / "notes.txt"
    text.write_text("not an image", encoding="utf-8")
    assert (await client.get(f"reviews/images/{await _local_review(repo, str(text))}/local")).status_code == 415
    missing = folder / "gone.jpg"
    assert (await client.get(f"reviews/images/{await _local_review(repo, str(missing))}/local")).status_code == 404
    assert (await client.get("reviews/images/99999/local")).status_code == 404
    # 只认审核行里存的路径: 请求里带 path 参数没有用
    review_id = await _local_review(repo, str(cover))
    extra = await client.get(f"reviews/images/{review_id}/local", params={"path": str(outside)})
    assert extra.status_code == 200 and extra.content == _PNG


def _group_findings() -> list[ImageFinding]:
    """DTSL-001 的形态: 同一部片的「差别太大」与「与已有图片不同」两条, 主选相同."""
    return [
        ImageFinding(
            ImageReviewKind.COVER_MISMATCH,
            "差别大",
            [
                {"url": "http://a/p.jpg", "site": "javbus", "role": "primary", "width": 423, "height": 600},
                {
                    "url": "http://b/w.jpg",
                    "site": "dmm",
                    "role": "other",
                    "width": 1920,
                    "height": 1080,
                    "distance": 32,
                },
            ],
        ),
        ImageFinding(
            ImageReviewKind.LOCAL_DIFFERS,
            "本地图不同",
            [
                {
                    "url": "http://a/p.jpg",
                    "site": "javbus",
                    "role": "primary",
                    "width": 423,
                    "height": 600,
                    "distance": 30,
                },
                {"url": "/lib/fanart.jpg", "site": "", "role": "local", "width": 800, "height": 450, "distance": 30},
            ],
        ),
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_image_groups_merge_rows_of_one_film(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="IMG-G1", thumb_urls=["http://a/p.jpg", "http://b/w.jpg"])
    other = await repo.upsert_metadata(number="IMG-G2", thumb_urls=["http://a/1.jpg"])
    assert meta.id is not None and other.id is not None
    kinds = [ImageReviewKind.COVER_MISMATCH, ImageReviewKind.LOCAL_DIFFERS]
    await repo.replace_image_reviews(meta.id, _group_findings(), checked=kinds)
    await repo.replace_image_reviews(
        other.id, [_finding(ImageReviewKind.LOW_RESOLUTION, "http://a/1.jpg")], checked=[ImageReviewKind.LOW_RESOLUTION]
    )
    body = (await client.get("reviews/images/groups")).json()
    assert body["total"] == 2 and [g["number"] for g in body["items"]] == ["IMG-G1", "IMG-G2"]  # 总数按片
    group = body["items"][0]
    assert {i["kind"] for i in group["issues"]} == {"cover_mismatch", "local_differs"}
    # 主选只列一次; 各站、本地图都在 (本地图带出处审核行编号)
    assert [(c["role"], c["url"]) for c in group["candidates"]] == [
        ("primary", "http://a/p.jpg"),
        ("other", "http://b/w.jpg"),
        ("local", "/lib/fanart.jpg"),
    ]
    local = group["candidates"][2]
    assert local["review_id"] == next(i["id"] for i in group["issues"] if i["kind"] == "local_differs")
    # 分页按片
    page = (await client.get("reviews/images/groups", params={"limit": 1, "offset": 1})).json()
    assert page["total"] == 2 and [g["number"] for g in page["items"]] == ["IMG-G2"]
    assert (await client.get("reviews/images/groups", params={"metadata_id": meta.id})).json()["total"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_group_choose_settles_every_row_at_once(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="IMG-G3", thumb_urls=["http://a/p.jpg", "http://b/w.jpg"])
    assert meta.id is not None
    await repo.replace_image_reviews(
        meta.id, _group_findings(), checked=[ImageReviewKind.COVER_MISMATCH, ImageReviewKind.LOCAL_DIFFERS]
    )
    url = f"reviews/images/groups/{meta.id}/resolve"
    assert (await client.post(url, json={"action": "choose"})).status_code == 422
    assert (
        await client.post(url, json={"action": "choose", "url": "/lib/fanart.jpg"})
    ).status_code == 422  # 本地图不能当候选
    assert (await client.post(url, json={"action": "choose", "url": "http://x/none.jpg"})).status_code == 422
    resp = await client.post(url, json={"action": "choose", "url": "http://b/w.jpg"})
    assert resp.status_code == 200 and len(resp.json()["resolved"]) == 2
    after = await repo.get_metadata(meta.id)
    assert after is not None and after.thumb_urls[0] == "http://b/w.jpg" and "thumb_urls" in after.locked_fields
    assert (await client.get("reviews/images/groups")).json()["total"] == 0
    assert (await client.get("reviews/unresolved")).json()["total"] == 0
    resolved = (await client.get("reviews/images/groups", params={"pending": False})).json()
    assert resolved["total"] == 1 and {i["resolution"] for i in resolved["items"][0]["issues"]} == {
        "chosen",
        "superseded",
    }
    assert (await client.post(url, json={"action": "keep_local"})).status_code == 409  # 已处理


@pytest.mark.asyncio(loop_scope="function")
async def test_group_keep_actions_follow_the_local_differs_rule(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="IMG-G4", thumb_urls=["http://a/p.jpg", "http://b/w.jpg"])
    plain = await repo.upsert_metadata(number="IMG-G5", thumb_urls=["http://a/1.jpg"])
    assert meta.id is not None and plain.id is not None
    await repo.replace_image_reviews(
        meta.id, _group_findings(), checked=[ImageReviewKind.COVER_MISMATCH, ImageReviewKind.LOCAL_DIFFERS]
    )
    await repo.replace_image_reviews(
        plain.id, [_finding(ImageReviewKind.LOW_RESOLUTION, "http://a/1.jpg")], checked=[ImageReviewKind.LOW_RESOLUTION]
    )
    # 有「与已有图片不同」: 不能只「保持现状」; 没有的片不能选保留本地图
    assert (await client.post(f"reviews/images/groups/{meta.id}/resolve", json={"action": "keep"})).status_code == 422
    assert (
        await client.post(f"reviews/images/groups/{plain.id}/resolve", json={"action": "keep_local"})
    ).status_code == 422
    assert (await client.post(f"reviews/images/groups/{plain.id}/resolve", json={"action": "keep"})).status_code == 200
    resp = await client.post(f"reviews/images/groups/{meta.id}/resolve", json={"action": "keep_local"})
    assert resp.status_code == 200 and len(resp.json()["resolved"]) == 2
    assert await repo.keeps_local_image(meta.id)
    rows = (await repo.page_image_reviews(metadata_id=meta.id))[0]
    assert {r.review.resolution for r in rows} == {ImageReviewResolution.KEEP_LOCAL, ImageReviewResolution.KEPT}
    assert (await client.get("reviews/images/groups")).json()["total"] == 0


@pytest.mark.parametrize("action", ["keep", "choose"])
@pytest.mark.asyncio(loop_scope="function")
async def test_group_resolve_leaves_reviews_that_arrive_meanwhile(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """整组处理读完待审之后新出的问题, 用户没看到: 留着待审."""
    meta = await _film(repo, "IMG-G6", thumb_urls=["http://a/p.jpg"])
    await repo.replace_image_reviews(
        meta, [_finding(ImageReviewKind.LOW_RESOLUTION, "http://a/p.jpg")], checked=[ImageReviewKind.LOW_RESOLUTION]
    )
    read = repo.pending_image_reviews
    added: list[bool] = []

    async def read_then_add(metadata_id: int) -> list[Any]:
        rows = await read(metadata_id)
        if not added:
            added.append(True)
            await repo.replace_image_reviews(
                meta,
                [_finding(ImageReviewKind.COVER_MISMATCH, "http://a/p.jpg")],
                checked=[ImageReviewKind.COVER_MISMATCH],
            )
        return rows

    monkeypatch.setattr(repo, "pending_image_reviews", read_then_add)
    resp = await client.post(f"reviews/images/groups/{meta}/resolve", json={"action": action, "url": "http://a/p.jpg"})

    assert resp.status_code == 200, resp.text
    assert len(resp.json()["resolved"]) == 1
    assert [row.kind for row in await read(meta)] == [ImageReviewKind.COVER_MISMATCH]


@pytest.mark.parametrize("by_group", [False, True], ids=["单条", "整组"])
@pytest.mark.asyncio(loop_scope="function")
async def test_review_changed_while_applying_is_a_conflict(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch, by_group: bool
) -> None:
    """(fork) 认领之后这一行被别处改了状态: 报 409 (不是 404), 不盖掉别处的状态."""
    meta = await repo.upsert_metadata(number="IMG-409", thumb_urls=["http://a/1.jpg"])
    assert meta.id is not None
    candidates = [{"url": "http://b/2.jpg", "site": "b", "role": "other"}]
    await repo.replace_image_reviews(
        meta.id,
        [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "低清", candidates)],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    review_id = (await client.get("reviews/images")).json()["items"][0]["id"]

    async def apply(*_: object) -> None:
        await repo.reopen_image_review(review_id)  # 别处把它退回了待审

    monkeypatch.setattr(unresolved_reviews, "_apply_chosen_cover", apply)
    path = f"reviews/images/groups/{meta.id}/resolve" if by_group else f"reviews/images/{review_id}/resolve"
    resp = await client.post(path, json={"action": "choose", "url": "http://b/2.jpg"})
    assert resp.status_code == 409
    row = await repo.get_image_review(review_id)
    assert row is not None and row.status is ImageReviewStatus.PENDING


@pytest.mark.asyncio(loop_scope="function")
async def test_summary_lists_discard_entering_and_leaving(
    client: AsyncClient, repo: Repository, app: FastAPI, tmp_path: Path
) -> None:
    """(fork) 落盘前确认列出这次整理会移进待弃置的片, 和标记已撤、会移回的片."""
    root, discard = tmp_path / "2D单集", tmp_path / "待弃置单集"
    source = await _film(repo, "SRC-001")
    entering = await _film(repo, "XYZ-001")
    stale = await _film(repo, "XYZ-002")
    normal = await repo.create_library(name="2D单集", path=str(root), video_template=NUMBER_ONLY_TEMPLATE)
    aside = await repo.create_library(name="待弃置", path=str(discard), video_template=NUMBER_ONLY_TEMPLATE)
    for library, number, meta_id, folder in ((normal, "XYZ-001", entering, root), (aside, "XYZ-002", stale, discard)):
        assert library.id is not None
        await repo.create_media_file(
            library.id,
            path=str(folder / f"{number}.mp4"),
            number=number,
            status=MediaFileStatus.SCRAPED,
            metadata_id=meta_id,
        )
    overlap = Overlap(
        entering, source, "SRC-001", OverlapPresence.CANDIDATE, OverlapRelation.RECUT_OF, OverlapBasis.USER
    )
    await repo.replace_compilations(Judgment(overlaps=(overlap,)))

    assert (await client.get("reviews/unresolved")).json()["summary"]["discard"] is None

    app.state.runtime.config.hot.compilation.discard_folder = str(discard)
    found = (await client.get("reviews/unresolved")).json()["summary"]["discard"]
    assert [
        (item["metadata_id"], item["number"], item["relation"], item["other_number"]) for item in found["entering"]
    ] == [(entering, "XYZ-001", "recut_of", "SRC-001")]
    # 整理记录里没有来历: 找不到原来的媒体库, home 为空.
    assert [(item["metadata_id"], item["number"], item["home"]) for item in found["leaving"]] == [
        (stale, "XYZ-002", None)
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_broken_discard_overview_does_not_break_the_page(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object) -> None:
        raise OSError("网络盘没有响应")

    monkeypatch.setattr("amane.api.routes.unresolved_reviews.discard_overview", broken)
    response = await client.get("reviews/unresolved")
    assert response.status_code == 200
    assert response.json()["summary"]["discard"] == {
        "entering": [],
        "leaving": [],
        "problem": "failed",
        "problem_libraries": [],
    }
