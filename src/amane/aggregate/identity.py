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
from typing import Any, NamedTuple

from ..crawlers.models import FileDuration, MediaMetadata
from ..crawlers.same_number import CLOSEST_MAX_MINUTES, RUNNER_UP_MIN_MINUTES, RUNNER_UP_RATIO, clearly_closer
from ..enums import ActorGender, SiteName
from ..lineage.product import product_key_of_url
from ..parsing.actor_name import normalize_actor_name, split_actor_aliases
from ..utils.film_page_date import unrelated_titles  # (fork)
from ..utils.name_key import match_key
from .actor_merge import ActorEntity, site_group
from .given_name import given_fits, given_only  # (fork)
from .reconcile import norm_text
from .stale import NARROWED_REASON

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
    physical_dates: tuple[date, ...] = ()
    """(fork) ``dates`` 里站点声明为实体发售日 (``release_physical``) 的."""
    digital_dates: tuple[date, ...] = ()
    """(fork) ``dates`` 里站点声明为配信日 (``release_digital``) 的."""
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
                "physical": [],
                "digital": [],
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
        for kind, value in (("physical", meta.release_physical), ("digital", meta.release_digital)):
            parsed = parse_date(value)
            if parsed is not None and parsed not in acc[kind]:
                acc[kind].append(parsed)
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
                physical_dates=tuple(acc["physical"]),
                digital_dates=tuple(acc["digital"]),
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
        return None if _disc_before_streaming(a, b) or _disc_before_streaming(b, a) else False
    return None


def _disc_before_streaming(disc: SiteView, stream: SiteView) -> bool:
    """(fork, Q297) ``stream`` 只有配信日, ``disc`` 只有实体发售日且更早: 两个日期说的不是一件事 (老片的 DVD 先出、几个月到几年后才配信),
    日期这一维记中性. 反过来 (实体日晚于配信日) 不放宽: 那可能是再版或同号的另一部片. 站点没声明种类的 ``release`` 不算实体发售日.
    两站片商冲突时也不放宽: 不同年代、不同片商是同号复用的另一部片 (BUG-023)."""
    if _compare_maker(disc, stream) is False:
        return False
    if not disc.physical_dates or disc.digital_dates or not stream.digital_dates or stream.physical_dates:
        return False
    if set(stream.dates) != set(stream.digital_dates):
        return False
    return min(disc.physical_dates) < min(stream.digital_dates)


def disc_date_relaxed(views: Sequence[SiteView]) -> bool:
    """(fork, Q297) 这几站里有没有一对靠 ``_disc_before_streaming`` 才不记日期冲突 (规则登记挑受影响的片用)."""
    return any(
        _disc_before_streaming(a, b) and min(abs((x - y).days) for x in a.dates for y in b.dates) > DATE_CONFLICT_DAYS
        for a in views
        for b in views
    )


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
    """演员: 比较键 (署名与括号别名, 假名归一) 有交集为一致; 没有时再按演员库实体认人 (旧艺名 / 改名后的现艺名是同一实体), 仍没有才算冲突.

    (fork) 一方只写名不写姓 (``given_name``): 与对方的全名对得上算一致, 对不上不算冲突 (只写名说明不了是谁)."""
    if not a.actors or not b.actors:
        return None
    if a.actors & b.actors:
        return True
    ids_a, ids_b = _entity_ids(a.actor_names), _entity_ids(b.actor_names)
    if ids_a & ids_b:
        return True
    entities = _ACTOR_ENTITIES.get()  # (fork)
    for given, (other, other_ids) in ((a, (b, ids_b)), (b, (a, ids_a))):
        if given_only(given.actor_names):
            return True if given_fits(given.actor_names, given.actors, other.actors, other_ids, entities) else None
    return False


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


_EDITION_BRACKETS = re.compile(r"【[^】]*】")
_NUMBER_TOKEN = re.compile(r"(?<![a-z0-9])\d{0,4}[a-z]{2,10}[-_]\d{2,6}(?![a-z0-9])")


def _plain_title_key(view: SiteView) -> str:
    """标题的「同一标题」比对键: NFKC、小写, 去掉【】里的发行标记 (【期間限定販売】【再販】等) 与番号 (``URFD-012``), 再去全部标点空白.
    不要求假名比例: 只用来判「两边是同一个标题」(正面一致), 不用来判冲突 (中文译名与日文原题比不出相等, 只是没有正面一致)."""
    text = unicodedata.normalize("NFKC", view.title_text or "").casefold()
    text = _NUMBER_TOKEN.sub("", _EDITION_BRACKETS.sub("", text))
    return norm_text(text)


PLAIN_TITLE_CONTAIN_MIN_CHARS = 6
PLAIN_TITLE_CONTAIN_RATIO = 0.6


def titles_identical(a: SiteView, b: SiteView) -> bool:
    """两站是同一个标题 (正面一致): 去掉发行标记与番号后完全相同 (不短于 ``TITLE_CONTAINMENT_MIN_CHARS``), 或较短的一个被较长的完整包含
    (不短于 ``PLAIN_TITLE_CONTAIN_MIN_CHARS`` 且占较长的 ``PLAIN_TITLE_CONTAIN_RATIO`` 以上, 包含处两端不是被截断的数字: VOL.1 不算包含于
    VOL.11). 汉字为主、假名不够比的标题 (``全国裏風俗紀行VOL.1``) 在 ``_compare_title`` 里不参与比对, 这里仍能认出同一个标题
    (``日本全国裏風俗紀行VOL.11`` 对 ``全国裏風俗紀行 VOL.11``); 卷号不同 (VOL.1 对 VOL.4) 不算."""
    ka, kb = _plain_title_key(a), _plain_title_key(b)
    if len(ka) >= TITLE_CONTAINMENT_MIN_CHARS and ka == kb:
        return True
    short, long_ = sorted((ka, kb), key=len)
    if len(short) < PLAIN_TITLE_CONTAIN_MIN_CHARS or len(short) < len(long_) * PLAIN_TITLE_CONTAIN_RATIO:
        return False
    pos = long_.find(short)
    while pos >= 0:
        end = pos + len(short)
        cut_before = pos > 0 and long_[pos - 1].isdigit() and short[0].isdigit()
        cut_after = end < len(long_) and long_[end].isdigit() and short[-1].isdigit()
        if not cut_before and not cut_after:
            return True
        pos = long_.find(short, pos + 1)
    return False


def title_leads(a: SiteView, b: SiteView) -> bool:
    """(fork) 两边的标题完全相同, 或较短的一个 (不短于 ``TITLE_CONTAINMENT_MIN_CHARS``) 是较长的开头 (「人間家畜牧場」对「人間家畜牧場 日本唯一の…」),
    截断处两边不都是数字. 给纯汉字标题用 (``_compare_title`` 要求够多假名, 不比它们); 证据比 ``titles_identical`` 弱, 只在别的维度已经一致时作旁证."""
    short, long_ = sorted((_plain_title_key(a), _plain_title_key(b)), key=len)
    if len(short) < TITLE_CONTAINMENT_MIN_CHARS or not long_.startswith(short):
        return False
    rest = long_[len(short) :]
    return not (rest[:1].isdigit() and short[-1].isdigit())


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
    if a.product and b.product and a.product != b.product:
        return False
    # (fork) 同组站各自的片也要核对: 两边的值已硬冲突 (日期差半年以上等, 判为不同片) 时, 选错片的站 (存档里的另一年旧页、没有商品编号可比) 不借同组进主群 (BUG-023).
    return compare_views(a, b).relation is not Relation.DIFFERENT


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


