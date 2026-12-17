"""导入不加锁分支第 2 轮审核的回归测试 (必修 1~3, 建议 1~4、6, 小问题 N1): 都走真实的写库路径."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.crawlers.models import MediaMetadata
from amane.crawlers.sites.local_nfo import find_legacy_nfo
from amane.db.models import LOCKED_FIELD_NOTE, Metadata, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.enums import Language, MetadataField
from amane.handlers import ScrapeHandler
from amane.llm.adjudicator import Choice
from tests.handlers import test_stale_locks as stale
from tests.handlers.test_legacy_nfo_import import FakeAdjudicator, OnlineCrawler, _handler, _media
from tests.handlers.test_nfo_snapshot_scrape import RenamedCrawler, _plain, _title_row
from tests.handlers.test_reimport_reset import _first_import, _payload, legacy_lock

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField


def _id(meta: Metadata) -> int:
    assert meta.id is not None
    return meta.id


async def _meta(repo: Repository) -> Metadata:
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    return meta


# --- 必修 1: 快照比对出错 -> 退回普通刮削, 但旧 NFO 独有的值不丢, 也不写半套结果 ---


@pytest.mark.asyncio
async def test_snapshot_judging_error_keeps_values_only_the_nfo_has(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3: 比对抛错的普通刮削, 网上没有的简介仍取快照里旧 NFO 的值, 来源记 local_nfo."""
    await _first_import(repo, resource_store, tmp_path)

    async def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("judge failed")

    monkeypatch.setattr(ScrapeHandler, "_judge_against_nfo", boom)
    await _handler(repo, resource_store, OnlineCrawler(), None).handle(_plain())

    meta = await _meta(repo)
    assert meta.plot == "旧简介" and meta.field_sources["plot"] == "local_nfo"
    assert meta.raw["local_nfo"]["plot"] == "旧简介" and "_stale" not in meta.raw["local_nfo"]


