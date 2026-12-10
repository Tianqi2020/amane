from collections.abc import Sequence

from amane.aggregate.actor_merge import ActorEntity, infer_unlisted_males
from amane.enums import ActorGender

F, M, U = ActorGender.FEMALE, ActorGender.MALE, ActorGender.UNKNOWN


def _raw(**sites: Sequence[str | tuple[str, ActorGender]]) -> dict[str, dict[str, object]]:
    def item(x: str | tuple[str, ActorGender]) -> dict[str, str]:
        name, gender = (x, F) if isinstance(x, str) else x
        return {"name": name, "gender": gender.value}

    return {key: {"actors": [item(x) for x in names]} for key, names in sites.items()}


def test_unlisted_unknown_is_male_when_complete_site_lists_others() -> None:
    raw = _raw(javlibrary=["A"], local_nfo=["A", "B"])
    assert infer_unlisted_males(["A", "B"], raw, {}) == {"B"}


def test_dmm_and_r18dev_are_one_group_and_one_complete_site_is_enough() -> None:
    raw = _raw(dmm=["A"], **{"r18dev:jp": ["A", "B"], "local_nfo": ["A", "B"]})
    assert infer_unlisted_males(["A", "B"], raw, {}) == set()
    raw = _raw(**{"r18dev:jp": ["A"], "local_nfo": ["A", "B"]})
    assert infer_unlisted_males(["A", "B"], raw, {}) == {"B"}


def test_no_online_list_or_only_incomplete_sites() -> None:
    assert infer_unlisted_males(["A", "B"], _raw(local_nfo=["A", "B"], dmm=[]), {}) == set()
    # 官网、mgstage 一类只列主演的站不能单独作数.
    raw = _raw(official=["A"], mgstage=["A"], javbus=["A"], local_nfo=["A", "B"])
    assert infer_unlisted_males(["A", "B"], raw, {}) == set()


def test_known_gender_listed_person_and_width_variants_are_not_inferred() -> None:
    raw = _raw(dmm=["A", "B"], javbus=["A"], local_nfo=["A", "B", "C"])
    assert infer_unlisted_males(["A", "B", "C"], raw, {"C": F}) == set()
    raw = _raw(dmm=["成瀬 心美"], javlibrary=["成瀬心美"])
    assert infer_unlisted_males(["成瀬心美", "新名(成瀬　心美)"], raw, {}) == set()


def test_capped_javlibrary_cannot_prove_absence_but_listed_names_count() -> None:
    ten = [f"N{i}" for i in range(10)]
    raw = _raw(javlibrary=ten, local_nfo=["N0", "X"])
    assert infer_unlisted_males(["N0", "X"], raw, {}) == set()
    # 截断名单加上别的完整站: 截断名单里的人算已列出, 不在任何名单里的才判.
    raw = _raw(javlibrary=ten, dmm=["N0"], local_nfo=[*ten, "X"])
    assert infer_unlisted_males([*ten, "X"], raw, {}) == {"X"}


def test_online_name_missing_from_film_list_blocks_inference() -> None:
    raw = _raw(javlibrary=["A", "OldName"], local_nfo=["A", "NewName"])
    assert infer_unlisted_males(["A", "NewName"], raw, {}) == set()


def test_alias_identity_keeps_old_and_new_stage_names() -> None:
    """影片名单里新旧艺名并存, 站点只列新名: 旧名与新名是同一实体, 不判男."""
    raw = _raw(javlibrary=["New"], dmm=["New"], local_nfo=["New", "Old"])
    ident = {"New": ActorEntity(frozenset({1}), U), "Old": ActorEntity(frozenset({1}), U)}
    assert infer_unlisted_males(["New", "Old"], raw, {}, ident) == set()
    assert infer_unlisted_males(["New", "Old"], raw, {}) == {"Old"}


def test_female_evidence_vetoes() -> None:
    raw = _raw(javlibrary=["A"], local_nfo=["A", "B"])
    # 演员库里是女性实体 (或同一实体的别名).
    assert infer_unlisted_males(["A", "B"], raw, {}, {"B": ActorEntity(frozenset({2}), F)}) == set()
    # 有三围 / 只收女优站的快照 (调用方给出的名字).
    assert infer_unlisted_males(["A", "B"], raw, {}, {}, ["B"]) == set()
    ident = {"B": ActorEntity(frozenset({2}), U), "B2": ActorEntity(frozenset({2}), U)}
    assert infer_unlisted_males(["A", "B"], raw, {}, ident, ["B2"]) == set()
    # 名字对到多个实体, 分不清.
    assert infer_unlisted_males(["A", "B"], raw, {}, {"B": ActorEntity(frozenset(), U)}) == set()


def test_site_marked_male_is_male_but_not_part_of_lists() -> None:
    raw = _raw(javdb=[("Guy", M)], javlibrary=["A"], local_nfo=["A", "Guy"])
    assert infer_unlisted_males(["A", "Guy"], raw, {}) == {"Guy"}
    # 标男的条目不计入名单, 也不参与改名保护: 名单只有 A, 影片名单有 A.
    raw = _raw(dmm=["A", ("Guy", M)], local_nfo=["A"])
    assert infer_unlisted_males(["A"], raw, {}) == set()
    # 演员库记为女的, 站点标男不覆盖.
    raw = _raw(javdb=[("X", M)], local_nfo=["X"])
    assert infer_unlisted_males(["X"], raw, {"X": F}) == set()
    assert infer_unlisted_males(["X"], raw, {}, {"X": ActorEntity(frozenset({3}), F)}) == set()
