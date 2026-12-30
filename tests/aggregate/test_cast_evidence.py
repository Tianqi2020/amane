"""(fork) 每个人的来源 (Q336): 纯函数, 直接喂一个手搭的 ``ExecutionState``."""

import pytest

from amane.aggregate import ALL_FIELDS, aggregate, engine
from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.cast_evidence import build_cast_evidence, lookup
from amane.aggregate.cast_ruling import PagePerson
from amane.aggregate.engine import ExecutionState
from amane.aggregate.identity import SiteExclusion
from amane.aggregate.models import AggregatedMetadata, AggregateResult
from amane.crawlers.models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from amane.enums import SiteName


class _Crawler:
    def __init__(self, data: MediaMetadata) -> None:
        self.data = data

    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata:
        return self.data.model_copy(deep=True)


def _state(cast: list[str], sources: dict[str, list[FilmActor]], **identity: ActorEntity) -> ExecutionState:
    state = ExecutionState(number="SDDE-729")
    state.result = AggregatedMetadata(number="SDDE-729", actors=[FilmActor(name=n) for n in cast])
    state.fetched = {key: MediaMetadata(number="SDDE-729", actors=actors) for key, actors in sources.items()}
    state.actor_identity = dict(identity)
    return state


def _actors(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n) for n in names]


def test_all_supporting_sites_are_listed() -> None:
    sites = ["avbase", "avwiki", "sougouwiki_film", "javlibrary", "javstash"]
    state = _state(["小野寺舞"], {site: _actors("小野寺舞") for site in sites})

    found = build_cast_evidence(state)["小野寺舞"]

    assert found.in_cast
    assert list(found.supporters) == sites
    assert len(found.groups) == 5


def test_different_writing_alias_and_person_id_match() -> None:
    entity = ActorEntity(ids=frozenset({797}))
    state = _state(
        ["持田茜"],
        {
            "avbase": _actors("しじみ"),
            "dmm": [FilmActor(name="持田茜", source_person_id="100")],
            "r18dev:jp": [FilmActor(name="Akane Mochida", source_person_id="100")],
            "javbus": _actors("持田 茜"),
        },
        持田茜=entity,
        しじみ=entity,
    )

    found = build_cast_evidence(state)["持田茜"]

    assert found.actor_id == 797
    assert {(item.site, item.written) for item in found.listings} == {
        ("avbase", "しじみ"),
        ("dmm", "持田茜"),
        ("r18dev:jp", "Akane Mochida"),
        ("javbus", "持田茜"),
    }
    assert found.groups == ("avbase", "dmm", "javbus")
    assert next(item for item in found.listings if item.site == "dmm").person_id == "100"


def test_people_outside_the_cast_and_excluded_sources() -> None:
    state = _state(["甲野花子"], {"dmm": _actors("甲野花子", "乙川月子"), "javbus": _actors("丙山雪子")})
    state.excluded = {"javbus": SiteExclusion("javbus", ["dmm"], ["dmm"], ["title"], {}, [])}

    found = build_cast_evidence(state)

    assert not found["乙川月子"].in_cast
    assert found["乙川月子"].supporters == ("dmm",)
    assert not found["丙山雪子"].in_cast
    assert found["丙山雪子"].supporters == ("javbus",)


def test_local_nfo_is_not_a_source_and_pages_are_listed() -> None:
    state = _state(["甲野花子"], {"local_nfo": _actors("甲野花子"), "dmm": _actors("甲野花子")})
    state.cast_pages = [
        PagePerson("甲野花子", ("javdb",)),
        PagePerson("乙川月子", ("avbase",)),
        PagePerson("丙山雪子", ("avbase",), mentioned_by="甲野花子"),
    ]

    found = build_cast_evidence(state)

    assert found["甲野花子"].supporters == ("dmm",)
    assert [(p.site, p.verdict) for p in found["甲野花子"].pages] == [("javdb", "accepted")]
    assert not found["乙川月子"].in_cast
    assert [p.site for p in found["乙川月子"].pages] == ["avbase"]
    assert "丙山雪子" not in found


def test_lookup_by_writing_id_and_same_person() -> None:
    state = _state(
        ["持田茜"],
        {"avbase": _actors("しじみ")},
        持田茜=ActorEntity(ids=frozenset({797})),
        しじみ=ActorEntity(ids=frozenset({797})),
    )
    found = build_cast_evidence(state)

    assert lookup(found, "持田 茜") is found["持田茜"]
    assert lookup(found, "しじみ") is found["持田茜"]
    assert lookup(found, "旧名", actor_id=797) is found["持田茜"]
    assert lookup(found, "旧名", same_person=lambda a, b: True) is found["持田茜"]
    assert lookup(found, "旧名") is None


@pytest.mark.asyncio
async def test_aggregate_exports_evidence_without_changing_values(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {
        "javdb": MediaMetadata(number="SDDE-729", title="t", actors=_actors("甲野花子", "乙川月子")),
        "dmm": MediaMetadata(number="SDDE-729", title="t", actors=_actors("甲野花子")),
    }

    async def run() -> AggregateResult:
        crawlers = {site: _Crawler(data) for site, data in pages.items()}
        priority = {key: [SiteName.JAVDB, SiteName.DMM] for key in ALL_FIELDS}
        return await aggregate(SearchQuery(number="SDDE-729"), crawlers, priority)

    real = await run()
    monkeypatch.setattr(engine, "build_cast_evidence", lambda state: {})
    bare = await run()

    assert real.cast_evidence["甲野花子"].supporters == ("javdb", "dmm")
    assert bare.cast_evidence == {}
    for name in ("metadata", "field_sources", "actor_sources", "costars", "warnings", "field_notes", "primary_actors"):
        assert getattr(real, name) == getattr(bare, name), name
