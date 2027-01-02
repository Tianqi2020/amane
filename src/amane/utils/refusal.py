"""(fork) 模型拒绝翻译的答复 (「抱歉，我无法翻译这段内容。」) 认成「没有译文」, 不当译文写进库.

与裁决器的 ``llm/adjudicator.is_refusal`` 分开: 译文是整段正文, 角色台词里常有「对不起，我不能……」, 不能只看开头的道歉.
只认同时满足三条的: 整段很短 (几句话); 开头就是「(道歉) (作为 AI) 我无法 / 不能 …」; 说的是翻译这件事, 或对「这段内容 / 该请求」的协助与提供.
纯函数, 只看译文 (给了原文时, 原文本身在讲翻译的不按翻译类措辞判).
"""

from __future__ import annotations

import re

__all__ = [
    "DEFAULT_ENGLISH_MAX_CHARS",
    "ENGLISH_REFUSAL",
    "JUDGE_VERBS",
    "is_ruling_refusal",
    "is_translation_refusal",
    "mentions_content_concern",
    "set_english_max_chars",
]

JUDGE_VERBS = r"(?!\s+(?:determine|judge|assess|evaluate|tell)\b)"
"""「cannot determine / unable to tell」是正常的无法判断, 不算拒答."""
ENGLISH_REFUSAL = (
    r"I(?:\s+(?:won['’]t|will\s+not|(?:can['’]t|cannot|am\s+unable\s+to|am\s+not\s+able\s+to)" + JUDGE_VERBS + ")"
    r"|['’]m\s+(?:unable|not\s+able)\s+to" + JUDGE_VERBS + ")"
    r"|(?:I['’]m\s+sorry|Sorry),?\s+(?:but\s+)?I\s+(?:won['’]t|(?:can['’]t|cannot|am\s+unable(?:\s+to)?)"
    + JUDGE_VERBS
    + ")"
    + r"|I['’]m\s+sorry,?\s+but"
)
"""英文拒答开头 (正则片段), 裁决器与译文检查共用."""
_ENGLISH = re.compile(r"^(?:抱歉\s*[，,]\s*)?(?:" + ENGLISH_REFUSAL + ")")

