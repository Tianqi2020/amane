"""打码 (和谐) 字词还原: 来源明文、词表、上下文与规则, 以及不该动的符号."""

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.unmask import (
    UNRECOGNIZED_GENERIC,
    UNRECOGNIZED_LATIN,
    UNRECOGNIZED_MARK,
    UNRECOGNIZED_PLACE,
    UNRECOGNIZED_PLACEHOLDER,
    UNRECOGNIZED_SCHOOL,
    UNRECOGNIZED_SEPARATOR,
    DecisionAction,
    LexiconClass,
    SourceGrade,
    SpanDecision,
    UnmaskMethod,
    UnmaskOptions,
    UnmaskStatus,
    count_attested,
    has_mask,
    has_word_mask,
    load_lexicon,
    mask_runs,
    original_sha256,
    swap_masked_sources,
    unmask_metadata,
    unmask_text,
    unresolved_masks,
    wildcard_either,
    wildcard_equal,
)
from amane.enums import MetadataField

S = UnmaskStatus
M = UnmaskMethod
DEFAULT = UnmaskOptions()
MINOR_OFF = UnmaskOptions(minor_words=False)


@pytest.mark.parametrize(
    ("value", "restored", "status", "method", "word"),
    [
        # 词表里只有一个词能填.
        ("痴●電車", "痴漢電車", S.APPLIED, M.LEXICON, "痴漢"),
        ("人妻 レ×プ", "人妻 レイプ", S.APPLIED, M.LEXICON, "レイプ"),
        # 几个词能填: 盖住打码两侧紧邻的汉字优先 (輪姦 胜过 犯され).
        ("輪●された", "輪姦された", S.APPLIED, M.CONTEXT, "輪姦"),
        ("夜●いされた", "夜這いされた", S.APPLIED, M.CONTEXT, "夜這い"),
        # 「強●」看右侧.
        ("強●魔", "強姦魔", S.APPLIED, M.RULE, "強姦"),
        ("強●的に連行", "強制的に連行", S.APPLIED, M.RULE, "強制"),
        ("強●", "強姦", S.APPLIED, M.RULE, "強姦"),
        # 片假名夹着不补汉字, 假名助词例外.
        ("女ハ男ヲ目デ●ス", "女ハ男ヲ目デ犯ス", S.APPLIED, M.LEXICON, "犯ス"),
        # 片商伏字.
        ("チ○ポ", "チンポ", S.APPLIED, M.LEXICON, "チンポ"),
        # 词表收全了同形的词才不填错: 「●っ払う」不是「犯っ」, 「わ●せつ」不是「犯せ」, 「ハ○撮り」不是「盗撮」.
        ("●っ払うと", "酔っ払うと", S.APPLIED, M.CONTEXT, "酔っ払"),
        ("わ●せつ診察", "わいせつ診察", S.APPLIED, M.CONTEXT, "わいせつ"),
        ("ハ○撮り", "ハメ撮り", S.APPLIED, M.CONTEXT, "ハメ撮り"),
        ("本○SEXできる", "本番SEXできる", S.APPLIED, M.LEXICON, "本番"),
        # 全角写法照样认, 原值的空白与全角原样保留.
        ("ＪＫ 痴〇 電車", "ＪＫ 痴漢 電車", S.APPLIED, M.LEXICON, "痴漢"),
    ],
)
def test_lexicon_restores(value: str, restored: str, status: UnmaskStatus, method: UnmaskMethod, word: str) -> None:
    got, spans = unmask_text(value, {}, DEFAULT)
    assert got == restored
    assert [(s.status, s.method, s.word) for s in spans] == [(status, method, word)]
    assert spans[0].fill is not None
    assert value[spans[0].start : spans[0].end] in {"●", "○", "〇", "×"}


@pytest.mark.parametrize(
    ("value", "options", "suggestion"),
    [
        # 2018 年起 JK / 女子校生 被打码, 统计上多半是它; 只建议不自动填.
        ("女子●生", ["中", "校", "高"], "校"),
        ("J●のお姉さん", ["C", "K", "S"], "K"),
        ("美○女", ["少", "幼"], None),
        # 「J●制服」: JK 与 強制 各盖住一侧的字, 打平.
        ("J●制服リフレ", ["C", "K", "S", "強"], "K"),
    ],
)
def test_ambiguous_goes_to_review(value: str, options: list[str], suggestion: str | None) -> None:
    got, spans = unmask_text(value, {}, DEFAULT)
    assert got == value
    assert [(s.status, s.options, s.suggestion, s.fill) for s in spans] == [(S.REVIEW, options, suggestion, None)]


@pytest.mark.parametrize(
    "value",
    [
        # 分隔符 × 与数字旁的 × ○.
        "人妻×ギャル",
        "BEST×HIPS",
        "3×4P",
        "評価○4.5",
        "×××",
        # 品牌、人名、片商留的空位.
        "kawaii*女優に見つめられ",
        "微*乳*少*女",
        "Y●uTuber",
        # 英文缩写紧挨别的字母就是另一个词: 不是 JC / JK / JS.
        "F●CK",
        "T●KT●K",
        "N○Kドラマ",
        "Ca●Cam",
        "広○涼子",
        "AV女優と○○なしでヤレるか",
        # 露出的字少于打码字: 不是「いじめ」.
        "おっぱい○○の最高",
        # 词不跨空白: 「女学園 ○年」不是「園児」.
        "種付け女学園 ○年2組",
        # 两侧都不是字的孤立符号.
        "● ●",
        "",
    ],
)
def test_not_a_censor_mask_is_left_alone(value: str) -> None:
    """值原样不动, 没有一处被还原; (fork) 每一处仍记一条判定 (都保留, 见 ``test_unrecognized_masks_are_recorded``)."""
    got, spans = unmask_text(value, {}, DEFAULT)
    assert got == value
    assert all(span.status in (S.KEPT, S.REVIEW) and span.fill is None and span.reason for span in spans)


