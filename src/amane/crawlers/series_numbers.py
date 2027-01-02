"""系列清单里同一部作品的多个条目: 判定与选号 (纯函数). (fork)

清单的作品来自 DMM 系列接口 (番号由 cid 推出) 与 r18.dev 镜像 (番号取 ``dvd_id``), 两边给同一个 cid 的番号可以不同
(``24vdd015`` 在 DMM 是 ``VDD-015``, 在 r18 是 ``RDTD-174``), 配信 cid 拆出的番号还可能带着门店码或商品尾巴
(``55T28-582``, ``SSIS00195RE-1``). 这些条目指向同一部作品, 清单里只该留一条:

- 同一个 content_id 的条目是同一部作品;
- 番号修正后 (``repair_number``) 相同的条目是同一部作品.

留哪一条: 番号与 cid 去掉门店码后的番号一致的优先 (``atad038`` 留 ``ATAD-038``, 不留 r18 给的 ``ATA-038``), 其次是修正后番号没变的,
再其次是番号短的、字典序小的 (确定性, 不依赖输入顺序). 修正后同号的几条先并成一条时, 普通商品的字段优先, 特典版 / 分片等带尾巴的商品只补缺
(``is_variant_listing``).

几条并成一条时标题有日文的优先 (``preferred_title``): r18 只有英文标题的行拿英文兜底, 不能盖掉另一条的日文标题.

配信 cid 的编号多补了一位 0 (``muge000003``、``1nhdtb000720``) 时按 cid 取番号 (``padded_cid_number``); 拆出来的字母标签恰是同一份一览里
另一种带数字的标签去掉数字 (``T-38003`` 与 ``T38-033`` 同在) 时, 按那种标签重拆 (``T38-003``).
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ..parsing.actor_name import split_actor_aliases
from .editions import parse_cid, special_title
from .models import SeriesWork
from .work_number import canonical_number, repair_number

__all__ = [
    "cid_number",
    "fill_gaps",
    "group_same_work",
    "has_japanese",
    "is_variant_listing",
    "listed_number",
    "merge_columns",
    "normalize_works",
    "number_key",
    "one_per_work",
    "padded_cid_number",
    "pick_primary",
    "preferred_title",
]

_JAPANESE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_TITLE_MARKS = re.compile(r"【[^】]*】|（[^）]*）|\([^)]*\)|\[[^\]]*\]")
"""括号里的商品标注 (``（ブルーレイディスク）``、``（2枚組）``、``【FANZA限定】``): 判断标题有没有日文时不算."""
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


_PADDED_CID = re.compile(r"^(?:[a-z]_\d+|\d+)?(?P<label>[a-z]+)(?P<digits>0\d{5,})$")
_ALPHA_NUMBER = re.compile(r"^(?P<label>[A-Z]+)-(?P<digits>\d{4,})$")
_DIGIT_LABEL = re.compile(r"^(?P<alpha>[A-Z]+)(?P<num>\d{1,3})-\d+$")
_NUMBER_KEY = re.compile(r"^\d*(?P<label>[A-Z][A-Z\d]*?)-?0*(?P<digits>\d+)$")
_NUMBER_TAIL = re.compile(r"\d[A-Z]{1,4}$")


def padded_cid_number(content_id: str | None) -> str | None:
    """编号补成 6 位以上、多出的开头是 0 的配信 cid (``muge000003`` / ``1nhdtb000720``) → ``MUGE-003`` / ``NHDTB-720``; 其余返回 None.

    DMM 拆配信 cid 时把超出 5 位的数字并进标签 (``t2800595`` 是 ``T28-595``), 多补的 0 也会被并进去成 ``MUGE0-3``; 开头是 0 的多余位只是补零.
    """
    if not content_id:
        return None
    match = _PADDED_CID.match(content_id.strip().lower())
    if match is None:
        return None
    return canonical_number(f"{match['label']}-{int(match['digits'])}")


def listed_number(number: str, content_id: str | None) -> str:
    """一览里一条作品的番号: 补零过多的配信 cid 按 cid 取 (``padded_cid_number``), 否则修正写法 (``repair_number``)."""
    return padded_cid_number(content_id) or repair_number(number)


def is_variant_listing(number: str, content_id: str | None, title: str | None) -> bool:
    """是不是同号商品里带尾巴的那种 (特典版、分片等): cid 数字后有字母、番号修正前末尾带字母, 或标题带特典标记."""
    parts = parse_cid(content_id) if content_id else None
    if parts is not None and parts.suffix:
        return True
    if _NUMBER_TAIL.search(number.strip().upper()):
        return True
    return special_title(title)


def number_key(number: str) -> tuple[str, int] | None:
    """只差门店码与补零的写法共用的键: ``55T38-9`` / ``T38-009`` → ``("T38", 9)``, ``24ID-017`` / ``ID-17`` → ``("ID", 17)``.

    开头的数字一律去掉, 所以 ``24ID-017`` 与 ``25ID-017`` 也同键: 只在键唯一时拿来认同一部. 末尾带字母的写法 (版本) 没有键.
    """
    match = _NUMBER_KEY.match(number.strip().upper())
    return (match["label"], int(match["digits"])) if match else None


def _relabel(number: str, labels: Iterable[str]) -> str:
    """``T-38003`` 这类按补零 cid 拆出的番号: 一览里有 ``T38`` 这种「同字母 + 数字」的标签且编号以那串数字开头时重拆成 ``T38-003``."""
    match = _ALPHA_NUMBER.match(number)
    if match is None:
        return number
    found = {
        f"{label}-{int(rest):03d}"
        for label in labels
        if (parts := _DIGIT_LABEL.match(f"{label}-0")) is not None
        and parts["alpha"] == match["label"]
        and match["digits"].startswith(parts["num"])
        and (rest := match["digits"][len(parts["num"]) :])
    }
    return found.pop() if len(found) == 1 else number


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


def has_japanese(title: str) -> bool:
    """标题里有假名或汉字 (纯汉字的原题也算); 括号标注里的不算."""
    return _JAPANESE.search(_TITLE_MARKS.sub("", title)) is not None


def preferred_title(primary: str | None, other: str | None) -> str | None:
    """两个标题取一个: ``primary`` 为准, 空时用 ``other``; ``primary`` 没有日文 (r18 只有英文标题时的兜底) 而 ``other`` 有时用 ``other``.

    只有括号标注里有日文的不算 (罗马字片名加上「（ブルーレイディスク）」不比原片名更好)."""
    if not primary:
        return other or primary
    if other and not has_japanese(primary) and has_japanese(other):
        return other
    return primary


def _cast_names(actors: Iterable[str]) -> set[str]:
    """名单里各人的本名 (去掉括号别名与空白, NFKC)."""
    names = (split_actor_aliases(unicodedata.normalize("NFKC", actor))[0] for actor in actors)
    return {"".join(name.split()) for name in names} - {""}


def named_in_title(title: str | None, actors: Iterable[str]) -> bool:
    """(fork) 至少两位、而且全部写在日文标题里的名单: 标题替名单作证."""
    names = _cast_names(actors)
    text = "".join(unicodedata.normalize("NFKC", title or "").split())
    return len(names) >= 2 and has_japanese(text) and all(name in text for name in names)


def shares_cast(first: Iterable[str], second: Iterable[str]) -> bool:
    """(fork) 两份名单有没有同一个人 (按本名)."""
    return bool(_cast_names(first) & _cast_names(second))


def keeps_named_cast(title: str | None, stored: Sequence[str], incoming: Sequence[str]) -> bool:
    """(fork) 已存的名单有标题作证、新来的与它一个人都不重合也没有作证: 保留已存的 (r18.dev 的演员会整批写错)."""
    return named_in_title(title, stored) and not shares_cast(stored, incoming) and not named_in_title(title, incoming)


_FILL = ("content_id", "title", "release", "cover_url", "actors", "runtime_mins", "category_ids")
_KIND = ("kind", "kind_source", "kind_reason", "kind_of", "kind_version", "llm_answer")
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
    for row in rows:
        out["title"] = preferred_title(out["title"], row.get("title"))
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
            "title": preferred_title(primary.title, other.title),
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
    """清单作品: 番号修正 (``listed_number``) 后同号的并成一条, 再同一部作品只留一条.

    同号的几条里普通商品为准 (都是或都不是带尾巴的商品时先出现的为准), 缺的字段由其余补.
    """
    numbered = [(listed_number(work.number, work.content_id), work) for work in works]
    labels = {number.partition("-")[0] for number, _ in numbered if _DIGIT_LABEL.match(number)}
    merged: dict[str, SeriesWork] = {}
    variant: dict[str, bool] = {}
    for number, work in numbered:
        if padded_cid_number(work.content_id) is not None:
            number = _relabel(number, labels)
        odd = is_variant_listing(work.number, work.content_id, work.title)
        work = work.model_copy(update={"number": number})
        known = merged.get(number)
        if known is None:
            merged[number], variant[number] = work, odd
        elif variant[number] and not odd:
            merged[number], variant[number] = fill_gaps(work, known), False
        else:
            merged[number] = fill_gaps(known, work)
    return list(one_per_work(merged).values())
