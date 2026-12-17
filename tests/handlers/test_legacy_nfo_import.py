"""旧 NFO 导入: 判定落到聚合结果, 以及经 ScrapeHandler 的完整写库."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import DifferenceReason, FieldComparison, Verdict, compare_field, reconcile
from amane.aggregate.stale import current_sources
from amane.config import HotSettings, NfoImportConfig
from amane.config.manager import UnmaskConfig
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.db.models import (
    IdentityResolution,
    IdentityReviewStatus,
    IdentityVerdict,
    NfoReviewChoice,
    NfoReviewStatus,
)
from amane.enums import ActorGender, MetadataField
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.legacy_nfo import apply_import, difference_summary
from amane.llm.adjudicator import (
    AUTO_RULE_PREFIX,
    Adjudication,
    Choice,
    IdentityQuestion,
    IdentityRuling,
    Ruling,
    SameFilm,
)
from amane.parsing import ContentType

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField


def _ruling(choice: Choice, confidence: float = 0.9) -> Ruling:
    return Ruling(choice=choice, confidence=confidence, reason="理由")


@pytest.mark.parametrize(
    ("ruling", "status", "choice", "title"),
    [
        (_ruling(Choice.NFO), NfoReviewStatus.LLM, NfoReviewChoice.NFO, "中文标题"),
        (_ruling(Choice.ONLINE), NfoReviewStatus.LLM, NfoReviewChoice.ONLINE, "日本語"),
        # 把握不足、无法判断、没有裁决 (未启用大模型): 转人工, 期间暂用 NFO.
        (_ruling(Choice.ONLINE, 0.5), NfoReviewStatus.PENDING, None, "中文标题"),
        (_ruling(Choice.UNDECIDED, 0), NfoReviewStatus.PENDING, None, "中文标题"),
        (None, NfoReviewStatus.PENDING, None, "中文标题"),
    ],
)
def test_apply_import_conflict(
    ruling: Ruling | None, status: NfoReviewStatus, choice: NfoReviewChoice | None, title: str
) -> None:
    meta = AggregatedMetadata(number="ABC-123", title="日本語", field_sources={"title": "dmm"})
    comparisons = [compare_field(F.TITLE, "中文标题", "日本語", {"dmm": "日本語"})]
    rulings = {F.TITLE: ruling} if ruling is not None else {}

    outcome = apply_import(meta, comparisons, rulings, min_confidence=0.8)

    assert meta.title == title
    assert meta.field_sources["title"] == ("dmm" if choice is NfoReviewChoice.ONLINE else "local_nfo")
    [review] = outcome.reviews
    assert (review.status, review.choice) == (status, choice)
    assert review.nfo_value == "中文标题"
    assert review.evidence == {"dmm": "日本語"}


def test_apply_import_fills_and_unions() -> None:
    meta = AggregatedMetadata(
        number="ABC-123",
        actors=[FilmActor(name="甲", gender=ActorGender.FEMALE)],
        tags=["巨乳"],
    )
    comparisons: Sequence[FieldComparison] = [
        compare_field(F.PLOT, "简介", None),
        compare_field(F.ACTORS, ["乙", "甲"], ["甲"]),
        compare_field(F.TAGS, ["中文字幕"], ["巨乳"]),
        compare_field(F.STUDIO, None, None),
    ]
    rulings = {F.ACTORS: _ruling(Choice.NFO), F.TAGS: _ruling(Choice.UNION)}

    outcome = apply_import(meta, comparisons, rulings, min_confidence=0.8)

    assert meta.plot == "简介"
    # 演员沿用网上同名项的性别.
    assert [(a.name, a.gender) for a in meta.actors] == [("乙", ActorGender.UNKNOWN), ("甲", ActorGender.FEMALE)]
    assert meta.tags == ["巨乳", "中文字幕"]
    # 网上缺值的字段不进判定记录.
    assert {r.field for r in outcome.reviews} == {F.ACTORS, F.TAGS}


NFO = """<?xml version="1.0" encoding="UTF-8"?>
<movie>
  <num>ABC-123</num>
  <title>ABC-123 中文标题</title>
  <plot>旧简介</plot>
  <studio>片商</studio>
  <actor><name>演员甲</name></actor>
</movie>
"""


class OnlineCrawler:
    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "ABC-123", "title": "日本語タイトル", "studio": "片商", "actors": ["演员甲"], "runtime": 120}
        )


class EmptyCrawler:
    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return None


class Factory:
    def __init__(self, crawler: object) -> None:
        self._crawler = crawler

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return {"javdb": self._crawler}


class FakeAdjudicator:
    def __init__(self, choice: Choice) -> None:
        self.choice = choice
        self.calls: list[list[MetadataField]] = []

    async def adjudicate(self, number: str, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
        self.calls.append([c.field for c in conflicts])
        return {c.field: Ruling(choice=self.choice, confidence=0.95, reason="中文是译文") for c in conflicts}


def _handler(
    repo: Repository,
    resource_store: ResourceStore,
    crawler: object,
    adjudicator: FakeAdjudicator | None,
    *,
    auto_on_scrape: bool = False,
) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=Factory(crawler),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=auto_on_scrape, order_fields=[])),
        adjudicator=adjudicator,
    )


async def _media(repo: Repository, tmp_path: Path, *, with_nfo: bool = True) -> int:
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    if with_nfo:
        (video.parent / "ABC-123.nfo").write_text(NFO, encoding="utf-8")
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    return media.id


def _payload(media_id: int | None) -> ScrapePayload:
    return ScrapePayload(number="ABC-123", content_type=ContentType.CENSORED, media_file_id=media_id, legacy_nfo=True)


@pytest.fixture
def no_file_witness(monkeypatch: pytest.MonkeyPatch) -> None:
    """只测旧 NFO 导入自己的身份流程: 关掉用户文件证据 (它的判定另见 test_scrape_witness.py)."""

    async def none(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr("amane.handlers.scrape.build_file_witness", none)


@pytest.mark.asyncio
async def test_import_with_llm(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    adjudicator = FakeAdjudicator(Choice.NFO)
    handler = _handler(repo, resource_store, OnlineCrawler(), adjudicator)

    result = await handler.handle(_payload(await _media(repo, tmp_path)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert (meta.title, meta.plot, meta.studio, meta.runtime) == ("中文标题", "旧简介", "片商", 120)
    # 一致的字段不送大模型; 导入不加锁.
    assert adjudicator.calls == [[F.TITLE]]
    assert meta.locked_fields == []
    assert meta.field_sources["title"] == "local_nfo"
    assert "local_nfo" in meta.raw

    rows, total = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert total == 1
    assert rows[0].review.status is NfoReviewStatus.LLM

    assert result.result is not None and result.result.legacy_nfo is not None
    summary = result.result.legacy_nfo
    assert summary.filled_from_nfo == ["plot"]
    assert summary.decided_by_llm == ["title"]
    assert summary.pending_review == []


@pytest.mark.asyncio
async def test_import_without_llm_goes_to_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    handler = _handler(repo, resource_store, OnlineCrawler(), None)
    media_id = await _media(repo, tmp_path)

    await handler.handle(_payload(media_id))
    rows, total = await repo.list_nfo_reviews(status=NfoReviewStatus.PENDING)
    assert total == 1
    assert (rows[0].number, rows[0].review.field) == ("ABC-123", F.TITLE)

    # 重新导入整体替换判定记录, 不累积.
    await handler.handle(_payload(media_id))
    _, total = await repo.list_nfo_reviews()
    assert total == 1


@pytest.mark.asyncio
async def test_import_when_offline_takes_nfo(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    """网上已搜不到: 不算失败, 字段取 NFO; 演员例外 (旧 NFO 不是可靠来源): 不写进名单, 留空并标「演员不详」, 不再转待审 (用户 12-17 定)."""
    handler = _handler(repo, resource_store, EmptyCrawler(), FakeAdjudicator(Choice.ONLINE))

    result = await handler.handle(_payload(await _media(repo, tmp_path)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert (meta.title, meta.actors) == ("中文标题", [])
    rows, _ = await repo.list_nfo_reviews()
    assert [r.review.field for r in rows if r.review.field is F.ACTORS] == []
    from amane.db.completeness import ActorsUnknown, actors_unknown

    assert actors_unknown(meta) is ActorsUnknown.NO_SITE_LIST
    assert result.result is not None and result.result.legacy_nfo is not None
    assert result.result.legacy_nfo.online_found is False


@pytest.mark.asyncio
async def test_import_edge_cases(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    handler = _handler(repo, resource_store, EmptyCrawler(), None)

    # 按番号导入没有视频, 无从找 NFO.
    result = await handler.handle(_payload(None))
    assert result.success is False
    assert result.error == "旧 NFO 导入需要视频文件"

    # 没有 NFO 时按普通刮削处理: 网上也没有, 照常失败, 错误说明缺的是旧 NFO.
    media_id = await _media(repo, tmp_path, with_nfo=False)
    result = await handler.handle(_payload(media_id))
    assert result.success is False
    assert result.error == "未找到 ABC-123 的元数据; 视频旁没有找到旧 NFO"
    assert await repo.get_metadata_by_number("ABC-123") is None

    # NFO 无法解析时错误带上文件路径.
    broken = tmp_path / "ABC-123" / "ABC-123.nfo"
    broken.write_text("<movie><title>未闭合</movie>", encoding="utf-8")
    result = await handler.handle(_payload(media_id))
    assert result.success is False
    assert result.error == f"未找到 ABC-123 的元数据; 旧 NFO 无法解析: {broken}"


_TAG_NFO = """<movie>
  <num>ABC-123</num>
  <title>ABC-123 中文标题</title>
  <genre>ABC</genre><genre>ハイビジョン</genre><genre>OL·4P</genre><genre>单体作品</genre>
  <tag>中文字幕</tag><tag>帧率:60FPS</tag><tag>分辨率:1080P</tag><tag>4K</tag><tag>50％OFFセール第7弾</tag>
