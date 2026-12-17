"""审核重试的减少人工规则: 演员固定规则不问大模型、多数站的值落库、判「不是这部」且有站点与 NFO 一致时改走重刮."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import IdentityReviewStatus, IdentityVerdict, NfoReviewChoice, NfoReviewStatus, TaskType
from amane.enums import MetadataField
from amane.handlers.review_retry import NARROW_REQUESTED_NOTE, NARROW_UNFINISHED_HELD_NOTE, NARROWED_HELD_NOTE
from amane.llm.adjudicator import Choice, IdentityRuling, Ruling, SameFilm

from .test_nfo_review_retry import FakeAdjudicator, complete_differences, install, review

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

F = MetadataField
P = NfoReviewStatus.PENDING


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_actor_conflict_is_decided_by_the_online_list_without_asking_the_model(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    meta = await repo.upsert_metadata("AP-670", actors=["甲", "乙"])
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [review(F.ACTORS, P, ["甲", "乙"], ["甲", "丙"], evidence={"javlibrary": ["甲", "丙"]})],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    review_id = rows[0].review.id
    assert review_id is not None
    fake = FakeAdjudicator()
    install(app, fake)

    body = (await client.post("nfo-reviews/retry", json={"field_review_ids": [review_id]})).json()

    assert body["items"] == [{"id": review_id, "kind": "field", "outcome": "decided"}]
    assert fake.calls == []  # 网上有名单: 演员按网上定 (规则裁决), 不问模型 (用户 12-17 定)
    row = await repo.get_nfo_review(review_id)
    assert row is not None
    assert (row.status, row.choice, row.confidence) == (NfoReviewStatus.LLM, NfoReviewChoice.ONLINE, None)
    assert "旧 NFO 不作依据" in row.reason
    got = await repo.get_metadata(meta.id)
    assert got is not None and got.actors == ["甲", "丙"]


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_actor_with_only_placeholder_online_names_leaves_the_list_empty_and_marks_it(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """重试路径: 网上一侧只有占位名 (「-」)、旧 NFO 有名单: 不问模型, 名单留空, 判定行写明原因 (与刮削 / 重审同一份记录)."""
    from amane.handlers.actor_online import ONLINE_ONLY_KEY

    meta = await repo.upsert_metadata("AP-671", actors=["甲"])
    assert meta.id is not None
    await repo.replace_nfo_reviews(meta.id, [review(F.ACTORS, P, ["甲"], ["-"], evidence={"dmm": ["-"]})])
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    review_id = rows[0].review.id
    assert review_id is not None
    fake = FakeAdjudicator()
    install(app, fake)

    body = (await client.post("nfo-reviews/retry", json={"field_review_ids": [review_id]})).json()

    assert body["items"] == [{"id": review_id, "kind": "field", "outcome": "decided"}]
    assert fake.calls == []
    row = await repo.get_nfo_review(review_id)
    assert row is not None and (row.status, row.choice) == (NfoReviewStatus.LLM, NfoReviewChoice.ONLINE)
    assert "旧 NFO 不作依据" in row.reason and "actors_unknown" in str(row.evidence[ONLINE_ONLY_KEY])
    got = await repo.get_metadata(meta.id)
    assert got is not None and got.actors == []


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_actor_fallback_never_overrides_model_and_failed_group_keeps_record(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    meta = await repo.upsert_metadata("AP-671", actors=["甲", "乙"], plot="中文")
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            review(F.ACTORS, P, ["甲", "乙"], ["甲", "丙"], evidence={"javlibrary": ["甲", "丙"]}),
            review(F.PLOT, P, "中文", "日本語"),
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    ids = {r.review.field: r.review.id for r in rows if r.review.id is not None}
    failed = Ruling(choice=Choice.UNDECIDED, confidence=0, failed=True)
    fake = FakeAdjudicator({F.ACTORS: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="多站"), F.PLOT: failed})
    install(app, fake)

    body = (await client.post("nfo-reviews/retry", json={"field_review_ids": list(ids.values())})).json()

    outcomes = {i["id"]: i["outcome"] for i in body["items"]}
    assert outcomes == {ids[F.ACTORS]: "decided", ids[F.PLOT]: "failed"}
    actors_row = await repo.get_nfo_review(ids[F.ACTORS])
    assert actors_row is not None and actors_row.choice is NfoReviewChoice.ONLINE  # 模型定下的不被兜底规则改写
    plot_row = await repo.get_nfo_review(ids[F.PLOT])
    assert plot_row is not None and plot_row.status is NfoReviewStatus.PENDING and plot_row.reason == ""  # 失败不动记录


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_actor_alias_is_ruled_and_other_fields_still_asked(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    meta = await repo.upsert_metadata("AP-659", actors=["みひな", "甲"], studio="MBM")
    assert meta.id is not None
    actor = (await repo.lookup_actors_by_name("みひな"))[0]
    await repo.save_actor(actor, aliases=["永井みひな", "あずみひな"])
    evidence = {
        "dmm": "バミューダ",
        "r18dev:jp": "プレステージ",
        "javlibrary": "プレステージ",
        "javbus": "プレステージ",
    }
    await repo.replace_nfo_reviews(
        meta.id,
        [
            review(
                F.ACTORS,
                P,
                ["永井みひな", "甲"],
                ["あずみひな", "甲"],
                evidence={"javlibrary": ["あずみひな", "甲"], "javbus": ["あずみひな", "甲"]},
            ),
            review(F.STUDIO, P, "MBM", "バミューダ", evidence=evidence),
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    ids = {r.review.field: r.review.id for r in rows if r.review.id is not None}
    fake = FakeAdjudicator({F.STUDIO: Ruling(choice=Choice.MAJORITY, confidence=0.9, reason="多数站一致")})
    install(app, fake)

    body = (await client.post("nfo-reviews/retry", json={"field_review_ids": list(ids.values())})).json()

    assert {i["outcome"] for i in body["items"]} == {"decided"}
    # 只有片商冲突交给了大模型, 且带着多数站的值.
    [(_, asked)] = fake.calls
    assert [c.field for c in asked] == [F.STUDIO] and asked[0].majority == "プレステージ"
    actors_row = await repo.get_nfo_review(ids[F.ACTORS])
    assert (
        actors_row is not None
        and actors_row.choice is NfoReviewChoice.ONLINE
        and "旧 NFO 不作依据" in actors_row.reason
    )
    studio_row = await repo.get_nfo_review(ids[F.STUDIO])
    assert studio_row is not None
    assert (studio_row.status, studio_row.choice) == (NfoReviewStatus.LLM, NfoReviewChoice.CUSTOM)
    got = await repo.get_metadata(meta.id)
    assert got is not None and got.studio == "プレステージ"
    assert got.field_sources["studio"] == "r18dev"
    assert "studio" not in got.locked_fields  # 重试按判定改值, 不加锁


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_identity_no_with_nfo_consistent_sites_rescrapes(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    title = "見つめられると恥ずかしいのでバックでハメてくれませんか？ 倉多まお"
    nfo = {"title": title, "actors": [{"name": "倉多まお"}], "runtime": 166}
    raw = {
        "dmm": {
            "title": "【福袋】LUNATICS新春スペシャルボーナス福袋",
            "actors": [{"name": "森日向子"}],
            "runtime": 2389,
        },
        "mgstage": {**nfo, "runtime": 170},
        "javbus": {**nfo, "runtime": 170},
        "local_nfo": nfo,
    }
    meta = await repo.upsert_metadata("MOON-004", title=title, raw=raw)
    library = await repo.create_library(name="lib-moon", path="/lib-moon", auto_organize=False)
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(library_id=library.id, path="/lib/MOON-004.mp4", metadata_id=meta.id)
    assert media.id is not None
    held = await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.NO,
        confidence=0.85,
        reason="演员不同",
        file_duration=None,
        difference_reasons=["actors_disjoint", "multiple_fields"],
        differences=complete_differences(),
    )
    assert held.id is not None
    fake = FakeAdjudicator(identity=IdentityRuling(same_film=SameFilm.NO, confidence=0.9, reason="合集"))
    install(app, fake)

    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [held.id]})).json()

    assert body["items"] == [{"kind": "identity", "id": held.id, "outcome": "rescrape"}]
    [task_id] = body["rescrape_task_ids"]
    task = await repo.get_task(task_id)
    assert task is not None and task.type is TaskType.SCRAPE and task.payload["legacy_nfo"] is True
    # 重刮之前待审记录原样保留.
    still = await repo.get_identity_review(held.id)
    assert still is not None and still.status is IdentityReviewStatus.PENDING
    # 提交重刮时就已记 NARROWED: 不管重刮成不成, 再点一次重试不会重复重刮.
    assert "narrowed" in still.difference_reasons and NARROW_REQUESTED_NOTE in still.reason
    again = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [held.id]})).json()
    assert again["items"][0]["outcome"] == "pending" and again["rescrape_task_ids"] == []
    # 重刮还没完成 (这里根本没跑): 不能说「已重新聚合过」.
    after = await repo.get_identity_review(held.id)
    assert after is not None
    assert NARROW_UNFINISHED_HELD_NOTE in after.reason and NARROWED_HELD_NOTE not in after.reason


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_identity_no_without_consistent_sites_stays_pending(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """只有一个站点与 NFO 一致不足为凭: 照旧判 NO 待审, 不重刮."""
    nfo = {"title": "A" * 20, "actors": [{"name": "甲"}], "runtime": 100}
    raw = {"dmm": {"title": "别的", "actors": [{"name": "乙"}], "runtime": 900}, "javbus": nfo, "local_nfo": nfo}
    meta = await repo.upsert_metadata("MOON-009", raw=raw)
    library = await repo.create_library(name="lib-m9", path="/lib-m9", auto_organize=False)
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(library_id=library.id, path="/lib/MOON-009.mp4", metadata_id=meta.id)
    assert media.id is not None
    held = await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.NO,
        confidence=0.85,
        reason="",
        file_duration=None,
        difference_reasons=["actors_disjoint"],
        differences=complete_differences(),
    )
    assert held.id is not None
    install(app, FakeAdjudicator(identity=IdentityRuling(same_film=SameFilm.NO, confidence=0.9, reason="x")))

    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [held.id]})).json()

    assert body["items"][0]["outcome"] == "pending" and body["rescrape_task_ids"] == []


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_identity_already_narrowed_is_not_rescraped_again(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    title = "見つめられると恥ずかしいのでバックでハメてくれませんか？ 倉多まお"
    nfo = {"title": title, "actors": [{"name": "倉多まお"}], "runtime": 166}
    raw = {
        "dmm": {
            "title": "【福袋】LUNATICS新春スペシャルボーナス福袋",
            "actors": [{"name": "森日向子"}],
            "runtime": 2389,
        },
        "mgstage": {**nfo, "runtime": 170},
        "javbus": {**nfo, "runtime": 170},
        "local_nfo": nfo,
    }
    meta = await repo.upsert_metadata("MOON-005", title=title, raw=raw)
    library = await repo.create_library(name="lib-m5", path="/lib-m5", auto_organize=False)
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(library_id=library.id, path="/lib/MOON-005.mp4", metadata_id=meta.id)
    assert media.id is not None
    held = await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.NO,
        confidence=0.85,
        reason="演员不同\n已改用 javbus、mgstage 的数据, 丢弃 dmm",
        file_duration=None,
        difference_reasons=["actors_disjoint", "multiple_fields", "narrowed"],
        differences=complete_differences(),
    )
    assert held.id is not None
    install(app, FakeAdjudicator(identity=IdentityRuling(same_film=SameFilm.NO, confidence=0.9, reason="x")))

    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [held.id]})).json()

    assert body["items"][0]["outcome"] == "pending" and body["rescrape_task_ids"] == []
    still = await repo.get_identity_review(held.id)
    assert still is not None and still.status is IdentityReviewStatus.PENDING
    assert "narrowed" in still.difference_reasons and NARROWED_HELD_NOTE in still.reason
    # 重刮时写下的改用 / 丢弃站点那一行随重判保留.
    assert "已改用 javbus、mgstage 的数据, 丢弃 dmm" in still.reason
    assert NARROW_UNFINISHED_HELD_NOTE not in still.reason
