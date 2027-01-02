"""测试 ResourceStore 的派生资源 (裁剪), 就地超分与获取失败的收尾."""

import asyncio
import io
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar
from unittest.mock import AsyncMock

import pytest
from curl_cffi.requests import Headers
from PIL import Image
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from amane.db.models import Resource
from amane.media import ResourceStore, UpscaleOutcome, derived_locator
from amane.media.placeholders import SizePolicy
from amane.media.rejections import retry_scope
from amane.media.resource_store import (
    EXTRAFANART_CONCURRENCY,
    RESOURCE_URL_PREFIX,
    _is_placeholder_url,
    internal_url_hash,
    track_local_failures,
    unscaled_size,
)
from amane.net.egress import EgressPolicy
from amane.net.http import RateLimiters, WebClient
from tests.helpers import make_junction, requires_symlink, stub_web_session

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path


def test_derived_locator_deterministic():
    a = derived_locator("https://site/t.jpg", "crop", "0.714")
    b = derived_locator("https://site/t.jpg", "crop", "0.714")
    c = derived_locator("https://site/t.jpg", "crop", "0.666")
    d = derived_locator("https://site/other.jpg", "crop", "0.714")
    assert a == b  # 同输入恒等
    assert a != c  # 参数不同
    assert a != d  # 源不同
    assert a.startswith("derived:")


class TestAcquireDerived:
    @pytest.mark.asyncio
    async def test_generate_then_hit_cache(self, resource_store: ResourceStore):
        calls = {"n": 0}

        async def producer(dest: Path) -> bool:
            calls["n"] += 1
            dest.write_bytes(b"cropped-bytes")
            return True

        r1 = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
        assert r1 is not None
        assert r1.meta == {"op": "crop", "src": "https://s/t.jpg", "args": "0.7"}
        assert r1.size == len(b"cropped-bytes")
        assert calls["n"] == 1

        # 第二次相同参数 → 命中缓存, producer 不再调用
        r2 = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
        assert r2 is not None
        assert r2.url == r1.url
        assert calls["n"] == 1

    @pytest.mark.asyncio
    async def test_direct_hit_requires_record_bytes(self, resource_store: ResourceStore):
        """文件存在不等于命中: 盘上字节已不是记录那份时必须重跑 producer, 相符才直接出."""

        async def producer(dest: Path) -> bool:
            dest.write_bytes(b"cropped-bytes")
            return True

        r1 = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
        assert r1 is not None

        # 同一路径被就地改写 (超分 / 外部改写), 文件仍在而记录未变.
        resource_store.full_path(r1).write_bytes(b"stale-other-bytes")
        calls = {"n": 0}

        async def rerun(dest: Path) -> bool:
            calls["n"] += 1
            dest.write_bytes(b"cropped-bytes")
            return True

        r2 = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", rerun)
        assert calls["n"] == 1  # 字节不符 → producer 重跑
        assert r2 is not None
        assert r2.url == r1.url

        r3 = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", rerun)
        assert calls["n"] == 1  # 字节相符 → 直接出
        assert r3 is not None

    @pytest.mark.asyncio
    async def test_producer_failure_returns_none(self, resource_store: ResourceStore):
        async def producer(dest: Path) -> bool:
            return False  # 不生成文件

        r = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
        assert r is None

    @pytest.mark.asyncio
    async def test_different_args_distinct_records(self, resource_store: ResourceStore):
        async def producer(dest: Path) -> bool:
            dest.write_bytes(b"x")
            return True

        r1 = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
        r2 = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.6", producer)
        assert r1 is not None and r2 is not None
        assert r1.url != r2.url


async def _seed_small(store: ResourceStore, data: bytes = b"original-bytes"):
    async def producer(dest: Path) -> bool:
        dest.write_bytes(data)
        return True

    res = await store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
    assert res is not None
    return res


def _sr_producer(data: bytes):
    async def produce(src: Path, out: Path) -> bool:
        out.write_bytes(data)
        return True

    return produce


