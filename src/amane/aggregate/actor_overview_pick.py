"""(fork) 演员简介取哪个站的: 维基词条优先, 别的站按资料来源顺序.

资料来源顺序 (``crawlers/actor/profile_order.py``) 按生日、身材等字段的覆盖排, minnano 在维基前面; 简介则相反: 维基是编辑过的词条,
minnano 是站点用户写的自由文本.

minnano 的文本「不成介绍」时让给别的有简介的来源 (有成段内容的优先; 短到只有「名字是日本的女优」加三围也算有内容, 空白模板在来源解析时
已经丢掉). 不成介绍 = 没有一句成句的经历, 并且以句号结尾、讲经历或身份的整句不到三句: 只是艺名、事务所的箭头链, 只有一个店名,
名词结尾的一行标题, 或只有一两句身体特征. 身体备注 (纹身、手术痕迹) 不算经历.

没有别的来源时, 只收含经历事实的文字 (出道、所属、名义、经历、「是什么人」, 含名字与事务所的变迁链); 宣传文案、单句标签、只有名字或日期、
编号残片、身体备注、生日推算注记不用 (简介留空).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ..enums import SiteName
from .tunables import actor_settings

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..crawlers.actor import ActorMetadata
    from .actor import AggregatedActor

_FIRST = SiteName.WIKIPEDIA.value
_MINNANO = SiteName.MINNANO.value

_CHAIN = re.compile(r"[→⇒➡↓]|->|=>")
_PIECE = re.compile(r"[^。\n]+。?")
_EXPERIENCE = re.compile(
    r"元[^。\n]{0,30}メンバー|復活|デビュー|引退|出演|移籍|所属|活動|卒業|勤|在籍|働|復帰|改名|結婚|出産|休業|休止|入社|入店|退社|退店|転身|転向|スカウト|応募|受賞"
    r"|上京|発表|経験|始め|辞め|出身|過ごし|通っ|専念|目指|挑戦"
)
_AS_SENTENCE = re.compile(
    r"した|して|され|てい[たる]|った|めた|んだ|する|めて|元[^。\n]{0,30}メンバー"
    r"|[0-9０-９]{2,4}\s*年|[0-9０-９]{1,2}\s*歳|に.*(?:デビュー|引退|移籍)"
)
_BODY_NOTE = re.compile(r"タトゥー|刺青|入れ墨|手術跡|傷跡|形跡")
"""纹身、身体痕迹的备注: 里面提到的作品、名义不是她的经历."""
_ROLE_FACT = re.compile(
    r"所属|事務所|名義|芸名|源氏名|女優名|合格|加入|配属|リリース|風俗|デリヘル|ソープ"
    r"|元[^。\n]{0,20}(?:アナウンサー|モデル|アイドル|タレント|女優)"
)
_IDENTITY = re.compile(r"は[、,]?[^。\n]{0,30}(?:女優|女优|モデル|タレント|アイドル|歌手)(?:だ|である|です)?[。.]?\s*$")
"""「…は、日本のAV女優。」"""
_SENTENCE_END = re.compile(
    r"(?:[。！？!?…][）)」』]*|た|いる|ある|なる|する|です|ます|である|だった|ない)(?:[（(][^（）()]*[）)])?$"
)
"""成句: 以句末标点或谓语结尾 (后面可带括号注记). 名词结尾的是小标题、罗列 (「2024年2月配信開始作品で…復活」)."""


def is_thin_overview(text: str | None) -> bool:
    """minnano 清洗后的文本不成介绍 (判定见模块说明)."""
    whole = 0
    for piece in _PIECE.findall(text or ""):
        if _CHAIN.search(piece) or _BODY_NOTE.search(piece):
            continue
        if _EXPERIENCE.search(piece) and _AS_SENTENCE.search(piece) and _SENTENCE_END.search(piece.strip()):
            return False
        whole += piece.endswith("。") and _tells_who(piece)
    return whole < actor_settings().overview_min_sentences


def _tells_who(piece: str) -> bool:
    """这一句讲经历或身份."""
    piece = piece.replace("\u200e", "").replace("\u200f", "")  # 维基抄来的文字里的不可见方向符
    return bool(_EXPERIENCE.search(piece) or _ROLE_FACT.search(piece) or _IDENTITY.search(piece.strip()))


def has_facts(text: str | None) -> bool:
    """含经历事实或身份: 出道、所属、名义变更、变迁链、「是什么人」; 身体备注里的不算."""
    return any(
        not _BODY_NOTE.search(piece) and (_CHAIN.search(piece) is not None or _tells_who(piece))
        for piece in _PIECE.findall(text or "")
    )


def is_paragraph(text: str | None) -> bool:
    """有成段内容."""
    return len((text or "").strip()) >= actor_settings().overview_paragraph_chars


def skip_thin_minnano(out: AggregatedActor, kept: Mapping[str, ActorMetadata], sites: Sequence[str]) -> None:
    """取到的是不成介绍的 minnano 简介时, 换成 ``sites`` (资料来源顺序) 里第一个有成段内容的, 没有成段的就第一个有简介的;
    别的来源都没有简介而它又不含经历事实时留空 (``out`` 原地改)."""
    if out.field_sources.get("overview") != _MINNANO or not is_thin_overview(out.overview):
        return
    others = [(s, page.overview) for s in sites if s != _MINNANO and (page := kept.get(s)) and page.overview]
    if others:
        site, out.overview = next((found for found in others if is_paragraph(found[1])), others[0])
        out.field_sources["overview"] = site
    elif not has_facts(out.overview):
        out.overview = None
        out.field_sources.pop("overview")


def prefer_wiki_overview(out: AggregatedActor, kept: Mapping[str, ActorMetadata]) -> None:
    """``kept`` 是通过身份核对的来源; 其中维基有简介时换成它的 (``out`` 原地改)."""
    page = kept.get(_FIRST)
    if page is not None and page.overview:
        out.overview = page.overview
        out.field_sources["overview"] = _FIRST
