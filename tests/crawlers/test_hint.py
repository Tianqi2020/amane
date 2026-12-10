"""同号有兄弟条目时的 hint: 站点结果比对与 r18dev 行挑选."""

import datetime

from amane.crawlers.hint import hint_conflict, hint_matches
from amane.crawlers.models import FilmActor, MediaMetadata, SearchHint
from amane.crawlers.r18dev.repository import pick_rows


def _meta(**kwargs: object) -> MediaMetadata:
    return MediaMetadata.model_validate({"number": "ABC-123", **kwargs})


def test_year_conflict_uses_any_release_date() -> None:
    hint = SearchHint(year=2010)
    assert hint_conflict(_meta(release="2009-12-01"), hint) is not None
    assert hint_conflict(_meta(release="2009-12-01", release_physical="2010-01-10"), hint) is None
    # 站点没给年份不算冲突.
    assert hint_conflict(_meta(title="x"), hint) is None


def test_year_off_by_one_needs_maker_or_actor() -> None:
    """跨年发售差一年: 片商或演员对得上就算同一部; 差两年以上无论如何都不是."""
    hint = SearchHint(year=2010, studio="S1", actors=("三上悠亜",))
    assert hint_conflict(_meta(release="2009-12-20"), hint) is not None
    assert hint_conflict(_meta(release="2009-12-20", studio="S1"), hint) is None
    assert hint_conflict(_meta(release="2011-01-05", actors=["三上悠亜"]), hint) is None
    assert hint_matches(_meta(release="2009-12-20", studio="S1"), hint)
    assert hint_conflict(_meta(release="2008-12-20", studio="S1", actors=["三上悠亜"]), hint) is not None


def test_actor_conflict_only_compares_cjk_names() -> None:
    hint = SearchHint(actors=("三上悠亜", "橋本ありな"))
    assert hint_conflict(_meta(actors=["明日香きらり"]), hint) == "actors disjoint"
    assert hint_conflict(_meta(actors=["三上悠亜 (Yua Mikami)", "someone"]), hint) is None
    # 罗马音名字无从比对.
    assert hint_conflict(_meta(actors=[FilmActor(name="Yua Mikami")]), hint) is None
    assert hint_conflict(_meta(), hint) is None


def test_actor_names_compare_across_script_forms() -> None:
    """繁简字形不同的同一个名字视为同名: 不冲突, 且算演员相符的正向证据."""
    hint = SearchHint(actors=("波多野结衣",))
    assert hint_conflict(_meta(actors=["波多野結衣"]), hint) is None
    assert hint_matches(_meta(actors=["波多野結衣"]), hint)
    assert hint_conflict(_meta(actors=["三上悠亜"]), hint) == "actors disjoint"


def test_romaji_only_actors_are_not_verified() -> None:
    hint = SearchHint(actors=("Yua Mikami",))
    assert hint_conflict(_meta(actors=["Yua Mikami"]), hint) is None
    assert not hint_matches(_meta(actors=["Yua Mikami"]), hint)
    assert not hint_matches(_meta(actors=["三上悠亜"]), hint)


def test_matches_needs_positive_evidence() -> None:
    hint = SearchHint(year=2009, studio="S1")
    assert hint_matches(_meta(release="2009-01-01"), hint)
    assert hint_matches(_meta(studio="s1"), hint)
    assert not hint_matches(_meta(title="x"), hint)
    assert not hint_matches(_meta(release="2011-01-01", studio="S1"), hint)
    assert SearchHint().is_empty and not SearchHint(year=1).is_empty


def _row(cid: str, service: str, year: int, maker: int = 1, title: str = "同じ題名") -> dict:
    return {
        "content_id": cid,
        "service_code": service,
        "dvd_id": "ABC-123",
        "maker_id": maker,
        "title_ja": title,
        "release_date": datetime.date(year, 6, 1),
    }


def test_pick_rows_year_picks_matching_film() -> None:
    old = _row("abc00123", "digital", 2009, maker=1)
    new = _row("1abc00123", "digital", 2015, maker=2, title="全然違う作品")
    rows = [old, new]
    assert pick_rows(rows, ["abc00123"]) == (old, None)
    assert pick_rows(rows, ["abc00123"], 2015) == (new, None)
    # 没有年份相符的行时与不给年份一样.
    assert pick_rows(rows, ["abc00123"], 1999) == (old, None)


def test_pick_rows_year_keeps_mono_partner_across_years() -> None:
    digital = _row("abc00123", "digital", 2009, maker=1)
    mono = _row("abc123", "mono", 2010, maker=1)
    other = _row("1abc00123", "digital", 2015, maker=2, title="全然違う作品")
    assert pick_rows([digital, mono, other], [], 2009) == (digital, mono)
    # 另一部片的主行不会拿到这条通販行 (厂商与标题都不同).
    assert pick_rows([digital, mono, other], [], 2015) == (other, None)