def only_runtime_agrees(a: SiteView, b: SiteView, pair: PairComparison) -> bool:
    """(fork) 同号的另一部片: 只有片长碰巧一致, 片商明显不同, 发行日期差出 ``DATE_AGREE_DAYS`` 以上, 两边都是日文标题而对不上.

    标题这一项的常规比对要求假名够多 (``KANA_MIN_RATIO``), 汉字为主的片名比不出, 这样的两部片一直被留着; 这里只要两边都带假名就比."""
    if pair.agree != (Dimension.RUNTIME,) or not pair.maker_conflict or not (a.dates and b.dates):
        return False
    if min(abs((x - y).days) for x in a.dates for y in b.dates) <= DATE_AGREE_DAYS:
        return False
    if not (_kana_count(a.title_text or "") and _kana_count(b.title_text or "")) or titles_identical(a, b):
        return False
    x, y = _bigrams(_title_key(a)), _bigrams(_title_key(b))
    return bool(x and y) and 2 * len(x & y) / (len(x) + len(y)) < TITLE_CONFLICT_DICE


_PREFIX_MAKERS: ContextVar[frozenset[str]] = ContextVar("identity_prefix_makers", default=frozenset())


@contextmanager
def prefix_maker_scope(keys: frozenset[str]) -> Generator[None]:
    """(fork) 块内的身份裁决知道「库里同一番号前缀的别的片」一致属于哪个片商 / 厂牌 (``match_key``); 空 = 不知道."""
    token = _PREFIX_MAKERS.set(keys)
    try:
        yield
    finally:
        _PREFIX_MAKERS.reset(token)


def _prefix_maker_winner(a: SiteView, b: SiteView) -> tuple[SiteView, SiteView] | None:
    """(fork) 两个站组数打平的同号两部片: 正好一边的片商 / 厂牌是同前缀别的片一致的那家时, 返回 (胜, 负)."""
    keys = _PREFIX_MAKERS.get()
    if not keys or not only_runtime_agrees(a, b, compare_views(a, b)):
        return None
    hit_a, hit_b = (bool(keys & {match_key(n) for n in (v.studio_text, v.publisher_text) if n}) for v in (a, b))
    if hit_a == hit_b:
        return None
    return (a, b) if hit_a else (b, a)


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
    pair = PairComparison(a.site, b.site, tuple(agree), tuple(conflict), maker_conflict)
    if only_runtime_agrees(a, b, pair):  # (fork)
        extra = [d for d in (Dimension.TITLE, Dimension.MAKER) if d not in conflict]
        pair = dataclasses.replace(pair, conflict=(*conflict, *extra))
    return pair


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
    """身份没定死、但不能供值的站 (用户文件的证据定不下来时与它判为不同片的站, 与主群没有任何正面一致的非权威站 ``no_positive_match``):
    不排除 (快照留着), 但不给任何影片字段供值, 也不进共演补充; 记身份待审. 权威站之间分歧按时长 / 独立站点组多数定下的输家是确定排除
    (``_resolve_authority_conflict``), 不在这里."""
    witness: WitnessReport | None = None
    """用户文件证据参与判定的记录 (没有证据或没有对立站时也带着, ``decision`` 为 ``none``)."""
    demoted: dict[str, SiteExclusion] = field(default_factory=dict)
    """同作品、不同商品的站 (片长与文件差很远, 其余维度对得上或比不出): 不排除, 但商品字段不取它 (除非别的站都没有值)."""
    duration: dict[str, DurationRelation] = field(default_factory=dict)
    """每个站的片长与文件时长的关系 (文件时长未知时为空)."""
    reissue: dict[str, SiteExclusion] = field(default_factory=dict)
    """再贩页: 与主群只差日期 / 片商、片长一致的站 (同片、不同发行). 留在主群里 (演员 / 简介 / 评分 / 链接 / 外部编号照用), 由引擎标成再版
    (``EditionKind.REISSUE``), 发售日等商品级字段让位."""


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


def _wrong_group_exclusions(
    pool: Iterable[SiteView], main_views: Sequence[SiteView], wrong_views: Sequence[SiteView]
) -> dict[str, SiteExclusion]:
    """没有发行日期的聚合站, 日期这一项比不了, 与主群只剩 1 项冲突 (判不到「不同片」) 时, 看它站在哪一边: 与已排除的错片组里某个站判为
    同一片、与主群里没有一个站判为同一片、且与主群至少有一项冲突 => 它是错片组的一员, 同样排除 (``basis = wrong_group``).
    有日期的站不在此列 (日期冲突本来就进了 ``_candidate`` 的判断); 权威站永不在这里排除."""
    out: dict[str, SiteExclusion] = {}
    if not wrong_views or not main_views:
        return out
    for v in pool:
        if v.dates or v.site in AUTHORITATIVE_SITES:
            continue
        if not any(compare_views(w, v).relation is Relation.SAME for w in wrong_views):
            continue
        pairs = [(m, compare_views(m, v)) for m in main_views]
        if any(p.relation is Relation.SAME for _, p in pairs):
            continue
        conflicting = [(m, p) for m, p in pairs if p.conflict]
        if not conflicting:
            continue
        cand = _build(v, main_views, pairs, conflicting, needs_review=False)
        cand.basis = WRONG_GROUP_BASIS
        out[v.site] = cand
    return out


def _as_dispute(exclusion: SiteExclusion) -> SiteExclusion:
    exclusion.needs_review = True
    return exclusion


def _anchors_clearly_closer(fd: FileDuration | None, anchors: Sequence[SiteView], other: SiteView) -> bool:
    """锚站里与文件最接近的片长, 比 ``other`` 的片长明显更接近文件 (口径同 ``crawlers.same_number.clearly_closer``: 差不超过 3 分钟, 对方至少差 5 分钟且 2 倍)."""
    if fd is None or other.runtime is None:
        return False
    runtimes = [a.runtime for a in anchors if a.runtime and a.runtime > 0]
    if not runtimes:
        return False
    best = min(runtimes, key=lambda r: abs(r * 60 - fd.seconds))
    return clearly_closer(fd, best, [other.runtime])


def _tie_by_duration(
    tied: Sequence[Sequence[str]],
    by_site: Mapping[str, SiteView],
    proven: Collection[str],
    fd: FileDuration | None,
) -> Sequence[str] | None:
    """(fork) 没有权威站、站数打平的几个群里, 片长与文件吻合的是哪一群 (用户: 同号的几部片按文件片长挑, 容差内最接近的优先); 分不出为 ``None``.

    口径同 ``crawlers.same_number`` 挑片: 胜出的群有站落在容差内; 其余每一群都有片长可比, 与文件的差都不少于 5 分钟且至少是胜者的 2 倍;
    别的群也有落在容差内的, 胜者自己要差不超过 3 分钟. 其余群里有用户放行过的站 (在 ``proven`` 里、片长却对不上文件) 时不定: 用户本人的判断优先."""
    if fd is None:
        return None
    seconds = fd.seconds

    def gaps(group: Sequence[str]) -> list[float]:
        return [abs(r * 60 - seconds) / 60 for s in group if (r := by_site[s].runtime) and r > 0]

    def matched(group: Sequence[str]) -> bool:
        return any(duration_relation(fd, by_site[s].runtime) is DurationRelation.MATCH for s in group)

    measured = [(min(g), group) for group in tied if (g := gaps(group))]
    if len(measured) != len(tied):
        return None
    best, winner = min(measured, key=lambda item: item[0])
    rivals = [(gap, group) for gap, group in measured if group is not winner]
    if not matched(winner) or any(gap < max(RUNNER_UP_MIN_MINUTES, RUNNER_UP_RATIO * best) for gap, _ in rivals):
        return None
    if best > CLOSEST_MAX_MINUTES and any(matched(group) for _, group in rivals):
        return None
    if any(
        s in proven and duration_relation(fd, by_site[s].runtime) is not DurationRelation.MATCH
        for _, group in rivals
        for s in group
    ):
        return None
    return winner


