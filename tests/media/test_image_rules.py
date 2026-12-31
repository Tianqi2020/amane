"""(fork) 图片取用规则: 坏文件不登记、剧照取整套、预告片编号核对、头像筛选、存量体检与补齐. 假网络, 编造的番号与名字."""

import json
import os
import time
from io import BytesIO
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncEngine

from amane.aggregate.actor_avatar import ImageHolder, NamedPage, gfriends_usable, order_avatars
from amane.aggregate.media_urls import drop_unusable_media, maker_image_codes, trailer_matches
from amane.aggregate.models import AggregatedMetadata
from amane.config.manager import HotSettings
from amane.db.models import TaskType
from amane.db.repository import Repository
from amane.media import ResourceStore, image_upkeep, rejections
from amane.media.content_check import content_defect, quick_defect
from amane.media.cover_watermark import is_watermarked_url
from amane.media.image_upkeep import image_redo_reasons, run_image_upkeep
from amane.media.placeholders import is_placeholder_url
from amane.media.rejections import retry_scope
from amane.media.still_choice import needs_better, with_whole_sets
from amane.media.stills_round import ExtrafanartReport
from amane.net.http import WebClient


def image_bytes(width: int, height: int, fmt: str = "JPEG") -> bytes:
    buf = BytesIO()
    Image.frombytes("L", (width, height), os.urandom(width * height)).save(buf, fmt)
    return buf.getvalue()


HTML = b"<!DOCTYPE html>\n<html><body>moved</body></html>"


TEXT = b"not a picture"


class FakeWeb:
    """``plan[url]`` 是应答字节; 没列的网址 404."""

    def __init__(self, plan: dict[str, bytes]) -> None:
        self.plan = plan
        self.requested: list[str] = []

    @pytest.mark.asyncio
    async def head_info(self, url: str, **_kw: object) -> None:
        return None

    @pytest.mark.asyncio
    async def download(self, url: str, dest: Path, *, status_out: list[int] | None = None, **_kw: Any) -> bool:
        self.requested.append(url)
        if url not in self.plan:
            if status_out is not None:
                status_out.append(404)
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.plan[url])
        return True


def web(fake: FakeWeb) -> WebClient:
    return cast("WebClient", fake)


def urls(site: str, n: int) -> list[str]:
    return [f"https://{site}.example.com/s/{i}.jpg" for i in range(1, n + 1)]


class TestBrokenDownloads:
    @pytest.mark.parametrize("content", [image_bytes(400, 300)[:-300], HTML])
    @pytest.mark.asyncio
    async def test_not_registered(self, resource_store: ResourceStore, content: bytes) -> None:
        url = "https://img.example.com/a.jpg"

        assert await resource_store.acquire(url, web(FakeWeb({url: content})), kind="cover") is None
        assert await resource_store.get_by_url(url) is None

    @pytest.mark.asyncio
    async def test_complete_image_is_registered(self, resource_store: ResourceStore) -> None:
        url = "https://img.example.com/a.jpg"

        assert await resource_store.acquire(url, web(FakeWeb({url: image_bytes(400, 300)})), kind="cover")

    def test_playlist_is_not_a_video(self, tmp_path: Path) -> None:
        path = tmp_path / "t.mp4"
        path.write_bytes(b"#EXTM3U\n#EXT-X-VERSION:3\n")

        assert content_defect(path) == "playlist"

    def test_quick_check_only_decodes_without_end_marker(self, tmp_path: Path) -> None:
        good, cut = tmp_path / "g.jpg", tmp_path / "c.jpg"
        good.write_bytes(image_bytes(200, 100))
        cut.write_bytes(image_bytes(200, 100)[:-100])

        assert quick_defect(good) is None
        assert content_defect(good) is None
        assert quick_defect(cut) == "truncated"


