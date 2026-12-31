"""(fork) 旧 NFO (``local_nfo``) 不当判定依据 (清单 A-16): 路由含它时判定结果与不含时相同."""

from types import SimpleNamespace

import pytest

from amane.aggregate.actor_identity import known_name_origins
from amane.aggregate.edition_decision import EditionDecision, EditionFacts, conflicting_minutes, decide
from amane.aggregate.engine import _corroborated_directors, _refresh_editions
from amane.aggregate.maker_composite import normalize_makers, siblings_from_raw
from amane.aggregate.media_urls import _result_ids
from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import reconcile
from amane.aggregate.release_dates import source_of
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.editions import EditionKind
from amane.crawlers.models import MediaMetadata
from amane.enums import MetadataField, SiteName
from tests.aggregate.test_actors_superset import _run


def _snap(**kwargs: object) -> MediaMetadata:
    return MediaMetadata(number="X-1", **{"title": "タイトル", **kwargs})


def _runtime_snaps(nfo_runtime: int) -> dict[str, MediaMetadata]:
    return {
        "dmm": _snap(runtime=120),
        "javbus": _snap(runtime=150),
        "local_nfo": _snap(runtime=nfo_runtime),
    }


def _refreshed(snaps: dict[str, MediaMetadata], minutes: int | None = None) -> EditionDecision:
    facts = EditionFacts(seconds=minutes * 60 if minutes else None)
    state = SimpleNamespace(usable=snaps, edition_facts=facts, reissue=set(), field_notes={}, number="X-1")
    _refresh_editions(state)  # type: ignore[arg-type]
    assert state.edition is not None
    return state.edition


def _without_nfo(snaps: dict[str, MediaMetadata]) -> dict[str, MediaMetadata]:
    return {key: data for key, data in snaps.items() if key != "local_nfo"}


@pytest.mark.parametrize("nfo_runtime", [120, 150])
def test_old_nfo_runtime_does_not_change_snapshot_kinds(nfo_runtime: int) -> None:
    snaps = _runtime_snaps(nfo_runtime)
    got = _refreshed(snaps)
    assert got == _refreshed(_without_nfo(snaps))
    assert set(got.kinds.values()) == {EditionKind.STANDARD}


def test_old_nfo_runtime_does_not_change_the_file_edition() -> None:
    """旧 NFO 的片长拉高普通版中位数时, 普通版文件会被判成分割版."""
    snaps = {
        "dmm": _snap(runtime=120),
        "javbus": _snap(title="タイトル 特典版", runtime=240),
        "local_nfo": _snap(runtime=200),
    }
    got = _refreshed(snaps, 120)
    assert got == _refreshed(_without_nfo(snaps), 120)
    assert got.target is EditionKind.STANDARD


def test_old_nfo_alone_still_has_an_edition() -> None:
    """对照: 只有旧 NFO 一份时照旧给出版次."""
    assert _refreshed({"local_nfo": _snap(runtime=120)}).kinds == {"local_nfo": EditionKind.STANDARD}


def test_old_nfo_date_is_not_a_date_source() -> None:
    data = _snap(release="2014-01-01")
    assert source_of("local_nfo", data) is None
    assert source_of("javbus", data) is not None


def test_old_nfo_does_not_corroborate_a_director() -> None:
    directors = {"dmm": _snap(directors=["監督甲"]), "local_nfo": _snap(directors=["監督甲"])}
    assert not _corroborated_directors(directors)
    directors["javbus"] = _snap(directors=["監督甲"])
    assert _corroborated_directors(directors)


