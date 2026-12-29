"""从 Emby 读播放记录 (用假客户端, 不联网)."""

from typing import TYPE_CHECKING, Any, Self

import pytest

from amane.config import MediaServerConfig
from amane.javlibrary_sync.emby_watched import NOT_CONFIGURED, UNAVAILABLE, refresh_watched
from amane.media_server import MediaServerError

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _item(number: str, **data: Any) -> dict[str, Any]:
    return {"Id": number, "Path": f"D:\\films\\{number}\\{number}.mp4", "UserData": data}


class FakeEmby:
    def __init__(self, items: dict[str, list[dict[str, Any]]], error: bool = False) -> None:
        self.items = items
        self.error = error

    def __call__(self, cfg: MediaServerConfig) -> Self:
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def list_user_ids(self) -> list[str]:
        if self.error:
            raise MediaServerError("x")
        return list(self.items)

    async def list_user_videos(self, user_id: str) -> list[dict[str, Any]]:
        return self.items[user_id]


CFG = MediaServerConfig(url="http://emby.test", api_key="k")


async def _emby(repo: Repository) -> set[str]:
    return {m.number for m in await repo.watch_marks() if m.from_emby}


async def test_any_playback_of_any_user_counts(repo: Repository) -> None:
    client = FakeEmby(
        {
            "u1": [_item("AAA-001", Played=True), _item("BBB-002"), _item("CCC-003", PlaybackPositionTicks=5)],
            "u2": [_item("BBB-002", PlayCount=1), {"Id": "x", "Path": "/v/holiday.mp4", "UserData": {"Played": True}}],
        }
    )

    report = await refresh_watched(repo, CFG, client)

    assert (report.watched, report.unrecognized) == (3, 1)
    assert await _emby(repo) == {"AAA-001", "BBB-002", "CCC-003"}


async def test_cleared_only_while_the_item_is_still_there(repo: Repository) -> None:
    await refresh_watched(repo, CFG, FakeEmby({"u": [_item("AAA-001", Played=True), _item("BBB-002", Played=True)]}))

    report = await refresh_watched(repo, CFG, FakeEmby({"u": [_item("AAA-001")]}))  # BBB 条目没了

    assert (report.removed, report.kept) == (1, 1)
    assert await _emby(repo) == {"BBB-002"}
    [kept] = [m for m in await repo.watch_marks() if m.number == "BBB-002"]
    assert kept.from_emby


async def test_nothing_changes_when_the_read_fails_or_is_off(repo: Repository) -> None:
    await refresh_watched(repo, CFG, FakeEmby({"u": [_item("AAA-001", Played=True)]}))

    assert (await refresh_watched(repo, CFG, FakeEmby({}, error=True))).status == UNAVAILABLE
    assert (await refresh_watched(repo, CFG, FakeEmby({}))).status == UNAVAILABLE  # 一个用户都没有
    assert (await refresh_watched(repo, MediaServerConfig(), FakeEmby({}))).status == NOT_CONFIGURED
    assert await _emby(repo) == {"AAA-001"}
