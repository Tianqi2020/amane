"""旧 NFO 与网上聚合结果的逐字段比对.

只做规则层: 两边归一后一致、或只有一边有值的字段直接定值; 两边都有值且不同的字段标成冲突,
交给上层 (LLM 判定, 再不行转人工); 发行日期与 ``OrderRule`` 指定的字段由规则定值 (``Verdict.RULED``), 不交给上层.
本模块纯函数, 不读配置与数据库.
网上取值以聚合结果为准 (字段链首个非空值, 分类字段已按治理规则折叠); 各站原值只作为判定证据.
"""

import dataclasses
import difflib
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from ..config.manager import validate_order_fields
from ..crawlers.editions import is_remaster_series
from ..crawlers.models import FileDuration, MediaMetadata
from ..enums import MetadataField, SiteName
from ..parsing.actor_name import normalize_actor_name, split_actor_aliases
from ..utils.name_key import match_key
from .actor_merge import ActorEntity
from .models import AggregatedMetadata

type FieldValue = str | int | list[str]

# 参与比对的字段: 与聚合的单源字段一致. 图片与评分不比对 (本地图片原地保留, 评分各站量表不同).
RECONCILE_FIELDS: tuple[MetadataField, ...] = (
    MetadataField.TITLE,
    MetadataField.ACTORS,
    MetadataField.TAGS,
    MetadataField.RELEASE,
    MetadataField.RUNTIME,
    MetadataField.DIRECTORS,
    MetadataField.SERIES,
    MetadataField.STUDIO,
    MetadataField.PUBLISHER,
    MetadataField.PLOT,
)

NFO_NEVER_FIELDS: frozenset[MetadataField] = frozenset({MetadataField.SERIES})
"""(fork) 不取旧 NFO 的值的字段 (用户 2026-12-16 定): 旧 NFO 里的系列多是旧库文件夹名 / 手加的「(自定义)…」, 网上没有就留空, 不凭旧 NFO 造系列.
原始快照里的 ``local_nfo`` 照留 (数据三层), 只是不取值; 用户手动改过 / 锁定的系列不受影响 (锁定字段不参与聚合取值)."""

LIST_FIELDS: frozenset[MetadataField] = frozenset({MetadataField.ACTORS, MetadataField.TAGS, MetadataField.DIRECTORS})

# 时长在各站常差一两分钟 (片头片尾 / 取整), 不算冲突.
RUNTIME_TOLERANCE_MINUTES = 2


class Verdict(StrEnum):
    EMPTY = "empty"
    """两边都没有值."""
    AGREE = "agree"
    NFO_ONLY = "nfo_only"
    ONLINE_ONLY = "online_only"
    CONFLICT = "conflict"
    RULED = "ruled"
    """两边都有值且不同, 但字段有确定的取舍规则 (发行日期、``OrderRule`` 指定的字段), 不交给大模型: 取值见 ``decided``."""


@dataclass(frozen=True)
class FieldComparison:
    field: MetadataField
    verdict: Verdict
    nfo: FieldValue | None
    online: FieldValue | None
    # 网上各站给出的非空原值, 按站点名; 只作判定证据, 不参与 verdict.
    # 类体里 ``field`` 是下面的数据类字段名, 工厂只能经模块名取 (否则类型检查器判为未绑定).
    evidence: dict[str, FieldValue] = dataclasses.field(default_factory=dict)
    # 仅 ``Verdict.RULED``: 规则定下的值与依据 (写进判定记录的说明).
    decided: FieldValue | None = None
    rule: str = ""
    # 仅 ``Verdict.RULED``: 取值已定 (网上的值), 但与旧 NFO 相差太大, 同时转人工审 (旧 NFO 不参与定值).
    needs_review: bool = False
    # 仅 ``Verdict.ONLINE_ONLY`` 且聚合结果里没有值、取自证据里某个站快照的值时: 该站 (``reconcile`` 的 ``EVIDENCE_FILL_FIELDS``).
    online_source: str | None = None

    @property
    def majority(self) -> str | None:
        """多数站点一致给出、且既不同于 NFO 也不同于聚合取值的单值; 没有则 None. 见 ``majority_value``."""
        if self.nfo is None or self.online is None:
            return None
        return majority_value(self.field, self.nfo, self.online, self.evidence)

    @property
    def resolved(self) -> FieldValue | None:
        """规则层能定的值; 冲突返回 None.

        一致时取网上值: 它已经过别名与分类规则归一, 写法与库里其它条目一致.
        """
        match self.verdict:
            case Verdict.AGREE | Verdict.ONLINE_ONLY:
                return self.online
            case Verdict.NFO_ONLY:
                return self.nfo
            case Verdict.RULED:
                return self.decided
            case Verdict.EMPTY | Verdict.CONFLICT:
                return None


def norm_text(value: str) -> str:
    """全半角、大小写、空白与标点差异不算不同."""
    text = unicodedata.normalize("NFKC", value).casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "PZC")


def _field_value(meta: MediaMetadata | AggregatedMetadata, name: MetadataField) -> FieldValue | None:
    match name:
        case MetadataField.TITLE:
            value: FieldValue | None = meta.title
        case MetadataField.ACTORS:
            value = [actor.name for actor in meta.actors]
        case MetadataField.TAGS:
            value = list(meta.tags)
        case MetadataField.RELEASE:
            value = meta.release
        case MetadataField.RUNTIME:
            value = meta.runtime
        case MetadataField.DIRECTORS:
            value = list(meta.directors)
        case MetadataField.SERIES:
            value = meta.series
        case MetadataField.STUDIO:
            value = meta.studio
        case MetadataField.PUBLISHER:
            value = meta.publisher
        case MetadataField.PLOT:
            value = meta.plot
        case _:
            raise ValueError(f"field {name} is not reconciled")
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, list):
        items = [item for item in value if item.strip()]
        return items or None
    return value


