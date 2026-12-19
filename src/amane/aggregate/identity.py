"""站级身份核对: 各站之间互相核对「是不是同一部片」, 把认错片的站排除在取值之外.

聚合把类型路由里的站全部查一遍, 某站把同番号的另一部片认成了这部时, 它的值会混进来.
本模块纯函数 (不读配置与数据库): 每对站比日期 / 时长 / 演员 / 标题四个维度, 按「同一片」边并查集分群,
站数最多的群为主群 (并列取含路由最靠前站的群), 与主群多数成员判为「不同片」的站被排除.
旧 NFO (``local_nfo``) 不参与站与站之间的比对: 它与网上的核对由旧 NFO 导入流程负责.

独立来源按站点组 (``actor_merge.site_group``) 计: dmm 与 r18dev 数据同源算一组, 权威站之间互相「确认」必须来自不同的组;
只有一组权威站时它们合起来是单锚, 适用「单锚 + 聚合站扎堆」的保险.
"""

import dataclasses
import re
import unicodedata
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import Any

from ..crawlers.models import FileDuration, MediaMetadata
from ..enums import ActorGender, SiteName
from ..parsing.actor_name import normalize_actor_name, split_actor_aliases
from .actor_merge import ActorEntity, site_group
from .product_pick import ProductClues, pick_product
from .reconcile import norm_text

DATE_AGREE_DAYS = 60
"""任一对日期相差不超过它算一致 (实体版与配信日常差几周)."""
DATE_CONFLICT_DAYS = 180
"""所有日期组合都超过它才算冲突."""
RUNTIME_TOLERANCE_MINUTES = 10
RUNTIME_TOLERANCE_RATIO = 0.1
"""时长差不超过 max(10 分钟, 较大值的 10%) 算一致."""
KANA_MIN_RATIO = 0.2
"""标题里假名至少占这么多非空白字符才参与比对 (中文标题不比)."""
TITLE_AGREE_DICE = 0.5
TITLE_CONFLICT_DICE = 0.15
TITLE_CONTAINMENT_MIN_CHARS = 4

MIN_AGREE_FOR_SAME = 2
MIN_CONFLICT_FOR_DIFFERENT = 2
MIN_CORE_AGREE_NOT_DIFFERENT = 2
"""(fork, A1) 日期 / 片长 / 标题里至少这么多项一致时, 演员等其余维度冲突再多也最多判「比不出」(UNSURE), 不判「不同片」:
演员冲突多半是旧 NFO 用了旧艺名、站点漏人或写法不同 (CLUB-590 / IML-003 / BAZX-221). 同号撞车的另一部片日期与片长通常都对不上, 不受影响."""

LOCAL_NFO = str(SiteName.LOCAL_NFO)

AUTHORITATIVE_SITES: frozenset[str] = frozenset(
    str(site)
    for site in (
        # 有码: 片商 / 发行方自己的数据, 或它的直接镜像.
        SiteName.DMM,  # FANZA: 绝大多数片商的官方发行 / 配信平台, 番号与片名由发行方登记.
        SiteName.R18DEV,  # DMM 数据的镜像, 内容随 DMM.
        SiteName.OFFICIAL,  # 片商官网 (按番号前缀路由).
        SiteName.MGSTAGE,  # MGS 动画: 发行方自营平台.
        SiteName.PRESTIGE,  # Prestige 官网: 逐档用剥离前缀后的品番核对, 不取首条, 确认的是这个番号.
        # 不收: giga (搜索取首条结果不核对品番)、faleno / dahlia 与各新增片商官网 (按番号前缀路由, 前缀按 80% 口径,
        # 同号撞片时会返回自家另一部), 这些站只能算「出品方数据」, 不能当锚.
        # 无码 / 素人: 站点本身就是出品方.
        # 番号格式在家族内不撞号的才算: caribbeancom 是「六位-三位」(连字符), 与 d2pass 系的下划线格式不同;
        # 10musume 序号恒两位, 与三位序号的站不相交. 1pondo / pacopacomama / muramura 同是「六位_三位」(muramura 还有
        # 四位), 同一个番号在它们之间常是不同的片, 不算权威, 与聚合站一起按多数投票.
        SiteName.CARIBBEANCOM,
        SiteName.TENMUSUME,
        SiteName.HEYZO,
        SiteName.FC2,
        SiteName.KIN8,
        SiteName.C0930,
        SiteName.H0930,
        SiteName.H4610,
    )
)
"""权威来源: 片商 / 发行方自己的数据. 聚合 / 索引站 (javbus、javdb、javlibrary、avbase、airav、jav321、
freejavbt、xcity、getchu 等) 靠人工或抓取收录, 可能把同番号的另一部片认成这部, 不算. 
有权威来源有结果时它们定主群, 聚合站与之冲突才会被确定排除."""

SAME_FORMAT_SITES: frozenset[str] = frozenset(
    str(site) for site in (SiteName.ONEPONDO, SiteName.PACOPACOMAMA, SiteName.MURAMURA)
)
"""番号格式相同、同一个番号常对应不同片的无码站 (「六位_三位」): 不当作路由第一站来保护."""

NO_PROTECTED_SITE = ""
"""``first_site`` 取它表示没有可保护的站: 多数群严格大于其它群就排除少数, 平票只记存疑."""


def protected_first_site(views: Sequence[SiteView], is_prefix_routed: Callable[[str], bool]) -> str:
    """站级核对里受保护的「路由第一站」(它的结论不会因少数服从多数被排掉).

    有权威来源有结果时取其中路由最靠前的; 没有时取路由里第一个既不是按番号前缀路由的专属站 (``is_prefix_routed``)、
    也不是同格式撞号站 (``SAME_FORMAT_SITES``) 的有结果站; 都没有返回 ``NO_PROTECTED_SITE``.
    """
    for v in views:
        if v.site in AUTHORITATIVE_SITES:
            return v.site
    for v in views:
        if v.site not in SAME_FORMAT_SITES and not is_prefix_routed(v.site):
            return v.site
    return NO_PROTECTED_SITE


_BRACKETS = re.compile(r"\([^)]*\)")
_NUMBER_PREFIX = re.compile(r"^\s*\d{0,4}[a-z]{1,10}[-_]?\d{1,6}(?![a-z0-9])\s*")


class Dimension(StrEnum):
    DATE = "date"
    RUNTIME = "runtime"
    ACTORS = "actors"
    TITLE = "title"
    MAKER = "maker"
    """片商 / 发行商: 只作旁证 (见 ``_compare_maker``), 单独不构成冲突."""


class Relation(StrEnum):
    SAME = "same"
    DIFFERENT = "different"
    UNSURE = "unsure"


DIMENSION_FIELD: dict[Dimension, str] = {
    Dimension.DATE: "release",
    Dimension.RUNTIME: "runtime",
    Dimension.ACTORS: "actors",
    Dimension.TITLE: "title",
    Dimension.MAKER: "studio",
}
"""比对维度对应的元数据字段名 (身份待审的差异行用它)."""


def _name_text(name: str) -> str:
    """NFKC、去括号及其中的别名、去空白标点 (不折叠假名: 标题核里去掉末尾演员名时要与标题原文对得上)."""
    return norm_text(_BRACKETS.sub("", unicodedata.normalize("NFKC", name)))


def fold_kana(text: str) -> str:
    """片假名折成平假名 (「長谷川ミク」与「長谷川みく」同键); 长音符等不动."""
    return "".join(chr(ord(ch) - 0x60) if "ァ" <= ch <= "ヶ" else ch for ch in text)


def norm_person_name(name: str) -> str:
    """演员名比对键: NFKC、去括号及其中的别名、去空白、片假名折成平假名."""
    return fold_kana(_name_text(name))


def person_name_keys(name: str) -> frozenset[str]:
    """一个演员署名的全部比对键: 括号外的名字与括号里的各个别名 (``split_actor_aliases``), 各自按 ``norm_person_name`` 归一.

    DMM 的「AIKA（三浦あいか）」与官方的「三浦あいか」有共同的键 (A2, ADN-207 / SHKD-485 等)."""
    text = unicodedata.normalize("NFKC", name or "")
    canonical, aliases = split_actor_aliases(text)
    return frozenset(key for key in (norm_person_name(piece) for piece in (text, canonical, *aliases)) if key)


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.replace("/", "-")[:10])
    except ValueError:
        return None


def _is_kana(ch: str) -> bool:
    return "぀" <= ch <= "ヿ"


def _title_core(title: str | None, actors: Sequence[str]) -> tuple[str, bool]:
    """去掉开头番号与末尾演员名后的归一标题, 以及它是否含足够假名 (不够则不参与比对)."""
    if not title:
        return "", False
    text = unicodedata.normalize("NFKC", title).casefold()
    text = _NUMBER_PREFIX.sub("", text, count=1)
    core = norm_text(text)
    names = sorted({n for n in (_name_text(a) for a in actors) if n}, key=len, reverse=True)
    stripped = True
    while stripped and core:
        stripped = False
        for name in names:
            if core.endswith(name) and len(core) > len(name):
                core = core.removesuffix(name)
                stripped = True
    visible = [ch for ch in core if not ch.isspace()]
    kana_ok = bool(visible) and sum(1 for ch in visible if _is_kana(ch)) / len(visible) >= KANA_MIN_RATIO
    return core, kana_ok


class DurationRelation(StrEnum):
    """站点标称片长与文件实际时长的关系."""

    MATCH = "match"
    """落在容差内."""
    NEAR = "near"
    """超出容差、但没到差很远."""
    FAR = "far"
    """差很远 (``FileDuration.far_from``)."""
    NONE = "none"
    """不判: 站点没有片长, 或文件时长未知 (多段缺段、没读到)."""


def duration_relation(fd: FileDuration | None, runtime: int | None) -> DurationRelation:
    if fd is None:
        return DurationRelation.NONE
    matched = fd.matches(runtime)
    if matched is None:
        return DurationRelation.NONE
    if matched:
        return DurationRelation.MATCH
    return DurationRelation.FAR if fd.far_from(runtime) else DurationRelation.NEAR


