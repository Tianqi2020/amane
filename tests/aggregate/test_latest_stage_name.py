"""(fork) 最新艺名的取法: avbase 原创作品署名 > (avbase 看过作品却定不下时) minnano 与 avbase 主名一致 > sougouwiki 跳转."""

from __future__ import annotations

import pytest

from amane.aggregate.latest_stage_name import SOUGOUWIKI_BASIS, CurrentName, decide_current_name
from amane.crawlers.actor import ActorMetadata

CREDIT = "avbase 最新原创作品 NEW-001 (2025-12-27) 的署名"
UNDECIDED = "avbase 作品表第 1 页没有原创单体作品"


def _avbase(name: str, current: str | None = None, basis: str | None = None) -> ActorMetadata:
    return ActorMetadata(name=name, current_name=current, current_name_basis=basis)


@pytest.mark.parametrize(
    ("snapshots", "sougouwiki", "expected"),
    [
        pytest.param(
            {"avbase": _avbase("皆川ゆうな", "最上ゆら", CREDIT)},
            ActorMetadata(name="皆川ゆうな", current_name="皆川ゆうな"),
            CurrentName("最上ゆら", CREDIT),
            id="avbase 作品署名优先于 sougouwiki 跳转",
        ),
        pytest.param(
            {"avbase": _avbase("最上ゆら", None, UNDECIDED), "minnano": ActorMetadata(name="最上ゆら")},
            None,
            CurrentName("最上ゆら", f"minnano 与 avbase 的主名一致 ({UNDECIDED})"),
            id="定不下时 minnano 与 avbase 主名一致",
        ),
        pytest.param(
            {"avbase": _avbase("最上ゆら", None, UNDECIDED), "minnano": ActorMetadata(name="ＭＯＧＡＭＩ")},
            ActorMetadata(name="皆川ゆうな", current_name="皆川ゆうな"),
            CurrentName("皆川ゆうな", SOUGOUWIKI_BASIS),
            id="主名不一致: 退回 sougouwiki 跳转",
        ),
        pytest.param(
            {"avbase": _avbase("上園ゆりか"), "minnano": ActorMetadata(name="上園ゆりか")},
            ActorMetadata(name="YURI", current_name="YURI"),
            CurrentName("YURI", SOUGOUWIKI_BASIS),
            id="avbase 旧快照 (没看过作品): 不按主名改, 照 sougouwiki 跳转",
        ),
        pytest.param(
            {"avbase": _avbase("上園ゆりか"), "minnano": ActorMetadata(name="上園ゆりか")},
            None,
            None,
            id="旧快照且没有 sougouwiki: 不改",
        ),
        pytest.param(
            {"minnano": ActorMetadata(name="新名")},
            ActorMetadata(name="旧名", current_name="  "),
            None,
            id="只有 minnano、sougouwiki 没跳转: 不改",
        ),
        pytest.param({}, None, None, id="什么都没有"),
    ],
)
def test_decide_current_name(
    snapshots: dict[str, ActorMetadata], sougouwiki: ActorMetadata | None, expected: CurrentName | None
) -> None:
    assert decide_current_name(snapshots, sougouwiki) == expected