@pytest.mark.parametrize(
    ("value", "status", "reason"),
    [
        # 分隔符 / 品牌名
        ("人妻×ギャル", S.KEPT, UNRECOGNIZED_SEPARATOR),
        ("kawaii*NTRドラマ", S.KEPT, UNRECOGNIZED_SEPARATOR),
        # 片商留的泛指空位
        ("○○を、飼いならす。", S.KEPT, UNRECOGNIZED_PLACEHOLDER),
        ("毎回〇発", S.KEPT, UNRECOGNIZED_PLACEHOLDER),
        ("広○涼子", S.KEPT, UNRECOGNIZED_PLACEHOLDER),
        # 强调符号
        ("性格◎ 初撮り", S.KEPT, UNRECOGNIZED_MARK),
        # 英文品牌里的打码
        ("Y●uTuber", S.KEPT, UNRECOGNIZED_LATIN),
        ("T●KT●K", S.KEPT, UNRECOGNIZED_LATIN),
        # 词表里没有能填的词的站点打码: 认得出是哪一类的保留, 其余见 test_unmask_gaps.py
        ("新●区●落合", S.KEPT, UNRECOGNIZED_PLACE),
        ("●●は、僕達の性処理", S.KEPT, UNRECOGNIZED_GENERIC),
    ],
)
def test_unrecognized_masks_are_recorded(value: str, status: UnmaskStatus, reason: str) -> None:
    """(fork) 词表里没有能填的词、也没有来源给明文的打码也记一条判定, 不再什么都不留: 剩下的每一处打码字都能查到是保留还是待审."""
    got, spans = unmask_text(value, {}, DEFAULT)
    assert got == value and spans
    assert {span.status for span in spans} == {status}
    assert {span.reason for span in spans} == {reason}
    assert all(span.options == [] and span.fill is None for span in spans)


@pytest.mark.parametrize(
    ("others", "grade"),
    [
        ({"official": "凌辱された人妻"}, SourceGrade.MAKER),
        ({"javbus": "凌辱された人妻", "javlibrary": "凌辱された人妻"}, SourceGrade.ARCHIVE),
        ({"javbus": "凌辱された人妻"}, SourceGrade.ARCHIVE_SINGLE),
        ({"mgstage": "凌辱された人妻"}, SourceGrade.STORE),
        # 语言后缀算同一个站.
        ({"r18dev:jp": "凌辱された人妻"}, SourceGrade.STORE),
    ],
)
def test_source_plain_text_wins(others: dict[str, str], grade: SourceGrade) -> None:
    got, spans = unmask_text("凌●された人妻", others, DEFAULT)
    assert got == "凌辱された人妻"
    assert [(s.method, s.grade, s.sources) for s in spans] == [(M.SOURCE, grade, dict.fromkeys(others, "辱"))]


def test_partial_title_from_maker_site_aligns() -> None:
    """片商官网常只给主标题: 较短一方大半对得上就算同一位置."""
    value = "家出した義姉のせいで、新婚の俺は一か月、強●禁欲させられて―。藤森里穂"
    got, spans = unmask_text(value, {"official": "新婚の俺は一か月、強制禁欲させられて―。"}, DEFAULT)
    assert "強制禁欲" in got
    assert [(s.method, s.grade) for s in spans] == [(M.SOURCE, SourceGrade.MAKER)]


def test_chinese_source_is_not_compared() -> None:
    """javdb 的中文标题 (繁体「隸」) 不拿来填日文原文."""
    value = "闇の人妻奴●市場 ～結婚1年目の幸せな新婚夫婦 編～"
    got, spans = unmask_text(value, {"javdb": "地下人妻奴隸市場 ～結婚1年的幸福新婚夫婦 編～"}, DEFAULT)
    assert "奴隷市場" in got
    assert [s.method for s in spans] == [M.LEXICON]


@pytest.mark.parametrize(
    "other",
    [
        # 片商改写过的 (凌 ≠ 陥) 不是同一位置的原文, 退回词表.
        "陥落された人妻",
        # 对方同样打码.
        "凌●された人妻",
        # 另一种语言, 对不齐.
        "Raped wife",
    ],
)
def test_inconsistent_source_is_not_used(other: str) -> None:
    got, spans = unmask_text("凌●された人妻", {"javbus": other}, DEFAULT)
    assert got == "凌辱された人妻"
    assert [(s.method, s.sources) for s in spans] == [(M.CONTEXT, {})]


def test_sources_disagree_goes_to_review() -> None:
    got, spans = unmask_text("●辱された人妻", {"official": "凌辱された人妻", "javbus": "陵辱された人妻"}, DEFAULT)
    assert got == "●辱された人妻"
    assert [(s.status, s.options, s.reason) for s in spans] == [(S.REVIEW, ["凌", "陵"], "来源之间写法不一")]


@pytest.mark.parametrize(
    ("options", "value", "restored", "status", "suggestion"),
    [
        (UnmaskOptions(maker_masks=False), "マ○コ", "マ○コ", S.KEPT, "ン"),
        (UnmaskOptions(maker_masks=False), "痴●電車", "痴漢電車", S.APPLIED, None),
        (UnmaskOptions(lexicon_auto=False), "痴●電車", "痴●電車", S.REVIEW, "漢"),
        (UnmaskOptions(lexicon_auto=False), "強●魔", "強●魔", S.REVIEW, "姦"),
    ],
)
def test_options(
    options: UnmaskOptions, value: str, restored: str, status: UnmaskStatus, suggestion: str | None
) -> None:
    got, spans = unmask_text(value, {}, options)
    assert got == restored
    assert [(s.status, s.suggestion) for s in spans] == [(status, suggestion)]


def test_lexicon_auto_off_still_uses_sources() -> None:
    got, spans = unmask_text("凌●された人妻", {"javbus": "凌辱された人妻"}, UnmaskOptions(lexicon_auto=False))
    assert got == "凌辱された人妻"
    assert spans[0].status is S.APPLIED