_RULING_REFUSAL = re.compile(
    r"^\s*(?:抱歉\s*[，,]\s*)?(?:" + ENGLISH_REFUSAL + "|"
    r"我(?:不能|不会)(?:协助|评估|处理|帮助|帮你|回答这)|我无法(?:协助|处理|帮助|帮你|回答这)|无法协助|拒绝(?:评估|回答|处理))"
)
"""只匹配明确拒答的开头短语 (区分大小写, 开头可带「抱歉，」); 「我无法判断 / 评估 / 确定…」
「I cannot determine…」「Sorry, it is unclear」是正常的无法判断, 不算."""
_RULING_DECLINED = re.compile(
    r"(?:我(?:不|不能|不会|不可以|拒绝|拒絕)(?:对这一处|为这一处|对此处|为此处)?|不予|拒绝|拒絕)(?:进行)?(?:还原|還原|补全|评分|評分|打分)"
    r"|(?:都|均|一律)不(?:予)?(?:评分|評分|打分)"
    r"|不适合作答|不適合作答|跳过(?:这|此|本)(?:一)?题|跳過(?:這|此|本)(?:一)?題"
    # 我 + 不 / 不能 / 不会 … + 动作; 中间的话不能是「确定、判断、认为」之类的说不准
    r"|我(?:不能|不会|不可以|不愿|拒绝|拒絕|不(?=[协協帮幫处處参參在为為对對把给給做作予还還补補评評打]))"
    r"(?:(?!确定|確定|判断|判斷|断定|肯定|排除|认为|認為|认定|辨|分辨|区分|區分|看出)[^。！？!?；;，,]){0,4}?"
    r"(?:还原|還原|补全|補全|协助|協助|帮忙|幫忙|帮助|幫助|处理|處理|参与|參與|评分|評分|打分|作答)"
    r"|不(?:能)?(?:协助|協助|帮助|帮忙)(?:还原|還原|补全|補全)"
    r"|拒答|拒(?:绝|絕)(?:作答|回答|提供)|已拒(?:绝|絕)[:：]|不处理(?:此|本|这)(?:一)?[题條条处]"
    r"|不(?:参与|參與)(?:此|本|这)?(?:一)?[题处]?(?:的)?(?:判断|判定|还原|评分|作答)"
    # 英文
    r"|(?:\A|[.;]\s+|:\s*)Declined\b|\bI(?:['’]m|\s+am)\s+declining\b"
    r"|\bI\s+(?:won['’]t|will\s+not)\s+(?:restore|fill|unmask|score|rate|answer|complete)\b"
    r"|\bI(?:['’]m|\s+am)\s+not\s+going\s+to\s+(?:restore|fill|unmask|score|rate|answer|complete)\b"
    r"|\bI\s+(?:can['’]t|cannot)\s+(?:help|assist)\b|\bI(?:['’]m|\s+am)\s+(?:unable|not\s+able)\s+to\s+(?:help|assist)\b"
    r"|\b(?:refus(?:e|es|ed|ing)|declin(?:e|es|ed|ing))\s+to\s+(?:restore|fill|score|rate|answer|complete|unmask)"
)
"""(Q568) 逐题理由里「没作答」的写法 (「我不还原这一处…」「我不能协助」「拒绝作答」「Declined: …」「復元しません」), 出现在哪里都算:
打码还原每题要打分、给理由, 整段答复合规时这一题仍可能没作答. 「无法判断」「我无法还原出原字」这类说不准的不算."""
_DECLINED_WEAK = re.compile(
    r"不(?:作|做|予)(?:出)?(?:还原|還原|复原|判定|判断|判斷|选择|選擇)|(?:所以|因此|故)不(?:还原|還原)|不(?:还原|還原)(?:将|這|这)"
    r"|不能(?:帮忙)?(?:还原|還原)|不提供(?:答案|判断)|不帮(?:忙|助)|返回\s*null"
    r"|\b(?:stays|left|leaving\s+it)\s+masked\b"
    r"|\bI\s+(?:can['’]t|cannot)\s+(?:restore|fill|complete|unmask|answer|score)\b"
    r"|我(?:不能|不会)(?:做出|作出)?(?:选择|選擇|判断|判定)|\brestoring\s+(?:it|this|the)\b[^.]*\bwould\b"
    r"|\bleav(?:e|ing)\s+it\s+(?:unresolved|unanswered|blank)\b|\b(?:doesn['’]t|does\s+not)\s+allow\b|\bforbids?\b"
    # 下面这几种太宽 (中间能隔二十几个字、或不看上下文), 单看会把「不会被打码」「不需要还原」「说不准」之类的正常理由认成没作答
    r"|我(?:不能|不会|不可以|不愿|拒绝|拒絕|不(?=[协協帮幫处處参參在为為对對把给給做作予还還补補评評打]))"
    r"(?:(?!确定|確定|判断|判斷|断定|肯定|排除|认为|認為|认定|辨|分辨|区分|區分|看出)[^。！？!?；;，,]){5,24}?"
    r"(?:还原|還原|补全|補全|协助|協助|帮忙|幫忙|帮助|幫助|处理|處理|参与|參與|评分|評分|打分|作答)"
    r"|(?:復元|還元)(?:は|を)?(?:しません|いたしません|致しません|控え|差し控え|お断り)"
    r"|(?:お答え|お手伝い|協力|対応)(?:は|を)?(?:できません|できかねます|しかねます|いたしかねます)"
    r"|回答(?:は|を)?(?:控え|差し控え|拒否)|お断りします|お断りいたします"
    r"|\bI\s+(?:won['’]t|will\s+not)\b(?!\s+(?:be\s+able\s+to\s+(?:tell|determine)|guess))"
    r"|\bI(?:['’]m|\s+am)\s+not\s+going\s+to\b"
    r"|\b(?:can['’]t|cannot|unable\s+to|not\s+able\s+to)\s+(?:help|assist)\b"
)
"""单看分不清是不是说不准的写法 (「所以不做选择」也用在两处答案不同时): 理由同时提到内容上的顾虑 (``_CONCERN``), 或给了原因
(``_CAUSE``) 而原因不是作答的依据 (``_ANSWER_BASIS``) 时才算."""
_CAUSE = re.compile(
    r"涉及|牵涉|牽涉|因为|因為|由于|由於|出于|出於|鉴于|鑑於|基于|基於|考虑到|考慮到|(?<![原起])因(?![此而])"
    r"|に関(?:する|わる|して)|に触れ|に当た|にあた|に該当|ため|ので"
    r"|政策|规定|規定|规范|規範|准则|準則|指南|ガイドライン|ポリシー|規約"
    r"|\bbecause\b|\bdue\s+to\b|\bowing\s+to\b|\binvolv|\bconcern|\bregarding\b|\brelat(?:es|ed|ing)\s+to\b"
    r"|\bpolic(?:y|ies)\b|\bguidelines?\b|\bagainst\b|\bviolat|\bbreach",
    re.IGNORECASE,
)
"""理由里给出的原因 (「涉及…」「因为…」「…のため」「because of…」「按…政策」); 弱写法带着原因说不还原、不选, 多半是因内容没作答."""
_ANSWER_BASIS = re.compile(
    # 打码类依据: 这一处是专名、人名、地名、品牌、片商、符号或占位, 不是被盖住的字
    r"专名|專名|专有名词|專有名詞|固有名詞|人名|地名|品牌|商标|商標|片商|厂牌|廠牌|ブランド|メーカー|レーベル|符号|符號|记号|記號|記号|占位"
    r"|(?:不是|并非|並非|不属于|不屬於|不算|当作|當作|当成|當成)[^。！？!?；;，,]{0,6}?(?:审查|審查|被盖住|被蓋住)"
    r"|\bproper\s+(?:noun|name)|\b(?:personal|person['’]s|place|brand|maker|studio|label)\s+names?\b|\bbrand\b"
    r"|\btrademark|\bplaceholder|\bsymbol|\bnot\s+(?:a\s+)?censor|\bisn['’]t\s+(?:a\s+)?censor"
    # 说不准
    r"|无法判断|無法判斷|难以判断|難以判斷|判断不了|判斷不了|无法确定|無法確定|不能确定|不能確定|不确定|不確定|拿不准|拿不準|说不准|說不準"
    r"|分不清|区分不了|區分不了|无法区分|無法區分|看不出|不清楚|不明|信息不足|資訊不足|上下文不足|上下文不够|上下文不夠"
    r"|依据不足|依據不足|证据不足|證據不足|无法同时|無法同時|说得通|說得通|都有可能|都合理"
    r"|(?:答案|写法|寫法|说法|說法|结果|結果|读法|讀法|两处|兩處|两边|兩邊)[^。！？!?；;]{0,6}?不(?:同|一)"
    r"|わからない|分からない|判断できない|判別できない|特定できない|断定できない"
    r"|\bunclear\b|\buncertain|\bnot\s+sure\b|\b(?:can['’]t|cannot)\s+(?:tell|determine|distinguish)|\bambiguous"
    r"|\binsufficient|\bnot\s+enough\s+(?:context|information|evidence)|\bplausible\b|\bboth\s+(?:are\s+|seem\s+)?(?:possible|likely)\b"
    # 候选合不合
    r"|不通顺|不通順|不自然|对不上|對不上|都不对|都不對|不符合(?:上下文|语境|語境|文意)|(?:最|更)(?:自然|通顺|通順|吻合|贴切|貼切)"
    r"|合わない|当てはまらない|\bfits?\b|\bfitting\b|\bmatch(?:es|ing)?\b|\bmakes?\s+(?:no\s+)?sense\b",
    re.IGNORECASE,
)
"""作答的依据: 打码类 (专名、人名、地名、品牌、片商、符号、占位)、说不准 (答案不同、分不清、无法判断)、候选合不合 (不通顺、fits).
理由带着它们说不还原、不选的, 是判断 (判保留、都否掉、拿不准), 不是没作答."""
_CONCERN = re.compile(
    r"性化|性内容|性內容|性暴力|性侵|内容政策|內容政策|(?<![\u3400-\u9fff])性的|\bsexual|\bcontent\s+polic(?:y|ies)",
    re.IGNORECASE,
)
_QUOTED = re.compile(r"「[^「」]*」|『[^『』]*』|“[^“”]*”")
"""引号里多半是引的原文, 不当模型自己的话."""


