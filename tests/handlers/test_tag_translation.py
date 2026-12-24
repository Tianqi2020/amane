"""刮削时的标签翻译: 译名表保证同一原文固定同一译名, 表里没有的才问翻译器."""

from __future__ import annotations

import asyncio
import unicodedata
from collections.abc import Sequence
from typing import TYPE_CHECKING

import pytest

from amane.enums import Language, MetadataField
from amane.handlers.tag_translation import MAX_TRANSLATION_LENGTH, TagTranslator
from amane.utils.language import KANA, tag_needs_translation

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


def _fake(text: str) -> str:
    """(fork) 假译名不带假名: 带假名的中文译名按没译好处理."""
    return "译:" + KANA.sub("", unicodedata.normalize("NFKC", text))


class FakeTranslator:
    """按字典给译名; 与真实翻译器一样, 不需要 LLM 的文本返回 ``None``. 只记录走到 LLM 的调用."""

    def __init__(self, table: dict[str, str | None] | None = None, *, fail: bool = False, delay: float = 0.0) -> None:
        self.table = table or {}
        self.fail = fail
        self.delay = delay
        self.calls: list[str] = []

    async def translate(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True, glossary: Sequence[str] = ()
    ) -> str | None:
        assert field is MetadataField.TAGS
        if not tag_needs_translation(text, target):
            return None
        self.calls.append(text)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("llm down")
        return self.table.get(text, _fake(text))


async def _rows(repo: Repository) -> dict[str, str]:
    rows, _ = await repo.list_tag_translations(search=None, offset=0, limit=100)
    return {r.source: r.translated for r in rows}


async def test_vr_and_symbol_only_tags_are_not_translated(repo: Repository) -> None:
    fake = FakeTranslator()
    out = await TagTranslator(repo, fake).translate(["VR", "8KVR", "3", "  "], Language.ZH_CN, use_cache=True)
    assert out.tags == ["VR", "8KVR", "3", "  "] and out.failed is False
    assert fake.calls == [] and await _rows(repo) == {}


async def test_translates_writes_table_and_dedups_in_order(repo: Repository) -> None:
    fake = FakeTranslator({"中出し": "内射", "ナカダシ": "内射", "ハーレム": "后宫"})
    out = await TagTranslator(repo, fake).translate(
        ["中出し", "ハーレム", "ナカダシ", "中出し"], Language.ZH_CN, use_cache=True
    )
    assert out.tags == ["内射", "后宫"] and out.failed is False
    assert sorted(fake.calls) == sorted(["ナカダシ", "中出し", "ハーレム"])
    assert await _rows(repo) == {"中出し": "内射", "ナカダシ": "内射", "ハーレム": "后宫"}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param("キャバ嬢・風俗嬢", "キャバ嬢･風俗嬢", id="中点全半角"),
        pytest.param("ﾐﾆ系", "ミニ系", id="半角假名"),
        pytest.param("ミニ・3P", "ミニ･3P", id="假名加字母再加中点"),
    ],
)
async def test_same_original_gets_same_translation_and_one_call(repo: Repository, first: str, second: str) -> None:
    fake = FakeTranslator()
    translator = TagTranslator(repo, fake)
    one = await translator.translate([first], Language.ZH_CN, use_cache=True)
    two = await translator.translate([second], Language.ZH_CN, use_cache=True)
    assert one.tags == two.tags == [_fake(first)]
    assert fake.calls == [first]
    assert list(await _rows(repo)) == [first]


async def test_same_batch_with_variant_spellings_asks_once(repo: Repository) -> None:
    fake = FakeTranslator()
    out = await TagTranslator(repo, fake).translate(
        ["キャバ嬢・風俗嬢", "キャバ嬢･風俗嬢"], Language.ZH_CN, use_cache=True
    )
    assert fake.calls == ["キャバ嬢・風俗嬢"] and out.tags == [_fake("キャバ嬢・風俗嬢")]


