"""旧 NFO 字段冲突的固定规则: 能按规则定的不转人工. 目前只有演员一项 (用户定: NFO 的演员只收女演员, 旧 NFO 的名单是整理过的).

**(fork, 2026-12-17) 演员只看网上来源**: 网上有名单 (去占位名、男演员后不为空) 时, 演员名单在这些规则之前就按网上定 (``actor_online.online_only_decision``,
规则裁决选 ONLINE, 旧 NFO 不作依据), 不再进下面的规则 1 / 兜底规则 2、3 (它们只在没有经过那一步的调用里用到, 不会再「保留 NFO」于刮削 / 重试 / 重审的主流程).

- **规则 1 (先于大模型)**: 两边写法不同的演员, 在库里演员别名表里是同一人, 归一后两边名单相同 -> 保留 NFO.
  只按名字本身 (不拆括号) 比对: 网上的「新名（旧名）」信息更全, 仅靠括号旧名才对上的不在模型之前定, 交给模型.
- **兜底规则 (后于大模型)**: 只在大模型判「无法判断」或把握低于门槛时才用, 绝不改写大模型已经定下的裁决; 且仅限两边演员有交集:
  - 规则 2: 网上演员名单恰好只有一个站点 (同站多语言算一站) 给出 -> 保留 NFO;
  - 规则 3: 与 NFO 名单一致 (别名归一后) 的站点数不少于不一致的站点数 (且至少一个) -> 保留 NFO.
  - 同一人、仅靠括号里的旧名对上: 网上有人写成「新名（旧名）」而 NFO 对应的人没带括号 -> 选 ONLINE (信息更全);
    反过来 NFO 带括号、网上只有旧名或新名 -> 保留 NFO; 两边各有一人带括号则不按此条定, 接着看规则 2、3.
  两边演员完全不重合、或 NFO 里的演员按演员库 / 来源性别全是男的, 不套规则 2、3 (留给身份判断 / 人工).

- **带打码的旧 NFO 简介 (先于大模型)**: 旧 NFO 的简介里有打码 (多半是照打码的日文译的), 而网上的日文简介:
  没有打码、或打码都能还原 -> 选 ONLINE, 随后按还原后的原文重译; 还有定不下的打码 -> 留待人工, 期间沿用 NFO, 不问大模型.
  网上没有简介时两边不冲突 (只有 NFO), 不到这里. 关闭打码还原时不用这条.

- **旧 NFO 独有的演员 (比对之前先筛, ``screen_legacy_actors``, 台账 Q178)**: 旧 NFO 名单里的人, 必须是网上合并名单 (聚合结果) 里的某个人
  (名字、括号旧名、演员别名表认作同一人都算) 才进比对. 只有两种情形不筛掉:
  - 网上没有任何站给出演员名单 (或合并名单为空): 旧 NFO 的人不采用 (用户 12-17 定): 名单留空、标 ``actors_unknown`` (``legacy_nfo.apply_import``), 完整度的「演员」项能筛出来;
  - 旧 NFO 的人与网上名单一个都对不上: 多半不是同一部片, 留给身份核对, 不在这里改名单.
  其余的 (有站给了名单、名单里却没有这个人; 哪怕某一站单独给过, 合并时没被采用) 一律去掉 (旧 NFO 不是独立来源, 单独不算证据, 要另一个独立站点组佐证才留;
  留记录, 采纳过的人保留): 有官方名单 (``actor_merge.has_official_list``) 时按 ``LEGACY_ONLY_ACTOR_POLICY_OFFICIAL`` (用户 2026-12-15 定), 没有官方名单、
  只有聚合站给了名单时按 ``LEGACY_ONLY_ACTOR_POLICY`` (用户 2026-12-16 第六批改成同样去掉, 原为 ``pending`` 转人工待审). 去掉之后剩下的旧 NFO 演员
  都已在网上名单里 (``LegacyActorScreen.covered``) 就直接采用网上名单 (规则裁决, 不问大模型). 只有一个站点组写过的人由共演补充
  (``find_extra_costars`` 按站点组数核实) 接手, 不在字段冲突里重复审.

规则裁决带 ``Ruling.rule = True``: 状态为「自动裁决」、不记把握度, 理由以 ``AUTO_RULE_PREFIX`` 开头写明依据.
保留 NFO 只保留名单, 不会把网上的名字加进来, 所以「只收女演员」不受影响.
"""

import dataclasses
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..aggregate.actor_merge import (
    OFFICIAL_ACTOR_SITES,
    ActorEntity,
    costar_matcher,
    costar_pieces,
    has_official_list,
    site_group,
)
from ..aggregate.reconcile import ALIAS_SAME_REASON, FieldComparison, FieldValue, actor_name_variants, base_site
from ..aggregate.unmask import has_word_mask
from ..crawlers.models import FilmActor
from ..enums import ActorGender, MetadataField
from ..llm.adjudicator import AUTO_RULE_PREFIX, Choice, Ruling
from ..performer_flag.kinds import FlagLevel
from ..utils.name_key import match_key

