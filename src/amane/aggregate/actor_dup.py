"""演员库里「同一个人的两条实体」的核对 (台账 Q185): 按资料站的站点 id 判定, 纯函数, 不读库.

判定口径 (每一对候选实体):

- **强证据**: 没有任何矛盾、没有短名问题, 且下面三条之一成立 (``_Pair.id_strong``):
  (1) 至少两个**独立站点组**的 id 一致, 其中至少一组是 minnano / javdb / theporndb;
  (2) DMM 女优编号一致 (``dmm_same``: 影片署名的编号相同, 或 wikipedia 的 fanza 相同且另有 avbase / minnano / javdb / theporndb 之一一致),
  单独就算, 不要求第二个站点组;
  (3) 单一信息源 (``single_source``, 设了 ``single_source_min`` 时): 只有一个站点组一致, 但交叉署名够这么多条.
  同一个站的 id 不同就是矛盾; 两边生日都有却不同也算矛盾 (降级). DMM 女优编号一致时, wikipedia 站给的编号不同不算矛盾.
- **弱证据** (不满足上面任何一条时): 只有一个站点组一致 / 只有 avbase 与 wikipedia 系一致 / 只有头像文件一致 (gfriends 按名字找图, 不是独立站, 不算) /
  只是一边的展示名写在另一边的别名里, 或有矛盾. 只记待审, 不合并.
- **共用 id**: 同一个 id 被 3 个以上实体共用 (``COLLECTIVE_MIN_SHARERS``), 或页面名明显是组合名 (``is_group_name``) 时, 这个 id 不算一致:
  它可能是合集页 (不指向一个人), 也可能是同一个人建了三条以上实体, 两种情况都不自动合并, 转待审人工看.

**票按「哪个爬虫给的」分, 不按键名分** (``SITE_KEYS``): 一个站点组 = 一个爬虫站 (``Actor.raw`` 里的站点键), 每组最多一票.
theporndb 的 stash-box 链接会把 iafd / freeones / twitter / imdb / wikidata 等写进 provider_ids, 这些是 theporndb 一个站给的,
不能当别的站的票; 所以 id 取自 ``ActorDupInput.site_ids`` (站点 -> 该站快照里的 provider_ids), 只认各站自己的键, 不认识的键不计票.

- ``minnano`` / ``javdb`` / ``theporndb`` / ``avbase``: 各自一组 (avbase 的资料抄自 wikipedia, 但 avbase 自己的人物 id 是它自己的; 单独成组, 且不算「锚点」).
- ``wikipedia``: 该站快照里的 wikidata / imdb / tmdb / twitter / instagram / fanza (取自同一个 wikidata 条目), 同一组一票.
- ``dmm``: 影片来源 (DMM / r18dev) 署名时给出的女优编号 (``actor_site_ids``, 刮影片时记): 编号相同说明 DMM 自己认为是同一人, 不同是同名分人 / 改名后不是同一人的硬依据;
  只算一票、不算「锚点」; 实体下出现两个以上编号 (混了同名的人) 不计票.
- ``gfriends``: 不算独立站 (只按名字找头像), 只用来发现候选.

锚点: 上面第 (1) 条至少要有 minnano / javdb / theporndb 之一一致 (``ANCHOR_GROUPS``); 只有 avbase 加 wikipedia 系不够.

**每票要过两关**: (1) 该站页面的主名或别名里要有这个实体自己的展示名 (按比对键比; id 是按名字或别名搜出来的, 页面不是这个名字的人不算);
(2) 该站的身份核对记录 (``actor_identity_records``) 若判了不通过 (``identity_failed_sites``), 这个站的票不算; 没有记录 (存量没核对过) 不当作不通过.
展示名的比对键少于 3 个字符、或不含汉字与假名 (如 ``miru``、``Nia``) 的, 同名的人多, 两边必须有共同作品佐证, 否则降为待审.

**交叉署名佐证** (``judge_actor_duplicates`` 的 ``credits``): 影片站各自维护演员档案, 演员改名后站点会把旧片挂到新名字下. 实体 A 名下的影片 F, 在某个站 S 的
最新快照里署名含 B 的正式名或别名、且不含 A 的正式名或别名, 就记一条 ``(F, S, B 的名字)`` (反方向也算; 同一部片在多个站出现按站各记一条). 它**只当佐证、不当锚点**:
站点自己也会认错人, 所以不能单靠它判强证据; 站 id 的强证据条件不变, 再加一条: 至少要有 1 条交叉署名, 否则降为待审 (写明「没有交叉署名佐证」).
免这一条的两种情况 (``cross_waived``): 一方在库里 0 部影片; DMM 女优编号一致 (一方名字太短且有多部影片、又没有锚点站佐证的除外). 弱证据的组也统计、列在依据里,
但不改变它们的判定. 这条规则只会把原来的强降级, 不会把弱升级. ``credits=None`` 表示不核这一条 (只给单元测试的纯函数用).

交叉署名的细则 (``_cross_credits``):

- **同源的站不算**: 每一对按它自己的站 id 一致的站点组 (``pair.agree``) 动态排除 (javdb / theporndb / minnano 的影片署名和它们自己的站 id 是同一个判断, 不能各算一票);
  wikipedia 靠 ``fanza`` 一致时再排除 dmm 组 (fanza 女优 id 就是 DMM 自己的记录); 旧 NFO (``local_nfo``) 恒排除 (``CROSS_CREDIT_EXCLUDED_GROUPS``).
- **多人片可以算, 合演不算**: 该站 (已去掉男优的) 名单里没有这一方、有对方的名字就记一条, 名单几人不限; 但只要这部片有任何一个来源 (含旧 NFO 与被同源排除的站)
  同时列出这一方独有的名字和 (对方独有的名字或两边共有的名字), 就可能是两个人合演、站点漏列了一方, 这部片整部不产生交叉署名. javlibrary 名单被截断的 (``is_capped_javlibrary``, 记在 ``FilmCredits.capped``) 本身不产生交叉署名, 但照样参与合演排除与锚.
- **要有锚**: 这部片至少有一个来源 (含旧 NFO, 它只证明挂接, 不算佐证) 署着这一方独有的名字, 才算这部片确实是这一方的; 否则可能是别名污染 (Q181 型: 别名表里混进了别人的名字).
- 两边别名表互相收着对方的正式名时, 判「署名里有没有自己」要把对方的正式名从自己的名字集合里去掉; 只单向收录时不去.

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
from .actor_identity import identity_key, source_group
from .actor_merge import site_group
from .name_strength import SHORT_KANA_MAX, SHORT_NAME_MIN_KEY, is_short_kana, is_weak_name

__all__ = [
    "ANCHOR_GROUPS",
    "BODY_FAR_CM",
    "BODY_TOLERANCE_CM",
    "COLLECTIVE_MIN_SHARERS",
    "CROSS_CREDIT_EXCLUDED_GROUPS",
    "CROSS_CREDIT_SHOWN",
    "NOT_SAME_MIN_GROUPS",
    "NO_COMPARABLE_FILMS_NOTE",
    "NO_CREDIT_STORE_REASON",
    "NO_CROSS_CREDIT_REASON",
    "SHORT_KANA_MAX",
    "SHORT_NAME_MIN_KEY",
    "SITE_KEYS",
    "STRONG_MIN_GROUPS",
    "ActorDupInput",
    "DupGroup",
    "FilmCredits",
    "Verdict",
    "WeakKind",
    "birthday_conflict",
    "is_group_name",
    "is_short_kana",
    "is_weak_name",
    "judge_actor_duplicates",
    "nfo_only_cast",
    "normalize_id",
    "normalize_provider_ids",
    "profile_evidence",
]

STRONG_MIN_GROUPS = 2
"""强证据至少要有几个独立站点组的 id 一致."""

COLLECTIVE_MIN_SHARERS = 3
"""同一个 id 被几个实体共用就不自动合并 (一个人最多有两条重复实体, 三条以上共用: 要么 id 指向的是合集页, 要么同一个人建了三条以上实体, 都交人工)."""

SITE_KEYS: Mapping[str, frozenset[str]] = {
    "minnano": frozenset({"minnano"}),
    "javdb": frozenset({"javdb"}),
    "theporndb": frozenset({"theporndb"}),
    "avbase": frozenset({"avbase"}),
    "wikipedia": frozenset({"wikidata", "imdb", "tmdb", "twitter", "instagram", "fanza"}),
    "dmm": frozenset({"dmm"}),
}
"""站点组 (= 给出 id 的爬虫站, ``Actor.raw`` 的键) -> 该站自己的 provider_ids 键. 不在表里的键不计票."""

ANCHOR_GROUPS: frozenset[str] = frozenset({"minnano", "javdb", "theporndb"})
"""强证据里至少要有一个的站点组."""

CROSS_CREDIT_EXCLUDED_GROUPS: frozenset[str] = frozenset({"local_nfo"})
"""恒不算交叉署名的站点组: 旧 MDCx 的 NFO 是用户自己的旧数据, 不是站点对影片的独立陈述, 也不独立于演员库本身 (演员名就是从它来的).