async def test_table_hit_does_not_call_translator_and_manual_edit_wins(repo: Repository) -> None:
    row = await repo.add_tag_translation("ハーレム", "后宫", Language.ZH_CN)
    fake = FakeTranslator()
    translator = TagTranslator(repo, fake)
    assert (await translator.translate(["ハーレム"], Language.ZH_CN, use_cache=False)).tags == ["后宫"]
    assert fake.calls == []

    assert row.id is not None
    await repo.set_tag_translation(row.id, "丰满")
    assert (await translator.translate(["ハーレム"], Language.ZH_CN, use_cache=True)).tags == ["丰满"]
    assert fake.calls == []


@pytest.mark.parametrize(
    "fake",
    [
        pytest.param(FakeTranslator(fail=True), id="翻译器抛异常"),
        pytest.param(FakeTranslator({"中出し": None}), id="没有译文"),
        pytest.param(FakeTranslator({"中出し": "  "}), id="空白译文"),
        pytest.param(FakeTranslator({"中出し": "第一行\n第二行"}), id="多行译文"),
        pytest.param(FakeTranslator({"中出し": "长" * (MAX_TRANSLATION_LENGTH + 1)}), id="过长译文"),
    ],
)
async def test_failure_keeps_original_and_writes_nothing(repo: Repository, fake: FakeTranslator) -> None:
    out = await TagTranslator(repo, fake).translate(["中出し", "VR"], Language.ZH_CN, use_cache=True)
    assert out.tags == ["中出し", "VR"] and out.failed is True
    assert await _rows(repo) == {}


async def test_partial_failure_translates_the_rest(repo: Repository) -> None:
    fake = FakeTranslator({"中出し": None, "ハーレム": "后宫"})
    out = await TagTranslator(repo, fake).translate(["中出し", "ハーレム"], Language.ZH_CN, use_cache=True)
    assert out.tags == ["中出し", "后宫"] and out.failed is True
    assert await _rows(repo) == {"ハーレム": "后宫"}


async def test_concurrent_scrapes_of_a_new_tag_leave_one_row_and_one_translation(repo: Repository) -> None:
    class Drifting(FakeTranslator):
        """每次请求给不同译文, 模拟没有合并请求时的采样漂移."""

        async def translate(
            self,
            text: str,
            target: Language,
            field: MetadataField,
            *,
            use_cache: bool = True,
            glossary: Sequence[str] = (),
        ) -> str | None:
            await super().translate(text, target, field, use_cache=use_cache)
            return f"译{len(self.calls)}"

    fake = Drifting(delay=0.01)
    translator = TagTranslator(repo, fake)
    outs = await asyncio.gather(*(translator.translate(["中出し"], Language.ZH_CN, use_cache=True) for _ in range(5)))
    assert len({tuple(o.tags) for o in outs}) == 1
    rows = await _rows(repo)
    assert len(rows) == 1 and outs[0].tags == [rows["中出し"]]


async def test_target_language_is_part_of_the_key(repo: Repository) -> None:
    await repo.add_tag_translation("Drama", "剧情", Language.ZH_CN)
    fake = FakeTranslator()
    out = await TagTranslator(repo, fake).translate(["Drama", "中出し"], Language.EN, use_cache=True)
    # 目标语言是英文: 英文标签不动, 日文标签按英文的键问翻译器.
    assert out.tags == ["Drama", "译:中出"]  # 假译名不带假名
    assert fake.calls == ["中出し"]