@pytest.mark.parametrize(
    ("value", "restored"),
    [
        ("海の家中出し痴● 2022", "海の家中出し痴漢 2022"),
        ("痴●2022", "痴漢2022"),
        ("痴● 第2話", "痴漢 第2話"),
    ],
)
def test_mask_next_to_number_is_restored(value: str, restored: str) -> None:
    got, spans = unmask_text(value, {}, DEFAULT)
    assert got == restored and [s.status for s in spans] == [S.APPLIED]


def test_several_masks_keep_positions() -> None:
    value = "痴●電車で輪●された女子●生"
    got, spans = unmask_text(value, {}, DEFAULT)
    assert got == "痴漢電車で輪姦された女子●生"
    assert [(s.start, s.end, s.status) for s in spans] == [(1, 2, S.APPLIED), (6, 7, S.APPLIED), (12, 13, S.REVIEW)]
    assert spans[2].context == value[4:]


@pytest.mark.parametrize(
    ("text", "runs"),
    [
        ("痴●電車", [(1, 2)]),
        ("中出しマ〇〇、", [(4, 6)]),
        ("3×4", []),
        ("●", []),
        ("A●", [(1, 2)]),
        # 打码一侧是日文字、另一侧是数字 (年份、集数): 是被盖住的字, 不是算式 (STSK-040)
        ("海の家中出し痴●2022", [(7, 8)]),
        ("痴●2022", [(1, 2)]),
        ("2022痴●", [(5, 6)]),
        ("A×3", []),
        ("2022●", []),
        ("12×34", []),
        # 分隔用的 ×、* 紧挨数字一律是算式 (H1)
        ("本番×3", []),
        ("中出し×5", []),
        ("3×ギャル", []),
        ("彼女×2に手コキ", []),
        ("1●2", []),
        ("女子●生×2", [(2, 3)]),
    ],
)
def test_mask_runs(text: str, runs: list[tuple[int, int]]) -> None:
    assert mask_runs(text) == runs


def test_has_mask_ignores_whitespace_and_width() -> None:
    assert has_mask("痴 ● 電車")
    assert not has_mask("人妻 3×4")


def _meta(**values: str) -> AggregatedMetadata:
    meta = AggregatedMetadata(number="ABC-123")
    for name, value in values.items():
        setattr(meta, name, value)
    return meta


def test_unmask_metadata_fields_and_sources() -> None:
    meta = _meta(title="凌●された人妻", series="痴●電車", plot="強●魔に狙われた")
    meta.field_sources.update({"title": "dmm", "series": "dmm", "plot": "dmm"})
    raw = {
        # 本值自己的来源与旧 NFO 都不当对照.
        "dmm": {"title": "凌●された人妻"},
        "local_nfo": {"title": "凌虐された人妻", "plot": "強制魔に狙われた"},
        "javbus": {"title": "凌辱された人妻"},
    }
    results = unmask_metadata(meta, raw, DEFAULT)
    assert [(r.field, r.original, r.restored) for r in results] == [
        (MetadataField.TITLE, "凌●された人妻", "凌辱された人妻"),
        (MetadataField.SERIES, "痴●電車", "痴漢電車"),
        (MetadataField.PLOT, "強●魔に狙われた", "強姦魔に狙われた"),
    ]
    assert (meta.title, meta.series, meta.plot) == ("凌辱された人妻", "痴漢電車", "強姦魔に狙われた")
    assert results[0].spans[0].sources == {"javbus": "辱"}
    assert results[2].spans[0].method is M.RULE
    assert [r.pending for r in results] == [0, 0, 0]
    assert {r.lexicon_version for r in results} == {load_lexicon().version}


def test_unmask_metadata_skips_chinese_and_clean_values() -> None:
    meta = _meta(title="被痴●的人妻在电车上", series="普通シリーズ")
    assert unmask_metadata(meta, {}, DEFAULT) == []
    assert meta.title == "被痴●的人妻在电车上"


def test_pending_counts_review_spans() -> None:
    meta = _meta(title="女子●生とJ●")
    [result] = unmask_metadata(meta, {}, DEFAULT)
    assert result.pending == 2
    assert result.restored == result.original
    assert all(s.word_class is None for s in result.spans)


def test_word_class_marks_maker_masks() -> None:
    _, spans = unmask_text("マ○コ", {}, DEFAULT)
    assert spans[0].word_class is LexiconClass.MAKER


@pytest.mark.parametrize(
    ("nfo", "dmm", "restored", "spans"),
    [
        # MDCx 把「強●魔」补成了「強制魔」: 按规则改成強姦, 记下旧 NFO 补的字.
        ("強制魔に襲われた", "強●魔に襲われた", "強姦魔に襲われた", [(S.APPLIED, "姦", None)]),
        # 规则与 MDCx 一致: 值不变, 照样有依据.
        ("痴漢電車", "痴●電車", "痴漢電車", [(S.APPLIED, "漢", None)]),
        # 定不了: 沿用旧 NFO 的字, 进审核, 预选它.
        ("無理やり犯さ猟奇的", "無理やり犯●猟奇的", "無理やり犯さ猟奇的", [(S.REVIEW, None, "さ")]),
        # 词表里没有: 沿用, 记为没有依据.
        ("YouTuber", "Y●uTuber", "YouTuber", [(S.LEGACY, None, "o")]),
        # 别的来源没有打码: 旧 NFO 的值没有补字, 不记录.
        ("普通のタイトル", "普通のタイトル", "普通のタイトル", []),
        # 旧 NFO 自己还留着打码的照常还原, 补过的字一并重判.
        ("痴●電車で強制魔", "痴●電車で強●魔", "痴漢電車で強姦魔", [(S.APPLIED, "漢", None), (S.APPLIED, "姦", None)]),
    ],
)
def test_legacy_nfo_guesses_are_rejudged(
    nfo: str, dmm: str, restored: str, spans: list[tuple[UnmaskStatus, str | None, str | None]]
) -> None:
    meta = _meta(title=nfo)
    meta.field_sources["title"] = "local_nfo"
    results = unmask_metadata(meta, {"local_nfo": {"title": nfo}, "dmm": {"title": dmm}}, DEFAULT)
    assert meta.title == restored
    assert [(s.status, s.fill, s.suggestion) for r in results for s in r.spans] == spans
    if results:
        assert results[0].original == nfo


