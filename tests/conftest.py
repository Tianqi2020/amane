"""全局测试 fixtures"""

import asyncio
import io
import os
import stat
import sys
from contextlib import contextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from PIL import Image
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from amane.aggregate import tunables
from amane.db.embeddings import EmbeddingStore
from amane.db.models import Resource
from amane.db.repository import Repository
from amane.library.journal import ChangeJournal, set_journal
from amane.library.watch_suspension import get_watch_suspension
from amane.llm.retry_backoff import actor_overview_backoff
from amane.media import ResourceStore
from amane.secret_scrub import register_secrets
from tests.schema_template import copy_schema

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Sequence

    from sqlalchemy.ext.asyncio import AsyncEngine


@pytest.fixture(autouse=True)
def _startup_in_foreground(monkeypatch: pytest.MonkeyPatch) -> None:  # (fork, Q605)
    """进入 lifespan 即已启动完毕 (生产上启动补做在后台跑, 见 ``test_startup_gate.py``)."""
    monkeypatch.setattr("amane.api.app.BACKGROUND_STARTUP", False)


@pytest.fixture(autouse=True)
def _allow_test_host_names(monkeypatch: pytest.MonkeyPatch) -> None:  # (fork, Q501)
    """httpx / TestClient 用的主机名 (``test`` / ``testserver``) 不在应用的主机名白名单里."""
    monkeypatch.setenv("AMANE_ALLOWED_HOSTS", "test,testserver")


@pytest.fixture(autouse=True)
def _unbound_settings() -> Iterator[None]:  # (fork, Q576)
    """建过应用的用例会把热配置挂给纯函数模块 (``aggregate/tunables``) 且不摘; 摘掉, 后面的用例改模块常数才生效."""
    yield
    tunables.bind(None)


@pytest.fixture(autouse=True)
def _reset_actor_retry_backoff() -> Iterator[None]:  # (fork, Q599)
    """演员简介连续不合格的计数是进程级状态: 每个测试后清零."""
    yield
    actor_overview_backoff.reset()


@pytest.fixture(autouse=True)
def _reset_left_to_user() -> Iterator[None]:  # (fork, Q625)
    """``duration_review`` 记「留给用户的文件号」是进程级的, 每例新库的号从 1 起: 清掉, 免得前面用例的号冒进后面的告警."""
    yield
    if (module := sys.modules.get("amane.handlers.duration_review")) is not None:
        module._left_to_user.clear()


@pytest.fixture(autouse=True)
def _reset_known_secrets():
    """已知密钥登记是进程级状态: 每个测试后清空, 避免假密钥串到别的测试 (Q116)."""
    yield
    register_secrets({})


@pytest.fixture(autouse=True)
def _no_real_corner_window(monkeypatch: pytest.MonkeyPatch) -> None:  # (fork, B13)
    """测试里角落小窗一律当「本机不可用」: 默认对 javlibrary 开着, 不拦的话取页路径会真的去开 camoufox 窗口 (桌面上弹窗, 任务还取消不掉).

    要测开窗逻辑的用例 (tests/net/test_corner_window.py) 自己注入 ``available`` 与启动器."""
    monkeypatch.setattr("amane.net.corner_window.default_available", lambda: False)


@pytest.fixture(autouse=True)
def _no_real_browser_engine(monkeypatch: pytest.MonkeyPatch) -> None:  # (fork)
    """测试里本地浏览器引擎一律启动失败: 默认资料来源里有声明 ``needs_browser`` 的站 (xslist), 跑真实应用的用例会真的去起浏览器
    联网 (camoufox 还会先下载二进制), 事件循环收尾时卡住不退. 测浏览器逻辑的用例用自己的替身后端."""

    async def refuse(self: object, stack: object) -> None:
        raise RuntimeError("real browser engines are disabled in tests")

    for engine in ("PatchrightBackend", "CamoufoxBackend"):
        monkeypatch.setattr(f"amane.net.browser.{engine}._launch", refuse)


@pytest.fixture(autouse=True)
def _no_real_recycle_bin(monkeypatch: pytest.MonkeyPatch) -> None:  # (fork)
    """测试里删掉的文件夹挪进测试的数据目录, 不进这台机器的回收站."""
    monkeypatch.setattr("amane.undo.recycle._system_trash", lambda path: False)


def _skip_fsync(fd: int) -> None:
    os.fstat(fd)  # 句柄无效 (已关闭、不是文件) 照样报错, 只是不刷盘


