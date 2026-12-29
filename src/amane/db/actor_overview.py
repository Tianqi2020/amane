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
from ..parsing.bio_text import drop_conflicting_date, drop_other_birthday
from ..utils.language import has_han, has_kana, has_letter, is_cp932_encodable
from ..utils.refusal import is_translation_refusal
from ..utils.text import normalize_long_text, overview_source_hash
from .models import OverviewTranslationStatus

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .models import Actor, ActorOverviewTranslation, ActorTaglineTranslation

_WIKI_HOST = re.compile(r"^https?://([a-z][a-z-]*)\.wikipedia\.org/", re.IGNORECASE)

SourceKind = Literal["site", "manual", "unknown"]


def normalize_source(text: str | None) -> str:
    return normalize_long_text(text) or ""


def source_hash(text: str | None) -> str:
    """规整空白后的 SHA-256; 原文变了哈希就变 (空文本也有哈希, ``actors.overview_hash`` 则为 NULL)."""
    return overview_source_hash(text) or hashlib.sha256(b"").hexdigest()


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


_KANA_SHARE_JA = 0.3
_MIXED_MIN_KANA = 5  # 只有一两个假名人名的短句不算混杂
_ANNOTATION = re.compile(
    r"[（(][^（）()]{0,120}[）)]|「[^「」]{0,200}」|『[^『』]{0,200}』|《[^《》]{0,200}》|“[^“”]{0,200}”"
)
_ZH_ONLY_MIN = 2
"""日文字符集 (cp932) 编不出的汉字至少这么多个才算中文证据: 日文里偶有异体字 (﨑 / 髙), 单个不足为凭."""
_LATIN_PER_CJK = 10
"""(fork) 正文 (去掉括号注音与引号内容) 里拉丁字母达到汉字与假名的这么多倍, 按英文: 英文简介里夹带的日文名、作品名不改变它的语言."""


def strip_annotations(text: str) -> str:
    """(fork) 去掉括号注音与引号里的内容 (作品名、读音、原名), 判语言时只看正文."""
    return _ANNOTATION.sub("", text)


def _script_counts(text: str) -> tuple[int, int]:
    """``(拉丁字母数, 汉字与假名数)``."""
    latin = sum(1 for ch in text if ch.isalpha() and ch < "\u0250")
    return latin, sum(1 for ch in text if has_han(ch) or has_kana(ch))


def _mostly_latin(text: str, body: str) -> bool:
    latin, cjk = _script_counts(body)
    if latin == 0 or cjk * _LATIN_PER_CJK > latin:
        return False
    # 整段也要以字母为主: 正文只剩 "DVD" 而日文全在引号里的不算英文
    total_latin, total_cjk = _script_counts(text)
    return total_latin >= total_cjk


def text_language(text: str, own_names: Iterable[str] = ()) -> str | None:
    """字符证据 (来源语言未知时用): 正文以拉丁字母为主的 → en (夹带的日文名不算); 再看日文字符集外的汉字 (简体专有字形, 至少 2 个) → zh, 夹在中文里的假名人名不会判成日文;
    再看假名 → ja; 无汉字假名而有字母 → en; 其余 (含纯汉字、只有人名与数字单位的) 判不出.

    (fork) 中日混杂的文字不能只凭有简体字就判中文: 去掉括号注音与引号里的作品名后, 假名占「假名 + 汉字」达到
    ``_KANA_SHARE_JA`` 的按日文 (要译).

    (fork) 短的中文简介常只有一个简体专有字, 假名至多是本人的名字或括号里的读音: 去掉括号、引号与 ``own_names`` 后没有假名、
    又有简体字 (一个就够; 日文异体字 﨑 / 髙 在 cp932 里, 不算) 的按中文."""
    body = strip_annotations(text)
    if _mostly_latin(text, body):
        return "en"
    kana = sum(1 for ch in body if has_kana(ch))
    mixed = kana >= max(_MIXED_MIN_KANA, _KANA_SHARE_JA * (kana + sum(1 for ch in body if has_han(ch))))
    zh_only = sum(1 for ch in text if has_han(ch) and not is_cp932_encodable(ch))
    if not mixed and zh_only >= _ZH_ONLY_MIN:
        return "zh"
    if zh_only:
        rest = body
        for name in sorted({n.strip() for n in own_names if n and has_kana(n)}, key=len, reverse=True):
            rest = rest.replace(name, "")
        if not has_kana(rest):
            return "zh"
    if has_kana(text):
        return "ja"
    if has_letter(text) and not has_han(text):
        return "en"
    return None


