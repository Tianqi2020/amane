"""信息完整度: SQL 判定与 Python 判定对拍, 以及列表筛选 / 统计 / 接口接线."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.db.completeness import (
    ARCHIVE_KEY_PREFIX,
    INTERNAL_URL_PREFIX,
    CompletenessState,
    archive_key_of,
    evaluate,
    resource_keys,
)
from amane.db.models import Resource
from amane.db.online_check_models import OnlineCheck
from amane.db.repo_types import WriteMode
from amane.enums import CompletenessItem
from amane.media.archive_still import archive_key, archive_original_url
from amane.media.resource_store import RESOURCE_URL_PREFIX

if TYPE_CHECKING:
    from amane.db.repository import Repository

_FULL_SNAPSHOT = {
    "title": "t",
    "plot": "p",
    "release": "2020-01-01",
    "runtime": 100,
    "studio": "s",
    "publisher": "pub",
    "series": "se",
    "directors": ["d"],
    "actors": [{"name": "a", "gender": "female"}],
    "tags": ["x"],
    "score": 8.0,
    "thumb_urls": ["http://t"],
    "poster_urls": ["http://p"],
    "extrafanart": ["http://e"],
    "trailer_urls": ["http://v"],
}


@pytest_asyncio.fixture(autouse=True)
async def _seed_library(repo: Repository) -> None:
    if await repo.get_library(1) is None:
        await repo.create_library(name="default", path="/")


async def _seed(repo: Repository) -> dict[str, int]:
    """四种典型: 全齐; 来源没给导演与系列 (来源没有); 来源给了简介但条目是空 (没刮到); 无快照的空条目."""
    full = await repo.upsert_metadata(
        number="CMP-001",
        title="t",
        plot="p",
        release="2020-01-01",
        runtime=100,
        studio="s",
        publisher="pub",
        series="se",
        directors=["d"],
        actors=["a"],
        tags=["x"],
        scores={"site": 8.0},
        thumb_urls=["http://t"],
        poster_urls=["http://p"],
        extrafanart_urls={"site": ["http://e"]},
        trailer_urls=["http://v"],
        raw={"site": dict(_FULL_SNAPSHOT)},
    )
    no_director = await repo.upsert_metadata(
        number="CMP-002",
        title="t",
        plot="p",
        release="2020-01-01",
        runtime=100,
        studio="s",
        actors=["a"],
        tags=["x"],
        thumb_urls=["http://t"],
        poster_urls=["http://p"],
        raw={
            "site": {**_FULL_SNAPSHOT, "directors": [], "series": None, "publisher": "  "},
            "other": {"title": "t", "directors": []},
        },
    )
    not_scraped = await repo.upsert_metadata(
        number="CMP-003",
        title="t",
        plot="   ",
        runtime=0,
        raw={"site": {"title": "t", "plot": "has plot", "runtime": 90, "tags": ["x"]}},
    )
    bare = await repo.upsert_metadata(number="CMP-004")
    ids = {"full": full.id, "no_director": no_director.id, "not_scraped": not_scraped.id, "bare": bare.id}
    assert all(value is not None for value in ids.values())
    return {key: value for key, value in ids.items() if value is not None}


class TestEvaluate:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_states(self, repo: Repository):
        ids = await _seed(repo)
        full = await repo.get_metadata(ids["full"])
        no_director = await repo.get_metadata(ids["no_director"])
        not_scraped = await repo.get_metadata(ids["not_scraped"])
        bare = await repo.get_metadata(ids["bare"])
        assert full and no_director and not_scraped and bare
        assert set(evaluate(full).values()) == {CompletenessState.PRESENT}
        states = evaluate(no_director)
        assert states[CompletenessItem.DIRECTORS] is CompletenessState.SOURCE_NONE
        assert states[CompletenessItem.SERIES] is CompletenessState.SOURCE_NONE
        assert states[CompletenessItem.PUBLISHER] is CompletenessState.SOURCE_NONE
        assert states[CompletenessItem.TITLE] is CompletenessState.PRESENT
        assert states[CompletenessItem.TRAILER] is CompletenessState.MISSING
        states = evaluate(not_scraped)
        assert states[CompletenessItem.PLOT] is CompletenessState.MISSING
        assert states[CompletenessItem.RUNTIME] is CompletenessState.MISSING
        assert states[CompletenessItem.TAGS] is CompletenessState.MISSING
        assert states[CompletenessItem.STUDIO] is CompletenessState.SOURCE_NONE
        # 没有快照无从判断, 只能算「缺」
        assert set(evaluate(bare).values()) == {CompletenessState.MISSING}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_user_rating_counts_as_rating(self, repo: Repository):
        meta = await repo.upsert_metadata(number="CMP-010")
        assert meta.id is not None
        assert evaluate(meta)[CompletenessItem.RATING] is CompletenessState.MISSING
        updated = await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, user_rating=7.0)
        assert updated is not None
        assert evaluate(updated)[CompletenessItem.RATING] is CompletenessState.PRESENT


class TestSqlMatchesPython:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_filter_and_stats_agree_with_evaluate(self, repo: Repository):
        ids = await _seed(repo)
        total, stats = await repo.completeness_stats()
        assert total == 4
        for item in CompletenessItem:
            expected_missing: set[int] = set()
            expected_none: set[int] = set()
            for metadata_id in ids.values():
                meta = await repo.get_metadata(metadata_id)
                assert meta is not None
                state = evaluate(meta)[item]
                if state is not CompletenessState.PRESENT:
                    expected_missing.add(metadata_id)
                if state is CompletenessState.SOURCE_NONE:
                    expected_none.add(metadata_id)
            items, count = await repo.list_metadata(missing_items=[item])
            assert {m.id for m in items} == expected_missing, item
            assert count == len(expected_missing)
            assert stats[item] == (len(expected_missing), len(expected_none)), item
            unscraped, _ = await repo.list_metadata(missing_items=[item], missing_unscraped=True)
            assert {m.id for m in unscraped} == expected_missing - expected_none, item


class TestPlaceholderActors:
    """演员名单只剩占位名 (「-」「＊＊＊」「不明」...) 等于空名单; SQL 与 Python 同一口径."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_placeholder_only_lists_are_missing_in_sql_and_python(self, repo: Repository):
        cases = {
            "PH-1": (["-"], True),
            "PH-2": (["---", "＊＊＊", "[[]]"], True),
            "PH-3": (["不明", "N/A", "Unknown"], True),
            "PH-4": (["-", "杏"], False),
            "PH-5": (["@LISA"], False),
            "PH-6": ([], True),
            "PH-7": (["○○", "★", "×", "♂", "\u3000"], True),
            "PH-8": (["ＡＢ"], False),  # 全角字母折叠后是字母, 两侧都算真名
            "PH-9": (["\u3000-\u3000", "UNKNOWN"], True),
        }
        ids = {}
        for number, (actors, _missing) in cases.items():
            meta = await repo.upsert_metadata(number=number, actors=actors)
            assert meta.id is not None
            ids[number] = meta.id
        found, _ = await repo.list_metadata(missing_items=[CompletenessItem.ACTORS], limit=50)
        assert {m.number for m in found} == {n for n, (_a, missing) in cases.items() if missing}
        for number, (_a, missing) in cases.items():
            meta = await repo.get_metadata(ids[number])
            assert meta is not None
            assert (evaluate(meta)[CompletenessItem.ACTORS] is not CompletenessState.PRESENT) is missing, number

    def test_actors_unknown_ignores_placeholder_only_snapshots(self):
        from amane.db.completeness import ActorsUnknown, actors_unknown
        from amane.db.models import Metadata

        meta = Metadata(number="PH-9", actors=["-"], raw={"dmm": {"actors": [{"name": "-"}]}})
        assert actors_unknown(meta) is ActorsUnknown.NO_SITE_LIST  # 只有占位名的快照不是「只有男演员」


