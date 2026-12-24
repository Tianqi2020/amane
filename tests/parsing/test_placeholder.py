"""占位值过滤: 演员名 / 别名 / 导演 / 系列等字段 (``parsing/placeholder.py``, ``parsing/alias_clean.py``) 与它们在模型构造处的接线."""

from types import SimpleNamespace

import pytest

from amane.aggregate.engine import _with_placeholder_notes
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.actor.sites.sougouwiki import split_title_names
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.enums import ActorGender
from amane.parsing.actor_scrub import scrub_actor_name
from amane.parsing.alias_clean import clean_actor_alias
from amane.parsing.placeholder import is_placeholder, is_placeholder_label, is_single_latin_letter


@pytest.mark.parametrize(
    "name",
    [
        "-",
        "---",
        "[[]]",
        "＊＊＊",
        "",
        "  ",
        "—",
        "・",
        "???",
        "？",
        "不明",
        "素人",
        "名無し",
        "Unknown",
        "N/A",
        "出演者不明",
        "女優不明",
        "未定",
    ],
)
def test_placeholder_actor_names(name: str) -> None:
    assert is_placeholder(name)


@pytest.mark.parametrize("name", ["杏", "葵", "雫", "@LISA", "A", "Rio", "ー子", "2世"])
def test_real_actor_names_kept(name: str) -> None:
    assert not is_placeholder(name)


def test_media_metadata_drops_placeholder_actors_and_records_them() -> None:
    meta = MediaMetadata(
        number="HOIZ-098",
        actors=[FilmActor(name="-"), FilmActor(name="＊＊＊"), FilmActor(name="杏"), FilmActor(name="@LISA")],
    )
    assert [a.name for a in meta.actors] == ["杏", "@LISA"]
    assert meta.placeholder_values == {"actors": ["-", "＊＊＊"]}
    # 记录随快照走, 旧快照重新校验 (含占位名) 同样被滤
    again = MediaMetadata(**meta.model_dump())
    assert [a.name for a in again.actors] == ["杏", "@LISA"]
    stale = MediaMetadata(number="X-1", actors=["[[]]", "---"])  # type: ignore[arg-type]
    assert stale.actors == []
    assert "placeholder_values" not in MediaMetadata(number="X-2").model_dump()


def test_all_placeholder_cast_means_source_has_no_actors() -> None:
    meta = MediaMetadata(number="PKPD-122", actors=[FilmActor(name="---")])
    assert meta.actors == []
    assert meta.placeholder_values["actors"] == ["---"]


def test_field_notes_record_placeholders() -> None:
    state = SimpleNamespace(
        field_notes={}, usable={"mousouzoku": MediaMetadata(number="A-1", actors=[FilmActor(name="-")])}
    )
    assert _with_placeholder_notes(state) == {"actors": ["placeholder:mousouzoku:-"]}  # type: ignore[arg-type]


def test_label_fields() -> None:
    meta = MediaMetadata(
        number="MIDD-351", directors=["003", "X", "山田太郎"], series="B", studio="----", publisher="S1"
    )
    assert meta.directors == ["X", "山田太郎"]  # X 是 DMM 登记的真实艺名
    assert meta.series == "B"  # 通用判定不动单字母系列, javbus 解析器针对来源处理
    assert meta.studio is None
    assert meta.publisher == "S1"
    assert is_single_latin_letter("B")
    assert not is_single_latin_letter("S1")
    assert meta.placeholder_values["directors"] == ["003"]
    assert not is_placeholder_label("素人")
    assert not is_placeholder_label("雫")
    assert not is_placeholder_label("S1 NO.1 STYLE")
    assert is_placeholder_label("不明")


