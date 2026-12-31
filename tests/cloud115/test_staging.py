"""两个服务给同一部片起出同一个包名时, 「打包暂存」里互不删对方的包 (G07-17)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from amane.cloud115.classify import MAX_NAME_BYTES
from amane.cloud115.jobs.sending import Sender
from amane.cloud115.repack.originals import pack_name
from amane.cloud115.scope import Scope
from amane.cloud115.staging import Staging, staged_name
from amane.config.manager import Cloud115Config

from .fake import FakeCloud115, Node

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _names() -> tuple[str, str]:
    job: Any = SimpleNamespace(id=1, number="SSIS-001", variant="")
    ctx: Any = SimpleNamespace(repo=None, connection=SimpleNamespace(api=None, remote=None))
    source: Any = SimpleNamespace(folder="DMM-原版", generation=None)
    return Sender(job, ctx).video_names(source, None, None)[0], pack_name("SSIS-001", None, "DMM-原版", (None, None))


class _Courier:
    def __init__(self, fake: FakeCloud115) -> None:
        self.fake = fake

    async def upload(self, pack: Path, *, folder_id: str, name: str, sha1: str) -> None:
        new_id = str(next(self.fake._ids))
        self.fake.nodes[new_id] = Node(new_id, folder_id, name, False, pack.stat().st_size, sha1)


async def test_the_second_service_keeps_the_first_services_staged_pack(tmp_path: Path) -> None:
    from_job, from_repack = _names()
    assert from_job == from_repack, "两边名字本来就相同"

    fake = FakeCloud115()
    scope = Scope.from_config(Cloud115Config(include_paths=["/片"]))
    lock = asyncio.Lock()
    courier: Any = _Courier(fake)

    def staging() -> Staging:
        return Staging(fake, courier, scope, 100, remote=lock)

    first = tmp_path / "a.rar"
    first.write_bytes(b"a" * 5)
    second = tmp_path / "b.rar"
    second.write_bytes(b"b" * 6)
    kept = await staging().put(first, from_repack, owner="r1", size=5, sha1="A" * 40)
    other = await staging().put(second, from_job, owner="j1", size=6, sha1="B" * 40)

    assert {kept.id, other.id} <= set(fake.nodes) and kept.id != other.id and not fake.recycle


async def test_a_pack_renamed_but_never_moved_is_replaced_only_by_its_own_task(tmp_path: Path) -> None:
    """改回包名后没能移走, 重新打的包内容不同: 记录里是自己改过名的才删."""
    fake = FakeCloud115()
    scope = Scope.from_config(Cloud115Config(include_paths=["/片"]))
    courier: Any = _Courier(fake)
    staging = Staging(fake, courier, scope, 100, remote=asyncio.Lock())
    left = fake.add("/Amane/打包暂存/x.rar", size=3, sha1="C" * 40)
    pack = tmp_path / "a.rar"
    pack.write_bytes(b"a" * 5)

    await staging.put(pack, "x.rar", owner="r1", size=5, sha1="A" * 40)
    assert left in fake.nodes and not fake.recycle

    fake.nodes = {key: node for key, node in fake.nodes.items() if node.name != staged_name("x.rar", "r1")}
    await staging.put(pack, "x.rar", owner="r1", size=5, sha1="A" * 40, ours={left})
    assert left not in fake.nodes


async def test_an_unmarked_pack_with_the_same_content_is_taken_over(tmp_path: Path) -> None:
    """升级前传到暂存的包名字不带记号: 内容一样就认, 不重传."""
    fake = FakeCloud115()
    scope = Scope.from_config(Cloud115Config(include_paths=["/片"]))
    courier: Any = _Courier(fake)
    old = fake.add("/Amane/打包暂存/x.rar", size=5, sha1="A" * 40)
    pack = tmp_path / "a.rar"
    pack.write_bytes(b"a" * 5)
    count = len(fake.nodes)

    entry = await Staging(fake, courier, scope, 100, remote=asyncio.Lock()).put(
        pack, "x.rar", owner="r1", size=5, sha1="A" * 40
    )

    assert (entry.id, len(fake.nodes), fake.recycle) == (old, count, [])


async def test_a_staged_name_stays_within_the_limit_of_115() -> None:
    name = staged_name("片" * 90 + ".rar", "r123456")
    assert len(name.encode()) <= MAX_NAME_BYTES and name.endswith(" ~r123456.rar")
