"""补回来源站整词删掉的敏感类别. 纯函数, 不联网、不碰库; 类别判定 (标签 → JavLibrary 类别代码) 由调用方给.

2020 年起 DMM 日文分类不再给 レイプ、輪姦、痴漢、調教、催眠、泥酔 (r18dev 里这几类只剩英文名:
Reluctant、G*******g、Groping、Training、H*******m、D***k Girl), 旧 NFO 与取自 DMM 的标签因此缺这几类.
哪几类被删由词表 ``censored_genres`` 定 (按 r18dev 全库里没有日文名的类别), 不按某个片库.

一部片的标签缺某类 (同组的代码都没有) 时, 看 ``raw`` 里别的来源有没有给:

- 片商官网给了, 或 DMM 系 (DMM、r18dev、MGS) 自己的类别给了 (r18dev 的英文名就是 DMM 原来的类别): 补上;
- 收录站 (javlibrary、javbus、javdb 等) 两个以上给了: 补上 (``archive``).
- 只有一个收录站给了 (``archive_single``): 不补, 记成待审 (``review``), 标签不变 (用户 12-30, Q500: 官方来源和 r18dev 一家给了就补,
  其它第三方站要有第二个来源); 第二个来源出现、重刮重算后自然补上, 不用人去撤回.

补进去的是证据最强那个来源的原写法 (如官网的「レイプ」、r18dev 的「Reluctant」), 之后照常过类别收敛.
标签自己的来源与旧 NFO 不当证据. 来源快照只读, 补了什么、凭什么都记下来, 可按快照重算.

人工判定 (``DecisionAction.SKIP_CATEGORY``, 以类别代码为键, 同组任一代码对上即算) 让这一类不补, 记成 ``kept``; ``APPLY_CATEGORY`` 让只有一个收录站给的 (本来待审的) 类别按那个站的写法补上, 记成 ``applied`` 并标人工;
设置 ``unmask.tag_exclude_sources`` 里的来源由调用方从 ``others`` 里去掉, 只靠它们的类别因此不补.
"""

from collections.abc import Mapping, Sequence

from pydantic import BaseModel

from ..enums import SiteName
from .reconcile import base_site
from .rescue import is_rescue_snapshot
from .stale import is_identity_marked
from .unmask import DecisionAction, Lexicon, SourceGrade, SpanDecision, UnmaskStatus, site_kind

__all__ = ["SINGLE_ARCHIVE_REASON", "TagRestore", "TagRestoreItem", "restore_censored_tags", "source_tags"]

SINGLE_ARCHIVE_REASON = "只有一个第三方收录站给了这个类别, 没有第二个来源, 不补"

_NOT_EVIDENCE = frozenset({SiteName.LOCAL_NFO})
# 类别证据的强弱: 片商官网 > DMM 系自己的类别 > 两个以上收录站 > 一个收录站.
_RANK = {SourceGrade.MAKER: 0, SourceGrade.STORE: 1, SourceGrade.ARCHIVE: 2, SourceGrade.ARCHIVE_SINGLE: 3}


class TagRestoreItem(BaseModel):
    """一个被删的类别: 补没补、补了什么写法、哪些来源给了."""

    status: UnmaskStatus
    """``applied`` 已补进标签 (证据强弱看 ``grade``). ``review`` 只有一个第三方收录站给了 (``archive_single``), 没补, 等第二个来源."""
    code: str
    """JavLibrary 类别代码."""
    tag: str
    """补进 (或建议补进) 标签的写法: 证据最强那个来源的原写法."""
    grade: SourceGrade
    sources: dict[str, str]
    """来源 → 它给的标签写法."""
    reason: str = ""
    manual: bool = False
    """按人工判定定的 (``kept`` = 人工定为不补)."""


class TagRestore(BaseModel):
    original: list[str]
    tags: list[str]
    """补过之后的标签 (还没过类别收敛)."""
    items: list[TagRestoreItem]
    lexicon_version: str = ""

    @property
    def pending(self) -> int:
        return sum(1 for item in self.items if item.status is UnmaskStatus.REVIEW)