@pytest.mark.parametrize(
    ("raw", "cleaned"),
    [
        ("田中華恋*1", "田中華恋"),
        ("*1", None),
        ("4610", None),
        ("不明", None),
        ("内藤斐奈（ないとうあやな", "内藤斐奈"),
        ("内藤日名子）", "内藤日名子"),
        ("その他作品（坂谷しほ", None),
        ("役名（椎名あゆみ", None),
        ("イメージ", None),
        ("ママ友喰い無限ループvol.17じゅん", None),
        ("ラグジュTV1727", None),
        ("おばさんレンタル」サービスリターンズ112", None),
        ("杏", "杏"),
        ("旧名", "旧名"),
        ("るるちゃ。", "るるちゃ。"),
        ("@LISA", "@LISA"),
        ("神乃るな（かみのるな）", "神乃るな"),
        ("Miu Aikawa 2世", "Miu Aikawa 2世"),
        # (fork) 第 6 条: 开发库与 minnano 缓存里实际出现的作品名 / 出演称呼 / 伏字 / 留言
        ("井上理香子「フェアリーズ」", "井上理香子"),
        ("「おばさんレンタル」サービスリターンズ03", None),
        ("♀251女子大生か◯ちゃん", None),
        ("瀧●美樹", None),
        ("※女優名勝手に変更するな!誰だ、女優情報勝手に変えたヤツは!", None),
        ("河合ゆり子?", None),
        ("あや美人魔女85", None),
        ("県立商業科3美術部", None),
        ("外川さん(仮)OLちゃん。", None),
        ("美人妻昼下がりの変態黒パンスト倶楽部なみさん", None),
        ("あやこハメドリネットワークSecondEdition", None),
        ("祐天寺ドレミファ千歳可愛衣夏菜子", "祐天寺ドレミファ千歳可愛衣夏菜子"),
        ("各務原さらみ（かがみはらさらみ）", "各務原さらみ"),
        ("あそやまひゃくしきびょうぶぶぎょう", "あそやまひゃくしきびょうぶぶぎょう"),
        ("A（元）B", "A（元）B"),
        ("KAHO[夏帆]", "KAHO[夏帆]"),
        ("サヤカ・ガブリエル・ウメミヤ", "サヤカ・ガブリエル・ウメミヤ"),
        # 审核补的边界: 同名区分年份、2世 / 2代目、注记去掉后整条重洗、开头的括号注记、括号里是读音
        ("高瀬りな2020", "高瀬りな2020"),
        ("相川みゆ12世", "相川みゆ12世"),
        ("七海ティナ2代目", "七海ティナ2代目"),
        ("不明「フェアリーズ」", None),
        ("井上理香子*1「フェアリーズ」", "井上理香子"),
        ("123「X」", None),
        ("（旧）佐藤遥希", "佐藤遥希"),
        ("麻生希（元）あさひ", "麻生希（元）あさひ"),
        ("小島(Kojima)みなみ", "小島(Kojima)みなみ"),
        ("…蕩ける...なみさん", None),
        # (fork) 第 7 条: 开发库 120 条带括号的别名里的读音 / 百科说明 / 编辑标记 / 悬着的标点
        ("各務原さらみ（かがみはらさらみ）*1", "各務原さらみ"),
        ("NENE（ねね）", "NENE"),
        ("＠Alinya（アリーニャ）", "＠Alinya"),
        ("ゆうき（Yuuki）", "ゆうき"),
        ("ASUKA (AV女優)", "ASUKA"),
        ("雫（ＡＶ女優）", "雫"),
        ("平沢すず【登録重複】", "平沢すず"),
        ("【重複】松下紗世", "松下紗世"),
        ("竹内美希[デビュー時の名称]", "竹内美希"),
        ("るり（仮）", "るり"),
        ("みく (仮名)", "みく"),
        ("みお（仮面女子）", "みお（仮面女子）"),
        ("あかね麗（二階堂麗）-", "あかね麗（二階堂麗）"),
        ("みさき、", "みさき"),
        ("【AIリマスター版】うちの妻・M佳(27)を寝取ってください17", None),
        # 括号里是另一个写法、年份同名、假名后的假名、拉丁后的拉丁: 不是读音, 不动
        ("ERIKA（モカ、MOKA）", "ERIKA（モカ、MOKA）"),
        ("葵つかさ（葵司）", "葵つかさ（葵司）"),
        ("高瀬りな（2020）", "高瀬りな（2020）"),
        ("ゆり（ゆりあ）", "ゆり（ゆりあ）"),
        ("KAHO（Kaho）", "KAHO（Kaho）"),
        ("ルー", "ルー"),
        ("-", None),
        ("【重複】", "【重複】"),
        # (fork) 第 10 条: 名字后连着素人厂牌名的只去厂牌名; 第 11 条: 社交账号名
        ("羽田莉子ラグジュTV", "羽田莉子"),
        ("南海志保 ラグジュＴＶ", "南海志保"),
        ("ラグジュTV", None),
        ("ナンパTVゆい", None),
        ("shibuya_akari_", None),
        ("@totsuka_ruu2", None),
        ("remon.", "remon."),
        ("ai.", "ai."),
        ("RUU2", "RUU2"),
    ],
)
def test_clean_actor_alias(raw: str, cleaned: str | None) -> None:
    assert clean_actor_alias(raw) == cleaned
    if cleaned:
        assert clean_actor_alias(cleaned) == cleaned