class TestRejectionMemory:
    @pytest.mark.asyncio
    async def test_rejected_image_is_not_downloaded_again(self, resource_store: ResourceStore) -> None:
        url = "https://img.example.com/a.jpg"
        fake = FakeWeb({url: TEXT})

        for _ in range(2):
            assert await resource_store.acquire(url, web(fake), kind="fanart", image_only=True) is None

        assert fake.requested == [url]

    @pytest.mark.asyncio
    async def test_memory_survives_restart_and_user_retry_downloads(
        self, resource_store: ResourceStore, resource_engine: AsyncEngine, tmp_path: Path
    ) -> None:
        url = "https://img.example.com/a.jpg"
        fake = FakeWeb({url: TEXT})
        await resource_store.acquire(url, web(fake), kind="fanart", image_only=True)
        resource_store.flush_placeholder_memory()
        again = ResourceStore(engine=resource_engine, base_dir=tmp_path / "resources")

        await again.acquire(url, web(fake), kind="fanart", image_only=True)
        assert len(fake.requested) == 1
        with retry_scope():
            await again.acquire(url, web(fake), kind="fanart", image_only=True)
        assert len(fake.requested) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("change", ["version", "month"])
    async def test_retried_after_rule_change_or_a_month(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, change: str
    ) -> None:
        url = "https://img.example.com/a.jpg"
        fake = FakeWeb({url: TEXT})
        await resource_store.acquire(url, web(fake), kind="fanart", image_only=True)
        if change == "version":
            monkeypatch.setattr(rejections, "RULE_VERSION", rejections.RULE_VERSION + 1)
        else:
            later = time.time() + (rejections.RETRY_DAYS + 1) * 86400
            monkeypatch.setattr(rejections.time, "time", lambda: later)

        await resource_store.acquire(url, web(fake), kind="fanart", image_only=True)

        assert len(fake.requested) == 2

    @pytest.mark.asyncio
    async def test_download_failure_is_not_remembered(self, resource_store: ResourceStore) -> None:
        url = "https://img.example.com/gone.jpg"
        fake = FakeWeb({})

        for _ in range(2):
            await resource_store.acquire(url, web(fake), kind="fanart")

        assert len(fake.requested) == 2

    @pytest.mark.asyncio
    async def test_downloaded_avatar_with_old_stamp_mark_is_reused(self, resource_store: ResourceStore) -> None:
        url = "https://c0.jdbstatic.com/avatars/ab/Abc12.jpg"
        fake = FakeWeb({url: image_bytes(200, 200)})
        await resource_store.acquire(url, web(fake), kind="actor")
        await resource_store.patch_meta(
            url, set_={"placeholder": {"stamp": None, "detected_at": "2000-01-01T00:00:00+00:00"}}
        )

        assert await resource_store.acquire(url, web(fake), kind="actor")
        assert fake.requested == [url]


