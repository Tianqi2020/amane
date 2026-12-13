"""演员库里「同一个人的两条实体」的核对 (台账 Q185): 按资料站的站点 id 判定, 纯函数, 不读库.

判定口径 (每一对候选实体):

- **强证据**: 至少两个**独立站点组**的 id 一致, 并且没有任何矛盾. 同一个站的 id 不同就是矛盾; 两边生日都有却不同也算矛盾 (降级).
- **弱证据**: 只有一个站点组一致 / 只有头像文件一致 (gfriends 按名字找图, 不是独立站, 不算) / 只是一边的展示名写在另一边的别名里,
  或有矛盾. 只记待审, 不合并.
- **共用 id 的合集页**: 同一个 id 被 3 个以上实体共用 (``COLLECTIVE_MIN_SHARERS``), 或页面名明显是组合名 (``is_group_name``) 时,
  这个 id 不算一致 (它不指向一个人), 并在依据里写明.

站点组 (``ID_GROUPS``): provider_ids 的键 -> 数据来源站点组. 与影片名单的 ``actor_merge._SITE_GROUPS`` 同一思路: 数据同源的合成一组, 一组只算一票.

- ``minnano`` / ``javdb`` / ``theporndb``: 各自一组.
- ``wikidata`` / ``imdb`` / ``tmdb`` / ``twitter`` / ``instagram`` / ``fanza``: 都是 wikipedia 抓取时从同一个 wikidata 条目的声明里取出来的
  (``crawlers/actor/sites/wikipedia.py::_provider_ids``), 同一组.
- ``avbase``: 人物页带 wikipedia 链接, 资料抄自 wikipedia, 与 ``actor_identity.INDEPENDENCE_GROUPS`` 一致, 同属 wikipedia 组.
- ``gfriends``: 不算独立站 (只按名字找头像), 只用来发现候选.

一组一票之后, 强证据的最低要求是 minnano / javdb / theporndb / (wikipedia 与 avbase) 里至少两组一致.

主实体 (``primary``): 影片数多者, 打平取 id 小者 (被并掉的一方影片改指过去, 改动最少, id 稳定).
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import unquote

from ..utils.name_key import has_han_or_kana, match_key
from .actor_identity import source_group

__all__ = [
    "COLLECTIVE_MIN_SHARERS",
    "ID_GROUPS",
    "STRONG_MIN_GROUPS",
    "ActorDupInput",
    "DupGroup",
    "Verdict",
    "is_group_name",
    "judge_actor_duplicates",
    "normalize_provider_ids",
]

STRONG_MIN_GROUPS = 2
"""强证据至少要有几个独立站点组的 id 一致."""

COLLECTIVE_MIN_SHARERS = 3
"""同一个 id 被几个实体共用就当成合集 / 组合页 (一个人最多有两条重复实体, 三条以上共用说明 id 指向的不是一个人)."""

ID_GROUPS: Mapping[str, str] = {
    "minnano": "minnano",
    "javdb": "javdb",
    "theporndb": "theporndb",
    "wikidata": "wikipedia",
    "imdb": "wikipedia",
    "tmdb": "wikipedia",
    "twitter": "wikipedia",
    "instagram": "wikipedia",
    "fanza": "wikipedia",
    "avbase": source_group("avbase"),
}
"""provider_ids 的键 -> 站点组; 不在表里的键各自一组 (保守: 算独立的一票要有明确依据, 但未知键也不能被忽略成无矛盾)."""

_ID_SITE: Mapping[str, str] = {
    "minnano": "minnano",
    "javdb": "javdb",
    "theporndb": "theporndb",
    "avbase": "avbase",
    "wikidata": "wikipedia",
    "imdb": "wikipedia",
    "tmdb": "wikipedia",
    "twitter": "wikipedia",
    "instagram": "wikipedia",
    "fanza": "wikipedia",
}
"""provider_ids 的键 -> 给出它的站点 (``Actor.raw`` 里的站点键), 用来取页面名判断是不是组合页."""

_GROUP_NAME_RE = re.compile(r"[&＆×／/+＋]|\s(?:and|と)\s|ユニット|グループ")
"""页面名里出现这些字样的当成组合名 (``A & B``、``A×B``、``A／B``). ``・`` 与 ``、`` 不算: 外国人的名字里常有 ``・``."""

_MINNANO_RE = re.compile(r"actress(\d+)")


def is_group_name(name: str | None) -> bool:
    """页面名明显是组合名 (多个人的合集页), 不指向一个人."""
    return bool(name and _GROUP_NAME_RE.search(unicodedata.normalize("NFKC", name)))


class Verdict(StrEnum):
    STRONG = "strong"
    WEAK = "weak"


@dataclass(frozen=True)
class ActorDupInput:
    """一个演员实体里核对要用的材料 (由调用方从库里整理)."""

    id: int
    name: str
    aliases: tuple[str, ...] = ()
    provider_ids: Mapping[str, str] = field(default_factory=dict)
    source_urls: Mapping[str, str] = field(default_factory=dict)
    birthday: str | None = None
    films: frozenset[int] = frozenset()
    page_names: Mapping[str, str] = field(default_factory=dict)
    """站点 (``Actor.raw`` 的键) -> 该站页面上的名字."""
    aliases_locked: bool = False
    """别名被用户锁定: 合并要把对方的名字并进别名, 不能自动做."""


def normalize_provider_ids(provider_ids: Mapping[str, str]) -> dict[str, str]:
    """键 -> 可比较的值: minnano 存的是网址, 取 ``actress`` 后的数字; 其余去空白、转小写 (twitter / instagram 去掉 ``@``). gfriends 不进来 (不是 id)."""
    out: dict[str, str] = {}
    for key, raw in provider_ids.items():
        if key == "gfriends" or not isinstance(raw, str):
            continue
        value = raw.strip()
        if not value:
            continue
        if key == "minnano":
            found = _MINNANO_RE.search(value)
            value = found.group(1) if found else value
        elif key in {"twitter", "instagram"}:
            value = value.lstrip("@")
        out[key] = value.casefold()
    return out


def _gfriends_key(source_urls: Mapping[str, str]) -> str | None:
    """头像文件的路径 (gfriends 的 blob 网址去掉前缀并解码); 只用来发现候选, 不当证据."""
    url = source_urls.get("gfriends")
    if not url:
        return None
    return unquote(url.rsplit("/", 1)[-1]).casefold() or None


def _birthday_conflict(a: str | None, b: str | None) -> bool:
    """两边都有生日且不兼容 (一边是另一边的前缀, 如只有年份, 算兼容)."""
    if not a or not b:
        return False
    a, b = a.strip(), b.strip()
    return not (a.startswith(b) or b.startswith(a))


@dataclass
class _Pair:
    a: int
    b: int
    agree: dict[str, list[str]] = field(default_factory=dict)
    """站点组 -> 一致的键 (已去掉合集页)."""
    collective: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    image_only: bool = False
    alias_only: bool = False

    @property
    def strong(self) -> bool:
        return not self.conflicts and len(self.agree) >= STRONG_MIN_GROUPS


@dataclass
class DupGroup:
    """一组被认为是同一人的实体 (强证据时 ``members`` 可多于两个: 强证据的传递闭包, 且两两无矛盾), 或一对待审的候选."""

    verdict: Verdict
    members: list[int]
    """按主实体在前, 其余按 id 排序; 弱证据的组只有两个成员."""
    primary: int
    evidence: list[str] = field(default_factory=list)
    """给人看的依据 (一致的站点 / 矛盾 / 合集页 / 生日 / 同片出现)."""
    weak_reasons: list[str] = field(default_factory=list)
    """降为待审的原因; 强证据为空."""
    agree_groups: list[str] = field(default_factory=list)

    @property
    def sources(self) -> list[int]:
        return [m for m in self.members if m != self.primary]


def _pick_primary(members: Iterable[int], films: Mapping[int, int]) -> int:
    return min(members, key=lambda i: (-films.get(i, 0), i))


def _compare(
    x: ActorDupInput,
    y: ActorDupInput,
    ids: Mapping[int, Mapping[str, str]],
    collective: Mapping[tuple[str, str], set[int]],
    collective_keys: set[tuple[str, str]],
) -> _Pair:
    pair = _Pair(x.id, y.id)
    ix, iy = ids[x.id], ids[y.id]
    for key in sorted(ix.keys() & iy.keys()):
        group = ID_GROUPS.get(key, key)
        if ix[key] != iy[key]:
            pair.conflicts.append(f"{key} 不同 ({ix[key]} / {iy[key]})")
        elif (key, ix[key]) in collective_keys:
            sharers = sorted(collective[(key, ix[key])])
            pair.collective.append(f"{key}={ix[key]} 被 {len(sharers)} 个实体共用或页面名是组合名, 不算一致")
        else:
            pair.agree.setdefault(group, []).append(f"{key}={ix[key]}")
    if _birthday_conflict(x.birthday, y.birthday):
        pair.conflicts.append(f"生日不同 ({x.birthday} / {y.birthday})")
    shared_films = sorted(x.films & y.films)
    if shared_films:
        pair.notes.append(f"{len(shared_films)} 部影片同时挂着两边 (旧 NFO 里新旧写法并列时常见)")
    if not pair.agree:
        gx, gy = _gfriends_key(x.source_urls), _gfriends_key(y.source_urls)
        if gx and gx == gy:
            pair.image_only = True
            pair.notes.append("头像文件一致 (gfriends 按名字找图, 不是独立站, 不算证据)")
    return pair


def _name_keys(item: ActorDupInput) -> set[str]:
    return {k for n in item.aliases if (k := match_key(n))}


def _alias_link(x: ActorDupInput, y: ActorDupInput) -> bool:
    """一边的展示名 (含汉字或假名, 至少 3 个字符的比对键) 写在另一边的别名里."""
    kx, ky = match_key(x.name), match_key(y.name)
    return bool(
        (kx and len(kx) >= 3 and has_han_or_kana(x.name) and kx in _name_keys(y))
        or (ky and len(ky) >= 3 and has_han_or_kana(y.name) and ky in _name_keys(x))
    )


def judge_actor_duplicates(actors: Sequence[ActorDupInput]) -> list[DupGroup]:
    """演员实体里的重复候选: 强证据的合并成组 (传递闭包, 组内两两无矛盾), 其余候选对记弱证据 (待审).

    返回按主实体 id 排序; 没有候选的实体不出现. 同一个实体可以同时出现在一个强组和别的弱对里.
    """
    by_id = {a.id: a for a in actors}
    ids = {a.id: normalize_provider_ids(a.provider_ids) for a in actors}
    films = {a.id: len(a.films) for a in actors}

    # 共用 id 索引: (键, 值) -> 持有实体.
    holders: dict[tuple[str, str], set[int]] = defaultdict(set)
    for actor_id, mapping in ids.items():
        for key, value in mapping.items():
            holders[(key, value)].add(actor_id)
    collective_keys: set[tuple[str, str]] = set()
    for (key, value), sharers in holders.items():
        if len(sharers) >= COLLECTIVE_MIN_SHARERS:
            collective_keys.add((key, value))
            continue
        site = _ID_SITE.get(key)
        if site is not None and any(is_group_name(by_id[i].page_names.get(site)) for i in sharers):
            collective_keys.add((key, value))

    # 候选对: 共用 id 或同一头像文件; 展示名写在对方别名里.
    candidates: set[tuple[int, int]] = set()
    for sharers in holders.values():
        ordered = sorted(sharers)
        candidates.update((p, q) for n, p in enumerate(ordered) for q in ordered[n + 1 :])
    by_image: dict[str, list[int]] = defaultdict(list)
    for a in actors:
        if (image := _gfriends_key(a.source_urls)) is not None:
            by_image[image].append(a.id)
    for sharers in by_image.values():
        ordered = sorted(sharers)
        candidates.update((p, q) for n, p in enumerate(ordered) for q in ordered[n + 1 :])
    key_owner: dict[str, set[int]] = defaultdict(set)
    for a in actors:
        if (k := match_key(a.name)) and len(k) >= 3 and has_han_or_kana(a.name):
            key_owner[k].add(a.id)
    for a in actors:
        for k in _name_keys(a):
            for owner in key_owner.get(k, ()):
                if owner != a.id:
                    candidates.add((min(owner, a.id), max(owner, a.id)))

    pairs: dict[tuple[int, int], _Pair] = {}
    for p, q in sorted(candidates):
        pair = _compare(by_id[p], by_id[q], ids, holders, collective_keys)
        if not pair.agree and not pair.image_only and _alias_link(by_id[p], by_id[q]):
            pair.alias_only = True
            pair.notes.append("一边的展示名写在另一边的别名里, 没有站点 id 一致")
        pairs[(p, q)] = pair

    # 强证据对 -> 传递闭包; 组内任意两个成员有矛盾就整组降级 (逐对重新比).
    parent: dict[int, int] = {}

    def find(i: int) -> int:
        parent.setdefault(i, i)
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for (p, q), pair in pairs.items():
        if pair.strong:
            parent[find(p)] = find(q)
    clusters: dict[int, set[int]] = defaultdict(set)
    for i in list(parent):
        clusters[find(i)].add(i)

    out: list[DupGroup] = []
    downgraded: set[tuple[int, int]] = set()
    for members in clusters.values():
        ordered = sorted(members)
        inner = {
            (p, q): pairs.get((p, q)) or _compare(by_id[p], by_id[q], ids, holders, collective_keys)
            for n, p in enumerate(ordered)
            for q in ordered[n + 1 :]
        }
        bad = {k: v for k, v in inner.items() if v.conflicts}
        if bad:
            # 强证据对因为组内别的成员矛盾而降级: 这几对改记待审, 写明与谁矛盾.
            for k, v in inner.items():
                if v.strong:
                    downgraded.add(k)
                    v.notes.append(
                        "组内另有成员与之矛盾 ("
                        + "; ".join(f"{a}/{b}: {', '.join(c.conflicts)}" for (a, b), c in bad.items())
                        + ")"
                    )
            continue
        primary = _pick_primary(ordered, films)
        evidence: list[str] = []
        agree_groups: set[str] = set()
        for (p, q), v in inner.items():
            if v.agree:
                evidence.append(
                    f"{p}/{q}: " + "; ".join(f"{g}({', '.join(keys)})" for g, keys in sorted(v.agree.items()))
                )
                agree_groups.update(v.agree)
            evidence.extend(f"{p}/{q}: {c}" for c in v.collective)
            evidence.extend(f"{p}/{q}: {n}" for n in v.notes)
        out.append(
            DupGroup(
                Verdict.STRONG,
                [primary, *(m for m in ordered if m != primary)],
                primary,
                evidence=evidence,
                agree_groups=sorted(agree_groups),
            )
        )

    for (p, q), pair in pairs.items():
        if pair.strong and (p, q) not in downgraded:
            continue
        reasons: list[str] = []
        if pair.conflicts:
            reasons.append("有矛盾: " + "; ".join(pair.conflicts))
        if (p, q) in downgraded:
            reasons.append("组内另有成员矛盾")
        if pair.collective:
            reasons.append("共用 id 疑似合集页")
        if not pair.conflicts and len(pair.agree) < STRONG_MIN_GROUPS:
            if pair.agree:
                reasons.append(f"只有 {len(pair.agree)} 个独立站点组一致 (至少要 {STRONG_MIN_GROUPS} 个)")
            elif pair.image_only:
                reasons.append("只有头像文件一致")
            elif pair.alias_only:
                reasons.append("只有别名互相提到")
            else:
                reasons.append("没有一致的站点 id")
        evidence = []
        if pair.agree:
            evidence.append("一致: " + "; ".join(f"{g}({', '.join(keys)})" for g, keys in sorted(pair.agree.items())))
        evidence.extend(pair.collective)
        evidence.extend(pair.conflicts)
        evidence.extend(pair.notes)
        lead = _pick_primary((p, q), films)
        out.append(
            DupGroup(
                Verdict.WEAK,
                [lead, q if lead == p else p],
                lead,
                evidence=evidence,
                weak_reasons=reasons,
                agree_groups=sorted(pair.agree),
            )
        )
    out.sort(key=lambda g: (g.verdict is not Verdict.STRONG, g.primary, g.members))
    return out
