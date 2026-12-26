"""r18dev 爬虫单元测试.

测试图片 URL 补全, gallery 生成, 番号候选变体等纯函数逻辑.
因 r18dev 是无 HTTP 的 SQL 爬虫, 不使用 TOML 数据驱动, 直接测试映射层.
"""

from datetime import date

import pytest

from amane.crawlers.editions import CidParts, is_edition_of, parse_cid
from amane.crawlers.r18dev.mapper import _generate_gallery, to_metadata
from amane.crawlers.r18dev.models import R18Video, R18VideoDetail
from amane.crawlers.r18dev.repository import (
    content_id_candidates,
    pick_rows,
)

# --- 封面与海报 ---


class TestJacketUrls:
    def test_full_becomes_thumb_and_thumb_becomes_poster(self):
        """jacket_full 作封面, jacket_thumb 作海报, 两者都补高清候选."""
        video = R18Video(
            content_id="ssis00497",
            jacket_full_url="digital/video/ssis00497/ssis00497pl",
            jacket_thumb_url="digital/video/ssis00497/ssis00497ps",
        )
        meta = to_metadata(R18VideoDetail(video=video), "SSIS-497")
        assert meta.thumb_urls == [
            "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/ssis00497/ssis00497pl.jpg",
            "https://pics.dmm.co.jp/digital/video/ssis00497/ssis00497pl.jpg",
        ]
        assert meta.poster_urls == [
            "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/ssis00497/ssis00497ps.jpg",
        ]

    def test_missing_full_falls_back_to_thumb(self):
        """jacket_full 为空时封面与海报都取 jacket_thumb."""
        video = R18Video(content_id="n_617db0242", jacket_thumb_url="mono/movie/japanese/n_617db0242/n_617db0242pl")
        meta = to_metadata(R18VideoDetail(video=video), "N-617DB0242")
        expected = [
            "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/n_617db0242/n_617db0242pl.jpg",
            "https://pics.dmm.co.jp/mono/movie/japanese/n_617db0242/n_617db0242pl.jpg",
        ]
        assert meta.thumb_urls == expected
        assert meta.poster_urls == expected

    def test_missing_both_gives_empty_lists(self):
        """两列都为空时不给候选, 不产生空串地址."""
        meta = to_metadata(R18VideoDetail(video=R18Video(content_id="ssis00497")), "SSIS-497")
        assert meta.thumb_urls == []
        assert meta.poster_urls == []


# --- _generate_gallery ---


class TestGenerateGallery:
    def test_sequential_with_fallback(self):
        """正常顺序 first=-1 last=-3 → 3 张, 标准 CDN 单 URL (无 AWS)."""
        urls = _generate_gallery("digital/video/ssis00497/ssis00497jp-1", "digital/video/ssis00497/ssis00497jp-3")
        assert len(urls) == 3
        assert urls[0] == "https://pics.dmm.co.jp/digital/video/ssis00497/ssis00497jp-1.jpg"
        assert urls[2] == "https://pics.dmm.co.jp/digital/video/ssis00497/ssis00497jp-3.jpg"

    def test_single_image(self):
        """first=-1 last=-1 → 1 张标准 CDN URL."""
        urls = _generate_gallery("digital/video/abf00355/abf00355jp-1", "digital/video/abf00355/abf00355jp-1")
        assert len(urls) == 1
        assert urls[0] == "https://pics.dmm.co.jp/digital/video/abf00355/abf00355jp-1.jpg"

    def test_zero_last_fallback(self):
        """last=-0 (异常标记) → 仅保留 first, 标准 CDN."""
        urls = _generate_gallery("digital/video/41dmc00001/41dmc00001-1", "digital/video/41dmc00001/41dmc00001-0")
        assert len(urls) == 1
        assert urls[0] == "https://pics.dmm.co.jp/digital/video/41dmc00001/41dmc00001-1.jpg"

    def test_first_none_returns_empty(self):
        assert _generate_gallery(None, "anything") == []

    def test_last_none_fallback_to_first_only(self):
        urls = _generate_gallery("digital/video/test/testjp-1", None)
        assert len(urls) == 1
        assert urls[0] == "https://pics.dmm.co.jp/digital/video/test/testjp-1.jpg"

    def test_unparseable_first_fallback(self):
        """编号不可解析时返回单个标准 CDN URL."""
        urls = _generate_gallery("digital/video/test/testpl", "digital/video/test/testpl")
        assert len(urls) == 1
        assert urls[0] == "https://pics.dmm.co.jp/digital/video/test/testpl.jpg"

    def test_mono_gallery_single_url_per_image(self):
        """mono 路径使用标准 CDN, 无 AWS 候选."""
        urls = _generate_gallery("mono/movie/test/test-1", "mono/movie/test/test-3")
        assert len(urls) == 3
        assert urls == [
            "https://pics.dmm.co.jp/mono/movie/test/test-1.jpg",
            "https://pics.dmm.co.jp/mono/movie/test/test-2.jpg",
            "https://pics.dmm.co.jp/mono/movie/test/test-3.jpg",
        ]


