"""同号撞片的选边 (``aggregate.product_pick``): 旧 NFO 与网上是商品层面不同的两部片时, 按文件的独立证据选一边, 不按站点数投票.

取值取自开发库快照 (BUG-023 / BUG-004 / SKSK-001 / SKSK-003 库里错、旧 NFO 对; NIN-004 / TEN-019 库里对、旧 NFO 错).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from amane.aggregate.identity import (
    FileWitness,
    WitnessDecision,
    build_views,
    judge_sites,
    witness_view,
)
from amane.aggregate.product_pick import PickSettings, ProductClues, folder_names, pick_product
from amane.crawlers.models import FileDuration, FilmActor, MediaMetadata
from amane.handlers.file_witness import pick_settings_of
from amane.handlers.preferred_content_id import pin_counter_evidence

DMM_BUG023 = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=bug023/"
NFO_BUG023 = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=h_918bug023/"


def _m(number: str, **kw: object) -> MediaMetadata:
    return MediaMetadata(number=number, **kw)  # type: ignore[arg-type]


def _bug023_sites() -> list[tuple[str, MediaMetadata]]:
    """2008 年奉行 (BRAVO) 的合集 120 分: dmm / r18dev / javlibrary / wayback_dmm 都是它; javdb 是 2018 年バミューダ 131 分."""
    old = {"title": "SHEMALES FUCK×4", "release": "2008-08-13", "runtime": 120}
    return [
        ("dmm", _m("BUG-023", **old, studio="奉行", source_url=DMM_BUG023)),
        ("r18dev:jp", _m("BUG-023", **old, studio="奉行", external_id="bug023")),
        ("javlibrary", _m("BUG-023", **old, studio="BRAVO")),
        ("javbus", _m("BUG-023", **{**old, "runtime": 115}, studio="BRAVO")),
        (
            "javdb",
            _m(
                "BUG-023",
                title="金粉令嬢 光輝美少女的變態交尾 日向澪",
                release="2018-12-21",
                runtime=131,
                studio="バミューダ",
                actors=[FilmActor(name="ひなた澪")],
            ),
        ),
    ]


def _bug023_nfo() -> MediaMetadata:
    return _m(
        "BUG-023",
        title="金粉令嬢 輝く美少女の変態交尾 ひなた澪",
        release="2018-12-21",
        runtime=130,
        studio="バミューダ",
        actors=[FilmActor(name="ひなた澪")],
        source_url=NFO_BUG023,
        series="(自定义)○粉奴隷",
    )


def _judge(
    sites: list[tuple[str, MediaMetadata]],
    nfo: MediaMetadata,
    file_minutes: float,
    path: str,
    settings: PickSettings | None = None,
):
    clues = ProductClues(
        folders=folder_names(path, nfo.number), nfo_cid=nfo.source_url, settings=settings or PickSettings()
    )
    witness = FileWitness(
        view=witness_view(nfo), file_duration=FileDuration(file_minutes * 60, 10.0, 5.0), nfo=nfo, clues=clues
    )
    views = build_views(sites)
    return judge_sites(views, "dmm", witness), witness


def test_bug023_file_points_at_the_nfo_film_so_the_other_films_sites_are_excluded() -> None:
    """库里 (dmm 钉的 cid=bug023) 是 2008 年那部, 文件 130 分、旧 NFO 与 javdb 都是 2018 年那部: 选旧 NFO 一边, 对立站全部排除."""
    j, _ = _judge(
        _bug023_sites(), _bug023_nfo(), 130.2, r"\\nas\Emby\121_2DAV DMM系列作品\(自定义)○粉奴隷\BUG-023\BUG-023.mp4"
    )
    assert j.witness is not None
    assert j.witness.decision is WitnessDecision.FILE
    assert not j.witness.nfo_foreign
    assert {"dmm", "r18dev:jp", "javbus"} <= set(j.excluded)
    assert "javdb" in j.main  # 与旧 NFO 同片的站成了主群, 商品级字段只从它取
    assert "runtime" in j.witness.note


def test_bug023_without_file_evidence_does_not_pick_by_site_count() -> None:
    """文件片长不明 (没读到) 时没有独立证据: 不选边, 照原有规则 (不再把镜像站的票当证据)."""
    sites, nfo = _bug023_sites(), _bug023_nfo()
    clues = ProductClues(folders=())
    witness = FileWitness(view=witness_view(nfo), file_duration=None, nfo=nfo, clues=clues)
    j = judge_sites(build_views(sites), "dmm", witness)
    assert j.witness is not None
    assert j.witness.decision is not WitnessDecision.FILE


def test_sksk001_folder_and_runtime_beat_the_mirror_sites() -> None:
    """SKSK-001: dmm / r18dev / javbus 都是 AVS collector's 104 分 (同一个镜像), 文件 127 分、目录 SUKESUKE#、旧 NFO 是 SUKESUKE 127 分."""
    site = {
        "title": "スケ透け挑発物語 第一話 川上ゆう",
        "release": "2013-08-25",
        "runtime": 104,
        "studio": "AVS collector’s",
    }
    sites = [
        ("dmm", _m("SKSK-001", **site)),
        ("r18dev:jp", _m("SKSK-001", **site)),
        ("javbus", _m("SKSK-001", **{**site, "release": "2013-08-24"})),
    ]
    nfo = _m(
        "SKSK-001",
        title="有村のぞみ×SUKESUKE＃001",
        release="2019-05-03",
        runtime=127,
        studio="SUKESUKE",
        source_url="https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=118sksk001",
    )
    j, _ = _judge(sites, nfo, 126.6, r"\\nas\Emby\121_2DAV DMM系列作品\SUKESUKE#\SKSK-001\SKSK-001.mp4")
    assert j.witness is not None and j.witness.decision is WitnessDecision.FILE
    assert set(j.excluded) == {"dmm", "r18dev:jp", "javbus"}


