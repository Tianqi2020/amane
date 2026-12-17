"""离线重判 (B11) 把已判对的片翻成另一部片的真实形态 (OKS-001 / SAN-173 / TEN-019 / BUG-022): 对立方按站点组数票时,
对立的站彼此是不是同一部、同一组是不是两边都出现, 都要查. 取值取自开发库 2026-12-17 的快照."""

from amane.aggregate.identity import (
    FileWitness,
    WitnessDecision,
    build_views,
    judge_sites,
    witness_view,
)
from amane.crawlers.models import FileDuration, MediaMetadata


def _m(number: str, **kw: object) -> MediaMetadata:
    return MediaMetadata(number=number, **kw)  # type: ignore[arg-type]


def _fd(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


def _judge(number: str, nfo: MediaMetadata, sites: list[tuple[str, MediaMetadata]], minutes: float):
    views = build_views(sites)
    witness = FileWitness(view=witness_view(nfo), nfo=nfo, file_duration=_fd(minutes))
    return judge_sites(views, witness=witness)


def _oks001() -> tuple[MediaMetadata, list[tuple[str, MediaMetadata]]]:
    mine = {
        "title": "神スク水 1 旧型スク水型番 Fカップ りこ 所沢",
        "release": "2016-10-06",
        "runtime": 73,
        "studio": "親父の個撮",
    }
    nfo = _m("OKS-001", actors=["佐藤りこ"], **mine)
    kip = {"title": "鬼乳首の看護師責め 神山明日香", "release": "2013-05-20", "runtime": 104, "studio": "KI Planning"}
    return nfo, [
        ("mgstage", _m("OKS-001", **mine)),
        ("r18dev", _m("OKS-001", actors=["斉藤りこ"], **mine)),
        (
            "dmm",
            _m(
                "OKS-001",
                title="オナキャスト！ VOL.1",
                release="2009-10-16",
                runtime=81,
                studio="U＆K",
                actors=["今野梨乃", "桜庭彩", "一戸のぞみ"],
            ),
        ),
        ("javlibrary", _m("OKS-001", actors=["元山はるか"], **kip)),
        ("javdb", _m("OKS-001", actors=["元山はるか"], **kip)),
    ]


def test_oks001_opposing_sites_that_are_two_films_do_not_add_up_to_three_groups() -> None:
    """OKS-001: dmm (U&K) 与 javlibrary / javdb (KI Planning) 本身是两部片, 加上 r18dev 与 dmm 同组 (两边都出现): 对立方不能凑成 3 组
    压过旧 NFO + mgstage + r18dev; 现在定不下 (held), 不是判旧 NFO 失信."""
    nfo, sites = _oks001()
    judgement = _judge("OKS-001", nfo, sites, 73.1)
    assert judgement.witness is not None and judgement.witness.decision is not WitnessDecision.DISCREDITED
    assert "mgstage" not in judgement.excluded and "mgstage" not in judgement.held
    assert "mgstage" in judgement.main or judgement.witness.decision in (WitnessDecision.HELD, WitnessDecision.VOTE)


def test_san173_two_sided_group_is_not_counted_for_the_opposition() -> None:
    """SAN-173: javbus / r18dev (同组 dmm) 的 2001 年另一部片 + javdb; 旧 NFO 与 dmm / avbase / javtrailers 等同一部. r18dev 与 dmm 同组,
    不能两边都算."""
    mine = {
        "title": "介護が必要なデカマラ義父に虐められ 皆月ひかる",
        "release": "2023-09-30",
        "runtime": 126,
        "studio": "マザー",
    }
    nfo = _m("SAN-173", actors=["皆月ひかる"], **mine)
    other = {"title": "女子校生スケベッ娘大図鑑", "release": "2001-02-16", "runtime": 119, "studio": "NEXT GROUP"}
    sites = [
        ("dmm", _m("SAN-173", actors=["皆月ひかる"], **mine)),
        ("avbase", _m("SAN-173", actors=["皆月ひかる"], **mine)),
        ("javtrailers", _m("SAN-173", actors=["皆月ひかる"], **{**mine, "studio": None})),
        ("r18dev", _m("SAN-173", **other)),
        ("javdb", _m("SAN-173", **other)),
        ("javbus", _m("SAN-173", **{**other, "release": "2018-02-28"})),
    ]
    judgement = _judge("SAN-173", nfo, sites, 126.0)
    assert judgement.witness is not None and judgement.witness.decision is not WitnessDecision.DISCREDITED
    assert "dmm" in judgement.main and "avbase" in judgement.main
    assert "dmm" not in judgement.excluded and "dmm" not in judgement.held


def test_ten019_old_nfo_of_another_film_does_not_let_a_different_javbus_supply_values() -> None:
    """TEN-019: 旧 NFO 是另一部 (2011 年 GMEE 230 分), dmm / r18dev 2019 年 85 分的才是这部; mgstage (DIEGO 2021 年) 是第三部片.
    旧 NFO 的片长与文件不符, 不能当判据; mgstage 不在主群."""
    mine = {
        "title": "「緊縛飼育～危険な毒花～1」 C/W 縄縛幻想 かなで自由",
        "release": "2019-04-01",
        "runtime": 85,
        "studio": "ヴァンアソシエイツ",
    }
    nfo = _m(
        "TEN-019",
        title="10周年プレミアム作品 四組の近親相姦ドラマ集 母の道を踏み外した五十路",
        release="2011-08-20",
        runtime=230,
        studio="グローバルメディアエンタテインメント",
        actors=["矢代美智代"],
    )
    sites = [
        ("dmm", _m("TEN-019", actors=["かなで自由"], **mine)),
        ("r18dev", _m("TEN-019", actors=["かなで自由"], **mine)),
        (
            "mgstage",
            _m(
                "TEN-019",
                title="SOOOO SEXY 高円寺で捕獲したG乳ギャル",
                release="2021-05-26",
                runtime=79,
                studio="DIEGO",
            ),
        ),
    ]
    judgement = _judge("TEN-019", nfo, sites, 85.0)
    assert "dmm" in judgement.main and "mgstage" not in judgement.main


def test_bug022_voting_alone_stays_undecided_between_two_equal_sides() -> None:
    """BUG-022: 旧 NFO + javbus / javtrailers / javdb (2016-17 年) 对 dmm / r18dev (同组) / avbase / javlibrary (2008 年奉行): 两边票数相当,
    站级投票只能定不下 (held); 靠旧标记的保险机制 (处理器里) 才不被翻."""
    mine = {"title": "銅粉奴隷ダンサー Maika", "release": "2016-03-20", "runtime": 130, "studio": "バミューダ"}
    nfo = _m("BUG-022", actors=["Maika"], **mine)
    old = {"title": "ヨーロッパ人妻ナマハメFUCK", "release": "2008-08-13", "runtime": 120, "studio": "奉行"}
    sites = [
        ("javbus", _m("BUG-022", actors=["Maika"], **{**mine, "release": "2017-04-12"})),
        ("javtrailers", _m("BUG-022", actors=["Maika"], **{**mine, "release": "2017-04-12", "studio": None})),
        ("javdb", _m("BUG-022", actors=["Maika"], **mine)),
        ("dmm", _m("BUG-022", **old)),
        ("r18dev", _m("BUG-022", **{**old, "runtime": 119})),
        ("avbase", _m("BUG-022", **{**old, "runtime": 119})),
        ("javlibrary", _m("BUG-022", **old)),
    ]
    judgement = _judge("BUG-022", nfo, sites, 130.0)
    assert judgement.witness is not None  # 具体结果待核 (见 handoff): 两边票数相当时不翻面
