"""演员名单: 链上后面的来源给出当前名单的严格超集时改取更长的一份 (台账 Q69); 非子集不换."""

from collections.abc import Mapping
from pathlib import Path

import pytest
from parsel import Selector

from amane.aggregate import aggregate, compile_priority
from amane.aggregate.actor_merge import ActorEntity, merge_actor_lists
from amane.aggregate.engine import JAVLIBRARY_ACTOR_DISPLAY_CAP, actor_completeness_warnings
from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import FieldComparison, Verdict, assess_difference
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
    res = await _run([OFF, R18, LIB], {OFF: ["風間ゆみ"], R18: ["風間ゆみ", "中村知恵"], LIB: ["風間ゆみ", "中村知恵"]})
    assert [a.name for a in res.metadata.actors] == ["風間ゆみ", "中村知恵"]
    assert res.field_sources["actors"] == R18


@pytest.mark.asyncio
async def test_superset_order_does_not_reorder_first_source() -> None:
    res = await _run([OFF, R18, BUS], {OFF: ["B", "A"], R18: ["A", "C", "B"], BUS: ["A", "C", "B"]})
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
    res = await _run([OFF, DMM, BUS, LIB], {OFF: ["A"], DMM: ["A", "B"], BUS: ["A", "B", "C"], LIB: ["A", "B", "C"]})
    assert [a.name for a in res.metadata.actors] == ["A", "B", "C"]
    assert res.field_sources["actors"] == BUS


@pytest.mark.asyncio
async def test_highest_priority_superset_first_then_extends() -> None:
    res = await _run([OFF, DMM, BUS, LIB], {OFF: ["A"], DMM: ["A", "B"], BUS: ["A", "C"], LIB: ["A", "B"]})
    # DMM 优先于 javbus 被选中; 之后 javbus 不是 [A, B] 的超集, 不再换.
    assert [a.name for a in res.metadata.actors] == ["A", "B"]
    assert res.field_sources["actors"] == DMM


@pytest.mark.asyncio
async def test_same_person_alias_and_width_variants() -> None:
    res = await _run(
        [OFF, R18, BUS],
        {OFF: ["相川 美羽"], R18: ["相川美羽", "中村知恵"], BUS: ["相川美羽", "中村知恵"]},
    )
    assert [a.name for a in res.metadata.actors] == ["相川美羽", "中村知恵"]


@pytest.mark.asyncio
async def test_alias_in_brackets_matches_same_person() -> None:
    res = await _run(
        [OFF, R18, BUS], {OFF: ["Miu Aikawa"], R18: ["相川美羽(Miu Aikawa)", "乙"], BUS: ["相川美羽(Miu Aikawa)", "乙"]}
    )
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
        assert actor_completeness_warnings(self._raw(javlibrary=10, javbus=12), final_count=12) == []
        assert actor_completeness_warnings(self._raw(javbus=10)) == []

    @pytest.mark.asyncio
    async def test_aggregate_exposes_warning(self) -> None:
        names = [f"演员{i}" for i in range(10)]
        res = await _run([LIB, BUS], {LIB: names, BUS: None})
        assert res.warnings and "演员可能不全" in res.log
        # javlibrary 没被采用 (名单取自 javbus) 也提示: 它恰为 10 人, 站点每部最多只列 10 人.
        res = await _run([LIB, BUS], {LIB: names, BUS: names[:3]})
        assert res.warnings


def test_dmm_button_text_filtered() -> None:
    names = ["風間ゆみ", "▼すべて表示する", "中村知恵", "▲閉じる", "全て表示する"]
    assert drop_ui_labels(names) == ["風間ゆみ", "中村知恵"]