def test_legacy_nfo_guess_uses_plain_source() -> None:
    meta = _meta(title="強制された人妻")
    meta.field_sources["title"] = "local_nfo"
    raw = {"dmm": {"title": "強●された人妻"}, "official": {"title": "強姦された人妻"}}
    [result] = unmask_metadata(meta, raw, DEFAULT)
    assert meta.title == "強姦された人妻"
    [span] = result.spans
    assert (span.method, span.sources, span.reason) == (M.SOURCE, {"official": "姦"}, "旧 NFO 补的是「制」")


@pytest.mark.parametrize(
    ("options", "value", "others", "restored", "status", "suggestion"),
    [
        # 涉及未成年的词: 默认照常还原; 关闭 minor_words 时词表与来源明文都不自动填, 留给人定.
        (MINOR_OFF, "中●生の娘", {}, "中●生の娘", S.REVIEW, "学"),
        (MINOR_OFF, "J●制服", {"javbus": "JK制服"}, "J●制服", S.REVIEW, "K"),
        (DEFAULT, "中●生の娘", {}, "中学生の娘", S.APPLIED, None),
        (DEFAULT, "J●制服", {"javbus": "JK制服"}, "JK制服", S.APPLIED, None),
        # 首字母打码的 JC / JS (r18dev 里「●C」「●S」) 与男子中生 / 男子高生: 关闭时同样留给人定.
        (MINOR_OFF, "元●Cの娘", {}, "元●Cの娘", S.REVIEW, "J"),
        (MINOR_OFF, "現役●Sの娘", {}, "現役●Sの娘", S.REVIEW, "J"),
        (MINOR_OFF, "男子中●と", {}, "男子中●と", S.REVIEW, "生"),
        (DEFAULT, "元●Cの娘", {}, "元JCの娘", S.APPLIED, None),
        # 不涉及的词照常; 「●S」前是汉字时是别的词 (陵辱SEX), 不当 JS.
        (MINOR_OFF, "痴●電車", {}, "痴漢電車", S.APPLIED, None),
        (MINOR_OFF, "恫喝陵●SEX", {}, "恫喝陵辱SEX", S.APPLIED, None),
    ],
)
def test_minor_words(
    options: UnmaskOptions,
    value: str,
    others: dict[str, str],
    restored: str,
    status: UnmaskStatus,
    suggestion: str | None,
) -> None:
    got, [span] = unmask_text(value, others, options)
    assert (got, span.status, span.suggestion) == (restored, status, suggestion)
    if status is S.REVIEW:
        assert "未成年" in span.reason


@pytest.mark.parametrize(
    ("value", "others", "method", "word"),
    [
        ("中●生の娘", {}, M.LEXICON, "中学生"),
        ("小●生の娘", {}, M.CONTEXT, "小学生"),
        ("中●生の娘", {"javbus": "中学生の娘"}, M.SOURCE, "中学生"),
    ],
)
def test_minor_words_every_path(value: str, others: dict[str, str], method: UnmaskMethod, word: str) -> None:
    """关闭 minor_words 时, 词表唯一、上下文、来源明文三条路径定下的未成年词都进审核, 不改原值."""
    got, [span] = unmask_text(value, others, MINOR_OFF)
    assert (got, span.status, span.method, span.fill) == (value, S.REVIEW, method, None)
    assert span.suggestion == "学"
    assert f"「{word}」" in span.reason


def test_unattested_pattern_goes_to_review() -> None:
    """词表补字只认 r18dev 全库标题里出现够 ``MIN_ATTESTED`` 部的打码样式: 「●馴染」只出现过一部, 留给人定."""
    got, [span] = unmask_text("近所に住む○馴染みのお兄ちゃん", {}, DEFAULT)
    assert got == "近所に住む○馴染みのお兄ちゃん"
    # 只有「幼」能填: 不进审核.
    assert (span.status, span.options, span.reason) == (S.KEPT, [], UNRECOGNIZED_SCHOOL)


def test_orphaned_kanji_neighbor_goes_to_review() -> None:
    """「妖●な人妻」: 妖精 的样式「妖●」全库没出现过; 剩下的幼な只露一个字、盖不住紧挨的「妖」, 多半是妖艶."""
    got, [span] = unmask_text("妖●な人妻", {}, DEFAULT)
    assert got == "妖●な人妻"
    assert (span.status, span.options) == (S.REVIEW, [])
    assert "别的词" in span.reason


def test_seen_count_recorded() -> None:
    _, [span] = unmask_text("痴●電車", {}, DEFAULT)
    assert span.seen == load_lexicon().attested["痴●"]
    _, [span] = unmask_text("凌●された人妻", {"javbus": "凌辱された人妻"}, DEFAULT)
    assert span.seen is None


def test_count_attested() -> None:
    titles = ["痴●電車と痴○", "痴漢", "人妻×ギャル", "3×4", "輪 ●"]
    assert count_attested(titles, load_lexicon()) == {"痴●": 1}


def test_kyou_left_context_blocks_punctuation_rule() -> None:
    """「強●」右侧只是标点时按強姦定, 但左边是「アクメ」这类常接強制的词时两头不一, 留给人定."""
    got, [span] = unmask_text("バイブでアクメ強●！膣粘膜", {}, DEFAULT)
    assert (got, span.status) == ("バイブでアクメ強●！膣粘膜", S.REVIEW)
    assert unmask_text("バイトの人妻を強●！", {}, DEFAULT)[0] == "バイトの人妻を強姦！"


