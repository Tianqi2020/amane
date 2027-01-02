"""聚合第三段: 兜底来源 (``SourceTrait.RESCUE``) 的触发条件、身份核对与证据过滤. 纯函数, 不读配置与数据库.

兜底来源 (网页存档里的 DMM / 官网旧页、avbase 的演员等; 不是 main 上「前缀路由兜底放行」的那个兜底) 不进路由顺序与字段链,
引擎只在前两段结束后按需请求:

- 触发 (任一): 该类型路由里第一个权威来源本次没有结果 (DMM 下架 / 搜不到); 或聚合后简介、封面、缩略图、
  剧照、演员任一为空 (演员「空」= 没有一个非男优). 都不满足就不发任何兜底请求.
- 按需站 (``SiteConfig.on_demand``, 如 javdb / javlibrary) 复用这套机制, 触发条件去掉共演缺口、加上「本次站级身份核对有 disputed / held」;
  没触发时库里的旧快照原样保留 (冻结口径), 评分单独不触发.
- 按站: 某兜底站只有在它的允许字段里至少有一个当前为空 (``empty_fields``) 时才请求.
- 采用: 兜底结果与前两段主群 (``state.main_sites``; 没有主群时与已有标量) 逐站比对, 至少两个维度 (日期 / 时长 /
  演员 / 标题) 一致且没有任何维度冲突才算同一片; 比不出或有冲突一律丢弃, 记日志与任务结果 (不进审核).
  某个维度与一个参照冲突、却与另一个互相印证过的参照一致 (实体版与后来的配信日、DVD 与配信片长) 不算冲突.
  比对沿用站级身份核对的维度与容差 (``identity``), 这里只给出「兜底站对一组参照」的判定.
- 兜底来源不是权威来源, 不参与权威锚, 不会导致排除别的站.
- 兜底站没被采用的字段不当证据: ``evidence_raw`` 把兜底站的快照裁成只剩被采用的字段, 凡是「拿各站快照互相印证」的比对
  (旧 NFO 比对、站点分票、打码还原的对照文本 / 标签) 都先过它.
"""

import dataclasses
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..crawlers.cast_names import costar_display_name  # (fork)
from ..crawlers.models import FileDuration, FilmActor, MediaMetadata
from ..crawlers.number_routing import is_mgs_number
from ..crawlers.same_number import clearly_closer
from ..crawlers.site_roles import RESCUE_SOURCE_IDS
from ..crawlers.work_number import canonical_number
from ..enums import ActorGender, MetadataField, SiteName
from ..parsing.actor_name import normalize_actor_name, split_actor_aliases
from ..rescue_permanent import permanent_failure_reason
from ..utils.text import strip_promo_boilerplate
from .actor_merge import (
    CORROBORATE_ONLY_SITES,
    ActorEntity,
    ExtraCostar,
    corroborate_only,
    gender_key,
    person_keys,
    site_group,
)
from .identity import (
    AUTHORITATIVE_SITES,
    DATE_AGREE_DAYS,
    RUNTIME_TOLERANCE_MINUTES,
    RUNTIME_TOLERANCE_RATIO,
    TITLE_AGREE_DICE,
    TITLE_CONTAINMENT_MIN_CHARS,
    Dimension,
    DurationRelation,
    PairComparison,
    Relation,
    SiteExclusion,
    SiteView,
    build_views,
    compare_views,
    corroborated,
    duration_relation,
    norm_person_name,
    parse_date,
    reissue_page_of_main,
    title_leads,
)
from .models import AggregatedMetadata
from .name_strength import is_short_kana
from .reconcile import norm_text
from .stale import IDENTITY_MARK, is_identity_marked

MIN_AGREE_DIMENSIONS = 2
"""兜底结果至少要在这么多个维度上与参照一致才算同一片."""
ACTOR_MATCH_SOURCES: frozenset[str] = frozenset({str(SiteName.JPTT)})

#: (fork) 这些兜底站只在名单为空 (没有非男演员) 时补演员, 不参与共演缺口: 数据抄自别处, 不能给已有名单凑第二个来源.
EMPTY_CAST_ONLY_SITES: frozenset[str] = frozenset(
    {str(SiteName.JAV321), str(SiteName.AVWIKIDB)}
)  # avwikidb: 资料来源不明
"""(fork) 只给番号 / 女优 / 封面的兜底来源 (没有日期 / 片长 / 片商, 标题是站方改写的译名): 番号已由爬虫按页面核对, 能比的只剩女优.
女优一致、没有冲突就算同一片 (一致维度的下限对它降为 1, 且那一维必须是演员); 它只补封面 (``rescue_fields``)."""
RESOLVED_VIEW = "resolved"
"""没有主群时, 用已定值标量合成的参照视图的站名."""


class RescueTrigger(StrEnum):
    PRIMARY_MISSING = "primary_missing"
    NO_PLOT = "no_plot"
    NO_POSTER = "no_poster"
    NO_THUMB = "no_thumb"
    NO_EXTRAFANART = "no_extrafanart"
    NO_ACTORS = "no_actors"
    IDENTITY_UNSETTLED = "identity_unsettled"
    """本次站级身份核对有 disputed / held 的站, 需要第三方佐证 (只对按需站 ``SiteConfig.on_demand`` 生效)."""
    STALE_SNAPSHOT = "stale_snapshot"
    """按需站的旧快照被判为要重新核对 (``retry_decision`` 为 ``refetch``: 带 ``_identity`` 的 held / disputed / demoted, 或 ``_stale`` 的固定原因,
    如同号分不清 / 线索对不上): 它没进前两段的聚合, 请第三段重新取一次 (只对按需站生效, 平时没有标记的按需站不会因此触发)."""
    RUNTIME_UNMATCHED = "runtime_unmatched"
    """文件时长与已取到的各来源片长都对不上, 番号属于 MGS 厂牌、mgstage 又没有结果 (下架): 请网页存档里的 MGS 旧页 (``wayback_mgstage``) 核对片长.
    只对它一个站生效 (它只允许补片长, 且只在这个触发下请求)."""
    COSTAR_GAP = "costar_gap"
    """名单不空, 但前两段有来源列了不在名单里的非男共演: 请第三段的演员来源核实, 见 ``engine._supplement_costars``."""


class RescueReason(StrEnum):
    """兜底结果被丢弃的原因 (写进任务结果的 ``reason``)."""

    CONFLICT = "rescue_conflict"
    """与参照有维度冲突."""
    UNSURE = "rescue_unsure"
    """一致的维度不足两个, 比不出是不是同一片."""
    NO_REFERENCE = "rescue_no_reference"
    """前两段没有任何可比的参照."""
    UNVERIFIED = "rescue_unverified"
    """前两段没有参照, 兜底站之间也没凑够独立佐证 (见 ``judge_without_reference``): 不写入影片字段, 转身份待审."""


def has_non_male_actor(result: AggregatedMetadata) -> bool:
    """名单里是否有至少一个非男优 (性别未知算非男优). 判断前调用方先借各站性别 (``_fill_actor_genders``)."""
    return any(item.gender != ActorGender.MALE for item in result.actors)


def known_male_keys(*groups: Iterable[FilmActor]) -> frozenset[str]:
    """已知的男优 (任一来源标过男) 的比对键: 别的来源没标性别的同一个人也按男优算, 不拿他去核对演员维度."""
    return frozenset(
        norm_person_name(a.name) for group in groups for a in group if a.gender == ActorGender.MALE and a.name
    )


def missing_fields(result: AggregatedMetadata) -> list[RescueTrigger]:
    """聚合后仍为空的关键字段 (简介 / 竖版封面 / 缩略图 / 剧照 / 演员); 演员「空」= 没有一个非男优."""
    out: list[RescueTrigger] = []
    if not result.plot:
        out.append(RescueTrigger.NO_PLOT)
    if not result.poster_urls:
        out.append(RescueTrigger.NO_POSTER)
    if not result.thumb_urls:
        out.append(RescueTrigger.NO_THUMB)
    if not any(result.extrafanart_urls.values()):
        out.append(RescueTrigger.NO_EXTRAFANART)
    if not has_non_male_actor(result):
        out.append(RescueTrigger.NO_ACTORS)
    return out


def empty_fields(result: AggregatedMetadata) -> frozenset[MetadataField]:
    """第三段能补的字段里当前为空的: 标量 = 没有 ``field_sources`` 且值为空; 封面 / 缩略图 / 剧照 = 整项为空; 演员 = 没有非男优."""
    out: set[MetadataField] = set()
    scalars: dict[MetadataField, object] = {
        MetadataField.TITLE: result.title,
        MetadataField.RELEASE: result.release,
        MetadataField.RUNTIME: result.runtime,
        MetadataField.DIRECTORS: result.directors,
        MetadataField.SERIES: result.series,
        MetadataField.STUDIO: result.studio,
        MetadataField.PUBLISHER: result.publisher,
        MetadataField.PLOT: result.plot,
        MetadataField.TAGS: result.tags,
    }
    out.update(name for name, value in scalars.items() if name not in result.field_sources and not value)
    if not result.poster_urls:
        out.add(MetadataField.POSTER_URLS)
    if not result.thumb_urls:
        out.add(MetadataField.THUMB_URLS)
    if not any(result.extrafanart_urls.values()):
        out.add(MetadataField.EXTRAFANART)
    if not has_non_male_actor(result):
        out.add(MetadataField.ACTORS)
    return frozenset(out)


def primary_missing(
    chain: Iterable[tuple[str, str]],
    usable: Mapping[str, MediaMetadata | None],
    authoritative: Collection[str],
    skipped: Collection[str] = (),
) -> bool:
    """路由里第一个权威来源本次是否没有结果.

    ``chain`` 是 (站名, 节点键) 按路由顺序; 同站的多个语言节点只要有一个有结果就算有. 路由里没有权威来源时为假.
    ``skipped`` 是被番号前缀路由跳过 (根本没请求) 的节点键: 这样的权威站不算「没结果」, 也不当第一个权威站.
    """
    first: str | None = None
    found = False
    for site, key in chain:
        if first is None:
            if site not in authoritative or key in skipped:
                continue
            first = site
        if site == first and usable.get(key) is not None:
            found = True
    return first is not None and not found


def triggers(
    result: AggregatedMetadata,
    chain: Iterable[tuple[str, str]],
    usable: Mapping[str, MediaMetadata | None],
    authoritative: Collection[str],
    skipped: Collection[str] = (),
) -> list[RescueTrigger]:
    """本次是否该请求兜底来源: 返回触发原因, 空表示不请求."""
    out = [RescueTrigger.PRIMARY_MISSING] if primary_missing(chain, usable, authoritative, skipped) else []
    return [*out, *missing_fields(result)]


