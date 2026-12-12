"""商品键: 配信 cid 的数字段超过 5 位时前面的数字并进前缀."""

import pytest

from amane.lineage.product import product_key_of_url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://video.dmm.co.jp/av/content/?id=t2800595", "0:t28:595:"),
        ("https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=t2800595/", "0:t28:595:"),
        ("https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=s2m00012/", None),
        ("https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=ssis00497/", "0:ssis:497:"),
        ("https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1moon003/", "1:moon:3:"),
        ("https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=1sgki00010c/", "1:sgki:10:c"),
        ("https://example.com/?id=t2800595", None),
    ],
)
def test_product_key_of_url(url: str, expected: str | None) -> None:
    assert product_key_of_url(url) == expected
