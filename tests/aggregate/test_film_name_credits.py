"""(fork) 库里影片的署名: 哪个艺名最近还在用."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from amane.aggregate.film_name_credits import NameCredit, NewestCredit, film_credit, newest_credit

OWN = {"新名", "旧名"}


def _cast(*names: str, **extra: object) -> dict[str, object]:
    return {"actors": [{"name": n, **extra} for n in names]}


@pytest.mark.parametrize(
    ("raw", "title", "name", "replaced"),
    [
        pytest.param({"dmm": _cast("新名")}, "作品", "新名", (), id="官方署名"),
        pytest.param({"avbase": _cast("旧名", "別人")}, None, "旧名", (), id="avbase 影片页"),
        pytest.param({"dmm": _cast("新名（旧名）")}, "作品", "新名", (("新名", "旧名"),), id="官方括号里是旧名"),
        pytest.param({"avbase": _cast("新名（旧名）")}, "作品", "新名", (), id="投稿站的括号不算官方说法"),
        pytest.param({"dmm": _cast("新名（別名義）")}, "作品", "新名", (), id="括号里不是她已知的名字"),
        pytest.param({"dmm": _cast("新名"), "official": _cast("旧名")}, "作品", None, (), id="各来源写法不同"),
        pytest.param({"dmm": _cast("新名", "a", "b", "c", "d")}, "作品", None, (), id="人数多"),
        pytest.param({"dmm": _cast("新名")}, "新名 BEST 4時間", None, (), id="合集"),
    ],
)
def test_film_credit(raw: dict[str, object], title: str | None, name: str | None, replaced: object) -> None:
    found = film_credit("AAA-001", "2024-01-02", title, raw, OWN)
    assert found is not None
    assert replace(found, solo=False) == NameCredit(
        "AAA-001",
        date(2024, 1, 2),
        name,
        replaced,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("raw", "release", "others"),
    [
        pytest.param({"r18dev": _cast("旧名")}, "2024-01-02", set(), id="r18dev 改名后仍写旧名"),
        pytest.param({"javdb": _cast("新名")}, "2024-01-02", set(), id="索引站老片也写现名"),
        pytest.param({"local_nfo": _cast("新名")}, "2024-01-02", set(), id="旧 NFO"),
        pytest.param({"dmm": _cast("新名")}, None, set(), id="没有日期"),
        pytest.param({"dmm": _cast("新名")}, "不明", set(), id="日期不合格式"),
        pytest.param({"dmm": _cast("新名")}, "2024-01-02", {"新名"}, id="同片另一位也叫这个名字"),
        pytest.param({"dmm": _cast("新名", gender="male")}, "2024-01-02", set(), id="男演员"),
        pytest.param({"dmm": {"actors": None}, "avbase": None}, "2024-01-02", set(), id="没有名单"),
        pytest.param(None, "2024-01-02", set(), id="没有快照"),
    ],
)
def test_films_that_do_not_credit_her(raw: dict[str, object] | None, release: str | None, others: set[str]) -> None:
    assert film_credit("AAA-001", release, "作品", raw, OWN, others) is None


def _credit(number: str, day: str, name: str | None, *replaced: tuple[str, str]) -> NameCredit:
    return NameCredit(number, date.fromisoformat(day), name, replaced)


OLD = _credit("OLD-001", "2020-01-01", "旧名")
NEW = [_credit("NEW-001", "2022-01-01", "新名"), _credit("NEW-002", "2023-01-01", "新名")]


@pytest.mark.parametrize(
    ("credits", "beaten", "vouched", "expected"),
    [
        pytest.param([OLD, *NEW], ["旧名"], [], "新名", id="最近的署名明显更晚"),
        pytest.param([OLD, *NEW], ["新名"], [], "新名", id="展示名已经是它: 结果一样"),
        pytest.param([OLD, NEW[1]], ["旧名"], [], None, id="只有一部署新名"),
        pytest.param([OLD, NEW[1]], ["旧名"], ["新名"], "新名", id="只有一部, 资料站主名也是它"),
        pytest.param([OLD, *NEW], ["更晚的名字"], [], None, id="要取代的名字没署过: 可能更晚才改"),
        pytest.param([OLD, *NEW], ["旧名", "更晚的名字"], [], None, id="要比每个名字都新"),
        pytest.param([*NEW, _credit("OLD-002", "2022-09-01", "旧名")], ["旧名"], [], None, id="两个名字并用"),
        pytest.param(
            [_credit("NEW-000", "2019-01-01", "新名"), OLD, *NEW], ["旧名"], ["新名"], None, id="两个名字交替着用"
        ),
        pytest.param(
            [_credit("NEW-000", "2019-10-01", "新名"), OLD, *NEW], ["旧名"], [], "新名", id="改名前拍的片晚几个月发行"
        ),
        pytest.param([_credit("A-1", "2020-01-01", None)], ["旧名"], [], None, id="没有能用的署名"),
        pytest.param([], [], [], None, id="没有影片"),
        pytest.param([_credit("A-1", "2020-01-01", None, ("新名", "旧名"))], ["旧名"], [], "新名", id="官方括号"),
        pytest.param(
            [_credit("A-1", "2020-01-01", "新名", ("新名", "旧名"))], ["更晚的名字"], [], None, id="括号管不到"
        ),
        pytest.param(
            [
                _credit("A-1", "2020-01-01", None, ("新名", "旧名")),
                _credit("A-2", "2021-01-01", None, ("旧名", "新名")),
            ],
            ["旧名"],
            [],
            None,
            id="两部片的括号写反: 不下结论",
        ),
    ],
)
def test_newest_credit(credits: list[NameCredit], beaten: list[str], vouched: list[str], expected: str | None) -> None:
    found = newest_credit(credits, beaten, vouched)
    assert (found.name if found is not None else None) == expected


def test_basis_names_the_films() -> None:
    assert newest_credit([OLD, *NEW], ["旧名"], []) == NewestCredit(
        "新名", "影片最近署名「新名」NEW-002 (2023-01-01), 晚于 「旧名」OLD-001 (2020-01-01)"
    )
