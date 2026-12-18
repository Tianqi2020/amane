"""DMM 搜不到时按图床规则直取 DVD 封面: cid 的依据、版次、探测."""

import json

import pytest

from amane.media.dmm_dvd_cover import (
    BASIS_MAKER,
    BASIS_PRODUCT,
    Alive,
    DvdCoverMemory,
    Probe,
    dvd_cid_candidates,
    edition_suffixes,
    film_edition_suffix,
    find_dvd_cover,
    has_edition_cover,
    maker_cids,
    names_edition_product,
    plan_dvd_cover,
    probe_editions,
    product_cids,
    trace_note,
    unverified_cids,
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


def _alive(existing: set[str], *, error: bool = False) -> Alive:
    """假探测: 在的给 alive, 不在给 gone, ``error`` 时全是网络问题."""

    async def alive(url: str) -> Probe:
        if error:
            return "error"
        return "alive" if any(url == AWS.format(cid=cid) for cid in existing) else "gone"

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
    urls = [
        AWS.format(cid="1sdde732"),
        AWS.format(cid="1sdde731"),
        AWS.format(cid="1sdde733"),
        AWS.format(cid="1ssis001"),
        "https://x/y.jpg",
    ]
    assert maker_cids("SDDE-733", urls) == ["1sdde732", "1sdde731"]


def test_maker_cids_refuse_to_guess_when_store_prefixes_are_mixed_or_single_sample() -> None:
    mixed = [AWS.format(cid=c) for c in ("1sksk003", "33sksk001", "1sksk002", "33sksk005")]
    assert maker_cids("SKSK-009", mixed) == []
    one = [AWS.format(cid="1sksk003")]
    assert maker_cids("SKSK-009", one) == []
    mostly = [AWS.format(cid=c) for c in ("1sksk001", "1sksk002", "1sksk003", "1sksk004", "1sksk005", "33sksk006")]
    assert len(maker_cids("SKSK-009", mostly)) == 5


@pytest.mark.asyncio
async def test_find_dvd_cover_picks_the_edition_and_probes_existence() -> None:
    alive = _alive({"1sdde733", "1sdde733v"})
    special = (await find_dvd_cover("SDDE-733", "v", ["1sdde00733v"], [], alive)).cover
    assert special is not None and special.cid == "1sdde733v" and special.url == AWS.format(cid="1sdde733v")
    standard = (await find_dvd_cover("SDDE-733", "", ["1sdde00733v"], [], alive)).cover
    assert standard is not None and standard.cid == "1sdde733"
    missing = await find_dvd_cover("SDDE-733", "v", ["1sdde00733v"], [], _alive(set()))
    assert missing.cover is None and not missing.errored
    broken = await find_dvd_cover("SDDE-733", "v", ["1sdde00733v"], [], _alive(set(), error=True))
    assert broken.cover is None and broken.errored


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
    assert cover is not None and cover.cid == "1sdde733v" and cover.verified
    assert await plan_dvd_cover("SDDE-733", None, {}, ["https://www.javbus.com/x.jpg"], [], alive) is None  # 无依据


@pytest.mark.asyncio
async def test_plan_does_not_probe_when_sources_disagree_on_the_edition() -> None:
    raw = {
        "r18dev:jp": {"edition": {"kind": "special", "product_id": "1sdde00733v", "basis": "file_duration"}},
        "other": {"edition": {"kind": "standard", "product_id": "1sdde00733", "basis": "file_duration"}},
    }
    assert edition_suffixes("SDDE-733", raw) == {"v", ""}
    assert film_edition_suffix("SDDE-733", raw) is None
    assert await plan_dvd_cover("SDDE-733", raw, {}, [], [], _alive({"1sdde733", "1sdde733v"})) is None


@pytest.mark.asyncio
async def test_plan_without_a_marked_edition_builds_standard_but_is_not_verified() -> None:
    raw = {"r18dev:jp": {"edition": None}}
    cover = await plan_dvd_cover("SDDE-733", raw, {"r18dev:jp": "1sdde00733"}, [], [], _alive({"1sdde733"}))
    assert cover is not None and cover.cid == "1sdde733" and not cover.edition_known and not cover.verified
    assert "unverified" in trace_note(cover)


@pytest.mark.asyncio
async def test_maker_basis_cover_is_never_verified() -> None:
    maker = [AWS.format(cid="1sdde732"), AWS.format(cid="1sdde731")]
    cover = await plan_dvd_cover("SDDE-733", SPECIAL_RAW, {}, [], maker, _alive({"1sdde733v"}))
    assert cover is not None and cover.cid == "1sdde733v" and cover.basis == BASIS_PRODUCT  # 商品编号优先
    raw_marked = {"r18dev:jp": {"edition": {"kind": "standard", "product_id": "1sdde00700", "basis": "file_duration"}}}
    guessed = await plan_dvd_cover("SDDE-733", raw_marked, {}, [], maker, _alive({"1sdde733"}))
    assert guessed is not None and guessed.basis == BASIS_MAKER and not guessed.verified
    assert unverified_cids([trace_note(guessed)]) == {"1sdde733"}
    assert unverified_cids([trace_note(cover)]) == set()


@pytest.mark.asyncio
async def test_external_ids_of_unusable_sources_are_not_evidence() -> None:
    assert product_cids("SDDE-733", {"javbus": {}}, {"r18dev:jp": "1sdde00733v"}) == []


@pytest.mark.asyncio
async def test_memory_reuses_result_and_keeps_it_through_network_errors(tmp_path) -> None:
    memory = DvdCoverMemory(tmp_path)
    plan = lambda alive, now: plan_dvd_cover(  # noqa: E731
        "SDDE-733", SPECIAL_RAW, {}, [], [], alive, memory, now
    )
    first = await plan(_alive({"1sdde733v"}), 1000.0)
    assert first is not None
    # 新鲜期内直接复用, 不再探测 (探测全是网络问题也照样给出)
    assert (await plan(_alive(set(), error=True), 2000.0)) == first
    # 重新打开 (模拟重启) 也在
    memory = DvdCoverMemory(tmp_path)
    late = 1000.0 + 31 * 24 * 3600
    # 过期后重探碰到网络问题: 沿用上次, 不改记录
    assert (await plan(_alive(set(), error=True), late)) == first
    # 过期后明确不在了: 丢掉
    assert (await plan(_alive(set()), late)) is None
    saved = json.loads((tmp_path / DvdCoverMemory.FILE).read_text(encoding="utf-8"))
    assert [v["state"] for k, v in saved.items() if k.startswith("SDDE-733|v|1|")] == ["missing"]


@pytest.mark.asyncio
async def test_memory_key_changes_with_the_evidence(tmp_path) -> None:
    memory = DvdCoverMemory(tmp_path)
    await plan_dvd_cover("SDDE-733", SPECIAL_RAW, {}, [], [], _alive({"1sdde733v"}), memory, 1000.0)
    other = {"r18dev:jp": {"edition": {"kind": "special", "product_id": "9sdde00733v", "basis": "file_duration"}}}
    cover = await plan_dvd_cover("SDDE-733", other, {}, [], [], _alive({"9sdde733v"}), memory, 1001.0)
    assert cover is not None and cover.cid == "9sdde733v"  # 依据变了: 不复用旧记录


@pytest.mark.asyncio
async def test_unreadable_memory_file_is_set_aside(tmp_path) -> None:
    (tmp_path / DvdCoverMemory.FILE).write_text("{not json", encoding="utf-8")
    memory = DvdCoverMemory(tmp_path)
    cover = await plan_dvd_cover("SDDE-733", SPECIAL_RAW, {}, [], [], _alive({"1sdde733v"}), memory, 1000.0)
    assert cover is not None
    assert (tmp_path / f"{DvdCoverMemory.FILE}.bad").read_text(encoding="utf-8") == "{not json"


def test_edition_helpers() -> None:
    assert has_edition_cover("SDDE-733", "", [AWS.format(cid="1sdde733")])
    assert not has_edition_cover("SDDE-733", "", [AWS.format(cid="1sdde733v")])
    assert names_edition_product(AWS.format(cid="1sdde733v"), "SDDE-733", "v")
    assert not names_edition_product(AWS.format(cid="1sdde733v"), "SDDE-733", "")
    assert not names_edition_product(AWS.format(cid="1sdde733v"), "SDDE-733", None)
