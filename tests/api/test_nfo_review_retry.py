"""POST /nfo-reviews/retry: 把待审条目重新交给大模型判定, 不重刮."""

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate.reconcile import DifferenceAssessment, DifferenceReason, FieldComparison, Verdict
from amane.db.models import (
    LOCKED_FIELD_NOTE,
    IdentityResolution,
    IdentityReview,
    IdentityReviewStatus,
    IdentityVerdict,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
    TaskType,
)
from amane.db.repo_types import WriteMode
from amane.enums import ActorGender, MetadataField
from amane.handlers.conflict_rules import genders_from_raw
from amane.handlers.legacy_nfo import judge_identity, ruling_from_review
from amane.handlers.review_retry import identity_inputs
from amane.llm.adjudicator import (
    Adjudication,
    Choice,
    IdentityQuestion,
    IdentityRuling,
    Ruling,
    SameFilm,
)

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

F = MetadataField
P = NfoReviewStatus.PENDING
UNDECIDED = Ruling(choice=Choice.UNDECIDED, confidence=0, reason="")


class FakeAdjudicator:
    """实现 ``CheckedAdjudicator``: ``fail`` 模拟请求失败 (返回 None), ``boom`` 模拟意外异常, ``gate`` 让请求挂起."""

    def __init__(
        self, rulings: dict[MetadataField, Ruling] | None = None, identity: IdentityRuling | None = None
    ) -> None:
        self.rulings = rulings or {}
        self.identity = identity or IdentityRuling(same_film=SameFilm.YES, confidence=0.95, reason="对得上")
        self.calls: list[tuple[str, list[FieldComparison]]] = []
        self.questions: list[IdentityQuestion] = []
        self.gate: asyncio.Event | None = None
        self.fail = False
        self.boom = False
        # 请求已进到裁决 (快照已取) 时置位; 测试等它而不是睡固定时长, 满负载下也不抢跑.
        self.entered = asyncio.Event()

    async def _enter(self) -> bool:
        if self.boom:
            raise RuntimeError("boom")
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        return not self.fail

    async def try_adjudicate(
        self, number: str, conflicts: Sequence[FieldComparison]
    ) -> dict[MetadataField, Ruling] | None:
        self.calls.append((number, list(conflicts)))
        if not await self._enter():
            return None
        return {c.field: self.rulings.get(c.field, UNDECIDED) for c in conflicts}

    async def adjudicate(self, number: str, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
        return await self.try_adjudicate(number, conflicts) or {c.field: UNDECIDED for c in conflicts}

    async def try_adjudicate_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> Adjudication | None:
        self.questions.append(question)
        if not await self._enter():
            return None
        rulings = {c.field: self.rulings.get(c.field, UNDECIDED) for c in conflicts}
        return Adjudication(rulings=rulings, identity=self.identity)

    async def adjudicate_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> Adjudication:
        raise AssertionError("重试应走 try_adjudicate_identity")


def install(
    app: FastAPI,
    adjudicator: FakeAdjudicator | None,
    *,
    translate: dict[str, str] | None = None,
    order_fields: list[MetadataField] | None = None,
) -> None:
    """``translate`` 给出时, 选定的字符串取值按它翻译 (查不到的算翻译失败); 缺省原样写入.

    ``order_fields`` 默认置空: 这些测试验证交给大模型的流程; 按来源顺序定值的流程见 ``test_retry_ordered_fields_*``.
    """
    app.state.runtime.current_adjudicator = lambda: adjudicator
    app.state.runtime.config.hot.nfo_import.order_fields = [] if order_fields is None else order_fields

    async def translate_value(field: MetadataField, value: Any, number: str = "") -> tuple[Any, bool]:
        if translate is None:
            return value, False
        items = value if isinstance(value, list) else [value]
        if not all(isinstance(i, str) and i in translate for i in items):
            return value, True
        out = [translate[i] for i in items]  # type: ignore[index]
        return (out if isinstance(value, list) else out[0]), False

    app.state.runtime.translate_value = translate_value


def review(
    field: MetadataField, status: NfoReviewStatus, nfo: str | int | list[str], online: str | int | list[str], **kw: Any
) -> NfoFieldReview:
    return NfoFieldReview(metadata_id=0, field=field, status=status, nfo_value=nfo, online_value=online, **kw)


async def seed_fields(
    repo: Repository, number: str = "ABC-123", *, auto_organize: bool = False, nfo_sources: bool = False
) -> tuple[int, dict[MetadataField, int]]:
    """``nfo_sources`` 为真时标题与标签的来源记为旧 NFO (导入写下的样子); 缺省不记, 即值与来源已对不上导入的记录."""
    sources = {"title": "local_nfo", "tags": "local_nfo"} if nfo_sources else {}
    meta = await repo.upsert_metadata(
        number, title="中文标题", tags=["巨乳"], runtime=120, plot="人工", field_sources=sources
    )
    assert meta.id is not None
    # 旧版本导入留下的锁 (没有用户记录); 用户锁见 test_retry_leaves_user_ui_lock_alone_for_ordered_field.
    await repo.set_metadata_locks(meta.id, {F.TITLE, F.TAGS, F.RUNTIME}, by_user=False)
    await repo.replace_nfo_reviews(
        meta.id,
        [
            review(F.TITLE, P, "中文标题", "日本語", evidence={"dmm": "日本語", "mgs": "日本語"}),
            review(F.TAGS, P, ["巨乳"], ["单体作品"]),
            review(F.RUNTIME, NfoReviewStatus.LLM, 120, 110, choice=NfoReviewChoice.NFO, confidence=0.9),
            review(F.PLOT, NfoReviewStatus.MANUAL, "人工", "web", choice=NfoReviewChoice.CUSTOM),
        ],
    )
    if auto_organize:
        library = await repo.create_library(name=f"lib-{number}", path=f"/lib-{number}", auto_organize=True)
        assert library.id is not None
        await repo.create_media_file(library_id=library.id, path=f"/lib-{number}/{number}.mp4", metadata_id=meta.id)
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    return meta.id, {r.review.field: r.review.id for r in rows if r.review.id is not None}


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_fields_rebuilds_and_applies_like_scrape(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    metadata_id, ids = await seed_fields(repo, auto_organize=True)
    fake = FakeAdjudicator(
        {
            F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="多站一致"),
            F.TAGS: Ruling(choice=Choice.UNION, confidence=0.2, reason="拿不准"),
        }
    )
    install(app, fake, translate={"日本語": "日语"})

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
    assert {(i["id"], i["outcome"]) for i in body["items"]} == {(ids[F.TITLE], "decided"), (ids[F.TAGS], "pending")}

    title_row = await repo.get_nfo_review(ids[F.TITLE])
    assert title_row is not None
    assert (title_row.status, title_row.choice, title_row.confidence) == (
        NfoReviewStatus.LLM,
        NfoReviewChoice.ONLINE,
        0.9,
    )
    # 字段本来就锁着: 写值绕过锁, 写完仍锁定; 来源只改这一个键.
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.title == "日语"  # 选了网上值: 与刮削一样先翻译再写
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
    assert runtime_row is not None and runtime_row.status is NfoReviewStatus.LLM
    assert runtime_row.choice is NfoReviewChoice.NFO
    assert plot_row is not None and plot_row.status is NfoReviewStatus.MANUAL
    assert meta.plot == "人工" and meta.runtime == 120

    # 值变了且库开启自动整理: 为该文件入队整理以重写 NFO.
    assert len(body["organize_task_ids"]) == 1
    task = await repo.get_task(body["organize_task_ids"][0])
    media = (await repo.get_media_by_metadata_id(metadata_id))[0]
    assert task is not None and task.type is TaskType.ORGANIZE
    assert task.payload["media_file_ids"] == [media.id]


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_ordered_fields_follow_route_rule_not_the_model(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """order_fields 里的字段按该片类型当前来源顺序定值 (与刮削同口径), 不交大模型, 写库后解锁; 其余字段照旧问大模型."""
    metadata_id, ids = await seed_fields(repo, nfo_sources=True)
    fake = FakeAdjudicator({F.TAGS: Ruling(choice=Choice.NFO, confidence=0.9, reason="保留")})
    install(app, fake, order_fields=[F.TITLE])

    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TITLE], ids[F.TAGS]]})

    assert resp.status_code == 200
    assert len(fake.calls) == 1 and {c.field for c in fake.calls[0][1]} == {F.TAGS}
    title_row = await repo.get_nfo_review(ids[F.TITLE])
    assert title_row is not None
    # 网上来源 (dmm) 不在路由里 (排在路由之后), 旧 NFO 也不在 (排在最后): 网上的值胜.
    assert (title_row.status, title_row.choice) == (NfoReviewStatus.LLM, NfoReviewChoice.ONLINE)
    assert title_row.reason.startswith("规则:") and title_row.confidence is None
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.title == "日本語" and "title" not in meta.locked_fields
    assert meta.field_sources["title"] == "dmm"
    # 问了大模型的字段 (选 NFO) 仍锁着.
    assert "tags" in meta.locked_fields


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_ordered_field_edited_by_hand_stays_locked_and_unchanged(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """值已不是导入写下的样子 (用户手改过): 按来源顺序重定不写值、不解锁, 记为跳过, 理由写明原因, 不被「重新裁决」选中."""
    metadata_id, ids = await seed_fields(repo, nfo_sources=True)
    await repo.update_metadata(metadata_id, mode=WriteMode.MANUAL, title="手改标题")
    install(app, FakeAdjudicator(), order_fields=[F.TITLE])

    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TITLE]]})

    assert resp.status_code == 200
    assert [(i["id"], i["outcome"]) for i in resp.json()["items"]] == [(ids[F.TITLE], "skipped")]
    row = await repo.get_nfo_review(ids[F.TITLE])
    assert row is not None and row.status is P and row.reason == LOCKED_FIELD_NOTE
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.title == "手改标题" and "title" in meta.locked_fields
    assert await repo.list_unadjudicated_files() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_of_ordered_fields_works_without_adjudicator(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """全部由来源顺序定值的重试不依赖大模型; 含要问模型的字段时仍报不可用."""
    metadata_id, ids = await seed_fields(repo, nfo_sources=True)
    install(app, None, order_fields=[F.TITLE])

    blocked = await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TITLE], ids[F.TAGS]]})
    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TITLE]]})

    assert blocked.status_code == 409
    assert resp.status_code == 200
    assert [i["outcome"] for i in resp.json()["items"]] == ["decided"]
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.title == "日本語" and "title" not in meta.locked_fields


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_translation_failure_does_not_write(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """需要翻译却没翻成: 该条记失败, 取值与记录都不动; 其它字段不受影响."""
    metadata_id, ids = await seed_fields(repo)
    online = Ruling(choice=Choice.ONLINE, confidence=0.9, reason="对")
    install(app, FakeAdjudicator({F.TITLE: online, F.TAGS: online}), translate={"单体作品": "单体"})
    body = (await client.post("nfo-reviews/retry", json={"field_review_ids": list(ids.values())})).json()
    assert {(i["id"], i["outcome"]) for i in body["items"]} == {(ids[F.TITLE], "failed"), (ids[F.TAGS], "decided")}
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.title == "中文标题" and meta.tags == ["单体"]
    title_row = await repo.get_nfo_review(ids[F.TITLE])
    assert title_row is not None and title_row.status is P and title_row.choice is None


@pytest.mark.asyncio(loop_scope="function")
async def test_runtime_translate_value_follows_translate_fields(client: AsyncClient, app: FastAPI) -> None:
    """真实路径: 字段不在 ``llm.translate_fields`` 里原样返回; 在里面却没有翻译器则报失败."""
    runtime = app.state.runtime
    handler = runtime.worker.handler(TaskType.SCRAPE)
    handler._config.llm.translate_fields = [F.PLOT]
    assert await runtime.translate_value(F.TITLE, "日本語") == ("日本語", False)
    assert await runtime.translate_value(F.TAGS, ["a"]) == (["a"], False)
    handler._translator = None
    assert await runtime.translate_value(F.PLOT, "日本語") == (
        "日本語",
        False,
    )  # LLM 翻译关闭: 与刮削一致原样写, 不算失败


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_union_writes_list_and_keeps_nfo_source(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    metadata_id, ids = await seed_fields(repo)
    install(app, FakeAdjudicator({F.TAGS: Ruling(choice=Choice.UNION, confidence=0.9, reason="互补")}))
    body = (await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TAGS]]})).json()
    assert body["items"] == [{"kind": "field", "id": ids[F.TAGS], "outcome": "decided"}]
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.tags == ["单体作品", "巨乳"]
    assert meta.field_sources["tags"] == "local_nfo"
    assert "tags" in meta.locked_fields
    assert body["organize_task_ids"] == []  # 库没有开启自动整理


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_unavailable_returns_409(client: AsyncClient, repo: Repository, app: FastAPI) -> None:
    """走真实的取裁决器路径: 大模型裁决未启用时 current_adjudicator 为 None, 不替换也不动记录 (字段要问模型时)."""
    app.state.runtime.config.hot.nfo_import.order_fields = []
    _, ids = await seed_fields(repo)
    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TITLE]]})
    assert resp.status_code == 409
    row = await repo.get_nfo_review(ids[F.TITLE])
    assert row is not None and row.status is P and row.confidence is None


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_request_failure_changes_nothing(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    metadata_id, ids = await seed_fields(repo)
    await repo.settle_nfo_review(
        ids[F.TAGS], metadata_id=metadata_id, status=P, choice=None, confidence=0.4, reason="上次的理由"
    )
    fake = FakeAdjudicator()
    fake.fail = True
    install(app, fake)
    body = (await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TITLE], ids[F.TAGS]]})).json()
    assert {i["outcome"] for i in body["items"]} == {"failed"}
    tags = await repo.get_nfo_review(ids[F.TAGS])
    assert tags is not None and (tags.confidence, tags.reason) == (0.4, "上次的理由")  # 失败不冲掉上次的结果
    title = await repo.get_nfo_review(ids[F.TITLE])
    assert title is not None and title.status is P and title.confidence is None


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_unit_exception_becomes_failed_and_releases_busy(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    _, ids = await seed_fields(repo)
    fake = FakeAdjudicator()
    fake.boom = True
    install(app, fake)
    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TITLE]]})
    assert resp.status_code == 200
    assert resp.json()["items"] == [{"kind": "field", "id": ids[F.TITLE], "outcome": "failed"}]
    status = (await client.get("nfo-reviews/retry/status")).json()
    assert status["busy_field_review_ids"] == []
    # 释放后可以再次提交.
    fake.boom = False
    again = (await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TITLE]]})).json()
    assert again["accepted_fields"] == 1 and again["skipped_in_flight"] == 0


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
    await asyncio.wait_for(fake.entered.wait(), 10)
    status = (await client.get("nfo-reviews/retry/status")).json()
    # 进度按条目计数.
    assert status["running"] is True and status["total"] == 4 and status["done"] == 0
    assert set(status["busy_field_review_ids"]) == {ids_a[F.TITLE], ids_a[F.TAGS], ids_b[F.TITLE], ids_b[F.TAGS]}

    # 在重试中的条目不重复提交; 同一批里不会再开新请求.
    again = (await client.post("nfo-reviews/retry", json={"all_pending": True})).json()
    assert again["accepted_fields"] == 0 and again["skipped_in_flight"] == 4 and again["background"] is False
    # 两部片的单元并发进入裁决器; 第二个单元先要读库, 慢机器上 (CI) 可能比上面那次请求晚到, 等它进来再数.
    for _ in range(200):
        if len(fake.calls) >= 2:
            break
        await asyncio.sleep(0.05)
    assert len(fake.calls) == 2

    fake.gate.set()
    await app.state.runtime.review_retry.wait_idle()
    status = (await client.get("nfo-reviews/retry/status")).json()
    assert status["running"] is False and status["done"] == 4 and status["decided"] == 2 and status["pending"] == 2
    assert status["busy_field_review_ids"] == []
    title_row = await repo.get_nfo_review(ids_a[F.TITLE])
    assert title_row is not None and title_row.status is NfoReviewStatus.LLM and title_row.choice is NfoReviewChoice.NFO


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_skips_items_changed_after_submission(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """提交后、落库前被人工处理或被重刮替换的条目不被改写."""
    meta_a, ids_a = await seed_fields(repo, "AAA-001")
    meta_b, _ = await seed_fields(repo, "BBB-002")
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="ok")})
    fake.gate = asyncio.Event()
    install(app, fake)
    await client.post("nfo-reviews/retry", json={"all_pending": True})
    await asyncio.wait_for(fake.entered.wait(), 10)

    path = f"nfo-reviews/{ids_a[F.TITLE]}/resolve"
    resolved = await client.post(path, json={"choice": "custom", "value": "人工标题"})
    assert resolved.status_code == 200
    await repo.replace_nfo_reviews(meta_b, [review(F.TITLE, P, "新的", "web")])  # 重刮替换: 旧 id 作废

    fake.gate.set()
    await app.state.runtime.review_retry.wait_idle()
    row = await repo.get_nfo_review(ids_a[F.TITLE])
    meta = await repo.get_metadata(meta_a)
    assert row is not None and row.status is NfoReviewStatus.MANUAL and row.choice is NfoReviewChoice.CUSTOM
    assert meta is not None and meta.title == "人工标题"
    replaced = await repo.get_metadata(meta_b)
    assert replaced is not None and replaced.title == "中文标题"
    status = (await client.get("nfo-reviews/retry/status")).json()
    assert status["skipped"] == 3  # A 的标题 (人工处理) 与 B 的两条旧记录


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_cancel_stops_batch(client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None) -> None:
    _, ids = await seed_fields(repo, "AAA-001")
    await seed_fields(repo, "BBB-002")
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="ok")})
    fake.gate = asyncio.Event()
    install(app, fake)
    await client.post("nfo-reviews/retry", json={"all_pending": True})
    await asyncio.wait_for(fake.entered.wait(), 10)

    status = (await client.post("nfo-reviews/retry/cancel")).json()
    assert status["running"] is False and status["busy_field_review_ids"] == []
    assert status["done"] == status["total"] == 4 and status["skipped"] == 4
    row = await repo.get_nfo_review(ids[F.TITLE])
    assert row is not None and row.status is P


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_cancel_before_units_start_releases_busy(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """提交后立刻取消 (单元还没开始执行): 忙碌标记照样释放, 条目都记为跳过 (Q96)."""
    await seed_fields(repo, "AAA-001")
    await seed_fields(repo, "BBB-002")
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="ok")})
    install(app, fake)
    from amane.api.routes.nfo_reviews import _retry_service

    service = _retry_service(app.state.runtime)
    submission = await service.submit(all_pending=True)
    assert submission.background
    await service.cancel()
    assert service.busy_field_ids == [] and service.busy_identity_ids == []
    progress = service.progress
    assert progress.running is False and progress.done == progress.total == 4 and progress.skipped == 4
    assert fake.calls == []


