"""商品键: 配信 cid 的数字段超过 5 位时前面的数字并进前缀."""

import pytest

from amane.lineage.product import product_key_of_url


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