# --- content_id_candidates ---


class TestContentIdCandidates:
    def test_standard_number(self):
        result = content_id_candidates("MIDV-123")
        assert "midv00123" in result
        assert "midv123" in result
        assert len(result) == 2

    def test_zero_padded_number(self):
        result = content_id_candidates("MLDE-013")
        assert "mlde00013" in result
        assert "mlde013" in result
        assert "mlde13" in result
        assert result[0] == "mlde00013"
        assert result[1] == "mlde013"
        assert result[2] == "mlde13"

    def test_two_digit_zero_padded(self):
        result = content_id_candidates("ZSND-01")
        assert "zsnd00001" in result
        assert "zsnd01" in result
        assert "zsnd1" in result

    def test_no_prefix(self):
        assert content_id_candidates("12345") == []

    def test_lowercase_prefix(self):
        result = content_id_candidates("Mide-013")
        assert result[0] == "mide00013"

    def test_no_zero_padding_when_not_needed(self):
        result = content_id_candidates("ABC-456")
        assert len(result) == 2


# --- 配信行与通販行 ---

_DIGITAL = R18Video(
    content_id="ssis00497",
    service_code="digital",
    release_date=date(2022, 8, 19),
    runtime_mins=120,
    jacket_full_url="digital/video/ssis00497/ssis00497pl",
    jacket_thumb_url="digital/video/ssis00497/ssis00497ps",
    gallery_full_first="digital/video/ssis00497/ssis00497jp-1",
    gallery_full_last="digital/video/ssis00497/ssis00497jp-2",
)
_MONO = R18Video(
    content_id="ssis497",
    service_code="mono",
    dvd_id="SSIS-497",
    release_date=date(2022, 8, 23),
    jacket_full_url="mono/movie/adult/ssis497/ssis497pl",
    jacket_thumb_url="mono/movie/adult/ssis497/ssis497ps",
)