type ActorIds = Callable[[Collection[str]], Awaitable[Mapping[str, int]]]
"""名字 → 演员 id (展示名或唯一别名命中; 无命中或歧义的名字不返回)."""
type ActorIdentity = Callable[[Collection[str]], Awaitable[Mapping[str, ActorEntity]]]
"""名字 → 演员库实体 (展示名与别名命中的 id 合并, 与聚合同一口径: ``ScrapeHandler._load_actor_identity``)."""
type ActorKeyIds = Callable[[Collection[str]], Awaitable[Mapping[str, frozenset[int]]]]
"""名字比对键 (``match_key``) -> 演员库里展示名或别名的比对键与它相同的演员 id: 名字只差繁简 / 全半角时仍认得出 (``绀野光`` 与别名 ``紺野光``)."""
type ActorGenders = Callable[[Sequence[str]], Awaitable[Mapping[str, ActorGender]]]
type ActorLinks = Callable[[Sequence[tuple[str, str]]], Awaitable[Mapping[tuple[str, str], str]]]
"""(名字甲, 名字乙) -> 同一人的强证据 (``provider_id`` / ``identity_record``, ``Repository.actor_strong_links``); 没有强证据的不返回."""
type ActorMales = Callable[[Sequence[str]], Awaitable[Collection[str]]]
"""名字 -> 其中有男性证据的名字 (演员库性别与全库影片快照的男性标注, ``Repository.actor_male_names``): 「NFO 只收女演员」用."""


def genders_from_raw(raw: Mapping[str, Any]) -> dict[str, ActorGender]:
    """各站快照里演员的性别 (与刮削写入 ``Actor.gender`` 空位同一来源)."""
    genders: dict[str, ActorGender] = {}
    for snapshot in raw.values():
        actors = snapshot.get("actors") if isinstance(snapshot, dict) else None
        for actor in actors or []:
            if not isinstance(actor, dict):
                continue
            try:
                gender = ActorGender(actor.get("gender"))
            except ValueError:
                continue
            name = actor.get("name")
            if isinstance(name, str) and gender != ActorGender.UNKNOWN:
                genders.setdefault(name, gender)
    return genders


@dataclass
class RuleContext:
    actor_ids: ActorIds | None = None
    actor_genders: ActorGenders | None = None
    raw_genders: Mapping[str, ActorGender] = field(default_factory=dict)
    """本片各站快照里的演员性别."""
    plot_unresolved: int | None = None
    """网上日文简介还原后仍定不下的打码处数 (``unmask.unresolved_masks``); None = 没开还原或网上简介不是日文, 不套简介规则."""
    actor_key_ids: ActorKeyIds | None = None
    actor_identity: ActorIdentity | None = None
    """旧 NFO 演员筛选认人用 (``screen_legacy_actors``); None 时只按名字写法."""
    actor_links: ActorLinks | None = None
    """UNION 去重分级用: 只有强证据才直接去重 (``tidy_actor_decision``); None 时只认站点原写法里的括号旧名."""
    actor_males: ActorMales | None = None
    """最终名单的女演员过滤用 (``tidy_actor_decision``); None 时只认 ``raw_genders``."""


def _names(value: FieldValue | None) -> list[str]:
    return [n for n in value if isinstance(n, str)] if isinstance(value, list) else []


def _key(name: str, ids: Mapping[str, int]) -> str:
    actor_id = ids.get(name)
    return f"#{actor_id}" if actor_id is not None else match_key(name)


type Groups = list[set[str]]
"""每个演员名一组比对键 (名字本身与括号里的旧名 / 别名, 与 ``narrow`` 同一套拆法): ``新名（旧名）`` 与 ``旧名`` 能对上."""


def _groups(value: FieldValue | None, ids: Mapping[str, int]) -> Groups:
    return [{_key(v, ids) for v in actor_name_variants(n)} for n in _names(value)]


def _plain_groups(value: FieldValue | None, ids: Mapping[str, int]) -> Groups:
    """只按名字本身 (不拆括号) 的比对键."""
    return [{_key(n, ids)} for n in _names(value)]


def _overlap(a: Groups, b: Groups) -> bool:
    return any(x & y for x in a for y in b)


def _same_people(a: Groups, b: Groups) -> bool:
    """两份名单每个人都能在对方找到同一人 (别名归一后相同)."""
    return bool(a) and bool(b) and all(any(x & y for y in b) for x in a) and all(any(x & y for x in a) for y in b)


def _all_names(c: FieldComparison) -> set[str]:
    names = {*_names(c.nfo), *_names(c.online), *(n for v in c.evidence.values() for n in _names(v))}
    return {v for n in names for v in actor_name_variants(n)} | names


def _rule(reason: str) -> Ruling:
    return Ruling(choice=Choice.NFO, confidence=1.0, rule=True, reason=f"{AUTO_RULE_PREFIX} {reason}")


def alias_rule(c: FieldComparison, ids: Mapping[str, int]) -> Ruling | None:
    """规则 1: 别名归一后两边名单相同 -> 保留 NFO. 括号里的旧名不参与 (那种留给模型, 模型没定下时由兜底规则选 ONLINE)."""
    nfo_groups, online_groups = _plain_groups(c.nfo, ids), _plain_groups(c.online, ids)
    if not _same_people(nfo_groups, online_groups):
        return None
    pairs = [
        f"{a} = {b}"
        for a in _names(c.nfo)
        for b in _names(c.online)
        if a != b and _overlap(_plain_groups([a], ids), _plain_groups([b], ids))
    ]
    return _rule(f"{ALIAS_SAME_REASON} ({'; '.join(pairs)}), 保留 NFO")