@dataclass(frozen=True)
class SiteView:
    """一个站参与核对的取值 (同站多个语言节点合并, 取任一有值的)."""

    site: str
    dates: tuple[date, ...] = ()
    runtime: int | None = None
    actors: frozenset[str] = frozenset()
    male_actors: frozenset[str] = frozenset()
    """``actors`` 里被标成男优的名字 (比对键); 兜底来源核对时男优不参与演员维度."""
    title_core: str = ""
    title_comparable: bool = False
    # 展示用原值 (身份待审的差异行).
    release_text: str | None = None
    title_text: str | None = None
    actor_names: tuple[str, ...] = ()
    studios: frozenset[str] = frozenset()
    """片商 (``studio``) 的比对键 (``norm_maker``); 空 = 站点没给."""
    publishers: frozenset[str] = frozenset()
    """发行商 / 厂牌 (``publisher``) 的比对键."""
    studio_text: str | None = None
    publisher_text: str | None = None
    product: str = ""
    """DMM 一系网址里的商品编号 (``lineage.product.product_key_of_url``); 空 = 不是 DMM 一系或取不出."""
    number_lead: str = ""
    """站点自己登记的番号开头的数字段 (mgstage 的 ``459TEN-019`` 为 ``459``); 其它站按检索番号写, 通常为空.
    与主来源的不同 = 站点用「前缀不同」的番号对上了这部片 (只是尾号相同, 可能是另一部), 收下前要有正面印证."""


_LEAD_DIGITS = re.compile(r"^\s*(\d+)(?=[A-Za-z])")


_MAKER_NOISE = re.compile(r"(株式会社|有限会社|\(株\)|㈱|inc\.?|co\.?,?\s*ltd\.?|ltd\.?)", re.IGNORECASE)


def norm_maker(name: str | None) -> str:
    """片商 / 发行商名的比对键: NFKC、小写、去公司后缀与全部标点空白. 同一片商在不同站的写法 (日文 / 罗马字 / 缩写) 无从互译,
    比对只在两侧文字类型一致时才下冲突 (``_compare_maker``)."""
    text = unicodedata.normalize("NFKC", name or "").casefold()
    text = _MAKER_NOISE.sub("", text)
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "PZCS")


def _is_ascii_name(key: str) -> bool:
    return key.isascii()


def _maker_conflict(a: frozenset[str], b: frozenset[str]) -> bool:
    """两侧都有名字, 没有一对相同或互相包含, 且存在文字类型一致 (都是 ASCII 或都含日文 / 汉字) 的一对时为冲突; 比不出为否."""
    if not a or not b or any(x == y or x in y or y in x for x in a for y in b):
        return False
    return any(_is_ascii_name(x) == _is_ascii_name(y) for x in a for y in b)


def _kana_count(text: str) -> int:
    return sum(1 for ch in text if _is_kana(ch))


def build_views(items: Iterable[tuple[str, MediaMetadata | None]]) -> list[SiteView]:
    """``items`` 是 (站名, 结果) 按路由顺序; None 与旧 NFO 跳过, 同站的多个节点合并, 视图顺序按站首次出现.

    多语言节点: 日期与演员取各节点的并集 (中文节点常是译名或罗马音, 单取一个会把同一部片比成冲突),
    标题取假名最多的节点 (日文原题最适合比对), 时长取第一个有值的.
    """
    merged: dict[str, dict[str, Any]] = {}
    for site, meta in items:
        if meta is None or site == LOCAL_NFO:
            continue
        acc = merged.setdefault(
            site,
            {
                "dates": [],
                "runtime": None,
                "actors": {},
                "males": set(),
                "titles": [],
                "release_text": None,
                "studio": None,
                "publisher": None,
                "lead": "",
                "product": "",
            },
        )
        for value in (meta.release_physical, meta.release_digital, meta.release):
            parsed = parse_date(value)
            if parsed is not None and parsed not in acc["dates"]:
                acc["dates"].append(parsed)
        if acc["release_text"] is None:
            acc["release_text"] = meta.release_physical or meta.release_digital or meta.release
        if acc["runtime"] is None and meta.runtime:
            acc["runtime"] = meta.runtime
        for actor in meta.actors:
            if actor.name:
                for key in person_name_keys(actor.name):
                    acc["actors"].setdefault(key, actor.name)
                    if actor.gender == ActorGender.MALE:
                        acc["males"].add(key)
        if meta.title:
            acc["titles"].append(meta.title)
        if not acc["product"] and meta.source_url:
            from ..lineage.product import product_key_of_url  # 延迟导入: lineage 包反过来依赖 aggregate

            acc["product"] = product_key_of_url(meta.source_url, meta.number) or ""
        if not acc["lead"] and (lead := _LEAD_DIGITS.match(meta.number or "")) is not None:
            acc["lead"] = lead.group(1)
        acc["studio"] = acc["studio"] or meta.studio
        acc["publisher"] = acc["publisher"] or meta.publisher
    views: list[SiteView] = []
    for site, acc in merged.items():
        title = max(acc["titles"], key=_kana_count, default=None)
        names = list(dict.fromkeys(name for key, name in acc["actors"].items() if key))
        core, ok = _title_core(title, names)
        views.append(
            SiteView(
                site=site,
                dates=tuple(acc["dates"]),
                runtime=acc["runtime"],
                actors=frozenset(key for key in acc["actors"] if key),
                male_actors=frozenset(key for key in acc["males"] if key),
                title_core=core,
                title_comparable=ok,
                release_text=acc["release_text"],
                title_text=title,
                actor_names=tuple(names),
                studios=frozenset(k for k in (norm_maker(acc["studio"]),) if k),
                publishers=frozenset(k for k in (norm_maker(acc["publisher"]),) if k),
                studio_text=acc["studio"],
                publisher_text=acc["publisher"],
                number_lead=acc["lead"],
                product=acc["product"],
            )
        )
    return views


@dataclass(frozen=True)
class PairComparison:
    a: str
    b: str
    agree: tuple[Dimension, ...]
    conflict: tuple[Dimension, ...]
    maker_conflict: bool = False
    """(fork, A1) 片商 / 发行商明显不是同一家. 只作旁证: 日期也冲突时才进 ``conflict`` (计入冲突数), 否则不计
    (片商常被写成上级集团名或另一家发行方)."""

    @property
    def capped(self) -> bool:
        """(fork, A1) 冲突够判「不同片」, 但日期 / 片长 / 标题里有两项以上一致: 最多判比不出, 由调用方记存疑."""
        core_agree = sum(1 for d in self.agree if d in _CORE_DIMENSIONS)
        return len(self.conflict) >= MIN_CONFLICT_FOR_DIFFERENT and core_agree >= MIN_CORE_AGREE_NOT_DIFFERENT

    @property
    def relation(self) -> Relation:
        if len(self.conflict) >= MIN_CONFLICT_FOR_DIFFERENT and not self.capped:
            return Relation.DIFFERENT
        if len(self.agree) >= MIN_AGREE_FOR_SAME and not self.conflict:
            return Relation.SAME
        return Relation.UNSURE


_CORE_DIMENSIONS = frozenset({Dimension.DATE, Dimension.RUNTIME, Dimension.TITLE})


def _bigrams(text: str) -> set[str]:
    return {text[i : i + 2] for i in range(len(text) - 1)}


def _compare_dates(a: SiteView, b: SiteView) -> bool | None:
    """True 一致, False 冲突, None 中性或缺值."""
    if not a.dates or not b.dates:
        return None
    gaps = [abs((x - y).days) for x in a.dates for y in b.dates]
    if min(gaps) <= DATE_AGREE_DAYS:
        return True
    if min(gaps) > DATE_CONFLICT_DAYS:
        return False
    return None


def _compare_runtime(a: SiteView, b: SiteView) -> bool | None:
    if a.runtime is None or b.runtime is None:
        return None
    gap = abs(a.runtime - b.runtime)
    return gap <= max(RUNTIME_TOLERANCE_MINUTES, max(a.runtime, b.runtime) * RUNTIME_TOLERANCE_RATIO)


_ACTOR_ENTITIES: ContextVar[Mapping[str, ActorEntity] | None] = ContextVar("identity_actor_entities", default=None)


@contextmanager
def actor_entity_scope(entities: Mapping[str, ActorEntity]) -> Generator[None]:
    """(fork, A1) 块内的演员比对按演员库实体认人: ``entities`` 是名字 (含括号别名拆出的各写法) → 演员库实体 (``ActorEntity``),
    由聚合引擎在站级身份核对前查好 (``engine._load_names_identity``). 不在块内时只按名字比."""
    token = _ACTOR_ENTITIES.set(entities)
    try:
        yield
    finally:
        _ACTOR_ENTITIES.reset(token)


def _entity_ids(names: Iterable[str]) -> frozenset[int]:
    """这些署名在演员库里命中的实体 id (同名异人的歧义名不算)."""
    table = _ACTOR_ENTITIES.get()
    if not table:
        return frozenset()
    ids: set[int] = set()
    for name in names:
        canonical, aliases = split_actor_aliases(normalize_actor_name(name))
        for piece in (name, canonical, *aliases):
            entity = table.get(piece)
            if entity is not None and entity.ids and not entity.ambiguous:
                ids |= entity.ids
    return frozenset(ids)


def _compare_actors(a: SiteView, b: SiteView) -> bool | None:
    """演员: 比较键 (署名与括号别名, 假名归一) 有交集为一致; 没有时再按演员库实体认人 (旧艺名 / 改名后的现艺名是同一实体), 仍没有才算冲突."""
    if not a.actors or not b.actors:
        return None
    if a.actors & b.actors:
        return True
    return bool(_entity_ids(a.actor_names) & _entity_ids(b.actor_names))


def _compare_title(a: SiteView, b: SiteView) -> bool | None:
    if not (a.title_comparable and b.title_comparable):
        return None
    x, y = a.title_core, b.title_core
    shorter = min(len(x), len(y))
    if shorter >= TITLE_CONTAINMENT_MIN_CHARS and (x in y or y in x):
        return True
    gx, gy = _bigrams(x), _bigrams(y)
    if not gx or not gy:
        return True if x == y else None
    dice = 2 * len(gx & gy) / (len(gx) + len(gy))
    if dice >= TITLE_AGREE_DICE:
        return True
    if dice < TITLE_CONFLICT_DICE:
        return False
    return None


