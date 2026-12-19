"""审核重试的减少人工规则: 演员固定规则不问大模型、多数站的值落库、判「不是这部」且有站点与 NFO 一致时改走重刮."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import NfoReviewChoice, NfoReviewStatus
from amane.enums import MetadataField
from amane.llm.adjudicator import Choice, Ruling

from .test_nfo_review_retry import FakeAdjudicator, install, review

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
