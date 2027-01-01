"""翻译结果缓存. 独立 SQLite, 不写入主 ``amane.db``, 不经 Alembic; 表结构版本记在 ``PRAGMA user_version``.

删除文件即清空, 下次自动重建. 表结构变化时旧表改名保留, 不删 (v1 迁移后旧表留作 ``translations_v1_<UTC>``). 与 per-site 爬取缓存正交.

键里的原文是换占位符之前的 (``term_guard.SentText.original``), 存的译文是名字还原后的 (Q570); 之前按送翻译写法存的行照旧认.

命中只看「原文 + 目标语言 (+ 字段)」 (``candidates``): 提示词变了、模型换了、术语表改了都不让已有译文失效, 只有原文变了才重新翻译 (用户 2026-12-17 定).
- 不含 number: 译文只取决于文本本身, 跨番号去重.
- 含 field: 不同字段使用不同字段说明, 输出与字段相关.
- 表的主键仍是 (原文 hash, 目标语言, 字段, system 提示词 hash, 模型), 提示词 hash 与模型只作记录 (同一原文换提示词 / 模型重译会多一行, 旧行不丢, 可对比); 不含 temperature.
- ``get`` 是按完整主键的精确读取 (测试与诊断用), 翻译路径不用它判断命中.

每行另记译文时间 (``translated_at``)、模型依据 (``model_basis``: ``observed`` 本次调用 / ``remembered`` 回写 / ``inferred_provenance``
按刮削来历推断的旧行 / ``unknown``) 与重问策略. ``meta`` 表记一次性的动作 (旧行标注模型).
备用型号答出的行另在 ``translation_fallbacks`` 表记当时的主用型号 (``fallback_from``); 不给 ``translations`` 加列:
旧版代码按列集合认表, 多一列会被它改名另建, 退回旧版就整库重译.

会话级: 单连接经 aiosqlite 内部串行化, 不随 HotSettings 热重载重建.
"""

import asyncio
import contextlib
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite
import structlog

from ..enums import Language, MetadataField
from ..sources.safeopen import too_new
from ..store_backup import backup_if_outdated

logger = structlog.get_logger()

_ANGLE_WORD = re.compile(r"<[^<>\n]{1,20}>")

SCHEMA_VERSION = 2
BASIS_OBSERVED = "observed"
BASIS_REMEMBERED = "remembered"
BASIS_INFERRED = "inferred_provenance"
BASIS_UNKNOWN = "unknown"
BASIS_BASELINE = "baseline"
BASELINE_MODEL = "基线：沿用库里已有译文"
"""基线: 缓存和第二层都没有译文记录、库里该字段已是合格的目标语言译文时, 把它立为当前原文的译文 (没有证据表明原文变过); 只在在线时写一条缓存行和一条第二层记录."""
BASIS_RANK: dict[str, int] = {
    BASIS_OBSERVED: 3,
    BASIS_REMEMBERED: 2,
    BASIS_INFERRED: 1,
    BASIS_UNKNOWN: 1,
    BASIS_BASELINE: 1,
}
"""译文等级 (大的优先): 本次真实调用模型得到的 (observed) > 回写的 (remembered) > 靠来历推断模型的旧行 / 基线 / 不详. 原文没变时, 等级不高于库里已有译文的缓存译文不覆盖它."""


def basis_rank(basis: str | None) -> int:
    """模型依据的等级; 空或不认识按最低档 (与 ``inferred_provenance`` 同级)."""
    return BASIS_RANK.get(basis or "", BASIS_RANK[BASIS_UNKNOWN])


LEGACY_MODEL_KEY = "legacy_model_labelled"
LIBRARY_PIN = "rekey: 库里现行译文"
"""(fork, Q570) ``pin`` 写的行在提示词一列记它."""