其余按每一对动态排除 (``_excluded_groups``): 这一对已用来判站 id 一致的站点组 (avbase / minnano 与它的影片来源同组 / javdb / theporndb ...), 它们的影片署名与站 id 同源.
"""

FANZA_KEY = "fanza"
DMM_GROUP = "dmm"
"""wikipedia 靠 ``fanza`` 一致时, 同时排除的影片站点组 (dmm / r18dev / wayback_dmm 同属一组)."""

CROSS_CREDIT_SHOWN = 3
"""依据里最多逐条列几条交叉署名 (其余只写总数)."""

NOT_SAME_MIN_GROUPS = 2
"""明确是不同的人至少要有几个独立站点组的站点 id 不同 (且没有任何一个站点 id 一致)."""

NO_COMPARABLE_FILMS_NOTE = "一方在库里没有作品, 交叉署名无从佐证, 免这一条"

NO_CROSS_CREDIT_REASON = "没有交叉署名佐证"
NO_CREDIT_STORE_REASON = "来源库不可用, 未核交叉署名"
"""来源库取不到时 (只有预演会走到, 真跑直接失败) 换用的降级原因, 与「没有交叉署名佐证」分开."""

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


class Verdict(StrEnum):
    STRONG = "strong"
    WEAK = "weak"


class WeakKind(StrEnum):
    CONTRADICTORY = "contradictory"
    """(用户 12-30) 站点编号说是两个人, 资料又说是同一个人: 依据互相矛盾, 进待审, 不记「不是同一人」."""
    DIFFERENT = "different"
    """明确是不同的人 (``_Pair.different_people``): 记为「不是同一人」, 以后不再提."""
    IMAGE_ONLY = "image_only"
    """只有头像文件一致 (gfriends 不是证据): 不构成候选, 撤回."""
    ALIAS_ONLY = "alias_only"
    """只有一边的展示名写在另一边的别名里: 调用方再查别的站的页面是否互列两名 (第二条证据)."""
    OTHER = "other"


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
    birthday_source: str = ""
    """(fork, Q561) 生日库值出自哪个站 (``Actor.field_sources["birthday"]``); 说不出为空."""
    films: frozenset[int] = frozenset()
    nfo_films: frozenset[int] = frozenset()
    """(fork, Q548) ``films`` 里只靠旧 NFO 出演名单挂上她的片: 不算作品重合 (只在查差一个字的对时填)."""
    page_names: Mapping[str, str] = field(default_factory=dict)
    """站点 (``Actor.raw`` 的键) -> 该站页面上的主名."""
    page_aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """站点 -> 该站页面上的别名."""
    identity_failed_sites: frozenset[str] = frozenset()
    """身份核对记录 (``actor_identity_records``) 判了不通过的站点: 这些站的 id 不计票."""
    confirmed_sites: frozenset[str] = frozenset()
    """身份核对通过、且与库里影片有作品重合的站点: 弱名 (短假名 / 多人共用等) 的一方只认这些站的 id (按名搜到的页面说明不了什么)."""
    locked_fields: frozenset[str] = frozenset()
    """被用户锁定的人物字段; 有任何锁定的实体不自动合并 (合并会改它的字段)."""
    name_pinned: bool = False
    """展示名是用户亲手改的 (``facet_name_pinned``): 自动来源不改它."""
    body: Mapping[str, int] = field(default_factory=dict)
    """(fork) 人物资料里的身高 / 三围 (``height`` / ``bust`` / ``waist`` / ``hip``, 有值的才给): 名字之外的内容证据, 两边一致或相差很大都写进判定依据 (``_content_notes``)."""
    mixed_ids: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """站点 -> 影片署名里出现的两个以上站点人物编号 (如 ``dmm``): 同名的两个人混在这一个实体下, 该站编号不计票, 也不自动合并 (转待审, 依据里写明「同名分人」)."""

    @property
    def aliases_locked(self) -> bool:
        return "aliases" in self.locked_fields


@dataclass(frozen=True)
class FilmCredits:
    """影片站对影片的署名 (取自来源库 ``snapshots`` 的最新快照): 影片 id -> 站点 -> 该站这部片署名里的演员名.

    名单由调用方整理过: 已去掉男优; 名单被截断的站记在 ``capped``.
    """

    numbers: Mapping[int, str] = field(default_factory=dict)
    """影片 id -> 番号 (只用来写依据)."""
    sites: Mapping[int, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)
    capped: Mapping[int, frozenset[str]] = field(default_factory=dict)
    """影片 id -> 名单被截断的站 (javlibrary 名单恰为展示上限): 名单可能漏了人, 本身不产生交叉署名, 但照样参与合演排除与锚的判断."""


_BROKEN_IDS = frozenset({"http:", "https:"})
"""网址套网址之类写坏的值归一后只剩协议头, 不是编号: 当作没有, 免得不同的人被当成同号."""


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
        name = name.lstrip("@").strip().casefold()
        return None if name in _BROKEN_IDS else name or None
    last = segments[-1] if hosted else value
    if last.casefold() in _BROKEN_IDS:
        return None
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


def _known_prefix(value: str) -> str:
    """去掉 ``-00`` 占位段, 只留已知的 ``YYYY`` / ``YYYY-MM`` / ``YYYY-MM-DD``."""
    parts = value.strip().split("-")
    known: list[str] = []
    for part in parts:
        if part.strip("0") == "" and known:
            break
        known.append(part)
    return "-".join(known)


def birthday_conflict(a: str | None, b: str | None) -> bool:
    """两边都有生日且不兼容 (按共同已知精度比较: 一边只有年份或年月, 另一边是完整日期, 算兼容).

    ``YYYY-00-00`` / ``YYYY-MM-00`` 的 00 表示不知道, 先去掉再比前缀.
    """
    if not a or not b:
        return False
    a, b = _known_prefix(a), _known_prefix(b)
    if not a or not b:
        return False
    return not (a.startswith(b) or b.startswith(a))


DMM_ANCHOR_GROUPS: frozenset[str] = ANCHOR_GROUPS | {"avbase"}
"""wikipedia 的 fanza 编号一致时, 至少要有其中一个站点组也一致才算数 (wikipedia 页面是按名字搜来的, 有搜错的)."""


def _short_multi_film(item: ActorDupInput) -> bool:
    """展示名太短 / 不含汉字假名 / 只有名的短假名, 且在库里有多部影片."""
    return len(item.films) >= 2 and (is_weak_name(item.name) or is_short_kana(item.name))


def _dmm_ids(item: ActorDupInput) -> frozenset[str]:
    """影片署名里的 DMM 女优编号 (官方给的, ``site_ids["dmm"]``): 单独就是硬依据. 身份核对没通过的不算."""
    if DMM_GROUP in item.identity_failed_sites:
        return frozenset()
    value = normalize_id("dmm", (item.site_ids.get(DMM_GROUP) or {}).get("dmm"))
    return frozenset({value}) if value else frozenset()


def _fanza_ids(item: ActorDupInput) -> frozenset[str]:
    """wikipedia 快照 (按名字搜页面得来) 与合并后 provider_ids 里的 fanza 编号: 只有锚点站也一致才算数."""
    found: set[str] = set()
    if "wikipedia" not in item.identity_failed_sites:
        for raw in ((item.site_ids.get("wikipedia") or {}).get(FANZA_KEY), item.provider_ids.get(FANZA_KEY)):
            if value := normalize_id(FANZA_KEY, raw):
                found.add(value)
    return frozenset(found)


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
    conflict_groups: list[str] = field(default_factory=list)
    """站点 id 不同的站点组 (身份核对没否决的站、两边都有 id; 生日不同不在内)."""
    names_listed: bool = False
    """一方的可信页面 (或库里别名) 列出了对方的展示名: 两个名字被资料站放在一起, 不自动判成不同人."""
    cross_waived: bool = False
    """没有可比作品 (一方在库里 0 部): 交叉署名无从佐证, 免这一条 (``NO_COMPARABLE_FILMS_NOTE``)."""
    cross: list[tuple[str, str, str]] = field(default_factory=list)
    """交叉署名: (番号, 站, 署名里的对方名字)."""
    one_char: bool = False
    """展示名只差一个字且有旁证 (``one_char_candidates``): 证据不够合并的进待审, 不按站点 id 不同直接判「不是同一人」."""
    cross_required: bool = False
    """是否核交叉署名 (``judge_actor_duplicates`` 给了 ``credits``)."""
    dmm_same: bool = False
    """两边的 DMM 女优编号相同 (用户 12-18: 最硬的依据): 强证据, 免交叉署名与短名限制; 别的站里只有 wikipedia (按名字搜出来、未经作品核对) 给的编号不同不算矛盾."""
    single_source_min: int = 0
    """单一信息源可用所需的交叉署名条数 (0 = 不启用, 沿用至少两个站点组); 见 ``single_source``."""

    @property
    def anchored(self) -> bool:
        return bool(ANCHOR_GROUPS & self.agree.keys())

    @property
    def single_source(self) -> bool:
        """单一信息源也可用 (用户 2026-12-18 定): 只有一个站点组的 id 一致, 但有至少 ``single_source_min`` 条交叉署名 (影片站把一方的作品署在另一方名下,
        即查得到相关作品), 且没有别的来源矛盾 / 共用 id / 短名. 一方没有作品 (占位式的实体: 只有名字, 没有作品可对照) 时没有交叉署名, 不适用."""
        return (
            self.single_source_min > 0
            and len(self.agree) == 1
            and self.cross_required
            and len(self.cross) >= self.single_source_min
        )

    @property
    def id_strong(self) -> bool:
        """站 id 的强证据条件 (不含交叉署名); 单一信息源见 ``single_source``."""
        if self.conflicts or self.short_name:
            return False
        return self.dmm_same or (len(self.agree) >= STRONG_MIN_GROUPS and self.anchored) or self.single_source

    @property
    def strong(self) -> bool:
        return self.id_strong and (bool(self.cross) or not self.cross_required or self.cross_waived)

    @property
    def different_people(self) -> bool:
        """明确是不同的人: 没有任何站点 id 一致, 至少 ``NOT_SAME_MIN_GROUPS`` 个独立站点组的 id 不同 (同站 id 不同 = 两个页面),
        或 DMM 署名里的女优编号不同 (``DMM_GROUP``: DMM 自己的编号体系, 编号不同就是不同的人, 一个组就够);
        有共用 id 疑似合集页、或一方的可信页面 / 库里别名列着对方展示名的不下这个结论."""
        return (
            not self.agree
            and not self.collective
            and not self.names_listed
            and (
                DMM_GROUP in self.conflict_groups
                or len({source_group(g) for g in self.conflict_groups}) >= NOT_SAME_MIN_GROUPS
            )
        )

    @property
    def lacks_credit(self) -> bool:
        return self.id_strong and not self.strong

    def cross_evidence(self) -> list[str]:
        lines = [f"交叉署名: {number} {site}={name}" for number, site, name in self.cross[:CROSS_CREDIT_SHOWN]]
        if len(self.cross) > CROSS_CREDIT_SHOWN:
            lines.append(f"交叉署名共 {len(self.cross)} 条")
        return lines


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
    waived: bool = False
    """强证据里有一对因没有可比作品免了交叉署名 (调用方再核性别 / 名单分列等硬反证)."""
    basis: str = ""
    """强证据的依据说明 (写进审核行理由); 空表示按默认的「站点 id 一致 + 交叉署名」."""
    weak_kind: WeakKind | None = None
    """弱证据的类别 (``WeakKind``), 调用方按类别决定: 记待审 / 记「不是同一人」/ 撤回 / 走第二条证据."""
    dmm_apart: bool = False
    """(fork) 两人的 DMM 女优编号不同: 「不是同一人」的硬依据."""
    links: list[tuple[int, int]] = field(default_factory=list)
    """(fork) 强证据组里有直接依据的成员对 (组是传递闭包, 不是每两个成员都有); 组里有驳回过的一对要拆开时按它分."""

    @property
    def sources(self) -> list[int]:
        return [m for m in self.members if m != self.primary]


ONE_CHAR_MIN_KEY = 4
"""只差一个字的两个名字, 比对键至少这么长才当候选: 太短的名字差一个字就是另一个名字."""
ONE_CHAR_MIN_BODY = 3
"""「三围相同」至少要有这么多项 (身高、胸、腰、臀里) 两边都有且相等."""


def _one_char_pairs(keys: Sequence[str]) -> set[tuple[int, int]]:
    """(fork) 比对键编辑距离恰为 1 (换、增、删一个字) 的下标对 (小, 大). 建索引找, 不两两比: 演员有几千位时两两比要几百万次."""
    by_key: dict[str, list[int]] = defaultdict(list)
    buckets: dict[tuple[int, str], list[int]] = defaultdict(list)
    """(位置, 去掉该位置的字后剩下的串) -> 下标: 同桶且键不相等的两个只在这一位不同 (长度必然相同)."""
    for i, key in enumerate(keys):
        by_key[key].append(i)
        for pos in range(len(key)):
            buckets[(pos, key[:pos] + key[pos + 1 :])].append(i)
    found: set[tuple[int, int]] = set()
    for members in buckets.values():
        if len(members) < 2:
            continue
        for n, i in enumerate(members):
            found.update((i, j) for j in members[n + 1 :] if keys[i] != keys[j])
    for i, key in enumerate(keys):  # 增删一个字: 去掉一个字后正好是另一个较短的键
        for pos in range(len(key)):
            found.update((min(i, j), max(i, j)) for j in by_key.get(key[:pos] + key[pos + 1 :], ()))
    return found


def one_char_candidates(actors: Sequence[ActorDupInput]) -> dict[tuple[int, int], str]:
    """展示名只差一个字、且有旁证的对 -> 旁证. 旁证: 生日相同且身材相同, 或 DMM 女优编号相同, 或有作品重合 (站内编号相同的本来就是候选).
    没有旁证的不收: 差一个字的不同人太多."""
    named = [
        (a, k) for a in actors if (k := match_key(a.name)) and len(k) >= ONE_CHAR_MIN_KEY and has_han_or_kana(a.name)
    ]
    out: dict[tuple[int, int], str] = {}
    for i, j in _one_char_pairs([k for _, k in named]):
        x, y = named[i][0], named[j][0]
        if x.id == y.id:
            continue
        why: list[str] = []
        same_body = [k for k in x.body.keys() & y.body.keys() if x.body[k] == y.body[k]]
        if (
            x.birthday
            and x.birthday == y.birthday
            and len(same_body) >= ONE_CHAR_MIN_BODY
            and len(same_body) == len(x.body.keys() & y.body.keys())
        ):
            why.append(f"生日与身材相同 ({x.birthday})")
        if _dmm_ids(x) & _dmm_ids(y):
            why.append("DMM 女优编号相同")
        if (x.films - x.nfo_films) & (y.films - y.nfo_films):  # (fork, Q548)
            why.append("有作品重合")
        if why:
            out[(min(x.id, y.id), max(x.id, y.id))] = "、".join(why)
    return out


def nfo_only_cast(raw: Mapping[str, object], names: Sequence[str]) -> bool:
    """(fork, Q548) 这部片的快照里, 只有旧 NFO 的出演名单写着她 (``names`` 任一写法), 网上来源的名单都没写."""
    wanted = {identity_key(n) for n in names}
    old = web = False
    for source, snapshot in raw.items():
        entries = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
        if not isinstance(entries, list):
            continue
        listed = any(
            isinstance(e, Mapping) and isinstance(e.get("name"), str) and identity_key(e["name"]) in wanted
            for e in entries
        )
        if source.split(":", 1)[0] == "local_nfo":
            old = old or listed
        else:
            web = web or listed
    return old and not web


def _pick_primary(members: Iterable[int], films: Mapping[int, int]) -> int:
    return min(members, key=lambda i: (-films.get(i, 0), i))


def _compare(
    x: ActorDupInput,
    y: ActorDupInput,
    votes: Mapping[int, _Votes],
    holders: Mapping[tuple[str, str, str], set[int]],
    collective_keys: set[tuple[str, str, str]],
    credits: FilmCredits | None = None,
    alias_holders: Mapping[str, set[int]] | None = None,
    single_source_min: int = 0,
    dmm_shared: frozenset[str] = frozenset(),
) -> _Pair:
    pair = _Pair(x.id, y.id, single_source_min=single_source_min)
    weak_side = {x.id: _is_weak_side(x, y, alias_holders), y.id: _is_weak_side(y, x, alias_holders)}
    vx, vy = votes[x.id], votes[y.id]
    for group in sorted(vx.seen.keys() & vy.seen.keys()):
        sx, sy = vx.seen[group], vy.seen[group]
        for key in sorted(sx.keys() & sy.keys()):
            if sx[key] != sy[key]:
                pair.conflicts.append(f"{group} 的 {key} 不同 ({sx[key]} / {sy[key]})")
                # 弱名一方只认有作品重合的站的 id; 其余站的 id 只当矛盾 (挡合并), 不拿来下「不是同一人」
                counted = all(group in side.confirmed_sites or not weak_side[side.id] for side in (x, y))
                if counted and group not in pair.conflict_groups:
                    pair.conflict_groups.append(group)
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
    pair.names_listed = _mentions(x, y) or _mentions(y, x)
    if birthday_conflict(x.birthday, y.birthday):
        pair.conflicts.append(f"生日不同 ({x.birthday} / {y.birthday})")
    shared_films = sorted(x.films & y.films)
    if shared_films:
        pair.notes.append(f"作品重叠: {len(shared_films)} 部影片同时挂着两边 (旧 NFO 里新旧写法并列时常见)")
    pair.notes.extend(_content_notes(x, y))
    pair.notes.extend(vx.dropped)
    pair.notes.extend(vy.dropped)
    for item in (x, y):
        for site, ids in sorted(item.mixed_ids.items()):
            # 同名分人: 实体下混了两个以上编号, 不自动合并, 转待审让人看 (哪几个编号、需要拆还是并)
            pair.conflicts.append(
                f"{item.name} 下有 {len(ids)} 个 {site} 编号 ({'、'.join(ids)}): 疑似同名分人, 不自动合并"
            )
    dx, dy = _dmm_ids(x), _dmm_ids(y)
    anchor_agree = bool(DMM_ANCHOR_GROUPS & pair.agree.keys())
    official_same = bool(dx & dy) and (bool((dx & dy) - dmm_shared) or pair.anchored)
    fanza_same = bool(_fanza_ids(x) & _fanza_ids(y)) and anchor_agree
    # 名字太短 (同名的人多) 的一方在库里有多部片: DMM 署名的编号一致仍要交叉署名、或至少一个锚点站的 id 也一致才算数 (影片署名把片挂错了人时, 多部片的
    # 实体不能只凭一个编号并走); 没有交叉署名可查 (``credits`` 没给) 时, 只有锚点站一致才算.
    short_multi = official_same and not fanza_same and not anchor_agree and any(_short_multi_film(i) for i in (x, y))
    if short_multi and credits is None:
        official_same = False
        pair.notes.append("DMM 女优编号一致, 但一方名字太短且有多部影片, 没有锚点站佐证, 不单凭编号判定")
    if official_same or fanza_same:
        pair.dmm_same = True
        soft = [c for c in pair.conflicts if c.startswith("wikipedia 的")]
        if soft:
            pair.conflicts = [c for c in pair.conflicts if c not in soft]
            pair.conflict_groups = [g for g in pair.conflict_groups if g != "wikipedia"]
            pair.notes.append(
                "DMM 女优编号一致, wikipedia 站给的编号不同不算矛盾 (按名字搜出来的页面): " + "; ".join(soft)
            )
        shown = sorted(dx & dy) if official_same else sorted(_fanza_ids(x) & _fanza_ids(y))
        pair.notes.append(
            f"DMM 女优编号一致 ({'、'.join(shown)}; {'影片署名' if official_same else 'wikipedia 的 fanza, 另有站点组一致'})"
        )
    elif dx and dy and not dx & dy:
        pair.conflicts.append(f"DMM 女优编号不同 ({'、'.join(sorted(dx))} / {'、'.join(sorted(dy))})")
        if DMM_GROUP not in pair.conflict_groups:
            pair.conflict_groups.append(DMM_GROUP)
    if pair.agree and not shared_films and not pair.dmm_same:
        weak = [n for n in (x.name, y.name) if is_weak_name(n)]
        if weak:
            pair.short_name.append(f"展示名 {'、'.join(weak)} 太短或不含汉字假名, 同名的人多, 没有共同作品佐证")
    if not pair.agree:
        gx, gy = _gfriends_key(x.source_urls), _gfriends_key(y.source_urls)
        if gx and gx == gy:
            pair.image_only = True
            pair.notes.append("头像文件一致 (gfriends 按名字找图, 不是独立站, 不算证据)")
    if credits is not None:  # 要等 agree 算出来: 它决定哪些站的署名与站 id 同源
        pair.cross_required = True
        pair.cross = _cross_credits(x, y, credits, _excluded_groups(pair))
        if pair.id_strong and not pair.cross and (not x.films or not y.films or (pair.dmm_same and not short_multi)):
            pair.cross_waived = True
            pair.notes.append(NO_COMPARABLE_FILMS_NOTE if not pair.dmm_same else "DMM 女优编号一致, 免交叉署名")
    return pair


BODY_LABELS: Mapping[str, str] = {"height": "身高", "bust": "胸围", "waist": "腰围", "hip": "臀围"}
BODY_TOLERANCE_CM = 2
"""身高 / 三围相差不超过这个值算一致 (各站四舍五入与测量口径不同)."""
BODY_FAR_CM = 8
"""相差超过这个值写成「内容不一致」的提示 (只写进依据, 不改判定: 各站的三围常有出入)."""


def profile_evidence(
    birthday_a: str | None, body_a: Mapping[str, int], birthday_b: str | None, body_b: Mapping[str, int]
) -> tuple[list[str], list[str]]:
    """(fork, 用户 12-20) 两个人物资料里名字之外的内容证据: (一致的字段, 差别很大的字段). 两边都有值才比; 身高 / 三围相差不超过 ``BODY_TOLERANCE_CM`` 算一致,
    超过 ``BODY_FAR_CM`` 算差别很大, 之间不说话; 生日按共同已知精度比 (``birthday_conflict``: 不兼容算差别很大)."""
    same: list[str] = []
    far: list[str] = []
    if birthday_a and birthday_b:
        (far if birthday_conflict(birthday_a, birthday_b) else same).append(f"生日 {birthday_a}/{birthday_b}")
    for key, label in BODY_LABELS.items():
        a, b = body_a.get(key), body_b.get(key)
        if a is None or b is None:
            continue
        gap = abs(a - b)
        if gap <= BODY_TOLERANCE_CM:
            same.append(f"{label} {a}/{b}")
        elif gap > BODY_FAR_CM:
            far.append(f"{label} {a}/{b}")
    return same, far


def _identical_profile(x: ActorDupInput, y: ActorDupInput) -> bool:
    """(fork) 完整生日相同, 身高与三围至少三项两边都有且全部一致、没有一项相差很大 (生日单独一项不算)."""
    same, far = profile_evidence(x.birthday, x.body, y.birthday, y.body)
    day = x.birthday or ""
    if far or len(day) != 10 or "-00" in day or day != y.birthday:
        return False
    return sum(not item.startswith("生日") for item in same) >= 3


def _content_notes(x: ActorDupInput, y: ActorDupInput) -> list[str]:
    """名字之外的内容证据写进判定依据 (``profile_evidence``); 只当依据给人看 (强弱仍按站点 id 判), 不改判定. 作品重叠即同时挂着两边的影片, 见 ``shared_films``.
    生日不兼容已在 ``conflicts`` 里, 这里只补一致与身高三围差别很大的提示 (可能是同名分人)."""
    same, far = profile_evidence(x.birthday, x.body, y.birthday, y.body)
    far = [item for item in far if not item.startswith("生日")]
    notes: list[str] = []
    if same:
        notes.append("资料字段一致: " + "、".join(same))
    if far:
        notes.append("资料字段差别很大 (可能是同名分人): " + "、".join(far))
    return notes


def _is_weak_side(item: ActorDupInput, other: ActorDupInput, alias_holders: Mapping[str, set[int]] | None) -> bool:
    """这一方的展示名是弱名: 太短 / 不含汉字假名 / 只有名没有姓的短假名 / 多人共用的别名 (除这一对以外至少 2 个实体的别名里有它)."""
    if is_weak_name(item.name) or is_short_kana(item.name):
        return True
    holders = (alias_holders or {}).get(match_key(item.name), set()) - {item.id, other.id}
    return len(holders) >= 2


def _mentions(x: ActorDupInput, y: ActorDupInput) -> bool:
    """``x`` 的库里别名或可信页面 (身份核对没否决的站) 的主名 / 别名里有 ``y`` 的展示名."""
    key = match_key(y.name)
    if not key:
        return False
    if key in _name_keys(x):
        return True
    for site, name in x.page_names.items():
        if site not in x.identity_failed_sites and match_key(name) == key:
            return True
    return any(
        match_key(n) == key
        for site, names in x.page_aliases.items()
        if site not in x.identity_failed_sites
        for n in names
    )


def _name_keys(item: ActorDupInput) -> set[str]:
    return {k for n in item.aliases if (k := match_key(n))}


def _credit_key(name: str) -> str:
    """交叉署名用的名字键: 只做全半角、大小写与空白归一, **不**做 ``match_key`` 的汉字转简体 (``北条`` / ``北條`` 两条实体的区别就在字形上,
    站点把一方的片写成另一方的字形, 正是它认定是同一人的表现)."""
    return "".join(unicodedata.normalize("NFKC", name).split()).casefold()


def _own_keys(item: ActorDupInput) -> set[str]:
    """正式名与别名的署名比对键 (交叉署名用)."""
    return {k for n in (item.name, *item.aliases) if (k := _credit_key(n))}


def _excluded_groups(pair: _Pair) -> frozenset[str]:
    """这一对的交叉署名不算数的站点组: 恒排除的 + 它自己站 id 一致的站点组 (同源) + fanza 一致时的 dmm 组."""
    groups = set(CROSS_CREDIT_EXCLUDED_GROUPS) | {site_group(g) for g in pair.agree}
    if any(v.startswith(f"{FANZA_KEY}=") for v in pair.agree.get("wikipedia", ())):
        groups.add(DMM_GROUP)
    return frozenset(groups)


def _cross_credits(
    x: ActorDupInput, y: ActorDupInput, credits: FilmCredits, excluded: frozenset[str]
) -> list[tuple[str, str, str]]:
    """两个实体之间的交叉署名 (规则见模块说明): 一方名下的影片, 在某影片站的名单 (已去掉男优) 里有对方的名字、没有自己的名字 (名单几人不限),
    并且这部片有来源署着这一方独有的名字、且没有任何来源同时列出两人. 两个方向都查, 同片同站同名只记一条."""
    found: dict[tuple[str, str, str], None] = {}
    kx, ky = _credit_key(x.name), _credit_key(y.name)
    own = {x.id: _own_keys(x), y.id: _own_keys(y)}
    # 别名表互相收着对方的正式名 (合并前站点资料里就互相写成别名): 判「署名里有没有自己」时, 自己的名字集合要去掉对方的正式名, 否则署成对方的正式名
    # 就算「署名里有自己」, 永远没有佐证. 只单向收录 (Q181 型别名污染) 时不去掉. 两边键相同 (只差空格 / 全半角) 时不会把自己的名字也去掉.
    mutual = ky in own[x.id] and kx in own[y.id]
    keys = {
        x.id: own[x.id] - ({ky} - {kx}) if mutual else own[x.id],
        y.id: own[y.id] - ({kx} - {ky}) if mutual else own[y.id],
    }
    # 各方「独有的名字」: 去掉两边共有的别名 (两边的正式名不算共有) 和对方的正式名.
    shared = (own[x.id] & own[y.id]) - {kx, ky}
    unique = {x.id: own[x.id] - shared - {ky}, y.id: own[y.id] - shared - {kx}}
    for owner, other in ((x, y), (y, x)):
        for film in sorted(owner.films):
            by_site = credits.sites.get(film, {})
            if not any(_credit_key(n) in unique[owner.id] for names in by_site.values() for n in names):
                continue  # 没有任何来源署着这一方独有的名字: 挂接本身存疑, 不当佐证
            listed = [{_credit_key(n) for n in names} for names in by_site.values()]
            if any(k & unique[owner.id] and k & (unique[other.id] | shared) for k in listed):
                continue  # 有来源同时列了这一方独有的名字和 (对方独有的名字或两边共有的名字): 可能是合演, 整部不产生交叉署名 (一方别名表里收着另一方的正式名不算「列了另一方」)
            number = credits.numbers.get(film, str(film))
            for site, names in sorted(by_site.items()):
                if site_group(site) in excluded or site in credits.capped.get(film, ()):
                    continue
                signed = {_credit_key(n) for n in names}
                if signed & keys[owner.id]:
                    continue  # 名单里有自己
                if hits := [n for n in names if _credit_key(n) in keys[other.id]]:
                    found.setdefault((number, site.split(":", 1)[0], hits[0]), None)
    return list(found)


def _alias_link(x: ActorDupInput, y: ActorDupInput) -> bool:
    """一边的展示名 (含汉字或假名, 至少 3 个字符的比对键) 写在另一边的别名里."""
    kx, ky = match_key(x.name), match_key(y.name)
    return bool(
        (kx and len(kx) >= 3 and has_han_or_kana(x.name) and kx in _name_keys(y))
        or (ky and len(ky) >= 3 and has_han_or_kana(y.name) and ky in _name_keys(x))
    )


def _single_source_basis(pairs: Sequence[_Pair]) -> str:
    """强证据里有靠单一信息源判的对时, 写进审核行的依据 (其余为空, 沿用默认说明)."""
    if not pairs:
        return ""
    parts = [
        f"{p.a}/{p.b}: 单一信息源 {'、'.join(sorted(p.agree))} 的站点 id 一致, 有 {len(p.cross)} 条交叉署名佐证, 没有别的来源矛盾"
        for p in pairs
    ]
    return "; ".join(parts)


def judge_actor_duplicates(
    actors: Sequence[ActorDupInput], credits: FilmCredits | None = None, *, single_source_min: int = 0
) -> list[DupGroup]:
    """演员实体里的重复候选: 强证据的合并成组 (传递闭包, 组内两两无矛盾), 其余候选对记弱证据 (待审).

    ``credits`` 给了就核交叉署名 (站 id 判强的每一对还要有至少 1 条交叉署名, 否则降为待审); 不给 (``None``) 不核这一条.
    ``single_source_min`` 大于 0 时只有一个站点组 id 一致的对也算强证据, 条件是有至少这么多条交叉署名且没有矛盾 (``_Pair.single_source``).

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

    dmm_count: dict[str, int] = defaultdict(int)
    for a in actors:
        for value in _dmm_ids(a):
            dmm_count[value] += 1
    dmm_shared = frozenset(v for v, n in dmm_count.items() if n >= COLLECTIVE_MIN_SHARERS)
    by_dmm: dict[str, list[int]] = defaultdict(list)
    for a in actors:
        for value in _dmm_ids(a):
            if value not in dmm_shared:
                by_dmm[value].append(a.id)
    for sharers in by_dmm.values():
        ordered = sorted(sharers)
        candidates.update((p, q) for n, p in enumerate(ordered) for q in ordered[n + 1 :])
    close = one_char_candidates(actors)
    candidates.update(close)
    alias_holders: dict[str, set[int]] = defaultdict(set)
    for a in actors:
        for k in _name_keys(a):
            alias_holders[k].add(a.id)
    pairs: dict[tuple[int, int], _Pair] = {}
    for p, q in sorted(candidates):
        pair = _compare(
            by_id[p], by_id[q], votes, holders, collective_keys, credits, alias_holders, single_source_min, dmm_shared
        )
        if not pair.agree and not pair.image_only and _alias_link(by_id[p], by_id[q]):
            pair.alias_only = True
            pair.notes.append("一边的展示名写在另一边的别名里, 没有站点 id 一致")
        pair.one_char = (p, q) in close
        if pair.one_char:
            pair.notes.append("展示名只差一个字: " + close[(p, q)])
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
    emitted: list[set[int]] = []
    downgraded: set[tuple[int, int]] = set()
    for members in clusters.values():
        ordered = sorted(members)
        inner = {
            (p, q): pairs.get((p, q))
            or _compare(
                by_id[p],
                by_id[q],
                votes,
                holders,
                collective_keys,
                credits,
                alias_holders,
                single_source_min,
                dmm_shared,
            )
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
            evidence.extend(f"{p}/{q}: {c}" for c in v.cross_evidence())
            evidence.extend(f"{p}/{q}: {n}" for n in v.notes)
        emitted.append(set(ordered))
        out.append(
            DupGroup(
                Verdict.STRONG,
                [primary, *(m for m in ordered if m != primary)],
                primary,
                evidence=evidence,
                agree_groups=sorted(agree_groups),
                waived=any(v.cross_waived for v in inner.values() if v.strong),
                basis=_single_source_basis([v for v in inner.values() if v.single_source and v.strong]),
                links=[k for k, v in inner.items() if v.strong or v.agree],
            )
        )

    for (p, q), pair in pairs.items():
        if pair.strong and (p, q) not in downgraded:
            continue
        if pair.lacks_credit and any({p, q} <= members for members in emitted):
            continue  # 已经在别的成员的强证据组里 (站 id 判强, 只是这一对自己没有交叉署名)
        reasons: list[str] = []
        if pair.conflicts:
            reasons.append("有矛盾: " + "; ".join(pair.conflicts))
        if (p, q) in downgraded:
            reasons.append("组内另有成员矛盾")
        if pair.collective:
            reasons.append("共用 id 疑似合集页或同一人的多条实体")
        reasons.extend(pair.short_name)
        if pair.lacks_credit:
            reasons.append(NO_CROSS_CREDIT_REASON)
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
        evidence.extend(pair.cross_evidence())
        evidence.extend(pair.notes)
        lead = _pick_primary((p, q), films)
        kind = WeakKind.OTHER
        apart = pair.different_people and not (pair.one_char and DMM_GROUP not in pair.conflict_groups)
        if apart and (pair.one_char or _identical_profile(by_id[p], by_id[q])):
            kind = WeakKind.CONTRADICTORY
            reasons.append(
                "依据互相矛盾 (站点编号不同, "
                + ("展示名只差一个字且有旁证" if pair.one_char else "完整生日与身高三围都一样")
                + "): 交人工判断"
            )
        elif apart:
            kind = WeakKind.DIFFERENT
            reasons.append(
                "DMM 署名里的女优编号不同、没有任何一个站点 id 一致: 不是同一个人"
                if DMM_GROUP in pair.conflict_groups
                else f"至少 {len({source_group(g) for g in pair.conflict_groups})} 个独立站点组的站点 id 不同、没有任何一个一致: 不是同一个人"
            )
        elif pair.image_only and not pair.conflicts and not pair.one_char:
            kind = WeakKind.IMAGE_ONLY
        elif pair.alias_only and not pair.conflicts:
            kind = WeakKind.ALIAS_ONLY
        out.append(
            DupGroup(
                Verdict.WEAK,
                [lead, q if lead == p else p],
                lead,
                evidence=evidence,
                weak_reasons=reasons,
                agree_groups=sorted(pair.agree),
                weak_kind=kind,
                dmm_apart=DMM_GROUP in pair.conflict_groups,
            )
        )
    out.sort(key=lambda g: (g.verdict is not Verdict.STRONG, g.primary, g.members))
    return out
