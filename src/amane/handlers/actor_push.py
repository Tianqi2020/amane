"""把 Amane 的演员人物资料推送到 Emby / Jellyfin 的人物条目.

只写人物条目, 不碰影片元数据. 更新必须带上写回白名单中的当前值: 服务器按替换语义处理未提交字段.
单个条目失败记入结果并继续; 人物列表读不出来 (不可达 / 认证失败) 才让整个任务失败.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog

from .. import task_issues  # (fork)
from ..db.actor_overview import display_overview
from ..enums import ActorGender
from ..localized_names.nfo import nfo_actor_name  # (fork) 名称中文版
from ..media.file_type import IMAGE_MIME_PREFIX, detect_media_type_bytes
from ..media_server import (
    SEARCH_LIMIT,
    MediaPerson,
    MediaServerClient,
    MediaServerClientLike,
    MediaServerError,
    find_persons,
    index_persons,
    match_persons,
)
from ..utils.collections import unique_ids
from ..utils.dates import date_precision
from ..utils.threads import in_thread
from .models import ActorPushPayload, ActorPushResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from ..config import HotSettings, MediaServerConfig
    from ..db.models import Actor, ActorOverviewTranslation
    from ..db.repository import Repository
    from ..media import ResourceStore

logger = structlog.get_logger()

_FAILURES_LIMIT = 50
"""结果里保留的失败明细条数; ``failed`` 计数不受此上限影响."""

_ACTOR_BATCH = 500
"""全量推送时逐页读取演员的条数."""

_SEARCH_THRESHOLD = 50
"""ID 列表不超过该值时逐名检索; 更大或全量时一次读回人物表建索引."""

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass
class _Counts:
    requested: int = 0
    matched: int = 0
    updated: int = 0
    images: int = 0
    skipped: int = 0
    not_found: int = 0
    no_image: int = 0
    missing: int = 0
    failed: int = 0
    failures: list[str] = field(default_factory=list)

    def failure(self, name: str, reason: str) -> None:
        if len(self.failures) < _FAILURES_LIMIT:
            self.failures.append(f"{name}: {reason}")


@dataclass(frozen=True)
class _Portrait:
    """已落盘且类型可用的头像."""

    data: bytes
    mime: str


@dataclass(frozen=True)
class _UnrecognizedPortrait:
    """已落盘但不是可识别的图片: 上传只会被服务器拒绝, 不发送."""

    url: str


_PortraitSource = _Portrait | _UnrecognizedPortrait


@in_thread
def _read_portrait(path: Path) -> tuple[bytes, str | None]:
    """读出头像字节并判定媒体类型; PIL 解析同样放在线程里, 不占用事件循环."""
    data = path.read_bytes()
    return data, detect_media_type_bytes(data)


class ActorPushHandler(TaskHandler[ActorPushPayload, ActorPushResult]):
    def __init__(
        self,
        repo: Repository,
        resource_store: ResourceStore,
        config: HotSettings,
        client_factory: Callable[[MediaServerConfig], MediaServerClientLike] = MediaServerClient,
    ) -> None:
        super().__init__(payload_t=ActorPushPayload, result_t=ActorPushResult)
        self._repo = repo
        self._resource_store = resource_store
        self._config = config
        self._client_factory = client_factory

    async def handle(self, payload: ActorPushPayload) -> TaskResult[ActorPushResult]:
        cfg = self._config.media_server
        if not cfg.enabled:
            return TaskResult(success=False, error="媒体服务器未配置: 需要 media_server.url 与 media_server.api_key")

        counts = _Counts()
        if payload.actor_ids:
            ids = unique_ids(payload.actor_ids)
            counts.requested = len(ids)
            actors = await self._repo.get_actors(ids)
            counts.missing = counts.requested - len(actors)
        else:
            actors = await self._list_actors()
            counts.requested = len(actors)

        if not actors:
            return TaskResult(success=True, result=self._result(counts))

        actor_ids = [actor.id for actor in actors if actor.id is not None]
        aliases = await self._repo.get_actor_aliases_map(None if not payload.actor_ids else actor_ids)

        # 简介取显示值 (译文对应当前原文且 ok 时是译文); 记录上次推送的摘要, 摘要变了就覆盖服务器上的简介.
        # (fork)
        translations = await self._repo.live_overview_translations(actors)
        digests = await self._repo.get_overview_push_digests(actor_ids)
        overviews = {
            actor.id: _OverviewPush.build(
                actor,
                aliases.get(actor.id or 0, []),
                translations.get(actor.id or 0),
                *digests.get(actor.id or 0, (None, None)),
            )
            for actor in actors
            if actor.id is not None
        }

        index = None
        seen_persons: set[str] = set()
        async with self._client_factory(cfg) as client:
            if not payload.actor_ids or len(actors) > _SEARCH_THRESHOLD:
                try:
                    persons = await client.list_persons()
                except MediaServerError as exc:
                    return TaskResult(
                        success=False,
                        error=f"读取人物列表失败: {exc}",
                        result=self._result(counts),
                    )
                index = index_persons(persons)

            for done, actor in enumerate(actors, start=1):
                await self._sync_actor(
                    actor,
                    client,
                    index,
                    aliases.get(actor.id or 0, []),
                    seen_persons=seen_persons,
                    force=payload.force,
                    counts=counts,
                    # (fork)
                    overview=overviews.get(actor.id or 0),
                )
                await self.report_progress(done, len(actors), actor.name)

        success = counts.failed == 0 or counts.updated + counts.images > 0
        logger.info(
            "actor push completed",
            requested=counts.requested,
            matched=counts.matched,
            updated=counts.updated,
            images=counts.images,
            skipped=counts.skipped,
            not_found=counts.not_found,
            no_image=counts.no_image,
            missing=counts.missing,
            failed=counts.failed,
        )
        error = None  # (fork) 全部失败时说清原因
        if not success:
            error = f"推送没成功 ({counts.failed} 个): " + ("; ".join(counts.failures[:3]) or "原因见任务日志")
        return TaskResult(success=success, result=self._result(counts), error=error)

    async def _list_actors(self) -> list[Actor]:
        actors: list[Actor] = []
        offset = 0
        while True:
            page = await self._repo.list_actors(offset=offset, limit=_ACTOR_BATCH)
            actors.extend(page)
            if len(page) < _ACTOR_BATCH:
                return actors
            offset += _ACTOR_BATCH

    async def _sync_actor(
        self,
        actor: Actor,
        client: MediaServerClientLike,
        index: dict[str, list[MediaPerson]] | None,
        aliases: Sequence[str],
        *,
        seen_persons: set[str],
        force: bool,
        counts: _Counts,
        # (fork)
        overview: _OverviewPush | None = None,
    ) -> None:
        names = [actor.name, *aliases]
        if (zh := await nfo_actor_name(self._repo, self._config.name_zh, actor.name)) is not None:  # (fork)
            names.insert(1, zh)  # NFO 写中文版时 Emby 里的人物是中文名
        try:
            persons = await self._find_persons(client, index, names)
        except MediaServerError as exc:
            counts.failed += 1
            counts.failure(actor.name, f"查找人物失败: {exc}")
            return
        if not persons:
            counts.not_found += 1
            return

        portrait = await self._portrait(actor)
        if portrait is None:
            counts.no_image += 1

        for person in persons:
            if person.id in seen_persons:
                continue
            seen_persons.add(person.id)
            counts.matched += 1
            # (fork)
            await self._sync_person(
                actor, person, portrait, client, aliases=aliases, force=force, counts=counts, overview=overview
            )

    async def _find_persons(
        self,
        client: MediaServerClientLike,
        index: dict[str, list[MediaPerson]] | None,
        names: Sequence[str],
    ) -> list[MediaPerson]:
        if index is not None:
            return find_persons(index, names)
        candidates: dict[str, MediaPerson] = {}
        for name in names:
            results = await client.search_persons(name)
            if len(results) >= SEARCH_LIMIT:
                # 模糊候选已到单页上限, 精确匹配可能被截断; 回退到全量索引.
                return find_persons(index_persons(await client.list_persons()), names)
            for person in results:
                candidates.setdefault(person.id, person)
        return match_persons(names, candidates.values())

    async def _portrait(self, actor: Actor) -> _PortraitSource | None:
        """头像取 ``image_urls`` 里第一个已落盘且内容判为图片的资源; 不在推送任务里补下载.

        记录里的媒体类型不参与: 旧数据由 URL 后缀推出, 与字节无关. 文件读取失败与未落盘同样
        跳过 (最终计 ``no_image``); 内容判不出时不发送, 返回 ``_UnrecognizedPortrait`` 记失败.
        """
        unrecognized: str | None = None
        for url in actor.image_urls:
            record = await self._resource_store.get_by_url(url)
            if record is None:
                continue
            path = self._resource_store.full_path(record)
            try:
                data, mime = await _read_portrait(path)
            except OSError as exc:
                # (fork)
                task_issues.warn("读演员头像", actor.name, exc)
                logger.warning("actor push: 头像文件读取失败", url=url, path=str(path), error=str(exc))
                continue
            if mime is None or not mime.startswith(IMAGE_MIME_PREFIX):
                logger.warning("actor push: 头像不是可识别的图片", url=url, path=str(path), mime=mime)
                unrecognized = unrecognized or url
                continue
            return _Portrait(data=data, mime=mime)
        return _UnrecognizedPortrait(url=unrecognized) if unrecognized else None

    async def _sync_person(
        self,
        actor: Actor,
        person: MediaPerson,
        portrait: _PortraitSource | None,
        client: MediaServerClientLike,
        *,
        aliases: Sequence[str],
        force: bool,
        counts: _Counts,
        # (fork)
        overview: _OverviewPush | None = None,
    ) -> None:
        # (fork) 服务器上已是我们要推 / 推过没收到应答的文本: 补记成已确认, 之后照常跟着更新
        if overview is not None and actor.id is not None:
            seen = overview.unconfirmed(person.overview)
            if seen is not None:
                await self._repo.set_overview_push_digest(actor.id, seen)
        updates = _profile_updates(actor, person, aliases, force=force, overview=overview)
        needs_image = portrait is not None and (force or not person.has_primary_image)
        if not updates and not needs_image:
            counts.skipped += 1
            return

        person_failed = False
        if updates:
            if overview is not None and "Overview" in updates and actor.id is not None:  # (fork) 先记再写
                await self._repo.set_overview_push_pending(actor.id, overview.digest)
            try:
                await client.update_person(person, updates)
            except MediaServerError as exc:
                counts.failed += 1
                person_failed = True
                counts.failure(f"{actor.name} / {person.name}", f"字段写入失败: {exc}")
            else:
                counts.updated += 1
                # (fork)
                if overview is not None and "Overview" in updates and actor.id is not None:
                    await self._repo.set_overview_push_digest(actor.id, overview.digest)

        if needs_image:
            assert portrait is not None
            error: str | None = None
            if isinstance(portrait, _UnrecognizedPortrait):
                error = f"头像格式无法识别: {portrait.url}"
            else:
                try:
                    await client.upload_primary_image(person.id, portrait.data, content_type=portrait.mime)
                except MediaServerError as exc:
                    error = f"头像上传失败: {exc}"
                else:
                    counts.images += 1
            if error is not None:
                if not person_failed:
                    counts.failed += 1
                counts.failure(f"{actor.name} / {person.name}", error)

    @staticmethod
    def _result(counts: _Counts) -> ActorPushResult:
        return ActorPushResult(
            requested=counts.requested,
            matched=counts.matched,
            updated=counts.updated,
            images=counts.images,
            skipped=counts.skipped,
            not_found=counts.not_found,
            no_image=counts.no_image,
            missing=counts.missing,
            failed=counts.failed,
            failures=counts.failures,
        )


# (fork)
_LF = chr(10)
_CR = chr(13)
_CRLF = _CR + _LF
_PROFILE_LINE_PREFIXES = ("性别 ", "别名 ", "身高 ", "三围 ", "罩杯 ")


def _norm_text(text: str | None) -> str:
    """比较用的规整: 统一换行、去每行首尾空白、折叠连续空行 (服务器可能把换行存成 CRLF)."""
    unified = (text or "").replace(_CRLF, _LF).replace(_CR, _LF)
    joined = _LF.join(line.strip() for line in unified.split(_LF))
    return re.sub(_LF + "{3,}", _LF * 2, joined).strip()


def _text_digest(text: str | None) -> str:
    return hashlib.sha256(_norm_text(text).encode()).hexdigest()


@dataclass(frozen=True)
class _OverviewPush:
    """一个演员要推送的简介文本 (取显示值) 及覆盖判据.

    推送记录存「当时写到服务器上的文本」的摘要 (规整后), 写请求发出前另记「准备推」的摘要. 下次推送前先看服务器现在的文本:
    与两者之一一致说明没人改过, 我们的文本变了 (译文生效、资料块变了) 才覆盖; 都不一致说明有人在媒体服务器里手改过, 不动 (除非 ``force``).
    """

    text: str | None
    digest: str
    original_overview: str
    """简介原文 (规整后), 没有记录时用来认出旧版本推送的文本."""
    last_digest: str | None
    pending_digest: str | None
    """上次准备推、没收到成功应答的摘要."""

    @classmethod
    def build(
        cls,
        actor: Actor,
        aliases: Sequence[str],
        translation: ActorOverviewTranslation | None,
        last_digest: str | None,
        pending_digest: str | None,
    ) -> _OverviewPush:
        text = _overview_text(actor, aliases, translation)
        return cls(
            text=text,
            digest=_text_digest(text),
            original_overview=_norm_text(actor.overview),
            last_digest=last_digest,
            pending_digest=pending_digest,
        )

    def unconfirmed(self, server_text: str | None) -> str | None:
        """服务器现在的文本是这次要推的或上次准备推的, 而记录里还没确认: 返回应补记的摘要."""
        if not _has_text(server_text):
            return None
        seen = _text_digest(server_text)
        if seen == self.last_digest:
            return None
        ours = seen == self.pending_digest or (self.text is not None and seen == self.digest)
        return seen if ours else None

    def should_replace(self, server_text: str | None) -> bool:
        """服务器上已有简介时是否覆盖."""
        if self.text is None or _text_digest(server_text) == self.digest:
            return False
        if self.last_digest is None and self.pending_digest is None:
            return self._is_our_old_push(server_text)
        if _text_digest(server_text) in (self.last_digest, self.pending_digest):
            return True
        # 只有「准备推」而从没确认过: 服务器上可能还是旧版推的文本
        return self.last_digest is None and self._is_our_old_push(server_text)

    def _is_our_old_push(self, server_text: str | None) -> bool:
        """没有推送记录 (旧版本推过): 服务器文本以原文开头、其余只是资料块 (任何版本) 才认作我们推的, 别人手写的不动."""
        if not self.original_overview:
            return False
        server = _norm_text(server_text)
        if not server.startswith(self.original_overview):
            return False
        rest = [line for line in server[len(self.original_overview) :].split(_LF) if line.strip()]
        return all(line.startswith(_PROFILE_LINE_PREFIXES) for line in rest)


def _profile_updates(
    actor: Actor,
    person: MediaPerson,
    aliases: Sequence[str],
    *,
    force: bool,
    overview: _OverviewPush | None = None,
) -> dict[str, object]:
    """按覆盖规则给出目标字段; 不把空值写成清空动作."""
    updates: dict[str, object] = {}
    # (fork)
    text = overview.text if overview is not None else _overview_text(actor, aliases)
    if text is not None and (
        force or not _has_text(person.overview) or (overview is not None and overview.should_replace(person.overview))
    ):
        updates["Overview"] = text

    precision = date_precision(actor.birthday)
    if precision == "day" and actor.birthday and _ISO_DATE.fullmatch(actor.birthday):
        if force or not person.premiere_date:
            updates["PremiereDate"] = actor.birthday
        if force or person.production_year is None:
            updates["ProductionYear"] = int(actor.birthday[:4])
    # (fork)
    elif precision in ("year", "month") and actor.birthday:
        # 只知道年份 / 年月: 不写假的出生日期 (PremiereDate), 只写出生年份 (人物的 ProductionYear)
        if force or person.production_year is None:
            updates["ProductionYear"] = int(actor.birthday[:4])
        if _is_pushed_placeholder_date(actor, person.premiere_date):
            updates["PremiereDate"] = None  # 以前精度没降时推上去的占位日期: 清掉 (不是库里现在认可的出生日期)

    if actor.birthplace and (force or not _has_text_list(person.production_locations)):
        updates["ProductionLocations"] = [actor.birthplace]
    return updates


# (fork)
def _snapshot_birthdays(actor: Actor) -> set[str]:
    """演员各站快照 (``Actor.raw``) 里给过的完整生日 (``YYYY-MM-DD``): 以前精度没降时, 推上服务器的就是其中之一."""
    raw = actor.raw if isinstance(actor.raw, dict) else {}
    return {
        value
        for snap in raw.values()
        if isinstance(snap, dict) and isinstance(value := snap.get("birthday"), str) and _ISO_DATE.fullmatch(value)
    }


def _is_pushed_placeholder_date(actor: Actor, server_date: str | None) -> bool:
    """服务器上的 ``PremiereDate`` 与某个站快照给的完整生日一致、且与库里现在的 (降了精度的) 生日同年同月: 是以前推上去的占位日期."""
    if not server_date or not actor.birthday:
        return False
    day = server_date[:10]
    if not _ISO_DATE.fullmatch(day) or day not in _snapshot_birthdays(actor):
        return False
    known = actor.birthday.split("-00", 1)[0]  # ``YYYY`` / ``YYYY-MM``
    return day.startswith(known)


def _overview_text(
    actor: Actor, aliases: Sequence[str], translation: ActorOverviewTranslation | None = None
) -> str | None:
    """简介与资料块合成的写入文本; 两者皆空时为 ``None``.

    人物条目没有身高 / 三围 / 别名对应的字段, 服务器上只有简介是自由文本, 因此这些值并入简介.
    排版只用换行与斜杠: 每项字段一行, 不假定服务器解析 Markdown 或 HTML.
    简介取显示值 (``display_overview``): 译文对应当前原文且 ok 时是译文.
    每次由 Amane 的数据重建, 不读取服务器上的现有文本, 重复推送不会累积.
    """
    # (fork)
    return _compose_overview(actor, aliases, display_overview(actor, translation))


def _compose_overview(actor: Actor, aliases: Sequence[str], shown: str | None) -> str | None:
    """``shown`` 是要写的简介文本 (显示值); 与资料块合成, 两者皆空时为 ``None``."""
    overview = shown.strip() if shown else ""
    block = "\n".join(_profile_lines(actor, aliases))
    if overview and block:
        return f"{overview}\n\n{block}"
    return overview or block or None


def _profile_lines(actor: Actor, aliases: Sequence[str]) -> list[str]:
    """资料块的字段行, 每项一行; 同一项的多值用斜杠分隔, 无值的项不占位.

    顺序为性别、别名、身高、三围、罩杯.
    """
    lines: list[str] = []
    if (gender := _GENDER_TEXT.get(actor.gender)) is not None:
        lines.append(f"性别 {gender}")
    if aliases:
        lines.append(f"别名 {' / '.join(aliases)}")
    if actor.height:
        lines.append(f"身高 {actor.height}cm")
    measurements = [
        f"{label}{value}" for label, value in (("B", actor.bust), ("W", actor.waist), ("H", actor.hip)) if value
    ]
    if measurements:
        lines.append(f"三围 {' / '.join(measurements)}")
    if actor.cup:
        lines.append(f"罩杯 {actor.cup}")
    return lines


_GENDER_TEXT: dict[ActorGender, str] = {ActorGender.FEMALE: "女", ActorGender.MALE: "男"}
"""只写得出确定的性别; ``UNKNOWN`` 不在表中, 因而不会出现在资料块里."""


def _has_text(value: str | None) -> bool:
    return bool(value and value.strip())


def _has_text_list(values: Sequence[str]) -> bool:
    return any(value.strip() for value in values)