MAJORITY_FIELDS: frozenset[MetadataField] = frozenset(
    {MetadataField.STUDIO, MetadataField.PUBLISHER, MetadataField.SERIES}
)
"""可以提供「多数站的值」选项的字段: 片商 / 发行商 / 系列这类各站写法应当一致的单值文本字段."""

MAJORITY_MIN_SITES = 2


def base_site(source: str) -> str:
    """快照键去掉语言后缀 (``r18dev:zh_cn`` 与 ``r18dev:jp`` 是同一个站点)."""
    return source.split(":", 1)[0]


def majority_value(
    name: MetadataField, nfo: FieldValue, online: FieldValue, evidence: Mapping[str, FieldValue]
) -> str | None:
    """各站原值里被最多 (至少 ``MAJORITY_MIN_SITES`` 个、且严格多于第二名) 站点给出的写法.

    同一站点的多个语言快照只算一票. 与 NFO 或聚合取值一致时返回 None (那两个选项已经覆盖).
    """
    if name not in MAJORITY_FIELDS:
        return None
    votes: dict[str, set[str]] = {}
    shown: dict[str, str] = {}
    for source, value in evidence.items():
        if not isinstance(value, str) or not norm_text(value):
            continue
        key = norm_text(value)
        votes.setdefault(key, set()).add(base_site(source))
        shown.setdefault(key, value)
    ranked = sorted(votes.items(), key=lambda item: len(item[1]), reverse=True)
    if not ranked or len(ranked[0][1]) < MAJORITY_MIN_SITES:
        return None
    if len(ranked) > 1 and len(ranked[1][1]) >= len(ranked[0][1]):
        return None
    top = shown[ranked[0][0]]
    if values_agree(name, top, nfo) or values_agree(name, top, online):
        return None
    return top


def majority_site(evidence: Mapping[str, FieldValue], value: FieldValue) -> str | None:
    """给出 ``value`` 的第一个站点 (快照键去掉语言后缀)."""
    for source, item in evidence.items():
        if isinstance(item, str) and isinstance(value, str) and norm_text(item) == norm_text(value):
            return base_site(source)
    return None


def values_agree(name: MetadataField, a: FieldValue, b: FieldValue) -> bool:
    if isinstance(a, int) and isinstance(b, int):
        if name is MetadataField.RUNTIME:
            return abs(a - b) <= RUNTIME_TOLERANCE_MINUTES
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        # 列表按集合比较: 顺序不同不算冲突.
        return {norm_text(x) for x in a} == {norm_text(x) for x in b}
    if isinstance(a, str) and isinstance(b, str):
        return norm_text(a) == norm_text(b)
    return False


def compare_field(
    name: MetadataField,
    nfo: FieldValue | None,
    online: FieldValue | None,
    evidence: Mapping[str, FieldValue] | None = None,
) -> FieldComparison:
    if nfo is None and online is None:
        verdict = Verdict.EMPTY
    elif online is None:
        verdict = Verdict.NFO_ONLY
    elif nfo is None:
        verdict = Verdict.ONLINE_ONLY
    elif values_agree(name, nfo, online):
        verdict = Verdict.AGREE
    else:
        verdict = Verdict.CONFLICT
    return FieldComparison(field=name, verdict=verdict, nfo=nfo, online=online, evidence=dict(evidence or {}))


RELEASE_REVIEW_GAP_DAYS = 365
"""旧 NFO 的发行日与网上结论相差超过这么多天: 值照网上取, 另转人工审 (旧 NFO 不是可靠来源, 不参与定值)."""

RELEASE_GAP_REVIEW_NOTE = "旧 NFO 与网上相差一年以上, 转人工审"
"""待审行 ``reason`` 里的标记 (``legacy_nfo.apply_import`` 写入); 重审 / 重试据此认出「只因日期差得多才转人工」的发行日期行."""
RELEASE_GAP_SAME_FILM = "文件片长与网上一致, 旧 NFO 的日期按再发 / 配信日处理, 不转人工"
RELEASE_GAP_OTHER_FILM = "文件片长与网上不符, 这是身份问题 (另有「片长不符」待审), 日期不另转人工"


def release_gap_note(file: FileDuration | None, online_runtime: int | None) -> str | None:
    """日期相差超过一年时, 用文件片长判要不要转人工: 返回说明就是不转 (文件片长与网上一致, 是同一部片, 旧 NFO 的日期多半是再发 / 配信日;
    或与网上不符, 是身份问题, 由「片长不符」待审兜着, 不在日期上再留一条); 返回 None 表示没有文件片长或网上没有片长, 无从判断, 仍转人工."""
    verdict = file.matches(online_runtime) if file is not None else None
    if verdict is None:
        return None
    return RELEASE_GAP_SAME_FILM if verdict else RELEASE_GAP_OTHER_FILM


RULE_RELEASE_PHYSICAL = "网上有实体发售日, 取实体发售日"
RULE_RELEASE_ONLINE = "网上只有配信日, 取网上日期 (旧 NFO 不作依据)"