def runtime_unmatched(
    number: str, file_duration: FileDuration | None, runtimes: Mapping[str, int | None], mgs_sites: Collection[str]
) -> bool:
    """要不要为片长去查 MGS 存档: 有文件时长、番号归 MGS、各来源 (``runtimes``: 站名 -> 片长) 里没有 MGS 配信页 (``mgs_sites``)、
    且没有任何来源的片长与文件对得上, 但至少有一个来源给了片长 (一个都没有走普通的缺字段触发)."""
    if file_duration is None or not is_mgs_number(number):
        return False
    if any(site in mgs_sites for site in runtimes):
        return False
    known = [rt for rt in runtimes.values() if rt is not None and rt > 0]
    return bool(known) and not any(file_duration.matches(rt) for rt in known)


def resolved_view(result: AggregatedMetadata) -> list[SiteView]:
    """没有主群时的参照: 把已定值的日期 / 时长 / 演员 / 标题合成一个站视图; 一项都没有时为空."""
    if not (
        result.title
        or result.release
        or result.release_physical
        or result.release_digital
        or result.runtime
        or result.actors
    ):
        return []
    meta = MediaMetadata(
        number=result.number,
        title=result.title,
        actors=list(result.actors),
        release=result.release,
        release_physical=result.release_physical,
        release_digital=result.release_digital,
        runtime=result.runtime,
    )
    return build_views([(RESOLVED_VIEW, meta)])


@dataclass
class RescueExclusion(SiteExclusion):
    """被丢弃的兜底结果: 在站级排除记录上加丢弃原因."""

    reason: str | None = None
    agree: list[str] = field(default_factory=list)
    """一致的维度 (``rescue_unsure`` 时只有不足两个, 没有冲突维度, 理由要靠它与 ``reason`` 才看得懂)."""

    def to_dict(self) -> dict[str, Any]:
        return {**super().to_dict(), "reason": self.reason, "agree": list(self.agree)}


@dataclass(frozen=True)
class RescueVerdict:
    site: str
    accepted: bool
    reason: RescueReason | None
    agree: tuple[Dimension, ...] = ()
    conflict: tuple[Dimension, ...] = ()
    references: tuple[str, ...] = ()
    conflicts_with: tuple[str, ...] = ()
    comparisons: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    supported_by: tuple[str, ...] = ()
    """与参照有冲突、但因文件时长吻合且有别的独立来源支持而采用时, 给出支持它的来源 (见 ``judge_rescue``)."""
    discounted: tuple[str, ...] = ()
    """不计入冲突的离群参照: 它自己与多数参照互相冲突 (见 ``judge_rescue``)."""
    soft_conflict: tuple[Dimension, ...] = ()
    """没有按冲突排除的「软冲突」: 只有演员维度不一致、其余维度都一致 (见 ``_soften_pair``); 共演由共演判定另行处置 (单站的进待审)."""
    softened: dict[str, list[str]] = field(default_factory=dict)
    """各参照比对里没算作冲突的维度与原因 (参照站 -> ``维度:原因``): 再贩 / 再发日期 (``date:reissue``, 片商随之 ``maker:reissue``)、
    参照名单比兜底来源短或只写了名 (``actors:incomplete_list`` / ``actors:short_names``). 留痕用, 不影响判定."""
    outvoted: tuple[str, ...] = ()
    """与兜底结果冲突、但被多数一致的参照压过的参照站 (``_majority_excludes``: 冲突方的独立站点组少于一致方, 或相等而冲突方没有权威锚)."""
    withhold_dates: bool = False
    """兜底结果写的是本片后来的发行日 (``LATER_RELEASE``): 采用, 但发售日 / 配信日不取它 (同再贩页)."""
    reissue: bool = False
    """(fork, Q316) 兜底结果是参照那部片的再贩页 (``identity.reissue_page_of_main``): 采用、不取发售日, 版次按再版 (同聚合时的再贩页)."""

    def basis(self) -> dict[str, Any]:
        """判定依据里值得留痕的部分 (任务结果的兜底站报告与日志用); 没有就是空字典."""
        out: dict[str, Any] = {}
        if self.soft_conflict:
            out["soft_conflict"] = [str(d) for d in self.soft_conflict]
        if self.softened:
            out["softened"] = {k: list(v) for k, v in self.softened.items()}
        if self.outvoted:
            out["outvoted"] = list(self.outvoted)
            out["conflicts_with"] = list(self.conflicts_with)
        if self.discounted:
            out["discounted"] = list(self.discounted)
        if self.supported_by:
            out["supported_by"] = list(self.supported_by)
        if self.reissue:
            out["reissue"] = True
        return out

    def to_exclusion(self) -> RescueExclusion:
        """被丢弃的兜底结果记入任务结果的排除清单 (不是审核项: ``needs_review`` 恒为假)."""
        return RescueExclusion(
            site=self.site,
            main_sites=list(self.references),
            conflicts_with=list(self.conflicts_with),
            dimensions=[str(dim) for dim in self.conflict],
            comparisons={k: {kk: list(vv) for kk, vv in v.items()} for k, v in self.comparisons.items()},
            differences=[],
            needs_review=False,
            reason=str(self.reason) if self.reason is not None else None,
            agree=[str(d) for d in self.agree],
        )


def _non_male_view(view: SiteView, known_male: Collection[str] = ()) -> SiteView:
    """演员维度只看非男优: 兜底来源是来补缺非男优的, 参照里只有男优 (或没有演员) 时这一维不参与 (既不算一致也不算冲突);
    只有双方都有非男优名单且完全不相交才是演员冲突."""
    male = view.male_actors | (view.actors & frozenset(known_male))
    if not male:
        return view
    return dataclasses.replace(view, actors=view.actors - male)


def _independent_support(
    site: str,
    view: SiteView,
    refs: Sequence[SiteView],
    file_duration: FileDuration | None,
    supporters: Sequence[SiteView],
    known_male: Collection[str],
) -> tuple[str, ...]:
    """兜底结果与参照冲突时, 文件证据能不能把它救回来: 它的片长与文件吻合、与它冲突的参照片长都不吻合, 并且至少有一个
    **别的独立来源** (不同站点组、不在参照里) 与它判为同一部片. 只和旧 NFO 吻合不算. 返回支持它的来源, 不成立返回空."""
    if file_duration is None or duration_relation(file_duration, view.runtime) is not DurationRelation.MATCH:
        return ()
    conflicting = [r for r in refs if compare_views(_non_male_view(r, known_male), view).conflict]
    if not clearly_closer(file_duration, view.runtime, [r.runtime for r in conflicting]):
        return ()  # 片长分不出谁对 (120 与 131 分对 130 分的文件容差内都吻合, 要看谁明显更近): 文件时长不是证据
    own_group = site_group(site)
    ref_sites = {r.site for r in refs}
    out = [
        v.site
        for v in supporters
        if v.site not in ref_sites
        and site_group(v.site) != own_group
        and compare_views(_non_male_view(v, known_male), view).relation is Relation.SAME
    ]
    return tuple(dict.fromkeys(out))


def _mgs_edition_conflict(
    site: str,
    view: SiteView,
    refs: Sequence[SiteView],
    agree: tuple[Dimension, ...],
    conflict: tuple[Dimension, ...],
    file_duration: FileDuration | None,
    known_male: Collection[str],
) -> bool:
    """``wayback_mgstage`` 的结果只在片长上与参照冲突、其余维度印证足够、片长又明显更接近文件时放行 (见 ``judge_rescue``)."""
    if site != str(SiteName.WAYBACK_MGSTAGE) or conflict != (Dimension.RUNTIME,):
        return False
    if file_duration is None or duration_relation(file_duration, view.runtime) is not DurationRelation.MATCH:
        return False
    if not corroborated(PairComparison(site, "references", agree, conflict)):
        return False
    conflicting = [r for r in refs if compare_views(_non_male_view(r, known_male), view).conflict]
    return clearly_closer(file_duration, view.runtime, [r.runtime for r in conflicting])


def _outlier_references(
    pairs: Sequence[tuple[SiteView, PairComparison]], known_male: Collection[str]
) -> frozenset[str]:
    """与兜底结果冲突、而自己又与多数「与兜底结果一致」的参照互相冲突的参照 (站名集合).

    例: 兜底来源与 dmm / javbus 判同一部, 只和一个 2021 年再贩页 (日期片商都不同, 本身也与 dmm / javbus 冲突) 冲突 —— 错的是这个
    再贩页, 不是兜底结果. 条件保守: 与兜底结果一致的参照要有至少两个独立站点组, 离群者要与其中严格多数的组冲突, 且本身与其中的
    权威站 (``AUTHORITATIVE_SITES``) 判为不同片; 权威站自己不会被判离群 (一票对一票不免).
    """
    agreeing = [ref for ref, pair in pairs if pair.agree and not pair.conflict]
    groups = {site_group(ref.site) for ref in agreeing}
    if len(groups) < 2:
        return frozenset()
    out: set[str] = set()
    for ref, pair in pairs:
        if not pair.conflict or ref.site in AUTHORITATIVE_SITES:
            continue  # 权威站 (dmm / r18dev / 片商官网) 不会被两个聚合站判成离群: 存疑的权威站说的是另一部片时, 兜底结果就是冲突
        against_views = [
            a
            for a in agreeing
            if compare_views(_non_male_view(a, known_male), _non_male_view(ref, known_male)).conflict
        ]
        if not any(a.site in AUTHORITATIVE_SITES for a in against_views):
            continue  # 离群者本身要与权威锚判为不同片, 光是与几个聚合站冲突不够
        against = {site_group(a.site) for a in against_views}
        if len(against) * 2 > len(groups):
            out.add(ref.site)
    return frozenset(out)


SOFT_ACTOR_MIN_OTHER_DIMENSIONS = 2
"""只有演员不一致时, 其余维度 (日期 / 片长 / 标题 / 片商) 至少要有这么多项正面一致, 才不排除兜底来源 (演员名单只是旁证)."""


def _without_date_conflict(pair: PairComparison) -> PairComparison:
    """再贩 / 再发日期的参照: 日期冲突不算. 片商冲突按 ``identity.compare_views`` 同一规则重算 —— 片商只给日期冲突作佐证, 日期冲突去掉后,
    日期 / 片长有一项一致 (或片商是唯一剩下的冲突) 时片商冲突也不算 (再发常换另一个厂牌发行)."""
    conflict = [d for d in pair.conflict if d is not Dimension.DATE]
    corroborated = bool({Dimension.DATE, Dimension.RUNTIME} & set(pair.agree))
    if Dimension.MAKER in conflict and (corroborated or len(conflict) == 1):
        conflict.remove(Dimension.MAKER)
    return PairComparison(pair.a, pair.b, pair.agree, tuple(conflict), pair.maker_conflict)


