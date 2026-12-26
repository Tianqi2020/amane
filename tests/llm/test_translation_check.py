"""译后检查、分段与重问阶梯. 全部用编的中性句子."""

from __future__ import annotations

import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from structlog.testing import capture_logs

from amane.enums import Language, MetadataField
from amane.llm.segments import split_segments
from amane.llm.translation_check import (
    blocking_reason,
    check_translation,
    japanese_sentences,
    opening_readings,
    restore_reading,
)
from amane.llm.translator import LLMTranslator, asking_from

ZH = Language.ZH_CN
SOURCE = "山田花子は1999年5月20日生まれ。25歳の会社員。仕事帰りに先輩の家へ寄った。話は深夜まで続いた。"
GOOD = "山田花子1999年5月20日出生。25岁的公司职员。下班顺路去了前辈家。话一直聊到深夜。"


def _codes(translated: str, source: str = SOURCE, keep: tuple[str, ...] = ()) -> set[str]:
    return {issue.code for issue in check_translation(translated, source, ZH, keep)}


def test_good_translation_passes() -> None:
    assert _codes(GOOD, keep=("山田花子",)) == set()


@pytest.mark.parametrize(
    ("translated", "code"),
    [
        (GOOD.replace("前辈", "⟧前辈"), "placeholder"),
        (GOOD + "&#9825;", "html_entity"),
        (GOOD + ".mw-parser-output .hlist ul{margin:0}", "markup"),
        (GOOD.replace("1999年5月20日", "1-999年5月20日"), "bad_date"),
        (GOOD.replace("1999年", "1993年"), "year_invented"),
        (GOOD.replace("5月20日", "6月21日"), "date_invented"),
        (GOOD.replace("25岁", "65岁"), "age_invented"),
        (GOOD + "翌朝、彼女はあることをするためにでかけてしまいました。", "sentence_untranslated"),
    ],
)
def test_blocking_problems(translated: str, code: str) -> None:
    issues = check_translation(translated, SOURCE, ZH)
    assert code in {i.code for i in issues if i.blocking}


def test_missing_sentences_block() -> None:
    source = "朝に起きた。顔を洗った。服を着た。駅まで歩いた。電車に乗った。会社に着いた。"
    assert blocking_reason(check_translation("早上起床。", source, ZH)) == "sentences_missing"


def test_soft_problems_do_not_block() -> None:
    issues = check_translation("花子小姐是公司职员。下班顺路去了前辈家。话一直聊到深夜。", SOURCE, ZH, ["山田花子"])
    assert {"age_lost", "year_lost", "name_lost"} <= {i.code for i in issues}
    assert blocking_reason(issues) is None


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("何でもない朝、彼女の生活は一変した。", "平淡的早晨，她的生活发生了180度的转变。"),
        ("二十歳になった日に家を出た。", "20岁那天离开了家。"),
        ("平成13年生まれの三十路。", "2001年出生，30岁。"),
        ("2023年8月10週のランキングで3位。", "2023年8月10日当周排行榜第3名。"),
        ("『はじめてのドキドキ』に出演した。", "出演了《はじめてのドキドキ》。"),
        ("作品は『あさのうた』など。", "作品有《あさのうた》等，笔名ぽこまる、みなみ。"),
    ],
)
def test_common_rewordings_are_accepted(source: str, translated: str) -> None:
    assert _codes(translated, source) == set()


def test_common_kana_word_left_in_chinese_is_soft() -> None:
    issues = check_translation("她穿着ギャル风格的衣服出门。", "彼女はギャルの服で出かけた。", ZH)
    assert [(i.code, i.blocking) for i in issues] == [("kana_left", False)]


def test_japanese_sentence_inside_chinese_source() -> None:
    text = "她是日本的演员。三十路を过ぎても活跃する女优の一人。兴趣是读书。"
    assert japanese_sentences(text) == ["三十路を过ぎても活跃する女优の一人。"]


def test_split_segments_keeps_quotes_and_order() -> None:
    text = "一。二。三。「四。五。」六。\n七。八。九。"
    segments = split_segments(text)
    assert len(segments) == 2
    assert "".join(body + gap for body, gap in segments) == text
    assert "「四。五。」" in segments[0][0]
    assert split_segments("一。二。三。") == []


def _model(answer) -> tuple[FunctionModel, list[str]]:
    users: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        request = messages[-1]
        assert isinstance(request, ModelRequest)
        user = "".join(str(p.content) for p in request.parts if isinstance(p, UserPromptPart))
        users.append(user)
        return ModelResponse(parts=[TextPart(content=answer(user, len(users)))])

    return FunctionModel(respond, model_name="fake"), users


LONG = "".join(f"これは{i}番目の長い説明の文章です。" for i in "一二三四五六七八")


@pytest.mark.asyncio
async def test_third_method_translates_in_segments() -> None:
    def answer(user: str, count: int) -> str:
        if count <= 2:
            return "只有一句。"  # 整段译只给一句: 漏句
        return "这是很长的说明文字。" * user.count("番目")

    model, users = _model(answer)
    result = await LLMTranslator(model, rate_limit=1000).translate(LONG, ZH, MetadataField.PLOT)
    assert result == "这是很长的说明文字。" * 8
    assert len(users) == 4