class TestUpscaleInPlace:
    """原图 (Resource 文件) 与超分成品 (resources-sr) 分开存, 互不覆盖."""

    @pytest.mark.asyncio
    async def test_product_stored_apart_original_untouched(self, resource_store: ResourceStore):
        res = await _seed_small(resource_store, b"small")
        old_hash, old_size = res.content_hash, res.size

        done = await resource_store.upscale_in_place(
            res, {"tool": "realesrgan", "scale": 4, "output_format": "jpg"}, _sr_producer(b"upscaled-much-larger-bytes")
        )

        assert done is UpscaleOutcome.UPSCALED
        updated = await resource_store.get_by_url(res.url)
        assert updated is not None and updated.meta["op"] == "crop"  # 保留原派生信息
        assert (updated.content_hash, updated.size) == (old_hash, old_size)  # 原图记录不变
        assert resource_store.full_path(updated).read_bytes() == b"small"
        product = resource_store.sr_path(updated)
        assert product is not None and product.parent.parent == resource_store.sr_dir
        assert product.read_bytes() == b"upscaled-much-larger-bytes"
        info = updated.meta["sr"]["file"]
        assert info["size"] == len(b"upscaled-much-larger-bytes")
        assert info["sha256"] == ResourceStore._hash_file(product)
        assert updated.meta["sr"]["src_sha256"] == old_hash
        assert resource_store.served(updated) == (product, info["sha256"])  # 对外用成品

    @pytest.mark.asyncio
    async def test_skips_if_already_sr(self, resource_store: ResourceStore):
        res = await _seed_small(resource_store, b"x")
        produce = _sr_producer(b"sr1")
        assert await resource_store.upscale_in_place(res, {"scale": 2}, produce) is UpscaleOutcome.UPSCALED
        assert await resource_store.upscale_in_place(res, {"scale": 4}, produce) is UpscaleOutcome.SKIPPED

    @pytest.mark.asyncio
    async def test_force_redoes_from_original(self, resource_store: ResourceStore):
        res = await _seed_small(resource_store)
        assert (
            await resource_store.upscale_in_place(res, {"scale": 2}, _sr_producer(b"first")) is UpscaleOutcome.UPSCALED
        )
        seen: list[bytes] = []

        async def second(src: Path, out: Path) -> bool:
            seen.append(src.read_bytes())
            out.write_bytes(b"second")
            return True

        assert await resource_store.upscale_in_place(res, {"scale": 3}, second, force=True) is UpscaleOutcome.UPSCALED
        assert seen == [b"original-bytes"]  # 永远从原图出发, 不在成品上叠加
        after = await resource_store.get_by_url(res.url)
        assert after is not None
        product = resource_store.sr_path(after)
        assert product is not None and product.read_bytes() == b"second" and after.meta["sr"]["scale"] == 3

    @pytest.mark.asyncio
    async def test_producer_failure_keeps_original(self, resource_store: ResourceStore):
        res = await _seed_small(resource_store, b"original")

        async def failing_sr(src: Path, out: Path) -> bool:
            return False

        assert await resource_store.upscale_in_place(res, {"scale": 4}, failing_sr) is UpscaleOutcome.FAILED
        updated = await resource_store.get_by_url(res.url)
        assert updated is not None and "sr" not in updated.meta  # 未标记
        assert resource_store.full_path(updated).read_bytes() == b"original"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("damage", "expect_rerun"),
        [
            pytest.param(b"far-longer-than-sr1", True, id="成品被改动"),
            pytest.param(None, True, id="成品丢了"),
            pytest.param(b"sr1", False, id="成品完好"),
        ],
    )
    async def test_marker_follows_product(
        self, resource_store: ResourceStore, damage: bytes | None, expect_rerun: bool
    ):
        """有效成品的判据是登记的那份文件仍在盘上: 缺了或大小不符必须重做, 不能永久跳过."""
        res = await _seed_small(resource_store)
        produce = _sr_producer(b"sr1")
        assert await resource_store.upscale_in_place(res, {"scale": 2}, produce) is UpscaleOutcome.UPSCALED
        marked = await resource_store.get_by_url(res.url)
        assert marked is not None
        product = resource_store.sr_path(marked)
        assert product is not None
        if damage is None:
            product.unlink()
        elif damage != b"sr1":
            product.write_bytes(damage)

        rerun = await resource_store.upscale_in_place(marked, {"scale": 4}, produce)

        assert (rerun is UpscaleOutcome.UPSCALED) is expect_rerun
        final = await resource_store.get_by_url(res.url)
        assert final is not None
        restored = resource_store.sr_path(final)
        assert restored is not None and restored.read_bytes() == b"sr1"
        assert resource_store.full_path(final).read_bytes() == b"original-bytes"

    @pytest.mark.asyncio
    async def test_new_original_invalidates_product(self, resource_store: ResourceStore):
        """原图被换掉 (重新下载): 成品是由旧原图做的, 自动失效."""
        res = await _seed_small(resource_store)
        assert await resource_store.upscale_in_place(res, {"scale": 2}, _sr_producer(b"sr1")) is UpscaleOutcome.UPSCALED
        row = await resource_store.get_by_url(res.url)
        assert row is not None and resource_store.is_upscaled(row)

    @pytest.mark.asyncio
    async def test_orphan_registered_between_scan_and_delete_survives(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ):
        """扫描时未登记、删除前被登记 (正在跑的超分刚提交): 删除前再查一次库, 不删."""
        res = await _seed_small(resource_store)
        sr = resource_store.sr_dir
        (sr / "ab").mkdir(parents=True, exist_ok=True)
        late = sr / "ab" / "late.jpg"
        late.write_bytes(b"x")
        old = time.time() - 3 * 3600
        os.utime(late, (old, old))
        real = resource_store._sr_registered

        async def register_then_check(path: Path) -> bool:
            await resource_store.patch_meta(
                res.url, set_={"sr": {"file": {"path": "ab/late.jpg", "size": 1}, "src_sha256": "x"}}
            )
            return await real(path)

        monkeypatch.setattr(resource_store, "_sr_registered", register_then_check)

        assert await resource_store.purge_orphan_products() == (0, 0)
        assert late.exists()

    @staticmethod
    def _victim_outside_sr(resource_store: ResourceStore) -> tuple[Path, Path]:
        """sr 目录之外放一个超过宽限期的文件, 返回 (victim, sr 目录)."""
        outside = resource_store.data_dir.parent / "outside-sr"
        outside.mkdir(parents=True, exist_ok=True)
        victim = outside / "victim.jpg"
        victim.write_bytes(b"important")
        old = time.time() - 3 * 3600
        os.utime(victim, (old, old))
        sr = resource_store.sr_dir
        sr.mkdir(parents=True, exist_ok=True)
        return victim, sr

    @pytest.mark.asyncio
    @pytest.mark.skipif(sys.platform != "win32", reason="junction 只存在于 Windows")
    async def test_orphan_sweep_does_not_follow_junction(self, resource_store: ResourceStore):
        victim, sr = self._victim_outside_sr(resource_store)
        junction = sr / "jn"
        make_junction(junction, victim.parent)
        assert (junction / "victim.jpg").exists()

        assert await resource_store.purge_orphan_products() == (0, 0)

        assert victim.exists()

    @pytest.mark.asyncio
    @requires_symlink
    async def test_orphan_sweep_does_not_follow_symlink(self, resource_store: ResourceStore):
        victim, sr = self._victim_outside_sr(resource_store)
        link = sr / "jn"
        link.symlink_to(victim.parent, target_is_directory=True)
        assert (link / "victim.jpg").exists()

        assert await resource_store.purge_orphan_products() == (0, 0)

        assert victim.exists()

    @pytest.mark.asyncio
    async def test_sr_path_outside_sr_dir_is_not_trusted(self, resource_store: ResourceStore):
        res = await _seed_small(resource_store)
        escape = resource_store.data_dir / "escape.jpg"
        escape.write_bytes(b"abc")
        row = await resource_store.get_by_url(res.url)
        assert row is not None
        await resource_store.patch_meta(
            res.url,
            set_={"sr": {"file": {"path": "../escape.jpg", "size": 3}, "src_sha256": row.content_hash}},
        )
        row = await resource_store.get_by_url(res.url)
        assert row is not None and resource_store.sr_path(row) is None
        row.content_hash = "different-original"
        assert not resource_store.is_upscaled(row)
        assert resource_store.served(row)[0] == resource_store.full_path(row)

    @pytest.mark.asyncio
    async def test_decision_reads_record_not_caller_copy(self, resource_store: ResourceStore):
        """跳过判据按锁内重读的记录判定: 调用方手上那份副本过期时不得重复超分."""
        res = await _seed_small(resource_store)
        assert res.meta is not None and "sr" not in res.meta  # 副本读在超分之前
        assert (
            await resource_store.upscale_in_place(res, {"scale": 2}, _sr_producer(b"sr-bytes"))
            is UpscaleOutcome.UPSCALED
        )
        ran: list[bytes] = []

        async def second_sr(src: Path, out: Path) -> bool:
            ran.append(src.read_bytes())
            return True

        assert await resource_store.upscale_in_place(res, {"scale": 4}, second_sr) is UpscaleOutcome.SKIPPED
        assert ran == []

    @pytest.mark.asyncio
    async def test_legacy_overwritten_resource_needs_restore(self, resource_store: ResourceStore):
        """早先就地覆盖了原图的旧资源 (标记没有成品路径): 默认跳过, force 报没有原图."""
        res = await _seed_small(resource_store)
        resource_store.full_path(res).write_bytes(b"legacy-upscaled")
        async with AsyncSession(resource_store._engine, expire_on_commit=False) as session:
            row = (await session.exec(select(Resource).where(Resource.url == res.url))).one()
            row.size, row.content_hash = 15, ResourceStore._hash_file(resource_store.full_path(res))
            row.meta = {**row.meta, "sr": {"scale": 2}}
            session.add(row)
            await session.commit()
        legacy = await resource_store.get_by_url(res.url)
        assert legacy is not None and resource_store.is_legacy_upscaled(legacy)

        produce = _sr_producer(b"never")
        assert await resource_store.upscale_in_place(legacy, {"scale": 2}, produce) is UpscaleOutcome.SKIPPED
        assert (
            await resource_store.upscale_in_place(legacy, {"scale": 3}, produce, force=True)
            is UpscaleOutcome.NO_ORIGINAL
        )


