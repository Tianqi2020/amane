"""封面待审重审: 阈值 / 保留已有图片 / 主选网址变了 / 撤销."""

from __future__ import annotations

import json
import random
from typing import TYPE_CHECKING, Any, cast

import pytest
import pytest_asyncio
from PIL import Image

from amane.config import HotSettings
from amane.db.models import (
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
)
from amane.db.repos import ImageFinding, RejudgeUndoConflict
from amane.db.repos.metadata import WriteMode
from amane.lineage import runtime as lineage_runtime
from amane.lineage.rows import value_row
from amane.lineage.store import LineageStore
from amane.media.cover_ratio import short_hash
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media.resource_store import ResourceStore

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def lineage(tmp_path: Path) -> AsyncIterator[LineageStore]:
    """第二层记录: 重审读它里面的封面来历 (降级站 / 比例被换掉的 / 站名), 读不到就不提前."""
    store = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(store)
    yield store
    lineage_runtime.set_store(None)
    await store.close()


async def _seed_lineage(
    meta_id: int, number: str, urls: list[str], *, steps: dict[str, list[str]] | None = None, skip: tuple[str, ...] = ()
) -> None:
    store = lineage_runtime.get_store()
    assert store is not None
    rows = [
        value_row(
            "thumb_urls",
            i,
            None,
            url,
            origin="site",
            source_key=f"site{i}",
            steps=None if not (steps or {}).get(url) else json.dumps((steps or {})[url]),
        )
        for i, url in enumerate(urls)
        if url not in skip
    ]
    await store.record_judgment({"metadata_id": meta_id, "number": number}, [], cast("Any", rows), source="test")


def _cand(url: str, role: str, w: int, h: int, dist: int | None, site: str = "s") -> dict[str, object]:
    return {"url": url, "site": site, "role": role, "width": w, "height": h, "distance": dist}


async def _film(repo: Repository, number: str, thumbs: list[str]) -> int:
    meta = await repo.upsert_metadata(number, thumb_urls=thumbs)
    assert meta.id is not None
    return meta.id


async def _row(repo: Repository, meta_id: int, kind: ImageReviewKind, candidates: list[dict[str, object]]) -> int:
    await repo.replace_image_reviews(meta_id, [ImageFinding(kind, "原理由", candidates)], checked=[kind])
    rows, _ = await repo.page_image_reviews(metadata_id=meta_id)
    row = next(r for r in rows if r.review.kind is kind)
    assert row.review.id is not None
    return row.review.id


