"""SERIES_REFRESH 的作品分类 (``handlers/series_classify.py``): 规则落库、大模型门槛与分批、人工不覆盖、预演不写、刷新后自动分类."""

from collections.abc import Sequence
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from amane import task_issues
from amane.compilation.kinds import CompilationKind, LinkBasis, LinkLevel
from amane.compilation.models import CompilationFilm, Judgment, Link
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.models import SeriesWork
from amane.crawlers.r18dev.models import R18WorkTraits
from amane.crawlers.series import SeriesCatalogSource, SeriesLookupError
from amane.crawlers.series_facts import WorkFact
from amane.crawlers.series_kinds import RULE_VERSION
from amane.db.models import SeriesCatalogWork, SeriesKindSource, SeriesWorkKind
from amane.db.repos import WorkKindUpdate
from amane.db.repos.series_catalogs import SeriesTitleFill
from amane.db.repository import Repository
from amane.handlers import SeriesKindClassifier, SeriesRefreshHandler, SeriesRefreshPayload
from amane.llm.series_kind import KindQuestion, KindRuling

TITLE = "終電を逃した素人大学生限定 男女の友達同士が深夜のネットカフェで朝までハメ撮りSEXに挑戦！激イキ連続絶頂！"


class _Judge:
    """按番号给固定答复; 记下每次送来的批."""

    def __init__(self, answers: dict[str, KindRuling] | None = None, *, fail: bool = False) -> None:
        self.answers = answers or {}
        self.fail = fail
        self.batches: list[list[str]] = []
        self.questions: list[KindQuestion] = []

    async def judge(self, questions: Sequence[KindQuestion]) -> list[KindRuling] | None:
        self.batches.append([q.number for q in questions])
        self.questions.extend(questions)
        if self.fail:
            return None
        return [self.answers[q.number] for q in questions if q.number in self.answers]


def _ruling(number: str, kind: SeriesWorkKind, confidence: float, original: str | None = None) -> KindRuling:
    return KindRuling(number=number, kind=kind, confidence=confidence, original=original, reason="依据")


def _source(traits: dict[str, R18WorkTraits] | None = None) -> AsyncMock:
    source = AsyncMock(spec=SeriesCatalogSource)
    source.work_traits.return_value = _SPLIT_TRAITS if traits is None else traits
    return source


async def _catalog(repo: Repository, works: list[SeriesWork], name: str = "系列甲", dmm_id: str = "100") -> int:
    await repo.upsert_metadata(f"SEED-{dmm_id}", series=name)
    ref = next(r for r in await repo.list_series_without_catalog() if r.name == name)
    catalog = await repo.link_series_catalog(ref.id, dmm_id, name)
    assert catalog.id is not None
    await repo.apply_series_works(catalog.id, works)
    return catalog.id


def _w(number: str, title: str | None, release: str = "2020-01-01", content_id: str | None = None) -> SeriesWork:
    return SeriesWork(number=number, title=title, release=release, content_id=content_id)


async def _kinds(repo: Repository, catalog_id: int) -> dict[str, SeriesWorkKind]:
    return {w.number: w.kind for w in await repo.list_series_catalog_works(catalog_id)}


async def _work(repo: Repository, catalog_id: int, number: str):
    return next(w for w in await repo.list_series_catalog_works(catalog_id) if w.number == number)


_TRAITS = {
    "bbb001": R18WorkTraits(runtime_mins=200, category_ids=[6003]),
    "old010": R18WorkTraits(runtime_mins=120),
    "spl001": R18WorkTraits(runtime_mins=40),
    "spl002": R18WorkTraits(runtime_mins=41),
}


# 默认只给原片与拆出作品的片长 (BBB-001 没有分类, 留作待问).
_SPLIT_TRAITS = {k: v for k, v in _TRAITS.items() if k != "bbb001"}


