"""大模型裁决答复的留存. 独立 SQLite (``llm_rulings.db``), 不写入主 ``amane.db``, 不经 Alembic.

同样的输入 (模型标识 + 调用参数 + system + user 提示词) 再次裁决时直接复用留存的答复, 不再调用模型:
同一部片重刮结果可复现, 也省时间和额度. 同一档 Claude 型号之间的版本升级 (opus 5.5 → 5.6) 照旧复用, 换档或换别家模型才重问.
答复只存原文, 每次照当前代码重新解析, 改解析规则不用作废留存.

属于「项目处理结果」(第二层): 只追加, 不覆盖, 数据管理页不提供清空. 只删一种: 拒答与没作答的答复,
复用时这次的检查通不过就删 (``discard``; 解析不了、少答的只是不沿用); 以前记下的拒答第一次打开时清一次 (``_purge_declined``, 先备份).
强制重新裁决 (刮削载荷 ``readjudicate``) 时照常调用模型, 新答复追加一条, 同键的旧答复标 ``superseded_by`` 指向新的.
请求失败、空答复、解析不出或含拒答的答复不留存也不沿用, 下次照常重问.

条目与任务: 裁决发生在写库之前, 新片此时还没有条目 id; 刮削写库后由 ``attach_scope_metadata`` 补上本次记下的各条.
任务号取自 worker 设定的任务上下文 (``observability.get_task_id``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

import aiosqlite
import structlog

from .. import failures  # (fork)
from ..aggregate.unmask_llm import declined_for_sure
from ..observability import get_task_id
from ..store_backup import backup_if_columns_missing, backup_if_outdated
from ..utils.claude_models import model_line
from ..utils.refusal import is_ruling_refusal

if TYPE_CHECKING:
    from .fallback import FallbackEvent

logger = structlog.get_logger()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rulings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    key             TEXT NOT NULL,
    model           TEXT NOT NULL,
    model_resolved  TEXT,
    params          TEXT NOT NULL,
    system_hash     TEXT NOT NULL,
    user_hash       TEXT NOT NULL,
    prompt_version  TEXT NOT NULL,
    code_version    TEXT NOT NULL,
    kind            TEXT NOT NULL,
    fields          TEXT NOT NULL,
    number          TEXT NOT NULL,
    media_file_id   INTEGER,
    metadata_id     INTEGER,
    task_id         INTEGER,
    response        TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    superseded_by   INTEGER REFERENCES rulings(id)
)
"""
_APPENDED_COLUMNS = {"fallback_from": "TEXT", "primary_failure": "TEXT"}
"""建表之后才追加的列 (旧库没有): 打开时按列名补, 只追加、不改旧行."""

_CALLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_calls (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at       TEXT NOT NULL,
    task_id          INTEGER,
    task             TEXT NOT NULL,
    subject          TEXT NOT NULL,
    primary_name     TEXT NOT NULL,
    primary_model    TEXT,
    reason           TEXT,
    refusal_category TEXT,
    backup_name      TEXT,
    backup_model     TEXT,
    result           TEXT NOT NULL,
    ruling_id        INTEGER
)
"""

_BATCH = 500
"""首次清理按 id 分批读."""

_PURGED_VERSION = 1
"""``PRAGMA user_version``: 达到它表示以前记下的拒答答复已清过."""

_DELETE = (
    # 指向它的 ``superseded_by`` 改指那些行自己: 仍算已取代, 也不留悬空的引用
    "UPDATE rulings SET superseded_by=id WHERE superseded_by=?",
    "DELETE FROM rulings WHERE id=?",
)

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_rulings_key ON rulings(key)",
    "CREATE INDEX IF NOT EXISTS ix_rulings_task ON rulings(task_id)",
    "CREATE INDEX IF NOT EXISTS ix_rulings_user ON rulings(user_hash)",
    "CREATE INDEX IF NOT EXISTS ix_llm_calls_task ON llm_calls(task_id)",
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CallSignature:
    """决定答复的调用身份: 模型标识 (方式/模型, 按设置原样) 与影响输出的调用参数.

    ``params`` 会明文落库, 不得含密钥 (接口地址先经 ``redact_url``); 可能带凭据、只该进键的原值放 ``key_extra``,
    只以摘要参与键.
    """

    model: str
    params: dict[str, Any] = field(default_factory=dict)
    key_extra: str = field(default="", repr=False)

    def params_json(self) -> str:
        return json.dumps(self.params, ensure_ascii=False, sort_keys=True)

    def key(self, system: str, user: str) -> str:
        extra = _sha256(self.key_extra)
        return _sha256(f"{self.model}\x00{self.params_json()}\x00{extra}\x00{system}\x00{user}")


def declined_answer(kind: str, response: str) -> bool:
    """整条答复是拒答, 或里面有一题没作答 (删留存只按这个, 不扩大到运行时认可的答复):

    - 整条答复开头像拒答: 只在解析不出 JSON 时才算;
    - 逐题按 ``_item_declined``.

    直接读 JSON, 不按现行格式校验 (旧格式也要认得出)."""
    items = _answer_items(response)
    if items is None:
        return is_ruling_refusal(response)
    return any(_item_declined(kind, item) for item in items)


def declined_ids(kind: str, response: str) -> set[int]:
    """答复里没作答的题号 (``_item_declined``, 与 ``declined_answer`` 同一认法); 运行时套答案时丢掉这些题."""
    return {
        item["id"]
        for item in _answer_items(response) or []
        if isinstance(item.get("id"), int) and _item_declined(kind, item)
    }


def _answer_items(response: str) -> list[dict[str, Any]] | None:
    """答复里的各题 (``rulings`` 数组里的对象); 解析不出 JSON 对象时返回 None."""
    body = re.search(r"\{.*\}", re.sub(r"<think>.*?</think>", "", response, flags=re.DOTALL), re.DOTALL)
    data: object = None
    if body is not None:
        try:
            data = json.loads(body.group())
        except ValueError:
            data = None
    if not isinstance(data, dict):
        return None
    items = data.get("rulings")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _item_declined(kind: str, item: dict[str, Any]) -> bool:
    """一题没作答:

    - 打码还原: ``unmask_llm.declined_for_sure`` (不看门槛; 候选取那一题打分的键, 旧格式一题只回 ``choice`` / ``confidence``);
    - 字段裁决: 只认 ``choice`` 缺或为 ``undecided`` 的题 (与运行时 ``adjudicator._refused`` 一致: 选了 nfo / online 等的理由里
      出现类似措辞不算);
    - 共演 / 演员来源建议: 只认 ``choice`` 为空的题."""
    reason = item.get("reason")
    if not isinstance(reason, str):
        return False
    if kind == "unmask":
        scores = _item_scores(item)
        return declined_for_sure(reason, scores, list(scores))
    if kind == "fields":
        return item.get("choice") in (None, "", "undecided") and is_ruling_refusal(reason)
    return kind == "review_suggest" and not item.get("choice") and is_ruling_refusal(reason)


def _item_scores(item: dict[str, Any]) -> dict[str, float]:
    scores = item.get("scores")
    if not isinstance(scores, dict):
        choice = item.get("choice")
        scores = {choice: item.get("confidence")} if isinstance(choice, str) and choice else {}
    return {str(key): value for key, value in scores.items() if isinstance(value, int | float)}


def _line_of(model: str) -> tuple[str, str]:
    """``claude_cli/claude-opus-5-5`` → (请求方式, 模型的档)."""
    method, _, name = model.partition("/")
    return method, model_line(name)


def _answered_by(resolved: object, model: str) -> str:
    """(fork) 实际作答的型号; 没记下时取请求时的型号名 (``claude_cli/claude-opus-5-5`` 的后半)."""
    return str(resolved) if resolved else model.partition("/")[2]


def redact_url(url: str) -> str:
    """去掉地址里的用户名密码、查询串与片段, 只留 scheme://host[:port]/path, 用于明文落库."""
    if not url:
        return ""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


@dataclass
class RulingScope:
    """一次刮削 / 重试的裁决上下文: 关联的文件与条目、是否强制重问, 以及本次记下的留存 id (写库后补条目 id 用)."""

    media_file_id: int | None = None
    metadata_id: int | None = None
    force: bool = False
    store: RulingStore | None = None
    recorded: list[int] = field(default_factory=list)


_SCOPE: ContextVar[RulingScope | None] = ContextVar("amane_ruling_scope", default=None)


def current_scope() -> RulingScope | None:
    return _SCOPE.get()


@contextmanager
def ruling_scope(
    *, media_file_id: int | None = None, metadata_id: int | None = None, force: bool = False
) -> Generator[RulingScope]:
    scope = RulingScope(media_file_id=media_file_id, metadata_id=metadata_id, force=force)
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