def same_film_strict(a: SiteView, b: SiteView) -> bool:
    """判为同一片 (``Relation.SAME``); 两站登记的番号开头数字段不同 (459TEN-019 对 TEN-019, 前缀不同) 时, 两项一致之外
    还要有片商 / 演员 / 标题之一: 只有日期与片长一致不够 (尾号相同的另一部片也常撞上)."""
    pair = compare_views(a, b)
    if pair.relation is not Relation.SAME:
        return False
    if a.number_lead == b.number_lead:
        return True
    return bool({Dimension.ACTORS, Dimension.TITLE} & set(pair.agree)) or _maker_agrees(a, b)


def same_family(a: SiteView, b: SiteView) -> bool:
    """同一站点组 (dmm / r18dev / wayback_dmm 同源), 且商品编号 (cid) 没有对不上: 两边都取得出商品编号而不同时 (r18dev 返回了另一年的旧 cid)
    不算同源, 要像别的站一样核对."""
    if site_group(a.site) != site_group(b.site):
        return False
    return not (a.product and b.product and a.product != b.product)


def is_verified(v: SiteView, confirmed: Sequence[SiteView]) -> bool:
    """权威站 ``v`` 能不能进主群 (锚是 ``confirmed``): 与某个锚同源 (``same_family``), 或与它判为同一片 (``same_film_strict``, 至少两项正面印证).

    站点登记的番号开头多一段数字 (前缀不同, 如 459TEN-019 对 TEN-019) 时, 两项印证里还要有片商 / 演员 / 标题之一;
    与锚没有任何一维可比 (只有文字字段) 的无从怀疑, 照旧算数; 有可比的维度却没凑够印证 (UNSURE) 的不算."""
    if any(same_family(a, v) for a in confirmed) or any(same_film_strict(a, v) for a in confirmed):
        return True
    if v.number_lead and all(a.number_lead != v.number_lead for a in confirmed):
        return False
    pairs = [compare_views(a, v) for a in confirmed]
    if any(corroborated(pair) for pair in pairs):
        return True
    return not any(pair.agree or pair.conflict for pair in pairs)


def corroborated(pair: PairComparison) -> bool:
    """比不出「同一片」(UNSURE) 的一对, 但多维度印证足够: 至多一项冲突, 且有三项以上一致, 或两项一致里有演员、唯一冲突是片长 (特典版 / 分割版
    片长常不同). 冲突的是演员 / 日期这类硬维度又只有两项一致的 (459TEN-019 一类撞尾号的另一部片) 不算."""
    if len(pair.conflict) > 1:
        return False
    if len(pair.agree) >= 3:
        return True
    return len(pair.agree) == 2 and Dimension.ACTORS in pair.agree and pair.conflict == (Dimension.RUNTIME,)


def unverified_authorities(views: Sequence[SiteView], main_views: Sequence[SiteView]) -> dict[str, SiteExclusion]:
    """第二段新增的权威站里没能与主群的权威锚互相印证的 (见 ``is_verified``): 记成存疑 (``basis=unverified``), 调用方降级它."""
    anchors = [m for m in main_views if m.site in AUTHORITATIVE_SITES]
    out: dict[str, SiteExclusion] = {}
    if not anchors:
        return out
    main_sites = {m.site for m in main_views}
    for v in views:
        if v.site in main_sites or v.site not in AUTHORITATIVE_SITES or is_verified(v, anchors):
            continue
        weak = _build(v, main_views, [(m, compare_views(m, v)) for m in main_views], [], needs_review=True)
        weak.basis = "unverified"
        out[v.site] = weak
    return out


def image_barred_sites(views: Sequence[SiteView], main_views: Sequence[SiteView]) -> dict[str, SiteExclusion]:
    """非权威站里与主群有硬冲突 (日期 / 片长 / 演员 / 标题任一维明确冲突), 又没有与任何主群站判为同一片的: 它的图片 / 剧照 / 预告不进候选表
    (文字字段照常按取值顺序). 不整体降级: 这类站比不出很常见, 降级会让缓存模式反复重抓."""
    main_sites = {m.site for m in main_views}
    out: dict[str, SiteExclusion] = {}
    for v in views:
        if v.site in main_sites or v.site in AUTHORITATIVE_SITES:
            continue
        pairs = [(m, compare_views(m, v)) for m in main_views]
        hard = [(m, p) for m, p in pairs if p.conflict]
        if not main_views or not hard or any(p.relation is Relation.SAME for _, p in pairs):
            continue
        ex = _build(v, main_views, pairs, hard, needs_review=False)
        ex.basis = "image_barred"
        out[v.site] = ex
    return out


def _maker_agrees(a: SiteView, b: SiteView) -> bool:
    """两站片商 (或发行商) 都有且相同或互相包含: 正面印证 (不进 ``compare_views`` 的一致维度, 只给「前缀不同」的站收下时用)."""
    for x, y in ((a.studios, b.studios), (a.publishers, b.publishers)):
        if any(m == n or m in n or n in m for m in x for n in y if m and n):
            return True
    return False


def _compare_maker(a: SiteView, b: SiteView) -> bool | None:
    """片商 (或发行商) 都有且明显不是同一家时 False; 其余 (相同、写法不同无从比、缺值) 一律 None: 名称写法不同不算冲突, 也从不算一致."""
    if _maker_conflict(a.studios, b.studios) or _maker_conflict(a.publishers, b.publishers):
        return False
    return None


_COMPARERS = (
    (Dimension.DATE, _compare_dates),
    (Dimension.RUNTIME, _compare_runtime),
    (Dimension.ACTORS, _compare_actors),
    (Dimension.TITLE, _compare_title),
    (Dimension.MAKER, _compare_maker),
)


def compare_views(a: SiteView, b: SiteView) -> PairComparison:
    agree: list[Dimension] = []
    conflict: list[Dimension] = []
    for dim, fn in _COMPARERS:
        verdict = fn(a, b)
        if verdict is True:
            agree.append(dim)
        elif verdict is False:
            conflict.append(dim)
    maker_conflict = Dimension.MAKER in conflict
    corroborated = bool({Dimension.DATE, Dimension.RUNTIME} & set(agree))
    if maker_conflict and Dimension.DATE not in conflict and (corroborated or len(conflict) == 1):
        # (fork, A1) 片商不一致只作旁证: 只给日期冲突作佐证 (不同年代、不同片商 = 同号复用的另一部片, BUG-023); 日期 / 片长至少有一项
        # 一致 (或片商是唯一的冲突) 时不计入冲突数, 两项都没有一致且另有冲突 (TEN-046: 日期差 164 天; BUG-016: 没有日期的总集编) 时片商冲突照计.
        # (以前只在它是唯一冲突时去掉, 演员 + 片商两项冲突就判成不同片: 演员多半是旧艺名, 片商多半写成了上级集团名).
        conflict.remove(Dimension.MAKER)
    return PairComparison(a.site, b.site, tuple(agree), tuple(conflict), maker_conflict)


#: 兜底放行取得的结果记成存疑时用的维度名 (``SiteExclusion.dimensions``): 该站按番号前缀本应跳过, 没有别的来源印证.
FALLBACK_DIMENSION = "fallback_route"

#: 兜底结果没有参照、也没凑够独立佐证时记成存疑待审用的维度名 (``SiteExclusion.dimensions``): 不写入任何影片字段, 须人工确认是同一部.
RESCUE_UNVERIFIED_DIMENSION = "rescue_unverified"


@dataclass
class SiteExclusion:
    """与主群 (多数 / 权威来源) 不是同一部的站: 冲突在哪些维度、与哪些站冲突.

    ``needs_review`` 为真表示只是存疑 (没有足够把握排除): 取值照旧, 只记身份待审; 为假才是确定排除.
    """

    site: str
    main_sites: list[str]
    conflicts_with: list[str]
    dimensions: list[str]
    comparisons: dict[str, dict[str, list[str]]]
    """主群成员 -> {"agree": [...], "conflict": [...]}, 只含能比出结果的成员."""
    differences: list[dict[str, Any]]
    """身份待审的差异行: ``nfo`` 是主群取值, ``online`` 是该站取值."""
    needs_review: bool = False
    cache_keys: list[str] = field(default_factory=list)
    """被排除的节点 (站 + 语言), 由引擎填入."""
    basis: str = ""
    """判定依据: 空为站与站之间的核对, ``file_witness`` 为用户文件的证据 (``FileWitness``)."""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "site": self.site,
            "cache_keys": list(self.cache_keys),
            "main_sites": list(self.main_sites),
            "conflicts_with": list(self.conflicts_with),
            "dimensions": list(self.dimensions),
            "comparisons": {k: {kk: list(vv) for kk, vv in v.items()} for k, v in self.comparisons.items()},
            "differences": [dict(d) for d in self.differences],
            "needs_review": self.needs_review,
        }
        if self.basis:
            out["basis"] = self.basis
        return out


@dataclass
class Judgement:
    main: tuple[str, ...]
    excluded: dict[str, SiteExclusion]
    """确定排除的站 (取值与 raw 都不含它)."""
    disputed: dict[str, SiteExclusion] = field(default_factory=dict)
    """存疑的站: 平票 / 权威来源之间冲突 / 会排掉路由第一站. 不排除, 只记身份待审."""
    settled: bool = True
    """主群是否已定; 未定时第二段新站不再做排除."""
    deferred: dict[str, SiteExclusion] = field(default_factory=dict)
    """推迟确定排除的站 (单权威锚 + 聚合站扎堆): 已记成存疑, 第二段若有权威站与锚判为同一片, 再改成确定排除."""
    image_barred: dict[str, SiteExclusion] = field(default_factory=dict)
    """非权威站与主群有硬冲突又没有任何正面印证: 它的图片 / 剧照 / 预告不进候选表, 文字字段照常 (见 ``image_barred_sites``)."""
    held: dict[str, SiteExclusion] = field(default_factory=dict)
    """用户文件的证据定不下来时, 与它判为不同片的站: 不排除 (快照留着), 但不给任何影片字段供值, 也不进共演补充; 记身份待审."""
    witness: WitnessReport | None = None
    """用户文件证据参与判定的记录 (没有证据或没有对立站时也带着, ``decision`` 为 ``none``)."""
    demoted: dict[str, SiteExclusion] = field(default_factory=dict)
    """同作品、不同商品的站 (片长与文件差很远, 其余维度对得上或比不出): 不排除, 但商品字段不取它 (除非别的站都没有值)."""
    duration: dict[str, DurationRelation] = field(default_factory=dict)
    """每个站的片长与文件时长的关系 (文件时长未知时为空)."""