def online_superset_rule(
    c: FieldComparison, ids: Mapping[str, int], genders: Mapping[str, ActorGender]
) -> Ruling | None:
    """规则 1b: 网上名单完整包含旧 NFO 的全部演员、只是多出若干位 -> 采用网上 (旧 NFO 不是可靠来源, 漏人很常见).

    「同一人」与规则 1 / 兜底规则同一口径: 演员 id 优先, 其次名字及括号旧名的比对键. NFO 里每个人都要在网上
    名单里找到, 网上又至少多出一人; 否则 (NFO 有网上没有的人) 不适用, 照旧交给大模型.

    「NFO 不全是男演员」这个前提沿用 ``fallback_rule``: 旧 NFO 只收女演员, 名单全是男演员说明人物类别本身
    就对不上 (不是「网上多出若干位」), 不能按漏人处理, 留给大模型和人工.
    """
    nfo_names = _names(c.nfo)
    if not nfo_names or all(genders.get(n) == ActorGender.MALE for n in nfo_names):
        return None
    nfo_groups, online_groups = _groups(c.nfo, ids), _groups(c.online, ids)
    if not all(any(x & y for y in online_groups) for x in nfo_groups):
        return None
    covered = [any(x & y for x in nfo_groups) for y in online_groups]
    extra = [n for n, hit in zip(_names(c.online), covered, strict=True) if not hit]
    if not extra:
        return None
    pairs = [
        f"{a} = {b}"
        for a in nfo_names
        for b in _names(c.online)
        if a != b and _overlap(_groups([a], ids), _groups([b], ids))
    ]
    same = f"; 旧 NFO 与网上写法不同的同一人: {'; '.join(pairs)}" if pairs else ""
    return Ruling(
        choice=Choice.ONLINE,
        confidence=1.0,
        rule=True,
        reason=f"{AUTO_RULE_PREFIX} 网上名单完整包含旧 NFO 的全部演员, 只多出 {'、'.join(extra)} (旧 NFO 漏人), 采用网上{same}",
    )


def _bracket_sides(nfo: list[str], online: list[str], ids: Mapping[str, int]) -> tuple[bool, bool]:
    """(网上有人带括号别名而 NFO 对应的人没带, NFO 有人带括号别名而网上对应的人没带)."""

    def richer(side: list[str], other: list[str]) -> bool:
        for name in side:
            variants = actor_name_variants(name)
            if len(variants) < 2:
                continue
            keys = {_key(v, ids) for v in variants}
            if any(
                len(actor_name_variants(o)) < 2 and keys & {_key(v, ids) for v in actor_name_variants(o)} for o in other
            ):
                return True
        return False

    return richer(online, nfo), richer(nfo, online)


def fallback_rule(c: FieldComparison, ids: Mapping[str, int], genders: Mapping[str, ActorGender]) -> Ruling | None:
    """规则 2 / 3 (大模型没定下时的兜底); 不满足前提返回 None."""
    nfo_names = _names(c.nfo)
    if nfo_names and all(genders.get(n) == ActorGender.MALE for n in nfo_names):
        return None
    nfo_groups = _groups(c.nfo, ids)
    if not _overlap(nfo_groups, _groups(c.online, ids)):
        return None
    if _same_people(nfo_groups, _groups(c.online, ids)):
        # 只因括号里的旧名才对上 (不然规则 1 早已定): 同一人, 看哪边带「新名（旧名）」, 选信息更全的一边.
        online_richer, nfo_richer = _bracket_sides(_names(c.nfo), _names(c.online), ids)
        if online_richer and not nfo_richer:
            return Ruling(
                choice=Choice.ONLINE, confidence=1.0, rule=True, reason=f"{AUTO_RULE_PREFIX} 同一人, 网上名单带新艺名"
            )
        if nfo_richer and not online_richer:
            return _rule("同一人, NFO 名单带新艺名")
    by_site: dict[str, list[Groups]] = {}
    for source, value in c.evidence.items():
        if isinstance(value, list):
            by_site.setdefault(base_site(source), []).append(_groups(value, ids))
    if len(by_site) == 1:
        origin = next(iter(by_site))
        return _rule(f"演员只有 {origin} 一个来源与旧 NFO 冲突, 保留 NFO")
    agree = {site for site, lists in by_site.items() if any(_same_people(nfo_groups, g) for g in lists)}
    if agree and len(agree) >= len(by_site) - len(agree):
        return _rule(
            f"{'、'.join(sorted(agree))} 的演员与旧 NFO 一致 (一致 {len(agree)} 站, 不一致 {len(by_site) - len(agree)} 站), 保留 NFO"
        )
    return None


def masked_plot_rule(c: FieldComparison, unresolved: int | None) -> Ruling | None:
    """旧 NFO 简介带打码时按网上日文简介能否还原定: 都能 -> 选网上 (重译); 不能 -> 留待人工. 不适用返回 None."""
    if (
        c.field is not MetadataField.PLOT
        or unresolved is None
        or not isinstance(c.nfo, str)
        or not has_word_mask(c.nfo)
    ):
        return None
    if unresolved == 0:
        return Ruling(
            choice=Choice.ONLINE,
            confidence=1.0,
            rule=True,
            reason=f"{AUTO_RULE_PREFIX} 旧 NFO 简介带打码, 网上日文简介没有定不下的打码, 改用网上并按还原后的原文重译",
        )
    return Ruling(
        choice=Choice.UNDECIDED,
        confidence=0.0,
        rule=True,
        reason=f"{AUTO_RULE_PREFIX} 旧 NFO 简介带打码, 网上日文简介还有 {unresolved} 处打码定不下, 留待人工 (期间沿用 NFO)",
    )