@pytest.mark.asyncio
async def test_extra_male_only_does_not_trigger_and_is_not_added() -> None:
    crawlers = {OFF: _Crawler(["甲"]), R18: _Crawler(["甲", "男优"], male=frozenset({"男优"}))}
    res = await aggregate(SearchQuery("X-1"), crawlers, compile_priority([OFF, R18], {}))
    assert [a.name for a in res.metadata.actors] == ["甲"]
    assert res.field_sources["actors"] == OFF
    crawlers = {
        OFF: _Crawler(["甲"]),
        R18: _Crawler(["甲", "男优", "乙"], male=frozenset({"男优"})),
        BUS: _Crawler(["甲", "乙"]),
    }
    res = await aggregate(SearchQuery("X-1"), crawlers, compile_priority([OFF, R18, BUS], {}))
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
        return {n: ActorEntity(ids=frozenset({7})) for n in names if n in {"旧艺名", "新艺名"}}

    crawlers = {OFF: _Crawler(["旧艺名"]), R18: _Crawler(["新艺名", "乙"]), BUS: _Crawler(["新艺名", "乙"])}
    route = [OFF, R18, BUS]
    res = await aggregate(SearchQuery("X-1"), crawlers, compile_priority(route, {}), load_actor_identity=identity)
    assert [a.name for a in res.metadata.actors] == ["旧艺名", "乙"]
    # 没有别名表时两个名字不同, 不是超集.
    res = await aggregate(SearchQuery("X-1"), crawlers, compile_priority(route, {}))
    assert [a.name for a in res.metadata.actors] == ["旧艺名"]


# --- 台账 Q69 第 1 轮审核后的回归 ---


@pytest.mark.asyncio
async def test_two_sites_same_zero_overlap_compilation_is_ignored() -> None:
    """MOON-001 情形: 两站给出同一份与主选零交集的合集名单 -> 零交集当误配, 不投票也不能当超集."""
    compilation = [f"合集{i}" for i in range(6)]
    res = await _run([OFF, DMM, BUS], {OFF: ["主演"], DMM: compilation, BUS: compilation})
    assert [a.name for a in res.metadata.actors] == ["主演"]
    assert res.field_sources["actors"] == OFF


@pytest.mark.asyncio
async def test_single_site_big_compilation_containing_lead_does_not_swap() -> None:
    """单站误配成含主演的大合集: 多出的人 > 3 且没有另一个站点组也包含 -> 不换."""
    res = await _run([OFF, BUS], {OFF: ["主演"], BUS: ["主演", *[f"合集{i}" for i in range(10)]]})
    assert [a.name for a in res.metadata.actors] == ["主演"]
    # 两个独立站点组都给出含主演的同一批人: LIB 的 8 个多出者被 BUS 佐证 -> 超集成立 (设计: 两个独立站点一致即采信);
    # 换成 LIB 之后 BUS 多出的 2 人只有 BUS 一个站点组给, 没有佐证, 不再补上. 最终 LIB 的 9 人.
    names = ["主演", *[f"合集{i}" for i in range(10)]]
    res = await _run([OFF, BUS, LIB], {OFF: ["主演"], BUS: names, LIB: names[:9]})
    assert [a.name for a in res.metadata.actors] == names[:9]
    assert res.field_sources["actors"] == LIB


@pytest.mark.asyncio
async def test_one_for_one_replacement_is_not_added() -> None:
    """JUC-732 情形: 4 对 4 换一人, 视为改名 / 别名差异, 不补入."""
    base = ["a", "b", "c", "d"]
    swapped = ["a", "b", "c", "e"]
    res = await _run([OFF, LIB, BUS], {OFF: base, LIB: swapped, BUS: swapped})
    assert [a.name for a in res.metadata.actors] == base


@pytest.mark.asyncio
async def test_midv023_zero_overlap_other_cast_is_not_added() -> None:
    res = await _run(
        [R18, LIB, BUS],
        {R18: ["高橋しょう子"], LIB: ["ミュウ", "優美あい", "星空ありす"], BUS: ["星空ありす", "優美あい", "ミュウ"]},
    )
    assert [a.name for a in res.metadata.actors] == ["高橋しょう子"]


@pytest.mark.asyncio
async def test_dmm_and_r18dev_count_as_one_site() -> None:
    """dmm 与 r18dev 数据同源: 两者一致地多出一个人, 仍只算一票, 互不包含时不补入."""
    res = await _run([OFF, DMM, R18], {OFF: ["甲", "乙"], DMM: ["甲", "丙", "丁"], R18: ["甲", "丙", "丁"]})
    assert [a.name for a in res.metadata.actors] == ["甲", "乙"]


@pytest.mark.asyncio
async def test_superset_from_same_site_group_is_not_taken() -> None:
    """超集只从不同源的站选: 主选来源所在组内的另一个节点不当超集."""
    res = await _run([DMM, R18], {DMM: ["甲"], R18: ["甲", "乙"]})
    assert [a.name for a in res.metadata.actors] == ["甲"]