async def attach_scope_metadata(metadata_id: int) -> None:
    """刮削写库后给本次记下、还没有条目 id 的留存补上条目 id. 不在刮削上下文或没记下任何一条时什么也不做."""
    scope = current_scope()
    if scope is None or scope.store is None or not scope.recorded:
        return
    try:
        with failures.watch("ruling_attach", "留存的模型答复没挂上影片"):
            await scope.store.set_metadata(scope.recorded, metadata_id)
    except Exception:
        logger.warning("llm ruling metadata attach failed", metadata_id=metadata_id, exc_info=True)


@dataclass(frozen=True)
class KeptRuling:
    id: int
    response: str
    model: str = ""
    """(fork) 当初作答的型号; 没记下实际型号的是那次请求的型号名."""


@dataclass(frozen=True)
class RulingRecord:
    key: str
    signature: CallSignature
    model_resolved: str | None
    system: str
    user: str
    prompt_version: str
    code_version: str
    kind: str
    fields: Sequence[str]
    number: str
    media_file_id: int | None
    metadata_id: int | None
    task_id: int | None
    response: str
    fallback_from: str | None = None
    """主用的调用身份; 只在备用作答时填."""
    primary_failure: str | None = None


def _call_result(event: FallbackEvent) -> str:
    if event.switched:
        return "备用答出" if event.backup_failure is None else f"备用失败：{event.backup_failure.label}"
    return "主用答出" if event.failure is None else f"主用失败：{event.failure.label}"


