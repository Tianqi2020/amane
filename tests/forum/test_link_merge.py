"""链接清单的合并与分卷识别."""

import pytest

from amane.cloud115.cloud_download.links import link_sets
from amane.config import ForumConfig
from amane.db.repos import LinkRow
from amane.forum.link_merge import adjoin_volumes, content_id, count_distinct, merge_links, split_volumes

HASH_A = "A" * 32
HASH_B = "B" * 32


def _ed2k(name: str, size: int = 10, file_hash: str = HASH_A, tail: str = "|/") -> str:
    return f"ed2k://|file|{name}|{size}|{file_hash}{tail}"


def _row(
    link_id: int,
    rid: str,
    value: str,
    source: str = "ed2k_115_archive",
    *,
    extract_code: str | None = None,
    unzip_password: str | None = None,
    decode_status: str | None = None,
    decoded_url: str | None = None,
) -> LinkRow:
    return LinkRow(
        "ABC-001",
        rid,
        source,
        value,
        extract_code,
        unzip_password,
        id=link_id,
        decode_status=decode_status,
        decoded_url=decoded_url,
    )


def _ids(rows: list[LinkRow], preferred: tuple[str, ...] = ()) -> list[tuple[int | None, str, tuple[str, ...]]]:
    return [(m.link.id, m.link.resource_id, m.other_posts) for m in merge_links(rows, preferred)]


@pytest.mark.parametrize(
    ("source", "first", "second"),
    [
        ("ed2k_115_video", _ed2k("A.MP4"), _ed2k("a.mp4", file_hash=HASH_A.lower(), tail="|h=ZZZ|/")),
        ("magnet", "magnet:?xt=urn:btih:ABCDEF0123&dn=x", "magnet:?xt=urn:btih:abcdef0123"),
        ("fichier", "https://1fichier.com/?abc", "  https://1fichier.com/?abc/ "),
    ],
)
def test_same_content_in_two_posts_is_one_entry(source: str, first: str, second: str) -> None:
    rows = [_row(1, "r1", first, source), _row(2, "r2", second, source)]
    assert _ids(rows) == [(1, "r1", ("r2",))]
    assert count_distinct(rows) == 1


@pytest.mark.parametrize(
    "other",
    [
        _row(2, "r2", _ed2k("a.rar", size=11)),
        _row(2, "r2", _ed2k("b.rar")),
        _row(2, "r2", _ed2k("a.rar", file_hash=HASH_B)),
        _row(2, "r2", _ed2k("a.rar"), "ed2k_115_video"),
        _row(2, "r2", _ed2k("a.rar"), unzip_password="other"),
        _row(2, "r2", _ed2k("a.rar"), extract_code="1234"),
    ],
)
def test_different_content_source_or_password_is_not_merged(other: LinkRow) -> None:
    rows = [_row(1, "r1", _ed2k("a.rar")), other]
    assert len(merge_links(rows)) == 2 and count_distinct(rows) == 2


def test_fichier_ids_are_case_sensitive() -> None:
    rows = [
        _row(1, "r1", "https://1fichier.com/?abc", "fichier"),
        _row(2, "r2", "https://1fichier.com/?ABC", "fichier"),
    ]
    assert count_distinct(rows) == 2


def test_preferred_post_is_shown_but_the_earliest_id_is_kept() -> None:
    rows = [_row(1, "r1", _ed2k("a.rar")), _row(2, "r2", _ed2k("a.rar"))]
    assert _ids(rows, ("r2",)) == [(1, "r2", ("r1",))]


