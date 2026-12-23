"""不同片商的同名系列分开存: 影片的 DMM 系列 ID 与片商都和那个名字的主人不同时, 名字带上片商."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.db.models import FacetKind, FacetRule, FacetRuleAction, Metadata, Series
from amane.db.repos.series_namesakes import is_named

if TYPE_CHECKING:
    from amane.db.repository import Repository

NAME = "甲シリーズ"
SEPARATE = "甲シリーズ（B社）"


def _raw(series_id: str | None, name: str = NAME, site: str = "dmm", **marks: Any) -> dict[str, Any]:
    return {site: {"series": name, "series_id": series_id, **marks}}


async def _seed(repo: Repository, films: list[tuple[str, dict[str, Any]]]) -> None:
    """库里已有的影片, 都写在同一个名字下: (片商, 快照)."""
    async with repo._write_session() as session:
        session.add(Series(name=NAME))
        for index, (studio, raw) in enumerate(films):
            session.add(Metadata(number=f"SEED-{index}", series=NAME, studio=studio, raw=raw))
        await session.commit()


A1, A2 = ("A社", _raw("1")), ("A社", _raw("1", site="r18dev:jp"))
_EXCLUDED: dict[str, Any] = {"_identity": {"state": "excluded"}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing", "studio", "raw", "expected"),
    [
        pytest.param([A1, A2], "B社", _raw("2"), SEPARATE, id="another-maker-another-id"),
        pytest.param([A1], "B社", _raw("2", site="r18dev:jp"), SEPARATE, id="tie-goes-to-the-first"),
        pytest.param([A1], "B社", _raw("2", name="甲●リーズ"), SEPARATE, id="masked-snapshot-name"),
        pytest.param([A1], "B社", _raw("1"), NAME, id="joint-series-same-id"),
        pytest.param([A1], "A社", _raw("2"), NAME, id="same-maker-two-ids"),
        pytest.param([A1], "B社", _raw(None), NAME, id="no-id"),
        pytest.param([A1], "B社", {"official": {"series": NAME}}, NAME, id="maker-site-only"),
        pytest.param([A1], "B社", _raw("2", name="乙シリーズ"), NAME, id="id-of-another-series"),
        pytest.param([A1], "B社", _raw("2", **_EXCLUDED), NAME, id="excluded-snapshot"),
        pytest.param([A1], None, _raw("2"), NAME, id="no-studio"),
        pytest.param([("A社", {})], "B社", _raw("2"), NAME, id="owner-has-no-id"),
        pytest.param([("A社", _raw("1", _stale={}))], "B社", _raw("2"), NAME, id="owner-only-stale"),
        # 这个名字多数是本片这一家的: 分开的是少数的那家, 不是它
        pytest.param([A1, ("B社", _raw("2"))], "B社", _raw("2"), NAME, id="own-side-is-the-majority"),
        # 镜像把片挂到了别家的同名系列, DMM 页面优先
        pytest.param([A1], "A社", _raw("1") | _raw("2", site="r18dev:jp"), NAME, id="dmm-page-first"),
        pytest.param([], "B社", _raw("2"), NAME, id="empty-library"),
    ],
)
async def test_namesake_of_another_maker_is_stored_apart(
    repo: Repository, existing: list[tuple[str, dict[str, Any]]], studio: str | None, raw: dict[str, Any], expected: str
) -> None:
    await _seed(repo, existing)
    film = await repo.upsert_metadata("NEW-1", series=NAME, studio=studio, raw=raw)
    assert film.series == expected
    preview = await repo.preview_facet_names("NEW-1", film.id, {"series": NAME, "studio": studio}, raw=raw)
    assert preview["series"] == expected
    # 重写不会再套一层
    again = await repo.upsert_metadata("NEW-1", series=film.series, studio=studio, raw=raw)
    assert again.series == expected


@pytest.mark.asyncio
async def test_user_merge_rule_wins(repo: Repository) -> None:
    await _seed(repo, [A1])
    async with repo._write_session() as session:
        session.add(
            FacetRule(kind=FacetKind.SERIES, source_name=SEPARATE, action=FacetRuleAction.ALIAS, target_name=NAME)
        )
        await session.commit()
    assert (await repo.upsert_metadata("NEW-1", series=NAME, studio="B社", raw=_raw("2"))).series == NAME


@pytest.mark.asyncio
async def test_separate_series_keeps_its_dmm_id(repo: Repository) -> None:
    """分开后的名字与 DMM 的写法不同, 编号仍算它的."""
    await _seed(repo, [A1])
    await repo.upsert_metadata("NEW-1", series=NAME, studio="B社", raw=_raw("2"))
    rows = {(series, name, series_id) for series, _site, name, series_id in await repo.list_series_site_ids()}
    assert rows == {(NAME, NAME, "1"), (SEPARATE, SEPARATE, "2")}


@pytest.mark.parametrize(
    ("series", "name", "studio", "expected"),
    [
        (SEPARATE, NAME, "B社", True),
        (SEPARATE, "甲●リーズ", "B社", True),
        (SEPARATE, NAME, "A社", False),
        (SEPARATE, NAME, None, False),
        (SEPARATE, "乙シリーズ", "B社", False),
        (NAME, NAME, "B社", False),
        (None, NAME, "B社", False),
        ("", "", "", False),
    ],
)
def test_is_named(series: str | None, name: str, studio: str | None, expected: bool) -> None:
    assert is_named(series, name, studio) is expected
