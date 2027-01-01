"""标签按类别表判定: 同义合并、属性类丢弃、待判保留、显示名优先级."""

from __future__ import annotations

import pytest

from amane.enums import GenreMappingAction, GenreMappingOrigin, Language
from amane.parsing.genre_canon import (
    GenreCanonicalizer,
    GenreKind,
    MappingRef,
    Outcome,
    genre_key,
    load_genres,
    load_seed,
    only_attribute_tags,
)


def _code(ja: str) -> str:
    return next(g.code for g in load_genres() if g.ja == ja)


def test_catalog_data_is_consistent() -> None:
    genres = load_genres()
    assert len(genres) == 313  # 286 个类别页列出的 + 27 个作品上在用但类别页不列的隐藏类别
    assert len({g.code for g in genres}) == 313
    assert {g.zh for g in genres if g.kind is GenreKind.ATTR} >= {"单体作品", "R-18", "R-15", "蓝光", "VHS"}
    assert all(g.zh_cn_name and g.zh_tw_name for g in genres)
    codes = {g.code for g in genres}
    seed = load_seed()
    assert len(seed) == len({genre_key(row.alias) for row in seed}) == 365
    assert all(row.code in codes for row in seed if row.action is GenreMappingAction.MAP)
    assert all(row.keep_name for row in seed if row.action is GenreMappingAction.KEEP)


@pytest.mark.parametrize(
    ("tag", "outcome", "name"),
    [
        ("寝取", Outcome.MAPPED, "NTR"),
        ("寝取·被寝取·NTR", Outcome.MAPPED, "NTR"),
        ("强迫口交", Outcome.KEPT, "强迫口交"),
        ("羞辱", Outcome.MAPPED, "凌辱"),
        ("辱め", Outcome.REVIEW, "辱め"),
        ("高清", Outcome.ATTR, None),
        ("4K", Outcome.ATTR, None),
        ("独占配信", Outcome.ATTR, None),
        ("独占レンタル", Outcome.ATTR, None),
        ("セル仕様", Outcome.ATTR, None),
        ("サンプル動画", Outcome.ATTR, None),
        ("サンプル動画 ", Outcome.ATTR, None),
        ("ｻﾝﾌﾟﾙ動画", Outcome.ATTR, None),
        ("DMM独家", Outcome.ATTR, None),
        ("单体作品", Outcome.ATTR, None),
        ("帧率:60FPS", Outcome.ATTR, None),
        ("蓝光", Outcome.ATTR, None),
        ("チアガール", Outcome.MAPPED, "拉拉队"),
        ("拉拉队", Outcome.MAPPED, "拉拉队"),
        ("ファンタジー", Outcome.MAPPED, "奇幻"),
        ("Fantasy", Outcome.MAPPED, "奇幻"),
        ("奇幻", Outcome.MAPPED, "奇幻"),
        ("商务套装", Outcome.MAPPED, "商务套装"),
        ("ビジネススーツ", Outcome.MAPPED, "商务套装"),
        ("花嫁", Outcome.MAPPED, "新娘、少妇"),
        ("サイコ・スリラー", Outcome.MAPPED, "心理、惊悚片"),
        ("AI生成作品", Outcome.ATTR, None),
        ("后宫", Outcome.KEPT, "后宫"),
        ("VR", Outcome.MAPPED, "VR"),
        ("VR専用", Outcome.PLAIN, "VR専用"),
        ("完全没见过的写法", Outcome.UNKNOWN, "完全没见过的写法"),
    ],
)
def test_decide_zh_cn(tag: str, outcome: Outcome, name: str | None) -> None:
    decision = GenreCanonicalizer(Language.ZH_CN).decide(tag)
    assert (decision.outcome, decision.name) == (outcome, name)


def test_ntr_is_not_the_machine_translated_name() -> None:
    canon = GenreCanonicalizer(Language.ZH_CN)
    assert canon.display_name(_code("寝取り、寝取られ")) == "NTR"
    assert canon.display_name(_code("ローション")) == "润滑油"


def test_forced_oral_is_not_mapped_to_deep_throat() -> None:
    canon = GenreCanonicalizer(Language.ZH_CN)
    deep = canon.decide("深喉")
    forced = canon.decide("强迫口交")
    assert deep.code is not None and forced.code is None and forced.outcome is Outcome.KEPT


@pytest.mark.parametrize(("a", "b"), [("3P・4P", "多P"), ("潮吹き", "潮吹"), ("素人", "业余"), ("美臀", "爱美臀")])
def test_synonyms_merge(a: str, b: str) -> None:
    canon = GenreCanonicalizer(Language.ZH_CN)
    assert canon.decide(a).name == canon.decide(b).name
    assert canon.decide(a).outcome is Outcome.MAPPED