# --- 还原不了时换来源 ---
# 用例借「女子●生とJ●」造出还原不了的打码: 关掉 minor_words, 来源明文也不自动填.

_TITLE = MetadataField.TITLE
_PLOT = MetadataField.PLOT


def _swap(
    meta: AggregatedMetadata,
    raw: dict[str, dict],
    candidates: dict[MetadataField, list[str]],
    accept: object = lambda field, text: True,
    **kwargs: object,
):
    unmasked = unmask_metadata(meta, raw, MINOR_OFF)
    return unmasked, *swap_masked_sources(meta, raw, unmasked, candidates, accept, **kwargs)  # type: ignore[arg-type]


def _masked_meta(source: str = "official") -> AggregatedMetadata:
    meta = _meta(title="女子●生とJ●", plot="簡介です")
    meta.field_sources.update({"title": source, "plot": source})
    return meta


def test_swap_to_first_clean_source_in_chain_order() -> None:
    meta = _masked_meta()
    raw = {
        "official": {"title": "女子●生とJ●"},
        "javbus": {"title": "女子●生とJ●"},
        "dmm": {"title": "女子高生とJK"},
        "javdb": {"title": "別の写法"},
    }
    unmasked, remaining, swaps = _swap(meta, raw, {_TITLE: ["official", "javbus", "dmm", "javdb"]})
    assert [item.field for item in unmasked] == [_TITLE]
    assert meta.title == "女子高生とJK"
    assert meta.field_sources["title"] == "dmm"
    assert [(s.field, s.original, s.replacement) for s in swaps] == [(_TITLE, "official", "dmm")]
    # 指向旧文本的还原判定不再保留.
    assert remaining == []


def test_swap_skips_unclean_empty_missing_and_rejected_candidates() -> None:
    meta = _masked_meta()
    raw = {
        "official": {"title": "女子●生とJ●"},
        "javbus": {"title": "女子●生とJ●"},
        "garbled": {"title": "女子高生とJK�"},
        "blank": {"title": "  "},
        "javdb": {"title": "女子高生とJK"},
    }

    def accept(field: MetadataField, text: str) -> bool:
        return "�" not in text

    _, remaining, swaps = _swap(
        meta, raw, {_TITLE: ["official", "javbus", "garbled", "blank", "nothing", "javdb"]}, accept
    )
    assert meta.title == "女子高生とJK"
    assert swaps[0].replacement == "javdb"
    assert remaining == []


def test_swap_never_uses_local_nfo_as_a_chain_candidate() -> None:
    """候选里的旧 NFO 不当来源 (也不当还原依据), 候选走完后也不再回头看旧 NFO (2026-12-19)."""
    raw = {"official": {"title": "女子●生とJ●"}, "local_nfo": {"title": "女子高生とJK"}}
    meta = _masked_meta()
    _, remaining, swaps = _swap(meta, raw, {_TITLE: ["official", "local_nfo"]})
    assert swaps == [] and meta.title == "女子●生とJ●" and remaining

    meta = _masked_meta()
    unmasked = unmask_metadata(meta, raw, MINOR_OFF)
    _, swaps = swap_masked_sources(meta, raw, unmasked, {_TITLE: ["official"]}, lambda f, t: True)
    assert swaps == [] and meta.title == "女子●生とJ●"


def test_swap_limits_fields() -> None:
    raw = {"official": {"title": "女子●生とJ●"}, "javbus": {"title": "女子高生とJK"}}
    meta = _masked_meta()
    unmasked = unmask_metadata(meta, raw, MINOR_OFF)
    # fields 不含标题: 不换.
    _, swaps = swap_masked_sources(meta, raw, unmasked, {_TITLE: ["javbus"]}, lambda f, t: True, fields=[_PLOT])
    assert swaps == [] and meta.title == "女子●生とJ●"


def test_swap_keeps_original_when_no_clean_source() -> None:
    meta = _masked_meta()
    raw = {"official": {"title": "女子●生とJ●"}, "javbus": {"title": "女子●生とJ●"}}
    unmasked, remaining, swaps = _swap(meta, raw, {_TITLE: ["official", "javbus", "dmm"]})
    assert swaps == []
    assert meta.title == "女子●生とJ●"
    assert meta.field_sources["title"] == "official"
    assert remaining == unmasked and remaining[0].pending == 2


def test_swap_ignores_clean_and_restored_fields() -> None:
    """已还原 (无待审、值里没有打码) 与本来干净的字段不动."""
    meta = _meta(title="痴●電車", plot="普通の簡介")
    meta.field_sources.update({"title": "dmm", "plot": "dmm"})
    raw = {"dmm": {"title": "痴●電車"}, "javbus": {"title": "別写法", "plot": "別の簡介"}}
    unmasked, remaining, swaps = _swap(meta, raw, {_TITLE: ["dmm", "javbus"], _PLOT: ["dmm", "javbus"]})
    assert meta.title == "痴漢電車"
    assert swaps == [] and remaining == unmasked
    assert meta.plot == "普通の簡介"


def test_swap_works_on_plot_and_multi_language_key() -> None:
    plot = "痴●電車に乗った。女子●生とJ●"
    meta = _meta(plot=plot)
    meta.field_sources["plot"] = "dmm:ja"
    zh = "乘坐了痴汉电车。和女子高中生与JK一起度过"
    raw = {"dmm:ja": {"plot": plot}, "r18dev:zh_cn": {"plot": zh}}
    _, remaining, swaps = _swap(meta, raw, {_PLOT: ["dmm:ja", "r18dev:zh_cn"]})
    assert meta.plot == zh
    assert meta.field_sources["plot"] == "r18dev:zh_cn"
    assert swaps[0].original == "dmm:ja" and remaining == []