class TestStillSets:
    @pytest.mark.asyncio
    async def test_incomplete_site_moves_on_and_complete_one_wins(self, resource_store: ResourceStore) -> None:
        first, second = urls("one", 3), urls("two", 3)
        good = image_bytes(800, 450)
        fake = FakeWeb({first[0]: good, **dict.fromkeys(second, good)})
        fake.plan.pop(first[0])
        fake.plan[first[2]] = good  # 第一站: 前两张 404, 整站提前停
        report = ExtrafanartReport()

        paths = await resource_store.acquire_extrafanart(
            {"one": first, "two": second}, ["one", "two"], web(fake), report=report
        )

        assert (len(paths), report.winner) == (3, "two")

    @pytest.mark.asyncio
    async def test_complete_official_set_stops_when_others_list_no_more(self, resource_store: ResourceStore) -> None:
        first, second = urls("one", 5), urls("two", 5)
        fake = FakeWeb(dict.fromkeys([*first, *second], image_bytes(800, 450)))

        paths = await resource_store.acquire_extrafanart(
            {"prestige": first, "dmm": second}, ["prestige", "dmm"], web(fake)
        )

        assert len(paths) == 5
        assert not set(fake.requested) & set(second)

    @pytest.mark.asyncio
    async def test_official_site_listing_more_is_tried_even_after_a_complete_one(
        self, resource_store: ResourceStore
    ) -> None:
        few, many = urls("one", 5), urls("two", 20)
        fake = FakeWeb(dict.fromkeys([*few, *many], image_bytes(800, 450)))

        paths = await resource_store.acquire_extrafanart({"prestige": few, "dmm": many}, ["prestige", "dmm"], web(fake))

        assert len(paths) == 20

    @pytest.mark.asyncio
    async def test_official_beats_a_longer_unofficial_set(self, resource_store: ResourceStore) -> None:
        official, other = urls("one", 5), urls("two", 12)
        fake = FakeWeb(dict.fromkeys([*official, *other], image_bytes(800, 450)))

        paths = await resource_store.acquire_extrafanart(
            {"javbus": other, "prestige": official}, ["javbus", "prestige"], web(fake)
        )

        assert len(paths) == 5
        assert not set(fake.requested) & set(other)

    @pytest.mark.asyncio
    async def test_another_edition_loses_to_the_same_edition_from_any_site(self, resource_store: ResourceStore) -> None:
        remaster, original = urls("remaster", 20), urls("original", 20)
        fake = FakeWeb(dict.fromkeys([*remaster, *original], image_bytes(800, 450)))
        groups = {"javbus": original, "dmm": remaster}

        paths = await resource_store.acquire_extrafanart(groups, ["javbus", "dmm"], web(fake), other_edition={"dmm"})

        assert len(paths) == 20
        assert not set(fake.requested) & set(remaster)
        assert needs_better(groups, set(remaster), {"dmm"})
        assert not needs_better(groups, set(original), {"dmm"})

    @pytest.mark.asyncio
    async def test_another_edition_is_used_when_the_same_edition_has_nothing(
        self, resource_store: ResourceStore
    ) -> None:
        remaster, original = urls("remaster", 6), urls("original", 6)
        fake = FakeWeb(dict.fromkeys(remaster, image_bytes(800, 450)))

        paths = await resource_store.acquire_extrafanart(
            {"javbus": original, "dmm": remaster}, ["javbus", "dmm"], web(fake), other_edition={"dmm"}
        )

        assert len(paths) == 6

    @pytest.mark.asyncio
    async def test_small_samples_do_not_count(self, resource_store: ResourceStore) -> None:
        small, large = urls("one", 8), urls("two", 6)
        fake = FakeWeb(dict.fromkeys(small, image_bytes(120, 90)) | dict.fromkeys(large, image_bytes(800, 450)))

        paths = await resource_store.acquire_extrafanart(
            {"dmm": small, "prestige": large}, ["dmm", "prestige"], web(fake)
        )

        assert len(paths) == 6

    def test_stored_set_shorter_than_another_official_list_is_not_enough(self) -> None:
        few, many = urls("one", 5), urls("two", 20)

        assert needs_better({"prestige": few, "dmm": many}, set(few))
        assert not needs_better({"prestige": few, "javbus": many}, set(few))

    @pytest.mark.asyncio
    async def test_one_or_two_stills_do_not_beat_a_whole_set(self, resource_store: ResourceStore) -> None:
        tiny, whole = urls("one", 1), urls("two", 10)
        fake = FakeWeb(dict.fromkeys([*tiny, *whole], image_bytes(800, 450)))

        paths = await resource_store.acquire_extrafanart({"one": tiny, "two": whole}, ["one", "two"], web(fake))

        assert len(paths) == 10
        assert with_whole_sets({"one": tiny, "two": whole}, ["one"]) == ["one", "two"]
        assert with_whole_sets({"one": urls("one", 8), "two": whole}, ["one"]) == ["one"]

    @pytest.mark.asyncio
    async def test_javdb_goes_last(self, resource_store: ResourceStore) -> None:
        javdb, other = urls("jd", 2), urls("two", 2)
        fake = FakeWeb(dict.fromkeys([*javdb, *other], image_bytes(800, 450)))
        report = ExtrafanartReport()

        await resource_store.acquire_extrafanart(
            {"javdb": javdb, "two": other}, ["javdb", "two"], web(fake), report=report
        )

        assert report.winner == "two"


class TestTrailerNumber:
    BASE = "https://cc3001.example.co.jp/litevideo/freepv"

    @pytest.mark.parametrize(
        ("cid", "number", "ok"),
        [
            ("zzab00012", "ZZAB-012", True),
            ("h_123zzab00012", "ZZAB-012", True),
            ("55qq24061", "24QQ-061", True),
            ("49wxyz084", "ZZAB-402", False),
            ("zzab00013", "ZZAB-012", False),
        ],
    )
    def test_matching(self, cid: str, number: str, ok: bool) -> None:
        assert trailer_matches(f"{self.BASE}/a/abc/{cid}/{cid}_dmb_w.mp4", [number]) is ok

    def test_unknown_url_shape_is_kept(self) -> None:
        assert trailer_matches("https://example.com/sample/movie.mp4", ["ZZAB-012"])

    def test_dropped_from_result_with_pathless_images(self) -> None:
        result = AggregatedMetadata(
            number="ZZAB-012",
            thumb_urls=["https://img.example.com/", "https://img.example.com/a.jpg"],
            trailer_urls=[f"{self.BASE}/4/49w/49wxyz084/49wxyz084_dmb_w.mp4"],
            extrafanart_urls={"javdb": ["https://img.example.com/"]},
        )

        drop_unusable_media(result, {}, "ZZAB-012")

        assert result.thumb_urls == ["https://img.example.com/a.jpg"]
        assert result.trailer_urls == []
        assert result.extrafanart_urls == {}