@pytest.mark.asyncio
async def test_snapshot_judging_error_halfway_writes_no_half_result(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P4: 比对改到一半才抛错, 已改的字段不留在结果里 (标题仍是网上的值与来源), 旧 NFO 独有的简介照补."""
    await _first_import(repo, resource_store, tmp_path)

    def broken(meta, comparisons, rulings, *, min_confidence):
        meta.title = "半套标题"
        meta.field_sources["title"] = "local_nfo"
        raise RuntimeError("half way")

    monkeypatch.setattr("amane.handlers.scrape.apply_import", broken)
    await _handler(repo, resource_store, OnlineCrawler(), None).handle(_plain())

    meta = await _meta(repo)
    assert meta.title == "日本語タイトル" and meta.field_sources["title"] != "local_nfo"
    assert meta.plot == "旧简介" and meta.field_sources["plot"] == "local_nfo"


# --- 必修 2: 沿用「多数站的值」判定, 这次算不出多数站的值 -> 当新冲突 ---


async def _custom_title_row(repo: Repository, meta_id: int) -> None:
    await repo.replace_nfo_reviews(
        meta_id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=F.TITLE,
                status=NfoReviewStatus.LLM,
                choice=NfoReviewChoice.CUSTOM,
                nfo_value="中文标题",
                online_value="日本語タイトル",
                evidence={"javdb": "日本語タイトル", "dmm": "多数标题"},
                confidence=0.9,
                reason="选多数站 [多数站的值: 多数标题]",
            )
        ],
    )


@pytest.mark.asyncio
async def test_custom_ruling_without_majority_is_a_new_conflict_not_an_error(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """这次只有一个站, 多数站的值算不出: 不抛异常、不丢旧 NFO 独有的简介; 没有大模型时落待审, 暂用旧 NFO 的标题."""
    await _first_import(repo, resource_store, tmp_path)
    meta = await _meta(repo)
    await _custom_title_row(repo, _id(meta))

    await _handler(repo, resource_store, OnlineCrawler(), None).handle(_plain())

    after = await _meta(repo)
    assert after.plot == "旧简介" and after.title == "中文标题" and after.field_sources["title"] == "local_nfo"
    assert (await _title_row(repo, _id(meta))).status is NfoReviewStatus.PENDING


@pytest.mark.asyncio
async def test_custom_ruling_without_majority_asks_llm_again(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    await _first_import(repo, resource_store, tmp_path)
    meta = await _meta(repo)
    await _custom_title_row(repo, _id(meta))
    asked = FakeAdjudicator(Choice.ONLINE)

    await _handler(repo, resource_store, OnlineCrawler(), asked).handle(_plain())

    after = await _meta(repo)
    assert asked.calls == [[F.TITLE]] and after.title == "日本語タイトル" and after.plot == "旧简介"


# --- 必修 3: 过期锁在写事务里重读, 读到写之间用户新加的锁不被抹掉 ---


@pytest.mark.asyncio
async def test_stale_release_does_not_wipe_locks_the_user_adds_meanwhile(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P8: 判断旧译文的途中用户锁了标题 (全部锁定式, 标成用户锁) 与简介: 两把锁与用户记录都还在, 标题不被覆盖."""
    meta_id = await stale._stored(repo, title=stale.ZH_TITLE, release="2021-07-13", locked=[F.TITLE], legacy=True)
    media_id = await stale._media(repo, tmp_path, with_nfo=False)

    async def user_locks_meanwhile(title: str, translator: object) -> bool:
        await repo.set_metadata_locks(meta_id, {F.TITLE, F.PLOT}, mark_user={F.TITLE})
        return True

    monkeypatch.setattr(ScrapeHandler, "_is_old_translation", staticmethod(user_locks_meanwhile))

    await stale._handler(repo, resource_store, stale._config(title_language=Language.JP), stale.Online()).handle(
        stale._payload(media_id)
    )

    meta = await repo.get_metadata(meta_id)
    assert meta is not None
    assert set(meta.locked_fields) == {"title", "plot"}
    assert set(meta.user_locked_fields) == {"title", "plot"}
    assert meta.title == stale.ZH_TITLE


# --- 建议 1 / N1: 快照路径不为用户锁着的字段问大模型; 旧锁字段的待审行不被盖上「手改」说明 ---


@pytest.mark.asyncio
async def test_plain_scrape_does_not_ask_llm_about_user_locked_field(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """P5: 用户锁着标题, 网上标题变了: 值写不进去, 不该问大模型; 判定行与锁原样."""
    media_id = await _media(repo, tmp_path)
    await _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.NFO)).handle(
        _payload(media_id, reset=False)
    )
    meta = await _meta(repo)
    await repo.set_metadata_locks(_id(meta), {F.TITLE})
    before = await _title_row(repo, _id(meta))
    asked = FakeAdjudicator(Choice.ONLINE)

    for _ in range(2):
        await _handler(repo, resource_store, RenamedCrawler(), asked).handle(_plain())

    after = await repo.get_metadata(_id(meta))
    assert after is not None and after.title == "中文标题" and after.user_locked_fields == ["title"]
    assert asked.calls == []
    row = await _title_row(repo, _id(meta))
    assert row.id == before.id and row.updated_at == before.updated_at


@pytest.mark.asyncio
async def test_legacy_lock_keeps_empty_reason_pending_row_as_it_was(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """P6 / N1: 旧版本导入留下的锁 (不是用户的): 理由为空的待审行不被盖上「字段被手改」, 仍是重新裁决的候选."""
    await _first_import(repo, resource_store, tmp_path)
    meta = await _meta(repo)
    before = await _title_row(repo, _id(meta))
    assert before.reason == ""
    await legacy_lock(repo, _id(meta), "title")

    await _handler(repo, resource_store, OnlineCrawler(), None).handle(_plain())

    row = await _title_row(repo, _id(meta))
    assert row.id == before.id and row.reason == "" and row.status is NfoReviewStatus.PENDING


# --- 建议 2: 没有大模型 / 请求失败留下的待审行, 两条路径交替不来回变 ---

TWO_ACTORS_NFO = """<?xml version="1.0" encoding="UTF-8"?>
<movie><num>ABC-123</num><title>日本語タイトル</title>
  <actor><name>演员甲</name></actor><actor><name>演员乙</name></actor>
</movie>
"""


class ThreeActorCrawler:
    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "ABC-123", "title": "日本語タイトル", "actors": ["演员甲", "演员乙", "演员丙"]}
        )


