"""同号撞片的文件线索 (``aggregate.product_pick``): 目录名与阈值设置. (A1) 旧 NFO 与网上的「选边」(``pick_product``) 已删, 文件片长对网上各站的比对见 test_identity_duration."""

from __future__ import annotations

from types import SimpleNamespace

from amane.aggregate.product_pick import PickSettings, folder_names
from amane.crawlers.models import MediaMetadata
from amane.handlers.file_witness import pick_settings_of

DMM_FKA023 = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=fka023/"
NFO_FKA023 = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=h_918fka023/"


def _m(number: str, **kw: object) -> MediaMetadata:
    return MediaMetadata(number=number, **kw)  # type: ignore[arg-type]


def test_folder_names_skip_the_number_folder_and_decorations() -> None:
    assert folder_names(r"\\nas\Emby\121_示例系列\(自定义)○粉奴隷\FKA-023\FKA-023.mp4", "FKA-023") == (
        "(自定义)○粉奴隷",
    )
    assert folder_names("/lib/ABC-123/ABC-123.mp4", "ABC-123", levels=2) == ("lib",)


def test_pick_settings_come_from_the_scraping_config() -> None:
    scraping = SimpleNamespace(
        product_pick_runtime_margin_minutes=9.0, product_pick_min_votes=3, product_pick_folder_min_ratio=0.8
    )
    assert pick_settings_of(scraping) == PickSettings(runtime_margin_minutes=9.0, min_votes=3, folder_min_ratio=0.8)
