"""演员冲突只看网上来源 (用户 2026-12-17 定: 旧 NFO 不是可靠来源, 单独不算证据, 不拿它兜底).

网上有名单时 (过滤占位名、去掉男演员后, 网上合并名单不为空) 演员名单一律按网上定, 不问大模型, 也不再有「保留 NFO」/「并集」:
规则裁决 ``Ruling(rule=True)`` 选 ``ONLINE``, 理由写明依据「旧 NFO 不作依据, 按网上名单」. 同时整理网上名单本身:

- **括号旧名**: 网上写成 ``新名（旧名）`` 的, 括号里是人名 (不是读音、年龄 / 「仮名」之类注记) 就保留这个写法交给写库层
  (``facet_helpers.resolve_actor_names``: 展示名取括号外, 旧名并入该演员的别名, 走现有别名 / 身份机制, 不另造一套); 括号里不是人名的在这里去掉.
- **各站写法不一**: 同一个人各站写法不同 (身份已认定是同一人: 演员库实体、别名、站点把两个写法写在同一条目里) 时, 取各站点组里
  最多的写法. 同一站点组 (dmm 与 r18dev 一组) 只算一票; 旧 NFO 不计票; 平票或当前写法不在各站原写法里 (已被演员库换成规范名) 时不动.

旧 NFO 独有的人不在这里处理: 筛选 (``conflict_rules.screen_legacy_actors``) 已把他们去掉并留记录, 名单只取网上. 只有一个站点组写过、
没进合并名单的人由共演补充 (``actor_merge.find_extra_costars``, 按站点组数核实, 旧 NFO 不算来源) 接手.
"""

import dataclasses
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from ..aggregate.actor_merge import (
    NON_INDEPENDENT_SITES,
    ActorEntity,
    is_alias_note,
    is_trans_film,
    protected_names_from_marks,
    screen_male_actors,
    site_group,
)
from ..aggregate.engine import ACTORS_UNKNOWN_NOTE, FEMALE_UNKNOWN_NOTE
from ..aggregate.reconcile import FieldComparison, base_site
from ..crawlers.models import FilmActor
from ..enums import MetadataField
from ..llm.adjudicator import AUTO_RULE_PREFIX, Choice, Ruling
from ..parsing.actor_name import normalize_actor_name, split_actor_aliases
from ..parsing.placeholder import is_placeholder
from ..utils.name_key import match_key
from .conflict_rules import RuleContext, _identity_matcher

ONLINE_ONLY_BASIS = "旧 NFO 不作依据, 按网上名单"
NOTE_ALIAS_SPLIT = "actor_alias_split"
NOTE_WRITING = "actor_writing"
NOTE_NOT_A_NAME = "actor_bracket_ignored"
"""写进 ``field_notes["actors"]`` (第二层 ``steps``) 的前缀, 后接 ``:<说明>``."""
ONLINE_ONLY_KEY = "_actors_online_only"
"""判定行 ``evidence`` 里记「名单按网上定」的整理说明 (与 ``field_notes`` 里的 notes 同一份内容, 三条路径 (刮削 / 重试 / 重审) 都写); 不算站点证据."""

_KANA_ONLY = re.compile(r"[぀-ゟー\s・]+")
_HAS_KANJI = re.compile(r"[一-鿿]")


def is_reading(head: str, inner: str, known: Mapping[str, ActorEntity] | None = None) -> bool:
    """括号里是不是读音: 平假名写的、括号外有汉字, 且演员库里没有这个名字 (有就是一个真艺名, 如 ``三上悠亜（みかみゆあ）`` 之类库里认得的别名)."""
    if not _KANA_ONLY.fullmatch(inner) or not _HAS_KANJI.search(head):
        return False
    entity = (known or {}).get(inner)
    return not (entity is not None and entity.ids)


def tidy_brackets(name: str, known: Mapping[str, ActorEntity] | None = None) -> tuple[str, list[str], list[str]]:
    """一个网上名单条目 -> (整理后的条目, 括号里的旧名, 不是人名所以丢弃的括号内容).

    整理后的条目: 括号里有人名时仍写成 ``新名（旧名、...）`` (写库层据此建别名), 没有就只剩括号外的名字. 口径与全库一致, 不看是哪批片.
    """
    text = normalize_actor_name(name)
    head, aliases = split_actor_aliases(text)
    if not aliases:
        return name, [], []
    real = [a for a in aliases if not is_alias_note(a) and not is_reading(head, a, known)]
    ignored = [a for a in aliases if a not in real]
    if not real:
        return head, [], ignored
    return f"{head}（{'、'.join(real)}）", real, ignored


