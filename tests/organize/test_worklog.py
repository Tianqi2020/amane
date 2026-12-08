"""tests for amane.organize.worklog -- 整理工作文件."""

from pathlib import Path

import pytest

from amane.library.rules import WORK_LOG_FILENAME, WORK_PROGRESS_FILENAME
from amane.organize.worklog import PROGRESS_LIST_LIMIT, OrganizeWorklog, RemainingFile, WorkResult


@pytest.mark.asyncio(loop_scope="function")
async def test_progress_lists_at_most_limit_and_states_the_total(tmp_path: Path) -> None:
    worklog = OrganizeWorklog(tmp_path, (), "源库", "/src")
    remaining = [RemainingFile(path=f"/src/{i:05d}.mp4", scraped=i % 2 == 0) for i in range(PROGRESS_LIST_LIMIT + 5)]

    await worklog.finish(remaining)

    lines = (tmp_path / WORK_PROGRESS_FILENAME).read_text(encoding="utf-8").splitlines()
    listed = [line for line in lines if line.endswith(".mp4")]
    assert len(listed) == PROGRESS_LIST_LIMIT
    assert listed[0] == "已刮削待处理\t/src/00000.mp4" and listed[1].startswith("未刮削\t")
    assert f"本库还剩 {PROGRESS_LIST_LIMIT + 5} 条记录 (还在本库, 即没有整理完)" in lines
    assert f"只列出前 {PROGRESS_LIST_LIMIT} 条, 共 {PROGRESS_LIST_LIMIT + 5} 条" in lines


@pytest.mark.asyncio(loop_scope="function")
async def test_record_appends_rows_with_a_single_header_and_survives_unwritable_directory(tmp_path: Path) -> None:
    worklog = OrganizeWorklog(tmp_path, (), "源库", "/src")
    await worklog.record(WorkResult.ORGANIZED, number="A-1", source="/src/a.mp4", dest=tmp_path / "A-1" / "a.mp4")
    await worklog.record(WorkResult.FAILED, number=None, source='/src/b,"x".mp4', note="含逗号, 与引号")

    text = (tmp_path / WORK_LOG_FILENAME).read_bytes().decode("utf-8-sig")
    assert text.count("时间,来源库,番号,原路径,结果,新路径,说明") == 1
    assert text.count("\r\n") == 3 and '"/src/b,""x"".mp4"' in text
    assert worklog.counts[WorkResult.ORGANIZED] == 1 and worklog.counts[WorkResult.FAILED] == 1

    # 目录不存在: 记录与进度都只记警告, 不抛.
    broken = OrganizeWorklog(tmp_path / "missing", (), "源库", "/src")
    await broken.record(WorkResult.FAILED, number="A-1", source="/src/a.mp4")
    await broken.finish([])
    assert not (tmp_path / "missing").exists()
