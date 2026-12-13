"""演员库里「同一个人的两条实体」的核对 (台账 Q185): 按资料站的站点 id 判定, 纯函数, 不读库.

判定口径 (每一对候选实体):

- **强证据**: 至少两个**独立站点组**的 id 一致, 其中至少一组是 minnano / javdb / theporndb, 并且没有任何矛盾.
  同一个站的 id 不同就是矛盾; 两边生日都有却不同也算矛盾 (降级).
- **弱证据**: 只有一个站点组一致 / 只有 avbase 与 wikipedia 系一致 / 只有头像文件一致 (gfriends 按名字找图, 不是独立站, 不算) /
  只是一边的展示名写在另一边的别名里, 或有矛盾. 只记待审, 不合并.
- **共用 id**: 同一个 id 被 3 个以上实体共用 (``COLLECTIVE_MIN_SHARERS``), 或页面名明显是组合名 (``is_group_name``) 时, 这个 id 不算一致:
  它可能是合集页 (不指向一个人), 也可能是同一个人建了三条以上实体, 两种情况都不自动合并, 转待审人工看.

**票按「哪个爬虫给的」分, 不按键名分** (``SITE_KEYS``): 一个站点组 = 一个爬虫站 (``Actor.raw`` 里的站点键), 每组最多一票.
theporndb 的 stash-box 链接会把 iafd / freeones / twitter / imdb / wikidata 等写进 provider_ids, 这些是 theporndb 一个站给的,
不能当别的站的票; 所以 id 取自 ``ActorDupInput.site_ids`` (站点 -> 该站快照里的 provider_ids), 只认各站自己的键, 不认识的键不计票.

- ``minnano`` / ``javdb`` / ``theporndb`` / ``avbase``: 各自一组 (avbase 的资料抄自 wikipedia, 但 avbase 自己的人物 id 是它自己的; 单独成组, 且不算「锚点」).
- ``wikipedia``: 该站快照里的 wikidata / imdb / tmdb / twitter / instagram / fanza (取自同一个 wikidata 条目), 同一组一票.
- ``gfriends``: 不算独立站 (只按名字找头像), 只用来发现候选.

锚点: 强证据至少要有 minnano / javdb / theporndb 之一一致 (``ANCHOR_GROUPS``); 只有 avbase 加 wikipedia 系不够.

**每票要过两关**: (1) 该站页面的主名或别名里要有这个实体自己的展示名 (按比对键比; id 是按名字或别名搜出来的, 页面不是这个名字的人不算);
(2) 该站的身份核对记录 (``actor_identity_records``) 若判了不通过 (``identity_failed_sites``), 这个站的票不算; 没有记录 (存量没核对过) 不当作不通过.
展示名的比对键少于 3 个字符、或不含汉字与假名 (如 ``miru``、``Nia``) 的, 同名的人多, 两边必须有共同作品佐证, 否则降为待审.

主实体 (``primary``): 影片数多者, 打平取 id 小者 (被并掉的一方影片改指过去, 改动最少, id 稳定).
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import unquote, urlsplit

from ..utils.name_key import has_han_or_kana, match_key

__all__ = [
    "ANCHOR_GROUPS",
    "COLLECTIVE_MIN_SHARERS",
    "SHORT_NAME_MIN_KEY",
    "SITE_KEYS",
    "STRONG_MIN_GROUPS",
    "ActorDupInput",
    "DupGroup",
    "Verdict",
    "is_group_name",
    "is_weak_name",
    "judge_actor_duplicates",
    "normalize_id",
    "normalize_provider_ids",
]

STRONG_MIN_GROUPS = 2
"""强证据至少要有几个独立站点组的 id 一致."""

COLLECTIVE_MIN_SHARERS = 3
"""同一个 id 被几个实体共用就不自动合并 (一个人最多有两条重复实体, 三条以上共用: 要么 id 指向的是合集页, 要么同一个人建了三条以上实体, 都交人工)."""

SHORT_NAME_MIN_KEY = 3
"""展示名的比对键至少几个字符才不算「短名」."""

SITE_KEYS: Mapping[str, frozenset[str]] = {
    "minnano": frozenset({"minnano"}),
    "javdb": frozenset({"javdb"}),
    "theporndb": frozenset({"theporndb"}),
    "avbase": frozenset({"avbase"}),
    "wikipedia": frozenset({"wikidata", "imdb", "tmdb", "twitter", "instagram", "fanza"}),
}
"""站点组 (= 给出 id 的爬虫站, ``Actor.raw`` 的键) -> 该站自己的 provider_ids 键. 不在表里的键不计票."""

ANCHOR_GROUPS: frozenset[str] = frozenset({"minnano", "javdb", "theporndb"})
"""强证据里至少要有一个的站点组."""

_GROUP_NAME_RE = re.compile(r"[&＆×／/+＋]|\s(?:and|と)\s|ユニット|グループ")
"""页面名里出现这些字样的当成组合名 (``A & B``、``A×B``、``A／B``). ``・`` 与 ``、`` 不算: 外国人的名字里常有 ``・``."""

_MINNANO_RE = re.compile(r"actress(\d+)")
_QID_RE = re.compile(r"Q\d+", re.IGNORECASE)
_IMDB_RE = re.compile(r"nm\d+", re.IGNORECASE)
_TMDB_RE = re.compile(r"(?:person/)?(\d+)")
_HOSTED_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:)?//|^(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}/", re.IGNORECASE)


def is_group_name(name: str | None) -> bool:
    """页面名明显是组合名 (多个人的合集页), 不指向一个人."""
    return bool(name and _GROUP_NAME_RE.search(unicodedata.normalize("NFKC", name)))


def is_weak_name(name: str) -> bool:
    """展示名太短或不含汉字假名: 同名的人多, 不能只靠站点 id 判定 (``miru``、``Nia`` 一类)."""
    key = match_key(name)
    return len(key) < SHORT_NAME_MIN_KEY or not has_han_or_kana(name)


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
    """``Actor.provider_ids`` (各站合并后的); 只在 ``site_ids`` 里没有某站时, 取该站自己的主键 (minnano / javdb / theporndb / avbase / wikidata) 补用."""
    site_ids: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    """站点 (``Actor.raw`` 的键) -> 该站快照里的 provider_ids; 票按这里的站点分组."""
    source_urls: Mapping[str, str] = field(default_factory=dict)
    birthday: str | None = None
    films: frozenset[int] = frozenset()
    page_names: Mapping[str, str] = field(default_factory=dict)
    """站点 (``Actor.raw`` 的键) -> 该站页面上的主名."""
    page_aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """站点 -> 该站页面上的别名."""
    identity_failed_sites: frozenset[str] = frozenset()
    """身份核对记录 (``actor_identity_records``) 判了不通过的站点: 这些站的 id 不计票."""
    locked_fields: frozenset[str] = frozenset()
    """被用户锁定的人物字段; 有任何锁定的实体不自动合并 (合并会改它的字段)."""
    name_pinned: bool = False
    """展示名是用户亲手改的 (``facet_name_pinned``): 自动来源不改它."""

    @property
    def aliases_locked(self) -> bool:
        return "aliases" in self.locked_fields


def normalize_id(key: str, raw: object) -> str | None:
    """一个 provider_ids 值 -> 可比较的值 (空值给 ``None``).

    网址与裸 id 归一: minnano 取 ``actress`` 后的数字; wikidata 取 ``Q`` 号; imdb 取 ``nm`` 号; tmdb 取人物数字; twitter / instagram 取用户名 (去 ``@``、网址、参数);
    其余取网址最后一段. 除 javdb (id 区分大小写) 外一律 casefold.
    """
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value or key == "gfriends":
        return None
    hosted = bool(_HOSTED_RE.match(value))
    segments: list[str] = []
    if hosted:
        parts = urlsplit(value if "//" in value else f"//{value}")
        segments = [unquote(p) for p in parts.path.split("/") if p]
        if not segments:
            return None
    if key == "minnano":
        found = _MINNANO_RE.search(value)
        return found.group(1) if found else value.casefold()
    if key == "wikidata":
        found = _QID_RE.search(value)
        return found.group().casefold() if found else value.casefold()
    if key == "imdb":
        found = _IMDB_RE.search(value)
        return found.group().casefold() if found else value.casefold()
    if key == "tmdb":
        found = _TMDB_RE.search(value)
        return found.group(1) if found else value.casefold()
    if key in {"twitter", "instagram"}:
        name = segments[0] if hosted else value
        return name.lstrip("@").strip().casefold() or None
    last = segments[-1] if hosted else value
    return last if key == "javdb" else last.casefold()


def normalize_provider_ids(provider_ids: Mapping[str, str]) -> dict[str, str]:
    """键 -> 可比较的值 (见 ``normalize_id``); gfriends 与空值不进来."""
    out: dict[str, str] = {}
    for key, raw in provider_ids.items():
        if (value := normalize_id(key, raw)) is not None:
            out[key] = value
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
class _Votes:
    """一个实体的票: 站点组 -> {键: 归一后的值}."""

    seen: dict[str, dict[str, str]] = field(default_factory=dict)
    """各站给的 id (身份核对没否决的), 用来查矛盾."""
    valid: dict[str, dict[str, str]] = field(default_factory=dict)
    """其中页面上有自己展示名的站: 才算票."""
    dropped: list[str] = field(default_factory=list)


def _page_has_name(item: ActorDupInput, site: str) -> bool:
    own = match_key(item.name)
    if not own:
        return False
    names = [item.page_names.get(site), *item.page_aliases.get(site, ())]
    return any(n and match_key(n) == own for n in names)


def _votes_of(item: ActorDupInput) -> _Votes:
    votes = _Votes()
    for site, keys in SITE_KEYS.items():
        if site in item.identity_failed_sites:
            if site in item.site_ids or any(k in item.provider_ids for k in keys):
                votes.dropped.append(f"{item.name}: {site} 的身份核对没通过, 不计票")
            continue
        given: Mapping[str, str] | None = item.site_ids.get(site)
        if given is None:
            # 没有该站的快照 (存量数据): 只取该站自己的主键.
            main = "wikidata" if site == "wikipedia" else site
            given = {main: item.provider_ids[main]} if main in item.provider_ids else {}
        cleaned = {k: v for k, raw in given.items() if k in keys and (v := normalize_id(k, raw)) is not None}
        if not cleaned:
            continue
        votes.seen[site] = cleaned
        if _page_has_name(item, site):
            votes.valid[site] = cleaned
        else:
            votes.dropped.append(f"{item.name}: {site} 页面上没有这个展示名, 不计票")
    return votes


@dataclass
class _Pair:
    a: int
    b: int
    agree: dict[str, list[str]] = field(default_factory=dict)
    """站点组 -> 一致的键 (已去掉共用 id)."""
    collective: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    image_only: bool = False
    alias_only: bool = False
    short_name: list[str] = field(default_factory=list)
    """展示名太短或不含汉字假名、又没有共同作品: 同名的人多, 不自动合并."""

    @property
    def anchored(self) -> bool:
        return bool(ANCHOR_GROUPS & self.agree.keys())

    @property
    def strong(self) -> bool:
        return not self.conflicts and not self.short_name and len(self.agree) >= STRONG_MIN_GROUPS and self.anchored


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
    votes: Mapping[int, _Votes],
    holders: Mapping[tuple[str, str, str], set[int]],
    collective_keys: set[tuple[str, str, str]],
) -> _Pair:
    pair = _Pair(x.id, y.id)
    vx, vy = votes[x.id], votes[y.id]
    for group in sorted(vx.seen.keys() & vy.seen.keys()):
        sx, sy = vx.seen[group], vy.seen[group]
        for key in sorted(sx.keys() & sy.keys()):
            if sx[key] != sy[key]:
                pair.conflicts.append(f"{group} 的 {key} 不同 ({sx[key]} / {sy[key]})")
    for group in sorted(vx.valid.keys() & vy.valid.keys()):
        sx, sy = vx.valid[group], vy.valid[group]
        for key in sorted(sx.keys() & sy.keys()):
            if sx[key] != sy[key]:
                continue  # 矛盾已在上面记过
            if (group, key, sx[key]) in collective_keys:
                sharers = sorted(holders[(group, key, sx[key])])
                pair.collective.append(
                    f"{group}.{key}={sx[key]} 被 {len(sharers)} 个实体共用或页面名是组合名, 可能是合集页也可能是同一人的多条实体, 不算一致"
                )
            else:
                pair.agree.setdefault(group, []).append(f"{key}={sx[key]}")
    if _birthday_conflict(x.birthday, y.birthday):
        pair.conflicts.append(f"生日不同 ({x.birthday} / {y.birthday})")
    shared_films = sorted(x.films & y.films)
    if shared_films:
        pair.notes.append(f"{len(shared_films)} 部影片同时挂着两边 (旧 NFO 里新旧写法并列时常见)")
    pair.notes.extend(vx.dropped)
    pair.notes.extend(vy.dropped)
    if pair.agree and not shared_films:
        weak = [n for n in (x.name, y.name) if is_weak_name(n)]
        if weak:
            pair.short_name.append(f"展示名 {'、'.join(weak)} 太短或不含汉字假名, 同名的人多, 没有共同作品佐证")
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
    votes = {a.id: _votes_of(a) for a in actors}
    films = {a.id: len(a.films) for a in actors}

    # 共用 id 索引: (站点组, 键, 值) -> 持有实体 (只算页面上有自己展示名的票).
    holders: dict[tuple[str, str, str], set[int]] = defaultdict(set)
    for actor_id, vote in votes.items():
        for group, mapping in vote.valid.items():
            for key, value in mapping.items():
                holders[(group, key, value)].add(actor_id)
    collective_keys: set[tuple[str, str, str]] = set()
    for (group, key, value), sharers in holders.items():
        if len(sharers) >= COLLECTIVE_MIN_SHARERS or any(
            is_group_name(by_id[i].page_names.get(group)) for i in sharers
        ):
            collective_keys.add((group, key, value))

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
        pair = _compare(by_id[p], by_id[q], votes, holders, collective_keys)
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
            (p, q): pairs.get((p, q)) or _compare(by_id[p], by_id[q], votes, holders, collective_keys)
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
            reasons.append("共用 id 疑似合集页或同一人的多条实体")
        reasons.extend(pair.short_name)
        if not pair.conflicts and pair.agree and len(pair.agree) < STRONG_MIN_GROUPS:
            reasons.append(f"只有 {len(pair.agree)} 个独立站点组一致 (至少要 {STRONG_MIN_GROUPS} 个)")
        elif not pair.conflicts and pair.agree and not pair.anchored:
            reasons.append(
                f"一致的站点组 ({'、'.join(sorted(pair.agree))}) 里没有 {'、'.join(sorted(ANCHOR_GROUPS))} 之一"
            )
        if not pair.conflicts and not pair.agree:
            if pair.image_only:
                reasons.append("只有头像文件一致")
            elif pair.alias_only:
                reasons.append("只有别名互相提到")
            elif not pair.collective:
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