def _kin(views: Sequence[SiteView], anchor: SiteView, rival: SiteView | None) -> list[SiteView]:
    """``anchor`` 与它的同源站 (``same_family``: dmm 与 r18dev 同一商品编号、没有硬冲突, 是同一份数据); 与 ``rival`` 判为同一片的同源站不算
    (它站在对手那边)."""
    return [
        v
        for v in views
        if v is anchor
        or (
            v is not rival
            and same_family(anchor, v)
            and (rival is None or compare_views(rival, v).relation is not Relation.SAME)
        )
    ]


def _support_groups(views: Sequence[SiteView], anchor: SiteView, rival: SiteView | None = None) -> int:
    """与 ``anchor`` 判为同一片的独立站点组数 (含它自己; 口径同 ``same_number_consensus``: dmm 与 r18dev 同组只算一票).

    同源的站是同一份数据 (``_kin``), 支持其中一个的站也算支持另一个: r18dev 的日期写成了另一种发行日、与 javbus 比出 UNSURE 时, javbus 仍通过
    同源的 dmm 支持它 (否则同源的两站各自计票, 结果随哪一站的日期写法而变). ``rival`` 是冲突的另一方: 它与它这边的同源站不算 ``anchor`` 的支持."""
    kin = _kin(views, anchor, rival)
    barred = {id(v) for v in _kin(views, rival, anchor)} if rival is not None else set()
    return len(
        {
            site_group(v.site)
            for v in views
            if id(v) not in barred and any(v is k or compare_views(k, v).relation is Relation.SAME for k in kin)
        }
    )


PREFIX_MAKER_BASIS = "prefix_maker"
"""(fork) 独立站点组打平时按同番号前缀别的片的片商定 (``_prefix_maker_winner``)."""

REISSUE_BASIS = "reissue"
"""再贩页 (同片、不同发行, ``reissue_of``) 的处置依据."""

WRONG_GROUP_BASIS = "wrong_group"
"""没有日期的站与已排除的错片组一致、与主群冲突而被排除 (``_wrong_group_exclusions``)."""

MIN_MAJORITY_GROUPS = 2
"""没有已确认的站时, 权威站冲突按独立站点组多数裁决, 胜出的一边至少要有这么多独立站点组 (一家对一家不裁决)."""


def _group_majority_losers(
    views: Sequence[SiteView], by_site: Mapping[str, SiteView], conflicts: Mapping[tuple[str, str], PairComparison]
) -> dict[str, tuple[SiteView, str]]:
    """没有已确认的站时, 每对冲突的权威站按「与它判同片的独立站点组数」比: 严格多且至少 ``MIN_MAJORITY_GROUPS`` 组的一边胜出, 另一边输.
    任何一对分不出, 或同一个站既赢了一对又输了另一对时返回空 (整批仍只记存疑)."""
    lost: dict[str, tuple[SiteView, str]] = {}
    winners: set[str] = set()
    for sa, sb in conflicts:
        a, b = by_site[sa], by_site[sb]
        ca, cb = _support_groups(views, a, b), _support_groups(views, b, a)
        if ca == cb and (by_prefix := _prefix_maker_winner(a, b)) is not None:  # (fork)
            winner, loser = by_prefix
            basis = PREFIX_MAKER_BASIS
        elif ca == cb or max(ca, cb) < MIN_MAJORITY_GROUPS:
            return {}
        else:
            winner, loser = (a, b) if ca > cb else (b, a)
            basis = "group_majority"
        winners.add(winner.site)
        lost.setdefault(loser.site, (winner, basis))
    if winners & set(lost):
        return {}
    return lost


def _is_reissue_page(
    view: SiteView, views: Sequence[SiteView], conflicts: Mapping[tuple[str, str], PairComparison]
) -> bool:
    """输掉的权威站其实是再贩页: 与它冲突的每一站都只差日期 (连带片商) -> 同一部片的另一次发行 (见 ``reissue_of``)."""
    by_site = {v.site: v for v in views}
    rivals = [by_site[o] for pair in conflicts for o in pair if view.site in pair and o != view.site]
    return reissue_of(view, rivals)


def reissue_of(view: SiteView, rivals: Sequence[SiteView]) -> bool:
    """``view`` 是 ``rivals`` (与它判为不同片的权威站) 那部片的再贩页: 同一部片、另一次发行. 要求 (不看谁的日期更晚, 再贩页的日期也可能更早):

    - 与每个对手的冲突只有日期 (连带片商: 再贩常换发行商), 片长相差不超过 ``POSITIVE_RUNTIME_MINUTES`` 分钟 (容差内的 10 分钟、10% 不够:
      同号复用的另一部片片长也常落在容差里, 如 120 分对 129 分);
    - 番号前缀一致: 站点登记的番号开头数字段与某个对手相同 (459TEN-019 对 TEN-019 是另一部片);
    - 至少一个对手与它有正面的身份印证: 标题相同 (``titles_identical``) 或演员一致. 只差日期 / 片商、标题演员缺值的不算 (那只是没有冲突).
    """
    if not rivals:
        return False
    for rival in rivals:
        p = compare_views(rival, view)
        if Dimension.DATE not in p.conflict or not set(p.conflict) <= {Dimension.DATE, Dimension.MAKER}:
            return False
        if (
            rival.runtime is None
            or view.runtime is None
            or abs(rival.runtime - view.runtime) > POSITIVE_RUNTIME_MINUTES
        ):
            return False
    if all(rival.number_lead != view.number_lead for rival in rivals):
        return False
    return any(
        titles_identical(rival, view) or Dimension.ACTORS in compare_views(rival, view).agree for rival in rivals
    )


def reissue_page_of_main(view: SiteView, main_views: Sequence[SiteView]) -> bool:
    """(fork, Q316) 单个非权威站是不是主群那部片的再贩页: 与聚合时的口径完全相同 (``_candidate`` 判出「不同片」、再过 ``_reissue_pages``).
    兜底身份核对 (``rescue.judge_rescue``) 用它, 与离线重算对同一份快照得出同一结论."""
    anchors = {m.site for m in main_views if m.site in AUTHORITATIVE_SITES}
    cand = _candidate(view, main_views, anchors) if anchors else None
    return cand is not None and bool(_reissue_pages({view.site: cand}, {view.site: view}, main_views))


def _reissue_pages(
    cands: Mapping[str, SiteExclusion], by_site: Mapping[str, SiteView], main_views: Sequence[SiteView]
) -> dict[str, SiteExclusion]:
    """将被排除的非权威站里, 其实是再贩页的 (``reissue_of``: 与判它为不同片的每个主群站都只差日期 / 片商, 片长一致、番号前缀一致、标题或演员
    正面一致, 且判它为不同片的站里至少有一个权威站): 同一部片的另一次发行, 与输掉的权威再贩页同一口径, 不排除, 降级为不供发售日 / 配信日
    (演员 / 简介 / 评分 / 网址 / 外部编号照用). 返回这些站 (依据记 ``reissue``)."""
    out: dict[str, SiteExclusion] = {}
    for site, cand in cands.items():
        view = by_site.get(site)
        if view is None or site in AUTHORITATIVE_SITES:
            continue
        rivals = [m for m in main_views if compare_views(m, view).relation is Relation.DIFFERENT]
        if not any(m.site in AUTHORITATIVE_SITES for m in rivals) or not reissue_of(view, rivals):
            continue
        cand.basis = REISSUE_BASIS
        out[site] = cand
    return out


