"""(fork) 只填空来源 (javdatabase / avwiki_perfect): 库里字段已有值时不覆盖, 为空才贡献; 其它来源行为不变.

走 ``merge_actor_metadata`` (出 field_sources) → ``apply_fill_only`` → ``merge_actor_scrape_result`` 这条与演员刮削处理一致的链.
"""

from __future__ import annotations

import pytest

from amane.aggregate import AggregatedActor, merge_actor_metadata, merge_actor_scrape_result
from amane.aggregate.actor_fill_only import apply_fill_only
from amane.aggregate.actor_overview_pick import has_facts, is_thin_overview, skip_thin_minnano
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.actor.sites.avwiki_perfect import AvWikiPerfectActorCrawler
from amane.crawlers.actor.sites.javdatabase import JavDatabaseActorCrawler
from amane.crawlers.actor.sites.minnano import MinnanoActorCrawler
from amane.enums import ActorGender, SiteName

FILL = SiteName.JAVDATABASE
FILL2 = SiteName.AVWIKI_PERFECT
NORMAL = SiteName.MINNANO


def _run(
    results: dict[SiteName, ActorMetadata],
    current: AggregatedActor,
    *,
    fill: set[SiteName],
    existing_aliases: list[str] | None = None,
) -> AggregatedActor:
    sites = list(results)
    fetched = merge_actor_metadata(results, profile_sites=sites, image_sites=sites)
    fetched = apply_fill_only(
        fetched,
        current,
        kept={str(s): m for s, m in results.items()},
        fill_only_sites={str(s) for s in fill},
        existing_aliases=existing_aliases if existing_aliases is not None else [],
    )
    return merge_actor_scrape_result(fetched, current)


def test_declarations() -> None:
    assert JavDatabaseActorCrawler.fill_only is True
    assert AvWikiPerfectActorCrawler.fill_only is True
    assert MinnanoActorCrawler.fill_only is False


@pytest.mark.parametrize("site", [FILL, FILL2])
def test_filled_library_value_kept(site: SiteName) -> None:
    current = AggregatedActor(birthday="1990-01-01", height=160, birthplace="東京")
    meta = ActorMetadata(birthday="1991-02-02", height=170, birthplace="大阪", cup="E")
    out = _run({site: meta}, current, fill={site})
    assert (out.birthday, out.height, out.birthplace) == ("1990-01-01", 160, "東京")
    assert out.cup == "E"  # 库里为空的字段照常贡献
    assert out.field_sources["cup"] == site
    assert "birthday" not in out.field_sources or out.field_sources["birthday"] != site


@pytest.mark.parametrize("site", [FILL, FILL2])
def test_empty_library_contributes(site: SiteName) -> None:
    out = _run({site: ActorMetadata(birthday="1991-02-02", gender=ActorGender.FEMALE)}, AggregatedActor(), fill={site})
    assert out.birthday == "1991-02-02"
    assert out.gender == ActorGender.FEMALE
    assert out.field_sources["birthday"] == site


@pytest.mark.parametrize(
    ("stored_by", "expected"),
    [
        (FILL, ("现在的简介", "大阪", 160)),  # 同一来源更新自己填的; 身高计票, 不在此列
        (FILL2, ("旧简介", "東京", 160)),  # 另一个只填空来源填的
        (NORMAL, ("旧简介", "東京", 160)),
        ("manual", ("旧简介", "東京", 160)),
        (None, ("旧简介", "東京", 160)),  # 不知道谁填的
    ],
)
def test_source_refreshes_only_what_it_filled(stored_by: str | None, expected: tuple[str, str, int]) -> None:
    fields = ("overview", "birthplace", "height")
    current = AggregatedActor(
        overview="旧简介",
        birthplace="東京",
        height=160,
        field_sources={f: str(stored_by) for f in fields} if stored_by else {},
    )
    meta = ActorMetadata(overview="现在的简介", birthplace="大阪", height=170)
    out = _run({FILL: meta}, current, fill={FILL})
    assert (out.overview, out.birthplace, out.height) == expected