def _title_key(view: SiteView) -> str:
    """手改比较用的标题核: 去掉括号 (读音注记) 及其内容后再归一; 没有标题时空串."""
    text = _BRACKETS.sub("", unicodedata.normalize("NFKC", view.title_text or ""))
    return _title_core(text, view.actor_names)[0]


def _display_value(view: SiteView, dim: Dimension) -> Any:
    match dim:
        case Dimension.DATE:
            return view.release_text
        case Dimension.RUNTIME:
            return view.runtime
        case Dimension.ACTORS:
            return list(view.actor_names) or None
        case Dimension.TITLE:
            return view.title_text
        case Dimension.MAKER:
            return view.studio_text or view.publisher_text


def _build(
    view: SiteView,
    refs: Sequence[SiteView],
    pairs: Sequence[tuple[SiteView, PairComparison]],
    different: Sequence[tuple[SiteView, PairComparison]],
    *,
    needs_review: bool,
) -> SiteExclusion:
    dims = [dim for dim, _ in _COMPARERS if any(dim in p.conflict for _, p in different)]
    differences: list[dict[str, Any]] = []
    for dim in dims:
        online = _display_value(view, dim)
        main_value = next((v for m, _ in different if (v := _display_value(m, dim)) is not None), None)
        differences.append({"field": DIMENSION_FIELD[dim], "nfo": main_value, "online": online, "site": view.site})
    return SiteExclusion(
        site=view.site,
        main_sites=[m.site for m in refs],
        conflicts_with=[m.site for m, _ in different],
        dimensions=[str(d) for d in dims],
        comparisons={
            m.site: {"agree": [str(d) for d in p.agree], "conflict": [str(d) for d in p.conflict]}
            for m, p in pairs
            if p.agree or p.conflict
        },
        differences=differences,
        needs_review=needs_review,
    )


def _candidate(
    view: SiteView, main_views: Sequence[SiteView], anchors: Collection[str] | None = None
) -> SiteExclusion | None:
    """该站是否该被排除: 判为「不同片」的主群站点组数 >= max(1, 能与它比出数据的主群站点组数的一半)
    (按站点组计票: dmm 与 r18dev 是同一份数据, 只算一票); 有权威锚 (``anchors`` 非 None) 时至少要与一个锚判为不同片."""
    pairs = [(m, compare_views(m, view)) for m in main_views]
    different = [(m, p) for m, p in pairs if p.relation is Relation.DIFFERENT]
    different_groups = {site_group(m.site) for m, _ in different}
    data_groups = {site_group(m.site) for m, p in pairs if p.agree or p.conflict}
    if not different or len(different_groups) * 2 < len(data_groups):
        return None
    if anchors is not None and not any(m.site in anchors for m, _ in different):
        return None
    return _build(view, main_views, pairs, different, needs_review=False)


def _as_dispute(exclusion: SiteExclusion) -> SiteExclusion:
    exclusion.needs_review = True
    return exclusion


def _judge_plain(views: Sequence[SiteView], first_site: str | None = None, proven: Collection[str] = ()) -> Judgement:
    """对一批站做完整核对 (站与站之间, 不看用户文件).

    - 有权威来源: 权威之间彼此一致 (或比不出) 时它们 (加上与之同一片的聚合站) 为主群, 与权威判为不同片的聚合站
      确定排除; 权威之间判为不同片时不排除任何站, 只记存疑.
    - ``proven``: 已确认的站 (时长与文件吻合的站, 或放行记录仍有效的站): 其中的权威站直接算已确认锚, 不走单锚的扎堆保险
      (扎堆的站自己也在 ``proven`` 里时, 时长分不出谁对, 保险照旧); 权威站之间判为不同片时以已确认的一边为准, 另一边排除.
    - 没有权威来源: 多数群严格大于其它群、且不会排掉受保护的站 (``first_site``, 见 ``protected_first_site``; 默认
      ``views`` 的第一个; ``NO_PROTECTED_SITE`` 表示没有) 才排除少数站; 平票或会排掉受保护的站时不排除, 只记存疑.
    """
    if not views:
        return Judgement(main=(), excluded={})
    order = {v.site: i for i, v in enumerate(views)}
    first = first_site if first_site is not None else views[0].site
    auth = [v for v in views if v.site in AUTHORITATIVE_SITES]

    if auth:
        disputed: dict[str, SiteExclusion] = {}
        proven_set = set(proven)
        for i, v in enumerate(auth):
            pairs = [(m, compare_views(m, v)) for m in auth[:i]]
            different = [(m, p) for m, p in pairs if p.relation is Relation.DIFFERENT]
            if different:
                disputed[v.site] = _build(v, auth[:i], pairs, different, needs_review=True)
        if disputed:
            # 已确认的权威站与别的权威站判为不同片: 以已确认的一边为准, 另一边 (没被确认的) 排除, 不再整批存疑.
            proven_auth = [a for a in auth if a.site in proven_set]
            loser = {site: ex for site, ex in disputed.items() if site not in proven_set}
            if (
                proven_auth
                and loser
                and all(site_group(a.site) == site_group(proven_auth[0].site) for a in proven_auth)
            ):
                rest = [v for v in views if v.site not in loser]
                inner = _judge_plain(rest, first_site, proven)
                for ex in loser.values():
                    ex.needs_review = False
                    ex.basis = "confirmed_anchor"
                inner.excluded = {**inner.excluded, **loser}
                return inner
            return Judgement(main=(), excluded={}, disputed=disputed, settled=False)
        # 权威站之间能互相印证 (与另一个**不同站点组**的权威站同一片: dmm 与 r18dev 是同一份数据, 不算互证) 的才算「已确认」;
        # 只有一组权威站时它们合起来就是锚. 权威站之间比不出结论时, 谁也不能当锚: 聚合站只与已确认的权威站同一片才并入主群,
        # 也只有与已确认的锚判为不同片才会被排除, 否则宁可一个都不排.
        single_anchor = len({site_group(a.site) for a in auth}) == 1
        confirmed = (
            [a for a in auth if same_family(auth[0], a)]  # 商品编号 (cid) 对不上的同源站 (r18dev 的另一年旧 cid) 不算锚
            if single_anchor
            else [
                a
                for a in auth
                if a.site in proven_set
                or any(same_film_strict(a, b) for b in auth if b is not a and site_group(b.site) != site_group(a.site))
            ]
        )
        if not confirmed:
            # 组与组之间比不出结论 (没有互证、也没有判为不同片): 退回单锚模式, 用路由最前的那组作锚, 并保留扎堆保险.
            # (dmm 与 r18dev 同组, 只有这两个权威站时没有「另一组」可互证, 不能因此整批不定.)
            lead = site_group(auth[0].site)
            confirmed = [a for a in auth if site_group(a.site) == lead and same_family(auth[0], a)]
            single_anchor = True
        anchors = {a.site for a in confirmed}

        def verified(v: SiteView) -> bool:
            return is_verified(v, confirmed)

        # 权威站也要和锚互相印证才进主群: 比不出 (UNSURE: 标题不可比、日期落在中间区间、没有演员) 的权威站只记存疑
        # (BUG: mgstage 的 459TEN-019 是另一部片, 与 dmm 的 h_859ten00019 比出 UNSURE 却直接进了主群, 海报被它抢走).
        main_views = [v for v in auth if verified(v)]
        main_views.extend(v for v in views if v.site not in AUTHORITATIVE_SITES and verified(v))
        main_views.sort(key=lambda m: order[m.site])
        main_sites = {m.site for m in main_views}
        by_site = {v.site: v for v in views}
        excluded: dict[str, SiteExclusion] = {}
        for v in views:
            if v.site in main_sites:
                continue
            cand = _candidate(v, main_views, anchors)
            if cand is not None:
                excluded[v.site] = cand
        disputed = {}
        # 没印证、也没被排除的权威站降级并记存疑 (身份待审): 不供商品字段与图片 (别的站都没有时才兜底).
        # 非权威的聚合站不动 (它们比不出时很常见, 降级会让缓存模式反复重抓).
        demoted: dict[str, SiteExclusion] = {}
        for v in views:
            if v.site in main_sites or v.site in excluded or v.site not in AUTHORITATIVE_SITES:
                continue
            pairs = [(m, compare_views(m, v)) for m in main_views]
            weak = _build(v, main_views, pairs, [], needs_review=True)
            weak.basis = "unverified"
            demoted[v.site] = weak
            disputed[v.site] = dataclasses.replace(weak)
        # (fork, A1) 与主群冲突够判不同片、却被日期 / 片长 / 标题的一致封顶的聚合站: 不排除, 记存疑 (身份待审), 不影响主群已定.
        capped = _capped_disputes(
            [v for v in views if v.site not in excluded and v.site not in AUTHORITATIVE_SITES], main_views
        )
        deferred: dict[str, SiteExclusion] = {}
        if single_anchor:
            # 只有一组权威站作锚、而将被排除的聚合站有 >=2 个且彼此同一片: 更可能是锚自己认错了, 不排除, 只记存疑.
            # 例外: 锚全是已确认的 (时长吻合 / 放行), 而扎堆的站自己没有被确认时, 是扎堆的站错了, 照排.
            anchors_proven = bool(anchors) and anchors <= proven_set
            for site in _same_film_clusters(excluded, by_site):
                if anchors_proven and site not in proven_set:
                    continue
                deferred[site] = dataclasses.replace(excluded.pop(site))
                disputed[site] = _as_dispute(dataclasses.replace(deferred[site]))
        return Judgement(
            main=tuple(m.site for m in main_views),
            excluded=excluded,
            disputed={**capped, **disputed},
            settled=not disputed,
            deferred=deferred,
            demoted=demoted,
        )

    parent = {v.site: v.site for v in views}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(views):
        for b in views[i + 1 :]:
            if compare_views(a, b).relation is Relation.SAME:
                parent[find(a.site)] = find(b.site)
    groups: dict[str, list[str]] = {}
    for v in views:
        groups.setdefault(find(v.site), []).append(v.site)
    ranked = sorted(groups.values(), key=lambda g: (-len(g), order[g[0]]))
    strict = len(ranked) == 1 or len(ranked[0]) > len(ranked[1])
    # 平票时以受保护的站所在的群为参照; 没有受保护的站就以最大群为参照 (下面平票不会排除任何站).
    main_sites_list = ranked[0] if strict or first not in parent else groups[find(first)]
    by_site = {v.site: v for v in views}
    main_views = [by_site[s] for s in main_sites_list]
    candidates: dict[str, SiteExclusion] = {}
    for v in views:
        if v.site in main_sites_list:
            continue
        cand = _candidate(v, main_views)
        if cand is not None:
            candidates[v.site] = cand
    if strict and first not in candidates:
        return Judgement(main=tuple(main_sites_list), excluded=candidates)
    return Judgement(
        main=(),
        excluded={},
        disputed={site: _as_dispute(c) for site, c in candidates.items()},
        settled=False,
    )


