"""演员名单: 链上后面的来源给出当前名单的严格超集时改取更长的一份 (台账 Q69); 非子集不换."""

from collections.abc import Mapping
from pathlib import Path

import pytest
from parsel import Selector

from amane.aggregate import aggregate, compile_priority
from amane.aggregate.engine import JAVLIBRARY_ACTOR_DISPLAY_CAP, actor_completeness_warnings
from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import FieldComparison, Verdict
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.sites.dmm import _performer_fragment_names, _performer_fragment_url
from amane.crawlers.sites.local_nfo import parse_nfo
from amane.enums import ActorGender, MetadataField
from amane.handlers.legacy_nfo import NFO_SOURCE, apply_import
from amane.llm.adjudicator import Choice, Ruling
from amane.parsing.actor_name import drop_ui_labels

OFF, DMM, R18, LIB, BUS = "official", "dmm", "r18dev", "javlibrary", "javbus"


class _Crawler:
    def __init__(self, actors: list[str] | None, male: frozenset[str] = frozenset()) -> None:
        self._actors = actors
        self._male = male

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        if self._actors is None:
            return None
        return MediaMetadata(
            number="X-1",
            title="T",
            actors=[
                FilmActor(name=n, gender=ActorGender.MALE if n in self._male else ActorGender.FEMALE)
                for n in self._actors
            ],
        )


async def _run(route: list[str], lists: Mapping[str, list[str] | None]):
    crawlers = {site: _Crawler(lists.get(site)) for site in route}
    return await aggregate(SearchQuery("X-1"), crawlers, compile_priority(route, {}))


@pytest.mark.asyncio
async def test_subset_takes_superset_and_keeps_order() -> None:
    res = await _run([OFF, R18, LIB], {OFF: ["風間ゆみ"], R18: ["風間ゆみ", "中村知恵"]})
    assert [a.name for a in res.metadata.actors] == ["風間ゆみ", "中村知恵"]
    assert res.field_sources["actors"] == R18


@pytest.mark.asyncio
async def test_superset_order_does_not_reorder_first_source() -> None:
    res = await _run([OFF, R18], {OFF: ["B", "A"], R18: ["A", "C", "B"]})
    assert [a.name for a in res.metadata.actors] == ["B", "A", "C"]


@pytest.mark.asyncio
async def test_non_subset_is_not_swapped() -> None:
    """别片名单 (合集误配): 前一份不是后一份的子集, 保持第一个来源."""
    res = await _run([OFF, DMM], {OFF: ["甲"], DMM: ["乙", "丙", "丁"]})
    assert [a.name for a in res.metadata.actors] == ["甲"]
    assert res.field_sources["actors"] == OFF


@pytest.mark.asyncio
async def test_equal_lists_do_not_change_source() -> None:
    res = await _run([OFF, R18], {OFF: ["甲", "乙"], R18: ["乙", "甲"]})
    assert res.field_sources["actors"] == OFF


@pytest.mark.asyncio
async def test_multi_level_superset_iterates() -> None:
    res = await _run([OFF, DMM, R18], {OFF: ["A"], DMM: ["A", "B"], R18: ["A", "B", "C"]})
    assert [a.name for a in res.metadata.actors] == ["A", "B", "C"]
    assert res.field_sources["actors"] == R18


@pytest.mark.asyncio
async def test_highest_priority_superset_first_then_extends() -> None:
    res = await _run([OFF, DMM, R18], {OFF: ["A"], DMM: ["A", "B"], R18: ["A", "C"]})
    # DMM 优先于 r18dev 被选中; 之后 r18dev 不是 [A, B] 的超集, 不再换.
    assert [a.name for a in res.metadata.actors] == ["A", "B"]
    assert res.field_sources["actors"] == DMM


@pytest.mark.asyncio
async def test_same_person_alias_and_width_variants() -> None:
    res = await _run(
        [OFF, R18],
        {OFF: ["相川 美羽"], R18: ["相川美羽", "中村知恵"]},
    )
    assert [a.name for a in res.metadata.actors] == ["相川美羽", "中村知恵"]