@dataclass(frozen=True)
class OnlineOnly:
    ruling: Ruling
    online: list[str]
    """整理后的网上名单 (去占位名、男演员, 括号整理, 写法取多数)."""
    aliases: dict[str, list[str]] = field(default_factory=dict)
    """括号里的旧名: 括号外的名字 -> 旧名."""
    rewritten: dict[str, str] = field(default_factory=dict)
    """写法取多数而改掉的: 原写法 -> 多数写法."""
    ignored: dict[str, list[str]] = field(default_factory=dict)
    """括号里不是人名 (读音、注记) 所以没拆的: 括号外的名字 -> 内容."""
    removed: list[str] = field(default_factory=list)
    """从网上名单里去掉的占位名与男演员."""
    unknown: str | None = None
    """整理后网上名单为空时的原因标记: 只有男演员 ``female_unknown``, 其余 (只有占位名) ``actors_unknown``; 名单有人时为 ``None``."""

    @property
    def notes(self) -> list[str]:
        out = [self.unknown] if self.unknown else []
        out += [f"{NOTE_ALIAS_SPLIT}:{name}={'、'.join(olds)}" for name, olds in self.aliases.items()]
        out += [f"{NOTE_WRITING}:{old}->{new}" for old, new in self.rewritten.items()]
        out += [f"{NOTE_NOT_A_NAME}:{name}={'、'.join(items)}" for name, items in self.ignored.items()]
        return out


def _names(value: object) -> list[str]:
    return [n for n in value if isinstance(n, str)] if isinstance(value, list) else []


def _snapshot_actors(snapshots: Mapping[str, object]) -> list[tuple[str, list[FilmActor]]]:
    out: list[tuple[str, list[FilmActor]]] = []
    for key, snap in snapshots.items():
        if base_site(key) in NON_INDEPENDENT_SITES or not isinstance(snap, dict):
            continue
        actors = [
            FilmActor.model_validate({"name": a["name"], **({"gender": a["gender"]} if "gender" in a else {})})
            for a in snap.get("actors") or []
            if isinstance(a, dict) and isinstance(a.get("name"), str)
        ]
        if actors:
            out.append((key, actors))
    return out


def _screened_males(snapshots: Mapping[str, object], identity: Mapping[str, ActorEntity]) -> list[str]:
    """网上一侧的男演员, 与刮削同一口径 (``screen_male_actors``: 来源标男 / 两个站点组标男 / 演员库确认; 受保护的 (``[TS]`` 标记、演员库 ``protected``)、
    一站标男另一站标女、变性题材片里没确认的都保留)."""
    sources = _snapshot_actors(snapshots)
    snaps = [s for s in snapshots.values() if isinstance(s, dict)]
    marks = [m for s in snaps for m in (s.get("placeholder_values") or {}).get("actor_marks", [])]
    texts = [t for s in snaps for t in (*(s.get("tags") or []), s.get("title") or "") if isinstance(t, str)]
    screen = screen_male_actors(
        sources, identity, marked=protected_names_from_marks(marks), trans_film=is_trans_film(texts)
    )
    return list(screen.removed)


async def online_actor_list(online: object, ctx: RuleContext | None) -> tuple[list[str], list[str]]:
    """网上合并名单去掉占位名 -> (剩下的, 去掉的). 男演员另由 ``online_only_decision`` 在有各站快照时按 ``screen_male_actors`` 去 (刮削路径的名单聚合时已筛过)."""
    names = _names(online)
    placeholders = [n for n in names if is_placeholder(split_actor_aliases(n)[0])]
    return [n for n in names if n not in placeholders], placeholders


def _old_keys(entry: str) -> set[str]:
    """条目括号里的名字的比对键."""
    return {k for a in split_actor_aliases(normalize_actor_name(entry))[1] if (k := match_key(a))}


def _vote_writing(
    person: str,
    lists: Mapping[str, Sequence[str]],
    same,
    olds_from: Sequence[str] = (),
) -> tuple[str, dict[str, int]] | None:
    """这个人 (括号外的名字) 在各站点组原写法里的票数: (得票最多的写法, 写法 -> 票数); 没有站点写过时 None.

    每个站点组一票: 组内第一个同一人的条目的括号外写法. 平票取最先出现 (来源顺序) 的写法."""
    counts: dict[str, int] = {}
    seen_groups: set[str] = set()
    # 在任何来源 (含网上名单这一条) 里写在括号里的名字是旧名 / 别名: 现艺名是括号外的那个 (用户 12-16 定署名用现艺名), 旧名不参与竞选.
    olds = {k for entry in (*olds_from, *(e for names in lists.values() for e in names)) for k in _old_keys(entry)}
    for key, names in lists.items():
        if base_site(key) in NON_INDEPENDENT_SITES:
            continue
        group = site_group(key)
        if group in seen_groups:
            continue
        for entry in names:
            outer = split_actor_aliases(normalize_actor_name(entry))[0]
            if outer and same(person, entry) and match_key(outer) not in olds:
                counts[outer] = counts.get(outer, 0) + 1
                seen_groups.add(group)
                break
    if not counts:
        return None
    best = max(counts, key=lambda w: counts[w])  # max 取第一个最大值: 字典按首次出现排序
    return best, counts


