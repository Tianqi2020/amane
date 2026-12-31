"""补回来源站整词删掉的敏感类别: 哪些来源算数、证据够不够、同组类别不重复补."""

import pytest

from amane.aggregate.unmask import DecisionAction, SourceGrade, SpanDecision, UnmaskStatus, load_lexicon
from amane.aggregate.unmask_tags import SINGLE_ARCHIVE_REASON, restore_censored_tags, source_tags
from amane.enums import Language
from amane.parsing.genre_canon import GenreCanonicalizer, Outcome

S = UnmaskStatus
G = SourceGrade


def _codes(*names: str) -> dict[str, str | None]:
    canon = GenreCanonicalizer(Language.ZH_CN)
    out: dict[str, str | None] = {}
    for name in names:
        decision = canon.decide(name)
        out[name] = decision.code if decision.outcome is Outcome.MAPPED else None
    return out


@pytest.mark.parametrize(
    ("name", "code"),
    [
        # r18dev 里日文名被 DMM 删掉的类别, 英文名映射到 JavLibrary 类别.
        ("Reluctant", "ne"),
        ("G*******g", "cu"),
        ("Groping", "arkq"),
        ("Training", "n4"),
        ("H*******m", "aqnq"),
        ("D***k Girl", "aqla"),
        ("レイプ", "ne"),
        ("强奸", "bi"),
    ],
)
def test_censored_names_map_to_genres(name: str, code: str) -> None:
    assert _codes(name)[name] == code


@pytest.mark.parametrize(
    ("tags", "others", "added", "items"),
    [
        # 片商官网给了: 补上它的写法.
        (["巨乳"], {"official": ["レイプ"]}, ["レイプ"], [("ne", S.APPLIED, G.MAKER)]),
        # DMM 系自己的类别 (r18dev 的英文名) 一个就够.
        (
            ["巨乳"],
            {"r18dev:zh_cn": ["Reluctant", "Training"]},
            ["Reluctant", "Training"],
            [
                ("ne", S.APPLIED, G.STORE),
                ("n4", S.APPLIED, G.STORE),
            ],
        ),
        # 两个以上收录站给了才补; 只有一个第三方收录站给的不补, 记待审 (用户 12-30, Q500).
        (["巨乳"], {"javbus": ["輪姦"], "javdb": ["輪姦"]}, ["輪姦"], [("cu", S.APPLIED, G.ARCHIVE)]),
        (["巨乳"], {"javlibrary": ["强奸"]}, [], [("bi", S.REVIEW, G.ARCHIVE_SINGLE)]),
        # 同一站的两个变体只算一票.
        (["巨乳"], {"javbus": ["輪姦"], "javbus:zh_cn": ["輪姦"]}, [], [("cu", S.REVIEW, G.ARCHIVE_SINGLE)]),
        # 官方来源或 r18dev (DMM 系) 一家给了就补.
        (["巨乳"], {"r18dev": ["Reluctant"]}, ["Reluctant"], [("ne", S.APPLIED, G.STORE)]),
        # 一个第三方收录站加上官方来源: 证据够, 补官方的写法.
        (["巨乳"], {"javbus": ["强奸"], "official": ["レイプ"]}, ["レイプ"], [("ne", S.APPLIED, G.MAKER)]),
        # 同组 (レイプ / 強姦) 已有一个就不补另一个.
        (["强奸"], {"official": ["レイプ"]}, [], []),
        # 不在被删名单里的类别不补.
        (["巨乳"], {"official": ["凌辱", "拘束"]}, [], []),
    ],
)
def test_restore_censored_tags(
    tags: list[str],
    others: dict[str, list[str]],
    added: list[str],
    items: list[tuple[str, UnmaskStatus, SourceGrade]],
) -> None:
    names = [*tags, *(name for names in others.values() for name in names)]
    restore = restore_censored_tags(tags, others, _codes(*names), load_lexicon())
    if not items:
        assert restore is None
        return
    assert restore is not None
    assert restore.tags == [*tags, *added]
    assert [(i.code, i.status, i.grade) for i in restore.items] == items
    assert restore.pending == sum(1 for _, status, _ in items if status is S.REVIEW)
    assert restore.lexicon_version == load_lexicon().version