class TestGetByUrlHash:
    @pytest.mark.asyncio
    async def test_serve_lookup(self, resource_store: ResourceStore):
        async def producer(dest: Path) -> bool:
            dest.write_bytes(b"img")
            return True

        res = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
        assert res is not None

        h = ResourceStore.url_hash(res.url)
        found = await resource_store.get_by_url_hash(h)
        assert found is not None
        record, path = found
        assert record.url == res.url
        assert path.exists()

    @pytest.mark.asyncio
    async def test_missing_hash_returns_none(self, resource_store: ResourceStore):
        assert await resource_store.get_by_url_hash("deadbeefdeadbeef") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url_hash",
        [
            "",
            "%",
            "*",
            "?",
            "..",
            "ab%",
            "ab_",
            "DEADBEEFDEADBEEF",
            "deadbeefdeadbee",
            "deadbeefdeadbeef0",
            "deadbeefdeadbeeg",
        ],
        ids=[
            "empty",
            "like-wildcard",
            "glob-star",
            "glob-question",
            "parent",
            "shard-like",
            "shard-underscore",
            "uppercase",
            "short",
            "long",
            "non-hex",
        ],
    )
    async def test_malformed_hash_returns_none(self, resource_store: ResourceStore, url_hash: str):
        """形状不符一律当不存在: GLOB 的 `*` / `?` / `[` 与大小写都会让匹配越出该 hash 的分片."""
        assert await resource_store.get_by_url_hash(url_hash) is None

    @pytest.mark.asyncio
    async def test_wildcard_does_not_reach_existing_record(self, resource_store: ResourceStore):
        """库里有可命中的资源时, 通配输入也不能靠前缀把它取出来."""

        async def producer(dest: Path) -> bool:
            dest.write_bytes(b"img")
            return True

        res = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
        assert res is not None
        h = ResourceStore.url_hash(res.url)

        for probe in ("%", "*", f"{h[:2]}%", f"{h[:2]}*", f"{h[:-1]}*"):
            assert await resource_store.get_by_url_hash(probe) is None, probe

        found = await resource_store.get_by_url_hash(h)
        assert found is not None and found[0].url == res.url


