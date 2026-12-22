"""(fork) 给存量弃置片补写 ``.data`` 包的任务: 只补没有 .data 的、rar 还在的; 已有的不动; 取消弃置后 rar 与 .data 都原处不动."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from amane.db.discard import DiscardRecord
from amane.handlers import DiscardDataPackHandler, DiscardDataPackPayload
from amane.library.discard_pack import METADATA_NAME
from tests.handlers.discard_packs import read_pack
from tests.handlers.test_discard import _make

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from tests.handlers.test_discard import _Case


async def _discard_without_pack(case: _Case) -> list[Path]:
    """走一遍弃置, 再把 .data 与记录里的 data_path 去掉, 模拟这条规则之前弃置的片."""
    result = await case.discard().handle(case.payload())
    assert result.success is True, result.error
    packs = sorted(case.root.rglob("*.data"))
    for pack in packs:
        pack.unlink()
    fresh = await case.refreshed()
    record = DiscardRecord.model_validate(fresh.discard)
    for archive in record.archives:
        archive.data_path = None
    assert fresh.id is not None
    await case.repo.set_discard_record(fresh.id, record)
    return packs


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_writes_missing_packs_and_records_paths(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar, stems=("ABC-123.cd1", "ABC-123.cd2"))
    expected = await _discard_without_pack(case)
    assert not list(case.root.rglob("*.data"))

    result = await DiscardDataPackHandler(case.repo, case.hot).handle(DiscardDataPackPayload())

    assert result.success is True, result.error
    assert result.result is not None and result.result.written == 2
    packs = sorted(case.root.rglob("*.data"))
    assert [p.name for p in packs] == [p.name for p in expected]
    data = json.loads(read_pack(packs[0], fake_rar)[METADATA_NAME])
    assert data["number"] == "ABC-123" and data["discard"]["reasons"] == ["画质差"]
    record = DiscardRecord.model_validate((await case.refreshed()).discard)
    assert sorted(a.data_path or "" for a in record.archives) == sorted(str(p) for p in packs)


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_is_idempotent_and_keeps_existing_packs(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    result = await case.discard().handle(case.payload())  # 弃置时已经写了 .data
    assert result.success is True, result.error
    [pack] = sorted(case.root.rglob("*.data"))
    before = pack.stat().st_mtime_ns

    run = await DiscardDataPackHandler(case.repo, case.hot).handle(DiscardDataPackPayload())

    assert run.result is not None and run.result.written == 0 and run.result.already == 1
    assert pack.stat().st_mtime_ns == before


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_skips_when_archive_is_gone(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    await _discard_without_pack(case)
    [archive] = case.archives()
    archive.unlink()

    run = await DiscardDataPackHandler(case.repo, case.hot).handle(DiscardDataPackPayload())

    assert run.result is not None and run.result.written == 0 and run.result.skipped == 1
    assert not list(case.root.rglob("*.data"))
    record = DiscardRecord.model_validate((await case.refreshed()).discard)
    assert record.archives[0].data_path is None


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_adopts_a_data_pack_left_without_a_record(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    [pack] = sorted(case.root.rglob("*.data"))
    fresh = await case.refreshed()
    record = DiscardRecord.model_validate(fresh.discard)
    record.archives[0].data_path = None  # 模拟: 包写好了、记录没落库
    assert fresh.id is not None
    await case.repo.set_discard_record(fresh.id, record)

    run = await DiscardDataPackHandler(case.repo, case.hot).handle(DiscardDataPackPayload())

    assert run.result is not None and run.result.skipped == 0 and run.result.written == 0
    assert DiscardRecord.model_validate((await case.refreshed()).discard).archives[0].data_path == str(pack)


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_skips_an_archive_that_only_sits_in_another_folder(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    """rar 从 115 取回后放在别的子文件夹: 算还在, 但不往登记的旧位置写包 (那里没有 rar)."""
    case = await _make(repo, tmp_path, fake_rar)
    await _discard_without_pack(case)
    [archive] = case.archives()
    (case.root / "fetched").mkdir()
    archive.rename(case.root / "fetched" / archive.name)

    run = await DiscardDataPackHandler(case.repo, case.hot).handle(DiscardDataPackPayload())

    assert run.result is not None and run.result.written == 0 and run.result.skipped == 1
    assert not list(case.root.rglob("*.data"))