@pytest.mark.parametrize(
    ("stored_bust", "bust_site", "found_bust", "expected"),
    [
        pytest.param(83, FILL, None, "E", id="库里的胸围就是这个站给的"),
        pytest.param(106, NORMAL, None, "J", id="库里的胸围是别的站给的"),
        pytest.param(106, NORMAL, 83, "J", id="这个站给的胸围没采用"),
        pytest.param(None, None, 83, "E", id="胸围这次由这个站填上"),
    ],
)
def test_cup_follows_the_bust_of_the_same_page(
    stored_bust: int | None, bust_site: SiteName | None, found_bust: int | None, expected: str
) -> None:
    sources = {"cup": str(NORMAL), **({"bust": str(bust_site)} if bust_site else {})}
    current = AggregatedActor(cup="J", bust=stored_bust, field_sources=sources)
    assert _run({FILL: ActorMetadata(cup="E", bust=found_bust)}, current, fill={FILL}).cup == expected


def test_gender_known_in_library_kept() -> None:
    current = AggregatedActor(gender=ActorGender.MALE)
    out = _run({FILL: ActorMetadata(gender=ActorGender.FEMALE)}, current, fill={FILL})
    assert out.gender == ActorGender.MALE


def test_regression_normal_source_overrides_as_before() -> None:
    """同样情形下普通来源照旧覆盖库内值 (通用合并语义不变)."""
    current = AggregatedActor(birthday="1990-01-01", height=160)
    meta = ActorMetadata(birthday="1991-02-02", height=170)
    assert _run({NORMAL: meta}, current, fill=set()).birthday == "1991-02-02"
    assert _run({NORMAL: meta}, current, fill={FILL}).height == 170  # 声明了别的 fill-only 站也不影响它


def test_normal_source_value_kept_when_fill_only_agrees() -> None:
    current = AggregatedActor(birthday="1990-01-01")
    out = _run(
        {NORMAL: ActorMetadata(birthday="1991-02-02"), FILL: ActorMetadata(birthday="1991-02-02")},
        current,
        fill={FILL},
    )
    assert out.birthday == "1991-02-02"


def test_normal_source_wins_over_fill_only_when_both_present() -> None:
    current = AggregatedActor(birthday="1990-01-01")
    out = _run(
        {NORMAL: ActorMetadata(birthday="1991-02-02"), FILL: ActorMetadata(birthday="1999-09-09")},
        current,
        fill={FILL},
    )
    assert out.birthday == "1991-02-02"


def test_lists_not_extended_when_library_has_values() -> None:
    current = AggregatedActor(image_urls=["https://old/a.jpg"])
    meta = ActorMetadata(name="Romaji Name", aliases=["Alias X"], image_urls=["https://new/b.jpg"])
    out = _run({FILL: meta}, current, fill={FILL}, existing_aliases=["既有"])
    assert out.aliases == []
    assert out.image_urls == ["https://old/a.jpg"]


def test_lists_contribute_when_library_empty() -> None:
    meta = ActorMetadata(name="Romaji Name", aliases=["Alias X"], image_urls=["https://new/b.jpg"])
    out = _run({FILL: meta}, AggregatedActor(), fill={FILL})
    assert out.aliases == ["Romaji Name", "Alias X"]
    assert out.image_urls == ["https://new/b.jpg"]


def test_lists_from_normal_source_unaffected() -> None:
    current = AggregatedActor(image_urls=["https://old/a.jpg"])
    results = {
        NORMAL: ActorMetadata(name="N", aliases=["Shared"], image_urls=["https://n/1.jpg"]),
        FILL: ActorMetadata(name="Romaji", aliases=["Shared"], image_urls=["https://n/1.jpg", "https://f/2.jpg"]),
    }
    out = _run(results, current, fill={FILL}, existing_aliases=["既有"])
    assert out.aliases == ["N", "Shared"]
    assert out.image_urls == ["https://n/1.jpg"]