class TestInternalUrl:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("/api/resources/0123456789abcdef", "0123456789abcdef"),
            ("/api/resources/0123456789abcdef?width=100", "0123456789abcdef"),
            ("/api/resources/0123456789abcdef/extra", "0123456789abcdef"),
            ("/api/resources/", None),
            ("/api/resource/0123456789abcdef", None),
            ("https://site/img.jpg", None),
            ("", None),
        ],
    )
    def test_parse(self, url: str, expected: str | None):
        assert internal_url_hash(url) == expected

    @pytest.mark.asyncio
    async def test_acquire_resolves_without_request(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ):
        async def producer(dest: Path) -> bool:
            dest.write_bytes(b"derived-bytes")
            return True

        res = await resource_store.acquire_derived("https://s/t.jpg", "crop", "box:0,0,10,10", producer)
        assert res is not None
        client, session = _stub_client(monkeypatch, final_url="https://s/t.jpg")
        internal = f"{RESOURCE_URL_PREFIX}/{ResourceStore.url_hash(res.url)}"

        path = await resource_store.acquire(internal, client)

        assert path == resource_store.full_path(res)
        assert session.methods == []  # 内部 URL 不发请求
        assert await resource_store.get_by_url(internal) is None  # 也不写记录

    @pytest.mark.asyncio
    async def test_acquire_internal_missing_returns_none(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ):
        client, session = _stub_client(monkeypatch, final_url="https://s/t.jpg")
        assert await resource_store.acquire(f"{RESOURCE_URL_PREFIX}/deadbeefdeadbeef", client) is None
        assert session.methods == []


class TestResolveSource:
    @pytest.mark.asyncio
    async def test_internal_returns_locator_and_path(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ):
        async def producer(dest: Path) -> bool:
            dest.write_bytes(b"x")
            return True

        res = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
        assert res is not None
        client, session = _stub_client(monkeypatch, final_url="https://s/t.jpg")
        internal = f"{RESOURCE_URL_PREFIX}/{ResourceStore.url_hash(res.url)}"

        src = await resource_store.resolve_source(internal, client)

        assert src is not None
        assert src.locator == res.url  # 底层 locator, 而非内部 URL
        assert src.path == resource_store.full_path(res)
        assert session.methods == []

    @pytest.mark.asyncio
    async def test_external_downloads(self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch):
        client, session = _stub_client(monkeypatch, final_url=_REQUEST, content=b"jpeg-bytes")

        src = await resource_store.resolve_source(_REQUEST, client)

        assert src is not None
        assert src.locator == _REQUEST
        assert src.path.read_bytes() == b"jpeg-bytes"
        assert session.methods == ["GET"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("url", ["data:image/png;base64,AAAA", "ftp://host/img.jpg", "img.jpg", ""])
    async def test_rejects_other_schemes_without_request(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, url: str
    ):
        client, session = _stub_client(monkeypatch, final_url="https://s/t.jpg")
        assert await resource_store.resolve_source(url, client) is None
        assert session.methods == []


class _StubResponse:
    headers: ClassVar[Headers] = Headers()
    history: ClassVar[list[object]] = []
    http_version = 0

    def __init__(self, *, url: str, content: bytes = b"", status: int = 200) -> None:
        self.url = url
        self.content = content
        self.status_code = status
        self.quit_now = None

    async def aiter_content(self) -> AsyncIterator[bytes]:
        if self.content:
            yield self.content

    async def aclose(self) -> None:
        return


class _StubSession:
    """替换 ``WebClient._session``: 按方法返回预设应答, 记录出站方法."""

    def __init__(self, *, final_url: str, content: bytes = b"", statuses: dict[str, int] | None = None) -> None:
        self.methods: list[str] = []
        self._final_url = final_url
        self._content = content
        self._statuses = statuses or {}

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        self.methods.append(method)
        return _StubResponse(url=self._final_url, content=self._content, status=self._statuses.get(method, 200))


def _stub_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    final_url: str,
    content: bytes = b"",
    statuses: dict[str, int] | None = None,
) -> tuple[WebClient, _StubSession]:
    client = WebClient(limiters=RateLimiters(default_rate=100))
    session = _StubSession(final_url=final_url, content=content, statuses=statuses)
    stub_web_session(monkeypatch, client, session)
    return client, session


