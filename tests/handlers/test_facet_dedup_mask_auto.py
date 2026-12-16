"""打码写法只对上一个完整写法时的自动合并 (和谐打码 / 占位符 / 遮数字)."""

from amane.aggregate.unmask import UnmaskOptions
from amane.db.repo_types import FacetDedupEntity
from amane.handlers.facet_dedup import mask_auto_verdict, mask_candidates
from amane.utils.name_key import match_key

OPTIONS = UnmaskOptions(lexicon_auto=True, maker_masks=True, minor_words=True)


def _entities(*pairs: tuple[str, int]) -> list[FacetDedupEntity]:
    return [FacetDedupEntity(id=i, name=n, match_key=match_key(n), count=c) for i, (n, c) in enumerate(pairs, 1)]


def test_harmonized_mask_single_full_auto() -> None:
    found = mask_candidates(
        _entities(("彼女の●●さんは巨乳と中出しOKで僕を誘惑", 2), ("彼女のお姉さんは巨乳と中出しOKで僕を誘惑", 8)),
        OPTIONS,
    )
    assert len(found) == 1 and found[0].auto and not found[0].conditional
    assert mask_auto_verdict(found[0], ["a", "b"], {}, {}).auto


def test_two_fulls_is_ambiguous_not_auto() -> None:
    found = mask_candidates(_entities(("彼女の●●さん", 1), ("彼女のお姉さん", 3), ("彼女のお母さん", 2)), OPTIONS)
    assert found and all(m.ambiguous and not m.auto for m in found)


def test_placeholder_needs_evidence() -> None:
    found = mask_candidates(_entities(("○○キャンプNTR", 1), ("町内キャンプNTR", 5)), OPTIONS)
    assert len(found) == 1 and found[0].conditional and found[0].quiet and not found[0].auto
    match = found[0]
    names = sorted(match.masked | match.full)
    assert not mask_auto_verdict(match, names, {}, {}).auto
    shared = {"○○キャンプNTR": {"123"}, "町内キャンプNTR": {"123"}}
    assert mask_auto_verdict(match, names, shared, {}).auto
    studios = {"○○キャンプNTR": {"A社"}, "町内キャンプNTR": {"A社", "B社"}}
    assert mask_auto_verdict(match, names, {}, studios).auto


def test_conflicts_block_auto() -> None:
    found = mask_candidates(_entities(("彼女の●●さん", 1), ("彼女のお姉さん", 3)), OPTIONS)
    match = found[0]
    names = sorted(match.masked | match.full)
    ids = {"彼女の●●さん": {"1"}, "彼女のお姉さん": {"2"}}
    assert not mask_auto_verdict(match, names, ids, {}).auto
    assert "编号" in mask_auto_verdict(match, names, ids, {}).conflict
    studios = {"彼女の●●さん": {"A"}, "彼女のお姉さん": {"B"}}
    assert not mask_auto_verdict(match, names, {}, studios).auto


def test_masked_digit_is_conditional() -> None:
    found = mask_candidates(_entities(("連続中出し●本番スペシャル", 1), ("連続中出し3本番スペシャル", 4)), OPTIONS)
    assert len(found) == 1 and found[0].conditional and not found[0].auto