# 规则 3 类 + 两部 "同标题但规则定不下" 的作品 + 1 部普通作品.
def _mixed() -> list[SeriesWork]:
    return [
        _w("AAA-001", "普通の作品名です、長めの題名"),
        _w("BBB-001", "総集編 3時間ベスト", content_id="bbb001"),
        _w("OLD-010", TITLE + "合計58回", "2017-01-01", content_id="old010"),
        _w("DUP-010", TITLE + "合計58回", "2018-01-01"),
        _w("SPL-001", TITLE + " みはる", "2026-01-01", content_id="spl001"),
        _w("SPL-002", TITLE + " みゆき", "2026-01-01", content_id="spl002"),
        _w("KW-001", "傑作選 特別編", content_id="kw001"),
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_rules_are_written_and_uncertain_stay_original_without_llm(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    source = _source(_TRAITS)
    report = await SeriesKindClassifier(repo).classify([catalog_id], source)

    kinds = await _kinds(repo, catalog_id)
    assert kinds["BBB-001"] is SeriesWorkKind.COMPILATION  # r18dev 分类 + 标题关键词
    # 两边片长都知道且拆出的每部明显更短, 才由规则定为分割版.
    assert (kinds["SPL-001"], kinds["SPL-002"]) == (SeriesWorkKind.SPLIT, SeriesWorkKind.SPLIT)
    split = await _work(repo, catalog_id, "SPL-001")
    assert (split.kind_of, split.kind_source, split.kind_version) == ("OLD-010", SeriesKindSource.RULE, RULE_VERSION)
    # 拿不准的 (同标题、只有关键词) 一律按正片显示, 理由写明待大模型, 版本留 0 好在配了大模型后再问.
    for number in ("DUP-010", "KW-001", "AAA-001", "OLD-010"):
        assert kinds[number] is SeriesWorkKind.ORIGINAL
    pending = await _work(repo, catalog_id, "DUP-010")
    assert pending.kind_reason is not None and "待大模型" in pending.kind_reason and pending.kind_version == 0
    assert (report.rule, report.asked, report.adopted, report.unavailable) == (3, 0, 0, 2)
    assert report.kinds == {"original": 4, "compilation": 1, "split": 2}
    assert report.traits_fetched == 4


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("confidence", "kind", "adopted"),
    [
        pytest.param(0.8, SeriesWorkKind.REISSUE, True, id="at-threshold"),
        pytest.param(0.79, SeriesWorkKind.REISSUE, False, id="just-below"),
        pytest.param(1.0, SeriesWorkKind.ORIGINAL, False, id="llm-says-original"),
    ],
)
async def test_llm_answer_needs_the_confidence_threshold(
    repo: Repository, confidence: float, kind: SeriesWorkKind, adopted: bool
) -> None:
    catalog_id = await _catalog(repo, _mixed())
    judge = _Judge({"DUP-010": _ruling("DUP-010", kind, confidence, "OLD-010")})
    report = await SeriesKindClassifier(repo, judge).classify([catalog_id], _source())

    row = await _work(repo, catalog_id, "DUP-010")
    assert (row.kind is kind) is adopted or kind is SeriesWorkKind.ORIGINAL
    assert row.kind is (kind if adopted else SeriesWorkKind.ORIGINAL)
    assert row.kind_source is SeriesKindSource.LLM and row.kind_version == RULE_VERSION and row.kind_reason
    assert (row.kind_of == "OLD-010") is adopted
    assert (report.adopted, report.low_confidence) == (
        int(adopted),
        int(kind is not SeriesWorkKind.ORIGINAL and not adopted),
    )
    if not adopted and kind is not SeriesWorkKind.ORIGINAL:
        assert row.kind_reason is not None and "0.80" in row.kind_reason  # 留着理由: 判了什么、把握多少、门槛多少
    # 没答的作品 (KW-001) 仍按正片, 且仍待问.
    assert (await _work(repo, catalog_id, "KW-001")).kind_version == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_threshold_follows_the_setting(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    judge = _Judge({"DUP-010": _ruling("DUP-010", SeriesWorkKind.EDITION, 0.6)})
    await SeriesKindClassifier(repo, judge, lambda: 0.5).classify([catalog_id], _source())
    assert (await _work(repo, catalog_id, "DUP-010")).kind is SeriesWorkKind.EDITION


@pytest.mark.asyncio(loop_scope="function")
async def test_llm_decided_works_are_not_asked_again_but_unanswered_are(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    first = _Judge({"DUP-010": _ruling("DUP-010", SeriesWorkKind.REISSUE, 0.9)})
    classifier = SeriesKindClassifier(repo, first)
    await classifier.classify([catalog_id], _source())
    assert sorted(first.batches[0]) == ["BBB-001", "DUP-010", "KW-001"]  # 没有 r18 分类, BBB 也只有关键词

    second = _Judge({"KW-001": _ruling("KW-001", SeriesWorkKind.COMPILATION, 0.9)})
    report = await SeriesKindClassifier(repo, second).classify([catalog_id], _source())
    assert second.batches == [["BBB-001", "KW-001"]]  # DUP-010 已有当前版本的大模型答复, 只补问没答的
    kinds = await _kinds(repo, catalog_id)
    assert (kinds["DUP-010"], kinds["KW-001"]) == (SeriesWorkKind.REISSUE, SeriesWorkKind.COMPILATION)
    assert report.changed == 1 and report.kinds["reissue"] == 1  # 沿用的也计入分布


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_llm_request_leaves_works_original_and_pending(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    report = await SeriesKindClassifier(repo, _Judge(fail=True)).classify([catalog_id], _source())
    assert (report.asked, report.adopted, report.unavailable) == (3, 0, 3)
    assert (await _work(repo, catalog_id, "DUP-010")).kind is SeriesWorkKind.ORIGINAL


@pytest.mark.asyncio(loop_scope="function")
async def test_questions_are_batched_across_catalogs(repo: Repository) -> None:
    ids = []
    for index in range(3):
        works = [_w("OLD-010", TITLE + f"合計{index}", "2017-01-01")] + [
            _w(f"DUP-{n * 2:03d}", TITLE + f"合計{index}", "2018-01-01") for n in range(1, 31)
        ]
        ids.append(await _catalog(repo, works, f"系列{index}", f"20{index}"))
    judge = _Judge()
    report = await SeriesKindClassifier(repo, judge).classify(ids, _source())
    assert report.asked == 90 and sum(len(b) for b in judge.batches) == 90
    # 一批最多 40 部, 且一批里番号不重复 (三个清单里的 DUP-001 不能进同一批, 答复才对得回作品).
    assert all(len(b) <= 40 and len(set(b)) == len(b) for b in judge.batches)


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_kind_is_never_overwritten_and_can_be_reset(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    split = await _work(repo, catalog_id, "SPL-001")
    plain = await _work(repo, catalog_id, "AAA-001")
    assert split.id is not None and plain.id is not None
    await repo.set_series_work_kind(split.id, SeriesWorkKind.ORIGINAL)  # 用户说它是正片, 规则却认为是分割版
    await repo.set_series_work_kind(plain.id, SeriesWorkKind.COMPILATION)
    await SeriesKindClassifier(repo).classify([catalog_id], _source())
    kinds = await _kinds(repo, catalog_id)
    assert (kinds["SPL-001"], kinds["AAA-001"], kinds["SPL-002"]) == (
        SeriesWorkKind.ORIGINAL,
        SeriesWorkKind.COMPILATION,
        SeriesWorkKind.SPLIT,
    )
    assert (await _work(repo, catalog_id, "AAA-001")).kind_source is SeriesKindSource.MANUAL

    await repo.set_series_work_kind(split.id, None)  # 撤销后回到自动分类
    await SeriesKindClassifier(repo).classify([catalog_id], _source())
    assert (await _kinds(repo, catalog_id))["SPL-001"] is SeriesWorkKind.SPLIT
    assert await repo.set_series_work_kind(99999, SeriesWorkKind.SPLIT) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_dry_run_writes_nothing_and_does_not_call_the_llm(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    judge = _Judge({"DUP-010": _ruling("DUP-010", SeriesWorkKind.REISSUE, 0.9)})
    report = await SeriesKindClassifier(repo, judge).classify([catalog_id], _source(_TRAITS), dry_run=True)
    assert judge.batches == []
    assert (report.rule, report.asked, report.changed, report.unavailable) == (3, 2, 3, 0)
    assert report.kinds == {"original": 4, "compilation": 1, "split": 2}
    assert set((await _kinds(repo, catalog_id)).values()) == {SeriesWorkKind.ORIGINAL}
    assert not (await _work(repo, catalog_id, "BBB-001")).traits_checked  # 预演连片长与分类也不落库


@pytest.mark.asyncio(loop_scope="function")
async def test_without_r18_only_title_rules_apply(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    source = _source()
    source.work_traits.return_value = None  # 没配 r18 镜像
    report = await SeriesKindClassifier(repo).classify([catalog_id], source)
    kinds = await _kinds(repo, catalog_id)
    assert kinds["BBB-001"] is SeriesWorkKind.ORIGINAL  # 只有关键词没有分类: 拿不准, 没配大模型就按正片
    assert report.traits_fetched == 0 and not (await _work(repo, catalog_id, "BBB-001")).traits_checked


@pytest.mark.asyncio(loop_scope="function")
async def test_llm_answer_is_dropped_once_its_case_is_gone(repo: Repository) -> None:
    """大模型的回答只对当时的疑例有效: 来源改了标题、不再与更早的作品同标题时, 回到正片, 不沿用旧回答."""
    catalog_id = await _catalog(repo, _mixed())
    judge = _Judge({"DUP-010": _ruling("DUP-010", SeriesWorkKind.REISSUE, 0.9)})
    await SeriesKindClassifier(repo, judge).classify([catalog_id], _source())
    assert (await _kinds(repo, catalog_id))["DUP-010"] is SeriesWorkKind.REISSUE

    await repo.apply_series_works(catalog_id, [_w("DUP-010", "別の作品になった題名です", "2018-01-01")])
    await SeriesKindClassifier(repo, _Judge()).classify([catalog_id], _source())
    row = await _work(repo, catalog_id, "DUP-010")
    assert (row.kind, row.kind_source) == (SeriesWorkKind.ORIGINAL, None)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("title", "kept"),
    [
        pytest.param("題名を付け直した作品です", True, id="no-conclusion-keeps-llm-compilation"),
        pytest.param("完全ノーカット版の作品です", False, id="rule-excludes-compilation"),
    ],
)
async def test_llm_compilation_survives_a_title_change(repo: Repository, title: str, kept: bool) -> None:
    works = [w for w in _mixed() if w.number != "KW-001"]
    catalog_id = await _catalog(repo, [*works, _w("KW-001", "Best Selection Special", content_id="kw001")])
    judge = _Judge({"KW-001": _ruling("KW-001", SeriesWorkKind.COMPILATION, 0.9)})
    await SeriesKindClassifier(repo, judge).classify([catalog_id], _source())
    row = await _work(repo, catalog_id, "KW-001")
    assert row.id is not None
    await repo.fill_series_titles([SeriesTitleFill(row.id, title, [])])
    assert (await _work(repo, catalog_id, "KW-001")).kind_version == 0
    await SeriesKindClassifier(repo).classify([catalog_id], _source(), use_llm=False)
    expected = SeriesWorkKind.COMPILATION if kept else SeriesWorkKind.ORIGINAL
    assert (await _work(repo, catalog_id, "KW-001")).kind is expected


@pytest.mark.asyncio(loop_scope="function")
async def test_retracted_rule_verdict_is_reverted_without_llm(repo: Repository) -> None:
    """规则撤回原判、改成疑例的作品, 不问模型的自动重跑也要退回正片."""
    catalog_id = await _catalog(repo, _mixed())
    await SeriesKindClassifier(repo).classify([catalog_id], _source())
    assert (await _kinds(repo, catalog_id))["SPL-001"] is SeriesWorkKind.SPLIT
    # 两部可作原片的都改了题名: 分割版找不到原片, 规则撤回, 改成疑例.
    await repo.apply_series_works(
        catalog_id,
        [
            _w("OLD-010", "別の作品になった題名です", "2017-01-01"),
            _w("DUP-010", "これも無関係な題名です", "2018-01-01"),
        ],
    )
    await SeriesKindClassifier(repo).classify([catalog_id], _source(), use_llm=False)
    row = await _work(repo, catalog_id, "SPL-001")
    assert (row.kind, row.kind_version) == (SeriesWorkKind.ORIGINAL, 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_rule_verdict_that_no_longer_holds_goes_back_to_original(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    await SeriesKindClassifier(repo).classify([catalog_id], _source())
    assert (await _kinds(repo, catalog_id))["SPL-002"] is SeriesWorkKind.SPLIT
    # 原片的发售日被来源改到比分割版还晚: 分割版的前提不成立.
    await repo.apply_series_works(
        catalog_id, [_w("OLD-010", TITLE + "合計58回", "2030-01-01"), _w("DUP-010", TITLE + "合計58回", "2030-01-01")]
    )
    await SeriesKindClassifier(repo).classify([catalog_id], _source())
    assert (await _kinds(repo, catalog_id))["SPL-002"] is SeriesWorkKind.ORIGINAL


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_classifies_and_reclassify_task_is_dry_runnable(repo: Repository) -> None:
    source = _source()
    source.r18_series.return_value = None
    source.dmm_series.return_value = None
    source.list_works.return_value = _mixed()
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    handler = SeriesRefreshHandler(repo, factory)
    await repo.upsert_metadata("SEED-001", series="系列甲")
    ref = next(r for r in await repo.list_series_without_catalog() if r.name == "系列甲")
    catalog = await repo.link_series_catalog(ref.id, "100", "系列甲")
    assert catalog.id is not None

    result = await handler.handle(SeriesRefreshPayload(catalog_id=catalog.id))
    assert result.success and result.result is not None
    assert result.result.kind_counts == {"original": 5, "split": 2}
    assert (result.result.kind_rule, result.result.kind_changed, result.result.kind_unsure) == (2, 2, 3)
    assert (await _kinds(repo, catalog.id))["SPL-001"] is SeriesWorkKind.SPLIT

    # 再判一遍 (全部清单): 没有变化; 预演同样不写.
    again = await handler.handle(SeriesRefreshPayload(reclassify=True, dry_run=True))
    assert again.success and again.result is not None and again.result.kind_changed == 0
    assert source.list_works.await_count == 1  # 重判不联网刷新清单
    missing = await handler.handle(SeriesRefreshPayload(reclassify=True, catalog_id=999))
    assert not missing.success


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"dry_run": True}, id="dry-run-alone"),
        pytest.param({"reclassify": True, "series_id": 1}, id="reclassify-with-series"),
        pytest.param({"reclassify": True, "subscribed_only": True}, id="reclassify-with-subscribed"),
    ],
)
def test_payload_rejects_inconsistent_options(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SeriesRefreshPayload(**kwargs)  # type: ignore[arg-type]


@pytest.mark.asyncio(loop_scope="function")
async def test_split_without_known_runtimes_is_left_to_the_llm(repo: Repository) -> None:
    """续作与分割版标题分不开: 片长不知道时规则不定, 按正片待问."""
    catalog_id = await _catalog(repo, _mixed())
    await SeriesKindClassifier(repo).classify([catalog_id], _source({}))
    for number in ("SPL-001", "SPL-002"):
        row = await _work(repo, catalog_id, number)
        assert row.kind is SeriesWorkKind.ORIGINAL and row.kind_version == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_works_without_runtime_are_refetched_until_the_rule_version_settles(repo: Repository) -> None:
    """镜像第一次没有片长的作品不会永远没有: 下次分类会再取."""
    catalog_id = await _catalog(repo, _mixed())
    source = _source({})
    await SeriesKindClassifier(repo).classify([catalog_id], source)
    first = await _work(repo, catalog_id, "BBB-001")
    assert first.traits_checked and first.runtime_mins is None and first.kind is SeriesWorkKind.ORIGINAL

    source.work_traits.return_value = _TRAITS
    await SeriesKindClassifier(repo).classify([catalog_id], source)
    assert (await _work(repo, catalog_id, "BBB-001")).runtime_mins == 200
    assert (await _work(repo, catalog_id, "BBB-001")).kind is SeriesWorkKind.COMPILATION
    assert (await _work(repo, catalog_id, "SPL-001")).kind is SeriesWorkKind.SPLIT


@pytest.mark.asyncio(loop_scope="function")
async def test_missing_mirror_entry_keeps_existing_traits_and_does_not_rewrite(repo: Repository) -> None:
    """镜像这次没查到的作品: 已有的分类不被清空, 已取过的也不重写."""
    catalog_id = await _catalog(repo, _mixed())
    await SeriesKindClassifier(repo).classify([catalog_id], _source(_TRAITS))
    assert (await _work(repo, catalog_id, "BBB-001")).category_ids == [6003]

    source = _source({})  # 镜像里什么都查不到
    source.work_traits.return_value = {}
    saved: list[object] = []
    original = repo.save_series_work_traits

    async def spy(updates):  # type: ignore[no-untyped-def]
        saved.extend(updates)
        await original(updates)

    repo.save_series_work_traits = spy  # type: ignore[method-assign]
    await SeriesKindClassifier(repo).classify([catalog_id], source)
    row = await _work(repo, catalog_id, "BBB-001")
    assert row.category_ids == [6003] and row.runtime_mins == 200
    assert saved == []


@pytest.mark.asyncio(loop_scope="function")
async def test_apply_series_works_merges_same_cid_rows_and_keeps_manual_kind(repo: Repository) -> None:
    """同一 cid 的两个番号并成一条 (留与 cid 一致的); 再刷新来源仍给另一个番号时不再长出重复条目; 人工种类不丢."""
    catalog_id = await _catalog(
        repo,
        [
            _w("VDD-015", "标题", content_id="24vdd015"),
            _w("RDTD-174", "标题", "2008-01-30", content_id="24vdd015"),
            _w("55T38-64", None, content_id="55t3800064"),
        ],
    )
    works = await repo.list_series_catalog_works(catalog_id)
    assert sorted(w.number for w in works) == ["T38-064", "VDD-015"]

    await repo.set_series_work_kind(works[0].id or 0, SeriesWorkKind.EDITION)
    await repo.apply_series_works(
        catalog_id,
        [_w("VDD-015", "标题", content_id="24vdd015"), _w("RDTD-174", "标题", content_id="24vdd015")],
    )
    again = await repo.list_series_catalog_works(catalog_id)
    assert sorted(w.number for w in again) == ["T38-064", "VDD-015"]
    manual = next(w for w in again if w.id == works[0].id)
    assert manual.kind is SeriesWorkKind.EDITION and manual.kind_source is SeriesKindSource.MANUAL
    assert next(w for w in again if w.number == "T38-064").in_source is False


@pytest.mark.asyncio(loop_scope="function")
async def test_llm_undecided_keeps_original_with_reason_and_is_asked_again(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    judge = _Judge({"DUP-010": KindRuling(number="DUP-010", kind=None, confidence=0.2, reason="缺演员证据")})
    report = await SeriesKindClassifier(repo, judge).classify([catalog_id], _source())

    row = await _work(repo, catalog_id, "DUP-010")
    assert row.kind is SeriesWorkKind.ORIGINAL and row.kind_version == 0  # 版本 0: 下次分类再问
    assert row.kind_reason is not None and "拿不准" in row.kind_reason and "缺演员证据" in row.kind_reason
    assert report.undecided == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_llm_undecided_is_counted_in_the_task_result(repo: Repository) -> None:
    """Q481: 大模型答拿不准的作品按正片显示, 任务结果的 ``kind_unsure`` 要算上它."""
    source = _source()
    source.r18_series.return_value = None
    source.dmm_series.return_value = None
    source.list_works.return_value = _mixed()
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    judge = _Judge({"DUP-010": KindRuling(number="DUP-010", kind=None, confidence=0.2, reason="缺演员证据")})
    handler = SeriesRefreshHandler(repo, factory, classifier=SeriesKindClassifier(repo, judge))
    await repo.upsert_metadata("SEED-001", series="系列甲")
    ref = next(r for r in await repo.list_series_without_catalog() if r.name == "系列甲")
    catalog = await repo.link_series_catalog(ref.id, "100", "系列甲")
    assert catalog.id is not None

    result = await handler.handle(SeriesRefreshPayload(catalog_id=catalog.id))
    assert result.success and result.result is not None
    unsure = [w for w in await repo.list_series_catalog_works(catalog.id) if w.kind_version == 0]
    assert result.result.kind_unsure == len(unsure) > 0


@pytest.mark.asyncio
async def test_use_llm_false_leaves_uncertain_works_untouched(repo: Repository) -> None:
    """(12-21 审计 P2) 规则登记的自动重跑不问模型, 规则判不出的作品原样不动 (不写「待大模型判定」); 规则判得出的照写."""
    catalog_id = await _catalog(repo, _mixed())
    judge = _Judge()
    report = await SeriesKindClassifier(repo, judge).classify([catalog_id], _source(_TRAITS), use_llm=False)
    assert judge.batches == [] and report.asked == 0
    kinds = await _kinds(repo, catalog_id)
    assert kinds["BBB-001"] is SeriesWorkKind.COMPILATION
    untouched = await _work(repo, catalog_id, "DUP-010")
    assert untouched.kind_reason is None or "待大模型" not in untouched.kind_reason


@pytest.mark.asyncio(loop_scope="function")
async def test_official_facts_override_runtime_and_fill_blanks(repo: Repository) -> None:
    """(fork) 片长以官方资料库为准; 发售日、演员只补空的; 实体发售日另存."""
    catalog_id = await _catalog(
        repo,
        [SeriesWork(number="FCT-001", content_id="1fct00001", title="作品名の例です", release="2024-02-20")],
    )
    work = await _work(repo, catalog_id, "FCT-001")
    assert work.id is not None
    source = _source({"1fct00001": R18WorkTraits(runtime_mins=46)})
    source.work_facts.return_value = [WorkFact(work.id, "2011-02-19", "2011-03-01", ["甲野花子"], 137)]
    await SeriesKindClassifier(repo).classify([catalog_id], source, use_llm=False)
    work = await _work(repo, catalog_id, "FCT-001")
    assert (work.release, work.official_release) == ("2024-02-20", "2011-03-01")
    assert (work.runtime_mins, work.actors) == (137, ["甲野花子"])

    # (fork, Q297) 这次算不出实体发售日: 以前存的 (取错版本行的) 旧值清掉
    assert work.id is not None
    source.work_facts.return_value = [WorkFact(work.id, "2011-02-19", None, [], None)]
    await SeriesKindClassifier(repo).classify([catalog_id], source, use_llm=False)
    work = await _work(repo, catalog_id, "FCT-001")
    assert (work.release, work.official_release, work.runtime_mins) == ("2024-02-20", None, 137)


@pytest.mark.parametrize(
    ("page_cid", "expected"),
    [
        pytest.param("1fct00002rejo01", 118, id="本编号有DMM页-取页上片长"),
        pytest.param("1fct00002", 177, id="只有原片的页-保留存值"),
        pytest.param(None, 177, id="没有证据-保留存值"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_reissue_runtime_follows_its_own_dmm_page(repo: Repository, page_cid: str | None, expected: int) -> None:
    """(fork, Q534) 镜像里认不出的再贩条目: 只按同一商品编号的 DMM 页改存着的片长."""
    catalog_id = await _catalog(repo, [SeriesWork(number="FCT-002", content_id="1fct00002rejo01", title="例の作品")])
    source = _source({"1fct00002rejo01": R18WorkTraits(runtime_mins=177)})
    source.work_facts.return_value = []
    sources = AsyncMock()
    url = f"https://video.dmm.co.jp/av/content/?id={page_cid}"
    sources.movie_detail_payloads.return_value = [(url, {"runtime": 118})] if page_cid else []

    await SeriesKindClassifier(repo, sources=sources).classify([catalog_id], source, use_llm=False)

    assert (await _work(repo, catalog_id, "FCT-002")).runtime_mins == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_dmm_page_runtime_beats_the_mirror_row(repo: Repository) -> None:
    """(fork, Q534, A-08) 正片: 镜像同一商品编号配信行的片长与 DMM 页不同时, 以 DMM 页为准."""
    catalog_id = await _catalog(repo, [SeriesWork(number="FCT-003", content_id="1fct00003", title="例の作品")])
    work = await _work(repo, catalog_id, "FCT-003")
    assert work.id is not None
    source = _source({"1fct00003": R18WorkTraits(runtime_mins=134)})
    source.work_facts.return_value = [WorkFact(work.id, None, None, [], 134)]
    sources = AsyncMock()
    url = "https://video.dmm.co.jp/av/content/?id=1fct00003"
    sources.movie_detail_payloads.return_value = [(url, {"runtime": 125})]
    classifier = SeriesKindClassifier(repo, sources=sources)

    await classifier.classify([catalog_id], source, use_llm=False)
    assert (await _work(repo, catalog_id, "FCT-003")).runtime_mins == 125
    await classifier.classify([catalog_id], source, use_llm=False)  # 重跑不跳回镜像的值
    assert (await _work(repo, catalog_id, "FCT-003")).runtime_mins == 125


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_trait_query_leaves_the_catalog_untouched(repo: Repository) -> None:
    """(fork) 片长与分类查失败: 这个清单不按只有标题的规则落结论, 报出来下次再判."""
    await repo.upsert_metadata("A-1", series="系列甲")
    ref = (await repo.list_series_without_catalog())[0]
    catalog = await repo.link_series_catalog(ref.id, "111", "系列甲")
    assert catalog.id is not None
    await repo.apply_series_works(catalog.id, [SeriesWork(number="BEST-001", content_id="best00001", title="总集编")])
    source = AsyncMock(spec=SeriesCatalogSource)
    source.work_traits.side_effect = SeriesLookupError("片长与分类")

    report = await SeriesKindClassifier(repo).classify([catalog.id], source)

    [row] = await repo.list_series_catalog_works(catalog.id)
    assert row.kind_version is None or row.kind_version == 0
    assert any("片长与分类" in line for line in report.warnings)


@pytest.mark.asyncio(loop_scope="function")
async def test_unanswered_batch_is_reported(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    warned: list[tuple[str, str]] = []
    monkeypatch.setattr(task_issues, "warn", lambda step, subject, reason: warned.append((step, subject)))
    catalog_id = await _catalog(repo, _mixed())
    await SeriesKindClassifier(repo, _Judge(fail=True)).classify([catalog_id], _source())
    assert warned == [("请模型判定系列类型", "3 部作品")]


@pytest.mark.asyncio(loop_scope="function")
async def test_llm_answers_from_rule_version_5_are_asked_again(repo: Repository) -> None:
    """(fork) Q392: 规则改过 (#431 / #435 / #439) 之后, 版本 5 记下的大模型回答重问."""
    catalog_id = await _catalog(repo, _mixed())
    judge = _Judge({"DUP-010": _ruling("DUP-010", SeriesWorkKind.REISSUE, 0.9)})
    await SeriesKindClassifier(repo, judge).classify([catalog_id], _source())
    async with repo._write_session() as session:
        await session.execute(text("UPDATE series_catalog_works SET kind_version = 5 WHERE kind_source = 'LLM'"))
        await session.commit()
    again = _Judge({"DUP-010": _ruling("DUP-010", SeriesWorkKind.REISSUE, 0.9)})
    await SeriesKindClassifier(repo, again).classify([catalog_id], _source())
    assert any("DUP-010" in batch for batch in again.batches)


async def _judged(repo: Repository, *rows: tuple[str, CompilationKind, str | None]) -> None:
    """让这些番号在合集识别里是合集; 第三项是重新剪辑的原片番号."""
    films, links = [], []
    for number, kind, source in rows:
        await repo.upsert_metadata(number)
        found = await repo.get_metadata_by_number(number)
        assert found is not None and found.id is not None
        films.append(CompilationFilm(found.id, kind, 1, 0, LinkLevel.STATED))
        if source is not None:
            links.append(
                Link(number, source, found.id, compilation_kind=kind, bases=frozenset({LinkBasis.AVBASE}), position=0)
            )
    await repo.replace_compilations(Judgment(films=tuple(films), links=tuple(links)))


@pytest.mark.asyncio(loop_scope="function")
async def test_compilation_verdict_beats_rule_and_llm_not_manual(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    judge = _Judge({"DUP-010": _ruling("DUP-010", SeriesWorkKind.REISSUE, 0.99, "OLD-010")})
    classifier = SeriesKindClassifier(repo, judge)
    await classifier.classify([catalog_id], _source(_TRAITS))
    manual = await _work(repo, catalog_id, "KW-001")
    assert manual.id is not None
    await repo.set_series_work_kind(manual.id, SeriesWorkKind.ORIGINAL)

    await _judged(
        repo,
        ("DUP-010", CompilationKind.SELECTION, None),
        ("SPL-001", CompilationKind.CLIPS, None),
        ("KW-001", CompilationKind.SELECTION, None),
    )
    await classifier.classify([catalog_id], None, use_llm=False)

    for number in ("DUP-010", "SPL-001"):
        row = await _work(repo, catalog_id, number)
        assert (row.kind, row.kind_source) == (SeriesWorkKind.COMPILATION, SeriesKindSource.COMPILATION)
    kept = await _work(repo, catalog_id, "KW-001")
    assert (kept.kind, kept.kind_source) == (SeriesWorkKind.ORIGINAL, SeriesKindSource.MANUAL)


@pytest.mark.asyncio(loop_scope="function")
async def test_recut_is_reissue_of_its_source(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    await _judged(repo, ("AAA-001", CompilationKind.RECUT, "OLD-010"))
    await SeriesKindClassifier(repo).classify([catalog_id], None, use_llm=False)
    row = await _work(repo, catalog_id, "AAA-001")
    assert (row.kind, row.kind_source, row.kind_of, row.kind_reason) == (
        SeriesWorkKind.REISSUE,
        SeriesKindSource.COMPILATION,
        "OLD-010",
        "合集识别: 重新剪辑",
    )
    assert (await repo.series_work_facts()).reissues == (), "合集识别写的不当成重发对读回来"


@pytest.mark.parametrize("use_llm", [False, True])
@pytest.mark.parametrize("number", ["AAA-001", "DUP-010"], ids=["规则判正片", "规则拿不准"])
@pytest.mark.asyncio(loop_scope="function")
async def test_compilation_source_reverts_when_no_longer_compilation(
    repo: Repository, number: str, use_llm: bool
) -> None:
    catalog_id = await _catalog(repo, _mixed())
    classifier = SeriesKindClassifier(repo)
    await _judged(repo, (number, CompilationKind.SELECTION, None))
    await classifier.classify([catalog_id], _source(_TRAITS), use_llm=False)
    assert (await _work(repo, catalog_id, number)).kind is SeriesWorkKind.COMPILATION

    await repo.replace_compilations(Judgment())
    await classifier.classify([catalog_id], None, use_llm=use_llm)

    row = await _work(repo, catalog_id, number)
    assert row.kind is SeriesWorkKind.ORIGINAL
    assert row.kind_source is not SeriesKindSource.COMPILATION


@pytest.mark.asyncio(loop_scope="function")
async def test_compiled_numbers_are_not_sent_to_llm(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    await _judged(repo, ("DUP-010", CompilationKind.SELECTION, None))
    judge = _Judge()
    await SeriesKindClassifier(repo, judge).classify([catalog_id], _source(_TRAITS))
    assert "DUP-010" not in [question.number for question in judge.questions]
    assert judge.questions


@pytest.mark.asyncio(loop_scope="function")
async def test_series_kind_source_compilation_round_trips(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    row = await _work(repo, catalog_id, "AAA-001")
    assert row.id is not None
    update = WorkKindUpdate(row.id, SeriesWorkKind.COMPILATION, SeriesKindSource.COMPILATION, "r", None, RULE_VERSION)
    await repo.apply_series_work_kinds([update])
    assert (await _work(repo, catalog_id, "AAA-001")).kind_source is SeriesKindSource.COMPILATION


@pytest.mark.asyncio(loop_scope="function")
async def test_compilation_hint_skips_other_editions(repo: Repository) -> None:
    """比对键去掉了分隔符, 版本会撞上同键的另一部: 版本不套合集提示."""
    title = "普通の作品名です、長めの題名"
    catalog_id = await _catalog(repo, [_w("AAA-001", title), _w("AAA-001V", title)])
    classifier = SeriesKindClassifier(repo)
    await classifier.classify([catalog_id], None, use_llm=False)
    assert (await _work(repo, catalog_id, "AAA-001V")).kind is SeriesWorkKind.EDITION

    await _judged(repo, ("AAA-001V", CompilationKind.SELECTION, None))
    await classifier.classify([catalog_id], None, use_llm=False)

    row = await _work(repo, catalog_id, "AAA-001V")
    assert (row.kind, row.kind_source) == (SeriesWorkKind.EDITION, SeriesKindSource.RULE)


async def _covered_llm_answer(repo: Repository) -> tuple[int, _Judge, SeriesKindClassifier, SeriesCatalogWork]:
    """大模型判 DUP-010 为重发, 再被合集结论盖掉; 返回的是盖掉前的那一行."""
    catalog_id = await _catalog(repo, _mixed())
    judge = _Judge({"DUP-010": _ruling("DUP-010", SeriesWorkKind.REISSUE, 0.99, "OLD-010")})
    classifier = SeriesKindClassifier(repo, judge)
    await classifier.classify([catalog_id], _source(_TRAITS))
    before = await _work(repo, catalog_id, "DUP-010")
    assert before.kind_source is SeriesKindSource.LLM and before.llm_answer is None
    await _judged(repo, ("DUP-010", CompilationKind.SELECTION, None))
    await classifier.classify([catalog_id], None)
    judge.questions.clear()
    return catalog_id, judge, classifier, before


@pytest.mark.parametrize("use_llm", [True, False])  # False 是合集重算撤掉结论时走的路径
@pytest.mark.asyncio(loop_scope="function")
async def test_compilation_keeps_llm_answer_and_restores_it(repo: Repository, use_llm: bool) -> None:
    catalog_id, judge, classifier, before = await _covered_llm_answer(repo)
    await classifier.classify([catalog_id], None)  # 结论还在: 重跑不丢原答案
    covered = await _work(repo, catalog_id, "DUP-010")
    assert covered.kind_source is SeriesKindSource.COMPILATION
    assert covered.llm_answer == {
        "kind": "reissue",
        "kind_of": "OLD-010",
        "kind_reason": before.kind_reason,
        "kind_version": RULE_VERSION,
    }

    await repo.replace_compilations(Judgment())
    await classifier.classify([catalog_id], None, use_llm=use_llm)

    row = await _work(repo, catalog_id, "DUP-010")
    assert (row.kind, row.kind_source, row.kind_of, row.kind_reason, row.kind_version, row.llm_answer) == (
        SeriesWorkKind.REISSUE,
        SeriesKindSource.LLM,
        "OLD-010",
        before.kind_reason,
        RULE_VERSION,
        None,
    )
    assert "DUP-010" not in [q.number for q in judge.questions]


@pytest.mark.parametrize("stale", [True, False], ids=["版本不等", "没有留底"])
@pytest.mark.asyncio(loop_scope="function")
async def test_retracted_compilation_without_usable_llm_answer_asks_again(repo: Repository, stale: bool) -> None:
    catalog_id, judge, classifier, _ = await _covered_llm_answer(repo)
    row = await _work(repo, catalog_id, "DUP-010")
    assert row.id is not None and row.llm_answer is not None
    saved = {**row.llm_answer, "kind_version": RULE_VERSION - 1} if stale else None
    await repo.apply_series_work_kinds(
        [
            WorkKindUpdate(
                row.id, row.kind, row.kind_source, row.kind_reason, row.kind_of, row.kind_version, llm_answer=saved
            )
        ]
    )

    await repo.replace_compilations(Judgment())
    await classifier.classify([catalog_id], None)

    assert "DUP-010" in [q.number for q in judge.questions]
    assert (await _work(repo, catalog_id, "DUP-010")).llm_answer is None


async def _llm_compilation(repo: Repository) -> tuple[int, int, _Judge, SeriesKindClassifier]:
    """大模型判 KW-001 (英文标题) 为合集."""
    works = [w for w in _mixed() if w.number != "KW-001"]
    catalog_id = await _catalog(repo, [*works, _w("KW-001", "Best Selection Special", content_id="kw001")])
    judge = _Judge({"KW-001": _ruling("KW-001", SeriesWorkKind.COMPILATION, 0.9)})
    classifier = SeriesKindClassifier(repo, judge)
    await classifier.classify([catalog_id], _source())
    row = await _work(repo, catalog_id, "KW-001")
    assert row.id is not None
    assert (row.kind, row.kind_source) == (SeriesWorkKind.COMPILATION, SeriesKindSource.LLM)
    return catalog_id, row.id, judge, classifier


async def _cover_and_retract(
    repo: Repository, catalog_id: int, classifier: SeriesKindClassifier, fill: SeriesTitleFill | None = None
) -> None:
    await _judged(repo, ("KW-001", CompilationKind.SELECTION, None))
    await classifier.classify([catalog_id], None)
    assert (await _work(repo, catalog_id, "KW-001")).kind_source is SeriesKindSource.COMPILATION
    if fill is not None:
        await repo.fill_series_titles([fill])
        saved = (await _work(repo, catalog_id, "KW-001")).llm_answer
        assert saved is not None and saved["kind_version"] == 0
    await repo.replace_compilations(Judgment())
    await classifier.classify([catalog_id], None, use_llm=False)


@pytest.mark.asyncio(loop_scope="function")
async def test_retracted_compilation_restores_llm_compilation_without_a_case(repo: Repository) -> None:
    catalog_id, work_id, _, classifier = await _llm_compilation(repo)
    await repo.fill_series_titles([SeriesTitleFill(work_id, "題名を付け直した作品です", [])])  # 疑例没了

    await _cover_and_retract(repo, catalog_id, classifier)

    row = await _work(repo, catalog_id, "KW-001")
    assert (row.kind, row.kind_source, row.kind_version, row.llm_answer) == (
        SeriesWorkKind.COMPILATION,
        SeriesKindSource.LLM,
        0,
        None,
    )


@pytest.mark.parametrize(
    ("title", "kept"),
    [
        pytest.param("題名を付け直した作品です", True, id="no-case-restored"),
        pytest.param("完全ノーカット版の作品です", False, id="rule-excludes-compilation"),
        pytest.param(None, False, id="case-remains-asks-again"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_title_filled_while_covered(repo: Repository, title: str | None, kept: bool) -> None:
    catalog_id, work_id, judge, classifier = await _llm_compilation(repo)

    await _cover_and_retract(repo, catalog_id, classifier, SeriesTitleFill(work_id, title, ["女優甲"]))

    row = await _work(repo, catalog_id, "KW-001")
    assert (row.kind_source is SeriesKindSource.LLM) is kept
    assert (row.kind is SeriesWorkKind.COMPILATION) is kept
    if title is None:
        judge.questions.clear()
        await classifier.classify([catalog_id], _source())
        assert "KW-001" in [q.number for q in judge.questions]


@pytest.mark.asyncio(loop_scope="function")
async def test_rule_taking_over_clears_llm_answer(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _mixed())
    classifier = SeriesKindClassifier(repo)
    await classifier.classify([catalog_id], _source())
    row = await _work(repo, catalog_id, "SPL-001")  # 规则有结论: 分割版
    assert row.id is not None
    answer = {"kind": "reissue", "kind_of": None, "kind_reason": "依据", "kind_version": RULE_VERSION}
    covered = WorkKindUpdate(
        row.id, SeriesWorkKind.COMPILATION, SeriesKindSource.COMPILATION, "r", None, RULE_VERSION, llm_answer=answer
    )
    await repo.apply_series_work_kinds([covered])

    await classifier.classify([catalog_id], _source())

    row = await _work(repo, catalog_id, "SPL-001")
    assert (row.kind, row.kind_source, row.llm_answer) == (SeriesWorkKind.SPLIT, SeriesKindSource.RULE, None)


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_reset_clears_llm_answer(repo: Repository) -> None:
    catalog_id, *_ = await _covered_llm_answer(repo)
    row = await _work(repo, catalog_id, "DUP-010")
    assert row.id is not None and row.llm_answer is not None
    await repo.set_series_work_kind(row.id, None)
    assert (await _work(repo, catalog_id, "DUP-010")).llm_answer is None


@pytest.mark.asyncio(loop_scope="function")
async def test_merging_same_work_rows_keeps_the_primary_llm_answer(repo: Repository) -> None:
    works = [_w("VDD-015", "标题", content_id="24vdd015")]
    catalog_id = await _catalog(repo, works)
    keep = await _work(repo, catalog_id, "VDD-015")
    assert keep.id is not None
    answer = {"kind": "reissue", "kind_of": None, "kind_reason": "依据", "kind_version": RULE_VERSION}
    await repo.apply_series_work_kinds(
        [
            WorkKindUpdate(
                keep.id,
                SeriesWorkKind.COMPILATION,
                SeriesKindSource.COMPILATION,
                "r",
                None,
                RULE_VERSION,
                llm_answer=answer,
            )
        ]
    )
    async with repo._write_session() as session:
        session.add(SeriesCatalogWork(catalog_id=catalog_id, number="RDTD-174", content_id="24vdd015"))
        await session.commit()

    await repo.apply_series_works(catalog_id, works)

    (row,) = await repo.list_series_catalog_works(catalog_id)
    assert (row.id, row.llm_answer) == (keep.id, answer)
