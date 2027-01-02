"""(fork, Q453) 中文简介里整句没译的日文单独补译时走专名保护: 本人的假名名字照原文保留."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.handlers import ActorOverviewTranslatePayload

from .test_actor_overview_translate import WIKI_ZH, FakeTranslator, _actor, _run, _shown

if TYPE_CHECKING:
    from collections.abc import Sequence

    from amane.db.repository import Repository
    from amane.enums import Language

NAME = "さつき恵奈"
SENTENCE = f"その後、{NAME}は引退することを発表しました。"
TEXT = f"她是日本的演员。{SENTENCE}兴趣是读书。"


class Rewriting(FakeTranslator):
    """模型会把假名人名改成汉字, 占位符原样带回; ``drop`` 时把占位符弄丢."""

    drop = False

    async def translate_overview(
        self, text: str, target: Language, *, use_cache: bool = True, glossary: Sequence[str] = ()
    ) -> str | None:
        self.calls.append((text, use_cache))
        held = text.removeprefix("その後、").removesuffix("は引退することを発表しました。")
        return f"此后，{'皋月惠奈' if self.drop else held.replace(NAME, '皋月惠奈')}宣布引退。"


@pytest.mark.asyncio
async def test_mended_japanese_sentence_keeps_the_kana_name(repo: Repository) -> None:
    actor_id = await _actor(repo, NAME, TEXT, url=WIKI_ZH)
    translator = Rewriting({})
    await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    assert translator.calls and NAME not in translator.calls[0][0]
    shown = await _shown(repo, actor_id)
    assert shown is not None and NAME in shown and "宣布引退" in shown


@pytest.mark.asyncio
async def test_sentence_stays_original_when_the_name_is_lost_twice(repo: Repository) -> None:
    actor_id = await _actor(repo, NAME, TEXT, url=WIKI_ZH)
    translator = Rewriting({})
    translator.drop = True
    await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    assert [use_cache for _, use_cache in translator.calls] == [True, False]
    shown = await _shown(repo, actor_id)
    assert shown is not None and NAME in shown and "皋月惠奈" not in shown


@pytest.mark.asyncio
async def test_q453_mended_sentence_is_sent_with_a_placeholder(repo: Repository) -> None:
    """Q453 (G02a-06): 补译整句日文时本人名字换成占位符送出."""
    actor_id = await _actor(repo, NAME, TEXT, url=WIKI_ZH)
    translator = Rewriting({})
    await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    assert "⟦T1⟧" in translator.calls[0][0]