async def _rule_genders(c: FieldComparison, ctx: RuleContext) -> dict[str, ActorGender]:
    """演员库性别 + 本片各站快照里的性别 (与 ``apply_fallback_rules`` 同一取法)."""
    names = _all_names(c)
    genders = dict(await ctx.actor_genders(sorted(names))) if ctx.actor_genders is not None else {}
    genders.update({n: g for n, g in ctx.raw_genders.items() if n not in genders or genders[n] == ActorGender.UNKNOWN})
    return genders


async def apply_conflict_rules(
    conflicts: Sequence[FieldComparison], ctx: RuleContext | None
) -> tuple[dict[MetadataField, Ruling], list[FieldComparison]]:
    """先于大模型的规则 (规则 1、带打码的旧 NFO 简介). 返回 (按规则定下的裁决, 仍要交给大模型的冲突)."""
    decided: dict[MetadataField, Ruling] = {}
    remaining: list[FieldComparison] = []
    for c in conflicts:
        ruling: Ruling | None = None
        if c.field is MetadataField.ACTORS and ctx is not None and ctx.actor_ids is not None:
            names = _all_names(c)
            ids = await ctx.actor_ids(names)
            ruling = alias_rule(c, ids)
            if ruling is None:
                ruling = online_superset_rule(c, ids, await _rule_genders(c, ctx))
        elif c.field is MetadataField.PLOT and ctx is not None:
            ruling = masked_plot_rule(c, ctx.plot_unresolved)
        if ruling is None:
            remaining.append(c)
        else:
            decided[c.field] = ruling
    return decided, remaining


def needs_fallback(ruling: Ruling | None, min_confidence: float) -> bool:
    """大模型答了、但判无法判断或把握低于门槛 (请求 / 解析失败不算, 没有答复也不算)."""
    if ruling is None or ruling.failed or ruling.rule:
        return False
    return ruling.choice is Choice.UNDECIDED or ruling.confidence < min_confidence


async def apply_fallback_rules(
    asked: Sequence[FieldComparison],
    rulings: Mapping[MetadataField, Ruling],
    ctx: RuleContext | None,
    *,
    min_confidence: float,
) -> dict[MetadataField, Ruling]:
    """大模型的裁决里「无法判断 / 把握不足」的演员冲突套兜底规则; 其余裁决原样返回."""
    out = dict(rulings)
    if ctx is None:
        return out
    for c in asked:
        if c.field is not MetadataField.ACTORS or not needs_fallback(out.get(c.field), min_confidence):
            continue
        names = _all_names(c)
        ids = await ctx.actor_ids(names) if ctx.actor_ids is not None else {}
        genders = dict(await ctx.actor_genders(sorted(names))) if ctx.actor_genders is not None else {}
        genders.update(
            {n: g for n, g in ctx.raw_genders.items() if n not in genders or genders[n] == ActorGender.UNKNOWN}
        )
        ruling = fallback_rule(c, ids, genders)
        if ruling is not None:
            out[c.field] = ruling
    return out


class LegacyActorPolicy(StrEnum):
    DROP = "drop"
    """去掉旧 NFO 独有的演员, 被去掉的留记录."""
    PENDING = "pending"
    """名单不动, 判定行转待审 (期间沿用旧 NFO)."""


LEGACY_ONLY_ACTOR_POLICY_OFFICIAL = LegacyActorPolicy.DROP
"""有官方名单 (dmm / r18dev 一组, 或片商官网, ``actor_merge.OFFICIAL_ACTOR_SITES``) 时, 旧 NFO 里有、名单上没有的人怎么办. 用户 2026-12-15 定: 去掉
(``DROP``), 留记录 (``NOTE_DROPPED`` 与判定行证据 / 理由). 旧 NFO 多半是 MDCx 从 javbus、javdb 抄来的, 不算独立来源: 官方名单没有的人, 只有旧 NFO
与某一个非官方站列着不够 (REAL-923: dmm、r18dev、avbase、avwiki、javlibrary 都只列 木下ひまり, javbus 与旧 NFO 多一个 那々未); 要留, 得有另一个
独立站点组 (不含官方组、不含旧 NFO) 也写过, 即 ``WRITTEN_PROTECT_MIN_GROUPS`` 的原始写法保护. 用户在共演待审里采纳过的人 (``adopted``) 照旧保留."""

LEGACY_ONLY_ACTOR_POLICY = LegacyActorPolicy.DROP
"""没有官方名单、只有聚合站 (javbus、javlibrary 等) 给了名单时的处理. 原为 ``PENDING`` (名单不动、转人工待审, 期间沿用旧 NFO); 用户 2026-12-16
(第六批) 改成与有官方名单时一样去掉: 旧 NFO 单独不算证据 (用户 12-09 / 12-10 定), 待审里这类行多半是网上名单里某人的旧艺名 / 异写 (别名表认得的已经
算同一人, 不会走到这里). 去掉的人写进判定行的证据与说明 (``NOTE_DROPPED``), 用户选「保留 NFO」能整份恢复. 已知限制: 旧 NFO 名单整份都错、而身份核对
又判成同一部片时, 这里只对「有交集」的名单起作用."""