def _own_names(actor: Actor) -> list[str]:
    """(fork) 本人的写法: 展示名, 以及各来源快照记的名字与别名."""
    names: list[object] = [actor.name]
    for snapshot in (actor.raw or {}).values():
        if isinstance(snapshot, dict):
            aliases = snapshot.get("aliases")
            names += [
                snapshot.get("name"),
                snapshot.get("current_name"),
                *(aliases if isinstance(aliases, list) else []),
            ]
    return [name for name in names if isinstance(name, str)]


def overview_source(actor: Actor) -> OverviewSource | None:
    text = normalize_source(actor.overview)
    if not text:
        return None
    names = _own_names(actor)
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
            lang=lang or text_language(text, names),
            fetched_at=fetched if isinstance(fetched, str) and fetched else None,
        )
    return OverviewSource(text=text, kind="manual" if locked else "unknown", lang=text_language(text, names))


def live_translation(actor: Actor, rows: Iterable[ActorOverviewTranslation]) -> ActorOverviewTranslation | None:
    """对应当前原文的译文记录 (哈希一致); 没有为 ``None``."""
    if not normalize_source(actor.overview):
        return None
    current = source_hash(actor.overview)
    return next((row for row in rows if row.source_hash == current), None)


def _overview_snapshot_birthday(actor: Actor) -> str | None:
    """(fork) 简介所在来源快照自己写的生日."""
    site = (actor.field_sources or {}).get(str(ActorField.OVERVIEW))
    snapshot = (actor.raw or {}).get(site) if isinstance(site, str) else None
    value = snapshot.get("birthday") if isinstance(snapshot, dict) else None
    return value if isinstance(value, str) else None


def display_tagline(actor: Actor, row: ActorTaglineTranslation | None) -> str | None:
    """(fork) 一句话介绍的显示值: 有 ok 的译文取译文; 同样去掉和档案矛盾的出生年."""
    shown = actor.tagline
    if (
        row is not None
        and row.status is OverviewTranslationStatus.OK
        and row.translated_text
        and not is_translation_refusal(row.translated_text)  # (fork) 拒答句不当译文显示
    ):
        shown = row.translated_text
    site = (actor.field_sources or {}).get(str(ActorField.TAGLINE))
    snapshot = (actor.raw or {}).get(site) if isinstance(site, str) else None
    written = snapshot.get("birthday") if isinstance(snapshot, dict) else None
    return drop_conflicting_date(shown, written if isinstance(written, str) else None, actor.birthday)


def display_overview(actor: Actor, row: ActorOverviewTranslation | None) -> str | None:
    """显示值: 译文对应当前原文且状态为 ok 时取译文, 否则取原文.

    (fork) 文字里写的生日与本人档案采用的矛盾时, 显示时去掉那个日期 (原文与译文都不改): 来源快照自己的生日, 以及正文写的完整生日."""
    shown = _stored_overview(actor, row)
    shown = drop_conflicting_date(shown, _overview_snapshot_birthday(actor), actor.birthday)
    return drop_other_birthday(shown, actor.birthday)


def _stored_overview(actor: Actor, row: ActorOverviewTranslation | None) -> str | None:
    text = actor.overview
    if (
        row is not None
        and row.status is OverviewTranslationStatus.OK
        and row.translated_text
        and not is_translation_refusal(row.translated_text)  # (fork)
        and normalize_source(text)
        and row.source_hash == source_hash(text)
    ):
        return row.translated_text
    return text


def overview_status(
    overview: str | None, rows: Iterable[ActorOverviewTranslation]
) -> OverviewTranslationStatus | Literal["pending"] | None:
    """列表、筛选与详情共用的口径: 没有简介 → ``None``; 有对应当前原文 (哈希一致) 的记录取其状态; 否则 ``pending``.
    (fork) 记录里的译文是拒答句的当作没有记录.

    与 SQL 筛选 (``actor_browse``) 同一口径. 锁定不影响: 锁只防重刮覆盖原文, 手写的简介由任务记为 ``skipped``.
    """
    if not normalize_source(overview):
        return None
    current = source_hash(overview)
    for row in rows:
        if row.source_hash == current and not is_translation_refusal(row.translated_text):
            return row.status
    return "pending"
