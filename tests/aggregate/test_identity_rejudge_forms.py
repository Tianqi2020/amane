"""TEN-019 的真实形态 (取自开发库 2026-12-17 的快照): 旧 NFO 与 javbus 是另一部、文件片长只对上 dmm / r18dev 那部时, 结果取网上, 旧 NFO 不进证据 (A1)."""

from amane.aggregate.identity import (
    FileWitness,
    build_views,
    judge_sites,
)
from amane.crawlers.models import FileDuration, MediaMetadata


def _m(number: str, **kw: object) -> MediaMetadata:
    return MediaMetadata(number=number, **kw)  # type: ignore[arg-type]


def _fd(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


def _judge(number: str, nfo: MediaMetadata, sites: list[tuple[str, MediaMetadata]], minutes: float):
    views = build_views(sites)
    witness = FileWitness(file_duration=_fd(minutes))  # (A1) 旧 NFO 不进证据, nfo 参数只留着对应原始形态
    return judge_sites(views, witness=witness)


def test_ten019_javbus_of_another_film_does_not_get_into_the_main_group() -> None:
    """TEN-019: 旧 NFO 与 javbus 都是另一部 (2011 年 GMEE 230 分), dmm / r18dev 2019 年 85 分的才与文件 (85 分) 吻合: 旧 NFO 失信,
    javbus 那部不进主群 (不供简介 / 标签 / 图片)."""
    mine = {
        "title": "「緊縛飼育～危険な毒花～1」 C/W 縄縛幻想 かなで自由",
        "release": "2019-04-01",
        "runtime": 85,
        "studio": "ヴァンアソシエイツ",
    }
    other = {
        "title": "10周年プレミアム作品 四組の近親相姦ドラマ集 母の道を踏み外した五十路",
        "release": "2011-08-20",
        "runtime": 230,
        "studio": "グローバルメディアエンタテインメント",
        "actors": ["矢代美智代"],
    }
    nfo = _m("TEN-019", **other)
    sites = [
        ("dmm", _m("TEN-019", actors=["かなで自由"], **mine)),
        ("r18dev", _m("TEN-019", actors=["かなで自由"], **mine)),
        ("javbus", _m("TEN-019", **other)),
    ]
    judgement = _judge("TEN-019", nfo, sites, 85.0)
    assert "dmm" in judgement.main and "javbus" not in judgement.main