def test_single_archive_item_records_source_and_reason() -> None:
    """只有一个第三方收录站给的: 不补标签, 待审里记下是哪个站、给的什么写法、为什么没补, 并计入待审数."""
    restore = restore_censored_tags(["巨乳"], {"javlibrary": ["强奸"]}, _codes("巨乳", "强奸"), load_lexicon())
    assert restore is not None
    assert restore.tags == restore.original == ["巨乳"]
    [item] = restore.items
    assert (item.status, item.grade, item.sources, item.reason) == (
        S.REVIEW,
        G.ARCHIVE_SINGLE,
        {"javlibrary": "强奸"},
        SINGLE_ARCHIVE_REASON,
    )
    assert restore.pending == 1
    # 人工定为不补照旧记 kept.
    skipped = restore_censored_tags(
        ["巨乳"],
        {"javlibrary": ["强奸"]},
        _codes("巨乳", "强奸"),
        load_lexicon(),
        {"bi": SpanDecision(DecisionAction.SKIP_CATEGORY)},
    )
    assert skipped is not None and skipped.items[0].status is S.KEPT and skipped.pending == 0


def test_manual_apply_category_adds_a_single_archive_tag() -> None:
    """只有一个收录站给、本来待审的类别: 人工定为补上 -> 按那个站的写法补进标签, 记 applied 并标人工 (用户 12-30, Q500)."""
    tags, others = ["巨乳"], {"javlibrary": ["强奸"]}
    codes = _codes(*tags, "强奸")
    restore = restore_censored_tags(
        tags, others, codes, load_lexicon(), {"bi": SpanDecision(DecisionAction.APPLY_CATEGORY)}
    )
    assert restore is not None and restore.tags == ["巨乳", "强奸"]
    [item] = restore.items
    assert (item.status, item.manual, item.reason, item.grade) == (S.APPLIED, True, "人工定为补上", G.ARCHIVE_SINGLE)
    assert restore.pending == 0


def test_strongest_source_wins() -> None:
    """片商官网与一个收录站写法不同时, 补官网的写法; 依据里两个来源都记下."""
    others = {"javlibrary": ["强奸"], "official": ["レイプ"]}
    restore = restore_censored_tags(["巨乳"], others, _codes("巨乳", "强奸", "レイプ"), load_lexicon())
    assert restore is not None
    [item] = restore.items
    assert (item.code, item.tag, item.grade) == ("ne", "レイプ", G.MAKER)
    assert item.sources == {"javlibrary": "强奸", "official": "レイプ"}


def test_source_tags_skip_own_and_legacy_nfo() -> None:
    raw = {
        "dmm": {"tags": ["巨乳"]},
        "local_nfo": {"tags": ["强奸"]},
        "official": {"tags": ["レイプ", 3]},
        "javbus": {"title": "t"},
    }
    assert source_tags(raw, "dmm") == {"official": ["レイプ"]}


def test_manual_skip_category_keeps_it_out() -> None:
    """人工定为不补 (同组任一代码对上即算): 不补, 记成 kept 并标人工."""
    tags, others = ["巨乳"], {"official": ["レイプ"]}
    codes = _codes(*tags, "レイプ")
    restore = restore_censored_tags(
        tags, others, codes, load_lexicon(), {"ne": SpanDecision(DecisionAction.SKIP_CATEGORY)}
    )
    assert restore is not None
    assert restore.tags == ["巨乳"]
    [item] = restore.items
    assert (item.code, item.status, item.manual, item.reason) == ("ne", S.KEPT, True, "人工定为不补")
    # 别的动作对类别不起作用.
    restore = restore_censored_tags(tags, others, codes, load_lexicon(), {"ne": SpanDecision(DecisionAction.FILL, "x")})
    assert restore is not None and restore.tags == ["巨乳", "レイプ"]