@pytest.mark.asyncio
async def test_acquire_forwards_egress_policy(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """策略与上限必须原样到下载通道: 漏传等于端点上的限制静默失效."""
    policy = EgressPolicy()
    client = AsyncMock()
    client.download = AsyncMock(return_value=False)
    monkeypatch.setattr(resource_store, "_compute_path", lambda url: tmp_path / "a.jpg")

    assert await resource_store.acquire(_REQUEST, client, egress=policy, max_bytes=1024) is None

    kwargs = client.download.await_args.kwargs
    assert kwargs["egress"] is policy
    assert kwargs["max_bytes"] == 1024


@pytest.mark.asyncio
async def test_acquire_records_content_type(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """入库按内容写 MIME: 无后缀 URL 的图片不再记成通用二进制."""
    url = "https://img.example.com/actor/12345"
    client = AsyncMock()

    async def download(_url: str, dest: Path, **_kwargs: object) -> bool:
        dest.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
        return True

    client.download = AsyncMock(side_effect=download)
    monkeypatch.setattr(resource_store, "_compute_path", lambda url: tmp_path / "resources" / "resource.bin")

    assert await resource_store.acquire(url, client) is not None
    record = await resource_store.get_by_url(url)
    assert record is not None
    assert record.mime_type == "image/png"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "image_only", "stored"),
    [
        (b"<html>challenge</html>", True, False),
        (b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00", True, False),  # 能识别, 但不是图片
        (b"", True, False),
        (b"\x89PNG\r\n\x1a\n" + b"\x00" * 8, True, True),
        (b"<html>challenge</html>", False, True),  # 缺省不限制内容类型 (刮削下载)
    ],
)
async def test_acquire_image_only(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, content: bytes, image_only: bool, stored: bool
):
    """``image_only`` 下非图片内容不写入记录、不保留文件; 缺省时照常写入."""
    client, _ = _stub_client(monkeypatch, final_url=_REQUEST, content=content)
    dest = resource_store._compute_path(_REQUEST)

    path = await resource_store.acquire(_REQUEST, client, image_only=image_only)

    assert (path is not None) is stored
    assert (await resource_store.get_by_url(_REQUEST) is not None) is stored
    assert dest.exists() is stored
    assert _siblings(dest) == []


@pytest.mark.asyncio
async def test_derived_mime_follows_content(resource_store: ResourceStore):
    """派生资源同样按内容写类型; 盘上字节被换掉后重跑并覆盖记录."""
    url = "https://s/derived.jpg"

    async def png(dest: Path) -> bool:
        dest.write_bytes(b"\x89PNG\r\n\x1a\n")
        return True

    first = await resource_store.acquire_derived(url, "crop", "0.7", png)
    assert first is not None
    assert first.mime_type == "image/png"

    # 盘上字节不再是记录所指的那份, 下一次调用必须重跑 producer.
    resource_store.full_path(first).write_bytes(b"stale")

    async def jpeg(dest: Path) -> bool:
        dest.write_bytes(b"\xff\xd8\xff\xe0")
        return True

    second = await resource_store.acquire_derived(url, "crop", "0.7", jpeg)
    assert second is not None
    saved = await resource_store.get_by_url(first.url)
    assert saved is not None
    assert saved.mime_type == "image/jpeg"


_REQUEST = "https://pics.dmm.co.jp/digital/video/mide00030/mide00030pl.jpg"
_PLACEHOLDER = "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"


class TestPlaceholderRedirect:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (_PLACEHOLDER, True),
            ("https://imgsrc.dmm.com/pics/mono/movie/n/now_printing/now_printing.jpg?h=800&w=800", True),
            ("https://cdn.up-timely.com/noimage.png", True),
            (_REQUEST, False),
            # 只匹配路径, 查询串里的同名字样不算
            ("https://pics.dmm.com/redirect?to=/now_printing/now_printing.jpg", False),
        ],
    )
    def test_detects_placeholder_path(self, url: str, expected: bool):
        assert _is_placeholder_url(url) is expected

    @pytest.mark.asyncio
    async def test_acquire_rejects_placeholder_redirect(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ):
        client, session = _stub_client(monkeypatch, final_url=_PLACEHOLDER, content=b"placeholder-bytes")

        assert await resource_store.acquire(_REQUEST, client) is None
        assert session.methods == ["GET"]  # 终址在这次 GET 的应答头里判定, 不读正文, 不另发 HEAD
        assert await resource_store.get_by_url(_REQUEST) is None

    @pytest.mark.asyncio
    async def test_acquire_records_downloaded_size(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ):
        """普通重定向仍下载; 记录写回的 size 就是盘上这份字节的字节数."""
        client, session = _stub_client(monkeypatch, final_url=_REQUEST, content=b"jpeg-bytes")

        path = await resource_store.acquire(_REQUEST, client)

        assert path is not None and path.read_bytes() == b"jpeg-bytes"
        assert session.methods == ["GET"]
        record = await resource_store.get_by_url(_REQUEST)
        assert record is not None
        assert record.size == resource_store.full_path(record).stat().st_size


