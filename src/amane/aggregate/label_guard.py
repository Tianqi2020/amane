"""(fork) 厂牌栏抄的是片商名时不采用 (用户 2026-12-19 定).

DMM / r18dev 对没有厂牌的片留空. 这时别的站把自己的片商名填进厂牌栏 (同一个站的厂牌与片商同名), 多是该站页面
没有厂牌、拿片商顶上, 不是这部片的厂牌: 不进聚合取值, 也不进旧 NFO 比对的证据补位.

只看同一个站自己的两栏; DMM / r18dev 自己给出与片商同名的厂牌是网站原值, 照常采用.
两种情况下认定是抄的: DMM / r18dev 有快照而厂牌都空着; 或别的来源 (不含旧 NFO) 给了一个和片商不同名的厂牌.
两样依据都没有时照常采用 (厂牌本来就和片商同名的不少).
"""

from collections.abc import Mapping

from ..crawlers.models import MediaMetadata
from ..db.facet_rules import PRIMARY_NAME_SITES
from ..enums import SiteName
from ..utils.name_key import match_key

LABEL_IS_MAKER_NOTE = "label_is_maker"
"""字段笔记前缀: ``label_is_maker:<来源键>`` 记下哪个站的厂牌因抄了片商名没被采用."""


def primary_sites_have_no_label(snapshots: Mapping[str, MediaMetadata | None]) -> bool:
    """DMM / r18dev 至少有一个可用快照, 且这些快照的厂牌都是空的."""
    primary = [
        data for key, data in snapshots.items() if data is not None and key.split(":", 1)[0] in PRIMARY_NAME_SITES
    ]
    return bool(primary) and all(not (data.publisher or "").strip() for data in primary)


def _names_another_label(data: MediaMetadata, maker_key: str) -> bool:
    """这个快照给了一个既不同于 ``maker_key``、也不同于它自己片商的厂牌."""
    label = match_key((data.publisher or "").strip())
    return bool(label) and label not in (maker_key, match_key((data.studio or "").strip()))


def label_copies_maker(source_key: str, data: MediaMetadata, snapshots: Mapping[str, MediaMetadata | None]) -> bool:
    """``source_key`` 这个站的厂牌与它自己的片商是同一个名字 (比对键相同), 且 DMM / r18dev 明确没有厂牌或别的来源另有厂牌."""
    if source_key.split(":", 1)[0] in PRIMARY_NAME_SITES:
        return False
    label, maker = (data.publisher or "").strip(), (data.studio or "").strip()
    if not label or not maker or match_key(label) != match_key(maker):
        return False
    if primary_sites_have_no_label(snapshots):
        return True
    maker_key = match_key(maker)
    return any(
        other is not None and key.split(":", 1)[0] != SiteName.LOCAL_NFO and _names_another_label(other, maker_key)
        for key, other in snapshots.items()
    )
