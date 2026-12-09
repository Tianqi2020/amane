"""POST /nfo-reviews/retry: 把待审条目重新交给大模型判定, 不重刮."""

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.reconcile import FieldComparison, Verdict
from amane.db.models import (
    IdentityResolution,
    IdentityReviewStatus,
    IdentityVerdict,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
    TaskType,
)
from amane.enums import MetadataField
from amane.llm.adjudicator import Adjudication, Choice, IdentityQuestion, IdentityRuling, Ruling, SameFilm

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

F = MetadataField
P = NfoReviewStatus.PENDING


class FakeAdjudicator:
    def __init__(
        self, rulings: dict[MetadataField, Ruling] | None = None, identity: IdentityRuling | None = None
    ) -> None:
        self.rulings = rulings or {}
        self.identity = identity or IdentityRuling(same_film=SameFilm.YES, confidence=0.95, reason="对得上")
        self.calls: list[tuple[str, list[FieldComparison]]] = []
        self.questions: list[IdentityQuestion] = []
        self.gate: asyncio.Event | None = None

    async def adjudicate(self, number: str, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
        self.calls.append((number, list(conflicts)))
        if self.gate is not None:
            await self.gate.wait()
        undecided = Ruling(choice=Choice.UNDECIDED, confidence=0, reason="")
        return {c.field: self.rulings.get(c.field, undecided) for c in conflicts}

    async def adjudicate_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> Adjudication:
        self.questions.append(question)
        return Adjudication(rulings=await self.adjudicate(number, conflicts), identity=self.identity)


def install(app: FastAPI, adjudicator: FakeAdjudicator | None) -> None:
    app.state.runtime.current_adjudicator = lambda: adjudicator


def review(field: MetadataField, status: NfoReviewStatus, nfo: object, online: object, **kw: object) -> NfoFieldReview:
    return NfoFieldReview(metadata_id=0, field=field, status=status, nfo_value=nfo, online_value=online, **kw)  # type: ignore[arg-type]


async def seed_fields(repo: Repository, number: str = "ABC-123") -> tuple[int, dict[MetadataField, int]]:
    meta = await repo.upsert_metadata(number, title="中文标题", tags=["巨乳"], runtime=120, plot="人工")
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            review(F.TITLE, P, "中文标题", "日本語", evidence={"dmm": "日本語", "mgs": "日本語"}),
            review(F.TAGS, P, ["巨乳"], ["单体作品"]),
            review(F.RUNTIME, NfoReviewStatus.LLM, 120, 110, choice=NfoReviewChoice.NFO, confidence=0.9),
            review(F.PLOT, NfoReviewStatus.MANUAL, "人工", "web", choice=NfoReviewChoice.CUSTOM),
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    return meta.id, {r.review.field: r.review.id for r in rows if r.review.id is not None}


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_fields_rebuilds_and_applies_like_scrape(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    metadata_id, ids = await seed_fields(repo)
    fake = FakeAdjudicator(
        {
            F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="多站一致"),
            F.TAGS: Ruling(choice=Choice.UNION, confidence=0.2, reason="拿不准"),
        }
    )
    install(app, fake)

    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": list(ids.values())})
    assert resp.status_code == 200
    body = resp.json()
    # 一部片只发一次请求, 且只含待审的两个字段; 已判定与人工处理的不重问.
    assert body["background"] is False
    assert body["accepted_fields"] == 2 and body["skipped_not_pending"] == 2
    assert len(fake.calls) == 1
    number, comparisons = fake.calls[0]
    assert number == "ABC-123"
    assert {c.field for c in comparisons} == {F.TITLE, F.TAGS}
    title = next(c for c in comparisons if c.field is F.TITLE)
    assert title.verdict is Verdict.CONFLICT
    assert (title.nfo, title.online, title.evidence) == ("中文标题", "日本語", {"dmm": "日本語", "mgs": "日本語"})
    assert {(i["id"], i["outcome"]) for i in body["items"]} == {
        (ids[F.TITLE], "decided"),
        (ids[F.TAGS], "pending"),
    }

    title_row = await repo.get_nfo_review(ids[F.TITLE])
    assert title_row is not None
    assert (title_row.status, title_row.choice, title_row.confidence) == (
        NfoReviewStatus.LLM,
        NfoReviewChoice.ONLINE,
        0.9,
    )
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.title == "日本語"
    assert "title" in meta.locked_fields
    assert meta.field_sources["title"] == "dmm"

    # 把握度低于门槛: 仍待审, 只更新把握度与理由; 值保持 NFO 的.
    tags_row = await repo.get_nfo_review(ids[F.TAGS])
    assert tags_row is not None
    assert (tags_row.status, tags_row.choice, tags_row.confidence, tags_row.reason) == (P, None, 0.2, "拿不准")
    assert meta.tags == ["巨乳"]

    # 已判定与人工处理的记录原样不动.
    runtime_row = await repo.get_nfo_review(ids[F.RUNTIME])
    plot_row = await repo.get_nfo_review(ids[F.PLOT])
    assert (
        runtime_row is not None
        and runtime_row.status is NfoReviewStatus.LLM
        and runtime_row.choice is NfoReviewChoice.NFO
    )
    assert plot_row is not None and plot_row.status is NfoReviewStatus.MANUAL
    assert meta.plot == "人工" and meta.runtime == 120


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_unavailable_returns_409(client: AsyncClient, repo: Repository, app: FastAPI) -> None:
    _, ids = await seed_fields(repo)
    install(app, None)
    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TITLE]]})
    assert resp.status_code == 409
    row = await repo.get_nfo_review(ids[F.TITLE])
    assert row is not None and row.status is P and row.confidence is None


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_all_pending_runs_in_background_without_duplicates(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    _, ids_a = await seed_fields(repo, "AAA-001")
    _, ids_b = await seed_fields(repo, "BBB-002")
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.NFO, confidence=0.9, reason="ok")})
    fake.gate = asyncio.Event()
    install(app, fake)

    first = (await client.post("nfo-reviews/retry", json={"all_pending": True})).json()
    assert first["background"] is True and first["accepted_fields"] == 4 and first["items"] == []
    await asyncio.sleep(0.05)
    status = (await client.get("nfo-reviews/retry/status")).json()
    assert status["running"] is True and status["total"] == 2 and status["done"] == 0
    assert set(status["busy_field_review_ids"]) == {ids_a[F.TITLE], ids_a[F.TAGS], ids_b[F.TITLE], ids_b[F.TAGS]}

    # 在重试中的条目不重复提交; 同一批里不会再开新请求.
    again = (await client.post("nfo-reviews/retry", json={"all_pending": True})).json()
    assert again["accepted_fields"] == 0 and again["skipped_in_flight"] == 4 and again["background"] is False
    assert len(fake.calls) == 2

    fake.gate.set()
    await app.state.runtime.review_retry.wait_idle()
    status = (await client.get("nfo-reviews/retry/status")).json()
    assert status["running"] is False and status["done"] == 2 and status["decided"] == 2 and status["pending"] == 2
    assert status["busy_field_review_ids"] == []
    title_row = await repo.get_nfo_review(ids_a[F.TITLE])
    assert title_row is not None and title_row.status is NfoReviewStatus.LLM and title_row.choice is NfoReviewChoice.NFO