def compare_release(
    nfo: str | None,
    online: AggregatedMetadata | None,
    evidence: Mapping[str, FieldValue] | None = None,
    file: FileDuration | None = None,
) -> FieldComparison:
    """发行日期按规则定值, 不调大模型. 旧 NFO 不是可靠来源, 网上有日期就只取网上的.

    旧 NFO 的日期等于网上实体日或配信日任一, 就算一致 (取网上 ``release``, 实体优先);
    都不等时取网上 (实体日, 否则配信日 / 未声明种类的 ``release``), 旧 NFO 只作对照;
    两者相差超过 ``RELEASE_REVIEW_GAP_DAYS`` 天时同时转人工审 (``needs_review``), 不用旧 NFO 定值; 但有文件片长和网上片长可比时
    不转 (``release_gap_note``): 一致说明网上是同一部片, 不一致是身份问题, 都不在日期上留待审, 说明写进 ``rule``.
    """
    physical = online.release_physical if online is not None else None
    digital = online.release_digital if online is not None else None
    online_release = online.release if online is not None else None
    candidates = [value for value in (physical, digital, online_release) if value]
    if nfo is None or not candidates:
        return compare_field(MetadataField.RELEASE, nfo, online_release, evidence)
    if any(values_agree(MetadataField.RELEASE, nfo, value) for value in candidates):
        return FieldComparison(
            field=MetadataField.RELEASE,
            verdict=Verdict.AGREE,
            nfo=nfo,
            online=online_release,
            evidence=dict(evidence or {}),
        )
    if physical:
        decided, rule = physical, RULE_RELEASE_PHYSICAL
    else:
        decided, rule = digital or online_release or candidates[0], RULE_RELEASE_ONLINE
    gap = _date_gap_days(nfo, decided)
    needs_review = gap is not None and gap > RELEASE_REVIEW_GAP_DAYS
    if needs_review and (note := release_gap_note(file, online.runtime if online is not None else None)):
        rule, needs_review = f"{rule}; {note}", False
    return FieldComparison(
        field=MetadataField.RELEASE,
        verdict=Verdict.RULED,
        nfo=nfo,
        online=online_release,
        evidence=dict(evidence or {}),
        decided=decided,
        rule=rule,
        needs_review=needs_review,
    )


def _date_gap_days(a: FieldValue | None, b: FieldValue | None) -> int | None:
    try:
        left = date.fromisoformat(str(a).replace("/", "-"))
        right = date.fromisoformat(str(b).replace("/", "-"))
    except ValueError:
        return None
    return abs((left - right).days)


NFO_SITE = str(SiteName.LOCAL_NFO)


@dataclass(frozen=True)
class OrderRule:
    """旧 NFO 与网上不一致时按「来源顺序」定值的规则: ``fields`` 里的冲突字段不交给大模型.

    ``route`` 是该类型**剔除旧 NFO 之前**的完整来源顺序. 网上值的排位是它的来源站 (去掉语言后缀) 在 ``route``
    里的下标, 不在其中 (插件等) 排在 ``route`` 之后; 旧 NFO 的排位是 ``local_nfo`` 的下标, 不在 ``route`` 里时
    排在最后. 排位小的一方胜出.
    """

    fields: frozenset[MetadataField]
    route: tuple[str, ...]

    def __post_init__(self) -> None:
        validate_order_fields(self.fields)

    @property
    def nfo_rank(self) -> int:
        return self.route.index(NFO_SITE) if NFO_SITE in self.route else len(self.route) + 1

    def online_rank(self, source: str | None) -> int:
        site = base_site(source) if source else None
        return self.route.index(site) if site in self.route else len(self.route)


def rule_by_order(c: FieldComparison, order: OrderRule, source: str | None) -> FieldComparison:
    """冲突字段按来源顺序定值: 整份取一方 (列表字段不合并)."""
    site = base_site(source) if source else "网上来源"
    if order.online_rank(source) < order.nfo_rank:
        decided, rule = c.online, f"按来源顺序: {site} 排在旧 NFO 之前"
    elif NFO_SITE in order.route:
        decided, rule = c.nfo, f"按来源顺序: 旧 NFO 排在 {site} 之前"
    else:
        decided, rule = c.nfo, f"按来源顺序: 旧 NFO 不在来源顺序中, 排在 {site} 之后"
    return dataclasses.replace(c, verdict=Verdict.RULED, decided=decided, rule=rule)


def _taken_from_other_film(name: MetadataField, value: FieldValue, other_film: Mapping[str, MediaMetadata]) -> bool:
    for snapshot in other_film.values():
        theirs = _field_value(snapshot, name)
        if theirs is not None and values_agree(name, value, theirs):
            return True
    return False


EVIDENCE_FILL_FIELDS = frozenset({MetadataField.STUDIO, MetadataField.PUBLISHER, MetadataField.SERIES})
"""聚合结果里没有值、但某个身份通过的站快照有值的字段: 先用该快照的值, 不拿旧 NFO 的值 (旧 NFO 不是可靠来源)."""