_CHAIN_ONLY = "「旧名」[X]→(2021年4月10日)→「新名」[Y]"
_PARAGRAPH = "これは別の来源の紹介文です。" * 8


@pytest.mark.parametrize(
    ("text", "thin"),
    [
        (None, True),
        (_CHAIN_ONLY, True),
        ("改名と所属\n" + _CHAIN_ONLY, True),
        ("五反田「店名」在籍", True),
        ("お尻にホクロがある。帝王切開の跡がある。", True),
        ("2015年にAVデビュー。", False),
        (_CHAIN_ONLY + "\n事務所を移籍して活動を続けている。", False),
        ("アイドルグループの元メンバー。", False),
        ("身長は高い。趣味は料理。特技は水泳。", True),  # 整句但不讲经历或身份
        ("出身は東京。所属は不明。名義は本名。", False),
        ("2024年2月配信開始作品でDAHLIA専属AV復活", True),  # 名词结尾的标题行
        ("2019年にAVデビューした", False),
        ("SODデビュー", True),
        ("緒方みずき", True),
        ("誕生日：５月３０日", True),
    ],
)
def test_thin_overview(text: str | None, thin: bool) -> None:
    assert is_thin_overview(text) is thin


# 留存页里取出的文字: 不讲经历或身份的, 没有别的来源时不当简介
_NOT_INTRO = [
    "※下半身、特に腰回りにタトゥーの消去手術跡らしきもの散見。\n表AV「星谷瞳」名義分…デビュー作はタトゥー形跡なし。"
    "\n裏AV「無名(FC2)」名義分…以降作品には全て形跡あり。",
    "自身のツイッターによれば誕生日は２月４日。\nまた、作品内でのインタビューでは年齢が２１歳。\n従って、生年月日は１９９９年２月４日。",
    "18歳で小遣い欲しさに無修正オマンコＳＥＸ撮影\n中出しＯＫの淫乱女子大生\n嬉しそうに笑顔で無修正ビデオ発売です",
    "①",
    "②栗田めい\n③栗田メイ",
    "誕生日：１１月２３日",
    "タレント時代「大野瑠衣」の生年月日はウィキペディアによれば\n（１）生年月日：１９８６年２月２４日",
    "美少女系女優、美乳",
    "FC2ライブ配信時代からアナル大好き",
    "26歳、27歳、22歳\nいろいろ設定のある女優さん\n中出しが多い",
]
_INTRO = [
    "「南詩乃」[Diaz Group]→(2022年5月10日)→「宇垣美奈」[Fun Star Promotion]",
    "風俗：斉藤梨乃@渋谷デリヘル「ZX 東京店」",
    "速水レイラ…東京・新大久保デリヘル「ウルトラプラチナム」\nプロフィール",
    "2022年09月08日 女優名が【春菜あいり】から【菜月さな】へ変更になりました。",
    "かすみひかりは、日本のAV女優。東京都出身。",
    "「吉野里奈」[SUMMIT]→(2021年5月14日)→「宇佐美玲奈」[Bambi Promotion]\n2022年9月　X(twitter)にて引退表明。",
    "２０１２年１月１３日、「川上奈々美」でＡＶデビュー。\n所属はＭＭＲ合同(マインズグループ)。",
]


@pytest.mark.parametrize(("text", "kept"), [(t, False) for t in _NOT_INTRO] + [(t, True) for t in _INTRO])
def test_only_facts_stand_alone(text: str, kept: bool) -> None:
    assert has_facts(text) is kept
    results = {NORMAL: ActorMetadata(overview=text)}
    out = merge_actor_metadata(results, profile_sites=list(results), image_sites=list(results))
    skip_thin_minnano(out, {str(s): m for s, m in results.items()}, [str(s) for s in results])
    assert (out.overview is not None) is kept
    assert ("overview" in out.field_sources) is kept


