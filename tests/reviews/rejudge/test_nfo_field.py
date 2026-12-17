"""NFO 字段冲突待审重审: 规则能定的自动处理 (可撤销, 不排整理 / NFO 同步)、要大模型的只计数、用户锁着的不动."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, NfoImportConfig
from amane.db.models import NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.db.review_rejudge_models import ReviewRejudgeLog
from amane.enums import MetadataField
from amane.handlers.legacy_nfo import NFO_SOURCE
from amane.reviews.rejudge import service
from amane.reviews.rejudge.protocol import RejudgeContext, RejudgeKind, RejudgeOutcome, RejudgeScope
from amane.reviews.rejudge.registry import build_rejudger
from amane.reviews.rejudge.rows import capture

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

F = MetadataField


def _hot() -> HotSettings:
    return HotSettings(nfo_import=NfoImportConfig(order_fields=[]))


async def _seed(repo: Repository) -> tuple[int, dict[MetadataField, int]]:
    meta = await repo.upsert_metadata(
        "NFO-1",
        title="旧标题",
        actors=["旧艺名"],
        runtime=120,
        field_sources={"title": NFO_SOURCE, "actors": NFO_SOURCE},
    )
    assert meta.id is not None
    [actor] = await repo.get_actors_by_names(["旧艺名"])
    await repo.save_actor(actor, aliases=["新艺名"])  # 演员库: 新艺名是旧艺名这个人的别名
    await repo.replace_nfo_reviews(
        meta.id,
        [
            # 演员: 旧 NFO 写旧艺名, 网上写新艺名, 演员库认作同一人 -> 规则 1 (别名归一后相同) 能定
            NfoFieldReview(
                metadata_id=0,
                field=F.ACTORS,
                status=NfoReviewStatus.PENDING,
                nfo_value=["旧艺名"],
                online_value=["新艺名"],
                evidence={"dmm": ["新艺名"]},
            ),
            # 标题完全不同: 规则定不下 -> 要大模型
            NfoFieldReview(
                metadata_id=0,
                field=F.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="旧标题",
                online_value="完全不同的标题",
                evidence={"dmm": "完全不同的标题"},
            ),
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    return meta.id, {r.review.field: r.review.id for r in rows if r.review.id is not None}


async def test_rule_decidable_fields_are_auto_and_undoable(repo: Repository) -> None:
    hot = _hot()
    meta_id, ids = await _seed(repo)
    p = await preview(repo, RejudgeKind.NFO_FIELD, hot)
    assert p.total == 2
    assert outcome_of(p, ids[F.ACTORS]) is RejudgeOutcome.AUTO
    assert outcome_of(p, ids[F.TITLE]) is RejudgeOutcome.NEEDS_MODEL
    [row] = [
        r.review for r in (await repo.list_nfo_reviews(metadata_id=meta_id, limit=10))[0] if r.review.field is F.ACTORS
    ]
    assert row.status is NfoReviewStatus.PENDING  # 预估不写库

    before_meta = await repo.get_metadata(meta_id)
    assert before_meta is not None
    rating_before, sources_before, locks_before = (
        before_meta.rating,
        dict(before_meta.field_sources),
        list(before_meta.locked_fields),
    )
    result = await run(repo, RejudgeKind.NFO_FIELD, hot, token=p.token)
    assert result.applied == {"auto": 1}
    rows = {r.review.field: r.review for r in (await repo.list_nfo_reviews(metadata_id=meta_id, limit=10))[0]}
    assert rows[F.ACTORS].status is NfoReviewStatus.LLM and rows[F.ACTORS].choice is not None
    assert rows[F.ACTORS].reason  # 规则理由
    assert rows[F.TITLE].status is NfoReviewStatus.PENDING  # 要大模型的不动
    await assert_no_forbidden_tasks(repo)

    [entry] = (await repo.list_rejudge_log(kind="nfo_field"))[0]
    assert entry.row_id == ids[F.ACTORS] and entry.before["status"] == "pending"
    changed_value = any(f.get("undo") == "nfo_value" for f in entry.follow_ups)
    if changed_value:
        await repo.undo_nfo_value_rejudge(entry.id)  # type: ignore[arg-type]
    else:
        await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    back = (await repo.list_nfo_reviews(metadata_id=meta_id, limit=10))[0]
    actors_back = next(r.review for r in back if r.review.field is F.ACTORS)
    assert actors_back.status is NfoReviewStatus.PENDING and actors_back.choice is None
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.actors == ["旧艺名"]
    assert meta.rating == rating_before and dict(meta.field_sources) == sources_before
    assert list(meta.locked_fields) == locks_before


async def test_user_locked_field_is_kept(repo: Repository) -> None:
    _meta_id, ids = await _seed(repo)
    await repo.resolve_nfo_review(ids[F.TITLE], NfoReviewChoice.NFO, {"title": "旧标题"})  # 用户人工判过标题 (锁定)
    # 另造一条同字段待审: 用户锁着的字段 -> 保持
    p = await preview(repo, RejudgeKind.NFO_FIELD, _hot())
    assert p.total == 1 and outcome_of(p, ids[F.ACTORS]) is RejudgeOutcome.AUTO


async def test_applied_nfo_rows_report_their_log_ids(repo: Repository) -> None:
    _meta_id, ids = await _seed(repo)
    hot = _hot()
    p = await preview(repo, RejudgeKind.NFO_FIELD, hot)
    rejudger = build_rejudger(RejudgeKind.NFO_FIELD, repo, hot)
    assert rejudger is not None
    ctx = RejudgeContext(repo=repo, hot=hot, task_id=77, sync_nfo=False)
    result = await service.run(rejudger, ctx, RejudgeScope(), expect_token=p.token)
    [entry] = (await repo.list_rejudge_log(kind="nfo_field"))[0]
    assert entry.task_id == 77 and entry.row_id == ids[F.ACTORS]
    assert result.log_ids == [entry.id]


async def _hand_made_log(repo: Repository, review_id: int, follow: dict[str, object]) -> int:
    """造一条已落库的 NFO 取值重审日志 (审核行当前状态记为 ``after``), 用来单测撤销."""
    async with repo._write_session() as session:
        review = await session.get(NfoFieldReview, review_id)
        assert review is not None
        log = ReviewRejudgeLog(
            task_id=1,
            kind="nfo_field",
            row_table="nfo_field_reviews",
            row_id=review_id,
            outcome="auto",
            before={"status": "pending"},
            after=capture(review, ["status"]),
            follow_ups=[{"undo": "nfo_value", **follow}],
        )
        session.add(log)
        await session.commit()
        assert log.id is not None
        return log.id


async def test_undo_restores_a_field_that_was_empty_before(repo: Repository) -> None:
    """原值是 None 的字段 (``before_updates`` 为 ``{field: None}``, 没有旧来源): 撤销后字段回到 None, 来源记录也去掉."""
    meta = await repo.upsert_metadata("NFO-2", title="标题", series="シリーズA", field_sources={"series": NFO_SOURCE})
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [NfoFieldReview(metadata_id=0, field=F.SERIES, status=NfoReviewStatus.PENDING, nfo_value="シリーズA")],
    )
    [row] = (await repo.list_nfo_reviews(metadata_id=meta.id, limit=10))[0]
    log_id = await _hand_made_log(
        repo,
        row.review.id or 0,
        {
            "metadata_id": meta.id,
            "field": "series",
            "before_updates": {"series": None},
            "before_source": None,
            "before_locks": [],
            "after_value": "シリーズA",
        },
    )
    await repo.undo_nfo_value_rejudge(log_id)
    back = await repo.get_metadata(meta.id)
    assert back is not None and back.series is None
    assert "series" not in back.field_sources


async def test_undo_of_an_unlock_only_rejudge_restores_the_lock(repo: Repository) -> None:
    """只解锁、不改值的重审 (``before_updates`` 与现值相同): 撤销后锁回到重审前的样子, 取值不变."""
    meta_id, ids = await _seed(repo)
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and not meta.locked_fields  # 重审后: 锁已解开
    log_id = await _hand_made_log(
        repo,
        ids[F.ACTORS],
        {
            "metadata_id": meta_id,
            "field": "actors",
            "before_updates": {"actors": ["旧艺名"]},
            "before_source": NFO_SOURCE,
            "before_locks": ["actors"],
            "after_value": ["旧艺名"],
        },
    )
    await repo.undo_nfo_value_rejudge(log_id)
    back = await repo.get_metadata(meta_id)
    assert back is not None and list(back.locked_fields) == ["actors"]
    assert back.actors == ["旧艺名"]


async def _legacy_actor_row(
    repo: Repository, number: str, *, nfo: list[str], online: list[str], sites: dict[str, list[str]]
) -> tuple[int, int]:
    """旧 NFO 独有演员的待审: 旧 NFO 名单 ``nfo``, 网上合并名单 ``online``, 各站原始名单 ``sites`` (站键 -> 名字)."""
    raw: dict[str, dict[str, object]] = {
        site: {"number": number, "actors": [{"name": n} for n in names]} for site, names in sites.items()
    }
    raw[NFO_SOURCE] = {"number": number, "actors": [{"name": n} for n in nfo]}
    meta = await repo.upsert_metadata(number, title="标题", actors=nfo, raw=raw, field_sources={"actors": NFO_SOURCE})
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=F.ACTORS,
                status=NfoReviewStatus.PENDING,
                nfo_value=nfo,
                online_value=online,
                evidence=dict(sites),
                reason="兜底规则: 旧 NFO 独有的演员 乙 (没有任何站写过) 不在网上名单里, 待人工确认 (期间沿用旧 NFO)",
            )
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    return meta.id, next(r.review.id for r in rows if r.review.id is not None)


async def test_legacy_only_actor_nobody_wrote_is_dropped_and_the_online_list_adopted(repo: Repository) -> None:
    """第六批: 旧 NFO 独有、没有任何站写过的演员不算证据: 去掉, 采用网上名单 (规则结案, 写明原因, 可撤销)."""
    meta_id, row_id = await _legacy_actor_row(
        repo, "LEG-1", nfo=["甲", "乙"], online=["甲", "丙"], sites={"javbus": ["甲", "丙"]}
    )
    hot = _hot()
    p = await preview(repo, RejudgeKind.NFO_FIELD, hot)
    assert outcome_of(p, row_id) is RejudgeOutcome.AUTO
    result = await run(repo, RejudgeKind.NFO_FIELD, hot, token=p.token)
    assert result.applied == {"auto": 1}
    [row] = [r.review for r in (await repo.list_nfo_reviews(metadata_id=meta_id, limit=10))[0]]
    assert row.status is NfoReviewStatus.LLM and row.choice is NfoReviewChoice.ONLINE
    assert "旧 NFO 不作依据" in row.reason and "乙" in row.reason
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.actors == ["甲", "丙"]
    await assert_no_forbidden_tasks(repo)

    [entry] = (await repo.list_rejudge_log(kind="nfo_field"))[0]
    await repo.undo_nfo_value_rejudge(entry.id)  # type: ignore[arg-type]
    back = await repo.get_metadata(meta_id)
    assert back is not None and back.actors == ["甲", "乙"]
    [again] = [r.review for r in (await repo.list_nfo_reviews(metadata_id=meta_id, limit=10))[0]]
    assert again.status is NfoReviewStatus.PENDING


async def test_actor_row_with_an_online_list_never_needs_the_model(repo: Repository) -> None:
    """网上有名单时演员一律按网上定 (用户 12-17 定): 两个独立站点组都写过的旧 NFO 演员 (原始写法保护, 筛选不去掉) 也不再留给大模型 / 人工,
    重审不会出现 needs_model; 没进合并名单的人由共演补充 (按站点组数核实) 接手, 不靠旧 NFO."""
    meta_id, row_id = await _legacy_actor_row(
        repo,
        "LEG-2",
        nfo=["甲", "乙"],
        online=["甲", "丙"],
        sites={"javbus": ["甲", "丙", "乙"], "javdb": ["甲", "乙"]},
    )
    p = await preview(repo, RejudgeKind.NFO_FIELD, _hot())
    assert outcome_of(p, row_id) is RejudgeOutcome.AUTO and p.counts["needs_model"] == 0
    await run(repo, RejudgeKind.NFO_FIELD, _hot(), token=p.token)
    [row] = [r.review for r in (await repo.list_nfo_reviews(metadata_id=meta_id, limit=10))[0]]
    assert row.status is NfoReviewStatus.LLM and row.choice is NfoReviewChoice.ONLINE
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.actors == ["甲", "丙"]


async def test_actor_row_with_only_placeholder_online_names_is_emptied_and_marked(repo: Repository) -> None:
    """重审路径: 网上一侧只有占位名、旧 NFO 有名单: 自动结案, 名单留空 (不沿用旧 NFO), 证据里记原因 (与刮削 / 重试同一份记录)."""
    from amane.handlers.actor_online import ONLINE_ONLY_KEY

    meta_id, row_id = await _legacy_actor_row(repo, "PH-1", nfo=["甲"], online=["-"], sites={"dmm": []})
    p = await preview(repo, RejudgeKind.NFO_FIELD, _hot())
    assert outcome_of(p, row_id) is RejudgeOutcome.AUTO and p.counts["needs_model"] == 0
    await run(repo, RejudgeKind.NFO_FIELD, _hot(), token=p.token)
    [row] = [r.review for r in (await repo.list_nfo_reviews(metadata_id=meta_id, limit=10))[0]]
    assert row.status is NfoReviewStatus.LLM and row.choice is NfoReviewChoice.ONLINE
    assert "actors_unknown" in str(row.evidence[ONLINE_ONLY_KEY])
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.actors == []


async def test_online_superset_actor_row_is_auto_online_and_matches_scrape_rule(repo: Repository) -> None:
    """第七批乙: 网上名单完整包含旧 NFO 全部演员、多出几位 -> 离线重审与刮削同口径直接采用网上 (可撤销)."""
    meta_id, row_id = await _legacy_actor_row(
        repo,
        "SUP-1",
        nfo=["相沢みなみ"],
        online=["相沢みなみ", "持田茜", "戸田ゆりあ"],
        sites={"javlibrary": ["相沢みなみ", "持田茜", "戸田ゆりあ"]},
    )
    hot = _hot()
    p = await preview(repo, RejudgeKind.NFO_FIELD, hot)
    assert outcome_of(p, row_id) is RejudgeOutcome.AUTO
    result = await run(repo, RejudgeKind.NFO_FIELD, hot, token=p.token)
    assert result.applied == {"auto": 1}
    [row] = [r.review for r in (await repo.list_nfo_reviews(metadata_id=meta_id, limit=10))[0]]
    assert row.status is NfoReviewStatus.LLM and row.choice is NfoReviewChoice.ONLINE
    assert "旧 NFO 不作依据" in row.reason
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.actors == ["相沢みなみ", "持田茜", "戸田ゆりあ"]
    await assert_no_forbidden_tasks(repo)

    [entry] = (await repo.list_rejudge_log(kind="nfo_field"))[0]
    await repo.undo_nfo_value_rejudge(entry.id)  # type: ignore[arg-type]
    back = await repo.get_metadata(meta_id)
    assert back is not None and back.actors == ["相沢みなみ"]


async def test_series_review_row_is_not_decided_from_old_nfo(repo: Repository) -> None:
    """系列不再取旧 NFO: 这类待审行重审不按旧 NFO 的值重定 (留着, 说明里写明)."""
    meta = await repo.upsert_metadata("NFO-S", title="t", series="网上系列")
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=F.SERIES,
                status=NfoReviewStatus.PENDING,
                nfo_value="(自定义)旧系列",
                online_value="网上系列",
                evidence={"dmm": "网上系列"},
            )
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    [rid] = [r.review.id for r in rows if r.review.id is not None]
    p = await preview(repo, RejudgeKind.NFO_FIELD, _hot())
    assert outcome_of(p, rid) is RejudgeOutcome.KEEP


GAP_REASON = "规则: 网上有实体发售日, 取实体发售日; 旧 NFO 与网上相差一年以上, 转人工审"


async def _gap_row(repo: Repository, number: str, *, runtime: int, file_minutes: float | None) -> int:
    """旧 NFO 的日期 (2016 年配信日) 与网上差十年而转人工的发行日期待审行; 文件片长 ``file_minutes`` (没有文件传 None)."""
    meta = await repo.upsert_metadata(number, title="标题", runtime=runtime, release="2005-08-07")
    assert meta.id is not None
    if file_minutes is not None:
        library = await repo.create_library(name=f"lib-{number}", path=f"/lib-{number}")
        assert library.id is not None
        await repo.create_media_file(
            library_id=library.id,
            path=f"/lib-{number}/{number}.mp4",
            metadata_id=meta.id,
            duration=file_minutes * 60.0,
        )
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=F.RELEASE,
                status=NfoReviewStatus.PENDING,
                nfo_value="2016-02-03",
                online_value="2005-08-07",
                evidence={"javbus": "2005-08-07"},
                reason=GAP_REASON,
            )
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    [row] = [r.review for r in rows]
    assert row.id is not None
    return row.id


@pytest.mark.parametrize(
    ("file_minutes", "outcome", "reason_part"),
    [
        (118.0, RejudgeOutcome.AUTO, "文件片长与网上一致"),  # SHKD-235: 同一部片, 旧 NFO 的日期是再发 / 配信日
        (142.0, RejudgeOutcome.AUTO, "身份问题"),  # SKSK-003: 片长不符, 日期不另留待审
        (None, RejudgeOutcome.KEEP, ""),  # 没有文件片长: 仍留待人工
    ],
)
async def test_release_gap_row_is_settled_by_the_file_runtime(
    repo: Repository, file_minutes: float | None, outcome: RejudgeOutcome, reason_part: str
) -> None:
    row_id = await _gap_row(repo, "GAP-1", runtime=118, file_minutes=file_minutes)
    hot = _hot()
    p = await preview(repo, RejudgeKind.NFO_FIELD, hot)
    assert outcome_of(p, row_id) is outcome
    result = await run(repo, RejudgeKind.NFO_FIELD, hot, token=p.token)
    after = next(r.review for r in (await repo.list_nfo_reviews(limit=10))[0] if r.review.id == row_id)
    if outcome is RejudgeOutcome.AUTO:
        assert result.applied == {"auto": 1}
        assert after.status is NfoReviewStatus.LLM and after.choice is NfoReviewChoice.ONLINE
        assert reason_part in after.reason
    else:
        assert after.status is NfoReviewStatus.PENDING
    await assert_no_forbidden_tasks(repo)