</movie>
"""


@pytest.mark.asyncio
async def test_import_drops_generated_tags_and_splits_glued(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """生成型标签不从旧 NFO 导回 (也不锁定), 拼坏的 OL·4P 拆开; Q71 起再按类别表收敛: 4K / ハイビジョン / 单体作品 属性类丢弃, 3P・4P 归「多P」."""
    media_id = await _media(repo, tmp_path)
    (tmp_path / "ABC-123" / "ABC-123.nfo").write_text(_TAG_NFO, encoding="utf-8")
    handler = _handler(repo, resource_store, EmptyCrawler(), None)

    result = await handler.handle(_payload(media_id))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.tags == ["OL", "多P"]
    # 旧 NFO 快照只做 Q49 清洗 (丢生成型、拆拼坏), 类别表收敛只作用于条目字段.
    assert meta.raw["local_nfo"]["tags"] == ["4K", "ハイビジョン", "OL", "3P・4P", "单体作品"]


def _plain_payload(media_id: int | None) -> ScrapePayload:
    """库扫描生成的刮削任务: 载荷里没有 legacy_nfo 标记."""
    return ScrapePayload(number="ABC-123", content_type=ContentType.CENSORED, media_file_id=media_id)


@pytest.mark.asyncio
async def test_auto_on_scrape_reads_legacy_nfo_without_payload_flag(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.NFO), auto_on_scrape=True)

    result = await handler.handle(_plain_payload(await _media(repo, tmp_path)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert (meta.title, meta.plot) == ("中文标题", "旧简介")
    assert "local_nfo" in meta.raw
    assert result.result is not None and result.result.legacy_nfo is not None


@pytest.mark.asyncio
async def test_auto_on_scrape_off_does_not_read_legacy_nfo(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.NFO))

    result = await handler.handle(_plain_payload(await _media(repo, tmp_path)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.title == "日本語タイトル"
    assert "local_nfo" not in meta.raw
    assert result.result is not None and result.result.legacy_nfo is None


@pytest.mark.asyncio
async def test_auto_on_scrape_without_nfo_scrapes_normally(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    handler = _handler(repo, resource_store, OnlineCrawler(), None, auto_on_scrape=True)

    result = await handler.handle(_plain_payload(await _media(repo, tmp_path, with_nfo=False)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == "日本語タイトル"
    assert result.result is not None and result.result.legacy_nfo is None


@pytest.mark.asyncio
async def test_auto_on_scrape_failure_does_not_mention_legacy_nfo(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """自动模式下旧 NFO 只是顺带读取: 网上也没有时, 错误里不拼接 "没有找到旧 NFO"."""
    handler = _handler(repo, resource_store, EmptyCrawler(), None, auto_on_scrape=True)

    result = await handler.handle(_plain_payload(await _media(repo, tmp_path, with_nfo=False)))

    assert result.success is False
    assert result.error == "未找到 ABC-123 的元数据"


@pytest.mark.asyncio
async def test_auto_on_scrape_without_file_scrapes_by_number(repo: Repository, resource_store: ResourceStore) -> None:
    handler = _handler(repo, resource_store, OnlineCrawler(), None, auto_on_scrape=True)

    result = await handler.handle(_plain_payload(None))

    assert result.success is True


# --- 身份核对 ---

BIG_NFO = """<?xml version="1.0" encoding="UTF-8"?>
<movie>
  <num>ABC-123</num>
  <title>ABC-123 中文标题 ㊥</title>
  <runtime>100</runtime>
  <actor><name>演员甲</name></actor>
