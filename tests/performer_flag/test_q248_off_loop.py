"""(fork, Q248) 演员类别的同步与重算: 成批的解析 / 转换不在事件循环线程上做."""

import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from amane.performer_flag import av_somurie, nhpedia, r18, store, sync
from amane.performer_flag.kinds import ListSource, SourceActor, SourceWork
from amane.performer_flag.store import ListStore

pytestmark = pytest.mark.asyncio


def watch(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> list[bool]:
    """记下 ``module.name`` 每次调用是不是在事件循环线程上."""
    original: Callable[..., Any] = getattr(module, name)
    loop_thread = threading.get_ident()
    calls: list[bool] = []

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        calls.append(threading.get_ident() == loop_thread)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, wrapper)
    return calls


async def test_q248_list_rows_are_converted_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lists = ListStore(tmp_path / "lists.db")
    try:
        await lists.upsert_actors(
            [SourceActor(source=ListSource.NHPEDIA, key="a", name="架空花子", names=("架空花子",), url="u")]
        )
        work = SourceWork(
            source=ListSource.NHPEDIA, actor_key="a", ref="r", number_key="n", label="n", url="u", cast_size=None
        )
        await lists.replace_works(ListSource.NHPEDIA, [work], scope_actors=["a"])
        actors = watch(monkeypatch, store, "SourceActor")
        works = watch(monkeypatch, store, "SourceWork")
        assert [a.key for a in await lists.load_actors()] == ["a"]
        assert [w.ref for w in await lists.load_works()] == ["r"]
    finally:
        await lists.close()
    assert actors == [False]
    assert works == [False]


class _Fetcher:
    requests = 0

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    async def json(self, url: str) -> Any:
        return self._payload

    async def text(self, url: str, *, encoding: str) -> str:
        return ""


async def test_q248_source_pages_are_parsed_off_the_loop(
    monkeypatch: pytest.MonkeyPatch, som_categories: list[dict[str, Any]], som_posts: list[dict[str, Any]]
) -> None:
    posts = watch(monkeypatch, av_somurie, "parse_post")
    index = watch(monkeypatch, nhpedia, "parse_index")
    page = watch(monkeypatch, nhpedia, "parse_actor_page")
    cats = av_somurie.parse_categories(som_categories)
    result = await av_somurie.sync_posts(_Fetcher(som_posts[:3]), cats, modified_after=None)
    await nhpedia.fetch_index(_Fetcher(None))
    await nhpedia.fetch_actor(_Fetcher(None), "x")
    assert result.posts == 3
    assert posts and not any(posts)
    assert index == [False]
    assert page == [False]


async def test_q248_category_table_is_parsed_off_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, som_categories: list[dict[str, Any]]
) -> None:
    parsed = watch(monkeypatch, av_somurie, "parse_categories")
    lists = ListStore(tmp_path / "lists.db")
    try:
        await sync._fetch_categories(_Fetcher(som_categories[:90]), lists, 0.5)
    except av_somurie.CategoriesUnavailable:
        pass
    finally:
        await lists.close()
    assert parsed == [False]


async def test_q248_r18_rows_are_grouped_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    keyed = watch(monkeypatch, r18, "key_of_cid")

    class _Result:
        def all(self) -> list[tuple[str, int, str, list[str]]]:
            return [("架空花子", 1, "abc00001", [])]

    class _Session:
        async def execute(self, *_: Any) -> _Result:
            return _Result()

    class _Db:
        @asynccontextmanager
        async def session(self) -> AsyncGenerator[_Session]:
            yield _Session()

    found = await r18.lookup_by_names(_Db(), ["架空花子"])  # type: ignore[arg-type]
    assert found["架空花子"][0].total == 1
    assert keyed == [False]


async def test_q248_library_actors_are_built_off_the_loop(repo: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.db.repos import performer_flags

    await repo.upsert_metadata("ZZZ-001", actors=["架空花子"])
    built = watch(monkeypatch, performer_flags, "LibraryActor")
    assert [a.name for a in await repo.performer_flag_actors()] == ["架空花子"]
    assert built == [False]