def test_nin004_library_is_right_and_the_nfo_is_another_film() -> None:
    """NIN-004: 文件夹「ロリ人形」与库里 (dmm) 一致, 旧 NFO 是 ファーストショット 的另一部: 选网上一边, 旧 NFO 不供任何字段."""
    site = {
        "title": "ロリ専科 ロリ人形 手足が長く美しい土手の盛り上がった無毛ワレメ中出し人形 矢部ひまり",
        "release": "2013-04-26",
        "runtime": 118,
        "studio": "グレイズ",
    }
    sites = [
        ("dmm", _m("NIN-004", **site)),
        ("r18dev:jp", _m("NIN-004", **{**site, "release": "2013-05-03"})),
        ("javbus", _m("NIN-004", **site)),
    ]
    nfo = _m(
        "NIN-004",
        title="保守的な妻を内緒でセクシーDVDモデルに 美脚ストッキングモデル編＋水着モデル編",
        release="2013-05-03",
        runtime=119,
        studio="ファーストショット",
        source_url="https://www.javlibrary.com/ja/?v=javlipqjye",
    )
    j, _ = _judge(sites, nfo, 118.5, r"\\nas\Emby\121_2DAV DMM系列作品\ロリ人形\NIN-004\NIN-004.mp4")
    assert j.witness is not None
    assert j.witness.decision is WitnessDecision.DISCREDITED
    assert j.witness.nfo_foreign
    assert not j.excluded  # 网上这几站都是对的, 一个也不排除


def test_a_matching_nfo_is_never_foreign() -> None:
    """旧 NFO 与网上是同一部 (只是日期差一天): 没有撞片, 不选边也不标 foreign."""
    site = {"title": "ロリ専科 ロリ人形 矢部ひまり", "release": "2013-04-26", "runtime": 118, "studio": "グレイズ"}
    nfo = _m("NIN-004", title="ロリ専科 ロリ人形 矢部ひまり", release="2013-04-27", runtime=118, studio="グレイズ")
    j, _ = _judge([("dmm", _m("NIN-004", **site))], nfo, 118.0, r"\\nas\ロリ人形\NIN-004\NIN-004.mp4")
    assert j.witness is not None and not j.witness.nfo_foreign
    assert j.witness.decision is WitnessDecision.NONE


def test_contradicting_evidence_is_undecided() -> None:
    """片长指向旧 NFO、目录名指向网上: 互相矛盾, 不选边 (交给原有规则, 定不下的进冲突审核)."""
    pick = pick_product(
        file_minutes=130,
        nfo_runtime=130,
        nfo_text=["完全无关的标题", "片商甲"],
        site_runtimes=[120],
        site_text=["系列甲 某某", "片商乙"],
        support_groups=0,
        opposing_groups=1,
        clues=ProductClues(folders=("系列甲",)),
    )
    assert pick.side == "undecided"
    assert {v.side for v in pick.votes} == {"nfo", "site"}


