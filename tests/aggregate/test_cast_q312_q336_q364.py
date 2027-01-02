"""(fork) Q312 演员顺序跟主来源走; Q336 每个人记全部支持来源; Q364 旧 NFO 不当共演佐证. 名字全是编的."""

from types import SimpleNamespace

import pytest

from amane.aggregate.engine import _front_sources
from amane.crawlers.models import FilmActor
from amane.enums import MetadataField
from tests.aggregate.test_actors_superset import _run


@pytest.mark.asyncio
async def test_q312_order_follows_the_value_source_however_others_list_them() -> None:
    lists = {"r18dev": ["甲子", "乙子", "丙子"], "javbus": ["丙子", "甲子", "乙子"], "avbase": ["乙子", "丙子", "甲子"]}
    for _ in range(2):
        result = await _run(list(lists), lists)
        assert [a.name for a in result.metadata.actors] == lists["r18dev"]


@pytest.mark.asyncio
async def test_q336_every_supporting_site_is_recorded() -> None:
    lists = {"r18dev": ["甲子"], "javbus": ["甲子"], "avbase": ["甲子"]}
    result = await _run(list(lists), lists)
    assert {item.site for item in result.cast_evidence["甲子"].listings} == set(lists)


@pytest.mark.parametrize("web", [True, False])
def test_q364_old_nfo_list_is_not_costar_support(web: bool) -> None:
    keys = (["javbus"] if web else []) + ["local_nfo"]
    data = {k: SimpleNamespace(actors=[FilmActor(name="甲子")]) for k in keys}
    graph = SimpleNamespace(field_chains={MetadataField.ACTORS: [SimpleNamespace(cache_key=k, site=k) for k in keys]})
    state = SimpleNamespace(usable=data, rescue_requested=set(), on_demand_sites=frozenset())
    # 网上一个名单都没有时照旧
    assert [k for k, _ in _front_sources(graph, state)] == (["javbus"] if web else ["local_nfo"])  # type: ignore[arg-type]
