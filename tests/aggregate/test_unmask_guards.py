"""(fork) 打码还原的防填错规则: 拿不准就保留打码."""

from dataclasses import replace

import pytest

from amane.aggregate import unmask_guards as guards
from amane.aggregate.unmask import (
    FieldUnmask,
    UnmaskOptions,
    UnmaskStatus,
    load_lexicon,
    mask_runs,
    unmask_text,
    unmask_value,
)
from amane.aggregate.unmask_llm import UnmaskRuling, apply_rulings, build_questions
from amane.enums import MetadataField

DEFAULT = UnmaskOptions()


def _restore(value: str) -> str:
    return unmask_text(value, {}, DEFAULT)[0]


@pytest.mark.parametrize(
    "value",
    [
        # 段首的项目符号.
        "■童貞の兄と妹",
        "すごい！！■リビングで体操",
        "最高ww■待ち合わせに現れた",
        "見たい\n■いっそ無視されたい",
        "●待ち合わせ\n●待ち合わせ",
        # 段末的评价记号.
        "感度は最高◎",
        "型番K-●S 5●33を着せる",
        # 地名.
        "杉並の高●寺",
        "目黒の自●が丘",
        # 一个词里几处符号.
        "都内■ニ■シ■ラホテル",
        # 单个字母 + 打码 + 数字.
        "隣人J○2名の記録",
    ],
)
def test_kept_masked(value: str) -> None:
    got, spans = unmask_text(value, {}, DEFAULT)
    assert got == value
    assert spans and all(span.fill is None and span.reason for span in spans)


@pytest.mark.parametrize(
    ("value", "restored"),
    [
        # 段中单处的 ● 仍按打码走; 空白后只有一处也是.
        ("人妻 ●隷の日々", "人妻 奴隷の日々"),
        ("私を●す男", "私を犯す男"),
        # 全库里的奴隷市場不是地名; 空白之后的地名用字属于另一个词.
        ("性奴●市場", "性奴隷市場"),
        ("性奴● 市川の記録", "性奴隷 市川の記録"),
        ("完全昏●セックス", "完全昏睡セックス"),
        # 半角片假名的浊点、半浊点归一后合成一个字.
        ("大きなﾁ●ﾎﾟを", "大きなﾁンﾎﾟを"),
    ],
)
def test_normal_restores_unaffected(value: str, restored: str) -> None:
    assert _restore(value) == restored


def test_letter_before_digit_is_a_mask() -> None:
    assert mask_runs("J○2名") == [(1, 2)]
    assert mask_runs("Vol○2") == []
    [span] = unmask_text("J○2名", {}, DEFAULT)[1]
    assert (span.status, span.reason) == (UnmaskStatus.KEPT, guards.LETTER_DIGIT_REASON)


def test_competing_word_leaves_it_to_the_model() -> None:
    """「売●され」: 盖住紧邻汉字的词 (売買、売春) 胜过「犯され」, 两个都能填就留给下一步."""
    got, [span] = unmask_text("組織に売●される", {}, DEFAULT)
    assert got == "組織に売●される"
    assert (span.status, set(span.options)) == (UnmaskStatus.REVIEW, {"春", "買"})


def test_unattested_word_covering_more_kanji_blocks_the_seen_one() -> None:
    """竞争词的打码样式全库没见过时, 也不直接填见过的那个."""
    full = load_lexicon()
    seen = {form: n for form, n in full.attested.items() if form not in ("売●", "●買")}
    got, [span] = unmask_text("組織に売●される", {}, DEFAULT, replace(full, attested=seen))
    assert got == "組織に売●される"
    assert span.status is UnmaskStatus.REVIEW
    assert {"犯", "買"} <= set(span.options)


