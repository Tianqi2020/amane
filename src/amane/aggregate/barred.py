"""(fork) 被判为另一部片的站供过的值要跟着撤下.

站级身份核对因冲突排除 (``excluded``) / 搁置 (``held``) 的站, 这次取值自然不用它; 但「保持库里现值」的路径 (离线采用不联网、图片字段
整个保持; 按部分重刮范围外的字段; 需要模型才算得出的字段) 会把它以前供的图片、链接、值一直留着. 这里从库里的现值中把它们拿掉.

只认身份冲突: 兜底结果因为没核实被丢 (``rescue_unsure`` / ``rescue_no_reference``)、旧 NFO 参与判出来的标记不算. 旧 NFO 快照也不当作
「另有来源支持」. 锁定的字段 (含手改) 由调用方排除, 不在这里动.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from ..enums import MetadataField, SiteName
from ..media.duga_cover import cover_identity, is_duga
from .identity import is_nfo_tainted_mark, is_nfo_witness_mark
from .rescue import RescueReason
from .stale import IDENTITY_MARK, NARROWED_REASON

_NOT_CONFLICT = frozenset({str(RescueReason.UNSURE), str(RescueReason.NO_REFERENCE), NARROWED_REASON})

_IMAGE_KEYS = ("thumb_urls", "poster_urls", "trailer_urls", "extrafanart", "extrafanart_urls", "scene_images")
"""快照里放图片 / 预告片地址的键."""

LIST_IMAGE_FIELDS: tuple[MetadataField, ...] = (
    MetadataField.THUMB_URLS,
    MetadataField.POSTER_URLS,
    MetadataField.TRAILER_URLS,
)


def conflict_barred(snapshot: object) -> bool:
    """这份快照是因身份冲突被判为另一部片 / 身份待定的 (带 ``_stale`` 的照样认)."""
    if not isinstance(snapshot, Mapping):
        return False
    mark = snapshot.get(IDENTITY_MARK)
    if not isinstance(mark, Mapping) or mark.get("state") not in ("excluded", "held"):
        return False
    if str(mark.get("reason") or "") in _NOT_CONFLICT:
        return False
    return not (is_nfo_witness_mark(mark) or is_nfo_tainted_mark(mark))


def _barred_key(raw: Mapping[str, Any], key: str) -> bool:
    """快照键或分组名 (站名 / ``站:语言``) 是否出自被排除的站: 键本身在 ``raw`` 里就看它; 否则这个站的快照全被排除才算."""
    if key in raw:
        return conflict_barred(raw[key])
    site = key.split(":", 1)[0]
    found = [snap for name, snap in raw.items() if name.split(":", 1)[0] == site]
    return bool(found) and all(conflict_barred(snap) for snap in found)


def _urls(snapshot: Mapping[str, Any]) -> set[str]:
    out: set[str] = set()
    for key in _IMAGE_KEYS:
        value = snapshot.get(key)
        if isinstance(value, Mapping):
            out.update(url for urls in value.values() for url in urls or ())
        elif isinstance(value, list):
            out.update(url for url in value if isinstance(url, str))
    return out


def barred_urls(raw: Mapping[str, Any]) -> frozenset[str]:
    """只有被排除的站给过的图片 / 预告片地址: 别的站也给过的照留."""
    bad: set[str] = set()
    good: set[str] = set()
    for key, snapshot in raw.items():
        if not isinstance(snapshot, Mapping):
            continue
        if conflict_barred(snapshot):
            bad |= _urls(snapshot)
        elif key.split(":", 1)[0] != SiteName.LOCAL_NFO and IDENTITY_MARK not in snapshot:
            good |= _urls(snapshot)
    return frozenset(bad - good)


def withdrawn_images(
    stored: Any, raw: Mapping[str, Any], candidate: Any, locked: Collection[str] = ()
) -> dict[str, Any]:
    """库里的图片字段里出自被排除站的部分拿掉后的新值; 只列有改动的字段 (字段名 -> 值).

    ``stored`` 是库里的现值 (``Metadata``), ``raw`` 是按这次结论算的快照 (带 ``_identity`` 标记), ``candidate`` 是这次聚合的结果.
    拿掉后一张不剩的字段由 ``candidate`` 补上 (别的来源的地址), 别的来源没有就留空. 锁定的字段 (``locked``) 不动.
    由被撤的封面裁出的本地海报一起撤. 封面是换上的 DUGA 大图时看它换下的原封面: 两张比对过是同一张, 原封面没被排除就不撤大图.
    """
    bad = barred_urls(raw)
    if stored.thumb_urls and is_duga(cover := stored.thumb_urls[0]):
        base = cover_identity(stored.thumb_urls)  # 被它换下的原封面; 没有原封面时是它自己
        if base != cover and base not in bad:
            bad = bad - {cover}
    out: dict[str, Any] = {}
    # 封面锁着就没撤: 由它裁出的海报也不撤
    cover_dropped = bool(stored.thumb_urls) and stored.thumb_urls[0] in bad and "thumb_urls" not in locked
    for field in LIST_IMAGE_FIELDS:
        name = str(field)
        if name in locked:
            continue
        current: Sequence[str] = getattr(stored, name) or []
        kept = [url for url in current if url not in bad]
        if field is MetadataField.POSTER_URLS and cover_dropped:
            kept = [url for url in kept if url.startswith(("http://", "https://"))]
        if len(kept) != len(current):
            out[name] = kept or [url for url in getattr(candidate, name) or [] if url not in bad]
    if str(MetadataField.EXTRAFANART) not in locked:
        groups: Mapping[str, list[str]] = stored.extrafanart_urls or {}
        stills = {
            group: left
            for group, urls in groups.items()
            if not _barred_key(raw, group) and (left := [url for url in urls if url not in bad])
        }
        if stills != {group: list(urls) for group, urls in groups.items() if urls}:
            out["extrafanart_urls"] = stills or {
                group: list(urls)
                for group, urls in (candidate.extrafanart_urls or {}).items()
                if not _barred_key(raw, group)
            }
    return out


def withdrawn_links(stored: Any, raw: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """库里的外部 ID / 来源网址里去掉被排除站的项; 只列有改动的."""
    out: dict[str, dict[str, str]] = {}
    for name in ("external_ids", "source_urls"):
        current: Mapping[str, str] = getattr(stored, name) or {}
        kept = {key: value for key, value in current.items() if not _barred_key(raw, key)}
        if len(kept) != len(current):
            out[name] = kept
    return out


def barred_fields(stored: Any, raw: Mapping[str, Any], fields: Collection[MetadataField]) -> set[MetadataField]:
    """``fields`` 里库值取自被排除站的字段 (按 ``field_sources``): 不能再保持现值. 图片字段另由 ``withdrawn_images`` 处理."""
    sources: Mapping[str, str] = stored.field_sources or {}
    out: set[MetadataField] = set()
    for field in fields:
        if field in LIST_IMAGE_FIELDS or field is MetadataField.EXTRAFANART:
            continue
        keys = [key for key in (sources.get(str(field)) or "").split(",") if key]
        if keys and all(_barred_key(raw, key) for key in keys):
            out.add(field)
    return out


def withdrawal_detail(stored: Any, name: str, value: Any) -> dict[str, Any]:
    """离线重算结果里「撤下被排除站的图片」一项的 ``{stored, candidate}``: 头一个被撤的地址与撤后的头一个 (没有为 ``None``)."""

    def flat(urls: Any) -> list[str]:
        if isinstance(urls, Mapping):
            return [url for group in urls.values() for url in group]
        return list(urls or ())

    before, after = flat(getattr(stored, name)), flat(value)
    return {"stored": next((url for url in before if url not in after), None), "candidate": next(iter(after), None)}