# --- 用户文件的证据 ---

WITNESS_SITE = "file_witness"
"""用户文件证据在比对里的站名 (``conflicts_with`` / 差异行的 ``nfo`` 一侧); 不是真实来源, 不进 raw."""


class WitnessStrength(StrEnum):
    USER = "user"
    """用户本人的判断: 手改锁, 或对「判为不是」的身份待审点过「是同一部」且当时标题与演员取自旧 NFO."""
    FILE = "file"
    """文件实际时长与旧 NFO 片长吻合、与对立方的片长相差很远 (``FileDuration.far_from`` 的严格口径): 文件本身站在旧 NFO 一边."""
    NFO = "nfo"
    """只有旧 NFO: 不算独立来源, 单独不能定锚."""


class WitnessDecision(StrEnum):
    NONE = "none"
    """没有对立站 (或没有可比的证据): 照站与站之间的现行规则."""
    DISCREDITED = "discredited"
    """旧 NFO 失信 (文件时长吻合对立方而不吻合旧 NFO, 或对立方的站点组数更多): 照现行规则."""
    USER = "user"
    """用户本人定的: 对立站全部排除, 权威站也不例外."""
    FILE = "file"
    """文件时长印证旧 NFO: 对立站排除, 不留待审."""
    VOTE = "vote"
    """旧 NFO 加上至少两个独立站点组 (且多于对立方) 支持: 按多数认定, 对立站排除, 不留待审 (用户 2026-12-16 第六批: 网上多数本来就站在旧 NFO 一边,
    不需要人再确认; 原先这里留一条 ``witness_override`` 身份待审). 对立站的排除写在站级排除清单里, 用户能在审核页改判."""
    DURATION = "duration"
    """没有旧 NFO (或旧 NFO 不参与) 时, 文件时长与某些站差很远、与其余站吻合, 且与吻合的站判为不同片: 对立站排除, 不留待审."""
    HELD = "held"
    """定不下: 不排除, 对立站 held (不供值), 记身份待审 ``witness_conflict``."""


OVERRIDE_DECISIONS = frozenset(
    {WitnessDecision.USER, WitnessDecision.FILE, WitnessDecision.VOTE, WitnessDecision.DURATION}
)
"""用户文件胜出、对立站被排除的判定."""

MIN_WITNESS_SUPPORT_GROUPS = 2
"""只有旧 NFO (强度 NFO) 时, 至少这么多个站点组支持它、且多于对立方才算推翻锚."""


@dataclass(frozen=True)
class FileWitness:
    """用户文件的证据, 由处理器从库里构建 (不依赖载荷带不带文件): 旧 NFO / 锁定值的比对视图、用户本人的判断、文件实际时长."""

    view: SiteView | None
    """旧 NFO (没有时是锁定字段的值) 的比对视图; None 表示没有可比的值, 证据不参与判定."""
    user: bool = False
    """用户确认过「这份文件就是旧 NFO 那部」(身份待审点过确认): 整个 ``view`` 都按强度 USER 比对.
    只手改了部分字段时不设它, 改用 ``user_view``."""
    user_view: SiteView | None = None
    """只由手改锁成立的字段组成的比对视图: 强度 USER 只给这几个字段; 旧 NFO 的其余字段 (``view``) 仍按强度 NFO 参与.
    手改一个标题不能让旧 NFO 里用户没碰过的演员、发行日也变成「用户本人的判断」."""
    released: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    """放行过的站 (站名 → 放行时这个站的比对维度 ``view_dims``): 用户选了「是网上那部」或大模型确认过同一部.
    这次取到的内容与放行时的维度比 (``compare_views``) 判为同一部、或比不出且没有冲突维时放行仍有效; 有冲突维 (站点换了片)
    时失效, 这个站照常比对 (见 ``released_status``)."""
    original_view: SiteView | None = None
    """旧 NFO 在叠上手改值之前的原视图 (``view`` 已含手改值): 判断手改值与旧 NFO 原值是否不同时用; None 时按 ``view`` 比."""
    user_note: str = ""
    file_duration: FileDuration | None = None
    """文件 (多段取合计) 的实际时长与容差."""
    nfo: MediaMetadata | None = None
    """旧 NFO 的完整内容 (回退取值用, 判定本身只看 ``view``)."""
    nfo_values: Mapping[str, Any] = field(default_factory=dict)
    clues: ProductClues | None = None
    """同号撞片的选片线索 (文件所在目录名、旧 NFO 商品链接、阈值), 见 ``product_pick``; None 时不按商品证据选边."""


def view_dims(view: SiteView) -> dict[str, Any]:
    """一个站内容的比对维度 (日期、片长、演员比对键与原名、标题核与全文): 放行记录存它, 之后用 ``compare_views`` 判内容有没有换成别的片."""
    return {
        "dates": sorted(d.isoformat() for d in view.dates),
        "runtime": view.runtime,
        "actors": sorted(view.actors),
        "males": sorted(view.male_actors),
        "actor_names": list(view.actor_names),
        "title_core": view.title_core,
        "title_comparable": view.title_comparable,
        "title_text": view.title_text,
        "release_text": view.release_text,
        "studios": sorted(view.studios),
        "publishers": sorted(view.publishers),
        "studio_text": view.studio_text,
        "publisher_text": view.publisher_text,
    }


def view_from_dims(site: str, dims: Mapping[str, Any]) -> SiteView:
    return SiteView(
        site=site,
        dates=tuple(date.fromisoformat(d) for d in dims.get("dates", ())),
        runtime=dims.get("runtime"),
        actors=frozenset(dims.get("actors", ())),
        male_actors=frozenset(dims.get("males", ())),
        title_core=str(dims.get("title_core") or ""),
        title_comparable=bool(dims.get("title_comparable")),
        release_text=dims.get("release_text"),
        title_text=dims.get("title_text"),
        actor_names=tuple(dims.get("actor_names", ())),
        studios=frozenset(dims.get("studios", ())),
        publishers=frozenset(dims.get("publishers", ())),
        studio_text=dims.get("studio_text"),
        publisher_text=dims.get("publisher_text"),
    )


@dataclass
class ReleasedStatus:
    valid: set[str] = field(default_factory=set)
    invalid: dict[str, list[str]] = field(default_factory=dict)
    """失效的站 → 冲突的维度名."""


def released_status(views: Iterable[SiteView], released: Mapping[str, Mapping[str, Any]]) -> ReleasedStatus:
    """放行记录还有效吗: 与放行时的维度比, 同一部或 (比不出且没有冲突维) 有效; 有冲突维失效."""
    out = ReleasedStatus()
    for v in views:
        dims = released.get(v.site)
        if dims is None:
            continue
        pair = compare_views(view_from_dims(v.site, dims), v)
        if pair.relation is Relation.SAME or (pair.relation is Relation.UNSURE and not pair.conflict):
            out.valid.add(v.site)
        else:
            out.invalid[v.site] = [str(d) for d in pair.conflict]
    return out


def released_sites(views: Iterable[SiteView], witness: FileWitness) -> set[str]:
    """放行记录仍有效的站."""
    return released_status(views, witness.released).valid


def site_dims(items: Iterable[tuple[str, MediaMetadata | None]]) -> dict[str, dict[str, Any]]:
    """站名 (去掉语言后缀) → 比对维度; 同站多个语言节点合并成一个视图."""
    return {v.site: view_dims(v) for v in build_views((k.split(":", 1)[0], m) for k, m in items)}


def witness_view(meta: MediaMetadata) -> SiteView | None:
    """旧 NFO / 锁定值的比对视图; 没有任何可比的维度时 None."""
    views = build_views([(WITNESS_SITE, meta)])
    if not views:
        return None
    view = views[0]
    return view if (view.dates or view.runtime is not None or view.actors or view.title_comparable) else None


@dataclass
class WitnessReport:
    decision: WitnessDecision
    strength: WitnessStrength
    supporting: list[str] = field(default_factory=list)
    """与用户文件判为同一片的站 (按路由顺序)."""
    opposing: list[str] = field(default_factory=list)
    """与用户文件判为不同片的站."""
    note: str = ""
    nfo_foreign: bool = False
    """文件证据 (片长 / 目录名) 指向网上那部、旧 NFO 描述的是另一部同号片: 旧 NFO 的值一个字段都不取 (见 ``product_pick``)."""

    @property
    def overrides(self) -> bool:
        return self.decision in OVERRIDE_DECISIONS

    @property
    def needs_review(self) -> bool:
        return self.decision is WitnessDecision.HELD

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": str(self.decision),
            "strength": str(self.strength),
            "supporting": list(self.supporting),
            "opposing": list(self.opposing),
            "note": self.note,
            "nfo_foreign": self.nfo_foreign,
        }