_TABLE_V2 = """
CREATE TABLE {name} (
    text_hash      TEXT NOT NULL,
    target         TEXT NOT NULL,
    field          TEXT NOT NULL,
    prompt_hash    TEXT NOT NULL,
    model          TEXT NOT NULL,
    translation    TEXT NOT NULL,
    translated_at  TEXT,
    model_basis    TEXT,
    retry_strategy TEXT,
    PRIMARY KEY (text_hash, target, field, prompt_hash, model)
)
"""
_META = "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
# (fork) 备用型号答出的行
_FALLBACKS = """
CREATE TABLE IF NOT EXISTS translation_fallbacks (
    text_hash     TEXT NOT NULL,
    target        TEXT NOT NULL,
    field         TEXT NOT NULL,
    prompt_hash   TEXT NOT NULL,
    model         TEXT NOT NULL,
    fallback_from TEXT NOT NULL,
    PRIMARY KEY (text_hash, target, field, prompt_hash, model)
)
"""
# (fork) 任何改写 / 删掉缓存行的地方 (清乱码、退回旧版后旧代码改写同一行) 都顺带清掉旁表的行
# 先删再建: 缓存表改过名时旧触发器跟着旧表走, 按名字「没有才建」会让新表上建不出来
_FALLBACK_TRIGGERS = tuple(
    statement
    for event, row in (("insert", "new"), ("update", "old"), ("delete", "old"))
    for statement in (
        f"DROP TRIGGER IF EXISTS translation_fallbacks_on_{event}",
        f"CREATE TRIGGER translation_fallbacks_on_{event} AFTER {event.upper()} ON translations BEGIN "
        f"DELETE FROM translation_fallbacks WHERE text_hash={row}.text_hash AND target={row}.target "
        f"AND field={row}.field AND prompt_hash={row}.prompt_hash AND model={row}.model; END",
    )
)
_PURGE_ORPHAN_FALLBACKS = (
    "DELETE FROM translation_fallbacks WHERE NOT EXISTS (SELECT 1 FROM translations AS t"
    " WHERE t.text_hash=translation_fallbacks.text_hash AND t.target=translation_fallbacks.target"
    " AND t.field=translation_fallbacks.field AND t.prompt_hash=translation_fallbacks.prompt_hash"
    " AND t.model=translation_fallbacks.model)"
)
_JOINED = "translations LEFT JOIN translation_fallbacks USING (text_hash, target, field, prompt_hash, model)"

_PURGE_GARBLED = "DELETE FROM translations WHERE instr(translation, char(65533)) > 0"

_V1_COLUMNS: frozenset[str] = frozenset({"text_hash", "target", "field", "prompt_hash", "translation"})
_V2_COLUMNS: frozenset[str] = _V1_COLUMNS | {"model", "translated_at", "model_basis", "retry_strategy"}


@dataclass(frozen=True, slots=True)
class CachedTranslation:
    """缓存命中."""

    translation: str
    translated_at: str | None
    model: str
    model_basis: str | None
    fallback_from: str | None = None
    """(fork) ``model`` 是备用型号时, 当时的主用型号."""


@dataclass(frozen=True, slots=True)
class CacheRow:
    translation: str
    text_hash: str
    prompt_hash: str
    model: str
    model_basis: str | None
    translated_at: str | None
    target: str
    retry_strategy: str | None
    fallback_from: str | None = None  # (fork)


