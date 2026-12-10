"""avbase 演员页备注: 「男優」映射为男性; 其它备注不当性别, 性别保持未知且原文留在 note."""

import pytest

from amane.crawlers.actor.sites.avbase import build_metadata
from amane.enums import ActorGender


def _talent(note: str | None) -> dict[str, object]:
    primary: dict[str, object] = {"name": "北條麻妃"}
    if note is not None:
        primary["note"] = note
    return {"id": 1, "primary": primary}


@pytest.mark.parametrize(
    ("note", "gender", "kept"),
    [
        ("男優", ActorGender.MALE, "男優"),
        ("男の娘", None, "男の娘"),
        ("ニューハーフ", None, "ニューハーフ"),
        (None, None, None),
    ],
)
def test_note_maps_gender_and_is_kept(note: str | None, gender: ActorGender | None, kept: str | None) -> None:
    meta = build_metadata(_talent(note), url="https://www.avbase.net/talents/x")
    assert meta is not None
    assert (meta.gender, meta.note) == (gender, kept)
