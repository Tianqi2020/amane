"""合集识别的接口: 详情、修改、手动重算、列表徽标与筛选."""

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.compilation.avbase import AvbaseWork, WorkRef
from amane.compilation.kinds import (
    CompilationKind,
    FilmForm,
    LinkBasis,
    LinkLevel,
    OverlapBasis,
    OverlapPresence,
    OverlapRelation,
)
from amane.compilation.models import CompilationFilm, FormVerdict, Judgment, Link, Overlap, SoundResult
from amane.compilation.numbers import number_key
from amane.compilation.service import load_library, recompute
from amane.db.models import Metadata, TaskType

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest_asyncio.fixture
async def films(repo: Repository) -> dict[str, int]:
    """短片合并一部 (短片都不在库), 精选一部 (两部在库、一部不在), 只知道是合集的一部, 被库外合集收录的一部."""
    long = {"title": "ベスト総集編 8時間", "runtime": 480}
    values: dict[str, dict[str, Any]] = {
        "BAZX-268": {},
        "ONEX-077": {},
        "MDTM-729": {},
        "MDTM-734": {},
        "NSFS-190": long,
    }
    for number, fields in values.items():
        await repo.upsert_metadata(number, **fields)
    relations = {
        "BAZX-268": "ETQR-1 ETQR-2",
        "ONEX-077": "MDTM-729 MDTM-734 MDTM-800",
        "OFJE-300": "MDTM-734 MDTM-9",
    }
    works = [
        AvbaseWork(number, "", children=tuple(WorkRef(child) for child in children.split()))
        for number, children in relations.items()
    ]
    works.append(AvbaseWork("MDTM-734", "", parents=(WorkRef("OFJE-300", "", "合集名"),)))
    await recompute(repo, await load_library(repo), works)
    items, _ = await repo.list_metadata(limit=50)
    return {item.number: item.id for item in items if item.id is not None}


def numbers(items: list[dict[str, Any]]) -> list[str]:
    return [item["number"] for item in items]


async def test_detail_shows_both_directions(client: AsyncClient, films: dict[str, int]) -> None:
    body = (await client.get(f"compilations/movie/{films['ONEX-077']}")).json()
    assert body["badge"] == {
        "kind": "selection",
        "total": 3,
        "in_library": 2,
        "level": "stated",
        "presence": "some",
    }
    assert numbers(body["sources"]) == ["MDTM-729", "MDTM-734", "MDTM-800"]
    assert [item["movie"] and item["movie"]["id"] for item in body["sources"]] == [
        films["MDTM-729"],
        films["MDTM-734"],
        None,
    ]
    source = (await client.get(f"compilations/movie/{films['MDTM-734']}")).json()
    assert source["badge"] is None
    assert [(item["number"], item["kind"]) for item in source["containers"]] == [
        ("OFJE-300", "selection"),
        ("ONEX-077", "selection"),
    ]


async def test_detail_of_an_unrelated_or_missing_film(client: AsyncClient) -> None:
    empty = {
        "badge": None,
        "sources": [],
        "candidates": [],
        "removed": [],
        "containers": [],
        "listening": False,
        "overlaps": [],
        "covering": [],
        "coverage": None,
        "form": None,
    }
    assert (await client.get("compilations/movie/9999")).json() == empty


async def test_edit_round_trip(client: AsyncClient, films: dict[str, int], stop_worker: None) -> None:
    url = f"compilations/movie/{films['BAZX-268']}/links"
    body = (await client.post(url, json={"source": "ETQR-1", "decision": "remove"})).json()
    assert numbers(body["sources"]) == ["ETQR-2"]
    assert numbers(body["removed"]) == ["ETQR-1"]
    body = (await client.post(url, json={"source": body["removed"][0]["key"], "decision": "clear"})).json()
    assert numbers(body["sources"]) == ["ETQR-1", "ETQR-2"]
    body = (await client.post(url, json={"source": "mdtm729", "decision": "keep"})).json()
    added = body["sources"][-1]
    assert (added["number"], added["level"], added["bases"]) == ("MDTM-729", "confirmed", ["user"])
    assert added["movie"]["id"] == films["MDTM-729"]