WRITTEN_PROTECT_MIN_GROUPS = 2
"""旧 NFO 的名字被多少个站点组的原始名单写过就不进筛选 (原始写法保护). 默认 2: 旧 NFO 多半是 MDCx 从 javbus、javdb 刮来的,
只有一个站点组写过的人, 加上旧 NFO 也算不上两个独立来源, 仍进筛选 (去掉, 由共演补充核实); dmm 与 r18dev 算一组.
改成 1 则任何一个站写过都不筛."""

NOTE_DROPPED = "legacy_actor_dropped"
NOTE_PENDING = "legacy_actor_pending"
NOTE_MALE = "legacy_actor_male"
"""写进 ``field_notes["actors"]`` (第二层 ``steps``) 的前缀; 后两个后面接 ``:<名字>``."""


def _group_count_text(sites: Sequence[str]) -> str:
    """写过的站点组数 (按 ``site_group`` 数, dmm 与 r18dev 算一个): 保护要求的组数大于 2 时这里可能是「两个」「三个」."""
    n = len({site_group(site) for site in sites})
    return ("一个", "两个", "三个", "四个", "五个")[n - 1] if 1 <= n <= 5 else f"{n} 个"


@dataclass(frozen=True)
class LegacyActorScreen:
    kept: list[str]
    """进比对的旧 NFO 演员 (保序)."""
    original: list[str] = field(default_factory=list)
    """旧 NFO 的完整名单 (保序); 去掉了人时判定行靠它保留原样, 用户选「保留 NFO」能恢复."""
    unsupported: dict[str, list[str]] = field(default_factory=dict)
    """网上名单里没有的旧 NFO 演员 -> 单独给过他的站 (可空)."""
    policy: LegacyActorPolicy | None = None
    """有 ``unsupported`` 时生效的处理方式."""
    no_site_list: bool = False
    """网上没有任何站给演员名单, 旧 NFO 的名单照旧采用 (低把握)."""
    covered: bool = False
    """去掉之后剩下的 (``kept``) 旧 NFO 演员都与网上名单里的某人是同一人: 采用网上名单就是全部取舍, 不用再问大模型 (旧 NFO 单独不算证据)."""

    @property
    def dropped(self) -> bool:
        return bool(self.unsupported) and self.policy is LegacyActorPolicy.DROP

    @property
    def pending(self) -> bool:
        return bool(self.unsupported) and self.policy is LegacyActorPolicy.PENDING

    @property
    def notes(self) -> list[str]:
        """第二层 ``steps`` 用的说明."""
        if self.no_site_list:
            return []  # (fork) 网上没有名单时旧 NFO 的人不采用, 标记是 ``actors_unknown`` (``legacy_nfo.apply_import`` 写), 不再标「照旧采用」
        prefix = NOTE_DROPPED if self.dropped else NOTE_PENDING
        return [f"{prefix}:{name}" for name in self.unsupported] if self.unsupported else []

    @property
    def written_notes(self) -> dict[str, str]:
        """进筛选的名字 -> 写过情况: 站点里有人写过 (保护要求的站点组数不够) 与完全没有站写过分开写."""
        return {
            name: f"只有{_group_count_text(sites)}站点组写过（{'、'.join(sites)}）" if sites else "没有任何站写过"
            for name, sites in self.unsupported.items()
        }

    @property
    def reason(self) -> str:
        """判定行 / 待审的理由 (没有可说的返回空)."""
        if not self.unsupported:
            return ""
        parts = [f"{name} ({note})" for name, note in self.written_notes.items()]
        text = f"旧 NFO 独有的演员 {'; '.join(parts)} 不在网上名单里"
        if not self.dropped:
            return f"{text}, 待人工确认 (期间沿用旧 NFO)"
        tail = "旧 NFO 不作依据, 按网上名单, 已去掉"
        if any(self.unsupported.values()):
            tail += "; 有站点组写过的由共演补充核实"
        return f"{text}, {tail}"


async def _identity_matcher(
    ctx: RuleContext | None,
    nfo_names: Sequence[str],
    online_names: Sequence[str],
    site_lists: Mapping[str, Sequence[str]],
):
    """旧 NFO 演员筛选与最终名单去重共用的认人 (演员库实体 + 比对键 + 括号别名), 与聚合同一口径."""
    identity: Mapping[str, ActorEntity] = {}
    if ctx is not None and ctx.actor_identity is not None:
        pieces = {
            p
            for n in (*nfo_names, *online_names, *(n for lst in site_lists.values() for n in lst))
            for p in costar_pieces(n)
        }
        identity = dict(await ctx.actor_identity(pieces))
        if ctx.actor_key_ids is not None:
            by_key = await ctx.actor_key_ids({match_key(p) for p in pieces})
            for piece in pieces:
                extra = by_key.get(match_key(piece), frozenset())
                known = identity.get(piece)
                # 比对键命中多个实体 (同名异人) 不猜; 精确命中的实体已有 id 时并上 (繁简写法对上别名).
                if len(extra) == 1 and (known is None or not known.ambiguous):
                    ids = (known.ids if known is not None else frozenset()) | extra
                    identity[piece] = ActorEntity(ids=ids, gender=known.gender if known else ActorGender.UNKNOWN)
    return costar_matcher(identity, [[FilmActor(name=n) for n in nfo_names], [FilmActor(name=n) for n in online_names]])