@pytest.mark.parametrize(
    ("target", "expected"),
    [(Language.ZH_CN, "NTR"), (Language.ZH_TW, "NTR"), (Language.JP, "寝取り、寝取られ")],
)
def test_target_language_names(target: Language, expected: str) -> None:
    assert GenreCanonicalizer(target).decide("寝取").name == expected


def test_traditional_and_japanese_targets_use_their_own_names() -> None:
    code = _code("エステ")
    tw = GenreCanonicalizer(Language.ZH_TW).display_name(code)
    jp = GenreCanonicalizer(Language.JP).display_name(code)
    en = GenreCanonicalizer(Language.EN).display_name(code)
    genre = next(g for g in load_genres() if g.code == code)
    assert (tw, jp, en) == (genre.zh_tw_name, "エステ", genre.en)
    assert tw == "美容沙龍"


def test_display_name_priority_ui_override_over_builtin() -> None:
    code = _code("尻フェチ")
    builtin = GenreCanonicalizer(Language.ZH_CN).display_name(code)
    ui = GenreCanonicalizer(Language.ZH_CN, overrides={code: ("界面改的", None)}).display_name(code)
    assert (builtin, ui) == ("美臀", "界面改的")


def test_manual_spelling_is_only_an_alias_of_the_table_genre() -> None:
    """(fork) 类别表有结论的标签以类别表为准: 手改过的写法只当别名认, 不盖过类别名."""
    canon = GenreCanonicalizer(Language.ZH_CN)
    canon.add_synonym("臀控", canon.decide("尻フェチ"))
    assert {canon.decide(t).name for t in ("尻フェチ", "美臀", "爱美臀", "臀控")} == {"美臀"}


def test_db_mapping_beats_seed_and_catalog() -> None:
    mappings = {
        genre_key("高清"): MappingRef(GenreMappingAction.KEEP, keep_name="高清", origin=GenreMappingOrigin.MANUAL)
    }
    assert GenreCanonicalizer(Language.ZH_CN, mappings=mappings).decide("高清").outcome is Outcome.KEPT


def test_mapping_to_unknown_code_is_treated_as_unknown() -> None:
    mappings = {genre_key("某词"): MappingRef(GenreMappingAction.MAP, code="nope")}
    assert GenreCanonicalizer(Language.ZH_CN, mappings=mappings).decide("某词").outcome is Outcome.UNKNOWN


@pytest.mark.parametrize("target", [Language.ZH_CN, Language.ZH_TW, Language.JP])
@pytest.mark.parametrize("tag", ["感謝祭", "感谢祭"])
def test_thanksgiving_alone_is_fan_appreciation_not_a_sale(target: Language, tag: str) -> None:
    """(fork) javdb 繁中的类型名「感謝祭」即「ファン感謝・訪問」."""
    decision = GenreCanonicalizer(target).decide(tag)
    assert (decision.outcome, decision.code) == (Outcome.MAPPED, "aa4a")


def test_shinjitai_is_folded_in_key() -> None:
    assert genre_key("単体作品") == genre_key("单体作品")


@pytest.mark.parametrize(
    ("part", "ja"),
    [
        ("寝取り", "寝取り、寝取られ"),
        ("寝取られ", "寝取り、寝取られ"),
        ("女将", "女将、女主人"),
        ("若妻", "花嫁、若妻"),
        ("総集編", "ベスト、総集編"),
    ],
)
def test_compound_name_parts_hit_their_genre(part: str, ja: str) -> None:
    canon = GenreCanonicalizer(Language.ZH_CN)
    code = _code(ja)
    decision = canon.decide(part)
    # 拆分命中只当建议: 待判并带建议类别, 不自动映射.
    assert (decision.outcome, decision.code, decision.name) == (Outcome.UNKNOWN, code, part)


def test_name_parts_never_override_or_collide() -> None:
    canon = GenreCanonicalizer(Language.ZH_CN)
    full: dict[str, str] = {}
    for genre in load_genres():
        for name in (genre.ja, genre.en, genre.zh_cn_name, genre.zh_tw_name):
            full.setdefault(genre_key(name), genre.code)
    # 完整名的索引不含拆出的部分, 部分另存、只作建议.
    assert all(canon._by_name[key] == code for key, code in full.items())
    assert not set(canon._parts) & set(canon._by_name)
    # 同一个部分被多个类别拆出, 或与别的类别完整名同键: 一律不加.
    assert canon.ambiguous_parts
    assert not canon.ambiguous_parts & set(canon._parts)
    assert all(len(key) >= 2 for key in canon._parts)