def reconcile(
    nfo: MediaMetadata,
    online: AggregatedMetadata | None,
    site_results: Mapping[str, MediaMetadata] | None = None,
    order: OrderRule | None = None,
    other_film: Mapping[str, MediaMetadata] | None = None,
    fill_sites: Mapping[str, Sequence[str]] | None = None,
    file: FileDuration | None = None,
) -> list[FieldComparison]:
    """``file`` 是文件实际片长与容差: 发行日期相差一年以上时据此判要不要转人工 (``compare_release``).

    ``other_film`` 是被判为别的片 (排除 / held) 的站的快照: 网上没有值、旧 NFO 的值恰与其中某个快照的值相同时, 说明旧 NFO 的值
    多半取自别的片, 不拿来补 (该字段按两边都没有处理).

    ``fill_sites`` 是片商 / 发行商 / 系列在聚合结果为空时允许取证据值的站 (``AggregateResult.evidence_fill_sites``, 按字段链顺序);
    没给 (或该字段没有) 就不取证据值, 不绕过聚合的取舍.

    ``online`` 为 None 表示网上一个来源都没有结果, 此时全部字段取 NFO.

    ``site_results`` 是网上各站的原始结果 (不含旧 NFO 自身), 用于给冲突字段附上逐站证据.
    ``order`` 给出时, 其 ``fields`` 里判成冲突的字段改为 ``Verdict.RULED``, 按来源顺序取一方.
    """
    out: list[FieldComparison] = []
    for name in RECONCILE_FIELDS:
        if name in NFO_NEVER_FIELDS:
            continue  # 旧 NFO 的这些字段不比对、不取值 (见 ``NFO_NEVER_FIELDS``)
        evidence: dict[str, FieldValue] = {}
        for site, result in (site_results or {}).items():
            value = _field_value(result, name)
            if value is not None:
                evidence[site] = value
        nfo_value = _field_value(nfo, name)
        online_value = _field_value(online, name) if online is not None else None
        if (
            other_film
            and nfo_value is not None
            and online_value is None
            and _taken_from_other_film(name, nfo_value, other_film)
        ):
            out.append(compare_field(name, None, None, evidence))
            continue
        if name in EVIDENCE_FILL_FIELDS and online_value is None and nfo_value is not None and evidence:
            allowed = (fill_sites or {}).get(str(name), ())
            site = next((key for key in allowed if key in evidence), None)
            found = evidence[site] if site is not None else None
            if site is not None and name is MetadataField.SERIES and is_remaster_series(str(found)):
                site = found = None
            if site is not None and found is not None:
                out.append(
                    dataclasses.replace(compare_field(name, None, found, evidence), nfo=nfo_value, online_source=site)
                )
                continue
            # 证据里有值、却没有一个站能合规地给出它: 留空, 不拿旧 NFO 的值顶 (旧 NFO 不是可靠来源).
            out.append(compare_field(name, None, None, evidence))
            continue
        if name is MetadataField.RELEASE:
            out.append(compare_release(nfo_value if isinstance(nfo_value, str) else None, online, evidence, file))
            continue
        compared = compare_field(
            name,
            nfo_value,
            _field_value(online, name) if online is not None else None,
            evidence,
        )
        if order is not None and compared.verdict is Verdict.CONFLICT and name in order.fields:
            compared = rule_by_order(compared, order, online.field_sources.get(str(name)) if online else None)
        out.append(compared)
    return out


# --- 「是不是这部片」: 差别很大的判定 ---

IDENTITY_FILE_RUNTIME_GAP_MINUTES = 5
"""文件实际时长与网上时长相差超过它, 且与 NFO 时长相差不超过它: 文件站在 NFO 一边."""

IDENTITY_MIN_CONFLICTING_ITEMS = 2
"""发行日期 / 时长 / 片商发行商三项里至少这么多项冲突才算差别很大."""


class DifferenceReason(StrEnum):
    ACTORS_DISJOINT = "actors_disjoint"
    """演员两边都非空, 归一后没有交集."""
    MULTIPLE_FIELDS = "multiple_fields"
    """发行日期 / 时长 / 片商发行商里多项冲突."""
    FILE_RUNTIME = "file_runtime"
    """视频文件的实际时长与 NFO 相符、与网上不符."""
    NARROWED = "narrowed"
    """已按「与 NFO 一致的站点」重新聚合过 (``ScrapeHandler``), 或审核页重试已为此提交过重刮: 重试不再提交重刮, 留待人工.
    两者靠理由里有没有「已改用…」那一行区分 (``handlers.legacy_nfo.NARROWED_NOTE_PREFIX``)."""
    SOURCE_CONFLICT = "source_conflict"
    """网上来源之间认成了不同的片, 站级身份核对没有足够把握排除 (平票 / 权威来源之间冲突 / 会排掉路由第一站)."""
    WITNESS_CONFLICT = "witness_conflict"
    """用户文件 (旧 NFO / 锁定值 / 文件时长) 与一部分网上来源不是同一部片, 又定不下哪边对: 对立站没有排除, 但它们的值不进任何字段.
    这类待审挡住整理, 直到人工确认."""
    WITNESS_OVERRIDE = "witness_override"
    """用户文件的证据 (旧 NFO 加至少两个独立站点组) 推翻了站级核对的锚, 但没有文件时长印证: 排除了对立站, 留待人工确认."""


@dataclass(frozen=True)
class ActorAliasMatch:
    nfo_name: str
    online_name: str
    entity_id: int

    def note(self) -> str:
        return f"{ACTOR_ALIAS_MATCH_NOTE}:{self.nfo_name}|{self.online_name}|#{self.entity_id}"


ALIAS_SAME_REASON = "演员别名表认为两边是同一批人"
"""规则 1 的理由开头: 两边名单按别名归一后是同一批人; 取值的来源因此仍记网上的站, 不记旧 NFO (``legacy_nfo.apply_import``)."""


ACTOR_ALIAS_MATCH_NOTE = "actor_alias_match"
"""写进 ``field_notes["actors"]`` 的前缀, 后接 ``旧 NFO 名|网上名|#实体 id``."""


@dataclass(frozen=True)
class DifferenceAssessment:
    reasons: tuple[DifferenceReason, ...] = ()
    conflicting_fields: tuple[MetadataField, ...] = ()
    """多项冲突时是哪几项 (时长 / 发行日期 / 片商; 片商代表片商与发行商合并的一项)."""
    alias_matches: tuple[ActorAliasMatch, ...] = ()
    """演员只靠演员库实体 id 交上 (名字写法没有交集) 且片子另有佐证、因此没报 ``ACTORS_DISJOINT`` 时, 是哪几对名字
    (``actor_alias_match`` 留痕的来源; 演员库别名可能被污染, 清理后可据此查出当初靠别名放行的片)."""

    @property
    def large(self) -> bool:
        return bool(self.reasons)


def _by_field(comparisons: Sequence[FieldComparison]) -> dict[MetadataField, FieldComparison]:
    return {c.field: c for c in comparisons}


