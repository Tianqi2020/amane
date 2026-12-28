"""改名、删分类与它们的撤销之后, 已经写进媒体库的 NFO 要跟上库里的值."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from weakref import WeakKeyDictionary
from xml.etree import ElementTree

import pytest
from fastapi import Response

from amane.api.models.facets import FacetBatchAction, FacetBatchRequest, FacetRenameRequest
from amane.api.routes.facets import batch_facets, rename_facet
from amane.api.routes.undo import _follow_restore
from amane.api.support.facet_sync import submit_change_sync
from amane.config import HotSettings
from amane.db.models import FacetKind, TaskType
from amane.db.repo_types import MetadataFacetChange, WriteMode
from amane.enums import Language
from amane.handlers import NfoFieldSyncHandler, NfoFieldSyncPayload
from amane.handlers.nfo_field_sync import reverse_sync_payloads
from amane.media.nfo import render_nfo_text

if TYPE_CHECKING:
    from amane.db.repository import Repository

FIELDS: dict[str, Any] = {
    "title": "片名",
    "actors": ["演员甲", "演员乙"],
    "directors": ["导演甲"],
    "tags": ["标签甲", "标签乙"],
    "studio": "片商甲",
    "publisher": "发行甲",
    "series": "系列甲",
}


def _config(**facet: Any) -> Any:
    hot = HotSettings()
    if facet:
        hot = hot.model_copy(update={"facet_dedup": hot.facet_dedup.model_copy(update=facet)})
    return SimpleNamespace(hot=hot)


async def _films(repo: Repository, root: Path, count: int = 1) -> list[tuple[int, Path]]:
    library = await repo.create_library(name="lib", path=str(root))
    assert library.id is not None
    out: list[tuple[int, Path]] = []
    for index in range(count):
        number = f"NFF-{index:03d}"
        meta = await repo.upsert_metadata(number, **FIELDS)
        assert meta.id is not None
        folder = root / "片商甲" / number
        folder.mkdir(parents=True)
        video = folder / f"{number}.mp4"
        video.write_bytes(b"v")
        nfo = folder / f"{number}.nfo"
        nfo.write_text(render_nfo_text(meta), encoding="utf-8")
        await repo.create_media_file(library.id, path=str(video), metadata_id=meta.id, number=number)
        out.append((meta.id, nfo))
    return out


async def _sync(repo: Repository) -> int:
    """跑掉排队的 NFO 同步任务, 返回任务数."""
    tasks = await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC], limit=100)
    tasks = sorted(tasks, key=lambda t: t.id or 0)
    done = _DONE.setdefault(repo, set())
    fresh = [t for t in tasks if t.id not in done]
    for task in fresh:
        done.add(task.id)
        await NfoFieldSyncHandler(repo, HotSettings()).handle(NfoFieldSyncPayload.model_validate(task.payload))
    return len(fresh)


_DONE: WeakKeyDictionary[Repository, set[int | None]] = WeakKeyDictionary()


async def _undo_latest(repo: Repository) -> None:
    [record], _ = await repo.list_undo_records(limit=1)
    assert record.id is not None
    result = await repo.restore_undo(record.id)
    assert result is not None
    await _follow_restore(repo, cast("Any", SimpleNamespace(watcher_service=None, config=_config())), result)


async def _facet_id(repo: Repository, kind: FacetKind, name: str) -> int:
    items, _ = await repo.list_facets(kind, limit=100)
    return next(i.id for i in items if i.name == name)


CASES = [
    (FacetKind.DIRECTOR, "导演甲"),
    (FacetKind.TAG, "标签甲"),
    (FacetKind.STUDIO, "片商甲"),
    (FacetKind.PUBLISHER, "发行甲"),
    (FacetKind.SERIES, "系列甲"),
    (FacetKind.ACTOR, "演员甲"),
]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("kind", "name"), CASES)
async def test_rename_and_undo_follow_into_nfo(repo: Repository, tmp_path: Path, kind: FacetKind, name: str) -> None:
    [(_, nfo)] = await _films(repo, tmp_path / "lib")
    facet_id = await _facet_id(repo, kind, name)

    await rename_facet(kind, facet_id, FacetRenameRequest(name="改后名"), repo, _config())
    assert await _sync(repo) == 1
    text = nfo.read_text(encoding="utf-8")
    assert "改后名" in text and name not in text

    await _undo_latest(repo)
    await _sync(repo)
    text = nfo.read_text(encoding="utf-8")
    assert name in text and "改后名" not in text


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("add_rule", [False, True])
@pytest.mark.parametrize(("kind", "name"), CASES)
async def test_delete_and_undo_follow_into_nfo(
    repo: Repository, tmp_path: Path, kind: FacetKind, name: str, add_rule: bool
) -> None:
    films = await _films(repo, tmp_path / "lib", count=3)
    before = films[0][1].read_text(encoding="utf-8")
    facet_id = await _facet_id(repo, kind, name)

    await batch_facets(
        kind,
        FacetBatchRequest(action=FacetBatchAction.DELETE, facet_ids=[facet_id], add_rule=add_rule),
        repo,
        Response(),
        _config(),
    )

    assert await _sync(repo) == 1  # 三部片合成一个任务
    for _, nfo in films:
        text = nfo.read_text(encoding="utf-8")
        assert name not in text
        assert text.count("<movie>") == 1

    await _undo_latest(repo)
    await _sync(repo)
    for _, nfo in films:
        after = nfo.read_text(encoding="utf-8")
        assert sorted(line.strip() for line in after.splitlines() if "NFF-" not in line) == sorted(
            line.strip() for line in before.splitlines() if "NFF-" not in line
        )


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_without_sync_setting_leaves_nfo(repo: Repository, tmp_path: Path) -> None:
    [(_, nfo)] = await _films(repo, tmp_path / "lib")
    before = nfo.read_text(encoding="utf-8")

    await batch_facets(
        FacetKind.TAG,
        FacetBatchRequest(action=FacetBatchAction.DELETE, facet_ids=[await _facet_id(repo, FacetKind.TAG, "标签甲")]),
        repo,
        Response(),
        _config(sync_nfo=False),
    )

    assert await _sync(repo) == 0
    assert nfo.read_text(encoding="utf-8") == before


def test_reverse_sync_adds_back_a_name_the_merge_folded_away() -> None:
    change = MetadataFacetChange(metadata_id=1, before=["甲", "乙"], after=["甲"])
    [payload] = reverse_sync_payloads(FacetKind.ACTOR, [change])
    assert [(r.old, r.new) for r in payload.renames] == [("", "乙")]


def _element_names(nfo: Path, tag: str) -> list[str]:
    root = ElementTree.fromstring(nfo.read_text(encoding="utf-8"))
    return sorted((e.findtext("name") or e.text or "").strip() for e in root.findall(tag))


@pytest.mark.asyncio(loop_scope="function")
async def test_undoing_a_translation_merge_keeps_the_other_tag(repo: Repository, tmp_path: Path) -> None:
    films = await _films(repo, tmp_path / "lib", count=2)
    for (film, nfo), tags in zip(films, (["旧名"], ["旧名", "已有"]), strict=True):
        meta = await repo.update_metadata(film, mode=WriteMode.MANUAL, tags=tags)
        assert meta is not None
        await repo.set_metadata_locks(film, [])  # (fork) 手动写入加的用户锁会挡住改译名, 这里看的是没锁的片
        nfo.write_text(render_nfo_text(meta), encoding="utf-8")
    row = await repo.add_tag_translation("src", "旧名", Language.ZH_CN)
    changed = await repo.set_tag_translation(row.id or 0, "已有")
    assert changed is not None and changed.facet is not None
    await submit_change_sync(repo, _config(), FacetKind.TAG, changed.facet)
    await _sync(repo)
    assert [sorted({"旧名", "已有"}.intersection(_element_names(nfo, "tag"))) for _, nfo in films] == [
        ["已有"],
        ["已有"],
    ]

    await _undo_latest(repo)
    await _sync(repo)

    assert [sorted({"旧名", "已有"}.intersection(_element_names(nfo, "tag"))) for _, nfo in films] == [
        ["旧名"],
        ["已有", "旧名"],
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_deleting_the_subtitle_tag_keeps_the_subtitle_mark(repo: Repository, tmp_path: Path) -> None:
    [(film, nfo)] = await _films(repo, tmp_path / "lib")
    meta = await repo.update_metadata(film, mode=WriteMode.MANUAL, tags=["中文字幕", "标签甲"])
    assert meta is not None
    nfo.write_text(render_nfo_text(meta, has_subtitle=True), encoding="utf-8")
    [media] = await repo.list_media_files(limit=None)
    await repo.update_media_file(media.id or 0, chinese_subtitle=True)

    facet_id = await _facet_id(repo, FacetKind.TAG, "中文字幕")
    request = FacetBatchRequest(action=FacetBatchAction.DELETE, facet_ids=[facet_id])
    await batch_facets(FacetKind.TAG, request, repo, Response(), _config())
    await _sync(repo)

    assert "中文字幕" in _element_names(nfo, "tag")


@pytest.mark.parametrize("kind", [FacetKind.ACTOR, FacetKind.DIRECTOR])
def test_reverse_sync_splits_two_names_merged_into_a_third(kind: FacetKind) -> None:
    change = MetadataFacetChange(metadata_id=1, before=["甲", "乙"], after=["丙"])
    payloads = reverse_sync_payloads(kind, [change])
    assert [(r.old, r.new) for p in payloads for r in p.renames] == [("丙", "甲"), ("", "乙")]