async def test_image_rejudge_outcomes_and_undo(repo: Repository) -> None:
    hot = HotSettings()
    hot.scraping.keep_existing_images = False  # 用户有意关着: 按现配置判
    # 低清: 现行阈值 300, 记的尺寸 800x500 已达标 -> 撤回
    a = await _film(repo, "IMG-1", ["http://x/a.jpg"])
    low_ok = await _row(repo, a, ImageReviewKind.LOW_RESOLUTION, [_cand("http://x/a.jpg", "primary", 800, 500, 0)])
    # 低清仍低 -> 保持
    b = await _film(repo, "IMG-2", ["http://x/b.jpg"])
    low_still = await _row(repo, b, ImageReviewKind.LOW_RESOLUTION, [_cand("http://x/b.jpg", "primary", 200, 300, 0)])
    # 主选网址变了 -> 需重刮
    c = await _film(repo, "IMG-3", ["http://x/new.jpg"])
    moved = await _row(repo, c, ImageReviewKind.LOW_RESOLUTION, [_cand("http://x/old.jpg", "primary", 100, 100, 0)])
    # 各站差别: 有一站距离 < 16 -> 撤回; 全部 >= 16 -> 保持
    d = await _film(repo, "IMG-4", ["http://x/d.jpg"])
    mism_ok = await _row(
        repo,
        d,
        ImageReviewKind.COVER_MISMATCH,
        [_cand("http://x/d.jpg", "primary", 800, 600, 0), _cand("http://x/d2.jpg", "other", 800, 600, 5)],
    )
    e = await _film(repo, "IMG-5", ["http://x/e.jpg"])
    mism_still = await _row(
        repo,
        e,
        ImageReviewKind.COVER_MISMATCH,
        [_cand("http://x/e.jpg", "primary", 800, 600, 0), _cand("http://x/e2.jpg", "other", 800, 600, 30)],
    )
    # 本地图不同: 保留已有图片关着且距离仍大 -> 保持
    f = await _film(repo, "IMG-6", ["http://x/f.jpg"])
    local_still = await _row(
        repo,
        f,
        ImageReviewKind.LOCAL_DIFFERS,
        [_cand("http://x/f.jpg", "primary", 800, 600, 40), _cand("/lib/f.jpg", "local", 800, 600, 40)],
    )

    p = await preview(repo, RejudgeKind.IMAGE, hot)
    assert p.total == 6
    assert outcome_of(p, low_ok) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, low_still) is RejudgeOutcome.KEEP
    assert outcome_of(p, moved) is RejudgeOutcome.NEEDS_RESCRAPE
    assert outcome_of(p, mism_ok) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, mism_still) is RejudgeOutcome.KEEP
    assert outcome_of(p, local_still) is RejudgeOutcome.KEEP
    # 预估不写库
    assert all(r.review.status is ImageReviewStatus.PENDING for r in (await repo.page_image_reviews())[0])

    # 打开「保留已有图片」: 本地图不同的那条撤回
    hot.scraping.keep_existing_images = True
    assert outcome_of(await preview(repo, RejudgeKind.IMAGE, hot), local_still) is RejudgeOutcome.WITHDRAW
    hot.scraping.keep_existing_images = False

    result = await run(repo, RejudgeKind.IMAGE, hot, token=p.token)
    assert result.applied == {"withdraw": 2}
    assert result.counts["needs_rescrape"] == 1 and result.follow_up_task_ids == []
    row = await repo.get_image_review(low_ok)
    assert row is not None
    assert (row.status, row.resolution) == (ImageReviewStatus.RESOLVED, ImageReviewResolution.CLEARED)
    assert row.note.startswith("重审撤回")
    still = await repo.get_image_review(low_still)
    assert still is not None and still.status is ImageReviewStatus.PENDING  # 撤回不删行, 保持的不动
    await assert_no_forbidden_tasks(repo)

    # 日志 + 撤销
    entries, total = await repo.list_rejudge_log(kind="image")
    assert total == 2
    entry = next(e for e in entries if e.row_id == low_ok)
    assert entry.outcome == "withdraw" and entry.before["status"] == "pending"
    undone = await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    assert undone.undone_at is not None
    restored = await repo.get_image_review(low_ok)
    assert restored is not None and restored.status is ImageReviewStatus.PENDING and restored.resolution is None
    # 已撤销再撤销 -> 报错; 撤销前行被人改过 -> 冲突
    with pytest.raises(ValueError):
        await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    other = next(e for e in entries if e.row_id == mism_ok)
    await repo.reopen_image_review(mism_ok)  # 重审之后审核行又被改动过
    with pytest.raises(RejudgeUndoConflict):
        await repo.undo_rejudge_columns(other.id)  # type: ignore[arg-type]


async def test_stale_token_is_rejected_and_changed_rows_are_skipped(repo: Repository) -> None:
    hot = HotSettings()
    a = await _film(repo, "IMG-1", ["http://x/a.jpg"])
    row = await _row(repo, a, ImageReviewKind.LOW_RESOLUTION, [_cand("http://x/a.jpg", "primary", 800, 500, 0)])
    p = await preview(repo, RejudgeKind.IMAGE, hot)
    await repo.settle_image_review(row, ImageReviewResolution.KEPT)  # 预估之后行被人处理
    with pytest.raises(ValueError, match="预估已过期"):
        await run(repo, RejudgeKind.IMAGE, hot, token=p.token)
    assert await repo.list_rejudge_log() == ([], 0)


async def test_row_changed_between_judge_and_apply_is_skipped(repo: Repository) -> None:
    from amane.reviews.rejudge import service
    from amane.reviews.rejudge.protocol import RejudgeContext, RejudgeScope
    from amane.reviews.rejudge.registry import build_rejudger

    hot = HotSettings()
    a = await _film(repo, "IMG-1", ["http://x/a.jpg"])
    row = await _row(repo, a, ImageReviewKind.LOW_RESOLUTION, [_cand("http://x/a.jpg", "primary", 800, 500, 0)])
    rejudger = build_rejudger(RejudgeKind.IMAGE, repo, hot)
    assert rejudger is not None
    [verdict] = await service.judge_scope(rejudger, RejudgeScope())
    await repo.settle_image_review(row, ImageReviewResolution.KEPT)  # 判完到落库之间行变了
    applied = await rejudger.apply(verdict, RejudgeContext(repo=repo, hot=hot))
    assert not applied.applied
    kept = await repo.get_image_review(row)
    assert kept is not None and kept.resolution is ImageReviewResolution.KEPT


