"""番号 → (cid 前缀, 数字) 的拆分: 前缀本身带数字的番号不能被截断."""

import pytest

from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.r18dev.repository import content_id_candidates
from amane.crawlers.sites.dmm import DmmCrawler
from amane.crawlers.work_number import split_cid_number, split_digital_cid
from tests.crawlers.test_dmm import _DIGITAL_URL, _dmm_client


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        ("T28-595", ("t28", "595")),
        ("t28-595", ("t28", "595")),
        ("T28_567", ("t28", "567")),
        ("T28 569", ("t28", "569")),
        ("1SDDE-123", ("sdde", "123")),
        ("200GANA-2345", ("gana", "2345")),
        ("H_1324ABC-001", ("abc", "001")),
        ("SSIS-0834", ("ssis", "0834")),
        ("MIDE824", ("mide", "824")),
        ("SSIS-001-C", ("ssis", "001")),
        ("10Musume-010120_01", ("musume", "010120")),
        ("h_1234abc00123", ("abc", "00123")),
        ("h_1234ABC-123", ("abc", "123")),
        ("XXX-AV-12345", ("av", "12345")),
        ("S-CUTE-123", ("cute", "123")),
        ("FC2-PPV-123456", None),
        ("fc2-123456", None),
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


@pytest.mark.parametrize(
    ("cid", "expected"),
    [
        ("t2800595", ("t28", "00595")),
        ("ssis00497", ("ssis", "00497")),
        ("13dsvr01968", ("13dsvr", "01968")),
        ("kin801234", ("kin8", "01234")),
        ("s2m00012", ("s2m", "00012")),
        ("sora00652a", ("sora", "00652")),
        ("abc", None),
        ("", None),
    ],
)
def test_split_digital_cid(cid: str, expected: tuple[str, str] | None) -> None:
    assert split_digital_cid(cid) == expected


@pytest.mark.parametrize(
    ("cid", "number"),
    [
        ("t2800595", "T28-595"),
        ("s2m00012", "S2M-12"),
        ("kin801234", "KIN8-1234"),
        ("ssis00497", "SSIS-497"),
        ("13dsvr01968", "13DSVR-1968"),
    ],
)
def test_digital_cid_to_number(cid: str, number: str) -> None:
    assert DmmCrawler._cid_to_number(cid, retail=False) == number


@pytest.mark.parametrize(
    ("scraped", "asked", "expected"),
    [
        ("T-2800595", "T28-595", "T28-595"),
        ("T-28595", "T28-595", "T28-595"),
        ("SSIS-497", "SSIS-497", "SSIS-497"),
        ("SSIS-497", "ssis-0497", "SSIS-497"),
        # 编号小于 100: 不去前导零比对
        ("T-28005", "T28-005", "T28-005"),
        ("KIN-80123", "KIN8-0123", "KIN8-0123"),
        ("SSIS-005", "SSIS-005", "SSIS-005"),
        ("T-28006", "T28-005", "T-28006"),
        # 形态对不上的差异原样保留
        ("SSNI-999", "SSIS-100", "SSNI-999"),
        ("T-12345", "T28-595", "T-12345"),
    ],
)
def test_dmm_number_aligned_to_search_number(scraped: str, asked: str, expected: str) -> None:
    got = DmmCrawler._align_number(MediaMetadata(number=scraped), asked)
    assert got is not None and got.number == expected
    assert DmmCrawler._align_number(None, asked) is None


@pytest.mark.asyncio
async def test_fetch_applies_number_alignment(monkeypatch: pytest.MonkeyPatch) -> None:
    """``fetch`` 出结果前经 ``_align_number``, 传入检索时的番号."""
    seen: list[str] = []

    def fake(result: MediaMetadata | None, number: str) -> MediaMetadata | None:
        seen.append(number)
        return result and result.model_copy(update={"number": "ALIGNED-1"})

    monkeypatch.setattr(DmmCrawler, "_align_number", staticmethod(fake))
    meta = await DmmCrawler(_dmm_client((_DIGITAL_URL,), mono_html="")).fetch(SearchQuery("START-331"))
    assert meta is not None and meta.number == "ALIGNED-1" and seen == ["START-331"]