def test_male_in_any_source_is_male_everywhere() -> None:
    """M-1: 任一来源标男, 别的来源里同名且性别未知的按男, 不触发超集."""
    sources = [
        (OFF, [FilmActor(name="甲", gender=ActorGender.FEMALE)]),
        (R18, [FilmActor(name="甲", gender=ActorGender.FEMALE), FilmActor(name="某男", gender=ActorGender.UNKNOWN)]),
        (BUS, [FilmActor(name="某男", gender=ActorGender.MALE)]),
    ]
    assert [a.name for a in merge_actor_lists(sources).actors] == ["甲"]


def test_unknown_gender_extra_needs_two_site_groups() -> None:
    sources = [
        (OFF, [FilmActor(name="甲", gender=ActorGender.FEMALE)]),
        (BUS, [FilmActor(name="甲", gender=ActorGender.FEMALE), FilmActor(name="乙", gender=ActorGender.UNKNOWN)]),
    ]
    assert [a.name for a in merge_actor_lists(sources).actors] == ["甲"]
    sources.append(
        (LIB, [FilmActor(name="甲", gender=ActorGender.FEMALE), FilmActor(name="乙", gender=ActorGender.UNKNOWN)])
    )
    assert [a.name for a in merge_actor_lists(sources).actors] == ["甲", "乙"]


def test_known_male_in_base_does_not_block_superset() -> None:
    """M-2: 判断主名单是否被包含时跳过已知男优."""
    sources = [
        (OFF, [FilmActor(name="甲", gender=ActorGender.FEMALE), FilmActor(name="男", gender=ActorGender.MALE)]),
        (BUS, [FilmActor(name="甲", gender=ActorGender.FEMALE), FilmActor(name="乙", gender=ActorGender.FEMALE)]),
        (LIB, [FilmActor(name="甲", gender=ActorGender.FEMALE), FilmActor(name="乙", gender=ActorGender.FEMALE)]),
    ]
    assert [a.name for a in merge_actor_lists(sources).actors] == ["甲", "男", "乙"]


def test_added_people_record_supporting_sources_and_primary() -> None:
    sources = [
        (OFF, [FilmActor(name="風間ゆみ", gender=ActorGender.FEMALE)]),
        (
            "r18dev:jp",
            [
                FilmActor(name="風間ゆみ", gender=ActorGender.FEMALE),
                FilmActor(name="中村知恵", gender=ActorGender.FEMALE),
            ],
        ),
        (
            BUS,
            [
                FilmActor(name="風間ゆみ", gender=ActorGender.FEMALE),
                FilmActor(name="中村知恵", gender=ActorGender.FEMALE),
            ],
        ),
    ]
    merged = merge_actor_lists(sources)
    assert merged.added_by == {"中村知恵": [BUS, "r18dev:jp"]}
    assert [a.name for a in merged.primary_actors] == ["風間ゆみ"]


@pytest.mark.asyncio
async def test_aggregate_exposes_primary_actors_and_sources() -> None:
    res = await _run([OFF, BUS, LIB], {OFF: ["甲"], BUS: ["甲", "乙"], LIB: ["甲", "乙"]})
    assert res.primary_actors == ["甲"]
    assert res.actor_sources == {"乙": [BUS, LIB]}


def test_identity_check_uses_primary_actors_not_merged_list() -> None:
    """HIGH-2: 旧 NFO 与「主选来源原始名单」零交集即为演员无交集, 即使合并名单里有交集."""
    cmp = FieldComparison(field=MetadataField.ACTORS, verdict=Verdict.CONFLICT, nfo=["甲"], online=["乙", "甲"])
    assert assess_difference([cmp]).reasons == ()
    assert [r.value for r in assess_difference([cmp], primary_actors=["乙"]).reasons] == ["actors_disjoint"]


@pytest.mark.asyncio
async def test_javlibrary_ten_as_final_source_also_warns() -> None:
    names = [f"演员{i}" for i in range(10)]
    res = await _run([OFF, LIB, BUS], {OFF: names[:9], LIB: names, BUS: names})
    assert res.field_sources["actors"] == LIB and res.warnings


@pytest.mark.asyncio
async def test_eligibility_does_not_propagate_through_added_people() -> None:
    """M-A: 资格只看主选名单. javbus 补入 B 之后, 只含 B (与主选 A 零交集) 的 javlibrary / javdb 不能因 B 获得资格."""
    DB = "javdb"
    res = await _run(
        [DMM, BUS, LIB, DB, OFF],
        {DMM: ["A"], BUS: ["A", "B"], LIB: ["B", "C", "D"], DB: ["B", "C", "D"], OFF: ["A", "B"]},
    )
    assert [a.name for a in res.metadata.actors] == ["A", "B"]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [["神納花", "X"], ["X", "神納花"]], ids=["rename_first", "addition_first"])
