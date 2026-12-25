"""(fork) 图片资源的每日维护: 下载临时文件的清理与占位图扫描."""

from __future__ import annotations

import gc
import os
import sys
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy.exc import SQLAlchemyError

from amane.config.manager import ScrapingConfig
from amane.db.models import Resource
from amane.media import daily_upkeep, placeholder_scan
from amane.media.daily_upkeep import remove_stale_parts
from amane.media.resource_store import META_PLACEHOLDER
from amane.parsing import ContentType

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

_UUID = "0123456789abcdef" * 2
_NAME = "a1b2c3d4e5f60718"


@pytest.mark.asyncio
async def test_only_own_old_unregistered_temps_are_removed(resource_store: ResourceStore, tmp_path: Path) -> None:
    base = tmp_path / "resources"
    old = time.time() - 2 * 24 * 3600

    def make(rel: str, *, mtime: float = old) -> Path:
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        os.utime(path, (mtime, mtime))
        return path

    ours = [
        make(f"a1/{_NAME}.{_UUID}.part.mp4"),
        make(f"a1/{_NAME}.{_UUID}.part.mp4.89abcdef.part"),
        make(f"a1/{_NAME}.{_UUID}.part.jpg"),
        make(f"a1/{_NAME}.jpg.89abcdef.part"),
        make(f"_import/{_UUID}.part"),
    ]
    registered = f"a1/{_NAME}.{_UUID}.part.png"
    kept = [
        make(f"a1/{_NAME}.{_UUID}.part.gif", mtime=time.time() - 3600),  # 还不到一天
        make(registered),
        make("a1/movie.part1.mp4"),
        make("a1/holiday.part"),
        make(f"a1/{_NAME}.jpg"),
    ]
    async with resource_store._session() as session:
        session.add(Resource(url="http://x/registered.png", file_path=registered, content_hash="h", size=1))
        await session.commit()

    removed = await remove_stale_parts(resource_store)

    assert sorted(removed) == sorted(ours)
    assert all(not p.exists() for p in ours) and all(p.exists() for p in kept)


@pytest.mark.asyncio
async def test_shared_url_mark_is_not_served(resource_store: ResourceStore, tmp_path: Path) -> None:
    """标成多个番号共用的行, 资源库和完整度一样当作没有."""
    path = tmp_path / "resources" / "a1" / "x.jpg"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x")
    async with resource_store._session() as session:
        session.add(
            Resource(
                url="http://x/shared.jpg",
                file_path="a1/x.jpg",
                content_hash="h",
                size=1,
                meta={META_PLACEHOLDER: {"sha256": "h", "by": "auto:shared_url"}},
            )
        )
        await session.commit()
    assert await resource_store.resolve("http://x/shared.jpg") is None
    assert await resource_store.rows_for(["http://x/shared.jpg"]) == {}


