"""(fork) 影片版本的自动识别. 纯函数, 不读配置与数据库.

版本是用户文件对应的那件商品, 判据按顺序:

1. 各来源快照是哪件商品: 柜台 (``product_service``: DMM 详情页地址里的 digital / mono / rental, 或商品编号的补零写法) 与版次
   (``edition_decision.snapshot_kinds``); 旧 NFO 与被判为别的片 / 旧数据的快照不算商品.
2. 文件是哪个版次 (``edition_decision.decide``): 与文件不同版次的快照 (降级的) 不参与.
3. 与文件实测片长贴合 (``tight_window``) 的商品是候选; 文件时长未知或与谁都不贴合时改用影片当前片长. 例外: 引擎没按文件定出版次、
   文件与每个来源又都超出版次容差 (``conflicting_minutes``, 设置 ``video_info.edition_tolerance_*``) 的, 不代选版本, 版次待定.
4. 按登记表 (``release_versions.categories``) 顺序, 第一个条件都满足某件候选商品的版本是结果, 其余满足的列为「也可能是」.
   条件都留空的版本 (DOD 等) 不参与自动识别: 片长与普通版相同, 只能手动选.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..aggregate.edition_decision import (
    DEFAULT_TOLERANCE,
    FILE_CONFLICT_TEXT,
    UNDECIDED_REMASTER,
    EditionFacts,
    EditionTolerance,
    conflicting_minutes,
    decide,
)
from ..config.manager import ReleaseService, ReleaseVersionCategory
from ..crawlers.editions import EditionKind, tight_window
from ..crawlers.models import MediaMetadata
from ..lineage.recorder import BARRED_STATES, site_state

NFO_SITE = "local_nfo"
_UNUSABLE_STATES = frozenset({*BARRED_STATES, "stale", "missing"})
_DMM_SITES = frozenset({"dmm", "wayback_dmm", "r18dev"})
_DIGITAL_PATH = re.compile(r"/digital/(?:videoa?|video)/|video\.dmm\.co\.jp")
_MONO_PATH = re.compile(r"/mono/(?:dvd|movie)/")
_RENTAL_PATH = re.compile(r"/rental/")
_CID_DIGITS = re.compile(r"(?P<digits>\d+)[a-z]*$")

KIND_LABELS: dict[EditionKind, str] = {
    EditionKind.STANDARD: "普通版",
    EditionKind.PACKAGING: "包装版",
    EditionKind.SPECIAL: "特典版",
    EditionKind.SPLIT: "分割版",
    EditionKind.REMASTER: "重制版",
    EditionKind.REISSUE: "再版",
    EditionKind.BLURAY: "蓝光版",
    EditionKind.RENTAL: "租赁版",
}
SERVICE_LABELS: dict[ReleaseService, str] = {
    ReleaseService.DIGITAL: "配信",
    ReleaseService.MONO: "通販",
    ReleaseService.RENTAL: "租赁",
}


@dataclass(frozen=True)
class FileFacts:
    """用户文件的事实 (都可能缺)."""

    seconds: float | None = None
    height: int | None = None
    name: str | None = None


@dataclass(frozen=True)
class Product:
    """一个来源快照代表的商品."""

    key: str
    site: str
    service: ReleaseService | None
    kind: EditionKind
    runtime: int | None
    demoted: bool = False
    """与文件不同版次, 不参与自动识别; 手动选版本时仍可取它的片长."""


@dataclass
class Detection:
    name: str | None = None
    """识别出的版本名; 认不出为空."""
    basis: str = ""
    """依据 (给人看的一句话)."""
    products: list[Product] = field(default_factory=list)
    """全部商品 (含降级的)."""
    matched: list[Product] = field(default_factory=list)
    """片长对得上的候选商品."""
    alternatives: list[str] = field(default_factory=list)
    """候选商品也满足的其它版本 (片长相同, 分不出)."""
    undecided: bool = False
    """文件版次判不准 (原版与重制片长相同又拿不到分辨率等)."""


def product_service(site: str, data: MediaMetadata) -> ReleaseService | None:
    """DMM 一系快照的柜台; 别的站与认不出的返回 ``None``.

    详情页地址优先 (``/digital/`` 与 ``video.dmm.co.jp`` 是配信, ``/mono/`` 是通販, ``/rental/`` 是租赁). r18dev 没有详情页地址, 看商品编号:
    配信的数字段补零到 5 位 (``shkd00523``), 通販不补 (``shkd523`` / ``118abw294``); 本来就是 5 位、不以 0 开头的号分不出.
    商品图路径不能当依据: 配信详情页的封面也在 ``/mono/movie/`` 下.
    """
    if site not in _DMM_SITES:
        return None
    for url in (data.source_url or "", data.external_id or ""):
        if _RENTAL_PATH.search(url):
            return ReleaseService.RENTAL
        if _DIGITAL_PATH.search(url):
            return ReleaseService.DIGITAL
        if _MONO_PATH.search(url):
            return ReleaseService.MONO
    cid = (data.external_id or "").strip().lower()
    match = _CID_DIGITS.search(cid) if cid and "/" not in cid else None
    if match is None:
        return None
    digits = match["digits"]
    if len(digits) == 5 and digits.startswith("0"):
        return ReleaseService.DIGITAL
    if len(digits) <= 4:
        return ReleaseService.MONO
    return None


def usable_snapshots(raw: Mapping[str, Any]) -> dict[str, MediaMetadata]:
    """``Metadata.raw`` 里能当证据的快照 (键 -> 模型): 被判为别的片 (排除 / held)、旧数据与解析不了的跳过."""
    out: dict[str, MediaMetadata] = {}
    for key, snapshot in raw.items():
        if not isinstance(snapshot, Mapping) or site_state(snapshot) in _UNUSABLE_STATES:
            continue
        try:
            out[key] = MediaMetadata.model_validate(dict(snapshot))
        except ValueError:
            continue
    return out


def category_matches(category: ReleaseVersionCategory, product: Product) -> bool:
    """商品满足版本的全部条件; 条件都留空的版本 (只能手动选) 一律不满足."""
    if not (category.sites or category.services or category.kinds):
        return False
    if category.sites and product.site not in {str(site) for site in category.sites}:
        return False
    if category.services and product.service not in category.services:
        return False
    return not (category.kinds and product.kind not in category.kinds)


def _fits(runtime: int | None, minutes: float) -> bool:
    return runtime is not None and runtime > 0 and abs(runtime - minutes) <= tight_window(runtime)


def _describe(product: Product) -> str:
    parts = [product.site]
    if product.service is not None:
        parts.append(SERVICE_LABELS[product.service])
    parts.append(KIND_LABELS[product.kind])
    if product.runtime:
        parts.append(f"{product.runtime} 分")
    return " ".join(parts)


def detect(
    raw: Mapping[str, Any],
    categories: Sequence[ReleaseVersionCategory],
    file: FileFacts,
    *,
    runtime: int | None = None,
    tolerance: EditionTolerance = DEFAULT_TOLERANCE,
) -> Detection:
    """``raw`` 是 ``Metadata.raw``, ``runtime`` 是影片当前片长 (文件时长未知或对不上任何来源时的参照)."""
    snapshots = usable_snapshots(raw)
    if not snapshots:
        return Detection(basis="没有可用的来源数据")
    facts = EditionFacts(seconds=file.seconds, height=file.height, name=file.name, tolerance=tolerance)
    decision = decide(snapshots, facts)
    every = [
        Product(
            key=key,
            site=key.split(":", 1)[0],
            service=product_service(key.split(":", 1)[0], data),
            kind=decision.kinds.get(key, EditionKind.STANDARD),
            runtime=data.runtime,
            demoted=key in decision.demoted,
        )
        for key, data in snapshots.items()
        if key.split(":", 1)[0] != NFO_SITE
    ]
    products = [p for p in every if not p.demoted]
    file_minutes = file.seconds / 60 if file.seconds else None
    reference, how = None, ""
    if file_minutes is not None and any(_fits(p.runtime, file_minutes) for p in products):
        reference, how = file_minutes, f"文件 {file_minutes:.0f} 分"
    elif file_minutes is not None and (gap := conflicting_minutes(snapshots, facts)) is not None:
        # (fork) 文件与网上每个来源的片长都对不上: 不按影片片长代选版本, 等人确认.
        return Detection(
            products=every,
            undecided=True,
            basis=f"{FILE_CONFLICT_TEXT}: 文件 {file_minutes:.0f} 分, 最接近的来源差 {gap:+d} 分, 版次待定, 请手动选版本",
        )
    elif runtime:
        reference = float(runtime)
        how = (
            f"文件 {file_minutes:.0f} 分与各来源都对不上, 按影片片长 {runtime} 分"
            if file_minutes
            else f"影片片长 {runtime} 分"
        )
    matched = [p for p in products if reference is None or _fits(p.runtime, reference)]
    hits = [c.name for c in categories if any(category_matches(c, p) for p in matched)]
    detection = Detection(products=every, matched=matched, undecided=decision.undecided)
    if hits:
        detection.name = hits[0]
        detection.alternatives = hits[1:]
        described = [_describe(p) for p in matched if any(category_matches(c, p) for c in categories)]
        sources = "、".join(dict.fromkeys(described))
        detection.basis = f"{how}, 对得上: {sources}" if how else f"来源: {sources}"
    else:
        detection.basis = (how + ", " if how else "") + (
            "对得上的来源都不属于登记表里的版本" if matched else "没有片长对得上的来源"
        )
    if decision.undecided and decision.undecided_reason == UNDECIDED_REMASTER:
        detection.basis += "; 原版与重制版片长相同, 又拿不到文件分辨率, 版次待定"
    elif decision.undecided:
        detection.basis += "; 文件片长与各版本都对不上, 版次待定"
    return detection


def runtime_product(
    detection: Detection, category: ReleaseVersionCategory, file_seconds: float | None
) -> Product | None:
    """手动选了 ``category`` 时片长取自哪件商品: 满足条件且有片长的商品里, 先取与文件时长贴合的, 再取未降级的, 都没有时取第一件.
    条件都留空的版本 (只能手动选) 没有对应商品, 返回 ``None``."""
    candidates = [p for p in detection.products if p.runtime and category_matches(category, p)]
    if not candidates:
        return None
    minutes = file_seconds / 60 if file_seconds else None
    return min(
        candidates,
        key=lambda p: (not (minutes is not None and _fits(p.runtime, minutes)), p.demoted),
    )