async def test_rename_and_real_addition_in_same_group(order: list[str]) -> None:
    """M-B / N-1: 同组既有改名又有真补人. 有来源 (LIB) 同时列出「没对上的人」管野しずか 和 X -> X 不可能是改名,
    神納花 才是改名; 与多出者在名单里的前后无关 (javbus 习惯把新增的人排最前)."""
    DB = "javdb"
    res = await _run(
        [DMM, DB, BUS, LIB],
        {
            DMM: ["a", "b", "管野しずか"],
            DB: ["a", "b", *order],
            BUS: ["a", "b", *order],
            LIB: ["a", "b", "管野しずか", "X"],
        },
    )
    assert [a.name for a in res.metadata.actors] == ["a", "b", "管野しずか", "X"]
    assert {DB, BUS, LIB} <= set(res.actor_sources["X"])


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [["X", "R"], ["R", "X"]], ids=["x_first", "r_first"])
async def test_tie_without_evidence_adds_nobody_and_warns(order: list[str]) -> None:
    """N-1: dmm [A, Cold], javbus 与 javdb 都 [A, X, R] (R 是 Cold 新艺名): 平票且没有来源同时列出 Cold 与候选人 ->
    分不出谁是改名, 都不补入 (不猜), 记一条 warning; 与名单前后无关."""
    DB = "javdb"
    res = await _run([DMM, DB, BUS], {DMM: ["A", "Cold"], DB: ["A", *order], BUS: ["A", *order]})
    assert [a.name for a in res.metadata.actors] == ["A", "Cold"]
    assert any("分不清" in w for w in res.warnings)


@pytest.mark.asyncio
async def test_alias_bracket_forms_vote_as_one_person() -> None:
    """M-B: ``C`` 与 ``C（D）`` 是同一人, 不当成两个人重复补入."""
    DB = "javdb"
    res = await _run([DMM, DB, BUS], {DMM: ["a", "b"], DB: ["a", "b", "丙", "丁"], BUS: ["a", "b", "丙（别名）", "丁"]})
    names = [a.name for a in res.metadata.actors]
    assert len(names) == 4
    assert names[:2] == ["a", "b"]


def test_alias_bracket_names_are_not_identity_disjoint() -> None:
    """M-C: 旧 NFO 的 ``木下ひまり`` 与网上 ``木下ひまり（花沢ひまり）`` 是同一人, 不算演员无交集 (REAL-923)."""
    cmp = FieldComparison(
        field=MetadataField.ACTORS, verdict=Verdict.CONFLICT, nfo=["木下ひまり"], online=["木下ひまり（花沢ひまり）"]
    )
    assert assess_difference([cmp]).reasons == ()
    other = FieldComparison(field=MetadataField.ACTORS, verdict=Verdict.CONFLICT, nfo=["甲"], online=["乙"])
    assert [r.value for r in assess_difference([other]).reasons] == ["actors_disjoint"]


def test_actor_sources_include_backing_sites() -> None:
    """M-4: 大超集经另一组佐证才换时, 佐证站也记进 added_by."""
    names = [FilmActor(name=n, gender=ActorGender.FEMALE) for n in ["主", *[f"合{i}" for i in range(5)]]]
    sources = [
        (OFF, names[:1]),
        (BUS, names),
        (LIB, names[:1] + names[1:4] + names[4:]),
    ]
    merged = merge_actor_lists(sources)
    assert len(merged.actors) == 6
    assert set(merged.added_by["合0"]) >= {BUS, LIB}


def test_javlibrary_ten_not_adopted_still_warns() -> None:
    raw = {
        "javlibrary": {"actors": [{"name": f"n{i}"} for i in range(10)]},
        "dmm": {"actors": [{"name": "x"}]},
    }
    assert len(actor_completeness_warnings(raw, "dmm", 1)) == 1
    assert actor_completeness_warnings(raw, "dmm", 12) == []