class _SlowCleanupAdjudicator(FakeAdjudicator):
    """第二个请求被取消后要多花一会儿才收尾 (模拟清理慢), 第一个请求立刻响应取消."""

    async def _enter(self) -> bool:
        index = len(self.calls) + len(self.questions)
        try:
            return await super()._enter()
        except asyncio.CancelledError:
            if index >= 2:
                await asyncio.sleep(0.2)
            raise


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_cancel_waits_for_all_units_to_release_busy(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """取消后 cancel() 返回时所有单元都已收尾: 一个单元先被取消, 另一个收尾慢, 忙碌标记也不能残留 (Q96 复发)."""
    await seed_fields(repo, "AAA-001")
    await seed_fields(repo, "BBB-002")
    fake = _SlowCleanupAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="ok")})
    fake.gate = asyncio.Event()
    install(app, fake)
    from amane.api.routes.nfo_reviews import _retry_service

    service = _retry_service(app.state.runtime)
    await service.submit(all_pending=True)
    async with asyncio.timeout(10):
        while len(fake.calls) < 2:
            await asyncio.sleep(0)
    await service.cancel()
    assert service.progress.running is False
    assert service.busy_field_ids == [] and service.busy_identity_ids == []
    assert service.progress.done == service.progress.total == 4


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_batch_stops_when_adjudicator_disappears(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """每个单元开始前重新取裁决器: 配置改成不可用后, 还没开始的单元不再发请求."""
    for n in range(5):
        await seed_fields(repo, f"AAA-00{n}")
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="ok")})
    fake.gate = asyncio.Event()
    install(app, fake)
    await client.post("nfo-reviews/retry", json={"all_pending": True})

    async def four_in_flight() -> None:
        while len(fake.calls) < 4:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(four_in_flight(), 10)
    await asyncio.sleep(0.05)  # 给第 5 部一个抢跑的机会: 它应排在并发上限之外
    assert len(fake.calls) == 4  # 并发上限 4, 第 5 部在排队
    install(app, None)
    fake.gate.set()
    await app.state.runtime.review_retry.wait_idle()
    assert len(fake.calls) == 4
    status = (await client.get("nfo-reviews/retry/status")).json()
    assert status["done"] == status["total"] == 10 and status["skipped"] == 2 and status["decided"] == 4


