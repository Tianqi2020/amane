"""商品键: 配信 cid 的数字段超过 5 位时前面的数字并进前缀."""

import pytest

from amane.lineage.product import product_key_of_snapshot, product_key_of_url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://video.dmm.co.jp/av/content/?id=t2800595", "0:t28595:"),
        ("https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=t2800595/", "0:t28595:"),
        ("https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=s2m00012/", None),
        ("https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=ssis00497/", "0:ssis497:"),
        ("https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1moon003/", "1:moon3:"),
        ("https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=1sgki00010c/", "1:sgki10:c"),
        # 通販 cid 把前缀里的数字写进编号: 与配信是同一个商品键
        ("https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=t28595/", "0:t28595:"),
        ("https://example.com/?id=t2800595", None),
    ],
)
def test_product_key_of_url(url: str, expected: str | None) -> None:
    assert product_key_of_url(url) == expected


def test_digital_and_retail_cid_share_one_key() -> None:
    digital = product_key_of_url("https://video.dmm.co.jp/av/content/?id=t2800595")
    retail = product_key_of_url("https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=t28595/")
    assert digital is not None and digital == retail


@pytest.mark.parametrize(
    ("number", "digital_cid", "retail_cid", "key"),
    [
        ("T28-005", "t2800005", "t28005", "0:t285:"),
        ("KIN8-0123", "kin800123", "kin80123", "0:kin8123:"),
        ("T28-595", "t2800595", "t28595", "0:t28595:"),
        ("SSIS-005", "ssis00005", "ssis005", "0:ssis5:"),
    ],
)
def test_snapshot_key_splits_by_the_films_own_prefix(number: str, digital_cid: str, retail_cid: str, key: str) -> None:
    """编号小于 100 时通販 cid 的前缀与编号靠番号前缀切分, 与配信同键."""
    digital = product_key_of_snapshot(
        {"number": number, "source_urls": {"dmm": f"https://video.dmm.co.jp/av/content/?id={digital_cid}"}}
    )
    retail = product_key_of_snapshot(
        {"number": number, "source_urls": {"dmm": f"https://www.dmm.co.jp/mono/dvd/-/detail/=/cid={retail_cid}/"}}
    )
    assert digital == retail == key