def test_qr_codes_merge_by_decoded_link_and_code_only_when_decoded() -> None:
    def qr(link_id: int, rid: str, code: str | None, url: str | None, status: str | None = "ok") -> LinkRow:
        return _row(
            link_id,
            rid,
            f"forum-downloads/ABC-001/{rid}/qr-1.png",
            "baidu_qr",
            extract_code=code,
            decode_status=status,
            decoded_url=url,
        )

    url = "https://pan.baidu.com/s/1abc"
    assert _ids([qr(1, "r1", "82af", url), qr(2, "r2", "82af", url + "/")]) == [(1, "r1", ("r2",))]
    assert count_distinct([qr(1, "r1", "82af", url), qr(2, "r2", "3a72", url)]) == 2
    undecoded = [qr(1, "r1", "82af", None, None), qr(2, "r2", "82af", None, None)]
    assert len(merge_links(undecoded)) == 2 and count_distinct(undecoded) == 2
    assert content_id(qr(1, "r1", None, url, "failed")) is None


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["x.part1.rar", "x.part2.rar"], [(1, 2), (2, 2)]),
        (["X.PART01.RAR", "x.part02.rar"], [(1, 2), (2, 2)]),
        (["x.7z.001", "x.7z.002"], [(1, 2), (2, 2)]),
        (["x.zip.001", "x.zip.002", "x.zip.003"], [(1, 3), (2, 3), (3, 3)]),
        (["x.mp4.001", "x.mp4.002"], [(1, 2), (2, 2)]),
        (["x.zip", "x.z01", "x.z02"], [(3, 3), (1, 3), (2, 3)]),
        (["x.rar", "x.r00", "x.r01"], [(1, 3), (2, 3), (3, 3)]),
        (["x.part2.rar"], [(2, 2)]),  # 缺段时按看得到的最大序号
        (["x.r00"], [None]),  # 老写法没有配套的 .rar / .zip 不认
        (["SSIS-961.r18"], [None]),
        (["x.z01", "x.z02"], [None, None]),
        (["x.rar", "y.zip"], [None, None]),
        (["x.part.rar", "movie-part1.mp4"], [None, None]),
    ],
)
def test_volume_spellings(names: list[str], expected: list[tuple[int, int] | None]) -> None:
    rows = [_row(i, "r1", _ed2k(name)) for i, name in enumerate(names, 1)]
    volumes = split_volumes(rows)
    got = [volumes.get((row.resource_id, row.source, row.value)) for row in rows]
    assert [(v.index, v.total) if v else None for v in got] == expected


def test_volumes_are_grouped_per_post_and_read_from_http_urls() -> None:
    rows = [
        _row(1, "r1", "https://example.com/d/x.part1.rar", "fichier"),
        _row(2, "r2", "https://example.com/e/x.part2.rar/", "fichier"),
        _row(3, "r2", "https://1fichier.com/?abc", "fichier"),
    ]
    volumes = [m.volume for m in merge_links(rows)]
    assert [(v.index, v.total) if v else None for v in volumes] == [(1, 1), (2, 2), None]


def test_volumes_sit_together_in_order_and_are_not_merged() -> None:
    rows = [
        _row(1, "r1", _ed2k("x.part2.rar", file_hash=HASH_B)),
        _row(2, "r1", _ed2k("other.mp4")),
        _row(3, "r1", _ed2k("x.part1.rar")),
    ]
    merged = merge_links(rows)
    assert [m.link.id for m in adjoin_volumes(merged, lambda m: m.volume)] == [3, 1, 2]


def test_cloud_download_hands_over_every_volume_once() -> None:
    """115 云下载: 几个帖子里的同一组只交一组, 分卷一条不少."""
    parts = [_ed2k("x.part1.rar", file_hash=HASH_A), _ed2k("x.part2.rar", file_hash=HASH_B)]
    rows = [_row(i, "r1", url) for i, url in enumerate(parts, 1)]
    rows += [_row(i, "r2", url.replace("|/", "|h=ZZZ|/")) for i, url in enumerate(parts, 3)]
    sets = link_sets(rows, {"r1": "t", "r2": "t"}, set(), ForumConfig())
    assert [item.urls for item in sets] == [tuple(parts)]


def test_old_style_companion_must_be_in_the_same_post_and_source() -> None:
    rows = [_row(1, "r1", _ed2k("x.r00")), _row(2, "r2", _ed2k("x.rar")), _row(3, "r1", _ed2k("x.rar"), "fichier")]
    assert split_volumes(rows) == {}


@pytest.mark.parametrize(
    ("names", "missing"),
    [
        (["x.part1.rar", "x.part2.rar"], ()),
        (["x.part2.rar"], (1,)),
        (["x.7z.001", "x.7z.004"], (2, 3)),
        (["x.rar", "x.r01"], (2,)),
        (["x.zip", "x.z02"], (1,)),
    ],
)
def test_missing_volumes_are_reported(names: list[str], missing: tuple[int, ...]) -> None:
    rows = [_row(i, "r1", _ed2k(name)) for i, name in enumerate(names, 1)]
    assert {v.missing for v in split_volumes(rows).values()} == {missing}