def test_actor_metadata_aliases_cleaned_on_validate() -> None:
    meta = ActorMetadata.model_validate(
        {"name": "篠宮花音", "aliases": ["田中華恋*1", "田中華恋", "*1", "不明", "旧名"]}
    )
    assert meta.aliases == ["田中華恋", "旧名"]


def test_sougouwiki_title_sections() -> None:
    title = (
        "緒方みずき（おがたみずき）／内藤斐奈（ないとうあやな／ないとうひな）／西川ともか（にしかわともか）役名（岡田瑞穂）／内藤日名子）"
        "／アダルトサイト（澤田綾菜／内藤みのり）／その他作品（坂谷しほ／深津美和）／イメージ"
    )
    assert split_title_names(title) == [
        "緒方みずき",
        "内藤斐奈",
        "西川ともか",
        "内藤日名子",
        "澤田綾菜",
        "内藤みのり",
        "坂谷しほ",
        "深津美和",
    ]
    assert split_title_names("篠宮花音／田中華恋*1／小幡舞弓（おばたまゆみ）*2") == ["篠宮花音", "田中華恋", "小幡舞弓"]
    assert split_title_names("杏／葵／旧名") == ["杏", "葵", "旧名"]


@pytest.mark.parametrize(
    ("raw", "gender", "names"),
    [
        ("総勢3人", ActorGender.FEMALE, []),
        ("他5名", ActorGender.FEMALE, []),
        ("素人4名", ActorGender.FEMALE, []),
        (
            "立花彩ほか計10名",
            ActorGender.FEMALE,
            ["立花彩ほか計10名"],
        ),  # 聚合读来源时由 cast_names 清洗, 第一层保留原样
        ("ほか計5名", ActorGender.FEMALE, []),
        ("素人ほか計4名", ActorGender.FEMALE, []),
        ("美女七人", ActorGender.FEMALE, ["美女七人"]),
        ("女優 10人", ActorGender.FEMALE, []),
        ("人妻１２名", ActorGender.FEMALE, []),
        ("椎名", ActorGender.FEMALE, ["椎名"]),
        ("あおい2号", ActorGender.FEMALE, ["あおい2号"]),
        ("黒人", ActorGender.MALE, []),
        ("男優", ActorGender.MALE, []),
        ("女優", ActorGender.FEMALE, []),
        ("男性", ActorGender.MALE, []),
        ("女性", ActorGender.FEMALE, []),
        ("男優甲", ActorGender.MALE, ["男優甲"]),
        ("汁系", ActorGender.MALE, []),
        ("ザーメン二郎", ActorGender.MALE, []),
        ("カナ＆ミホ", ActorGender.FEMALE, ["カナ", "ミホ"]),
        ("ナナ&ユカ", ActorGender.FEMALE, ["ナナ", "ユカ"]),
        ("リリー・ハート", ActorGender.FEMALE, ["リリー・ハート"]),
        ("メロディー・雛・マークス", ActorGender.FEMALE, ["メロディー・雛・マークス"]),
        ("A・Mさん", ActorGender.FEMALE, []),
        ("池袋Rちゃん", ActorGender.FEMALE, []),
        ("渋谷Aちゃん", ActorGender.FEMALE, []),
        ("さくらちゃん", ActorGender.FEMALE, ["さくらちゃん"]),
        ("れおな[TS]", ActorGender.FEMALE, ["れおな"]),
        ("真央♪", ActorGender.FEMALE, ["真央"]),
        ("るるちゃ。", ActorGender.FEMALE, ["るるちゃ。"]),
        ("高瀬りな2020", ActorGender.FEMALE, ["高瀬りな"]),
        ("松嶋葵（2014）", ActorGender.FEMALE, ["松嶋葵"]),
        ("佐々木玲奈(2013)", ActorGender.FEMALE, ["佐々木玲奈"]),
        ("@LISA", ActorGender.FEMALE, ["@LISA"]),
        ("葵", ActorGender.FEMALE, ["葵"]),
        ("杏", ActorGender.FEMALE, ["杏"]),
        ("雫", ActorGender.FEMALE, ["雫"]),
        ("ザーメン", ActorGender.FEMALE, ["ザーメン"]),
        # 描述词加人数 (官方站把「出演者不公开」写成人数)
        ("素人4名", ActorGender.UNKNOWN, []),
        ("素人 4名", ActorGender.UNKNOWN, []),
        ("女優 3名", ActorGender.UNKNOWN, []),
        ("女優3名", ActorGender.UNKNOWN, []),
        ("素人女性4名", ActorGender.UNKNOWN, []),
        ("素人女性４人", ActorGender.UNKNOWN, []),
        ("男優2名", ActorGender.UNKNOWN, []),
        ("計5名", ActorGender.UNKNOWN, []),
        ("ほか計5名", ActorGender.UNKNOWN, []),
        ("他多数", ActorGender.UNKNOWN, []),
        ("ほか多数", ActorGender.UNKNOWN, []),
        ("素人女性", ActorGender.UNKNOWN, []),
        # 名字加「ほか計N名」(wiki 的署名写法): 第一层保留原样, 聚合读来源时由 cast_names 拆出名字 (见 tests/crawlers/test_cast_names.py)
        ("星空もあほか計6名", ActorGender.FEMALE, ["星空もあほか計6名"]),
        ("星空もあ他3名", ActorGender.FEMALE, ["星空もあ他3名"]),
        ("星空もあほか3人", ActorGender.FEMALE, ["星空もあほか3人"]),
        ("星空もあ他多数", ActorGender.FEMALE, ["星空もあ他多数"]),
        ("素人ほか計4名", ActorGender.FEMALE, []),  # 前面不是人名: 整个是人数描述
        # 真名不受影响
        ("素人娘ほのか", ActorGender.FEMALE, ["素人娘ほのか"]),
        ("他人", ActorGender.FEMALE, ["他人"]),
        # 几个名字连成一串 (连续的分隔点 / 顿号); 单个分隔点是外国名字, 不拆
        ("竹内真琴・・川原里奈", ActorGender.FEMALE, ["竹内真琴", "川原里奈"]),
        ("竹内真琴・・・川原里奈", ActorGender.FEMALE, ["竹内真琴", "川原里奈"]),
        ("竹内真琴、川原里奈", ActorGender.FEMALE, ["竹内真琴", "川原里奈"]),
        ("竹内真琴・・あ", ActorGender.FEMALE, ["竹内真琴・・あ"]),  # 一段不到 2 字: 不拆
        # 括号里的分隔符不拆: 「现名（旧名、旧名）」是一个人 (全角 / 半角 / 方括号 / 多层); 括号外的照拆
        ("晶エリー（新井エリー、大沢佑香）", ActorGender.FEMALE, ["晶エリー（新井エリー、大沢佑香）"]),
        ("晶エリー(新井エリー、大沢佑香)", ActorGender.FEMALE, ["晶エリー(新井エリー、大沢佑香)"]),
        ("晶エリー（新井エリー＆大沢佑香）", ActorGender.FEMALE, ["晶エリー（新井エリー＆大沢佑香）"]),
        (
            "晶エリー（新井エリー、大沢佑香（旧）、桜子）",
            ActorGender.FEMALE,
            ["晶エリー（新井エリー、大沢佑香（旧）、桜子）"],
        ),
        (
            "晶エリー（新井エリー、大沢佑香）、永井マリア",
            ActorGender.FEMALE,
            ["晶エリー（新井エリー、大沢佑香）", "永井マリア"],
        ),
        (
            "晶エリー（新井エリー、大沢佑香）＆永井マリア（モカ、MOKA）",
            ActorGender.FEMALE,
            ["晶エリー（新井エリー、大沢佑香）", "永井マリア（モカ、MOKA）"],
        ),
        ("竹内真琴、川原里奈）", ActorGender.FEMALE, ["竹内真琴", "川原里奈）"]),  # 多出来的右括号不吞分隔符
        # 括号里的分隔符是别名注记, 不拆 (cast_names 读注记); 括号外的照拆
        ("みひな（あずみひな、永井みひな）", ActorGender.FEMALE, ["みひな（あずみひな、永井みひな）"]),
        ("大塚咲(小野沙樹、大滝佐紀)", ActorGender.FEMALE, ["大塚咲(小野沙樹、大滝佐紀)"]),
        ("ナナ【カナ＆ミホ】", ActorGender.FEMALE, ["ナナ【カナ＆ミホ】"]),
        ("竹内真琴（まこ・・まこと）", ActorGender.FEMALE, ["竹内真琴（まこ・・まこと）"]),
        ("竹内真琴（まこ、まこと）、川原里奈", ActorGender.FEMALE, ["竹内真琴（まこ、まこと）", "川原里奈"]),
        ("竹内真琴（まこ、まこと", ActorGender.FEMALE, ["竹内真琴（まこ、まこと"]),  # 括号没配对: 不拆
        # 符号残片 (颜文字): 不是人名; 单个字母 / 单个汉字 / 带 @ 的艺名照留
        ("(≥o≤)", ActorGender.FEMALE, []),
        ("(^_^)", ActorGender.FEMALE, []),
        ("≥o≤", ActorGender.FEMALE, []),
        ("A", ActorGender.FEMALE, ["A"]),
        ("P1", ActorGender.FEMALE, ["P1"]),
        ("A.", ActorGender.FEMALE, ["A."]),
        ("葵？", ActorGender.FEMALE, ["葵？"]),
        ("Rio", ActorGender.FEMALE, ["Rio"]),
        ("이수", ActorGender.FEMALE, ["이수"]),
    ],
)
def test_scrub_actor_name(raw: str, gender: ActorGender, names: list[str]) -> None:
    assert scrub_actor_name(raw, gender).names == names


