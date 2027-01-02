"""(Q570, A-04) 译文缓存按原文做键: 术语表加减名字不让旧译文失效; 只有原文变了才重新翻译."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.db.repository import Repository
from amane.enums import Language, MetadataField
from amane.handlers.translation_rekey import rekey_translation_cache
from amane.llm.cache import TranslationCache
from amane.llm.term_guard import protect
from amane.llm.translator import LLMTranslator, PriorTranslation, asking_from, prior_translations

T, F = Language.ZH_CN, MetadataField.PLOT
SOURCE = "架空りんは先生の涼子と出会った。二人はそのまま旅行に出かけた。"
ANSWER = "⟦T1⟧和老师凉子相遇了。两个人就这样出门旅行了。"


def _translator(cache: TranslationCache, calls: list[int], answer: str = ANSWER) -> LLMTranslator:
    def respond(_m: list[ModelMessage], _i: AgentInfo) -> ModelResponse:
        calls.append(1)
        return ModelResponse(parts=[TextPart(answer)])

    return LLMTranslator(FunctionModel(respond), cache, rate_limit=1000)


@pytest.mark.parametrize("terms_after", [["架空りん", "涼子"], []])
@pytest.mark.asyncio
async def test_changing_terms_keeps_the_translation(tmp_path: Path, terms_after: list[str]) -> None:
    cache, calls = TranslationCache(tmp_path / "t.db"), []
    translator = _translator(cache, calls, "⟦T1⟧和老师涼子相遇了。两个人就这样出门旅行了。")
    first = protect(SOURCE, ["架空りん"])
    assert first.restore(await translator.translate(first.text, T, F) or "") is not None

    after = protect(SOURCE, terms_after)
    again = await translator.translate(after.text, T, F)
    assert len(calls) == 1
    restored = after.restore(again or "")
    assert restored == "架空りん和老师涼子相遇了。两个人就这样出门旅行了。"
    assert not after.missing(restored)
    await cache.close()


@pytest.mark.asyncio
async def test_changed_source_is_translated_again(tmp_path: Path) -> None:
    cache, calls = TranslationCache(tmp_path / "t.db"), []
    translator = _translator(cache, calls)
    await translator.translate(protect(SOURCE, ["架空りん"]).text, T, F)
    await translator.translate(protect(SOURCE + "帰りは雨だった。", ["架空りん"]).text, T, F)
    assert len(calls) == 2
    await cache.close()


@pytest.mark.asyncio
async def test_old_rows_are_copied_once(tmp_path: Path, repo: Repository) -> None:
    """以前按送翻译写法存的行: 复制到原文键下, 术语表再变也认得到; 旧行留着; 只跑一次."""
    cache = TranslationCache(tmp_path / "t.db")
    await repo.upsert_metadata(number="RK-1", plot="x", actors=["架空りん"], raw={"somesite": {"plot": SOURCE}})
    sent = protect(SOURCE, ["架空りん"])
    await cache.put(str(sent.text), T, F, "p", ANSWER, "m1")

    assert await rekey_translation_cache(repo, cache) == {"added": 1, "conflicts": 0, "unrestorable": 0, "pinned": 0}
    assert [c.translation for c in await cache.candidates(SOURCE, T, F)] == [
        "架空りん和老师凉子相遇了。两个人就这样出门旅行了。"
    ]
    assert [c.translation for c in await cache.candidates(str(sent.text), T, F)] == [ANSWER]
    assert await rekey_translation_cache(repo, cache) is None
    await cache.close()


@pytest.mark.asyncio
async def test_library_text_stays_first(tmp_path: Path, repo: Repository) -> None:
    """库里现行译文和缓存旧行不一样: 补键后按原文先取到的是库里这份."""
    cache = TranslationCache(tmp_path / "t.db")
    shown = "架空りん和老师凉子见面了。两个人就这样出门旅行了。".replace("凉子", "涼子")
    await repo.upsert_metadata(number="RK-2", plot=shown, actors=["架空りん"], raw={"somesite": {"plot": SOURCE}})
    meta = (await repo.get_metadata_by_ids(sorted(await repo.live_metadata_ids())))[0]
    await repo.update_metadata(meta.id or 0, field_sources={"plot": "somesite"})
    await cache.put(
        str(protect(SOURCE, ["架空りん"]).text), T, F, "p", "⟦T1⟧和老师涼子相遇了。两个人就这样出门旅行了。", "m1"
    )

    result = await rekey_translation_cache(repo, cache, T)
    assert result is not None and result["pinned"] == 1
    assert (await cache.candidates(SOURCE, T, F))[0].translation == shown
    await cache.close()


@pytest.mark.parametrize(("retried", "asked"), [(0, 0), (1, 1)])
@pytest.mark.asyncio
async def test_queued_retry_skips_cached_text_with_a_rewritten_name(tmp_path: Path, retried: int, asked: int) -> None:
    source = "涼子は朝に家を出た。夕方になって涼子は帰った。"
    cache, calls = TranslationCache(tmp_path / "t.db"), []
    await cache.put(source, T, F, "p", "涼子早上出了门。到傍晚凉子回来了。", "m1")
    translator = _translator(cache, calls, "⟦T1⟧早上出了门。到傍晚⟦T1⟧回来了。")
    with asking_from(retried):
        await translator.translate(protect(source, ["涼子"]).text, T, F)
    assert len(calls) == asked
    await cache.close()


@pytest.mark.asyncio
async def test_broken_placeholders_are_not_stored_by_source(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "t.db")
    sent = protect(SOURCE, ["架空りん"])
    assert sent.restore_whole("⟦T1-⟧出门旅行了。") is None
    assert sent.restore_whole("⟦T1⟧出门旅行了。") == "架空りん出门旅行了。"
    await cache.put(SOURCE, T, F, "p", "<Das>出门旅行了。", "m1")
    assert not await cache.pin(SOURCE, T, F, "出门旅行了。")
    assert await cache.pin(SOURCE, T, F, "<Das>两人出门旅行了。")
    await cache.close()


@pytest.mark.asyncio
async def test_missing_cache_file_is_not_created(tmp_path: Path, repo: Repository) -> None:
    cache = TranslationCache(tmp_path / "none.db")
    assert await rekey_translation_cache(repo, cache) is None
    assert not (tmp_path / "none.db").exists()


@pytest.mark.asyncio
async def test_old_row_hits_after_a_name_is_added_without_migration(tmp_path: Path) -> None:
    """按送翻译写法存的旧行 (没补到原文键的): 术语表加一个名字仍命中."""
    cache, calls = TranslationCache(tmp_path / "t.db"), []
    await cache.put(str(protect(SOURCE, ["架空りん"]).text), T, F, "p", ANSWER, "m1")
    after = protect(SOURCE, ["架空りん", "涼子"])
    again = await _translator(cache, calls).translate(after.text, T, F)
    assert not calls
    assert after.restore(again or "") == "架空りん和老师凉子相遇了。两个人就这样出门旅行了。"
    await cache.close()


@pytest.mark.asyncio
async def test_old_row_is_not_used_for_a_changed_source(tmp_path: Path) -> None:
    cache, calls = TranslationCache(tmp_path / "t.db"), []
    await cache.put(str(protect(SOURCE, ["架空りん"]).text), T, F, "p", ANSWER, "m1")
    changed = protect(SOURCE + "帰りは雨だった。", ["架空りん", "涼子"])
    await _translator(cache, calls).translate(changed.text, T, F)
    assert len(calls) == 1
    await cache.close()


@pytest.mark.asyncio
async def test_record_hits_after_a_name_is_added(tmp_path: Path) -> None:
    """缓存里没有行、只有第二层记录 (按送翻译写法的哈希记): 术语表加名字仍沿用, 不调模型."""
    cache, calls = TranslationCache(tmp_path / "t.db"), []
    sha = hashlib.sha256(str(protect(SOURCE, ["架空りん"]).text).encode()).hexdigest()
    after = protect(SOURCE, ["架空りん", "涼子"])
    with prior_translations({(str(F), sha): PriorTranslation(ANSWER, "m1", None)}):
        again = await _translator(cache, calls).translate(after.text, T, F)
    assert not calls
    assert after.restore(again or "") == "架空りん和老师凉子相遇了。两个人就这样出门旅行了。"
    await cache.close()


@pytest.mark.asyncio
async def test_old_row_with_a_name_no_longer_listed_is_migrated(tmp_path: Path, repo: Repository) -> None:
    """写那行时术语表里有、后来从影片上去掉的名字 (合并、改名): 各站快照里还记着, 补键认得出."""
    cache = TranslationCache(tmp_path / "t.db")
    snapshot: dict[str, object] = {"plot": SOURCE, "actors": ["架空りん", "涼子"]}
    await repo.upsert_metadata(number="RK-3", plot="x", actors=["架空りん"], raw={"somesite": snapshot})
    sent = protect(SOURCE, ["架空りん", "涼子"])
    await cache.put(str(sent.text), T, F, "p", "⟦T1⟧和老师⟦T2⟧相遇了。两个人就这样出门旅行了。", "m1")

    result = await rekey_translation_cache(repo, cache)
    assert result is not None and result["added"] == 1
    assert [c.translation for c in await cache.candidates(SOURCE, T, F)] == [
        "架空りん和老师涼子相遇了。两个人就这样出门旅行了。"
    ]
    assert [c.translation for c in await cache.candidates(str(sent.text), T, F)]
    await cache.close()
