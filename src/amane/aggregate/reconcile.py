"""旧 NFO 与网上聚合结果的逐字段比对.

(fork, 2026-12-19) 旧 NFO 不是可信来源: 比对只用来找出「网上完全没有值、只有旧 NFO 有值」的字段 (``Verdict.NFO_ONLY``, 兜底取旧 NFO 并标 ``local_nfo``);
两边都有值时一律取网上的, 不比谁对、不问大模型、不转人工 (``AGREE`` / ``CONFLICT`` 都只是记录, 上层不据此改值).
本模块纯函数, 不读配置与数据库.
网上取值以聚合结果为准 (字段链首个非空值, 分类字段已按治理规则折叠); 各站原值只作为证据.
"""

import dataclasses
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from ..crawlers.editions import is_remaster_series
from ..crawlers.models import MediaMetadata
from ..enums import MetadataField
from ..parsing.actor_name import normalize_actor_name, split_actor_aliases
from ..utils.text import strip_promo_boilerplate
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

NFO_NEVER_FIELDS: frozenset[MetadataField] = frozenset({MetadataField.SERIES, MetadataField.TAGS})
"""(fork) 不取旧 NFO 的值的字段. 系列 (用户 2026-12-16 定): 旧 NFO 里的系列多是旧库文件夹名 / 手加的「(自定义)…」, 网上没有就留空, 不凭旧 NFO 造系列.
标签 (用户 2026-12-27 定): 旧 NFO 里的标签一概不用, 生成型标签和拼坏的 ``X·4P`` 拆出来的也一样, 网上没有就留空.
原始快照里的 ``local_nfo`` 照留 (数据三层), 只是不取值; 用户手动改过 / 锁定的系列不受影响 (锁定字段不参与聚合取值)."""

NFO_ONLINE_EMPTY_FIELDS: frozenset[MetadataField] = frozenset(MetadataField)
"""(fork) 网上有这部片 (``online`` 不为 None, 有任何一个网上来源) 时不拿旧 NFO 补的字段: 全部字段 (用户 2026-12-19 定: 旧 NFO 不是可信来源,
有网上来源时绝不用它供值; 简介、标题等网上全空时聚合结果留空, 不退回旧 NFO 的机翻 / 旧值). 页面上空着就是没有 (DMM / r18dev 对无厂牌、无导演的片留空).
网上一个来源都没有时按 ``NFO_ONLY`` 比对. 已有条目: 这次只拿得到旧 NFO 的值时不覆盖库里现值 (``handlers.scrape._legacy_nfo_fields``); 网上来源一个都没给值
的字段保持库里现值 (``_unsupplied_kept_fields``), 库里的值取自旧 NFO 的也照样保持 (清单 A-16 按字段兜底; ``NFO_NEVER_FIELDS`` 除外). 新建条目没有现值, 这些字段留空."""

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


@dataclass(frozen=True)
class FieldComparison:
    field: MetadataField
    verdict: Verdict
    nfo: FieldValue | None
    online: FieldValue | None
    # 网上各站给出的非空原值, 按站点名; 只作判定证据, 不参与 verdict.
    # 类体里 ``field`` 是下面的数据类字段名, 工厂只能经模块名取 (否则类型检查器判为未绑定).
    evidence: dict[str, FieldValue] = dataclasses.field(default_factory=dict)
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
            value = strip_promo_boilerplate(meta.plot)  # (fork) 快照里是原文, 与取值同口径去掉宣传套话再比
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
    other_film: Mapping[str, MediaMetadata] | None = None,
    fill_sites: Mapping[str, Sequence[str]] | None = None,
) -> list[FieldComparison]:
    """旧 NFO 与网上聚合结果逐字段比对 (只有 ``NFO_ONLY`` 的字段上层才会取旧 NFO 的值, 其余以网上为准).

    ``other_film`` 是被判为别的片 (排除 / held) 的站的快照: 网上没有值、旧 NFO 的值恰与其中某个快照的值相同时, 说明旧 NFO 的值
    多半取自别的片, 不拿来补 (该字段按两边都没有处理).

    ``fill_sites`` 是片商 / 发行商 / 系列在聚合结果为空时允许取证据值的站 (``AggregateResult.evidence_fill_sites``, 按字段链顺序);
    没给 (或该字段没有) 就不取证据值, 不绕过聚合的取舍.

    ``online`` 为 None 表示网上一个来源都没有结果, 此时全部字段取 NFO.

    ``site_results`` 是网上各站的原始结果 (不含旧 NFO 自身), 用于给比对附上逐站证据.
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
        if name in EVIDENCE_FILL_FIELDS and online_value is None and evidence:  # (fork) 旧 NFO 有没有值不决定补不补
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
        if online is not None and online_value is None and name in NFO_ONLINE_EMPTY_FIELDS:  # (fork)
            out.append(compare_field(name, None, None, evidence))
            continue
        out.append(compare_field(name, nfo_value, online_value, evidence))
    return out


# --- 「是不是这部片」: 差别很大的判定 ---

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
    """(已弃用, 只为读旧待审行) 旧 NFO 窄化站点后重新聚合过."""
    SOURCE_CONFLICT = "source_conflict"
    """网上来源之间认成了不同的片, 站级身份核对没有足够把握排除 (平票 / 权威来源之间冲突 / 会排掉路由第一站)."""
    WITNESS_CONFLICT = "witness_conflict"
    """用户文件 (旧 NFO / 锁定值 / 文件时长) 与一部分网上来源不是同一部片, 又定不下哪边对: 对立站没有排除, 但它们的值不进任何字段.
    这类待审挡住整理, 直到人工确认."""
    WITNESS_OVERRIDE = "witness_override"
    """用户文件的证据 (旧 NFO 加至少两个独立站点组) 推翻了站级核对的锚, 但没有文件时长印证: 排除了对立站, 留待人工确认."""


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


def actor_name_variants(name: str) -> list[str]:
    """演员名及括号里的旧名 / 别名: ``夏向ここの（寺田ここの）`` -> 夏向ここの, 寺田ここの (用 ``split_actor_aliases`` 拆)."""
    canonical, aliases = split_actor_aliases(name)
    return [n for n in [canonical, *aliases] if n]
