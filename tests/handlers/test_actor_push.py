"""ACTOR_PUSH handler: 补缺/覆盖, 匹配, 头像与失败语义."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self, Unpack

import pytest

from amane.config import HotSettings, MediaServerConfig
from amane.db.repo_types import ActorPersonFields, WriteMode
from amane.enums import ActorGender
from amane.handlers import ActorPushHandler, ActorPushPayload
from amane.media import ResourceStore
from amane.media_server import SEARCH_LIMIT, MediaPerson, MediaServerError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from pathlib import Path

    from amane.db.repository import Repository

    _SetMime = Callable[[str, str | None], Awaitable[None]]

_URL = "https://images.example/actor.jpg"
_BIN_URL = "https://images.example/actor"


class _FakeClient:
    def __init__(
        self,
        persons: Sequence[MediaPerson],
        *,
        fail_updates: frozenset[str] = frozenset(),
        fail_images: frozenset[str] = frozenset(),
        fail_list: bool = False,
    ) -> None:
        self.persons = list(persons)
        self.fail_updates = fail_updates
        self.fail_images = fail_images
        self.fail_list = fail_list
        self.list_calls = 0
        self.search_calls: list[str] = []
        self.updates: list[tuple[str, dict[str, object]]] = []
        self.images: list[tuple[str, str]] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def list_persons(self) -> list[MediaPerson]:
        self.list_calls += 1
        if self.fail_list:
            raise MediaServerError("服务器不可达")
        return self.persons

    async def search_persons(self, term: str) -> list[MediaPerson]:
        self.search_calls.append(term)
        return [person for person in self.persons if term in (person.name, "ありす")]

    async def update_person(self, person: MediaPerson, updates: Mapping[str, object]) -> None:
        if person.name in self.fail_updates:
            raise MediaServerError("写入失败")
        self.updates.append((person.id, dict(updates)))

    async def upload_primary_image(self, person_id: str, data: bytes, *, content_type: str) -> None:
        if person_id in self.fail_images:
            raise MediaServerError("上传失败")
        self.images.append((person_id, content_type))


def _hot() -> HotSettings:
    return HotSettings(media_server=MediaServerConfig(url="http://media.local:8096", api_key="key"))


class _TruncatedSearchClient(_FakeClient):
    """模拟服务器在 50 条上限处截断模糊检索, 真正同名条目只在全量列表中."""

    async def search_persons(self, term: str) -> list[MediaPerson]:
        self.search_calls.append(term)
        return [MediaPerson(id=f"noise-{i}", name=f"Alice {i}") for i in range(SEARCH_LIMIT)]


async def _actor(repo: Repository, name: str, **fields: Unpack[ActorPersonFields]) -> int:
    """建一条演员行并写入 ``fields`` 中给出的字段.

    演员没有独立的创建入口, 生产上由影片刮削的 facet 同步建行, 因此先造一部同名影片;
    字段经 ``update_actor`` 写入, 别名行与锁定集都由它维护.
    """
    await repo.upsert_metadata(number=f"AP-{name}", actors=[name])
    actors = await repo.get_actors_by_names([name])
    actor = actors[0]
    assert actor.id is not None
    await repo.update_actor(actor.id, mode=WriteMode.MANUAL, **fields)
    return actor.id


async def _image_url(store: ResourceStore, tmp_path: Path) -> str:
    async def producer(dest: Path) -> bool:
        dest.write_bytes(b"\x89PNG\r\n\x1a\n")
        return True

    resource = await store.acquire_derived(_URL, "crop", "actor-push-test", producer, ext=".png")
    assert resource is not None
    return resource.url


async def _bin_image_url(store: ResourceStore, set_mime: _SetMime, data: bytes, *, args: str) -> str:
    """造存量行: 先按正常入库写入, 再改写成改造前遗留的通用二进制形态."""

    async def producer(dest: Path) -> bool:
        dest.write_bytes(data)
        return True

    resource = await store.acquire_derived(_BIN_URL, "crop", args, producer, ext=".bin")
    assert resource is not None
    await set_mime(resource.url, "application/octet-stream")
    return resource.url


def _person(
    name: str,
    *,
    overview: str | None = None,
    premiere_date: str | None = None,
    production_year: int | None = None,
    locations: list[str] | None = None,
    image: bool = False,
    person_id: str | None = None,
) -> MediaPerson:
    return MediaPerson(
        id=person_id or f"p-{name}",
        name=name,
        has_primary_image=image,
        overview=overview,
        premiere_date=premiere_date,
        production_year=production_year,
        production_locations=locations or [],
        raw={"LockData": False},
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_fills_missing_and_skips_existing(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    image_url = await _image_url(resource_store, tmp_path)
    await _actor(
        repo,
        "Alice",
        overview="new bio",
        birthday="1990-01-01",
        birthplace="Tokyo",
        image_urls=[image_url],
    )
    await _actor(repo, "Bob", overview="bob bio")
    client = _FakeClient(
        [
            _person("Alice"),
            _person("Bob", overview="old", image=True),
        ]
    )

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload())

    assert result.success
    assert result.result is not None
    assert result.result.requested == 2
    assert result.result.matched == 2
    assert result.result.updated == 1
    assert result.result.images == 1
    assert result.result.skipped == 1
    assert result.result.not_found == 0
    assert result.result.no_image == 1
    assert [call[0] for call in client.updates] == ["p-Alice"]
    assert client.updates[0][1] == {
        "Overview": "new bio",
        "PremiereDate": "1990-01-01",
        "ProductionYear": 1990,
        "ProductionLocations": ["Tokyo"],
    }
    assert client.images == [("p-Alice", "image/png")]
    assert client.list_calls == 1
    assert client.search_calls == []


@pytest.mark.asyncio(loop_scope="function")
async def test_recorded_type_is_not_used_for_push(
    repo: Repository, resource_store: ResourceStore, set_resource_mime: _SetMime
) -> None:
    """旧行标成图片而内容不是图片时不发送: 记录里的媒体类型不参与判定."""

    async def producer(dest: Path) -> bool:
        dest.write_bytes(b"<html>blocked</html>")
        return True

    resource = await resource_store.acquire_derived(_URL, "crop", "recorded-type", producer, ext=".jpg")
    assert resource is not None
    await set_resource_mime(resource.url, "image/jpeg")
    await _actor(repo, "Alice", image_urls=[resource.url])
    client = _FakeClient([_person("Alice")])

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload())

    assert not result.success
    assert result.result is not None
    assert client.images == []
    assert result.result.images == 0
    assert result.result.no_image == 0
    assert result.result.failed == 1
    assert result.result.failures == [f"Alice / Alice: 头像格式无法识别: {resource.url}"]


@pytest.mark.asyncio(loop_scope="function")
async def test_uploads_octet_stream_avatar_by_content(
    repo: Repository, resource_store: ResourceStore, set_resource_mime: _SetMime
) -> None:
    """存量记录类型未定: 无后缀头像按内容判定后上传, 不能把 octet-stream 发给服务器."""
    image_url = await _bin_image_url(resource_store, set_resource_mime, b"\x89PNG\r\n\x1a\n", args="octet-png")
    await _actor(repo, "Alice", image_urls=[image_url])
    client = _FakeClient([_person("Alice")])

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload())

    assert result.success
    assert result.result is not None
    assert result.result.images == 1
    assert result.result.failed == 0
    assert client.images == [("p-Alice", "image/png")]


@pytest.mark.asyncio(loop_scope="function")
async def test_magic_miss_falls_back_to_pil(
    repo: Repository, resource_store: ResourceStore, set_resource_mime: _SetMime, bmp_bytes: bytes
) -> None:
    """文件头未登记的格式由 PIL 判定."""
    image_url = await _bin_image_url(resource_store, set_resource_mime, bmp_bytes, args="octet-bmp")
    await _actor(repo, "Alice", image_urls=[image_url])
    client = _FakeClient([_person("Alice")])

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload())

    assert result.result is not None
    assert result.result.images == 1
    assert client.images == [("p-Alice", "image/bmp")]


@pytest.mark.asyncio(loop_scope="function")
async def test_skips_unrecognized_avatar_and_tries_next(
    repo: Repository, resource_store: ResourceStore, set_resource_mime: _SetMime
) -> None:
    """识别不出格式的头像不发送, 继续试下一个 URL."""
    blocked = await _bin_image_url(resource_store, set_resource_mime, b"<html>blocked</html>", args="blocked")
    valid = await _bin_image_url(resource_store, set_resource_mime, b"\xff\xd8\xff\xe0", args="valid")
    await _actor(repo, "Alice", image_urls=[blocked, valid])
    client = _FakeClient([_person("Alice")])

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload())

    assert result.result is not None
    assert result.result.images == 1
    assert result.result.failed == 0
    assert client.images == [("p-Alice", "image/jpeg")]


@pytest.mark.asyncio(loop_scope="function")
async def test_fails_without_sending_unrecognized_avatar(
    repo: Repository, resource_store: ResourceStore, set_resource_mime: _SetMime
) -> None:
    """落盘资源识别不出图片时不发起上传: 服务器只会以类型不明拒绝."""
    image_url = await _bin_image_url(resource_store, set_resource_mime, b"<html>blocked</html>", args="only")
    await _actor(repo, "Alice", image_urls=[image_url])
    client = _FakeClient([_person("Alice")])

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload())

    assert not result.success
    assert result.result is not None
    assert client.images == []
    assert result.result.images == 0
    assert result.result.no_image == 0
    assert result.result.failed == 1
    assert result.result.failures == [f"Alice / Alice: 头像格式无法识别: {image_url}"]


@pytest.mark.asyncio(loop_scope="function")
async def test_force_overwrites_non_empty_values(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    image_url = await _image_url(resource_store, tmp_path)
    await _actor(
        repo,
        "Alice",
        overview="new bio",
        birthday="1990-01-01",
        birthplace="Tokyo",
        image_urls=[image_url],
    )
    client = _FakeClient(
        [
            _person(
                "Alice",
                overview="old",
                premiere_date="1980-01-01T00:00:00",
                production_year=1980,
                locations=["Japan"],
                image=True,
            )
        ]
    )

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload(force=True))

    assert result.success
    assert result.result is not None
    assert result.result.updated == 1
    assert result.result.images == 1
    updates = client.updates[0][1]
    assert updates["Overview"] == "new bio"
    assert updates["PremiereDate"] == "1990-01-01"
    assert updates["ProductionYear"] == 1990
    assert updates["ProductionLocations"] == ["Tokyo"]


@dataclass(frozen=True)
class _OverviewCase:
    """一行资料组合; ``expected`` 为 ``None`` 表示本次不写简介."""

    label: str
    expected: str | None
    fields: ActorPersonFields
    server_overview: str | None = None
    force: bool = False


@pytest.mark.asyncio(loop_scope="function")
async def test_overview_carries_profile_block(repo: Repository, resource_store: ResourceStore) -> None:
    cases = [
        _OverviewCase(
            label="完整资料",
            fields={
                "overview": "bio",
                "height": 168,
                "bust": 88,
                "waist": 59,
                "hip": 89,
                "cup": "C",
                "gender": ActorGender.FEMALE,
                "aliases": ["ありす", "ありす2"],
            },
            expected="bio\n\n性别 女\n别名 ありす / ありす2\n身高 168cm\n三围 B88 / W59 / H89\n罩杯 C",
        ),
        _OverviewCase(label="只有胸围", fields={"bust": 88}, expected="三围 B88"),
        _OverviewCase(label="简介两侧空白", fields={"overview": "  bio  "}, expected="bio"),
        _OverviewCase(
            label="无统计只有别名",
            fields={"aliases": ["ありす"]},
            expected="别名 ありす",
        ),
        _OverviewCase(label="无任何资料", fields={}, expected=None),
        _OverviewCase(
            label="服务器已有简介时只补空白",
            fields={"overview": "bio", "height": 168},
            server_overview="old",
            expected=None,
        ),
        _OverviewCase(
            label="强制覆盖时合成",
            fields={"overview": "bio", "height": 168, "gender": ActorGender.MALE},
            server_overview="old",
            force=True,
            expected="bio\n\n性别 男\n身高 168cm",
        ),
    ]
    for case in cases:
        name = f"Case{case.label}"
        actor_id = await _actor(repo, name, **case.fields)
        client = _FakeClient([_person(name, overview=case.server_overview)])
        handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _cfg, c=client: c)
        result = await handler.handle(ActorPushPayload(actor_ids=[actor_id], force=case.force))

        assert result.success, case.label
        assert result.result is not None, case.label
        if case.expected is None:
            assert client.updates == [], case.label
            assert result.result.skipped == 1, case.label
        else:
            assert client.updates[0][1]["Overview"] == case.expected, case.label


@pytest.mark.asyncio(loop_scope="function")
async def test_alias_match_and_not_found(repo: Repository, resource_store: ResourceStore) -> None:
    await _actor(repo, "Alice", overview="bio", aliases=["ありす"])
    await _actor(repo, "Ghost", overview="bio")
    client = _FakeClient([_person("ありす")])

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload(actor_ids=await _ids(repo, "Alice", "Ghost")))

    assert result.success
    assert result.result is not None
    assert result.result.matched == 1
    assert result.result.updated == 1
    assert result.result.not_found == 1
    assert result.result.no_image == 1
    assert client.search_calls  # 小列表走检索


async def _ids(repo: Repository, *names: str) -> list[int]:
    out: list[int] = []
    for name in names:
        actors = await repo.get_actors_by_names([name])
        actor_id = actors[0].id
        assert actor_id is not None
        out.append(actor_id)
    return out


@pytest.mark.asyncio(loop_scope="function")
async def test_search_limit_falls_back_to_full_index(repo: Repository, resource_store: ResourceStore) -> None:
    actor_id = await _actor(repo, "Alice", overview="bio")
    client = _TruncatedSearchClient([_person("Alice")])

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload(actor_ids=[actor_id]))

    assert result.success
    assert result.result is not None
    assert result.result.matched == 1
    assert result.result.updated == 1
    assert client.search_calls == ["Alice"]
    assert client.list_calls == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_missing_actor_ids(repo: Repository, resource_store: ResourceStore) -> None:
    actor_id = await _actor(repo, "Alice", overview="bio")
    client = _FakeClient([_person("Alice")])

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload(actor_ids=[actor_id, 999999]))

    assert result.success
    assert result.result is not None
    assert result.result.requested == 2
    assert result.result.missing == 1
    assert result.result.matched == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_unconfigured_server_fails(repo: Repository, resource_store: ResourceStore) -> None:
    handler = ActorPushHandler(repo, resource_store, HotSettings(), client_factory=lambda _: _FakeClient([]))
    result = await handler.handle(ActorPushPayload())

    assert not result.success
    assert result.error is not None
    assert "media_server" in result.error


@pytest.mark.parametrize(
    ("names", "fail_updates", "fail_images", "success", "updated", "images", "failed", "failure"),
    [
        (("Alice", "Bob"), frozenset({"Alice"}), frozenset(), True, 1, 0, 1, None),
        (("Alice",), frozenset({"Alice"}), frozenset(), False, 0, 0, 1, None),
        (("Alice",), frozenset(), frozenset({"p-Alice"}), True, 1, 0, 1, "头像上传失败"),
    ],
    ids=["partial-update", "all-updates", "image-after-update"],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_failure_outcomes(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    names: tuple[str, ...],
    fail_updates: frozenset[str],
    fail_images: frozenset[str],
    success: bool,
    updated: int,
    images: int,
    failed: int,
    failure: str | None,
) -> None:
    """部分失败仍算成功, 全部失败则任务失败; 字段写入成功后头像失败不回滚字段."""
    image_url = await _image_url(resource_store, tmp_path) if fail_images else None
    persons = []
    for name in names:
        await _actor(repo, name, overview="bio", image_urls=[image_url] if image_url else [])
        persons.append(_person(name))
    client = _FakeClient(persons, fail_updates=fail_updates, fail_images=fail_images)

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload())

    assert result.success is success
    assert result.result is not None
    assert result.result.updated == updated
    assert result.result.images == images
    assert result.result.failed == failed
    if failure is not None:
        assert any(failure in item for item in result.result.failures)


@pytest.mark.asyncio(loop_scope="function")
async def test_person_list_failure_fails_task(repo: Repository, resource_store: ResourceStore) -> None:
    await _actor(repo, "Alice", overview="bio")
    client = _FakeClient([], fail_list=True)

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload())

    assert not result.success
    assert result.error is not None
    assert "读取人物列表失败" in result.error
    assert result.result is not None
    assert result.result.requested == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_same_name_persons_all_update_once(repo: Repository, resource_store: ResourceStore) -> None:
    """同名人物全部更新, 同一人物在一次任务中只处理一次."""
    await _actor(repo, "Alice", overview="bio")
    client = _FakeClient(
        [_person("Alice", person_id="p1"), _person("Alice", person_id="p1"), _person("Alice", person_id="p2")]
    )

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    result = await handler.handle(ActorPushPayload())

    assert result.success
    assert result.result is not None
    assert result.result.matched == 2
    assert result.result.updated == 2
    assert [call[0] for call in client.updates] == ["p1", "p2"]


async def _save_translation(repo: Repository, actor_id: int, original: str, translated: str) -> None:
    from amane.db.actor_overview import source_hash
    from amane.db.models import ActorOverviewTranslation, OverviewTranslationStatus

    await repo.save_overview_translation(
        actor_id,
        expected_overview=original,
        record=ActorOverviewTranslation(
            actor_id=actor_id,
            source_hash=source_hash(original),
            status=OverviewTranslationStatus.OK,
            translated_text=translated,
            attempts=1,
        ),
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_push_uses_translated_display_value_and_overwrites_once(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """推送取显示值 (译文); 之前推过原文、之后译文才出来时, 摘要变了就覆盖, 不需要 force; 摘要不变不再重复写."""
    actor_id = await _actor(repo, "Tr", overview="日本語の原文")
    first = _FakeClient([_person("Tr")])
    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: first)
    await handler.handle(ActorPushPayload(actor_ids=[actor_id]))
    assert first.updates[0][1]["Overview"] == "日本語の原文"  # 译文还没出来: 先推原文并记下摘要

    await _save_translation(repo, actor_id, "日本語の原文", "中文译文")
    second = _FakeClient([_person("Tr", overview="日本語の原文")])
    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: second)
    await handler.handle(ActorPushPayload(actor_ids=[actor_id]))
    assert second.updates[0][1]["Overview"] == "中文译文"  # 摘要变了: 覆盖服务器上已有简介, 不用 force

    third = _FakeClient([_person("Tr", overview="中文译文")])
    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: third)
    result = await handler.handle(ActorPushPayload(actor_ids=[actor_id]))
    assert third.updates == [] and result.result is not None and result.result.skipped == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_push_without_mark_replaces_only_server_copy_of_original(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """没有推送记录 (旧版本推过): 服务器上的文本等于原文才换成译文; 别人手写的不动."""
    a = await _actor(repo, "TrA", overview="原文A")
    b = await _actor(repo, "TrB", overview="原文B")
    await _save_translation(repo, a, "原文A", "译文A")
    await _save_translation(repo, b, "原文B", "译文B")
    client = _FakeClient([_person("TrA", overview="原文A"), _person("TrB", overview="用户手写的介绍")])

    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client)
    await handler.handle(ActorPushPayload(actor_ids=[a, b]))

    assert [(pid, u["Overview"]) for pid, u in client.updates] == [("p-TrA", "译文A")]


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_edit_in_media_server_is_not_overwritten_after_mark(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """有推送记录后, 有人在媒体服务器里手改了简介: 之后译文或资料块再变化也不覆盖 (除非 force)."""
    actor_id = await _actor(repo, "Hand", overview="日本語の原文")
    first = _FakeClient([_person("Hand")])
    await ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: first).handle(
        ActorPushPayload(actor_ids=[actor_id])
    )
    assert first.updates[0][1]["Overview"] == "日本語の原文"

    await _save_translation(repo, actor_id, "日本語の原文", "中文译文")
    edited = _FakeClient([_person("Hand", overview="用户在 Emby 里手改的简介")])
    handler = ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: edited)
    await handler.handle(ActorPushPayload(actor_ids=[actor_id]))
    assert edited.updates == []  # 译文变了也不盖掉手改

    await repo.update_actor(actor_id, mode=WriteMode.MANUAL, height=170)  # 资料块变了
    await handler.handle(ActorPushPayload(actor_ids=[actor_id]))
    assert edited.updates == []

    forced = _FakeClient([_person("Hand", overview="用户在 Emby 里手改的简介")])
    await ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: forced).handle(
        ActorPushPayload(actor_ids=[actor_id], force=True)
    )
    assert forced.updates[0][1]["Overview"].startswith("中文译文")


@pytest.mark.asyncio(loop_scope="function")
async def test_mark_still_matches_after_server_rewrites_line_endings(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """服务器把换行存成 CRLF 不算手改: 记录一致时译文生效仍会覆盖."""
    actor_id = await _actor(repo, "Crlf", overview="原文", height=168)
    first = _FakeClient([_person("Crlf")])
    await ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: first).handle(
        ActorPushPayload(actor_ids=[actor_id])
    )
    written = str(first.updates[0][1]["Overview"])
    await _save_translation(repo, actor_id, "原文", "译文")

    second = _FakeClient([_person("Crlf", overview=written.replace(chr(10), chr(13) + chr(10)))])
    await ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: second).handle(
        ActorPushPayload(actor_ids=[actor_id])
    )

    assert str(second.updates[0][1]["Overview"]).startswith("译文")


@pytest.mark.asyncio(loop_scope="function")
async def test_no_mark_matches_old_push_with_crlf_and_old_profile_block(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """没有推送记录: 服务器文本以原文开头、其余只是资料块 (CRLF、旧版本资料块) 就认作旧版推送, 换成译文."""
    actor_id = await _actor(repo, "OldBlock", overview="原文", height=168)
    await _save_translation(repo, actor_id, "原文", "译文")
    old_text = chr(13).join(["原文", "", "身高 160cm", "别名 旧名"]).replace(chr(13), chr(13) + chr(10))
    client = _FakeClient([_person("OldBlock", overview=old_text)])

    await ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client).handle(
        ActorPushPayload(actor_ids=[actor_id])
    )

    assert str(client.updates[0][1]["Overview"]).startswith("译文")


@pytest.mark.asyncio(loop_scope="function")
async def test_no_mark_keeps_text_that_only_starts_with_original(
    repo: Repository, resource_store: ResourceStore
) -> None:
    actor_id = await _actor(repo, "Extra", overview="原文")
    await _save_translation(repo, actor_id, "原文", "译文")
    client = _FakeClient([_person("Extra", overview="原文" + chr(10) + "我自己补的一段话")])

    await ActorPushHandler(repo, resource_store, _hot(), client_factory=lambda _: client).handle(
        ActorPushPayload(actor_ids=[actor_id])
    )

    assert client.updates == []


@pytest.mark.parametrize(
    ("birthday", "expected"),
    [
        ("1993-05-06", {"PremiereDate": "1993-05-06", "ProductionYear": 1993}),
        ("1993-00-00", {"ProductionYear": 1993}),  # 只知道年份: 不写日期, 只写出生年份
        ("1993-11-00", {"ProductionYear": 1993}),
    ],
)
def test_birthday_precision_never_sends_zero_month_day_to_emby(birthday: str, expected: dict[str, object]) -> None:
    from amane.db.models import Actor
    from amane.handlers.actor_push import _profile_updates  # pyright: ignore[reportPrivateUsage]

    actor = Actor(name="某人", birthday=birthday)
    updates = _profile_updates(actor, _person("某人"), [], force=True)
    assert {k: v for k, v in updates.items() if k in ("PremiereDate", "ProductionYear")} == expected
    assert "-00" not in repr(updates)


@pytest.mark.parametrize(
    ("birthday", "server_date", "cleared"),
    [
        ("1993-00-00", "1993-11-30T00:00:00.0000000Z", True),  # 以前推上去的占位日期 (站点快照里就是这一天)
        ("1993-11-00", "1993-11-30", True),
        ("1993-00-00", "1993-05-12", False),  # 与任何站快照的生日都对不上: 别人 / 用户手填的, 不动
        ("1993-11-00", "1993-12-30", False),  # 月份与库里现在知道的不符: 不动
        ("1993-00-00", None, False),
    ],
)
def test_degraded_birthday_clears_placeholder_premiere_date_pushed_earlier(
    birthday: str, server_date: str | None, cleared: bool
) -> None:
    from amane.db.models import Actor
    from amane.handlers.actor_push import _profile_updates  # pyright: ignore[reportPrivateUsage]

    actor = Actor(name="某人", birthday=birthday, raw={"minnano": {"birthday": "1993-11-30"}})
    updates = _profile_updates(actor, _person("某人", premiere_date=server_date, production_year=1993), [], force=False)
    assert ("PremiereDate" in updates and updates["PremiereDate"] is None) is cleared
    assert "-00" not in repr(updates)


# --- 简介推送应答丢失 ---


class _LossyClient(_FakeClient):
    """写入生效 (``applied``) 或没生效, 应答都丢了; ``lost`` 为假时正常."""

    lost = False
    applied = True

    async def update_person(self, person: MediaPerson, updates: Mapping[str, object]) -> None:
        if not self.lost or self.applied:
            await super().update_person(person, updates)
            if "Overview" in updates:
                person.overview = str(updates["Overview"])
        if self.lost:
            raise MediaServerError("应答丢失")


async def _push(repo: Repository, store: ResourceStore, client: _FakeClient, actor_id: int) -> None:
    handler = ActorPushHandler(repo, store, _hot(), client_factory=lambda _: client)
    await handler.handle(ActorPushPayload(actor_ids=[actor_id]))


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("first_time", [True, False])
@pytest.mark.parametrize("changed_before_next_push", [True, False])
async def test_overview_keeps_updating_after_a_lost_reply(
    repo: Repository, resource_store: ResourceStore, first_time: bool, changed_before_next_push: bool
) -> None:
    actor_id = await _actor(repo, "Alice", overview="第一版")
    person = _person("Alice")
    client = _LossyClient([person])
    if not first_time:
        await _push(repo, resource_store, client, actor_id)
        await repo.update_actor(actor_id, mode=WriteMode.MANUAL, overview="第二版")

    client.lost = True
    await _push(repo, resource_store, client, actor_id)
    client.lost = False
    if not changed_before_next_push:
        await _push(repo, resource_store, client, actor_id)
    await repo.update_actor(actor_id, mode=WriteMode.MANUAL, overview="第三版")
    await _push(repo, resource_store, client, actor_id)

    assert person.overview == "第三版"


@pytest.mark.asyncio(loop_scope="function")
async def test_overview_that_never_arrived_is_sent_again(repo: Repository, resource_store: ResourceStore) -> None:
    actor_id = await _actor(repo, "Alice", overview="第一版")
    person = _person("Alice")
    client = _LossyClient([person])
    await _push(repo, resource_store, client, actor_id)
    client.lost, client.applied = True, False
    await repo.update_actor(actor_id, mode=WriteMode.MANUAL, overview="第二版")
    await _push(repo, resource_store, client, actor_id)
    client.lost = False
    await repo.update_actor(actor_id, mode=WriteMode.MANUAL, overview="第三版")
    await _push(repo, resource_store, client, actor_id)

    assert person.overview == "第三版"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("lost", [True, False])
async def test_hand_edit_stays_even_after_a_lost_reply(
    repo: Repository, resource_store: ResourceStore, lost: bool
) -> None:
    actor_id = await _actor(repo, "Alice", overview="第一版")
    person = _person("Alice")
    client = _LossyClient([person])
    await _push(repo, resource_store, client, actor_id)
    client.lost = lost
    await repo.update_actor(actor_id, mode=WriteMode.MANUAL, overview="第二版")
    await _push(repo, resource_store, client, actor_id)
    client.lost = False
    person.overview = "媒体服务器里手写的"
    await repo.update_actor(actor_id, mode=WriteMode.MANUAL, overview="第三版")
    await _push(repo, resource_store, client, actor_id)

    assert person.overview == "媒体服务器里手写的"
