"""(fork) 115 网盘与转码各表的表头排序: 默认顺序不变, 升降序, 空值最后, 翻页不重不漏, 非法字段 422."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from amane.cloud115.classify import Classifier
from amane.cloud115.parts import BARE_SPECIAL
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.config.manager import Cloud115Config
from amane.db.cloud115_models import (
    Cloud115Job,
    Cloud115JobKind,
    Cloud115JobStatus,
    Cloud115Op,
    Cloud115OpKind,
    Cloud115OpReason,
    Cloud115OpStatus,
    Cloud115Original,
    Cloud115OriginalStatus,
)
from amane.db.transcode_models import TranscodeJob, TranscodeOrigin, TranscodeStatus, TranscodeVerdict

from ..cloud115.fake import FakeCloud115

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

type Expected = dict[str, tuple[list[Any], list[Any]]]


def _at(hour: int) -> datetime:
    return datetime(2026, 1, 1, hour, tzinfo=UTC)


async def _pages(client: AsyncClient, url: str, key: str, field: str, size: int, params: dict[str, Any]) -> list[Any]:
    """一页 ``size`` 条翻到底, 取每条的 ``field``."""
    found: list[Any] = []
    offset = 0
    while True:
        response = await client.get(url, params={**params, "limit": size, "offset": offset})
        assert response.status_code == 200, response.text
        page = response.json()
        rows = page[key]
        if not rows:
            assert len(found) == page["total"]
            return found
        found.extend(_field(row, field) for row in rows)
        offset += size


def _field(row: dict[str, Any], field: str) -> Any:
    for part in field.split("."):
        row = row[part]  # type: ignore[assignment]
    return row


async def _check(
    client: AsyncClient,
    url: str,
    field: str,
    default: list[Any],
    expected: Expected,
    *,
    key: str = "items",
    params: dict[str, Any] | None = None,
) -> None:
    base = params or {}
    assert await _pages(client, url, key, field, 100, base) == default
    for sort, (ascending, descending) in expected.items():
        for order, want in (("asc", ascending), ("desc", descending)):
            for size in (1, 2, 100):
                got = await _pages(client, url, key, field, size, {**base, "sort": sort, "order": order})
                assert got == want, (sort, order, size)
    assert (await client.get(url, params={**base, "sort": "nope"})).status_code == 422
    assert (await client.get(url, params={**base, "order": "up"})).status_code == 422


async def _scan(client: AsyncClient, repo: Repository, fake: FakeCloud115, **extra: Any) -> None:
    chosen = {"include_paths": ["/片"], "trusted_paths": ["/片"], "junk_keyword_max_mb": 0, **extra}
    assert (await client.patch("config", json={"cloud115": chosen})).status_code == 200
    cfg = Cloud115Config.model_validate(chosen)
    await Scanner(fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100).run()


async def test_files(client: AsyncClient, repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/片/a/ABC-003.mp4", size=10, sha1="A1")
    fake.add("/片/b/abc-002.mp4", size=30, sha1="A2")
    fake.add("/片/c/Zzz.mp4", size=20, sha1="A3")
    fake.add("/片/d/ABC-001.mp4", size=40, sha1="A4")
    await _scan(client, repo, fake)
    three, two, none, one = "ABC-003.mp4", "abc-002.mp4", "Zzz.mp4", "ABC-001.mp4"
    await _check(
        client,
        "cloud115/files",
        "name",
        [three, two, none, one],
        {
            "name": ([one, two, three, none], [none, three, two, one]),
            "number": ([one, two, three, none], [three, two, one, none]),
            "size": ([three, none, two, one], [one, two, none, three]),
        },
        params={"category": "video"},
    )
    # 不带分类时含文件夹: 按大小排, 升降序文件夹都在最后
    response = await client.get("cloud115/files")
    default = [item["name"] for item in response.json()["items"]]
    folders = [name for name in default if not name.endswith(".mp4")]
    assert {"a", "b", "c", "d"} <= set(folders)
    await _check(
        client,
        "cloud115/files",
        "name",
        default,
        {"size": ([three, none, two, one, *folders], [one, two, none, three, *folders])},
    )


async def test_sources(client: AsyncClient, repo: Repository) -> None:
    fake = FakeCloud115()
    folders = ["/片", "/片/B", "/片/a", "/片/a", "/片/a", "/片/c", "/片/c"]
    for index, folder in enumerate(folders):
        fake.add(f"{folder}/ABC-{index:03}.mp4", size=10, sha1=f"A{index}")
    await _scan(client, repo, fake)
    own, upper, lower, last = "/片", "/片/B", "/片/a", "/片/c"
    await _check(
        client,
        "cloud115/sources",
        "path",
        [own, upper, lower, last],
        {
            # 直接放在当前文件夹里的那一行没有文件夹名: 按名称排时在最后
            "folder": ([lower, upper, last, own], [last, upper, lower, own]),
            "files": ([own, upper, last, lower], [lower, last, own, upper]),
        },
        key="folders",
        params={"parent": "/片"},
    )


async def test_plan(client: AsyncClient, repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/片/a/ABC-001.mp4", size=10, sha1="A1")
    fake.add("/片/a/c.xyz", size=5)
    fake.add("/片/a/B.url", size=9)
    fake.add("/片/a/a.url", size=1)
    await _scan(client, repo, fake, junk_extensions=[".url", ".xyz"])
    params = {"view": "junk"}
    response = await client.get("cloud115/plan", params=params)
    default = [item["file"]["name"] for item in response.json()["items"]]
    assert sorted(default) == ["B.url", "a.url", "c.xyz"]
    urls = [name for name in default if name.endswith(".url")]
    await _check(
        client,
        "cloud115/plan",
        "file.name",
        default,
        {
            "file": (["a.url", "B.url", "c.xyz"], ["c.xyz", "B.url", "a.url"]),
            "result": ([*urls, "c.xyz"], ["c.xyz", *urls]),
            "size": (["a.url", "c.xyz", "B.url"], ["B.url", "c.xyz", "a.url"]),
        },
        params=params,
    )


async def test_plan_keeps_what_is_not_copied_apart(client: AsyncClient, repo: Repository) -> None:
    """复制归档方式: 归档外的垃圾只是不复制, 按「结果」排时不和真要删的混在一起."""
    fake = FakeCloud115()
    fake.add("/Amane/x/ABC-002.mp4", size=20, sha1="A2")  # 只清影片文件夹里的垃圾
    fake.add("/片/a/ABC-001.mp4", size=10, sha1="A1")
    fake.add("/Amane/x/c.xyz", size=1)
    fake.add("/Amane/x/d.url", size=2)
    fake.add("/片/a/a.url", size=3)
    fake.add("/片/a/b.xyz", size=4)
    await _scan(client, repo, fake, junk_extensions=[".url", ".xyz"])
    for order, want in (("asc", ["d.url", "c.xyz", "a.url", "b.xyz"]), ("desc", ["b.xyz", "a.url", "c.xyz", "d.url"])):
        response = await client.get("cloud115/plan", params={"view": "junk", "sort": "result", "order": order})
        items = response.json()["items"]
        assert [item["file"]["name"] for item in items] == want
        assert [item["kept"] for item in items] == [name in {"a.url", "b.xyz"} for name in want]


async def test_batches(client: AsyncClient, repo: Repository) -> None:
    done, undone, pending = Cloud115OpStatus.DONE, Cloud115OpStatus.UNDONE, Cloud115OpStatus.PENDING
    failed = Cloud115OpStatus.UNDO_FAILED
    batches = {
        1: (3, [done, done, done]),
        2: (1, [undone]),
        3: (2, [done, pending]),
        4: (4, [done, failed]),
        5: (5, [undone, failed]),
    }
    for batch, (hour, statuses) in batches.items():
        for status in statuses:
            await repo.cloud115_add_op(
                Cloud115Op(
                    batch=batch,
                    kind=Cloud115OpKind.MOVE,
                    reason=Cloud115OpReason.JUNK,
                    file_id="f",
                    path_before="/a",
                    status=status.value,
                    created_at=_at(hour),
                )
            )
    await _check(
        client,
        "cloud115/batches",
        "batch",
        [5, 4, 3, 2, 1],
        {
            "time": ([2, 3, 1, 4, 5], [5, 4, 1, 3, 2]),
            "content": ([2, 5, 4, 3, 1], [1, 5, 4, 3, 2]),
            # 有撤销失败的批按撤销失败排, 不论其余是完成还是已撤销
            "status": ([3, 1, 2, 5, 4], [5, 4, 2, 1, 3]),
        },
    )


async def test_originals(client: AsyncClient, repo: Repository) -> None:
    status = Cloud115OriginalStatus
    rows: list[tuple[str | None, int | None, Cloud115OriginalStatus, str, int, int | None, int | None, int]] = [
        ("abc002", None, status.PROBLEM, "/片/B/x.rar", 30, None, None, 2),
        ("abc001", 2, status.VERIFIED, "/片/a/x.rar", 10, 1080, 100, 3),
        (None, None, status.PENDING, "/片/c/x.rar", 20, 720, 500, 1),
        ("abc001", 1, status.WORKING, "/片/a/y.rar", 40, 1080, 50, 4),
    ]
    async with repo._write_session() as session:
        for index, (key, cd, state, origin, size, height, duration, hour) in enumerate(rows, start=1):
            session.add(
                Cloud115Original(
                    id=index,
                    source_id=str(index),
                    number=key,
                    match_key=key,
                    cd=cd,
                    version="DMM",
                    version_folder="DMM-原版",
                    origin=origin,
                    path=origin,
                    packing="rar",
                    status=state,
                    size=size,
                    height=height,
                    duration_s=duration,
                    updated_at=_at(hour),
                )
            )
        await session.commit()
    await _check(
        client,
        "cloud115/repack/originals",
        "id",
        [3, 4, 2, 1],
        {
            "number": ([4, 2, 1, 3], [1, 2, 4, 3]),
            "status": ([3, 4, 2, 1], [1, 2, 4, 3]),
            "folder": ([4, 2, 1, 3], [3, 1, 4, 2]),
            "size": ([2, 3, 1, 4], [4, 1, 3, 2]),
            "video": ([3, 4, 2, 1], [2, 4, 3, 1]),
            "updated_at": ([3, 1, 2, 4], [4, 2, 1, 3]),
        },
    )


async def test_original_specials_follow_the_parts(client: AsyncClient, repo: Repository) -> None:
    async with repo._write_session() as session:
        for index, cd in enumerate([-2, BARE_SPECIAL, 2, -1, 1], start=1):
            session.add(
                Cloud115Original(
                    id=index,
                    source_id=str(index),
                    number="FC2-001",
                    match_key="fc2001",
                    cd=cd,
                    version="DMM",
                    version_folder="DMM-原版",
                    origin=f"/片/{index}.mp4",
                    path=f"/片/{index}.mp4",
                    packing="bare",
                    status=Cloud115OriginalStatus.PENDING,
                    size=1,
                    updated_at=_at(1),
                )
            )
        await session.commit()
    order = [5, 3, 2, 4, 1]  # CD1、CD2、SP、SP1、SP2
    await _check(client, "cloud115/repack/originals", "id", order, {"number": (order, order[::-1])})


async def test_transfers(app: FastAPI, client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    await app.state.runtime.cloud115_jobs.aclose()
    kind, status = Cloud115JobKind, Cloud115JobStatus
    rows = [
        (kind.UPLOAD, status.DONE, "abc002", 0, 1),
        (kind.FETCH, status.WORKING, "abc003", 20, 2),
        (kind.CLOUD, status.PROBLEM, "abc001", 10, 3),
        (kind.UPLOAD, status.PENDING, "abc004", 30, 4),
    ]
    async with repo._write_session() as session:
        for index, (what, state, key, size, hour) in enumerate(rows, start=1):
            session.add(
                Cloud115Job(
                    id=index, kind=what, status=state, number=key, match_key=key, size=size, updated_at=_at(hour)
                )
            )
        await session.commit()
    await _check(
        client,
        "cloud115/jobs",
        "id",
        [2, 4, 3, 1],
        {
            "number": ([3, 1, 2, 4], [4, 2, 1, 3]),
            "kind": ([4, 1, 2, 3], [3, 2, 4, 1]),
            "status": ([4, 2, 3, 1], [1, 3, 2, 4]),
            "size": ([3, 2, 4, 1], [4, 2, 3, 1]),
            "updated_at": ([1, 2, 3, 4], [4, 3, 2, 1]),
        },
    )


async def test_transcode_jobs(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    status, verdict = TranscodeStatus, TranscodeVerdict
    rows: list[tuple[str, TranscodeStatus, int, int | None, TranscodeVerdict | None]] = [
        ("abc002", status.DONE, 30, 5, verdict.WORSE),
        ("abc001", status.PENDING, 10, None, None),
        ("", status.PROBLEM, 40, None, None),
        ("abc003", status.WORKING, 20, 8, verdict.BETTER),
    ]
    ids = []
    for index, (key, state, source, output, result) in enumerate(rows):
        [row] = await repo.add_transcode_jobs(
            [
                TranscodeJob(
                    origin=TranscodeOrigin.PICKED,
                    number=key or None,
                    match_key=key,
                    status=state,
                    source=f"/in/{index}.mkv",
                    source_size=source,
                    source_mtime_ns=1,
                    output_size=output,
                    verdict=result,
                )
            ]
        )
        ids.append(row.id)
    first, second, third, fourth = ids
    await _check(
        client,
        "transcode",
        "id",
        [fourth, second, third, first],
        {
            "number": ([second, first, fourth, third], [fourth, first, second, third]),
            "status": ([second, fourth, third, first], [first, third, fourth, second]),
            "source_size": ([second, fourth, first, third], [third, first, fourth, second]),
            "output_size": ([first, fourth, second, third], [fourth, first, second, third]),
            "verdict": ([fourth, first, second, third], [first, fourth, second, third]),
        },
    )


async def test_sources_by_recognized_source_and_transcoded(client: AsyncClient, repo: Repository) -> None:
    """(fork, Q589) 来源表的「识别成 / 来源 / 转码」也能按表头排."""
    fake = FakeCloud115()
    for index, folder in enumerate(["/片", "/片/B", "/片/a", "/片/c"]):
        fake.add(f"{folder}/ABC-{index:03}.mp4", size=10, sha1=f"A{index}")
    rules = [{"path": "/片/c", "version": "破解"}, {"path": "/片/a", "transcoded": True}]
    await _scan(client, repo, fake, folder_rules=rules)
    own, upper, lower, last = "/片", "/片/B", "/片/a", "/片/c"
    default = [own, upper, lower, last]
    await _check(
        client,
        "cloud115/sources",
        "path",
        default,
        {
            "recognized": ([last, own, upper, lower], [last, own, upper, lower]),  # 只有一个认出版本, 空值保持默认顺序
            "source": ([last, own, upper, lower], [last, own, upper, lower]),
            "transcoded": ([own, upper, last, lower], [lower, own, upper, last]),
        },
        key="folders",
        params={"parent": "/片"},
    )


_OLD_FILE = {"id": "1", "parent_id": "0", "name": "x.rar", "path": "/片/x.rar", "size": 1, "pick_code": None}


async def test_originals_by_sha1_and_key(client: AsyncClient, repo: Repository) -> None:
    """(fork, Q589) 原版核实的 SHA-1 与密钥列能排, 空值在最后."""
    rows: list[tuple[str | None, str | None, str | None]] = [
        ("C", None, "k3"),
        (None, "A", None),
        (None, None, "k1"),
        ("B", None, "k2"),
    ]
    async with repo._write_session() as session:
        for index, (pack, old, key) in enumerate(rows, start=1):
            session.add(
                Cloud115Original(
                    id=index,
                    source_id=str(index),
                    version="DMM",
                    version_folder="DMM-原版",
                    origin="/片/x.rar",
                    path="/片/x.rar",
                    packing="rar",
                    sources=[{**_OLD_FILE, "sha1": old}] if old else [],
                    pack_sha1=pack,
                    key_id=key,
                )
            )
        await session.commit()
    await _check(
        client,
        "cloud115/repack/originals",
        "id",
        [1, 2, 3, 4],
        {"sha1": ([2, 4, 1, 3], [1, 4, 2, 3]), "key": ([3, 4, 1, 2], [1, 4, 3, 2])},
    )


async def test_transfers_by_place(app: FastAPI, client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    """(fork, Q589) 传输表的「位置」列能排."""
    await app.state.runtime.cloud115_jobs.aclose()
    kind, status = Cloud115JobKind, Cloud115JobStatus
    rows = [
        (kind.UPLOAD, {"files": [{"name": "x.mp4", "size": 1, "cloud_path": "/c/x.mp4"}]}),
        (kind.FETCH, {"files": [{"name": "x.mp4", "size": 1, "local_path": "/A/x.mp4"}]}),
        (kind.CLOUD, {"cloud_files": [{"id": "1", "parent_id": "0", "name": "x.mp4", "size": 1, "path": "/b/x.mp4"}]}),
        (kind.UPLOAD, {}),
    ]
    async with repo._write_session() as session:
        for index, (what, plan) in enumerate(rows, start=1):
            session.add(
                Cloud115Job(
                    id=index,
                    kind=what,
                    status=status.DONE,
                    number=f"ABC-{index:03}",
                    match_key=f"k{index}",
                    plan=plan,
                    updated_at=_at(9 - index),
                )
            )
        await session.commit()
    default = [1, 2, 3, 4]
    got = [row["id"] for row in (await client.get("cloud115/jobs")).json()["items"]]
    assert got == default
    for order, want in (("asc", [2, 3, 1, 4]), ("desc", [1, 3, 2, 4])):
        response = await client.get("cloud115/jobs", params={"sort": "place", "order": order})
        assert [row["id"] for row in response.json()["items"]] == want, order