@pytest.mark.parametrize(
    ("film", "payload", "status", "message"),
    [
        ("BAZX-268", {"source": "BAZX-268", "decision": "keep"}, 422, "影片不能收录自己"),
        ("BAZX-268", {"source": "  ", "decision": "keep"}, 422, "番号不能为空"),
        ("BAZX-268", {"source": "", "decision": "keep"}, 422, None),
        ("BAZX-268", {"source": "A-1", "decision": "maybe"}, 422, None),
        (None, {"source": "A-1", "decision": "keep"}, 404, "影片不存在"),
    ],
)
async def test_invalid_edits(
    client: AsyncClient,
    films: dict[str, int],
    film: str | None,
    payload: dict[str, str],
    status: int,
    message: str | None,
    stop_worker: None,
) -> None:
    response = await client.post(f"compilations/movie/{films[film] if film else 9999}/links", json=payload)
    assert response.status_code == status
    if message is not None:
        assert response.json()["detail"] == message


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"compilation_kind": "clips"}, {"BAZX-268"}),
        ({"compilation_kind": ["clips", "selection"]}, {"BAZX-268", "ONEX-077", "NSFS-190"}),
        ({"compilation_kind": "recut"}, set()),
        ({"compilation_kind": "none"}, {"MDTM-729", "MDTM-734"}),
        ({"compilation_kind": ["none", "clips"]}, {"MDTM-729", "MDTM-734", "BAZX-268"}),
        ({"compilation_presence": "some"}, {"ONEX-077"}),
        ({"compilation_presence": "none"}, {"BAZX-268"}),
        ({"compilation_level": "stated"}, {"BAZX-268", "ONEX-077"}),
        ({"compilation_level": "inferred"}, set()),
        ({"compilation_kind": "selection", "compilation_level": "stated"}, {"ONEX-077"}),
    ],
)
async def test_list_filters(
    client: AsyncClient, films: dict[str, int], params: dict[str, str | list[str]], expected: set[str]
) -> None:
    body = (await client.get("metadata", params=params)).json()
    assert set(numbers(body["items"])) == expected
    assert body["total"] == len(expected)


async def test_list_and_detail_carry_the_badge(client: AsyncClient, films: dict[str, int]) -> None:
    items = {item["number"]: item["compilation"] for item in (await client.get("metadata")).json()["items"]}
    assert items["MDTM-729"] is None
    assert items["BAZX-268"]["kind"] == "clips"
    assert items["NSFS-190"] == {"kind": "selection", "total": 0, "in_library": 0, "level": None, "presence": None}
    detail = (await client.get(f"metadata/{films['BAZX-268']}")).json()
    assert detail["metadata"]["compilation"] == items["BAZX-268"]
    contained = {name: (await client.get(f"metadata/{films[name]}")).json()["contained_in"] for name in films}
    assert contained == {"BAZX-268": 0, "ONEX-077": 0, "MDTM-729": 1, "MDTM-734": 2, "NSFS-190": 0}
    for name, film_id in films.items():  # (fork) 收录关系条数, 页签据此显示
        body = (await client.get(f"compilations/movie/{film_id}")).json()
        listed = len(body["sources"]) + len(body["removed"])
        assert (await client.get(f"metadata/{film_id}")).json()["contains"] == listed, name


async def test_unknown_filter_value(client: AsyncClient) -> None:
    assert (await client.get("metadata", params={"compilation_kind": "mix"})).status_code == 422


