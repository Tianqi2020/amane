"""(fork) 最新艺名的取法: avbase 原创作品署名 (别站也记着) > minnano 与 avbase 主名一致 > sougouwiki 跳转."""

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
            {
                "avbase": _avbase("皆川ゆうな", "最上ゆら", CREDIT),
                "minnano": ActorMetadata(name="皆川ゆうな", aliases=["最上ゆら"]),
            },
            ActorMetadata(name="皆川ゆうな", current_name="皆川ゆうな"),
            CurrentName("最上ゆら", f"{CREDIT}, minnano 也记着这个名字"),
            id="avbase 作品署名 (minnano 别名也有) 优先于 sougouwiki 跳转",
        ),
        pytest.param(
            {"avbase": _avbase("皆川ゆうな", "最上ゆら", CREDIT)},
            ActorMetadata(name="皆川ゆうな", aliases=["最上ゆら"]),
            CurrentName("最上ゆら", f"{CREDIT}, sougouwiki 也记着这个名字"),
            id="这次的 sougouwiki 结果记着署名也算",
        ),
        pytest.param(
            {
                "avbase": _avbase("桐谷絢果", "平井亜美", CREDIT),
                "minnano": ActorMetadata(name="桐谷絢果", aliases=["きりたにあやか"]),
            },
            None,
            CurrentName("桐谷絢果", "minnano 与 avbase 的主名一致 (avbase 署名「平井亜美」别的资料站都没记载)"),
            id="署名只有 avbase 记载 (素人企划化名): 不采用, 按主名一致",
        ),
        pytest.param(
            {
                "avbase": _avbase("桐谷絢果", "平井亜美", CREDIT),
                "wikipedia": ActorMetadata(name="桐谷絢果", aliases=["平井亜美"]),
            },
            None,
            None,
            id="与 avbase 同来源组的 wikipedia 记着不算; 没有 minnano 与 sougouwiki: 不改",
        ),
        pytest.param(
            {"avbase": _avbase("桐谷絢果", "平井亜美", CREDIT), "minnano": ActorMetadata(name="ＫＩＲＩＴＡＮＩ")},
            ActorMetadata(name="桐谷あやか", current_name="桐谷あやか"),
            CurrentName("桐谷あやか", SOUGOUWIKI_BASIS),
            id="署名没别站记载、主名也不一致: 退回 sougouwiki 跳转",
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