class TranslationCache:
    def __init__(self, db_path: Path | str) -> None:
        self._db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def _ensure(self) -> aiosqlite.Connection:
        # LLM 未启用时不创建文件.
        if self._conn is None:
            async with self._lock:
                if self._conn is None:
                    await asyncio.to_thread(self._backup_before_change)  # (fork) 做不成就不动这个库
                    conn = await aiosqlite.connect(self._db_path)
                    try:
                        await conn.execute("PRAGMA journal_mode=WAL")
                        await self._migrate(conn)
                        # 含 U+FFFD 的译文是被截断的字节, 打开时清掉, 不等读到.
                        await conn.execute(_PURGE_GARBLED)
                        await conn.commit()
                    except BaseException:
                        await conn.close()  # 迁移失败不留着开着的连接 (下次再开会重试)
                        raise
                    self._conn = conn
        return self._conn

    def _backup_before_change(self) -> None:
        """(fork) 旧版本或列对不上 (打开时会改表) 先备份. 版本比本程序新的照旧打开 (译文缓存不挡翻译), 但打开会把版本号
        改回本程序的, 所以同样先备份并告警."""
        path = Path(self._db_path)
        if not (path.is_file() and path.stat().st_size > 0):
            return
        with contextlib.closing(sqlite3.connect(path)) as conn:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(translations)")}
        if version > SCHEMA_VERSION:
            too_new(path.name, version, SCHEMA_VERSION, consequence="改表前先备份了一份, 译文缓存照常使用")
            backup_if_outdated(path, version + 1)
        elif columns and columns != _V2_COLUMNS:
            backup_if_outdated(path, SCHEMA_VERSION + 1)
        else:
            backup_if_outdated(path, SCHEMA_VERSION)

    @staticmethod
    async def _table_names(conn: aiosqlite.Connection) -> set[str]:
        async with conn.execute("SELECT name FROM sqlite_master WHERE type='table'") as cur:
            return {str(row[0]) async for row in cur}

    @staticmethod
    def _free_name(base: str, taken: set[str]) -> str:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        name = f"{base}_{stamp}"
        suffix = 1
        while name in taken:
            suffix += 1
            name = f"{base}_{stamp}_{suffix}"
        return name

    @classmethod
    async def _migrate(cls, conn: aiosqlite.Connection) -> None:
        """建表或升到 v2: 全程在一个事务里 (中途失败或进程被杀都整体回滚, 不会留下半成品让库打不开). v1 (五列) 的行原样搬进新表
        (``model=''``, 依据 ``unknown``, 时间为空), 旧表改名保留; 列集合对不上任何版本的更早的表 (键不含提示词) 只改名保留, 不搬行
        (译文与现行提示词对不上). 不整表弃用: 否则升级会让整库重译. 另: 旧版代码把 v2 表当「列对不上」改名成 ``translations_old_*`` 的
        (从新版切回旧版又切回来), 带 v2 列的那些表的行并回当前表, 表改名成 ``translations_recovered_*``."""
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await cls._migrate_in_transaction(conn)
        except BaseException:
            await conn.rollback()
            raise
        await conn.commit()

    @classmethod
    async def _migrate_in_transaction(cls, conn: aiosqlite.Connection) -> None:
        async with conn.execute("PRAGMA user_version") as cur:
            version = int((await cur.fetchone() or (0,))[0])
        async with conn.execute("PRAGMA table_info(translations)") as cur:
            columns = {str(row[1]) async for row in cur}
        taken = await cls._table_names(conn)
        if columns and columns != _V2_COLUMNS:
            if columns == _V1_COLUMNS:
                kept = cls._free_name("translations_v1", taken)
                await conn.execute("DROP TABLE IF EXISTS translations_v2_new")  # 上次被打断留下的半成品
                await conn.execute(_TABLE_V2.format(name="translations_v2_new"))
                await conn.execute(
                    "INSERT INTO translations_v2_new (text_hash, target, field, prompt_hash, model, translation, model_basis)"
                    " SELECT text_hash, target, field, prompt_hash, '', translation, ? FROM translations",
                    (BASIS_UNKNOWN,),
                )
                await conn.execute(f'ALTER TABLE translations RENAME TO "{kept}"')
                await conn.execute("ALTER TABLE translations_v2_new RENAME TO translations")
                logger.warning("translation cache upgraded to v2", old_table_kept_as=kept)
            else:
                kept = cls._free_name("translations_old", taken)
                await conn.execute(f'ALTER TABLE translations RENAME TO "{kept}"')
                await conn.execute(_TABLE_V2.format(name="translations"))
                logger.warning(
                    "translation cache table kept under new name", reason="incompatible schema", renamed_to=kept
                )
        elif not columns:
            await conn.execute(_TABLE_V2.format(name="translations"))
        await cls._recover_old_v2_tables(conn)
        await conn.execute(_META)
        await conn.execute(_FALLBACKS)  # (fork)
        for statement in (*_FALLBACK_TRIGGERS, _PURGE_ORPHAN_FALLBACKS):  # (fork)
            await conn.execute(statement)
        if version != SCHEMA_VERSION:
            await conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @classmethod
    async def _recover_old_v2_tables(cls, conn: aiosqlite.Connection) -> None:
        taken = await cls._table_names(conn)
        for name in sorted(n for n in taken if n.startswith("translations_old_")):
            async with conn.execute(f'PRAGMA table_info("{name}")') as cur:
                columns = {str(row[1]) async for row in cur}
            if columns != _V2_COLUMNS:
                continue
            fields = (
                "text_hash, target, field, prompt_hash, model, translation, translated_at, model_basis, retry_strategy"
            )
            cur = await conn.execute(f'INSERT OR IGNORE INTO translations ({fields}) SELECT {fields} FROM "{name}"')
            recovered = cls._free_name("translations_recovered", taken)
            taken.add(recovered)
            await conn.execute(f'ALTER TABLE "{name}" RENAME TO "{recovered}"')
            logger.warning("translation cache rows recovered from old table", table=name, rows=cur.rowcount)

    @staticmethod
    def _hash(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    async def get(
        self, text: str, target: Language, field: MetadataField, system_prompt: str, model: str
    ) -> CachedTranslation | None:
        """只按同模型命中;"""
        conn = await self._ensure()
        async with conn.execute(
            f"SELECT translation, translated_at, model, model_basis, fallback_from FROM {_JOINED}"
            " WHERE text_hash=? AND target=? AND field=? AND prompt_hash=? AND model=?",
            (self._hash(text), target, field, self._hash(system_prompt), model),
        ) as cur:
            row = await cur.fetchone()
        return CachedTranslation(row[0], row[1], row[2], row[3], row[4]) if row else None

    async def candidates(self, text: str, target: Language, field: MetadataField) -> list[CachedTranslation]:
        """译文是否有效只看「原文 + 目标语言 (+ 字段)」: 同一原文在任何提示词 / 模型下留下的译文都是候选, 新的在前 (译文时间空的排最后).
        提示词与模型只是表里的记录, 不参与命中判断; 调用方按质量检查逐条取第一条合格的."""
        conn = await self._ensure()
        async with conn.execute(
            f"SELECT translation, translated_at, model, model_basis, fallback_from FROM {_JOINED}"
            " WHERE text_hash=? AND target=? AND field=?"
            " ORDER BY translated_at IS NULL, translated_at DESC, translations.rowid DESC",
            (self._hash(text), target, field),
        ) as cur:
            return [CachedTranslation(r[0], r[1], r[2], r[3], r[4]) async for r in cur]

    async def asked_at(
        self, text: str, target: Language, field: MetadataField, model: str, system_prompts: Sequence[str]
    ) -> list[str | None]:
        """(fork) 各 ``system_prompts`` 上次用这个模型译这份原文得到译文的时间, 没译过的为 ``None``."""
        conn = await self._ensure()
        async with conn.execute(
            "SELECT prompt_hash, translated_at FROM translations WHERE text_hash=? AND target=? AND field=? AND model=?",
            (self._hash(text), target, field, model),
        ) as cur:
            seen = {str(row[0]): str(row[1] or "") async for row in cur}
        return [seen.get(self._hash(prompt)) for prompt in system_prompts]

    async def put(
        self,
        text: str,
        target: Language,
        field: MetadataField,
        system_prompt: str,
        translation: str,
        model: str,
        *,
        model_basis: str = BASIS_OBSERVED,
        retry_strategy: str | None = None,
        fallback_from: str | None = None,
    ) -> datetime:
        """写入 (同键覆盖), 译文时间记当前; 返回这个时间."""
        conn = await self._ensure()
        now = datetime.now(UTC)
        await conn.execute(
            "INSERT OR REPLACE INTO translations"
            " (text_hash, target, field, prompt_hash, model, translation, translated_at, model_basis, retry_strategy)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self._hash(text),
                target,
                field,
                self._hash(system_prompt),
                model,
                translation,
                now.isoformat(),
                model_basis,
                retry_strategy,
            ),
        )
        key = (self._hash(text), target, field, self._hash(system_prompt), model)  # (fork)
        if fallback_from is None:
            await conn.execute(
                "DELETE FROM translation_fallbacks"
                " WHERE text_hash=? AND target=? AND field=? AND prompt_hash=? AND model=?",
                key,
            )
        else:
            await conn.execute(
                "INSERT OR REPLACE INTO translation_fallbacks"
                " (text_hash, target, field, prompt_hash, model, fallback_from) VALUES (?, ?, ?, ?, ?, ?)",
                (*key, fallback_from),
            )
        await conn.commit()
        return now

    async def legacy_label_pending(self) -> bool:
        """(fork) ``label_legacy_models`` 还有没有事做 (口径同它开头的两个提前返回); 调用方据此决定要不要先查刮削来历."""
        if self._conn is None and not Path(self._db_path).is_file():
            return False
        conn = await self._ensure()
        async with conn.execute("SELECT 1 FROM meta WHERE key=?", (LEGACY_MODEL_KEY,)) as cur:
            return await cur.fetchone() is None

    async def label_legacy_models(self, models: Collection[str]) -> int:
        """把迁移来的旧行 (``model=''``) 标成刮削来历里记的模型: 只在全库只有一个模型时标 (依据 ``inferred_provenance``), 不唯一保持
        ``unknown``. 只跑一次 (结果记在 ``meta.legacy_model_labelled``); 返回标注的行数."""
        if self._conn is None and not Path(self._db_path).is_file():
            return 0  # 没启用翻译就没有缓存文件, 不为标注而新建
        conn = await self._ensure()
        async with conn.execute("SELECT 1 FROM meta WHERE key=?", (LEGACY_MODEL_KEY,)) as cur:
            if await cur.fetchone() is not None:
                return 0
        distinct = sorted({m for m in models if m})
        labelled = 0
        if len(distinct) == 1:
            cur = await conn.execute(
                "UPDATE OR IGNORE translations SET model=?, model_basis=? WHERE model=''", (distinct[0], BASIS_INFERRED)
            )
            labelled = max(0, cur.rowcount)
        record = {"model": distinct[0] if len(distinct) == 1 else None, "candidates": len(distinct), "rows": labelled}
        await conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (LEGACY_MODEL_KEY, json.dumps({**record, "at": datetime.now(UTC).isoformat()})),
        )
        await conn.commit()
        return labelled

    def exists(self) -> bool:
        """(fork) 有没有缓存 (没启用翻译就没有文件, 不为一次性动作而新建)."""
        return self._conn is not None or Path(self._db_path).is_file()

    async def meta_done(self, key: str) -> bool:
        """(fork) 这个一次性动作记过没有."""
        conn = await self._ensure()
        async with conn.execute("SELECT 1 FROM meta WHERE key=?", (key,)) as cur:
            return await cur.fetchone() is not None

    async def mark_meta(self, key: str, value: Mapping[str, object]) -> None:
        conn = await self._ensure()
        await conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (key, json.dumps({**value, "at": datetime.now(UTC).isoformat()})),
        )
        await conn.commit()

    async def text_hashes(self) -> set[str]:
        """(fork) 有译文行的全部原文哈希."""
        conn = await self._ensure()
        async with conn.execute("SELECT DISTINCT text_hash FROM translations") as cur:
            return {str(row[0]) async for row in cur}

    async def copy_rows(
        self, sources: Sequence[tuple[str, Callable[[str], str | None]]], original: str
    ) -> tuple[int, int, int]:
        """(fork, Q570) 把按送翻译写法存的行另存一份到 ``original`` 的键下: ``sources`` 是 ``(送翻译写法, 占位符还原)``.

        旧行不动. 同一主键有几份时取译文时间新的, 目标键已有行的不覆盖. 返回 ``(新增, 冲突未写, 还原不了)``."""
        conn = await self._ensure()
        found: list[tuple[str, str, str, str, str, str | None, str | None, str | None, str | None]] = []
        broken = 0
        for sent, restore in sources:
            async with conn.execute(
                "SELECT target, field, prompt_hash, model, translation, translated_at, model_basis, retry_strategy,"
                f" fallback_from FROM {_JOINED} WHERE text_hash=?",
                (self._hash(sent),),
            ) as cur:
                async for row in cur:
                    plain = restore(str(row[4]))
                    if plain is None:
                        broken += 1
                    else:
                        found.append((row[0], row[1], row[2], row[3], plain, row[5], row[6], row[7], row[8]))
        found.sort(key=lambda r: r[5] or "", reverse=True)
        key = self._hash(original)
        added = 0
        for target, field, prompt_hash, model, plain, at, basis, strategy, fallback_from in found:
            cur = await conn.execute(
                "INSERT OR IGNORE INTO translations (text_hash, target, field, prompt_hash, model, translation,"
                " translated_at, model_basis, retry_strategy) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (key, target, field, prompt_hash, model, plain, at, basis, strategy),
            )
            if cur.rowcount != 1:
                continue
            added += 1
            if fallback_from is not None:
                await conn.execute(
                    "INSERT OR REPLACE INTO translation_fallbacks"
                    " (text_hash, target, field, prompt_hash, model, fallback_from) VALUES (?, ?, ?, ?, ?, ?)",
                    (key, target, field, prompt_hash, model, fallback_from),
                )
        await conn.commit()
        return added, len(found) - added, broken

    async def pin(self, original: str, target: Language, field: MetadataField, translation: str) -> bool:
        """(fork, Q570) 库里现行译文与原文键下会先取到的那份不同时, 把库里这份记为最新一行, 免得补键后下次刮削换掉它."""
        rows = await self.candidates(original, target, field)
        if not rows or rows[0].translation == translation:
            return False
        if set(_ANGLE_WORD.findall(rows[0].translation)) - set(_ANGLE_WORD.findall(translation)):
            return False  # 库里那份缺了尖括号词 (Q528), 该按缓存补回
        await self.put(original, target, field, LIBRARY_PIN, translation, rows[0].model, model_basis=BASIS_REMEMBERED)
        return True

    async def rows(self, field: MetadataField) -> list[CacheRow]:
        """某字段的全部行 (第二层补记用)."""
        conn = await self._ensure()
        async with conn.execute(
            "SELECT translation, text_hash, prompt_hash, model, model_basis, translated_at, target, retry_strategy,"
            f" fallback_from FROM {_JOINED} WHERE field=?",
            (field,),
        ) as cur:
            return [CacheRow(*row) async for row in cur]

    async def has_output(self, text: str, field: MetadataField) -> bool:
        """某条译文输出恰为 ``text`` (任一目标语言): 用来认出库里的值是不是翻译留下的."""
        conn = await self._ensure()
        async with conn.execute(
            "SELECT 1 FROM translations WHERE field=? AND translation=? LIMIT 1", (field, text)
        ) as cur:
            return await cur.fetchone() is not None

    async def clear(self) -> int:
        """清空全部译文并回收文件空间, 返回删除的条数. 沿用已打开的连接, 不删文件; 文件不存在时不创建."""
        if self._conn is None and not Path(self._db_path).is_file():
            return 0
        conn = await self._ensure()
        cur = await conn.execute("DELETE FROM translations")
        removed = max(0, cur.rowcount)
        await conn.execute("DELETE FROM translation_fallbacks")  # (fork)
        await conn.commit()
        # VACUUM 不能在事务内; WAL 模式下还要截断日志文件, 否则空间不会还给磁盘.
        await conn.execute("VACUUM")
        await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return removed

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