async def test_self_identifying_primary_withdraws_mismatch_and_local_differs(repo: Repository) -> None:
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    url = "https://pics.dmm.co.jp/mono/movie/adult/1stars813/1stars813pl.jpg"
    a = await _film(repo, "STARS-813", [url])
    mism = await _row(
        repo,
        a,
        ImageReviewKind.COVER_MISMATCH,
        [_cand(url, "primary", 800, 600, 0), _cand("http://x/o.jpg", "other", 800, 600, 30)],
    )
    local = await _row(
        repo,
        a,
        ImageReviewKind.LOCAL_DIFFERS,
        [_cand(url, "primary", 800, 600, 30), _cand("/lib/f.jpg", "local", 800, 600, 30)],
    )
    # 同样的待审, 主选网址不带本片番号: 保持
    other_url = "https://x.example/cover/abc.jpg"
    b = await _film(repo, "STARS-814", [other_url])
    keep = await _row(
        repo,
        b,
        ImageReviewKind.COVER_MISMATCH,
        [_cand(other_url, "primary", 800, 600, 0), _cand("http://x/o.jpg", "other", 800, 600, 30)],
    )
    p = await preview(repo, RejudgeKind.IMAGE, hot)
    assert outcome_of(p, mism) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, local) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, keep) is RejudgeOutcome.KEEP


async def test_unverified_probed_primary_does_not_self_identify_on_rejudge(repo: Repository) -> None:
    """探测来的封面 (候选上带 ``unverified``) 身份没有依据: 重审不自证, 刮削时判出的 COVER_MISMATCH / LOCAL_DIFFERS 照留."""
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    url = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/1stars813/1stars813pl.jpg"
    film = await _film(repo, "STARS-813", [url])
    guessed = {**_cand(url, "primary", 800, 600, 0), "unverified": True}
    mism = await _row(
        repo, film, ImageReviewKind.COVER_MISMATCH, [guessed, _cand("http://x/o.jpg", "other", 800, 600, 30)]
    )
    local = await _row(
        repo,
        film,
        ImageReviewKind.LOCAL_DIFFERS,
        [{**guessed, "distance": 30}, _cand("/lib/f.jpg", "local", 800, 600, 30)],
    )
    p = await preview(repo, RejudgeKind.IMAGE, hot)
    assert outcome_of(p, mism) is RejudgeOutcome.KEEP
    assert outcome_of(p, local) is RejudgeOutcome.KEEP


# --- 横竖规则 ---


async def test_incomparable_orientation_is_withdrawn(repo: Repository) -> None:
    """主选是横图、别站的封面全是竖图 / 方图: 同类的不够, 撤回; 本地图横竖不同也撤回; 同类的仍照距离判."""
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    a = await _film(repo, "ORI-1", ["http://x/a.jpg"])
    mism_none = await _row(
        repo,
        a,
        ImageReviewKind.COVER_MISMATCH,
        [
            _cand("http://x/a.jpg", "primary", 800, 538, 0),
            _cand("http://x/p.jpg", "other", 423, 600, 30),
            _cand("http://x/q.jpg", "other", 1000, 1000, 30),
        ],
    )
    local_other_kind = await _row(
        repo,
        a,
        ImageReviewKind.LOCAL_DIFFERS,
        [_cand("http://x/a.jpg", "primary", 800, 538, 30), _cand("/lib/a.jpg", "local", 423, 600, 30)],
    )
    b = await _film(repo, "ORI-2", ["http://x/b.jpg"])
    mism_same_kind = await _row(
        repo,
        b,
        ImageReviewKind.COVER_MISMATCH,
        [
            _cand("http://x/b.jpg", "primary", 800, 538, 0),
            _cand("http://x/p.jpg", "other", 423, 600, 3),  # 竖图的距离不算 (即使小)
            _cand("http://x/w.jpg", "other", 1920, 1080, 30),
        ],
    )
    p = await preview(repo, RejudgeKind.IMAGE, hot)
    assert outcome_of(p, mism_none) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, local_other_kind) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, mism_same_kind) is RejudgeOutcome.KEEP


class _PictureClient:
    """假 WebClient: 按网址写出指定的图 (同一图案缩放后哈希接近, 不同图案距离大)."""

    def __init__(self, pictures: dict[str, Image.Image]) -> None:
        self._pictures = pictures

    async def head_info(self, url: str, **kwargs: object) -> None:
        return None

    async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
        picture = self._pictures.get(url)
        if picture is None:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        picture.save(dest, "JPEG", quality=92)
        return True


def _pattern(seed: int, size: tuple[int, int]) -> Image.Image:
    rng = random.Random(seed)
    image = Image.new("RGB", size)
    for x in range(0, size[0], 16):
        for y in range(0, size[1], 16):
            image.paste((rng.randrange(256), rng.randrange(256), rng.randrange(256)), (x, y, x + 16, y + 16))
    return image


BUS = "https://www.javbus.com/pics/cover/8xrc_b.jpg"
DMM = "https://img.example.com/dmm/cover_pl.jpg"  # 网址不带番号: 不自证身份, 要与同类候选对得上
R18 = "https://img.example.com/r18/cover_pl.jpg"
DMM_SELF = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/24dtsl00001/24dtsl00001pl.jpg"  # 带番号: 自证身份
WAAP = "https://www.waap.co.jp/hskhsk/itsub/DTSL001.jpg"