def test_swap_rejects_truncated_translation_but_prefers_aligned_same_language() -> None:
    """中文候选明显比原值短 (两句只剩一句) 是残缺版, 不换; 链后面同语言对齐的候选优先于前面的中文译文 (M1)."""
    plot = "痴●電車に乗った。女子●生とJ●"
    meta = _meta(plot=plot)
    meta.field_sources["plot"] = "dmm:ja"
    raw = {"dmm:ja": {"plot": plot}, "r18dev:zh_cn": {"plot": "乘坐了电车"}}
    _, remaining, swaps = _swap(meta, raw, {_PLOT: ["dmm:ja", "r18dev:zh_cn"]})
    assert swaps == [] and "乘坐" not in (meta.plot or "") and remaining

    meta = _meta(plot=plot)
    meta.field_sources["plot"] = "dmm:ja"
    zh = "乘坐了痴汉电车。和女子高中生与JK一起度过"
    raw = {"dmm:ja": {"plot": plot}, "r18dev:zh_cn": {"plot": zh}, "javdb": {"plot": "痴漢電車に乗った。女子高生とJK"}}
    _, _, swaps = _swap(meta, raw, {_PLOT: ["dmm:ja", "r18dev:zh_cn", "javdb"]})
    assert [s.replacement for s in swaps] == ["javdb"]


def test_swap_replaces_a_masked_value_taken_from_legacy_nfo_with_a_clean_online_one() -> None:
    """兜底取的旧 NFO 值不受保护: 网上有干净写法就换 (例: DMM 标题打码时换成 javdb 的完整写法)."""
    meta = _masked_meta(source="local_nfo")
    raw = {"dmm": {"title": "女子高生とJK"}}
    _, _, swaps = _swap(meta, raw, {_TITLE: ["dmm"]})
    assert [(s.replacement, s.value) for s in swaps] == [("dmm", "女子高生とJK")]
    assert meta.title == "女子高生とJK" and meta.field_sources["title"] == "dmm"


def test_swap_ignores_series() -> None:
    meta = _meta(series="女子●生とJ●")
    meta.field_sources["series"] = "official"
    _, _, swaps = _swap(meta, {"dmm": {"series": "女子高生とJK"}}, {MetadataField.SERIES: ["dmm"]})
    assert swaps == [] and meta.series == "女子●生とJ●"


@pytest.mark.parametrize(
    ("text", "masked"),
    [("被痴●的少女", True), ("J○来到", True), ("人妻×ギャル", False), ("3×4", False), ("痴汉电车", False)],
)
def test_has_word_mask(text: str, masked: bool) -> None:
    assert has_word_mask(text) is masked


def test_unresolved_masks_counts_review_spans_only() -> None:
    raw = {"dmm": {"plot": "痴●電車"}, "javbus": {"plot": "J●のお姉さん"}}
    meta = AggregatedMetadata(number="ABC-123", plot="J●と痴●電車", field_sources={"plot": "dmm"})
    assert unresolved_masks(meta, raw, MetadataField.PLOT, DEFAULT) == 1
    assert meta.plot == "J●と痴●電車"
    meta.plot = "痴●電車"
    assert unresolved_masks(meta, raw, MetadataField.PLOT, DEFAULT) == 0
    # 中文译文、空值: 不适用.
    meta.plot = "在电车上被痴●的少女。"
    assert unresolved_masks(meta, raw, MetadataField.PLOT, DEFAULT) is None
    meta.plot = None
    assert unresolved_masks(meta, raw, MetadataField.PLOT, DEFAULT) is None


@pytest.mark.parametrize(
    ("value", "others", "restored", "status"),
    [
        # 默认: 只有一种结果的未成年词照常还原 (用户 12-10: 只有多种意思才审).
        ("中●生の娘", {}, "中学生の娘", S.APPLIED),
        ("J●制服", {"javbus": "JK制服"}, "JK制服", S.APPLIED),
        # 几个词都能填 (JK / JC / JS) 仍进审核.
        ("J●のお姉さん", {}, "J●のお姉さん", S.REVIEW),
    ],
)
def test_minor_words_default_restores_unique(
    value: str, others: dict[str, str], restored: str, status: UnmaskStatus
) -> None:
    got, [span] = unmask_text(value, others, DEFAULT)
    assert (got, span.status) == (restored, status)


# --- 人工判定 (第二层) ---

D = DecisionAction


def _decided(meta: AggregatedMetadata, field: MetadataField, value: str, decisions: dict) -> list:
    return unmask_metadata(meta, {}, DEFAULT, decisions={(field, original_sha256(value)): decisions})


def test_manual_fill_settles_review_span() -> None:
    meta = _meta(title="女子●生とJ●")
    [result] = _decided(meta, MetadataField.TITLE, "女子●生とJ●", {(6, "●"): SpanDecision(D.FILL, "K")})
    assert meta.title == "女子●生とJK"
    assert result.restored == "女子●生とJK" and result.pending == 1
    span = result.spans[1]
    assert (span.status, span.fill, span.method, span.reason) == (S.APPLIED, "K", M.MANUAL, "人工审定")


def test_manual_keep_masked_overrides_automatic_restore() -> None:
    meta = _meta(title="痴●電車")
    [result] = _decided(meta, MetadataField.TITLE, "痴●電車", {(1, "●"): SpanDecision(D.KEEP_MASKED)})
    assert meta.title == "痴●電車"
    [span] = result.spans
    assert (span.status, span.fill, span.method, span.reason) == (S.KEPT, None, M.MANUAL, "人工定为保留打码")


@pytest.mark.parametrize(
    ("value", "decision"),
    [
        # 原文变了 (哈希对不上): 不套.
        ("痴●電車です", SpanDecision(D.FILL, "X")),
        # 字数不对、含打码字、动作与字段不符: 不套.
        ("痴●電車", SpanDecision(D.FILL, "漢漢")),
        ("痴●電車", SpanDecision(D.FILL, "○")),
        ("痴●電車", SpanDecision(D.SKIP_CATEGORY)),
    ],
)
def test_manual_decision_that_does_not_fit_is_ignored(value: str, decision: SpanDecision) -> None:
    meta = _meta(title="痴●電車")
    decisions = {(MetadataField.TITLE, original_sha256(value)): {(1, "●"): decision}}
    [result] = unmask_metadata(meta, {}, DEFAULT, decisions=decisions)
    assert meta.title == "痴漢電車"
    assert result.spans[0].method is M.LEXICON