async def test_sync_enqueues_one_task(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    first = await client.post("compilations/sync", params={"online": False})
    assert first.status_code == 202
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type == TaskType.COMPILATION_SYNC
    assert task.payload["online"] is False
    assert (await client.post("compilations/sync")).status_code == 409


async def test_sync_refused_when_disabled(client: AsyncClient, stop_worker: None) -> None:
    assert (await client.patch("config", json={"compilation": {"enabled": False}})).status_code == 200
    assert (await client.post("compilations/sync")).status_code == 409
    assert (await client.get("compilations/status")).json()["enabled"] is False


async def test_status(client: AsyncClient, films: dict[str, int]) -> None:
    body = (await client.get("compilations/status")).json()
    assert body == {
        "enabled": True,
        "kinds": {"clips": 1, "selection": 2},
        "works": 0,
        "pending": 0,
        "last_run": None,
    }


async def test_recheck_by_sound(app: FastAPI, client: AsyncClient, films: dict[str, int]) -> None:
    await app.state.runtime.sound.aclose()  # 不让它在后台做, 只看记没记下
    url = f"compilations/movie/{films['NSFS-190']}"
    assert (await client.post(f"{url}/sound")).status_code == 202
    assert (await client.get(url)).json()["listening"] is True
    assert (await client.get(f"compilations/movie/{films['ONEX-077']}")).json()["listening"] is False
    status = (await client.get("compilations/sound")).json()
    assert (status["asked"], status["films"], status["size"]) == (1, 0, 0)

    assert (await client.post("compilations/movie/9999/sound")).status_code == 404
    assert (await client.patch("config", json={"compilation": {"enabled": False}})).status_code == 200
    refused = await client.post(f"{url}/sound")
    assert (refused.status_code, refused.json()["detail"]) == (409, "合集识别未启用")


async def test_detail_tells_what_the_sound_said(client: AsyncClient, repo: Repository, films: dict[str, int]) -> None:
    works = [AvbaseWork("ONEX-077", "", children=(WorkRef("MDTM-729"), WorkRef("MDTM-734")))]
    keys = [number_key(number) for number in ("ONEX-077", "MDTM-729", "MDTM-734")]
    sounds = [
        SoundResult(keys[0], keys[1], ((0, 3000, 600),), matched=True),
        SoundResult(keys[0], keys[2], (), matched=False),
    ]
    await recompute(repo, await load_library(repo), works, sounds)
    body = (await client.get(f"compilations/movie/{films['ONEX-077']}")).json()
    assert [(item["number"], item["level"], item["unheard"], item["spans"]) for item in body["sources"]] == [
        ("MDTM-729", "confirmed", False, [{"start": 0, "end": 3000, "source_start": 600}]),
        ("MDTM-734", "stated", True, []),
    ]


async def test_candidate_links_do_not_count_as_contents(client: AsyncClient, repo: Repository) -> None:
    """(fork) 只有「可能的」收录关系的片不算有名单 (不为它显示收录页签); 查实的与用户去掉的算."""
    ids: dict[str, int] = {}
    for number in ("AAA-001", "AAA-002", "BBB-001", "BBB-002", "CCC-001"):
        meta = await repo.upsert_metadata(number)
        assert meta.id is not None
        ids[number] = meta.id

    def link(owner: str, source: str, **values: Any) -> Link:
        base: dict[str, Any] = {"bases": frozenset({LinkBasis.INFERRED})}
        return Link(owner, source, ids[owner], ids[source], **(base | values))

    links = (
        link("AAA-001", "CCC-001", candidate=True),
        link("AAA-002", "CCC-001", bases=frozenset({LinkBasis.SOUND})),
        link("BBB-001", "CCC-001", candidate=True, removed=True),
    )
    await repo.replace_compilations(Judgment(films=(), links=links))
    counts = {name: (await client.get(f"metadata/{ids[name]}")).json()["contains"] for name in ids}
    assert counts == {"AAA-001": 0, "AAA-002": 1, "BBB-001": 1, "BBB-002": 0, "CCC-001": 0}


async def add_films(repo: Repository, *numbers_: str) -> list[int]:
    ids: list[int] = []
    for number in numbers_:
        meta = await repo.upsert_metadata(number)
        assert meta.id is not None
        ids.append(meta.id)
    return ids


async def discard(repo: Repository, metadata_id: int) -> None:
    async with repo._write_session() as session:
        film = await session.get(Metadata, metadata_id)
        assert film is not None
        film.discarded_at = datetime.now(UTC)
        session.add(film)
        await session.commit()


def overlap(metadata_id: int, other_id: int, other_number: str, presence: OverlapPresence, **values: Any) -> Overlap:
    base: dict[str, Any] = {"relation": OverlapRelation.INCLUDED_IN, "basis": OverlapBasis.SOUND}
    return Overlap(metadata_id, other_id, other_number, presence, **(base | values))


async def test_detail_lists_overlaps_both_ways_and_hides_discarded(client: AsyncClient, repo: Repository) -> None:
    middle, outer, inner = await add_films(repo, "AAA-001", "BBB-001", "CCC-001")
    rows = (
        overlap(
            middle,
            outer,
            "BBB-001",
            OverlapPresence.CANDIDATE,
            unmatched_seconds=30.0,
            longest_gap_seconds=5.0,
            covered_ratio=0.99,
        ),
        overlap(inner, middle, "AAA-001", OverlapPresence.POSSIBLE, basis=OverlapBasis.STATED),
    )
    await repo.replace_compilations(Judgment(overlaps=rows))
    body = (await client.get(f"compilations/movie/{middle}")).json()
    [marked] = body["overlaps"]
    assert marked.pop("movie")["id"] == outer
    assert marked == {
        "number": "BBB-001",
        "presence": "candidate",
        "relation": "included_in",
        "basis": "sound",
        "unmatched_seconds": 30.0,
        "longest_gap_seconds": 5.0,
        "covered_ratio": 0.99,
    }
    [covered] = body["covering"]
    assert (covered["number"], covered["presence"], covered["movie"]["id"]) == ("CCC-001", "possible", inner)

    await discard(repo, outer)
    body = (await client.get(f"compilations/movie/{middle}")).json()
    assert body["overlaps"] == []
    assert numbers(body["covering"]) == ["CCC-001"]
    await discard(repo, inner)
    assert (await client.get(f"compilations/movie/{middle}")).json()["covering"] == []


async def test_detail_coverage_for_selection(client: AsyncClient, repo: Repository) -> None:
    owner, first, second = await add_films(repo, "AAA-001", "CCC-001", "CCC-002")
    library = await repo.create_library("片库", "/films")
    await repo.create_media_file(
        library.id or 0, path="/films/AAA-001.mp4", number="AAA-001", metadata_id=owner, duration=1000
    )
    film = CompilationFilm(owner, CompilationKind.SELECTION, total=3, in_library=2, level=LinkLevel.CONFIRMED)

    def link(source: str, source_id: int, **values: Any) -> Link:
        return Link("AAA-001", source, owner, source_id, bases=frozenset({LinkBasis.SOUND}), **values)

    links = (
        link("CCC-001", first, spans=((0, 400, 0),)),
        link("CCC-002", second, spans=((300, 600, 0),)),
        link("CCC-003", second, spans=((600, 1000, 0),), removed=True),
    )
    await repo.replace_compilations(Judgment(films=(film,), links=links))
    body = (await client.get(f"compilations/movie/{owner}")).json()
    assert body["coverage"] == {
        "sources_total": 3,
        "sources_in_library": 2,
        "film_seconds": 1000.0,
        "matched_ratio": 0.6,
        "unmatched_seconds": 400.0,
    }
    assert (await client.get(f"compilations/movie/{first}")).json()["coverage"] is None, "不是合集"
    await repo.replace_compilations(Judgment(films=(film,), links=(link("CCC-001", first),)))
    assert (await client.get(f"compilations/movie/{owner}")).json()["coverage"] is None, "没有声纹分段"


async def test_detail_form(client: AsyncClient, repo: Repository) -> None:
    short, other = await add_films(repo, "AAA-001", "BBB-001")
    await repo.replace_compilations(Judgment(forms=(FormVerdict(short, FilmForm.DIGITAL_SHORT, 600.0),)))
    assert (await client.get(f"compilations/movie/{short}")).json()["form"] == "digital_short"
    assert (await client.get(f"compilations/movie/{other}")).json()["form"] is None


@pytest.mark.parametrize("enabled", [True, False])
async def test_edit_queues_offline_recompute(
    client: AsyncClient, repo: Repository, films: dict[str, int], stop_worker: None, enabled: bool
) -> None:
    assert (await client.patch("config", json={"compilation": {"enabled": enabled}})).status_code == 200
    url = f"compilations/movie/{films['BAZX-268']}/links"
    for decision in ("remove", "clear"):  # 第二次时已有任务在排队, 照常成功
        assert (await client.post(url, json={"source": "ETQR-1", "decision": decision})).status_code == 200
    tasks = await repo.list_tasks(task_types=[TaskType.COMPILATION_SYNC])
    assert [task.payload["online"] for task in tasks] == ([False] if enabled else [])


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"compilation_overlap": "candidate"}, {"AAA-001", "AAA-002"}),
        ({"compilation_overlap": "possible"}, {"AAA-003"}),
        ({"compilation_form": "digital_short"}, {"AAA-003", "AAA-005"}),
        ({"compilation_overlap": "possible", "compilation_form": "digital_short"}, {"AAA-003"}),
        ({"compilation_overlap": "candidate", "compilation_kind": "clips"}, {"AAA-002"}),
        ({"compilation_overlap": "candidate", "compilation_kind": "none"}, {"AAA-001"}),
        ({"compilation_overlap": "candidate", "discarded": "true"}, set()),
    ],
)
async def test_filter_by_overlap_and_form(
    client: AsyncClient, repo: Repository, params: dict[str, str], expected: set[str]
) -> None:
    ids = await add_films(repo, "AAA-001", "AAA-002", "AAA-003", "AAA-004", "AAA-005", "BBB-001", "BBB-002")
    candidate, same, possible, hidden, plain, other, gone = ids
    rows = (
        overlap(candidate, other, "BBB-001", OverlapPresence.CANDIDATE),
        overlap(same, other, "BBB-001", OverlapPresence.SAME),
        overlap(possible, other, "BBB-001", OverlapPresence.POSSIBLE),
        overlap(hidden, gone, "BBB-002", OverlapPresence.CANDIDATE),
        overlap(gone, other, "BBB-001", OverlapPresence.CANDIDATE),
    )
    await repo.replace_compilations(
        Judgment(
            films=(CompilationFilm(same, CompilationKind.CLIPS, total=0, in_library=0, level=None),),
            overlaps=rows,
            forms=tuple(FormVerdict(i, FilmForm.DIGITAL_SHORT, 600.0) for i in (possible, plain)),
        )
    )
    await discard(repo, gone)
    body = (await client.get("metadata", params=params)).json()
    assert set(numbers(body["items"])) == expected
    assert body["total"] == len(expected)


