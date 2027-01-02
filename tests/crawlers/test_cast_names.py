"""(fork) wiki 出演者栏的名字清洗 (台账 Q213)."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from parsel import Selector

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.crawlers.actor.sites.sougouwiki import film_costars_of, parse_page
from amane.crawlers.cast_names import (
    cast_roster_scope,
    clean_cast_names,
    has_cast_note,
    split_role_labels,
    stored_cast_names,
)
from amane.db.models import FacetKind
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from amane.utils.name_key import match_key

if TYPE_CHECKING:
    from amane.db.repository import Repository
from amane.crawlers.sites.sougouwiki_film import _cast_of, parse_table_page


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("波多野結衣", ["波多野結衣"]),
        ("(3人目)", []),
        ("(6人目茶髪)", []),
        ("2人目", []),
        ("([[]])", []),
        ("(同僚)", []),
        ("宮野ゆかなほか計9名", ["宮野ゆかな"]),
        ("平清香(黄9番)ほか", ["平清香"]),
        ("はるのるみ(青8番)", ["はるのるみ"]),
        ("日高結愛・西尾れむ", ["日高結愛", "西尾れむ"]),  # 两段都在名单里
        ("あん・みお", ["あん", "みお"]),  # 两段都像完整的日本人名 (含平假名、2 字): 拆
        ("ミア・カリファ", ["ミア・カリファ"]),
        ("葵つかさ（葵司）", ["葵つかさ"]),  # 括号里不在库里 / 名单里: 按役名丢掉 (留日志)
        ("ほか", []),
        ("12", []),
        ("", []),
        ("日高結愛・", ["日高結愛"]),
        ("田中他", ["田中他"]),  # 结尾单独一个「他」不删
        ("田中他3名", ["田中"]),
        ("田中他多数", ["田中"]),
        ("竹内真琴・(7人目)・川原里奈", ["竹内真琴", "川原里奈"]),  # 中间的备注去掉后不留空段
        ("竹内真琴・・川原里奈", ["竹内真琴", "川原里奈"]),
        ("・・", []),
        # 括号里的「、」是旧名之间的分隔, 不是两个人: 一个人 (括号内容按役名 / 备注规则处理), 括号外的「、」照拆
        ("晶エリー（新井エリー、大沢佑香）", ["晶エリー"]),
        ("晶エリー（新井エリー、大沢佑香）、永井マリア", ["晶エリー", "永井マリア"]),
    ],
)
def test_clean_cast_names(raw: str, expected: list[str]) -> None:
    known = ["日高結愛", "西尾れむ", "波多野結衣"]  # 同一片名单里的别的名字
    assert clean_cast_names(raw, known=known) == expected
    assert has_cast_note(raw, known=known) == (expected != [raw.strip()])


@pytest.mark.parametrize(
    ("raw", "known", "roster", "expected"),
    [
        ("日高結愛・西尾れむ", [], [], ["日高結愛", "西尾れむ"]),  # 没有名单, 但两段都像完整的日本人名: 拆
        ("日高結愛・西尾れむ", ["日高結愛"], [], ["日高結愛", "西尾れむ"]),
        (
            "日高結愛・西尾れむ",
            ["日高結愛"],
            ["西尾れむ"],
            ["日高結愛", "西尾れむ"],
        ),  # 一段在片名单、一段是库里已有演员
        ("日高結愛・西尾れむ", [], ["日高結愛", "西尾れむ"], ["日高結愛", "西尾れむ"]),  # 都是库里已有演员
        ("日高 結愛・西尾れむ", [], ["日高結愛", "西尾れむ"], ["日高 結愛", "西尾れむ"]),  # 比对键忽略空白
        ("ミア・カリファ", [], ["ミア"], ["ミア・カリファ"]),  # 外国人名: 只对上一段不拆
        ("ミア・カリファ", [], ["ミア", "カリファ"], ["ミア", "カリファ"]),  # 两段都是已有演员才拆
    ],
)
def test_dot_split_needs_every_part_to_be_a_known_actor_or_in_the_film_cast(
    raw: str, known: list[str], roster: list[str], expected: list[str]
) -> None:
    with cast_roster_scope(match_key(n) for n in roster):
        assert clean_cast_names(raw, known=known) == expected


def test_actor_page_cast_line_is_cleaned() -> None:
    page = (
        '<div class="user-area"><h3>試験花子</h3><div class="wiki-section-body">'
        "2024/05/01 TST-001<br>タイトル<br>出演者：試験花子／日高結愛・西尾れむ／(3人目)／宮野ゆかなほか計9名<br></div></div>"
    )
    with cast_roster_scope([match_key("日高結愛"), match_key("西尾れむ")]):  # 库里已有这两个演员
        (work,) = parse_page(page).works
    assert work.cast == ["試験花子", "日高結愛", "西尾れむ", "宮野ゆかな"]
    (unknown,) = parse_page(page).works  # 库里没有: 连写不拆
    assert unknown.cast == ["試験花子", "日高結愛", "西尾れむ", "宮野ゆかな"]


def test_film_table_cast_cell_is_cleaned() -> None:
    page = (
        "<table><tr><th>NO</th><th>TITLE</th><th>ACTRESS</th></tr>"
        "<tr><td>TST-001</td><td>題</td><td><a>試験花子</a> <a>2人目</a> <a>はるのるみ(青8番)</a> <a>日高結愛・西尾れむ</a></td></tr></table>"
    )
    with cast_roster_scope([match_key("日高結愛"), match_key("西尾れむ")]):
        assert parse_table_page(page).rows[0].cast == ("試験花子", "はるのるみ", "日高結愛", "西尾れむ")
    assert parse_table_page(page).rows[0].cast == ("試験花子", "はるのるみ", "日高結愛", "西尾れむ")
    # 同一格名单里另有这两个名字单列: 也算对得上
    listed = page.replace("<a>日高結愛・西尾れむ</a>", "<a>日高結愛・西尾れむ</a> <a>日高結愛</a> <a>西尾れむ</a>")
    assert parse_table_page(listed).rows[0].cast == ("試験花子", "はるのるみ", "日高結愛", "西尾れむ")


def test_film_table_cast_cell_without_links_keeps_bracket_aliases_together() -> None:
    page = (
        "<table><tr><th>NO</th><th>TITLE</th><th>ACTRESS</th></tr>"
        "<tr><td>TST-001</td><td>題</td><td>試験花子（旧花子、旧はな子）／永井マリア</td></tr></table>"
    )
    assert parse_table_page(page).rows[0].cast == ("試験花子", "永井マリア")


@pytest.mark.asyncio(loop_scope="function")
async def test_handlers_bind_the_roster_of_existing_actors(repo: Repository, tmp_path: Path) -> None:
    """库里已有的演员 (名字与别名) 成为连写的拆分依据; 演员刮削处理器在抓取期间绑定它."""
    await repo.upsert_metadata(number="TST-001", actors=["日高結愛", "西尾れむ", "試験花子"])
    assert {match_key("日高結愛"), match_key("西尾れむ")} <= await repo.actor_match_keys()

    seen: list[list[str]] = []

    class _Crawler:
        async def fetch(self, name: str) -> ActorMetadata | None:
            seen.append(clean_cast_names("日高結愛・西尾れむ"))
            seen.append(clean_cast_names("日高結愛・庭野まい"))  # 庭野まい 库里没有
            return ActorMetadata(name=name)

    class _Factory:
        async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
            return {n: _Crawler() for n in names}  # type: ignore[misc]

    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == "試験花子")
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False)
    )
    handler = ActorScrapeHandler(repo, _Factory(), AsyncMock(), hot)
    await handler.handle(ActorScrapePayload(actor_id=actor_id))
    assert seen[0] == ["日高結愛", "西尾れむ"]
    assert seen[1] == ["日高結愛", "庭野まい"]
    assert clean_cast_names("日高結愛・西尾れむ") == ["日高結愛", "西尾れむ"]  # 没有绑定名单时也按「像完整日本人名」拆


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("渋谷ありす・涼南佳奈", ["渋谷ありす", "涼南佳奈"]),  # 两段都像完整的日本人名: 库里没有也拆
        ("日高結愛・西尾れむ", ["日高結愛", "西尾れむ"]),
        ("リリー・ハート", ["リリー・ハート"]),  # 纯片假名多半是外国人名
        ("ジューン・ラブジョイ", ["ジューン・ラブジョイ"]),
        ("メロディー・雛・マークス", ["メロディー・雛・マークス"]),  # 单字汉字不算完整人名
        ("A・Hさん", ["A・Hさん"]),  # 字母
        ("佐々木玲奈(2013)", ["佐々木玲奈(2013)"]),  # 同名区分的年份保留
        ("松嶋葵（2014）", ["松嶋葵（2014）"]),
        ("八ッ橋さい子(棚橋)", ["八ッ橋さい子"]),  # 役名
        ("小西みか(小西)", ["小西みか"]),  # 与括号前名字的姓相同
        ("持田茜（しじみ）", ["持田茜"]),
        ("福咲れん(あやこ)", ["福咲れん"]),
        ("白桃心奈(青3番)", ["白桃心奈"]),
        ("平清香(黄9番)ほか", ["平清香"]),
        ("早瀬ありすほか計5名", ["早瀬ありす"]),
        ("星乃レイアほか計10名", ["星乃レイア"]),
        ("星乃レイア ほか計6名", ["星乃レイア"]),
        ("星乃レイア他3名", ["星乃レイア"]),
        ("星乃レイアほか3人", ["星乃レイア"]),
        ("星乃レイア他多数", ["星乃レイア"]),
        ("(3人目)", []),
        ("(同僚)", []),
        ("れおな[TS]", ["れおな[TS]"]),  # 字母标记 (性别标记) 保留
        ("妻(同僚)", ["妻"]),  # 括号前不是备注时只去括号
    ],
)
def test_cast_name_rules_from_the_costar_reports(raw: str, expected: list[str]) -> None:
    assert clean_cast_names(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("(相葉菜乃花)", ["相葉菜乃花"]),  # 整个名字写在括号里: 括号里是完整人名
        ("（柏木敦子）", ["柏木敦子"]),
        ("(るみ)", []),  # 只有名: 丢掉
        ("(OL)", []),
        ("江本あやみ(榎本あゆみ)", ["江本あやみ"]),  # 全名不在库里: 多半是役名, 丢掉
        ("(橋本さん)", []),
        ("(朝比奈)", []),  # 只有姓
        ("あおいれな(レズ相手)", ["あおいれな"]),
        ("新名あい(やくめたろ)", ["新名あい"]),  # 没有汉字: 役名
        ("川上ゆう(OL)", ["川上ゆう"]),
        ("れおな[TS]", ["れおな[TS]"]),
        ("[みづき伊織]]", ["みづき伊織"]),
        ("[[本田瞳]", ["本田瞳"]),
        ("(伊藤彩乃)加藤あやの", ["伊藤彩乃", "加藤あやの"]),
        ("(削除依頼対応)", []),
        ("紺野ひかる・(百永さりな)", ["紺野ひかる", "百永さりな"]),  # 括号是连写的第二个人
    ],
)
def test_bracket_full_names_and_marks(raw: str, expected: list[str]) -> None:
    assert clean_cast_names(raw) == expected


def test_bracket_with_a_known_actor_becomes_an_alias_form() -> None:
    same = {
        match_key("江本あやみ"): frozenset({1}),
        match_key("榎本あゆみ"): frozenset({1}),
        match_key("美咲かんな"): frozenset({2}),
    }
    with cast_roster_scope(same):
        assert clean_cast_names("江本あやみ(榎本あゆみ)") == ["江本あやみ(榎本あゆみ)"]
        assert clean_cast_names("江本あやみ(江本あやみ)") == ["江本あやみ"]
        assert clean_cast_names("江本あやみ(榎本あゆみ)・宝田もなみ") == ["江本あやみ(榎本あゆみ)", "宝田もなみ"]
        # 对上不同实体: 不当别名
        assert clean_cast_names("美咲かんな(榎本あゆみ)") == ["美咲かんな"]
        # 括号里的人在同片名单里另外列了: 不当别名
        assert clean_cast_names("江本あやみ(榎本あゆみ)", known=["榎本あゆみ"]) == ["江本あやみ"]
        # 括号前不在库里 / 只有一边在库里
        assert clean_cast_names("新人かな(榎本あゆみ)") == ["新人かな"]
    # 只给键、没有实体信息: 不当别名
    with cast_roster_scope([match_key("江本あやみ"), match_key("榎本あゆみ")]):
        assert clean_cast_names("江本あやみ(榎本あゆみ)") == ["江本あやみ"]
    # 括号前是 2 字以内的短名: 即使同一实体也不当别名
    short = {match_key("真央"): frozenset({3}), match_key("北条麻央"): frozenset({3})}
    with cast_roster_scope(short):
        assert clean_cast_names("真央(北条麻央)") == ["真央"]


def test_three_kanji_name_in_brackets_needs_the_library() -> None:
    assert clean_cast_names("(朝比奈)") == []
    with cast_roster_scope([match_key("朝比奈")]):
        assert clean_cast_names("(朝比奈)") == ["朝比奈"]


def test_fully_dropped_names_are_logged() -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        assert clean_cast_names("(るみ)") == []
        assert clean_cast_names("(3人目)") == []
    assert [entry["event"] for entry in logs] == ["cast name dropped", "cast name dropped"]


def test_a_task_logs_the_same_dropped_name_once() -> None:
    from structlog.testing import capture_logs

    from amane.observability.recorder import _task_id_ctx

    token = _task_id_ctx.set(-492)
    try:
        with capture_logs() as logs:
            for _ in range(3):
                assert clean_cast_names("(るみ)") == []
    finally:
        _task_id_ctx.reset(token)
    assert [entry["event"] for entry in logs] == ["cast name dropped"]


def test_costar_display_name_keeps_the_current_name_of_a_dmm_style_old_name_bracket() -> None:
    from amane.crawlers.cast_names import costar_display_name

    assert costar_display_name("大沢真司（中沢真）") == "大沢真司"
    assert costar_display_name("佐々木玲奈(2013)") == "佐々木玲奈(2013)"
    assert costar_display_name("早瀬ありす") == "早瀬ありす"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("※順不同", []),
        ("(JK、通学路)※順不同", []),
        ("甲野花子※敬称略", ["甲野花子"]),
        ("甲野花子 ※順不同", ["甲野花子"]),
    ],
)
def test_editor_note_after_a_mark_is_not_a_name(raw: str, expected: list[str]) -> None:
    assert clean_cast_names(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("甲野花子　妻：乙川桜", "甲野花子／乙川桜"),
        ("甲野花子\tエキストラ：乙川桜", "甲野花子／乙川桜"),
        ("彼女役：乙川桜", "乙川桜"),
        ("甲野花子　エキストラ(彼女役)：乙川桜", "甲野花子／乙川桜"),
        ("甲野花子", "甲野花子"),
    ],
)
def test_role_labels_split_into_names(raw: str, expected: str) -> None:
    from amane.crawlers.cast_names import split_role_labels

    assert split_role_labels(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("甲野花子、妻：乙川桜", "甲野花子／乙川桜"),
        ("甲野花子／妻：乙川桜", "甲野花子／乙川桜"),
        ("甲野花子＋総集編：", "甲野花子"),
        ("甲野花子＋おまけ：乙川桜", "甲野花子／乙川桜"),
        ("甲野花子\u3000#4：全員", "甲野花子"),
        ("甲野花子\u3000DISC B：乙川桜", "甲野花子／乙川桜"),
        ("甲野花子\u3000順不同\u3000エキストラ：", "甲野花子"),
        ("甲野花子\u3000旧名：乙川桜", "甲野花子（乙川桜）"),
        ("甲野花子／別名：乙川桜", "甲野花子（乙川桜）"),
        ("甲野花子／乙川桜", "甲野花子／乙川桜"),
        ("甲野花子\u3000監督：乙川桜", "甲野花子"),
        ("甲野花子／男優：丙山一郎\u3000妻：乙川桜", "甲野花子／乙川桜"),
        ("甲野花子／：39〜49パイ目", "甲野花子"),
    ],
)
def test_split_role_labels(raw: str, expected: str) -> None:
    assert split_role_labels(raw) == expected


def test_film_page_cast_cell_keeps_both_people_around_a_label() -> None:
    cell = Selector(text="<table><tr><td>甲野花子、妻：乙川桜</td></tr></table>").xpath("//td")[0]
    assert _cast_of(cell) == ("甲野花子", "乙川桜")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("甲野花子　出演順", ["甲野花子"]),
        ("甲野花子　出演順FIX", ["甲野花子"]),
        ("甲野花子・乙川桜・丙山葵　出演順", ["甲野花子", "乙川桜", "丙山葵"]),
        ("甲野花子・乙川桜・abc", ["甲野花子", "乙川桜", "abc"]),  # 拉丁艺名在库里
        ("甲野花子　ゲスト出演：乙川桜", ["甲野花子", "乙川桜"]),
        ("甲野花子出演", ["甲野花子"]),
        ("甲野花子も出演", ["甲野花子"]),
        ("甲野花子＋総集編出演者", ["甲野花子"]),
        ("出演者要確認*1", []),
    ],
)
def test_stored_page_cast_loses_notes_and_splits(raw: str, expected: list[str]) -> None:
    with cast_roster_scope({match_key("abc")}):
        assert stored_cast_names([raw]) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1組目宇佐美なな", ["宇佐美なな"]),
        ("１組目：宇佐美なな", ["宇佐美なな"]),
        ("二組目かなでゆき", ["かなでゆき"]),
        ("桜ちなみ 2組目", ["桜ちなみ"]),
        ("芽衣奈・2組目", ["芽衣奈"]),
        ("2組目", []),
        ("吉田花・2組目妹", ["吉田花"]),
        ("相川まみ・2組目新人", ["相川まみ"]),
        ("ほか計2組8名", []),
        ("3組6名", []),
        ("ほか姉弟6組", []),
        ("中野翔子 ほか計10組", ["中野翔子"]),
        ("森はるら　3組6名", ["森はるら"]),
        ("加藤ツバキ・明海こう　計3組6名", ["加藤ツバキ", "明海こう"]),
        ("大槻ひびき　ほか計？名", ["大槻ひびき"]),
        ("美月優芽・倉科もえ　ほか計？組？名", ["美月優芽", "倉科もえ"]),
        ("七星くる　ほか計名", ["七星くる"]),
        ("水嶋アリス　ほか計１０組２０名", ["水嶋アリス"]),
        ("入江愛美　他二組", ["入江愛美"]),
        ("四ツ葉うらら　ほか総集編12名", ["四ツ葉うらら"]),
        ("月野ゆりあ　本編5名＋総集編45名", ["月野ゆりあ"]),
        ("白桃はな＋36名", ["白桃はな"]),
        ("真木今日子　ほかエキストラ数名", ["真木今日子"]),
        # 真名里本来带「名」「目」「組」类的字不动
        ("椎名そら", ["椎名そら"]),
        ("瀬名ひかり", ["瀬名ひかり"]),
        ("名取美和子", ["名取美和子"]),
        ("馬目美由紀", ["馬目美由紀"]),
        ("二代目乱田舞", ["二代目乱田舞"]),
    ],
)
def test_group_order_and_headcount_notes_are_not_names(raw: str, expected: list[str]) -> None:
    assert clean_cast_names(raw) == expected


def test_headcount_note_inside_a_sentence_is_left_for_the_role_labels() -> None:
    assert stored_cast_names(["雨宮凛　　他2名の乱交映像：宮ノ木しゅんか"]) == ["雨宮凛", "宮ノ木しゅんか"]
    assert stored_cast_names(["ナビ女優：葵千恵　3組6人の姉妹：斉藤みゆ"]) == ["葵千恵", "斉藤みゆ"]


def test_actor_page_recognises_its_owner_behind_a_group_prefix() -> None:
    page = (
        '<div class="user-area"><h3>試験花子</h3><div class="wiki-section-body">'
        "2013/10/10 TST-760<br>タイトル<br>"
        "出演者：1組目宇佐美なな／篠宮ゆり／阿部乃みく／[[]]／[[]]／2組目試験花子／[[]]／[[]]　ほか計2組8名<br></div></div>"
    )
    parsed = parse_page(page)
    (work,) = parsed.works
    assert work.cast == ["宇佐美なな", "篠宮ゆり", "阿部乃みく", "試験花子"]
    assert film_costars_of(parsed.works, parsed.names) == {"TST-760": ["宇佐美なな", "篠宮ゆり", "阿部乃みく"]}
    stored = ["1組目宇佐美なな", "篠宮ゆり", "阿部乃みく", "2組目かなでゆき", "ほか計2組8名"]
    assert stored_cast_names(stored) == ["宇佐美なな", "篠宮ゆり", "阿部乃みく", "かなでゆき"]


@pytest.mark.parametrize(
    "raw", ["甲野花子　出演順不同", "甲野花子「出演順」", "甲野花子（出演順）", "「出演順」甲野花子"]
)
def test_q310_order_notes_with_quotes_or_suffix_are_not_names(raw: str) -> None:
    assert clean_cast_names(raw) == ["甲野花子"]


def test_q323_group_prefix_and_headcount_note_make_no_pending_name() -> None:
    assert stored_cast_names(["1組目宇佐美なな", "2組目かなでゆき", "ほか計2組8名"]) == ["宇佐美なな", "かなでゆき"]