async def _dtsl(
    repo: Repository,
    store: ResourceStore,
    tmp_path: Path,
    *,
    r18_seed: int = 7,
    local: bool = True,
    dmm: str = DMM,
    steps: dict[str, list[str]] | None = None,
    skip_lineage: tuple[str, ...] = (),
) -> tuple[int, int, int | None]:
    """DTSL-001 的形态: 竖图主选 (javbus), dmm / r18dev 横图一致, waap 方图; 本地 fanart 与 dmm 一致."""
    base = _pattern(7, (1920, 1080))
    client = _PictureClient(
        {
            BUS: _pattern(99, (423, 600)),
            dmm: base,
            R18: base.resize((800, 450)) if r18_seed == 7 else _pattern(r18_seed, (800, 450)),
            WAAP: _pattern(5, (1000, 1000)),
        }
    )
    for url in (BUS, dmm, R18, WAAP):
        await store.acquire(url, client)  # type: ignore[arg-type]
    meta_id = await _film(repo, "DTSL-001", [BUS, dmm, R18, WAAP])
    await _seed_lineage(meta_id, "DTSL-001", [BUS, dmm, R18, WAAP], steps=steps, skip=skip_lineage)
    mism = await _row(
        repo,
        meta_id,
        ImageReviewKind.COVER_MISMATCH,
        [
            _cand(BUS, "primary", 423, 600, 0),
            _cand(dmm, "other", 1920, 1080, 32),
            _cand(R18, "other", 800, 450, 32),
            _cand(WAAP, "other", 1000, 1000, 18),
        ],
    )
    local_row = None
    if local:
        path = tmp_path / "fanart.jpg"
        base.resize((800, 450)).save(path, "JPEG", quality=92)
        local_row = await _row(
            repo,
            meta_id,
            ImageReviewKind.LOCAL_DIFFERS,
            [_cand(BUS, "primary", 423, 600, 32), _cand(str(path), "local", 800, 450, 32)],
        )
    return meta_id, mism, local_row