async def _actors_case(repo: Repository, tmp_path: Path) -> int:
    media_id = await _media(repo, tmp_path)
    (tmp_path / "ABC-123" / "ABC-123.nfo").write_text(TWO_ACTORS_NFO, encoding="utf-8")
    return media_id


async def _actor_row(repo: Repository, meta_id: int) -> NfoFieldReview:
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta_id)
    return next(r.review for r in rows if r.review.field is F.ACTORS)


@pytest.mark.asyncio
async def test_no_llm_pending_actor_row_is_stable_across_file_import_and_plain_scrape(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """P14: 旧 NFO [甲, 乙] 被网上 [甲, 乙, 丙] 完整包含 -> 规则 1b 直接采用网上, 不需要大模型; 普通刮削与带文件导入一致, 交替跑不变."""
    media_id = await _actors_case(repo, tmp_path)
    handler = _handler(repo, resource_store, ThreeActorCrawler(), None)
    seen = []
    for step in ("file", "plain", "file", "plain"):
        await handler.handle(_payload(media_id, reset=False) if step == "file" else _plain())
        meta = await _meta(repo)
        row = await _actor_row(repo, _id(meta))
        seen.append((meta.actors, row.status, row.reason))

    assert len(set(map(str, seen))) == 1
    names, status, reason = seen[0]
    assert names == ["演员甲", "演员乙", "演员丙"] and status is NfoReviewStatus.LLM and "旧 NFO 不作依据" in reason


# --- 建议 3: 人工判定后又解锁的字段交还给程序, 两条路径交替不来回变 ---


@pytest.mark.asyncio
async def test_unlocked_field_after_manual_ruling_follows_current_rules_on_both_paths(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """P7: 标题人工选 NFO 后用户解锁: 带文件导入与普通刮削都按当前规则 (大模型选网上) 取值, 交替跑不变; 人工行留作历史."""
    media_id = await _first_import(repo, resource_store, tmp_path)
    meta = await _meta(repo)
    row = await _title_row(repo, _id(meta))
    assert row.id is not None
    assert await repo.resolve_nfo_review(row.id, NfoReviewChoice.NFO, {"title": "中文标题"}) is not None
    await repo.set_metadata_locks(_id(meta), set())
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.ONLINE))

    titles = []
    for step in ("file", "plain", "file", "plain"):
        await handler.handle(_payload(media_id, reset=False) if step == "file" else _plain())
        titles.append((await _meta(repo)).title)

    assert titles == ["日本語タイトル"] * 4
    assert (await _title_row(repo, _id(meta))).status is NfoReviewStatus.MANUAL


@pytest.mark.asyncio
async def test_user_locked_field_keeps_manual_ruling_value(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """对照: 人工判定后用户锁着时, 两条路径都保持人工选的值."""
    media_id = await _first_import(repo, resource_store, tmp_path)
    meta = await _meta(repo)
    row = await _title_row(repo, _id(meta))
    assert row.id is not None
    await repo.resolve_nfo_review(row.id, NfoReviewChoice.NFO, {"title": "中文标题"})
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.ONLINE))

    for step in ("file", "plain"):
        await handler.handle(_payload(media_id, reset=False) if step == "file" else _plain())
        assert (await _meta(repo)).title == "中文标题"


# --- 建议 4: amane 自己写的 movie.nfo 副本不当旧 NFO 来源 ---