</movie>
"""


class OtherFilmCrawler:
    """网上这部片的演员与时长都对不上 NFO."""

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "ABC-123", "title": "日本語タイトル", "actors": ["别人"], "runtime": 130}
        )


class IdentityFake(FakeAdjudicator):
    def __init__(self, same_film: SameFilm, confidence: float = 0.95) -> None:
        super().__init__(Choice.ONLINE)
        self.ruling = IdentityRuling(same_film=same_film, confidence=confidence, reason="理由")
        self.questions: list[IdentityQuestion] = []

    async def adjudicate_identity(self, number, conflicts, question) -> Adjudication:
        self.questions.append(question)
        rulings = {c.field: Ruling(choice=Choice.ONLINE, confidence=0.95, reason="") for c in conflicts}
        return Adjudication(rulings=rulings, identity=self.ruling)


async def _big_media(repo: Repository, tmp_path: Path, duration: float | None = 100 * 60) -> int:
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    (video.parent / "ABC-123.nfo").write_text(BIG_NFO, encoding="utf-8")
    media = await repo.create_media_file(library_id=1, path=str(video), duration=duration)
    assert media.id is not None
    return media.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adjudicator", "verdict"),
    [
        (IdentityFake(SameFilm.NO), IdentityVerdict.NO),
        (IdentityFake(SameFilm.UNDECIDED), IdentityVerdict.UNDECIDED),
        (IdentityFake(SameFilm.YES, 0.5), IdentityVerdict.LOW_CONFIDENCE),
        (None, IdentityVerdict.UNAVAILABLE),
        # 只会裁决字段的裁决器答不了身份问题.
        (FakeAdjudicator(Choice.ONLINE), IdentityVerdict.UNAVAILABLE),
    ],
)
async def test_identity_not_confirmed_holds_file(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, adjudicator, verdict: IdentityVerdict
) -> None:
    handler = _handler(repo, resource_store, OtherFilmCrawler(), adjudicator)
    media_id = await _big_media(repo, tmp_path)

    result = await handler.handle(_payload(media_id))

    assert result.success is True
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None
    assert (review.status, review.verdict) == (IdentityReviewStatus.PENDING, verdict)
    assert review.file_duration == 6000
    assert "actors_disjoint" in review.difference_reasons and "file_runtime" in review.difference_reasons
    assert {d["field"] for d in review.differences} >= {"actors", "runtime", "title"}
    # 元数据照常写库 (逐字段裁决照常进行), 标题已去掉番号与 ㊥.
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert result.result is not None and result.result.legacy_nfo is not None
    assert result.result.legacy_nfo.identity_held is True
    raw_nfo = meta.raw["local_nfo"]
    assert raw_nfo["title"] == "中文标题"
    if isinstance(adjudicator, IdentityFake):
        assert len(adjudicator.questions) == 1 and adjudicator.questions[0].file_duration_minutes == 100
        assert adjudicator.calls == []


@pytest.mark.asyncio
async def test_identity_yes_proceeds_and_clears_old_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _big_media(repo, tmp_path)
    await _handler(repo, resource_store, OtherFilmCrawler(), None).handle(_payload(media_id))
    assert (await repo.get_identity_review_by_media(media_id)) is not None

    result = await _handler(repo, resource_store, OtherFilmCrawler(), IdentityFake(SameFilm.YES)).handle(
        _payload(media_id)
    )

    assert result.result is not None and result.result.legacy_nfo is not None
    assert result.result.legacy_nfo.identity_held is False
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None
    assert (review.status, review.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.RECHECKED)


@pytest.mark.asyncio
async def test_small_difference_does_not_ask_identity(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    adjudicator = IdentityFake(SameFilm.NO)
    media_id = await _media(repo, tmp_path)

    await _handler(repo, resource_store, OnlineCrawler(), adjudicator).handle(_payload(media_id))

    assert adjudicator.questions == []
    assert adjudicator.calls == [[F.TITLE]]
    assert await repo.get_identity_review_by_media(media_id) is None


@pytest.mark.asyncio
async def test_no_llm_small_difference_not_held(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path)
    await _handler(repo, resource_store, OnlineCrawler(), None).handle(_payload(media_id))
    assert await repo.get_identity_review_by_media(media_id) is None


@pytest.mark.parametrize(
    ("nfo_release", "release", "source", "decided_source", "choice", "status"),
    [
        # 网上有实体日, 与旧 NFO 相差一年以上: 取实体日, 来源仍是网上, 另转人工审 (旧 NFO 不参与定值).
        ("2024-01-01", "2025-07-24", "dmm", "dmm", None, NfoReviewStatus.PENDING),
        # 网上有实体日, 相差不到一年: 取实体日, 规则定值.
        ("2025-03-01", "2025-07-24", "dmm", "dmm", NfoReviewChoice.ONLINE, NfoReviewStatus.LLM),
        # 网上只有配信日: 取网上 (旧 NFO 不是依据, 不再沿用), 来源仍是网上.
        ("2025-03-01", "2025-06-17", "dmm", "dmm", NfoReviewChoice.ONLINE, NfoReviewStatus.LLM),
        # 网上只有配信日且与旧 NFO 相差一年以上: 取网上, 转人工审.
        ("2024-01-01", "2025-06-17", "dmm", "dmm", None, NfoReviewStatus.PENDING),
    ],
)
def test_apply_import_release_ruled_by_rule(
    nfo_release: str,
    release: str,
    source: str,
    decided_source: str,
    choice: NfoReviewChoice | None,
    status: NfoReviewStatus,
) -> None:
    physical = "2025-07-24" if release == "2025-07-24" else None
    meta = AggregatedMetadata(
        number="ABC-123",
        release=release,
        release_physical=physical,
        release_digital="2025-06-17",
        field_sources={"release": source},
    )
    [comparison] = [
        c for c in reconcile(MediaMetadata(number="ABC-123", release=nfo_release), meta) if c.field is F.RELEASE
    ]

    outcome = apply_import(meta, [comparison], {}, min_confidence=0.8)

    assert meta.release == (physical or release)
    assert meta.field_sources["release"] == decided_source
    [review] = outcome.reviews
    # 规则定值没有大模型把握度; 相差一年以上的转人工审 (待审行), 值仍是网上的.
    assert (review.status, review.choice, review.confidence) == (status, choice, None)
    assert review.reason.startswith("规则:")
    assert outcome.pending == (1 if status is NfoReviewStatus.PENDING else 0)


class DatesCrawler:
    """同时给出实体发售日与配信日的网上来源 (javdb 位)."""

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {
                "number": "ABC-123",
                "title": "日本語タイトル",
                "release": "2025-07-24",
                "release_physical": "2025-07-24",
                "release_digital": "2025-06-17",
            }
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("nfo_release", "stored_release"),
    [("2025-06-17", "2025-07-24"), ("2025-07-24", "2025-07-24"), ("2024-01-01", "2025-07-24")],
    ids=["nfo_equals_digital", "nfo_equals_physical", "nfo_differs"],
)
async def test_release_never_goes_to_llm(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, nfo_release: str, stored_release: str
) -> None:
    # 旧 NFO 与网上相差一年以上 (nfo_differs): 值取网上, 另转人工审 (待审行), 不问大模型.
    expected_pending = ["release"] if nfo_release == "2024-01-01" else []
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    (video.parent / "ABC-123.nfo").write_text(
        f"<movie><num>ABC-123</num><title>ABC-123 日本語タイトル</title><premiered>{nfo_release}</premiered></movie>",
        encoding="utf-8",
    )
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    adjudicator = FakeAdjudicator(Choice.NFO)

    result = await _handler(repo, resource_store, DatesCrawler(), adjudicator).handle(_payload(media.id))

    assert result.success is True
    assert adjudicator.calls == []
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert (meta.release, meta.release_physical, meta.release_digital) == (stored_release, "2025-07-24", "2025-06-17")
    assert result.result is not None and result.result.legacy_nfo is not None
    assert result.result.legacy_nfo.pending_review == expected_pending


def test_difference_summary_includes_ruled_release() -> None:
    meta = AggregatedMetadata(number="ABC-123", release="2025-07-24", release_physical="2025-07-24")
    [release] = [
        c for c in reconcile(MediaMetadata(number="ABC-123", release="2020-01-01"), meta) if c.field is F.RELEASE
    ]
    assert release.verdict is Verdict.RULED
    assert difference_summary([release]) == [{"field": "release", "nfo": "2020-01-01", "online": "2025-07-24"}]


class BundleCrawler:
    """把同番号的合集当成了这部片."""

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "ABC-123", "title": "合集タイトル", "actors": ["别人"], "runtime": 1300, "studio": "合集社"}
        )


class SameFilmCrawler:
    """与 NFO 是同一部片 (演员与时长吻合)."""

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "ABC-123", "title": "日本語タイトル", "actors": ["演员甲"], "runtime": 100, "studio": "片商"}
        )


class MultiFactory:
    def __init__(self, crawlers: dict[str, object]) -> None:
        self._crawlers = crawlers

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return {name: crawler for name, crawler in self._crawlers.items() if name in set(names)}


@pytest.mark.asyncio
async def test_identity_no_reaggregates_with_nfo_consistent_sites(
    no_file_witness: None, repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """dmm 给的是合集, javdb / javbus 与 NFO 吻合: 判「不是」后只用后两者重新聚合, 不再待审; 被丢的 dmm 记入 excluded_sources、清掉其快照."""
    adjudicator = IdentityFake(SameFilm.NO)
    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory({"dmm": BundleCrawler(), "javdb": SameFilmCrawler(), "javbus": SameFilmCrawler()}),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,
    )
    media_id = await _big_media(repo, tmp_path)

    result = await handler.handle(_payload(media_id))

    assert result.success is True
    assert len(adjudicator.questions) == 1  # 第一轮问了身份; 重新聚合后差别不再大, 不再问
    assert await repo.get_identity_review_by_media(media_id) is None
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.runtime == 100 and meta.actors == ["演员甲"]
    # 被丢的 dmm 记入排除名单, 快照保留并打 _identity 标记 (不再删除); 一致的站点正常保留.
    assert set(meta.raw) >= {"javdb", "javbus", "local_nfo", "dmm"}
    assert meta.raw["dmm"]["_identity"]["state"] == "excluded"
    assert "dmm" not in current_sources(meta.raw)
    assert result.result is not None and result.result.legacy_nfo is not None
    assert result.result.legacy_nfo.identity_held is False
    assert "dmm" in [e.site for e in result.result.excluded_sources]
    # 字段审核理由里写明改用与丢弃的站点.
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=20)
    assert rows and all("已改用 javbus、javdb 的数据, 丢弃 dmm" in r.review.reason for r in rows)


@pytest.mark.asyncio
async def test_identity_no_with_single_consistent_site_still_holds(
    no_file_witness: None, repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    adjudicator = IdentityFake(SameFilm.NO)
    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory({"dmm": BundleCrawler(), "javdb": SameFilmCrawler()}),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,
    )
    media_id = await _big_media(repo, tmp_path)

    await handler.handle(_payload(media_id))

    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.verdict is IdentityVerdict.NO


@pytest.mark.asyncio
async def test_file_duration_evidence_decides_before_the_llm_is_asked(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """证据开启时 (主路径): 文件 100 分与旧 NFO 吻合、dmm 是 1300 分的合集 -> 站级核对直接排除 dmm, 不必问大模型, 也不留待审."""
    adjudicator = IdentityFake(SameFilm.NO)
    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory({"dmm": BundleCrawler(), "javdb": SameFilmCrawler(), "javbus": SameFilmCrawler()}),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,
    )
    media_id = await _big_media(repo, tmp_path)

    result = await handler.handle(_payload(media_id))

    assert result.success is True and result.result is not None
    assert adjudicator.questions == []
    assert result.result.witness is not None and result.result.witness.decision == "file"
    assert [e.site for e in result.result.excluded_sources] == ["dmm"]
    assert result.result.held_sources == []
    assert await repo.get_identity_review_by_media(media_id) is None
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.runtime == 100
    assert meta.raw["dmm"]["_identity"]["state"] == "excluded"


@pytest.mark.asyncio
async def test_held_with_legacy_nfo_import_and_llm_no_keeps_the_other_film_out_of_the_library(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """文件读不到时长 (证据定不下, javdb held), 旧 NFO 导入里大模型判「不是」: 另一部片的值不进库, 身份待审照出."""
    adjudicator = IdentityFake(SameFilm.NO)
    handler = _handler(repo, resource_store, OtherFilmCrawler(), adjudicator)
    media_id = await _big_media(repo, tmp_path, duration=None)

    result = await handler.handle(_payload(media_id))

    assert result.success is True and result.result is not None
    assert len(adjudicator.questions) == 1
    assert [e.site for e in result.result.held_sources] == ["javdb"]
    assert result.result.legacy_nfo is not None and result.result.legacy_nfo.identity_held is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.title != "日本語タイトル" and meta.runtime != 130
    assert meta.raw["javdb"]["_identity"]["state"] == "held"
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING and review.verdict is IdentityVerdict.NO


@pytest.mark.asyncio
async def test_held_with_legacy_nfo_import_and_llm_same_film_releases_the_held_sites(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """同样定不下, 但大模型判「是同一部」且把握够: 按全部站重新聚合, 解除 held, 站点的值照常进库."""
    adjudicator = IdentityFake(SameFilm.YES)
    handler = _handler(repo, resource_store, OtherFilmCrawler(), adjudicator)
    media_id = await _big_media(repo, tmp_path, duration=None)

    result = await handler.handle(_payload(media_id))

    assert result.success is True and result.result is not None
    assert result.result.held_sources == [] and result.result.witness is None
    assert result.result.legacy_nfo is not None and result.result.legacy_nfo.identity_held is False
    assert len(adjudicator.questions) == 1  # 解除 held 的那次判定就是旧 NFO 导入本身, 不重复问
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.raw["javdb"]["_identity"]["state"] == "released"
    assert await repo.get_identity_review_by_media(media_id) is None


def _force_assessment(monkeypatch: pytest.MonkeyPatch, *, large: bool) -> list[bool]:
    """把「差别大不大」钉死 (``large``), 返回每次比对原本的结论 (看第二次比对是不是也差别很大)."""
    import amane.handlers.scrape as scrape_module
    from amane.aggregate.reconcile import DifferenceAssessment

    original = scrape_module.assess_difference
    seen: list[bool] = []

    def fake(*args, **kwargs):
        seen.append(original(*args, **kwargs).large)
        return DifferenceAssessment(reasons=(DifferenceReason.ACTORS_DISJOINT,)) if large else DifferenceAssessment()

    monkeypatch.setattr(scrape_module, "assess_difference", fake)
    return seen


@pytest.mark.asyncio
async def test_held_second_import_with_a_large_difference_does_not_ask_identity_again(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """保持 held 时第二次导入 (扣掉 held 站后) 差别也很大: 身份只在试判时问一次, 结论沿用试判的「不是」."""
    _force_assessment(monkeypatch, large=True)
    adjudicator = IdentityFake(SameFilm.NO)
    handler = _handler(repo, resource_store, OtherFilmCrawler(), adjudicator)
    media_id = await _big_media(repo, tmp_path, duration=None)

    result = await handler.handle(_payload(media_id))

    assert result.success is True and result.result is not None
    assert len(adjudicator.questions) == 1
    assert [e.site for e in result.result.held_sources] == ["javdb"]
    assert result.result.legacy_nfo is not None and result.result.legacy_nfo.identity_held is True
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.verdict is IdentityVerdict.NO and review.reason.startswith("理由")


@pytest.mark.asyncio
async def test_held_is_not_released_without_an_explicit_same_film_answer(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """试判时差别不大、根本没问大模型: 不算「判为同一部」, held 不解除."""
    _force_assessment(monkeypatch, large=False)
    adjudicator = IdentityFake(SameFilm.YES)
    handler = _handler(repo, resource_store, OtherFilmCrawler(), adjudicator)
    media_id = await _big_media(repo, tmp_path, duration=None)

    result = await handler.handle(_payload(media_id))

    assert result.success is True and result.result is not None
    assert adjudicator.questions == []
    assert [e.site for e in result.result.held_sources] == ["javdb"]
    assert result.result.witness is not None and result.result.witness.decision == "held"
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.raw["javdb"]["_identity"]["state"] == "held"


@pytest.mark.asyncio
async def test_held_is_not_released_when_the_trial_does_not_settle_on_the_held_sites(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """javbus 与旧 NFO 同片、javdb 是另一部 (没有权威站, 两边平票): 重聚合里 javdb 仍是存疑, 大模型答「是」也不解除 held."""
    adjudicator = IdentityFake(SameFilm.YES)
    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory({"javdb": OtherFilmCrawler(), "javbus": SameFilmCrawler()}),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,
    )
    media_id = await _big_media(repo, tmp_path, duration=None)

    result = await handler.handle(_payload(media_id))

    assert result.success is True and result.result is not None
    assert result.result.witness is not None and result.result.witness.decision == "held"
    assert [e.site for e in result.result.held_sources] == ["javdb"]
    assert result.result.legacy_nfo is not None and result.result.legacy_nfo.identity_held is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and "別人" not in meta.actors and "别人" not in meta.actors


@pytest.mark.asyncio
async def test_held_then_narrowed_by_the_second_import_clears_held_and_witness(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """dmm / mgstage (两组权威) 给的是合集, javdb / javbus 与旧 NFO 同片, 读不到文件时长: 两组对两组, 证据定不下 (held).
    试判答「不是」, 第二次导入按 NFO 一致的两组窄化: held 与证据判定一并清掉, 合集的站转为排除; 身份只问一次."""
    adjudicator = IdentityFake(SameFilm.NO)
    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory(
            {
                "dmm": BundleCrawler(),
                "mgstage": BundleCrawler(),
                "javdb": SameFilmCrawler(),
                "javbus": SameFilmCrawler(),
            }
        ),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,
    )
    media_id = await _big_media(repo, tmp_path, duration=None)

    result = await handler.handle(_payload(media_id))

    assert result.success is True and result.result is not None
    assert len(adjudicator.questions) == 1
    assert result.result.held_sources == [] and result.result.witness is None
    assert {"dmm", "mgstage"} <= {e.site for e in result.result.excluded_sources}
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.runtime == 100
    assert meta.raw["dmm"]["_identity"]["state"] == "excluded"
    assert meta.raw["mgstage"]["_identity"]["state"] == "excluded"
    # 窄化后只剩与旧 NFO 吻合的站, 差别不再大: 没有身份待审.
    assert await repo.get_identity_review_by_media(media_id) is None


class FirstNoThenYes(IdentityFake):
    """第一次问身份答「不是」, 之后答「是」."""

    async def adjudicate_identity(self, number, conflicts, question) -> Adjudication:
        self.ruling = IdentityRuling(
            same_film=SameFilm.NO if not self.questions else SameFilm.YES, confidence=0.95, reason="理由"
        )
        return await super().adjudicate_identity(number, conflicts, question)


@pytest.mark.asyncio
async def test_narrowing_asks_identity_again_and_a_yes_answer_leaves_no_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复审员的探针: dmm / mgstage 给合集, javdb / javbus 与旧 NFO 同片, 读不到时长; 试判答「不是」, 窄化后重新问, 这次答「是」.
    端到端: 一共问了 2 次身份 (窄化后不沿用试判的答复), 最后没有待审."""
    _force_assessment(monkeypatch, large=True)
    adjudicator = FirstNoThenYes(SameFilm.NO)
    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory(
            {
                "dmm": BundleCrawler(),
                "mgstage": BundleCrawler(),
                "javdb": SameFilmCrawler(),
                "javbus": SameFilmCrawler(),
            }
        ),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,
    )
    media_id = await _big_media(repo, tmp_path, duration=None)

    result = await handler.handle(_payload(media_id))

    assert result.success is True and result.result is not None
    assert len(adjudicator.questions) == 2
    assert await repo.get_identity_review_by_media(media_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("reuse_identity", "expect_same_film"), [(True, SameFilm.NO), (False, SameFilm.YES)])
