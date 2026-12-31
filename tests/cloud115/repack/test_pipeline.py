"""一份原档从下载到换掉旧文件: 正常走完、各种问题停在哪里、中断后接着做."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.cloud115 import apply
from amane.cloud115.api import LoginLost, Rejected, Throttled, Unreachable
from amane.cloud115.apply import Applier
from amane.cloud115.classify import Classifier
from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.repack.inspect import MANIFEST_NAME, MD5_NAME
from amane.cloud115.repack.records import contents_of
from amane.cloud115.repack.table import FilmFolders, refresh_originals
from amane.cloud115.scope import Scope
from amane.cloud115.staging import staged_name
from amane.cloud115.transfer.download import ChecksumMismatch
from amane.db.cloud115_models import Cloud115OriginalProblem, Cloud115OriginalStatus, Cloud115OriginalStep
from amane.db.models import Metadata
from amane.handlers.cloud115 import current_plan
from amane.library.pack_io import MEDIA_NAME, SUMS_NAME

from .bench import CONFIG, KEY, TARGET, VIDEO, Bench, archive

if TYPE_CHECKING:
    from amane.cloud115.apply import ApplyReport
    from amane.db.repository import Repository


@pytest_asyncio.fixture
async def bench(repo: Repository, fake_rar: str, tmp_path: Path) -> Bench:
    return Bench(repo, fake_rar, tmp_path / "work")


@pytest.mark.asyncio
async def test_archive_is_replaced(bench: Bench) -> None:
    old = bench.courier.put(
        "/片/ABC-001/ABC-001.rar", archive({"ABC-001.mp4": VIDEO, "图/封面.jpg": b"jpg", "封面.jpg": b"2"})
    )
    await bench.scan()
    row = await bench.process(await bench.only())

    assert (row.status, row.step, row.problem) == (Cloud115OriginalStatus.VERIFIED, Cloud115OriginalStep.SWAPPED, None)
    assert bench.files() == {TARGET}
    assert (row.path, row.width, row.height) == (TARGET, 1920, 1080)
    assert "/片/ABC-001" not in bench.cloud.dirs()
    assert [node.id for _, node, _ in bench.cloud.recycle if not node.is_dir] == [old]
    inside = bench.packed()
    assert set(inside) == {"ABC-001.mp4", "图/封面.jpg", "封面.jpg", MANIFEST_NAME, MD5_NAME, MEDIA_NAME, SUMS_NAME}
    assert (inside["ABC-001.mp4"], inside["图/封面.jpg"], inside["封面.jpg"]) == (VIDEO, b"jpg", b"2")
    listing = json.loads(inside[MANIFEST_NAME])
    assert listing["number"] == "ABC-001" and listing["from"][0]["path"] == "/片/ABC-001/ABC-001.rar"
    assert [(item["folder"], item["name"]) for item in listing["files"]] == [
        ("", "ABC-001.mp4"),
        ("图", "封面.jpg"),
        ("", "封面.jpg"),
    ]
    assert listing["files"][0]["frame_rate"] == 29.97
    media = inside[MEDIA_NAME].decode()
    assert "Complete name" in media and ": ABC-001.mp4\n" in media and "29.970" in media and "AVC" in media
    assert str(bench.work) not in media
    md5 = hashlib.md5(VIDEO, usedforsecurity=False).hexdigest()
    assert f"{md5}  ABC-001.mp4\n" in inside[MD5_NAME].decode() and "  图/封面.jpg\n" in inside[MD5_NAME].decode()
    assert not (bench.work / str(row.id)).exists()

    pack = await bench.repo.cloud115_registered_pack(str(bench.work / str(row.id) / "new" / Path(TARGET).name))
    assert pack is not None and (pack.remote_id, pack.remote_path, pack.key_id) == (row.remote_id, TARGET, KEY.id)
    # 换完再盘点一遍: 索引与实际一致, 新包不会又被挑出来.
    await bench.scan()
    assert await bench.rows() == []
    assert row.remote_id is not None
    indexed = await bench.repo.cloud115_file(row.remote_id)
    assert indexed is not None and (indexed.path, indexed.match_key) == (TARGET, row.match_key)
    kept = await bench.repo.cloud115_original(row.id or 0)
    assert kept is not None and kept.status == Cloud115OriginalStatus.VERIFIED


@pytest.mark.asyncio
async def test_bare_video_and_known_password(bench: Bench) -> None:
    """没打包的视频直接打包; 旧包有密码时用设置里用过的密码打开."""
    bench.courier.put("/片/ABC-001.mp4", VIDEO)
    bench.courier.put("/片/ABC-002.rar", archive({"ABC-002.mp4": VIDEO}, password="老密码"))
    bench.discard = bench.discard.model_copy(update={"previous_passwords": ["别的", "老密码"]})
    await bench.scan()
    done = [await bench.process(row) for row in await bench.rows()]
    assert [row.status for row in done] == [Cloud115OriginalStatus.VERIFIED] * 2
    assert bench.files() == {TARGET, TARGET.replace("001", "002")}


@pytest.mark.asyncio
async def test_copy_mode_keeps_the_original(bench: Bench) -> None:
    """复制归档方式: 新包放进归档, 原文件留着, 之后不再挑它, 清单里也不复制它."""
    bench.config = CONFIG.model_copy(update={"archive_mode": "copy"})
    old = bench.courier.put("/片/ABC-001/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    row = await bench.process(await bench.only())

    assert (row.status, row.step) == (Cloud115OriginalStatus.VERIFIED, Cloud115OriginalStep.SWAPPED)
    assert bench.files() == {TARGET, "/片/ABC-001/ABC-001.rar"}
    assert bench.cloud.recycle == [] and await bench.repo.cloud115_file(old) is not None
    await bench.scan()
    assert await bench.rows() == []
    plan = await current_plan(bench.repo, bench.config, {})
    assert plan.moves == [] and plan.selected(set(Cloud115PlanKind)) == ([], [])


async def _tidy(bench: Bench) -> ApplyReport:
    """只执行清单里的「完全相同的副本」."""
    plan = await current_plan(bench.repo, CONFIG, {})
    scope, classifier = Scope.from_config(CONFIG), Classifier.from_config(CONFIG)
    applier = Applier(
        bench.cloud,
        bench.repo,
        classifier,
        batch=7,
        scan_id=1,
        scope=scope,
        step_limit=None,
        page_size=100,
        read_only=lambda _: False,
    )
    return await applier.run(*plan.selected({Cloud115PlanKind.IDENTICAL}))


@pytest.mark.asyncio
async def test_video_already_in_a_pack(bench: Bench) -> None:
    """压缩包先做; 同一个视频另有没打包的, 不下载, 列进清单由用户删."""
    bench.courier.put("/片/甲/ABC-001.mp4", VIDEO)
    bench.courier.put("/片/甲/ABC-001(1).mp4", VIDEO)
    bench.courier.put("/片/甲/ABC-002.mp4", VIDEO)
    bench.courier.put("/片/乙/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    first, *loose, other = await bench.rows()
    assert first.path == "/片/乙/ABC-001.rar" and len(loose) == 2
    await bench.process(first)
    downloads = bench.courier.downloads
    stopped = [await bench.process(row) for row in loose]
    assert {row.problem for row in stopped} == {Cloud115OriginalProblem.ALREADY_PACKED}
    assert TARGET in (stopped[0].detail or "") and bench.courier.downloads == downloads
    # 用户说照样打包的往下做, 撞上的是下一个问题.
    assert (await bench.again(stopped[0], accept=Cloud115OriginalProblem.ALREADY_PACKED)).problem == "same_name"

    [pack] = [node for node in bench.cloud.nodes.values() if node.name == Path(TARGET).name]
    whole, pack.sha1 = pack.sha1, "0" * 40
    report = await _tidy(bench)
    assert (report.deleted, report.skipped) == (0, 2) and len(bench.files()) == 4
    pack.sha1 = whole
    report = await _tidy(bench)
    assert (report.deleted, report.skipped) == (2, 0)
    assert bench.files() == {TARGET, "/片/甲/ABC-002.mp4"}  # 番号不同的不算同一份
    assert (await bench.process(other)).status == Cloud115OriginalStatus.VERIFIED
    await refresh_originals(bench.repo, CONFIG)
    assert all([await bench.repo.cloud115_original(row.id or 0) is None for row in loose])


@pytest.mark.asyncio
async def test_unchecked_pack_does_not_count(bench: Bench) -> None:
    """包里的视频打不开、没核实的, 不能拿它当理由删另一份."""
    broken = b"broken"
    bench.courier.put("/片/甲/ABC-001.mp4", broken)
    bench.courier.put("/片/乙/ABC-001.rar", archive({"ABC-001.mp4": broken}))
    await bench.scan()
    packed, loose = await bench.rows()
    packed = await bench.process(packed)
    assert (await bench.again(packed, accept=Cloud115OriginalProblem.NO_VIDEO)).status == Cloud115OriginalStatus.PACKED
    assert (await bench.process(loose)).problem == Cloud115OriginalProblem.NO_VIDEO
    assert (await _tidy(bench)).deleted == 0


async def _library(bench: Bench, runtime: int) -> None:
    async with bench.repo._session() as session:
        session.add(Metadata(number="ABC-001", runtime=runtime))
        await session.commit()


@pytest.mark.parametrize(
    ("files", "password", "problem", "acceptable"),
    [
        pytest.param({"ABC-009.mp4": VIDEO}, None, Cloud115OriginalProblem.NUMBER_MISMATCH, False, id="里面是另一部"),
        pytest.param({"说明.txt": b"x"}, None, Cloud115OriginalProblem.NO_VIDEO, True, id="没有视频"),
        pytest.param({"ABC-001.mp4": b"broken"}, None, Cloud115OriginalProblem.NO_VIDEO, True, id="视频打不开"),
        pytest.param({"ABC-001.mp4": VIDEO}, "忘了", Cloud115OriginalProblem.WRONG_PASSWORD, False, id="密码不知道"),
        pytest.param(
            {"ABC-001.mp4": VIDEO, "sha1sums": b"x"},
            None,
            Cloud115OriginalProblem.UNSUPPORTED,
            False,
            id="里面有与新清单同名的文件",
        ),
    ],
)
@pytest.mark.asyncio
async def test_problem_keeps_old_file(
    bench: Bench, files: dict[str, bytes], password: str | None, problem: Cloud115OriginalProblem, acceptable: bool
) -> None:
    bench.courier.put("/片/ABC-001.rar", archive(files, password))
    await bench.scan()
    row = await bench.process(await bench.only())
    assert (row.status, row.problem) == (Cloud115OriginalStatus.PROBLEM, problem)
    assert bench.files() == {"/片/ABC-001.rar"} and bench.courier.uploads == 0
    assert not (bench.work / str(row.id)).exists()
    row = await bench.again(row, accept=problem)
    assert row.status == (Cloud115OriginalStatus.PACKED if acceptable else Cloud115OriginalStatus.PROBLEM)
    assert ("/片/ABC-001.rar" in bench.files()) is not acceptable


@pytest.mark.parametrize(
    ("archived", "inside"), [("104ABCDE-818", "ABCDE-818"), ("ABCDE-818", "104ABCDE-818")], ids=["外面写了", "里面写了"]
)
@pytest.mark.asyncio
async def test_series_code_in_front_is_the_same_film(bench: Bench, archived: str, inside: str) -> None:
    bench.courier.put(f"/片/{archived}.rar", archive({f"{inside}.mp4": VIDEO}))
    await bench.scan()
    row = await bench.process(await bench.only())
    assert (row.status, row.number) == (Cloud115OriginalStatus.VERIFIED, archived)


@pytest.mark.asyncio
async def test_duration_compared_with_library(bench: Bench) -> None:
    await _library(bench, 120)
    bench.courier.put("/片/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    row = await bench.process(await bench.only())
    assert row.problem == Cloud115OriginalProblem.DURATION_MISMATCH and "120" in (row.detail or "")
    row = await bench.again(row, accept=Cloud115OriginalProblem.DURATION_MISMATCH)
    assert (row.status, row.duration_checked) == (Cloud115OriginalStatus.VERIFIED, False)


@pytest.mark.asyncio
async def test_same_name_needs_a_choice(bench: Bench) -> None:
    """番号、版本、清晰度都一样的两份: 第二份停下, 用户说都留时加序号."""
    bench.courier.put("/片/甲/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    bench.courier.put("/片/乙/ABC-001.rar", archive({"ABC-001.mp4": VIDEO, "多.txt": b"x"}))
    await bench.scan()
    first, second = [await bench.process(row) for row in await bench.rows()]
    assert first.status == Cloud115OriginalStatus.VERIFIED
    assert second.problem == Cloud115OriginalProblem.SAME_NAME and "内容不同" in (second.detail or "")
    second = await bench.again(second, accept=Cloud115OriginalProblem.SAME_NAME)
    assert second.status == Cloud115OriginalStatus.VERIFIED
    assert bench.files() == {TARGET, TARGET.replace("原版-1080P", "原版-2-1080P")}


@pytest.mark.asyncio
async def test_missing_volume_is_found_before_download(bench: Bench) -> None:
    body = json.loads(archive({"ABC-001.mp4": VIDEO})) | {"more": True}
    bench.courier.put("/片/ABC-001.part1.rar", json.dumps(body).encode())
    await bench.scan()
    row = await bench.process(await bench.only())
    assert (row.problem, bench.courier.downloads) == (Cloud115OriginalProblem.MISSING_VOLUME, 0)


@pytest.mark.asyncio
async def test_volumes_are_downloaded_together(bench: Bench) -> None:
    first = json.loads(archive({"ABC-001.mp4": VIDEO})) | {"more": True}
    for order in range(1, 6):
        body = first if order == 1 else {"password": None, "files": {}, "more": order < 5}
        bench.courier.put(f"/片/ABC-001.part{order}.rar", json.dumps(body).encode())
    await bench.scan()
    row = await bench.process(await bench.only())
    assert (row.status, bench.courier.downloads) == (Cloud115OriginalStatus.VERIFIED, 5)
    assert bench.courier.most_active == 3
    assert bench.files() == {TARGET}


@pytest.mark.asyncio
async def test_refused_volume_stops_the_others(bench: Bench) -> None:
    body = json.loads(archive({"ABC-001.mp4": VIDEO})) | {"more": True}
    for order in range(1, 6):
        bench.courier.put(f"/片/ABC-001.part{order}.rar", json.dumps(body | {"more": order < 5}).encode())
    await bench.scan()
    row = await bench.only()
    bench.courier.fail["download"] = [Throttled("太频繁", code=403)]
    with pytest.raises(Throttled):
        await bench.process(row)
    assert bench.courier.active == 0 and bench.courier.downloads <= 2  # 其余的不再下


@pytest.mark.asyncio
async def test_downloads_are_retried(bench: Bench) -> None:
    bench.courier.put("/片/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    row = await bench.only()
    bench.courier.fail["download"] = [ChecksumMismatch("不一致"), Rejected("没有地址")]
    assert (await bench.process(row)).status == Cloud115OriginalStatus.VERIFIED
    assert len(bench.waited) == 2


@pytest.mark.asyncio
async def test_interrupted_steps_continue(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """每一步断网后再来: 做完的不重做, 最后结果一样."""
    monkeypatch.setattr(apply, "WRITE_WAITS", (0.0,))
    bench.courier.put("/片/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    row = await bench.only()
    offline = Unreachable("断网")
    for stage, step in (
        ("read", Cloud115OriginalStep.NEW),
        ("download", Cloud115OriginalStep.NEW),
        ("upload", Cloud115OriginalStep.PACKED),
        ("move", Cloud115OriginalStep.UPLOADED),
        ("delete", Cloud115OriginalStep.PLACED),
    ):
        if stage in bench.courier.fail:
            bench.courier.fail[stage] = [offline]
        else:
            bench.cloud.fail_always[stage] = offline
        with pytest.raises(Unreachable):
            await bench.process(row)
        bench.cloud.fail_always.clear()
        kept = await bench.repo.cloud115_original(row.id or 0)
        assert kept is not None
        assert (kept.status, kept.step) == (Cloud115OriginalStatus.WORKING, step), stage
        assert [r.id for r in await bench.rows()] == [row.id]
    row = await bench.process(row)
    assert row.status == Cloud115OriginalStatus.VERIFIED and bench.files() == {TARGET}
    assert (bench.courier.downloads, bench.courier.uploads) == (1, 1)


@pytest.mark.asyncio
async def test_old_file_changed_meanwhile(bench: Bench) -> None:
    """换包前旧文件被改过: 旧文件与新包都留着."""
    old = bench.courier.put("/片/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    bench.cloud.nodes[old].name = "ABC-001 (改过).rar"
    row = await bench.process(await bench.only())
    assert (row.problem, row.step) == (Cloud115OriginalProblem.CHANGED, Cloud115OriginalStep.UPLOADED)
    assert "/片/ABC-001 (改过).rar" in bench.files() and not bench.cloud.recycle


@pytest.mark.asyncio
async def test_wrong_copy_in_staging_is_replaced(bench: Bench) -> None:
    """暂存文件夹里有这一份上次没传对的文件: 删掉重传, 不留「名字(1)」."""
    bench.courier.put("/片/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    original = await bench.only()
    mine = staged_name(Path(TARGET).name, f"r{original.id}")
    bench.courier.put(f"/原档/打包暂存/{mine}", b"half")
    assert (await bench.process(original)).status == Cloud115OriginalStatus.VERIFIED
    assert bench.files() == {TARGET}


@pytest.mark.asyncio
async def test_a_same_named_file_of_someone_else_in_staging_is_left_alone(bench: Bench) -> None:
    """暂存里同名、不是这一份传的文件不删; 改不了名, 记成问题, 旧文件也不动."""
    bench.courier.put("/片/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    other = f"/原档/打包暂存/{Path(TARGET).name}"
    bench.courier.put(other, b"other")
    await bench.scan()
    row = await bench.process(await bench.only())
    assert row.problem == Cloud115OriginalProblem.CHANGED
    assert {other, "/片/ABC-001.rar"} <= bench.files() and not bench.cloud.recycle


@pytest.mark.asyncio
async def test_cut_between_the_rename_and_the_move_in_staging(bench: Bench) -> None:
    """暂存里改回了包名、还没移走就掉线: 续跑按 id 认出它, 移到位, 不重传."""
    bench.courier.put("/片/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    original = await bench.only()
    bench.cloud.fail["move"] = LoginLost("掉线")
    with pytest.raises(LoginLost):
        await bench.process(original)
    assert f"/原档/打包暂存/{Path(TARGET).name}" in bench.files()

    assert (await bench.process(original)).status == Cloud115OriginalStatus.VERIFIED

    assert bench.files() == {TARGET} and bench.courier.uploads == 1


@pytest.mark.asyncio
async def test_too_big_for_the_disk(bench: Bench) -> None:
    bench.courier.put("/片/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    bench.limit = 100
    await bench.scan()
    row = await bench.process(await bench.only())
    assert (row.problem, bench.courier.downloads) == (Cloud115OriginalProblem.TOO_BIG, 0)


@pytest.mark.asyncio
async def test_split_film_compares_the_total(bench: Bench) -> None:
    """分两集的片: 第一集先不比, 第二集做完时把两集加起来比."""
    seconds = 1  # 样片约 1 秒, 片库片长取 1 分钟在容差内
    await _library(bench, seconds)
    for cd in (1, 2):
        bench.courier.put(f"/片/ABC-001-CD{cd}.rar", archive({f"ABC-001-CD{cd}.mp4": VIDEO}))
    await bench.scan()
    first, second = await bench.rows()
    assert (await bench.process(first)).duration_checked is False
    assert (await bench.process(second)).duration_checked is True
    again = await bench.repo.cloud115_original(first.id or 0)
    assert again is not None and again.duration_checked is True and len(contents_of(again)) == 1
    assert {Path(path).name for path in bench.files()} == {
        "ABC-001-CD1-DMM-原版-1080P-30fps.rar",
        "ABC-001-CD2-DMM-原版-1080P-30fps.rar",
    }


class _Killed(BaseException):
    """进程被杀: 谁都接不住."""


@pytest.mark.parametrize("folders_changed", [False, True], ids=["同一个文件夹", "影片文件夹改了"])
@pytest.mark.asyncio
async def test_killed_after_the_pack_was_moved_into_place(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, folders_changed: bool
) -> None:
    """新包移到位、还没记下这一步就被杀: 认出来接着删旧文件, 不重新打包、不再传."""
    bench.courier.put("/片/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    row = await bench.only()
    real_move = bench.cloud.move

    async def move_then_die(file_id: str, to_dir_id: str) -> None:
        await real_move(file_id, to_dir_id)
        raise _Killed

    monkeypatch.setattr(bench.cloud, "move", move_then_die)
    with pytest.raises(_Killed):
        await bench.process(row)
    monkeypatch.setattr(bench.cloud, "move", real_move)
    assert TARGET in bench.files()
    if folders_changed:

        async def elsewhere(*_: object) -> tuple[str, ...]:
            return ("原档", "别处")

        monkeypatch.setattr(FilmFolders, "__call__", elsewhere)

    row = await bench.process(row)

    assert (row.status, row.path) == (Cloud115OriginalStatus.VERIFIED, TARGET)
    assert bench.files() == {TARGET}
    assert (bench.courier.downloads, bench.courier.uploads) == (1, 1)