def _norm_set(value: FieldValue | None) -> set[str]:
    if isinstance(value, list):
        return {n for item in value if (n := norm_text(item))}
    if isinstance(value, str):
        n = norm_text(value)
        return {n} if n else set()
    return set()


type ActorIdentity = Mapping[str, ActorEntity]
"""名字 → 演员库实体 (``ScrapeHandler._load_actor_identity``): 展示名与别名都命中; 同名异人 (``ambiguous``) 的 ids 为空."""


def actor_entity_keys(name: str, identity: ActorIdentity | None) -> set[str]:
    """名字 (含括号里的别名拆出的各写法) 在演员库里命中的实体 id, 写成 ``#id`` 键; 没给 ``identity`` 返回空集.

    同名异人 (``ambiguous``, 命中多个互不相干的实体) 单凭这个名字定不下是谁, 不出键: 只有实体 id 真正相交才算同一人.
    """
    if not identity:
        return set()
    canonical, aliases = split_actor_aliases(normalize_actor_name(name))
    out: set[str] = set()
    for piece in (name, canonical, *aliases):
        entity = identity.get(piece) if piece else None
        if entity is not None and not entity.ambiguous:
            out.update(f"#{i}" for i in entity.ids)
    return out


def _actor_name_keys(item: str) -> set[str]:
    canonical, aliases = split_actor_aliases(normalize_actor_name(item))
    return {key for piece in (item, canonical, *aliases) if (key := norm_text(piece))}


def name_lists_share_person(
    a: Sequence[str],
    b: Sequence[str],
    identity: ActorIdentity | None = None,
    *,
    name_keys: Callable[[str], set[str]] = _actor_name_keys,
) -> bool:
    """两份演员名单里是不是至少有一个人相同: 名字写法的比较键 (``name_keys``) 或演员库实体 id (``identity``) 任一相同.

    旧 NFO 写旧艺名、网上写新艺名, 只要演员库里它们属于同一个实体 (正名与别名) 就算同一人. 同名异人不算 (见 ``actor_entity_keys``).
    身份核对 (``assess_difference``) 与字段级比对记录 (``disagreement``) 共用它, 不各写一套.
    """

    def keysets(names: Sequence[str]) -> list[set[str]]:
        return [keys | actor_entity_keys(item, identity) for item in names if (keys := name_keys(item))]

    right = keysets(b)
    return any(keys & other for keys in keysets(a) for other in right)


def _actors_share_person(a: FieldValue | None, b: FieldValue | None) -> bool:
    """只按名字写法比 (不查演员库)."""
    if not isinstance(a, list) or not isinstance(b, list):
        return False
    return name_lists_share_person(a, b)


def _alias_matches(a: FieldValue | None, b: FieldValue | None, identity: ActorIdentity | None) -> list[ActorAliasMatch]:
    """名字写法没有交集、但按演员库实体 id 交上的名字对 (旧 NFO 一侧, 网上一侧, 共同实体 id)."""
    if not identity or not isinstance(a, list) or not isinstance(b, list):
        return []
    out: list[ActorAliasMatch] = []
    for left in a:
        left_keys = actor_entity_keys(left, identity)
        for right in b:
            out.extend(
                ActorAliasMatch(left, right, int(key.removeprefix("#")))
                for key in sorted(left_keys & actor_entity_keys(right, identity))
            )
    return out


EXPLAINABLE_RELEASE_GAP_DAYS = 180
"""网上只有配信日时, NFO 的 (实体) 日期与它相差不超过这么多天才算可解释; 差好几年多半不是同一部片."""


def _release_explainable(comparison: FieldComparison) -> bool:
    """网上只有配信日、旧 NFO 的日期 (多半是实体日) 与它相差不超过 ``EXPLAINABLE_RELEASE_GAP_DAYS`` 天."""
    if comparison.field is not MetadataField.RELEASE or comparison.rule != RULE_RELEASE_ONLINE:
        return False
    gap = _date_gap_days(comparison.nfo, comparison.decided)
    return gap is not None and gap <= EXPLAINABLE_RELEASE_GAP_DAYS


ALIAS_MIN_CORROBORATING_ITEMS = 2
"""演员只靠演员库实体 id (别名) 交上时, 发行日期 / 时长 / 片商发行商里至少这么多项正面一致 (且没有冲突) 才放行."""