async def test_memo_identity_answer_is_reused_unless_narrowing_changed_the_sites(
    repo: Repository, resource_store: ResourceStore, reuse_identity: bool, expect_same_film: SameFilm
) -> None:
    """探针: 带试判答复 (身份「不是」) 的第二次比对, 默认沿用它; 窄化后 (``reuse_identity=False``) 差别仍然大就重新问, 这次答「是」."""
    from amane.aggregate.models import AggregatedMetadata
    from amane.handlers.legacy_nfo import JudgeMemo

    adjudicator = IdentityFake(SameFilm.YES)
    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory({}),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,
    )
    nfo = MediaMetadata.model_validate({"number": "ABC-123", "title": "NFO 标题", "actors": ["演员甲"], "runtime": 100})
    online = MediaMetadata.model_validate({"number": "ABC-123", "title": "別題", "actors": ["别人"], "runtime": 130})
    metadata = AggregatedMetadata(number="ABC-123", title="別題", actors=[FilmActor(name="别人")], runtime=130)
    memo = JudgeMemo(identity=IdentityRuling(same_film=SameFilm.NO, confidence=0.95, reason="试判"), finding=None)

    _, _, outcome = await handler._judge_against_nfo(
        "ABC-123", nfo, metadata, {"dmm": online.model_dump()}, 100 * 60, 0.8, memo=memo, reuse_identity=reuse_identity
    )

    assert len(adjudicator.questions) == (0 if reuse_identity else 1)
    assert outcome.memo is not None and outcome.memo.identity is not None
    assert outcome.memo.identity.same_film is expect_same_film


