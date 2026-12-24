"""(fork) 演员资料项的改正与拦截: 英寸三围换算、不是地名的出身地. 纯函数."""

from __future__ import annotations

from collections.abc import Mapping

from ..crawlers.actor import ActorMetadata

__all__ = ["BODY_FLOOR", "PROFILE_KEYS", "plausible_birthplace", "sane_profile", "unfit_value"]

BODY_FLOOR: Mapping[str, int] = {"bust": 60, "waist": 40, "hip": 60}
"""低于这个值 (厘米) 的三围不可信: 多半是英寸."""
_INCH = 2.54
_BIRTHPLACE_MAX = 24
_NOT_A_PLACE = ("。", "不明", "です", "ます", "ません", "している", "ではない")
PROFILE_KEYS: tuple[str, ...] = ("birthday", "height", "bust", "waist", "hip", "cup")
"""档案里按现行规则复查的标量."""


def plausible_birthplace(text: str) -> bool:
    """出身地只收地名: 一句话 (过长、带句号、谓语结尾、写着不明) 不收."""
    return len(text) <= _BIRTHPLACE_MAX and not any(mark in text for mark in _NOT_A_PLACE)


def sane_profile(meta: ActorMetadata) -> ActorMetadata:
    """一个页面给的三围里, 有值的项全都偏小 (至少两项) 按英寸换成厘米; 只有个别项偏小的去掉那一项; 不是地名的出身地去掉."""
    update: dict[str, object] = {}
    present = {key: value for key in BODY_FLOOR if (value := getattr(meta, key))}
    low = {key for key, value in present.items() if value < BODY_FLOOR[key]}
    if low:
        converted = {key: round(value * _INCH) for key, value in present.items()}
        if len(low) == len(present) >= 2 and all(converted[key] >= BODY_FLOOR[key] for key in present):
            update.update(converted)
        else:
            update.update(dict.fromkeys(low))
    if meta.birthplace and not plausible_birthplace(meta.birthplace):
        update["birthplace"] = None
    return meta.model_copy(update=update) if update else meta


def unfit_value(field: str, value: object) -> bool:
    """库里现值按现在的规则不该留."""
    if field in BODY_FLOOR:
        return isinstance(value, int) and 0 < value < BODY_FLOOR[field]
    return field == "birthplace" and isinstance(value, str) and bool(value) and not plausible_birthplace(value)