def test_manual_decision_on_legacy_nfo_value() -> None:
    """旧 NFO 补的字: 人工可以改成别的字, 也可以定为保留打码 (不再沿用旧 NFO)."""
    raw = {"local_nfo": {"title": "YouTuber"}, "dmm": {"title": "Y●uTuber"}}
    for decision, restored, status in [
        (SpanDecision(D.FILL, "0"), "Y0uTuber", S.APPLIED),
        (SpanDecision(D.KEEP_MASKED), "Y●uTuber", S.KEPT),
    ]:
        meta = _meta(title="YouTuber")
        meta.field_sources["title"] = "local_nfo"
        decisions = {(MetadataField.TITLE, original_sha256("YouTuber")): {(1, "●"): decision}}
        [result] = unmask_metadata(meta, raw, DEFAULT, decisions=decisions)
        assert meta.title == restored
        assert [(s.status, s.method) for s in result.spans] == [(status, M.MANUAL)]

    # 旧 NFO 补过、规则也定不了而进审核的: 人工填字照样生效.
    meta = _meta(title="無理やり犯さ猟奇的")
    meta.field_sources["title"] = "local_nfo"
    decisions = {(MetadataField.TITLE, original_sha256("無理やり犯さ猟奇的")): {(5, "●"): SpanDecision(D.FILL, "す")}}
    [result] = unmask_metadata(
        meta,
        {"local_nfo": {"title": "無理やり犯さ猟奇的"}, "dmm": {"title": "無理やり犯●猟奇的"}},
        DEFAULT,
        decisions=decisions,
    )
    assert meta.title == "無理やり犯す猟奇的"
    assert [(s.status, s.fill, s.method) for s in result.spans] == [(S.APPLIED, "す", M.MANUAL)]


def test_original_sha256_is_full_hex() -> None:
    assert len(original_sha256("痴●電車")) == 64
    assert original_sha256("a") != original_sha256("b")


@pytest.mark.parametrize(
    ("candidate", "swapped"),
    [
        # 站点把带打码的整段删了 / 只留前半句: 不是同一句话, 不换 (SSIS-803, MIMK-191, RBK-029)
        ("清楚な見た目で", False),
        ("女子生とJ", False),  # 打码的字被直接删掉 (mgstage, FSDSS-723)
        ("女子高生とJK 追加の語", False),
        ("全然別の題名です", False),
        # 逐字对齐、只在打码位置不同: 换
        ("女子高生とJK", True),
        ("女子高生とＪＫ", True),  # 全半角差异
        ("女子高生と JK", True),  # 空白差异
    ],
)
def test_swap_requires_candidate_to_align_with_masked_value(candidate: str, swapped: bool) -> None:
    meta = _masked_meta()
    raw = {"official": {"title": "女子●生とJ●"}, "javbus": {"title": candidate}}
    _, remaining, swaps = _swap(meta, raw, {_TITLE: ["official", "javbus"]})
    assert bool(swaps) is swapped
    assert meta.title == (candidate if swapped else "女子●生とJ●")
    assert bool(remaining) is not swapped  # 没换成的留着待审


def test_swap_skips_misaligned_candidate_and_takes_next_aligned_one() -> None:
    meta = _masked_meta()
    raw = {"official": {"title": "女子●生とJ●"}, "mgstage": {"title": "女子生とJ"}, "dmm": {"title": "女子高生とJK"}}
    _, _, swaps = _swap(meta, raw, {_TITLE: ["official", "mgstage", "dmm"]})
    assert [s.replacement for s in swaps] == ["dmm"]


def test_swap_alignment_applies_to_plot_too() -> None:
    meta = _meta(plot="痴●電車に乗った。女子●生とJ●")
    meta.field_sources["plot"] = "dmm"
    raw = {
        "dmm": {"plot": "痴●電車に乗った。女子●生とJ●"},
        "official": {"plot": "痴漢電車に乗った。"},  # 后半句被删
        "javdb": {"plot": "痴漢電車に乗った。女子高生とJK"},
    }
    unmasked = unmask_metadata(meta, raw, MINOR_OFF)
    _, swaps = swap_masked_sources(meta, raw, unmasked, {_PLOT: ["dmm", "official", "javdb"]}, lambda f, t: True)
    assert [s.replacement for s in swaps] == ["javdb"]


def test_swap_does_not_treat_multiplier_as_mask() -> None:
    """「彼女×2に手コキ」的 ×2 是次数: 没有打码, 不换来源 (不能把日文标题换成中文译文)."""
    meta = _meta(title="彼女×2に手コキ")
    meta.field_sources["title"] = "dmm"
    raw = {
        "dmm": {"title": "彼女×2に手コキ"},
        "javbus": {"title": "彼女×2に手コキ"},
        "r18dev:zh_cn": {"title": "两个女友的手交"},
    }
    unmasked, remaining, swaps = _swap(meta, raw, {_TITLE: ["dmm", "javbus", "r18dev:zh_cn"]})
    assert swaps == [] and meta.title == "彼女×2に手コキ" and remaining == unmasked