@pytest.mark.asyncio
async def test_narrow_merges_exclusions_uses_narrowed_raw_and_keeps_empty_reasons(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    from amane.aggregate.models import AggregateResult

    class SilentReasons(IdentityFake):
        async def adjudicate(self, number, conflicts):
            return {c.field: Ruling(choice=Choice.UNDECIDED, confidence=0, reason="") for c in conflicts}

    adjudicator = SilentReasons(SameFilm.NO)
    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory({}),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,
    )
    media_id = await _big_media(repo, tmp_path)
    media = await repo.get_media_file(media_id)
    assert media is not None

    def snap(crawler_meta: dict) -> dict:
        return MediaMetadata.model_validate(crawler_meta).model_dump()

    bundle = snap({"number": "ABC-123", "title": "合集タイトル", "actors": ["别人"], "runtime": 1300})
    same = snap({"number": "ABC-123", "title": "日本語タイトル", "actors": ["演员甲"], "runtime": 100})
    result = AggregateResult(
        metadata=AggregatedMetadata(
            number="ABC-123", title="合集タイトル", actors=[FilmActor(name="别人")], runtime=1300
        ),
        field_sources={},
        failed_sites=[],
        sites_queried=[],
        raw={"dmm": bundle, "javdb": same, "javbus": same},
        log="",
        excluded_sources=[
            {"site": "earlier", "conflicts_with": ["javdb"], "dimensions": ["date"], "needs_review": False}
        ],
    )

    async def narrow(sites: set[str], raw: dict[str, dict]) -> AggregateResult:
        return AggregateResult(
            metadata=AggregatedMetadata(
                number="ABC-123", title="日本語タイトル", actors=[FilmActor(name="演员甲")], runtime=100
            ),
            field_sources={},
            failed_sites=[],
            sites_queried=[],
            raw={k: v for k, v in raw.items() if k in sites},
            log="",
            excluded_sources=[
                {"site": "second", "conflicts_with": ["javdb"], "dimensions": ["title"], "needs_review": False}
            ],
        )

    summary = await handler._import_legacy_nfo(
        "ABC-123", media.path, result, 100 * 60, min_confidence=0.8, narrow=narrow
    )

    assert not isinstance(summary, str)
    _, outcome = summary
    # 两次的排除记录都在, 被丢的 dmm 也记入; 库里的快照只含一致的站 (+ NFO), 不含 dmm.
    assert [e["site"] for e in result.excluded_sources] == ["earlier", "second", "dmm"]
    assert set(result.raw) == {"javdb", "javbus", "local_nfo"}
    # 标题仍冲突且没有裁决理由: 理由保持空, 不只剩一句「已改用…」.
    assert outcome.reviews and all(r.reason == "" for r in outcome.reviews)