def source_tags(raw: Mapping[str, Mapping[str, object]], own: str | None) -> dict[str, list[str]]:
    """``raw`` 快照里可以当证据的标签: 去掉标签自己的来源、旧 NFO 与兜底来源 (第三段的结果不当证据)."""
    out: dict[str, list[str]] = {}
    for key, snapshot in raw.items():
        if (
            key == own
            or base_site(key) in _NOT_EVIDENCE
            or is_rescue_snapshot(key, snapshot)
            or is_identity_marked(snapshot)  # 被排除 / 身份未定的站可能是另一部片
        ):
            continue
        tags = snapshot.get("tags")
        if isinstance(tags, list):
            names = [tag for tag in tags if isinstance(tag, str) and tag]
            if names:
                out[key] = names
    return out


def _grade(sites: Sequence[str]) -> SourceGrade:
    kinds = {site_kind(site) for site in sites}
    if SourceGrade.MAKER in kinds:
        return SourceGrade.MAKER
    if SourceGrade.STORE in kinds:
        return SourceGrade.STORE
    archives = sum(1 for site in sites if site_kind(site) is SourceGrade.ARCHIVE)
    return SourceGrade.ARCHIVE if archives >= 2 else SourceGrade.ARCHIVE_SINGLE


def restore_censored_tags(
    tags: Sequence[str],
    others: Mapping[str, Sequence[str]],
    codes: Mapping[str, str | None],
    lexicon: Lexicon,
    decisions: Mapping[str, SpanDecision] | None = None,
) -> TagRestore | None:
    """补回 ``tags`` 缺的敏感类别. ``others`` = 来源 → 它的标签 (见 ``source_tags``); ``codes`` = 标签 → 类别代码.
    ``decisions`` = 类别代码 → 人工判定 (不补 ``SKIP_CATEGORY``、补上 ``APPLY_CATEGORY``; 同组任一代码对上即算, 不补优先).

    没有可补、没有待审也没有人工判定过的类别时返回 ``None``.
    """
    have = {codes.get(tag) for tag in tags}
    added: list[str] = []
    items: list[TagRestoreItem] = []
    for group in lexicon.censored_genres:
        if have.intersection(group):
            continue
        # 同组的几个代码是同一回事 (レイプ / 強姦), 一起算证据. 每个站 (r18dev 与 r18dev:zh_cn 这类变体按站名合并)
        # 只算一票, 记它给的第一个写法.
        sites: dict[str, str] = {}
        for source, names in others.items():
            for name in names:
                if codes.get(name) in group:
                    sites.setdefault(base_site(source), name)
                    break
        if not sites:
            continue
        grade = _grade(list(sites))
        best = min(sites, key=lambda site: (_RANK[site_kind(site)], site))
        code = codes[sites[best]]
        assert code is not None
        skipped = any(
            (decision := (decisions or {}).get(c)) is not None and decision.action is DecisionAction.SKIP_CATEGORY
            for c in group
        )
        if skipped:
            items.append(
                TagRestoreItem(
                    status=UnmaskStatus.KEPT,
                    code=code,
                    tag=sites[best],
                    grade=grade,
                    sources=dict(sorted(sites.items())),
                    reason="人工定为不补",
                    manual=True,
                )
            )
            continue
        applied_by_hand = any(
            (decision := (decisions or {}).get(c)) is not None and decision.action is DecisionAction.APPLY_CATEGORY
            for c in group
        )
        if applied_by_hand:
            items.append(
                TagRestoreItem(
                    status=UnmaskStatus.APPLIED,
                    code=code,
                    tag=sites[best],
                    grade=grade,
                    sources=dict(sorted(sites.items())),
                    reason="人工定为补上",
                    manual=True,
                )
            )
            added.append(sites[best])
            continue
        if grade is SourceGrade.ARCHIVE_SINGLE:
            items.append(
                TagRestoreItem(
                    status=UnmaskStatus.REVIEW,
                    code=code,
                    tag=sites[best],
                    grade=grade,
                    sources=dict(sorted(sites.items())),
                    reason=SINGLE_ARCHIVE_REASON,
                )
            )
            continue
        items.append(
            TagRestoreItem(
                status=UnmaskStatus.APPLIED,
                code=code,
                tag=sites[best],
                grade=grade,
                sources=dict(sorted(sites.items())),
            )
        )
        added.append(sites[best])
    if not items:
        return None
    return TagRestore(original=list(tags), tags=[*tags, *added], items=items, lexicon_version=lexicon.version)