async def online_only_decision(
    c: FieldComparison,
    ctx: RuleContext | None,
    site_lists: Mapping[str, Sequence[str]],
    *,
    written_lists: Mapping[str, Sequence[str]] | None = None,
    dropped: Sequence[str] = (),
    snapshots: Mapping[str, object] | None = None,
) -> OnlineOnly | None:
    """演员冲突: 按网上名单定 (见模块说明). 不适用 (不是演员、没有旧 NFO、网上一侧什么都没有) 返回 None.

    网上一侧整理后为空 (只有占位名 / 只有男演员) 而旧 NFO 有名单时, 照样是规则裁决: 名单留空 (旧 NFO 不作依据), ``unknown`` 记原因
    (只有男演员 ``female_unknown``, 只有占位名 ``actors_unknown``).
    ``snapshots`` 是各站原始快照 (重试 / 重审路径给; 刮削路径的名单聚合时已筛过男演员, 不给): 给了就按 ``screen_male_actors`` 再去网上一侧的男演员.
    ``dropped`` 是筛选已去掉的旧 NFO 独有的人 (写进理由, 用户在审核页选「保留 NFO」能恢复).
    """
    if c.field is not MetadataField.ACTORS or not _names(c.nfo):
        return None
    online, removed = await online_actor_list(c.online, ctx)
    lists = written_lists if written_lists is not None else site_lists
    # 身份一并查快照里的名字 (各站写法可能与合并名单不同, 受保护 / 确认是男的信息挂在实体上)
    snapshot_names = [a.name for _key, actors in _snapshot_actors(snapshots or {}) for a in actors]
    matcher = await _identity_matcher(ctx, [], online, {**lists, "_snapshots": snapshot_names})
    known = dict(matcher.identity) if hasattr(matcher, "identity") else {}
    if snapshots is not None and online:
        males = _screened_males(snapshots, known)
        gone = [n for n in online if any(n == m or matcher.same(n, m) for m in males)]
        online = [n for n in online if n not in gone]
        removed = [*removed, *gone]
    if not online:
        if not removed:
            return None
        only_males = any(not is_placeholder(split_actor_aliases(n)[0]) for n in removed)
        unknown = FEMALE_UNKNOWN_NOTE if only_males else ACTORS_UNKNOWN_NOTE
        what = "只有男演员" if only_males else "只有占位名"
        parts = [ONLINE_ONLY_BASIS, f"网上名单{what} ({'、'.join(removed)}), 名单留空 ({unknown})"]
        if dropped:
            parts.insert(1, f"旧 NFO 独有的 {'、'.join(dropped)} 已去掉")
        ruling = Ruling(
            choice=Choice.ONLINE, confidence=1.0, rule=True, reason=f"{AUTO_RULE_PREFIX} {'; '.join(parts)}"
        )
        return OnlineOnly(ruling=ruling, online=[], removed=removed, unknown=unknown)
    tidy: list[str] = []
    aliases: dict[str, list[str]] = {}
    ignored: dict[str, list[str]] = {}
    for name in online:
        entry, olds, bad = tidy_brackets(name, known)
        head = split_actor_aliases(normalize_actor_name(entry))[0]
        if olds:
            aliases[head] = olds
        if bad:
            ignored[head] = bad
        tidy.append(entry)
    # 各站写法取多数
    rewritten: dict[str, str] = {}
    result: list[str] = []
    for entry in tidy:
        head = split_actor_aliases(normalize_actor_name(entry))[0]
        voted = _vote_writing(head, lists, matcher.same, tidy)
        if voted is not None:
            best, counts = voted
            # 当前写法不在票里 (别处把它写在括号里 = 旧名, 或没有站点这样写过): 直接采用得票最多的现名写法.
            if best != head and (head not in counts or counts[best] > counts[head]):
                tail = entry[len(head) :] if entry.startswith(head) else ""
                taken = {split_actor_aliases(normalize_actor_name(e))[0] for e in tidy}
                if best not in taken and match_key(best):
                    rewritten[head] = best
                    entry = f"{best}{tail}"
                    if head in aliases:
                        aliases[best] = aliases.pop(head)
                    if head in ignored:
                        ignored[best] = ignored.pop(head)
        result.append(entry)
    parts = [ONLINE_ONLY_BASIS]
    if dropped:
        parts.append(f"旧 NFO 独有的 {'、'.join(dropped)} 已去掉")
    if removed:
        parts.append(f"网上名单里的 {'、'.join(removed)} (占位名 / 男演员) 不收")
    if aliases:
        parts.append("括号旧名记为别名: " + "; ".join(f"{n}={'、'.join(o)}" for n, o in aliases.items()))
    if rewritten:
        parts.append("各站写法不一, 取多数写法: " + "; ".join(f"{o}->{n}" for o, n in rewritten.items()))
    ruling = Ruling(choice=Choice.ONLINE, confidence=1.0, rule=True, reason=f"{AUTO_RULE_PREFIX} {'; '.join(parts)}")
    return OnlineOnly(
        ruling=ruling, online=result, aliases=aliases, rewritten=rewritten, ignored=ignored, removed=removed
    )


def apply_online_only(c: FieldComparison, decision: OnlineOnly) -> FieldComparison:
    """判定用的比对: 网上一侧换成整理后的名单 (取值与判定行的 ``online_value`` 都用它)."""
    return dataclasses.replace(c, online=decision.online)