@pytest.fixture(autouse=True)
def _no_real_fsync(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:  # (fork)
    """测试里的文件可丢弃: ``os.fsync`` 不真的刷盘, 与下面测试库的 ``PRAGMA synchronous=OFF`` 同理 (生产照常刷盘).

    Windows CI 的盘上一次 fsync 要几十毫秒, 备份类用例 (每步都先落盘再改名) 因此比 Linux 慢十倍.
    要测真实刷盘行为的 (如 Windows 上只读句柄不能 fsync) 用 ``@pytest.mark.real_fsync`` 标出; 要测「调没调」的自己再换.
    """
    if request.node.get_closest_marker("real_fsync") is None:
        monkeypatch.setattr(os, "fsync", _skip_fsync)


@pytest.fixture(autouse=True)
def _structlog_without_logger_cache(monkeypatch: pytest.MonkeyPatch) -> None:  # (fork)
    """测试里 structlog 一律不缓存 logger.

    ``setup_logging`` 配的是 ``cache_logger_on_first_use=True``: 调过它的用例 (test_middleware / test_logging 等) 结束后配置留着,
    同一 xdist 进程里之后第一次用到的模块级 logger (``net/http.py``、``media/resource_store.py`` 的 ``logger``) 被永久缓存,
    绑定当时那份处理器列表; 再有用例 ``structlog.reset_defaults()`` 换了一份新列表后, ``capture_logs`` 改的是新列表,
    缓存的 logger 不经过它, 日志断言就空了 (分到哪个进程、什么顺序决定会不会出现). 这里让测试里的 ``structlog.configure``
    不开缓存, 每次写日志都按当前配置组装.
    """
    import structlog

    real = structlog.configure

    def configure(**kwargs: Any) -> None:
        kwargs["cache_logger_on_first_use"] = False
        real(**kwargs)

    monkeypatch.setattr(structlog, "configure", configure)


@pytest.fixture(autouse=True)
def _origin_detail_whitelist_is_never_hit() -> Iterator[None]:  # (fork)
    """第一层页面行的 ``origin_detail`` 写入时丢掉白名单外的键并记 error; 测试里捕到这条日志说明有来源把不该写的键放进来了, 直接判失败."""
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        yield
    dropped = [e for e in logs if e.get("event") == "origin_detail keys outside whitelist dropped"]
    assert not dropped, f"origin_detail 里有白名单外的键: {dropped}"


@pytest.fixture(autouse=True)
def _reset_watch_suspension() -> Iterator[None]:
    """进程级单例的暂停状态不跨用例: 撤回会暂停全部库根, 宽限靠 call_later 解除, 用例结束事件循环已关."""
    suspension = get_watch_suspension()
    suspension.reset()
    yield
    suspension.reset()


@pytest_asyncio.fixture(autouse=True)
async def _reset_trailer_sweep_state() -> AsyncGenerator[None]:
    """预告片清理的节流时间、「正在关闭」标志与后台任务集合是模块级状态: 用例之间不互相带入;
    用例结束后取消残留的后台清理并等它们真正结束 (异步夹具与用例同一事件循环, 取消后能 await)."""
    from amane.media import trailer_retention

    trailer_retention.reset_sweep_throttle()
    yield
    current = asyncio.get_running_loop()
    leftover = [task for task in list(trailer_retention._background) if task.get_loop() is current]
    for task in leftover:
        task.cancel()
    if leftover:
        await asyncio.gather(*leftover, return_exceptions=True)
    trailer_retention._background.clear()
    trailer_retention.reset_sweep_throttle()


@pytest.fixture(autouse=True)
def _no_host_gate_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """按主机的请求间隔 (``crawlers/host_gate``) 在测试里不等待."""
    monkeypatch.setattr("amane.crawlers.host_gate.INTERVAL_SCALE", 0.0)


@pytest.fixture
def test_mode_journal(tmp_path: Path) -> Iterator[ChangeJournal]:
    """已启用的测试模式账本 (文件在 tmp_path/_journal), 用例结束后还原进程内的当前账本; 快照比较请只取子目录."""
    journal = ChangeJournal(tmp_path / "_journal" / "journal.jsonl")
    journal.set_active(True)
    previous = set_journal(journal)
    yield journal
    set_journal(previous)


@pytest.fixture
def fake_rar(tmp_path: Path) -> str:
    """rar 命令行的替身 (``tests/fake_rar.py``) 的可执行入口路径; 行为由 ``FAKE_RAR_*`` 环境变量控制."""
    script = Path(__file__).with_name("fake_rar.py")
    folder = tmp_path / "_fake_rar"
    folder.mkdir()
    if sys.platform == "win32":
        entry = folder / "rar.cmd"
        entry.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        entry = folder / "rar"
        entry.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        entry.chmod(entry.stat().st_mode | stat.S_IXUSR)
    return str(entry)


@pytest.fixture
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """把域名解析成公网地址, 地址字面量按原值: 出站策略的用例不访问网络."""

    async def _resolve(host: str, port: int) -> set[str]:
        try:
            return {str(ip_address(host))}
        except ValueError:
            return {"93.184.216.34"}

    monkeypatch.setattr("amane.net.egress.resolve_addresses", _resolve)


@pytest.fixture
def candidates_first_scandir(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定目录枚举顺序: 名字以 `ad-` 开头的候选排在媒体之前.

    清单触顶的用例, 前提是截断点落在媒体收集完成之前; 文件系统给的顺序是环境属性,
    靠文件名巧合会让用例失去鉴别力. 触顶用例与需要同一前提的入库扫描用例都用它.

    `amane.library.cleanup.inventory.os` 就是 `os` 模块, 因此这是整个进程内的替换, 只给单元级用例用:
    带 worker 的用例上会连带影响别的调用方.
    """
    real_scandir = os.scandir

    @contextmanager
    def ordered(path: str | os.PathLike[str]) -> Iterator[Sequence[os.DirEntry[str]]]:
        with real_scandir(path) as scanned:
            yield sorted(scanned, key=lambda entry: (not entry.name.startswith("ad-"), entry.name))

    monkeypatch.setattr("amane.library.cleanup.inventory.os.scandir", ordered)


def _file_engine(db_path: Path, *, foreign_keys: bool = False) -> AsyncEngine:
    """文件 SQLite 引擎 (与生产同构: 多连接 + WAL).

    WAL 允许读取与写事务并行. ``foreign_keys=True`` 时每条连接都打开外键 (与生产一致, 级联删除生效).
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 5})

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        # 测试库数据可丢弃: 关闭 fsync 刷盘加速写入 (生产保持默认 FULL).
        cursor.execute("PRAGMA synchronous=OFF")
        # 旧内存库 (StaticPool) 不启用 FK; 保持该语义, 避免无归属 MediaFile 的用例集体失败.
        cursor.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
        cursor.close()

    return engine