class TestUnscaledSize:
    """判裁切取的尺寸: 盘上那份是超分后的字节, 按记录的倍率除回超分前."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("meta", "image", "expect"),
        [
            ({"sr": {"scale": 2}}, (200, 120), (100, 60)),  # 正常整除
            ({"sr": {"scale": 4}}, (1252, 1908), (313, 477)),  # 奇数尺寸也精确除回
            ({"sr": {"model": None, "scale": 2}}, (200, 120), (100, 60)),  # 旧格式 model:null 仍有 scale
            ({"sr": {"scale": 0}}, (200, 120), (200, 120)),  # 倍率非正: 退回盘上
            ({"sr": {"scale": -2}}, (200, 120), (200, 120)),  # 负倍率同样退回
            ({"sr": {"tool": "waifu2x"}}, (200, 120), (200, 120)),  # 缺倍率: 退回盘上
            ({"sr": "garbage"}, (200, 120), (200, 120)),  # 存量脏值: sr 非 dict, 按未记处理
            ({}, (200, 120), (200, 120)),  # 从未超分
            ({"sr": {"scale": 500}}, (200, 120), (200, 120)),  # 除回得 0: 数据脏, 退回盘上
        ],
    )
    async def test_divides_by_scale_then_falls_back_to_disk(
        self,
        tmp_path: Path,
        meta: dict[str, Any],
        image: tuple[int, int],
        expect: tuple[int, int],
    ) -> None:
        src = tmp_path / "resources" / "img.jpg"
        src.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", image, "blue").save(src)
        record = Resource(url="https://s/i.jpg", file_path="img.jpg", meta=meta)

        assert unscaled_size(record, src) == expect

    @pytest.mark.asyncio
    async def test_corrupt_file_has_no_size(self, tmp_path: Path) -> None:
        """读不出尺寸 (破损图) 时返回 None, 由调用方按无判据处理, 不退回假尺寸."""
        src = tmp_path / "resources" / "img.jpg"
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"not-an-image")
        record = Resource(url="https://s/i.jpg", file_path="img.jpg", meta={"sr": {"scale": 2}})

        assert unscaled_size(record, src) is None


class TestExtrafanartConcurrency:
    @pytest.mark.asyncio
    async def test_bounds_inflight_downloads(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = AsyncMock()
        inflight = 0
        peak = 0

        async def download(url: str, dest: Path, **_kwargs: object) -> bool:
            nonlocal inflight, peak
            inflight += 1
            peak = max(peak, inflight)
            await asyncio.sleep(0.05)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"jpeg-bytes")
            inflight -= 1
            return True

        client.download = AsyncMock(side_effect=download)
        urls = [f"https://img.example.com/still/{i}.jpg" for i in range(EXTRAFANART_CONCURRENCY * 3)]

        paths = await resource_store.acquire_extrafanart({"dmm": urls}, ["dmm"], client)

        assert len(paths) == len(urls)
        assert peak <= EXTRAFANART_CONCURRENCY
        assert peak > 1  # 上限是限流不是串行: 改成 1 时上一行仍绿, 这一行才钉得住

    @pytest.mark.asyncio
    async def test_failed_site_falls_through_to_next(self, resource_store: ResourceStore) -> None:
        """本站全失败才换下一个站点; 并发上限不改变站点顺序与「有结果即停」."""
        client = AsyncMock()

        async def download(url: str, dest: Path, **_kwargs: object) -> bool:
            if "bad" in url:
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"jpeg-bytes")
            return True

        client.download = AsyncMock(side_effect=download)
        urls_by_site = {
            "dmm": ["https://img.example.com/bad/1.jpg"],
            "javdb": ["https://img.example.com/ok/2.jpg", "https://img.example.com/ok/3.jpg"],
        }

        paths = await resource_store.acquire_extrafanart(urls_by_site, ["dmm", "javdb"], client)

        assert len(paths) == 2


def _siblings(dest: Path) -> list[Path]:
    """dest 所在目录里除 dest 之外的文件; 用于断言下载的临时文件已清理."""
    if not dest.parent.exists():
        return []
    return sorted(p for p in dest.parent.iterdir() if p != dest)


class TestAcquireFailure:
    """获取失败既可能是站点拦下指纹, 也可能是上游没有该图; 两种失败都不写资源记录, 也不留残缺文件."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [403, 404, 500])
    async def test_failed_download_keeps_no_trace(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, status: int
    ):
        client, session = _stub_client(monkeypatch, final_url=_REQUEST, statuses={"GET": status})
        dest = resource_store._compute_path(_REQUEST)

        assert await resource_store.acquire(_REQUEST, client) is None

        assert not dest.exists()
        assert _siblings(dest) == []  # 下载用的临时文件也已清理
        assert await resource_store.get_by_url(_REQUEST) is None
        # 403/406 另换指纹重发 (见 net/http.py 的轮换): 1 次原请求 + 3 次轮换; 其余状态只发一次
        assert session.methods == ["GET"] * (4 if status == 403 else 1)

    @pytest.mark.asyncio
    async def test_partial_download_is_removed(self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch):
        """分块下载先按 Content-Length 建文件, 失败会留下只写入一部分的文件: 残片必须落在临时文件上并被清理."""
        client, _ = _stub_client(monkeypatch, final_url=_REQUEST)
        dest = resource_store._compute_path(_REQUEST)
        written: list[Path] = []

        async def partial_download(url: str, target: Path, **kwargs: Any) -> bool:
            written.append(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"half")  # 只写入一部分
            return False

        monkeypatch.setattr(client, "download", partial_download)

        assert await resource_store.acquire(_REQUEST, client) is None

        assert written and written[0] != dest  # 不就地写 dest
        assert written[0].parent == dest.parent  # 同目录, 改名才是原子的
        assert written[0].suffix == dest.suffix  # 保留扩展名: download 的实现可能按扩展名推断格式
        assert not written[0].exists()  # 残片已清理
        assert not dest.exists()
        assert _siblings(dest) == []

    @pytest.mark.asyncio
    async def test_failure_keeps_existing_file(self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch):
        """dest 可能已被同一 URL 的另一个调用写好, 失败方不得删掉它."""
        dest = resource_store._compute_path(_REQUEST)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"complete-bytes")
        client, _ = _stub_client(monkeypatch, final_url=_REQUEST, statuses={"GET": 403})

        assert await resource_store.acquire(_REQUEST, client) is None

        assert dest.read_bytes() == b"complete-bytes"


