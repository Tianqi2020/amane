"""(fork) 译名里还有假名不算译好: 重试, 仍有假名按失败处理; 旧的自动译名重译, 手改的不动."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.enums import Language
from amane.handlers.tag_translation import TagTranslator

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.llm.protocol import Translator

pytestmark = pytest.mark.asyncio


class _Replies:
    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.cache_flags: list[bool] = []

    async def translate(self, text: str, target: Language, field: Any, *, use_cache: bool = True, **_: Any) -> str:
        self.cache_flags.append(use_cache)
        return self.replies.pop(0)


def _translator(repo: Repository, fake: _Replies) -> TagTranslator:
    return TagTranslator(repo, cast("Translator", fake))


async def test_retries_until_no_kana(repo: Repository) -> None:
    fake = _Replies("硬核ハード", "硬核部门")

    out = await _translator(repo, fake).translate(["ハード部"], Language.ZH_CN, use_cache=True)

    assert out.tags == ["硬核部门"] and not out.failed
    assert fake.cache_flags == [True, False]


async def test_still_kana_is_a_failure_and_not_stored(repo: Repository) -> None:
    fake = _Replies("ハード一", "ハード二", "ハード三")

    out = await _translator(repo, fake).translate(["ハード部"], Language.ZH_CN, use_cache=True)

    assert out.tags == ["ハード部"] and out.failed
    assert not await repo.tag_translated_names(Language.ZH_CN)


async def test_stored_kana_translation_is_redone_but_manual_is_kept(repo: Repository) -> None:
    await repo.add_tag_translation("ハード部", "硬核ハード", Language.ZH_CN)
    fake = _Replies("硬核部门")

    out = await _translator(repo, fake).translate(["ハード部"], Language.ZH_CN, use_cache=True)
    again = await _translator(repo, _Replies()).translate(["ハード部"], Language.ZH_CN, use_cache=True)

    assert out.tags == again.tags == ["硬核部门"]
