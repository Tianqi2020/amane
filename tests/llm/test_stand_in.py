"""(fork) 送 sakura 的人名替身: 换上去、换回来、同一个人的整名与单独写的名, 以及固定译错的词."""

from collections.abc import Sequence

import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, SystemPromptPart, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.enums import Language, MetadataField
from amane.llm.plot_words import listed_makers, maker_names, plain_words
from amane.llm.stand_in import Role, assign_roles, dress, playing
from amane.llm.term_guard import PLACEHOLDER_NOTE, glossary_note, protect
from amane.llm.translator import LLMTranslator
from amane.utils import zhconv

TEXT = "経営している⟦T1⟧。⟦T2⟧の動画を目にした⟦T3⟧。"
ROLES = (Role(0, False), Role(0, True), Role(2, True))


def test_a_person_keeps_one_name_and_goes_back_to_the_placeholder() -> None:
    dressed = dress(TEXT, ROLES)
    full, given, other = "白石奈津子", "奈津子", "佐知子"
    assert dressed.text == f"経営している{full}。{given}の動画を目にした{other}。"
    assert dressed.undress(f"{full}。{other}看到了{given}的视频。") == "⟦T1⟧。⟦T3⟧看到了⟦T2⟧的视频。"
    assert dressed.undress("白石小姐") == "⟦T1⟧小姐"  # 整名只剩姓
    assert dress("⟦T1⟧。", ROLES).undress("奈津子。") == "⟦T1⟧。"  # 整名只剩名


@pytest.mark.parametrize(
    ("text", "turn", "expected"),
    [
        ("⟦T1⟧。", 0, "奈津子。"),
        ("⟦T1⟧。", 1, "佐知子。"),
        ("⟦T1⟧。", 3, "由希子。"),
        ("佐知子と⟦T1⟧。", 1, "佐知子と美奈子。"),  # 撞上原文的先去掉再轮
        ("⟦T1⟧。", 26, "奈津子。"),  # 轮完一圈从头来
        ("⟦T1⟧。", 27, "佐知子。"),
    ],
)
def test_asking_again_uses_another_name(text: str, turn: int, expected: str) -> None:
    dressed = dress(text, (Role(0, True),), turn)
    assert dressed.text == expected
    assert dressed.undress(expected) == text


def test_each_way_of_spacing_the_same_name_goes_back_to_itself() -> None:
    roles = assign_roles(("咲坂 花恋", "咲坂花恋"), ("咲坂花恋",))
    dressed = dress("⟦T1⟧。⟦T2⟧は⟦T2⟧。", roles)
    assert dressed.text == "白石 奈津子。白石奈津子は白石奈津子。"
    assert dressed.undress("白石奈津子。白石奈津子是奈津子。") == "⟦T1⟧。⟦T2⟧是⟦T2⟧。"  # 模型去掉了空格: 依次还原
    assert dressed.undress("白石 奈津子。她是奈津子。") == "⟦T1⟧。她是⟦T2⟧。"  # 次数不同: 只剩名的归用得最多的写法
    single = dress("⟦T1⟧。", assign_roles(("咲坂花恋",), ("咲坂花恋",)))
    assert single.undress("白石 奈津子。") == "⟦T1⟧。"  # 模型自己加了空格


@pytest.mark.parametrize(
    ("translated", "expected"),
    [
        ("白石奈津子（Kamishiro Natsuko）是演员。", "⟦T1⟧是演员。"),
        ("白石奈津子（日语：あい，英语：Shiraishi Natsuko）是演员。", "⟦T1⟧（日语：あい）是演员。"),
        ("白石奈津子（Natsuko，1995年 - ）是演员。", "⟦T1⟧（1995年 - ）是演员。"),
        ("白石奈津子（Prestige，专属）。", "⟦T1⟧（Prestige，专属）。"),
    ],
)
def test_romaji_of_a_stand_in_does_not_stay_in_the_translation(translated: str, expected: str) -> None:
    assert dress("⟦T1⟧は女優。", (Role(0, False),)).undress(translated) == expected