@pytest.mark.asyncio
async def test_find_legacy_nfo_skips_amane_movie_nfo_mirror(tmp_path: Path) -> None:
    from amane.media.movie_nfo import render_mirror

    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    source = b'<?xml version="1.0"?>\n<movie><num>ABC-123</num><title>amane</title></movie>\n'
    mirror = render_mirror(source, "ABC-123.nfo")
    assert mirror is not None
    (video.parent / "movie.nfo").write_bytes(mirror)

    assert await find_legacy_nfo(video, "ABC-123") is None

    user_nfo = video.parent / "other.nfo"
    user_nfo.write_bytes(b"<movie><num>ABC-123</num><title>user</title></movie>")
    found = await find_legacy_nfo(video, "ABC-123")
    assert found is not None and found.path.name == "other.nfo"


# --- 建议 6: 演员解锁后, 冲突照规则 1 / 兜底规则走, 最终写进去的演员名单 ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adjudicator", "status"),
    [(None, NfoReviewStatus.LLM), (FakeAdjudicator(Choice.UNDECIDED), NfoReviewStatus.LLM)],
    ids=["no_llm_rule_1b", "undecided_rule_1b"],
)
async def test_full_reimport_unlocked_actors_follow_rules_end_to_end(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    adjudicator: FakeAdjudicator | None,
    status: NfoReviewStatus,
) -> None:
    """旧版本留下的演员锁在全量重导时解开; 旧 NFO [甲, 乙] 被网上 [甲, 乙, 丙] 完整包含 (不触发 Q178 的筛选): 规则 1b 先于大模型直接采用网上,
    有没有大模型都一样 (模型不会被问到). 最终写进去的是网上名单, 旧值不留."""
    media_id = await _actors_case(repo, tmp_path)
    await _handler(repo, resource_store, ThreeActorCrawler(), None).handle(_payload(media_id, reset=False))
    meta = await _meta(repo)
    await repo.update_metadata(_id(meta), actors=["旧演员"])  # 默认写入, 不加锁
    await legacy_lock(repo, _id(meta), "actors", sources={"actors": "local_nfo"})

    await _handler(repo, resource_store, ThreeActorCrawler(), adjudicator).handle(_payload(media_id, reset=True))

    after = await _meta(repo)
    assert after.actors == ["演员甲", "演员乙", "演员丙"] and "actors" not in after.locked_fields
    row = await _actor_row(repo, _id(meta))
    assert row.status is status and "旧 NFO 不作依据" in row.reason
    if adjudicator is not None:
        assert F.ACTORS not in [f for call in adjudicator.calls for f in call]


# --- 第 3 轮审核: 必修 1 (盖了「字段被手改」的待审行, 解锁后不当大模型答过的沿用), 建议 1 (退路自身出错), N4 ---


async def _lock_then_unlock(
    repo: Repository, resource_store: ResourceStore, crawler: object, field: MetadataField
) -> int:
    """用户锁住待审字段 -> 普通刮削给待审行盖上「字段被手改」-> 用户解锁. 返回条目 id."""
    meta = await _meta(repo)
    await repo.set_metadata_locks(_id(meta), {field})
    assert field in (await _meta(repo)).user_locked_fields
    await _handler(repo, resource_store, crawler, None).handle(_plain())
    rows, _ = await repo.list_nfo_reviews(metadata_id=_id(meta))
    row = next(r.review for r in rows if r.review.field is field)
    assert row.status is NfoReviewStatus.PENDING and row.reason == LOCKED_FIELD_NOTE
    await repo.set_metadata_locks(_id(meta), set())
    return _id(meta)