async def test_portrait_primary_lifts_landscape_and_closes_all_rows_then_undoes_as_a_group(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    meta_id, mism, local_row = await _dtsl(repo, resource_store, tmp_path)
    assert local_row is not None
    p = await preview(repo, RejudgeKind.IMAGE, hot, resource_store)
    assert outcome_of(p, mism) is RejudgeOutcome.AUTO
    assert outcome_of(p, local_row) is RejudgeOutcome.AUTO

    result = await run(repo, RejudgeKind.IMAGE, hot, token=p.token, store=resource_store)
    assert result.applied == {"auto": 2}
    meta = await repo.get_metadata(meta_id)
    assert meta is not None
    assert meta.thumb_urls == [DMM, BUS, R18, WAAP]  # 第一张横图提前, 竖图不删, 其余保序
    # 第二层: 封面顺序的改动有 thumb_urls 的记录, steps 是 JSON 文本 (note_source 传 list 曾让写入失败: sqlite 不能绑定 list)
    store = lineage_runtime.get_store()
    assert store is not None
    rows = [
        r for r in await store.rows("field_values") if r["field"] == "thumb_urls" and r["origin"] == "cover_rejudge"
    ]
    assert [r["value"] for r in sorted(rows, key=lambda r: r["item_index"])] == [json.dumps(u) for u in meta.thumb_urls]
    assert all(isinstance(r["steps"], str) and isinstance(json.loads(r["steps"]), list) for r in rows)
    for row_id in (mism, local_row):
        row = await repo.get_image_review(row_id)
        assert row is not None
        assert (row.status, row.resolution) == (ImageReviewStatus.RESOLVED, ImageReviewResolution.CLEARED)
        assert row.note.startswith("重审自动结案")

    entries, total = await repo.list_rejudge_log(kind="image")
    assert total == 2
    with_order = [e for e in entries if any(f.get("undo") == "image_cover_order" for f in e.follow_ups)]
    assert len(with_order) == 1  # 顺序只在第一行调
    # 按组撤: 新到旧逐条撤, 顺序与两行一起还原
    for entry in sorted(entries, key=lambda e: e.id or 0, reverse=True):
        if any(f.get("undo") == "image_cover_order" for f in entry.follow_ups):
            await repo.undo_image_cover_order(entry.id)  # type: ignore[arg-type]
        else:
            await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.thumb_urls == [BUS, DMM, R18, WAAP]
    for row_id in (mism, local_row):
        row = await repo.get_image_review(row_id)
        assert row is not None and row.status is ImageReviewStatus.PENDING


async def test_self_identifying_new_primary_skips_peer_comparison(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """新主选的网址带本片番号 (商品图) 就自证身份: 同类候选对不上也调整 (同 ``cover_review`` 的口径)."""
    hot = HotSettings()
    hot.scraping.keep_existing_images = True
    _, mism, _ = await _dtsl(repo, resource_store, tmp_path, r18_seed=8, local=False, dmm=DMM_SELF)
    assert outcome_of(await preview(repo, RejudgeKind.IMAGE, hot, resource_store), mism) is RejudgeOutcome.AUTO


async def test_lift_undo_conflicts_when_order_changed_afterwards(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    hot = HotSettings()
    hot.scraping.keep_existing_images = True
    _, mism, _ = await _dtsl(repo, resource_store, tmp_path, local=False)
    await run(repo, RejudgeKind.IMAGE, hot, store=resource_store)
    await repo.upsert_metadata("DTSL-001", thumb_urls=[R18, DMM, BUS, WAAP])  # 重审之后顺序又被改动
    entries, _ = await repo.list_rejudge_log(kind="image")
    with pytest.raises(RejudgeUndoConflict):
        await repo.undo_image_cover_order(entries[0].id)  # type: ignore[arg-type]
    row = await repo.get_image_review(mism)
    assert row is not None and row.status is ImageReviewStatus.RESOLVED  # 冲突时什么都不写


@pytest.mark.parametrize(
    ("variant", "reason_part"),
    [
        ("other_landscape_differs", "都对不上"),
        ("local_differs", "本地图差别很大"),
        ("locked", "已锁定"),
        ("no_store", "缓存里没有"),
    ],
)
async def test_lift_is_blocked_and_rows_stay(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, variant: str, reason_part: str
) -> None:
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    meta_id, mism, local_row = await _dtsl(
        repo, resource_store, tmp_path, r18_seed=8 if variant == "other_landscape_differs" else 7
    )
    if variant == "local_differs":
        _pattern(1234, (800, 450)).save(tmp_path / "fanart.jpg", "JPEG", quality=92)
    if variant == "locked":
        await repo.update_metadata(meta_id, mode=WriteMode.MANUAL, thumb_urls=[BUS, DMM, R18, WAAP])
    p = await preview(repo, RejudgeKind.IMAGE, hot, None if variant == "no_store" else resource_store)
    for row_id in (mism, local_row):
        assert row_id is not None
        assert outcome_of(p, row_id) is RejudgeOutcome.KEEP
    sample = next(s for ss in p.samples.values() for s in ss if s.row_id == mism)
    assert reason_part in sample.reason
    await run(repo, RejudgeKind.IMAGE, hot, store=None if variant == "no_store" else resource_store)
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.thumb_urls == [BUS, DMM, R18, WAAP]  # 不调整
    assert (await repo.get_image_review(mism)).status is ImageReviewStatus.PENDING  # type: ignore[union-attr]


@pytest.mark.parametrize("variant", ["demoted", "rejected", "unknown_origin"])
async def test_lift_skips_demoted_rejected_and_unknown_origin_images(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, variant: str
) -> None:
    """降级站 / 比例被换掉 / 第二层没有来历的横图不能提成主选; 不提前, 顺序不动."""
    hot = HotSettings()
    hot.scraping.keep_existing_images = True
    steps: dict[str, list[str]] = {}
    skip: tuple[str, ...] = ()
    if variant == "demoted":
        steps = {DMM: ["demoted_fallback"], R18: ["demoted_fallback"]}
    elif variant == "rejected":
        steps = {
            BUS: [
                f"ratio_gate:rejected:x:ratio:1x1:vs:-:1x1:{short_hash(DMM)}",
                f"ratio_gate:rejected:x:ratio:1x1:vs:-:1x1:{short_hash(R18)}",
            ]
        }
    else:
        skip = (DMM, R18)
    meta_id, mism, _ = await _dtsl(repo, resource_store, tmp_path, local=False, steps=steps, skip_lineage=skip)
    p = await preview(repo, RejudgeKind.IMAGE, hot, resource_store)
    assert outcome_of(p, mism) is not RejudgeOutcome.AUTO  # 不提前: 按各行原来的口径判 (同类不够, 自行结案)
    await run(repo, RejudgeKind.IMAGE, hot, store=resource_store)
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.thumb_urls == [BUS, DMM, R18, WAAP]


async def test_lift_picks_next_landscape_when_first_is_demoted(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    hot = HotSettings()
    hot.scraping.keep_existing_images = True
    meta_id, mism, _ = await _dtsl(
        repo, resource_store, tmp_path, local=False, steps={DMM: ["demoted_fallback"]}, skip_lineage=()
    )
    await run(repo, RejudgeKind.IMAGE, hot, store=resource_store)
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.thumb_urls[0] == R18
    assert (await repo.get_image_review(mism)).status is ImageReviewStatus.RESOLVED  # type: ignore[union-attr]


async def test_lift_is_blocked_when_low_resolution_row_is_about_poster_source(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    hot = HotSettings()
    hot.scraping.keep_existing_images = True
    meta_id, mism, _ = await _dtsl(repo, resource_store, tmp_path, local=False)
    primary = _cand(BUS, "primary", 423, 600, 0)
    primary["poster_source_low"] = {"url": BUS, "width": 90, "height": 122}
    low = await _row(repo, meta_id, ImageReviewKind.LOW_RESOLUTION, [primary, _cand(DMM, "other", 1920, 1080, None)])
    p = await preview(repo, RejudgeKind.IMAGE, hot, resource_store)
    assert outcome_of(p, low) is RejudgeOutcome.KEEP
    assert outcome_of(p, mism) is RejudgeOutcome.KEEP  # 整部片一起留着, 不单独结案


async def test_low_resolution_row_about_poster_source_is_kept_when_primary_is_fine(repo: Repository) -> None:
    """主选已是横图 (不用调整), 低清的是海报的裁切来源图: 按标记里的尺寸重判, 仍低就留着, 不因主选够大而撤销."""
    hot = HotSettings()
    wide = "https://img.example.com/wide.jpg"
    meta_id = await _film(repo, "POST-001", [wide])
    primary = _cand(wide, "primary", 800, 538, 0)
    primary["poster_source_low"] = {"url": "https://img.example.com/front.jpg", "width": 90, "height": 122}
    row = await _row(repo, meta_id, ImageReviewKind.LOW_RESOLUTION, [primary])
    p = await preview(repo, RejudgeKind.IMAGE, hot, None)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP
    sample = next(s for ss in p.samples.values() for s in ss if s.row_id == row)
    assert "海报的裁切来源图" in sample.reason
    # 标记里的尺寸够大了: 才按主选判 (主选够大, 撤销)
    primary["poster_source_low"] = {"url": "https://img.example.com/front.jpg", "width": 900, "height": 1200}
    await _row(repo, meta_id, ImageReviewKind.LOW_RESOLUTION, [primary])
    p2 = await preview(repo, RejudgeKind.IMAGE, hot, None)
    assert outcome_of(p2, row) is RejudgeOutcome.WITHDRAW


async def test_only_placeholder_candidates_withdraws_the_mismatch_row(repo: Repository) -> None:
    """CLUB-144: 别站的候选只有 javdb 的「没有图」占位图, 没有可对照的封面, 撤回; 同时有真封面的照距离判."""
    hot = HotSettings()
    placeholder = "https://c0.jdbstatic.com/images/noimage_600x404.jpg"
    a = await _film(repo, "PLH-1", ["http://x/a.jpg"])
    only_placeholder = await _row(
        repo,
        a,
        ImageReviewKind.COVER_MISMATCH,
        [_cand("http://x/a.jpg", "primary", 800, 536, 0), _cand(placeholder, "other", 600, 404, 27)],
    )
    b = await _film(repo, "PLH-2", ["http://x/b.jpg"])
    real_far = await _row(
        repo,
        b,
        ImageReviewKind.COVER_MISMATCH,
        [
            _cand("http://x/b.jpg", "primary", 800, 536, 0),
            _cand(placeholder, "other", 600, 404, 27),
            _cand("http://x/r.jpg", "other", 800, 536, 30),
        ],
    )
    p = await preview(repo, RejudgeKind.IMAGE, hot)
    assert outcome_of(p, only_placeholder) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, real_far) is RejudgeOutcome.KEEP  # 真封面仍对不上: 照旧留着


SO_COVER = "https://img.example.com/so/cover_pl.jpg"  # 廉价再发版的封面 (孤例)
NORMAL_A = "https://img.example.com/normal/a_pl.jpg"
NORMAL_B = "https://img.example.com/normal/b_pl.jpg"


async def _majority_film(
    repo: Repository,
    store: ResourceStore,
    tmp_path: Path,
    *,
    b_seed: int = 7,
    front: str = SO_COVER,
    local: bool = True,
) -> tuple[int, int, int | None]:
    """GVG-450 的形态: 主选 (廉价版封面) 与别的封面都差别大, 两张别站封面与本地图彼此一致."""
    base = _pattern(7, (800, 536))
    client = _PictureClient(
        {
            front: _pattern(99, (800, 536)),
            NORMAL_A: base,
            NORMAL_B: base.resize((800, 535)) if b_seed == 7 else _pattern(b_seed, (800, 536)),
        }
    )
    for url in (front, NORMAL_A, NORMAL_B):
        await store.acquire(url, client)  # type: ignore[arg-type]
    meta_id = await _film(repo, "GVG-450", [front, NORMAL_A, NORMAL_B])
    await _seed_lineage(meta_id, "GVG-450", [front, NORMAL_A, NORMAL_B])
    mism = await _row(
        repo,
        meta_id,
        ImageReviewKind.COVER_MISMATCH,
        [
            _cand(front, "primary", 800, 536, 0),
            _cand(NORMAL_A, "other", 800, 536, 17, "dmm"),
            _cand(NORMAL_B, "other", 800, 535, 17, "javbus"),
        ],
    )
    local_row = None
    if local:
        path = tmp_path / "fanart.jpg"
        base.save(path, "JPEG", quality=92)
        local_row = await _row(
            repo,
            meta_id,
            ImageReviewKind.LOCAL_DIFFERS,
            [_cand(front, "primary", 800, 536, 17), _cand(str(path), "local", 800, 536, 17)],
        )
    return meta_id, mism, local_row


async def test_lone_primary_is_replaced_by_the_agreeing_majority_and_undone(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    meta_id, mism, local_row = await _majority_film(repo, resource_store, tmp_path)
    assert local_row is not None
    p = await preview(repo, RejudgeKind.IMAGE, hot, resource_store)
    assert outcome_of(p, mism) is RejudgeOutcome.AUTO
    assert outcome_of(p, local_row) is RejudgeOutcome.AUTO
    result = await run(repo, RejudgeKind.IMAGE, hot, token=p.token, store=resource_store)
    assert result.applied == {"auto": 2}
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.thumb_urls == [NORMAL_A, SO_COVER, NORMAL_B]
    row = await repo.get_image_review(mism)
    assert row is not None and "少数服从多数" in row.note
    entries, _ = await repo.list_rejudge_log(kind="image")
    for entry in sorted(entries, key=lambda e: e.id or 0, reverse=True):
        if any(f.get("undo") == "image_cover_order" for f in entry.follow_ups):
            await repo.undo_image_cover_order(entry.id)  # type: ignore[arg-type]
        else:
            await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.thumb_urls[0] == SO_COVER


async def test_combined_rejudge_reads_the_cover_cache_for_the_majority(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """落盘前确认的组合重审同样带图片缓存, 「少数服从多数」能判."""
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    await _majority_film(repo, resource_store, tmp_path)
    p = await preview(repo, RejudgeKind.UNRESOLVED, hot, resource_store)
    result = await run(repo, RejudgeKind.UNRESOLVED, hot, token=p.token, store=resource_store)
    assert result.applied == {"auto": 2}


async def test_majority_needs_two_agreeing_covers(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """别的封面彼此也对不上 (没有多数) 时不动, 行留给人."""
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    _, mism, _ = await _majority_film(repo, resource_store, tmp_path, b_seed=3, local=False)
    p = await preview(repo, RejudgeKind.IMAGE, hot, resource_store)
    assert outcome_of(p, mism) is RejudgeOutcome.KEEP


async def test_majority_never_replaces_special_edition_cover(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """特典版 (``…733v``) 自己的封面与普通版不同是正常的, 不按多数改."""
    special = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/1sdde733v/1sdde733vpl.jpg"
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    _, mism, _ = await _majority_film(repo, resource_store, tmp_path, front=special, local=False)
    p = await preview(repo, RejudgeKind.IMAGE, hot, resource_store)
    assert outcome_of(p, mism) is RejudgeOutcome.KEEP


async def test_majority_vote_ignores_placeholder_images(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """javdb 的「没有图」占位图 (彼此一致, 与主选都对不上) 不能凑成多数把主选换掉."""
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    ph_a = "https://c0.jdbstatic.com/images/noimage_600x404.jpg"
    ph_b = "https://c1.jdbstatic.com/images/noimage_600x404.jpg"
    front = "https://img.example.com/lone/cover_pl.jpg"
    client = _PictureClient(
        {front: _pattern(99, (800, 536)), ph_a: _pattern(5, (800, 536)), ph_b: _pattern(5, (800, 536))}
    )
    for url in (front, ph_a, ph_b):
        await resource_store.acquire(url, client)  # type: ignore[arg-type]
    meta_id = await _film(repo, "PLH-9", [front, ph_a, ph_b])
    await _seed_lineage(meta_id, "PLH-9", [front, ph_a, ph_b])
    row = await _row(
        repo,
        meta_id,
        ImageReviewKind.COVER_MISMATCH,
        [_cand(front, "primary", 800, 536, 0), _cand(ph_a, "other", 800, 536, 30), _cand(ph_b, "other", 800, 536, 30)],
    )
    p = await preview(repo, RejudgeKind.IMAGE, hot, resource_store)
    assert outcome_of(p, row) is not RejudgeOutcome.AUTO
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.thumb_urls[0] == front


async def test_placeholder_images_do_not_cancel_a_real_majority(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """占位图 (两张彼此一致) 不是票: 否则它们会与真封面的多数凑成「两簇一样大」而拦住调整."""
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    ph_a = "https://c0.jdbstatic.com/images/noimage_600x404.jpg"
    ph_b = "https://c1.jdbstatic.com/images/noimage_600x404.jpg"
    base = _pattern(7, (800, 536))
    front = "https://img.example.com/lone2/cover_pl.jpg"
    client = _PictureClient(
        {
            front: _pattern(99, (800, 536)),
            NORMAL_A: base,
            NORMAL_B: base.resize((800, 535)),
            ph_a: _pattern(5, (800, 536)),
            ph_b: _pattern(5, (800, 536)),
        }
    )
    urls = [front, NORMAL_A, NORMAL_B, ph_a, ph_b]
    for url in urls:
        await resource_store.acquire(url, client)  # type: ignore[arg-type]
    meta_id = await _film(repo, "PLH-8", urls)
    await _seed_lineage(meta_id, "PLH-8", urls)
    row = await _row(
        repo,
        meta_id,
        ImageReviewKind.COVER_MISMATCH,
        [
            _cand(front, "primary", 800, 536, 0),
            _cand(NORMAL_A, "other", 800, 536, 17, "dmm"),
            _cand(NORMAL_B, "other", 800, 535, 17, "javbus"),
            _cand(ph_a, "other", 800, 536, 30),
            _cand(ph_b, "other", 800, 536, 30),
        ],
    )
    p = await preview(repo, RejudgeKind.IMAGE, hot, resource_store)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO


async def test_majority_needs_two_independent_site_groups_local_copy_is_not_a_vote(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """本地图多半就是从某个站下载的: 本地图 + 一个站的远端图只算一票, 凑不成多数; dmm 与 r18dev 同源也只算一组."""
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    base = _pattern(7, (800, 536))
    front = "https://img.example.com/lone3/cover_pl.jpg"
    client = _PictureClient({front: _pattern(99, (800, 536)), NORMAL_A: base})
    for url in (front, NORMAL_A):
        await resource_store.acquire(url, client)  # type: ignore[arg-type]
    meta_id = await _film(repo, "VOT-1", [front, NORMAL_A])
    await _seed_lineage(meta_id, "VOT-1", [front, NORMAL_A])
    path = tmp_path / "fanart.jpg"
    base.save(path, "JPEG", quality=92)
    row = await _row(
        repo,
        meta_id,
        ImageReviewKind.COVER_MISMATCH,
        [
            _cand(front, "primary", 800, 536, 0),
            _cand(NORMAL_A, "other", 800, 536, 17, "dmm"),
            _cand(str(path), "local", 800, 536, 17),
        ],
    )
    p = await preview(repo, RejudgeKind.IMAGE, hot, resource_store)
    assert outcome_of(p, row) is not RejudgeOutcome.AUTO


async def test_majority_winner_is_the_clean_cover_not_the_watermarked_javdb_one(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """javdb 的封面中央压着水印: 多数一方里 javdb 排在前面也不选它, 选干净图; 只有 javdb 加本地副本时不调整."""
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    base = _pattern(7, (800, 536))
    front = "https://img.example.com/lone4/cover_pl.jpg"
    jdb = "https://c0.jdbstatic.com/covers/ab/Abc123.jpg"
    client = _PictureClient({front: _pattern(99, (800, 536)), jdb: base, NORMAL_A: base.resize((800, 535))})
    urls = [front, jdb, NORMAL_A]
    for url in urls:
        await resource_store.acquire(url, client)  # type: ignore[arg-type]
    meta_id = await _film(repo, "WMK-1", urls)
    await _seed_lineage(meta_id, "WMK-1", urls)
    row = await _row(
        repo,
        meta_id,
        ImageReviewKind.COVER_MISMATCH,
        [
            _cand(front, "primary", 800, 536, 0),
            _cand(jdb, "other", 800, 536, 17, "javdb"),
            _cand(NORMAL_A, "other", 800, 535, 17, "javbus"),
        ],
    )
    p = await preview(repo, RejudgeKind.IMAGE, hot, resource_store)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO
    result = await run(repo, RejudgeKind.IMAGE, hot, token=p.token, store=resource_store)
    assert result.applied == {"auto": 1}
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.thumb_urls[0] == NORMAL_A  # 不是排在前面的 javdb 图


def test_probed_cover_is_its_own_site_group_and_not_a_dmm_vote() -> None:
    """按商品图规律探测来的封面 (``dmm_probed``) 自成一组: 不并入 dmm / r18dev 那一组 (票各算各的, 不替 DMM 投票)."""
    from amane.aggregate.actor_merge import site_group

    assert site_group("dmm_probed") == "dmm_probed"
    assert site_group("dmm_probed") not in {site_group("dmm"), site_group("r18dev"), site_group("wayback_dmm")}
    assert site_group("dmm") == site_group("r18dev")  # 同源仍是一组
