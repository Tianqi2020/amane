"""片库「简介翻译状态」筛选 (台账 Q211): SQL 判定与补译接口找片是同一份 Python 判定 (平假名 ÷ (平假名 + 汉字) ≥ 0.25)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.plot_translation import PlotTranslationFilter, plot_is_untranslated
from amane.enums import MetadataField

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


# (fork) 审计翻译组 1、2: 判断的是「该译而没译成」, 不只看假名
_EN = "Mau is a newcomer who is nervous about her very first shoot in the studio today."
_MORE: dict[str, str] = {
    "PT-EN": _EN,
    "PT-EN-NAME": _EN + " Starring 三上悠亜.",
    "PT-EN-SHORT": "Hot girl.",
    "PT-REFUSAL": "抱歉，我无法翻译这段内容。",
    "PT-ZH-EN": "本片由 S1 NO.1 STYLE 发行, 讲述新人女优第一次在摄影棚里拍摄时的紧张心情与之后的变化, 片长 120 分钟, 画质为 4K Ultra HD.",
    "PT-LOCKED-EN": _EN,
    "PT-LOCKED-JA": "これは翻訳されなかった日本語のあらすじです。",
}
_MORE_UNTRANSLATED = {"PT-EN", "PT-EN-NAME", "PT-EN-SHORT", "PT-REFUSAL"}


async def test_untranslated_means_should_have_been_translated_and_was_not(repo: Repository) -> None:
    library = await repo.create_library(name="l", path="/l")
    assert library.id is not None
    for number, plot in _MORE.items():
        meta = await repo.upsert_metadata(number=number, plot=plot)
        assert meta.id is not None
        if number.startswith("PT-LOCKED"):
            await repo.set_metadata_locks(meta.id, {MetadataField.PLOT})
        await repo.create_media_file(library.id, path=f"/l/{number}.mp4", metadata_id=meta.id)

    listed, _ = await repo.list_metadata(plot_translation=PlotTranslationFilter.UNTRANSLATED, limit=100)
    assert {m.number for m in listed} == _MORE_UNTRANSLATED
    assert {f.number for f in await repo.list_untranslated_plot_files()} == _MORE_UNTRANSLATED


@pytest.mark.parametrize(
    ("plot", "untranslated"),
    [
        ("A story about a girl who moves to the city.", True),
        ("Sho", True),  # 没有汉字假名的拉丁文字, 再短也算英文原文
        ("VR 作品的中文简介", False),
        ("story " * 10 + "三上悠亚", True),  # 拉丁字母远多于汉字与假名
        ("story " * 10 + "这是已经翻译好的中文简介, 只夹了一段英文宣传语.", False),
        ("抱歉，我无法翻译这段内容。", True),
        ("12345 !!", False),
    ],
)
def test_python_rule_latin_and_refusal_branches(plot: str, untranslated: bool) -> None:
    assert plot_is_untranslated(plot) is untranslated