@pytest.mark.parametrize(
    ("text", "roles", "expected"),
    [
        ("奈津子と⟦T1⟧。", (Role(0, True),), "奈津子と佐知子。"),  # 不与原文撞字
        ("NATSUKOと⟦T1⟧。", (Role(0, True),), "NATSUKOと佐知子。"),
        ("⟦T1⟧監督。", (Role(0, False, man=True),), "白石拓也監督。"),
        ("⟦T1⟧たんと⟦T1⟧チャン。", (Role(0, True),), "奈津子ちゃんと奈津子ちゃん。"),
        ("⟦T1⟧と⟦T9⟧。", (Role(0, True),), "奈津子と⟦T9⟧。"),  # 不是本次的编号
        ("⟦T1⟧（いとう なお）は女優。⟦T1⟧。", (Role(0, True),), "⟦T1⟧（いとう なお）は女優。奈津子。"),  # 只写了读音
        ("⟦T1⟧（いとう なお、1995年 - ）。", (Role(0, True),), "奈津子（いとう なお、1995年 - ）。"),
        ("⟦T1⟧。", (), "⟦T1⟧。"),
        ("名前なし。", ROLES, "名前なし。"),
    ],
)
def test_dress(text: str, roles: Sequence[Role], expected: str) -> None:
    assert dress(text, roles).text == expected


def test_names_left_over_when_the_pool_runs_out_stay_as_placeholders() -> None:
    text = "、".join(f"⟦T{i}⟧" for i in range(1, 60))
    dressed = dress(text, [Role(i, True) for i in range(59)])
    assert "⟦T59⟧" in dressed.text and "⟦T1⟧" not in dressed.text
    assert dressed.undress(dressed.text) == text


def test_stand_ins_are_written_the_same_in_every_variant() -> None:
    text = "、".join(f"⟦T{i}⟧" for i in range(1, 60))
    for man in (False, True):
        names = dress(text, [Role(i, False, man=man) for i in range(59)]).owners
        assert names and all(zhconv.convert(n, locale) == n for n in names for locale in zhconv.LOCALES)


