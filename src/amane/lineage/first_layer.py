"""(fork) 第二层引用的快照哈希对到第一层 (来源库) 原来那一份上.

``payload_sha256`` 把空字段也算进去. 复用库里的快照再写 ``raw`` 时会多出后来新加的空字段, 聚合也可能改写标题、演员占位名,
按 ``raw`` 现算的哈希在第一层就找不到. 这里按内容认出它出自第一层的哪一行, 第二层记那一行的哈希.

只在现算的哈希第一层里一份都没有时才换 (有就照记原样): 来源库清理靠第二层哈希判断快照是否在用, 换只会让更多真正在用的快照
被认出来, 不会让原来认得出的变成认不出.
"""

from __future__ import annotations

import operator
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from ..db.raw_archive import comparable_payload, payload_sha256

if TYPE_CHECKING:
    from ..sources.store import SnapshotVersion, SourcesStore

_REWRITTEN = ("title", "actors", "placeholder_values")
"""聚合或读取时的清洗可能改写的键 (``placeholder_values`` 是读快照时记下的「改写过什么」): 只在详情页网址相同 (或两边都没有)
而其余内容一致时才忽略它们."""


def _filled(value: Any) -> Any:
    """去掉空值 (``None`` / 空串 / 空表, 以及默认的演员性别), 递归; 只用于比较."""
    if isinstance(value, Mapping):
        return {
            key: filled
            for key, item in value.items()
            if (filled := _filled(item)) not in (None, "", [], {}) and not (key == "gender" and filled == "unknown")
        }
    if isinstance(value, list):
        return [{"name": item} if isinstance(item, str) else _filled(item) for item in value]
    return value


def loose_payload(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """比较两份快照是不是同一份内容用的形状: 去标记、网址规范化、去空值; 演员写成名字与写成对象算一样."""
    comparable = comparable_payload(snapshot)
    assert isinstance(comparable, Mapping)
    data: dict[str, Any] = {str(key): item for key, item in comparable.items()}
    if isinstance(actors := data.get("actors"), list):
        data["actors"] = [{"name": a} if isinstance(a, str) else a for a in actors]
    return _filled(data)


def _without(data: Mapping[str, Any], keys: Collection[str]) -> dict[str, Any]:
    return {key: value for key, value in data.items() if key not in keys}


def _same_but_rewritten(mine: Mapping[str, Any], data: Mapping[str, Any]) -> bool:
    """详情页网址相同 (或两边都没有), 除聚合 / 清洗可能改写的键外内容一致."""
    if data.get("source_url") != mine.get("source_url"):
        return False
    # (fork) 清洗滤掉过占位值的字段 (``placeholder_values`` 里点名的 directors / series / studio / publisher) 两边也不一样
    keys = {*_REWRITTEN, *(mine.get("placeholder_values") or ()), *(data.get("placeholder_values") or ())}
    return _without(data, keys) == _without(mine, keys)


@dataclass
class FirstLayer:
    aliases: dict[str, str] = field(default_factory=dict)
    """按 ``raw`` 现算的哈希 -> 第一层那一份的哈希."""
    unmatched: list[str] = field(default_factory=list)
    """第一层有这个站的快照、却没有一份对得上的 ``raw`` 键."""
    resolved: dict[str, str] = field(default_factory=dict)
    """``raw`` 键 -> 第二层该记的哈希 (第一层认得出的)."""


def match_snapshots(raw: Mapping[str, Any] | None, versions: Sequence[SnapshotVersion]) -> FirstLayer:
    """``raw`` 逐站认第一层的行; ``versions`` 是这部片在来源库的全部快照行 (含已被取代的)."""
    out = FirstLayer()
    by_site: dict[str, list[SnapshotVersion]] = {}
    for version in sorted(versions, key=lambda v: (v.current, v.id), reverse=True):
        by_site.setdefault(version.site_key, []).append(version)
    for key, snapshot in (raw or {}).items():
        if not isinstance(snapshot, Mapping) or not (rows := by_site.get(key)):
            continue
        computed = payload_sha256(snapshot)
        if any(row.payload_sha256 == computed for row in rows):
            out.resolved[key] = computed
            continue
        mine = loose_payload(snapshot)
        found = _find(rows, partial(operator.eq, mine)) or _find(rows, partial(_same_but_rewritten, mine))
        if found is None:
            out.unmatched.append(key)
        else:
            out.aliases[computed] = out.resolved[key] = found
    return out


def _find(rows: Sequence[SnapshotVersion], same: Callable[[dict[str, Any]], bool]) -> str | None:
    return next((row.payload_sha256 for row in rows if same(loose_payload(row.payload()))), None)


async def match_first_layer(
    sources: SourcesStore | None,
    raw: Mapping[str, Any] | None,
    *,
    metadata_id: int | None,
    number: str,
    by_number: bool = True,
) -> FirstLayer:
    """读来源库后 ``match_snapshots``; 没有来源库时什么也不换."""
    if sources is None or not raw:
        return FirstLayer()
    versions = await sources.movie_snapshot_versions(metadata_id, number, by_number=by_number)
    return match_snapshots(raw, versions)


async def snapshot_sha(sources: SourcesStore | None, meta: Any, key: str) -> str | None:
    """这部片 ``raw[key]`` 在第二层该记的哈希 (用户换源等单个字段的写入用); 没有这份快照为 ``None``."""
    snapshot = (meta.raw or {}).get(key)
    if not isinstance(snapshot, Mapping):
        return None
    found = await match_first_layer(sources, {key: snapshot}, metadata_id=meta.id, number=meta.number, by_number=False)
    return found.resolved.get(key) or payload_sha256(snapshot)
