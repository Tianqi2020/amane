"""共演待审 / 演员资料来源待审的「大模型先判、把握高的进建议批量确认」 (用户 12-18 #4)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.review_suggest import (
    SuggestQuestion,
    SuggestRuling,
    build_user_prompt,
    parse_rulings,
    system_prompt,
)
from amane.db.models import (
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    CostarStatus,
    ReviewSuggestionKind,
    TaskType,
)
from amane.db.repos.actor_field_reviews import ActorFieldReviewDraft, ActorIdentityDraft
from amane.db.repos.review_suggestions import SuggestionDraft
from amane.handlers.review_suggest import ReviewSuggestService

if TYPE_CHECKING:
    from amane.db.repository import Repository

COSTAR = ReviewSuggestionKind.COSTAR
SOURCE = ReviewSuggestionKind.ACTOR_SOURCE
QS = [SuggestQuestion(1, "a", ("x",)), SuggestQuestion(2, "b", ())]


def test_parse_rulings_accepts_only_the_two_choices_of_the_kind() -> None:
    text = (
        '<think>x</think>{"rulings": [{"id": 1, "choice": "adopt", "confidence": 0.9, "reason": "r"},'
        '{"id": 2, "choice": "same", "confidence": 0.9, "reason": "不是共演的结论"},'
        '{"id": 9, "choice": "reject", "confidence": 1, "reason": "题号不存在"}]}'
    )
    got = parse_rulings(text, COSTAR, QS)
    assert got is not None and set(got) == {1, 2}
    assert got[1].choice == "adopt" and got[1].confidence == 0.9
    assert got[2].choice is None and got[2].confidence == 0  # 结论不在这一类的两个里: 按无法判断
    assert parse_rulings("not json", COSTAR, QS) is None and parse_rulings(None, COSTAR, QS) is None


def test_prompts_treat_facts_as_data_and_never_offer_the_old_nfo() -> None:
    assert "adopt" in system_prompt(COSTAR) and "same" in system_prompt(SOURCE)
    assert "旧 NFO 不是可靠来源" in system_prompt(COSTAR)
    assert "NFO" not in build_user_prompt(COSTAR, [SuggestQuestion(1, "ABC-1 · 甲", ("来源 javdb 写的是「甲」",))])


class FakeAsker:
    def __init__(self, choice: str | None, confidence: float, *, fail: bool = False) -> None:
        self.choice, self.confidence, self.fail = choice, confidence, fail
        self.calls: list[Sequence[SuggestQuestion]] = []

    async def suggest_reviews(
        self, kind: ReviewSuggestionKind, questions: Sequence[SuggestQuestion]
    ) -> dict[int, SuggestRuling] | None:
        self.calls.append(questions)
        if self.fail:
            return None
        return {
            q.id: SuggestRuling(id=q.id, choice=self.choice, confidence=self.confidence, reason="依据")
            for q in questions
        }


def _costar(name: str) -> dict:
    return {
        "name": name,
        "status": "pending",
        "reason": "single_source",
        "sources": ["javdb"],
        "groups": ["javdb"],
        "written": {"javdb": name},
    }


async def _pending_costars(repo: Repository, number: str, names: list[str]) -> int:
    meta = await repo.upsert_metadata(number=number, title="t", actors=["主演"])
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_costar(n) for n in names])
    return meta.id


@pytest.mark.asyncio
async def test_costar_suggest_then_batch_confirm_adopts_or_revokes(repo: Repository) -> None:
    meta_id = await _pending_costars(repo, "RS-001", ["甲", "乙"])
    service = ReviewSuggestService(repo, FakeAsker("adopt", 0.9), 0.8)
    asked = await service.ask(COSTAR, 10)
    assert (asked.asked, asked.suggested, asked.failed) == (2, 2, 0)
    items = await service.suggested(COSTAR)
    assert {i.subject.split(" · ")[1] for i in items} == {"甲", "乙"} and all(i.applies for i in items)

    done = await service.confirm(COSTAR, {items[0].ref_id: items[0].choice})  # 只确认选中的一条
    assert done.done == [items[0].ref_id] and done.failed == {}
    rows = {r.name: r.status for r in await repo.list_costar_records(meta_id)}
    assert sorted(rows.values(), key=str) == sorted([CostarStatus.ADOPTED, CostarStatus.PENDING], key=str)


@pytest.mark.asyncio
async def test_low_confidence_and_stale_suggestions_are_not_listed(repo: Repository) -> None:
    meta_id = await _pending_costars(repo, "RS-002", ["甲"])
    assert await ReviewSuggestService(repo, FakeAsker("adopt", 0.5), 0.8).ask(COSTAR, 10)
    service = ReviewSuggestService(repo, None, 0.8)
    assert await service.suggested(COSTAR) == []  # 把握度低于门槛
    again = await ReviewSuggestService(repo, FakeAsker("reject", 0.95), 0.8).ask(COSTAR, 10)
    assert again.asked == 0  # 已有有效建议 (哪怕把握低) 不重复问
    await repo.put_review_suggestions(COSTAR, [SuggestionDraft(meta_id, "甲", "reject", 0.95, "依据")])
    assert len(await service.suggested(COSTAR)) == 1
    await repo.replace_costar_records(meta_id, [_costar("甲")])  # 待审行被重算: 之前的建议作废
    assert await service.suggested(COSTAR) == []


@pytest.mark.asyncio
async def test_ask_skips_rows_that_already_have_a_fresh_suggestion_and_reports_failures(repo: Repository) -> None:
    await _pending_costars(repo, "RS-003", ["甲"])
    first = FakeAsker("adopt", 0.9)
    await ReviewSuggestService(repo, first, 0.8).ask(COSTAR, 10)
    second = FakeAsker("adopt", 0.9)
    again = await ReviewSuggestService(repo, second, 0.8).ask(COSTAR, 10)
    assert again.asked == 0 and second.calls == []
    await _pending_costars(repo, "RS-004", ["乙"])
    failed = await ReviewSuggestService(repo, FakeAsker(None, 0, fail=True), 0.8).ask(COSTAR, 10)
    assert (failed.asked, failed.failed, failed.suggested) == (1, 1, 0)
    unavailable = await ReviewSuggestService(repo, None, 0.8).ask(COSTAR, 10)
    assert unavailable.unavailable


async def _unverified_source(repo: Repository, name: str) -> int:
    await repo.upsert_metadata(f"RS-{name}", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    await repo.replace_actor_field_reviews(
        actor.id,
        [
            ActorFieldReviewDraft(
                "source:minnano", ActorFieldReviewKind.UNVERIFIED, {"x": ["minnano"]}, None, "没有作品证据"
            )
        ],
    )
    return actor.id


@pytest.mark.asyncio
async def test_actor_source_only_other_is_executed_by_the_batch(repo: Repository) -> None:
    other_id = await _unverified_source(repo, "甲")
    await ReviewSuggestService(repo, FakeAsker("other", 0.9), 0.8).ask(SOURCE, 10)
    service = ReviewSuggestService(repo, None, 0.8)
    [item] = await service.suggested(SOURCE)
    assert item.choice == "other" and item.applies
    assert (await service.confirm(SOURCE, {item.ref_id: item.choice})).done == [item.ref_id]
    [row] = await repo.list_actor_field_reviews(actor_id=other_id)
    assert row.status is ActorFieldReviewStatus.RESOLVED

    # 「是同一人」也由批量确认执行 (与逐条确认同一条路径 adopt_actor_source): 待审结案、这个站的身份判定记为采用并带标记、排一次按缓存的演员刮削
    same_id = await _unverified_source(repo, "乙")
    await repo.replace_actor_identity_records(
        same_id, [ActorIdentityDraft("minnano", "none", "held", 0, 0, "未采用", {}, None)]
    )
    await ReviewSuggestService(repo, FakeAsker("same", 0.95), 0.8).ask(SOURCE, 10)
    [only_same] = await service.suggested(SOURCE)
    assert only_same.choice == "same" and only_same.applies
    assert (await service.confirm(SOURCE, {only_same.ref_id: only_same.choice})).done == [only_same.ref_id]
    [row] = await repo.list_actor_field_reviews(actor_id=same_id)
    assert row.status is ActorFieldReviewStatus.RESOLVED and row.resolution == "adopted"
    [record] = await repo.list_actor_identity_records(same_id)
    assert record.status == "accepted" and record.detail.get("adopted") is True
    tasks = await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE])
    assert [t.payload["actor_id"] for t in tasks] == [same_id]


@pytest.mark.asyncio
async def test_adopting_a_foreign_site_is_refused(repo: Repository) -> None:
    actor_id = await _unverified_source(repo, "丙")
    await repo.replace_actor_identity_records(
        actor_id, [ActorIdentityDraft("minnano", "foreign", "foreign", 0, 5, "零重合", {}, None)]
    )
    [review] = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.id is not None
    with pytest.raises(ValueError, match="零重合"):
        await repo.adopt_actor_source(review.id)


@pytest.mark.asyncio
async def test_adoption_records_the_page_fingerprint_and_lapses_when_the_page_changes(repo: Repository) -> None:
    """「确认是同一人」只认确认时看到的那份页面: 记下页面快照指纹, 之后页面内容变了确认失效 (回到按作品核对判定); 取得时间不同不算变."""
    from amane.crawlers.actor import ActorMetadata
    from amane.handlers.actor_scrape import _adoption_still_valid

    actor_id = await _unverified_source(repo, "丁")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {"minnano": {"name": "丁", "height": 160, "fetched_at": "2026-01-01T00:00:00+00:00"}}
    await repo.save_actor(actor)
    await repo.replace_actor_identity_records(
        actor_id, [ActorIdentityDraft("minnano", "none", "held", 0, 0, "未采用", {}, None)]
    )
    [review] = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.id is not None
    await repo.adopt_actor_source(review.id)
    [record] = await repo.list_actor_identity_records(actor_id)
    assert record.detail.get("adopted") is True and record.detail.get("adopted_fingerprint")

    same_page = ActorMetadata(name="丁", height=160, fetched_at="2026-02-01T00:00:00+00:00")
    assert _adoption_still_valid(record.detail, same_page, "minnano")
    assert not _adoption_still_valid(record.detail, ActorMetadata(name="丁", height=170), "minnano")
    # 只看身份相关字段: 作品列表 / 头像 / 简介变了确认仍有效; 名字或生日变了失效
    busier = ActorMetadata(
        name="丁", height=160, overview="新简介", image_urls=["https://x/new.jpg"], film_numbers=["A-1"]
    )
    assert _adoption_still_valid(record.detail, busier, "minnano")
    assert not _adoption_still_valid(record.detail, ActorMetadata(name="丙", height=160), "minnano")
    assert not _adoption_still_valid(
        record.detail, ActorMetadata(name="丁", height=160, birthday="1999-01-01"), "minnano"
    )
    assert _adoption_still_valid(record.detail, None, "minnano")  # 这次没取到这个站: 照旧认
    assert _adoption_still_valid({"adopted": True}, ActorMetadata(name="丁"), "minnano")  # 没记指纹的旧记录照旧认