@pytest.mark.asyncio
async def test_narrow_votes_with_identity_excluded_sites_and_passes_their_snapshots_unmarked(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """窄化重聚合按全部快照投票: 被站级核对排除的站 (identity_raw) 也算「与旧 NFO 一致」的票, 交给重聚合的缓存不带 _identity 标记."""
    from amane.aggregate.models import AggregateResult
    from amane.aggregate.stale import IDENTITY_MARK, identity_mark

    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory({}),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=IdentityFake(SameFilm.NO),
    )
    media_id = await _big_media(repo, tmp_path)
    media = await repo.get_media_file(media_id)
    assert media is not None

    def snap(meta: dict) -> dict:
        return MediaMetadata.model_validate(meta).model_dump()

    bundle = snap({"number": "ABC-123", "title": "合集タイトル", "actors": ["别人"], "runtime": 1300})
    same = snap({"number": "ABC-123", "title": "日本語タイトル", "actors": ["演员甲"], "runtime": 100})
    marked = {**same, IDENTITY_MARK: identity_mark("excluded", "2026-12-11T00:00:00+00:00")}
    result = AggregateResult(
        metadata=AggregatedMetadata(
            number="ABC-123", title="合集タイトル", actors=[FilmActor(name="别人")], runtime=1300
        ),
        field_sources={},
        failed_sites=[],
        sites_queried=[],
        raw={"dmm": bundle, "javdb": same},
        log="",
        identity_raw={"javbus": marked},
    )
    seen: dict[str, dict] = {}

    async def narrow(sites: set[str], raw: dict[str, dict]) -> AggregateResult:
        seen.update(raw)
        return AggregateResult(
            metadata=AggregatedMetadata(
                number="ABC-123", title="日本語タイトル", actors=[FilmActor(name="演员甲")], runtime=100
            ),
            field_sources={},
            failed_sites=[],
            sites_queried=[],
            raw={k: v for k, v in raw.items() if k in sites},
            log="",
        )

    summary = await handler._import_legacy_nfo(
        "ABC-123", media.path, result, 100 * 60, min_confidence=0.8, narrow=narrow
    )

    assert not isinstance(summary, str)
    assert {"dmm", "javdb", "javbus"} <= set(seen)
    assert all(IDENTITY_MARK not in v for v in seen.values())
    assert "dmm" in {e["site"] for e in result.excluded_sources}


@pytest.mark.asyncio
async def test_narrow_clears_rescue_adoption_from_the_task_result(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """窄化重聚合不跑第三段: 被丢掉的兜底字段不能继续显示为「已采用」."""
    from amane.aggregate.models import AggregateResult

    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory({}),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig()),
        adjudicator=IdentityFake(SameFilm.NO),
    )
    media_id = await _big_media(repo, tmp_path)
    media = await repo.get_media_file(media_id)
    assert media is not None
    bundle = MediaMetadata.model_validate(
        {"number": "ABC-123", "title": "合集タイトル", "actors": ["别人"], "runtime": 1300}
    ).model_dump()
    same = MediaMetadata.model_validate(
        {"number": "ABC-123", "title": "日本語タイトル", "actors": ["演员甲"], "runtime": 100}
    ).model_dump()
    result = AggregateResult(
        metadata=AggregatedMetadata(
            number="ABC-123", title="合集タイトル", actors=[FilmActor(name="别人")], runtime=1300
        ),
        field_sources={},
        failed_sites=[],
        sites_queried=[],
        raw={"dmm": bundle, "javdb": same, "javbus": same},
        log="",
        rescue_sources=["wayback_dmm"],
        rescue_accepted=["wayback_dmm"],
        rescue_fields={"plot": ["wayback_dmm"]},
        rescue_report=[{"site": "wayback_dmm", "key": "wayback_dmm", "status": "accepted", "fields": ["plot"]}],
        rescue_notes=[{"kind": "single_source", "field": "plot", "sites": ["wayback_dmm"], "values": {}}],
    )

    async def narrow(sites: set[str], raw: dict[str, dict]) -> AggregateResult:
        return AggregateResult(
            metadata=AggregatedMetadata(
                number="ABC-123", title="日本語タイトル", actors=[FilmActor(name="演员甲")], runtime=100
            ),
            field_sources={},
            failed_sites=[],
            sites_queried=[],
            raw={k: v for k, v in raw.items() if k in sites},
            log="",
        )

    summary = await handler._import_legacy_nfo(
        "ABC-123", media.path, result, 100 * 60, min_confidence=0.8, narrow=narrow
    )
    assert not isinstance(summary, str)
    assert result.rescue_accepted == [] and result.rescue_fields == {} and result.rescue_notes == []
    assert [(e["status"], e["fields"], e["reason"]) for e in result.rescue_report] == [("unused", [], "narrowed")]