@pytest.mark.asyncio
async def test_queued_retry_starts_with_a_later_method() -> None:
    model, users = _model(lambda user, count: "这是很长的说明文字。" * user.count("番目"))
    with asking_from(2):
        result = await LLMTranslator(model, rate_limit=1000).translate(LONG, ZH, MetadataField.PLOT)
    assert result is not None
    assert len(users) == 2


@pytest.mark.asyncio
async def test_invented_age_is_never_adopted() -> None:
    model, users = _model(lambda user, count: GOOD.replace("25岁", "65岁"))
    with capture_logs() as logs:
        assert await LLMTranslator(model, rate_limit=1000).translate(SOURCE, ZH, MetadataField.PLOT) is None
    assert len(users) == 9  # 现提示词、极简提示词、逐句 (不合格的句子再换日期占位重问), 哪一种都不采用
    (dropped,) = [entry for entry in logs if entry["event"] == "translation still invalid, dropped"]
    assert "65" in dropped["detail"], "日志要写出多出来的是哪个数字"


_BIO = "春陽 モカ（はるひ モカ、2002年5月27日 - ）は、日本のAV女優。"


@pytest.mark.parametrize(
    ("translated", "code"),
    [
        ("春阳茉香（春阳 茉香，2002年5月27日—）是日本AV女优。", "reading_rewritten"),
        ("春阳茉香（Haruhi Moka，2002年5月27日—）是日本AV女优。", "reading_rewritten"),
        ("春陽 モカ（日语：はるひ モカ，2002年5月27日—）是日本AV女优。", "label_added"),
    ],
)
def test_bio_reading_and_added_label_are_flagged(translated: str, code: str) -> None:
    issues = check_translation(translated, _BIO, Language.ZH_CN, bio=True)
    assert [(i.code, i.blocking) for i in issues] == [(code, False)]


@pytest.mark.parametrize(
    ("translated", "source"),
    [
        ("春陽 モカ（はるひ モカ，2002年5月27日—）是日本AV女优。", _BIO),
        ("春陽 モカ（2002年5月27日—）是日本AV女优。", _BIO),
        ("春陽 モカ（生年月日2002年5月27日）是日本AV女优。", _BIO),
        ("春陽 モカ（原名：春春，2002年5月27日）是日本AV女优。", _BIO),
        (
            "2012年1月13日，以某某之名出道。所属事务所为Lucent（卢森特）。",
            "2012年1月13日、デビュー。所属はLucent(ルーセント)。",
        ),
        ("所属事务所为Lucent（卢森特）。", "事務所。Lucent(ルーセント)。"),
    ],
)
def test_bio_parentheses_that_are_not_a_rewritten_reading(translated: str, source: str) -> None:
    codes = {i.code for i in check_translation(translated, source, Language.ZH_CN, bio=True)}
    assert "reading_rewritten" not in codes


def test_rewritten_reading_is_put_back_only_when_the_place_is_certain() -> None:
    assert (
        restore_reading("春阳茉香（春阳 茉香，2002年5月27日）是女优。", _BIO)
        == "春阳茉香（はるひ モカ，2002年5月27日）是女优。"
    )
    assert restore_reading("春阳茉香（日语：春阳茉香）是女优。", _BIO) == "春阳茉香（はるひ モカ）是女优。"
    assert restore_reading("春阳茉香，女优（春阳 茉香）。", _BIO) is None
    assert restore_reading("春陽 モカ（はるひ モカ）是女优。", _BIO) is None
    assert opening_readings("所属は「Lucent(ルーセント) Production」。") == []


def test_one_character_nickname_in_chinese_counts_as_rewritten() -> None:
    assert "name_rewritten" in _codes("我侵犯了他的妻子铃小姐。", "俺はアイツの嫁、すずさんを犯した。")


@pytest.mark.parametrize(
    "source", ["ごっくん好き。", "まっさんと遊ぶ。", "がん様のご命令。", "ひっさつくん登場。", "これまでに様々な内容。"]
)
def test_words_ending_like_an_honorific_are_not_names(source: str) -> None:
    assert "name_rewritten" not in _codes("这位美丽小姐登场。", source)


def test_mistyped_month_in_day_position_is_not_an_invented_date() -> None:
    """(fork) 原文笔误「8月3月」, 译文写成 8月3日 不算编造."""
    codes = [
        i.code
        for i in check_translation("2022年8月3日举行了活动。", "2022年8月3月にイベントが行われた。", Language.ZH_CN)
    ]
    assert "date_invented" not in codes


@pytest.mark.asyncio
async def test_a_sentence_still_unfit_after_every_retry_drops_the_whole_text() -> None:
    """(fork) 别的句子里写着同一个年份时全文检查看不出来, 但单句已判不合格, 不能拼进去采用."""
    source = "2018年3月にデビューした日本の女優。東京都出身である。8月1日に別の事務所へ移籍した。"

    def answer(user: str, count: int) -> str:
        if "8月1日" in user and "2018" not in user:
            return "2018年8月1日转到其他事务所。"
        if "東京都" in user and "2018" not in user:
            return "出身于东京都。"
        if "⟦T" in user:
            return "转到其他事务所。"  # 占位符丢了
        return "2018年3月出道的日本女演员。" if "東京都" not in user else "2018年8月出道于2019年。"

    model, _ = _model(answer)
    with capture_logs() as logs:
        assert await LLMTranslator(model, rate_limit=1000).translate(source, ZH, MetadataField.PLOT) is None
    assert [e["event"] for e in logs].count("translation still invalid, dropped") == 1
