"""占位图自动规则 2 (``judge_small_by_other_sites``): 判占位要求有可比的图, 且同类 (封面 / 海报) 里还有别的候选."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from amane.media import placeholder_auto
from amane.media.cover_hash import MISMATCH_DISTANCE
from amane.media.placeholder_scan import Usage
from amane.media.placeholders import REASON_UNCALIBRATED

if TYPE_CHECKING:
    from pathlib import Path

SMALL = "https://a.example/small.jpg"
OTHER = "https://b.example/other.jpg"
SHA = "a" * 64


def _store(kind: str) -> SimpleNamespace:
    entry = {"reason": REASON_UNCALIBRATED, "url": SMALL, "sha256": SHA, "kind": kind}
    return SimpleNamespace(ledger=SimpleNamespace(snapshot=lambda: {"suspects": {SHA: entry}}))


def _repo(**urls: list[str]) -> SimpleNamespace:
    async def get(_number: str) -> SimpleNamespace:
        return SimpleNamespace(thumb_urls=urls.get("thumb_urls", []), poster_urls=urls.get("poster_urls", []))

    return SimpleNamespace(get_metadata_by_number=get)


def _usages(kind: str) -> dict[str, list[Usage]]:
    """同 ``collect_usages``: 本片引用的网址都在里面 (不在的是暂停处理的片, 不打开)."""
    return {url: [Usage("movie", kind, number="ABC-001")] for url in (SMALL, OTHER)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "urls", "expected"),
    [
        ("poster", {"poster_urls": [SMALL, OTHER]}, "placeholder"),  # 同类里有别的候选: 判占位
        ("poster", {"thumb_urls": [OTHER], "poster_urls": [SMALL]}, None),  # 只有跨类的可比图: 留给用户
        ("cover", {"thumb_urls": [SMALL, OTHER]}, "placeholder"),
    ],
)
async def test_placeholder_needs_another_candidate_of_the_same_kind(
    monkeypatch: pytest.MonkeyPatch, kind: str, urls: dict[str, list[str]], expected: str | None
) -> None:
    async def facts(_store: object, _url: str) -> object:
        return object()

    monkeypatch.setattr(placeholder_auto, "_facts", facts)
    monkeypatch.setattr(placeholder_auto, "distance", lambda _a, _b: MISMATCH_DISTANCE + 5)
    verdicts = await placeholder_auto.judge_small_by_other_sites(
        _store(kind),  # type: ignore[arg-type]
        _repo(**urls),  # type: ignore[arg-type]
        _usages(kind),
    )
    assert [v.verdict for v in verdicts] == ([expected] if expected else [])


@pytest.mark.asyncio
async def test_similar_images_are_normal_regardless_of_candidates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def facts(_store: object, _url: str) -> object:
        return object()

    monkeypatch.setattr(placeholder_auto, "_facts", facts)
    monkeypatch.setattr(placeholder_auto, "distance", lambda _a, _b: 0)
    verdicts = await placeholder_auto.judge_small_by_other_sites(
        _store("poster"),  # type: ignore[arg-type]
        _repo(thumb_urls=[OTHER], poster_urls=[SMALL]),  # type: ignore[arg-type]
        _usages("poster"),
    )
    assert [v.verdict for v in verdicts] == ["normal"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("referenced", "opened"),
    [
        ((OTHER,), []),  # 待审小图属于暂停处理的片: 什么都不读
        ((SMALL,), [SMALL]),  # 别站的图属于暂停处理的片: 只读待审小图
    ],
)
async def test_images_of_held_films_are_not_opened(
    monkeypatch: pytest.MonkeyPatch, referenced: tuple[str, ...], opened: list[str]
) -> None:
    read: list[str] = []

    async def facts(_store: object, url: str) -> object:
        read.append(url)
        return object()

    monkeypatch.setattr(placeholder_auto, "_facts", facts)
    monkeypatch.setattr(placeholder_auto, "distance", lambda _a, _b: 0)
    await placeholder_auto.judge_small_by_other_sites(
        _store("poster"),  # type: ignore[arg-type]
        _repo(poster_urls=[SMALL, OTHER]),  # type: ignore[arg-type]
        {url: [Usage("movie", "poster", number="ABC-001")] for url in referenced},
    )
    assert read == opened