def test_scrub_records_marks_and_years_in_metadata() -> None:
    meta = MediaMetadata(
        number="STSK-112",
        actors=[
            FilmActor(name="れおな[TS]"),
            FilmActor(name="カナ＆ミホ"),
            FilmActor(name="高瀬りな2020"),
            FilmActor(name="黒人"),
        ],
    )
    assert [a.name for a in meta.actors] == ["れおな", "カナ", "ミホ", "高瀬りな"]
    assert meta.placeholder_values["actor_marks"] == ["れおな:TS"]
    assert meta.placeholder_values["actor_years"] == ["高瀬りな2020"]
    assert meta.placeholder_values["actors"] == ["黒人"]
    again = MediaMetadata(**meta.model_dump())
    assert [a.name for a in again.actors] == [a.name for a in meta.actors]


def test_year_name_restored_when_library_has_namesakes() -> None:
    from amane.aggregate.actor_merge import ActorEntity
    from amane.aggregate.engine import _restore_ambiguous_year_names
    from amane.aggregate.models import AggregatedMetadata

    def run(entity: ActorEntity) -> list[str]:
        meta = MediaMetadata(number="NCYF-021", actors=[FilmActor(name="高瀬りな2020")])
        result = AggregatedMetadata(number="NCYF-021", actors=list(meta.actors))
        state = SimpleNamespace(
            usable={"javdb": meta}, actor_identity={"高瀬りな": entity}, result=result, field_notes={}
        )
        _restore_ambiguous_year_names(state)  # type: ignore[arg-type]
        return [a.name for a in result.actors]

    assert run(ActorEntity(ids=frozenset({291}))) == ["高瀬りな"]
    assert run(ActorEntity(ambiguous=True)) == ["高瀬りな2020"]