class TestAcquireConcurrency:
    @pytest.mark.asyncio
    async def test_failed_call_leaves_successful_call_intact(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ):
        """并发获取同一 URL: 失败方既不留残缺文件, 也不动成功方写好的文件与记录.

        同一 URL 的写入按 locator 串行, 因此两次调用只有先后两种次序, 都要求失败方无痕.
        """
        released = asyncio.Event()

        class GatedSession(_StubSession):
            """成功方的 GET 停在闸门上, 让失败方先走完. 停住时缓存里还没有这条记录."""

            async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
                if method == "GET":
                    await released.wait()
                return await super().request(method, url, **kwargs)

        ok_client = WebClient(limiters=RateLimiters(default_rate=100))
        stub_web_session(monkeypatch, ok_client, GatedSession(final_url=_REQUEST, content=b"jpeg-bytes"))
        fail_client, _ = _stub_client(monkeypatch, final_url=_REQUEST, statuses={"GET": 403})

        failing = asyncio.create_task(resource_store.acquire(_REQUEST, fail_client))
        succeeding = asyncio.create_task(resource_store.acquire(_REQUEST, ok_client))
        try:
            released.set()
            path = await succeeding
            assert path is not None and path.read_bytes() == b"jpeg-bytes"
            assert await failing is None  # 成功方写完后, 失败方直接拿到该文件
            record = await resource_store.get_by_url(_REQUEST)
            assert record is not None and resource_store.full_path(record) == path
            assert record.content_hash == ResourceStore._hash_file(path)
        finally:
            released.set()
            await asyncio.gather(failing, succeeding, return_exceptions=True)
            await resource_store.invalidate(_REQUEST)

    @pytest.mark.asyncio
    async def test_second_caller_rechecks_cache_after_first(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ):
        """两方同时越过缓存判据: 先进入者落盘落库后, 后来者必须重判并命中, 不得再下一次."""
        released = asyncio.Event()
        started = asyncio.Event()
        downloads: list[str] = []

        class GatedSession(_StubSession):
            async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
                if method == "GET":
                    downloads.append(url)
                    started.set()
                    await released.wait()
                return await super().request(method, url, **kwargs)

        client = WebClient(limiters=RateLimiters(default_rate=100))
        stub_web_session(monkeypatch, client, GatedSession(final_url=_REQUEST, content=b"jpeg-bytes"))

        first = asyncio.create_task(resource_store.acquire(_REQUEST, client))
        second = asyncio.create_task(resource_store.acquire(_REQUEST, client))
        try:
            # 先进入者已判过缓存并开始下载, 后来者此刻也判过缓存: 记录还没写.
            await started.wait()
            released.set()
            first_path = await first
            second_path = await second
            assert first_path is not None and first_path.read_bytes() == b"jpeg-bytes"
            assert second_path == first_path
            assert len(downloads) == 1
        finally:
            released.set()
            await asyncio.gather(first, second, return_exceptions=True)


class TestInvalidateRemovesProducts:
    @pytest.mark.asyncio
    async def test_product_removed_even_when_no_longer_valid(self, resource_store: ResourceStore):
        """原图被换掉后成品已失效 (src_sha256 对不上), 删资源时仍要把它删掉, 不留在 resources-sr 里."""
        res = await _seed_small(resource_store)
        assert await resource_store.upscale_in_place(res, {"scale": 2}, _sr_producer(b"sr")) is UpscaleOutcome.UPSCALED
        row = await resource_store.get_by_url(res.url)
        assert row is not None
        product = resource_store.sr_path(row)
        assert product is not None
        await resource_store.patch_meta(res.url, set_={"sr": {**row.meta["sr"], "src_sha256": "stale"}})
        assert resource_store.sr_path(await resource_store.get_by_url(res.url)) is None  # type: ignore[arg-type]

        freed = await resource_store.invalidate(res.url)

        assert not product.exists() and not resource_store.full_path(row).exists()
        assert freed > 0 and await resource_store.get_by_url(res.url) is None

    @pytest.mark.asyncio
    async def test_original_undeletable_keeps_record(self, resource_store: ResourceStore, monkeypatch):
        res = await _seed_small(resource_store)
        assert await resource_store.upscale_in_place(res, {"scale": 2}, _sr_producer(b"sr")) is UpscaleOutcome.UPSCALED
        original = resource_store.full_path(res)
        real_unlink = Path.unlink

        def locked(self: Path, *a: Any, **k: Any) -> None:
            if self == original:
                raise PermissionError("locked")
            real_unlink(self, *a, **k)

        monkeypatch.setattr(Path, "unlink", locked)
        with pytest.raises(PermissionError):
            await resource_store.invalidate(res.url)

        assert await resource_store.get_by_url(res.url) is not None  # 记录保留, 下次还能清

    @pytest.mark.asyncio
    async def test_orphan_products_swept_but_fresh_tmp_kept(self, resource_store: ResourceStore):
        res = await _seed_small(resource_store)
        assert await resource_store.upscale_in_place(res, {"scale": 2}, _sr_producer(b"sr")) is UpscaleOutcome.UPSCALED
        sr = resource_store.sr_dir
        (sr / "ab").mkdir(parents=True, exist_ok=True)
        orphan = sr / "ab" / "orphan.jpg"
        orphan.write_bytes(b"x")
        old = time.time() - 3 * 3600
        os.utime(orphan, (old, old))
        tmp = sr / "ab" / "x.1.sr_tmp.jpg"
        tmp.write_bytes(b"y")  # 可能属于正在跑的超分
        fresh = sr / "ab" / "fresh.jpg"  # 刚写出、还没登记的成品 (不论文件名) 也不能删
        fresh.write_bytes(b"z")

        removed, freed = await resource_store.purge_orphan_products()

        assert (removed, freed) == (1, 1) and not orphan.exists() and tmp.exists() and fresh.exists()
        row = await resource_store.get_by_url(res.url)
        assert row is not None and resource_store.is_upscaled(row)