async def screen_legacy_actors(
    nfo_names: Sequence[str],
    online_names: Sequence[str],
    site_lists: Mapping[str, Sequence[str]],
    ctx: RuleContext | None,
    *,
    policy: LegacyActorPolicy | None = None,
    written_lists: Mapping[str, Sequence[str]] | None = None,
    force: bool = False,
    adopted: Collection[str] = (),
    official_lists: Mapping[str, Sequence[str]] | None = None,
) -> LegacyActorScreen:
    """旧 NFO 名单进比对前先筛 (见模块说明). ``site_lists`` 是各站快照里的演员名单 (站键 -> 名字).

    「写过」只按原始写法数 (旧 NFO 与各站名单里的名字, 比对键归一, 含括号里的旧名), 不经演员库换名; ``written_lists`` 给了就用它数
    (含兜底站没被采用的快照: 谁写过这个名字与那个站有没有被采用无关), 没给用 ``site_lists``.
    ``force`` 关掉「旧 NFO 的人与网上名单一个都对不上就不筛」: 大模型已经把两边并起来 (``UNION``) 时, 并进来的人必须过筛.
    ``adopted`` 是用户在共演待审里采纳过的名字: 人工已经定了要他, 不转待审、不去掉 (也不因此改变「对不上就不筛」的判断).
    ``official_lists`` 是活的官方来源名单 (``actor_merge.live_official_lists``: 不含身份未定 / 降级 / 过期的快照), 用来选策略 (有官方名单才去掉,
    见 ``LEGACY_ONLY_ACTOR_POLICY_OFFICIAL``); 没给时退回 ``written`` 里官方站的名单.
    """
    names = [n for n in nfo_names if n.strip()]
    if not names:
        return LegacyActorScreen(kept=[])
    original = list(names)
    written = written_lists if written_lists is not None else site_lists
    if not online_names or not any(written.values()):
        return LegacyActorScreen(kept=names, original=original, no_site_list=True)
    matcher = await _identity_matcher(ctx, names, online_names, written)
    if policy is None:
        # 有官方名单 (活的、与合并名单有交集, 与主合并的 ``eligible`` 同一口径) 才去掉; 否则转待审.
        officials = (
            official_lists
            if official_lists is not None
            else {k: v for k, v in written.items() if k.split(":", 1)[0] in OFFICIAL_ACTOR_SITES}
        )
        official = has_official_list(officials, online_names, matcher.same)
        policy = LEGACY_ONLY_ACTOR_POLICY_OFFICIAL if official else LEGACY_ONLY_ACTOR_POLICY

    def same_as_any(name: str, others: Sequence[str]) -> bool:
        return any(matcher.same(name, other) for other in others)

    # 原始写法保护: 旧 NFO 的名字 (比对键归一后, 含括号里的旧名) 被至少 ``WRITTEN_PROTECT_MIN_GROUPS`` 个站点组的原始名单写过,
    # 就不是「旧 NFO 独有」. 合并名单里的人可能已被换成演员库的规范名 (dmm、javlibrary 写 善場まみ, 合并名单成了 茉城まみ),
    # 那不能当作独有的理由.
    writers: dict[str, set[str]] = {}
    for site, lst in written.items():
        for n in lst:
            for piece in (n, *costar_pieces(n)):
                if key := match_key(piece):
                    writers.setdefault(key, set()).add(site_group(site))
    supported = [
        same_as_any(n, online_names)
        or any(len(writers.get(match_key(piece), ())) >= WRITTEN_PROTECT_MIN_GROUPS for piece in (n, *costar_pieces(n)))
        for n in names
    ]
    if not any(supported) and not force:
        return LegacyActorScreen(kept=names, original=original)
    approved = is_adopted(adopted)
    unsupported: dict[str, list[str]] = {}
    for name, ok in zip(names, supported, strict=True):
        if ok or approved(name):
            continue
        # 只列原始名单里写过这个名字的站 (与保护的计数同口径), 不列靠演员库别名才对上的站.
        keys = {match_key(piece) for piece in (name, *costar_pieces(name))} - {""}
        unsupported[name] = sorted(
            {
                base_site(site)
                for site, lst in written.items()
                if any(match_key(piece) in keys for n in lst for piece in (n, *costar_pieces(n)))
            }
        )
    if not unsupported:
        return LegacyActorScreen(kept=names, original=original)
    kept = names if policy is LegacyActorPolicy.PENDING else [n for n in names if n not in unsupported]
    covered = policy is LegacyActorPolicy.DROP and bool(kept) and all(same_as_any(n, online_names) for n in kept)
    return LegacyActorScreen(kept=kept, original=original, unsupported=unsupported, policy=policy, covered=covered)


def _name_keys(name: str) -> set[str]:
    return {k for piece in costar_pieces(name) if (k := match_key(piece))}


def is_adopted(adopted: Collection[str]) -> Callable[[str], bool]:
    """名字是不是用户采纳过的人 (比对键相同, 含括号里的写法)."""
    adopted_keys = {k for name in adopted for k in _name_keys(name)}
    return lambda name: bool(_name_keys(name) & adopted_keys)


