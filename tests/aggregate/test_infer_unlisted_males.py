from amane.aggregate.actor_merge import infer_unlisted_males
from amane.enums import ActorGender


def _raw(**sites: list[str]) -> dict[str, dict[str, object]]:
    return {key: {"actors": [{"name": n, "gender": "female"} for n in names]} for key, names in sites.items()}


def test_unlisted_unknown_is_male_when_sites_agree() -> None:
    raw = _raw(dmm=["A"], javlibrary=["A"], local_nfo=["A", "B"])
    assert infer_unlisted_males(["A", "B"], raw, {}) == {"B"}


def test_single_complete_site_is_enough_and_same_group_counts_once() -> None:
    raw = _raw(javlibrary=["A"], local_nfo=["A", "B"])
    assert infer_unlisted_males(["A", "B"], raw, {}) == {"B"}
    # dmm 与 r18dev 同源算一组, 其中一个列出就不推断.
    raw = _raw(dmm=["A"], **{"r18dev:jp": ["A", "B"], "local_nfo": ["A", "B"]})
    assert infer_unlisted_males(["A", "B"], raw, {}) == set()


def test_no_online_list_means_no_inference() -> None:
    assert infer_unlisted_males(["A", "B"], _raw(local_nfo=["A", "B"], dmm=[]), {}) == set()


def test_listed_person_and_known_gender_are_not_inferred() -> None:
    raw = _raw(dmm=["A", "B"], javbus=["A"], local_nfo=["A", "B", "C"])
    known = {"C": ActorGender.FEMALE}
    assert infer_unlisted_males(["A", "B", "C"], raw, known) == set()


def test_width_and_alias_insensitive_match() -> None:
    raw = _raw(dmm=["成瀬 心美"], javbus=["成瀬心美"])
    assert infer_unlisted_males(["成瀬心美", "新名(成瀬　心美)"], raw, {}) == set()


def test_capped_javlibrary_and_empty_lists_do_not_count() -> None:
    ten = [f"N{i}" for i in range(10)]
    raw = _raw(javlibrary=ten, dmm=[], javbus=[], local_nfo=["N0", "X"])
    assert infer_unlisted_males(["N0", "X"], raw, {}) == set()


def test_online_name_missing_from_film_list_blocks_inference() -> None:
    """站点名单里有人对不上影片名单 (多半是改名): 旧 NFO 里的新名不能当男优."""
    raw = _raw(javlibrary=["A", "OldName"], local_nfo=["A", "NewName"])
    assert infer_unlisted_males(["A", "NewName"], raw, {}) == set()