_ROUND_TRIP_ALLOWED: frozenset[str] = frozenset()
"""有意合并 (显示名相同) 的类别代码白名单; 目前没有."""


@pytest.mark.parametrize("target", [Language.ZH_CN, Language.ZH_TW, Language.JP, Language.EN])
def test_every_content_display_name_decides_back_to_its_own_code(target: Language) -> None:
    """显示名重复会让两个类别合并成一个: 每个内容类别的显示名判定回自己."""
    canon = GenreCanonicalizer(target)
    wrong: dict[str, str | None] = {}
    for genre in load_genres():
        if genre.kind is not GenreKind.CONTENT or genre.code in _ROUND_TRIP_ALLOWED:
            continue
        decision = canon.decide(canon.display_name(genre.code))
        if decision.outcome is not Outcome.MAPPED or decision.code != genre.code:
            wrong[genre.code] = decision.code
    assert wrong == {}


@pytest.mark.parametrize(
    ("tag", "ja"),
    [
        ("偷窥", "覗き"),
        ("偷窺", "覗き"),
        ("ぶっかけ", "ぶっかけ"),
        ("紧缚", "縛り"),
        ("偷拍", "盗撮"),
        ("颜射", "顔射"),
        ("强奸", "強姦"),
        ("强暴", "レイプ"),
        ("艺人", "タレント"),
        ("明星", "芸能人"),
    ],
)
def test_ambiguous_machine_translations_follow_the_japanese_name(tag: str, ja: str) -> None:
    decision = GenreCanonicalizer(Language.ZH_CN).decide(tag)
    assert decision.outcome is Outcome.MAPPED
    assert decision.code == _code(ja)


def test_machine_translated_names_are_not_indexed() -> None:
    """JavLibrary 机翻名 (``zh`` / ``zh_tw``) 只在等于某个显示名、或是种子别名时才命中; 其余不进整名索引."""
    canon = GenreCanonicalizer(Language.ZH_CN)
    own = {genre_key(n) for g in load_genres() for n in (g.ja, g.en, g.zh_cn_name, g.zh_tw_name)}
    seed = {genre_key(row.alias) for row in load_seed()}
    stray = [
        g.code
        for g in load_genres()
        for name in (g.zh, g.zh_tw)
        if genre_key(name) not in own | seed and canon.decide(name).code == g.code
    ]
    assert stray == []


def test_db_rows_rank_below_builtin_seed_when_they_are_seed_copies_or_placeholders() -> None:
    """库里的种子行 (可能是旧版本) 与刚记下的待判占位排在内置种子之后; 人工 / 大模型行排在它前面."""
    key = genre_key("偷窥")
    stale = MappingRef(GenreMappingAction.MAP, _code("盗撮"), origin=GenreMappingOrigin.SEED)
    placeholder = MappingRef(GenreMappingAction.REVIEW, origin=GenreMappingOrigin.RULE)
    manual = MappingRef(GenreMappingAction.ATTR, origin=GenreMappingOrigin.MANUAL)
    llm = MappingRef(GenreMappingAction.KEEP, keep_name="偷窥", origin=GenreMappingOrigin.LLM)
    want = _code("覗き")
    for row, outcome in [(stale, Outcome.MAPPED), (placeholder, Outcome.MAPPED)]:
        decision = GenreCanonicalizer(Language.ZH_CN, mappings={key: row}).decide("偷窥")
        assert (decision.outcome, decision.code) == (outcome, want)
    assert GenreCanonicalizer(Language.ZH_CN, mappings={key: manual}).decide("偷窥").outcome is Outcome.ATTR
    assert GenreCanonicalizer(Language.ZH_CN, mappings={key: llm}).decide("偷窥").outcome is Outcome.KEPT
    # 内置种子里没有的名字: 占位行照样生效 (待判, 按原名保留).
    unknown = GenreCanonicalizer(Language.ZH_CN, mappings={genre_key("某新词"): placeholder}).decide("某新词")
    assert unknown.outcome is Outcome.REVIEW


@pytest.mark.parametrize(
    ("target", "tag", "expected"),
    [
        (Language.ZH_CN, "ハーレム", "后宫"),
        (Language.ZH_TW, "ハーレム", "後宮"),
        (Language.JP, "ハーレム", "ハーレム"),  # 组里没有日文写法: 保留原名, 不写中文名
        (Language.EN, "ハーレム", "ハーレム"),  # 同上, 没有英文写法
    ],
)
def test_keep_group_name_follows_target_language(target: Language, tag: str, expected: str) -> None:
    decision = GenreCanonicalizer(target).decide(tag)
    assert (decision.outcome, decision.name) == (Outcome.KEPT, expected)