_HARD_DIMENSIONS = frozenset({Dimension.DATE, Dimension.RUNTIME, Dimension.ACTORS})


def product_clash(nfo: SiteView, site: SiteView) -> bool:
    """旧 NFO 与站点在商品层面不是同一部: 标题明确对不上、片商也明确不是同一家 (``PairComparison.maker_conflict``).

    ``compare_views`` 只在日期也冲突时才把片商冲突计入「不同片」; 日期、片长碰巧相近的同号撞片 (NIN-004: 同年同日的另一部) 靠这一条认出."""
    pair = compare_views(nfo, site)
    return pair.maker_conflict and Dimension.TITLE in pair.conflict


def different_product(nfo: SiteView, site: SiteView) -> bool:
    """旧 NFO 与站点描述的是不同商品 (比 ``product_clash`` 宽): 标题明确对不上, 或片商明确不是同一家.

    MGS 加长版 / DMM 普通版这类「同一部片的两个商品」标题与片商都一致, 只有片长与日期不同, 不算; 同号撞片选边 (``product_pick``) 只在
    权威站也与旧 NFO 在标题 / 片商上对不上时才动手, 免得把官方数据整个排除掉."""
    pair = compare_views(nfo, site)
    return pair.maker_conflict or Dimension.TITLE in pair.conflict


def _opposing_pair_differs(a: SiteView, b: SiteView) -> bool:
    """对立的两个站本身算不同片: 日期 / 片长 / 演员三个硬维度里至少两项冲突 (只有发行日错一年之类的单项冲突, 仍算同一部片)."""
    return len(set(compare_views(a, b).conflict) & _HARD_DIMENSIONS) >= MIN_CONFLICT_FOR_DIFFERENT


def _opposing_groups(opp: Sequence[SiteView], sup_groups: Collection[str]) -> tuple[set[str], set[str]]:
    """见证投票里真正算数的 (支持方组, 对立方组).

    对立方只数「彼此不判为不同片」的一簇 (穷举最大团, 不依赖站点顺序; OKS-001: dmm 是 U&K, javlibrary / javdb 是 KI Planning,
    对立的站本身是两部片, 不能凑成 3 组); 两边都出现的组 (``site_group``: r18dev 与 dmm 同组) 从两边同时减掉, 免得自己跟自己投票."""
    n = len(opp)
    ok = [[i != j and not _opposing_pair_differs(opp[i], opp[j]) for j in range(n)] for i in range(n)]
    sup = set(sup_groups)
    best: set[str] = set()
    best_cluster_groups: set[str] = set()

    def consider(cluster: list[int]) -> None:
        nonlocal best, best_cluster_groups
        groups = {site_group(opp[i].site) for i in cluster}
        eff = groups - sup
        if len(eff) > len(best):
            best, best_cluster_groups = eff, groups

    def grow(cluster: list[int], candidates: list[int]) -> None:
        consider(cluster)
        for pos, c in enumerate(candidates):
            grow([*cluster, c], [d for d in candidates[pos + 1 :] if ok[c][d]])

    grow([], list(range(n)))
    return sup - best_cluster_groups, best


@dataclass
class _WitnessPlan:
    report: WitnessReport
    sup: list[SiteView]
    opp: list[SiteView]
    pairs: dict[str, PairComparison]


def user_basis(witness: FileWitness) -> SiteView | None:
    """强度 USER 适用的比对视图: 确认过整份旧 NFO 时是 ``view``, 只手改了部分字段时是 ``user_view``; 都没有时 None."""
    if witness.user:
        return witness.view
    return witness.user_view


def decision_basis(witness: FileWitness, decision: WitnessDecision | None) -> SiteView | None:
    """某个判定所依据的比对视图: ``USER`` 只看用户本人定的字段 (``user_basis``), 其余判定看 ``view``."""
    if decision is WitnessDecision.USER:
        return user_basis(witness) or witness.view
    return witness.view


def witness_relation(witness: FileWitness, view: SiteView, decision: WitnessDecision | None = None) -> Relation:
    """一个站与用户文件证据的关系 (第二段新站用); ``decision`` 是第一段的判定, 决定拿哪个视图去比 (见 ``decision_basis``)."""
    basis = decision_basis(witness, decision)
    return Relation.UNSURE if basis is None else compare_views(basis, view).relation


MIN_CORRECTED_DIMENSIONS = 2
"""手改值与对立站一致、且与旧 NFO 原值不同的维度里没有标题 / 演员时, 至少要这么多个维度, 才算用户把旧 NFO 纠正成了站点的值."""


def _plan_witness(
    views: Sequence[SiteView], witness: FileWitness, already_excluded: Collection[str] = ()
) -> _WitnessPlan:
    """按判定表 (设计文档 a–e 档) 算出用户文件证据怎样处置这批站. 调用方保证 ``witness.view`` 非空.

    ``already_excluded`` 是站与站之间的核对本来就会排除的站: 它们即使与用户文件判为不同片也不算「对立」(证据与现行结论一致,
    不需要它出手; 否则旧 NFO 有一处错、而站与站之间已经排掉了那个错站的情形 (FNS-004) 会白白触发 held).
    """
    w = witness.view
    assert w is not None
    fd = witness.file_duration
    pairs = {v.site: compare_views(w, v) for v in views}
    # 放行过的站 (库里记着「判为同一部」且内容指纹没变): 不算对立方、不被证据排除; 别的站 (没记过的、内容变了的新站) 照常比对.
    released = released_sites(views, witness)
    sup = [v for v in views if pairs[v.site].relation is Relation.SAME and v.site not in released]

    # 对立方: 与比对视图判为不同片; 另加一条不依赖视图对不对的文件时长判据: 站点片长与文件相差很远, 又在别的维度与视图冲突.
    def opposing_to(basis_pairs: Mapping[str, PairComparison]) -> list[SiteView]:
        def is_opposing(v: SiteView) -> bool:
            if v.site in already_excluded or v.site in released:
                return False
            if basis_pairs[v.site].relation is Relation.DIFFERENT or product_clash(w, v):
                return True
            return (
                fd is not None
                and fd.far_from(v.runtime) is True
                and any(d is not Dimension.RUNTIME for d in basis_pairs[v.site].conflict)
            )

        return [v for v in views if is_opposing(v)]

    opp = opposing_to(pairs)
    # 整份视图经用户确认时其余判定也记强度 USER; 只手改了部分字段时, 旧 NFO 的其余字段是强度 NFO.
    base = WitnessStrength.USER if witness.user else WitnessStrength.NFO

    # 强度 USER 只看用户本人定的字段 (确认过整份旧 NFO 时就是 ``view``): 与它判为不同片的站排除, 权威站也不例外.
    uv = user_basis(witness)
    upairs = pairs
    if uv is not None:
        upairs = pairs if uv is w else {v.site: compare_views(uv, v) for v in views}
        uopp = opp if uv is w else opposing_to(upairs)
        if uopp:
            gone = {v.site for v in uopp}
            usup = [v for v in sup if v.site not in gone]
            note = witness.user_note or "用户已确认文件就是旧 NFO 那部"
            return _WitnessPlan(
                WitnessReport(
                    WitnessDecision.USER, WitnessStrength.USER, [v.site for v in usup], [v.site for v in uopp], note
                ),
                usup,
                uopp,
                dict(upairs),
            )
    sup_groups = {site_group(v.site) for v in sup}
    sup_groups, opp_groups = _opposing_groups(opp, sup_groups)
    supporting = [v.site for v in sup]
    opposing = [v.site for v in opp]

    def report(decision: WitnessDecision, strength: WitnessStrength, note: str) -> _WitnessPlan:
        return _WitnessPlan(WitnessReport(decision, strength, supporting, opposing, note), sup, opp, pairs)

    if not opp:
        return report(WitnessDecision.NONE, base, "")
    close = [v for v in opp if fd is not None and fd.matches(v.runtime) is True]
    nfo_off = fd is not None and fd.matches(w.runtime) is False
    if close and nfo_off:
        return report(
            WitnessDecision.DISCREDITED,
            base,
            f"文件时长与 {'、'.join(v.site for v in close)} 吻合、与旧 NFO 不吻合, 旧 NFO 不作为判据",
        )
    far = [v for v in opp if fd is not None and fd.far_from(v.runtime) is True]
    timed = [v for v in opp if v.runtime]
    # 旧 NFO 没写片长时, 「站点片长与文件相差很远、又在别的维度与旧 NFO 冲突」本身就足以判它不是这份文件 (不依赖旧 NFO 对不对).
    nfo_fits = fd is not None and (w.runtime is None or fd.matches(w.runtime) is True)
    if nfo_fits and far and len(far) == len(timed):
        minutes = round(fd.seconds / 60) if fd is not None else 0
        return report(
            WitnessDecision.FILE,
            WitnessStrength.FILE,
            f"文件时长 {minutes} 分与旧 NFO 吻合, 与 {'、'.join(v.site for v in far)} 的片长相差很远",
        )
    orig = witness.original_view or w
    if uv is not None and uv is not w:
        edited: SiteView = uv

        # 用户把旧 NFO 改成了站点给的值: 手改值在至少两个维度上与旧 NFO 原值不同、且与对立站一致、毫无冲突 -> 旧 NFO 已被用户本人纠正,
        # 不作为判据. 排在文件时长印证之后 (文件时长优先); 只手改了没变的值 (演员写法不变、发行日差不多、片长差一点) 不算.
        def corrected(v: SiteView) -> bool:
            comp = upairs[v.site]
            if comp.conflict:
                return False
            moved: set[Dimension] = set()
            for d in comp.agree:
                if d is Dimension.TITLE:
                    # 标题按核比 (去掉读音括号、归一后): 只去括号、只调整写法不算改过.
                    if _title_key(edited) != _title_key(orig):
                        moved.add(d)
                elif d is Dimension.ACTORS:
                    # 演员按归一后的名字集合比, 且手改后新加的名字要在对立站里出现 (用户真的把旧 NFO 改成了站点的人).
                    if (edited.actors - orig.actors) & v.actors:
                        moved.add(d)
                elif _display_value(edited, d) != _display_value(orig, d):
                    moved.add(d)
            # 标题或演员改成了站点的值就足够明确; 只改发行日 / 片长 (两个站常差几天、几分钟) 要至少两个维度才算.
            return bool({Dimension.TITLE, Dimension.ACTORS} & moved) or len(moved) >= MIN_CORRECTED_DIMENSIONS

        backed = [v.site for v in opp if corrected(v)]
        if backed:
            return report(
                WitnessDecision.DISCREDITED, base, f"用户手改的值与 {'、'.join(backed)} 一致, 旧 NFO 不作为判据"
            )
    clashing = [v for v in opp if different_product(w, v)]
    if (
        witness.clues is not None
        and fd is not None
        and clashing
        and all(different_product(w, v) for v in opp if v.site in AUTHORITATIVE_SITES)
    ):
        pick = pick_product(
            file_minutes=fd.seconds / 60,
            nfo_runtime=w.runtime,
            nfo_text=(w.title_text, w.studio_text, w.publisher_text),
            site_runtimes=[v.runtime for v in opp],
            site_text=[t for v in opp for t in (v.title_text, v.studio_text, v.publisher_text)],
            support_groups=len(sup_groups),
            opposing_groups=len(opp_groups),
            clues=witness.clues,
        )
        if pick.side == "nfo":
            return report(WitnessDecision.FILE, WitnessStrength.FILE, pick.note)
        if pick.side == "site":
            plan = report(WitnessDecision.DISCREDITED, base, pick.note)
            plan.report.nfo_foreign = True
            return plan
    if len(sup_groups) >= MIN_WITNESS_SUPPORT_GROUPS and len(sup_groups) > len(opp_groups):
        return report(
            WitnessDecision.VOTE,
            base,
            f"旧 NFO 与 {'、'.join(supporting)} ({len(sup_groups)} 组) 同片, 对立 {len(opp_groups)} 组; 按多数认定 (没有文件时长印证)",
        )
    if len(opp_groups) >= MIN_WITNESS_SUPPORT_GROUPS and len(opp_groups) > len(sup_groups):
        return report(WitnessDecision.DISCREDITED, base, "对立方的独立站点组更多, 旧 NFO 不作为判据")
    return report(
        WitnessDecision.HELD,
        base,
        f"旧 NFO 与 {'、'.join(opposing)} 不是同一部, 只有旧 NFO 与 {len(sup_groups)} 个站点组支持, 定不下",
    )