def _short_names_of(ref_actors: Iterable[str], own_actors: Iterable[str]) -> bool:
    """参照名单里的每个人都只写了名 (短假名, 不超过 3 字), 并且各是对方名单里某人全名的一部分 (「ひなの」对「香椎ひなの」): 写的是同一批人, 只是没写姓."""
    refs = list(ref_actors)
    owns = list(own_actors)
    return bool(refs) and all(is_short_kana(r) and any(r in o and r != o for o in owns) for r in refs)


def _soften_pair(
    ref: SiteView, view: SiteView, pair: PairComparison, known_male: Collection[str]
) -> tuple[PairComparison, str | None]:
    """把「不算数的演员冲突」从一个参照的比对里去掉: 参照的名单比兜底来源的短 (只列主演 / 合集、素人 / 官方只写一部分人), 名单不完整,
    不相交不说明是另一部片; 或参照只写了名 (``_short_names_of``). 返回 (去掉后的比对, 去掉的原因 ``actors:incomplete_list`` / ``actors:short_names``;
    没去掉为 ``None``). 再贩 / 再发日期另由 ``_without_date_conflict`` 处理."""
    if Dimension.ACTORS not in pair.conflict:
        return pair, None
    ref_actors = _non_male_view(ref, known_male).actors
    own_actors = _non_male_view(view, known_male).actors
    if len(ref_actors) < len(own_actors):
        why = "actors:incomplete_list"
    elif _short_names_of(ref_actors, own_actors):
        why = "actors:short_names"
    else:
        return pair, None
    conflict = tuple(d for d in pair.conflict if d is not Dimension.ACTORS)
    return PairComparison(pair.a, pair.b, pair.agree, conflict, pair.maker_conflict), why


def _majority_excludes(pairs: Sequence[tuple[SiteView, PairComparison]]) -> bool:
    """有冲突的参照够不够排除兜底结果, 逐个冲突维度数独立站点组: 在这一维上与兜底结果冲突的组 (冲突方), 对在这一维上与它一致、且整体没有冲突的组
    (一致方; 这一维没有数据的参照不算支持). 任一维满足其一即排除:

    - 冲突方多于一致方;
    - 两边一样多, 而冲突方里有权威站 (``AUTHORITATIVE_SITES``);
    - 冲突方里有权威站、一致方里没有 (权威锚说是另一部片时, 几个聚合站的一致压不过它, 与 ``_outlier_references`` 同一口径).

    其余 (一致方更多, 或一样多而冲突方只有聚合站) 时冲突不算数: 一个非权威参照的一票不能否决, 冲突站记进 ``RescueVerdict.outvoted``.

    与第三条对称: 权威锚在一致方 (权威参照与兜底结果日期一致、整体没有冲突)、冲突方全是聚合站且只差日期 (连带片商) 时, 日期 / 片商这两维的冲突
    不算数, 不论冲突方有几组 (VDD-001: DMM 存档与 r18dev 同日, javbus、javstash 写了早一年的另一种日期; 聚合站各自抄来的日期压不过 DMM 自己)."""
    date_backed_by_authority = any(
        ref.site in AUTHORITATIVE_SITES and Dimension.DATE in pair.agree and not pair.conflict for ref, pair in pairs
    )
    for dim in dict.fromkeys(d for _, pair in pairs for d in pair.conflict):
        if (
            dim in (Dimension.DATE, Dimension.MAKER)
            and date_backed_by_authority
            and all(
                ref.site not in AUTHORITATIVE_SITES and set(pair.conflict) <= {Dimension.DATE, Dimension.MAKER}
                for ref, pair in pairs
                if dim in pair.conflict
            )
        ):
            continue
        against = [ref for ref, pair in pairs if dim in pair.conflict]
        backing = [ref for ref, pair in pairs if dim in pair.agree and not pair.conflict]
        conflicting = {site_group(ref.site) for ref in against}
        agreeing = {site_group(ref.site) for ref in backing} - conflicting
        auth_against = any(ref.site in AUTHORITATIVE_SITES for ref in against)
        auth_backing = any(ref.site in AUTHORITATIVE_SITES for ref in backing)
        if (
            len(conflicting) > len(agreeing)
            or (len(conflicting) == len(agreeing) and auth_against)
            or (auth_against and not auth_backing)
        ):
            return True
    return False


def _reissue_date_refs(view: SiteView, pairs: Sequence[tuple[SiteView, PairComparison]]) -> frozenset[str]:
    """日期冲突、但参照的日期都比兜底来源的晚、而别的独立站点组 (至少两个) 与兜底来源的日期一致: 这个参照是再发 / 再贩日期 (同片不同发行)."""
    if not view.dates:
        return frozenset()
    agreeing_groups = {site_group(ref.site) for ref, pair in pairs if Dimension.DATE in pair.agree}
    if len(agreeing_groups) < 2:
        return frozenset()
    earliest = min(view.dates)
    return frozenset(
        ref.site for ref, pair in pairs if Dimension.DATE in pair.conflict and ref.dates and min(ref.dates) > earliest
    )


def _forgive_split_references(
    view: SiteView,
    pairs: Sequence[tuple[SiteView, PairComparison]],
    known_male: Collection[str],
    softened: dict[str, list[str]] | None = None,
) -> list[tuple[SiteView, PairComparison]]:
    """(fork) 参照之间本来就不一致的维度 (同一部片: DMM 只剩后来的配信日、镜像留着实体版日期; DVD 与配信片长): 兜底结果 ``view`` 在这一维上与参照 A 一致、
    与参照 B 冲突, 且 A、B 互相印证过 (至少一维一致、不是「不同片」) 时, 不算与 B 冲突. A、B 本身是两部片 (权威站互相对不上) 时照旧算冲突.
    日期一维只原谅 B 的日期都晚于兜底结果的 (B 写的是后来的配信 / 再发日, 口径同 ``_reissue_date_refs``); 兜底结果的日期比 B 晚时照旧算冲突.
    冲突站、冲突维度与比对明细都按去掉之后的记; 去掉的维度记进 ``softened`` (``<维度>:split_reference``) 留痕.

    与 ``_majority_excludes`` 互补: 那里按独立站点组数票, dmm 与 r18dev 同组只算一票, 「DMM 配信日对镜像实体版日期」数不出多数; 这里看的是
    参照之间互相印证过的同一部片各自写了哪种日期 / 片长."""

    def later_date(ref: SiteView) -> bool:
        return bool(ref.dates) and bool(view.dates) and min(ref.dates) > min(view.dates)

    def earlier_date(ref: SiteView) -> bool:
        return bool(ref.dates) and bool(view.dates) and min(ref.dates) < min(view.dates)

    def backed(ref: SiteView, dim: Dimension, *, authority: bool) -> bool:
        return any(
            other is not ref
            and dim in other_pair.agree
            and (not authority or (other.site in AUTHORITATIVE_SITES and not other_pair.conflict))
            and _same_film(ref, other, known_male)
            for other, other_pair in pairs
        )

    out: list[tuple[SiteView, PairComparison]] = []
    for ref, pair in pairs:
        kept: list[Dimension] = []
        notes: list[str] = []
        for dim in pair.conflict:
            if dim is not Dimension.DATE:
                if backed(ref, dim, authority=False):
                    notes.append(f"{dim}:split_reference")
                else:
                    kept.append(dim)
            elif later_date(ref) and backed(ref, dim, authority=False):
                notes.append(f"{dim}:split_reference")
            elif earlier_date(ref) and backed(ref, dim, authority=True):
                # 兜底结果的日期更晚, 但与它同日的是本片的权威参照 (DMM 再上架的日期, 与原发日的参照互相印证过是同一部): 它写的是后来的发行日,
                # 不是另一部片. 不按冲突丢弃, 但它的日期不供值 (``RescueVerdict.withhold_dates``)
                notes.append(f"{dim}:{LATER_RELEASE}")
            else:
                kept.append(dim)
        if notes and softened is not None:
            softened.setdefault(ref.site, []).extend(notes)
        conflict = tuple(kept)
        out.append((ref, pair if conflict == pair.conflict else dataclasses.replace(pair, conflict=conflict)))
    return out


LATER_RELEASE = "later_release"
"""兜底结果的日期是本片后来的发行日 (与它同日的是权威参照, 与原发日的参照互相印证): ``softened`` 里记 ``date:later_release``, 日期不供值."""


def _same_film(a: SiteView, b: SiteView, known_male: Collection[str]) -> bool:
    pair = compare_views(_non_male_view(a, known_male), _non_male_view(b, known_male))
    return bool(pair.agree) and pair.relation is not Relation.DIFFERENT


_TITLE_HOURS = re.compile(r"全\s*([0-9０-９]{1,2})\s*時間")


def _runtime_from_title(view: SiteView) -> bool:
    found = _TITLE_HOURS.search(view.title_text or "")
    return bool(found) and view.runtime == int(found.group(1)) * 60