@dataclass(frozen=True)
class ActorTidy:
    """最终名单的收口 (``tidy_actor_decision``): 不管大模型判的是什么, 进名单的旧 NFO 演员都要过同一道关."""

    removed: list[str] = field(default_factory=list)
    """旧 NFO 里不进最终名单的人: 男演员 (只收女演员)、与网上名单里某人是同一人的另一种写法 (并集时)."""
    ruling: Ruling | None = None
    """要换掉的裁决 (并进来的人没过「写过」筛选 -> 转待审; 去掉后旧 NFO 名单空了 -> 取网上的); None = 裁决不变."""
    screen: LegacyActorScreen | None = None
    """并集时再筛一次的结果 (转待审 / 去掉的留痕用)."""
    males: list[str] = field(default_factory=list)
    """``removed`` 里因为是男演员去掉的."""
    merged: dict[str, tuple[str, str]] = field(default_factory=dict)
    """``removed`` 里因为与网上某人是同一人 (强证据) 去掉的: 旧 NFO 的写法 -> (网上的写法, 依据 ``bracket`` / ``provider_id`` / ``identity_record``)."""
    suspects: dict[str, str] = field(default_factory=dict)
    """``removed`` 里疑似同一人 (只有演员库别名表或比对键撞上) 暂时去掉的: 旧 NFO 的写法 -> 网上的写法. 留痕在裁决证据 (``SUSPECT_ACTORS_KEY``) 里, 不记共演待审 (旧 NFO 不是可靠来源, 用户 12-16 定)."""

    @property
    def empty(self) -> bool:
        return not self.removed and self.ruling is None and self.screen is None


def _bracket_linked(a: str, b: str, lists: Mapping[str, Sequence[str]]) -> bool:
    """某个站点把两个名字写在同一个条目里 (``新名（旧名）``): 站点自己说的同一人, 是强证据."""
    keys_a = {k for p in costar_pieces(a) if (k := match_key(p))}
    keys_b = {k for p in costar_pieces(b) if (k := match_key(p))}
    for names in lists.values():
        for entry in names:
            pieces = costar_pieces(entry)
            if len(pieces) < 2:
                continue
            keys = {k for p in pieces if (k := match_key(p))}
            if keys & keys_a and keys & keys_b:
                return True
    return False


async def male_actor_names(names: Sequence[str], ctx: RuleContext | None) -> list[str]:
    """名字里有男性证据的 (演员库性别 / 全库影片快照 / 本片各站快照标的性别): 「NFO 只收女演员」, 这些人不进旧 NFO 的比对名单."""
    if ctx is None:
        return []
    males = {n for n in names if ctx.raw_genders.get(n) == ActorGender.MALE}
    if ctx.actor_males is not None:
        males |= set(await ctx.actor_males(list(names)))
    return [n for n in names if n in males]


async def tidy_actor_decision(
    c: FieldComparison,
    ruling: Ruling | None,
    ctx: RuleContext | None,
    site_lists: Mapping[str, Sequence[str]],
    *,
    min_confidence: float,
    written_lists: Mapping[str, Sequence[str]] | None = None,
    policy: LegacyActorPolicy | None = None,
    adopted: Collection[str] = (),
    official_lists: Mapping[str, Sequence[str]] | None = None,
) -> ActorTidy:
    """演员冲突定了裁决之后、取值之前, 最终名单再过一道关 (大模型、规则、兜底规则判的是什么都一样):

    - **只收女演员**: 旧 NFO 里有男性证据的人不进名单 (``ctx.actor_males`` 与各站快照标的性别);
    - **去重**: 取 ``UNION`` 时, 旧 NFO 里与网上名单某人是同一人 (演员库实体、别名、括号旧名) 的另一种写法不并进来, 只留网上的写法
      (网上的名单已按显示名规则归一, 并集本来就把网上的排在前面);
    - **并进来的人要过「写过」筛选**: 取 ``UNION`` 时旧 NFO 独有、写过的站点组不足的人, 按 ``LEGACY_ONLY_ACTOR_POLICY_OFFICIAL`` (有官方名单) / ``LEGACY_ONLY_ACTOR_POLICY`` 转待审或去掉,
      与兜底规则那条路一致 (不管旧 NFO 与网上名单有没有交集).
    ``adopted`` 是用户在共演待审里采纳过的名字 (``approved_costar_names``): 采纳 = 他是另一个人、要补进名单, 所以这些人不算疑似、
    不按强证据去重, 也不过「写过」筛选, 直接并进名单 (撤回的那一侧由共演记录挡住, 不在这里).
    网上值 / 多数站的值不含旧 NFO 的人, 不用收口. 没有演员库回调 (``ctx`` 为空) 时只认各站快照标的性别.
    """
    nfo, online = _names(c.nfo), _names(c.online)
    if c.field is not MetadataField.ACTORS or not nfo or not online:
        return ActorTidy()
    decided = (
        ruling is not None
        and ruling.choice is not Choice.UNDECIDED
        and (ruling.rule or ruling.confidence >= min_confidence)
    )
    choice = ruling.choice if decided and ruling is not None else None
    if choice in (Choice.ONLINE, Choice.MAJORITY):
        return ActorTidy()
    male_list = await male_actor_names(nfo, ctx)
    rest = [n for n in nfo if n not in male_list]
    removed = list(male_list)
    merged: dict[str, tuple[str, str]] = {}
    suspects: dict[str, str] = {}
    screen: LegacyActorScreen | None = None
    new_ruling: Ruling | None = None
    if choice is Choice.UNION and rest:
        matcher = await _identity_matcher(ctx, rest, online, written_lists if written_lists is not None else site_lists)
        # 与网上名单写法完全相同的人并集本来就只留一份, 不算「去掉」; 只有另一种写法才去掉.
        # 分两级: 强证据 (站点原写法里的括号旧名、provider_ids 相同的重复实体、身份核对通过的站点结果里有这个写法) 直接去重;
        # 只靠别名表或比对键撞上的 (别名表有被污染的) 暂时也只写网上的写法, 但记成待审, 不让人无声消失.
        approved = [n for n in rest if is_adopted(adopted)(n)]
        candidates = {
            n: [o for o in online if matcher.same(n, o)] for n in rest if n not in online and n not in approved
        }
        candidates = {n: os_ for n, os_ in candidates.items() if os_}
        links: Mapping[tuple[str, str], str] = {}
        if ctx is not None and ctx.actor_links is not None and candidates:
            links = await ctx.actor_links([(n, o) for n, os_ in candidates.items() for o in os_])
        lists = written_lists if written_lists is not None else site_lists
        for n, os_ in candidates.items():
            strong = next(
                ((o, "bracket") for o in os_ if _bracket_linked(n, o, lists)),
                next(((o, links[(n, o)]) for o in os_ if (n, o) in links), None),
            )
            if strong is not None:
                merged[n] = strong
            else:
                suspects[n] = os_[0]
        same = list(candidates)
        removed += same
        rest = [n for n in rest if n not in same and n not in online and n not in approved]
        if rest:
            forced = await screen_legacy_actors(
                rest,
                online,
                site_lists,
                ctx,
                policy=policy,
                written_lists=written_lists,
                force=True,
                official_lists=official_lists,
            )
            if forced.unsupported:
                screen = dataclasses.replace(forced, original=list(nfo))
                if forced.pending:
                    # 待审期间沿用旧 NFO 的名单: 只去掉男演员, 与网上某人同一人的写法照旧留在里面.
                    new_ruling = pending_ruling(forced)
                    removed = list(male_list)
                else:
                    removed += list(forced.unsupported)
                    rest = [n for n in rest if n not in forced.unsupported]
    if not removed and new_ruling is None:
        return ActorTidy()
    if not [n for n in nfo if n not in removed] and choice is not Choice.UNION:
        # 旧 NFO 的人全被去掉了 (全是男演员): 没有可沿用的名单, 取网上的.
        new_ruling = Ruling(
            choice=Choice.ONLINE,
            confidence=1.0,
            rule=True,
            reason=f"{AUTO_RULE_PREFIX} 旧 NFO 的演员都是男演员, 只收女演员",
        )
    if new_ruling is not None and new_ruling.choice is Choice.UNDECIDED:
        # 转待审: 名单沿用旧 NFO (含与网上某人同一人的写法), 去重留给人工, 不另记疑似重复.
        merged, suspects = {}, {}
    return ActorTidy(
        removed=removed, ruling=new_ruling, screen=screen, males=male_list, merged=merged, suspects=suspects
    )


