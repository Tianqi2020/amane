"""DMM 搜不到时按图床规则直取 DVD 封面: cid 的依据、版次、探测."""

import pytest

from amane.media.dmm_dvd_cover import (
    BASIS_MAKER,
    BASIS_PRODUCT,
    dvd_cid_candidates,
    film_edition_suffix,
    find_dvd_cover,
    has_edition_cover,
    maker_cids,
    names_edition_product,
    plan_dvd_cover,
    probe_editions,
    product_cids,
)

SPECIAL_RAW = {
    "r18dev:jp": {
        "edition": {"kind": "special", "product_id": "1sdde00733v", "dvd_id": "SDDE-733-V", "runtime": 164},
        "edition_candidates": [
            {"kind": "special", "product_id": "1sdde733v", "dvd_id": "SDDE-733-V", "basis": "mirror_sibling"}
        ],
    },
    "javbus": {"edition": None},
}
AWS = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/{cid}/{cid}pl.jpg"


def _alive(existing: set[str]):
    async def alive(url: str) -> bool:
        return any(url == AWS.format(cid=cid) for cid in existing)

    return alive


def test_edition_suffix_comes_from_the_sources_own_edition() -> None:
    assert film_edition_suffix("SDDE-733", SPECIAL_RAW) == "v"
    assert film_edition_suffix("SDDE-733", {"javbus": {"edition": None}}) is None
    assert film_edition_suffix("SDDE-733", None) is None


def test_product_cids_are_the_same_number_only() -> None:
    cids = product_cids("SDDE-733", SPECIAL_RAW, {"r18dev:jp": "1sdde00733v", "javdb": "https://javdb.com/v/Ebb419"})
    assert cids == ["1sdde00733v", "1sdde733v"]
    assert product_cids("SDDE-732", SPECIAL_RAW) == []


def test_dvd_cid_candidates_from_product_cid_pad_to_dvd_width_with_edition() -> None:
    choices = dvd_cid_candidates("SDDE-733", "v", ["1sdde00733v"], [])
    assert [c.cid for c in choices] == ["1sdde733v", "1sdde00733v"]
    assert all(c.basis == BASIS_PRODUCT and c.evidence == "1sdde00733v" for c in choices)
    assert next(c.cid for c in dvd_cid_candidates("SDDE-733", "", ["1sdde00733v"], [])) == "1sdde733"


def test_dvd_cid_candidates_from_maker_use_store_and_width_of_other_films() -> None:
    choices = dvd_cid_candidates("SDDE-733", "", [], ["1sdde732", "1sdde700", "49sdde100"])
    assert choices[0].cid == "1sdde733" and choices[0].basis == BASIS_MAKER and choices[0].evidence == "1sdde732"
    assert [c.cid for c in choices] == ["1sdde733", "49sdde733"]


def test_no_evidence_means_no_guess() -> None:
    assert dvd_cid_candidates("SDDE-733", "", [], []) == []


def test_maker_cids_keep_same_prefix_other_films_only() -> None:
    urls = [AWS.format(cid="1sdde732"), AWS.format(cid="1sdde733"), AWS.format(cid="1ssis001"), "https://x/y.jpg"]
    assert maker_cids("SDDE-733", urls) == ["1sdde732"]


@pytest.mark.asyncio
async def test_find_dvd_cover_picks_the_edition_and_probes_existence() -> None:
    alive = _alive({"1sdde733", "1sdde733v"})
    special = await find_dvd_cover("SDDE-733", "v", ["1sdde00733v"], [], alive)
    assert special is not None and special.cid == "1sdde733v" and special.url == AWS.format(cid="1sdde733v")
    standard = await find_dvd_cover("SDDE-733", "", ["1sdde00733v"], [], alive)
    assert standard is not None and standard.cid == "1sdde733"
    assert await find_dvd_cover("SDDE-733", "v", ["1sdde00733v"], [], _alive(set())) is None


@pytest.mark.asyncio
async def test_probe_editions_reports_both() -> None:
    found = await probe_editions("SDDE-733", ["1sdde00733v"], [], _alive({"1sdde733"}))
    assert found["v"] is None and found[""] is not None and found[""].cid == "1sdde733"


@pytest.mark.asyncio
async def test_plan_skips_when_dmm_cover_of_that_edition_is_already_there() -> None:
    alive = _alive({"1sdde733v"})
    have = [AWS.format(cid="1sdde733v")]
    assert await plan_dvd_cover("SDDE-733", SPECIAL_RAW, {}, have, [], alive) is None
    other_edition = [AWS.format(cid="1sdde733")]  # 普通版的图不算这个版次已有
    cover = await plan_dvd_cover("SDDE-733", SPECIAL_RAW, {}, other_edition, [], alive)
    assert cover is not None and cover.cid == "1sdde733v"
    assert await plan_dvd_cover("SDDE-733", None, {}, ["https://www.javbus.com/x.jpg"], [], alive) is None  # 无依据


def test_edition_helpers() -> None:
    assert has_edition_cover("SDDE-733", "", [AWS.format(cid="1sdde733")])
    assert not has_edition_cover("SDDE-733", "", [AWS.format(cid="1sdde733v")])
    assert names_edition_product(AWS.format(cid="1sdde733v"), "SDDE-733", "v")
    assert not names_edition_product(AWS.format(cid="1sdde733v"), "SDDE-733", "")
    assert not names_edition_product(AWS.format(cid="1sdde733v"), "SDDE-733", None)