@pytest.mark.asyncio
async def test_alias_in_brackets_matches_same_person() -> None:
    res = await _run([OFF, R18], {OFF: ["Miu Aikawa"], R18: ["相川美羽(Miu Aikawa)", "乙"]})
    assert [a.name for a in res.metadata.actors] == ["Miu Aikawa", "乙"]


def test_legacy_nfo_choice_overrides_superset_result() -> None:
    """旧 NFO 比对在聚合之后: 选 NFO 的裁决写回自己的名单与来源, 不被超集步骤改动."""
    meta = AggregatedMetadata(number="X-1", actors=[FilmActor(name="甲"), FilmActor(name="乙")])
    meta.field_sources["actors"] = R18
    comparison = FieldComparison(
        field=MetadataField.ACTORS, verdict=Verdict.CONFLICT, nfo=["丙"], online=["甲", "乙"], evidence={}
    )
    ruling = {MetadataField.ACTORS: Ruling(choice=Choice.NFO, confidence=0.9)}
    apply_import(meta, [comparison], ruling, min_confidence=0.5)
    assert [a.name for a in meta.actors] == ["丙"]
    assert meta.field_sources["actors"] == NFO_SOURCE


class TestIncompleteMarker:
    @staticmethod
    def _raw(**sources: int) -> dict[str, dict]:
        return {k: {"actors": [{"name": f"n{i}"} for i in range(n)]} for k, n in sources.items()}

    def test_only_javlibrary_with_ten_flagged(self) -> None:
        assert len(actor_completeness_warnings(self._raw(javlibrary=JAVLIBRARY_ACTOR_DISPLAY_CAP, dmm=0))) == 1

    def test_language_suffixed_key_flagged(self) -> None:
        raw = {"javlibrary:zh_cn": {"actors": [{"name": str(i)} for i in range(10)]}}
        assert len(actor_completeness_warnings(raw)) == 1

    def test_other_counts_or_sources_not_flagged(self) -> None:
        assert actor_completeness_warnings(self._raw(javlibrary=9)) == []
        assert actor_completeness_warnings(self._raw(javlibrary=11)) == []
        assert actor_completeness_warnings(self._raw(javlibrary=10, javbus=10)) == []
        assert actor_completeness_warnings(self._raw(javbus=10)) == []

    @pytest.mark.asyncio
    async def test_aggregate_exposes_warning(self) -> None:
        names = [f"演员{i}" for i in range(10)]
        res = await _run([LIB, BUS], {LIB: names, BUS: None})
        assert res.warnings and "演员可能不全" in res.log
        res = await _run([LIB, BUS], {LIB: names, BUS: names[:3]})
        assert not res.warnings


def test_dmm_button_text_filtered() -> None:
    names = ["風間ゆみ", "▼すべて表示する", "中村知恵", "▲閉じる", "全て表示する"]
    assert drop_ui_labels(names) == ["風間ゆみ", "中村知恵"]


@pytest.mark.asyncio
async def test_extra_male_only_does_not_trigger_and_is_not_added() -> None:
    crawlers = {OFF: _Crawler(["甲"]), R18: _Crawler(["甲", "男优"], male=frozenset({"男优"}))}
    res = await aggregate(SearchQuery("X-1"), crawlers, compile_priority([OFF, R18], {}))
    assert [a.name for a in res.metadata.actors] == ["甲"]
    assert res.field_sources["actors"] == OFF
    crawlers = {OFF: _Crawler(["甲"]), R18: _Crawler(["甲", "男优", "乙"], male=frozenset({"男优"}))}
    res = await aggregate(SearchQuery("X-1"), crawlers, compile_priority([OFF, R18], {}))
    assert [a.name for a in res.metadata.actors] == ["甲", "乙"]


FIXTURES = Path(__file__).parent.parent / "crawlers" / "fixtures"


