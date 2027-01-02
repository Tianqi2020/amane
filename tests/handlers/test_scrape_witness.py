"""用户文件的证据经 ScrapeHandler: MOON-003 (总集编 vs 单体片) 的三种情形、held 的库值处理、被排除快照的保留."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate.stale import current_sources
from amane.config import HotSettings, NfoImportConfig
from amane.db.repo_types import WriteMode
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.parsing import ContentType
from tests.aggregate.moon_data import NUMBER, lunatics, with_extras, yonaka
from tests.handlers.test_source_identity import Crawler, Factory

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

SITES = ["dmm", "r18dev", "javlibrary", "javbus", "javdb"]
NFO = f"""<?xml version="1.0" encoding="UTF-8"?>
<movie><num>{NUMBER}</num><title>{yonaka().title}</title><runtime>147</runtime><premiered>2021-12-10</premiered>
<actor><name>松本いちか</name></actor></movie>
"""


def _hot(*, auto_nfo: bool = False) -> HotSettings:
    hot = HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=auto_nfo))
    hot.scraping.content_routes[ContentType.CENSORED] = list(SITES)
    return hot


def _handler(repo: Repository, store: ResourceStore, data: dict[str, Any], hot: HotSettings | None = None):
    return ScrapeHandler(
        repo=repo,
        factory=Factory({site: Crawler(meta) for site, meta in data.items()}),
        resource_store=store,
        pipeline_config=hot or _hot(),
        adjudicator=None,
    )


def _all_sites() -> dict[str, Any]:
    fat = lunatics(series="LUNATICSシリーズ", release_physical="2023-07-14")
    return {
        "dmm": with_extras(fat, "dmm"),
        "r18dev": with_extras(fat, "r18dev"),
        "javlibrary": with_extras(yonaka(), "javlibrary"),
        "javbus": with_extras(yonaka(), "javbus"),
        "javdb": with_extras(yonaka(), "javdb"),
    }


async def _bound_file(repo: Repository, tmp_path: Path, *, minutes: float = 147, nfo: str | None = NFO) -> int:
    """绑定到条目的文件 + 文件旁的旧 NFO; 条目里已有一份被总集编污染的旧值 (release 取自 dmm, 没锁)."""
    video = tmp_path / NUMBER / f"{NUMBER}.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    if nfo is not None:
        (video.parent / f"{NUMBER}.nfo").write_text(nfo, encoding="utf-8")
    meta = await repo.upsert_metadata(
        number=NUMBER,
        content_type=ContentType.CENSORED,
        release="2023-07-14",
        release_digital="2023-07-14",
        scores={"dmm": 9.34},
        external_ids={"dmm": "moon00003"},
        source_urls={"dmm": "http://dmm/moon00003"},
        field_sources={"release": "dmm"},
        raw={"dmm": lunatics().model_dump(), "r18dev": lunatics().model_dump()},
    )
    media = await repo.create_media_file(library_id=1, path=str(video), duration=minutes * 60, metadata_id=meta.id)
    assert media.id is not None
    return media.id


def _by_number() -> ScrapePayload:
    return ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, use_cache=set())


@pytest.mark.asyncio
async def test_moon003_rescrape_by_number_uses_file_evidence_and_keeps_snapshots(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """情形 1: 三个聚合站站在旧 NFO 一边, 文件 147 分 vs 总集编 2317 分: dmm / r18dev 排除, release 不再取到 2023-07-14."""
    media_id = await _bound_file(repo, tmp_path)

    result = await _handler(repo, resource_store, _all_sites()).handle(_by_number())

    assert result.success and result.result is not None
    assert {e.site for e in result.result.excluded_sources} == {"dmm", "r18dev"}
    assert result.result.witness is not None and result.result.witness.decision == "duration"
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert meta.release == "2021-12-10" and meta.release_digital is None
    assert meta.series is None
    assert set(meta.scores) == {"javlibrary", "javbus", "javdb"}
    assert set(meta.external_ids) == {"javlibrary", "javbus", "javdb"}
    assert not any("dmm" in url or "r18dev" in url for url in [*meta.poster_urls, *meta.thumb_urls])
    # 快照保留并打标, 证据读取跳过它们.
    assert meta.raw["dmm"]["_identity"]["state"] == "excluded"
    assert set(current_sources(meta.raw)) == {"javlibrary", "javbus", "javdb"}
    # 文件时长印证: 没有待审, 不挡整理.
    review = await repo.get_identity_review_by_media(media_id)
    assert review is None


@pytest.mark.asyncio
async def test_manual_lock_counts_as_user_strength_and_locked_values_are_the_evidence_without_nfo(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """用户手改并锁定了标题 / 演员 / 片长 (没有旧 NFO): 锁定值当证据; 和所有来源都对不上时不排除, 只记存疑 (Q591); 锁定字段本身不被覆盖."""
    await _bound_file(repo, tmp_path, nfo=None)
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title=yonaka().title, actors=["松本いちか"], runtime=147)
    data = {k: v for k, v in _all_sites().items() if k in ("dmm", "r18dev")}

    result = await _handler(repo, resource_store, data).handle(_by_number())

    assert result.result is not None and result.result.witness is not None
    assert result.result.witness.decision == "unmatched"
    assert result.result.excluded_sources == []
    assert {e.site for e in result.result.disputed_sources} == {"dmm", "r18dev"}
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None and after.title == yonaka().title and after.runtime == 147


@pytest.mark.asyncio
async def test_without_any_witness_nothing_changes(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """没有文件 / 旧 NFO / 锁: 证据不参与, 站与站之间的核对照旧 (dmm + r18dev 单锚, 聚合站只记存疑)."""
    await repo.upsert_metadata(number=NUMBER, content_type=ContentType.CENSORED)

    result = await _handler(repo, resource_store, _all_sites()).handle(_by_number())

    assert result.result is not None
    assert result.result.witness is None and result.result.held_sources == []
    assert result.result.excluded_sources == []
    assert {e.site for e in result.result.disputed_sources} == {"javlibrary", "javbus", "javdb"}


@pytest.mark.asyncio
async def test_manual_correction_overrides_the_old_nfo_in_the_witness(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """旧 NFO 是 A (YONAKA), 用户手改并锁定成了 B (LUNATICS): 比对视图以手改值为准, 不能拿旧 NFO 的 A 去排除 B 的站."""
    await _bound_file(repo, tmp_path, minutes=2317)  # 文件旁的旧 NFO 是 YONAKA (已过时), 文件时长是总集编的
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.update_metadata(
        meta.id,
        mode=WriteMode.MANUAL,
        title=lunatics().title,
        actors=[a if isinstance(a, str) else a.name for a in lunatics().actors],
        runtime=lunatics().runtime,
    )

    result = await _handler(repo, resource_store, _all_sites()).handle(_by_number())

    assert result.result is not None
    # 文件 2317 分与 dmm 组吻合: 时长吻合的权威站是已确认锚 (A4), 扎堆的 javlibrary / javbus / javdb (差很远) 照排, 不论证据怎么说.
    assert {e.site for e in result.result.excluded_sources} == {"javlibrary", "javbus", "javdb"}
    assert result.result.duration_relations["dmm"] == "match" and result.result.duration_relations["javdb"] == "far"
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None and after.title == lunatics().title and after.runtime == 2317


# ---- 审核页三个动作各自让下一次刮削得出什么 (动作本身的 API 效果见 tests/api/test_identity_reviews.py) ----


@pytest.mark.asyncio
async def test_old_nfo_disagreeing_with_the_sites_does_not_judge_identity(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """(A1) 文件旁的旧 NFO 与网上各站不是同一部: 旧 NFO 不进证据, 不排除站、不 held、不产生身份待审; 值取网上的."""
    media_id = await _bound_file(repo, tmp_path, minutes=0)  # 读不到文件时长: 只剩旧 NFO 可比
    await repo.update_media_file(media_id, duration=None)
    data = {site: with_extras(lunatics(), site) for site in SITES}

    result = await _handler(repo, resource_store, data).handle(_by_number())

    assert result.success and result.result is not None
    assert result.result.excluded_sources == [] and result.result.held_sources == []
    assert result.result.witness is None
    assert await repo.get_identity_review_by_media(media_id) is None
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.title == lunatics().title


@pytest.mark.asyncio
async def test_build_file_witness_ignores_the_nfo_next_to_the_file(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """(A1) ``build_file_witness`` 不读文件旁的 NFO, 也不读库里 raw 的 ``local_nfo``: 没有手改锁定值时视图为空."""
    from amane.handlers.file_witness import build_file_witness

    media_id = await _bound_file(repo, tmp_path)
    media = await repo.get_media_file(media_id)
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.update_metadata(meta.id, raw={**meta.raw, "local_nfo": yonaka().model_dump()})

    witness = await build_file_witness(
        repo,
        number=NUMBER,
        variant="",
        bound=media,
        copy_seconds=147 * 60,
        duration_percent=10.0,
        duration_minutes=5.0,
    )

    assert witness is not None
    assert witness.view is None and witness.released == {}
    assert witness.file_duration is not None


# ---- 放行记录 (没有旧 NFO: 文件片长 + 用户在审核页选「是网上那部」) ----


async def _excluded_by_duration_with_review(repo: Repository, resource_store: ResourceStore, tmp_path: Path):
    """文件 147 分、没有旧 NFO: dmm / r18dev (总集编 2317 分) 被文件片长排除. 另记一条身份待审 (站点是否换了片的核对要靠它重开). 返回 (media_id, review_id, data)."""
    from amane.db.models import IdentityVerdict
    from amane.handlers.identity import _SOURCE_CONFLICT

    media_id = await _bound_file(repo, tmp_path, nfo=None)
    data = _all_sites()
    first = await _handler(repo, resource_store, data).handle(_by_number())
    assert first.result is not None and {e.site for e in first.result.excluded_sources} == {"dmm", "r18dev"}
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.hold_identity(
        media_id,
        meta.id,
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="用户要确认 dmm / r18dev 是不是这部片",
        file_duration=147 * 60,
        difference_reasons=[_SOURCE_CONFLICT],
        differences=[{"site": "dmm", "field": "runtime"}, {"site": "r18dev", "field": "runtime"}],
    )
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.id is not None
    return media_id, review.id, data


async def _release(repo: Repository, review_id: int) -> None:
    from amane.db.models import IdentityResolution

    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.resolve_identity(review_id, IdentityResolution.ONLINE)
    await repo.release_held_snapshots(meta.id, reason="用户选了是网上那部", include_excluded=True)


@pytest.mark.asyncio
async def test_action_online_makes_the_next_scrape_use_the_online_sites_and_survives_a_third_scrape(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """用户选「是网上那部」放行后, 即使文件片长对不上, 下一次刮削也用这些站; 第三次刮削放行记录仍有效."""
    media_id, review_id, data = await _excluded_by_duration_with_review(repo, resource_store, tmp_path)
    await _release(repo, review_id)

    for _ in range(2):
        again = await _handler(repo, resource_store, data).handle(_by_number())
        assert again.result is not None
        assert "dmm" not in {e.site for e in again.result.excluded_sources}
        assert "r18dev" not in {e.site for e in again.result.excluded_sources}
        after = await repo.get_metadata_by_number(NUMBER)
        assert after is not None
        mark = after.raw["dmm"]["_identity"]
        assert mark["state"] == "released" and mark["dims"]
    assert (await repo.get_identity_review_by_media(media_id)) is not None  # 待审记录还在 (已处理)


@pytest.mark.asyncio
async def test_released_mark_is_dropped_when_the_site_content_changed(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """放行后站点改版 (内容指纹变了): 记录不带过去, 下一次照常按文件片长核对 (又被排除)."""
    _media_id, review_id, data = await _excluded_by_duration_with_review(repo, resource_store, tmp_path)
    await _release(repo, review_id)
    changed = {
        site: with_extras(lunatics(runtime=2000, title=str(lunatics().title) + "【改版】"), site)
        for site in ("dmm", "r18dev")
    }
    data = {**data, **changed}

    again = await _handler(repo, resource_store, data).handle(_by_number())

    assert again.result is not None and {"dmm", "r18dev"} <= set(again.result.released_invalid)
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None and after.raw["dmm"]["_identity"]["state"] == "excluded"


@pytest.mark.asyncio
async def test_release_invalidated_by_a_different_film_reopens_the_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """放行后站点换成了另一部片 (比对维度冲突): 放行失效, 「是网上那部」的选择不再成立, 待审转回待确认."""
    from amane.db.models import IdentityReviewStatus

    media_id, review_id, data = await _excluded_by_duration_with_review(repo, resource_store, tmp_path)
    await _release(repo, review_id)
    other_film = {site: with_extras(yonaka(), site) for site in data}

    again = await _handler(repo, resource_store, other_film).handle(_by_number())

    assert again.result is not None and again.result.released_invalid
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING


@pytest.mark.asyncio
async def test_released_mark_of_the_main_entry_is_not_carried_to_a_variant_entry(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """同号的非主条目重刮时, 取 prior 要带 variant: 主条目 raw 里的放行标记不能搬过去."""
    _media_id, review_id, data = await _excluded_by_duration_with_review(repo, resource_store, tmp_path)
    await _release(repo, review_id)
    await repo.upsert_metadata(NUMBER, variant="2023", title="拆出的条目", release="2023-07-14")

    result = await _handler(repo, resource_store, data).handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, use_cache=set(), variant="2023")
    )

    assert result.success, result.error
    other = await repo.get_metadata_by_number(NUMBER, "2023")
    assert other is not None
    assert not any(
        isinstance(s, dict) and s.get("_identity", {}).get("state") == "released" for s in other.raw.values()
    )


@pytest.mark.asyncio
async def test_confirming_online_releases_disputed_snapshots_too(repo: Repository) -> None:
    """(fork, Q621) 存疑 (兜底没核实) 的快照: 确认「是网上那部」后一并放行, 不然这些值永远写不进、待审也不再出."""
    mark = {"state": "disputed", "at": "x", "site": "javlibrary"}
    meta = await repo.upsert_metadata(
        number=NUMBER, content_type=ContentType.CENSORED, raw={"javlibrary": {"title": "t", "_identity": mark}}
    )
    assert meta.id is not None
    assert await repo.release_held_snapshots(meta.id, reason="r") == []
    assert await repo.release_held_snapshots(meta.id, reason="r", include_excluded=True) == ["javlibrary"]