class TestSourceNoneSources:
    """「来源没有」只看网上来源: 旧 NFO 快照不算来源; 演员只算非男演员的真名. SQL 与 Python 同一口径."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            # 网上来源都没给女演员, 只有旧 NFO 有名字: 来源没有.
            ({"dmm": {"actors": []}, "local_nfo": {"actors": [{"name": "花子", "gender": "unknown"}]}}, "none"),
            # 只有男演员 / 只有占位名: 来源没有.
            ({"javdb": {"actors": [{"name": "太郎", "gender": "male"}]}}, "none"),
            ({"dmm": {"actors": [{"name": "-"}, "＊＊＊"]}}, "none"),
            # 有一位非男演员 (性别未知也算): 没刮到.
            (
                {"dmm": {"actors": [{"name": "太郎", "gender": "male"}, {"name": "花子", "gender": "unknown"}]}},
                "missing",
            ),
            ({"dmm": {"actors": ["花子"]}}, "missing"),
            # 名字不是字符串的项不算真名.
            ({"dmm": {"actors": [{"name": 7, "gender": "female"}, 7]}}, "none"),
            # 只有旧 NFO 的快照 (没刮过网上): 无从判断, 算没刮到.
            ({"local_nfo": {"actors": []}}, "missing"),
            # 带 _stale 的网上快照照旧不算来源.
            ({"dmm": {"actors": []}, "avwiki": {"actors": ["花子"], "_stale": {"reason": "not_fetched"}}}, "none"),
        ],
    )
    @pytest.mark.asyncio(loop_scope="function")
    async def test_actor_source_none_in_sql_and_python(
        self, repo: Repository, raw: dict[str, dict[str, object]], expected: str
    ) -> None:
        meta = await repo.upsert_metadata(number="SRC-001", actors=[], raw=raw)
        assert meta.id is not None
        state = evaluate(meta)[CompletenessItem.ACTORS]
        assert state is (CompletenessState.SOURCE_NONE if expected == "none" else CompletenessState.MISSING)
        unscraped, _ = await repo.list_metadata(missing_items=[CompletenessItem.ACTORS], missing_unscraped=True)
        assert ({m.id for m in unscraped} == {meta.id}) is (expected == "missing")
        _, stats = await repo.completeness_stats()
        assert stats[CompletenessItem.ACTORS] == (1, 1 if expected == "none" else 0)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_old_nfo_snapshot_is_not_a_source_for_other_items(self, repo: Repository) -> None:
        meta = await repo.upsert_metadata(
            number="SRC-002", title="t", raw={"dmm": {"title": "t"}, "local_nfo": {"title": "t", "series": "旧系列"}}
        )
        assert meta.id is not None
        assert evaluate(meta)[CompletenessItem.SERIES] is CompletenessState.SOURCE_NONE
        unscraped, _ = await repo.list_metadata(missing_items=[CompletenessItem.SERIES], missing_unscraped=True)
        assert unscraped == []


class TestUncheckedItems:
    """(fork) 还有站没答复过的缺项 (``online_checks`` 没核完) 不算「来源没有」; 只影响记录里列的项. SQL 与 Python 同一口径."""

    @pytest.mark.parametrize(
        ("items", "checked", "expected"),
        [
            (["directors"], False, {"series", "publisher"}),
            (["directors", "series"], False, {"publisher"}),
            (["directors"], True, {"directors", "series", "publisher"}),
            (["title", "已删掉的旧项"], False, {"directors", "series", "publisher"}),
            ([], False, {"directors", "series", "publisher"}),
        ],
    )
    @pytest.mark.asyncio(loop_scope="function")
    async def test_unchecked_items_are_not_source_none(
        self, repo: Repository, items: list[str], checked: bool, expected: set[str]
    ) -> None:
        metadata_id = (await _seed(repo))["no_director"]
        at = datetime(2026, 12, 20, tzinfo=UTC) if checked else None
        await repo.save_online_checks([OnlineCheck(metadata_id=metadata_id, items=items, checked_at=at)])
        meta = await repo.get_metadata(metadata_id)
        assert meta is not None
        unchecked = (await repo.unchecked_items([metadata_id])).get(metadata_id, frozenset())
        states = evaluate(meta, unchecked=unchecked)
        gaps = [item for item in CompletenessItem if states[item] is not CompletenessState.PRESENT]
        assert {str(i) for i in gaps if states[i] is CompletenessState.SOURCE_NONE} == expected
        for item in gaps:
            none = await repo.list_metadata_ids(source_none_items=[item], ids=[metadata_id])
            missing = await repo.list_metadata_ids(missing_required=[item], ids=[metadata_id])
            assert (none, missing) == (
                ([metadata_id], []) if states[item] is CompletenessState.SOURCE_NONE else ([], [metadata_id])
            ), item


class TestListFilter:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_any_of_items_combines_with_search_and_paging(self, repo: Repository):
        ids = await _seed(repo)
        items, total = await repo.list_metadata(missing_items=[CompletenessItem.DIRECTORS, CompletenessItem.PLOT])
        assert {m.id for m in items} == {ids["no_director"], ids["not_scraped"], ids["bare"]}
        assert total == 3
        items, total = await repo.list_metadata(
            missing_items=[CompletenessItem.DIRECTORS, CompletenessItem.PLOT], keyword="CMP-00", limit=1, offset=1
        )
        assert total == 3
        assert len(items) == 1
        items, total = await repo.list_metadata(missing_items=[CompletenessItem.DIRECTORS], keyword="CMP-003")
        assert (len(items), total) == (1, 1)
        items, total = await repo.list_metadata(missing_items=[CompletenessItem.DIRECTORS], keyword="CMP-001")
        assert (len(items), total) == (0, 0)
        ids_only = await repo.list_metadata_ids(missing_items=[CompletenessItem.DIRECTORS])
        assert set(ids_only) == {ids["no_director"], ids["not_scraped"], ids["bare"]}
        unscraped = await repo.list_metadata_ids(missing_items=[CompletenessItem.DIRECTORS], missing_unscraped=True)
        assert set(unscraped) == {ids["bare"]}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_empty_selection_is_no_filter(self, repo: Repository):
        await _seed(repo)
        _, total = await repo.list_metadata(missing_items=[])
        assert total == 4


class TestObtainedImages:
    """(fork) 开着下载的图片 / 预告片要真下到才算有: 下不到的候选地址留在表里等重试, 不算有图. SQL 与 Python 同一口径."""

    _PICS = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001jp-1.jpg"
    _AWS = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc00001/abc00001jp-1.jpg"
    _ARCHIVED = "https://web.archive.org/web/id_/https://pics.dmm.co.jp/digital/video/abc00001/abc00001jp-1.jpg"

    @staticmethod
    async def _add_rows(repo: Repository, rows: list[tuple[str, dict[str, object]]]) -> None:
        async with repo._session() as session:
            for index, (url, meta) in enumerate(rows):
                session.add(Resource(url=url, file_path=f"aa/{index:04d}.jpg", meta=dict(meta)))
            await session.commit()

    @pytest.mark.parametrize(
        ("item", "urls", "rows", "downloaded", "expected"),
        [
            # 海报地址都没下到 (下架 / 占位图被拒): 缺, 来源给过地址算没刮到
            (CompletenessItem.POSTER, ["http://x.test/p.jpg"], [], True, CompletenessState.MISSING),
            (CompletenessItem.POSTER, ["http://x.test/p.jpg"], [("http://x.test/p.jpg", {})], True, "present"),
            # 资源行认成占位图: 不算下到
            (
                CompletenessItem.POSTER,
                ["http://x.test/p.jpg"],
                [("http://x.test/p.jpg", {"placeholder": {"sha256": "x"}})],
                True,
                CompletenessState.MISSING,
            ),
            # 第二个候选下到了也算有; 裁出的海报 (内部地址) 算有
            (
                CompletenessItem.POSTER,
                ["http://x.test/a.jpg", "http://x.test/b.jpg"],
                [("http://x.test/b.jpg", {})],
                True,
                "present",
            ),
            (CompletenessItem.POSTER, ["/api/resources/0123abcd"], [], True, "present"),
            # 不下载的类型: 地址本身就是成果
            (CompletenessItem.TRAILER, ["http://x.test/v.mp4"], [], False, "present"),
            (CompletenessItem.TRAILER, ["http://x.test/v.mp4"], [], True, CompletenessState.MISSING),
            # 剧照: 原址没下到、存档副本下到了算有 (pics 与 aws 写法都认); 存档副本只给剧照认
            (CompletenessItem.EXTRAFANART, [_PICS], [(_ARCHIVED, {})], True, "present"),
            (CompletenessItem.EXTRAFANART, [_AWS], [(_ARCHIVED, {})], True, "present"),
            (CompletenessItem.EXTRAFANART, [_PICS], [], True, CompletenessState.MISSING),
            (CompletenessItem.THUMB, [_PICS], [(_ARCHIVED, {})], True, CompletenessState.MISSING),
            (  # (fork, Q46) 片商官网剧照的存档副本
                CompletenessItem.EXTRAFANART,
                ["https://moodyz.com/contents/works/midd982/midd982jp-01.jpg"],
                [("https://web.archive.org/web/id_/https://moodyz.com/contents/works/midd982/midd982jp-01.jpg", {})],
                True,
                "present",
            ),
        ],
    )
    @pytest.mark.asyncio(loop_scope="function")
    async def test_sql_and_python_agree(
        self,
        repo: Repository,
        item: CompletenessItem,
        urls: list[str],
        rows: list[tuple[str, dict[str, object]]],
        downloaded: bool,
        expected: CompletenessState | str,
    ) -> None:
        column = {
            CompletenessItem.POSTER: "poster_urls",
            CompletenessItem.THUMB: "thumb_urls",
            CompletenessItem.TRAILER: "trailer_urls",
        }
        fields: dict[str, object] = (
            {"extrafanart_urls": {"site": list(urls)}}
            if item is CompletenessItem.EXTRAFANART
            else {column[item]: list(urls)}
        )
        raw_key = {"extrafanart_urls": "extrafanart"}.get(next(iter(fields)), next(iter(fields)))
        meta = await repo.upsert_metadata(number="IMG-001", raw={"site": {raw_key: list(urls)}}, **fields)  # type: ignore[arg-type]
        assert meta.id is not None
        await self._add_rows(repo, rows)
        items = frozenset({item}) if downloaded else frozenset()

        usable = await repo.usable_resource_keys(resource_keys(meta, items))
        state = evaluate(meta, downloaded=items, usable=usable)[item]
        assert state is (CompletenessState.PRESENT if expected == "present" else expected)
        found, _ = await repo.list_metadata(missing_items=[item], missing_downloaded=items)
        assert (found != []) is (expected != "present")
        _, stats = await repo.completeness_stats(items)
        assert stats[item][0] == (0 if expected == "present" else 1)

    def test_archive_key_matches_the_archive_module(self) -> None:
        """``db.completeness`` 不能导入 media (循环导入), 存档键的算法与 ``media.archive_still`` 对拍."""
        assert f"{RESOURCE_URL_PREFIX}/" == INTERNAL_URL_PREFIX
        assert archive_key("x") == f"{ARCHIVE_KEY_PREFIX}x"
        for url in (
            self._PICS,
            self._AWS,
            "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/abc001/abc001jp-2.jpg",
            "https://pics.dmm.co.jp/mono/movie/adult/abc001/abc001jp-2.jpg",
        ):
            original = archive_original_url(url)
            assert original is not None and archive_key_of(url) == archive_key(original), url
        assert archive_key_of("https://x.test/a.jpg") is None
        maker = "https://moodyz.com/contents/works/midd982/midd982jp-01.jpg"  # (fork, Q46) 片商官网剧照
        assert archive_key_of(maker) == archive_key(maker)
