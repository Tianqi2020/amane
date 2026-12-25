"""avbase 网页里的作品关系: ``relworks.children`` 是这部作品收录了哪些, ``parents`` 是它被哪些作品收录.

网页卡片把两者混在一起显示, 只有页面内嵌的 JSON 分得开. 搜索页 (``works``) 写在条目的 ``relworks`` 里,
只有番号; 详情页 (``work``) 的条目里没有, ``children`` / ``parents`` 写在条目外面, 每一条带片名与发售日.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from ..crawlers.parsing import next_data_props
from ..crawlers.sites.avbase import parse_js_date
from ..media.duga_cover import is_duga
from .numbers import number_key

__all__ = ["AvbaseWork", "WorkRef", "parse_works", "pick_work"]

_RELATIONS = ("children", "parents")


@dataclass(frozen=True, slots=True)
class WorkRef:
    number: str
    prefix: str = ""
    title: str = ""
    release: str | None = None
    """名单里顺带写的发售日, 只有详情页有."""

    @property
    def key(self) -> str:
        return number_key(self.number)


@dataclass(frozen=True, slots=True)
class AvbaseWork:
    number: str
    """站点的 ``work_id`` 原样."""
    prefix: str
    """名寄せ前缀 (片商标识); 不同作品撞了番号时靠它分开, 多数作品为空."""
    title: str = ""
    release: str | None = None
    actors: tuple[str, ...] = ()
    children: tuple[WorkRef, ...] = ()
    parents: tuple[WorkRef, ...] = ()
    fetched_at: str = ""
    covers: tuple[str, ...] | None = None
    """DUGA 商品的封面地址 (见 ``covers.py``); ``None`` 是早先存的, 当时没记."""

    @property
    def key(self) -> str:
        return number_key(self.number)


def parse_works(html: str, *, fetched_at: str | None = None) -> list[AvbaseWork] | None:
    """搜索页或详情页里的作品; 搜不到是空列表. 页面没有内嵌数据 (错误页、验证页), 或有作品却都没写收录关系 (改版) 时返回
    ``None``.
    """
    props = next_data_props(html)
    if props is None:
        return None
    works = props.get("works")
    if not isinstance(works, list):
        work = props.get("work")
        if not isinstance(work, Mapping):
            return None
        works = [{**work, "relworks": props}]
    if works and not any(_has_relations(item) for item in works):
        return None
    stamp = fetched_at or datetime.now(UTC).isoformat(timespec="seconds")
    return [parsed for item in works if (parsed := _work(item, stamp)) is not None]


def pick_work(ref: WorkRef, found: Sequence[AvbaseWork]) -> AvbaseWork | None:
    """名单里写的是同番号的哪一条. 前缀相同的优先; 两边都有前缀却不同的是另一家撞了番号的片, 不取."""
    same = next((work for work in found if work.prefix == ref.prefix), None)
    if same is not None or len(found) != 1 or (ref.prefix and found[0].prefix):
        return same
    return found[0]


def _has_relations(item: object) -> bool:
    """两份名单都写了才算, 空的也算写了. 没写的不能当成「没有收录」存下来, 否则以后不再查它."""
    relations = item.get("relworks") if isinstance(item, Mapping) else None
    return isinstance(relations, Mapping) and all(isinstance(relations.get(key), list) for key in _RELATIONS)


def _work(item: object, stamp: str) -> AvbaseWork | None:
    if not isinstance(item, Mapping) or not _has_relations(item):
        return None
    number = _text(item.get("work_id"))
    if not number_key(number):
        return None
    return AvbaseWork(
        number=number,
        prefix=_text(item.get("prefix")),
        title=" ".join(_text(item.get("title")).split()),
        release=parse_js_date(_text(item.get("min_date"))),
        actors=_actors(item),
        children=_refs(item["relworks"]["children"]),
        parents=_refs(item["relworks"]["parents"]),
        fetched_at=stamp,
        covers=_covers(item.get("products")),
    )


def _covers(products: object) -> tuple[str, ...]:
    if not isinstance(products, list):
        return ()
    urls = [_text(product.get("image_url")) for product in products if isinstance(product, Mapping)]
    return tuple(dict.fromkeys(url for url in urls if url and is_duga(url)))


def _refs(value: object) -> tuple[WorkRef, ...]:
    if not isinstance(value, list):
        return ()
    refs: dict[tuple[str, str], WorkRef] = {}
    for item in value:
        if not isinstance(item, Mapping):
            continue
        ref = WorkRef(
            number=_text(item.get("work_id")),
            prefix=_text(item.get("prefix")),
            title=" ".join(_text(item.get("title")).split()),
            release=parse_js_date(_text(item.get("min_date"))),
        )
        if ref.key:
            refs.setdefault((ref.prefix, ref.key), ref)
    return tuple(refs.values())


def _actors(item: Mapping[object, object]) -> tuple[str, ...]:
    """搜索页用 ``actors``, 详情页用 ``casts[].actor``."""
    names: list[str] = []
    for field in ("actors", "casts"):
        entries = item.get(field)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            actor = entry.get("actor")
            name = _text((actor if isinstance(actor, Mapping) else entry).get("name"))
            if name and name not in names:
                names.append(name)
    return tuple(names)


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