def assess_difference(
    comparisons: Sequence[FieldComparison],
    file_duration_seconds: float | None = None,
    primary_actors: Sequence[str] | None = None,
    actor_identity: ActorIdentity | None = None,
) -> DifferenceAssessment:
    """旧 NFO 与网上结果差别是否大到要先确认「刮到的是不是这部片」. 标题不计入 (译文差异是常态).

    满足任一即为差别很大:
    - 演员两边都非空且没有交集 (网上一侧给了 ``primary_actors`` 就用它: 聚合前主选来源的原始名单, 不用合并后的名单,
      免得多源补进的人把「完全不同的一批人」掩盖成有交集). 给了 ``actor_identity`` (名字 → 演员库实体, 调用方查好传入,
      本函数不碰数据库) 时, 两边的名字属于同一个演员实体 (正名与别名、改名前后) 也可算有交集, 但演员库别名可能被污染,
      所以还要日期 / 时长 / 片商至少 ``ALIAS_MIN_CORROBORATING_ITEMS`` 项正面一致且没有一项冲突, 放行时记入 ``alias_matches``;
      缺省只按名字写法比;
    - 发行日期 (NFO 日期等于网上实体日或配信日任一不算; 网上只有配信日、NFO 是实体日这类可解释的差别也不算)、
      时长、片商 (片商与发行商合并为一项: 两边各取两者的并集, 没有交集才算冲突) 三项里
      至少 ``IDENTITY_MIN_CONFLICTING_ITEMS`` 项冲突;
    - 文件时长已知、网上时长已知, 与网上相差超过 ``IDENTITY_FILE_RUNTIME_GAP_MINUTES`` 分钟, 同时与 NFO 时长
      相差不超过它.
    """
    cmp = _by_field(comparisons)
    reasons: list[DifferenceReason] = []
    fields: list[MetadataField] = []
    agreeing: list[MetadataField] = []

    for name in (MetadataField.RELEASE, MetadataField.RUNTIME):
        c = cmp.get(name)
        if c is None:
            continue
        # 发行日期: 与网上实体日和配信日都不等 (RULED) 才算冲突; 网上只有配信日、NFO 沿用实体日 (decided 即 NFO)
        # 且两者相差不超过 ``EXPLAINABLE_RELEASE_GAP_DAYS`` 天时, 是日期不同但可解释, 不计入.
        if c.verdict is Verdict.CONFLICT or (c.verdict is Verdict.RULED and not _release_explainable(c)):
            fields.append(name)
        elif c.verdict is Verdict.AGREE:
            # 别名放行的佐证只认正面一致; 可解释的日期差 (RULED) 只是不算冲突, 不算一致 (两部不同的片相差几个月很常见).
            agreeing.append(name)
    studio, publisher = cmp.get(MetadataField.STUDIO), cmp.get(MetadataField.PUBLISHER)
    nfo_makers = _norm_set(studio.nfo if studio else None) | _norm_set(publisher.nfo if publisher else None)
    online_makers = _norm_set(studio.online if studio else None) | _norm_set(publisher.online if publisher else None)
    if nfo_makers and online_makers:
        (agreeing if nfo_makers & online_makers else fields).append(MetadataField.STUDIO)
    any_conflict = bool(fields)

    actors = cmp.get(MetadataField.ACTORS)
    alias_matches: list[ActorAliasMatch] = []
    if actors is not None:
        online_actors: FieldValue | None = list(primary_actors) if primary_actors else actors.online
        if _norm_set(actors.nfo) and _norm_set(online_actors) and not _actors_share_person(actors.nfo, online_actors):
            # 名字写法没有交集. 演员库别名可能被污染 (别名挂在不是她的人身上), 只靠实体 id 交上不足以放行:
            # 日期 / 时长 / 片商至少 ``ALIAS_MIN_CORROBORATING_ITEMS`` 项正面一致且没有冲突, 才算同一人.
            matches = _alias_matches(actors.nfo, online_actors, actor_identity)
            if matches and len(agreeing) >= ALIAS_MIN_CORROBORATING_ITEMS and not any_conflict:
                alias_matches = matches
            else:
                reasons.append(DifferenceReason.ACTORS_DISJOINT)

    if len(fields) >= IDENTITY_MIN_CONFLICTING_ITEMS:
        reasons.append(DifferenceReason.MULTIPLE_FIELDS)
    else:
        fields = []

    runtime = cmp.get(MetadataField.RUNTIME)
    if (
        file_duration_seconds is not None
        and runtime is not None
        and isinstance(runtime.nfo, int)
        and isinstance(runtime.online, int)
    ):
        file_minutes = file_duration_seconds / 60
        gap = IDENTITY_FILE_RUNTIME_GAP_MINUTES
        if abs(file_minutes - runtime.online) > gap and abs(file_minutes - runtime.nfo) <= gap:
            reasons.append(DifferenceReason.FILE_RUNTIME)

    return DifferenceAssessment(
        reasons=tuple(reasons), conflicting_fields=tuple(fields), alias_matches=tuple(alias_matches)
    )


SAME_FILM_RELEASE_GAP_DAYS = 14
"""规则认定同一部片 (``rule_same_film``) 时, 旧 NFO 与网上的发行日相差不超过这么多天 (实体版与配信版常差一周左右)."""

SAME_FILM_RUNTIME_GAP_MINUTES = 5
"""规则认定同一部片时, 两边时长、文件时长与它们的差都不超过这么多分钟."""


def _release_date(value: FieldValue | None) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.replace("/", "-"))
    except ValueError:
        return None


def rule_same_film(comparisons: Sequence[FieldComparison], file_duration_seconds: float | None = None) -> str | None:
    """大模型答不了 (内容审核拦截 / 答复无法解析 / 没配) 时, 按规则判「视频就是刮到的这部片」; 规则判不了返回 None (照旧留待人工).

    要同时满足 (只认正面的证据, 差别只在演员 / 片商写法上也能认, 不会因为缺信息就放行):
    - 标题吻合 (``_title_consistent``: 互相包含 / 相似 / 通配, 数字与卷次逐个相同), 两边都有标题;
    - 两边都有发行日, 相差不超过 ``SAME_FILM_RELEASE_GAP_DAYS`` 天;
    - 两边都有时长且相差不超过 ``SAME_FILM_RUNTIME_GAP_MINUTES`` 分钟;
    - 文件时长已知时, 与旧 NFO 或网上任一时长相差不超过同一容差.
    返回规则认定的依据 (给结案理由用).
    """
    cmp = _by_field(comparisons)

    def pair(name: MetadataField) -> tuple[FieldValue | None, FieldValue | None]:
        c = cmp.get(name)
        return (c.nfo, c.online) if c is not None else (None, None)

    nfo_title, online_title = pair(MetadataField.TITLE)
    if not (
        isinstance(nfo_title, str) and isinstance(online_title, str) and _title_consistent(nfo_title, online_title)
    ):
        return None
    nfo_date, online_date = (_release_date(v) for v in pair(MetadataField.RELEASE))
    if nfo_date is None or online_date is None:
        return None
    days = abs((nfo_date - online_date).days)
    if days > SAME_FILM_RELEASE_GAP_DAYS:
        return None
    nfo_rt, online_rt = (_int(v) for v in pair(MetadataField.RUNTIME))
    if nfo_rt is None or online_rt is None:
        return None
    gap = SAME_FILM_RUNTIME_GAP_MINUTES
    if abs(nfo_rt - online_rt) > gap:
        return None
    if file_duration_seconds is not None:
        file_minutes = file_duration_seconds / 60
        if min(abs(file_minutes - nfo_rt), abs(file_minutes - online_rt)) > gap:
            return None
    return f"标题吻合, 发行日相差 {days} 天, 时长 {nfo_rt} / {online_rt} 分钟相符" + (
        ", 文件时长相符" if file_duration_seconds is not None else ""
    )


