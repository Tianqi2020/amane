"""演员重复核对 (``actor_dup_merge``) 与离线重审 (``reviews/rejudge/facet_dedup.py``) 共用的「再判」: 同一口径.

``aggregate/actor_dup.py`` 的纯函数只看站点 id; 这里在它给出的候选 (``DupGroup``) 上再查库里已存的第二层材料, 把原来一律挂待审的几类分开:

1. **强证据但免了交叉署名** (一方在库里没有作品, 无从佐证): 合并前再核硬反证 (性别不同 / 出演名单把两人分开列), 有就转待审.
2. **只有别名互相提到**: 至少 ``ALIAS_MERGE_GROUPS`` 个独立站点组 (sougouwiki / gfriends / 旧 NFO 不算) 的页面互列两个名字, 且没有硬反证
   (性别不同 / 同站 id 不同 / 名单分列没被推翻), 当强证据合并 (与分类重名的第二条证据 ``aggregate/actor_second_evidence.py`` 同一口径); 只有 1 组仍待审.
   (fork) 站点 id 不同被推翻的 (``SecondEvidence.id_note``) 同样合并, 不看生日 (资料站的生日普遍不真实).
3. **明确是不同的人** (``WeakKind.DIFFERENT``): 至少两个独立站点组的站点 id 不同、没有任何一个一致: 记为「不是同一人」, 以后不再提.
   (fork, 用户 12-30) 但资料又说是同一人的 (``WeakKind.CONTRADICTORY``): 依据互相矛盾, 进待审.
4. **只有头像文件一致** (``WeakKind.IMAGE_ONLY``, gfriends 按名字找图, 不是证据): 撤回, 不进待审.
5. (fork) 只靠弱名连上、或资料站已把两人分开 (``aggregate/actor_pair_settle.py``): 同样撤回.

其余照旧待审. 误并比漏并严重: 任何一步拿不准都回到待审.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from ..aggregate.actor_dup import Verdict, WeakKind, birthday_conflict
from ..aggregate.actor_identity import witness_group  # (fork, Q561)
from ..aggregate.actor_merge import NON_INDEPENDENT_SITES  # (fork, Q561)
from ..aggregate.cast_counter import may_be_same_name  # (fork, Q561)
from ..aggregate.cast_ruling import writing_key  # (fork, Q561)
from ..aggregate.name_strength import is_given_only, is_weak_name  # (fork, Q561)
from .actor_cast_namesake import describe_votes, votes_between  # (fork)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..aggregate.actor_dup import ActorDupInput, DupGroup
    from ..db.repository import Repository
    from .actor_stage_name import StageNameUpdater

__all__ = [
    "ALIAS_MERGE_GROUPS",
    "Refined",
    "RefinedAction",
    "conflicting_merges",
    "demote",
    "kept_by_votes",
    "refine_group",
    "weak_of",
]

ALIAS_MERGE_GROUPS = 2
"""「只有别名互相提到」要当强证据合并, 至少几个独立站点组的页面互列两个名字."""


class RefinedAction(StrEnum):
    MERGE = "merge"
    PENDING = "pending"
    DECLINE = "decline"
    """记为「不是同一人」."""
    WITHDRAW = "withdraw"
    """不构成候选, 撤回 (不挡落盘)."""


@dataclass
class Refined:
    action: RefinedAction
    group: DupGroup
    """合并 / 待审时落库用的组 (合并时 verdict 为 strong)."""
    reasons: list[str] = field(default_factory=list)
    """给人看的理由 (待审的原因 / 记为不同人的依据 / 撤回的原因 / 合并时的补充依据)."""


async def kept_by_votes(
    refined: Refined, names: Sequence[str], repo: Repository, updater: StageNameUpdater
) -> str | None:
    """(fork) 要撤回、或只凭站点 id 不同要记「不是同一人」, 而单人片里别的来源现在仍把一方署成另一方 (``actor_cast_namesake``): 返回那些票,
    这一对留给人工. 「不是同一人」有硬依据 (DMM 女优编号不同 / ``pair_check`` 的硬冲突) 的照旧判. 演员重复核对任务与离线重审共用."""
    if refined.action not in (RefinedAction.DECLINE, RefinedAction.WITHDRAW):
        return None
    films = await votes_between(repo, names)
    if not films:
        return None
    group = refined.group
    if refined.action is RefinedAction.DECLINE and (
        group.dmm_apart or (await updater.pair_check(*group.members[:2])).hard
    ):
        return None
    return describe_votes(films)


async def refine_group(group: DupGroup, by_id: Mapping[int, ActorDupInput], updater: StageNameUpdater) -> Refined:
    """对一个候选组 (强或弱) 再判一次; 不写库."""
    if group.verdict is Verdict.STRONG:
        # (fork) 两条官方记录: 有交叉署名的强证据也只进待审
        if why := await updater.two_official_records([by_id[m].name for m in group.members]):
            return Refined(RefinedAction.PENDING, weak_of(group, [f"有冲突: {why}"]), [why])
        if not group.waived:
            return Refined(RefinedAction.MERGE, group)
        # 免了交叉署名的强证据: 再核硬反证 (每两个成员各查一次)
        members = group.members
        hard: list[str] = []
        for i, first in enumerate(members):
            for second in members[i + 1 :]:
                hard += [
                    f"{by_id[first].name} / {by_id[second].name}: {h}"
                    for h in (await updater.pair_check(first, second)).hard
                ]
        if hard:
            return Refined(RefinedAction.PENDING, weak_of(group, [f"有冲突: {'; '.join(hard)}"]), hard)
        return Refined(RefinedAction.MERGE, group)
    kind = group.weak_kind
    if kind is WeakKind.CONTRADICTORY:  # (fork) 依据互相矛盾: 只交人工, 不记不同人、也不撤回
        return Refined(RefinedAction.PENDING, group, list(group.weak_reasons))
    if kind is WeakKind.DIFFERENT:
        return Refined(RefinedAction.DECLINE, group, list(group.weak_reasons))
    if kind is WeakKind.IMAGE_ONLY:
        return Refined(
            RefinedAction.WITHDRAW,
            group,
            ["只有头像文件一致 (gfriends 按名字找图, 不是独立站点, 不算证据), 不构成重复候选"],
        )
    check = await updater.pair_check(*group.members) if len(group.members) == 2 else None
    if check is not None and check.settled is not None:  # (fork)
        return Refined(RefinedAction.WITHDRAW, group, [check.settled])
    if check is not None and check.second.strong and check.second.id_note and not check.hard:
        # (fork) 站点 id 不同已被推翻 (每个艺名各立一页): 与分类重名的重审同一结论
        basis = check.second.summary()
        merged = type(group)(
            Verdict.STRONG,
            list(group.members),
            group.primary,
            evidence=[*group.evidence, basis],
            agree_groups=sorted(check.second.groups),
            basis=basis,
        )
        return Refined(RefinedAction.MERGE, merged, [basis])
    usable = check is not None and not check.hard and not check.second.contradictions  # (fork, Q561)
    if usable and (basis := _similar_name_basis(group, by_id)):
        merged = type(group)(
            Verdict.STRONG,
            list(group.members),
            group.primary,
            evidence=[*group.evidence, basis],
            agree_groups=list(group.agree_groups),
            basis=basis,
        )
        return Refined(RefinedAction.MERGE, merged, [basis])
    if kind is WeakKind.ALIAS_ONLY and check is not None:
        alias_groups = sorted({e.group for e in check.second.items if e.kind == "alias"})
        alias_sites = "、".join(sorted({e.site for e in check.second.items if e.kind == "alias"}))
        if check.hard or check.second.contradictions:
            why = "; ".join([*check.hard, *check.second.contradictions])
            return Refined(RefinedAction.PENDING, group, [f"有冲突: {why}"])
        if len(alias_groups) >= ALIAS_MERGE_GROUPS:
            alias_items = [e.describe() for e in check.second.items if e.kind == "alias"]
            evidence = [f"{len(alias_groups)} 个独立站点组页面互列两个名字 ({alias_sites})", *alias_items]
            if check.note:
                evidence.append(check.note)
            strong = type(group)(
                Verdict.STRONG,
                list(group.members),
                group.primary,
                evidence=[*group.evidence, *evidence],
                agree_groups=alias_groups,
                basis=f"{len(alias_groups)} 个独立站点组 ({alias_sites}) 的页面互列两个名字, 无硬反证 (性别 / 同站 id / 名单分列)",
            )
            return Refined(RefinedAction.MERGE, strong, evidence)
        if alias_groups:
            return Refined(
                RefinedAction.PENDING,
                group,
                [f"只有 {len(alias_groups)} 个独立站点组页面互列两个名字 (至少要 {ALIAS_MERGE_GROUPS} 个)"],
            )
    return Refined(RefinedAction.PENDING, group, list(group.weak_reasons))


def _similar_name_basis(group: DupGroup, by_id: Mapping[int, ActorDupInput]) -> str:
    """(fork, Q561, 用户 12-31) 名字相近的一对另有名字以外的证据能确认同一人时的依据, 否则空. 证据要两样: 资料页 / 站点编号一致
    (``agree_groups``, 链接页) 加完整生日相同, 且至少一边的生日出自这些站点组之外 (同一页投出来的两个生日只是同一来源).
    短名、只有名的展示名不算."""
    if len(group.members) != 2 or not group.agree_groups:
        return ""
    a, b = (by_id[m] for m in group.members)
    if not a.birthday or a.birthday != b.birthday or len(a.birthday) != 10:
        return ""
    if any(is_weak_name(x.name) or is_given_only(x.name) for x in (a, b)):
        return ""
    linked = {witness_group(site) for site in group.agree_groups}
    origins = (x.birthday_source.split(":", 1)[0] for x in (a, b))
    if not any(o and o not in NON_INDEPENDENT_SITES and witness_group(o) not in linked for o in origins):
        return ""
    similar = any(e.startswith("展示名只差一个字") for e in group.evidence) or bool(
        may_be_same_name(a.name, (), b.name, (), writing_key)
    )
    if not similar:
        return ""
    return (
        f"名字相近 ({a.name} / {b.name}), 另有名字以外的证据: 站点编号一致 ({'、'.join(sorted(group.agree_groups))}) "
        f"且生日都是 {a.birthday} (清单 B-10)"
    )


def weak_of(group: DupGroup, reasons: list[str]) -> DupGroup:
    return type(group)(
        Verdict.WEAK,
        list(group.members),
        group.primary,
        evidence=list(group.evidence),
        weak_reasons=["强证据, 但" + "; ".join(reasons)],
        agree_groups=list(group.agree_groups),
        links=list(group.links),
    )


def demote(group: DupGroup, by_id: Mapping[int, ActorDupInput], declined: Sequence[frozenset[str]]) -> DupGroup:
    """强证据也不自动合并的情形转待审: 用户驳回 / 撤销过组里的某一对 (或某个驳回集合是这组名字的子集); 任一方有锁定字段 (合并会改它);
    任一方的展示名是用户亲手定的. 整组降级; 记待审时再把驳回过的一对拆开 (``split_declined``)."""
    if group.verdict is not Verdict.STRONG:
        return group
    names = frozenset(by_id[m].name for m in group.members)
    reasons: list[str] = []
    if any(len(names & known) >= 2 and not names <= known for known in declined):
        reasons.append("组里有成员对被用户驳回 / 撤销过, 不自动合并")
    for member in group.members:
        actor = by_id[member]
        if actor.locked_fields:
            reasons.append(f"{actor.name} 有被锁定的字段 ({', '.join(sorted(actor.locked_fields))}), 不自动合并")
        if actor.name_pinned:
            reasons.append(f"{actor.name} 的展示名是用户亲手定的, 不自动合并")
    if not reasons:
        return group
    return weak_of(group, reasons)


async def conflicting_merges(
    merges: Mapping[int, Sequence[int]], by_id: Mapping[int, ActorDupInput], updater: StageNameUpdater
) -> dict[int, str]:
    """要合并的各组里, 同一个演员出现在 >=2 个组时 (一次运行里 甲/乙、甲/丙 各自判强, 合并后乙丙也成了同一人), 把互相连着的组连成一块,
    块里不在同一组的每两个演员再核一遍硬反证 (性别 / 名单分列 / 同站 id 不同 / 生日不同); 任一对冲突, 整块的组都转待审.

    ``merges``: 组序号 -> 成员演员 id. 返回需要转待审的组序号 -> 原因."""
    parent: dict[int, int] = {}

    def find(i: int) -> int:
        parent.setdefault(i, i)
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for members in merges.values():
        for m in members[1:]:
            parent[find(m)] = find(members[0])
    blocks: dict[int, list[int]] = {}
    for key, members in merges.items():
        blocks.setdefault(find(members[0]), []).append(key)
    out: dict[int, str] = {}
    for keys in blocks.values():
        if len(keys) < 2:
            continue
        actors = sorted({m for k in keys for m in merges[k]})
        together = [set(merges[k]) for k in keys]
        found: list[str] = []
        for n, first in enumerate(actors):
            for second in actors[n + 1 :]:
                if any({first, second} <= grp for grp in together):
                    continue  # 同一组里的一对已经各自核过
                check = await updater.pair_check(first, second)
                found += [f"{by_id[first].name} / {by_id[second].name}: {h}" for h in check.hard]
                found += [f"{by_id[first].name} / {by_id[second].name}: {c}" for c in check.second.contradictions]
                if birthday_conflict(by_id[first].birthday, by_id[second].birthday):
                    found.append(f"{by_id[first].name} / {by_id[second].name}: 生日不同")
        if found:
            why = "同一个演员出现在多个要合并的组里, 组与组之间有冲突, 整块转待审: " + "; ".join(dict.fromkeys(found))
            out.update(dict.fromkeys(keys, why))
    return out
