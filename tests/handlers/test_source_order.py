"""来源顺序: 旧 NFO 冲突按顺序定值 (不问大模型)、标题与简介的首选来源、打码还原不了时换来源."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.config.manager import UnmaskConfig
from amane.crawlers.models import MediaMetadata
from amane.db.models import LOCKED_FIELD_NOTE, NfoReviewChoice, NfoReviewStatus
from amane.db.repo_types import WriteMode
from amane.enums import MetadataField, SiteName
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.llm.adjudicator import Adjudication, Choice, IdentityQuestion, IdentityRuling, Ruling, SameFilm
from amane.parsing import ContentType
from tests.handlers.test_reimport_reset import legacy_lock

if TYPE_CHECKING:
    from pathlib import Path

    from amane.aggregate.reconcile import FieldComparison
    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField
DMM, JAVDB, OFFICIAL, NFO_SITE = str(SiteName.DMM), str(SiteName.JAVDB), str(SiteName.OFFICIAL), str(SiteName.LOCAL_NFO)

NFO = """<?xml version="1.0" encoding="UTF-8"?>
<movie>
  <num>ABC-123</num>
  <title>ABC-123 中文标题</title>
  <plot>旧简介</plot>
  <studio>旧片商</studio>
  <actor><name>演员甲</name></actor>
