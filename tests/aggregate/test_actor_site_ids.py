"""影片快照里署名带的女优编号 -> (名字, 站, 编号)."""

from amane.aggregate.actor_site_ids import actor_site_id_entries


def test_only_dmm_and_r18dev_snapshots_with_final_names() -> None:
    raw = {
        "dmm": {
            "actors": [{"name": "葵つかさ", "source_person_id": "1006229"}, {"name": "路人", "source_person_id": "9"}]
        },
        "r18dev:jp": {"actors": [{"name": "葵つかさ", "source_person_id": "1006229"}]},
        "javdb": {"actors": [{"name": "葵つかさ", "source_person_id": "x"}]},
        "stashdb": {"actors": [{"name": "葵つかさ", "source_person_id": "uuid"}]},
    }
    assert actor_site_id_entries(raw, ["葵つかさ"]) == [
        ("葵つかさ", "dmm", "1006229"),
        ("葵つかさ", "r18dev", "1006229"),
    ]


def test_two_ids_from_one_site_are_both_recorded() -> None:
    """同一个条目在一部片里拿到两个编号 (重复登记 / 混了两个人): 都记, 之后据此发现."""
    raw = {
        "dmm": {"actors": [{"name": "甲", "source_person_id": "1"}]},
        "r18dev:en": {"actors": [{"name": "甲", "source_person_id": "1"}, {"name": "甲", "source_person_id": "2"}]},
    }
    assert actor_site_id_entries(raw, ["甲"]) == [("甲", "dmm", "1"), ("甲", "r18dev", "1"), ("甲", "r18dev", "2")]


def test_renamed_and_bracketed_credits_follow_the_linked_entry() -> None:
    raw = {
        "dmm": {
            "actors": [{"name": "旧名（新名）", "source_person_id": "7"}, {"name": "别名乙", "source_person_id": "8"}]
        }
    }
    cast = {"新名": set(), "乙": {"别名乙"}, "丙": set()}
    assert actor_site_id_entries(raw, cast) == [("乙", "dmm", "8"), ("新名", "dmm", "7")]
