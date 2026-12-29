"""演员来源页面的作品列表: 番号 / 标题、最早日期、是否列全 (身份核对的证据, 见 ``aggregate/actor_identity.py``)."""

from __future__ import annotations

import json
from pathlib import Path

from amane.crawlers.actor.sites.avbase import build_metadata
from amane.crawlers.actor.sites.javdb import parse_javdb_actor_detail
from amane.crawlers.actor.sites.minnano import parse_minnano_detail
from amane.crawlers.actor.sites.sougouwiki import SougouWork, film_numbers_of, film_window_of

FIXTURES = Path(__file__).parent / "fixtures" / "actor"


def test_avbase_works_become_numbers_and_a_window() -> None:
    talent = {"id": 1, "primary": {"name": "X"}}
    works = [
        {"work_id": "umd-1043", "min_date": "Fri Mar 05 2027 09:00:00 GMT+0900 (Japan Standard Time)"},
        {"work_id": "SAVR-1278", "min_date": "Mon Nov 20 2026 09:00:00 GMT+0900 (Japan Standard Time)"},
        {"work_id": "SAVR-1278", "min_date": "bad"},
        {"nope": 1},
    ]
    meta = build_metadata(talent, url="u", works=works, total=1730)
    assert meta is not None
    assert meta.film_numbers == ["UMD-1043", "SAVR-1278"]
    assert meta.films_oldest == "2026-11-20"
    assert meta.films_complete is False


def test_avbase_complete_when_page_lists_every_work() -> None:
    meta = build_metadata({"primary": {"name": "X"}}, url="u", works=[{"work_id": "A-1"}], total=1)
    assert meta is not None and meta.films_complete is True


def test_avbase_oldest_date_follows_the_kept_works() -> None:
    """超过上限被截断时, 最早日期按留下来的作品算, 不看被丢掉的."""
    works = [
        {
            "work_id": f"AAA-{i:03d}",
            "min_date": f"Fri Mar {i % 28 + 1:02d} 2027 09:00:00 GMT+0900 (Japan Standard Time)",
        }
        for i in range(1100)
    ]
    works.append({"work_id": "OLD-001", "min_date": "Mon Jan 01 2001 09:00:00 GMT+0900 (Japan Standard Time)"})
    meta = build_metadata({"primary": {"name": "X"}}, url="u", works=works, total=1101)
    assert meta is not None
    assert "OLD-001" not in meta.film_numbers and meta.films_oldest == "2027-03-01"
    assert meta.films_complete is False


def test_long_careers_keep_their_old_works() -> None:
    """高产演员的早期作品也要留在作品表里: 库里的片多是几年前的."""
    works = [{"work_id": f"AAA-{i:03d}"} for i in range(600)]
    meta = build_metadata({"primary": {"name": "X"}}, url="u", works=works, total=600)
    assert meta is not None and len(meta.film_numbers) == 600 and meta.films_complete is True
    dated = [SougouWork(date="2020/01/01", number=f"BBB-{i:03d}") for i in range(600)]
    assert len(film_numbers_of(dated)) == 600 and film_window_of(dated)[0] is True


def test_avbase_real_page_sample() -> None:
    """真实页面 (沙月恵奈, 只读取得): 一页 30 部、共 1730 部, 不是列全."""
    page = json.loads((FIXTURES / "avbase_talent.json").read_text(encoding="utf-8"))
    meta = build_metadata(page["talent"], url="u", works=page["works"], total=page["total"])
    assert meta is not None
    assert meta.name and len(meta.film_numbers) == 30 and meta.films_complete is False
    assert meta.films_oldest is not None


def test_avbase_without_works_has_no_list() -> None:
    meta = build_metadata({"primary": {"name": "X"}}, url="u")
    assert meta is not None and meta.film_numbers == [] and meta.films_complete is False


_JAVDB = """
<html><head><link rel="canonical" href="https://javdb.com/actors/zKKN7"></head><body>
<span class="actor-section-name">沙月恵奈</span>
<div class="video-title"><strong>MKMP-782</strong> t1</div><div class="meta">
  2027-01-13
</div>
<div class="video-title"><strong>mizd-579</strong> t2</div><div class="meta">
  2026-10-14
</div>
<nav class="pagination"><a rel="next" class="pagination-next" href="/actors/zKKN7?page=2">next</a></nav>
</body></html>
"""


def test_javdb_page_without_a_recognised_pagination_bar_is_not_complete() -> None:
    html = _JAVDB.replace('<nav class="pagination">', "<nav>").replace("pagination-next", "nxt")
    meta = parse_javdb_actor_detail(html, page_url="https://javdb.com/actors/zKKN7", base_url="https://javdb.com")
    assert meta is not None and meta.films_complete is False


def test_javdb_last_page_is_complete() -> None:
    html = _JAVDB.replace('<a rel="next" class="pagination-next" href="/actors/zKKN7?page=2">next</a>', "")
    meta = parse_javdb_actor_detail(html, page_url="https://javdb.com/actors/zKKN7", base_url="https://javdb.com")
    assert meta is not None and meta.films_complete is True


def test_javdb_real_page_sample() -> None:
    """真实页面 (只读取得): 第一页有「下一頁」, 不是列全."""
    html = (FIXTURES / "javdb_actor.html").read_text(encoding="utf-8")
    meta = parse_javdb_actor_detail(html, page_url="https://javdb.com/actors/zKKN7", base_url="https://javdb.com")
    assert meta is not None
    assert len(meta.film_numbers) >= 20 and meta.films_complete is False and meta.films_oldest


