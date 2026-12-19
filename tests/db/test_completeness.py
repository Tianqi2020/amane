"""信息完整度: SQL 判定与 Python 判定对拍, 以及列表筛选 / 统计 / 接口接线."""

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.db.completeness import CompletenessState, evaluate
from amane.db.repo_types import WriteMode
from amane.enums import CompletenessItem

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