class TestAvatarRules:
    def test_placeholder_and_javdb_avatar(self) -> None:
        assert is_placeholder_url("https://www.minnano-av.com/p_actress_125_125/000/np.gif")
        assert not is_watermarked_url("https://c0.jdbstatic.com/avatars/ab/Abc12.jpg")
        assert is_watermarked_url("https://c0.jdbstatic.com/covers/ab/Abc12.jpg")

    @pytest.mark.asyncio
    async def test_landscape_dropped_and_small_last(self, resource_store: ResourceStore) -> None:
        wide, small, good = (f"https://img.example.com/{n}.jpg" for n in ("wide", "small", "good"))
        fake = FakeWeb({wide: image_bytes(800, 450), small: image_bytes(80, 80), good: image_bytes(300, 400)})
        for url in fake.plan:
            await resource_store.acquire(url, web(fake), kind="actor")

        assert await order_avatars([wide, small, good], resource_store) == [good, small]
        assert await order_avatars([small], resource_store) == [small]

    def test_full_name_is_trusted(self) -> None:
        assert gfriends_usable("山田花子", actor_names=["山田花子"], pages=[], library_numbers=[])

    def test_given_name_needs_a_page_with_matching_work(self) -> None:
        page = NamedPage(["はな"], ["ZZAB-012"])

        def usable(pages: list[NamedPage]) -> bool:
            return gfriends_usable("はな", actor_names=["はな"], library_numbers=["ZZAB-012"], pages=pages)

        assert not usable([NamedPage(["はな"], ["QQXY-999"])])
        assert usable([page])

    def test_given_name_loses_shared_image_to_full_name(self) -> None:
        page = NamedPage(["はな"], ["ZZAB-012"])
        holder = ImageHolder("山田花子", [], "山田花子")

        assert not gfriends_usable(
            "はな", actor_names=["はな"], pages=[page], library_numbers=["ZZAB-012"], holders=[holder]
        )

    def test_same_person_profiles_are_left_alone(self) -> None:
        assert gfriends_usable(
            "山田花子",
            actor_names=["佐藤春子", "山田花子"],
            pages=[],
            library_numbers=[],
            same_named=[("山田花子", ["佐藤春子"])],
            holders=[ImageHolder("山田花子", ["佐藤春子"], "山田花子")],
        )