@pytest_asyncio.fixture
async def repo(tmp_path: Path) -> AsyncGenerator[Repository]:
    """
    基于文件 SQLite 的异步 Repository (与生产同构).

    每个测试在 tmp_path 下独立数据库文件, 测试结束自动清理.
    """
    db_path = tmp_path / "amane.db"
    copy_schema(db_path)
    engine = _file_engine(db_path)
    embeddings = EmbeddingStore(tmp_path / "embeddings.db")
    yield Repository(engine, embeddings=embeddings)

    await embeddings.close()

    await engine.dispose()


@pytest_asyncio.fixture
async def fk_repo(tmp_path: Path) -> AsyncGenerator[Repository]:
    """与 ``repo`` 相同, 但每条连接都开着外键 (生产是 ON): 会级联删除的写入 (如演员合并) 用它测."""
    db_path = tmp_path / "amane-fk.db"
    copy_schema(db_path)
    engine = _file_engine(db_path, foreign_keys=True)
    embeddings = EmbeddingStore(tmp_path / "embeddings-fk.db")
    yield Repository(engine, embeddings=embeddings)

    await embeddings.close()

    await engine.dispose()


@pytest_asyncio.fixture
async def resource_engine(tmp_path: Path) -> AsyncGenerator[AsyncEngine]:
    db_path = tmp_path / "resources.db"
    copy_schema(db_path)
    engine = _file_engine(db_path)
    yield engine

    await engine.dispose()


@pytest_asyncio.fixture
async def resource_store(resource_engine: AsyncEngine, tmp_path: Path) -> ResourceStore:
    """独立的 ResourceStore (文件 DB + tmp 目录).

    handler 现强制注入 ResourceStore; 测试不触发真实下载时仅作占位.
    """
    return ResourceStore(engine=resource_engine, base_dir=tmp_path / "resources")


@pytest.fixture
def set_resource_mime(resource_engine: AsyncEngine) -> Callable[[str, str | None], Awaitable[None]]:
    """改写已落盘资源的媒体类型; 用于构造与盘上内容无关的存量行."""

    async def apply(url: str, mime: str | None) -> None:
        async with AsyncSession(resource_engine, expire_on_commit=False) as session:
            result = await session.exec(select(Resource).where(Resource.url == url))
            record = result.first()
            assert record is not None
            record.mime_type = mime
            await session.commit()

    return apply


@pytest.fixture
def bmp_bytes() -> bytes:
    """最小合法 BMP: 文件头未登记, 须由 PIL 判定."""
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, "BMP")
    return buf.getvalue()


@pytest.fixture
def retain_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """批量清除默认保留刮削类任务 (``RETAINED_TASK_TYPES``): 测清除机制本身 (状态、后裔保护、跳过原因) 的用例
    只是借刮削任务造数据, 用它关掉保留; 保留行为另见 ``tests/api/test_task_retention.py``."""
    monkeypatch.setattr("amane.db.repos.task_groups.RETAINED_TASK_TYPES", frozenset())
    monkeypatch.setattr("amane.api.support.task_batch.RETAINED_TASK_TYPES", frozenset())


