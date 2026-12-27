"""(fork) 第二层引用的快照哈希对到第一层 (来源库) 原来那一份上.

``payload_sha256`` 把空字段也算进去. 复用库里的快照再写 ``raw`` 时会多出后来新加的空字段, 聚合也可能改写标题、演员占位名,
按 ``raw`` 现算的哈希在第一层就找不到. 这里按内容认出它出自第一层的哪一行, 第二层记那一行的哈希.

只在现算的哈希第一层里一份都没有时才换 (有就照记原样): 来源库清理靠第二层哈希判断快照是否在用, 换只会让更多真正在用的快照
被认出来, 不会让原来认得出的变成认不出.

取值行还有第二条路 (``FirstLayer.replacement``): 沿用上一条判定抄下来的哈希可能按现在的 ``raw`` 已经算不出了 (重新解析换过 ``raw``),
按内容认不出时按值在该站的快照里找; 找不到的保持原样, 自检列出 (``missing_snapshot``).
"""

from __future__ import annotations

import json
import operator
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from ..crawlers.models import normalize_score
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
    versions: dict[str, list[SnapshotVersion]] = field(default_factory=dict)
    """第一层的全部快照行, 按站点键; 每站当前的在前, 再按新旧."""

    def replacement(self, row: Mapping[str, Any]) -> str | None:
        """第二层一行 (取值 / 逐站结论 / 译文记录) 的快照哈希该改记成哪一份; 不用改或找不到对应的为 ``None``.

        写第二层与离线重算判「记录过时」用的是同一个判断, 采用后才能收敛."""
        sha = row.get("payload_sha256")
        if sha is None:
            return None
        if sha in self.aliases:
            return self.aliases[sha]
        if "field" not in row or "value" not in row:  # 逐站结论与译文记录没有可查的值
            return None
        if any(v.payload_sha256 == sha for rows in self.versions.values() for v in rows):
            return None
        return self._holding(row)

    def link_holder(self, row: Mapping[str, Any]) -> str | None:
        """没认出来源的链接 / 站内编号行: 这个站在第一层的哪份快照给过这个值; 不是这类行或没有为 ``None``.

        只在来源库里有快照而 ``raw`` 里没有的站 (离线刮削与重算照样读它, 链接照记进库) 按 ``raw`` 认不出来源."""
        if row.get("field") not in LINK_FIELDS or row.get("item_group") not in self.versions:
            return None
        return self._holding(row)

    def _holding(self, row: Mapping[str, Any]) -> str | None:
        """这一行的值出自的那个站, 哪份快照里有这个值: 当前的先, 旧的后."""
        group = row.get("item_group")
        sites = [group] if group in self.versions else str(row.get("source_key") or "").split(",")
        keys = [key for key in sites if key in self.versions]
        keys += [k for k in self.versions for site in sites if k not in keys and k.split(":")[0] == site.split(":")[0]]
        item = json.loads(row["value"])
        wanted = [item, *([url] if (url := row.get("resource_url")) else [])]
        candidates = [v for key in keys for v in self.versions[key]]
        candidates.sort(key=lambda v: v.current, reverse=True)  # 稳定排序: 同样新旧的保持站的先后
        return next((v.payload_sha256 for v in candidates if _holds(v.payload(), str(row["field"]), wanted)), None)


LINK_FIELDS = frozenset({"external_ids", "source_urls"})
"""按站点键分组记的链接与站内编号."""

_STILL_KEYS = ("extrafanart", "verified_stills", "scene_images")
"""快照里装剧照的键."""


def snapshot_stills(snapshot: Mapping[str, Any]) -> list[str]:
    """快照里这个站给的剧照地址."""
    return [url for key in _STILL_KEYS for url in snapshot.get(key) or ()]


def _holds(payload: Mapping[str, Any], name: str, wanted: Sequence[Any]) -> bool:
    """快照里有没有第二层字段 ``name`` 的这个值 (``wanted``: 库值与它的原始网址)."""
    if name == "external_ids":
        have: list[Any] = [payload.get("external_id")]
    elif name == "source_urls":
        have = [payload.get("source_url")]
    elif name == "scores":
        score = payload.get("score")
        have = [] if score is None else [normalize_score(score, payload.get("score_max"))]
    elif name == "extrafanart_urls":
        have = snapshot_stills(payload)
    elif name == "poster_urls":  # 海报可以从大封面裁, 那时网址在 thumb_urls 里
        have = [url for key in ("poster_urls", "thumb_urls") for url in payload.get(key) or ()]
    elif name == "actors":
        have = [a.get("name") if isinstance(a, Mapping) else a for a in payload.get(name) or ()]
    else:
        value = payload.get(name)
        have = value if isinstance(value, list) else [value]
    return any(item is not None and item in have for item in wanted)


def held_in_current(versions: Sequence[SnapshotVersion], field_name: str, key: str, value: Any) -> bool:
    """第一层里这个站现行的快照有没有给过这个链接 / 站内编号."""
    current = match_snapshots(None, [v for v in versions if v.current])
    return current.link_holder({"field": field_name, "item_group": key, "value": json.dumps(value)}) is not None


def match_snapshots(raw: Mapping[str, Any] | None, versions: Sequence[SnapshotVersion]) -> FirstLayer:
    """``raw`` 逐站认第一层的行; ``versions`` 是这部片在来源库的全部快照行 (含已被取代的)."""
    out = FirstLayer()
    by_site = out.versions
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
