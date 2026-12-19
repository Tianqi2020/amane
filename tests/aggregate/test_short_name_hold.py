"""只有一个来源列出的「多人共用的短名」不取用 (用户 12-18「短名单站进待审」): 官方来源署着只有名没有姓的短假名、演员库里有多个同名者时,
别的来源有名单就以它们为准, 短名留警告交人工."""

from amane.aggregate.actor_merge import ActorEntity, merge_actor_lists
from amane.aggregate.official_cast import hold_ambiguous_short_names
from amane.crawlers.models import FilmActor
from amane.enums import ActorGender

AMBIGUOUS = ActorEntity(ambiguous=True)


def _src(**sources: list[str]) -> list[tuple[str, list[FilmActor]]]:
    return [(key, [FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]) for key, names in sources.items()]


def _names(sources: list[tuple[str, list[FilmActor]]]) -> dict[str, list[str]]:
    return {key: [a.name for a in actors] for key, actors in sources}


def test_official_short_name_shared_by_several_entities_is_held() -> None:
    sources = _src(prestige=["あいり"], javbus=["水河愛莉"])
    kept, held = hold_ambiguous_short_names(sources, {"あいり": AMBIGUOUS})
    assert _names(kept) == {"javbus": ["水河愛莉"]} and held == ["あいり"]
    assert [a.name for a in merge_actor_lists(kept).actors] == ["水河愛莉"]


def test_short_name_listed_by_a_second_source_is_kept() -> None:
    sources = _src(prestige=["あいり"], javbus=["あいり", "水河愛莉"])
    kept, held = hold_ambiguous_short_names(sources, {"あいり": AMBIGUOUS})
    assert _names(kept) == _names(sources) and held == []


def test_short_name_that_is_not_ambiguous_in_the_library_is_kept() -> None:
    sources = _src(prestige=["あいり"], javbus=["水河愛莉"])
    assert hold_ambiguous_short_names(sources, {"あいり": ActorEntity()})[1] == []
    assert hold_ambiguous_short_names(sources, {})[1] == []


def test_only_source_with_a_list_is_never_emptied() -> None:
    sources = _src(prestige=["あいり"])
    kept, held = hold_ambiguous_short_names(sources, {"あいり": AMBIGUOUS})
    assert _names(kept) == {"prestige": ["あいり"]} and held == []


def test_names_with_kanji_or_longer_kana_are_not_short_names() -> None:
    sources = _src(prestige=["水川愛莉", "ひなのひなの"], javbus=["別人"])
    identity = {"水川愛莉": AMBIGUOUS, "ひなのひなの": AMBIGUOUS}
    assert hold_ambiguous_short_names(sources, identity)[1] == []