def test_javlibrary_ten_with_zero_overlap_with_primary_does_not_warn() -> None:
    """L-1: javlibrary 恰 10 人但与主选名单零交集 (误配) 时不提示「可能不全」."""
    raw = {
        "dmm": {"actors": [{"name": "甲"}]},
        "javlibrary": {"actors": [{"name": f"别人{i}"} for i in range(10)]},
    }
    assert actor_completeness_warnings(raw, "dmm", 1, ["甲"]) == []
    raw["javlibrary"]["actors"][0]["name"] = "甲"
    assert len(actor_completeness_warnings(raw, "dmm", 1, ["甲"])) == 1


def test_small_superset_records_other_sites_listing_the_person() -> None:
    """M-4: 小超集也把同样列了此人的其他站记进 added_by."""
    f = ActorGender.FEMALE
    sources = [
        (OFF, [FilmActor(name="甲", gender=f)]),
        (R18, [FilmActor(name="甲", gender=f), FilmActor(name="乙", gender=f)]),
        (BUS, [FilmActor(name="甲", gender=f), FilmActor(name="乙", gender=f)]),
    ]
    assert set(merge_actor_lists(sources).added_by["乙"]) == {R18, BUS}


def test_single_site_superset_is_not_taken_without_a_second_site_group() -> None:
    """REAL-923 (台账 Q178): dmm 只有 木下ひまり（花沢ひまり）, javbus 多列了 那々未 (没出演): 只有 javbus 一个站点组给她, 不并进名单."""
    f = ActorGender.FEMALE
    sources = [
        (DMM, [FilmActor(name="木下ひまり（花沢ひまり）", gender=f)]),
        ("r18dev:jp", [FilmActor(name="木下ひまり（花沢ひまり）", gender=f)]),
        (LIB, [FilmActor(name="花沢ひまり", gender=f)]),
        (BUS, [FilmActor(name="那々未", gender=f), FilmActor(name="花沢ひまり", gender=f)]),
    ]
    merged = merge_actor_lists(sources)
    assert [a.name for a in merged.actors] == ["木下ひまり（花沢ひまり）"]
    assert merged.added_by == {}
    # 另一个独立站点组也列了她, 才并进来.
    sources.append(("avbase", [FilmActor(name="那々未", gender=f), FilmActor(name="花沢ひまり", gender=f)]))
    assert "那々未" in [a.name for a in merge_actor_lists(sources).actors]


def _females(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]


def test_javlibrary_chinese_names_are_not_the_primary_list_when_another_source_lists_actors() -> None:
    """B10 C6 (CLUB-693): javlibrary 取中文页, 名字是中文写法 (旧艺名「飯岡かなこ」写成「饭冈加奈子」): 别的来源给了名单就不当主选."""
    sources = [
        (LIB, _females("饭冈加奈子", "流川莉央", "夏川あゆみ", "鳳みゆ")),
        ("javdb", _females("森沢かな", "沢北みなみ", "流川莉央", "夏川あゆみ")),
        ("avwiki", _females("夏川あゆみ", "森沢かな", "流川莉央", "鳳みゆ")),
    ]
    merged = merge_actor_lists(sources)
    assert merged.primary_source == "javdb"
    assert "饭冈加奈子" not in [a.name for a in merged.actors]
    assert "森沢かな" in [a.name for a in merged.actors]


def test_javlibrary_alone_still_defines_the_list() -> None:
    merged = merge_actor_lists([(LIB, _females("饭冈加奈子", "流川莉央"))])
    assert merged.primary_source == LIB and [a.name for a in merged.actors] == ["饭冈加奈子", "流川莉央"]


def test_javlibrary_spelling_is_replaced_by_the_japanese_one_when_they_match() -> None:
    """javlibrary 的写法与别的来源的日文名对得上 (演员库别名) 时取日文写法, 名单与来源记录都跟着换."""
    identity = {
        "飯岡かな子": ActorEntity(ids=frozenset({237})),
        "森沢かな": ActorEntity(ids=frozenset({237})),
    }
    sources = [
        ("javdb", _females("流川莉央", "夏川あゆみ")),
        (LIB, _females("流川莉央", "夏川あゆみ", "飯岡かな子")),
        ("avwiki", _females("流川莉央", "夏川あゆみ", "森沢かな")),
    ]
    merged = merge_actor_lists(sources, identity)
    assert [a.name for a in merged.actors] == ["流川莉央", "夏川あゆみ", "森沢かな"]
    assert set(merged.added_by) == {"森沢かな"}