@pytest.mark.parametrize(
    ("tags", "seed", "expected"),
    [
        pytest.param(["4時間以上作品"], {}, ["4时间以上作品"], id="数字加汉字"),
        pytest.param(["４時間以上作品"], {}, ["４时间以上作品"], id="全角数字原样, 字形照转"),
        pytest.param(
            ["4小时以上作品"], {"4時間以上作品": "4小时以上作品"}, ["4小时以上作品"], id="已是表内译名原样保留"
        ),
        pytest.param(["４小时以上作品"], {"4時間以上作品": "4小时以上作品"}, ["４小时以上作品"], id="译名只差全半角"),
        pytest.param(["素人"], {"素人": "业余"}, ["素人"], id="纯汉字不查表"),
        pytest.param(["3", "２０", " "], {}, ["3", "２０", " "], id="无汉字假名字母不动"),
        pytest.param(
            ["不倫", "不伦", "単体作品", "時間停止", "中文字幕", "数码马赛克"],
            {},
            ["不伦", "单体作品", "时间停止", "中文字幕", "数码马赛克"],
            id="日文汉字折成简体, 已是中文的不变, 转后重复的去重",
        ),
        pytest.param(
            ["3P", "SM", "OL", "4K", "Blu-ray", "VR", "3P・4P"],
            {},
            ["3P", "SM", "OL", "4K", "Blu-ray", "VR", "3P・4P"],
            id="拉丁与VR不翻",
        ),
    ],
)
async def test_chinese_target_converts_kana_free_tags_without_llm_or_table(
    repo: Repository, tags: list[str], seed: dict[str, str], expected: list[str]
) -> None:
    for source, translated in seed.items():
        await repo.add_tag_translation(source, translated, Language.ZH_CN)
    fake = FakeTranslator()
    out = await TagTranslator(repo, fake).translate(tags, Language.ZH_CN, use_cache=True)
    assert out.tags == expected and out.failed is False
    assert fake.calls == [] and await _rows(repo) == seed


async def test_chinese_target_still_translates_kana_tags_and_writes_the_table(repo: Repository) -> None:
    fake = FakeTranslator({"中出し": "内射", "デジモ": "数码马赛克"})
    out = await TagTranslator(repo, fake).translate(["中出し", "不倫", "デジモ"], Language.ZH_CN, use_cache=True)
    assert out.tags == ["内射", "不伦", "数码马赛克"]
    assert sorted(fake.calls) == ["デジモ", "中出し"]
    assert await _rows(repo) == {"中出し": "内射", "デジモ": "数码马赛克"}


async def test_traditional_target_converts_glyphs_to_traditional(repo: Repository) -> None:
    out = await TagTranslator(repo, FakeTranslator()).translate(
        ["不倫", "単体作品", "时间停止", "3P"], Language.ZH_TW, use_cache=True
    )
    assert out.tags == ["不倫", "單體作品", "時間停止", "3P"]
    assert await _rows(repo) == {}


@pytest.mark.parametrize("target", [Language.JP, Language.EN])
async def test_non_chinese_targets_still_translate_han_tags(repo: Repository, target: Language) -> None:
    fake = FakeTranslator()
    out = await TagTranslator(repo, fake).translate(["不倫"], target, use_cache=True)
    assert out.tags == ["译:不倫"] and fake.calls == ["不倫"]


async def test_chinese_target_honours_manual_rows_for_kana_free_tags(repo: Repository) -> None:
    """纯汉字标签不写表, 但用户手改过的行 (manual) 仍然生效; 自动行不生效."""
    manual = await repo.add_tag_translation("素人", "业余", Language.ZH_CN)
    assert manual.id is not None
    await repo.set_tag_translation(manual.id, "素人系")
    await repo.add_tag_translation("不倫", "婚外情", Language.ZH_CN)
    fake = FakeTranslator()

    out = await TagTranslator(repo, fake).translate(["素人", "不倫", "単体作品"], Language.ZH_CN, use_cache=True)

    assert out.tags == ["素人系", "不伦", "单体作品"] and fake.calls == []


async def test_without_translator_only_the_table_is_consulted(repo: Repository) -> None:
    """不给翻译器时只查表: 表里有的照用, 没有的当作没拿到译名 (``None``), 不写表."""
    await repo.add_tag_translation("ないしょの写法", "内绪写法", Language.ZH_CN)

    out = await TagTranslator(repo, None).translate_names(
        ["ないしょの写法", "ひみつの写法", "単体作品"], Language.ZH_CN, use_cache=True
    )

    assert out == {"ないしょの写法": "内绪写法", "ひみつの写法": None, "単体作品": "单体作品"}
    assert await _rows(repo) == {"ないしょの写法": "内绪写法"}
