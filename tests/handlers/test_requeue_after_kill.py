"""改库后才排 NFO 同步的几种任务: 做到一半被强杀 (不走任何收尾), 重启清扫放回队列后接着做完, 结果与一次做完相同, 并排全量过期检查."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest

from amane.config import FacetDedupConfig, HotSettings
from amane.db.models import FacetDedupStatus, FacetKind, ImageReviewStatus, TaskStatus, TaskType
from amane.enums import Language
from amane.handlers import (
    ActorDupMergeHandler,
    ActorDupMergePayload,
    FacetDedupHandler,
    FacetDedupPayload,
    ReviewRejudgeHandler,
    ReviewRejudgePayload,
    TagTranslateLeftoverHandler,
    TagTranslateLeftoverPayload,
    TagTranslationRepairHandler,
    TagTranslationRepairPayload,
)
from amane.reviews.rejudge.image import ImageRejudger
from amane.reviews.rejudge.protocol import RejudgeKind
from amane.scheduler.worker import REQUEUE_ON_SHUTDOWN
from amane.sources import SOURCES_DB_NAME, SourcesStore

from ..api.test_review_rejudge import _low_res_review
from ..api.test_review_rejudge_frozen import _second_review
from .test_actor_dup_merge import STRONG, _actor, _cross_sign
from .test_facet_dedup import _tags
from .test_tag_translate_leftover import FakeTranslator, _names, _rows, _seed
from .test_tag_translate_leftover import _hot as _leftover_hot
from .test_tag_translation_repair import _add_rows, _seed_tags, _tag_names, _zh_hot

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


class Killed(BaseException):
    """进程被强杀: 处理器里的 ``except Exception`` 拦不住."""


def _kill_after_first(monkeypatch: pytest.MonkeyPatch, target: object, name: str) -> None:
    """``target.name`` 第一次做完 (事务已提交) 后立刻「强杀」."""
    real = getattr(target, name)

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        await real(*args, **kwargs)
        raise Killed

    monkeypatch.setattr(target, name, wrapper)


async def _never(*args: Any, **kwargs: Any) -> int:
    return 0  # 强杀时 ``finally`` 里的提交也不会执行


async def _start(repo: Repository, task_type: TaskType) -> int:
    task = await repo.create_task(task_type, payload={})
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == task.id and task.id is not None
    return task.id


async def _restart(repo: Repository, task_id: int, run: Callable[[], Awaitable[object]]) -> None:
    with pytest.raises(Killed):
        await run()
    await repo.recover_interrupted_tasks(REQUEUE_ON_SHUTDOWN)
    task = await repo.get_task(task_id)
    assert task is not None and task.status is TaskStatus.QUEUED
    [check] = await repo.list_tasks(task_types=[TaskType.OUTPUTS_STALE_CHECK])
    assert check.status is TaskStatus.QUEUED and check.payload == {}  # 全量: 漏掉同步的 NFO 标成「需要重写」


async def test_tag_translation_repair(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed_tags(repo, {"不倫": 1, "学園": 1})
    await _add_rows(repo, [("フリン", "不倫")])
    task_id = await _start(repo, TaskType.TAG_TRANSLATION_REPAIR)

    async def run() -> object:
        return await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    with monkeypatch.context() as patch:
        _kill_after_first(patch, repo, "move_library_tag")
        patch.setattr("amane.handlers.tag_translation_repair.submit_rename_sync", _never)
        await _restart(repo, task_id, run)
    await run()

    assert sorted(await _tag_names(repo)) == sorted(["不伦", "学园"])
    # 译名表和改名同一事务: 中断时已改的那个标签, 表里不会还指着旧名
    assert await repo.tag_translated_names(Language.ZH_CN) in (["不伦"], {"不伦"})


async def test_tag_translate_leftover(repo: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "amane.handlers.tag_translate_leftover.backup_sqlite_database", lambda *a, **k: tmp_path / "x.bak"
    )
    await _seed(repo, {"おねえちゃん": 2, "ツンツン": 1})
    fake = FakeTranslator({"おねえちゃん": "大姐头", "ツンツン": "傲傲娇"})
    task_id = await _start(repo, TaskType.TAG_TRANSLATE_LEFTOVER)

    async def run() -> object:
        handler = TagTranslateLeftoverHandler(repo, _leftover_hot(), fake, data_dir=tmp_path)
        return await handler.handle(TagTranslateLeftoverPayload(dry_run=False))

    with monkeypatch.context() as patch:
        _kill_after_first(patch, repo, "move_library_tag")
        patch.setattr("amane.handlers.tag_translate_leftover.submit_rename_sync", _never)
        await _restart(repo, task_id, run)
    await run()

    assert await _names(repo) == {"大姐头": 2, "傲傲娇": 1}
    assert {s: r.translated for s, r in (await _rows(repo)).items()} == {"おねえちゃん": "大姐头", "ツンツン": "傲傲娇"}
    assert fake.calls.count("おねえちゃん") == 1  # 已改好的不再问模型


async def test_facet_dedup(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await _tags(repo, {"3P・4P": 3, "3P、4P": 1, "4时间以上作品": 2, "4時間以上作品": 1})
    await repo.add_tag_translation("さんぴー", "3P、4P", Language.ZH_CN)
    await repo.add_tag_translation("よじかん", "4時間以上作品", Language.ZH_CN)
    hot = HotSettings()
    hot.facet_dedup = FacetDedupConfig()
    task_id = await _start(repo, TaskType.FACET_DEDUP)

    async def run() -> object:
        return await FacetDedupHandler(repo, hot).handle(FacetDedupPayload(kind=FacetKind.TAG, sync_nfo=True))

    with monkeypatch.context() as patch:
        _kill_after_first(patch, repo, "merge_facet_group")
        await _restart(repo, task_id, run)
    await run()

    assert sorted(e.name for e in await repo.list_facet_dedup_entities(FacetKind.TAG)) == ["3P・4P", "4时间以上作品"]
    assert set(await repo.tag_translated_names(Language.ZH_CN)) == {"3P・4P", "4时间以上作品"}
    reviews, _ = await repo.list_facet_dedup_reviews()
    assert [r.status for r in reviews] == [FacetDedupStatus.AUTO_MERGED] * 2  # 不重复合并, 没有重复待审


async def test_actor_dup_merge(fk_repo: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = fk_repo
    other = {"minnano": "https://www.minnano-av.com/actress200.html", "avbase": "66"}
    await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
    await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    await _actor(repo, "测试丙", ["C-1", "C-2"], provider_ids=other)
    await _actor(repo, "测试丁", ["D-1"], provider_ids=other)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    try:
        await _cross_sign(repo, store)
        hot = HotSettings()
        hot.facet_dedup = FacetDedupConfig(actor_single_source_min=0)
        task_id = await _start(repo, TaskType.ACTOR_DUP_MERGE)

        async def run() -> object:
            handler = ActorDupMergeHandler(repo, hot, store)
            return await handler.handle(ActorDupMergePayload(dry_run=False, sync_nfo=True))

        with monkeypatch.context() as patch:
            _kill_after_first(patch, repo, "merge_facet_group")
            await _restart(repo, task_id, run)
        await run()
    finally:
        await store.close()

    assert sorted(e.name for e in await repo.list_facet_dedup_entities(FacetKind.ACTOR)) == ["测试丙", "测试甲"]
    reviews, _ = await repo.list_facet_dedup_reviews()
    assert [r.status for r in reviews] == [FacetDedupStatus.AUTO_MERGED] * 2


async def test_review_rejudge(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [await _low_res_review(repo), await _second_review(repo)]
    hot = HotSettings()
    preview = await ReviewRejudgeHandler(repo, hot).handle(ReviewRejudgePayload(kind=RejudgeKind.IMAGE, dry_run=True))
    assert preview.result is not None and preview.result.preview is not None
    preview_id = preview.result.preview.preview_id
    task_id = await _start(repo, TaskType.REVIEW_REJUDGE)
    monkeypatch.setattr("amane.handlers.review_rejudge.get_task_id", lambda: task_id)

    async def run() -> Any:
        payload = ReviewRejudgePayload(kind=RejudgeKind.IMAGE, preview_id=preview_id)
        return await ReviewRejudgeHandler(repo, hot).handle(payload)

    with monkeypatch.context() as patch:
        _kill_after_first(patch, ImageRejudger, "apply")
        await _restart(repo, task_id, run)
    result = (await run()).result

    assert result.applied == {"withdraw": 2} and result.skipped_changed == 0 and len(result.log_ids) == 2
    for row_id in rows:
        row = await repo.get_image_review(row_id)
        assert row is not None and row.status is not ImageReviewStatus.PENDING


@pytest.mark.parametrize("frozen", [True, False])
async def test_review_rejudge_expired_on_resume_reports_the_rows_already_written(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, frozen: bool
) -> None:
    await _low_res_review(repo)
    await _second_review(repo)
    hot = HotSettings()
    hot.reviews.rejudge_frozen_scope = frozen
    preview = await ReviewRejudgeHandler(repo, hot).handle(ReviewRejudgePayload(kind=RejudgeKind.IMAGE, dry_run=True))
    assert preview.result is not None and preview.result.preview is not None
    payload = ReviewRejudgePayload(
        kind=RejudgeKind.IMAGE,
        preview_id=preview.result.preview.preview_id,
        token=preview.result.preview.token,
    )
    task_id = await _start(repo, TaskType.REVIEW_REJUDGE)
    monkeypatch.setattr("amane.handlers.review_rejudge.get_task_id", lambda: task_id)

    async def run() -> Any:
        return await ReviewRejudgeHandler(repo, hot).handle(payload)

    with monkeypatch.context() as patch:
        _kill_after_first(patch, ImageRejudger, "apply")
        await _restart(repo, task_id, run)
    monkeypatch.setattr("amane.db.repos.review_rejudge.PREVIEW_TTL", timedelta(0))  # 停得太久, 预估过期
    result = (await run()).result

    assert result.stale and result.task_id == task_id
    assert result.applied == {"withdraw": 1} and len(result.log_ids) == 1
