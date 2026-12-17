"""片库名单不留男演员 (用户 2026-12-16 定): 合并之前逐来源去掉男演员, 再比较、挑名单; 只剩男演员 = 空名单 (女演员不详);
伪娘 / 变性演员 (受保护、变性题材片) 不当男优去掉."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.actor_merge import (
    ActorEntity,
    is_trans_film,
    merge_actor_lists,
    protected_names_from_marks,
    screen_male_actors,
)
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.enums import ActorGender, MetadataField

M, F, U = ActorGender.MALE, ActorGender.FEMALE, ActorGender.UNKNOWN


def _src(**sources: list[tuple[str, ActorGender]]) -> list[tuple[str, list[FilmActor]]]:
    return [(key, [FilmActor(name=n, gender=g) for n, g in items]) for key, items in sources.items()]


def _names(screen) -> dict[str, list[str]]:
    return {key: [a.name for a in actors] for key, actors in screen.sources}


def test_source_marked_male_is_removed_from_that_source_only() -> None:
    screen = screen_male_actors(_src(javdb=[("甲", F), ("男一", M), ("丙", U)]))
    assert _names(screen) == {"javdb": ["甲", "丙"]} and screen.removed == ["男一"]


def test_one_source_male_other_unmarked_keeps_the_unmarked_writing() -> None:
    screen = screen_male_actors(_src(dmm=[("甲", F), ("乙", U)], javdb=[("甲", F), ("乙", M)]))
    assert _names(screen) == {"dmm": ["甲", "乙"], "javdb": ["甲"]}
    assert screen.removed == ["乙"] and screen.unconfirmed == ["乙"]  # 从标男的 javdb 去掉; dmm 的未标写法保留并留痕


def test_two_independent_groups_marking_male_remove_everywhere() -> None:
    screen = screen_male_actors(_src(dmm=[("甲", F), ("乙", U)], javdb=[("乙", M)], javbus=[("乙", M)]))
    assert _names(screen) == {"dmm": ["甲"]} and screen.removed == ["乙"]


def test_library_male_entity_needs_profile_site_confirmation() -> None:
    sources = _src(dmm=[("甲", F), ("丙", U)])
    weak = {"丙": ActorEntity(gender=M)}  # 性别只来自出演名单: 不够
    assert screen_male_actors(sources, weak).removed == []
    strong = {"丙": ActorEntity(gender=M, gender_confirmed=True)}
    assert screen_male_actors(sources, strong).removed == ["丙"]
    ambiguous = {"丙": ActorEntity(gender=M, gender_confirmed=True, ambiguous=True)}
    assert screen_male_actors(sources, ambiguous).removed == []


def test_male_in_one_source_and_female_in_another_is_disputed_not_removed() -> None:
    screen = screen_male_actors(_src(javdb=[("乙", M)], dmm=[("乙", F)]))
    assert _names(screen) == {"javdb": ["乙"], "dmm": ["乙"]} and screen.removed == []
    assert [(d.name, d.male_in, d.female_in) for d in screen.disputed] == [("乙", ("javdb",), ("dmm",))]


def test_male_only_source_counts_as_no_actors_and_all_male_gives_empty() -> None:
    screen = screen_male_actors(_src(javdb=[("男一", M), ("男二", M)]))
    assert screen.sources == [] and screen.removed == ["男一", "男二"]


def test_jan024_javdb_lists_only_a_male_and_sougouwiki_the_actress() -> None:
    """javdb 只列男优、别的来源列了女优: 先各自去男演员再挑名单, 选中的是有女优的那份."""
    screen = screen_male_actors(_src(javdb=[("杉山", M)], sougouwiki=[("和葉のぞみ", F)]))
    merged = merge_actor_lists(screen.sources)
    assert [a.name for a in merged.actors] == ["和葉のぞみ"] and merged.source == "sougouwiki"


def test_protected_actor_marked_male_is_kept() -> None:
    sources = _src(javdb=[("伪娘A", M), ("男一", M)], dmm=[("甲", F)])
    by_entity = screen_male_actors(sources, {"伪娘A": ActorEntity(protected=True)})
    assert by_entity.removed == ["男一"] and "伪娘A" in _names(by_entity)["javdb"]
    by_mark = screen_male_actors(sources, marked=protected_names_from_marks(["伪娘A:TS"]))
    assert by_mark.removed == ["男一"] and "伪娘A" in _names(by_mark)["javdb"]


def test_trans_film_unknown_male_is_kept_and_reviewed() -> None:
    sources = _src(javdb=[("伪娘B", M)], dmm=[("甲", F)])
    screen = screen_male_actors(sources, trans_film=True)
    assert screen.removed == [] and screen.trans_review == ["伪娘B"] and "伪娘B" in _names(screen)["javdb"]


def test_trans_film_confirmed_male_with_a_protected_or_female_cast_is_removed() -> None:
    entity = {"男一": ActorEntity(gender=M, gender_confirmed=True)}
    sources = _src(javdb=[("男一", M)], dmm=[("甲", F)])
    assert screen_male_actors(sources, entity, trans_film=True).removed == ["男一"]
    alone = _src(javdb=[("男一", M)])  # 名单里没有别的受保护演员或女演员: 不够依据
    screen = screen_male_actors(alone, entity, trans_film=True)
    assert screen.removed == [] and screen.trans_review == ["男一"]


def test_ordinary_film_removes_as_usual() -> None:
    sources = _src(javdb=[("伪娘B", M)], dmm=[("甲", F)])
    assert screen_male_actors(sources, trans_film=False).removed == ["伪娘B"]


def test_trans_film_words() -> None:
    assert is_trans_film(["ニューハーフ"]) and is_trans_film(["タイトル 男の娘 xx"]) and is_trans_film(["Hot TS girl"])
    assert not is_trans_film(["普通のタイトル", "ITS"])


class _Crawler:
    def __init__(self, meta: MediaMetadata) -> None:
        self.meta = meta

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return self.meta


@pytest.mark.asyncio
async def test_engine_male_only_film_gets_empty_list_and_female_unknown_note() -> None:
    priority = defaultdict(lambda: ["javdb", "dmm"])
    crawlers = {
        "javdb": _Crawler(MediaMetadata(number="X-1", title="t", actors=[FilmActor(name="男一", gender=M)])),
        "dmm": _Crawler(MediaMetadata(number="X-1", title="t")),
    }
    result = await aggregate(SearchQuery("X-1"), crawlers, priority)
    assert result.metadata.actors == []
    notes = result.field_notes[str(MetadataField.ACTORS)]
    assert "female_unknown" in notes and "male_removed:男一" in notes


@pytest.mark.asyncio
async def test_engine_disputed_male_becomes_a_pending_actor_review() -> None:
    priority = defaultdict(lambda: ["javdb", "dmm"])
    crawlers = {
        "javdb": _Crawler(MediaMetadata(number="X-1", title="t", actors=[FilmActor(name="乙", gender=M)])),
        "dmm": _Crawler(MediaMetadata(number="X-1", title="t", actors=[FilmActor(name="乙", gender=F)])),
    }
    result = await aggregate(SearchQuery("X-1"), crawlers, priority)
    assert [a.name for a in result.metadata.actors] == ["乙"]
    assert [r["field"] for r in result.rule_reviews] == ["actors"]
    assert "male_disputed:乙" in result.field_notes["actors"]
