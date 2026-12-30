"""RC1 G07-17: 「打包暂存」里同名不同内容的包会被先删后传, 两个服务的同名包互删.

前提: 同一部片同一来源的同一个版本, 重新打包 (115 原档) 与弃置包上传 (传输任务) 按同一规则起名 ``pack_name``, 两次加密的内容不同;
两边都传到归档文件夹的同一个「打包暂存」. 重新打包传完到移走之间 (移动失败时会一直留着) 另一边开传.
断言: 一个服务传自己的包, 不删掉另一个服务还没移走的包. (第一条先证明两边确实会起出同一个名字.)
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from amane.cloud115.jobs.sending import Sender
from amane.cloud115.repack.originals import pack_name
from amane.cloud115.scope import Scope
from amane.cloud115.staging import Staging
from amane.config.manager import Cloud115Config
from tests.cloud115.fake import FakeCloud115, Node

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _names() -> tuple[str, str]:
    job = SimpleNamespace(id=1, number="SSIS-001", variant="")
    ctx = SimpleNamespace(repo=None, connection=SimpleNamespace(api=None, remote=None))
    sender = Sender(job, ctx)  # type: ignore[arg-type]
    source = SimpleNamespace(folder="DMM-原版", generation=None)
    from_job = sender.video_names(source, None, None)[0]  # type: ignore[arg-type]
    from_repack = pack_name("SSIS-001", None, "DMM-原版", (None, None))
    return from_job, from_repack


class Courier:
    def __init__(self, fake: FakeCloud115) -> None:
        self.fake = fake

    async def upload(self, pack: Path, *, folder_id: str, name: str, sha1: str) -> None:
        new_id = str(next(self.fake._ids))
        self.fake.nodes[new_id] = Node(new_id, folder_id, name, False, int(pack.stat().st_size), sha1)


async def test_the_second_service_keeps_the_first_services_staged_pack(tmp_path: Path) -> None:
    from_job, from_repack = _names()
    assert from_job == from_repack, "两边名字本来就不同"

    fake = FakeCloud115()
    scope = Scope.from_config(Cloud115Config(include_paths=["/片"]))
    lock = asyncio.Lock()

    def staging() -> Staging:
        return Staging(fake, Courier(fake), scope, 100, remote=lock)  # type: ignore[arg-type]

    first: Any = tmp_path / "a.rar"
    first.write_bytes(b"a" * 5)
    second: Any = tmp_path / "b.rar"
    second.write_bytes(b"b" * 6)
    kept = await staging().put(first, from_repack, size=5, sha1="A" * 40)
    await staging().put(second, from_job, size=6, sha1="B" * 40)

    assert kept.id in fake.nodes, f"先传好的包被删进回收站: {[n.name for _, n, _ in fake.recycle]}"
