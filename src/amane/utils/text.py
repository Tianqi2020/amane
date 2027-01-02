"""长文本归一: 把上游的 HTML 片段 / 实体 / 异体空白收成纯文本.

调用时机是「聚合输出 + 落库写入」两处, 因此必须幂等 — 实体解码排在标签处理之前,
``&lt;br&gt;`` 与 ``<br>`` 都收成换行, 二次调用不再变化 (代价是实体编码的标签也当标签处理).
唯一例外是上游**双重编码**的实体 (``&amp;amp;``): 每次调用再解一层 — 这正落在它想要的字符上.

段落用空行 (``\\n\\n``) 表示, 单个 ``\\n`` 表示折行: Kodi 逐行折行, Emby / Jellyfin 按
markdown 渲染时只有空行才分段.
"""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata
import zlib
from collections.abc import Sequence
from functools import lru_cache

from .plot_notices import strip_plot_notices

_LINE_BREAK = re.compile(r"(?i)<br\s*/?>")
_BLOCK_END = re.compile(r"(?i)</(?:p|div|li|h[1-6]|tr|td|section|article)\s*>")
# 标签名以字母开头, 避免把 ``5 < 6 > 4`` 这类数学文本当标签忽略.
# (fork) 只认 HTML 的标签名: 片商名写成尖括号的 (「<Das>」) 是正文.
_HTML_TAGS = (
    "a|abbr|acronym|address|area|article|aside|audio|b|base|bdi|bdo|big|blockquote|body|br|button|canvas|caption|center|cite|code|col|"
    "colgroup|data|datalist|dd|del|details|dfn|dialog|div|dl|dt|em|embed|fieldset|figcaption|figure|font|footer|form|h[1-6]|head|header|"
    "hr|html|i|iframe|img|input|ins|kbd|label|legend|li|link|main|map|mark|menu|meta|meter|nav|nobr|noscript|object|ol|optgroup|option|"
    "output|p|param|picture|pre|progress|q|rb|ref|rp|rt|rtc|ruby|s|samp|script|section|select|small|source|span|strike|strong|style|sub|"
    "summary|sup|svg|table|tbody|td|template|textarea|tfoot|th|thead|think|time|title|tr|track|tt|u|ul|var|video|wbr"
)
_TAG = re.compile(rf"</?(?i:{_HTML_TAGS})(?![a-zA-Z0-9-])(?:[\s/][^<>]*?)?/?>")
_UNICODE_SPACES = re.compile("[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]")
_BLANK_RUN = re.compile(r"\n{3,}")
# XML 1.0 非法字符 (C0 除 \t\n\r, C1, 孤立代理, BOM 与非字符).
_ILLEGAL_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\ufeff\ufffe\uffff]")


def strip_illegal_xml_chars(text: str) -> str:
    """去掉无法写进 XML 的字符; 写 NFO 前的兜底 (存量数据可能仍带脏字符)."""
    return _ILLEGAL_XML.sub("", text)


def overview_source_hash(value: str | None) -> str | None:
    """演员简介原文的哈希 (规整后的 SHA-256); 无有效内容为 None. 译文记录按它与原文对应, ``actors.overview_hash`` 存同一个值."""
    text = normalize_long_text(value)
    return hashlib.sha256(text.encode()).hexdigest() if text else None


# 全角写错的数字实体 (「＆#12345;」「&＃x3042；」): 先收成半角写法再解码.
_FULLWIDTH_ENTITY = re.compile(r"[&＆][#＃][0-9０-９xXｘＸa-fA-Fａ-ｆＡ-Ｆ]+[;；]")
_ENTITY_MAX_PASSES = 3


def _halfwidth_entities(value: str) -> str:
    """全角写错的数字实体 (``＆#12345;``) 归成半角写法, 别的字符不动."""
    return _FULLWIDTH_ENTITY.sub(lambda m: unicodedata.normalize("NFKC", m.group(0)), value)