def _resolve_authority_conflict(
    views: Sequence[SiteView],
    auth: Sequence[SiteView],
    conflicts: Mapping[tuple[str, str], PairComparison],
    proven: Collection[str],
    file_duration: FileDuration | None,
) -> dict[str, SiteExclusion]:
    """权威站之间有判为不同片的对时, 谁该被排除 (与站点排列顺序无关); 分不出对错时返回空.

    - 与任一已确认权威站 (``proven``: 片长与文件吻合 / 放行) 判为不同片的**未确认**权威站排除 (``confirmed_anchor``);
      已确认的权威站彼此不冲突时不要求它们同一站点组 (dmm 与 mgstage 是两组数据, 一起作锚).
    - 两个已确认权威站互相冲突: 先看片长谁明显更接近文件 (``duration_closer``, 口径同 ``_anchors_clearly_closer``), 分不出看
      与它判同片的独立站点组数, 严格多的一边胜出 (``group_majority``); 仍打平两边都分不出.
    - 都没有已确认的站 (没有文件时长 / 时长对不上任何一边) 时只按独立站点组多数裁决: 冲突两边与它判同片的独立站点组数,
      严格多的一边至少 2 组才胜出 (``group_majority``; 例: 官方一家对其余全部独立组); 打平、没有一边够 2 组, 或同一个站既赢又输
      (各对的裁决互相矛盾) 都不裁决, 只记存疑.
    """
    by_site = {v.site: v for v in auth}
    losers: dict[str, SiteExclusion] = {}
    unresolved: set[str] = set()
    confirmed = {s for s in by_site if s in proven}

    def verdict(a: SiteView, b: SiteView) -> tuple[SiteView, str] | None:
        """两个已确认且冲突的站谁赢; 分不出为 ``None``."""
        for x, y in ((a, b), (b, a)):
            if _anchors_clearly_closer(file_duration, [x], y):
                return x, "duration_closer"
        ca, cb = _support_groups(views, a, b), _support_groups(views, b, a)
        if ca != cb:
            return (a, "group_majority") if ca > cb else (b, "group_majority")
        return None

    lost: dict[str, tuple[SiteView, str]] = {}
    for sa, sb in conflicts:
        if sa in confirmed and sb in confirmed:
            result = verdict(by_site[sa], by_site[sb])
            if result is None:
                unresolved.update((sa, sb))
            else:
                winner, basis = result
                loser = sb if winner.site == sa else sa
                lost.setdefault(loser, (winner, basis))
    survivors = confirmed - set(lost) - unresolved
    for sa, sb in conflicts:
        for a, b in ((sa, sb), (sb, sa)):
            if a in survivors and b not in confirmed and b not in lost:
                lost.setdefault(b, (by_site[a], "confirmed_anchor"))
    if unresolved:
        # 已确认的站之间分不出对错时, 不按任何一边排除, 整批存疑 (连同被它们牵连的未确认站).
        return {}
    if not confirmed:
        lost = _group_majority_losers(views, by_site, conflicts)
    if not lost:
        # 没有已确认的站可作依据 (或冲突只在未确认的站之间): 不排除, 冲突里的站都记存疑.
        return {}
    for site, (winner, basis) in lost.items():
        v = by_site[site]
        rivals = [by_site[o] for pair in conflicts for o in pair if site in pair and o != site]
        pairs = [(m, compare_views(m, v)) for m in rivals]
        different = [(m, p) for m, p in pairs if p.relation is Relation.DIFFERENT]
        ex = _build(v, rivals, pairs, different, needs_review=False)
        ex.basis = basis
        losers[site] = ex
    return losers