@pytest.fixture(autouse=True)
def _isolate_task_recorder():
    """每个用例从「没有任务记录器」开始: 同步用例里 ``Recorder.begin`` 没收尾时 ContextVar 会留在同一线程的上下文里,
    让后面的用例 (如 ``net/http`` 的日志级别断言) 以为在任务里. 用例结束后复原."""
    from amane.observability.recorder import _recorder_ctx, _task_id_ctx

    rec_token = _recorder_ctx.set(None)
    task_token = _task_id_ctx.set(None)
    yield
    try:
        _recorder_ctx.reset(rec_token)
        _task_id_ctx.reset(task_token)
    except ValueError:  # 用例在别的上下文里 (async) 跑完, token 不属于当前上下文
        _recorder_ctx.set(None)
        _task_id_ctx.set(None)


@pytest.fixture(autouse=True)
def _lineage_guard_strict() -> Iterator[None]:
    """写库守卫: 测试里 Metadata 值列在没有 ``lineage_write`` 范围时被改就报错 (环境变量 ``LINEAGE_REPORT`` 给出时改为只收集).

    收集模式把各工作进程见到的违规写进 ``LINEAGE_REPORT`` 指向的文件, 用来找出没接第二层记录的入口.
    """
    from amane.lineage import guard

    report = os.environ.get("LINEAGE_REPORT")
    guard.set_strict(report is None)
    guard.VIOLATIONS.clear()
    yield
    if report and guard.VIOLATIONS:
        with open(report, "a", encoding="utf-8") as fh:
            fh.writelines(f"{where}\t{count}\n" for where, count in guard.VIOLATIONS.items())
    guard.set_strict(False)


_SIZE_POLICY_USERS = (
    "amane.media.pipeline",
    "amane.handlers.file",
    "amane.handlers.file_marks",
    "amane.handlers.actor_scrape",
    "amane.api.routes.placeholders",
)
"""按设置构造大小判据 (``size_policy_from_config``) 的调用方模块; 它们各自 import 了这个函数, 要逐个换."""


@pytest.fixture(autouse=True)
def _no_size_judgement(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """刮削 / 整理测试大量用几像素的假图: 默认不按大小判疑似占位图 (各调用方按设置构造的大小判据换成 ``None``).
    要测大小规则的测试 (含默认判据加真实大小的端到端) 用 ``@pytest.mark.placeholder_size`` 标出 (整个模块用 ``pytestmark``)."""
    if request.node.get_closest_marker("placeholder_size") is not None:
        # 测试里的假图源主机 ``s`` 当作校准过的 (真实的校准范围见 ``HostRule.size_calibrated``), 其余主机按真实表.
        from amane.media import placeholders

        rule = placeholders.HostRule(hosts=("s",), source="test", size_calibrated=True)
        monkeypatch.setattr(placeholders, "HOST_RULES", (*placeholders.HOST_RULES, rule))
        return
    for module in _SIZE_POLICY_USERS:
        monkeypatch.setattr(f"{module}.size_policy_from_config", lambda _scraping: None)


@pytest.fixture
def javdb_always_requested(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """javdb / javlibrary 默认按需抓取 (``on_demand``, 挪到第三段); 其它行为的测试要它们照常当主来源请求时用这个夹具."""
    import importlib

    from amane.config import HotSettings
    from amane.enums import SiteName

    manager = importlib.import_module("amane.config.manager")
    for site in (SiteName.JAVDB, SiteName.JAVLIBRARY):
        monkeypatch.setitem(
            manager._SITE_CONFIG_DEFAULTS, site, {**manager._SITE_CONFIG_DEFAULTS[site], "on_demand": False}
        )
    # ``HotSettings.scraping`` 的默认值是导入时建好的实例, 站点默认表改了要重建它 (并在收尾时按原表再建回来).
    monkeypatch.setattr(HotSettings.model_fields["scraping"], "default", manager.ScrapingConfig())
    HotSettings.model_rebuild(force=True)
    yield
    monkeypatch.undo()
    HotSettings.model_rebuild(force=True)


@pytest.fixture(autouse=True)
def _work_index_readable(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:  # (fork)
    """多数用例不接来源库: 当作索引读得到 (生产里没接会保持现名). 接了库的照常查; ``work_index_guard`` 标记的用例不改."""
    if request.node.get_closest_marker("work_index_guard") is not None:
        return
    from amane.handlers import actor_work_index
    from amane.sources import runtime as sources_runtime

    real = actor_work_index.work_index_problem

    async def problem() -> str | None:
        return None if sources_runtime.get_store() is None else await real()

    monkeypatch.setattr(actor_work_index, "work_index_problem", problem)