@pytest.mark.asyncio
async def test_unlocked_title_with_locked_note_is_rejudged_on_both_paths(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """Q11: 盖了「字段被手改」的标题待审行在用户解锁后是新冲突: 普通刮削与带文件导入都问大模型, 取值一致、交替不变."""
    media_id = await _first_import(repo, resource_store, tmp_path)
    meta_id = await _lock_then_unlock(repo, resource_store, OnlineCrawler(), F.TITLE)
    adjudicator = FakeAdjudicator(Choice.ONLINE)
    handler = _handler(repo, resource_store, OnlineCrawler(), adjudicator)

    titles = []
    for step in ("plain", "plain", "file", "plain"):
        await handler.handle(_payload(media_id, reset=False) if step == "file" else _plain())
        titles.append((await _meta(repo)).title)

    assert titles == ["日本語タイトル"] * 4
    assert adjudicator.calls and adjudicator.calls[0] == [F.TITLE]
    row = await _title_row(repo, meta_id)
    assert row.reason != LOCKED_FIELD_NOTE


@pytest.mark.asyncio
async def test_unlocked_actors_with_locked_note_stay_consistent_without_llm(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, no_superset_rule: None
) -> None:
    """Q13: 没有大模型时, 盖了「字段被手改」的演员待审行在解锁后: 普通刮削不套兜底规则, 与带文件导入一致, 交替不变.

    夹具里旧 NFO 被网上完整包含, 规则 1b 会直接结案, 所以这里关掉规则 1b, 保留对这条待审路径的覆盖."""
    media_id = await _actors_case(repo, tmp_path)
    handler = _handler(repo, resource_store, ThreeActorCrawler(), None)
    await handler.handle(_payload(media_id, reset=False))
    meta = await _meta(repo)
    meta_id = _id(meta)
    await repo.set_metadata_locks(meta_id, {F.ACTORS})
    await handler.handle(_plain())  # 锁着: 演员不动
    await repo.set_metadata_locks(meta_id, set())

    seen = []
    for step in ("plain", "file", "plain", "file"):
        await handler.handle(_payload(media_id, reset=False) if step == "file" else _plain())
        row = await _actor_row(repo, meta_id)
        seen.append(((await _meta(repo)).actors, row.status, row.reason))

    assert len(set(map(str, seen))) == 1
    # 网上有名单: 解锁后按现行规则重算成「按网上名单」(用户 12-17 定, 不再有无大模型时沿用旧 NFO 的待审).
    names, status, reason = seen[0]
    assert names == ["演员甲", "演员乙", "演员丙"] and status is NfoReviewStatus.LLM and "旧 NFO 不作依据" in reason


@pytest.mark.asyncio
async def test_plain_scrape_reasks_llm_for_empty_reason_pending_row(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """N4: 没有大模型时留下的理由为空的待审行, 接上大模型后普通刮削会重新问, 答复写进判定行."""
    await _first_import(repo, resource_store, tmp_path)
    adjudicator = FakeAdjudicator(Choice.ONLINE)

    await _handler(repo, resource_store, OnlineCrawler(), adjudicator).handle(_plain())

    meta = await _meta(repo)
    assert adjudicator.calls == [[F.TITLE]]
    assert meta.title == "日本語タイトル"
    row = await _title_row(repo, _id(meta))
    assert row.status is NfoReviewStatus.LLM and row.choice is NfoReviewChoice.ONLINE


@pytest.mark.asyncio
async def test_snapshot_fallback_error_falls_back_to_plain_scrape(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q1: 比对出错、退路补值也出错时, 不让整次刮削失败: 退回普通刮削, 库里的值照常写入, 快照仍留在 raw."""
    await _first_import(repo, resource_store, tmp_path)

    async def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("judge failed")

    def fill_boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("fill failed")

    monkeypatch.setattr(ScrapeHandler, "_judge_against_nfo", boom)
    monkeypatch.setattr(ScrapeHandler, "_fill_from_snapshot", fill_boom)
    await _handler(repo, resource_store, OnlineCrawler(), None).handle(_plain())

    meta = await _meta(repo)
    assert meta.title == "日本語タイトル"
    assert meta.raw["local_nfo"]["title"] == "中文标题"