def judge_rescue(
    site: str,
    meta: MediaMetadata,
    references: Sequence[SiteView],
    known_male: Collection[str] = (),
    file_duration: FileDuration | None = None,
    supporters: Sequence[SiteView] = (),
) -> RescueVerdict:
    """兜底结果 (站 ``site``) 对一组参照站视图的判定.

    各参照分别与它比对 (``identity.compare_views``): 一致维度取并集, 冲突维度取并集. 并集里没有冲突且至少
    ``MIN_AGREE_DIMENSIONS`` 个一致维度才算同一片 (``ACTOR_MATCH_SOURCES`` 的站: 演员一致即可); 一致维度不足是「比不出」, 丢弃.

    (fork) 只有日期一致时, 与同日参照的标题相同 (``identity.title_leads``, 纯汉字标题也比) 补算一项标题一致.

    有冲突时不再是「任一参照冲突就丢弃」: 冲突方的独立站点组要多于一致方, 或一样多而冲突方里有权威锚 (``_majority_excludes``) 才丢弃;
    冲突方是少数时按一致方的一致维度判, 被压过的冲突站记 ``outvoted``. 再贩日期 / 名单不完整等不算数的冲突记 ``softened`` 留痕.
    """
    views = build_views([(site, meta)])
    if not references or not views:
        return RescueVerdict(site, accepted=False, reason=RescueReason.NO_REFERENCE)
    view = _non_male_view(views[0], known_male)
    all_pairs = [(ref, compare_views(_non_male_view(ref, known_male), view)) for ref in references]
    reissue = _reissue_date_refs(view, all_pairs)
    softened: dict[str, list[str]] = {}
    adjusted: list[tuple[SiteView, PairComparison]] = []
    for ref, pair in all_pairs:
        if ref.site in reissue:
            dated = _without_date_conflict(pair)
            softened.setdefault(ref.site, []).extend(
                f"{d}:reissue"
                for d in pair.conflict
                if d in (Dimension.DATE, Dimension.MAKER) and d not in dated.conflict
            )
            pair = dated
        pair, why = _soften_pair(ref, view, pair, known_male)
        if why is not None:
            softened.setdefault(ref.site, []).append(why)
        adjusted.append((ref, pair))
    all_pairs = _forgive_split_references(view, adjusted, known_male, softened)  # (fork)
    withhold = any(f"{Dimension.DATE}:{LATER_RELEASE}" in notes for notes in softened.values())
    outliers = _outlier_references(all_pairs, known_male)
    pairs = [(ref, pair) for ref, pair in all_pairs if ref.site not in outliers]
    agree = tuple(dict.fromkeys(dim for _, pair in pairs for dim in pair.agree))
    conflict = tuple(dict.fromkeys(dim for _, pair in pairs for dim in pair.conflict))
    ref_sites = tuple(ref.site for ref in references)
    comparisons: dict[str, dict[str, list[str]]] = {
        ref.site: {"agree": [str(d) for d in pair.agree], "conflict": [str(d) for d in pair.conflict]}
        for ref, pair in all_pairs
        if pair.agree or pair.conflict
    }
    discounted = tuple(ref.site for ref, _ in all_pairs if ref.site in outliers)
    references = [ref for ref in references if ref.site not in outliers]
    if reissue_page_of_main(views[0], references):
        # (fork, Q316) 同一部片的再贩页 (【期間限定販売】等): 与聚合时 / 离线重算的 ``reissue_of`` 同一套判据, 不按日期冲突丢弃, 发售日不取它.
        return RescueVerdict(
            site,
            accepted=True,
            reason=None,
            agree=agree,
            conflict=conflict,
            references=ref_sites,
            conflicts_with=tuple(ref.site for ref, pair in pairs if pair.conflict),
            comparisons=comparisons,
            discounted=discounted,
            softened=softened,
            withhold_dates=True,
            reissue=True,
        )
    # (fork, Q325) 唯一冲突是片长, 而这一页的片长正是片名里写的总时数 (「全4時間」→240), 标题与日期都对得上: 是站点照片名填的, 不算冲突.
    if (
        conflict == (Dimension.RUNTIME,)
        and {Dimension.TITLE, Dimension.DATE} <= set(agree)
        and _runtime_from_title(views[0])
    ):
        softened.setdefault(site, []).append("runtime:title_hours")
        conflict = ()
    soft: tuple[Dimension, ...] = ()
    if conflict == (Dimension.ACTORS,):
        # 只有演员不一致: 其余维度 (日期 / 片长 / 标题 / 片商) 有足够多项正面一致时不排除, 演员名单只是旁证 (HUNTA-010: 参照只列了一个人; 素人 / 官方短名).
        # 这时「参照里谁说得对」由共演判定处置 (名单之外的人要两个独立站点组都列了才补入, 单站的进待审).
        others = [d for d in agree if d is not Dimension.ACTORS]
        if len(others) >= SOFT_ACTOR_MIN_OTHER_DIMENSIONS:
            soft, conflict = conflict, ()
            agree = tuple(dict.fromkeys(agree))
    if conflict and _mgs_edition_conflict(site, view, references, agree, conflict, file_duration, known_male):
        # MGS 配信版比 DMM 的 DVD 版长 (带特典): 唯一冲突是片长, 其余维度印证足够 (``identity.corroborated``), 且这份存档旧页的片长与文件吻合、
        # 与它冲突的参照片长都不吻合 (``clearly_closer``): 不按冲突丢弃. 片长之外的任何冲突仍丢弃.
        return RescueVerdict(
            site,
            accepted=True,
            reason=None,
            agree=agree,
            conflict=conflict,
            references=ref_sites,
            conflicts_with=tuple(ref.site for ref, pair in pairs if pair.conflict),
            comparisons=comparisons,
            discounted=discounted,
            softened=softened,
            withhold_dates=withhold,
        )
    if conflict and not _majority_excludes(pairs):
        # 冲突的参照是少数 (一致方的独立站点组更多, 或一样多而冲突方没有权威锚): 一个非权威参照的一票不否决; 一致维度只数一致方的
        majority_agree = tuple(dict.fromkeys(d for _, pair in pairs if not pair.conflict for d in pair.agree))
        if len(majority_agree) >= MIN_AGREE_DIMENSIONS:
            return RescueVerdict(
                site,
                accepted=True,
                reason=None,
                agree=majority_agree,
                conflict=conflict,
                references=ref_sites,
                conflicts_with=tuple(ref.site for ref, pair in pairs if pair.conflict),
                comparisons=comparisons,
                discounted=discounted,
                softened=softened,
                withhold_dates=withhold,
                outvoted=tuple(ref.site for ref, pair in pairs if pair.conflict),
            )
    if conflict:
        supported = _independent_support(site, view, references, file_duration, supporters, known_male)
        if supported:
            # 参照 (主群) 这次可能选错了片: 兜底结果与文件时长吻合、又有别的独立来源支持, 不按冲突丢弃 (只和旧 NFO 吻合不算).
            return RescueVerdict(
                site,
                accepted=True,
                reason=None,
                agree=agree,
                conflict=conflict,
                references=ref_sites,
                conflicts_with=tuple(ref.site for ref, pair in pairs if pair.conflict),
                comparisons=comparisons,
                discounted=discounted,
                softened=softened,
                withhold_dates=withhold,
                supported_by=supported,
            )
        return RescueVerdict(
            site,
            accepted=False,
            reason=RescueReason.CONFLICT,
            agree=agree,
            conflict=conflict,
            conflicts_with=tuple(ref.site for ref, pair in pairs if pair.conflict),
            references=ref_sites,
            comparisons=comparisons,
            discounted=discounted,
            softened=softened,
        )
    if not conflict and agree == (Dimension.DATE,):
        # (fork) 只有日期一致、没有冲突: 纯汉字标题不参与 ``compare_views`` 的标题比对, 与同日的参照标题相同时补算标题一致 (SDMS-608「人間家畜牧場」)
        same_title = [ref.site for ref, pair in pairs if Dimension.DATE in pair.agree and title_leads(ref, view)]
        if same_title:
            agree = (*agree, Dimension.TITLE)
            for name in same_title:
                comparisons[name]["agree"].append(str(Dimension.TITLE))
    if len(agree) < (1 if site in ACTOR_MATCH_SOURCES and Dimension.ACTORS in agree else MIN_AGREE_DIMENSIONS):
        reason = RescueReason.UNSURE if comparisons else RescueReason.NO_REFERENCE
        return RescueVerdict(
            site,
            accepted=False,
            reason=reason,
            agree=agree,
            references=ref_sites,
            comparisons=comparisons,
            discounted=discounted,
            softened=softened,
        )
    return RescueVerdict(
        site,
        accepted=True,
        reason=None,
        agree=agree,
        references=ref_sites,
        comparisons=comparisons,
        discounted=discounted,
        softened=softened,
        withhold_dates=withhold,
        soft_conflict=soft,
    )


@dataclass(frozen=True)
class NoReferenceVerdict:
    """没有参照时, 一个兜底结果的判定 (``judge_without_reference``)."""

    key: str
    site: str
    accepted: bool
    basis: str = ""
    """采信的依据: ``peers`` (两个以上独立站点组给出同一部) / ``duration`` (片长与文件吻合加一项正面印证); 没采信为空."""
    agree: tuple[Dimension, ...] = ()
    supporters: tuple[str, ...] = ()
    conflicts_with: tuple[str, ...] = ()
    comparisons: dict[str, dict[str, list[str]]] = field(default_factory=dict)


_CID_IN_URL = re.compile(r"cid=([^/&?]+)")
ARCHIVE_DMM_SITE = "wayback_dmm"


def has_exact_archive_cid(site: str, meta: MediaMetadata, number: str) -> bool:
    """网页存档里的 DMM 原页 (``wayback_dmm``) 且原页网址里的 cid 与番号精确对应: 可当强参照 (一项一致就够凑数).

    只说明「这个 cid 的旧页」对应这个番号; 同番号有多部片 (撞号) 时它仍可能是其中一部, 所以强参照只降低凑数门槛,
    不单独定身份 (仍须有另一个站的正面印证, 或片长与文件吻合), 并且与任何站有冲突维度都不采信.
    """
    if site != ARCHIVE_DMM_SITE or not meta.source_url:
        return False
    found = _CID_IN_URL.search(meta.source_url)
    return found is not None and canonical_number(found.group(1)) == canonical_number(number)


def judge_without_reference(
    items: Sequence[tuple[str, str, MediaMetadata]],
    number: str,
    file_duration: FileDuration | None = None,
    known_male: Collection[str] = (),
) -> dict[str, NoReferenceVerdict]:
    """前两段没有任何可比数据 (主链全落空) 时, 兜底结果之间互相印证; ``items`` 是 (节点键, 站名, 结果).

    旧 NFO 不当参照 (调用方不传). 一个结果被采信 (``accepted``) 满足其一, 且任何情形下都不能与别的站点组有冲突维度占上风:

    - ``peers``: 至少一个**独立站点组** (``site_group``: dmm / r18dev / wayback_dmm 同组) 的结果与它一致, 一致维度 >= ``MIN_AGREE_DIMENSIONS``
      (日期 / 片长 / 演员 / 标题); 其中有 cid 与番号精确对应的存档页 (``has_exact_archive_cid``) 时一项非片长维度一致即可.
      支持的站点组数必须多于有冲突的站点组数.
    - ``duration``: 它的片长与文件实际时长吻合 (``FileDuration.matches``), 且没有任何站点组与它冲突, 另有一项正面印证
      (与某个独立站点组有一项非片长维度一致, 或它是 cid 精确对应的存档页).

    其余一律不采信 (宁缺毋滥), 由调用方记身份待审并留下快照.
    """
    parsed: list[tuple[str, str, SiteView, bool]] = []
    for key, site, meta in items:
        views = build_views([(site, meta)])
        if views:
            parsed.append((key, site, _non_male_view(views[0], known_male), has_exact_archive_cid(site, meta, number)))
    out: dict[str, NoReferenceVerdict] = {}
    for key, site, view, strong in parsed:
        support: dict[str, list[Dimension]] = {}
        opposing: dict[str, tuple[Dimension, ...]] = {}
        positive: set[str] = set()
        comparisons: dict[str, dict[str, list[str]]] = {}
        for other_key, other_site, other, other_strong in parsed:
            if other_key == key or site_group(other_site) == site_group(site):
                continue
            pair = compare_views(other, view)
            if pair.agree or pair.conflict:
                comparisons[other_site] = {
                    "agree": [str(d) for d in pair.agree],
                    "conflict": [str(d) for d in pair.conflict],
                }
            if pair.conflict:
                opposing[site_group(other_site)] = pair.conflict
                continue
            non_runtime = [d for d in pair.agree if d is not Dimension.RUNTIME]
            if non_runtime:
                positive.add(site_group(other_site))
            enough = len(pair.agree) >= MIN_AGREE_DIMENSIONS or (len(non_runtime) >= 1 and (strong or other_strong))
            if enough:
                support.setdefault(site_group(other_site), []).extend(pair.agree)
        agree = tuple(dict.fromkeys(d for dims in support.values() for d in dims))
        conflicts = tuple(
            other_site
            for other_key, other_site, _, _ in parsed
            if other_key != key and site_group(other_site) in opposing
        )
        supporters = tuple(
            other_site
            for other_key, other_site, _, _ in parsed
            if other_key != key and site_group(other_site) in support
        )
        basis = ""
        if support and len(support) > len(opposing):
            basis = "peers"
        elif (
            not opposing
            and file_duration is not None
            and file_duration.matches(view.runtime) is True
            and (strong or positive)
        ):
            basis = "duration"
        out[key] = NoReferenceVerdict(key, site, bool(basis), basis, agree, supporters, conflicts, comparisons)
    for key, site, _meta in items:
        out.setdefault(key, NoReferenceVerdict(key, site, False))
    return out