@pytest.mark.asyncio
async def test_small_image_is_not_downloaded_twice_in_one_task(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
):
    """(Q593) 按大小判成疑似占位的图: 同一任务里再要同一张不再发请求; 下一个任务照常下."""
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buffer, "JPEG")
    client, _ = _stub_client(monkeypatch, final_url=_REQUEST, content=buffer.getvalue())
    download = AsyncMock(side_effect=client.download)
    monkeypatch.setattr(client, "download", download)
    policy = SizePolicy(min_bytes={"cover": 100_000})
    monkeypatch.setattr("amane.media.resource_store.size_calibrated", lambda *_: True)

    async def get() -> Path | None:
        return await resource_store.acquire(_REQUEST, client, kind="cover", size_policy=policy)

    track_local_failures()
    assert await get() is None
    assert await get() is None
    assert download.await_count == 1

    track_local_failures()
    assert await get() is None
    assert download.await_count == 2


@pytest.mark.asyncio
async def test_small_image_is_judged_from_memory_without_a_policy(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
):
    """(Q593) 同一任务里先带大小判据、再不带判据要同一张: 只发一次整图请求, 两次都不采用; 下限调低的照常下."""
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buffer, "JPEG")
    client, _ = _stub_client(monkeypatch, final_url=_REQUEST, content=buffer.getvalue())
    download = AsyncMock(side_effect=client.download)
    monkeypatch.setattr(client, "download", download)
    monkeypatch.setattr("amane.media.resource_store.size_calibrated", lambda *_: True)

    async def get(policy: SizePolicy | None) -> Path | None:
        return await resource_store.acquire(_REQUEST, client, kind="cover", size_policy=policy)

    track_local_failures()
    assert await get(SizePolicy(min_bytes={"cover": 100_000})) is None
    assert await get(None) is None
    assert download.await_count == 1
    problem = resource_store.problem(_REQUEST)
    assert problem is not None and problem.cause == "rejected"

    assert await get(SizePolicy(min_bytes={"cover": 1})) is not None
    assert download.await_count == 2


def _tiny_jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buffer, "JPEG")
    return buffer.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("recheck", ["retry_scope", "recheck_now", "default"])
@pytest.mark.parametrize("verdict", ["small", "placeholder", "not_image", "gone"])
async def test_verdict_from_this_task_survives_forced_refresh(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, verdict: str, recheck: str
):
    """(Q593) 强制刷新只让持久记录作废: 本任务里刚判过不采用的网址不再发整图请求; 下一个任务照常下."""
    final_url = _PLACEHOLDER if verdict == "placeholder" else _REQUEST
    content = b"plain text" if verdict == "not_image" else _tiny_jpeg()
    statuses = {"GET": 404} if verdict == "gone" else None
    client, session = _stub_client(monkeypatch, final_url=final_url, content=content, statuses=statuses)
    monkeypatch.setattr("amane.media.resource_store.size_calibrated", lambda *_: True)
    policy = SizePolicy(min_bytes={"cover": 100_000 if verdict == "small" else 1})

    async def get() -> tuple[list[str], str | None]:
        out: list[str] = []
        with retry_scope(recheck == "retry_scope"):
            path = await resource_store.acquire(
                _REQUEST,
                client,
                kind="cover",
                image_only=True,
                size_policy=policy,
                recheck_hours=0 if recheck == "recheck_now" else None,
                verdict_out=out,
            )
        assert path is None
        problem = resource_store.problem(_REQUEST)
        return out, problem.cause if problem is not None else None

    track_local_failures()
    first = await get()
    sent = session.methods.count("GET")
    assert sent >= 1
    assert await get() == first
    assert session.methods.count("GET") == sent
    if verdict in ("small", "placeholder"):
        assert sent == 1

    track_local_failures()
    with retry_scope():
        await resource_store.acquire(
            _REQUEST, client, kind="cover", image_only=True, size_policy=policy, recheck_hours=0
        )
    assert session.methods.count("GET") > sent


@pytest.mark.asyncio
async def test_failed_download_is_tried_again_in_a_forced_refresh(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
):
    """(Q593) 下载失败不是判出来的结论: 强制刷新时同一任务里再要照常发请求."""
    client, session = _stub_client(monkeypatch, final_url=_REQUEST, statuses={"GET": 500})
    track_local_failures()
    with retry_scope():
        assert await resource_store.acquire(_REQUEST, client, kind="cover") is None
        sent = session.methods.count("GET")
        assert await resource_store.acquire(_REQUEST, client, kind="cover") is None
    assert session.methods.count("GET") > sent