def test_old_nfo_only_alias_has_no_standing() -> None:
    stored = {str(SiteName.MINNANO): ActorMetadata(name="甲野花子", aliases=["乙野花子"])}
    aliases = ["乙野花子", "丙野花子", "手填花子"]
    plain = known_name_origins(aliases, stored)
    got = known_name_origins(aliases, stored, nfo_only=["丙野花子"])
    assert got == {name: origin for name, origin in plain.items() if name != "丙野花子"}
    assert plain["丙野花子"] == frozenset()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("web", "nfo"),
    [
        # 网上只有 javlibrary 给名单: 旧 NFO 不能顶成主选
        ({"javlibrary": ["甲子", "乙子"]}, ["丙子", "丁子"]),
        # 旧 NFO 同列两人: 不能挡下单站名字的替换 / 当佐证补人
        ({"r18dev": ["甲子"], "javbus": ["甲子", "乙子"]}, ["甲子", "丙子"]),
    ],
)
async def test_route_with_old_nfo_gives_the_same_cast(web: dict[str, list[str]], nfo: list[str]) -> None:
    with_nfo = await _run([*web, "local_nfo"], {**web, "local_nfo": nfo})
    without = await _run(list(web), web)
    assert [a.name for a in with_nfo.metadata.actors] == [a.name for a in without.metadata.actors]
    assert with_nfo.field_sources["actors"] == without.field_sources["actors"]
    assert with_nfo.actor_sources == without.actor_sources


@pytest.mark.asyncio
async def test_old_nfo_alone_still_gives_the_cast() -> None:
    """对照: 网上一个名单都没有时行为照旧."""
    res = await _run(["javbus", "local_nfo"], {"javbus": None, "local_nfo": ["甲子"]})
    assert [a.name for a in res.metadata.actors] == ["甲子"]


def test_old_nfo_maker_is_not_a_sibling() -> None:
    raw = {"local_nfo": {"studio": "甲社"}, "dmm": {"studio": "甲社/乙社"}}
    assert siblings_from_raw(raw) == siblings_from_raw({"dmm": raw["dmm"]})
    views = {"local_nfo": _snap(studio="甲社"), "dmm": _snap(studio="甲社/乙社")}
    assert normalize_makers(views).siblings == normalize_makers({"dmm": views["dmm"]}).siblings


def test_old_nfo_number_is_not_a_known_id() -> None:
    result = AggregatedMetadata(number="ABC-001")
    nfo = MediaMetadata(number="XYZ-999")
    assert _result_ids(result, {"local_nfo": nfo}, "ABC-001") == _result_ids(result, {}, "ABC-001")


@pytest.mark.parametrize("nfo_studio", [None, "别的社"])
def test_evidence_fill_does_not_depend_on_the_old_nfo_value(nfo_studio: str | None) -> None:
    nfo, online = _snap(studio=nfo_studio), AggregatedMetadata(number="X-1", title="タイトル")
    out = reconcile(nfo, online, {"dmm": _snap(studio="甲社")}, fill_sites={"studio": ["dmm"]})
    studio = next(item for item in out if item.field is MetadataField.STUDIO)
    assert (studio.online, studio.online_source) == ("甲社", "dmm")


def test_old_nfo_runtime_does_not_decide_the_edition() -> None:
    snaps = {
        "dmm": _snap(title="作品 【特典版】", runtime=150),
        "r18dev": _snap(runtime=135),
        "local_nfo": _snap(runtime=148),
    }
    web = {key: data for key, data in snaps.items() if key != "local_nfo"}
    facts = EditionFacts(seconds=148 * 60)
    assert decide(snaps, facts) == decide(web, facts)


@pytest.mark.parametrize(("seconds", "gap"), [(148, 13), (120, -15), (137, None)])
def test_file_that_matches_no_web_runtime(seconds: int, gap: int | None) -> None:
    snaps = {"dmm": _snap(runtime=135), "local_nfo": _snap(runtime=seconds)}
    assert conflicting_minutes(snaps, EditionFacts(seconds=seconds * 60)) == gap
    # 引擎传进来的 ``state.usable`` 里没取到的站是 None
    assert conflicting_minutes({**snaps, "javbus": None}, EditionFacts(seconds=seconds * 60)) == gap  # type: ignore[dict-item]


def test_a_short_other_product_does_not_turn_the_matching_standard_film_special() -> None:
    """NHDTB-720 的形状: 文件与普通版对得上, 另有一份短得多的普通版快照和一份同样片长的豪华版."""
    snaps = {"dmm": _snap(runtime=240), "javbus": _snap(runtime=59), "r18dev": _snap(title="作品 豪華版", runtime=240)}
    decision = decide(snaps, EditionFacts(seconds=241 * 60))
    assert decision.target is EditionKind.STANDARD