@dataclass
class DurationScreen:
    """文件时长对一批站的初筛 (``duration_screen``)."""

    relations: dict[str, DurationRelation] = field(default_factory=dict)
    matched: set[str] = field(default_factory=set)
    """片长与文件吻合的站."""
    excluded: dict[str, SiteExclusion] = field(default_factory=dict)
    """差很远、且与吻合组判为不同片的站 (只在没有旧 NFO 视图时排除; 有旧 NFO 时由旧 NFO 的判定处置)."""
    demoted: dict[str, SiteExclusion] = field(default_factory=dict)
    """差很远、但与吻合组判为同一部或比不出的站: 同作品、不同商品."""


def duration_screen(
    views: Sequence[SiteView], witness: FileWitness | None, *, exclude: bool | None = None
) -> DurationScreen:
    """每个站先过文件时长 (有没有旧 NFO 都做; 按站判, 不按站点组判).

    - 吻合组 = 片长吻合的站, 加上旧 NFO 视图 (它的片长就是文件时长, 不与文件矛盾时算组员). **没有吻合组就一律不动**
      (文件本身可能是截断 / 特典版, 不能因为谁都对不上就把谁排掉; 「片长不符」待审照常出).
    - 差很远的站与吻合组里每个**站点组**比 ``compare_views``: 至少一组判为不同片、没有组判为同一部 => 排除
      (``exclude`` 为假时只记不排: 有旧 NFO 时排除交给旧 NFO 的判定); 有组判为同一部、没有组判为不同片 => 降级 (同作品、不同商品);
      比不出 => 降级并记存疑. 差一点的站不动 (STARS-414: 片长字段不取它).
    - 不对称原则: 时长**对不上**并且别的维度冲突才足以排除; 时长**对得上**只解除怀疑, 不跳过站间核对.
    """
    out = DurationScreen()
    fd = witness.file_duration if witness is not None else None
    if fd is None:
        return out
    out.relations = {v.site: duration_relation(fd, v.runtime) for v in views}
    out.matched = {site for site, rel in out.relations.items() if rel is DurationRelation.MATCH}
    members = [v for v in views if v.site in out.matched]
    nfo = witness.view if witness is not None else None
    if nfo is not None and fd.matches(nfo.runtime) is not False:
        members.append(nfo)
    if not members:
        return out
    do_exclude = (nfo is None) if exclude is None else exclude
    for v in views:
        if out.relations[v.site] is not DurationRelation.FAR:
            continue
        pairs = [(m, compare_views(m, v)) for m in members if m.site != v.site]
        groups_diff = {site_group(m.site) for m, p in pairs if p.relation is Relation.DIFFERENT}
        groups_same = {site_group(m.site) for m, p in pairs if p.relation is Relation.SAME}
        if groups_diff and not groups_same:
            if do_exclude:
                cand = _build(
                    v,
                    members,
                    pairs,
                    [(m, p) for m, p in pairs if p.relation is Relation.DIFFERENT],
                    needs_review=False,
                )
                cand.basis = "file_duration"
                out.excluded[v.site] = cand
            continue
        if groups_diff:
            continue  # 吻合组内部意见不一: 不动
        cand = _build(v, members, pairs, [], needs_review=not groups_same)
        cand.basis = "file_duration"
        out.demoted[v.site] = cand
    return out


def exclude_by_witness(
    view: SiteView,
    witness: FileWitness,
    main_sites: Iterable[str] = (),
    decision: WitnessDecision | None = None,
) -> SiteExclusion:
    """站与用户文件证据判为不同片 (排除或 held 都用它记): 差异行的 ``nfo`` 一侧是比对视图的值 (``USER`` 判定只有用户定的字段),
    ``basis`` 标 ``file_witness``."""
    w = decision_basis(witness, decision)
    assert w is not None
    pair = compare_views(w, view)
    cand = _build(view, [w], [(w, pair)], [(w, pair)], needs_review=False)
    cand.main_sites = list(main_sites)
    cand.basis = "file_witness"
    return cand


def _twin(a: SiteView, b: SiteView) -> bool:
    """同源 (``same_family``) 且日期 / 片长没有冲突: 是同一商品的两份数据."""
    if not same_family(a, b):
        return False
    pair = compare_views(a, b)
    # 站与站之间已判成不同片的 (OKS-044: 同属 dmm 组的 r18dev 是旧 NFO 那部, dmm 是另一部) 不算同一商品的两份数据.
    return pair.relation is not Relation.DIFFERENT and not ({Dimension.DATE, Dimension.RUNTIME} & set(pair.conflict))


def _nfo_only(report: WitnessReport) -> bool:
    """判定只靠旧 NFO (强度 NFO 的 ``VOTE`` / ``HELD``)."""
    return report.strength is WitnessStrength.NFO and report.decision in (WitnessDecision.VOTE, WitnessDecision.HELD)


def witness_may_act_on(
    view: SiteView, report: WitnessReport, witness: FileWitness, supporters: Sequence[SiteView] = ()
) -> bool:
    """(fork, A1) 用户文件的证据能不能 held / 排除这个站. 用户本人的判断与文件时长 (``USER`` / ``FILE``) 对谁都算;
    只有旧 NFO (强度 NFO 的 ``VOTE`` / ``HELD``) 时, 分歧只在演员 / 标题 (演员冲突多半是旧 NFO 用了旧艺名; 与 PR 270「演员只看网上」
    同口径) 就只作旁证, 不能拿来 held / 排除权威站, 只记存疑; 旧 NFO 或支持它的网上站 (``supporters``) 与这个权威站在日期 / 片长上
    也对不上 (MOON-003: 147 分对 dmm 的 2317 分总集编) 时照旧处置."""
    if view.site not in AUTHORITATIVE_SITES or not _nfo_only(report):
        return True
    basis = decision_basis(witness, report.decision)
    refs = [ref for ref in (basis, *supporters) if ref is not None and ref.site != view.site]
    hard = {Dimension.DATE, Dimension.RUNTIME}
    if any(hard & set(compare_views(ref, view).conflict) for ref in refs):
        return True
    # 支持旧 NFO 的网上站自己 (站与站之间) 就判这个权威站是另一部片: 不算「只凭旧 NFO」, 照常处置 (OKS-044: dmm 是没有日期的另一部片,
    # r18dev / javbus / javdb / javlibrary 与旧 NFO 都是同一部).
    return any(
        compare_views(sup, view).relation is Relation.DIFFERENT
        for sup in supporters
        if sup.site != view.site and not same_family(sup, view)
    )


def _witness_disputes(
    views: Sequence[SiteView], witness: FileWitness, judgement: Judgement
) -> dict[str, SiteExclusion]:
    """与旧 NFO 判为不同片、但旧 NFO 无权处置的权威站: 记存疑 (取值照旧, 身份待审), 站与站之间已排除的不重复记."""
    main = list(judgement.main)
    return {
        v.site: _as_dispute(exclude_by_witness(v, witness, main)) for v in views if v.site not in judgement.excluded
    }


def witness_excludes_new_sites(
    views: Sequence[SiteView], witness: FileWitness, main_sites: Iterable[str] = ()
) -> dict[str, SiteExclusion]:
    """第一段没有对立站 (证据没出过手) 时, 第二段新站里用户本人的判断 (``USER``) 或文件时长 (``FILE``) 足以排除的站.

    只有这两档单凭新站自己就能定; 旧 NFO + 站点多数 (``VOTE``) 与定不下 (``HELD``) 要看整批站, 第二段新站不重新判.
    """
    if witness.view is None or not views:
        return {}
    plan = _plan_witness(views, witness)
    if plan.report.decision not in (WitnessDecision.USER, WitnessDecision.FILE):
        return {}
    sites = list(main_sites)
    return {v.site: exclude_by_witness(v, witness, sites, plan.report.decision) for v in plan.opp}