class RulingStore:
    """会话级: 单连接经 aiosqlite 内部串行化; 首次用到才建文件."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def _ensure(self) -> aiosqlite.Connection:
        if self._conn is None:
            async with self._lock:
                if self._conn is None:
                    # (fork) 旧库要补列: 先备份, 做不成就不打开
                    wanted = {"rulings": _APPENDED_COLUMNS}
                    await asyncio.to_thread(backup_if_columns_missing, self._db_path, wanted)
                    await asyncio.to_thread(backup_if_outdated, self._db_path, _PURGED_VERSION)
                    await asyncio.to_thread(_purge_declined, self._db_path)
                    conn = await aiosqlite.connect(self._db_path)
                    await conn.execute("PRAGMA journal_mode=WAL")
                    await conn.execute(_SCHEMA)
                    await conn.execute(_CALLS_SCHEMA)
                    await _append_columns(conn)
                    for statement in _INDEXES:
                        await conn.execute(statement)
                    await conn.commit()
                    self._conn = conn
        return self._conn

    async def get_current(self, key: str) -> KeptRuling | None:
        """同键里没被取代的那条 (多条时取最新)."""
        conn = await self._ensure()
        async with conn.execute(
            "SELECT id, response, model_resolved, model FROM rulings"
            " WHERE key=? AND superseded_by IS NULL ORDER BY id DESC LIMIT 1",
            (key,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return KeptRuling(id=int(row[0]), response=str(row[1]), model=_answered_by(row[2], str(row[3])))

    async def get_same_line(self, signature: CallSignature, system: str, user: str) -> KeptRuling | None:
        """同样的提示词与参数, 由同一档的另一个型号留下的答复 (取最新). 只在 ``get_current`` 没有时问."""
        conn = await self._ensure()
        wanted = _line_of(signature.model)
        async with conn.execute(
            "SELECT id, response, model, key, model_resolved FROM rulings"
            " WHERE user_hash=? AND superseded_by IS NULL ORDER BY id DESC",
            (_sha256(user),),
        ) as cur:
            async for row in cur:
                model = str(row[2])
                # 除型号外都相同 (含只以摘要进键的接口凭据): 换回那条的型号算出来就是那条的键.
                if _line_of(model) == wanted and replace(signature, model=model).key(system, user) == row[3]:
                    return KeptRuling(id=int(row[0]), response=str(row[1]), model=_answered_by(row[4], model))
        return None

    async def discard(self, ruling_id: int) -> None:
        """删掉一条不能用的答复. 被它取代的旧行仍算已取代 (不复活旧答复)."""
        conn = await self._ensure()
        async with self._lock:
            for statement in _DELETE:
                await conn.execute(statement, (ruling_id,))
            await conn.commit()

    async def append(self, record: RulingRecord) -> int:
        """追加一条; 同键里原先没被取代的各条都标为被它取代. 返回新 id."""
        conn = await self._ensure()
        async with self._lock:
            cur = await conn.execute(
                "INSERT INTO rulings (key, model, model_resolved, params, system_hash, user_hash, prompt_version,"
                " code_version, kind, fields, number, media_file_id, metadata_id, task_id, response, created_at,"
                " fallback_from, primary_failure)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.key,
                    record.signature.model,
                    record.model_resolved,
                    record.signature.params_json(),
                    _sha256(record.system),
                    _sha256(record.user),
                    record.prompt_version,
                    record.code_version,
                    record.kind,
                    json.dumps(list(record.fields), ensure_ascii=False),
                    record.number,
                    record.media_file_id,
                    record.metadata_id,
                    record.task_id,
                    record.response,
                    datetime.now(UTC).isoformat(timespec="seconds"),
                    record.fallback_from,
                    record.primary_failure,
                ),
            )
            new_id = cur.lastrowid
            assert new_id is not None
            await conn.execute(
                "UPDATE rulings SET superseded_by=? WHERE key=? AND id<>? AND superseded_by IS NULL",
                (new_id, record.key, new_id),
            )
            await conn.commit()
        return int(new_id)

    async def log_call(self, event: FallbackEvent, task_id: int | None) -> None:
        """``llm_calls`` 追加一行 (不含提示词原文)."""
        conn = await self._ensure()
        async with self._lock:
            await conn.execute(
                "INSERT INTO llm_calls (created_at, task_id, task, subject, primary_name, primary_model, reason,"
                " refusal_category, backup_name, backup_model, result, ruling_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    datetime.now(UTC).isoformat(timespec="seconds"),
                    task_id,
                    event.task,
                    event.subject,
                    event.primary,
                    event.primary_model,
                    event.failure.label if event.failure else None,
                    event.failure.refusal_category if event.failure else None,
                    event.backup or None,
                    event.backup_model,
                    _call_result(event),
                    event.ruling_id,
                ),
            )
            await conn.commit()

    async def seen_models(self) -> list[str]:
        """留存里记过的实际作答型号 (找「上一版」时用)."""
        conn = await self._ensure()
        async with conn.execute("SELECT DISTINCT model_resolved FROM rulings WHERE model_resolved IS NOT NULL") as cur:
            return [str(row[0]) for row in await cur.fetchall()]

    async def set_metadata(self, ids: Sequence[int], metadata_id: int) -> None:
        if not ids:
            return
        conn = await self._ensure()
        marks = ",".join("?" * len(ids))
        await conn.execute(
            f"UPDATE rulings SET metadata_id=? WHERE metadata_id IS NULL AND id IN ({marks})", (metadata_id, *ids)
        )
        await conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None


def _purge_declined(db_path: str) -> None:
    """以前记下的拒答答复清一次 (调用前已备份). 同步连接, 放线程里跑; 出错就整批回滚、不记版本 (下次打开再清),
    库照常打开 (复用时的检查仍挡着). 日志只记条数和错误类型, 不记答复原文."""
    found: list[tuple[int, str]] = []
    try:
        with contextlib.closing(sqlite3.connect(db_path, isolation_level=None)) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] >= _PURGED_VERSION:
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rulings'").fetchone():
                    last = 0
                    while batch := conn.execute(
                        "SELECT id, kind, response FROM rulings WHERE id > ? ORDER BY id LIMIT ?", (last, _BATCH)
                    ).fetchall():
                        last = int(batch[-1][0])
                        found.extend(
                            (int(i), str(kind)) for i, kind, text in batch if declined_answer(str(kind), str(text))
                        )
                for ruling_id, _ in found:
                    for statement in _DELETE:
                        conn.execute(statement, (ruling_id,))
                conn.execute(f"PRAGMA user_version = {_PURGED_VERSION}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    except Exception as exc:
        logger.warning("declined rulings purge failed", found=len(found), error=type(exc).__name__)
        return
    if found:
        logger.info("declined rulings purged", total=len(found), by_kind=dict(Counter(kind for _, kind in found)))


async def _append_columns(conn: aiosqlite.Connection) -> None:
    async with conn.execute("PRAGMA table_info(rulings)") as cur:
        have = {row[1] for row in await cur.fetchall()}
    for column, sql_type in _APPENDED_COLUMNS.items():
        if column not in have:
            try:
                await conn.execute(f"ALTER TABLE rulings ADD COLUMN {column} {sql_type}")
            except sqlite3.OperationalError as exc:
                # 另一个进程刚把这一列加上: 目的已达到.
                if "duplicate column name" not in str(exc).lower():
                    raise


def current_task_id() -> int | None:
    return get_task_id()