def test_folder_names_skip_the_number_folder_and_decorations() -> None:
    assert folder_names(r"\\nas\Emby\121_2DAV DMM系列作品\(自定义)○粉奴隷\BUG-023\BUG-023.mp4", "BUG-023") == (
        "(自定义)○粉奴隷",
    )
    assert folder_names("/lib/ABC-123/ABC-123.mp4", "ABC-123", levels=2) == ("lib",)


def test_settings_change_the_pick() -> None:
    """阈值可配置: 片长领先幅度、最少证据数、目录名吻合比例各自改了结果就变."""
    kwargs = {
        "file_minutes": 130.0,
        "nfo_runtime": 130,
        "nfo_text": ["粉奴隷妻 小早川怜子", "バミューダ"],
        "site_runtimes": [120],
        "site_text": ["麗しの金髪女教師", "奉行"],
        "support_groups": 0,
        "opposing_groups": 1,
    }
    clues = ProductClues(folders=("粉奴隷",), settings=PickSettings())
    assert pick_product(**kwargs, clues=clues).side == "nfo"  # 片长领先 10 分 + 目录名吻合
    wide = PickSettings(runtime_margin_minutes=15)
    assert pick_product(**kwargs, clues=ProductClues(folders=("粉奴隷",), settings=wide)).side == "undecided"
    assert (
        pick_product(**kwargs, clues=ProductClues(folders=("粉奴隷",), settings=PickSettings(min_votes=3))).side
        == "undecided"
    )
    strict = PickSettings(folder_min_ratio=1.0)
    half = {**kwargs, "nfo_text": ["粉奴 其他"]}
    assert (
        pick_product(**half, clues=ProductClues(folders=("粉奴隷",), settings=PickSettings(min_votes=1))).side == "nfo"
    )
    assert pick_product(**half, clues=ProductClues(folders=("粉奴隷",), settings=strict)).votes[0].kind == "runtime"


def test_pick_settings_come_from_the_scraping_config() -> None:
    scraping = SimpleNamespace(
        product_pick_runtime_margin_minutes=9.0, product_pick_min_votes=3, product_pick_folder_min_ratio=0.8
    )
    assert pick_settings_of(scraping) == PickSettings(runtime_margin_minutes=9.0, min_votes=3, folder_min_ratio=0.8)


def test_pinned_cid_is_reviewed_against_the_file_evidence() -> None:
    """BUG-023: 库里钉的是 dmm 的 cid=bug023 (多源一致), 文件 / 旧 NFO / javdb 指向 h_918bug023: 反证复核给出旧 NFO 那部的 cid."""
    nfo = _bug023_nfo()
    raw = {key: meta.model_dump() for key, meta in _bug023_sites()}
    clues = ProductClues(folders=("(自定义)○粉奴隷",), nfo_cid=nfo.source_url)
    witness = FileWitness(
        view=witness_view(nfo), file_duration=FileDuration(130.2 * 60, 10.0, 5.0), nfo=nfo, clues=clues
    )
    found = pin_counter_evidence(witness, raw)
    assert found is not None
    decision, cid = found
    assert decision is WitnessDecision.FILE
    assert cid == "h_918bug023"
    # 没有旧 NFO 的片没有反证, 照常用钉住的 cid
    assert pin_counter_evidence(FileWitness(view=None, file_duration=witness.file_duration), raw) is None


@pytest.mark.parametrize("minutes", [120.0, 119.0])
def test_a_file_that_fits_the_pinned_film_has_no_counter_evidence(minutes: float) -> None:
    """文件 120 分 (与钉的 2008 年那部吻合) 而旧 NFO 130 分: 片长指向网上, 没有反证不换 cid."""
    nfo = _bug023_nfo()
    raw = {key: meta.model_dump() for key, meta in _bug023_sites()}
    witness = FileWitness(
        view=witness_view(nfo),
        file_duration=FileDuration(minutes * 60, 10.0, 5.0),
        nfo=nfo,
        clues=ProductClues(folders=()),
    )
    found = pin_counter_evidence(witness, raw)
    assert found is None or found[0] is not WitnessDecision.FILE