class TestPickRows:
    @pytest.mark.parametrize(
        ("rows", "expected"),
        [
            ([], None),
            ([{"content_id": "a", "service_code": "mono"}], ("a", None)),
            ([{"content_id": "a", "service_code": "digital"}], ("a", None)),
            # 配信为主, 通販只补; 与行顺序无关.
            (
                [
                    {"content_id": "m", "service_code": "mono", "maker_id": 1},
                    {"content_id": "d", "service_code": "digital", "maker_id": 1},
                ],
                ("d", "m"),
            ),
            # 同种多行取排在最前 (最早发行) 的一条.
            (
                [
                    {"content_id": "m1", "service_code": "mono", "maker_id": 1},
                    {"content_id": "m2", "service_code": "mono", "maker_id": 1},
                    {"content_id": "d1", "service_code": "digital", "maker_id": 1},
                    {"content_id": "d2", "service_code": "digital", "maker_id": 1},
                ],
                ("d1", "m1"),
            ),
            # 两种都没有 (レンタル / 电子书) 取第一行.
            (
                [{"content_id": "r", "service_code": "rental"}, {"content_id": "e", "service_code": "ebook"}],
                ("r", None),
            ),
        ],
    )
    def test_pick(self, rows: list[dict], expected: tuple[str, str | None] | None):
        picked = pick_rows(rows)
        if expected is None:
            assert picked is None
        else:
            assert picked is not None
            main, mono = picked
            assert (main["content_id"], mono["content_id"] if mono else None) == expected

    def test_reused_dvd_id_pairs_only_the_same_film(self):
        """AAD-004: 同一 dvd_id 被 2004 年动画 (厂商 40002) 与 2009 年作品 (厂商 40025) 复用."""
        rows = [
            {"content_id": "1aad004", "service_code": "mono", "maker_id": 40002, "title_ja": "魔法少女アニメ第一巻"},
            {"content_id": "24aad00004", "service_code": "digital", "maker_id": 40025, "title_ja": "人妻の秘密"},
            {"content_id": "24aad004", "service_code": "mono", "maker_id": 40025, "title_ja": "人妻の秘密 DVD"},
        ]
        picked = pick_rows(rows, ["aad00004", "aad004", "aad4"])
        assert picked is not None
        main, mono = picked
        assert mono is not None
        assert (main["content_id"], mono["content_id"]) == ("24aad00004", "24aad004")

    def test_multiple_digital_rows_prefer_the_one_with_a_mono_partner(self):
        """MOON-026: 2011 年的『華と蛇』配信行 (最早发行, 排在前) 与 2024 年的配信行 + 通販行同号; 取能配上通販行的那条."""
        rows = [
            {"content_id": "414moon00026", "service_code": "digital", "maker_id": 1111, "title_ja": "華と蛇 第一章"},
            {
                "content_id": "1moon00026",
                "service_code": "digital",
                "maker_id": 303643,
                "title_ja": "股割れTバック痴女",
            },
            {"content_id": "1moon026", "service_code": "mono", "maker_id": 303643, "title_ja": "股割れTバック痴女 DVD"},
        ]
        picked = pick_rows(rows, ["moon00026", "moon026", "moon26"])
        assert picked is not None and picked[1] is not None
        assert (picked[0]["content_id"], picked[1]["content_id"]) == ("1moon00026", "1moon026")
        # 没有一条配得上通販行时仍取排序里第一条配信行.
        orphan = pick_rows([rows[0], rows[1]], ["moon00026"])
        assert orphan is not None and (orphan[0]["content_id"], orphan[1]) == ("414moon00026", None)

    def test_exact_digital_row_is_not_replaced_by_prefixed_row_with_partner(self):
        """第一条配信行 content_id 与番号原样相等 (没有通販伙伴) 时, 带前缀且有伙伴的别片不能顶替它."""
        rows = [
            {"content_id": "moon00026", "service_code": "digital", "maker_id": 1, "title_ja": "全然別の作品"},
            {
                "content_id": "1moon00026",
                "service_code": "digital",
                "maker_id": 303643,
                "title_ja": "股割れTバック痴女",
            },
            {"content_id": "1moon026", "service_code": "mono", "maker_id": 303643, "title_ja": "股割れTバック痴女 DVD"},
        ]
        picked = pick_rows(rows, ["moon00026", "moon026", "moon26"])
        assert picked is not None
        assert (picked[0]["content_id"], picked[1]) == ("moon00026", None)

    @pytest.mark.parametrize(
        ("digital", "mono", "paired"),
        [
            ({"maker_id": 1, "title_ja": "あ"}, {"maker_id": 2, "title_ja": "全然違うタイトルです"}, False),
            (
                {"maker_id": None, "title_ja": "人妻の秘密を暴く"},
                {"maker_id": None, "title_ja": "人妻の秘密を暴く 完全版"},
                True,
            ),
            ({"maker_id": None, "title_ja": "ABCDEFGHI"}, {"maker_id": None, "title_ja": "ABCDEFxyz"}, True),
            ({"maker_id": None, "title_ja": None}, {"maker_id": None, "title_ja": None}, False),
        ],
        ids=["different_maker_and_title", "similar_title", "same_prefix", "no_evidence"],
    )
    def test_pairing_evidence(self, digital: dict, mono: dict, paired: bool):
        rows = [
            {"content_id": "d", "service_code": "digital", **digital},
            {"content_id": "m", "service_code": "mono", **mono},
        ]
        picked = pick_rows(rows)
        assert picked is not None and (picked[1] is not None) is paired

    def test_exact_content_id_ranks_before_dvd_id_only(self):
        rows = [
            {"content_id": "x1", "service_code": "digital", "maker_id": 1},
            {"content_id": "aad00004", "service_code": "digital", "maker_id": 1},
        ]
        picked = pick_rows(rows, ["aad00004"])
        assert picked is not None and picked[0]["content_id"] == "aad00004"


