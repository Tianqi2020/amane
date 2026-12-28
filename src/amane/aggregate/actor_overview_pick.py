"""(fork) 演员简介取哪个站的: 维基词条优先, 别的站按资料来源顺序.

资料来源顺序 (``crawlers/actor/profile_order.py``) 按生日、身材等字段的覆盖排, minnano 在维基前面; 简介则相反: 维基是编辑过的词条,
minnano 是站点用户写的自由文本.

minnano 的文本「不成介绍」时让给后面有成段内容的来源, 一个也没有才用它. 不成介绍 = 没有一句成句的经历, 并且以句号结尾的整句不到三句:
只是艺名、事务所的箭头链, 只有一个店名, 或只有一两句身体特征.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ..enums import SiteName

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
_ENOUGH_SENTENCES = 3
_PARAGRAPH_LENGTH = 80


def is_thin_overview(text: str | None) -> bool:
    """minnano 清洗后的文本不成介绍 (判定见模块说明)."""
    whole = 0
    for piece in _PIECE.findall(text or ""):
        if _CHAIN.search(piece):
            continue
        if _EXPERIENCE.search(piece) and _AS_SENTENCE.search(piece):
            return False
        whole += piece.endswith("。")
    return whole < _ENOUGH_SENTENCES


def is_paragraph(text: str | None) -> bool:
    """有成段内容, 可以顶掉不成介绍的 minnano 简介."""
    return len((text or "").strip()) >= _PARAGRAPH_LENGTH


def skip_thin_minnano(out: AggregatedActor, kept: Mapping[str, ActorMetadata], sites: Sequence[str]) -> None:
    """取到的是不成介绍的 minnano 简介时, 换成 ``sites`` (资料来源顺序) 里第一个有成段内容的 (``out`` 原地改)."""
    if out.field_sources.get("overview") != _MINNANO or not is_thin_overview(out.overview):
        return
    for site in sites:
        page = kept.get(site)
        if site != _MINNANO and page is not None and is_paragraph(page.overview):
            out.overview = page.overview
            out.field_sources["overview"] = site
            return


def prefer_wiki_overview(out: AggregatedActor, kept: Mapping[str, ActorMetadata]) -> None:
    """``kept`` 是通过身份核对的来源; 其中维基有简介时换成它的 (``out`` 原地改)."""
    page = kept.get(_FIRST)
    if page is not None and page.overview:
        out.overview = page.overview
        out.field_sources["overview"] = _FIRST