@pytest.mark.asyncio
async def test_narrow_still_held_identity_with_empty_reason_names_dropped_sites(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """重新聚合后仍判「不是」且模型没给理由: 身份待审理由里仍写明改用与丢弃的站点, 与 NARROWED 标记一起可见."""
    from amane.aggregate.models import AggregateResult

    adjudicator = IdentityFake(SameFilm.NO)
    adjudicator.ruling = IdentityRuling(same_film=SameFilm.NO, confidence=0.95, reason="")
    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory({}),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,
    )
    media_id = await _big_media(repo, tmp_path)
    media = await repo.get_media_file(media_id)
    assert media is not None
    bundle_meta = {
        "number": "ABC-123",
        "title": "合集タイトル",
        "actors": ["别人"],
        "runtime": 1300,
        "studio": "合集社",
    }
    bundle = MediaMetadata.model_validate(bundle_meta).model_dump()
    same = MediaMetadata.model_validate(
        {"number": "ABC-123", "title": "日本語タイトル", "actors": ["演员甲"], "runtime": 100, "studio": "片商"}
    ).model_dump()

    def bundled(raw: dict[str, dict]) -> AggregateResult:
        return AggregateResult(
            metadata=AggregatedMetadata(
                number="ABC-123", title="合集タイトル", actors=[FilmActor(name="别人")], runtime=1300, studio="合集社"
            ),
            field_sources={},
            failed_sites=[],
            sites_queried=[],
            raw=raw,
            log="",
        )

    result = bundled({"dmm": bundle, "javdb": same, "javbus": same})

    async def narrow(sites: set[str], raw: dict[str, dict]) -> AggregateResult:
        return bundled({k: v for k, v in raw.items() if k in sites})

    summary = await handler._import_legacy_nfo(
        "ABC-123", media.path, result, 100 * 60, min_confidence=0.8, narrow=narrow
    )

    assert not isinstance(summary, str)
    _, outcome = summary
    assert outcome.identity is not None and "narrowed" in outcome.identity.difference_reasons
    assert outcome.identity.reason == "已改用 javbus、javdb 的数据, 丢弃 dmm"


