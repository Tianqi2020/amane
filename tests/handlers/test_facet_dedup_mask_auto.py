"""打码写法只对上一个完整写法时的自动合并 (和谐打码 / 占位符 / 遮数字)."""

from amane.aggregate.unmask import UnmaskOptions
from amane.db.repo_types import FacetDedupEntity
from amane.handlers.facet_dedup import SeriesEvidence, mask_auto_verdict, mask_candidates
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
    assert mask_auto_verdict(found[0], ["a", "b"]).auto


def test_two_fulls_is_ambiguous_not_auto() -> None:
    found = mask_candidates(_entities(("彼女の●●さん", 1), ("彼女のお姉さん", 3), ("彼女のお母さん", 2)), OPTIONS)
    assert found and all(m.ambiguous and not m.auto for m in found)


def _ev(ids=None, wildcard=None, studios=None, titles=None) -> SeriesEvidence:
    return SeriesEvidence(ids or {}, wildcard or {}, studios or {}, titles or {})


def test_placeholder_needs_exact_id_and_titles() -> None:
    found = mask_candidates(_entities(("○○キャンプNTR", 1), ("町内キャンプNTR", 5)), OPTIONS)
    assert len(found) == 1 and found[0].conditional and found[0].quiet and not found[0].auto
    match = found[0]
    names = sorted(match.masked | match.full)
    assert not mask_auto_verdict(match, names, _ev()).auto
    ids = {"○○キャンプNTR": {"9"}, "町内キャンプNTR": {"9"}}
    titles = {"○○キャンプNTR": ["町内キャンプNTR 夏"]}
    assert mask_auto_verdict(match, names, _ev(ids=ids, titles=titles)).auto
    # 共同片商不能单独放行
    studios = {"○○キャンプNTR": {"A社"}, "町内キャンプNTR": {"A社"}}
    assert not mask_auto_verdict(match, names, _ev(studios=studios)).auto


def test_wildcard_derived_id_is_not_evidence() -> None:
    """○○キャンプNTR → 町内キャンプNTR: 町内の编号是 DMM 写法「○○キャンプNTR」通配得来的, 且片名是「同窓会キャンプNTR」."""
    match = mask_candidates(_entities(("○○キャンプNTR", 1), ("町内キャンプNTR", 5)), OPTIONS)[0]
    names = sorted(match.masked | match.full)
    ids = {"○○キャンプNTR": {"9"}, "町内キャンプNTR": {"9"}}
    wildcard = {"町内キャンプNTR": {"9"}}
    assert not mask_auto_verdict(
        match, names, _ev(ids=ids, wildcard=wildcard, titles={"○○キャンプNTR": ["町内キャンプNTR"]})
    ).auto
    # 编号对, 但片名里没有打码处对应的字
    verdict = mask_auto_verdict(match, names, _ev(ids=ids, titles={"○○キャンプNTR": ["同窓会キャンプNTR"]}))
    assert not verdict.auto and "片名" in verdict.conflict


def test_placeholder_real_shapes_stay_pending() -> None:
    """开发库里会被误并的三种真实形状: 片名里的字与完整写法不符."""
    cases = [
        (("○○大人買い中出し", "援交大人買い中出し"), ["制服美少女の大人買い中出し", "テニサーJDの大人買い中出し"]),
        (
            (
                "愛を確かめたくて妻と絶倫の○○を2人きりにして3時間…",
                "愛を確かめたくて妻と絶倫の同僚を2人きりにして3時間…",
            ),
            ["愛を確かめたくて妻と絶倫の後輩を2人きりにして3時間…"],
        ),
    ]
    for (masked, full), titles in cases:
        match = mask_candidates(_entities((masked, 1), (full, 5)), OPTIONS)[0]
        ids = {masked: {"7"}, full: {"7"}}
        verdict = mask_auto_verdict(match, [masked, full], _ev(ids=ids, titles={masked: titles}))
        assert not verdict.auto, masked


def test_conflicts_block_auto() -> None:
    found = mask_candidates(_entities(("彼女の●●さん", 1), ("彼女のお姉さん", 3)), OPTIONS)
    match = found[0]
    names = sorted(match.masked | match.full)
    ids = {"彼女の●●さん": {"1"}, "彼女のお姉さん": {"2"}}
    assert not mask_auto_verdict(match, names, _ev(ids=ids)).auto
    assert "编号" in mask_auto_verdict(match, names, _ev(ids=ids)).conflict
    studios = {"彼女の●●さん": {"A"}, "彼女のお姉さん": {"B"}}
    assert not mask_auto_verdict(match, names, _ev(studios=studios)).auto


def test_masked_digit_is_conditional() -> None:
    found = mask_candidates(_entities(("連続中出し●本番スペシャル", 1), ("連続中出し3本番スペシャル", 4)), OPTIONS)
    assert len(found) == 1 and found[0].conditional and not found[0].auto