# --- 差别很大且判定「不是这部片」时: 找出仍与 NFO 一致的站点, 改用它们的数据 ---

CONSISTENT_MIN_SIGNALS = 2
"""站点快照与 NFO 在标题 / 演员 / 时长三项里至少有这么多项吻合, 才算与 NFO 同一部片."""

CONSISTENT_RUNTIME_GAP_MINUTES = 12
"""时长吻合的容差 (各站对同一部片常差几分钟, 旧 NFO 的时长又常是整理过的)."""

CONSISTENT_MIN_SITES = 2
"""改用「与 NFO 一致的站点」至少要有这么多个站点站在 NFO 一边, 单个站点的一致不足为凭."""

CONSISTENT_TITLE_RATIO = 0.8
"""标题相似度 (去标点后) 不低于它也算吻合."""

_CONSISTENT_MIN_TITLE_LEN = 6
_WILDCARD_CHARS = "●○〇◯*＊■□◎"
"""站点遮挡字符 (Q107): 打码还原用的 ``unmask.MASK_CHARS`` 去掉 ×, 另加全角 ＊.

× 在标题里多半是分隔符 (「美脚×競泳水着」, PR 144 查重同样不把它当打码), 全角 Ｏ 是正常字 (「ＯＬ」); 当通配会把
原本不同的字算成一样, 所以都不收. 只差这一个字的标题仍可由相似度那一项判吻合.
"""
_WILDCARD = "◆"  # norm_text 会把 * 当标点去掉, 所以先把遮挡字符换成它不会动的符号
_NUMBER = re.compile(r"[0-9一二三四五六七八九十]")

type ActorKeys = Mapping[str, int]
"""名字 → 演员 id (``Repository.actor_ids_by_name``); 缺省按比对键."""


def actor_name_variants(name: str) -> list[str]:
    """演员名及括号里的旧名 / 别名: ``夏向ここの（寺田ここの）`` -> 夏向ここの, 寺田ここの (用 ``split_actor_aliases`` 拆)."""
    canonical, aliases = split_actor_aliases(name)
    return [n for n in [canonical, *aliases] if n]


def snapshot_actor_names(snapshot: Mapping[str, object]) -> set[str]:
    """快照里全部演员名 (含括号里的旧名), 供一次性查别名表."""
    actors = snapshot.get("actors")
    out: set[str] = set()
    for actor in actors if isinstance(actors, list) else []:
        name = actor.get("name") if isinstance(actor, dict) else actor
        if isinstance(name, str) and name:
            out.update(actor_name_variants(name))
    return out


def _actor_keys(snapshot: Mapping[str, object], ids: ActorKeys | None) -> set[str]:
    return {f"#{ids[n]}" if ids is not None and n in ids else match_key(n) for n in snapshot_actor_names(snapshot)}


def _mask_wildcards(title: str) -> str:
    return "".join(_WILDCARD if ch in _WILDCARD_CHARS else ch for ch in title)