@pytest.mark.asyncio
async def test_scrape_path_request_failure_does_not_matter_for_actors_decided_by_online_list(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    class Failing:
        async def adjudicate(self, number, conflicts):
            return {c.field: Ruling(choice=Choice.UNDECIDED, confidence=0, failed=True) for c in conflicts}

    handler = ScrapeHandler(
        repo=repo,
        factory=MultiFactory({}),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=Failing(),
    )
    # 旧 NFO 的「乙」另两个站也写了 (两个站点组写过, 不触发 Q178 筛选), 且网上名单不包含它 (不是「网上多出几位」, 规则 1b 不适用).
    nfo = MediaMetadata.model_validate({"number": "ABC-123", "actors": ["甲", "乙"]})
    online = MediaMetadata.model_validate({"number": "ABC-123", "actors": ["甲", "丙"]})
    other = MediaMetadata.model_validate({"number": "ABC-123", "actors": ["甲", "乙"]})
    meta = AggregatedMetadata(number="ABC-123", actors=[FilmActor(name="甲"), FilmActor(name="丙")])

    _, _, outcome = await handler._judge_against_nfo(
        "ABC-123",
        nfo,
        meta,
        {"javdb": online.model_dump(), "javbus": other.model_dump(), "javlibrary": other.model_dump()},
        None,
        0.8,
    )

    # 网上有名单: 演员按网上定 (规则裁决, 不问模型), 模型请求失败与它无关 (用户 12-17 定, 旧 NFO 不作依据).
    [review] = outcome.reviews
    assert review.field is F.ACTORS and review.status is NfoReviewStatus.LLM and review.choice is NfoReviewChoice.ONLINE
    assert "旧 NFO 不作依据" in review.reason and review.reason.startswith("兜底规则:")
    assert [a.name for a in meta.actors] == ["甲", "丙"]


def test_imported_directors_drop_placeholders_like_the_aggregate_path() -> None:
    from amane.enums import MetadataField
    from amane.handlers.legacy_nfo import set_field

    meta = AggregatedMetadata(number="X-1")
    meta.studio = "Moodyz"
    set_field(meta, MetadataField.DIRECTORS, ["監督 不明", "----", "moodyz", "X", "前田文豪"])

    assert meta.directors == ["X", "前田文豪"]


@pytest.mark.asyncio
async def test_rescrape_reuses_kept_ruling_and_readjudicate_asks_again(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    import json
    import sqlite3

    from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    from amane.llm.adjudicator import LLMAdjudicator
    from amane.llm.rulings import CallSignature, RulingStore

    calls: list[int] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(1)
        body = {"rulings": [{"field": "title", "choice": "nfo", "confidence": 0.9, "reason": "译文"}]}
        return ModelResponse(parts=[TextPart(json.dumps(body, ensure_ascii=False))])

    db = tmp_path / "llm_rulings.db"
    store = RulingStore(db)
    adjudicator = LLMAdjudicator(FunctionModel(respond), rate_limit=1000)
    adjudicator.keep_rulings(store, CallSignature(model="test/m"))
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(OnlineCrawler()),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        adjudicator=adjudicator,
    )
    media_id = await _media(repo, tmp_path)
    try:
        assert (await handler.handle(_payload(media_id))).success
        # 同样的输入再刮: 复用留存的答复, 不再问模型.
        assert (await handler.handle(_payload(media_id))).success
        assert len(calls) == 1
        # 强制重新裁决: 照常问, 新答复追加, 旧的保留并标为被取代.
        forced = _payload(media_id).model_copy(update={"readjudicate": True})
        assert (await handler.handle(forced)).success
        assert len(calls) == 2
    finally:
        await store.close()

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT id, media_file_id, metadata_id, superseded_by FROM rulings ORDER BY id").fetchall()
    finally:
        conn.close()
    assert [(r[1], r[2]) for r in rows] == [(media_id, meta.id), (media_id, meta.id)]
    assert rows[0][3] == rows[1][0] and rows[1][3] is None


@pytest.mark.asyncio
async def test_released_held_sites_stay_released_on_the_next_rescrape_by_number(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """大模型确认同一部而解除 held 后留下记录: 之后按条目重刮 (不带文件载荷) 不再 held、不再出待审, 库里的值也不被清."""
    adjudicator = IdentityFake(SameFilm.YES)
    handler = _handler(repo, resource_store, OtherFilmCrawler(), adjudicator)
    media_id = await _big_media(repo, tmp_path, duration=None)
    first = await handler.handle(_payload(media_id))
    assert first.result is not None and first.result.held_sources == []
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.raw["javdb"]["_identity"]["state"] == "released"
    await repo.update_media_file(media_id, metadata_id=meta.id)
    title = meta.title

    again = await _handler(repo, resource_store, OtherFilmCrawler(), None).handle(
        ScrapePayload(number="ABC-123", content_type=ContentType.CENSORED, use_cache=set())
    )

    assert again.result is not None
    assert again.result.held_sources == []
    assert again.result.witness is None  # 放行过的站当支持方, 没有对立站, 旧 NFO 的证据不再起作用
    after = await repo.get_metadata_by_number("ABC-123")
    assert after is not None and after.title == title
    assert after.raw["javdb"]["_identity"]["state"] == "released"
    assert after.raw["javdb"]["_identity"]["dims"]  # 重新取到后记录仍在 (再刮一次也不会变回 held)
    assert (await repo.get_identity_review_by_media(media_id)) is None


@pytest.mark.asyncio
async def test_low_confidence_same_film_answer_does_not_release_held(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """把握 0.6 虽过了字段裁决的门槛, 但不够解除 held (门槛是 max(min_confidence, 0.8))."""
    adjudicator = IdentityFake(SameFilm.YES, confidence=0.6)
    handler = _handler(repo, resource_store, OtherFilmCrawler(), adjudicator)
    media_id = await _big_media(repo, tmp_path, duration=None)

    result = await handler.handle(_payload(media_id))

    assert result.result is not None
    assert [e.site for e in result.result.held_sources] == ["javdb"]


class PlotCrawler:
    def __init__(self, plot: str) -> None:
        self.plot = plot

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "ABC-123", "title": "日本語タイトル", "studio": "片商", "actors": ["演员甲"], "plot": self.plot}
        )


async def _masked_nfo_media(repo: Repository, tmp_path: Path) -> int:
    media_id = await _media(repo, tmp_path)
    nfo = tmp_path / "ABC-123" / "ABC-123.nfo"
    nfo.write_text(NFO.replace("<plot>旧简介</plot>", "<plot>在电车上被痴●的少女。</plot>"), encoding="utf-8")
    return media_id


@pytest.mark.asyncio
async def test_masked_nfo_plot_takes_online_when_japanese_restorable(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """旧 NFO 简介带打码、网上日文简介的打码都能还原: 不问大模型, 选网上 (随后还原, 有翻译器时重译)."""
    adjudicator = FakeAdjudicator(Choice.NFO)
    handler = _handler(repo, resource_store, PlotCrawler("痴●電車で少女が…"), adjudicator)

    await handler.handle(_payload(await _masked_nfo_media(repo, tmp_path)))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert meta.plot == "痴漢電車で少女が…"
    assert meta.field_sources["plot"] == "javdb"
    assert F.PLOT not in {f for call in adjudicator.calls for f in call}
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    [plot] = [r.review for r in rows if r.review.field is F.PLOT]
    assert (plot.status, plot.choice) == (NfoReviewStatus.LLM, NfoReviewChoice.ONLINE)
    assert plot.reason.startswith(AUTO_RULE_PREFIX) and "重译" in plot.reason


@pytest.mark.asyncio
async def test_masked_nfo_plot_waits_for_review_when_japanese_ambiguous(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """网上日文简介还有定不下的打码 (J● 可以是 JK/JC/JS): 留待人工, 期间沿用 NFO, 不问大模型."""
    adjudicator = FakeAdjudicator(Choice.ONLINE)
    handler = _handler(repo, resource_store, PlotCrawler("J●のお姉さんが…"), adjudicator)

    await handler.handle(_payload(await _masked_nfo_media(repo, tmp_path)))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert meta.plot == "在电车上被痴●的少女。"
    assert F.PLOT not in {f for call in adjudicator.calls for f in call}
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    [plot] = [r.review for r in rows if r.review.field is F.PLOT]
    assert (plot.status, plot.choice, plot.confidence) == (NfoReviewStatus.PENDING, None, None)
    assert "1 处打码定不下" in plot.reason


@pytest.mark.asyncio
async def test_masked_nfo_plot_rule_off_when_unmask_disabled(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """关闭打码还原: 不套这条规则, 简介照旧交给大模型 (简介不在 order_fields 里时)."""
    adjudicator = FakeAdjudicator(Choice.NFO)
    handler = ScrapeHandler(
        repo=repo,
        factory=Factory(PlotCrawler("痴●電車で少女が…")),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[]), unmask=UnmaskConfig(enabled=False)),
        adjudicator=adjudicator,
    )

    await handler.handle(_payload(await _masked_nfo_media(repo, tmp_path)))

    assert F.PLOT in {f for call in adjudicator.calls for f in call}
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.plot == "在电车上被痴●的少女。"


@pytest.mark.asyncio
@pytest.mark.parametrize("amane_wrote_it", [True, False])
async def test_own_output_nfo_is_not_recorded_as_a_legacy_snapshot(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, amane_wrote_it: bool
) -> None:
    """成果清单里该 NFO 当前就是同哈希的 Amane 写入: 导入照常用它比对, 但不记旧 NFO 快照, 只记 ``own_output`` 尝试; 不是 Amane 写的才记快照."""
    from pathlib import Path as _P

    from amane.aggregate.models import AggregateResult, ObservationCollector
    from amane.library import outputs

    store = outputs.OutputsStore(tmp_path / "_data" / "outputs.db")
    store.version_source = lambda: "test-version"
    previous = outputs.set_outputs(store)
    try:
        handler = ScrapeHandler(
            repo=repo,
            factory=MultiFactory({}),
            resource_store=resource_store,
            pipeline_config=HotSettings(nfo_import=NfoImportConfig(order_fields=[])),
        )
        media_id = await _big_media(repo, tmp_path)
        media = await repo.get_media_file(media_id)
        assert media is not None
        if amane_wrote_it:
            nfo = _P(media.path).with_suffix(".nfo")
            outputs.record_write(nfo, kind=outputs.OutputKind.NFO, library_root=tmp_path, existed=False)
        result = AggregateResult(
            metadata=AggregatedMetadata(number="ABC-123", title="日本語タイトル", runtime=100),
            field_sources={},
            failed_sites=[],
            sites_queried=[],
            raw={},
            log="",
        )
        collector = ObservationCollector()
        summary = await handler._import_legacy_nfo(
            "ABC-123", media.path, result, 100 * 60, min_confidence=0.8, collector=collector
        )
        assert not isinstance(summary, str)
        keys = [o.key for o in collector.observations]
        reasons = [a.reason for a in collector.attempts]
        assert (keys, reasons) == (([], ["own_output"]) if amane_wrote_it else (["local_nfo"], []))
    finally:
        outputs.set_outputs(previous)
        store.close()


def test_legacy_only_actors_without_any_online_cast_are_left_empty_and_marked_unknown() -> None:
    """网上完全没有演员: 旧 NFO 的人不写进名单 (旧 NFO 不是可靠来源), 名单留空并标「演员不详」, 不留待审行 (用户 12-17 定)."""
    meta = AggregatedMetadata(number="ABC-123")
    outcome = apply_import(meta, [compare_field(F.ACTORS, ["乙", "甲"], None)], {}, min_confidence=0.8)
    assert meta.actors == [] and F.ACTORS.value not in meta.field_sources
    assert outcome.reviews == [] and outcome.field_notes == {"actors": ["actors_unknown"]}


def test_alias_equal_actor_list_keeps_the_online_site_as_source() -> None:
    """别名归一后与网上同一批人 (规则 1): 值取旧 NFO 的写法, 来源仍记网上的站, 不记 local_nfo."""
    meta = AggregatedMetadata(
        number="ABC-123", actors=[FilmActor(name="新名", gender=ActorGender.FEMALE)], field_sources={"actors": "dmm"}
    )
    rule = Ruling(
        choice=Choice.NFO,
        confidence=1.0,
        rule=True,
        reason=f"{AUTO_RULE_PREFIX} 演员别名表认为两边是同一批人 (旧名 = 新名), 保留 NFO",
    )
    apply_import(
        meta, [compare_field(F.ACTORS, ["旧名"], ["新名"], {"dmm": ["新名"]})], {F.ACTORS: rule}, min_confidence=0.8
    )
    assert meta.field_sources["actors"] == "dmm"
    # 别的规则 / 大模型选了旧 NFO: 仍记旧 NFO.
    meta = AggregatedMetadata(number="ABC-123", field_sources={"actors": "dmm"})
    apply_import(
        meta,
        [compare_field(F.ACTORS, ["旧名"], ["别人"], {"dmm": ["别人"]})],
        {F.ACTORS: _ruling(Choice.NFO)},
        min_confidence=0.8,
    )
    assert meta.field_sources["actors"] == "local_nfo"