def test_a_plain_entry_does_not_borrow_the_volume_of_another_post() -> None:
    """rA 只有 x.rar, rB 是 x.rar + x.r00: 两条 x.rar 不合, rA 的不带分卷标记."""
    rows = [_row(1, "rA", _ed2k("x.rar")), _row(2, "rB", _ed2k("x.rar")), _row(3, "rB", _ed2k("x.r00"))]
    merged = merge_links(rows)
    assert [(m.link.resource_id, m.other_posts, m.volume and m.volume.index) for m in merged] == [
        ("rA", (), None),
        ("rB", (), 1),
        ("rB", (), 2),
    ]
    assert [m.link.id for m in adjoin_volumes(merged, lambda m: m.volume)] == [1, 2, 3]
    assert count_distinct(rows) == 3


def test_partly_equal_volume_sets_are_not_merged() -> None:
    part1, part2 = _ed2k("x.part1.rar"), _ed2k("x.part2.rar", file_hash=HASH_B)
    rows = [_row(1, "r1", part1), _row(2, "r1", part2), _row(3, "r2", part1)]
    merged = merge_links(rows, ("r2",))
    assert sorted((m.link.resource_id, m.link.id, m.volume.total if m.volume else 0) for m in merged) == [
        ("r1", 1, 2),
        ("r1", 2, 2),
        ("r2", 3, 1),
    ]
    assert count_distinct(rows) == 3


@pytest.mark.parametrize("preferred", [(), ("r2",), ("r1", "r2")])
def test_equal_volume_sets_merge_as_a_whole_into_one_post(preferred: tuple[str, ...]) -> None:
    part1, part2 = _ed2k("x.part1.rar"), _ed2k("x.part2.rar", file_hash=HASH_B)
    rows = [_row(1, "r1", part1), _row(2, "r2", part2), _row(3, "r2", part1), _row(4, "r1", part2)]
    merged = merge_links(rows, preferred)
    assert len(merged) == 2 == count_distinct(rows)
    shown = {m.link.resource_id for m in merged}
    assert shown == ({"r2"} if preferred == ("r2",) else {"r1"})
    assert [m.volume.index for m in adjoin_volumes(merged, lambda m: m.volume) if m.volume] == [1, 2]


def _hints(rows: list[LinkRow]) -> list[tuple[int, int, bool] | int | None]:
    merged = sorted(merge_links(rows), key=lambda m: m.link.id or 0)
    return [(m.volume.index, m.volume.total, m.volume.guessed) if m.volume else m.together for m in merged]


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["x.part1.rar", "x.part2.rar"], [(1, 2, True), (2, 2, True)]),
        (["x.part1.rar", "x.part2.rar", "x.part3.rar"], [2, 2]),  # 条数对不上
        (["x.part2.rar"], [2, 2]),  # 那一组自己就缺卷
        (["x.mp4"], [2, 2]),
        ([], [2, 2]),
    ],
)
def test_nameless_links_in_one_post_are_hinted(names: list[str], expected: list[tuple[int, int, bool] | int]) -> None:
    """1fichier 链接里没有文件名: 同帖有条数相同的齐全分卷时推第几卷, 否则只提示同帖共几条; 合并后的条数不变."""
    rows = [_row(1, "r1", "https://1fichier.com/?a", "fichier"), _row(2, "r1", "https://1fichier.com/?b", "fichier")]
    rows += [_row(i, "r1", _ed2k(name)) for i, name in enumerate(names, 3)]
    assert _hints(rows)[:2] == expected
    assert count_distinct(rows) == len(rows)


def test_hints_need_several_links_in_the_same_post() -> None:
    fichier = [_row(1, "r1", "https://1fichier.com/?a", "fichier"), _row(2, "r2", "https://1fichier.com/?b", "fichier")]
    magnets = [_row(i, "r1", f"magnet:?xt=urn:btih:ABC{i}", "magnet") for i in (3, 4)]  # 多半是不同版本
    assert _hints([*fichier, *magnets]) == [None] * 4