# 快照里始终保留的键: 番号 (模型必填)、来源网址 / 外部 ID / 存档引用 (描述来源本身, 不是对影片的陈述).
_EVIDENCE_KEEP = frozenset({"number", "source_url", "external_id", "archive"})
_FIELD_KEYS: dict[str, tuple[str, ...]] = {
    str(MetadataField.RELEASE): ("release", "release_physical", "release_digital"),
    str(MetadataField.SCORE): ("score", "score_max", "score_count"),
}
_ACTORS = str(MetadataField.ACTORS)


def written_raw(raw: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """「谁写过这个名字」(旧 NFO 演员筛选) 用的各站快照: 站点原始写法, 兜底站的快照也整份算 (不像 ``evidence_raw`` 只留被采用的字段:
    它没被采用不影响它写过什么); 旧 NFO 自己与被身份核对排除的快照 (另一部片) 不算."""
    return {
        key: dict(snapshot)
        for key, snapshot in raw.items()
        if key.split(":", 1)[0] != "local_nfo" and not _marked_not_held(snapshot)
    }


def _marked_not_held(snapshot: Mapping[str, Any]) -> bool:
    """带有效身份标记且不是「身份未定」(held) 的快照; 标记不是字典 (坏数据) 的按被排除处理."""
    if not is_identity_marked(snapshot):
        return False
    mark = snapshot[IDENTITY_MARK]
    return not (isinstance(mark, Mapping) and mark.get("state") == "held")


def evidence_raw(
    raw: Mapping[str, Mapping[str, Any]],
    field_sources: Mapping[str, str],
    field: str | MetadataField | None = None,
    *,
    rescue_ids: Collection[str] = RESCUE_SOURCE_IDS,
    added_actors: Mapping[str, Sequence[str]] | None = None,
    final_actors: Collection[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """拿「各站快照互相印证」前先过这一道: 兜底站的快照只保留它被采用的字段, 其余剔除; 非兜底站原样.

    兜底站没被采用的字段 (身份核对通过只说明「是同一部」, 不说明它每个字段都可信) 不能给别的字段当证据, 也不能凑够
    「几个站一致」的票数. 被采用 = ``field_sources[字段] == 该键``; 演员被补入 (``added_actors`` 里有该键给出的人, 名单头仍是别的站) 的也算,
    保留的演员只剩被补入的人. 给了 ``field`` 时只看该字段: 兜底站没采用它就整个站不出现.
    快照键带语言后缀时按站名 (去掉后缀) 判兜底站; 快照里带 ``RESCUE_MARK`` 的也是兜底站 (本次任务实际请求的兜底站, 含插件站).
    给了 ``final_actors`` (最终名单的名字) 时, 兜底站保留的演员只剩出现在最终名单里的: 没通过互证的名字不当证据.
    """
    final_keys = {gender_key(n) for n in final_actors} if final_actors is not None else None
    wanted = str(field) if field is not None else None
    out: dict[str, dict[str, Any]] = {}
    for key, snapshot in raw.items():
        if _marked_not_held(snapshot):
            continue  # 被排除 (另一部片) 的快照不当证据; 身份未定 (held) 的仍参与旧 NFO 比对, 让「是不是这部」照常交给裁决
        if not is_rescue_snapshot(key, snapshot, rescue_ids):
            out[key] = dict(snapshot)
            continue
        adopted = {name for name, source in field_sources.items() if source == key}
        added = {name for name, keys in (added_actors or {}).items() if key in keys}
        if added:
            adopted.add(_ACTORS)
        if wanted is not None:
            if wanted not in adopted:
                continue
            adopted = {wanted}
        kept: dict[str, Any] = {k: v for k, v in snapshot.items() if k in _EVIDENCE_KEEP}
        for name in adopted:
            for attr in _FIELD_KEYS.get(name, (name,)):
                if attr in snapshot:
                    kept[attr] = snapshot[attr]
        if added and _ACTORS not in {n for n, src in field_sources.items() if src == key}:
            kept[_ACTORS] = [a for a in snapshot.get(_ACTORS) or [] if _actor_name(a) in added]
        if final_keys is not None and _ACTORS in kept:
            kept[_ACTORS] = [a for a in kept[_ACTORS] or [] if (n := _actor_name(a)) and gender_key(n) in final_keys]
        out[key] = kept
    return out


RESCUE_MARK = "_rescue"
"""聚合结果的 ``raw`` 里, 本次任务实际请求过的兜底来源快照带这个键 (值为真): 下游判断「是不是兜底来源」不必再猜站名清单."""


def is_rescue_snapshot(key: str, snapshot: Mapping[str, Any], rescue_ids: Collection[str] = RESCUE_SOURCE_IDS) -> bool:
    """快照是不是兜底来源的: 带 ``RESCUE_MARK``, 或站名 (去掉语言后缀) 在内置兜底站集合里 (旧快照没有标记)."""
    return bool(snapshot.get(RESCUE_MARK)) or key.split(":", 1)[0] in rescue_ids


def _actor_name(item: object) -> str | None:
    if isinstance(item, Mapping):
        name = item.get("name")
        return name if isinstance(name, str) else None
    return item if isinstance(item, str) else None


# ---------------------------------------------------------------------------------------------------------------------
# 多源交叉验证 (第三段: 全查, 互证, 再采用)
# ---------------------------------------------------------------------------------------------------------------------


class RescueStatus(StrEnum):
    """每个兜底站这一次的结果 (写进任务结果的 ``rescue_report``)."""

    ACCEPTED = "accepted"
    """通过身份核对, 字段已被采用 (``fields`` 里列出)."""
    UNUSED = "unused"
    """通过身份核对, 但它给的字段都没被采用 (已有值 / 与别的来源矛盾落选等)."""
    DISCARDED = "discarded"
    """身份核对没过 (``reason`` 是 ``RescueReason``)."""
    NOT_FOUND = "not_found"
    """存档里没有快照 / 站内查无此片."""
    FAILED = "failed"
    """请求出错."""
    SKIPPED = "skipped"
    """没请求 (``reason``: ``nothing_to_fill`` 允许字段都已有值 / ``no_allowed_fields`` 字段黑名单或锁定字段减光 /
    ``number_routing`` 按番号路由不该查)."""
    TIMEOUT = "timeout"
    """超时 (``reason``): ``fetch_timeout`` 这个站取回用掉的时间 (不含门前排队) 超过 ``RESCUE_TIMEOUT`` 被取消 /
    ``queue_timeout`` 在共享主机门 (存档门等) 前排队超过上限, 一次请求也没发出."""


@dataclass
class RescueSiteReport:
    site: str
    key: str
    status: RescueStatus
    reason: str | None = None
    fields: list[str] = field(default_factory=list)
    queue_seconds: float | None = None
    """在共享主机门 (存档门等) 前排队的秒数; 没排过队为 ``None``. 不计入取回时限."""
    triggers: list[str] = field(default_factory=list)
    """这个站这次为什么被请求 (``RescueTrigger`` 取值); 没请求的站留空, 原因在 ``reason`` (如 ``on_demand_not_triggered``)."""
    basis: dict[str, Any] = field(default_factory=dict)
    """身份核对里值得留痕的依据 (``RescueVerdict.basis``: 软冲突、没算作冲突的维度、被多数压过的冲突站等); 没有为空, 空时不写进结果."""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "triggers": list(self.triggers),
            "site": self.site,
            "key": self.key,
            "status": str(self.status),
            "reason": self.reason,
            "fields": list(self.fields),
            "queue_seconds": self.queue_seconds,
        }
        if self.basis:
            out["basis"] = dict(self.basis)
        if (
            self.status == RescueStatus.FAILED
            and permanent_failure_reason(self.site, "failed", self.reason) is not None
        ):
            out["permanent"] = True  # (fork) 固定失败: 不再自动重试 (``rescue_permanent``), 界面标「固定失败 (原因)」
        return out


class RescueNoteKind(StrEnum):
    SINGLE_SOURCE = "single_source"
    """这个字段 / 演员名单只有一个兜底来源给出, 没有第二个来源印证."""
    ACTORS_CONTRADICT = "actors_contradict"
    """两个以上兜底来源给了非男优名单却没有任何共同的名字: 都不采用."""
    ACTORS_REPLACED = "actors_replaced"
    """点名重刷失败后退回的旧演员名单被兜底取回的新名单换掉: ``values`` 是 {旧名单的来源键: 旧名单里新名单没有的名字}."""
    FIELD_DISAGREEMENT = "field_disagreement"
    """两个以上兜底来源给了这个字段的值但互相不一致: 取了 ``rescue_routes`` 里靠前的 (或多数一致的那一组)."""


def rescue_note(
    kind: RescueNoteKind, field_name: str, values: Mapping[str, Any], chosen: str | None = None
) -> dict[str, Any]:
    """任务结果里的一条第三段提示: ``kind`` / ``field`` / ``values`` (来源键 → 它给的值) / ``chosen`` (采用的来源键)."""
    return {"kind": str(kind), "field": field_name, "sites": list(values), "values": dict(values), "chosen": chosen}


_IMAGE_FIELDS = frozenset({MetadataField.POSTER_URLS, MetadataField.THUMB_URLS, MetadataField.EXTRAFANART})
_COMPARED_SCALARS = frozenset(
    {
        MetadataField.TITLE,
        MetadataField.RELEASE,
        MetadataField.RUNTIME,
        MetadataField.DIRECTORS,
        MetadataField.SERIES,
        MetadataField.STUDIO,
        MetadataField.PUBLISHER,
        MetadataField.PLOT,
        MetadataField.TAGS,
    }
)
_FUZZY_TEXT = frozenset({MetadataField.TITLE, MetadataField.PLOT})


def is_image_field(name: MetadataField) -> bool:
    return name in _IMAGE_FIELDS


def candidate_value(name: MetadataField, data: MediaMetadata) -> str | int | list[str] | None:
    """兜底结果在某个字段上的取值 (空视为没有). 演员只给非男优的名字."""
    match name:
        case MetadataField.TITLE:
            return data.title or None
        case MetadataField.RELEASE:
            return data.release_physical or data.release_digital or data.release or None
        case MetadataField.RUNTIME:
            return data.runtime or None
        case MetadataField.DIRECTORS:
            return [x for x in data.directors if x] or None
        case MetadataField.SERIES:
            return data.series or None
        case MetadataField.STUDIO:
            return data.studio or None
        case MetadataField.PUBLISHER:
            return data.publisher or None
        case MetadataField.PLOT:
            return strip_promo_boilerplate(data.plot)  # (fork) 宣传套话取值时才去, 快照里是原文
        case MetadataField.TAGS:
            return [x for x in data.tags if x] or None
        case MetadataField.POSTER_URLS:
            return [x for x in data.poster_urls if x] or None
        case MetadataField.THUMB_URLS:
            return [x for x in data.thumb_urls if x] or None
        case MetadataField.EXTRAFANART:
            return [x for x in data.extrafanart if x] or None
        case MetadataField.ACTORS:
            return [a.name for a in non_male_actors(data.actors)] or None
        case _:
            return None


def non_male_actors(actors: Iterable[FilmActor]) -> list[FilmActor]:
    return [a for a in actors if a.name and a.gender != ActorGender.MALE]


def _bigram_dice(a: str, b: str) -> float:
    ga = {a[i : i + 2] for i in range(len(a) - 1)}
    gb = {b[i : i + 2] for i in range(len(b) - 1)}
    if not ga or not gb:
        return 1.0 if a == b else 0.0
    return 2 * len(ga & gb) / (len(ga) + len(gb))


def _texts_agree(a: str, b: str, *, fuzzy: bool) -> bool:
    x, y = norm_text(a), norm_text(b)
    if not x or not y:
        return False
    if x == y:
        return True
    if min(len(x), len(y)) >= TITLE_CONTAINMENT_MIN_CHARS and (x in y or y in x):
        return True
    return fuzzy and _bigram_dice(x, y) >= TITLE_AGREE_DICE


def values_agree(name: MetadataField, a: Any, b: Any) -> bool:
    """两个兜底来源给的同一字段的值是否算一致 (日期沿用身份核对的容差, 时长同身份核对, 文本归一后比, 名单看有无交集)."""
    match name:
        case MetadataField.RELEASE:
            x, y = parse_date(str(a)), parse_date(str(b))
            return x is not None and y is not None and abs((x - y).days) <= DATE_AGREE_DAYS
        case MetadataField.RUNTIME:
            if not (isinstance(a, int) and isinstance(b, int)):
                return False
            return abs(a - b) <= max(RUNTIME_TOLERANCE_MINUTES, max(a, b) * RUNTIME_TOLERANCE_RATIO)
        case MetadataField.DIRECTORS | MetadataField.TAGS | MetadataField.ACTORS:
            if not (isinstance(a, list) and isinstance(b, list)):
                return False
            return bool({norm_person_name(i) for i in a} & {norm_person_name(i) for i in b} - {""})
        case _:
            return isinstance(a, str) and isinstance(b, str) and _texts_agree(a, b, fuzzy=name in _FUZZY_TEXT)


class ScalarStatus(StrEnum):
    AGREED = "agreed"
    """至少两个来源一致: 采用其中第一个."""
    SINGLE = "single"
    """只有一个来源给了值."""
    DISAGREED = "disagreed"
    """两个以上来源给了值但没有两个一致: 取 ``rescue_routes`` 里最靠前的; 或多数一致的那一组与别的来源矛盾."""
    UNCHECKED = "unchecked"
    """标签有一致的来源组时不提示组外的分歧 (各站词汇不同)."""


@dataclass(frozen=True)
class ScalarChoice:
    status: ScalarStatus
    order: tuple[str, ...]
    """试用顺序: 被选中的来源在前 (它的值被治理规则 / 乱码拦下时依次试后面的)."""
    supporters: tuple[str, ...]
    """与被选中的来源一致 (含它自己) 的来源."""
    values: dict[str, Any]


def choose_scalar(name: MetadataField, values: Sequence[tuple[str, Any]]) -> ScalarChoice | None:
    """多个兜底来源 (按 ``rescue_routes`` 顺序) 给了同一标量字段的值时, 决定采用谁的.

    n=1: 采用并标「单一来源」. n>=2: 找出彼此一致的最大一组 (同大小取靠前的), 组内至少两个来源 → 采用组内第一个;
    没有两个一致 → 取最靠前的, 标「分歧」. 最大组之外还有别的来源时同样标「分歧」(多数与少数矛盾, 前端能看到).
    """
    if not values:
        return None
    keys = tuple(key for key, _ in values)
    shown = dict(values)
    if len(values) == 1:
        return ScalarChoice(ScalarStatus.SINGLE, keys, keys, shown)
    clusters: list[list[str]] = []
    for key, value in values:
        for cluster in clusters:
            if values_agree(name, shown[cluster[0]], value):
                cluster.append(key)
                break
        else:
            clusters.append([key])
    if name is MetadataField.TAGS:
        best = max(clusters, key=len)
        if len(best) < 2:
            # (fork) 没有两个来源一致: 取最靠前的 (来源顺序清单 A-09), 同别的字段一样记分歧
            return ScalarChoice(ScalarStatus.DISAGREED, keys, (keys[0],), shown)
        # 有一致的组时标签不提示分歧, 但采用值与记录的来源要对得上: 采用一致组的第一个, 来源记整组.
        chosen = best[0]
        return ScalarChoice(ScalarStatus.UNCHECKED, (chosen, *(k for k in keys if k != chosen)), tuple(best), shown)
    best = max(clusters, key=len)  # max 取第一个最大, 即靠前的那组
    if len(best) >= 2:
        chosen = best[0]
        status = ScalarStatus.AGREED if len(clusters) == 1 else ScalarStatus.DISAGREED
        order = (chosen, *(k for k in keys if k != chosen))
        return ScalarChoice(status, order, tuple(best), shown)
    return ScalarChoice(ScalarStatus.DISAGREED, keys, (keys[0],), shown)


@dataclass(frozen=True)
class ActorConsensus:
    adopted: list[tuple[FilmActor, tuple[str, ...]]]
    """采用的演员 (取自第一个给出他的来源) 与给出他的全部来源键."""
    sources: tuple[str, ...]
    """给了非男优名单的来源键 (按请求顺序)."""
    contradict: bool = False
    """两个以上来源给了名单却没有共同的名字."""
    single: bool = False


def consensus_actors(
    lists: Sequence[tuple[str, Sequence[FilmActor]]],
    identity: Mapping[str, ActorEntity] | None = None,  # (fork)
) -> ActorConsensus:
    """通过身份核对的兜底来源里给了非男优名单的 (``lists``, 按请求顺序) 合成采用的名单.

    n=1: 采用该名单 (标单一来源). n>=2: 只采用至少两个来源都有的人 (顺序按第一个出现他的来源, 也就是先按第一个来源的顺序,
    再接只在后面几个来源里共同出现的; 采用的写法取第一个给出他的来源); 没有任何共同的人 → 一个都不采用, 标互相矛盾.
    (fork) 「同一个人」按 ``actor_merge.person_keys`` 比: 写法 (``gender_key``、括号别名) 或演员库里唯一命中的同一实体
    (``identity``, 名字 -> 实体; 同名多人没有 id, 不算); 不给 ``identity`` 时只比写法.
    """
    given = [(key, non_male_actors(actors)) for key, actors in lists]
    given = [(key, actors) for key, actors in given if actors]
    sources = tuple(key for key, _ in given)
    strong = [(key, actors) for key, actors in given if not corroborate_only(key)]  # (fork)
    if not strong:
        return ActorConsensus([], sources)
    keys_of = person_keys(identity or {})
    if len(strong) == 1:
        # (fork) 佐证站只给这份名单里的人加来源, 不缩小也不扩大名单
        key, actors = strong[0]
        adopted: list[tuple[FilmActor, tuple[str, ...]]] = [
            (
                a,
                (
                    key,
                    *(
                        other
                        for other, listed in given
                        if corroborate_only(other) and any(keys_of(a.name) & keys_of(b.name) for b in listed)
                    ),
                ),
            )
            for a in actors
        ]
        return ActorConsensus(adopted, sources, single=all(len(keys) == 1 for _, keys in adopted))
    seen: list[tuple[FilmActor, list[str], set[str]]] = []
    for key, actors in given:
        for item in actors:
            item_keys = keys_of(item.name)
            entry = next((e for e in seen if e[2] & item_keys), None)
            if entry is None:
                seen.append((item, [key], set(item_keys)))
                continue
            entry[2].update(item_keys)
            if key not in entry[1]:
                entry[1].append(key)
    adopted = [(item, tuple(keys)) for item, keys, _ in seen if len(keys) >= 2]
    return ActorConsensus(adopted, sources, contradict=not adopted)


# ---------------------------------------------------------------------------------------------------------------------
# 共演补充 (名单不空但漏了人: 多个独立来源列了、主名单没有的非男共演)
# ---------------------------------------------------------------------------------------------------------------------


class CostarStatus(StrEnum):
    ADOPTED = "adopted"
    """至少两个独立来源 (站点组) 列了 (或用户采纳了), 已补进名单."""
    SOURCE_GONE = "source_gone"
    """用户采纳了, 但这次各来源里都找不到他 (来源已不再列), 没补进名单."""
    WITHDRAWN = "withdrawn"
    """(fork) 不收并结案 (依据见 ``CostarReason``); 行保留, 人工可采纳翻案."""
    PENDING = "pending"
    """没补, 等人看 (``CostarReason`` 说明为什么定不下)."""


class CostarReason(StrEnum):
    SINGLE_SOURCE = "single_source"
    """只有一个独立来源列了他."""
    IDENTITY_AMBIGUOUS = "identity_ambiguous"
    """名字在演员库里对应多个互不相干的实体 (同名异人), 本片证据 (演员页作品列表, ``actor_merge.settle_by_film_pages``) 也定不下是谁.
    只有一个站点组列了时不补、进待审; 两个以上独立站点组都列了时 ``judge_costar`` 判补入 (``ADOPTED``), 名字照补进名单, 引擎另记一条
    ``PENDING`` 的指认待审 (人已在名单里, 问的是挂哪个实体: 采纳 = 认可落库挂到的实体, 撤回 = 不是这个人、之后不再补). 主名单里各站写法不同、
    又定不出实体的人 (``ActorMerge.unsettled``) 同样记这条指认待审."""
    IDENTITY_SUSPECT = "identity_suspect"
    """演员库里这个人的站点结果身份核对 (Q108) 都不通过 (suspect / foreign), 不能当作是这个人."""
    DUPLICATE_SUSPECT = "duplicate_suspect"
    """旧 NFO 里的这个人与网上名单里的某人疑似是同一人 (只有演员库别名表或比对键撞上, 没有强证据), 最终名单先只写网上的写法;
    采纳 = 他是另一个人, 补进名单; 撤回 = 确是同一人."""
    # (fork) 出演名单收尾裁定 (``aggregate/cast_ruling.py``) 的依据
    OFFICIAL_COMPLETE = "official_complete"
    """``WITHDRAWN``: 官方名单完整且人数对上 (片名写明的人数), 里面没有她."""
    MIRROR_ONLY = "mirror_only"
    """``WITHDRAWN``: 有官方名单, 只有 javbus 列了她 (抄 DMM, 不算独立组)."""
    SAME_PERSON = "same_person"
    """``WITHDRAWN``: 是名单里某人的另一种写法 / 旧名."""
    REPLACED_BY_FULL_NAME = "replaced_by_full_name"
    """``WITHDRAWN``: 官方只写名, 名单已换成全名."""
    UNVERIFIED_CREDIT = "unverified_credit"
    """官方署名查无其人 (化名 / 角色名): ``ADOPTED`` 是换上的真人, ``WITHDRAWN`` 是被换掉的署名."""
    ACTOR_PAGES = "actor_pages"
    """``ADOPTED``: 影片来源都没列, 身份核对过的演员资料页作品表有本片, 没有反证."""
    PAGE_UNVERIFIED = "page_unverified"
    """``PENDING``: 演员页列了本片, 但那一页的身份没核对过 (不是 ``accepted`` 且 ``confirmed``), 不自动补."""
    PAGE_COUNTER = "page_counter"
    """``PENDING``: 演员页列了本片, 但有反证 (``aggregate/cast_counter.py``), 依据里写明是哪一条."""
    PAGE_UNMATCHED = "page_unmatched"
    """``PENDING``: 演员页列了本片, 但认不出那一条是不是本片 (``aggregate/page_film.py``), 不自动补."""
    PAGE_UNMATCHED_LISTED = "page_unmatched_listed"
    """``PENDING``: 她当初凭资料页补进了名单, 这次认不出那一条是不是本片、或有反证 (依据里写明哪一条)、或本片早于她最早的作品:
    (fork, Q517、Q567) 撤下, 由用户定 (采纳 = 补回). 重算时仍认她原在名单上 (``db/repos/costars.page_listed``)."""
    LIST_BACKED = "list_backed"
    """``ADOPTED``: 同一份名单过半已由本人资料页证实, 整份采用 (她自己的作品表没列本片)."""
    MIRROR_UNCHECKED = "mirror_unchecked"
    """``PENDING``: 只有 javbus 在官方之外写了她, 素人百科没取到这部片或是总集编, 定不了."""
    BEFORE_DEBUT = "before_debut"
    """``PENDING``: 演员页列了本片, 但本片早于她最早的作品."""
    OTHER_FILM = "other_film"
    """``WITHDRAWN``: 资料页来的候选, 列的是同番号的另一部片 (另一部片的资料页条目或被排除来源的名单), 依据写明哪一条."""
    NO_LONGER_CONFLICT = "no_longer_conflict"
    """``WITHDRAWN``: 重算后不再有这条."""
    SUPERSEDED = "superseded"
    """``WITHDRAWN``: 被同一人的新一条替代."""
    UNREVOKED = "unrevoked"
    """``WITHDRAWN``: 用户撤销了撤回."""
    APPROVED = "approved"
    """``ADOPTED`` / ``SOURCE_GONE`` 的原因: 用户在待审里采纳的."""
    PREVIOUSLY_LISTED = "previously_listed"
    """库里原来有她、这次的名单没有, 来源 (含兜底站) 的快照列了她: 没有无声丢掉, 记待审 (``PENDING``) 由人定要不要补回."""
    IDENTITY_CONFIRMED = "identity_confirmed"
    """``ADOPTED`` 的原因: 只有一个站点组列了, 但演员库里这个人在另一个站的演员页作品列表里有本片 (身份核对 accepted)."""
    PROFILE_BACKED = "profile_backed"
    """(fork) ``ADOPTED`` 的原因: 只有一个站点组列了, 但这个人在演员库里不是占位 (有资料 / 头像 / 作品; 或身份核对确认、只是证实的演员页与列了她的来源同属一个站点组), 没有同名多人、也没有身份核对不通过
    (用户 12-18 #9: 只有一个信息源, 不是占位、不与别的来源冲突就可以用; 官方名单没列她不算反证). 依据 (来源与演员库资料) 记在共演记录里, 可撤回."""
    MALE_PROTECTED = "male_protected"
    """(fork) 别的影片里有男优证据, 但他带变性者标记 (演员库 performer_flag / 名字带 ``[TS]``) 或本片是变性题材: 不当男优去掉, 转待审."""
    REFERENCE_ONLY = "reference_only"
    """(fork) 只有 JavLibrary 一个站点组列了他: 它的演员栏只作参考 (用户 12-18: 「可以做一个参考」), 不算独立来源, 另一个站也列出才补."""
    TS_SIGNAL = "ts_signal"
    """(fork) 来源 / 演员库 / 题材里带变性者 (TS) 信号: 不自动补进名单 (用户 12-18: 「有可能有TS, 需要注意」), 由人确认."""
    COUNT_MISMATCH = "count_mismatch"
    """(fork) 只有一个站点组列了、本可补入, 但片名写了出演人数, 补入后名单的人数与片名对不上 (用户 12-20): 不补, 待审; 人数对上才补."""
    OFFICIAL_COUNT_MATCHED = "official_count_matched"
    """(fork) 官方名单没列他, 而官方名单的人数正好等于片名写的出演人数 (用户 12-20: 总人数对上就按官方的来): 不写入名单, 待审 (身份确认过的也一样); 依据是官方名单与片名人数."""
    POSSIBLE_RENAME = "possible_rename"
    """(fork) 兜底来源列了他, 但给出他的每一组里他都与名单上没对上的人人数相等, 被当成那人的改名 / 别名差异 (``ExtraCostar.renamed_from``):
    是另一个人还是同一人的另一种写法定不下, 不补, 待审 (原来不留记录; HJMO-333 这类演员因此没挂上作品)."""
    TITLE_NAMED = "title_named"
    """(fork) ``ADOPTED``: 只有一个站点组列了、官方名单没列她, 但片名直接写了她的名字 (清单 B-26 的「别的证据」)."""
    WIKI_LISTED = "wiki_listed"
    """(fork) ``ADOPTED``: 官方名单只是素人百科名单的一部分, 多出来的人按素人百科取 (清单 R-02), 没有疑点与反证.
    库里查不到的人还要署名带来源的人物编号 (只有名字不算确认是真人)."""
    ERA_MISMATCH = "era_mismatch"
    """(fork) ``PENDING``: 单一来源署名, 演员库里有她, 但本片发行日与她已知作品的年代对不上 (``single_source.off_era``)."""
    SINGLE_SOURCE_NO_CONFLICT = "single_source_no_conflict"
    """(fork) 名单为空、现有兜底链都查过、只有一个来源给了他 (演员库里也没确认), 没有任何冲突: 采用 (用户 12-27「如果没有更多的信息源,
    也没有冲突的, 那就应该判定」). 只由 ``engine._screen_single_source_cast`` 给出."""
    SAME_SEAT = "same_seat"
    """(fork) ``PENDING``: 两个站点组各自单独写了一个名字、互不出现在对方名单里, 名单人数装不下两位 (``single_source.contested_seats``)."""
    SHORT_NAME = "short_name"
    """(fork) 只有一个站点组列了、名字很短 (只有假名且不超过 3 字, 或只有一个单名): 演员库按名字只命中一个实体也可能是素人同名, 不直接补."""


class CostarIdentity(StrEnum):
    """候选共演的身份核对结果 (``db.repos.costars.costar_identity_check``)."""

    CONFIRMED = "confirmed"
    SUSPECT = "suspect"
    UNKNOWN = "unknown"
    PROFILED = "profiled"
    """(fork) 演员库里只有一个实体, 不是占位 (有资料 / 头像 / 作品), 身份核对没有不通过 (``costar_identity_check``)."""
    ESTABLISHED = "established"
    """(fork) 在 ``PROFILED`` 之上: 演员库实体有资料项, 且在库里出演 (只数网上来源列出的作品, 不含本片) 至少 ``ESTABLISHED_MIN_FILMS`` 部;
    名字再短也不会是同名的另一个人, 不受短名规则限制 (``rescue.judge_costar``)."""
    MALE = "male"
    """(fork) 别的影片里有明确的男优证据 (``costar_male_names``): 不记待审, 直接不收."""


ESTABLISHED_MIN_FILMS = 5
"""演员库实体有资料、且在库里出演不少于这么多部 (不含本片、只数网上来源列出的作品) 时, 短名规则不再把她挡进待审."""

MIN_COSTAR_GROUPS = 2
"""补进名单所需的独立来源 (站点组) 数."""

SINGLE_SOURCE_ADOPTIONS = frozenset(
    {
        CostarReason.IDENTITY_CONFIRMED,
        CostarReason.PROFILE_BACKED,
        CostarReason.SINGLE_SOURCE_NO_CONFLICT,
        CostarReason.TITLE_NAMED,  # (fork)
        CostarReason.WIKI_LISTED,  # (fork)
    }
)
"""``ADOPTED`` 的原因里「只有一个站点组列了」的几种 (演员页作品列表有本片 / 演员库资料撑着 / 名单为空时没有冲突): 片名写了人数时补入后
名单人数必须对上 (``aggregate/cast_count.py``)."""

REFERENCE_ONLY_GROUPS = frozenset({"javlibrary"})
"""(fork) 只作参考的站点组: 单独列出一个人不构成补进名单的来源 (``CostarReason.REFERENCE_ONLY``); 别的站点组也列了才算数."""

NOT_ENOUGH_ALONE_GROUPS = REFERENCE_ONLY_GROUPS | CORROBORATE_ONLY_SITES
"""(fork) 单独列出一个人不能把她补进名单的站点组: 参考站与出演者只作佐证的站 (清单 A-39). 几个这样的站一起列也不算数 (Q408)."""

INDEPENDENT_WORKS = "independent_works"
"""(fork, Q563) ``costar_identity_check`` 在 ``profiled`` / ``established`` 的站名里附带的记号 (不是站名): 演员库里她别的影片的名单
来自独立来源 (不是参考 / 佐证站, 也不是旧 NFO), 即 JavLibrary 之外也有来源署她的作品."""

_KANA = re.compile(r"^[\u3040-\u309f\u30a0-\u30ffー]+$")
_CJK = re.compile(r"^[\u3400-\u9fff]+$")
_LATIN_WORD = re.compile(r"^[A-Za-z][A-Za-z'.-]*$")


def is_short_costar_name(name: str) -> bool:
    """(fork) 名字太短、素人常见: 只有假名且不超过 3 字, 或汉字不超过 2 字的单名, 或一个拉丁单词. 带空格 / 分隔点的完整姓名不算.

    括号别名、``[TS]`` 之类标记先去掉再判; 只比规范名, 不看别名."""
    canonical, _ = split_actor_aliases(normalize_actor_name(costar_display_name(name)))
    core = canonical.strip()
    if not core:
        return False
    if _KANA.fullmatch(core):
        return len(core) <= 3
    if _CJK.fullmatch(core):
        return len(core) <= 2
    return bool(_LATIN_WORD.fullmatch(core))


def judge_costar(
    extra: ExtraCostar,
    identity: CostarIdentity = CostarIdentity.UNKNOWN,
    *,
    approved: bool = False,
    confirmed_by: Collection[str] = (),
    ts_signal: bool = False,
    ts_film: bool = False,
    empty_cast: bool = False,
    official_listed: bool = True,
    doubt: CostarReason | None = None,
    off_era: bool = False,
    backing: CostarReason | None = None,
) -> tuple[CostarStatus, CostarReason | None]:
    """一个主名单之外的非男共演: 用户采纳过的直接补; 否则身份对得上且至少两个站点组都列了才补; 只有一个站点组列了的, 演员库里这个人不是占位
    (``PROFILED``) 就补并记依据 (``profile_backed``), 是占位 / 演员库里没有就进待审. 官方名单没列这个人不算反证.

    身份定不下 (同名多人、或站点结果身份核对不通过) 优先于来源数. 身份核对为 ``CONFIRMED`` 时, 演员页作品列表 (``confirmed_by``,
    站名) 里有本片的那些站, 只要不属于已列了他的站点组, 就多算一个独立来源: 一个站点组列了、另一个站的演员页也有本片, 即补入.

    (fork) 单一来源补入 (``PROFILE_BACKED``) 三条限制: 只有 JavLibrary 或 HMV 列了不算 (``REFERENCE_ONLY``, 前者的演员栏只作参考, 后者只作佐证); 名字很短的
    (``SHORT_NAME``, 素人常见短名会挂到同名职业演员上) 进待审; 个人级信号 ``ts_signal`` (名字标记 / 来源演员标记 / 演员库变性者标记) 为真时一律不自动补
    (``TS_SIGNAL``, 用户采纳的除外); 片级信号 ``ts_film`` (本片是变性题材) 只挡单一来源补入, 两个站点组都列了、或身份核对确认的不受它影响.

    (fork, Q563, 用户 12-31) 只有 JavLibrary 列了的人: 演员库确认真实存在 (``PROFILED`` / ``ESTABLISHED``) 且她别的作品独立来源也署她
    (``confirmed_by`` 带 ``INDEPENDENT_WORKS``) 时, 按单一来源补入的同一套限制判; 否则 ``REFERENCE_ONLY``. HMV 单列照旧待审.

    (fork) ``empty_cast``: 影片名单为空、没有别的来源 (用户 12-27): 没有冲突就补. 演员库里没确认 (``UNKNOWN``) 不算冲突, 记
    ``SINGLE_SOURCE_NO_CONFLICT`` (资料站作品表缺本片也给 ``UNKNOWN``, 同样不算); 短名只要演员库里不是几个人重名也补. 冲突 (重名 / 反证 / 变性信号 / 只有参考站) 照旧待审.

    (fork) ``official_listed``: 本片有官方名单 (``single_source.has_official_list``). 没有官方名单时, 名单不空也按「单一来源没有冲突就采用」
    (用户 12-27): ``UNKNOWN`` 同样补, 但短名照旧待审. 有官方名单而它没列这个人时要另有证据 (清单 B-26), ``UNKNOWN`` 仍待审.
    ``doubt``: 可能是曾用名 / 认错了人 (``single_source.single_source_doubt``); ``off_era``: 年代对不上. 单一来源且身份核对没有确认本片时按它们待审.
    ``backing``: 官方名单没列她时片名 / 素人百科给的别的证据 (``single_source.other_evidence``). 库里查不到的人: 片名写了她 (``TITLE_NAMED``)
    就补; 素人百科列了她 (``WIKI_LISTED``) 时署名还要带来源的人物编号 (``FilmActor.source_person_id``), 否则待审.
    """
    if approved:
        return CostarStatus.ADOPTED, CostarReason.APPROVED
    if extra.ambiguous and len(extra.groups) < MIN_COSTAR_GROUPS:
        return CostarStatus.PENDING, CostarReason.IDENTITY_AMBIGUOUS
    if identity is CostarIdentity.SUSPECT:
        return CostarStatus.PENDING, CostarReason.IDENTITY_SUSPECT
    if ts_signal:
        return CostarStatus.PENDING, CostarReason.TS_SIGNAL
    if len(extra.groups) >= MIN_COSTAR_GROUPS and not set(extra.groups) <= NOT_ENOUGH_ALONE_GROUPS:  # (fork, Q408)
        # 两个以上独立站点组都列了这个名字: 名单里要有它. 名字在演员库里对应多个实体 (同名异人) 只是「挂到哪个实体」定不下, 不是「补不补」
        # 定不下: 补入并留 ``IDENTITY_AMBIGUOUS`` 的原因, 引擎据此另记指认待审 (``PENDING``), 实体由人在待审里指认
        return CostarStatus.ADOPTED, CostarReason.IDENTITY_AMBIGUOUS if extra.ambiguous else None
    if (
        identity is CostarIdentity.CONFIRMED
        and extra.groups
        and {site_group(site) for site in confirmed_by if site != INDEPENDENT_WORKS} - set(extra.groups)
    ):
        return CostarStatus.ADOPTED, CostarReason.IDENTITY_CONFIRMED
    # (fork) 身份核对确认 (``CONFIRMED``) 但证实本片的演员页与列了她的来源同属一个站点组 (sougouwiki 的演员页与作品表): 不多算独立来源,
    # 按单一来源补入的口径判 (确认比 ``PROFILED`` 更强: 演员页作品表里就有本片, 短名不再当同名的另一个人).
    known = identity in (CostarIdentity.CONFIRMED, CostarIdentity.PROFILED, CostarIdentity.ESTABLISHED)
    # (Q565) 署名带来源的人物编号的是有据可查的真人: 单一来源、没有反证就采用
    linked = extra.actor.source_person_id is not None
    unbacked = identity is CostarIdentity.UNKNOWN and (
        empty_cast or not official_listed or backing is not None or linked
    )
    if (known or unbacked) and extra.groups:
        if ts_film:
            return CostarStatus.PENDING, CostarReason.TS_SIGNAL
        # (fork, Q408 / Q563) 全是参考 / 佐证站: 只有 JavLibrary 列的人, 演员库确认过且她的作品别的来源也署她才往下判
        reference_backed = bool(set(extra.groups) & REFERENCE_ONLY_GROUPS) and INDEPENDENT_WORKS in confirmed_by
        if set(extra.groups) <= NOT_ENOUGH_ALONE_GROUPS and not (known and reference_backed):
            return CostarStatus.PENDING, CostarReason.REFERENCE_ONLY
        if not empty_cast and identity is not CostarIdentity.CONFIRMED and is_short_costar_name(extra.actor.name):
            if identity is CostarIdentity.PROFILED:
                return CostarStatus.PENDING, CostarReason.SHORT_NAME
            if identity is CostarIdentity.UNKNOWN:  # 库里查不到的短名: 照旧记单一来源
                return CostarStatus.PENDING, CostarReason.SINGLE_SOURCE
        if identity is not CostarIdentity.CONFIRMED:
            if off_era:
                return CostarStatus.PENDING, CostarReason.ERA_MISMATCH
            if doubt is not None:
                return CostarStatus.PENDING, doubt
        if known:
            return CostarStatus.ADOPTED, CostarReason.PROFILE_BACKED
        by_backing = backing if official_listed and not empty_cast else None
        # (fork) 官方名单没列、库里认不出的人, 只有名字的素人百科名单不足以确认是真人女演员 (清单 R-02 / B-25, 用户 12-28 B-12):
        # 要身份核对过 (上面的 ``known``) 或署名带来源的人物编号
        if by_backing is CostarReason.WIKI_LISTED and extra.actor.source_person_id is None:
            return CostarStatus.PENDING, CostarReason.SINGLE_SOURCE
        return CostarStatus.ADOPTED, by_backing or CostarReason.SINGLE_SOURCE_NO_CONFLICT
    return CostarStatus.PENDING, CostarReason.SINGLE_SOURCE


def costar_entry(extra: ExtraCostar, status: CostarStatus, reason: CostarReason | None) -> dict[str, Any]:
    """任务结果与第二层记录里的一条共演: 名字、处置、原因、给出他的来源键 / 站点组 / 各来源里的写法."""
    return {
        "name": costar_display_name(extra.actor.name),  # (fork) 「现名（旧名）」只显示现名, 各来源的原写法在 written 里
        "status": str(status),
        "reason": str(reason) if reason is not None else None,
        "sources": list(extra.sources),
        "groups": list(extra.groups),
        "written": dict(extra.written),
    }
