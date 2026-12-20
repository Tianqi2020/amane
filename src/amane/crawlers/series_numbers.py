"""系列清单里同一部作品的多个条目: 判定与选号 (纯函数). (fork)

清单的作品来自 DMM 系列接口 (番号由 cid 推出) 与 r18.dev 镜像 (番号取 ``dvd_id``), 两边给同一个 cid 的番号可以不同
(``24vdd015`` 在 DMM 是 ``VDD-015``, 在 r18 是 ``RDTD-174``), 配信 cid 拆出的番号还可能带着门店码或商品尾巴
(``55T28-582``, ``SSIS00195RE-1``). 这些条目指向同一部作品, 清单里只该留一条:

- 同一个 content_id 的条目是同一部作品;
- 番号修正后 (``repair_number``) 相同的条目是同一部作品.

留哪一条: 番号与 cid 去掉门店码后的番号一致的优先 (``atad038`` 留 ``ATAD-038``, 不留 r18 给的 ``ATA-038``), 其次是修正后番号没变的,
再其次是番号短的、字典序小的 (确定性, 不依赖输入顺序).
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .models import SeriesWork
from .work_number import canonical_number, repair_number

__all__ = [
    "cid_number",
    "fill_gaps",
    "group_same_work",
    "merge_columns",
    "normalize_works",
    "one_per_work",
    "pick_primary",
]

_CID_STORE = re.compile(r"^(?:[a-z]_\d+(?=[a-z])|\d+(?=[a-z]))")
_CID_LABEL_SUFFIX = re.compile(r"(?:so|sp|tk|hd|hhb|hib)$")


def cid_number(content_id: str | None) -> str | None:
    """cid 去掉门店码后的规范番号 (拆不出返回 ``None``): ``24vdd015`` → ``VDD-015``, ``h_102sbns052`` → ``SBNS-052``."""
    if not content_id:
        return None
    core = _CID_STORE.sub("", content_id.strip().lower())
    core = _CID_LABEL_SUFFIX.sub("", core)
    result = canonical_number(core)
    return result if re.fullmatch(r"[A-Z][A-Z\d]*-\d+", result) else None


def group_same_work(items: Sequence[tuple[str, str | None]]) -> list[list[int]]:
    """``(番号, content_id)`` 列表 -> 指向同一部作品的下标分组 (只返回 >= 2 条的组, 组内保持输入顺序).

    同 cid 或修正后同番号的条目并成一组 (传递).
    """
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    seen: dict[tuple[str, str], int] = {}
    for index, (number, content_id) in enumerate(items):
        keys = [("n", repair_number(number))]
        if content_id:
            keys.append(("c", content_id.strip().lower()))
        for key in keys:
            other = seen.setdefault(key, index)
            if other != index:
                parent[find(index)] = find(other)
    groups: dict[int, list[int]] = {}
    for index in range(len(items)):
        groups.setdefault(find(index), []).append(index)
    return [g for g in groups.values() if len(g) >= 2]


def pick_primary(items: Sequence[tuple[str, str | None]], members: Sequence[int]) -> int:
    """一组同一部作品里留哪一条 (返回 ``items`` 里的下标), 规则见模块说明."""

    def rank(index: int) -> tuple[int, int, int, str]:
        number, content_id = items[index]
        repaired = repair_number(number)
        want = cid_number(content_id)
        return (
            0 if want is not None and repaired == want else 1,
            0 if repaired == number.strip().upper() else 1,
            len(number),
            number,
        )

    return min(members, key=rank)


_FILL = ("content_id", "title", "release", "cover_url", "actors", "runtime_mins", "category_ids")
_KIND = ("kind", "kind_source", "kind_reason", "kind_of", "kind_version")
_MANUAL = "MANUAL"


def merge_columns(rows: Sequence[Mapping[str, Any]], keep: int) -> dict[str, Any]:
    """把同一部作品的几行并成 ``rows[keep]`` 一行, 返回这一行要写的列.

    留下的行缺的字段由其余行补 (不覆盖已有的); 首见时间取最早, ``is_new`` / ``in_source`` 有一条为真就为真, ``listed_on`` 逐网站取并;
    种类: 有人工判定的那条原样带过来 (人工判定不动), 否则沿用留下的行 (其余交下次分类重判).
    """
    base = rows[keep]
    out: dict[str, Any] = {"number": repair_number(base["number"])}
    for column in _FILL:
        out[column] = base.get(column)
        if not out[column]:
            out[column] = next((r[column] for r in rows if r.get(column)), out[column])
    out["first_seen_at"] = min((r["first_seen_at"] for r in rows if r.get("first_seen_at") is not None), default=None)
    out["is_new"] = any(r.get("is_new") for r in rows)
    out["in_source"] = any(r.get("in_source") for r in rows)
    if any("listed_on" in r for r in rows):  # (fork) 各网站是否仍列出: 有一条列出就算列出
        listed: dict[str, bool] = {}
        for row in rows:
            for site, flag in (row.get("listed_on") or {}).items():
                listed[site] = listed.get(site, False) or bool(flag)
        out["listed_on"] = listed
    manual = next(
        (r for r in rows if str(getattr(r.get("kind_source"), "value", r.get("kind_source"))).upper() == _MANUAL), None
    )
    for column in _KIND:
        out[column] = (manual if manual is not None else base).get(column)
    return out


def fill_gaps(primary: SeriesWork, other: SeriesWork) -> SeriesWork:
    """``primary`` 缺的字段用 ``other`` 补; 封面与剧照候选两边合并 (``primary`` 的在前), 给图片缓存逐个试."""
    covers = [*primary.covers(), *other.covers()]
    return primary.model_copy(
        update={
            "content_id": primary.content_id or other.content_id,
            "title": primary.title or other.title,
            "release": primary.release or other.release,
            "cover_url": primary.cover_url or other.cover_url,
            "actors": primary.actors or other.actors,
            "cover_candidates": list(dict.fromkeys(covers)),
            "still_sets": [*primary.still_sets, *(s for s in other.still_sets if s not in primary.still_sets)],
        }
    )


def one_per_work(works: dict[str, SeriesWork]) -> dict[str, SeriesWork]:
    """同一部作品在清单里只留一条 (选法见模块说明); 缺的字段由被并掉的补. 键为番号."""
    rows = list(works.values())
    items = [(w.number, w.content_id) for w in rows]
    dropped: set[int] = set()
    for members in group_same_work(items):
        keep = pick_primary(items, members)
        merged = rows[keep]
        for index in members:
            if index != keep:
                merged = fill_gaps(merged, rows[index])
                dropped.add(index)
        rows[keep] = merged
    return {rows[i].number: rows[i] for i in range(len(rows)) if i not in dropped}


def normalize_works(works: Sequence[SeriesWork]) -> list[SeriesWork]:
    """清单作品: 番号修正 (``repair_number``) 后同号的并成一条 (先出现的为准, 缺的字段由后出现的补), 再同一部作品只留一条."""
    merged: dict[str, SeriesWork] = {}
    for work in works:
        number = repair_number(work.number)
        work = work.model_copy(update={"number": number})
        known = merged.get(number)
        merged[number] = work if known is None else fill_gaps(known, work)
    return list(one_per_work(merged).values())
