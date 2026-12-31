"""G03a-20: 同片商隔几年复用番号、只有系列名开头相同的两部片, 不应认作同一部.

前提: 同一 dvd_id 先后两部 (年差 > 1), 片商相同, 日文标题以同一个系列名开头 (前 6 字相同) 而其余完全不同.
虚构数据; 真实镜像库里出现过没有没核实."""

from __future__ import annotations

from datetime import date

from amane.crawlers.r18dev.repository import _same_film, _same_row_film, pick_rows

OLD = {
    "content_id": "abc00001",
    "service_code": "mono",
    "maker_id": 1,
    "release_date": date(2012, 4, 1),
    "runtime_mins": 120,
    "title_ja": "新人女子社員の放課後研修 北国の温泉旅館で過ごす三日間の記録",
}
NEW = {
    "content_id": "1abc00001",
    "service_code": "digital",
    "maker_id": 1,
    "release_date": date(2024, 9, 1),
    "runtime_mins": 180,
    "title_ja": "新人女子社員の初出張 大都会の高層ビルで任された大型案件",
}


def test_series_prefix_alone_is_not_the_same_film() -> None:
    assert not _same_film(NEW, OLD)
    assert not _same_row_film(NEW, OLD)
    main, partner = pick_rows([NEW, OLD]) or (None, None)
    assert main is NEW and partner is None, f"paired with {partner and partner['release_date']}"
