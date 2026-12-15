"""片库「简介翻译状态」筛选 (台账 Q211): SQL 判定与补译接口找片的 Python 判定同一口径."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest

from amane.db.plot_translation import PlotTranslationFilter
from amane.db.repos.metadata import MIN_KANA_UNTRANSLATED

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_KANA = re.compile("[぀-ヿ]")

_PLOTS: dict[str, str | None] = {
    "PT-NONE": None,
    "PT-EMPTY": "",
    "PT-ZH": "这是已经翻译好的中文简介, 只夹一个ア字.",
    "PT-JA": "これは翻訳されなかった日本語のあらすじです。",
    "PT-NINE": "あ" * (MIN_KANA_UNTRANSLATED - 1) + "中文很多很多",
    "PT-TEN": "あ" * MIN_KANA_UNTRANSLATED,
    "PT-SCATTER": "中" + "ア中" * MIN_KANA_UNTRANSLATED,
    "PT-KATA": "ー" + "カタカナ" * 3,
}


def _python_state(plot: str | None) -> PlotTranslationFilter:
    if not plot:
        return PlotTranslationFilter.EMPTY
    return (
        PlotTranslationFilter.UNTRANSLATED
        if len(_KANA.findall(plot)) >= MIN_KANA_UNTRANSLATED
        else PlotTranslationFilter.OK
    )


async def _seed(repo: Repository) -> None:
    for number, plot in _PLOTS.items():
        await repo.upsert_metadata(number=number, plot=plot)


@pytest.mark.parametrize("state", list(PlotTranslationFilter))
async def test_sql_filter_matches_the_python_rule(repo: Repository, state: PlotTranslationFilter) -> None:
    await _seed(repo)
    items, total = await repo.list_metadata(plot_translation=state, limit=100)
    expected = {number for number, plot in _PLOTS.items() if _python_state(plot) is state}
    assert {m.number for m in items} == expected
    assert total == len(expected)


async def test_the_three_states_partition_the_library(repo: Repository) -> None:
    await _seed(repo)
    seen: list[str] = []
    for state in PlotTranslationFilter:
        items, _ = await repo.list_metadata(plot_translation=state, limit=100)
        seen.extend(m.number for m in items)
    assert sorted(seen) == sorted(_PLOTS)


async def test_list_ids_takes_plot_translation(repo: Repository) -> None:
    await _seed(repo)
    assert len(await repo.list_metadata_ids(plot_translation=PlotTranslationFilter.EMPTY)) == 2
