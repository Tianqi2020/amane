"""(fork) 审计翻译组 1: 库里已经写进去的拒答句, 由现成的重译机制认出来并重做 (手改、锁定的不动)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.actor_overview import display_overview, display_tagline, source_hash
from amane.db.localized_name_models import LocalizedName, LocalizedNameStatus, NameKind, NameOrigin
from amane.db.models import (
    ActorOverviewFilter,
    ActorOverviewTranslation,
    ActorTaglineTranslation,
    OverviewTranslationStatus,
)
from amane.db.repo_types import ActorBrowseParams
from amane.enums import Language
from amane.handlers import ActorOverviewTranslatePayload
from amane.handlers.tag_translation import TagTranslator
from amane.localized_names.generate import decide

from .test_actor_overview_translate import JA, ZH, FakeTranslator, _actor, _row, _run, _shown
from .test_tag_translation_kana import _Replies, _translator

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

REFUSAL = "抱歉，我无法翻译这段内容。"


async def test_stored_tag_refusal_is_asked_again_and_replaced(repo: Repository) -> None:
    await repo.add_tag_translation("ハード部", REFUSAL, Language.ZH_CN)

    out = await _translator(repo, _Replies("硬核部门")).translate(["ハード部"], Language.ZH_CN, use_cache=True)
    again = await _translator(repo, _Replies()).translate(["ハード部"], Language.ZH_CN, use_cache=True)

    assert out.tags == again.tags == ["硬核部门"]
    assert await repo.tag_translated_names(Language.ZH_CN) == {"硬核部门"}


async def test_stored_tag_refusal_without_translator_keeps_the_original(repo: Repository) -> None:
    await repo.add_tag_translation("ハード部", REFUSAL, Language.ZH_CN)

    out = await TagTranslator(repo, None).translate(["ハード部"], Language.ZH_CN, use_cache=True)

    assert out.tags == ["ハード部"] and out.failed


@pytest.mark.parametrize(("origin", "redo"), [(NameOrigin.MACHINE, True), (NameOrigin.MANUAL, False)])
def test_stored_name_refusal_is_redone_unless_manual(origin: NameOrigin, redo: bool) -> None:
    row = LocalizedName(
        kind=NameKind.SERIES,
        source_key="",
        source_text="ナンパ",
        target=Language.ZH_CN,
        value=REFUSAL,
        origin=origin,
        status=LocalizedNameStatus.OK,
    )

    got = decide(NameKind.SERIES, "ナンパ", Language.ZH_CN, existing=row, recognized=None, machine_allowed=True)

    assert got.needs_machine is redo


async def test_stored_actor_overview_refusal_is_redone(repo: Repository) -> None:
    actor_id = await _actor(repo, "Ref", JA)
    await repo.save_overview_translation(
        actor_id,
        expected_overview=JA,
        record=ActorOverviewTranslation(
            actor_id=actor_id,
            source_hash=source_hash(JA),
            status=OverviewTranslationStatus.OK,
            source_lang="ja",
            target_lang=Language.ZH_CN,
            translated_text=REFUSAL,
        ),
    )

    actor = await repo.get_actor(actor_id)
    assert actor is not None
    assert display_overview(actor, await _row(repo, actor_id)) == JA
    assert await repo.list_overview_translate_candidates() == [actor_id]
    pending, _ = await repo.browse_actors(ActorBrowseParams(overview_translation=ActorOverviewFilter.PENDING))
    assert [i.id for i in pending] == [actor_id]
    assert (await repo.overview_statuses([actor_id]))[actor_id] == "pending"

    # 重做仍没拿到译文: 拒答行换成失败行, 不当「保留原有的 OK 译文」
    await _run(repo, FakeTranslator(fail=True), ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    row = await _row(repo, actor_id)
    assert row is not None and row.status is OverviewTranslationStatus.FAILED and row.translated_text is None

    await _run(repo, FakeTranslator(), ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    assert await _shown(repo, actor_id) == ZH


async def test_stored_tagline_refusal_is_redone(repo: Repository) -> None:
    actor_id = await _actor(repo, "Tag", None)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.tagline = JA
    await repo.save_actor(actor)
    record = ActorTaglineTranslation(
        source_hash=source_hash(JA),
        source_text=JA,
        status=OverviewTranslationStatus.OK,
        target_lang=Language.ZH_CN,
        translated_text=REFUSAL,
    )
    await repo.save_tagline_translation(record)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    assert display_tagline(actor, record) == JA

    await _run(repo, FakeTranslator(), ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert (await repo.tagline_translations([JA]))[JA].translated_text == ZH


async def test_tagline_timeout_is_recorded_as_timeout(repo: Repository) -> None:
    """(fork) 审计翻译组 4 的同类: 一句话介绍超时也记成超时, 不记「输出不可用」."""
    actor_id = await _actor(repo, "Slow", None)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.tagline = JA
    await repo.save_actor(actor)

    await _run(repo, FakeTranslator(fail=True), ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert (await repo.tagline_translations([JA]))[JA].error_kind == "timeout"
