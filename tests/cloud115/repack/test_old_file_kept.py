"""换包后的旧文件在钥匙导出之前留着 (Q357). 只从扫描与处理这两个入口进."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .bench import VIDEO, Bench, archive

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

OLD = "/片/ABC-001/ABC-001.rar"


@pytest.mark.asyncio
async def test_repacking_does_not_delete_the_old_file_before_the_key_is_exported(
    repo: Repository, fake_rar: str, tmp_path: Path
) -> None:
    """(Q357) 钥匙没导出过: 新包传上去、核对过了, 旧文件也不进回收站."""
    bench = Bench(repo, fake_rar, tmp_path / "work")
    bench.exported = False
    bench.courier.put(OLD, archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    await bench.process(await bench.only())

    assert OLD in bench.files()
    assert bench.cloud.recycle == []