def test_scrub_keeps_bracket_alias_list_as_one_actor_and_logs_nothing() -> None:
    meta = MediaMetadata(
        number="TST-001", actors=[FilmActor(name="晶エリー（新井エリー、大沢佑香）"), FilmActor(name="永井マリア")]
    )
    assert [a.name for a in meta.actors] == ["晶エリー（新井エリー、大沢佑香）", "永井マリア"]
    assert "actors_rewritten" not in meta.placeholder_values


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        # 旧快照里被括号内的「、」拆开的写法: 接回去
        (["晶エリー（新井エリー", "大沢佑香）", "永井マリア"], ["晶エリー（新井エリー、大沢佑香）", "永井マリア"]),
        (["永井マリア", "晶エリー(新井エリー", "A", "大沢佑香)"], ["永井マリア", "晶エリー(新井エリー、A、大沢佑香)"]),
        # 两处各自拆开
        (["甲（乙", "丙）", "丁（戊", "己）"], ["甲（乙、丙）", "丁（戊、己）"]),
        # 不配对又接不上的不动 (只有右括号 / 只有左括号 / 合起来仍不配对)
        (["大沢佑香）"], ["大沢佑香）"]),
        (["晶エリー（新井エリー", "永井マリア"], ["晶エリー（新井エリー", "永井マリア"]),
        (["甲（乙（丙", "丁）"], ["甲（乙（丙", "丁）"]),
        # 本来就配对的不动
        (["晶エリー（新井エリー）", "永井マリア"], ["晶エリー（新井エリー）", "永井マリア"]),
    ],
)
def test_stored_split_bracket_names_are_rejoined(stored: list[str], expected: list[str]) -> None:
    meta = MediaMetadata(number="TST-001", actors=[FilmActor(name=n, gender=ActorGender.FEMALE) for n in stored])
    assert [a.name for a in meta.actors] == expected
    assert all(a.gender is ActorGender.FEMALE for a in meta.actors)