def test_dmm_mono_page_button_triggers_performer_fetch_and_full_list_parses() -> None:
    fragment = (FIXTURES / "dmm_performer_dazd323.html").read_text(encoding="utf-8")
    names = _performer_fragment_names(fragment)
    assert len(names) == 53
    assert names[0] == "藤崎そあ"
    assert not any("表示" in name for name in names)
    first_ten = "".join(f'<a href="/x/">{n}</a>' for n in names[:10])
    page = f"""<span id="performer">{first_ten}
<a href="#" class="tx10 nw" id="a_performer">▼すべて表示する</a></span>
<script>$("a#a_performer").click(function() {{ $.ajax({{ type: "GET",
 url: '/mono/dvd/-/detail/performer/=/cid=dazd323/', success: function(msg) {{}} }}); }});</script>"""
    html = Selector(text=page)
    url = _performer_fragment_url(html, "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=dazd323/", "dazd323")
    assert url == "https://www.dmm.co.jp/mono/dvd/-/detail/performer/=/cid=dazd323/"
    # 没有按钮的页面不补抓.
    assert _performer_fragment_url(Selector(text="<span id='performer'><a>x</a></span>"), "https://a/", "c") is None


def test_legacy_nfo_button_text_dropped() -> None:
    body = "<actor><name>甲</name></actor><actor><name>▼すべて表示する</name></actor><actor><name>乙</name></actor>"
    meta = parse_nfo(f"<movie>{body}</movie>".encode(), "ABC-123")
    assert meta is not None
    assert [a.name for a in meta.actors] == ["甲", "乙"]


@pytest.mark.asyncio
async def test_javlibrary_ten_does_not_decide_when_others_have_actors() -> None:
    ten = [f"演员{i}" for i in range(10)]
    # javlibrary 在链首: 恰 10 人时不能单独定名单, 以 r18dev 为准; 它又是 r18dev 的超集时补上 (来源记 javlibrary).
    res = await _run([LIB, R18], {LIB: ten, R18: ["别人", "另一人", "第三人"]})
    assert [a.name for a in res.metadata.actors][:3] == ["别人", "另一人", "第三人"]
    assert res.field_sources["actors"] == R18


@pytest.mark.asyncio
async def test_cross_validation_adds_names_seen_in_two_sources_only() -> None:
    lists = {OFF: ["甲", "乙"], R18: ["甲", "丙", "孤1"], BUS: ["甲", "丙", "孤2"]}
    res = await _run([OFF, R18, BUS], lists)
    # 丙出现在 r18dev 与 javbus 两个独立来源 -> 补入; 孤1 / 孤2 各只在一个来源 -> 不采用.
    assert [a.name for a in res.metadata.actors] == ["甲", "乙", "丙"]
    assert res.field_sources["actors"] == OFF


@pytest.mark.asyncio
async def test_same_site_languages_count_as_one_source() -> None:
    crawlers = {OFF: _Crawler(["甲", "乙"]), R18: _Crawler(["甲", "丙"])}
    res = await aggregate(SearchQuery("X-1"), crawlers, compile_priority([OFF, R18], {}))
    assert [a.name for a in res.metadata.actors] == ["甲", "乙"]


@pytest.mark.asyncio
async def test_alias_table_identity_makes_different_names_same_person() -> None:
    async def identity(names):
        return {n: frozenset({7}) for n in names if n in {"旧艺名", "新艺名"}}

    crawlers = {OFF: _Crawler(["旧艺名"]), R18: _Crawler(["新艺名", "乙"])}
    res = await aggregate(SearchQuery("X-1"), crawlers, compile_priority([OFF, R18], {}), load_actor_identity=identity)
    assert [a.name for a in res.metadata.actors] == ["旧艺名", "乙"]
    # 没有别名表时两个名字不同, 不是超集.
    res = await aggregate(SearchQuery("X-1"), crawlers, compile_priority([OFF, R18], {}))
    assert [a.name for a in res.metadata.actors] == ["旧艺名"]