def test_weak_kana_verb_is_left_to_the_model() -> None:
    """左边不是词界的「●す」: 词表不自动填, 大模型看上下文有把握才填."""
    value = "強請って●す場面"
    got, spans = unmask_text(value, {}, DEFAULT)
    assert got == value
    assert [(s.status, s.options, s.reason) for s in spans] == [(UnmaskStatus.REVIEW, ["犯"], guards.ASK_MODEL_REASON)]
    record = FieldUnmask(field=MetadataField.TITLE, original=value, restored=got, spans=spans)
    questions = build_questions([record])
    [done] = apply_rulings([record], questions, {1: UnmaskRuling(id=1, choice="犯", confidence=0.9)}, 0.8)
    assert done.restored == "強請って犯す場面"
    assert apply_rulings([record], questions, {1: UnmaskRuling(id=1, confidence=0.9)}, 0.8) == [record]


def test_split_mask_maker_word() -> None:
    """长的片商伏字分在两段打码里 (「オチ●チ●」)."""
    assert _restore("大きなオチ●チ●を") == "大きなオチンチンを"


def test_source_plain_text_still_wins_for_weak_words() -> None:
    got, _ = unmask_text("今風ロ●せなちゃん", {"javbus": "今風ロリせなちゃん"}, DEFAULT)
    assert got == "今風ロリせなちゃん"


@pytest.mark.parametrize(
    ("other", "restored"),
    [
        # 兜底来源整条与打码原文逐字对齐: 可以对照.
        ("架空の青い空と散歩の記録", "架空の青い空と散歩の記録"),
        # 对不齐的 (别的片、改写过的标题) 不拿来用.
        ("別の作品の青い空", "架空の青●空と散歩の記録"),
    ],
)
def test_rescue_source_needs_whole_match(other: str, restored: str) -> None:
    value = "架空の青●空と散歩の記録"
    raw = {"sougouwiki_film": {"title": other, "_rescue": True}}
    assert unmask_value(value, raw, MetadataField.TITLE, "dmm", DEFAULT)[0] == restored


@pytest.mark.parametrize(
    ("value", "restored"),
    [
        # 涉及未成年的词不受「只露一个假名」那一道管; 「幼」没有来源就保留打码.
        ("マドンナのお●なさの残る顔", "マドンナのお●なさの残る顔"),
        ("見つめて●い、頬を", "見つめて●い、頬を"),
        ("●妻の休日", "●妻の休日"),
        ("今風ロ●せなちゃん", "今風ロ●せなちゃん"),
        ("中●生の娘", "中学生の娘"),
    ],
)
def test_youth_words_keep_previous_judgement(value: str, restored: str) -> None:
    assert _restore(value) == restored


def test_new_words_are_in_lexicon() -> None:
    words = {word for word, _ in load_lexicon().words}
    assert {
        "オナニー",
        "ザーメン",
        "ペニス",
        "睡眠薬",
        "睡眠姦",
        "人身売買",
        "売春",
        "虐げら",
        "デカチン",
        "グループライン",
    } <= words


def test_doubled_fill_is_refused() -> None:
    """填进去的字和紧挨的字相同、词里又没有这个叠法 (「睡睡姦」): 不填."""
    assert guards.blocked_reason("睡睡姦", (), 1, 2, "睡姦") == guards.DOUBLED_REASON
    assert guards.blocked_reason("ちんちん", (), 2, 3, "ちんちん") is None
    value = "近親の睡●姦の記録"
    got, spans = unmask_text(value, {}, DEFAULT)
    record = FieldUnmask(field=MetadataField.TITLE, original=value, restored=got, spans=spans)
    assert "睡" in spans[0].options
    ruling = UnmaskRuling(id=1, choice="睡", confidence=1)
    assert apply_rulings([record], build_questions([record]), {1: ruling}, 0.5) == [record]


@pytest.mark.parametrize(
    ("value", "source", "restored"),
    [
        # 段首两处以上像项目符号, 另一站写明了原文: 按来源还原.
        ("●隷の朝\n●隷の夜", "奴隷の朝\n奴隷の夜", "奴隷の朝\n奴隷の夜"),
        # 来源在这处写的是别的符号 (不是字): 仍是项目符号, 原样保留.
        ("■朝の部の記録です", "・朝の部の記録です", "■朝の部の記録です"),
    ],
)
def test_source_plain_text_is_judged_before_bullets(value: str, source: str, restored: str) -> None:
    assert unmask_text(value, {"dmm": source}, DEFAULT)[0] == restored
