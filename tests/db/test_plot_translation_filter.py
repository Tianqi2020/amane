"""片库「简介翻译状态」筛选 (台账 Q211): SQL 判定与补译接口找片是同一份 Python 判定 (平假名 ÷ (平假名 + 汉字) ≥ 0.25)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.plot_translation import PlotTranslationFilter, plot_is_untranslated

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_PLOTS: dict[str, str | None] = {
    "PT-NONE": None,
    "PT-EMPTY": "",
    "PT-ZH": "这是已经翻译好的中文简介, 只夹一个ア字.",
    # 中文译文里留着日文人名: 假名多, 但比例远低于阈值 (台账 Q211 审核: 旧口径「假名 >= 10」误判了 81%)
    "PT-ZH-NAMES": (
        "三上悠亚与桥本有菜受邀前往温泉旅馆度过周末, 两人在旅馆里遇到了老朋友, 一起泡温泉、品尝当地美食、聊起各自的工作与生活, "
        "夜里相约在庭院里赏月, 彼此倾诉心事, 直到天亮才依依不舍地道别 (原作者: さくら ゆうか, もりもと さやか)."
    ),
    "PT-JA": "これは翻訳されなかった日本語のあらすじです。",
    "PT-JA-MIXED": "彼女は毎日の仕事に疲れていたが、ある日偶然出会った男性に心を奪われてしまう。",
    "PT-KATA": "ー・" + "カタカナ" * 6,  # 片假名与 ー ・ 不计入
    "PT-ONLY-HIRA": "あああ",
}
_UNTRANSLATED = {"PT-JA", "PT-JA-MIXED", "PT-ONLY-HIRA"}


def test_python_rule() -> None:
    assert {n for n, p in _PLOTS.items() if plot_is_untranslated(p)} == _UNTRANSLATED


async def _seed(repo: Repository) -> None:
    for number, plot in _PLOTS.items():
        await repo.upsert_metadata(number=number, plot=plot)


@pytest.mark.parametrize("state", list(PlotTranslationFilter))
async def test_sql_filter_matches_the_python_rule(repo: Repository, state: PlotTranslationFilter) -> None:
    await _seed(repo)
    items, total = await repo.list_metadata(plot_translation=state, limit=100)
    expected = {
        number
        for number, plot in _PLOTS.items()
        if (state is PlotTranslationFilter.EMPTY and not plot)
        or (state is PlotTranslationFilter.UNTRANSLATED and plot_is_untranslated(plot))
        or (state is PlotTranslationFilter.OK and plot and not plot_is_untranslated(plot))
    }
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