def test_javdb_actor_page_lists_numbers() -> None:
    meta = parse_javdb_actor_detail(_JAVDB, page_url="https://javdb.com/actors/zKKN7", base_url="https://javdb.com")
    assert meta is not None
    assert meta.film_numbers == ["MKMP-782", "MIZD-579"]
    assert meta.films_oldest == "2026-10-14" and meta.films_complete is False


def test_javdb_entries_keep_date_and_title() -> None:
    meta = parse_javdb_actor_detail(_JAVDB, page_url="https://javdb.com/actors/zKKN7", base_url="https://javdb.com")
    assert meta is not None
    assert meta.film_entries == {"MKMP-782": "2027-01-13 t1", "MIZD-579": "2026-10-14 t2"}
    html = (FIXTURES / "javdb_actor.html").read_text(encoding="utf-8")
    real = parse_javdb_actor_detail(html, page_url="https://javdb.com/actors/zKKN7", base_url="https://javdb.com")
    assert real is not None and set(real.film_entries) == set(real.film_numbers)
    day, _, title = real.film_entries["MKMP-782"].partition(" ")
    assert day == "2027-01-13" and title.startswith("全てを受け入れ")


def test_avbase_entries_keep_date_and_title() -> None:
    day = "Fri Mar 05 2027 09:00:00 GMT+0900 (Japan Standard Time)"
    works = [
        {"work_id": "umd-1043", "min_date": day, "title": "【VR】作品のなまえ"},
        {"work_id": "A-1", "min_date": "bad", "title": ""},
        # 页面上同一番号两部完全无关的片: 分不出哪条是本片, 不记
        {"work_id": "B-2", "min_date": day, "title": "温泉旅館でふたりきりの夜"},
        {"work_id": "B-2", "min_date": day, "title": "放課後の図書室で秘密の特訓"},
    ]
    meta = build_metadata({"primary": {"name": "X"}}, url="u", works=works, total=4)
    assert meta is not None and meta.film_numbers == ["UMD-1043", "A-1", "B-2"]
    assert meta.film_entries == {"UMD-1043": "2027-03-05 作品のなまえ"}


_MINNANO = """
<html><head><link rel="canonical" href="https://www.minnano-av.com/actress245138.html"></head><body>
<div class="act-profile"><h2>沙月恵奈 （さつきえな / Satsuki Ena）</h2></div>
<table class="tbllist av"><tr><th>作品タイトル</th></tr>
<tr><td class="t9"><h3 class="ttl"><a href="av1.html">【VR】作品Ａ！！</a></h3></td><td class="t9" align="center">2026/12/07</td><td class="t9" align="center">27歳</td></tr>
<tr><td class="t9"><h3 class="ttl"><a href="av2.html">作品B</a></h3></td><td class="t9" align="center">2026/11/09</td></tr>
</table>
<div class="pagination"><a href="/actress.php?actress_id=245138&amp;page=2">次へ</a></div>
</body></html>
"""


def test_minnano_lists_titles_without_numbers() -> None:
    meta = parse_minnano_detail(
        _MINNANO, page_url="https://www.minnano-av.com/actress245138.html", base_url="https://www.minnano-av.com"
    )
    assert meta is not None
    assert meta.film_numbers == []
    assert meta.film_titles == ["【VR】作品A!!", "作品B"]
    assert meta.films_oldest == "2026-11-09" and meta.films_complete is False


def test_minnano_real_page_sample() -> None:
    """真实页面 (只读取得): 只有标题没有番号, 分页未完."""
    html = (FIXTURES / "minnano_actress.html").read_text(encoding="utf-8")
    meta = parse_minnano_detail(
        html, page_url="https://www.minnano-av.com/actress245138.html", base_url="https://www.minnano-av.com"
    )
    assert meta is not None
    assert meta.film_numbers == [] and len(meta.film_titles) >= 10
    assert meta.films_oldest is not None and meta.films_complete is False


def test_minnano_oldest_date_follows_the_kept_titles() -> None:
    rows = "".join(
        f'<tr><td class="t9"><h3 class="ttl"><a href="a{i}.html">作品{i}</a></h3></td>'
        f'<td class="t9" align="center">2026/01/{i % 28 + 1:02d}</td></tr>'
        for i in range(250)
    )
    rows += '<tr><td class="t9"><h3 class="ttl"><a href="o.html">古い作品</a></h3></td><td class="t9" align="center">2001/01/01</td></tr>'
    html = _MINNANO.replace("</table>", rows + "</table>")
    meta = parse_minnano_detail(
        html, page_url="https://www.minnano-av.com/actress245138.html", base_url="https://www.minnano-av.com"
    )
    assert meta is not None
    assert "古い作品" not in meta.film_titles and meta.films_oldest is not None and meta.films_oldest >= "2026-01-01"
    assert meta.films_complete is False


def test_sougouwiki_window_covers_the_kept_works() -> None:
    works = [SougouWork(date=f"2020/01/{day:02d}", number=f"AAA-{day:03d}") for day in range(1, 11)]
    assert film_window_of(works) == (True, "2020-01-01")
    assert film_numbers_of(works)[0] == "AAA-010"
    many = [SougouWork(date="2000/01/01", number=f"OLD-{i:04d}") for i in range(1050)]
    complete, oldest = film_window_of([*works, *many])
    assert complete is False and oldest == "2000-01-01"