class TestReleaseKinds:
    def test_both_rows_merge(self):
        meta = to_metadata(R18VideoDetail(video=_DIGITAL, mono_video=_MONO), "SSIS-497")
        assert (meta.release, meta.release_physical, meta.release_digital) == ("2022-08-23", "2022-08-23", "2022-08-19")
        # 封面通販的排前, 配信的兜底; 其余以配信行为主.
        assert meta.thumb_urls[0] == "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/ssis497/ssis497pl.jpg"
        assert meta.thumb_urls[-1] == "https://pics.dmm.co.jp/digital/video/ssis00497/ssis00497pl.jpg"
        assert meta.poster_urls[0].endswith("mono/movie/ssis497/ssis497ps.jpg")
        assert meta.external_id == "ssis00497"
        assert meta.runtime == 120
        assert len(meta.extrafanart) == 2

    def test_digital_only(self):
        meta = to_metadata(R18VideoDetail(video=_DIGITAL), "SSIS-497")
        assert (meta.release, meta.release_physical, meta.release_digital) == ("2022-08-19", None, "2022-08-19")

    def test_mono_only(self):
        meta = to_metadata(R18VideoDetail(video=_MONO), "SSIS-497")
        assert (meta.release, meta.release_physical, meta.release_digital) == ("2022-08-23", "2022-08-23", None)
        assert meta.thumb_urls[0].endswith("mono/movie/ssis497/ssis497pl.jpg")

    def test_unknown_service_keeps_plain_release(self):
        video = R18Video(content_id="x", service_code="rental", release_date=date(2020, 1, 2))
        meta = to_metadata(R18VideoDetail(video=video), "X-1")
        assert (meta.release, meta.release_physical, meta.release_digital) == ("2020-01-02", None, None)


# --- Q157: 特典版等单独 cid 的版本 (按文件片长选版的测试见 ``test_r18dev_editions.py``) ---


class TestEditions:
    def test_parse_cid(self):
        assert parse_cid("1sdde00733v") == CidParts("1", "sdde", "733", "v")
        assert parse_cid("h_237ambs076tk") == CidParts("h_237", "ambs", "76", "tk")
        assert parse_cid("1sdde733") == CidParts("1", "sdde", "733", "")
        assert parse_cid("118abp313dod") == CidParts("118", "abp", "313", "dod")  # 后缀不限三个字母
        assert parse_cid("???") is None

    def test_is_edition_of_rejects_zero_strip_collisions_and_other_lines(self):
        assert is_edition_of("1sdde00733v", ["1sdde733"])
        assert not is_edition_of("1sdde7033", ["1sdde733"])  # 去 0 撞键, 但数字不同
        assert not is_edition_of("sdde00733", ["1sdde733"])  # 厂牌前导不同


@pytest.mark.parametrize(
    ("mono_date", "paired"),
    [(date(2019, 12, 1), True), (date(2011, 3, 1), False), (None, True)],
)
def test_same_maker_pairs_mono_row_only_within_a_year(mono_date: date | None, paired: bool) -> None:
    """同片商隔几年复用番号: 标题对不上时发行年差超过一年不算同一部, 缺日期不据此否定."""
    digital = {"content_id": "aad00004", "service_code": "digital", "maker_id": 7, "title_ja": "新しい作品のタイトル"}
    mono = {"content_id": "1aad004", "service_code": "mono", "maker_id": 7, "title_ja": "昔の別の物語"}
    picked = pick_rows(
        [{**digital, "release_date": date(2020, 1, 10)}, {**mono, "release_date": mono_date}], ["aad00004"]
    )
    assert picked is not None and (picked[1] is not None) is paired