@pytest.mark.parametrize(
    ("terms", "known", "men", "expected"),
    [
        (("夢実かなえ", "かなえ"), ("夢実かなえ", "かなえ"), (), (Role(0, False), Role(0, True))),
        (("かなえ", "夢実 かなえ"), ("夢実かなえ",), (), (Role(1, True), Role(1, False, spaced=True))),
        (("さり",), ("香坂紗梨", "こうさかさり"), (), (Role(0, True),)),
        (("ももか",), ("ももか",), (), (Role(0, True),)),  # 只有名的艺名
        (("監督太郎",), ("監督太郎",), ("監督太郎",), (Role(0, False, man=True),)),
        ((), (), (), ()),
    ],
)
def test_assign_roles(
    terms: Sequence[str], known: Sequence[str], men: Sequence[str], expected: tuple[Role, ...]
) -> None:
    assert assign_roles(terms, known, men) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("夫の実家で義父と義母と暮らす。", "夫の実家で夫の父と夫の母と暮らす。"),
        ("嫁と義父と旅行する。", "嫁と義父と旅行する。"),  # 「嫁」是自己的妻子, 看不出是谁的父亲: 不换
        ("一晩中イキ続ける。", "一晩中イキ続ける。"),
        ("駅弁当を買い、リフレッシュする。", "駅弁当を買い、リフレッシュする。"),
        ("緊縛解禁!", "初めての緊縛!"),
        ("姑に急かされる嫁・⟦T1⟧。", "姑に急かされる息子の嫁・⟦T1⟧。"),
        ("姑に急かされる美嫁・⟦T1⟧。", "姑に急かされる美嫁・⟦T1⟧。"),
        ("俺の嫁・⟦T1⟧と姑。", "俺の嫁・⟦T1⟧と姑。"),
        ("可愛い嫁・⟦T1⟧。", "可愛い嫁・⟦T1⟧。"),  # 没写公婆: 可能是自己的妻子
        ("プレステージ専属女優。プレステージプレミアム。", "Prestige専属女優。プレステージプレミアム。"),
        ("全編完全着衣AV", "全編着衣のままAV"),
        ("絶対的下から目線で。上から目線の上司。", "絶対的低姿勢で。上から目線の上司。"),
        ("レイヤー界とコスプレイヤー界隈。", "コスプレ界とコスプレイヤー界隈。"),
        ("", ""),
    ],
)
def test_plain_words(text: str, expected: str) -> None:
    assert plain_words(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("マドンナ専属。マドンナの専属。（マドンナ）", "MADONNA専属。MADONNAの専属。（MADONNA）"),
        ("会社のマドンナ「ミナ」と町のマドンナ。", "会社のマドンナ「ミナ」と町のマドンナ。"),  # 普通词
        ("ムーディーズ、溜池ゴロー、ダスッ！、ディープスから。", "MOODYZ、Tameike Goro、Das、Deep'sから。"),
        ("ダスッ！ザーメン、ダスッ!キメる。", "Dasザーメン、Dasキメる。"),  # 感叹号收了尾, 后面可以直接是片假名
        ("エムズから。エムズビデオとホームズ。", "M'sから。エムズビデオとホームズ。"),
        ("ディープスロートとプレステージプレミアム。", "ディープスロートとプレステージプレミアム。"),  # 更长的词
        ("kawaii*専属、kawaiiから。hawaii、kawaiiiも。", "KAWAII専属、KAWAIIから。hawaii、kawaiiiも。"),
        ("義父と円光。", "義父と円光。"),  # 只管片商名
        ("", ""),
    ],
)
def test_maker_names(text: str, expected: str) -> None:
    assert maker_names(text) == expected


def test_the_reference_list_uses_the_same_maker_spelling_as_the_text() -> None:
    note = glossary_note(["溜池ゴロー", "マドンナ", "隣のマドンナ", "ダスッ！"])
    listed = listed_makers(note)
    assert "厂牌名: Das、MADONNA、Tameike Goro、隣のマドンナ. " in listed
    assert "不要把マドンナ写成玛当劳" in listed  # 说明里的例子不动
    assert listed_makers("") == ""


@pytest.mark.parametrize(("name", "dressed"), [("sakura-14b-v2", True), ("qwen3-14b", False)])
@pytest.mark.asyncio
async def test_only_sakura_gets_stand_ins_and_the_answer_comes_back_in_placeholders(name: str, dressed: bool) -> None:
    sent: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        request = messages[-1]
        assert isinstance(request, ModelRequest)
        user = next(str(p.content) for p in request.parts if isinstance(p, UserPromptPart))
        sent.append(" ".join([*(p.content for p in request.parts if isinstance(p, SystemPromptPart)), user]))
        who = "奈津子" if "奈津子" in user else "⟦T1⟧"
        return ModelResponse(parts=[TextPart(f"为和丈夫的关系冷淡而烦恼的{who}在温泉旅馆度过一夜。")])

    guarded = protect("夫とのすれ違いに悩むあいなは、温泉旅館で一夜を過ごす。", ["あいな"])
    translator = LLMTranslator(FunctionModel(respond, model_name=name), rate_limit=1000.0)
    with playing(assign_roles(guarded.terms, ["あいな"])):
        got = await translator.translate(guarded.text, Language.ZH_CN, MetadataField.PLOT)
    assert got == "为和丈夫的关系冷淡而烦恼的⟦T1⟧在温泉旅馆度过一夜。"
    assert ("奈津子" in sent[0]) is dressed and (PLACEHOLDER_NOTE in sent[0]) is not dressed
