"""原文没变时, 简介译文的选择: 等级不高于库里已有译文的缓存译文不覆盖它; 本片演员的名 (不带姓) 当不译词; 原文里还有没还原的打码字时离线不采用缓存译文."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.aggregate import AggregatedMetadata
from amane.config import HotSettings
from amane.crawlers.models import FilmActor
from amane.enums import Language, MetadataField
from amane.handlers import ScrapeHandler
from amane.handlers.translate_terms import film_terms, given_name_tokens
from amane.llm import LLMTranslator, TranslationCache, offline
from amane.llm.cache import BASIS_INFERRED, BASIS_OBSERVED, basis_rank
from amane.llm.term_guard import protect
from amane.llm.translator import PriorTranslation, prior_translations
from tests.handlers.sandbox_support import CountingModel

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

PLOT = "彼女『さり』と出かける。駅前で待ち合わせて、夕方まで過ごした。"
STORED = "与她『さり』一起出门。在车站前碰头, 一直待到傍晚。"
CACHED = "与她『⟦T1⟧』一起出门, 在车站前碰头, 一直待到傍晚。"
CACHED_RESTORED = "与她『さり』一起出门, 在车站前碰头, 一直待到傍晚。"
SYSTEM = "x"


def _hot() -> HotSettings:
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.PLOT: Language.ZH_CN}
    hot.llm.translate_fields = [MetadataField.PLOT]
    return hot


def _meta(plot: str = PLOT) -> AggregatedMetadata:
    return AggregatedMetadata(number="TST-001", plot=plot, actors=[FilmActor(name="香坂紗梨")])


class _Actor:
    id = 1


def _handler(repo: Repository, resource_store: ResourceStore) -> ScrapeHandler:
    """库里查本片演员别名的两个方法换成固定答复: 香坂紗梨有读音别名「こうさかさり」."""

    async def actors(_names: object) -> list[_Actor]:
        return [_Actor()]

    async def aliases(_ids: object) -> dict[int, list[str]]:
        return {1: ["こうさかさり"]}

    repo.get_actors_by_names = actors  # type: ignore[method-assign,assignment]
    repo.get_actor_aliases_map = aliases  # type: ignore[method-assign,assignment]
    return ScrapeHandler(repo=repo, factory=None, resource_store=resource_store, pipeline_config=_hot())  # type: ignore[arg-type]


@pytest_asyncio.fixture
async def cache(tmp_path: Path) -> AsyncGenerator[TranslationCache]:
    cache = TranslationCache(tmp_path / "trans.db")
    yield cache
    await cache.close()


def _sent(plot: str = PLOT) -> str:
    """送翻译的写法: 本片演员名 (含单独写出的名「さり」) 换成占位符."""
    required, optional, _ = film_terms(["香坂紗梨"], [], ["こうさかさり"], [], plot)
    return protect(plot, required, optional).text


async def _seed(cache: TranslationCache, text: str, translation: str, basis: str) -> None:
    await cache.put(text, Language.ZH_CN, MetadataField.PLOT, SYSTEM, translation, "m", model_basis=basis)


async def _run(
    repo: Repository,
    resource_store: ResourceStore,
    translator: LLMTranslator,
    *,
    plot: str = PLOT,
    prior_plots: tuple[str, ...] = (PLOT,),
    existing_rank: int = 1,
    existing_plot: str | None = STORED,
    plot_source: str | None = "official",
) -> tuple[AggregatedMetadata, list[str]]:
    hot = _hot()
    meta = _meta(plot)
    failed = await _handler(repo, resource_store)._translate_metadata(
        meta,
        hot.scraping.field_language,
        True,
        translator=translator,
        hot=hot,
        existing_plot=existing_plot,
        plot_has_record=True,
        plot_source=plot_source,
        prior_plots=prior_plots,
        existing_rank=existing_rank,
    )
    return meta, failed


def test_basis_rank_orders_observed_over_inferred() -> None:
    assert basis_rank(BASIS_OBSERVED) > basis_rank(BASIS_INFERRED) == basis_rank(None) == basis_rank("whatever")


def test_given_name_token_is_a_tail_of_an_own_name() -> None:
    assert given_name_tokens(["香坂紗梨", "こうさかさり"], PLOT) == ["さり"]
    assert given_name_tokens(["香坂紗梨"], PLOT) == []  # 漢字の名の尾ではない
    # 他の語の一部 (前後が字) は名として扱わない
    assert given_name_tokens(["こうさかさり"], "あさりの味噌汁。") == []


def test_film_terms_marks_the_given_name_required() -> None:
    required, optional, _ = film_terms(["香坂紗梨"], [], ["こうさかさり"], [], PLOT)
    assert required == ["さり", "香坂紗梨"]
    assert optional == ["こうさかさり"]  # 長い読みは従来どおり可省略の別名


@pytest.mark.asyncio
async def test_lower_or_equal_rank_cache_does_not_overwrite_existing_translation(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    model = CountingModel("不应调用")
    translator = LLMTranslator(model.model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)

    meta, failed = await _run(repo, resource_store, translator)

    assert meta.plot == STORED and failed == [] and model.calls == 0


@pytest.mark.asyncio
async def test_higher_rank_cache_still_replaces_existing_translation(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_OBSERVED)

    meta, _ = await _run(repo, resource_store, translator)

    assert meta.plot == CACHED_RESTORED


@pytest.mark.asyncio
async def test_changed_original_does_not_keep_existing_translation(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)

    meta, _ = await _run(repo, resource_store, translator, prior_plots=("以前の原文。",))

    assert meta.plot == CACHED_RESTORED


@pytest.mark.asyncio
async def test_existing_translation_from_old_nfo_is_never_kept(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)

    meta, _ = await _run(repo, resource_store, translator, plot_source="local_nfo")

    assert meta.plot == CACHED_RESTORED


@pytest.mark.asyncio
async def test_existing_translation_missing_a_required_name_is_not_kept(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)

    meta, _ = await _run(
        repo, resource_store, translator, existing_plot="与她『私通』一起出门。在车站前碰头, 一直待到傍晚。"
    )

    assert meta.plot == CACHED_RESTORED


@pytest.mark.asyncio
async def test_second_layer_record_rank_decides_against_inferred_cache(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    """库里译文有真实调用的记录 (observed), 缓存里只有推断来历的旧行: 保留库里的; 第二层没有记录 (最低档) 时同级也保留."""
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)
    prior = {("plot", "other"): PriorTranslation(STORED, "m", None, BASIS_OBSERVED)}
    from amane.handlers.scrape import _existing_plot_rank

    assert _existing_plot_rank(prior) == basis_rank(BASIS_OBSERVED)
    assert _existing_plot_rank({}) == basis_rank(None)
    with prior_translations(prior):
        meta, _ = await _run(repo, resource_store, translator, existing_rank=_existing_plot_rank(prior))
    assert meta.plot == STORED


@pytest.mark.asyncio
async def test_offline_cached_translation_that_still_carries_the_mask_is_needs_model(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    masked = "友人の●●と出かける。駅前で待ち合わせた。"
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, masked, "与朋友的●●一起出门。在车站前碰头。", BASIS_INFERRED)
    gate = offline.OfflineGate()

    with offline.offline_gate(gate):
        meta, failed = await _run(
            repo, resource_store, translator, plot=masked, prior_plots=(masked,), existing_plot=None, plot_source=None
        )

    assert meta.plot == masked and failed == [str(MetadataField.PLOT)]
    assert gate.needs_model == [f"translate:{MetadataField.PLOT}"]


@pytest.mark.asyncio
async def test_offline_cached_translation_without_the_mask_is_adopted(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    masked = "友人の●●と出かける。駅前で待ち合わせた。"
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, masked, "与朋友的孩子一起出门。在车站前碰头。", BASIS_INFERRED)

    with offline.offline_gate(offline.OfflineGate()) as gate:
        meta, failed = await _run(
            repo, resource_store, translator, plot=masked, prior_plots=(masked,), existing_plot=None, plot_source=None
        )

    assert meta.plot == "与朋友的孩子一起出门。在车站前碰头。" and failed == [] and gate.needs_model == []
