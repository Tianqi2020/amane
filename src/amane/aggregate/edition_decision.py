"""(fork) 版次: 各站快照是哪个版次、用户文件是哪个版次, 商品级字段只从与文件同版次的快照取.

纯函数. 同一部片有普通版、AI 重制、再版、MGS / DMM 特典版、分割版...; 作品级字段 (简介、标签、演员、导演、系列) 跨版次取没有问题,
商品级字段 (标题里的版次标记、发售日、片长、片商、发行商、封面、剧照、预告) 必须同版次, 否则会出现「文件是原版、标题与海报却是
【AIリマスター】」(SDMS-491)、「文件是 MGS 特典版、标题却取了 DMM 普通版」(ABF-164)、「原版 177 分、标题却取了【再販】」(SVVRT-052).

快照定版次 (``snapshot_kind``), 依据按强弱: 来源自己标的 ``edition`` > 标题标记 > 商品编号后缀 (图片地址里的 cid) > 与其余快照比
(片长比普通版长 / 短出一截、实体发售日比同作品最早的实体日晚一年以上; 配信日与没声明种类的 release 不参与). 「豪華版」「完全版」只有站间有的写有的没写时才算版次标记.

文件定版次 (``file_kind``): 文件名标记 (``-V`` / ``SP``) > 片长 (比普通版长 = 特典版, 短 = 分割版) > 分辨率 (原版是标清的年代, 文件
达到 1080p 才算重制). 判不准 (如原版与重制片长相同又拿不到分辨率) 返回 ``None``: 调用方按普通版取、并记「版次待定」.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from statistics import median
from typing import TYPE_CHECKING

from ..crawlers.editions import (
    EditionBasis,
    EditionKind,
    cid_edition_kind,
    image_cid,
    late_enough_for_reissue,
    marker_kind,
    source_edition,
    special_marker,
    url_format_kind,
)
from ..crawlers.models import MediaMetadata
from .actor_merge import site_group
from .identity import parse_date
from .release_dates import has_reissue_suffix

LENGTH_TOLERANCE_RATIO = 0.05
LENGTH_TOLERANCE_MINUTES = 3
LATE_RELEASE_DAYS = 365
"""发售日比同作品最早日期晚这么多天以上: 再版."""
SD_ERA_LAST_YEAR = 2012
"""这一年及以前发售的原版是标清 (DVD) 画质: 文件达到 ``HD_HEIGHT`` 才算重制."""
HD_HEIGHT = 1080
UHD_HEIGHT = 2160
"""4K 文件: 正常发售的原版没有这个分辨率, 视为重制."""

_DELUXE = re.compile(r"豪華版|完全版|完全保存版|ディレクターズカット")

_NFO_SITE = "local_nfo"

UNDECIDED_REMASTER = "remaster"
"""版次待定: 有 AI 重制版快照, 文件名 / 片长 / 分辨率分不出文件是原版还是重制."""
UNDECIDED_NO_MATCH = "runtime_mismatch"
"""版次待定: 文件比普通版长出一截, 又与特典版等非普通版快照的片长都对不上."""

PRODUCT_KINDS = frozenset(EditionKind)

if TYPE_CHECKING:
    from ..config import VideoInfoConfig


@dataclass(frozen=True)
class EditionTolerance:
    """文件片长与商品片长的版次容差 (设置 ``video_info.edition_tolerance_*``): 分钟数与比例取较大者.
    引擎判版次与「版次冲突待审」共用同一个."""

    percent: float = LENGTH_TOLERANCE_RATIO * 100
    minutes: float = LENGTH_TOLERANCE_MINUTES

    @classmethod
    def from_settings(cls, video_info: VideoInfoConfig) -> EditionTolerance:
        return cls(video_info.edition_tolerance_percent, video_info.edition_tolerance_minutes)

    def of(self, reference: float) -> float:
        return max(self.minutes, reference * self.percent / 100)


DEFAULT_TOLERANCE = EditionTolerance()


@dataclass(frozen=True)
class EditionFacts:
    """用户文件的版次判定所需事实 (都可能缺)."""

    seconds: float | None = None
    height: int | None = None
    name: str | None = None
    tolerance: EditionTolerance = DEFAULT_TOLERANCE


@dataclass
class EditionDecision:
    kinds: dict[str, EditionKind] = field(default_factory=dict)
    """每个快照 (缓存键) 的版次."""
    target: EditionKind = EditionKind.STANDARD
    """商品级字段取哪个版次的快照."""
    undecided: bool = False
    """挑不准 (按普通版取): 记「版次待定」."""
    undecided_reason: str = ""
    """版次待定的原因: ``UNDECIDED_REMASTER`` (分不出原版与 AI 重制) 或 ``UNDECIDED_NO_MATCH`` (文件片长与各版本都对不上)."""
    basis: str = ""
    demoted: set[str] = field(default_factory=set)
    """版次与 ``target`` 不同的快照 (商品级字段排到最后)."""


_PRODUCT_PAGE_SITES = frozenset({"dmm", "wayback_dmm"})
"""快照就是一件商品的详情页的站: 蓝光 / 租赁的标题标记只对它们算版次."""


def _runtime_gap(runtime: int, reference: float) -> float:
    return runtime - reference


def _tolerance(reference: float) -> float:
    """来源之间互比片长的容差 (``snapshot_kinds``); 文件与来源比用设置里的 ``EditionFacts.tolerance``."""
    return DEFAULT_TOLERANCE.of(reference)


def evidence_snapshots(snapshots: Mapping[str, MediaMetadata]) -> dict[str, MediaMetadata]:
    """能当日期证据的快照: 旧 NFO (``local_nfo``) 不是可靠来源, 它的日期不参与版次判定."""
    return {key: data for key, data in snapshots.items() if key.split(":", 1)[0] != _NFO_SITE}


def _earliest(snapshots: Mapping[str, MediaMetadata]) -> date | None:
    days = [
        d
        for data in evidence_snapshots(snapshots).values()
        for value in (data.release_physical, data.release_digital, data.release)
        if (d := parse_date(value)) is not None
    ]
    return min(days) if days else None


def _earliest_physical(snapshots: Mapping[str, MediaMetadata]) -> date | None:
    """各快照声明的实体发售日里最早的 (至少两个快照有实体日才有比较的意义)."""
    days = [
        d for data in evidence_snapshots(snapshots).values() if (d := parse_date(data.release_physical)) is not None
    ]
    return min(days) if len(days) >= 2 else None


def _deluxe_flags(snapshots: Mapping[str, MediaMetadata]) -> dict[str, bool]:
    """「豪華版」「完全版」只有站间有的写有的没写才算版次标记."""
    marked = {key: bool(_DELUXE.search(data.title or "")) for key, data in snapshots.items()}
    if all(marked.values()) or not any(marked.values()):
        return dict.fromkeys(snapshots, False)
    return marked


def _reissue_by_suffix_and_date(key: str, snapshots: Mapping[str, MediaMetadata]) -> bool:
    """DMM 商品图的 cid 带再版后缀 (``so`` 等), 且它的日期比别的站 (或它自己的配信日) 晚一年以上: 再版. 单凭后缀不判 (B10 C2)."""
    data = snapshots[key]
    if not has_reissue_suffix(key, data):
        return False
    own = parse_date(data.release_physical) or parse_date(data.release_reissue) or parse_date(data.release)
    others = [parse_date(data.release_digital)]
    for other_key, other in evidence_snapshots(snapshots).items():
        if other_key != key:  # 同组的镜像 (r18dev) 也是原版的证据, 只排除自己
            others += [parse_date(other.release_physical), parse_date(other.release_digital), parse_date(other.release)]
    return late_enough_for_reissue(own, others)


def _own_release_is_early(data: MediaMetadata, earliest: date) -> bool:
    """快照自己声明的配信日并不比同作品最早的实体日晚一年: 它的实体日只是同一商品后来出的 DVD (DMM 的 DVD 页同时给配信日与实体日),
    不是再版 (GAJK-001 / MDBK-222 / PKPD-035: 配信 2022、DVD 2023~2025, 内容与片长同原版)."""
    digital = parse_date(data.release_digital)
    return digital is not None and (digital - earliest).days < LATE_RELEASE_DAYS


def _typical_runtime(runtimes: Sequence[int]) -> float:
    """(fork, Q513) 片长中位数, 明显偏离的不算: 不到其他来源 (中位数) 一半的一份异常短的片长会把中位数拉偏, 版本就判错."""
    kept = [
        r for i, r in enumerate(runtimes) if len(runtimes) < 2 or r >= median([*runtimes[:i], *runtimes[i + 1 :]]) / 2
    ]
    return median(kept or runtimes)


def snapshot_kinds(snapshots: Mapping[str, MediaMetadata], *, deluxe_titles: bool = True) -> dict[str, EditionKind]:
    """各快照 (缓存键) 的版次. (fork) ``deluxe_titles=False``: 不看标题里的「豪華版」「完全版」."""
    kinds: dict[str, EditionKind] = {}
    unmarked: dict[str, MediaMetadata] = {}
    deluxe = _deluxe_flags(snapshots) if deluxe_titles else {}
    for key, data in snapshots.items():
        kind: EditionKind | None = None
        own = source_edition(data.edition)
        if own is not None and own.kind is not EditionKind.STANDARD:
            kind = own.kind
        elif own is not None and own.basis is EditionBasis.FILE_DURATION:
            # 来源自己按文件实测片长挑中了这个普通版商品 (r18dev 的 edition_lookup): 它就是与文件吻合的那一版, 不再拿去与别的快照比片长
            # (两派片长各占一半时, 比中位数会把普通版也判成分割版, 文件就找不到同版次的快照, NSPS-010)
            kinds[key] = EditionKind.STANDARD
            continue
        if kind is None:
            kind = marker_kind(data.title)
            if kind is EditionKind.BLURAY and key.split(":", 1)[0] not in _PRODUCT_PAGE_SITES:
                # 标题带蓝光标记只在商品页 (DMM) 上说明这页是蓝光商品; 影片库站 / 旧 NFO 只是标题写法, 不降级 (否则丢了它们的链接).
                kind = None
        if kind is None:
            # 租赁柜台的详情页 (``/rental/``): 没有商品编号后缀也是租赁版 (``2muge003``).
            kind = url_format_kind(data.source_url) or url_format_kind(data.external_id)
        if kind is None:
            for url in (*data.thumb_urls, *data.poster_urls):
                cid = image_cid(url)
                if cid is not None and (kind := cid_edition_kind(cid)) is not None:
                    break
        if kind is None and deluxe.get(key):
            kind = EditionKind.SPECIAL
        if kind is None and _reissue_by_suffix_and_date(key, snapshots):
            kind = EditionKind.REISSUE
        if kind is None:
            unmarked[key] = data
        else:
            kinds[key] = kind
    # 没有标记的快照互相比: 片长、发售日.
    runtimes = [d.runtime for d in unmarked.values() if d.runtime]
    reference = _typical_runtime(runtimes) if runtimes else None
    earliest = _earliest_physical(unmarked)
    for key, data in unmarked.items():
        kind = EditionKind.STANDARD
        if reference is not None and data.runtime and len(runtimes) >= 3:
            gap = _runtime_gap(data.runtime, reference)
            # 只有明显偏离多数 (三个以上快照) 才判; 两个站各说各的无从判谁是普通版.
            if gap > max(_tolerance(reference), reference * 0.1):
                kind = EditionKind.SPECIAL
            elif gap < -max(_tolerance(reference), reference * 0.1):
                kind = EditionKind.SPLIT
        if kind is EditionKind.STANDARD and earliest is not None and len(unmarked) >= 3:
            # 只拿实体日比实体日: 配信日比实体日晚几年是老片的常态, ``release`` 没声明种类 (javbus 是配信口径), 都不参与.
            day = parse_date(data.release_physical)
            if (
                day is not None
                and (day - earliest).days >= LATE_RELEASE_DAYS
                and not _own_release_is_early(data, earliest)
            ):
                kind = EditionKind.REISSUE
        kinds[key] = kind
    return kinds


def special_by_deluxe_title_only(key: str, snapshots: Mapping[str, MediaMetadata]) -> bool:
    """(fork) 这个快照判成特典版只因为标题写了「豪華版」「完全版」: 不看这几个字就判不出. 这几个字只说明是另一件商品 (挑版次用), 不是特典版 (NHDTB-720)."""
    snapshots = evidence_snapshots(snapshots)  # 旧 NFO 的片长不进片长中位数 (清单 A-16)
    data = snapshots.get(key)
    if data is None or not _DELUXE.search(data.title or ""):
        return False
    return snapshot_kinds(snapshots, deluxe_titles=False).get(key) is not EditionKind.SPECIAL


SOLE_STANDARD_MAX_GAP = 2.0  # 分钟


def _kind_by_runtime(
    minutes: float,
    kinds: Mapping[str, EditionKind],
    snapshots: Mapping[str, MediaMetadata],
    tolerance: EditionTolerance = DEFAULT_TOLERANCE,
) -> EditionKind | None:
    """文件片长与某个非普通版 (特典版 / 分段版) 快照的片长在容差内吻合, 且只有这一个版次吻合时返回它.

    普通版只剩一个来源时更严: 文件与该版片长相差不得超过 ``SOLE_STANDARD_MAX_GAP`` 分钟 (只有一票的普通版片长撑不起宽容差,
    被剪短的文件恰好落在分段版片长附近不能因此判成分段版)."""
    # 「只有一个普通版来源」按独立站点组数 (同源的站只算一组: r18dev 的各语言、dmm 与 r18dev), 旧 NFO 不是来源
    standard_groups = {
        site_group(k)
        for k, d in evidence_snapshots(snapshots).items()
        if kinds.get(k) is EditionKind.STANDARD and d.runtime
    }
    sole = len(standard_groups) == 1
    hits: set[EditionKind] = set()
    for kind in (EditionKind.SPECIAL, EditionKind.SPLIT):
        runtimes = [d.runtime for k, d in snapshots.items() if kinds.get(k) is kind and d.runtime]
        if not runtimes:
            continue
        gap = abs(minutes - (reference := _typical_runtime(runtimes)))
        if gap <= (min(tolerance.of(reference), SOLE_STANDARD_MAX_GAP) if sole else tolerance.of(reference)):
            hits.add(kind)
    return next(iter(hits)) if len(hits) == 1 else None


def _matches_no_snapshot(
    minutes: float,
    kinds: Mapping[str, EditionKind],
    snapshots: Mapping[str, MediaMetadata],
    tolerance: EditionTolerance = DEFAULT_TOLERANCE,
) -> bool:
    """存在非普通版 (特典版 / 分割版等) 的快照、而文件的片长与其中每一个都差出容差: 文件比普通版长出一截, 又不是那个特典版 -> 不像任何一个商品.
    没有非普通版快照时不算 (文件比普通版长就是特典版, 只是没收到那一版的快照); 只是普通版各站片长写法不同也不算."""
    others = {
        d.runtime
        for k, d in evidence_snapshots(snapshots).items()
        if d.runtime and k in kinds and not _same_product(kinds[k], EditionKind.STANDARD)
    }
    return bool(others) and all(abs(minutes - r) > tolerance.of(r) for r in others)


def file_kind(
    facts: EditionFacts, kinds: Mapping[str, EditionKind], snapshots: Mapping[str, MediaMetadata]
) -> tuple[EditionKind | None, str]:
    """用户文件的版次与依据; 判不准返回 ``(None, "")``."""
    if facts.name and special_marker(facts.name):
        return EditionKind.SPECIAL, "filename_marker"
    standards = [d.runtime for k, d in snapshots.items() if kinds.get(k) is EditionKind.STANDARD and d.runtime]
    available = set(kinds.values())
    if facts.seconds and standards:
        minutes = facts.seconds / 60
        reference = _typical_runtime(standards)
        gap = minutes - reference
        if gap > max(facts.tolerance.of(reference), reference * 0.1):
            if _matches_no_snapshot(minutes, kinds, snapshots, facts.tolerance):
                return (
                    None,
                    "",
                )  # 文件与任何一个快照的片长都对不上 (ABP-539: 236 分, 普通版 204、特典版 270): 不凭「比普通版长」断定特典版
            return EditionKind.SPECIAL, "file_duration"
        if gap < -max(facts.tolerance.of(reference), reference * 0.1):
            return EditionKind.SPLIT, "file_duration"
        if abs(gap) > facts.tolerance.of(reference):
            # 与普通版差得不够 10% 又超出容差 (SDDE-733: 文件 164 分, 普通版 149 分): 看文件与哪一版快照的片长更吻合.
            # 只剩一个普通版快照时 (别的站这次没取到) 光比普通版判不出, 但特典版 / 分段版的快照常有各自的片长.
            matched = _kind_by_runtime(minutes, kinds, snapshots, facts.tolerance)
            if matched is not None:
                return matched, "file_duration_kind"
    if EditionKind.REMASTER in available:
        earliest = _earliest(snapshots)
        if facts.height:
            sd_era = earliest is not None and earliest.year <= SD_ERA_LAST_YEAR
            if facts.height >= UHD_HEIGHT or (facts.height >= HD_HEIGHT and sd_era):
                return EditionKind.REMASTER, "resolution"
            if facts.height < HD_HEIGHT:
                return EditionKind.STANDARD, "resolution"
            return None, ""  # 高清年代的原版: 分辨率分不出原版与重制
        return None, ""
    return None, ""


def decide(snapshots: Mapping[str, MediaMetadata], facts: EditionFacts | None = None) -> EditionDecision:
    """综合: 各快照的版次、文件的版次、商品级字段该取的版次与要降级的快照.

    没有文件事实 / 判不准 (有重制快照却分不出文件是原版还是重制) 时按普通版取并标 ``undecided``;
    没有重制快照、也没有别的版次可选时 (所有快照同一版次) 不降级任何快照.
    旧 NFO 的快照不参与 (清单 A-16): 不给它版次, 它的片长也不能决定别的快照是什么版次.
    """
    snapshots = evidence_snapshots(snapshots)
    decision = EditionDecision(kinds=snapshot_kinds(snapshots))
    present = set(decision.kinds.values())
    if len(present) <= 1:
        return decision
    kind, basis = file_kind(facts or EditionFacts(), decision.kinds, snapshots)
    hits = _kinds_matching_file(facts, decision.kinds, snapshots) if kind is None else {}
    if kind is None and (matched := _matched_kind(hits)) is not None:
        kind, basis = matched, "file_duration_match"  # (fork) 文件片长与某个来源对得上: 版次就是它, 不是待定
    if kind is None:
        decision.target = EditionKind.STANDARD
        if EditionKind.REMASTER in present:
            decision.undecided, decision.undecided_reason = True, UNDECIDED_REMASTER
        elif _file_matches_no_product(facts, decision.kinds, snapshots):
            decision.undecided, decision.undecided_reason = True, UNDECIDED_NO_MATCH
    else:
        decision.target = kind
        decision.basis = basis
    same = {k for k, v in decision.kinds.items() if _same_product(v, decision.target)}
    if not same:
        return decision  # 没有同版次的快照: 不降级 (总得有值), 标题由调用方去掉版次标记
    decision.demoted = {k for k in decision.kinds if k not in same}
    return decision


MATCH_MINUTES = 2
MATCH_RATIO = 0.02


def _kinds_matching_file(
    facts: EditionFacts | None, kinds: Mapping[str, EditionKind], snapshots: Mapping[str, MediaMetadata]
) -> dict[EditionKind, float]:
    """(fork) 片长与文件对得上 (相差 ≤ 2 分钟或 2%) 的快照都是什么版次 -> 这个版次里最接近的差几分钟."""
    if facts is None or not facts.seconds:
        return {}
    minutes = facts.seconds / 60
    found: dict[EditionKind, float] = {}
    for k, d in evidence_snapshots(snapshots).items():
        if k not in kinds or not d.runtime:
            continue
        gap = abs(minutes - d.runtime)
        if gap <= max(MATCH_MINUTES, d.runtime * MATCH_RATIO):
            found[kinds[k]] = min(gap, found.get(kinds[k], gap))
    return found


def _matched_kind(hits: Mapping[EditionKind, float]) -> EditionKind | None:
    """(fork) 对得上的版次里取片长最接近文件的 (用户 12-21「如果有多部在容差范围以内，最接近的最优先」, Q513); 一样近时普通版优先,
    几个非普通版一样近分不出; 重制版与普通版片长相同分不出, 留给原来的判法."""
    if not hits or EditionKind.REMASTER in hits:
        return None
    best = min(hits.values())
    nearest = [k for k, gap in hits.items() if gap == best]
    if any(_same_product(k, EditionKind.STANDARD) for k in nearest):
        return EditionKind.STANDARD
    return nearest[0] if len(nearest) == 1 else None


FILE_CONFLICT_TEXT = "文件与各来源片长冲突"
"""版次待审理由里认这一类的文字."""


_FILE_BASES = frozenset({"filename_marker", "file_duration", "file_duration_kind", "file_duration_match"})
"""``decide`` 按文件 (名字标记 / 实测片长) 定出版次时的依据."""


def conflicting_minutes(snapshots: Mapping[str, MediaMetadata | None], facts: EditionFacts | None) -> int | None:
    """(fork) 引擎没能按文件定出版次、文件片长与网上每一个来源又都超出版次容差 (``EditionFacts.tolerance``) 时, 比最接近的那个
    长 (正) / 短 (负) 多少分钟; 其余 (引擎已按文件定了版次、有一个在容差内、两边缺片长) 返回 ``None``. 这种片不自动下版本结论, 转待审."""
    present = evidence_snapshots(
        {
            key: data for key, data in snapshots.items() if data is not None
        }  # 引擎的 ``state.usable`` 里没取到的站是 None
    )
    runtimes = [d.runtime for d in present.values() if d.runtime]
    if facts is None or not facts.seconds or not runtimes:
        return None
    minutes = facts.seconds / 60
    if any(abs(minutes - runtime) <= facts.tolerance.of(runtime) for runtime in runtimes):
        return None
    if decide(present, facts).basis in _FILE_BASES:
        return None
    return round(min((minutes - runtime for runtime in runtimes), key=abs))


def unmatched_minutes(snapshots: Mapping[str, MediaMetadata], facts: EditionFacts) -> int | None:
    """(fork) 文件与各版本片长都对不上时, 比最接近的那个长 (正) / 短 (负) 多少分钟; 对得上返回 ``None``. 影片页的说明用."""
    decision = decide(snapshots, facts)
    if not (decision.undecided and decision.undecided_reason == UNDECIDED_NO_MATCH and facts.seconds):
        return None
    minutes = facts.seconds / 60
    gaps = [minutes - d.runtime for d in evidence_snapshots(snapshots).values() if d.runtime]
    return round(min(gaps, key=abs)) or None if gaps else None


def _file_matches_no_product(
    facts: EditionFacts | None, kinds: Mapping[str, EditionKind], snapshots: Mapping[str, MediaMetadata]
) -> bool:
    seconds = facts.seconds if facts is not None else None
    if facts is None or not seconds:
        return False
    return _matches_no_snapshot(seconds / 60, kinds, snapshots, facts.tolerance)


def _same_product(kind: EditionKind, target: EditionKind) -> bool:
    """包装版内容与普通版相同: 与普通版互认."""
    if kind is target:
        return True
    return {kind, target} <= {EditionKind.STANDARD, EditionKind.PACKAGING}
