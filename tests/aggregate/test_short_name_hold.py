"""只有一个站点组列出的短名不取用 (用户 12-18「短名单站进待审」): 不是只有「库里多人共用」的才拿掉, 资料不足 (没有资料或作品不到 5 部) 的单站短名
同样拿掉; 库里有资料且作品够多的 (established) 直接用. 被拿掉的名字返回给调用方记待审 (带来源站与原写法), 不会悄悄消失."""

from amane.aggregate.actor_merge import ActorEntity, merge_actor_lists
from amane.aggregate.official_cast import hold_single_site_short_names
from amane.crawlers.models import FilmActor
from amane.enums import ActorGender

AMBIGUOUS = ActorEntity(ambiguous=True)
KNOWN = ActorEntity(ids=frozenset({1}))
ESTABLISHED = ActorEntity(ids=frozenset({1}), established=True)


def _src(**sources: list[str]) -> list[tuple[str, list[FilmActor]]]:
    return [(key, [FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]) for key, names in sources.items()]


def _names(sources: list[tuple[str, list[FilmActor]]]) -> dict[str, list[str]]:
    return {key: [a.name for a in actors] for key, actors in sources}


def test_official_short_name_shared_by_several_entities_is_held() -> None:
    sources = _src(prestige=["あいり"], javbus=["水河愛莉"])
    kept, held = hold_single_site_short_names(sources, {"あいり": AMBIGUOUS})
    assert _names(kept) == {"javbus": ["水河愛莉"]}
    assert [(h.name, h.written, h.groups, h.ambiguous) for h in held] == [
        ("あいり", {"prestige": "あいり"}, ("prestige",), True)
    ]
    assert [a.name for a in merge_actor_lists(kept).actors] == ["水河愛莉"]


def test_short_name_listed_by_a_second_source_is_kept() -> None:
    sources = _src(prestige=["あいり"], javbus=["あいり", "水河愛莉"])
    kept, held = hold_single_site_short_names(sources, {"あいり": AMBIGUOUS})
    assert _names(kept) == _names(sources) and held == []


def test_non_ambiguous_short_name_without_enough_profile_is_held_too() -> None:
    # 库里没有这个人 / 只命中一个资料不足的实体: 单站短名也不取用, 进待审 (原来只拿掉歧义的, 只做了一半)
    sources = _src(prestige=["あいり"], javbus=["水河愛莉"])
    for identity in ({"あいり": ActorEntity()}, {}, {"あいり": KNOWN}):
        kept, held = hold_single_site_short_names(sources, identity)
        assert _names(kept) == {"javbus": ["水河愛莉"]}
        assert [h.name for h in held] == ["あいり"] and not held[0].ambiguous


def test_established_short_name_is_used_directly() -> None:
    sources = _src(prestige=["あいり"], javbus=["水河愛莉"])
    kept, held = hold_single_site_short_names(sources, {"あいり": ESTABLISHED})
    assert _names(kept) == _names(sources) and held == []


def test_approved_costar_is_never_held() -> None:
    sources = _src(prestige=["あいり"], javbus=["水河愛莉"])
    kept, held = hold_single_site_short_names(sources, {"あいり": AMBIGUOUS}, keep=["あいり"])
    assert _names(kept) == _names(sources) and held == []


def test_only_source_with_a_list_is_never_emptied() -> None:
    sources = _src(prestige=["あいり"])
    kept, held = hold_single_site_short_names(sources, {"あいり": AMBIGUOUS})
    assert _names(kept) == {"prestige": ["あいり"]} and held == []


def test_old_nfo_is_not_a_second_source() -> None:
    # 旧 NFO 列了同一个短名不算第二个来源; 只有旧 NFO 有名单时也不算「有可对照的」
    sources = _src(prestige=["あいり"], local_nfo=["あいり", "水河愛莉"])
    kept, held = hold_single_site_short_names(sources, {})
    assert _names(kept) == _names(sources) and held == []
    sources = _src(prestige=["あいり"], javbus=["水河愛莉"], local_nfo=["あいり"])
    kept, held = hold_single_site_short_names(sources, {})
    assert [h.name for h in held] == ["あいり"] and "あいり" in _names(kept)["local_nfo"]


def test_same_data_group_is_one_source() -> None:
    # dmm 与 r18dev 同源: 两家都写的短名仍只有一个站点组, 同样拿掉 (写法记全)
    sources = _src(dmm=["あいり"], r18dev=["あいり"], javbus=["水河愛莉"])
    kept, held = hold_single_site_short_names(sources, {})
    assert _names(kept) == {"javbus": ["水河愛莉"]}
    assert held[0].written == {"dmm": "あいり", "r18dev": "あいり"} and held[0].groups == ("dmm",)


def test_names_with_kanji_or_longer_kana_are_not_short_names() -> None:
    sources = _src(prestige=["水川愛莉", "ひなのひなの"], javbus=["別人"])
    identity = {"水川愛莉": AMBIGUOUS, "ひなのひなの": AMBIGUOUS}
    assert hold_single_site_short_names(sources, identity)[1] == []


def test_short_name_listed_elsewhere_with_a_bracket_alias_is_kept() -> None:
    # PPPD-564 / MEYD-605 型: 官网署「めぐり」, dmm 署「めぐり（藤浦めぐ）」: 同一人, 不拿掉
    sources = _src(official=["めぐり"], dmm=["めぐり（藤浦めぐ）"])
    kept, held = hold_single_site_short_names(sources, {})
    assert _names(kept) == _names(sources) and held == []
    # SHKD-353 型: 括号里有多个别名
    sources = _src(official=["モカ"], dmm=["ERIKA（モカ、MOKA）"])
    assert hold_single_site_short_names(sources, {})[1] == []


def test_short_name_that_is_a_library_alias_of_another_sources_name_is_kept() -> None:
    # SGA 型: prestige 的短名是演员库里 javbus 全名实体的别名: 同一人
    identity = {"はるか": ActorEntity(ids=frozenset({5})), "波木はるか": ActorEntity(ids=frozenset({5}))}
    sources = _src(prestige=["はるか"], javbus=["波木はるか"])
    kept, held = hold_single_site_short_names(sources, identity)
    assert _names(kept) == _names(sources) and held == []