def judge_sites(
    views: Sequence[SiteView],
    first_site: str | None = None,
    witness: FileWitness | None = None,
    proven: Collection[str] = (),
) -> Judgement:
    """站级身份核对; ``witness`` (用户文件的证据) 先于站与站之间的核对:

    - 文件时长先行 (``duration_screen``): 与文件吻合的站算已确认 (``proven``, 权威站可当已确认锚); 没有旧 NFO 视图时,
      差很远且与吻合组判为不同片的站直接排除 (``DURATION``, 不进待审); 差很远但同作品的站降级 (``Judgement.demoted``).
    - 没有对立站 / 旧 NFO 失信: 照 ``_judge_plain`` (站与站之间), 记录里带着判定.
    - 用户文件胜出 (``USER`` / ``FILE`` / ``VOTE``): 对立站确定排除 (权威站也不例外), 主群是与它同片的站; 与主群比不出结论的站
      再按站与站之间的口径核对.
    - 定不下 (``HELD``): 不排除任何站; 对立站 held (不供值, 快照留着), 其余的站照 ``_judge_plain``; 未定, 记身份待审.
    """
    if not views:
        return Judgement(main=(), excluded={})
    screen = duration_screen(views, witness)
    released = released_sites(views, witness) if witness is not None else set()
    proven_all = {*proven, *screen.matched, *released}
    judgement = _judge_with_witness(views, first_site, witness, proven_all, screen)
    judgement.duration = dict(screen.relations)
    judgement.demoted = {
        site: ex for site, ex in {**judgement.demoted, **screen.demoted}.items() if site not in judgement.excluded
    }
    # 与主群有硬冲突的非权威站, 图片不进候选表; 参照只用没被降级 / 排除的主群站 (降级的站自己就是错的商品, 不能拿来排别人).
    refs = [v for v in views if v.site in judgement.main and v.site not in judgement.demoted]
    judgement.image_barred = image_barred_sites(
        [v for v in views if v.site not in judgement.excluded and v.site not in screen.excluded], refs
    )
    if screen.excluded:
        judgement.excluded = {**judgement.excluded, **screen.excluded}
        if judgement.witness is None or judgement.witness.decision is WitnessDecision.NONE:
            judgement.witness = WitnessReport(
                WitnessDecision.DURATION,
                WitnessStrength.FILE,
                sorted(screen.matched),
                sorted(screen.excluded),
                f"文件时长与 {'、'.join(sorted(screen.matched))} 吻合, 与 {'、'.join(sorted(screen.excluded))} 差很远且判为不同片",
            )
    return judgement


def _judge_with_witness(
    views: Sequence[SiteView],
    first_site: str | None,
    witness: FileWitness | None,
    proven: Collection[str],
    screen: DurationScreen,
) -> Judgement:
    views = [v for v in views if v.site not in screen.excluded]
    if not views:
        return Judgement(main=(), excluded={})
    if witness is None or witness.view is None:
        return _judge_plain(views, first_site, proven)
    plain = _judge_plain(views, first_site, proven)
    plan = _plan_witness(views, witness, plain.excluded)
    report = plan.report
    # 同源的权威站 (同一站点组且商品编号没对不上, ``same_family``) 里另有一个与旧 NFO 不对立时, 只凭旧 NFO 也不处置它 (ABP-532: r18dev
    # 只因英文标题比不出、加上旧艺名与 MGS 加长版片长被判对立, 同一商品的 dmm 与旧 NFO 却只是比不出). r18dev 返回另一年旧 cid 的
    # (ABF-076 / AKA-046: 快照里常没有 cid, 靠与 dmm 的日期 / 片长冲突认出) 不算, 照旧处置.
    calm = [v for v in views if v.site in AUTHORITATIVE_SITES and v not in plan.opp]
    spared = [
        v
        for v in plan.opp
        if not witness_may_act_on(v, report, witness, plan.sup)
        or (_nfo_only(report) and v.site in AUTHORITATIVE_SITES and any(_twin(c, v) for c in calm))
    ]
    if spared:
        # (fork, A1) 只凭旧 NFO (加上聚合站多数) 不能 held / 排除网上的权威站: 它们照站与站之间的核对, 与旧 NFO 的分歧只记存疑.
        plan = dataclasses.replace(plan, opp=[v for v in plan.opp if v not in spared])
        report.opposing = [site for site in report.opposing if site not in {v.site for v in spared}]
        report.note = (
            f"{report.note}; 旧 NFO 只作旁证, 不处置权威站 {'、'.join(v.site for v in spared)} (记存疑)".lstrip("; ")
        )
        if not plan.opp:
            plain.witness = report
            plain.disputed = {**_witness_disputes(spared, witness, plain), **plain.disputed}
            return plain
    if report.decision in (WitnessDecision.NONE, WitnessDecision.DISCREDITED):
        plain.witness = report
        return plain
    opposing = {v.site for v in plan.opp}
    spared_sites = {v.site for v in spared}
    if report.overrides:
        excluded = {
            v.site: exclude_by_witness(v, witness, (u.site for u in plan.sup), report.decision) for v in plan.opp
        }
        main_views = list(plan.sup)
        sup_sites = {v.site for v in main_views}
        released = released_sites(views, witness)
        for v in views:
            if (
                v.site in opposing
                or v.site in sup_sites
                or v.site in released
                or v.site in spared_sites
                or not main_views
            ):
                continue
            cand = _candidate(v, main_views)
            if cand is not None:
                excluded[v.site] = cand
        disputes = {v.site: _as_dispute(exclude_by_witness(v, witness, (u.site for u in plan.sup))) for v in spared}
        return Judgement(main=tuple(v.site for v in main_views), excluded=excluded, disputed=disputes, witness=report)
    rest = [v for v in views if v.site not in opposing]
    inner = _judge_plain(rest, first_site, proven) if rest else Judgement(main=(), excluded={})
    inner_main = [v for v in rest if v.site in inner.main]
    return Judgement(
        main=inner.main,
        excluded=inner.excluded,
        disputed={**_witness_disputes(spared, witness, inner), **inner.disputed},
        settled=False,
        deferred=inner.deferred,
        held={v.site: exclude_by_witness(v, witness, (u.site for u in inner_main)) for v in plan.opp},
        witness=report,
    )


def judge_new_sites(
    new_views: Sequence[SiteView], main_views: Sequence[SiteView], first_site: str | None = None
) -> tuple[dict[str, SiteExclusion], dict[str, SiteExclusion]]:
    """第二段新增的站: 各自与第一段已定的主群比, 不改主群. 返回 (确定排除, 存疑).

    有权威锚时与第一段同口径; 没有权威锚时只有主群不止一站且新站不是路由第一站才排除, 否则只记存疑.
    权威来源的新站永不排除, 与主群判为不同片只记存疑.
    """
    if not main_views:
        j = _judge_plain(new_views, first_site)
        return j.excluded, j.disputed
    anchors = {m.site for m in main_views if m.site in AUTHORITATIVE_SITES}
    cands: dict[str, SiteExclusion] = {}
    for v in new_views:
        if any(v.site == m.site for m in main_views):
            continue
        cand = _candidate(v, main_views, None if v.site in AUTHORITATIVE_SITES or not anchors else anchors)
        if cand is not None:
            cands[v.site] = cand
    excluded: dict[str, SiteExclusion] = {}
    disputed: dict[str, SiteExclusion] = {}
    clustered = (
        _same_film_clusters(cands, {v.site: v for v in new_views})
        if len({site_group(a) for a in anchors}) == 1
        else set()
    )
    for site, cand in cands.items():
        if site in AUTHORITATIVE_SITES or site in clustered:
            disputed[site] = _as_dispute(cand)
        elif anchors or (len(main_views) > 1 and site != first_site):
            excluded[site] = cand
        else:
            disputed[site] = _as_dispute(cand)
    disputed.update(_capped_disputes([v for v in new_views if v.site not in cands], main_views))
    return excluded, disputed


def _capped_disputes(views: Sequence[SiteView], main_views: Sequence[SiteView]) -> dict[str, SiteExclusion]:
    """(fork, A1) 与主群冲突够判不同片、却被日期 / 片长 / 标题的一致封顶 (``PairComparison.capped``) 的站: 记存疑, 不排除."""
    out: dict[str, SiteExclusion] = {}
    for v in views:
        if any(v.site == m.site for m in main_views):
            continue
        pairs = [(m, compare_views(m, v)) for m in main_views]
        hits = [(m, p) for m, p in pairs if p.capped]
        if hits:
            out[v.site] = _build(v, main_views, pairs, hits, needs_review=True)
            out[v.site].basis = "capped"
    return out


def _same_film_clusters(cands: Mapping[str, SiteExclusion], views: Mapping[str, SiteView]) -> set[str]:
    """待排除的站里, 与另一个**不同站点组**的待排除站判为「同一片」的那些 (同组的站数据同源, 不算扎堆)."""
    out: set[str] = set()
    sites = list(cands)
    for i, a in enumerate(sites):
        for b in sites[i + 1 :]:
            if site_group(a) != site_group(b) and compare_views(views[a], views[b]).relation is Relation.SAME:
                out.update((a, b))
    return out


def exclusions_by_key(
    exclusions: Mapping[str, SiteExclusion], nodes: Iterable[tuple[str, str]]
) -> dict[str, SiteExclusion]:
    """把按站的排除展开成按节点 (cache_key): ``nodes`` 是 (站名, cache_key)."""
    out: dict[str, SiteExclusion] = {}
    for site, key in nodes:
        exclusion = exclusions.get(site)
        if exclusion is None:
            continue
        if key not in exclusion.cache_keys:
            exclusion.cache_keys.append(key)
        out[key] = exclusion
    return out