_KANJI_DIGITS = {"〇": 0, "零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_KANJI_UNITS = {"十": 10, "百": 100, "千": 1000}
_K = "〇零一二三四五六七八九十百千"
_NUMBER_TOKEN = re.compile(rf"\d+|第([{_K}]+)|([{_K}]+)(?=[章話话巻卷部弾集回編篇编幕])|([{_K}]+)$")
"""标题里的数字: 阿拉伯数字 (全角经 NFKC 已转半角) 都算; 汉数字只在「第X」「X章/話/巻…」或标题末尾时算
(「一緒」「三上」这类词里的汉字不算)."""
_PRODUCT_CODE = re.compile(r"[a-z]+\d+")
"""番号 (``MOON-004`` 去标点后是 ``moon004``): 站点常把它加在标题前, 只差这一段不算多了数字."""
_SHORT_RESIDUE = 8
"""互相包含时多出的一段不超过这么多字 (去标点后) 且含数字或卷次词, 才当续作 / 另一卷; 更长的多半是站点截断或补全的标题."""
_VOLUME = re.compile(r"([前中後后])[編篇编]|([上中下])[巻卷編篇编]|(?<!\w)([上中下])(?!\w)")
"""卷次词: 前編 / 後編 / 上巻 / 下巻 / 单独的 (上) (下) 等; 前≈上, 後≈下."""
_VOLUME_CANON = {"前": "前", "上": "前", "中": "中", "後": "後", "后": "後", "下": "後"}


def _kanji_number(text: str) -> int:
    total, digit = 0, 0
    for ch in text:
        if ch in _KANJI_UNITS:
            total += (digit or 1) * _KANJI_UNITS[ch]
            digit = 0
        else:
            digit = _KANJI_DIGITS[ch]
    return total + digit


def _title_numbers(normed: str) -> list[int]:
    """``norm_text`` 之后的文字里的数字, 按出现顺序; 「第二章」与「第2章」相同."""
    out: list[int] = []
    for m in _NUMBER_TOKEN.finditer(normed):
        kanji = m.group(1) or m.group(2) or m.group(3)
        out.append(_kanji_number(kanji) if kanji else int(m.group(0)))
    return out


def _residue_marks_another_part(residue: str) -> bool:
    """互相包含时较长标题多出的一段 (已 ``norm_text``) 是不是「２」「第二章」「下巻」「(下)」这类续作 / 卷次标记."""
    if not residue or len(residue) > _SHORT_RESIDUE or _PRODUCT_CODE.fullmatch(residue):
        return False
    return bool(_title_numbers(residue)) or _VOLUME.search(residue) is not None


def _contained(a: str, b: str) -> bool:
    """一边包含另一边, 且多出的前后段都不是续作 / 卷次标记."""
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    at = long_.find(short)
    if at < 0:
        return False
    return not any(_residue_marks_another_part(r) for r in (long_[:at], long_[at + len(short) :]))


def _title_volumes(title: str) -> list[str]:
    return [
        _VOLUME_CANON[next(g for g in m.groups() if g)] for m in _VOLUME.finditer(unicodedata.normalize("NFKC", title))
    ]


def _title_consistent(nfo_title: str | None, site_title: str | None) -> bool:
    """标题互相包含 / 相似度够高; ``●○□＊`` 这类站点遮挡字符 (``_WILDCARD_CHARS``) 当通配.

    互相包含时, 较长一边多出的前后段若很短 (``_SHORT_RESIDUE``) 且含数字 (全角数字、「第二章」这类汉数字) 或卷次词
    (前編 / 後編 / 上巻 / 单独的上 / 下), 不算吻合: 「恋人と一緒に旅行するよ」与「…よ２」、「…」与「… 下巻」是另一部;
    只多出番号 (``CAWD-584``) 或较长的截断 / 补全部分 (常含「100万円」之类数字) 仍算吻合.
    相似度那一项要求两边的数字 (含汉数字) 逐个相同, 卷次词也要相同: 「第2章」与「第3章」只差一个数字, 相似度很高但不是同一部.
    """
    if not nfo_title or not site_title:
        return False
    a, b = norm_text(_mask_wildcards(nfo_title)), norm_text(_mask_wildcards(site_title))
    if min(len(a), len(b)) < _CONSISTENT_MIN_TITLE_LEN:
        return False
    if _contained(a, b):
        return True
    for pattern_src, other in ((a, b), (b, a)):
        if _WILDCARD in pattern_src:
            regex = "".join("." if ch == _WILDCARD else re.escape(ch) for ch in pattern_src)
            if re.search(regex, other):
                return True
    if _NUMBER.findall(a) != _NUMBER.findall(b) or _title_volumes(nfo_title) != _title_volumes(site_title):
        return False
    return (
        difflib.SequenceMatcher(None, a.replace(_WILDCARD, "."), b.replace(_WILDCARD, ".")).ratio()
        >= CONSISTENT_TITLE_RATIO
    )


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def snapshot_consistent_with_nfo(
    nfo: Mapping[str, object], snapshot: Mapping[str, object], *, actor_ids: ActorKeys | None = None
) -> bool:
    """网上一个站点的快照 (``MediaMetadata.model_dump()``) 是否与旧 NFO 快照是同一部片: 三项信号里吻合至少两项.

    信号: 标题 (互相包含 / 相似 / 通配); 演员有交集 (别名表同一人或比对键相同, 括号里的旧名也算);
    时长相差不超过 ``CONSISTENT_RUNTIME_GAP_MINUTES``.
    """

    def text(meta: Mapping[str, object], key: str) -> str | None:
        value = meta.get(key)
        return value if isinstance(value, str) else None

    signals = 0
    signals += _title_consistent(text(nfo, "title"), text(snapshot, "title"))
    signals += bool(_actor_keys(nfo, actor_ids) & _actor_keys(snapshot, actor_ids))
    nfo_rt, site_rt = _int(nfo.get("runtime")), _int(snapshot.get("runtime"))
    if nfo_rt is not None and site_rt is not None:
        signals += abs(nfo_rt - site_rt) <= CONSISTENT_RUNTIME_GAP_MINUTES
    return signals >= CONSISTENT_MIN_SIGNALS


def split_sites_by_nfo(
    nfo: Mapping[str, object],
    raw: Mapping[str, Mapping[str, object]],
    *,
    actor_ids: ActorKeys | None = None,
    file_duration: float | None = None,
) -> tuple[set[str], set[str]]:
    """把网上各站点 (快照键去掉语言后缀) 分成 (与 NFO 一致的, 其余的); 一个站点任一语言快照一致即算一致.

    给了视频文件时长 (秒) 时再核对一次: 站点给出的时长与文件不吻合的不算一致; 若被丢的站点里有时长与文件吻合的,
    且一致的站点里没有与文件吻合的, 说明文件站在被丢的站那边, 不该改用 NFO 一边的站点, 返回 (空, 全部).
    """
    consistent: set[str] = set()
    runtimes: dict[str, list[int]] = {}
    sites: set[str] = set()
    for source, snapshot in raw.items():
        site = base_site(source)
        sites.add(site)
        if (rt := _int(snapshot.get("runtime"))) is not None:
            runtimes.setdefault(site, []).append(rt)
        if snapshot_consistent_with_nfo(nfo, snapshot, actor_ids=actor_ids):
            consistent.add(site)
    if file_duration is not None:
        minutes = file_duration / 60

        def matches_file(site: str) -> bool:
            return any(abs(rt - minutes) <= CONSISTENT_RUNTIME_GAP_MINUTES for rt in runtimes.get(site, []))

        # 文件只与被丢的站吻合、与一致的站都不吻合: 文件站在被丢那边, 不改用 NFO 一边的站点.
        if any(matches_file(site) for site in sites - consistent) and not any(matches_file(s) for s in consistent):
            return set(), sites
        consistent = {s for s in consistent if not runtimes.get(s) or matches_file(s)}
    return consistent, sites - consistent
