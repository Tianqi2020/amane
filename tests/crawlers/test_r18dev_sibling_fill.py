"""(fork) 主记录空的导演 / 系列 / 厂牌从同一部片的其它商品记录补; 补到 6 位的品番也认得."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from amane.crawlers.r18dev.models import R18Named, R18Person
from amane.crawlers.r18dev.repository import R18Repository

_TITLE = "编出来的一部测试影片的完整标题"


def _row(cid: str, service: str, **extra: Any) -> dict:
    base = {
        "content_id": cid,
        "service_code": service,
        "dvd_id": "XYZ-101",
        "title_ja": _TITLE,
        "maker_id": 7,
        "label_id": None,
        "series_id": None,
        "release_date": date(2020, 1, 10),
        "runtime_mins": 120,
    }
    return base | extra


class _Result:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def mappings(self) -> _Result:
        return self

    def all(self) -> list[dict]:
        return self._rows


class _Session:
    """按 ``find_video_rows`` 的参数过滤行; 带 ``maker`` 参数的是另起番号那条查询."""

    def __init__(self, rows: list[dict], window: list[dict]) -> None:
        self.rows, self.window = rows, window

    async def execute(self, statement: object, params: dict[str, Any]) -> _Result:
        if "maker" in params:
            return _Result(self.window)
        wanted = {params["number"].upper()}
        return _Result(
            [r for r in self.rows if (r["dvd_id"] or "").upper() in wanted or r["content_id"] in params["cids"]]
        )


class _Repo(R18Repository):
    def __init__(
        self,
        rows: list[dict],
        *,
        directors: dict[str, list[int]] | None = None,
        window: list[dict] | None = None,
        cast: dict[str, list[int]] | None = None,
    ) -> None:
        super().__init__(_Session(rows, window or []))  # type: ignore[arg-type]
        self._by_cid = directors or {}
        self._cast = cast or {}

    async def _get_named(self, table: str, entity_id: int | None) -> R18Named | None:
        return None if entity_id is None else R18Named(id=entity_id, name_ja=f"{table}-{entity_id}")

    async def _actresses(self, content_id: str) -> list[R18Person]:
        return [R18Person(id=i) for i in self._cast.get(content_id, [])]

    async def _actors(self, content_id: str) -> list[R18Person]:
        return []

    async def _directors(self, content_id: str) -> list[R18Person]:
        return [R18Person(id=i, name_kanji=f"导演{i}") for i in self._by_cid.get(content_id, [])]

    async def _categories(self, content_id: str) -> list[R18Named]:
        return []

    async def _trailer(self, content_id: str) -> None:
        return None


async def _detail(repo: _Repo):
    detail = await repo.get_detail("XYZ-101")
    assert detail is not None
    return detail


def _main(**extra: Any) -> dict:
    return _row("xyz00101", "digital", **extra)


@pytest.mark.asyncio
async def test_empty_fields_come_from_the_other_records_of_the_same_film() -> None:
    rows = [_main(), _row("xyz101", "mono", label_id=5), _row("xyz101r", "rental", series_id=9)]
    detail = await _detail(_Repo(rows, directors={"xyz101": [3]}))
    assert [p.id for p in detail.directors] == [3]
    assert detail.label is not None and detail.label.id == 5
    assert detail.series is not None and detail.series.id == 9


@pytest.mark.asyncio
async def test_values_of_the_main_record_are_kept() -> None:
    rows = [_main(label_id=1, series_id=2), _row("xyz101", "mono", label_id=5, series_id=9)]
    detail = await _detail(_Repo(rows, directors={"xyz00101": [1], "xyz101": [3]}))
    assert [p.id for p in detail.directors] == [1]
    assert detail.label is not None and detail.label.id == 1
    assert detail.series is not None and detail.series.id == 2


@pytest.mark.asyncio
async def test_conflicting_records_are_not_chosen() -> None:
    rows = [_main(), _row("xyz101", "mono", label_id=5), _row("xyz101r", "rental", label_id=6)]
    detail = await _detail(_Repo(rows, directors={"xyz101": [3], "xyz101r": [4]}))
    assert detail.directors == []
    assert detail.label is None


@pytest.mark.asyncio
@pytest.mark.parametrize("other", [{"maker_id": 8}, {"title_ja": "同一个番号被别家用在完全不同的作品上"}])
async def test_another_film_under_the_same_number_gives_nothing(other: dict) -> None:
    rows = [_main(), _row("33xyz101", "mono", label_id=5, **other)]
    detail = await _detail(_Repo(rows, directors={"33xyz101": [3]}))
    assert detail.directors == []
    assert detail.label is None


@pytest.mark.asyncio
async def test_limited_pressing_under_another_number() -> None:
    special = _row(
        "k9xyz101", "mono", dvd_id="K9XYZ-101", title_ja=f"【数量限定】{_TITLE} （ブルーレイディスク） 附赠品"
    )
    cast = {"xyz00101": [1], "k9xyz101": [1], "xyz00102": [2]}
    other = _row("xyz00102", "digital", dvd_id="XYZ-102", title_ja=f"{_TITLE} 续")
    repo = _Repo([_main()], directors={"k9xyz101": [3], "xyz00102": [4]}, window=[special, other], cast=cast)
    assert [p.id for p in (await _detail(repo)).directors] == [3]


@pytest.mark.asyncio
async def test_dvd_id_padded_to_six_digits_is_found() -> None:
    rows = [_row("7abr101r", "mono", dvd_id="XYZ-000101")]
    assert (await _detail(_Repo(rows))).video.content_id == "7abr101r"
