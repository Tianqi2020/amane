"""FilmActor 收旧 list[str]; 名字在构造时归为落库取值; 非法 gender 拒绝."""

import pytest
from pydantic import ValidationError

from amane.crawlers.actor.models import ActorMetadata
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.enums import ActorGender


def test_coerce_string_list_to_unknown_gender() -> None:
    meta = MediaMetadata.model_validate({"number": "X", "actors": ["A", "B"]})
    assert meta.actors == [
        FilmActor(name="A", gender=ActorGender.UNKNOWN),
        FilmActor(name="B", gender=ActorGender.UNKNOWN),
    ]


def test_reject_invalid_gender() -> None:
    with pytest.raises(ValidationError):
        MediaMetadata.model_validate({"number": "X", "actors": [{"name": "A", "gender": "other"}]})


def test_actor_name_normalized_on_construction() -> None:
    """取值规则由解析层测; 这里只钉住「模型的构造路径也走到归一」, 以及两个模型口径一致."""
    assert FilmActor(name="七嶋 舞", gender=ActorGender.FEMALE).name == "七嶋舞"
    assert MediaMetadata.model_validate({"number": "X", "actors": ["七嶋 舞"]}).actors[0].name == "七嶋舞"
    assert ActorMetadata(name="結希真琴(無碼)", aliases=["  "]).name == "結希真琴"
    assert ActorMetadata(name="結希真琴(無碼)", aliases=["  "]).aliases == []


@pytest.mark.parametrize(
    ("name", "main", "aliases"),
    [
        ("花野麗（星野麗）-", "花野麗", ["星野麗", "Rei Hanano"]),
        ("花野あゆみ＝星野綾", "花野あゆみ", ["星野綾", "Rei Hanano"]),
        ("花野みお-", "花野みお", ["Rei Hanano"]),
        ("花野麗（2013）", "花野麗（2013）", ["Rei Hanano"]),
        ("-", "-", ["Rei Hanano"]),
    ],
)
def test_page_name_with_two_names_keeps_the_first(name: str, main: str, aliases: list[str]) -> None:
    """(fork) 资料页的主名里写着两个名字: 主名取第一个, 另一个进别名; 只剩标点的原样留着."""
    page = ActorMetadata(name=name, aliases=["Rei Hanano"])
    assert (page.name, page.aliases) == (main, aliases)
    assert ActorMetadata.model_validate(page.model_dump()) == page