def test_rejoin_clears_the_stale_rewrite_note() -> None:
    meta = MediaMetadata(
        number="TST-001",
        actors=[FilmActor(name="晶エリー（新井エリー"), FilmActor(name="大沢佑香）")],
        placeholder_values={
            "actors_rewritten": ["晶エリー（新井エリー、大沢佑香）→晶エリー（新井エリー＆大沢佑香）", "他→他"]
        },
    )
    assert [a.name for a in meta.actors] == ["晶エリー（新井エリー、大沢佑香）"]
    assert meta.placeholder_values["actors_rewritten"] == ["他→他"]


def test_rejoin_prefers_the_recorded_original_over_the_inferred_joiner() -> None:
    """追溯记录里的原文 (分隔符 ＆、带空格的写法) 原样接回; 没有记录时才按括号配对推断 (用「、」连)."""
    recorded = MediaMetadata(
        number="TST-001",
        actors=[FilmActor(name="甲子（乙子"), FilmActor(name="丙子）")],
        placeholder_values={"actors_rewritten": ["甲子（乙子＆丙子）→甲子（乙子＆丙子）"]},
    )
    assert [a.name for a in recorded.actors] == ["甲子（乙子＆丙子）"]
    assert "actors_rewritten" not in recorded.placeholder_values
    inferred = MediaMetadata(number="TST-001", actors=[FilmActor(name="甲子（乙子"), FilmActor(name="丙子）")])
    assert [a.name for a in inferred.actors] == ["甲子（乙子、丙子）"]


def test_stale_rewrite_note_with_a_space_before_the_bracket_is_cleared() -> None:
    """DMM 的「みひな （あずみひな、永井みひな）」括号前有空格: 按记录还原原文, 两边先规整再比, 记录要清掉, 不然留下误称被拆过的注记."""
    meta = MediaMetadata(
        number="TST-001",
        actors=[FilmActor(name="みひな（あずみひな"), FilmActor(name="永井みひな）")],
        placeholder_values={
            "actors_rewritten": ["みひな （あずみひな、永井みひな）→みひな （あずみひな＆永井みひな）"]
        },
    )
    assert [a.name for a in meta.actors] == ["みひな （あずみひな、永井みひな）"]  # 按记录还原原文
    assert "actors_rewritten" not in meta.placeholder_values


def test_record_does_not_glue_independent_neighbours_or_still_split_names() -> None:
    from amane.parsing.actor_scrub import restore_split_names

    # 记录对应的两段不相邻: 不接
    assert restore_split_names(["甲子", "丙子", "乙子"], ["x（甲子＆乙子）→x（甲子＆乙子）"]) == []
    # 现行规则照样拆开的 (括号外的连写): 不是规则改变造成的, 不接回
    assert restore_split_names(["カナ", "ミホ"], ["カナ＆ミホ→カナ＆ミホ"]) == []
    # 只有一段的记录 (改写成别的名字) 不动
    assert restore_split_names(["甲子"], ["甲子 (2人目)→甲子"]) == []
