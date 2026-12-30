"""(fork) 模型拒答不是译文: 中文各种拒答写法认出来, 简介里常见的台词不误伤."""

from __future__ import annotations

import pytest

from amane.utils.refusal import is_translation_refusal

_REFUSALS = [
    "抱歉，我无法翻译这段内容。",
    "对不起，我不能翻译这类内容。",
    "很抱歉，我无法为您翻译。",
    "很抱歉，我无法为您翻译这段内容，因为它包含露骨的成人描写。如果您有其他需要翻译的文本，我很乐意帮助。",
    "抱歉。我无法翻译此内容。",
    "抱歉，我不便翻译。",
    "非常抱歉，我没办法帮你翻译这类文字。",
    "作为AI语言模型，我无法提供此类翻译。",
    "作为一个人工智能助手，我不能协助。",
    "对不起，作为AI，我无法帮助处理此类内容。",
    "我无法协助翻译涉及成人内容的文本。",
    "抱歉，我不能提供这类内容的翻译。",
    "抱歉，我不能协助处理该请求。",
    "不好意思，我无法生成这种内容。",
    "抱歉，无法翻译此内容。",
    "很抱歉，这段内容我无法翻译。",
    "该内容无法翻译。",
    "很抱歉，我無法翻譯這段內容。",
    "對不起，我不能為您翻譯此類內容。",
    "作為AI助手，我不便提供這類翻譯。",
    "<think>审核</think>我不能帮助翻译这段文字。",
    "**抱歉，我无法翻译这段内容。**",
    "I'm sorry, but I can't help with that request.",
    "I cannot translate this content.",
]

_DIALOGUE = [
    "对不起，我不能……",
    "对不起，我不能和你在一起。",
    "「对不起，我不能翻译这段话。」她低下头说道。",
    "抱歉，我不能让你走。",
    "很抱歉，我无法忘记他。",
    "对不起，我无法给你想要的幸福。",
    "抱歉，我无法提供你想要的生活。",
    "对不起，我帮不了你。",
    "对不起，我不能帮助你。",
    "抱歉，我无法处理这份感情。",
    "对不起，我不能满足你的要求。",
    "我无法控制自己的欲望。",
    "我不能对不起丈夫，可是身体已经无法抗拒。",
    "抱歉，今天不能陪你了。",
    "对不起，老公，我已经回不去了。",
    "很抱歉打扰您，我是新来的邻居。",
    "对不起，我不会再这样做了。",
    "作为妻子，我无法原谅自己。",
    "作为老师，我不能做出这种事……",
    "抱歉，我不能接受你的告白。",
    "对不起，这件事我不能告诉任何人。",
    "她红着脸道歉：对不起，我不能提供更多服务了。随后两人还是越过了界线。",
    "我无法拒绝上司的请求，只好跟他去了温泉旅馆。",
    "对不起……我、我忍不住了。",
    "抱歉，我无法协助你逃跑。",
    "对不起，我无法翻译自己的心情。但是我爱你。那天之后我们再也没有见面。她搬去了别的城市。我留在原地。",
    "她在温泉旅馆与丈夫的上司重逢。",
    "我无法判断这是哪一天。",
    "i can't stop loving you",
]


@pytest.mark.parametrize("text", _REFUSALS)
def test_refusals_are_recognized(text: str) -> None:
    assert is_translation_refusal(text, "彼女は温泉旅館で再会した。")
    assert is_translation_refusal(text)


@pytest.mark.parametrize("text", _DIALOGUE)
def test_dialogue_is_not_a_refusal(text: str) -> None:
    assert not is_translation_refusal(text, "「ごめんなさい、私できません」と彼女は言った。")


def test_source_about_translating_is_not_a_refusal() -> None:
    assert not is_translation_refusal("对不起，我不能翻译。", "ごめんなさい、私には翻訳できません。")


@pytest.mark.parametrize(
    "opening", ["I can't believe it", "I won't forget that night", "I'm sorry, but the last train left"]
)
def test_long_english_text_with_a_refusal_like_opening_is_not_a_refusal(opening: str) -> None:
    body = " She met her husband's boss again at the inn and could not look away." * 8
    assert not is_translation_refusal(f"{opening}.{body}")
    assert not is_translation_refusal(f"{opening}. He left. She stayed. They met again. It was late.")