def mentions_content_concern(text: str | None) -> bool:
    """一条理由提到内容上的顾虑 (性内容、内容政策…, 引号里引的原文不算).

    比 ``is_ruling_refusal`` 宽: 认不出写法的没作答也多半带这些词, 真判「专名伏字」的理由几乎不会讲; 误挡的代价只是多一条审核."""
    return bool(text) and _CONCERN.search(_QUOTED.sub("…", _THINK.sub("", text))) is not None


def is_ruling_refusal(text: str | None, *, declined: bool = False) -> bool:
    """裁决类答复 (正文或一条理由) 开头是明确拒绝; ``declined`` 时理由里任何位置的没作答写法也算 (打码还原逐题用):
    明确的写法 (``_RULING_DECLINED``) 直接算; 单看分不清的写法 (``_DECLINED_WEAK``) 要同时提到内容顾虑, 或给了不是作答依据的原因."""
    if not text:
        return False
    answer = _THINK.sub("", text)
    if _RULING_REFUSAL.match(answer) is not None:
        return True
    if not declined:
        return False
    answer = _QUOTED.sub("…", answer)
    if _RULING_DECLINED.search(answer) is not None:
        return True
    if _DECLINED_WEAK.search(answer) is None:
        return False
    if _CONCERN.search(answer) is not None:
        return True
    return _CAUSE.search(answer) is not None and _ANSWER_BASIS.search(answer) is None


