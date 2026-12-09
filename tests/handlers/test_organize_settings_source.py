"""ORGANIZE 取库设置的口径: 落盘形态取去向库, 取得与识别规则取源库; 手动与自动整理一致."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import MediaFileStatus
from amane.enums import DownloadableResource
from amane.handlers import LibraryTaskLocks, OrganizeHandler, OrganizePayload
from amane.handlers import file as file_module

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

TEMPLATE = "{number}/{number}.{ext}"


class _Env:
    def __init__(self, repo: Repository, store: ResourceStore, tmp_path: Path) -> None:
        self.repo = repo
        self.store = store
        self.src_root = tmp_path / "src"
        self.dst_root = tmp_path / "dst"
        self.src_id = 0

    async def build(self, *, src: dict[str, object], dst: dict[str, object]) -> None:
        self.src_root.mkdir()
        self.dst_root.mkdir()
        dest = await self.repo.create_library(name="去向", path=str(self.dst_root), video_template=TEMPLATE, **dst)  # type: ignore[arg-type]
        assert dest.id is not None
        source = await self.repo.create_library(
            name="源库",
            path=str(self.src_root),
            video_template="ZZZ/{number}.{ext}",
            organize_target_id=dest.id,
            **src,  # type: ignore[arg-type]
        )
        assert source.id is not None
        self.src_id = source.id

    async def add(self, number: str, *, extra: tuple[str, ...] = ()) -> Path:
        path = self.src_root / f"{number}.mp4"
        path.write_bytes(b"v")
        for suffix in extra:
            (self.src_root / f"{number}{suffix}").write_bytes(b"s")
        meta = await self.repo.upsert_metadata(number=number)
        await self.repo.create_media_file(
            self.src_id, path=str(path), number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )
        return path

    async def organize(self, payload: OrganizePayload, *, resolve: bool) -> None:
        if resolve:
            await payload.resolve(self.repo)
        handler = OrganizeHandler(self.repo, HotSettings(), self.store, None, library_locks=LibraryTaskLocks())
        result = await handler.handle(payload)
        assert result.success is True, result.error


@pytest.fixture
def env(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> _Env:
    return _Env(repo, resource_store, tmp_path)


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """记录 execute_file_operations 收到的取值, 再交给真实实现."""
    calls: list[dict[str, object]] = []
    real = file_module.execute_file_operations

    async def wrapper(*args: object, **kwargs: object):
        calls.append(kwargs)
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(file_module, "execute_file_operations", wrapper)
    return calls


async def _run(env: _Env, number: str, *, manual: bool, **payload: object) -> Path:
    await env.add(number)
    p = OrganizePayload(library_id=env.src_id, path=str(env.src_root), **payload)  # type: ignore[arg-type]
    await env.organize(p, resolve=manual)
    return env.dst_root / number / f"{number}.nfo"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("manual", [True, False])
@pytest.mark.parametrize(("src_nfo", "dst_nfo"), [(False, True), (True, False)])
async def test_write_nfo_follows_destination_library(env: _Env, manual: bool, src_nfo: bool, dst_nfo: bool) -> None:
    await env.build(src={"write_nfo": src_nfo}, dst={"write_nfo": dst_nfo})
    nfo = await _run(env, "A-001", manual=manual)
    assert nfo.exists() is dst_nfo


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("manual", [True, False])
async def test_copy_resources_follow_destination_library(env: _Env, spy: list[dict[str, object]], manual: bool) -> None:
    only_thumb = [DownloadableResource.thumb]
    await env.build(src={"copy_resources": list(DownloadableResource)}, dst={"copy_resources": only_thumb})
    await _run(env, "A-001", manual=manual)
    assert [set(c["copy_resources"]) for c in spy] == [{DownloadableResource.thumb}]  # type: ignore[call-overload]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("manual", [True, False])
async def test_explicit_payload_overrides_libraries(env: _Env, spy: list[dict[str, object]], manual: bool) -> None:
    await env.build(src={"write_nfo": True}, dst={"write_nfo": True})
    nfo = await _run(env, "A-001", manual=manual, write_nfo=False, copy_resources=[DownloadableResource.poster])
    assert nfo.exists() is False
    assert [set(c["copy_resources"]) for c in spy] == [{DownloadableResource.poster}]  # type: ignore[call-overload]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("src_ext", "dst_ext", "moved"), [([".ass"], [".srt"], True), ([".srt"], [".ass"], False)])
async def test_subtitle_extensions_follow_source_library(
    env: _Env, src_ext: list[str], dst_ext: list[str], moved: bool
) -> None:
    await env.build(src={"subtitle_extensions": src_ext}, dst={"subtitle_extensions": dst_ext})
    await env.add("A-001", extra=(".ass",))
    await env.organize(OrganizePayload(library_id=env.src_id, path=str(env.src_root)), resolve=True)
    assert any(env.dst_root.rglob("*.ass")) is moved
    assert (env.src_root / "A-001.ass").exists() is not moved
