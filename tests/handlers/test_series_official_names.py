"""片商官网叫法与 DMM 叫法对照: 官网这么叫、DMM 又挂了系列的影片够多才自动合并, 不够的进待审; DMM 自己也用的名字不动."""

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings
from amane.config.manager import FacetDedupConfig
from amane.db.models import FacetDedupStatus, FacetKind, Metadata, Series
from amane.db.repos import FilmSeriesNames
from amane.handlers.facet_dedup import FacetDedupHandler
from amane.handlers.models import FacetDedupPayload
from amane.handlers.series_official_names import official_name_matches, unresolved_reason

if TYPE_CHECKING:
    from amane.db.repository import Repository

MAKER = "温泉旅行"
DMM = "二人きりの温泉旅行シリーズ"
OTHER = "まったく別の企画"


def _film(number: str, series: str | None, maker: str | None, dmm: str | None = None, dmm_id: str | None = None):
    return FilmSeriesNames(
        number, series, {"official": maker} if maker else {}, {(dmm, dmm_id)} if dmm is not None else set()
    )


def _pairs(count: int, dmm: str = DMM, dmm_id: str = "7", maker: str = MAKER, prefix: str = "P"):
    return [_film(f"{prefix}-{i}", dmm, maker, dmm, dmm_id) for i in range(count)]


LONE = _film("X-1", MAKER, MAKER)


@pytest.mark.parametrize(
    ("films", "expected"),
    [
        pytest.param([LONE, *_pairs(2)], [(MAKER, DMM, "7", True)], id="related-two-films"),
        pytest.param([LONE, *_pairs(1)], [(MAKER, DMM, "7", False)], id="related-one-film-is-review"),
        pytest.param([LONE, *_pairs(3, OTHER)], [(MAKER, OTHER, "7", True)], id="unrelated-three-films"),
        pytest.param([LONE, *_pairs(2, OTHER)], [(MAKER, OTHER, "7", False)], id="unrelated-two-films-is-review"),
        # 名字不相干时另要占 8 成
        pytest.param(
            [LONE, *_pairs(3, OTHER), *_pairs(1, "三つ目", "8", prefix="Q")],
            [(MAKER, OTHER, "7", False)],
            id="unrelated-share",
        ),
        # 同一个官网叫法散在两个 DMM 系列里: 不知道是哪个, 不提
        pytest.param([LONE, *_pairs(3), *_pairs(2, OTHER, "8", prefix="Q")], [], id="no-clear-lead"),
        # DMM 自己也有叫这个名字的系列: 不是官网的另一种叫法
        pytest.param([LONE, *_pairs(5), _film("D-1", None, None, MAKER, "9")], [], id="dmm-uses-the-name"),
        # 本片镜像里有另一个系列的 ID, 也算一份对照
        pytest.param(
            [_film("X-1", MAKER, MAKER, OTHER, "7"), *_pairs(3, OTHER)],
            [(MAKER, OTHER, "7", True)],
            id="own-film-listed-elsewhere",
        ),
        # 只有本片自己: 没有别的本地系列可并
        pytest.param([_film("X-1", MAKER, MAKER, OTHER, "7")], [], id="no-other-local-series"),
        # 系列名不是官网给的 (只有第三方站): 没有对照的依据
        pytest.param([_film("X-1", MAKER, None), *_pairs(5)], [], id="name-not-from-maker"),
        # 官网名字与库里的系列对不上 (这部片的系列取自别处)
        pytest.param([_film("X-1", "別の系列", MAKER), *_pairs(5)], [], id="film-has-another-series"),
        # 没有系列 ID 的 DMM 快照 (存档页) 不算对照
        pytest.param([LONE, *_pairs(5, dmm_id="")], [], id="dmm-name-without-id"),
        # 官网名打码、库里是还原后的写法
        pytest.param(
            [_film("X-1", "強制の温泉", "強●の温泉"), *_pairs(2, maker="強●の温泉", dmm="二人の強制の温泉")],
            [("強制の温泉", "二人の強制の温泉", "7", True)],
            id="masked-maker-name",
        ),
        pytest.param([], [], id="empty"),
    ],
)
def test_official_name_matches(films: list[FilmSeriesNames], expected: list[tuple[str, str, str, bool]]) -> None:
    films = [FilmSeriesNames(f.number, f.series, f.maker, {(n, i or None) for n, i in f.dmm}) for f in films]
    found = official_name_matches(films, set())
    assert [(m.name, m.target, m.dmm_series_id, m.sure) for m in found] == expected


def test_identified_series_is_left_alone() -> None:
    assert official_name_matches([LONE, *_pairs(5)], {MAKER}) == []


def test_reason_lists_the_films() -> None:
    [match] = official_name_matches([LONE, *_pairs(7)], set())
    assert match.numbers == tuple(f"P-{i}" for i in range(7)) and match.total == 7
    assert "7 部" in match.reason and "P-0" in match.reason and "P-6" not in match.reason and DMM in match.reason


async def _store(repo: Repository, films: Sequence[tuple[str, str, dict[str, Any]]], studio: str = "S") -> None:
    async with repo._write_session() as session:
        for name in dict.fromkeys(series for _, series, _ in films):
            session.add(Series(name=name))
        for number, series, raw in films:
            session.add(Metadata(number=number, series=series, studio=studio, raw=raw))
        await session.commit()