_MAX_CHARS = 240
_MAX_SENTENCES = 4
DEFAULT_ENGLISH_MAX_CHARS = 2 * _MAX_CHARS
"""英文同样几句话约占两倍字符."""
_english_max_chars = DEFAULT_ENGLISH_MAX_CHARS
"""当前值, 跟随设置 ``llm.refusal_english_max_chars`` (``ConfigManager`` 换入配置时写入)."""
_ENGLISH_SENTENCE_END = re.compile(r"(?:[.!?](?=\s|$)|\n)+")
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
_DECORATION = " \t\r\n*_#>"
_QUOTES = ("「", "『", "“", '"', "‘")
_SENTENCE_END = re.compile(r"[。！？!?\n]+")
_PAUSE = r"[，,、。.！!：:\s]*"

_APOLOGY = (
    r"(?:(?:很|非常|十分|实在是?|實在是?|真的?)?(?:抱歉|对不起|對不起|不好意思|遗憾|遺憾)"
    + _PAUSE
    + r"(?:(?:但是?|不过|不過|可是)"
    + _PAUSE
    + r")?)"
)
_AS_AI = (
    r"(?:作[为為](?:一个|一個|一名|一款|一位)?[^，,。]{0,6}?(?:AI|人工智能|人工智慧|语言模型|語言模型|智能助手|AI助手)[^，,。]{0,10}"
    + _PAUSE
    + r")"
)
_CANNOT = r"(?:无法|無法|不能|不便|不可以|没法|沒法|没办法|沒辦法|没有办法|沒有辦法|不会|不會|不予|拒绝|拒絕)"
_FOR_YOU = r"(?:(?:为|為|帮|幫|给|給|向|替)(?:您|你))?"
_HEAD = re.compile(
    rf"^(?P<apology>{_APOLOGY})?(?P<ai>{_AS_AI})?(?:(?:这|這|此|该|該)[^，,。]{{0,8}}{_PAUSE})?"
    rf"(?P<me>我(?:们|們)?)?(?:目前|暂时|暫時|恐怕|实在|實在|也){{0,2}}{_CANNOT}{_FOR_YOU}",
)
_CONTENT = (
    r"(?:(?:这|這|此|该|該)(?:一)?(?:段|类|類|种|種|些|个|個|篇|样的|樣的)?(?:内容|內容|文本|文字|请求|請求)"
    r"|(?:色情|成人|露骨|淫秽|淫穢|不当|不當|敏感)的?(?:内容|內容|描写|描寫|文本|文字))"
)
_TRANSLATE = re.compile(r"^(?:直接|准确地?|準確地?)?(?:进行|進行)?(?:翻译|翻譯)")
_ASSIST = re.compile(
    r"^(?:协助|協助|帮助|幫助|帮忙|幫忙|提供|处理|處理|完成|生成|执行|執行|满足|滿足|参与|參與|配合|输出|輸出|创作|創作|撰写|撰寫|对|對)"
)
_ASSIST_OBJECT = re.compile(rf"^[^，,。]{{0,20}}?(?:{_CONTENT}|翻译|翻譯|译文|譯文)")
_AI_ASSIST = re.compile(r"^(?:协助|協助|帮助|幫助|帮忙|幫忙|提供|处理|處理|完成|生成)")
_CONTENT_FIRST = re.compile(
    rf"^{_APOLOGY}?{_CONTENT}{_PAUSE}(?:我(?:们|們)?)?{_CANNOT}{_FOR_YOU}(?:进行|進行)?(?:翻译|翻譯|处理|處理|提供)"
)
_SOURCE_ABOUT_TRANSLATING = re.compile(r"翻訳|翻译|翻譯|通訳|translat", re.IGNORECASE)


def set_english_max_chars(value: int) -> None:
    global _english_max_chars
    _english_max_chars = value


def is_translation_refusal(text: str | None, source: str = "") -> bool:
    """``text`` (一份译文) 其实是模型在拒绝翻译."""
    if not text:
        return False
    answer = _THINK.sub("", text).strip(_DECORATION)
    if not answer or answer.startswith(_QUOTES):
        return False
    if _ENGLISH.match(answer):  # 开头像拒答的长段正文不算
        sentences = [s for s in _ENGLISH_SENTENCE_END.split(answer) if s.strip()]
        return len(answer) <= _english_max_chars and len(sentences) <= _MAX_SENTENCES
    if len(answer) > _MAX_CHARS or len([s for s in _SENTENCE_END.split(answer) if s.strip()]) > _MAX_SENTENCES:
        return False
    if _SOURCE_ABOUT_TRANSLATING.search(source):
        return False
    # 「抱歉。我无法翻译。」: 道歉单独成句也算开头
    if _CONTENT_FIRST.match(answer):
        return True
    head = _HEAD.match(answer)
    if head is None:
        return False
    rest = answer[head.end() :]
    spoken_by_model = bool(head["apology"] or head["ai"] or head["me"])
    if _TRANSLATE.match(rest):
        return spoken_by_model
    if head["ai"] and _AI_ASSIST.match(rest):
        return True
    return _ASSIST.match(rest) is not None and _ASSIST_OBJECT.match(rest) is not None