async def seed_identity(
    repo: Repository, number: str, *, differences: list[dict[str, object]], reasons: list[str]
) -> tuple[int, int, int]:
    meta = await repo.upsert_metadata(number, title=number)
    library = await repo.get_library(1) or await repo.create_library(name="lib", path="/lib")
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(library_id=library.id, path=f"/lib/{number}.mp4", metadata_id=meta.id)
    assert media.id is not None
    held = await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.UNAVAILABLE,
        confidence=None,
        reason="",
        file_duration=7200.0,
        difference_reasons=reasons,
        differences=differences,
    )
    assert held.id is not None
    return meta.id, media.id, held.id


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_identity_rebuilds_question(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    diffs: list[dict[str, object]] = [
        {"field": "title", "nfo": "译名", "online": "原名"},
        {"field": "runtime", "nfo": 120, "online": 90},
    ]
    _, media_id, review_id = await seed_identity(repo, "IDE-001", differences=diffs, reasons=["file_runtime"])
    fake = FakeAdjudicator(identity=IdentityRuling(same_film=SameFilm.YES, confidence=0.3, reason="拿不准"))
    install(app, fake)

    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [review_id]})).json()
    assert body["items"] == [{"kind": "identity", "id": review_id, "outcome": "pending"}]
    assert body["rescrape_task_ids"] == []
    question = fake.questions[0]
    assert question.file_duration_minutes == 120
    assert {c.field: (c.nfo, c.online) for c in question.comparisons} == {
        F.TITLE: ("译名", "原名"),
        F.RUNTIME: (120, 90),
    }
    held = await repo.get_identity_review(review_id)
    assert held is not None and held.status is IdentityReviewStatus.PENDING
    assert held.verdict is IdentityVerdict.LOW_CONFIDENCE and held.confidence == 0.3
    assert held.differences == diffs and held.reason == "拿不准"

    # 这次把握够: 判为同一部, 待审随之清掉 (与刮削路径同一套 judge_identity / record_identity).
    fake.identity = IdentityRuling(same_film=SameFilm.YES, confidence=0.95, reason="对上了")
    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [review_id]})).json()
    assert body["items"][0]["outcome"] == "decided"
    done = await repo.get_identity_review_by_media(media_id)
    assert done is not None and done.status is IdentityReviewStatus.RESOLVED
    assert done.resolution is IdentityResolution.RECHECKED

    # 已处理的不再重问.
    n = len(fake.questions)
    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [review_id]})).json()
    assert body["accepted_identities"] == 0 and body["skipped_not_pending"] == 1
    assert len(fake.questions) == n


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_identity_without_stored_differences_rescrapes(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    _, media_id, review_id = await seed_identity(repo, "IDE-002", differences=[], reasons=[])
    fake = FakeAdjudicator()
    install(app, fake)

    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [review_id]})).json()
    assert body["items"] == [{"kind": "identity", "id": review_id, "outcome": "rescrape"}]
    assert fake.questions == [] and fake.calls == []
    assert len(body["rescrape_task_ids"]) == 1
    task = await repo.get_task(body["rescrape_task_ids"][0])
    assert task is not None and task.type is TaskType.SCRAPE
    assert task.payload["media_file_id"] == media_id
    assert task.payload["legacy_nfo"] is True
    assert sorted(task.payload["use_cache"]) == ["metadata", "trans"]


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_all_pending_kind_limits_scope(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    _, ids = await seed_fields(repo)
    diffs: list[dict[str, object]] = [{"field": "runtime", "nfo": 120, "online": 90}]
    _, _, identity_id = await seed_identity(repo, "IDE-003", differences=diffs, reasons=["file_runtime"])
    fake = FakeAdjudicator()
    install(app, fake)

    body = (await client.post("nfo-reviews/retry", json={"all_pending": True, "kind": "identity"})).json()
    assert body["accepted_fields"] == 0 and body["accepted_identities"] == 1
    assert fake.calls == [] or all(not c for _, c in fake.calls)
    assert [i["id"] for i in body["items"]] == [identity_id]
    row = await repo.get_nfo_review(ids[F.TITLE])
    assert row is not None and row.confidence is None and row.reason == ""
