"""(fork) 主记录空着的导演 / 系列 / 厂牌, 从同一部片的其它商品记录补 (A-08).

同一部片在镜像里常有配信、通販、租赁几行, 各行填的项目不一样 (导演、厂牌常只记在实体行上). 规则:

- 主记录有值的不动;
- 只认同一番号、同一片商、标题一致的行; 该番号下没有记录给这一项时, 才看另起番号的版次 (限定盘 ``K9XXX-123``): 同一片商、发行日前后 60 天、
  出演相同、去掉书名号式记号后以主记录的整个标题开头;
- 几条记录写法冲突 (值不同) 的不自动选.

查询走 ``R18Repository`` 现成的取数方法; 离线补存量见 ``sources/mirror_fill.py``.
"""

import datetime
import re
import unicodedata
from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import text

from .models import R18VideoDetail

if TYPE_CHECKING:
    from .repository import R18Repository

__all__ = ["fill_from_siblings", "same_work_rows", "title_key"]

_MARKS = re.compile(r"【[^】]*】")
_MIN_PREFIX = 10
"""标题只是开头相同时, 短的那个至少这么长 (太短的是系列名, 不能认作同一部)."""
_MIN_OTHER_NUMBER = 15
_WINDOW = datetime.timedelta(days=60)


def title_key(value: object) -> str:
    """比标题用: 全半角归一, 去掉 【…】 记号, 只留文字与数字 (波浪线、打码符号、标点各行写法不同)."""
    normalized = unicodedata.normalize("NFKC", value if isinstance(value, str) else "")
    return "".join(ch for ch in _MARKS.sub("", normalized).casefold() if ch.isalnum())


def same_title_start(a: str, b: str) -> bool:
    """规范化后的两个标题相同, 或短的那个 (至少 ``_MIN_PREFIX`` 字) 是另一个的开头."""
    return a == b or (min(len(a), len(b)) >= _MIN_PREFIX and (a.startswith(b) or b.startswith(a)))


def _titles_agree(main: dict, other: dict) -> bool:
    a, b = title_key(main.get("title_ja")), title_key(other.get("title_ja"))
    if a and b:
        return same_title_start(a, b)
    # 有一行没有日文标题: 只认发售日相同的
    return main.get("release_date") is not None and main.get("release_date") == other.get("release_date")


def same_work_rows(main: dict, rows: Sequence[dict]) -> list[dict]:
    """``rows`` (同一番号的各行) 里与主记录同一片商、标题一致的其它行."""
    maker = main.get("maker_id")
    if maker is None:
        return []
    mine = (main.get("content_id"), main.get("service_code"))
    return [
        row
        for row in rows
        if (row.get("content_id"), row.get("service_code")) != mine
        and row.get("maker_id") == maker
        and _titles_agree(main, row)
    ]


async def _other_number_rows(repo: R18Repository, main: dict) -> list[dict]:
    """另起番号的版次 (见模块说明)."""
    maker, released, key = main.get("maker_id"), main.get("release_date"), title_key(main.get("title_ja"))
    if maker is None or not isinstance(released, datetime.date) or len(key) < _MIN_OTHER_NUMBER:
        return []
    result = await repo.session.execute(
        text(
            "SELECT content_id, service_code, title_ja, maker_id, label_id, series_id, release_date FROM derived_video "
            "WHERE maker_id = :maker AND release_date >= :since AND release_date <= :until AND title_ja IS NOT NULL "
            "ORDER BY release_date ASC NULLS LAST, content_id, service_code"
        ),
        {"maker": maker, "since": released - _WINDOW, "until": released + _WINDOW},
    )
    found = [
        dict(row)
        for row in result.mappings().all()
        if row["content_id"] != main.get("content_id") and title_key(row["title_ja"]).startswith(key)
    ]
    if not found:
        return []
    cast = {p.id for p in await repo._actresses(str(main["content_id"]))}
    if not cast:
        return []
    return [row for row in found if {p.id for p in await repo._actresses(str(row["content_id"]))} == cast]


async def fill_from_siblings(repo: R18Repository, number: str, main: dict, detail: R18VideoDetail) -> R18VideoDetail:
    """补好的详情; 没有可补的原样返回."""
    wanted = [name for name in ("directors", "series", "label") if not getattr(detail, name)]
    if not wanted or main.get("maker_id") is None:
        return detail
    updates: dict[str, object] = {}
    rows = same_work_rows(main, await repo.find_video_rows(number))
    others: list[dict] | None = None
    for name in wanted:
        values = await _values(repo, name, rows)
        if not values:
            if others is None:
                others = await _other_number_rows(repo, main)
            values = await _values(repo, name, others)
        if len(values) == 1 and (value := await _load(repo, name, *values.values())):
            updates[name] = value
    return detail.model_copy(update=updates) if updates else detail


async def _values(repo: R18Repository, name: str, rows: Sequence[dict]) -> dict[object, object]:
    """这些行给出的不同取值 ``{比对键: 取数依据}``."""
    if name != "directors":
        column = f"{name}_id"
        return {row[column]: row[column] for row in rows if row.get(column) is not None}
    out: dict[object, object] = {}
    for content_id in dict.fromkeys(str(row["content_id"]) for row in rows):
        if people := await repo._directors(content_id):
            out[frozenset(p.id for p in people)] = people
    return out


async def _load(repo: R18Repository, name: str, value: object) -> object:
    if name == "directors":
        return value
    assert isinstance(value, int)
    return await repo._get_named("derived_series" if name == "series" else "derived_label", value)