async def test_coverage_leaves_out_discarded_sources(client: AsyncClient, repo: Repository) -> None:
    owner, first, second = await add_films(repo, "AAA-001", "CCC-001", "CCC-002")
    library = await repo.create_library("片库", "/films")
    await repo.create_media_file(
        library.id or 0, path="/films/AAA-001.mp4", number="AAA-001", metadata_id=owner, duration=1000
    )
    film = CompilationFilm(owner, CompilationKind.SELECTION, total=2, in_library=2, level=LinkLevel.CONFIRMED)
    links = tuple(
        Link("AAA-001", number, owner, source, bases=frozenset({LinkBasis.SOUND}), spans=(span,))
        for number, source, span in (("CCC-001", first, (0, 400, 0)), ("CCC-002", second, (500, 800, 0)))
    )
    await repo.replace_compilations(Judgment(films=(film,), links=links))
    await discard(repo, first)
    for url in (f"compilations/movie/{owner}", f"compilations/movie/{owner}/headline"):
        coverage = (await client.get(url)).json()["coverage"]
        assert (coverage["sources_in_library"], coverage["sources_total"]) == (1, 2)
        assert (coverage["matched_ratio"], coverage["unmatched_seconds"]) == (0.3, 700.0)
    await discard(repo, second)
    coverage = (await client.get(f"compilations/movie/{owner}")).json()["coverage"]
    assert (coverage["sources_in_library"], coverage["matched_ratio"]) == (0, 0.0), "原片全弃置了要看得出来"