@pytest.mark.asyncio(loop_scope="function")
async def test_request_limits(client: AsyncClient) -> None:
    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": list(range(1001))})
    assert resp.status_code == 422


CONTEXT_FIELDS = (F.ACTORS, F.RELEASE, F.STUDIO, F.PUBLISHER)


def complete_differences() -> list[dict[str, Any]]:
    """新记录的完整比对: 差异摘要 (标题与冲突字段) 加上没进摘要的身份字段 (带 context 标记)."""
    return [
        {"field": "title", "nfo": "译名", "online": "原名"},
        {"field": "runtime", "nfo": 120, "online": 90},
        *({"field": str(f), "nfo": "x", "online": "x", "context": True} for f in CONTEXT_FIELDS),
    ]


async def seed_identity(
    repo: Repository, number: str, *, differences: list[dict[str, Any]], reasons: list[str], auto_organize: bool = False
) -> tuple[int, int, int]:
    meta = await repo.upsert_metadata(number, title=number)
    library = await repo.create_library(name=f"lib-{number}", path=f"/lib-{number}", auto_organize=auto_organize)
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
    diffs = complete_differences()
    _, media_id, review_id = await seed_identity(
        repo, "IDE-001", differences=diffs, reasons=["file_runtime"], auto_organize=True
    )
    fake = FakeAdjudicator(identity=IdentityRuling(same_film=SameFilm.YES, confidence=0.3, reason="拿不准"))
    install(app, fake)

    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [review_id]})).json()
    assert body["items"] == [{"kind": "identity", "id": review_id, "outcome": "pending"}]
    assert body["rescrape_task_ids"] == [] and body["organize_task_ids"] == []
    question = fake.questions[0]
    assert question.file_duration_minutes == 120
    # 六个字段都带上, 含两边一致、没进差异摘要的.
    assert {c.field for c in question.comparisons} == {F.TITLE, F.RUNTIME, *CONTEXT_FIELDS}
    held = await repo.get_identity_review(review_id)
    assert held is not None and held.status is IdentityReviewStatus.PENDING
    assert held.verdict is IdentityVerdict.LOW_CONFIDENCE and held.confidence == 0.3
    assert held.differences == diffs and held.reason == "拿不准"  # 完整比对随判定保留, 可以再次重问

    # 判「不是」: 仍待审, 判定改为 NO.
    fake.identity = IdentityRuling(same_film=SameFilm.NO, confidence=0.9, reason="演员不同")
    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [review_id]})).json()
    assert body["items"][0]["outcome"] == "pending"
    held = await repo.get_identity_review(review_id)
    assert held is not None and held.verdict is IdentityVerdict.NO and held.status is IdentityReviewStatus.PENDING

    # 这次把握够: 判为同一部, 待审随之清掉, 并为该文件入队整理.
    fake.identity = IdentityRuling(same_film=SameFilm.YES, confidence=0.95, reason="对上了")
    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [review_id]})).json()
    assert body["items"][0]["outcome"] == "decided"
    done = await repo.get_identity_review_by_media(media_id)
    assert done is not None and done.status is IdentityReviewStatus.RESOLVED
    assert done.resolution is IdentityResolution.RECHECKED
    assert len(body["organize_task_ids"]) == 1
    task = await repo.get_task(body["organize_task_ids"][0])
    assert task is not None and task.payload["media_file_ids"] == [media_id]

    # 已处理的不再重问.
    n = len(fake.questions)
    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [review_id]})).json()
    assert body["accepted_identities"] == 0 and body["skipped_not_pending"] == 1
    assert len(fake.questions) == n


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_identity_snapshot_changed_is_skipped(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    meta_id, media_id, review_id = await seed_identity(
        repo, "IDE-004", differences=complete_differences(), reasons=["file_runtime"]
    )
    fake = FakeAdjudicator()
    fake.gate = asyncio.Event()
    install(app, fake)
    task = asyncio.create_task(client.post("nfo-reviews/retry", json={"identity_review_ids": [review_id]}))
    await asyncio.wait_for(fake.entered.wait(), 10)
    # 请求挂起期间重刮刷新了这条待审 (更新时间变了).
    await repo.hold_identity(
        media_id,
        meta_id,
        verdict=IdentityVerdict.NO,
        confidence=0.8,
        reason="重刮的判定",
        file_duration=7200.0,
        difference_reasons=["file_runtime"],
        differences=complete_differences(),
    )
    fake.gate.set()
    body = (await task).json()
    assert body["items"] == [{"kind": "identity", "id": review_id, "outcome": "skipped"}]
    held = await repo.get_identity_review(review_id)
    assert held is not None and held.reason == "重刮的判定" and held.verdict is IdentityVerdict.NO


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_identity_request_failure_changes_nothing(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    _, _, review_id = await seed_identity(repo, "IDE-005", differences=complete_differences(), reasons=["file_runtime"])
    fake = FakeAdjudicator()
    fake.fail = True
    install(app, fake)
    body = (await client.post("nfo-reviews/retry", json={"identity_review_ids": [review_id]})).json()
    assert body["items"][0]["outcome"] == "failed"
    held = await repo.get_identity_review(review_id)
    assert held is not None and held.verdict is IdentityVerdict.UNAVAILABLE


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_identity_without_complete_snapshot_rescrapes(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """老记录只存了差异摘要 (没有两边一致的字段): 重建不了完整问题, 改为提交刮削."""
    old = [{"field": "runtime", "nfo": 120, "online": 90}]
    _, media_id, review_id = await seed_identity(repo, "IDE-002", differences=old, reasons=["file_runtime"])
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
    _, _, identity_id = await seed_identity(
        repo, "IDE-003", differences=complete_differences(), reasons=["file_runtime"]
    )
    fake = FakeAdjudicator(identity=IdentityRuling(same_film=SameFilm.NO, confidence=0.9, reason="不是"))
    install(app, fake)

    body = (await client.post("nfo-reviews/retry", json={"all_pending": True, "kind": "identity"})).json()
    assert body["accepted_fields"] == 0 and body["accepted_identities"] == 1
    assert fake.calls == [] and len(fake.questions) == 1
    assert body["items"] == [{"kind": "identity", "id": identity_id, "outcome": "pending"}]
    row = await repo.get_nfo_review(ids[F.TITLE])
    assert row is not None and row.confidence is None and row.reason == ""

    body = (await client.post("nfo-reviews/retry", json={"all_pending": True, "kind": "field"})).json()
    assert body["accepted_fields"] == 2 and body["accepted_identities"] == 0
    assert len(fake.questions) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_identity_list_hides_context_items(client: AsyncClient, repo: Repository) -> None:
    await seed_identity(repo, "IDE-006", differences=complete_differences(), reasons=["file_runtime"])
    items = (await client.get("identity-reviews", params={"status": "pending"})).json()["items"]
    assert [d["field"] for d in items[0]["differences"]] == ["title", "runtime"]


def test_judge_identity_stores_full_comparison_and_is_stable() -> None:
    """刮削 hold 身份时把六个字段的比对一并存下; 用存下的内容重建后再判定得到同样的记录."""
    comparisons = [
        FieldComparison(F.TITLE, Verdict.CONFLICT, "译名", "原名"),
        FieldComparison(F.RUNTIME, Verdict.CONFLICT, 120, 90),
        FieldComparison(F.ACTORS, Verdict.AGREE, ["甲"], ["甲"]),
        FieldComparison(F.RELEASE, Verdict.ONLINE_ONLY, None, "2020-01-01"),
        FieldComparison(F.STUDIO, Verdict.EMPTY, None, None),
        FieldComparison(F.PUBLISHER, Verdict.AGREE, "乙", "乙"),
        FieldComparison(F.PLOT, Verdict.CONFLICT, "a", "b"),
    ]
    assessment = DifferenceAssessment(reasons=(DifferenceReason.FILE_RUNTIME,))
    finding = judge_identity(assessment, comparisons, None, file_duration=7200.0, min_confidence=0.5)
    assert finding is not None
    shown = [d for d in finding.differences if not d.get("context")]
    assert [d["field"] for d in shown] == ["title", "runtime"]
    context = {d["field"]: d for d in finding.differences if d.get("context")}
    assert set(context) == {"actors", "release", "studio", "publisher"}
    assert context["release"]["nfo"] is None and context["release"]["online"] == "2020-01-01"

    stored = IdentityReview(
        media_file_id=1,
        metadata_id=1,
        verdict=finding.verdict,
        file_duration=7200.0,
        difference_reasons=finding.difference_reasons,
        differences=finding.differences,
        status=IdentityReviewStatus.PENDING,
    )
    inputs = identity_inputs(stored)
    assert inputs is not None
    again = judge_identity(inputs[0], inputs[1], None, file_duration=7200.0, min_confidence=0.5)
    assert again is not None and again.differences == finding.differences
    # 老记录 (只有差异摘要) 重建不了.
    stored.differences = shown
    assert identity_inputs(stored) is None


def test_genders_from_raw_snapshots() -> None:
    raw = {
        "dmm": {"actors": [{"name": "甲", "gender": "female"}, {"name": "乙", "gender": "unknown"}]},
        "mgs": {"actors": [{"name": "甲", "gender": "male"}, {"name": "丙", "gender": "male"}]},
        "local_nfo": {"actors": [{"name": "丁"}]},
    }
    assert genders_from_raw(raw) == {"甲": ActorGender.FEMALE, "丙": ActorGender.MALE}


@pytest.mark.asyncio(loop_scope="function")
async def test_replace_nfo_reviews_keeps_manual_rows(repo: Repository) -> None:
    """重刮替换判定记录时, 人工处理过的行原样保留, 同字段的新行不再插入."""
    metadata_id, ids = await seed_fields(repo)
    await repo.replace_nfo_reviews(
        metadata_id,
        [
            review(F.PLOT, P, "新 NFO", "新网上"),
            review(F.STUDIO, P, "A 社", "B 社"),
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=metadata_id, limit=20)
    by_field = {r.review.field: r.review for r in rows}
    assert set(by_field) == {F.PLOT, F.STUDIO}  # 上次的待审与已判定行换成了这次的
    assert by_field[F.PLOT].id == ids[F.PLOT] and by_field[F.PLOT].status is NfoReviewStatus.MANUAL
    assert by_field[F.PLOT].nfo_value == "人工"
    assert by_field[F.STUDIO].status is P


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_cleans_generated_tags_from_candidates(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    meta = await repo.upsert_metadata("ABC-123", tags=["巨乳"])
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id, [review(F.TAGS, P, ["中文字幕", "ABC", "巨乳", "OL·4P"], ["期間限定セール", "单体作品"])]
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    review_id = rows[0].review.id
    install(app, FakeAdjudicator({F.TAGS: Ruling(choice=Choice.UNION, confidence=0.9, reason="互补")}))

    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": [review_id]})

    assert resp.status_code == 200
    stored = await repo.get_metadata(meta.id)
    assert stored is not None
    assert stored.tags == ["单体作品", "巨乳", "OL", "3P・4P"]


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_reuses_queued_organize(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    from amane.handlers import OrganizePayload

    metadata_id, ids = await seed_fields(repo, auto_organize=True)
    media = (await repo.get_media_by_metadata_id(metadata_id))[0]
    assert media.id is not None
    queued = await repo.create_task(
        TaskType.ORGANIZE, OrganizePayload(library_id=media.library_id, media_file_ids=[media.id])
    )
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="多站一致")})
    install(app, fake, translate={"日本語": "日语"})

    body = (await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TITLE]]})).json()
    assert body["organize_task_ids"] == [queued.id]
    assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_leaves_user_ui_lock_alone_for_ordered_field(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """用户在界面上只点了锁、没改值: 值与来源仍是导入写下的样子, 重试也不改值、不解锁、不动用户记录."""
    metadata_id, ids = await seed_fields(repo, nfo_sources=True)
    await repo.set_metadata_locks(metadata_id, {F.TITLE, F.TAGS, F.RUNTIME})  # 界面整体提交: 现有锁连同新锁发回来
    await repo.set_metadata_locks(metadata_id, {F.TAGS, F.RUNTIME})
    await repo.set_metadata_locks(metadata_id, {F.TITLE, F.TAGS, F.RUNTIME})  # 先解开再点锁: 标题记为用户锁
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and "title" in meta.user_locked_fields
    install(app, FakeAdjudicator(), order_fields=[F.TITLE])

    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": [ids[F.TITLE]]})

    assert resp.status_code == 200
    assert [(i["id"], i["outcome"]) for i in resp.json()["items"]] == [(ids[F.TITLE], "skipped")]
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.title == "中文标题" and meta.field_sources.get("title") == "local_nfo"
    assert "title" in meta.locked_fields and "title" in meta.user_locked_fields
    row = await repo.get_nfo_review(ids[F.TITLE])
    assert row is not None and row.status is P and row.reason == LOCKED_FIELD_NOTE


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_does_not_overwrite_hand_edited_field_outside_order_fields(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """不在 order_fields 里的字段 (演员) 被用户手改过: 大模型选网上的值也不写, 手改值与手动来源原样保留, 记为跳过."""
    metadata_id, _ = await seed_fields(repo)
    await repo.update_metadata(metadata_id, mode=WriteMode.MANUAL, actors=["手改"])
    await repo.replace_nfo_reviews(metadata_id, [review(F.ACTORS, P, ["手改", "乙"], ["甲", "丙"])])
    rows, _ = await repo.list_nfo_reviews(metadata_id=metadata_id, limit=10)
    actors_id = next(r.review.id for r in rows if r.review.field is F.ACTORS)
    fake = FakeAdjudicator({F.ACTORS: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="网上更全")})
    install(app, fake)

    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": [actors_id]})

    assert resp.status_code == 200
    assert [i["outcome"] for i in resp.json()["items"]] == ["skipped"]
    assert fake.calls == []
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.actors == ["手改"]
    assert meta.field_sources["actors"] == "manual" and "actors" in meta.locked_fields


def test_judge_identity_failed_request_is_unavailable_with_reason() -> None:
    """请求失败 (identity.failed) 记 UNAVAILABLE 并带失败理由; 模型自己判不了仍是 UNDECIDED."""
    assessment = DifferenceAssessment(reasons=(DifferenceReason.FILE_RUNTIME,))
    failed = IdentityRuling(same_film=SameFilm.UNDECIDED, confidence=0, reason="裁决请求失败：超时", failed=True)
    finding = judge_identity(assessment, [], failed, file_duration=7200.0, min_confidence=0.5)
    assert finding is not None
    assert (finding.verdict, finding.reason) == (IdentityVerdict.UNAVAILABLE, "裁决请求失败：超时")
    undecided = IdentityRuling(same_film=SameFilm.UNDECIDED, confidence=0, reason="证据不足")
    finding = judge_identity(assessment, [], undecided, file_duration=7200.0, min_confidence=0.5)
    assert finding is not None and finding.verdict is IdentityVerdict.UNDECIDED


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_field_review_is_unadjudicated_and_retry_redecides(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    """请求失败写下的字段审核 (理由是失败类别): 仍算「没经过大模型」, 重试照常重新裁决; 也不当作模型答的「拿不准」沿用."""
    metadata_id, _ids = await seed_fields(repo, auto_organize=True)
    await repo.replace_nfo_reviews(
        metadata_id,
        [review(F.TITLE, P, "中文标题", "日本語", reason="裁决请求失败：内容审核拦截", evidence={"dmm": "日本語"})],
    )
    assert [f.number for f in await repo.list_unadjudicated_files()] == ["ABC-123"]
    rows, _ = await repo.list_nfo_reviews(metadata_id=metadata_id, status=P, limit=10)
    assert len(rows) == 1 and ruling_from_review(rows[0].review) is None
    review_id = rows[0].review.id
    assert review_id is not None
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="多站一致")})
    install(app, fake)
    resp = await client.post("nfo-reviews/retry", json={"field_review_ids": [review_id]})
    assert resp.status_code == 200
    assert [i["outcome"] for i in resp.json()["items"]] == ["decided"]
    row = await repo.get_nfo_review(review_id)
    assert row is not None and row.status is NfoReviewStatus.LLM


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("reason", ["", "裁决请求失败：内容审核拦截"])
async def test_replace_keep_marks_locked_pending_rows_whatever_the_unadjudicated_reason(
    repo: Repository, reason: str
) -> None:
    """被锁保留的待审行 (理由为空或是失败理由) 都补「已锁定」说明, 之后不再被批量重新裁决选中."""
    meta = await repo.upsert_metadata("KEEP-001", title="t")
    assert meta.id is not None
    library = await repo.create_library(name="k", path="/k")
    assert library.id is not None
    await repo.create_media_file(library_id=library.id, path="/k/a.mp4", metadata_id=meta.id)
    await repo.replace_nfo_reviews(meta.id, [review(F.TITLE, P, "a", "b", reason=reason)])
    assert [f.number for f in await repo.list_unadjudicated_files()] == ["KEEP-001"]
    await repo.replace_nfo_reviews(meta.id, [], keep=[F.TITLE])
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    assert [r.review.reason for r in rows] == [LOCKED_FIELD_NOTE]
    assert await repo.list_unadjudicated_files() == []