def _raw(maker: str | None = MAKER, dmm: str | None = None, **marks: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    if maker:
        raw["official"] = {"series": maker, **marks}
    if dmm:
        raw["r18dev:jp"] = {"series": dmm, "series_id": "7"}
    return raw


async def _dedup(repo: Repository, **config: Any) -> None:
    hot = HotSettings()
    hot.facet_dedup = FacetDedupConfig(**config)
    await FacetDedupHandler(repo, hot).handle(FacetDedupPayload(kind=FacetKind.SERIES, deterministic_only=True))


async def _series_of(repo: Repository, number: str) -> str | None:
    film = await repo.get_metadata_by_number(number)
    assert film is not None
    return film.series


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pairs", "config", "status", "after"),
    [
        pytest.param(2, {}, FacetDedupStatus.AUTO_MERGED, DMM, id="auto"),
        pytest.param(1, {}, FacetDedupStatus.PENDING, MAKER, id="too-few"),
        pytest.param(2, {"auto_merge": False}, FacetDedupStatus.PENDING, MAKER, id="auto-merge-off"),
    ],
)
async def test_dedup_merges_maker_name_into_dmm_series(
    repo: Repository, pairs: int, config: dict[str, Any], status: FacetDedupStatus, after: str
) -> None:
    await _store(repo, [("X-1", MAKER, _raw()), *((f"P-{i}", DMM, _raw(dmm=DMM)) for i in range(pairs))])
    await _dedup(repo, **config)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is status and row.suggested_canonical == DMM and "P-0" in (row.reason or "")
    assert await _series_of(repo, "X-1") == after


@pytest.mark.asyncio
async def test_rejected_pair_is_not_merged_again(repo: Repository) -> None:
    await _store(repo, [("X-1", MAKER, _raw()), ("P-1", DMM, _raw(dmm=DMM))])
    await _dedup(repo)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.id is not None
    await repo.reject_facet_dedup(row.id)
    async with repo._write_session() as session:
        session.add(Metadata(number="P-2", series=DMM, studio="S", raw=_raw(dmm=DMM)))
        await session.commit()
    await _dedup(repo)
    assert await _series_of(repo, "X-1") == MAKER


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "marks",
    [
        pytest.param({"_stale": {"reason": "timeout"}}, id="stale"),
        pytest.param({"_identity": {"state": "excluded"}}, id="other-film"),
        pytest.param({"_identity": None}, id="broken-mark"),
        pytest.param({"series": "  "}, id="blank"),
        pytest.param({"series": 3}, id="not-text"),
    ],
)
async def test_unusable_snapshots_are_not_evidence(repo: Repository, marks: dict[str, Any]) -> None:
    await _store(repo, [("X-1", MAKER, _raw()), *((f"P-{i}", DMM, _raw(dmm=DMM, **marks)) for i in range(3))])
    films = {film.number: film for film in await repo.list_film_series_names()}
    assert films["X-1"].maker == {"official": MAKER}
    assert all(films[f"P-{i}"].maker == {} and films[f"P-{i}"].dmm == {(DMM, "7")} for i in range(3))
    await _dedup(repo)
    assert await _series_of(repo, "X-1") == MAKER


@pytest.mark.parametrize(
    ("raws", "expected"),
    [
        pytest.param(
            [{"official": {"series": MAKER}, "dmm": {"series": None}}],
            "没有官方编号: 系列名只有 片商官网 给; DMM 或 r18 收录了 X-0, 但没有挂系列",
            id="listed-without-series",
        ),
        pytest.param(
            [{"wayback_official": {"series": MAKER}, "local_nfo": {"series": MAKER}, "wayback_dmm": {"title": "t"}}],
            "没有官方编号: 系列名只有 片商官网 给; DMM 与 r18 没有 X-0 (没上架或已下架)",
            id="not-listed",
        ),
        pytest.param(
            [
                {"prestige": {"series": MAKER}, "mgstage": {"series": MAKER}, "r18dev:jp": {}},
                {"javbus": {"series": MAKER}},
            ],
            "系列名只有 片商官网、MGStage、javbus 给; DMM 或 r18 收录了 X-0, 但没有挂系列; DMM 与 r18 没有 X-1 (没上架或已下架)",
            id="mixed",
        ),
        # 旧快照、别的系列名、旧 NFO 都不算来源
        pytest.param(
            [{"official": {"series": MAKER, "_stale": {}}, "dmm": {"series": OTHER}, "local_nfo": {"series": MAKER}}],
            "没有官方编号: 现在没有网站给这个系列名; DMM 或 r18 收录了 X-0, 但没有挂系列",
            id="no-source",
        ),
        pytest.param([], "现在没有网站给这个系列名", id="no-films"),
    ],
)
def test_unresolved_reason(raws: list[dict[str, Any]], expected: str) -> None:
    films = [Metadata(number=f"X-{i}", series=MAKER, raw=raw) for i, raw in enumerate(raws)]
    assert unresolved_reason(MAKER, films) == expected
