"""弃置包上传: 放在哪、叫什么, 不重传、不覆盖, 出错后接着做."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select

from amane.cloud115.api import Rejected, Unreachable
from amane.cloud115.jobs import pack_upload
from amane.cloud115.repack.table import refresh_originals
from amane.config.manager import DiscardKey, HotSettings
from amane.db.cloud115_models import Cloud115JobProblem, Cloud115JobStatus
from amane.db.models import DiscardPack, Metadata
from amane.enums import TaskType
from amane.handlers.models import DiscardRestorePayload
from amane.library.pack_io import MEDIA_NAME
from amane.library.rar import RarOpenError

from ...handlers.test_discard_internal import _restore
from ..repack.bench import KEY, VIDEO, archive
from .bench import until

if TYPE_CHECKING:
    from .conftest import Film

FOLDER = "/原档/单集/ABC/ABC-123"
TAIL = "1080P-30fps.rar"
SIDE = {f"{FOLDER}/ABC-123.data", f"{FOLDER}/ABC-123.internal"}

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_a_film_goes_up_whole_and_can_still_be_undiscarded(film: Film) -> None:
    await film.discard()

    job = await film.bench.upload(film.id)

    assert (job.status, job.problem, job.detail) == (Cloud115JobStatus.DONE, None, None)
    # 来源不知道: 视频包放「NAS版」, 等用户选了来源再归位. 不是本程序转的, 版本号 v00.
    assert film.bench.on_cloud() == {f"{FOLDER}/NAS版/ABC-123-NAS版-v00-{TAIL}", *SIDE}
    packs = await film.bench.packs("ABC-123")
    assert {kind: row.remote_path for kind, row in packs.items()} == {
        "video": f"{FOLDER}/NAS版/ABC-123-NAS版-v00-{TAIL}",
        "data": f"{FOLDER}/ABC-123.data",
        "internal": f"{FOLDER}/ABC-123.internal",
    }
    assert film.local() == {f"已上传/lib/ABC-123/ABC-123.{kind}" for kind in ("rar", "data", "internal")}
    row = await film.bench.repo.cloud115_file(packs["video"].remote_id or "")
    assert row is not None and row.effective_number == "ABC-123" and row.sha1 == packs["video"].sha1
    assert job.size == sum(row.size or 0 for row in packs.values())

    back = await _restore(film.case, film.store)

    assert back.success is True, back.error
    assert film.case.videos[0].read_bytes() == VIDEO


@pytest.mark.parametrize(
    ("originals", "folder"),
    [
        (["/片/DMM/ABC-123.mp4"], "DMM-NAS版"),
        (["/片/DMM/ABC-123.mp4", "/片/DMM/另一份/ABC-123.mp4"], "DMM-NAS版"),
        (["/片/DMM/ABC-123.mp4", "/片/IKOA/ABC-123.mp4"], "NAS版"),
        (["/片/DMM/ABC-124.mp4"], "NAS版"),
    ],
)
async def test_source_follows_the_only_original_on_115(film: Film, originals: list[str], folder: str) -> None:
    film.bench.change(folder_rules=[])
    for index, path in enumerate(originals):
        film.bench.courier.put(path, VIDEO + bytes([index]))
    await film.bench.scan()
    await refresh_originals(film.bench.repo, film.bench.hot.cloud115)
    await film.discard()

    job = await film.bench.upload(film.id)

    assert job.status == Cloud115JobStatus.DONE, job.detail
    assert f"{FOLDER}/{folder}/ABC-123-{folder}-v00-{TAIL}" in film.bench.on_cloud()


async def test_same_content_is_not_sent_twice(film: Film) -> None:
    await film.discard()
    kept = film.bench.courier.put("/片/旧的/ABC-123.rar", film.pack.read_bytes())
    await film.bench.scan()

    assert (await film.bench.upload(film.id)).status == Cloud115JobStatus.DONE

    assert film.bench.courier.uploads == 2
    assert (await film.bench.packs("ABC-123"))["video"].remote_id == kept


async def test_another_file_with_the_name_is_never_overwritten(film: Film) -> None:
    await film.discard()
    film.bench.courier.put(f"{FOLDER}/NAS版/abc-123-nas版-v00-{TAIL}", b"someone else")
    film.bench.courier.put(f"{FOLDER}/ABC-123.data", b"someone else")
    await film.bench.scan()

    job = await film.bench.upload(film.id)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.TARGET_TAKEN)
    [taken] = [i for i in film.bench.cloud.nodes if film.bench.cloud.path_of(i) == f"{FOLDER}/ABC-123.data"]
    await film.bench.cloud.delete(taken)
    assert job.id is not None and await film.bench.service.retry(job.id)
    assert (await film.bench.settled(job)).status == Cloud115JobStatus.DONE
    assert f"{FOLDER}/NAS版/ABC-123-NAS版-v00-2-{TAIL}" in film.bench.on_cloud()


@pytest.mark.parametrize("password", [None, "旧密码"])
async def test_packs_without_media_info_or_password_are_packed_again(film: Film, password: str | None) -> None:
    """早先打的包: 解开、补上媒体信息、换成现在的钥匙, 旧的留着; 弃置记录改指新的, 照样能撤销."""
    old = DiscardKey(id="old", password=password) if password is not None else None
    film.key(old)
    await film.discard()
    repo = film.bench.repo
    record = await film.bench.record(film.id)
    bare = record.archives[0].model_copy(update={"picture": None})
    assert await repo.switch_discard_pack(film.id, "没有这个包", bare) is False
    await _forget_media_info(film, password)
    film.key(KEY)
    if old is not None:
        film.bench.hot.discard.keys.append(old)
        film.case.hot.discard.keys.append(old)

    job = await film.bench.upload(film.id)

    assert job.status == Cloud115JobStatus.DONE, job.detail
    [name] = [path for path in film.bench.on_cloud() if path.endswith(".rar")]
    assert name == f"{FOLDER}/NAS版/ABC-123-NAS版-v00-{TAIL}"
    [body] = [film.bench.courier.content[i] for i in film.bench.cloud.nodes if film.bench.cloud.path_of(i) == name]
    packed = json.loads(body)
    assert packed["password"] == KEY.password and MEDIA_NAME in packed["files"]
    assert {"旧包/lib/ABC-123/ABC-123.rar", "已上传/lib/ABC-123/ABC-123.rar"} <= film.local()
    back = await _restore(film.case, film.store)
    assert back.success is True, back.error
    assert film.case.videos[0].read_bytes() == VIDEO


async def _forget_media_info(film: Film, password: str | None) -> None:
    """把视频包改回没有媒体信息的样子: 包里、清单里与弃置记录里都没有."""
    path = film.pack
    files = {name: bytes.fromhex(body) for name, body in json.loads(path.read_bytes())["files"].items()}
    del files[MEDIA_NAME]
    lines = files["SHA1SUMS"].decode().splitlines(keepends=True)
    files["SHA1SUMS"] = "".join(line for line in lines if MEDIA_NAME not in line).encode()
    content = archive(files, password)
    path.write_bytes(content)
    async with film.bench.repo._write_session() as session:  # pyright: ignore[reportPrivateUsage]
        row = (await session.exec(select(DiscardPack).where(DiscardPack.path == str(path)))).one()
        row.size, row.sha1 = len(content), hashlib.sha1(content).hexdigest().upper()
        found = await session.get(Metadata, film.id)
        assert found is not None and found.discard is not None
        archives = [{**item, "picture": None} for item in found.discard["archives"]]
        found.discard = {**found.discard, "archives": archives}
        session.add(row)
        session.add(found)
        await session.commit()


async def test_refused_upload_can_be_retried_and_sent_packs_stay(film: Film) -> None:
    await film.discard()
    film.bench.cloud.fail["move"] = Rejected("不收")

    job = await film.bench.upload(film.id)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.REJECTED)
    assert job.id is not None and await film.bench.service.retry(job.id)
    assert (await film.bench.settled(job)).status == Cloud115JobStatus.DONE
    assert film.bench.courier.uploads == 3  # 传到「打包暂存」的那一个没有重传


async def test_a_pack_this_job_renamed_but_never_moved_is_replaced(film: Film) -> None:
    """改回包名后移动被拒, 暂存里那份又和本机的包不一样: 按这件事的改名记录认出是自己传的, 删掉重传."""
    await film.discard()
    film.bench.cloud.fail["move"] = Rejected("不收")
    job = await film.bench.upload(film.id)
    assert job.id is not None and job.status == Cloud115JobStatus.PROBLEM
    [left] = [
        node
        for node in film.bench.cloud.nodes.values()
        if not node.is_dir and film.bench.cloud.path_of(node.id).startswith("/原档/打包暂存/")
    ]
    left.sha1 = "0" * 40

    assert await film.bench.service.retry(job.id)

    assert (await film.bench.settled(job)).status == Cloud115JobStatus.DONE
    assert left.id not in film.bench.cloud.nodes and film.bench.courier.uploads == 4


async def test_restored_or_busy_films_are_left_alone(film: Film) -> None:
    await film.discard()
    task = await film.bench.repo.create_task(TaskType.DISCARD_RESTORE, DiscardRestorePayload(metadata_id=film.id))

    job = await film.bench.upload(film.id)

    assert (job.status, job.problem) == (Cloud115JobStatus.WAITING, Cloud115JobProblem.BUSY)
    assert task.id is not None and film.bench.on_cloud() == set()
    await film.bench.repo.clear_metadata_discard(film.id)
    await film.bench.repo.delete_tasks([task.id])
    assert job.id is not None and await film.bench.service.retry(job.id)
    job = await film.bench.settled(job)
    assert (job.status, job.problem) == (Cloud115JobStatus.CANCELED, Cloud115JobProblem.NOT_DISCARDED)
    assert film.bench.on_cloud() == set()


async def test_unlocked_pack_needs_a_password(film: Film) -> None:
    """没加密的旧包传之前要重新打包加密: 没设密码就停下, 不传."""
    film.key(None)
    await film.discard()

    job = await film.bench.upload(film.id)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.NO_PASSWORD)
    assert film.bench.on_cloud() == set()


async def test_offline_keeps_the_place(film: Film) -> None:
    await film.discard()
    film.bench.courier.fail["upload"] = [Unreachable("断了")]
    job = await film.bench.queue_upload(film.id)
    film.bench.service.start()

    async def why() -> str:
        row = await film.bench.repo.cloud115_job(job.id or 0)
        assert row is not None
        return f"{await film.bench.why()} job={row.status} problem={row.problem} detail={row.detail}"

    await until(lambda: film.bench.service.offline, why)
    row = await film.bench.repo.cloud115_job(job.id or 0)
    assert row is not None and row.status == Cloud115JobStatus.WORKING

    await film.bench.service.resume()

    assert (await film.bench.settled(job)).status == Cloud115JobStatus.DONE


async def test_a_pack_moved_but_not_indexed_is_not_sent_again(film: Film, monkeypatch: pytest.MonkeyPatch) -> None:
    await film.discard()
    real = film.bench.repo.cloud115_index_file
    broke: list[bool] = []

    async def die(*args: object, **kwargs: object) -> None:
        if not broke:
            broke.append(True)
            raise Unreachable("Timeout")  # 移到位了, 索引还没记
        await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(film.bench.repo, "cloud115_index_file", die)
    job = await film.bench.queue_upload(film.id)
    film.bench.service.start()
    await until(lambda: film.bench.service.offline)
    assert broke
    sent = film.bench.courier.uploads
    there = film.bench.on_cloud()

    await film.bench.service.resume()
    again = await film.bench.settled(job)

    assert again.status == Cloud115JobStatus.DONE, again.detail
    assert film.bench.courier.uploads == sent + 2  # 只再传数据包与缓存包, 视频包不再传
    assert there <= film.bench.on_cloud() and len(film.bench.on_cloud()) == len(there) + 2


async def test_a_pack_that_cannot_be_opened_is_not_called_broken(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 查重时打不开包 (被占用) 是本机的毛病, 原样抛给服务."""
    monkeypatch.setattr(pack_upload, "provenance", AsyncMock(side_effect=RarOpenError("打不开")))
    sender = SimpleNamespace(
        _ctx=SimpleNamespace(hot=HotSettings()),
        _repo=None,
        _versions=None,
        _job=SimpleNamespace(match_key="k"),
    )
    parcel = SimpleNamespace(archive=SimpleNamespace(picture=None), path=Path("x.rar"))

    with pytest.raises(RarOpenError):
        await pack_upload._Upload._provenance(cast("Any", sender), cast("Any", parcel))