@pytest.mark.asyncio
async def test_daily_upkeep_runs_both_steps_once_a_day(
    resource_store: ResourceStore, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []

    async def parts(store: ResourceStore) -> list[Path]:
        ran.append("parts")
        raise OSError("disk")  # 一步出错不耽误另一步

    async def scan(*args: object) -> None:
        ran.append("scan")

    monkeypatch.setattr(daily_upkeep, "remove_stale_parts", parts)
    monkeypatch.setattr(daily_upkeep, "scan_placeholders", scan)
    upkeep = daily_upkeep.daily_image_upkeep(resource_store, repo, None)  # type: ignore[arg-type]
    await upkeep()
    await upkeep()
    assert ran == ["parts", "scan"]


@pytest.mark.asyncio
async def test_daily_scan_marks_no_image_rows(resource_store: ResourceStore, repo: Repository, tmp_path: Path) -> None:
    async with resource_store._session() as session:
        session.add(Resource(url="http://x/img_no.jpg", file_path="a1/n.jpg", content_hash="h", size=1))
        await session.commit()
    config = SimpleNamespace(hot=SimpleNamespace(scraping=ScrapingConfig()))
    await daily_upkeep.scan_placeholders(resource_store, repo, config)  # type: ignore[arg-type]
    row = await resource_store.get_by_url("http://x/img_no.jpg")
    assert row is not None and META_PLACEHOLDER in row.meta


@pytest.mark.asyncio
async def test_daily_scan_leaves_held_films_alone(
    resource_store: ResourceStore, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with resource_store._session() as session:
        for name in ("held", "free"):
            session.add(
                Resource(url=f"http://x/{name}/img_no.jpg", file_path=f"a1/{name}.jpg", content_hash=name, size=1)
            )
        await session.commit()
    config = SimpleNamespace(hot=SimpleNamespace(scraping=ScrapingConfig()))

    async def held(_repo: Repository) -> tuple[list[int], set[str]]:
        return [], {"http://x/held/img_no.jpg"}

    monkeypatch.setattr(daily_upkeep, "_held", held)
    await daily_upkeep.scan_placeholders(resource_store, repo, config)  # type: ignore[arg-type]
    marked = {r.url for r in await resource_store.list_all() if META_PLACEHOLDER in (r.meta or {})}
    assert marked == {"http://x/free/img_no.jpg"}

    async def broken(_repo: Repository) -> tuple[list[int], set[str]]:
        raise OSError("db")

    monkeypatch.setattr(daily_upkeep, "_held", broken)
    await resource_store.patch_meta("http://x/free/img_no.jpg", remove=[META_PLACEHOLDER])
    with pytest.raises(OSError):
        await daily_upkeep.scan_placeholders(resource_store, repo, config)  # type: ignore[arg-type]
    assert not [r for r in await resource_store.list_all() if META_PLACEHOLDER in (r.meta or {})]


@pytest.mark.asyncio
async def test_shared_url_mark_is_lifted_only_when_no_longer_shared(
    resource_store: ResourceStore, repo: Repository
) -> None:
    mark = {META_PLACEHOLDER: {"sha256": "h", "by": "auto:shared_url"}}
    manual = {META_PLACEHOLDER: {"sha256": "h"}}
    urls = {"gone": mark, "still-in-snapshots": mark, "by-hand": manual}
    async with resource_store._session() as session:
        for name, meta in urls.items():
            session.add(
                Resource(
                    url=f"http://x/{name}.jpg", file_path=f"a1/{name}.jpg", content_hash="h", size=1, meta=dict(meta)
                )
            )
        await session.commit()
    for number in ("ABC-001", "ABC-002"):
        await repo.upsert_metadata(
            number=number,
            content_type=ContentType.CENSORED,
            raw={"javbus": {"thumb_urls": ["http://x/still-in-snapshots.jpg"]}},
        )
    config = SimpleNamespace(hot=SimpleNamespace(scraping=ScrapingConfig()))

    await daily_upkeep.scan_placeholders(resource_store, repo, config)  # type: ignore[arg-type]

    marked = {r.url for r in await resource_store.list_all() if META_PLACEHOLDER in (r.meta or {})}
    assert marked == {"http://x/still-in-snapshots.jpg", "http://x/by-hand.jpg"}


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", ["unreadable_table", "too_many", "too_big"])
async def test_temps_are_kept_when_in_doubt(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    base = tmp_path / "resources"
    old = time.time() - 2 * 24 * 3600
    paths = [base / "a1" / f"{_NAME}.{_UUID}.part.{n}" for n in ("jpg", "png")]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"xx")
        os.utime(path, (old, old))
    if trouble == "unreadable_table":

        async def broken(_paths: list[str]) -> set[str]:
            raise SQLAlchemyError("locked")

        monkeypatch.setattr(resource_store, "registered_paths", broken)
    else:
        monkeypatch.setattr(daily_upkeep, "MAX_FILES" if trouble == "too_many" else "MAX_BYTES", 1)

    assert await remove_stale_parts(resource_store) == []
    assert all(p.exists() for p in paths)


@pytest.mark.asyncio
async def test_scan_judges_off_the_event_loop_and_writes_the_review_list_once(
    resource_store: ResourceStore, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with resource_store._session() as session:
        for n in range(3):
            session.add(Resource(url=f"http://x/{n}.jpg", file_path=f"a1/{n}.jpg", content_hash="same", size=30000))
        await session.commit()
    for n in range(3):
        await repo.upsert_metadata(
            number=f"ABC-00{n}", content_type=ContentType.CENSORED, thumb_urls=[f"http://x/{n}.jpg"]
        )
    loop_thread = threading.get_ident()
    threads: list[int] = []
    collecting: list[bool] = []
    real = placeholder_scan.evaluate_rows

    def judged(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        collecting.append(gc.isenabled())
        return real(*args, **kwargs)

    writes: list[int] = []
    save = resource_store.ledger._save

    def counted(data: dict[str, Any]) -> None:
        writes.append(len(data["suspects"]))
        save(data)

    monkeypatch.setattr(placeholder_scan, "evaluate_rows", judged)
    monkeypatch.setattr(resource_store.ledger, "_save", counted)
    config = SimpleNamespace(hot=SimpleNamespace(scraping=ScrapingConfig(placeholder_auto=False)))

    await daily_upkeep.scan_placeholders(resource_store, repo, config)  # type: ignore[arg-type]

    assert threads and loop_thread not in threads
    assert collecting == [False]  # 扫描期间不做全量回收
    assert gc.isenabled()
    assert writes == [3]


def _link_dir(link: Path, target: Path) -> None:
    """Windows 上建目录联接 (不需要权限), 别处建符号链接."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.asyncio
async def test_temps_behind_a_linked_directory_are_not_touched(resource_store: ResourceStore, tmp_path: Path) -> None:
    base = resource_store.tree_root("resources")
    assert base is not None
    outside = tmp_path / "outside"
    outside.mkdir()
    base.mkdir(parents=True, exist_ok=True)
    foreign = outside / f"{_NAME}.{_UUID}.part"
    foreign.write_bytes(b"x")
    old = time.time() - 3 * 86400
    os.utime(foreign, (old, old))
    _link_dir(base / "linked", outside)

    assert await remove_stale_parts(resource_store) == []
    assert foreign.exists()
