"""番号 → (cid 前缀, 数字) 的拆分: 前缀本身带数字的番号不能被截断."""

import pytest

from amane.crawlers.r18dev.repository import content_id_candidates
from amane.crawlers.sites.dmm import DmmCrawler
from amane.crawlers.work_number import split_cid_number


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        ("T28-595", ("t28", "595")),
        ("t28-595", ("t28", "595")),
        ("T28_567", ("t28", "567")),
        ("T28 569", ("t28", "569")),
        ("1SDDE-123", ("sdde", "123")),
        ("200GANA-2345", ("gana", "2345")),
        ("H_1324ABC-001", ("h_1324abc", "001")),
        ("SSIS-0834", ("ssis", "0834")),
        ("MIDE824", ("mide", "824")),
        ("SSIS-001-C", ("ssis", "001")),
        ("10Musume-010120_01", ("musume", "010120")),
        ("", None),
        ("12345", None),
        ("ABC", None),
    ],
)
def test_split_cid_number(number: str, expected: tuple[str, str] | None) -> None:
    assert split_cid_number(number) == expected


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        ("T28-595", frozenset({"t2800595", "t28595"})),
        ("T28-567", frozenset({"t2800567", "t28567"})),
        ("MIDE-824", frozenset({"mide00824", "mide824"})),
        ("1SDDE-123", frozenset({"sdde00123", "sdde123"})),
    ],
)
def test_dmm_exact_ids_keep_digit_prefix(number: str, expected: frozenset[str]) -> None:
    assert DmmCrawler._exact_ids(number) == expected


def test_dmm_archive_urls_keep_digit_prefix() -> None:
    assert DmmCrawler.archive_urls("T28-595") == [
        "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=t2800595/",
        "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=t28595/",
    ]


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        ("T28-595", ["t2800595", "t28595"]),
        ("MIDV-123", ["midv00123", "midv123"]),
        ("1SDDE-123", ["sdde00123", "sdde123"]),
    ],
)
def test_r18dev_candidates_keep_digit_prefix(number: str, expected: list[str]) -> None:
    assert content_id_candidates(number) == expected