def test_swap_cleans_candidate_title_before_comparing() -> None:
    """候选标题带宣传括号 (与原值只差括号) 时, 先按词表清洗再比对, 清洗后对齐才能换; 清洗后的值才是采用的值."""
    meta = _meta(title="女子●生とJK")
    meta.field_sources["title"] = "dmm"
    raw = {"dmm": {"title": "女子●生とJK"}, "javbus": {"title": "女子高生とJK【FANZA限定】"}}
    strip = lambda t: t.replace("【FANZA限定】", "")  # noqa: E731
    _, _, swaps = _swap(meta, raw, {_TITLE: ["dmm", "javbus"]}, clean_title=strip)
    assert [s.replacement for s in swaps] == ["javbus"] and meta.title == "女子高生とJK"
    meta = _meta(title="女子●生とJK")
    meta.field_sources["title"] = "dmm"
    _, _, swaps = _swap(meta, raw, {_TITLE: ["dmm", "javbus"]})
    assert swaps == []


# --- 紧挨字检查放宽 (第六批 B 路) ---


@pytest.mark.parametrize(
    ("value", "restored"),
    [
        # 填的是片假名: 与相邻汉字是文字种类的边界, 不算「紧挨的汉字不在词里」.
        ("ロ●娘", "ロリ娘"),
        ("ロ●専科", "ロリ専科"),
        ("ロ●名器娘", "ロリ名器娘"),
        # 々 (叠字符号) 不算紧挨的汉字.
        ("次々●す", "次々犯す"),
    ],
)
def test_orphan_check_relaxed_for_script_boundary_and_iteration_mark(value: str, restored: str) -> None:
    out, [span] = unmask_text(value, {}, DEFAULT)
    assert out == restored
    assert span.status is S.APPLIED and span.method is M.LEXICON


def test_orphan_check_still_holds_for_kanji_fill_next_to_unrelated_kanji() -> None:
    """填的是汉字、紧挨的汉字又不在词里 (「妖●な」不是幼な): 仍进审核."""
    out, [span] = unmask_text("妖●な人妻", {}, DEFAULT)
    assert out == "妖●な人妻" and span.status is S.REVIEW


# --- 同片证据 ---


def test_evidence_from_other_field_resolves_ambiguous() -> None:
    pool = {"dmm.plot": "彼女の幼さの残る笑顔が素敵"}
    out, [span] = unmask_text("●さの残る笑顔", {}, DEFAULT, pool=pool)
    assert out == "幼さの残る笑顔"
    assert span.status is S.APPLIED and span.method is M.EVIDENCE
    assert span.sources == {"dmm.plot": "幼"} and span.options == ["幼", "犯"]
    # 没有证据时照旧进审核.
    out, [span] = unmask_text("●さの残る笑顔", {}, DEFAULT)
    assert out == "●さの残る笑顔" and span.status is S.REVIEW


def test_evidence_from_tag_with_shorter_context() -> None:
    """标签只有「女子校生」几个字: 上下文逐步缩短到两侧各一两个字也认, 最长的有结果就不让短的推翻."""
    out, [span] = unmask_text("拷問 お嬢様女子○生 ドM覚醒", {}, DEFAULT, pool={"dmm.tags[1]": "女子校生"})
    assert "女子校生" in out and span.method is M.EVIDENCE and span.fill == "校"


@pytest.mark.parametrize(
    "pool",
    [
        {"dmm.plot": "彼女の幼さの残る笑顔", "official.title": "彼女の犯さの残る笑顔"},  # 证据互相矛盾
        {"dmm.plot": "彼女の妖さの残る笑顔"},  # 填的字不在候选里
        {"dmm.plot": "幼さ"},  # 上下文对不上 (两侧都没有足够的字)
        {"dmm.plot": "別の文の●さの残る笑顔"},  # 对方也打码
    ],
)
def test_evidence_must_be_unique_and_in_candidates(pool: dict[str, str]) -> None:
    out, [span] = unmask_text("●さの残る笑顔", {}, DEFAULT, pool=pool)
    assert out == "●さの残る笑顔" and span.status is S.REVIEW and span.method is None


def test_evidence_skips_separator_masks_and_respects_minor_setting() -> None:
    # × 多半是分隔符: 不用证据去填.
    out, _ = unmask_text("人妻×ギャル", {}, DEFAULT, pool={"dmm.plot": "人妻xギャル"})
    assert out == "人妻×ギャル"
    # 关了「涉及未成年的词也还原」: 证据拼出这类词 (女子校生 不在 minor 里时才照填) 时按设置留给人定.
    lex = load_lexicon()
    minor = next(iter(lex.minor), None)
    if minor is not None and len(minor) >= 3:
        masked = minor[0] + "●" + minor[2:]
        out, [span] = unmask_text(masked, {}, MINOR_OFF, pool={"a.b": "前" + minor + "後"})
        assert span.status is not S.APPLIED or span.method is not M.EVIDENCE


def test_evidence_pool_excludes_nfo_rescue_and_own_value() -> None:
    from amane.aggregate.unmask import field_pool

    raw = {
        "dmm": {"title": "A", "tags": ["女子校生", 3], "plot": "P"},
        "local_nfo": {"title": "旧NFO", "plot": "旧"},
    }
    pool = field_pool(raw, MetadataField.TITLE, "dmm")
    assert "dmm.title" not in pool  # 本值自己那一份不算
    assert pool["dmm.tags[0]"] == "女子校生" and pool["dmm.plot"] == "P"
    assert not any(label.startswith("local_nfo") for label in pool)  # 旧 NFO 不当证据


@pytest.mark.parametrize(
    ("masked", "full", "equal", "either"),
    [
        ("レ●プ", "レイプ", True, True),
        ("レイプ", "レ●プ", False, True),  # 只有一方打码时方向有关
        ("レ×プ輪●", "レイプ輪姦", True, True),
        ("レ●●プ", "レイプ", False, False),  # 位数不同
        ("レ●プ", "レ プ", False, False),  # 打码位不代空白
        ("レ●プ", "ラ●プ", False, False),  # 未打码的字不同
        ("", "", True, True),
    ],
)
def test_wildcard_match(masked: str, full: str, equal: bool, either: bool) -> None:
    assert wildcard_equal(masked, full) is equal
    assert wildcard_either(masked, full) is either