def adopted_extras(
    adopted: Collection[str], nfo_names: Sequence[str], males: Collection[str], online: Sequence[str]
) -> tuple[list[str], list[str]]:
    """用户采纳过的旧 NFO 演员在任何裁决下都要进名单 (人工决定优先于自动判定): 返回 (要补进名单的, 因有男性证据而不补的).

    只看旧 NFO 里写着的人 (``nfo_names`` 是完整名单); 已在网上名单里 (比对键相同) 的不用补. 调用方在取值之后把前者追加到名单末尾.
    """

    approved = is_adopted(adopted)
    online_keys = {k for name in online for k in _name_keys(name)}
    extra: list[str] = []
    blocked: list[str] = []
    for name in nfo_names:
        if not approved(name) or _name_keys(name) & online_keys:
            continue
        (blocked if name in males else extra).append(name)
    return extra, blocked


def pending_ruling(screen: LegacyActorScreen) -> Ruling:
    """转待审的演员判定: 不问模型、不套兜底规则, 留待人工 (期间沿用旧 NFO). 刮削与审核页重试共用."""
    return Ruling(choice=Choice.UNDECIDED, confidence=0.0, rule=True, reason=f"{AUTO_RULE_PREFIX} {screen.reason}")


async def load_actor_identity(repo: Any, names: Collection[str]) -> dict[str, ActorEntity]:
    """名字 -> 演员库实体 (id、已知性别、资料站是否确认是男、是否受保护), 与聚合同一口径; 刮削 (``ScrapeHandler._load_actor_identity``) 与审核页重试 / 重审共用.

    只有 CONFIRMED 级的变性者标记才算受保护 (NAME_ONLY 只凭名字猜, 不能拿来留住男演员); 无歧义的再查资料站是否确认性别 (男演员去人要它, 官方名单里的人查不查得到也看它)."""
    found = await repo.actor_entities_with_ambiguity(names)
    # 不止男演员: 同号撞角色名时, 官方名单里的人「查不到」要靠资料站有没有证实过他 (任何性别) 来判 (``actor_merge._verified_person``)
    confirmed = await repo.actor_gender_confirmed_names(
        [name for name, (_, _, ambiguous) in found.items() if not ambiguous]
    )
    flagged = {
        actor_id
        for actor_id, flag in (
            await repo.actor_performer_flags(sorted({i for ids, _, _ in found.values() for i in ids}))
        ).items()
        if flag.level == FlagLevel.CONFIRMED
    }
    return {
        name: ActorEntity(
            ids=ids,
            gender=gender,
            ambiguous=ambiguous,
            gender_confirmed=name in confirmed,
            protected=bool(ids & flagged),
        )
        for name, (ids, gender, ambiguous) in found.items()
    }
