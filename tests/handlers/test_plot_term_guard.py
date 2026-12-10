"""影片简介翻译的专名保护 (Q139): 演员名 / 片商 / 系列换占位符送翻译, 译后还原; 改了名字重试一次, 仍不合格保留原文."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate import AggregatedMetadata
from amane.config import HotSettings
from amane.crawlers.models import FilmActor
from amane.enums import Language, MetadataField
from amane.handlers import ScrapeHandler
from amane.llm.failures import TranslationFailureKind, collect_failures

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

PLOT = "木下ひまりは春陽モカと共演。マドンナ作品。"


class Replay:
    def __init__(self, outputs: list[str]) -> None:
        self.outputs = outputs
        self.calls: list[tuple[str, bool]] = []

    async def translate(self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True) -> str:
        self.calls.append((text, use_cache))
        return self.outputs[min(len(self.calls), len(self.outputs)) - 1]


def _hot() -> HotSettings:
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.PLOT: Language.ZH_CN}
    hot.llm.translate_fields = [MetadataField.PLOT]
    return hot


def _meta() -> AggregatedMetadata:
    return AggregatedMetadata(
        number="XVSR-807",
        plot=PLOT,
        studio="マドンナ",
        actors=[FilmActor(name="木下ひまり"), FilmActor(name="春陽モカ")],
    )


async def _run(
    repo: Repository, resource_store: ResourceStore, translator: Replay
) -> tuple[AggregatedMetadata, list[str], list]:
    hot = _hot()
    handler = ScrapeHandler(repo=repo, factory=None, resource_store=resource_store, pipeline_config=hot)  # type: ignore[arg-type]
    meta = _meta()
    with collect_failures() as recorder:
        failed = await handler._translate_metadata(
            meta, hot.scraping.field_language, True, translator=translator, hot=hot
        )
    return meta, failed, recorder.failures


@pytest.mark.asyncio
async def test_plot_names_protected_and_restored(repo: Repository, resource_store: ResourceStore) -> None:
    translator = Replay(["⟦T1⟧与⟦T2⟧共演。⟦T3⟧作品。"])

    meta, failed, _ = await _run(repo, resource_store, translator)

    sent = translator.calls[0][0]
    assert "木下ひまり" not in sent and "春陽モカ" not in sent and "マドンナ" not in sent
    assert meta.plot == "木下ひまり与春陽モカ共演。マドンナ作品。" and failed == []


@pytest.mark.asyncio
async def test_plot_altered_names_retry_without_cache_then_ok(repo: Repository, resource_store: ResourceStore) -> None:
    translator = Replay(["木下阳葵与春阳茉香共演。玛当劳作品。", "⟦T1⟧与⟦T2⟧共演。⟦T3⟧作品。"])

    meta, failed, _ = await _run(repo, resource_store, translator)

    assert [use_cache for _, use_cache in translator.calls] == [True, False]
    assert meta.plot == "木下ひまり与春陽モカ共演。マドンナ作品。" and failed == []


@pytest.mark.asyncio
async def test_plot_altered_names_twice_keeps_original_and_flags(
    repo: Repository, resource_store: ResourceStore
) -> None:
    translator = Replay(["木下阳葵与春阳茉香共演。玛当劳作品。"])

    meta, failed, failures = await _run(repo, resource_store, translator)

    assert meta.plot == PLOT  # 不入库: 保留原文
    assert failed == [str(MetadataField.PLOT)]
    assert failures[-1].kind is TranslationFailureKind.NAMES_ALTERED
    assert len(translator.calls) == 2


@pytest.mark.asyncio
async def test_plot_with_kana_only_inside_names_sends_original_and_still_verifies(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """假名只出现在名字里: 占位符化后会被当成中文跳过翻译, 此时送原文, 只靠译后核对把关."""
    hot = _hot()
    handler = ScrapeHandler(repo=repo, factory=None, resource_store=resource_store, pipeline_config=hot)  # type: ignore[arg-type]
    plot = "木下ひまり是OL。"
    ok = Replay(["木下ひまり是上班族。"])
    meta = AggregatedMetadata(number="X-1", plot=plot, actors=[FilmActor(name="木下ひまり")])

    out = await handler._translate_plot(ok, meta, hot.scraping.field_language, True, (["木下ひまり"], []))

    assert ok.calls[0][0] == plot  # 送的是原文, 不是占位符文本
    assert out == "木下ひまり是上班族。"
    bad = Replay(["木下阳葵是上班族。"])
    with collect_failures() as recorder:
        out = await handler._translate_plot(bad, meta, hot.scraping.field_language, True, (["木下ひまり"], []))
    assert out is None and len(bad.calls) == 2
    assert recorder.failures[-1].kind is TranslationFailureKind.NAMES_ALTERED


def test_split_parenthetical_name() -> None:
    from amane.handlers.translate_terms import split_parenthetical

    assert split_parenthetical("木下ひまり（花沢ひまり）") == ("木下ひまり", "花沢ひまり")
    assert split_parenthetical("木下ひまり (花沢ひまり)") == ("木下ひまり", "花沢ひまり")
    assert split_parenthetical("木下ひまり") == ("木下ひまり", None)


@pytest.mark.asyncio
async def test_plot_terms_split_parenthetical_actor_names(repo: Repository, resource_store: ResourceStore) -> None:
    handler = ScrapeHandler(repo=repo, factory=None, resource_store=resource_store, pipeline_config=_hot())  # type: ignore[arg-type]
    meta = AggregatedMetadata(
        number="X-2", plot=PLOT, studio="マドンナ", actors=[FilmActor(name="木下ひまり（花沢ひまり）")]
    )
    required, aliases = await handler._plot_terms(meta)
    assert required == ["木下ひまり", "マドンナ"] and aliases == ["花沢ひまり"]