def decode_entities(value: str) -> str:
    """短字段 (标题 / 片商 / 系列 / 导演 / 演员名 / 标签 ...) 的 HTML 实体解码, 幂等: 反复解到不再变化 (双重编码也收掉),
    全角写错的数字实体 (``＆#12345;``) 也认. 不动标签与空白 (那是长文本 ``normalize_long_text`` 的事)."""
    text = value
    for _ in range(_ENTITY_MAX_PASSES):
        fixed = _halfwidth_entities(text)
        decoded = html.unescape(fixed)
        if decoded == text:
            break
        text = decoded
    return text


def has_fullwidth_entity(value: str) -> bool:
    """文本里有全角写错的实体 (``＆#39;`` / ``&＃39;`` / ``&#39；``)."""
    return re.search(r"[＆][#＃]?[0-9A-Za-z０-９]+[;；]|&[＃][0-9A-Za-z０-９]+[;；]|&#[0-9]+；", value) is not None


def has_entity(value: str) -> bool:
    """文本里还有没解码的实体 (``&amp;`` / ``&#39;`` / 全角写错的 ``＆#39;``)."""
    return (
        re.search(r"[&＆](?:[#＃][0-9０-９xXｘＸa-fA-Fａ-ｆＡ-Ｆ]+|[A-Za-z][A-Za-z0-9]{1,31})[;；]", value) is not None
    )


# (fork) 中文维基消歧义模板的报错 (「参数所指定的目标页面不存在…」) 和它列出的候选名 (不带句末标点、逗号顿号括号的短段).
_MISSING_TARGET = re.compile(
    r"^[参參]数?數?所指定的目[标標][页頁]面不存在[^\n]*(?:\n+(?![^\n]*[。！？!?])[^\n，,、（）()]{1,30}(?=\n|\Z))*",
    re.MULTILINE,
)


def has_missing_target_notice(value: str) -> bool:
    return _MISSING_TARGET.search(value) is not None


