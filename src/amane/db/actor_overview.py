"""演员简介的三层口径 (用户 2026-12-10 定): 原文、译文、显示值.

- 第一层: ``Actor.overview`` 只存站点原文, 或用户手写并加锁的文字. 翻译不改写它.
  来源站 / 网址 / 抓取时间在 ``Actor.raw`` 的站点快照里, 只有快照里的简介与当前简介一致 (规整后) 才算它的来源.
- 第二层: ``ActorOverviewTranslation`` 按 ``(actor_id, source_hash)`` 存译文与模型、提示词摘要、时间、状态.
- 显示值: ``display_overview``. API、媒体服务器推送等所有读取简介的地方都走它.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from ..enums import ActorField
from ..utils.language import has_han, has_kana, has_letter, looks_chinese_not_japanese
from ..utils.text import normalize_long_text
from .models import OverviewTranslationStatus

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .models import Actor, ActorOverviewTranslation

_WIKI_HOST = re.compile(r"^https?://([a-z][a-z-]*)\.wikipedia\.org/", re.IGNORECASE)

SourceKind = Literal["site", "manual", "unknown"]


def normalize_source(text: str | None) -> str:
    return normalize_long_text(text) or ""


def source_hash(text: str | None) -> str:
    """规整空白后的 SHA-256; 原文变了哈希就变."""
    return hashlib.sha256(normalize_source(text).encode()).hexdigest()


@dataclass(frozen=True)
class OverviewSource:
    """当前简介 (第一层) 及其来源; 对不上来源的 ``site`` / ``url`` / ``fetched_at`` 留空."""

    text: str
    kind: SourceKind
    site: str | None = None
    url: str | None = None
    lang: str | None = None
    """来源语言 (``ja`` / ``en`` / ``zh``); 判不出为空."""
    fetched_at: str | None = None


def wiki_language(url: str | None) -> str | None:
    """维基网址的语言版本: ja / en / zh; 其它语言版本与非维基网址为空."""
    match = _WIKI_HOST.match(url or "")
    if match is None:
        return None
    code = match.group(1).lower()
    if code in ("ja", "en"):
        return code
    if code == "zh" or code.startswith("zh-"):
        return "zh"
    return None


def text_language(text: str) -> str | None:
    """字符证据: 有假名 → ja; 含日文字符集编不出的汉字 → zh; 无汉字假名而有字母 → en; 其余 (含纯汉字) 判不出."""
    if has_kana(text):
        return "ja"
    if looks_chinese_not_japanese(text):
        return "zh"
    if has_letter(text) and not has_han(text):
        return "en"
    return None


def overview_source(actor: Actor) -> OverviewSource | None:
    text = normalize_source(actor.overview)
    if not text:
        return None
    locked = ActorField.OVERVIEW in {str(f) for f in actor.locked_fields or []}
    site = (actor.field_sources or {}).get(str(ActorField.OVERVIEW))
    snapshot = (actor.raw or {}).get(site) if isinstance(site, str) else None
    if isinstance(snapshot, dict) and normalize_source(snapshot.get("overview")) == text:
        url = snapshot.get("source_url") or (actor.source_urls or {}).get(site or "")
        url = url if isinstance(url, str) and url else None
        fetched = snapshot.get("fetched_at")
        lang = wiki_language(url) if site == "wikipedia" else None
        return OverviewSource(
            text=text,
            kind="site",
            site=site,
            url=url,
            lang=lang or text_language(text),
            fetched_at=fetched if isinstance(fetched, str) and fetched else None,
        )
    return OverviewSource(text=text, kind="manual" if locked else "unknown", lang=text_language(text))


def live_translation(actor: Actor, rows: Iterable[ActorOverviewTranslation]) -> ActorOverviewTranslation | None:
    """对应当前原文的译文记录 (哈希一致); 没有为 ``None``."""
    if not normalize_source(actor.overview):
        return None
    current = source_hash(actor.overview)
    return next((row for row in rows if row.source_hash == current), None)


def display_overview(actor: Actor, row: ActorOverviewTranslation | None) -> str | None:
    """显示值: 译文对应当前原文且状态为 ok 时取译文, 否则取原文."""
    text = actor.overview
    if (
        row is not None
        and row.status is OverviewTranslationStatus.OK
        and row.translated_text
        and normalize_source(text)
        and row.source_hash == source_hash(text)
    ):
        return row.translated_text
    return text


def overview_status(
    overview: str | None, locked_fields: Iterable[str] | None, rows: Iterable[ActorOverviewTranslation]
) -> OverviewTranslationStatus | Literal["pending"] | None:
    """列表、筛选与详情共用的口径: 没有简介或简介被锁定且无记录 → ``None``; 有对应记录取其状态; 否则 ``pending``."""
    if not normalize_source(overview):
        return None
    current = source_hash(overview)
    for row in rows:
        if row.source_hash == current:
            return row.status
    if ActorField.OVERVIEW in {str(f) for f in locked_fields or []}:
        return None
    return "pending"