async def test_headline_carries_only_what_the_page_head_shows(client: AsyncClient, repo: Repository) -> None:
    middle, outer, inner = await add_films(repo, "AAA-001", "BBB-001", "CCC-001")
    rows = (
        overlap(middle, outer, "BBB-001", OverlapPresence.CANDIDATE),
        overlap(inner, middle, "AAA-001", OverlapPresence.POSSIBLE),
    )
    recut = Link("BBB-001", "AAA-001", outer, middle, compilation_kind=CompilationKind.RECUT)
    await repo.replace_compilations(
        Judgment(overlaps=rows, links=(recut,), forms=(FormVerdict(middle, FilmForm.DIGITAL_SHORT, 600.0),))
    )
    body = (await client.get(f"compilations/movie/{middle}/headline")).json()
    assert body == {
        "kind": None,
        "containers_recut": True,
        "overlaps": [
            {
                "movie_id": outer,
                "number": "BBB-001",
                "presence": "candidate",
                "relation": "included_in",
                "basis": "sound",
            }
        ],
        "covering": [
            {
                "movie_id": inner,
                "number": "CCC-001",
                "presence": "possible",
                "relation": "included_in",
                "basis": "sound",
            }
        ],
        "coverage": None,
        "form": "digital_short",
        "listening": False,
    }
    await discard(repo, outer)
    assert (await client.get(f"compilations/movie/{middle}/headline")).json()["overlaps"] == []
    empty = (await client.get(f"compilations/movie/{inner + 1000}/headline")).json()
    assert (empty["containers_recut"], empty["overlaps"], empty["covering"]) == (False, [], [])


async def test_edit_marks_a_rerun_when_one_is_already_queued(
    client: AsyncClient, films: dict[str, int], stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    marked: list[Path] = []

    async def mark(path: Path) -> None:
        marked.append(path)

    monkeypatch.setattr("amane.api.routes.compilations._mark_rerun", mark)
    url = f"compilations/movie/{films['BAZX-268']}/links"
    assert (await client.post(url, json={"source": "ETQR-1", "decision": "remove"})).status_code == 200
    assert marked == [], "新排的任务自己会读到这次改动"
    assert (await client.post(url, json={"source": "ETQR-1", "decision": "clear"})).status_code == 200
    assert len(marked) == 1