def normalize_long_text(value: str | None) -> str | None:
    """长文本字段 (简介等) → 纯文本; 无有效内容返回 None."""
    if value is None:
        return None
    text = html.unescape(_halfwidth_entities(value))  # (fork) 全角写错的数字实体归成半角再解码
    text = _LINE_BREAK.sub("\n", text)
    text = _BLOCK_END.sub("\n\n", text)
    text = _TAG.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _UNICODE_SPACES.sub(" ", text)
    text = strip_illegal_xml_chars(text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    text = _MISSING_TARGET.sub("", text)  # (fork)
    return _BLANK_RUN.sub("\n\n", text).strip() or None


# DMM 简介常见的宣传套话: 特集入口 (「特集…はこちら」从特集处删到行尾, 之前的正文保留)、配信方法声明, 以及被一长串 ``-`` 夹住的特典 / キャンペーン通知段.
# 特集必须在行首或标点 / 空白 / 符号之后, 正文里的「この特集はこちら…」不算.
_PROMO_FEATURE = re.compile(
    r"(?:^|(?<=[。！!？?\s▼▽■□◆◇●○★☆]))[▼▽■□◆◇●○★☆※ \t]*特集[^\n]*?はこちら[^\n]*", re.MULTILINE
)
# 旧版 DMM 页面 (及其机翻): 简介末尾「特集 / 特辑」单独成行作标题, 下一行是入口 (「…はこちら！」或只有专题名).
_PROMO_FEATURE_BLOCK = re.compile(r"(?:\A|\n)[▼▽■□◆◇●○★☆※ \t]*特[集辑][ \t]*[:：]?[ \t]*\n[^\n]*\s*\Z")
# 商品 / 法务 / 特典配送的注意书き (不是剧情): 括号整段 (【※…】, 特典配送通知也有不带「※」的) 或「※」起头的一段 (不带括号的删到句号、下一个「※」或行尾, 年龄声明后的英文括注一并),
# 里面有下列固定说法才删; 「※」只是正文里的强调或题材说明 (「※BDSMとは…」「※通常版+15分…」) 不动.
_JA_NOTICE_UNIT = re.compile(
    r"[【\[［][ \t]*※?[^】\]］\n]{1,200}[】\]］]"
    r"|※[^\n。※]{1,200}(?:。|(?=※)|$)(?:[ \t]*[(（][ \t]*All[^)）\n]{0,120}[)）])?",
    re.MULTILINE,
)
_JA_NOTICE_MARKERS = re.compile(
    r"(?:画像|映像|画質)[^。】\n]{0,6}(?:音声|音質)[^。】\n]{0,30}(?:乱れ|ノイズ|不良|不具合)"
    r"|\d+歳未満の出演者はおりません|出演者は全て\d+歳以上の成人|成人に制服のコスプレをさせています"
    r"|特典[^。】\n]{0,30}(?:同梱|終了しました|追加|お選びいただけません)|(?:チェキ|アクリルカード)[^。】\n]{0,30}同梱"
    r"|パッケージ表記と収録時間が異なる|キャンペーン対象外|購入済|Myライブラリ|お知らせメール"
)
# 出演合意声明: 第二句不带「※」, 整段删到「ご理解のほどお願いいたします」.
_JA_CONSENT_NOTICE = re.compile(
    r"※[ \t]*本作は出演者合意の元に[^\n]*?(?:ご理解のほど(?:よろしく)?お願い(?:いた|致)します。?|$)"
    r"|[（(][ \t]*※?[ \t]*出演者[^）)\n]{0,40}(?:同意|合意)[^）)\n]{0,30}撮影[^）)\n]{0,20}[）)]",
    re.MULTILINE,
)
# 鉴赏警告整段 (「※…ショッキングな映像が含まれます。18歳未満の方…鑑賞をご遠慮ください。…音声の乱れがございます。ご了承ください。」):
# 从「※」删到「ご了承 / ご理解ください。」, 段里要有鉴赏谢绝或画质声明才删.
_JA_WARNING_BLOCK = re.compile(r"※[^\n※]{1,400}?(?:ご了承|ご理解)(?:ください|下さい|願います)[^\n。※]{0,10}。")
_JA_WARNING_MARKERS = re.compile(r"(?:鑑賞|視聴)を(?:ご)?遠慮|(?:映像|画像|音声)[^。\n]{0,8}乱れ")
# 存档 DMM 页的促销活动说明: 从行首「タイトルに… / 特典は…」删到末尾, 里面要有「対象作品」和「特典 / プレゼント」.
_JA_CAMPAIGN_TAIL = re.compile(r"(?:\A|\n)(?:タイトルに|特典は)[^\n]*(?:\n[^\n]*)*\Z")
# 画质声明的中文机翻版 (「【※图片、音轨可能会有损坏的情况…敬请谅解】」等): 括号里同时有画面类词、声音类词与声明用语.
_ZH_QUALITY_NOTICE = re.compile(
    r"[※*＊]?[【\[［(（][ \t]*[※*＊]?[^】\]］)）\n]{0,60}?(?:图像|图片|画面|影像|画像)[^】\]］)）\n]{0,8}?(?:声音|音频|音轨|音声)"
    r"[^】\]］)）\n]{0,80}[】\]］)）][ \t]*[※*＊]?"
)
# 出演合意声明的中文机翻版 (「（与出演者签订了同意书后进行拍摄）」): 括号里有演员类词、同意 / 合意与拍摄.
_ZH_CONSENT_NOTICE = re.compile(
    r"[（(][^）)\n]{0,20}(?:演员|演員|表演者|出演者|出演人员)[^）)\n]{0,20}(?:同意|合意)[^）)\n]{0,20}拍摄[^）)\n]{0,10}[）)]"
)
_ZH_QUALITY_WORDS = ("谅解", "缺陷", "不良", "质量", "混乱", "损坏", "扭曲", "失真", "干扰", "杂音")
# 年龄 / 成人 cosplay 声明的中文机翻版: 以「※ / * / ＊」起句 (机翻常把「※」写成「*」), 句中有年龄声明的固定说法才删,
# 其后的英文括注一并; 正文里的「未成年」「成年人」「满十八岁」不动.
_ZH_NOTICE_UNIT = re.compile(
    r"[ \t]*[※*＊][^\n。※*＊]{1,120}(?:。|(?=[※*＊])|$)(?:[ \t]*[(（][ \t]*All[^)）\n]{0,160}[)）])?",
    re.MULTILINE,
)
_ZH_CAST = r"(?:演员|演員|表演者|出演者|出演人员|演出者)"
_ZH_AGE_NOTICE = re.compile(
    rf"(?:未满|未滿|不满|不滿)\s*(?:18|十八)\s*周?[岁歲][^。\n]{{0,4}}{_ZH_CAST}"
    rf"|(?:18|十八)\s*周?[岁歲]以下的?{_ZH_CAST}"
    rf"|{_ZH_CAST}[^。\n]{{0,6}}(?:均|全|都)[^。\n]{{0,3}}?\d+\s*周?[岁歲]以上的?成年"
    rf"|{_ZH_CAST}[^。\n]{{0,6}}(?:均|全|都)[^。\n]{{0,3}}?(?:年满|已满|满)\s*(?:18|十八)\s*周?[岁歲]"
    r"|成年[^。\n]{0,16}(?:制服|校服)[^。\n]{0,8}(?:(?i:cosplay)|角色扮演|扮演)"
    r"|成年[^。\n]{0,8}(?:(?i:cosplay)|角色扮演|扮演)[^。\n]{0,6}(?:制服|校服)"
)
_PROMO_DELIVERY = re.compile(r"[ \t]*※[ \t]*配信方法によって収録内容が異なる場合があります。?")
# 两端必须是完整的横线段 (前后不再是 -), 一整条横线不会自己夹住自己.
_PROMO_BOXED = re.compile(r"(?<!-)-{10,}(?!-)(.*?)(?<!-)-{10,}(?!-)", re.DOTALL)
# 夹住的内容含这些明确的宣传词才是通知段; 正文里偶然用长横线分隔场景时不删.
_PROMO_BOXED_KEYWORDS = ("特典", "キャンペーン", "セール", "プレゼント", "期間限定")
# 日文クーポン / キャンペーン通知: 从【…クーポン…】标题删到行尾 (其后常紧跟特集入口); 标题之后必须出现通知句式才删.
_PROMO_COUPON = re.compile(r"【[^】\n]{0,40}(?:クーポン|キャンペーン)[^】\n]{0,15}】[^\n]*")
_PROMO_COUPON_MARKERS = ("ご確認ください", "終了しました", "利用できません", "エントリー", "プレゼント")

# 中文机翻版的同一批套话. 一律锚定在两类明确的东西上, 不凭泛泛的字眼删正文:
# 1) 配信声明: 一句话里同时有「内容」、配信类词 (分发 / 发行 / 交付…)、「方式 / 方法」与「不同 / 而异 / 差异 / 取决于」;
# 2) 入口句: 以特辑 / 特色 / 实时聊天等开头、近处带「点击」类用语.
_ZH_DELIVERY_SENTENCE = re.compile(
    r"(?<![^\s。！!？?…*＊※，,])(?:[*＊※][ \t]*)?(?:根据[^\s，,。]{1,8}[，,]?\s*)?(?:录制的?|录音|视频|收录)?内容"
    r"[^。！!\n]{0,40}?(?:不同的情况|不同|而异|差异|取决于[^。！!\n]{0,12})(?=[。！!\s]|$)。?(?:方法。)?",
    re.MULTILINE,
)
_ZH_DELIVERY_WORDS = ("分发", "发行", "分布", "发布", "交付", "传输", "配送", "发送", "送信", "播放", "配信", "分配")
_ZH_ENTRY_START = re.compile(
    r"\s*(?:特别)?(?:特辑|特集|特别报道|特殊的?专题|特殊功能|特别的?功能|特色|实时聊天|现场聊天|实况聊天)"
)
# 活动结束通知 (「[第 1 部分 50% 折扣] 已结束。…添加时不会进行单独联系。 *特典信息等详情请点击此处」), 前后的横线同样被机翻打散.
# 另一种译法 (HMN-485「【…宣传活动】结束了。…追加时不进行个别联络。※优惠信息等的详细在这里」, Q04) 同样认.
_ZH_SALE_NOTICE = re.compile(
    r"(?:-[\s-]*)?[\[【][^\]】\n]{0,40}[\]】]\s*(?:已经?结束|结束了)。.{0,200}?(?:单独|另行|个别)(?:联系|通知|联络)[^。\n]{0,6}。?"
    r"(?:\s*[*＊※][^\n*※-]{0,40}(?:详情|详细|更多)[^\n*※-]{0,30}?(?:点击此处|点击这里|在这里|访问)[\s-]*[*＊※]?)?",
    re.DOTALL,
)
# 活动通知的零散句 (开头的括号已丢失时): 「对于符合…条件的客户…」「添加日期和时间…不会…通知。」.
_ZH_SALE_SENTENCES = re.compile(
    r"对于符合获得[^。\n]{0,20}条件的(?:顾客|客户)[^。\n]*。\s*|添加日期和时间[^。\n]*。\s*"
)
# 入口句不带配信声明时单独出现: 从入口词删到行尾. 入口词必须在行首或标点 / 空白之后, 且 40 字内带「点击」类用语.
_ZH_FEATURE = re.compile(
    r"(?:(?:^|(?<=[。！!？?…\s*＊]))(?:特别)?(?:特辑|特集|特别报道|实时聊天)|特殊的?专题|特殊功能|特别的?功能)"
    r"[^\n]{0,40}?(?:请?点击|单击|点此)[^\n]*",
    re.MULTILINE,
)
# 「特典」被译成「特权」的整段通知: 横线被机翻打散成 ``---- - ----``.
_ZH_PRIVILEGE = re.compile(r"[*＊]?[ \t]*(?:特权|奖金|奖励|特典)信息等详情请点击此处[\s-]*")

# 活动通知框 (MKMP-577 简介尾「在活动期间进入专题页面。·活动期间…·每月视频不符合活动资格。----- -----*」):
# 从「活动期间」起、以「不符合 / 没有活动资格」收句, 其后被机翻打散的横线 (``----- -----*``) 与星号一并去掉; 没有收句锚点不删.
_ZH_EVENT_NOTICE = re.compile(
    r"(?:-[\s-]*)?[ \t]*(?:在)?活动期间[^\n]{0,300}?(?:不符合|没有|并不符合)活动资格。?(?:[\s·\-*＊]*(?:-[\s-]*)[*＊]?)?"
)
# 片商版权署名 (KMP 简介尾「『制作・著作 株式会社ケイ・エム・プロデュース』」, Q129): 括号里以「制作・著作」开头才删,
# 机翻版 (「制作・版权」) 同样认; 没有括号时必须独占一行. 正文里提到「著作」的句子不动.
_PROMO_CREDIT = re.compile(
    r"[『「【][ \t]*(?:制作|製作)[・･]?(?:著作|版权|版權)[^』」】\n]{0,60}[』」】]"
    r"|^[ \t]*(?:制作|製作)[・･](?:著作|版权|版權)[ \t：:][^\n]{0,60}$",
    re.MULTILINE,
)
# 同人原作入口句 (MIMK-154「点击这里查看同人原作《…》！（从 2024 年 7 月 16 日开始分发）」): 必须同时有
# 「点击这里 / 点此 + 查看」入口和「（从…开始分发）」括注; 单纯交代原作出处的句子 (「原版同人作品《…》请点击这里！」) 是正文, 不动.
_ZH_ORIGINAL_ENTRY = re.compile(
    r"[ \t]*(?:请?点击(?:这里|此处)|点此)查看[^\n]{0,80}?原[作着][^\n]{0,80}?[（(]\s*从[^）)\n]{0,30}开始(?:分发|配信|发行|发布)\s*[）)]"
)
# 没带配信括注的同一种入口 (MIMK-119「点击这里查看同人原着《…》！」, Q04): 「点击这里 / 点此」紧跟「查看」、再接
# 「原作 / 原着《书名》」才删; 机翻常把「原作」写成「原着」. 「原版同人作品《…》请点击这里！」这种交代出处的句子不动.
_ZH_ORIGINAL_LINK = re.compile(
    r"[ \t]*(?:请?点击(?:这里|此处)|点此)查看[^\n。！!《]{0,20}?原[作着]《[^》\n]{1,80}》[！!。]?"
)
# 脱离入口句后剩下的括注 (从 X 月 X 日开始分发) 单独删.
_ZH_START_NOTE = re.compile(r"[ \t]*[（(]\s*从[^）)\n]{0,20}月[^）)\n]{0,10}开始(?:分发|配信)\s*[）)]")


# (fork) 文末另外三种写法: 「【特典】附赠…」、用星号框起的「…的商品购买请点击这里」、「「…」特辑 点击这里查看…优惠」.
_ZH_TAIL_PROMOS = (
    re.compile(r"[ \t]*【[ \t]*特典[ \t]*】[^。！!\n]{0,10}(?:附赠|赠送|附带)[^。！!\n]{0,30}[。！!]?\s*\Z"),
    re.compile(r"[ \t]*[★☆][^★☆\n]{0,60}购买[^★☆\n]{0,10}点击(?:这里|此处)[^★☆\n]{0,10}[★☆]?\s*\Z"),
    re.compile(
        r"[ \t]*(?:「[^「」\n]{0,60}」)?特[辑集][ \t]*点击(?:这里|此处)查看[^\n]{0,60}(?:促销|优惠|特价)[^\n]{0,80}\Z"
    ),
)


def _drop_promo_box(match: re.Match[str]) -> str:
    return "" if any(word in match.group(1) for word in _PROMO_BOXED_KEYWORDS) else match.group(0)


def _drop_ja_notice(match: re.Match[str]) -> str:
    return "" if _JA_NOTICE_MARKERS.search(match.group()) else match.group()


def _drop_ja_warning(match: re.Match[str]) -> str:
    return "" if _JA_WARNING_MARKERS.search(match.group()) else match.group()


def _drop_ja_campaign(match: re.Match[str]) -> str:
    block = match.group()
    return "" if "対象作品" in block and ("特典" in block or "プレゼント" in block) else block


def _drop_zh_age(match: re.Match[str]) -> str:
    return "" if _ZH_AGE_NOTICE.search(match.group()) else match.group()


def _drop_zh_quality(match: re.Match[str]) -> str:
    return "" if any(word in match.group() for word in _ZH_QUALITY_WORDS) else match.group()


def _drop_promo_coupon(match: re.Match[str]) -> str:
    return "" if any(marker in match.group() for marker in _PROMO_COUPON_MARKERS) else match.group()


def _is_zh_delivery(sentence: str) -> bool:
    return any(word in sentence for word in _ZH_DELIVERY_WORDS) and (
        "方式" in sentence or "方法" in sentence or "发行而" in sentence
    )


def _drop_zh_delivery(text: str) -> str:
    """去掉配信声明; 声明后紧接着的入口句 (含点击类用语) 连同其后到末尾一并去掉, 其余后文保留."""
    for match in _ZH_DELIVERY_SENTENCE.finditer(text):
        if not _is_zh_delivery(match.group()):
            continue
        tail = text[match.end() :]
        entry = _ZH_ENTRY_START.match(tail)
        if entry is not None or not tail.strip():
            return text[: match.start()]
        return text[: match.start()] + tail
    return text


def strip_promo_boilerplate(value: str | None) -> str | None:
    """去掉简介里的宣传套话 (翻译与比对之前); 清空后返回 None. 幂等, 日文原文与中文机翻版都处理."""
    if value is None:
        return None
    text = strip_plot_notices(value)  # (fork) 购买通知、特典 / 重制版标注等商品说明
    text = _PROMO_BOXED.sub(_drop_promo_box, text)
    text = _PROMO_COUPON.sub(_drop_promo_coupon, text)
    text = _JA_CAMPAIGN_TAIL.sub(_drop_ja_campaign, text)
    text = _JA_CONSENT_NOTICE.sub("", text)
    text = _JA_WARNING_BLOCK.sub(_drop_ja_warning, text)
    text = _JA_NOTICE_UNIT.sub(_drop_ja_notice, text)
    text = _ZH_QUALITY_NOTICE.sub(_drop_zh_quality, text)
    text = _ZH_CONSENT_NOTICE.sub("", text)
    text = _ZH_NOTICE_UNIT.sub(_drop_zh_age, text)
    text = _PROMO_FEATURE_BLOCK.sub("", text)
    text = _PROMO_FEATURE.sub("", text)
    text = _PROMO_DELIVERY.sub("", text)
    text = _PROMO_CREDIT.sub("", text)
    text = _ZH_SALE_NOTICE.sub("", text)
    text = _ZH_SALE_SENTENCES.sub("", text)
    text = _ZH_PRIVILEGE.sub("", text)
    text = _drop_zh_delivery(text)
    text = _ZH_FEATURE.sub("", text)
    text = _ZH_EVENT_NOTICE.sub("", text)
    text = _ZH_ORIGINAL_ENTRY.sub("", text)
    text = _ZH_ORIGINAL_LINK.sub("", text)
    text = _ZH_START_NOTE.sub("", text)
    for pattern in _ZH_TAIL_PROMOS:  # (fork)
        text = pattern.sub("", text)
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return _BLANK_RUN.sub("\n\n", text).strip() or None


_SENTENCE_SPLIT = re.compile(r"[。！？!?\n]+")


def looks_repetitive(value: str | None, *, min_sentence: int = 6, max_repeats: int = 3) -> bool:
    """文本是否像模型的循环输出 (同一句反复出现, 或整体压缩率极低): 这种译文不算可用, 也不该被当作「已有中文简介」保留."""
    text = (value or "").strip()
    if not text:
        return False
    counts: dict[str, int] = {}
    for sentence in _SENTENCE_SPLIT.split(text):
        sentence = sentence.strip()
        if len(sentence) >= min_sentence:
            counts[sentence] = counts.get(sentence, 0) + 1
    if any(n >= max_repeats for n in counts.values()):
        return True
    raw = text.encode()
    return len(raw) >= 400 and len(zlib.compress(raw)) / len(raw) < 0.15


_NUMBER_CHUNKS = re.compile(r"[A-Za-z]+|\d+")
_TITLE_SEP = r"[\s\u3000_\-]*"


def strip_number_prefix(title: str | None, number: str) -> str | None:
    """标题开头是本片番号 (大小写、连字符、空格、0 填充的差异都算) 时剥掉它连同后面的分隔符.

    部分来源 (javlibrary) 的标题自带「番号 + 空格」前缀. 只剥开头一处; 番号后紧跟字母或数字
    (``CJOD-1490``) 不算本片; 剥完为空时保持原样; 取不出字母与数字两部分的番号不处理. 幂等.
    """
    if not title:
        return title
    chunks = _NUMBER_CHUNKS.findall(number)
    if len(chunks) < 2 or not chunks[0].isalpha() or not chunks[-1].isdigit():
        return title
    parts = [f"0*{chunk.lstrip('0') or '0'}" if chunk.isdigit() else re.escape(chunk) for chunk in chunks]
    match = re.match(rf"\s*{_TITLE_SEP.join(parts)}(?![A-Za-z0-9])[\s\u3000_:：\-–—]*", title, re.IGNORECASE)
    if match is None:
        return title
    rest = title[match.end() :]
    return rest.strip() or title


@lru_cache(maxsize=64)
def _compile_noise(pattern: str) -> re.Pattern[str] | None:
    if not pattern.strip():
        return None
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return None


def strip_title_noise(title: str | None, patterns: Sequence[str]) -> str | None:
    """去掉标题里命中 ``patterns`` 的整段促销 / 配信 / 特典标记 (如括号标记). 正则不分大小写; 空串与非法正则忽略.

    只去掉正则命中的部分: 命中处两侧的空白合成一个, 清完为空则保持原样. 幂等.
    """
    if not title:
        return title
    text = title
    for pattern in patterns:
        compiled = _compile_noise(pattern)
        if compiled is not None:
            text = compiled.sub("", text)
    if text == title:
        return title
    text = re.sub(r"[ \u3000]{2,}", " ", text).strip()
    return text or title