class TestUpkeep:
    @pytest.mark.asyncio
    async def test_redo_reasons(self, repo: Repository, resource_store: ResourceStore) -> None:
        cover, official = "https://img.example.com/c.jpg", "https://maker.example.com/c.jpg"
        fake = FakeWeb({cover: image_bytes(800, 538)})
        await resource_store.acquire(cover, web(fake), kind="cover")
        meta = await repo.upsert_metadata(
            number="ZZAB-012",
            thumb_urls=[cover],
            trailer_urls=["https://example.com/t.mp4"],
            extrafanart_urls={"dmm": urls("one", 2)},
            raw={"prestige": {"thumb_urls": [official]}},
        )

        reasons = await image_redo_reasons(
            meta, resource_store, kinds={"thumb", "trailer", "extrafanart"}, poster_ratio=0.7, tolerance=0.03
        )

        assert reasons == ["stills_incomplete", "trailer_missing", "official_cover_untried"]

    @pytest.mark.asyncio
    async def test_complete_film_needs_nothing(self, repo: Repository, resource_store: ResourceStore) -> None:
        cover, stills = "https://img.example.com/c.jpg", urls("one", 2)
        fake = FakeWeb(dict.fromkeys([cover, *stills], image_bytes(800, 538)))
        for url in fake.plan:
            await resource_store.acquire(url, web(fake))
        meta = await repo.upsert_metadata(number="ZZAB-012", thumb_urls=[cover], extrafanart_urls={"dmm": stills})

        assert not await image_redo_reasons(
            meta, resource_store, kinds={"thumb", "extrafanart"}, poster_ratio=0.7, tolerance=0.03
        )

    @pytest.mark.asyncio
    async def test_runs_once(self, repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
        url = "https://img.example.com/c.jpg"
        fake = FakeWeb({url: image_bytes(800, 538)})
        path = await resource_store.acquire(url, web(fake))
        assert path is not None
        path.write_bytes(path.read_bytes()[:-200])  # 库里存着的坏图
        await repo.upsert_metadata(number="ZZAB-012", thumb_urls=[url], extrafanart_urls={"dmm": urls("one", 2)})

        await run_image_upkeep(repo, resource_store, web(fake), HotSettings(), tmp_path, delay=0)
        await run_image_upkeep(repo, resource_store, web(fake), HotSettings(), tmp_path, delay=0)

        assert fake.requested == [url, url]  # 坏图重取一次
        assert quick_defect(path) is None
        tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
        assert len(tasks) == 1
        assert tasks[0].payload["parts"] == ["images"]


class TestReviewFixes:
    @pytest.mark.asyncio
    async def test_cover_not_stored_is_redone(self, repo: Repository, resource_store: ResourceStore) -> None:
        meta = await repo.upsert_metadata(number="ZZAB-013", thumb_urls=["https://img.example.com/lost.jpg"])

        reasons = await image_redo_reasons(meta, resource_store, kinds={"thumb"}, poster_ratio=0.7, tolerance=0.03)

        assert reasons == ["cover_missing"]

    @pytest.mark.asyncio
    async def test_web_page_answer_is_retried(self, resource_store: ResourceStore) -> None:
        url = "https://img.example.com/wall.jpg"
        fake = FakeWeb({url: HTML})

        for _ in range(2):
            assert await resource_store.acquire(url, web(fake), kind="cover") is None

        assert fake.requested == [url, url]

    @pytest.mark.parametrize(("release", "kept"), [(None, False), ("2000-01-01", True)])
    def test_placeholder_retry_depends_on_release(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: str | None, kept: bool
    ) -> None:
        ledger = rejections.RejectionLedger(tmp_path)
        ledger.note("https://img.example.com/np.jpg", "source_gone", "placeholder", placeholder=True)
        later = time.time() + 4 * 86400
        monkeypatch.setattr(rejections.time, "time", lambda: later)

        with rejections.release_scope(release):
            assert (ledger.lookup("https://img.example.com/np.jpg") is not None) is kept

    @pytest.mark.asyncio
    async def test_every_film_is_queued_at_once(
        self, repo: Repository, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        for i in range(205):
            await repo.upsert_metadata(number=f"ZZAB-{i:03d}", thumb_urls=[f"https://img.example.com/l{i}.jpg"])
        ids = sorted(await repo.live_metadata_ids())
        state = image_upkeep.UpkeepState()

        counts = await image_upkeep.queue_batch(
            repo, resource_store, HotSettings(), ids, state, tmp_path / "state.json"
        )

        assert counts["films"] == 205
        assert state.queued
        assert await repo.count_tasks(task_types=(TaskType.SCRAPE,)) == 205

    @pytest.mark.asyncio
    async def test_state_with_daily_counters_keeps_its_progress(
        self, repo: Repository, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        first = await repo.upsert_metadata(number="ZZAB-020", thumb_urls=["https://img.example.com/l0.jpg"])
        await repo.upsert_metadata(number="ZZAB-021", thumb_urls=["https://img.example.com/l1.jpg"])
        assert first.id is not None
        path = tmp_path / image_upkeep.STATE_FILE
        old = {"version": 1, "cursor": 7, "scanned": True, "queued": False, "queue_cursor": first.id}
        path.write_text(json.dumps({**old, "day": "2026-01-01", "queued_today": 200}), encoding="utf-8")

        await run_image_upkeep(repo, resource_store, web(FakeWeb({})), HotSettings(), tmp_path, delay=0)

        tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
        assert [t.payload["number"] for t in tasks] == ["ZZAB-021"]
        assert json.loads(path.read_text(encoding="utf-8")) == {**old, "queued": True, "queue_cursor": first.id + 1}

    @pytest.mark.asyncio
    async def test_broken_video_is_fetched_again_as_video(
        self, repo: Repository, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        url = "https://img.example.com/t.mp4"
        video = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4000
        fake = FakeWeb({url: video})
        path = await resource_store.acquire(url, web(fake), kind="video")
        assert path is not None
        path.write_bytes(HTML)

        await run_image_upkeep(repo, resource_store, web(fake), HotSettings(), tmp_path, delay=0)

        assert path.read_bytes() == video

    def test_empty_priority_stays_empty(self) -> None:
        assert with_whole_sets({"javbus": urls("one", 8)}, []) == []


def test_maker_cover_file_name_adds_the_other_code() -> None:
    """(fork) 片商官网页的封面图名是另一个编号时, 那个编号的预告算本片的."""
    codes = maker_image_codes(
        [("nagae", ["https://x.example/2007/12/abcr-054_l.jpg"]), ("javbus", ["https://y.example/zzz-001.jpg"])]
    )
    assert codes == {"abcr-054"}
    url = "https://cc3001.dmm.co.jp/litevideo/freepv/1/164/164abcr054r/164abcr054r_dmb_w.mp4"
    assert not trailer_matches(url, {"ABCS-054"})
    assert trailer_matches(url, {"ABCS-054", *codes})
