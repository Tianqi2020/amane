"""(fork) 维基来源: 描述没写职业的 Wikidata 条目与重复条目的取舍 (``actor/sites/wikipedia.py`` 调用).

``wbsearchentities`` 的命中里, 不少本人的条目描述为空或只写「日本の女優」, 按描述筛选会遗漏整条. 这类条目只在名字与查找名
**完全相同**时才考虑, 再凭条目写明的职业 (P106) 或词条导语第一句的职业确认; 名字相近的、确认不了职业的一律不用.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from ...net.errors import SourceError
from ...utils.language import has_han, has_kana
from ..parsing import is_same_name

MAX_OTHERS = 10
"""一次最多核对这么多个描述没写职业的同名条目 (合并成一次请求)."""
MAX_LEAD_CHECKS = 2
"""条目自己没写职业、要取词条看导语的, 一个名字最多取这么多篇."""

_HUMAN = "Q5"
_ENTRY_WIKIS = ("jawiki", "zhwiki", "enwiki")
_LEAD_WORDS = ("セクシー女優", "ポルノ女優")
"""导语里 AV 女優 的另外两种叫法; 条目描述不会这样写, 所以不进检索那张词表."""
_SENTENCE_END = re.compile(r"[。．\n]|\.(?:\s|$)")


@dataclass
class WikidataHits:
    """一个名字的检索结果: ``matched`` 描述写明了职业 (条目号 → 描述), ``others`` 描述没写但名字完全相同."""

    matched: dict[str, str | None] = field(default_factory=dict)
    others: dict[str, str | None] = field(default_factory=dict)
    error: SourceError | None = None
    """有语言没查成时最后一次的异常."""

    def add_other(self, item: Mapping[str, Any], name: str) -> None:
        qid = item.get("id")
        if isinstance(qid, str) and qid not in self.others and _named(item, name):
            self.others[qid] = str(item.get("description") or "") or None

    def other_ids(self) -> list[str]:
        """后来在别的语言里命中描述的已归 ``matched``, 不重复核对."""
        return [qid for qid in self.others if qid not in self.matched][:MAX_OTHERS]


def search_languages(name: str) -> tuple[str, ...]:
    """检索语言. ``wbsearchentities`` 查一种语言时连同它的后备语言 (最后都是英文) 一起查, 所以日文一次已包括英文写法;
    只有全汉字的名字可能只写在中文里, 要另查中文. 描述是哪种语言不影响结果: 名字相同的条目都取回来核对全部语言的描述."""
    return ("ja", "zh") if has_han(name) and not has_kana(name) else ("ja",)


def _named(item: Mapping[str, Any], name: str) -> bool:
    match = item.get("match")
    values: list[object] = [item.get("label"), match.get("text") if isinstance(match, dict) else None]
    aliases = item.get("aliases")
    values.extend(aliases if isinstance(aliases, list) else [])
    return any(isinstance(value, str) and is_same_name(value, name) for value in values)


def entities_url(base_url: str, qids: Iterable[str]) -> str:
    return (
        f"{base_url}/w/api.php?action=wbgetentities&ids={quote('|'.join(qids))}"
        "&props=labels%7Caliases%7Cdescriptions%7Cclaims%7Csitelinks&format=json"
    )


def entities_of(data: object, qids: Iterable[str]) -> list[tuple[str, dict[str, Any]]]:
    """``wbgetentities`` 的应答里按 ``qids`` 顺序取出的条目; 不存在的 (``missing``) 不要."""
    entities = data.get("entities") if isinstance(data, dict) else None
    if not isinstance(entities, dict):
        return []
    return [(qid, e) for qid in qids if isinstance(e := entities.get(qid), dict) and "missing" not in e]


def has_entry(entity: Mapping[str, Any]) -> bool:
    """有日文 / 中文 / 英文维基词条 (简介只能从词条来)."""
    sitelinks = entity.get("sitelinks")
    return isinstance(sitelinks, dict) and any(wiki in sitelinks for wiki in _ENTRY_WIKIS)


def may_be_person(entity: Mapping[str, Any]) -> bool:
    """条目写明是人, 或没写是什么; 写明是别的 (作品、消歧义页、公司) 的不取词条."""
    claims = entity.get("claims")
    entries = claims.get("P31") if isinstance(claims, dict) else None
    if not isinstance(entries, list) or not entries:
        return True
    return any(_claim_id(entry) == _HUMAN for entry in entries)


def _claim_id(entry: object) -> object:
    node: object = entry
    for key in ("mainsnak", "datavalue", "value", "id"):
        node = node.get(key) if isinstance(node, dict) else None
    return node


def same_birthday(left: str | None, right: str | None) -> bool:
    """两个条目的生日不冲突: 任一方没写, 或写到的部分一致 (只精确到年 / 月的写作 ``1990-00-00``)."""
    if not left or not right:
        return True
    return all(a == b or "00" in (a, b) for a, b in zip(left.split("-"), right.split("-"), strict=False))


def lead_says(overview: str | None, matches: Callable[[str], bool]) -> bool:
    """词条导语第一句写明了职业. 只看第一句: 正文里提到的同名者、共演者的职业不算."""
    if not overview:
        return False
    first = _SENTENCE_END.split(overview.strip(), maxsplit=1)[0]
    return matches(first) or any(word in first for word in _LEAD_WORDS)
