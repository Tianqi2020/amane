"""合集识别的接口: 详情、修改、手动重算、列表徽标与筛选."""

from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.compilation.avbase import AvbaseWork, WorkRef
from amane.compilation.kinds import LinkBasis
from amane.compilation.models import Judgment, Link, SoundResult
from amane.compilation.numbers import number_key
from amane.compilation.service import load_library, recompute
from amane.db.models import TaskType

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
    empty = {"badge": None, "sources": [], "candidates": [], "removed": [], "containers": [], "listening": False}
    assert (await client.get("compilations/movie/9999")).json() == empty


async def test_edit_round_trip(client: AsyncClient, films: dict[str, int]) -> None:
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
