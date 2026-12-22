"""(fork) 同一番号的各种写法: 标记与要处理的番号两个方向都要认出来. 全部是造的番号."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.holds import HoldListState, HoldReason, ProcessingHoldSnapshot, match_keys, paths_touch_holds, touches
from amane.db.repos import HoldEntry

if TYPE_CHECKING:
    from amane.db.repository import Repository

SPELLINGS = [
    ("ZZT-901", "ZZT-901-C"),
    ("ZZT-901", "ZZT-901-V"),
    ("ZZT-901", "ZZT-901-UC"),
    ("ZZT-901", "ZZT-901-4K"),
    ("ZZT-901", "ZZT-901-CD1"),
    ("ZZT-901", "ZZT-901中字"),
    ("ZZT-901-C", "ZZT-901-V"),
    ("ZZT-901", "ZZT–901"),
    ("ZZT-901", "ZZT—901"),
    ("ZZT-901", "ZZT−901"),
    ("ZZT-901", "ZZTー901"),
    ("ZZT-901", "ＺＺＴ－９０１"),
    ("ZZT-901", "ZZT.901"),
    ("ZZT-901", "ZZT_901"),
    ("ZZT-901", "ZZT 901"),
    ("ZZT-901", "zzt901"),
    ("ZZT-901", "zzt00901"),
    ("ZZT-901", "390ZZT-901"),
    ("010199_901", "010199-901"),
    ("FC2-9999901", "FC2-PPV-9999901"),
    ("FC2-9999901", "fc2_ppv_9999901"),
    ("FC2-9999901", "FC2-PPV-9999901-C"),
]


@pytest.mark.parametrize(("left", "right"), SPELLINGS)
def test_spellings_match_both_ways(left: str, right: str) -> None:
    assert touches(right, match_keys(left)), f"标记 {left!r} 应认出 {right!r}"
    assert touches(left, match_keys(right)), f"标记 {right!r} 应认出 {left!r}"
    for mark, number in ((left, right), (right, left)):
        assert ProcessingHoldSnapshot(HoldListState.READY, match_keys(mark)).holds(number)


@pytest.mark.parametrize(
    ("left", "right"),
    [("ZZT-901", "ZZT-902"), ("ZZT-901", "ZZQ-901"), ("ZZT-901", "ZZT-9010"), ("010199_901", "010199_902")],
)
def test_different_numbers_do_not_match(left: str, right: str) -> None:
    assert not touches(right, match_keys(left))
    assert not touches(left, match_keys(right))


@pytest.mark.parametrize("blank", ["", "  ", "-", "–", "...", "_ _"])
def test_number_without_letters_or_digits_has_no_key(blank: str) -> None:
    assert match_keys(blank) == frozenset()


@pytest.mark.parametrize(
    "path", ["lib/zzt00901.mp4", "lib/ZZT.901.mp4", "lib/x/ZZT-901-C.mp4", "lib/ZZT–901/poster.jpg"]
)
def test_paths_are_recognized(path: str) -> None:
    assert paths_touch_holds([path], match_keys("ZZT-901"))


@pytest.mark.asyncio
async def test_held_numbers_and_paths_use_the_same_rules(repo: Repository) -> None:
    await repo.add_processing_holds([HoldEntry("ZZT-901-C", HoldReason.OTHER)], initialize=True)
    assert await repo.held_numbers(["ZZT-901", "ZZT–901", "ZZT-902"]) == {"ZZT-901", "ZZT–901"}
    assert await repo.held_paths(["lib/zzt00901.mp4", "lib/zzt00902.mp4"]) == {"lib/zzt00901.mp4"}
    film = await repo.upsert_metadata(number="ZZT-901-V", title="t")
    assert film.id is not None
    assert await repo.held_metadata_ids([film.id]) == {film.id}