@pytest.mark.parametrize("text", _NOT_INTRO)
def test_text_that_is_no_introduction_gives_way(text: str) -> None:
    other = "星谷 瞳（ほしや ひとみ） は、日本のAV女優。プライムエージェンシー所属。"
    results = {NORMAL: ActorMetadata(overview=text), FILL: ActorMetadata(overview=other)}
    out = merge_actor_metadata(results, profile_sites=list(results), image_sites=list(results))
    skip_thin_minnano(out, {str(s): m for s, m in results.items()}, [str(s) for s in results])
    assert out.overview == other


@pytest.mark.parametrize(
    ("minnano", "other", "expected"),
    [
        (_CHAIN_ONLY, _PARAGRAPH, _PARAGRAPH),  # 让给有成段内容的
        (_CHAIN_ONLY, "短い紹介。", "短い紹介。"),  # 短的也算有内容
        ("SODデビュー", "及川莉央は、日本のAV女優。", "及川莉央は、日本のAV女優。"),
        ("緒方みずき", "あずま鈴は、日本のAV女優。\n\nサイズ：T:157", "あずま鈴は、日本のAV女優。\n\nサイズ：T:157"),
        ("2024年2月配信開始作品でDAHLIA専属AV復活", _PARAGRAPH, _PARAGRAPH),
        (_CHAIN_ONLY, None, _CHAIN_ONLY),
        ("お尻にホクロがある。", None, None),
        ("2015年にAVデビュー。", _PARAGRAPH, "2015年にAVデビュー。"),
    ],
)
def test_thin_minnano_gives_way(minnano: str, other: str | None, expected: str | None) -> None:
    results = {NORMAL: ActorMetadata(overview=minnano), FILL: ActorMetadata(overview=other)}
    sites = list(results)
    out = merge_actor_metadata(results, profile_sites=sites, image_sites=sites)
    skip_thin_minnano(out, {str(s): m for s, m in results.items()}, [str(s) for s in sites])
    assert out.overview == expected


@pytest.mark.parametrize(
    ("stored", "offered", "replaced"),
    [(_CHAIN_ONLY, _PARAGRAPH, True), (_CHAIN_ONLY, "短い紹介。", False), ("2015年にAVデビュー。", _PARAGRAPH, False)],
)
def test_fill_only_replaces_only_thin_stored_minnano(stored: str, offered: str, replaced: bool) -> None:
    current = AggregatedActor(overview=stored, field_sources={"overview": str(NORMAL)})
    fetched = AggregatedActor(overview=offered, field_sources={"overview": str(FILL)})
    out = apply_fill_only(
        fetched,
        current,
        kept={str(FILL): ActorMetadata(overview=offered)},
        fill_only_sites={str(FILL)},
        existing_aliases=[],
    )
    assert (out.overview == offered) is replaced


@pytest.mark.parametrize(
    ("xslist_page", "expected"),
    [
        pytest.param("1989-01-30", "1989-01-31", id="xslist原值早一天-挪后同值"),
        pytest.param("1989-01-31", "1989-08-02", id="xslist原值同一天-挪后不同值"),
    ],
)
def test_q538_fill_only_value_backed_by_the_shifted_xslist_day(xslist_page: str, expected: str) -> None:
    """(fork, Q538 第四轮) 只填空来源的取值, xslist 计票时挪后的生日与它相同就是普通来源给了同值, 照用; 比的是挪后的值, 不是页面原值."""
    current = AggregatedActor(birthday="1989-08-02", field_sources={"birthday": "minnano"})
    results = {FILL2: ActorMetadata(birthday="1989-01-31"), SiteName.XSLIST: ActorMetadata(birthday=xslist_page)}
    assert _run(results, current, fill={FILL2}).birthday == expected