def _judge_plain(
    views: Sequence[SiteView],
    first_site: str | None = None,
    proven: Collection[str] = (),
    file_duration: FileDuration | None = None,
) -> Judgement:
    """对一批站做完整核对 (站与站之间, 不看用户文件).

    - 有权威来源: 权威之间彼此一致 (或比不出) 时它们 (加上与之同一片的聚合站) 为主群, 与权威判为不同片的聚合站
      确定排除; 权威之间判为不同片时按 ``_resolve_authority_conflict`` 裁决 (与站点排列顺序无关: 已确认锚、片长明显更接近文件、
      独立站点组多数), 输家确定排除 (其中的再贩页并入主群, 记 ``reissue``); 裁决不了就不排除任何站, 只记存疑.
    - ``proven``: 已确认的站 (时长与文件吻合的站, 或放行记录仍有效的站): 其中的权威站直接算已确认锚, 不走单锚的扎堆保险
      (扎堆的站自己也在 ``proven`` 里时, 时长分不出谁对, 保险照旧).
    - 没有权威来源: 多数群严格大于其它群、且不会排掉受保护的站 (``first_site``, 见 ``protected_first_site``; 默认
      ``views`` 的第一个; ``NO_PROTECTED_SITE`` 表示没有) 才排除少数站; 平票或会排掉受保护的站时不排除, 只记存疑.
      (fork) 平票而只有一边的片长与文件吻合时, 吻合的一边胜出 (``_tie_by_duration``), 其余判为不同片的站排除.
    """
    if not views:
        return Judgement(main=(), excluded={})
    order = {v.site: i for i, v in enumerate(views)}
    first = first_site if first_site is not None else views[0].site
    auth = [v for v in views if v.site in AUTHORITATIVE_SITES]

    if auth:
        proven_set = set(proven)
        conflicts = {
            (a.site, b.site): compare_views(a, b)
            for i, a in enumerate(auth)
            for b in auth[i + 1 :]
            if compare_views(a, b).relation is Relation.DIFFERENT
        }
        if conflicts:
            # 权威站之间判为不同片: 结果只看站与站的关系和文件时长, 与站点排列顺序无关 (见 ``_resolve_authority_conflict``).
            losers = _resolve_authority_conflict(views, auth, conflicts, proven_set, file_duration)
            if losers:
                by_view = {v.site: v for v in views}
                reissue = {s_: e for s_, e in losers.items() if _is_reissue_page(by_view[s_], views, conflicts)}
                losers = {s_: e for s_, e in losers.items() if s_ not in reissue}
                rest = [v for v in views if v.site not in losers and v.site not in reissue]
                inner = _judge_plain(rest, first_site, proven, file_duration)
                if reissue and not inner.main:
                    # 其余站没定下主群: 再贩页没有可归附的主群, 照输家排除 (否则它既不在主群、也没有任何处置, 成了照常供值的站).
                    losers.update(reissue)
                    reissue = {}
                inner.excluded = {**inner.excluded, **losers}
                if reissue:
                    inner.main = tuple(sorted({*inner.main, *reissue}, key=lambda s_: order[s_]))
                    inner.reissue = {**inner.reissue, **reissue}
                # 输掉的权威站就是错片组: 没有日期的站与它们一致、与主群冲突时同样排除
                taken = {*inner.main, *inner.excluded, *inner.disputed, *inner.deferred}
                inner.excluded.update(
                    _wrong_group_exclusions(
                        (v for v in rest if v.site not in taken),
                        [by_view[s] for s in inner.main if s in by_view],
                        [by_view[s] for s in losers],
                    )
                )
                return inner
            # 分不出对错: 整批不定 (main 为空), 与旧版一样只给排在后面的站记存疑 (取值不受排列影响, 只是标记落在哪一站).
            disputed = {}
            for i, v in enumerate(auth):
                pairs = [(m, compare_views(m, v)) for m in auth[:i]]
                different = [(m, p) for m, p in pairs if p.relation is Relation.DIFFERENT]
                if different:
                    disputed[v.site] = _build(v, auth[:i], pairs, different, needs_review=True)
            return Judgement(main=(), excluded={}, disputed=disputed, settled=False)
        disputed = {}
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
        # 聚合站的再贩页 (javdb 的【期間限定販売】页): 与权威锚只差日期 / 片商, 同片不同发行, 与输掉的权威再贩页同一口径并入主群 (不供日期)
        reissued = _reissue_pages(excluded, by_site, main_views)
        for site in reissued:
            excluded.pop(site)
        disputed = {}
        # 没印证、也没被排除的权威站降级并记存疑 (身份待审): 不供商品字段与图片 (别的站都没有时才兜底).
        # 非权威的聚合站不动 (它们比不出时很常见, 降级会让缓存模式反复重抓).
        demoted: dict[str, SiteExclusion] = {}
        for v in views:
            if v.site in main_sites or v.site in excluded or v.site in reissued or v.site not in AUTHORITATIVE_SITES:
                continue
            pairs = [(m, compare_views(m, v)) for m in main_views]
            weak = _build(v, main_views, pairs, [], needs_review=True)
            weak.basis = "unverified"
            demoted[v.site] = weak
            disputed[v.site] = dataclasses.replace(weak)
        # (fork, A1) 与主群冲突够判不同片、却被日期 / 片长 / 标题的一致封顶的聚合站: 不排除, 记存疑 (身份待审), 不影响主群已定.
        capped = _capped_disputes(
            [
                v
                for v in views
                if v.site not in excluded and v.site not in reissued and v.site not in AUTHORITATIVE_SITES
            ],
            main_views,
        )
        excluded.update(
            _wrong_group_exclusions(
                (
                    v
                    for v in views
                    if v.site not in main_sites
                    and v.site not in excluded
                    and v.site not in reissued
                    and v.site not in disputed
                    and v.site not in capped
                ),
                main_views,
                [by_site[s] for s in excluded],
            )
        )
        deferred: dict[str, SiteExclusion] = {}
        if single_anchor:
            # 只有一组权威站作锚、而将被排除的聚合站有 >=2 个且彼此同一片: 更可能是锚自己认错了, 不排除, 只记存疑.
            # 例外: 锚全是已确认的 (时长吻合 / 放行), 而扎堆的站自己没有被确认时, 是扎堆的站错了, 照排.
            anchors_proven = bool(anchors) and anchors <= proven_set
            for site in _same_film_clusters(excluded, by_site):
                if anchors_proven and site not in proven_set:
                    continue
                if _anchors_clearly_closer(file_duration, [by_site[a] for a in anchors], by_site[site]):
                    continue  # (fork) 片长都落在容差里分不出谁对时, 锚的片长明显更接近文件: 扎堆的站是另一部片, 照排 (BUG-023: 2008 年旧片 115~120 分对 130 分文件)
                deferred[site] = dataclasses.replace(excluded.pop(site))
                disputed[site] = _as_dispute(dataclasses.replace(deferred[site]))
        return Judgement(
            main=tuple(sorted({*(m.site for m in main_views), *reissued}, key=lambda s_: order[s_])),
            excluded=excluded,
            disputed={**capped, **disputed},
            settled=not disputed,
            deferred=deferred,
            demoted=demoted,
            reissue=reissued,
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
    # (fork) 平票时由片长与文件吻合的一群胜出 (27ID-009: 一站对一站, 文件 143.6 分, 一边 144 分一边 120 分); 受保护的站也不例外, 与
    # ``duration_screen`` 同理: 文件片长是用户文件自己的证据, 站点在路由里排得靠前不是.
    by_duration = (
        None
        if strict
        else _tie_by_duration([g for g in ranked if len(g) == len(ranked[0])], by_site, proven, file_duration)
    )
    if by_duration is not None:
        main_sites_list = list(by_duration)
    main_views = [by_site[s] for s in main_sites_list]
    candidates: dict[str, SiteExclusion] = {}
    for v in views:
        if v.site in main_sites_list:
            continue
        cand = _candidate(v, main_views)
        if cand is not None:
            candidates[v.site] = cand
    if by_duration is not None:
        for cand in candidates.values():
            cand.basis = "file_duration"
        return Judgement(main=tuple(main_sites_list), excluded=candidates)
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
WITNESS_BASIS = "file_witness"
"""(旧记录) 以前用旧 NFO 当证人判出来的排除 / 搁置的依据名: 离线重判时视为作废. 现在不再产生."""
USER_WITNESS_BASIS = "user_witness"
"""用户手改锁定的字段判出的排除的依据名 (用户本人的判断, 不作废). 它和 ``WITNESS_BASIS`` 都是 ``SiteExclusion.basis`` / ``_identity.basis``
的取值; 旧版本里证人包含旧 NFO, 离线重判时那类旧标记作废."""


def is_nfo_witness_mark(mark: Mapping[str, Any]) -> bool:
    """(旧记录) 用旧 NFO 当证人判出来的排除 / 搁置标记 (离线重判时作废): ``basis`` 是 ``file_witness``; 12-15 那批标记还没写 ``basis``,
    冲突对象只有 ``file_witness`` 的同样算. 与别的站一起判的 (冲突对象里还有站) 不算: 去掉旧 NFO 后站与站之间的冲突仍在.
    (fork) 旧 NFO 窄化打的 (``NARROWED_REASON``: 按旧 NFO 挑站后丢掉其余的) 同样算."""
    if mark.get("basis") == WITNESS_BASIS or mark.get("reason") == NARROWED_REASON:
        return True
    conflicts = mark.get("conflicts_with")
    return (
        not mark.get("basis")
        and isinstance(conflicts, list)
        and bool(conflicts)
        and all(item == WITNESS_SITE for item in conflicts)
    )


def is_legacy_mark(mark: object) -> bool:
    """(fork) 没有 ``reason`` 的旧格式排除 / 搁置标记 (12-15、12-16 旧规则打的, 没记依据): 离线重判时按现行规则重新判一次.
    兜底站的这种标记也不拿它挡回重判; 主站的照旧挡 (``ScrapeHandler._rejudge_conflict``). 用户手改锁判出的 (``user_witness``) 不算."""
    return (
        isinstance(mark, Mapping)
        and mark.get("state") in ("excluded", "held")
        and "reason" not in mark
        and mark.get("basis") != USER_WITNESS_BASIS
    )


def is_nfo_tainted_mark(mark: Mapping[str, Any]) -> bool:
    """(fork) 结论里掺了旧 NFO 当证人的排除 / 搁置标记: ``is_nfo_witness_mark`` (只靠旧 NFO 判的), 或没写 ``basis``、冲突对象里除了别的站还有
    ``file_witness`` 的 (12-15 那批 "旧 NFO 加别的站" 一起判的, 如 27ID-009 的 javdb). 用户 12-19 定旧 NFO 不参与身份判断, 这样的标记离线时都重新核对,
    采用时改写掉旧 NFO 这个依据. 但只有前一种整条作废; 后一种站与站之间的冲突仍在 (``without_nfo_witness`` 去掉旧 NFO 后剩下的那些站),
    重判后身份字段改取自这个站时照旧算冲突 (``ScrapeHandler._rejudge_conflict``). 用户手改锁判出的 (``user_witness``) 不算."""
    if is_nfo_witness_mark(mark):
        return True
    conflicts = mark.get("conflicts_with")
    return not mark.get("basis") and isinstance(conflicts, list) and WITNESS_SITE in conflicts


def without_nfo_witness(mark: Mapping[str, Any]) -> dict[str, Any]:
    """(fork) 标记去掉旧 NFO 这个依据 (冲突对象、主群、逐站比对里的 ``file_witness``), 其余照旧; 返回新的标记."""
    out = dict(mark)
    for name in ("conflicts_with", "main_sites"):
        if isinstance(out.get(name), list):
            out[name] = [site for site in out[name] if site != WITNESS_SITE]
    if isinstance(out.get("comparisons"), Mapping):
        out["comparisons"] = {site: pair for site, pair in out["comparisons"].items() if site != WITNESS_SITE}
    return out


class WitnessStrength(StrEnum):
    USER = "user"
    """用户本人的判断: 手改锁."""
    FILE = "file"
    """文件实际时长 (``duration_screen``)."""
    NFO = "nfo"
    """(fork, A1) 已弃用: 旧 NFO 不再是证据, 只为读得懂旧记录而留."""


class WitnessDecision(StrEnum):
    NONE = "none"
    """没有对立站 (或没有可比的证据): 照站与站之间的现行规则."""
    DISCREDITED = "discredited"
    """(已弃用, 只为读旧记录) 旧 NFO 失信 (文件时长吻合对立方而不吻合旧 NFO, 或对立方的站点组数更多): 照现行规则."""
    USER = "user"
    """用户本人定的: 对立站全部排除, 权威站也不例外."""
    FILE = "file"
    """(已弃用, 只为读旧记录) 文件时长印证旧 NFO: 对立站排除, 不留待审."""
    VOTE = "vote"
    """(已弃用, 只为读旧记录) 旧 NFO 加上至少两个独立站点组 (且多于对立方) 支持: 按多数认定, 对立站排除, 不留待审 (用户 2026-12-16 第六批: 网上多数本来就站在旧 NFO 一边,
    不需要人再确认; 原先这里留一条 ``witness_override`` 身份待审). 对立站的排除写在站级排除清单里, 用户能在审核页改判."""
    DURATION = "duration"
    """文件时长与某些站差很远、与其余站吻合, 且与吻合的站判为不同片: 对立站排除, 不留待审."""
    HELD = "held"
    """(已弃用, 只为读旧记录; 旧 NFO 不再当一方, 不会再产生) 定不下: 不排除, 对立站 held (不供值), 记身份待审 ``witness_conflict``."""
    UNMATCHED = "unmatched"
    """(fork, Q591) 用户手改的值与所有来源都对不上 (没有一个支持方): 定不下是哪部片 (用户也可能只是纠正了几个字段), 一个站也不排除,
    对立站记存疑、出身份待审, 取值照旧."""


OVERRIDE_DECISIONS = frozenset(
    {WitnessDecision.USER, WitnessDecision.FILE, WitnessDecision.VOTE, WitnessDecision.DURATION}
)
"""用户文件胜出、对立站被排除的判定."""


@dataclass(frozen=True)
class FileWitness:
    """用户文件的证据, 由处理器从库里构建 (不依赖载荷带不带文件): 用户手改锁定的字段、放行记录、文件实际时长.

    (fork, A1) 旧 NFO (刮削前就在的、旧软件写的) 不是可信来源 (用户 2026-12-19), 不进证据: 不参与「是不是同一部」、不排除 / 搁置网上的站、
    不否定文件片长的判断."""

    view: SiteView | None = None
    """只由用户手改锁成立的字段组成的比对视图 (强度 USER); None 表示用户没有手改过身份字段."""
    released: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    """放行过的站 (站名 → 放行时这个站的比对维度 ``view_dims``): 用户选了「是网上那部」或站与站之间核对确认过同一部.
    这次取到的内容与放行时的维度比 (``compare_views``) 判为同一部、或比不出且没有冲突维时放行仍有效; 有冲突维 (站点换了片)
    时失效, 这个站照常比对 (见 ``released_status``)."""
    user_note: str = ""
    file_duration: FileDuration | None = None
    """文件 (多段取合计) 的实际时长与容差."""


def view_dims(view: SiteView) -> dict[str, Any]:
    """一个站内容的比对维度 (日期、片长、演员比对键与原名、标题核与全文): 放行记录存它, 之后用 ``compare_views`` 判内容有没有换成别的片."""
    return {
        "dates": sorted(d.isoformat() for d in view.dates),
        "physical_dates": sorted(d.isoformat() for d in view.physical_dates),
        "digital_dates": sorted(d.isoformat() for d in view.digital_dates),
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
        physical_dates=tuple(date.fromisoformat(d) for d in dims.get("physical_dates", ())),
        digital_dates=tuple(date.fromisoformat(d) for d in dims.get("digital_dates", ())),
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
    """(已弃用, 只为读旧记录) 旧 NFO 描述的是另一部同号片."""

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


@dataclass
class _WitnessPlan:
    report: WitnessReport
    sup: list[SiteView]
    opp: list[SiteView]
    pairs: dict[str, PairComparison]


def decision_basis(witness: FileWitness, decision: WitnessDecision | None) -> SiteView | None:
    """某个判定所依据的比对视图 (只有用户本人定的字段)."""
    return witness.view


def witness_relation(witness: FileWitness, view: SiteView, decision: WitnessDecision | None = None) -> Relation:
    """一个站与用户本人定的字段的关系 (第二段新站用)."""
    basis = decision_basis(witness, decision)
    return Relation.UNSURE if basis is None else compare_views(basis, view).relation


def _plan_witness(
    views: Sequence[SiteView], witness: FileWitness, already_excluded: Collection[str] = ()
) -> _WitnessPlan:
    """(fork, A1) 用户本人定的字段 (手改锁) 怎样处置这批站. 调用方保证 ``witness.view`` 非空.

    旧 NFO 不是可信来源 (用户 2026-12-19), 不参与「是不是同一部」: 这里只剩用户本人的判断 (强度 ``USER``): 与它判为不同片的站排除,
    权威站也不例外; 没有对立站时 ``NONE``. 以前的 ``FILE`` / ``VOTE`` / ``HELD`` / ``DISCREDITED`` 档 (旧 NFO 当一方投票、搁置) 已删.
    文件时长对站的排除在 ``duration_screen``.

    ``already_excluded`` 是站与站之间的核对本来就会排除的站: 它们即使与用户定的值判为不同片也不算「对立」.
    """
    w = witness.view
    assert w is not None
    fd = witness.file_duration
    pairs = {v.site: compare_views(w, v) for v in views}
    # 放行过的站 (库里记着「判为同一部」且内容指纹没变): 不算对立方、不被证据排除; 别的站 (没记过的、内容变了的新站) 照常比对.
    released = released_sites(views, witness)
    sup = [v for v in views if pairs[v.site].relation is Relation.SAME and v.site not in released]

    # 对立方: 与用户定的值判为不同片; 另加一条文件时长判据: 站点片长与文件相差很远, 又在别的维度与用户定的值冲突.
    def is_opposing(v: SiteView) -> bool:
        if v.site in already_excluded or v.site in released:
            return False
        if pairs[v.site].relation is Relation.DIFFERENT:
            return True
        return (
            fd is not None
            and fd.far_from(v.runtime) is True
            and any(d is not Dimension.RUNTIME for d in pairs[v.site].conflict)
        )

    opp = [v for v in views if is_opposing(v)]
    if not opp:
        return _WitnessPlan(
            WitnessReport(WitnessDecision.NONE, WitnessStrength.USER, [v.site for v in sup], [], ""), sup, opp, pairs
        )
    gone = {v.site for v in opp}
    usup = [v for v in sup if v.site not in gone]
    note = witness.user_note or "用户手动改过并锁定了身份字段"
    return _WitnessPlan(
        WitnessReport(WitnessDecision.USER, WitnessStrength.USER, [v.site for v in usup], [v.site for v in opp], note),
        usup,
        opp,
        pairs,
    )


@dataclass
class DurationScreen:
    """文件时长对一批站的初筛 (``duration_screen``)."""

    relations: dict[str, DurationRelation] = field(default_factory=dict)
    matched: set[str] = field(default_factory=set)
    """片长与文件吻合的站."""
    excluded: dict[str, SiteExclusion] = field(default_factory=dict)
    """差很远、且与吻合组判为不同片的站 (一律按文件片长排除, 旧 NFO 不参与)."""
    demoted: dict[str, SiteExclusion] = field(default_factory=dict)
    """差很远、但与吻合组判为同一部或比不出的站: 同作品、不同商品."""


def duration_screen(views: Sequence[SiteView], witness: FileWitness | None) -> DurationScreen:
    """每个站先过文件时长 (按站判, 不按站点组判).

    - (fork, A1) 吻合组 = 片长与文件吻合的站. 旧 NFO 不是可信来源, 不进吻合组, 也不能关掉排除 (用户 2026-12-19: 「本地的 NFO 不能否定片长的判断」).
      **没有吻合组就一律不动** (文件本身可能是截断 / 特典版, 不能因为谁都对不上就把谁排掉; 「片长不符」待审照常出).
    - 差很远的站与吻合组里每个**站点组**比 ``compare_views``: 至少一组判为不同片、没有组判为同一部 => 排除;
      有组判为同一部、没有组判为不同片 => 降级 (同作品、不同商品); 比不出 => 降级并记存疑. 差一点的站不动 (STARS-414: 片长字段不取它).
    - 用户放行过且内容没变的站 (``FileWitness.released``) 不动.
    - 不对称原则: 时长**对不上**并且别的维度冲突才足以排除; 时长**对得上**只解除怀疑, 不跳过站间核对.
    """
    out = DurationScreen()
    fd = witness.file_duration if witness is not None else None
    if fd is None:
        return out
    out.relations = {v.site: duration_relation(fd, v.runtime) for v in views}
    out.matched = {site for site, rel in out.relations.items() if rel is DurationRelation.MATCH}
    members = [v for v in views if v.site in out.matched]
    if not members:
        return out
    released = released_sites(views, witness) if witness is not None else set()
    for v in views:
        if out.relations[v.site] is not DurationRelation.FAR:
            continue
        if v.site in released:
            continue  # 用户放行过 (「是网上那部」) 且内容没变的站: 用户本人的判断优先, 不按片长排除 / 降级
        pairs = [(m, compare_views(m, v)) for m in members if m.site != v.site]
        groups_diff = {site_group(m.site) for m, p in pairs if p.relation is Relation.DIFFERENT}
        groups_same = {site_group(m.site) for m, p in pairs if p.relation is Relation.SAME}
        if groups_diff and not groups_same:
            cand = _build(
                v, members, pairs, [(m, p) for m, p in pairs if p.relation is Relation.DIFFERENT], needs_review=False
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
    ``basis`` 标 ``user_witness`` (旧记录里的 ``file_witness`` 是旧 NFO 时期的, 重判时作废)."""
    w = decision_basis(witness, decision)
    assert w is not None
    pair = compare_views(w, view)
    cand = _build(view, [w], [(w, pair)], [(w, pair)], needs_review=False)
    cand.main_sites = list(main_sites)
    cand.basis = USER_WITNESS_BASIS
    return cand


def dispute_by_witness(view: SiteView, witness: FileWitness) -> SiteExclusion:
    """(fork, Q591) 与用户定的值对不上、但没有一个来源支持用户那一边: 记存疑 (身份待审), 不排除."""
    cand = exclude_by_witness(view, witness, (), WitnessDecision.USER)
    cand.needs_review = True
    return cand


def witness_excludes_new_sites(
    views: Sequence[SiteView], witness: FileWitness, main_sites: Iterable[str] = ()
) -> dict[str, SiteExclusion]:
    """第一段没有对立站 (证据没出过手) 时, 第二段新站里用户本人的判断 (``USER``) 足以排除的站."""
    if witness.view is None or not views:
        return {}
    plan = _plan_witness(views, witness)
    if plan.report.decision is not WitnessDecision.USER:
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

    - 文件时长先行 (``duration_screen``): 与文件吻合的站算已确认 (``proven``, 权威站可当已确认锚); 差很远且与吻合组判为不同片的站
      直接排除 (``DURATION``, 不进待审, 旧 NFO 不参与); 差很远但同作品的站降级 (``Judgement.demoted``).
    - 用户没有手改过身份字段 / 没有对立站: 照 ``_judge_plain`` (站与站之间), 记录里带着判定.
    - 用户手改的值与某些站判为不同片 (``USER``): 对立站确定排除 (权威站也不例外), 主群是与它同片的站; 与主群比不出结论的站
      再按站与站之间的口径核对.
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
        # 文件时长排掉的站也是错片组: 没有日期的站与它们一致、与主群冲突时同样排除 (站级核对时错片组可能只有这些站)
        by_site = {v.site: v for v in views}
        taken = {*judgement.main, *judgement.excluded, *judgement.disputed, *judgement.held, *judgement.demoted}
        judgement.excluded.update(
            _wrong_group_exclusions(
                (v for v in views if v.site not in taken),
                [by_site[s] for s in judgement.main if s in by_site],
                [by_site[s] for s in screen.excluded],
            )
        )
        if judgement.witness is None or judgement.witness.decision is WitnessDecision.NONE:
            judgement.witness = WitnessReport(
                WitnessDecision.DURATION,
                WitnessStrength.FILE,
                sorted(screen.matched),
                sorted(screen.excluded),
                f"文件时长与 {'、'.join(sorted(screen.matched))} 吻合, 与 {'、'.join(sorted(screen.excluded))} 差很远且判为不同片",
            )
    unconfirmed = _unconfirmed_holds(views, judgement, witness.file_duration if witness is not None else None)
    for site, ex in unconfirmed.items():  # (fork) 与主群另有硬冲突的直接排除, 不挂待审
        (judgement.held if ex.needs_review else judgement.excluded)[site] = ex
    return judgement


NO_POSITIVE_DIMENSION = "no_positive_match"
"""没有任何一个维度正面印证 (``SiteExclusion.dimensions``): 不冲突不等于同一片."""
POSITIVE_RUNTIME_MINUTES = 3
"""片长只在差不超过这么多分钟时才算正面一致 (``RUNTIME_TOLERANCE_*`` 的容差只用来判不冲突)."""
NO_POSITIVE_CONFLICT_BASIS = "no_positive_conflict"
"""(fork) 没有正面一致之外还与主群硬冲突 (见 ``_hard_conflict``): 直接排除 (``SiteExclusion.basis``), 不挂待审."""


def _unrelated_to_all(view: SiteView, mains: Sequence[SiteView]) -> bool:
    """(fork) ``view`` 与主群里每个含假名的标题都完全无关 (至少有一个可比)."""
    ours = _plain_title_key(view)
    if not _kana_count(ours):
        return False
    others = [key for m in mains if _kana_count(key := _plain_title_key(m))]
    if not others or len(ours) < 8 or any(len(key) < 8 for key in others):
        return False
    return all(unrelated_titles(ours, key) for key in others)


def _hard_conflict(
    view: SiteView,
    pairs: Sequence[tuple[SiteView, PairComparison]],
    file_duration: FileDuration | None,
) -> bool:
    """(fork) 主群有两个以上独立站点组、标题完全无关, 且片商不同, 或片长与文件对不上而主群有站对得上."""
    mains = [m for m, _ in pairs]
    if len({site_group(m.site) for m in mains}) < 2 or not _unrelated_to_all(view, mains):
        return False
    if any(p.maker_conflict for _, p in pairs) and not any(_maker_agrees(m, view) for m in mains):
        return True
    return (
        file_duration is not None
        and file_duration.matches(view.runtime) is False
        and any(file_duration.matches(m.runtime) for m in mains)
    )


def _positive_agreement(pair: PairComparison, a: SiteView, b: SiteView) -> bool:
    """两站之间有正面一致的维度: 日期 / 标题 / 演员 / 片商任一一致, 标题完全相同 (``titles_identical``, 不要求假名),
    或片长相差不超过 ``POSITIVE_RUNTIME_MINUTES`` 分钟."""
    if any(dim is not Dimension.RUNTIME for dim in pair.agree) or titles_identical(a, b):
        return True
    return (
        Dimension.RUNTIME in pair.agree
        and a.runtime is not None
        and b.runtime is not None
        and abs(a.runtime - b.runtime) <= POSITIVE_RUNTIME_MINUTES
    )


def _unconfirmed_holds(
    views: Sequence[SiteView], judgement: Judgement, file_duration: FileDuration | None
) -> dict[str, SiteExclusion]:
    """没被排除、也不在主群里的非权威站, 与主群没有任何一个正面一致的维度 (只是没有冲突): 不能当本片的来源 -> held (不供值, 记身份待审).

    已有别的处置 (排除 / 存疑 / 降级 / held) 的站、主群为空时不处理; 判据见 ``no_positive_holds``."""
    by_site = {v.site: v for v in views}
    main_views = [by_site[s] for s in judgement.main if s in by_site]
    taken = {*judgement.main, *judgement.excluded, *judgement.disputed, *judgement.held, *judgement.demoted}
    return no_positive_holds(views, main_views, taken, file_duration)


def no_positive_holds(
    views: Sequence[SiteView],
    main_views: Sequence[SiteView],
    taken: Collection[str],
    file_duration: FileDuration | None,
) -> dict[str, SiteExclusion]:
    """``views`` 里不在 ``taken`` (主群与已有处置的站) 中的非权威站, 与主群 (``main_views``) 每一站都没有正面一致的维度 -> held
    (``basis = no_positive_match``); (fork) 另有硬冲突的 (``_hard_conflict``) 改为排除 (``needs_review`` 为假, ``basis =
    no_positive_conflict``), 调用方按 ``needs_review`` 分开. 第一段 (``judge_sites``) 与第二段新站 (``judge_new_sites``) 同一口径.

    片长与文件时长只差 3 分钟内的站 (文件本身就是正面印证) 不 held; 主群为空时不处理. 权威站另有降级 / 存疑的口径, 不在这里."""
    if not main_views:
        return {}
    main_sites = {m.site for m in main_views}
    out: dict[str, SiteExclusion] = {}
    for v in views:
        if v.site in taken or v.site in main_sites or v.site in AUTHORITATIVE_SITES:
            continue
        if (
            file_duration is not None
            and v.runtime
            and abs(v.runtime * 60 - file_duration.seconds) <= POSITIVE_RUNTIME_MINUTES * 60
        ):
            continue
        pairs = [(m, compare_views(m, v)) for m in main_views]
        if any(_positive_agreement(p, m, v) for m, p in pairs):
            continue
        hard = _hard_conflict(v, pairs, file_duration)  # (fork)
        differ = [(m, p) for m, p in pairs if p.conflict or p.maker_conflict] if hard else []
        ex = _build(v, main_views, pairs, differ, needs_review=not hard)
        ex.dimensions = [NO_POSITIVE_DIMENSION]
        ex.basis = NO_POSITIVE_CONFLICT_BASIS if hard else NO_POSITIVE_DIMENSION
        out[v.site] = ex
    return out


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
    fd = witness.file_duration if witness is not None else None
    if witness is None or witness.view is None:
        return _judge_plain(views, first_site, proven, fd)
    plain = _judge_plain(views, first_site, proven, fd)
    plan = _plan_witness(views, witness, plain.excluded)
    report = plan.report
    if report.decision is WitnessDecision.NONE:
        plain.witness = report
        return plain
    opposing = {v.site for v in plan.opp}
    # (fork, Q591 / Q621) 支持方为空: 有「比不出」的中立站也一样; 用户放行过的站算支持方
    unsupported = report.decision is WitnessDecision.USER and not plan.sup and not released_sites(views, witness)
    if unsupported or all(v.site in opposing or v.site in plain.excluded for v in views):
        for v in plan.opp:
            plain.disputed[v.site] = dispute_by_witness(v, witness)
        plain.witness = dataclasses.replace(report, decision=WitnessDecision.UNMATCHED, supporting=[])
        return plain
    excluded = {v.site: exclude_by_witness(v, witness, (u.site for u in plan.sup), report.decision) for v in plan.opp}
    main_views = list(plan.sup)
    sup_sites = {v.site for v in main_views}
    released = released_sites(views, witness)
    for v in views:
        if v.site in opposing or v.site in sup_sites or v.site in released or not main_views:
            continue
        cand = _candidate(v, main_views)
        if cand is not None:
            excluded[v.site] = cand
    return Judgement(main=tuple(v.site for v in main_views), excluded=excluded, witness=report)


class NewSites(NamedTuple):
    """第二段新站的处置 (``judge_new_sites``)."""

    excluded: dict[str, SiteExclusion]
    """确定排除."""
    disputed: dict[str, SiteExclusion]
    """存疑 (只记身份待审)."""
    held: dict[str, SiteExclusion]
    """与主群没有任何正面一致的非权威站 (``no_positive_holds``): 不供值, 记身份待审."""
    reissue: dict[str, SiteExclusion]
    """与主群的权威锚只差日期 / 片商的权威站 (``reissue_of``): 同片不同发行, 不记存疑, 由引擎标成再版."""


def judge_new_sites(
    new_views: Sequence[SiteView],
    main_views: Sequence[SiteView],
    first_site: str | None = None,
    wrong_views: Sequence[SiteView] = (),
    file_duration: FileDuration | None = None,
) -> NewSites:
    """第二段新增的站: 各自与第一段已定的主群比, 不改主群.

    有权威锚时与第一段同口径; 没有权威锚时只有主群不止一站且新站不是路由第一站才排除, 否则只记存疑.
    权威来源的新站永不排除, 与主群判为不同片只记存疑; 但它与主群里判为不同片的权威站只差日期 / 片商 (``reissue_of``) 时是再贩页 (``reissue``),
    不记存疑. ``wrong_views``: 已排除的错片组 (前面各段排除的站), 没有日期的新站与它一致、与主群冲突时也排除.
    没被处置的非权威新站与主群没有任何正面一致的维度时 held (与第一段 ``judge_sites`` 同口径, ``file_duration`` 是文件时长).
    """
    if not main_views:
        j = _judge_plain(new_views, first_site)
        return NewSites(j.excluded, j.disputed, {}, {})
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
    reissue: dict[str, SiteExclusion] = {}
    by_new = {v.site: v for v in new_views}
    clustered = _same_film_clusters(cands, by_new) if len({site_group(a) for a in anchors}) == 1 else set()
    # 非权威新站的再贩页 (与权威锚只差日期 / 片商): 与第一段同口径, 不排除, 降级为不供日期
    reissue.update(_reissue_pages({s: c for s, c in cands.items() if s not in AUTHORITATIVE_SITES}, by_new, main_views))
    for site, cand in cands.items():
        if site in reissue:
            continue
        if site in AUTHORITATIVE_SITES:
            rivals = [
                m
                for m in main_views
                if m.site in AUTHORITATIVE_SITES and compare_views(m, by_new[site]).relation is Relation.DIFFERENT
            ]
            if reissue_of(by_new[site], rivals):
                cand.basis = REISSUE_BASIS
                reissue[site] = cand
            else:
                disputed[site] = _as_dispute(cand)
        elif site in clustered:
            disputed[site] = _as_dispute(cand)
        elif anchors or (len(main_views) > 1 and site != first_site):
            excluded[site] = cand
        else:
            disputed[site] = _as_dispute(cand)
    disputed.update(_capped_disputes([v for v in new_views if v.site not in cands], main_views))
    wrong = [*wrong_views, *(by_new[s] for s in excluded if s in by_new)]
    excluded.update(
        _wrong_group_exclusions(
            (v for v in new_views if v.site not in cands and v.site not in disputed), main_views, wrong
        )
    )
    unconfirmed = no_positive_holds(new_views, main_views, {*cands, *excluded, *disputed}, file_duration)
    excluded.update({site: ex for site, ex in unconfirmed.items() if not ex.needs_review})  # (fork)
    held = {site: ex for site, ex in unconfirmed.items() if ex.needs_review}
    return NewSites(excluded, disputed, held, reissue)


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
