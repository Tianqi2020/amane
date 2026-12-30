"""G02a-06: 中文简介里整句没译的日文单独补译时, 本人的假名名字应照原文保留.

前提: 维基中文版简介夹着一整句日文, 句中有演员本人的假名展示名; 翻译模型会把假名人名改成汉字 (模块说明记的已知现象),
但占位符原样带回. 用替身翻译器模拟这一行为."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.handlers import ActorOverviewTranslatePayload

from ..handlers.test_actor_overview_translate import FakeTranslator, _actor, _run, _shown

if TYPE_CHECKING:
    from amane.db.repository import Repository

NAME = "さつき恵奈"
SENTENCE = f"その後、{NAME}は引退することを発表しました。"


class Rewriting(FakeTranslator):
    async def translate_overview(self, text, target, *, use_cache=True, glossary=()):  # type: ignore[no-untyped-def]
        self.calls.append((text, use_cache))
        held = text.removeprefix("その後、").removesuffix("は引退することを発表しました。")
        return f"此后，{held.replace(NAME, '皋月惠奈')}宣布引退。"


@pytest.mark.asyncio
async def test_mended_japanese_sentence_keeps_the_kana_name(repo: Repository) -> None:
    text = f"她是日本的演员。{SENTENCE}兴趣是读书。"
    actor_id = await _actor(repo, NAME, text, url="https://zh.wikipedia.org/wiki/x")
    translator = Rewriting({})
    await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    shown = await _shown(repo, actor_id)
    assert translator.calls, "sentence never sent"
    assert shown is not None and NAME in shown, f"sent {translator.calls[0][0]!r}; shown {shown!r}"
