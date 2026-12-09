"""旧 NFO 字段冲突交给大模型之前的固定规则: 能按规则定的不再占用大模型, 更不转人工.

目前只有演员一项 (用户定: NFO 的演员只收女演员, 旧 NFO 的演员名单是整理过的):

1. 别名一致: 两边写法不同的演员, 在库里演员别名表里是同一人 (``actor_ids``), 归一后两边名单相同 -> 保留 NFO;
2. 单一来源: 网上演员名单只有一个站点给出 (其余站点没有演员数据), 单个站点与人工整理过的 NFO 冲突不足以改写 NFO -> 保留 NFO;
3. 有站点与 NFO 一致: 各站里有一个站点的名单 (别名归一后) 与 NFO 相同 -> 保留 NFO.

不满足的 (多个站点互相矛盾且没有一个与 NFO 一致) 仍交给大模型. 其它字段不在这里定, 简介拒答的规则在 ``llm.adjudicator``.
规则定的裁决带 ``Ruling.rule = True``: 不看把握度, 状态为「自动裁决」, 理由写明依据.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

from ..aggregate.reconcile import FieldComparison, FieldValue, base_site
from ..enums import MetadataField
from ..llm.adjudicator import Choice, Ruling
from ..utils.name_key import match_key

type ActorIds = Callable[[Collection[str]], Awaitable[Mapping[str, int]]]
"""名字 → 演员 id (展示名或别名命中; 无命中或歧义的名字不返回)."""


def _names(value: FieldValue | None) -> list[str]:
    return [n for n in value if isinstance(n, str)] if isinstance(value, list) else []


def _key(name: str, ids: Mapping[str, int]) -> str:
    actor_id = ids.get(name)
    return f"#{actor_id}" if actor_id is not None else match_key(name)


def _keys(value: FieldValue | None, ids: Mapping[str, int]) -> set[str]:
    return {_key(n, ids) for n in _names(value)}


def actor_rule(c: FieldComparison, ids: Mapping[str, int]) -> Ruling | None:
    """演员冲突能按规则定则返回保留 NFO 的裁决, 否则 None."""
    nfo_keys = _keys(c.nfo, ids)
    if nfo_keys and nfo_keys == _keys(c.online, ids):
        pairs = [
            f"{a} = {b}" for a in _names(c.nfo) for b in _names(c.online) if a != b and _key(a, ids) == _key(b, ids)
        ]
        return Ruling(
            choice=Choice.NFO,
            confidence=1.0,
            rule=True,
            reason=f"演员别名表认为两边是同一批人 ({'; '.join(pairs)}), 保留 NFO",
        )
    lists = {source: v for source, v in c.evidence.items() if isinstance(v, list)}
    sites = {base_site(source) for source in lists}
    if len(sites) <= 1:
        origin = next(iter(sites), "网上")
        return Ruling(
            choice=Choice.NFO,
            confidence=1.0,
            rule=True,
            reason=f"演员只有 {origin} 一个来源与旧 NFO 冲突, 按规则保留 NFO",
        )
    for source, value in lists.items():
        if _keys(value, ids) == nfo_keys:
            return Ruling(
                choice=Choice.NFO,
                confidence=1.0,
                rule=True,
                reason=f"{base_site(source)} 的演员与旧 NFO 一致, 保留 NFO",
            )
    return None


async def apply_conflict_rules(
    conflicts: Sequence[FieldComparison], actor_ids: ActorIds | None
) -> tuple[dict[MetadataField, Ruling], list[FieldComparison]]:
    """返回 (按规则定下的裁决, 仍要交给大模型的冲突). 没有 ``actor_ids`` 时不查别名, 其余规则照常."""
    decided: dict[MetadataField, Ruling] = {}
    remaining: list[FieldComparison] = []
    for c in conflicts:
        ruling: Ruling | None = None
        if c.field is MetadataField.ACTORS:
            names = {
                *_names(c.nfo),
                *_names(c.online),
                *(n for v in c.evidence.values() for n in _names(v)),
            }
            ids = await actor_ids(names) if actor_ids is not None else {}
            ruling = actor_rule(c, ids)
        if ruling is None:
            remaining.append(c)
        else:
            decided[c.field] = ruling
    return decided, remaining
