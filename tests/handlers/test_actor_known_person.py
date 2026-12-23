"""(fork) 交给按名字查人的来源的「库里已知的她」: 哪些生日可用, 哪些名字算通用名."""

from __future__ import annotations

import pytest

from amane.aggregate.actor_basis import KIND_MULTI, basis_key, encode_basis
from amane.db.models import Actor
from amane.handlers.actor_known_person import known_person_of

_DAY = "1990-01-02"


@pytest.mark.parametrize(
    ("birthday", "sources", "locked", "expected"),
    [
        (_DAY, {"birthday": "minnano"}, (), _DAY),
        (_DAY, {"birthday": "manual"}, (), _DAY),
        (_DAY, {"birthday": "local_nfo"}, (), None),
        (_DAY, {"birthday": "local_nfo"}, ("birthday",), _DAY),
        (_DAY, {"birthday": "wikipedia"}, (), None),
        (
            _DAY,
            {"birthday": "wikipedia", basis_key("birthday"): encode_basis(KIND_MULTI, "wikipedia", _DAY, 2)},
            (),
            _DAY,
        ),
        (_DAY, {}, (), None),
        ("1990-00-00", {"birthday": "minnano"}, (), None),
        ("1990", {"birthday": "minnano"}, (), None),
        (None, {"birthday": "minnano"}, (), None),
    ],
    ids=[
        "资料站",
        "人工",
        "旧 NFO",
        "锁定过",
        "只有维基自己给的",
        "维基与别的站一致",
        "来源不明",
        "只有年份的写法",
        "只有年份",
        "没有",
    ],
)
def test_usable_birthday(
    birthday: str | None, sources: dict[str, str], locked: tuple[str, ...], expected: str | None
) -> None:
    actor = Actor(name="山田花子", birthday=birthday, field_sources=sources)
    assert known_person_of(actor, ["山田花子"], locked=locked).birthday == expected


def test_generic_names() -> None:
    person = known_person_of(Actor(name="山田花子"), ["山田花子", "はな", "Hanako", "花", "可憐", "花田花"])
    assert person.generic_names == {"はな", "Hanako", "花", "可憐"}
    assert known_person_of(Actor(name="可憐"), ["可憐"]).generic_names == frozenset()  # 展示名本身不按别名的口径算