@pytest.mark.parametrize(("tag", "ja"), [("和服・浴衣", "和服、喪服"), ("4P", "3P、4P"), ("3P", "3P、4P")])
def test_explicit_seed_entries(tag: str, ja: str) -> None:
    decision = GenreCanonicalizer(Language.ZH_CN).decide(tag)
    assert (decision.outcome, decision.code) == (Outcome.MAPPED, _code(ja))


@pytest.mark.parametrize(
    ("target", "tag", "expected"),
    [
        (Language.ZH_TW, "チアガール", "啦啦隊長"),
        (Language.EN, "チアガール", "Cheerleader"),
        (Language.JP, "拉拉队", "チアガール"),
        (Language.ZH_TW, "ファンタジー", "幻想"),
        (Language.ZH_TW, "バック", "背後"),
        (Language.EN, "商务套装", "Business Attire"),
    ],
)
def test_hidden_javlibrary_genres_follow_target_language(target: Language, tag: str, expected: str) -> None:
    decision = GenreCanonicalizer(target).decide(tag)
    assert (decision.outcome, decision.name) == (Outcome.MAPPED, expected)


def test_hidden_javlibrary_genres_codes() -> None:
    canon = GenreCanonicalizer(Language.ZH_CN)
    for tag, code in [
        ("チアガール", "amrq"),
        ("ファンタジー", "aaka"),
        ("ビジネススーツ", "amya"),
        ("花嫁", "ni"),
        ("サイコ・スリラー", "a4vq"),
    ]:
        assert canon.decide(tag).code == code
    assert canon.decide("AI生成作品").outcome is Outcome.ATTR


def test_name_parts_split_on_slash() -> None:
    """类别显示名用「／」或「/」连着两个说法时, 拆出的部分也能当建议命中 (Q107)."""
    code = load_genres()[0].code
    canon = GenreCanonicalizer(Language.ZH_CN, overrides={code: ("甲乙丙丁戊／己庚辛壬癸", None)})
    assert canon._parts.get(genre_key("甲乙丙丁戊")) == code
    assert canon._parts.get(genre_key("己庚辛壬癸")) == code
    half = GenreCanonicalizer(Language.ZH_CN, overrides={code: ("子丑寅卯辰/巳午未申酉", None)})
    assert half._parts.get(genre_key("巳午未申酉")) == code


@pytest.mark.parametrize("name", ["VR視頻", "VR视频", "VR動画", "VR动画", "VR影片"])
def test_vr_variant_spellings_map_to_vr(name: str) -> None:
    """VR 的其它写法并进 VR 这个类别 (Q136: AJVR-217 同时有「VR视频」和「VR」); 站点固定写法 (VR専用) 仍原样保留."""
    canon = GenreCanonicalizer(Language.ZH_CN)
    decision = canon.decide(name)
    assert (decision.outcome, decision.name) == (Outcome.MAPPED, "VR")
    assert canon.decide("VR専用").outcome is Outcome.PLAIN


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        # Q131 D2: DMM 的合并写法.
        ("寝取り・寝取られ・NTR", "NTR"),
        ("盗撮・のぞき", "偷拍"),
        ("盗撮·のぞき", "偷拍"),
        ("マッサージ・リフレ", "按摩"),
        # Q131 D5: 用户 12-12 定的映射 (原来是待审).
        ("羞辱", "凌辱"),
        ("职业装", "OL"),
        ("偶像艺人", "偶像"),
        ("修长", "高挑"),
        ("野外露出", "户外"),
        ("玩物", "玩具"),
    ],
)
def test_q131_user_decided_mappings(name: str, expected: str) -> None:
    decision = GenreCanonicalizer(Language.ZH_CN).decide(name)
    assert (decision.outcome, decision.name) == (Outcome.MAPPED, expected)


@pytest.mark.parametrize(
    ("tags", "number", "expected"),
    [
        (["単体作品", "サンプル動画"], None, True),
        (["單體作品", " サンプル動画 "], None, True),
        (["4K", "単体作品"], None, True),
        (["ABC", "単体作品"], "ABC-123", True),
        (["単体作品", "巨乳"], None, False),
        (["巨乳"], None, False),
        ([], None, False),
        (["", "  "], None, False),
    ],
)
def test_only_attribute_tags(tags: list[str], number: str | None, expected: bool) -> None:
    assert only_attribute_tags(tags, number) is expected
