"""(fork) 手工分类映射的一次性核对与修改记录."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.enums import GenreMappingAction, GenreMappingOrigin, Language
from amane.handlers.genre_manual_audit import settle_manual_genre_mappings
from amane.parsing.genre_canon import genre_key, load_genres

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

CHEER = next(g.code for g in load_genres() if g.ja == "尻フェチ")


async def _map(repo: Repository, name: str, code: str) -> None:
    await repo.set_genre_mapping(name, GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, code=code, reason="人工判定")


async def test_manual_rows_are_settled_once(repo: Repository) -> None:
    other = next(g.code for g in load_genres() if g.code != CHEER)
    await _map(repo, "尻フェチ", CHEER)  # 与类别表相同
    await _map(repo, "巨乳", other)  # 类别表另有结论
    await _map(repo, "编出来的写法", CHEER)  # 表里没有

    counts = await settle_manual_genre_mappings(repo, Language.ZH_CN)

    assert counts == {"same": 1, "rejudged": 1, "kept": 1}
    rows = await repo.get_genre_mappings([genre_key(n) for n in ("尻フェチ", "巨乳", "编出来的写法")])
    assert rows[genre_key("尻フェチ")].origin is GenreMappingOrigin.RULE
    reseeded = rows.get(genre_key("巨乳"))
    assert reseeded is None or reseeded.origin is not GenreMappingOrigin.MANUAL
    assert rows[genre_key("编出来的写法")].origin is GenreMappingOrigin.MANUAL
    logged = await repo.list_genre_changes()
    old = next(r for r in logged if r.source_name == "巨乳")
    assert old.before_evidence is not None and old.before_evidence["row"]["code"] == other

    await _map(repo, "巨乳", other)  # 之后用户新判的不再核对
    assert await settle_manual_genre_mappings(repo, Language.ZH_CN) == {}