</movie>
"""


class _Crawler:
    def __init__(self, **fields: object) -> None:
        self._fields = {"number": "ABC-123", **fields}

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(self._fields)


class _Factory:
    def __init__(self, crawlers: Mapping[str, object]) -> None:
        self._crawlers = crawlers

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return {name: crawler for name, crawler in self._crawlers.items() if name in set(names)}


class _Adjudicator:
    def __init__(self) -> None:
        self.calls: list[list[MetadataField]] = []
        self.identity_calls: list[list[MetadataField]] = []

    async def adjudicate(self, number: str, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
        self.calls.append([c.field for c in conflicts])
        return {c.field: Ruling(choice=Choice.NFO, confidence=0.95, reason="译文") for c in conflicts}

    async def adjudicate_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> Adjudication:
        self.identity_calls.append([c.field for c in conflicts])
        rulings = {c.field: Ruling(choice=Choice.NFO, confidence=0.95, reason="译文") for c in conflicts}
        return Adjudication(
            rulings=rulings, identity=IdentityRuling(same_film=SameFilm.NO, confidence=0.95, reason="x")
        )


def _handler(
    repo: Repository,
    resource_store: ResourceStore,
    crawlers: Mapping[str, object],
    *,
    adjudicator: _Adjudicator | None = None,
    routes: list[str] | None = None,
    order_fields: list[MetadataField] | None = None,
    anchors: dict[ContentType, list[str]] | None = None,
    preferred_fields: list[MetadataField] | None = None,
    unmask: bool = True,
    minor_words: bool = True,
) -> ScrapeHandler:
    scraping: dict[str, object] = {}
    if routes is not None:
        scraping["content_routes"] = {"censored": routes}
    if anchors is not None:
        scraping["preferred_sites"] = anchors
    if preferred_fields is not None:
        scraping["preferred_fields"] = preferred_fields
    nfo_import = {} if order_fields is None else {"order_fields": order_fields}
    hot = HotSettings(
        scraping=ScrapingConfig.model_validate(scraping),
        nfo_import=NfoImportConfig.model_validate(nfo_import),
        unmask=UnmaskConfig(enabled=unmask).model_copy(
            update={"minor_words": minor_words}
        ),  # 设置层已恒为开, 测试直接改字段造「还原不了」,
    )
    return ScrapeHandler(
        repo=repo,
        factory=_Factory(crawlers),
        resource_store=resource_store,
        pipeline_config=hot,
        adjudicator=adjudicator,
    )


async def _media(repo: Repository, tmp_path: Path, nfo: str | None = NFO) -> int:
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    if nfo is not None:
        (video.parent / "ABC-123.nfo").write_text(nfo, encoding="utf-8")
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    return media.id


def _payload(media_id: int | None, *, legacy: bool = True) -> ScrapePayload:
    return ScrapePayload(number="ABC-123", content_type=ContentType.CENSORED, media_file_id=media_id, legacy_nfo=legacy)


_MASKED = "女子●生とJ●"
_CLEAN = "女子高生とJK"

_ONLINE = {"title": "日本語タイトル", "plot": "日本語のあらすじ", "studio": "新片商", "actors": ["演员甲"]}


# --- 旧 NFO 冲突按来源顺序定值 ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("routes", "title", "plot", "studio", "source"),
    [
        # 旧 NFO 在链尾: 网上来源排在它之前, 取网上值.
        ([DMM, NFO_SITE], "日本語タイトル", "日本語のあらすじ", "新片商", DMM),
        # 旧 NFO 在中间 / 最前: 它之后的网上来源不敌.
        ([NFO_SITE, DMM], "中文标题", "旧简介", "旧片商", NFO_SITE),
        # 路由里没有旧 NFO: 排最后, 网上值胜.
        ([DMM], "日本語タイトル", "日本語のあらすじ", "新片商", DMM),
    ],
)
async def test_order_fields_decide_by_route_position(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    routes: list[str],
    title: str,
    plot: str,
    studio: str,
    source: str,
) -> None:
    adjudicator = _Adjudicator()
    handler = _handler(repo, resource_store, {DMM: _Crawler(**_ONLINE)}, adjudicator=adjudicator, routes=routes)

    result = await handler.handle(_payload(await _media(repo, tmp_path)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert (meta.title, meta.plot, meta.studio) == (title, plot, studio)
    assert meta.field_sources["title"] == source
    # 不问大模型; 规则定值的字段不加锁.
    assert adjudicator.calls == []
    assert not {"title", "plot", "studio"} & set(meta.locked_fields)
    rows, total = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert total == 3
    assert {r.review.field for r in rows} == {F.TITLE, F.PLOT, F.STUDIO}
    for row in rows:
        assert row.review.status is NfoReviewStatus.LLM and row.review.confidence is None
        assert row.review.reason.startswith("规则: 按来源顺序")


@pytest.mark.asyncio
async def test_fields_outside_order_fields_still_go_to_adjudicator(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """不在 order_fields 里的字段照旧交大模型 (设为空表则标题也交): 改动该设置得到不同的流程."""
    for order_fields, expected_calls, title in (
        ([F.PLOT, F.STUDIO], [[F.TITLE]], "中文标题"),
        ([], [[F.TITLE, F.STUDIO, F.PLOT]], "中文标题"),
    ):
        adjudicator = _Adjudicator()
        handler = _handler(
            repo,
            resource_store,
            {DMM: _Crawler(**_ONLINE)},
            adjudicator=adjudicator,
            routes=[DMM, NFO_SITE],
            order_fields=order_fields,
        )
        media_dir = tmp_path / str(len(order_fields))
        media_dir.mkdir()
        media_id = await _media(repo, media_dir)

        await handler.handle(_payload(media_id))

        assert adjudicator.calls == expected_calls
        meta = await repo.get_metadata_by_number("ABC-123")
        assert meta is not None and meta.title == title
        # 大模型选 NFO 的字段也不加锁.
        assert meta.locked_fields == []


@pytest.mark.asyncio
async def test_identity_question_still_asked_when_no_field_is_asked(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """全部冲突字段都按顺序定值 (没有要问的字段) 时, 差别很大仍发出「是不是这部片」的身份问题."""
    nfo = NFO.replace(
        "<actor><name>演员甲</name></actor>",
        "<runtime>100</runtime><premiered>2020-01-01</premiered><actor><name>演员甲</name></actor>",
    )
    online = {**_ONLINE, "runtime": 130, "release": "2021-05-05"}
    adjudicator = _Adjudicator()
    handler = _handler(
        repo,
        resource_store,
        {DMM: _Crawler(**online)},
        adjudicator=adjudicator,
        routes=[DMM, NFO_SITE],
        order_fields=[F.TITLE, F.PLOT, F.STUDIO, F.RUNTIME],
    )
    media_id = await _media(repo, tmp_path, nfo)

    result = await handler.handle(_payload(media_id))

    assert result.result is not None and result.result.legacy_nfo is not None
    assert adjudicator.calls == []
    assert adjudicator.identity_calls == [[]]
    assert result.result.legacy_nfo.identity_held is True
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and "multiple_fields" in review.difference_reasons


@pytest.mark.asyncio
async def test_ruled_rows_are_not_retried_or_readjudicated(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """按顺序定值的行是「自动裁决」状态: 审核页重试 (只取待审行) 与 readjudicate (只选没经过大模型的待审行) 都不会选中;
    强制重新裁决的重刮同样不把这些字段交给大模型."""
    adjudicator = _Adjudicator()
    handler = _handler(
        repo, resource_store, {DMM: _Crawler(**_ONLINE)}, adjudicator=adjudicator, routes=[DMM, NFO_SITE]
    )
    media_id = await _media(repo, tmp_path)

    await handler.handle(_payload(media_id))
    assert await repo.list_pending_nfo_reviews() == []
    assert await repo.list_unadjudicated_files() == []

    forced = _payload(media_id).model_copy(update={"readjudicate": True})
    result = await handler.handle(forced)

    assert result.success is True
    assert adjudicator.calls == [] and adjudicator.identity_calls == []
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    rows, total = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert total == 3 and all(r.review.status is NfoReviewStatus.LLM for r in rows)


# --- 旧状态 -> 新规则: 先前导入留下的锁 ---


async def _legacy_import_with_old_rules(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> int:
    """旧设置 (order_fields 为空): 大模型选旧 NFO、判定行为大模型判定; 再补上旧版本导入会留下的三个锁 (现在导入不加锁)."""
    media_id = await _media(repo, tmp_path)
    handler = _handler(
        repo,
        resource_store,
        {DMM: _Crawler(**_ONLINE)},
        adjudicator=_Adjudicator(),
        routes=[DMM, NFO_SITE],
        order_fields=[],
    )
    await handler.handle(_payload(media_id))
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == "中文标题"
    assert meta.id is not None and meta.locked_fields == []
    await legacy_lock(repo, meta.id, "title", "plot", "studio")
    return media_id


@pytest.mark.asyncio
async def test_rescrape_under_new_rules_releases_locks_from_old_import(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _legacy_import_with_old_rules(repo, resource_store, tmp_path)
    adjudicator = _Adjudicator()
    handler = _handler(
        repo, resource_store, {DMM: _Crawler(**_ONLINE)}, adjudicator=adjudicator, routes=[DMM, NFO_SITE]
    )

    await handler.handle(_payload(media_id))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    # 值变成网上的, 锁解开, 判定行是与库一致的规则行.
    assert (meta.title, meta.plot, meta.studio) == ("日本語タイトル", "日本語のあらすじ", "新片商")
    assert not {"title", "plot", "studio"} & set(meta.locked_fields)
    assert meta.field_sources["title"] == DMM
    rows, total = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert total == 3 and adjudicator.calls == []
    for row in rows:
        assert row.review.choice is NfoReviewChoice.ONLINE
        assert row.review.reason.startswith("规则: 按来源顺序")
    assert {r.review.field: r.review.online_value for r in rows} == {
        F.TITLE: meta.title,
        F.PLOT: meta.plot,
        F.STUDIO: meta.studio,
    }


@pytest.mark.asyncio
async def test_rescrape_releases_tag_lock_although_import_rewrote_the_tags(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """导入把旧 NFO 的标签收敛成类别显示名, 库里与判定行存的写法不同: 这不是手改, 新规则重刮照样解锁."""
    nfo = NFO.replace("<studio>", "<genre>単体作品</genre><genre>巨乳</genre><genre>中出し</genre><studio>")
    online = {**_ONLINE, "tags": ["美少女", "巨乳"]}
    media_id = await _media(repo, tmp_path, nfo)
    old = _handler(
        repo,
        resource_store,
        {DMM: _Crawler(**online)},
        adjudicator=_Adjudicator(),
        routes=[DMM, NFO_SITE],
        order_fields=[],
    )
    await old.handle(_payload(media_id))
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None and meta.field_sources["tags"] == NFO_SITE
    await legacy_lock(repo, meta.id, "tags")

    new = _handler(repo, resource_store, {DMM: _Crawler(**online)}, adjudicator=_Adjudicator(), routes=[DMM, NFO_SITE])
    await new.handle(_payload(media_id))

    after = await repo.get_metadata_by_number("ABC-123")
    assert after is not None and after.id is not None
    assert "tags" not in after.locked_fields and after.field_sources["tags"] == DMM
    rows, _ = await repo.list_nfo_reviews(metadata_id=after.id)
    tags_row = next(r.review for r in rows if r.review.field is F.TAGS)
    assert tags_row.reason.startswith("规则:") and tags_row.choice is NfoReviewChoice.ONLINE


@pytest.mark.asyncio
@pytest.mark.parametrize("touch", ["hand_edit", "manual_row"])
async def test_rescrape_under_new_rules_keeps_user_touched_fields(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, touch: str
) -> None:
    media_id = await _legacy_import_with_old_rules(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    title_row = next(r.review for r in rows if r.review.field is F.TITLE)
    assert title_row.id is not None
    if touch == "hand_edit":
        await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title="手改标题")
        expected = "手改标题"
    else:
        await repo.resolve_nfo_review(title_row.id, NfoReviewChoice.NFO, {"title": "中文标题"})
        expected = "中文标题"
    handler = _handler(
        repo, resource_store, {DMM: _Crawler(**_ONLINE)}, adjudicator=_Adjudicator(), routes=[DMM, NFO_SITE]
    )

    await handler.handle(_payload(media_id))

    after = await repo.get_metadata_by_number("ABC-123")
    assert after is not None
    # 用户动过的字段: 锁与值都不变, 原判定行不被规则行取代; 其余字段照新规则.
    assert after.title == expected and "title" in after.locked_fields
    assert (after.plot, after.studio) == ("日本語のあらすじ", "新片商")
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    by_field = {r.review.field: r.review for r in rows}
    kept = by_field[F.TITLE]
    assert not kept.reason.startswith("规则:")
    assert kept.status is (NfoReviewStatus.MANUAL if touch == "manual_row" else NfoReviewStatus.LLM)
    assert by_field[F.PLOT].reason.startswith("规则:")


@pytest.mark.asyncio
async def test_kept_pending_row_is_not_picked_by_readjudicate(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """先前没有大模型留下待审行 (无理由), 用户手改后按新规则重刮: 锁与手改的值保留, 待审行写明原因, 不被「重新裁决」反复选中."""
    media_id = await _media(repo, tmp_path)
    await _handler(repo, resource_store, {DMM: _Crawler(**_ONLINE)}, routes=[DMM, NFO_SITE], order_fields=[]).handle(
        _payload(media_id)
    )
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert media_id in {f.media_id for f in await repo.list_unadjudicated_files()}
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title="手改标题")

    await _handler(repo, resource_store, {DMM: _Crawler(**_ONLINE)}, routes=[DMM, NFO_SITE]).handle(_payload(media_id))

    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    title_row = next(r.review for r in rows if r.review.field is F.TITLE)
    assert title_row.status is NfoReviewStatus.PENDING and title_row.reason == LOCKED_FIELD_NOTE
    assert await repo.list_unadjudicated_files() == []


@pytest.mark.asyncio
async def test_upsert_releases_locks_in_the_same_write(repo: Repository) -> None:
    """解锁随写值在同一个事务里完成: 写进了新值锁就解开了; 没有 release_locks 时锁照旧挡住写入."""
    meta = await repo.upsert_metadata("ABC-123", title="旧")
    assert meta.id is not None
    await repo.set_metadata_locks(meta.id, {F.TITLE}, by_user=False)  # 旧导入锁 (没有用户记录)

    kept = await repo.upsert_metadata("ABC-123", title="新")
    released = await repo.upsert_metadata("ABC-123", title="新", release_locks={F.TITLE: ("旧", None)})

    assert kept.title == "旧" and "title" in kept.locked_fields
    assert released.title == "新" and "title" not in released.locked_fields


# --- 导入旧 NFO 时打码换来源 ---

_NFO_CLEAN = "女子校生とJK"
_NFO_JP = NFO.replace("<title>ABC-123 中文标题</title>", f"<title>{_NFO_CLEAN}</title>")


@pytest.mark.asyncio
async def test_import_swap_stops_at_nfo_position_and_syncs_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """路由 dmm > 旧 NFO > javdb: dmm 打码还原不了, javdb 在旧 NFO 之后不当候选, 走到旧 NFO 的位置取旧 NFO 的值."""
    crawlers = {DMM: _Crawler(title=_MASKED, studio="新片商"), JAVDB: _Crawler(title=_CLEAN, studio="新片商")}
    handler = _handler(
        repo,
        resource_store,
        crawlers,
        adjudicator=_Adjudicator(),
        routes=[DMM, NFO_SITE, JAVDB],
        unmask=True,
        minor_words=False,
    )

    result = await handler.handle(_payload(await _media(repo, tmp_path, _NFO_JP)))

    assert result.success is True and result.result is not None
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert (meta.title, meta.field_sources["title"]) == (_NFO_CLEAN, NFO_SITE)
    assert any("打码还原不了" in w and NFO_SITE in w for w in result.result.warnings)
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    title_row = next(r.review for r in rows if r.review.field is F.TITLE)
    # 判定行与库一致: 选的是旧 NFO, 理由写明换源.
    assert title_row.choice is NfoReviewChoice.NFO and "改用" in title_row.reason


@pytest.mark.asyncio
async def test_import_swap_to_nfo_rejudges_mdcx_guesses_and_keeps_records(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """换成旧 NFO 的值仍要按旧 NFO 的规矩重判 MDCx 按字典猜补的字, 还原记录照常留下."""
    nfo = NFO.replace("<title>ABC-123 中文标题</title>", "<title>無理やり犯さ猟奇的</title>")
    handler = _handler(
        repo,
        resource_store,
        {DMM: _Crawler(title="無理やり犯●猟奇的")},
        adjudicator=_Adjudicator(),
        routes=[DMM, NFO_SITE],
    )

    await handler.handle(_payload(await _media(repo, tmp_path, nfo)))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert (meta.title, meta.field_sources["title"]) == ("無理やり犯さ猟奇的", NFO_SITE)
    records = [r for r in await repo.list_unmask_records(meta.id) if r.field == F.TITLE]
    # 旧 NFO 补的「さ」定不了: 沿用并留待审记录 (换来源不能把记录丢掉).
    assert len(records) == 1 and records[0].pending


@pytest.mark.asyncio
async def test_import_swap_takes_clean_source_before_nfo_and_updates_online_value(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    crawlers = {DMM: _Crawler(title=_MASKED), JAVDB: _Crawler(title=_CLEAN)}
    handler = _handler(
        repo, resource_store, crawlers, adjudicator=_Adjudicator(), routes=[DMM, JAVDB, NFO_SITE], minor_words=False
    )

    await handler.handle(_payload(await _media(repo, tmp_path, _NFO_JP)))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert (meta.title, meta.field_sources["title"]) == (_CLEAN, JAVDB)
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    title_row = next(r.review for r in rows if r.review.field is F.TITLE)
    assert title_row.choice is NfoReviewChoice.ONLINE and title_row.online_value == _CLEAN


@pytest.mark.asyncio
async def test_import_swap_skips_fields_outside_order_fields(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """不在 order_fields 里的字段 (由大模型裁决) 不换来源."""
    nfo = NFO.replace("<title>ABC-123 中文标题</title>", "")
    crawlers = {DMM: _Crawler(title=_MASKED), JAVDB: _Crawler(title=_CLEAN)}
    handler = _handler(
        repo,
        resource_store,
        crawlers,
        routes=[DMM, JAVDB, NFO_SITE],
        order_fields=[F.PLOT, F.STUDIO],
        minor_words=False,
    )

    await handler.handle(_payload(await _media(repo, tmp_path, nfo)))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == _MASKED


@pytest.mark.asyncio
async def test_swap_skips_locked_fields_without_warning(repo: Repository, resource_store: ResourceStore) -> None:
    """锁定字段库值不变, 不换来源也不记「改用」提示."""
    first = _handler(repo, resource_store, {DMM: _Crawler(title=_CLEAN)}, routes=[DMM, JAVDB])
    await first.handle(_payload(None, legacy=False))
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    await repo.set_metadata_locks(meta.id, {F.TITLE})
    crawlers = {DMM: _Crawler(title=_MASKED), JAVDB: _Crawler(title="まったく違う書き方のタイトルです")}
    handler = _handler(repo, resource_store, crawlers, routes=[DMM, JAVDB])

    result = await handler.handle(_payload(None, legacy=False))

    assert result.result is not None and not [w for w in result.result.warnings if "打码还原不了" in w]
    after = await repo.get_metadata_by_number("ABC-123")
    assert after is not None and after.title == _CLEAN


# --- 标题与简介的首选来源 ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("anchors", "dmm", "title", "source"),
    [
        # 首选来源有值: 排在官网之前.
        ({ContentType.CENSORED: [DMM]}, {"title": "DMM 标题", "plot": "DMM 简介"}, "DMM 标题", DMM),
        # 没有设置首选来源: 按路由顺序 (官网在前).
        ({ContentType.CENSORED: []}, {"title": "DMM 标题", "plot": "DMM 简介"}, "官网标题", OFFICIAL),
        # 首选来源标题为空: 往后取官网.
        ({ContentType.CENSORED: [DMM]}, {"title": "", "plot": ""}, "官网标题", OFFICIAL),
        # 首选来源的标题是乱码: 往后取官网.
        ({ContentType.CENSORED: [DMM]}, {"title": "タイトル�", "plot": "DMM 简介"}, "官网标题", OFFICIAL),
    ],
)
async def test_text_anchor_prefers_configured_site(
    repo: Repository,
    resource_store: ResourceStore,
    anchors: dict[ContentType, list[str]],
    dmm: dict[str, str],
    title: str,
    source: str,
) -> None:
    crawlers = {OFFICIAL: _Crawler(title="官网标题", plot="官网简介"), DMM: _Crawler(**dmm)}
    handler = _handler(repo, resource_store, crawlers, routes=[OFFICIAL, DMM], anchors=anchors)

    result = await handler.handle(_payload(None, legacy=False))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.title == title
    assert meta.field_sources["title"] == source


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "studio", "title"),
    [
        # 只列片商: 片商取 DMM, 标题仍按路由顺序取官网.
        ([F.STUDIO], "DMM 片商", "官网标题"),
        ([F.TITLE], "官网片商", "DMM 标题"),
        ([], "官网片商", "官网标题"),
    ],
)
async def test_preferred_fields_limit_where_anchor_applies(
    repo: Repository, resource_store: ResourceStore, fields: list[MetadataField], studio: str, title: str
) -> None:
    crawlers = {
        OFFICIAL: _Crawler(title="官网标题", studio="官网片商"),
        DMM: _Crawler(title="DMM 标题", studio="DMM 片商"),
    }
    handler = _handler(
        repo,
        resource_store,
        crawlers,
        routes=[OFFICIAL, DMM],
        anchors={ContentType.CENSORED: [DMM]},
        preferred_fields=fields,
    )

    await handler.handle(_payload(None, legacy=False))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert (meta.studio, meta.title) == (studio, title)


@pytest.mark.asyncio
async def test_text_anchor_is_inert_outside_route(repo: Repository, resource_store: ResourceStore) -> None:
    crawlers = {OFFICIAL: _Crawler(title="官网标题"), DMM: _Crawler(title="DMM 标题")}
    handler = _handler(repo, resource_store, crawlers, routes=[OFFICIAL], anchors={ContentType.CENSORED: [DMM]})

    await handler.handle(_payload(None, legacy=False))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.field_sources["title"] == OFFICIAL


# --- 打码还原不了时换来源 ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clean", "title", "source", "pending_records"),
    [
        # 后面的来源干净: 换过去, 不留待审记录.
        (_CLEAN, _CLEAN, JAVDB, 0),
        # 后面的来源也有打码: 原样保留, 进审核.
        ("別の書き方の女子●生タイトルです", _MASKED, DMM, 1),
        # 后面的来源是乱码: 不换.
        (_CLEAN + "�", _MASKED, DMM, 1),
    ],
)
async def test_masked_field_swaps_to_clean_source(
    repo: Repository, resource_store: ResourceStore, clean: str, title: str, source: str, pending_records: int
) -> None:
    crawlers = {DMM: _Crawler(title=_MASKED), JAVDB: _Crawler(title=clean)}
    handler = _handler(
        repo, resource_store, crawlers, routes=[DMM, JAVDB], anchors={ContentType.CENSORED: [DMM]}, minor_words=False
    )

    result = await handler.handle(_payload(None, legacy=False))

    assert result.success is True and result.result is not None
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert (meta.title, meta.field_sources["title"]) == (title, source)
    records = [r for r in await repo.list_unmask_records(meta.id) if r.field == F.TITLE]
    assert len(records) == pending_records
    swapped = [w for w in result.result.warnings if "打码还原不了" in w]
    assert bool(swapped) is (source == JAVDB)
    if swapped:
        assert DMM in swapped[0] and JAVDB in swapped[0]


@pytest.mark.asyncio
async def test_masked_field_not_swapped_when_unmask_disabled(repo: Repository, resource_store: ResourceStore) -> None:
    crawlers = {DMM: _Crawler(title=_MASKED), JAVDB: _Crawler(title=_CLEAN)}
    handler = _handler(repo, resource_store, crawlers, routes=[DMM, JAVDB], unmask=False)

    await handler.handle(_payload(None, legacy=False))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == _MASKED


@pytest.mark.asyncio
async def test_masked_field_restored_in_place_with_default_settings(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """默认设置 (含 minor_words) 下 ``女子●生`` 在原位还原, 来源不变, 不触发换来源."""
    crawlers = {DMM: _Crawler(title=_MASKED), JAVDB: _Crawler(title=_CLEAN)}
    handler = _handler(repo, resource_store, crawlers, routes=[DMM, JAVDB], anchors={ContentType.CENSORED: [DMM]})

    result = await handler.handle(_payload(None, legacy=False))

    assert result.success is True and result.result is not None
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == _CLEAN and meta.field_sources["title"] == DMM
    assert not [w for w in result.result.warnings if "打码还原不了" in w]
