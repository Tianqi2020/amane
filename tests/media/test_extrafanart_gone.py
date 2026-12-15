"""剧照下载: 一个站最前面 2 张都已下架就整站提前停 (E). 假网络, 不发真请求."""

import os
from io import BytesIO
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image

from amane.media import ResourceStore
from amane.media.placeholders import SizePolicy
from amane.net.http import WebClient

PLACEHOLDER = "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
DMM = "https://pics.dmm.co.jp/digital/video/abc00123/abc00123"


def noise_png(width: int, height: int) -> bytes:
    buf = BytesIO()
    Image.frombytes("L", (width, height), os.urandom(width * height)).save(buf, "PNG")
    return buf.getvalue()


class FakeWeb:
    """按网址决定应答: ``plan[url]`` 为 ``"redirect"`` (302 到占位图) / ``"404"`` / ``"timeout"`` / ``"500"`` / 图片字节."""

    def __init__(self, plan: dict[str, Any], default: Any = "redirect") -> None:
        self.plan = plan
        self.default = default
        self.requested: list[str] = []

    async def head_info(self, url: str, **_kw: object) -> None:
        return None

    async def download(
        self, url: str, dest: Path, *, status_out: list[int] | None = None, reject_final_url: Any = None, **_kw: object
    ) -> bool:
        self.requested.append(url)
        what = self.plan.get(url, self.default)
        if what == "redirect":
            assert reject_final_url is not None and reject_final_url(PLACEHOLDER)
            return False
        if what in {"404", "500"}:
            if status_out is not None:
                status_out.append(int(what))
            return False
        if what == "timeout":
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(what)
        return True


def web_of(fake: FakeWeb) -> WebClient:
    return cast("WebClient", fake)


def stills(n: int) -> list[str]:
    return [f"{DMM}jp-{i}.jpg" for i in range(1, n + 1)]


class TestGoneSiteStopsEarly:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("gone", ["redirect", "404"])
    async def test_first_two_gone_skips_rest_and_moves_to_next_site(
        self, resource_store: ResourceStore, gone: str
    ) -> None:
        good = noise_png(800, 450)
        other = ["https://img.example.com/ok/1.jpg", "https://img.example.com/ok/2.jpg"]
        fake = FakeWeb(dict.fromkeys(other, good), default=gone)

        paths = await resource_store.acquire_extrafanart(
            {"dmm": stills(10), "javdb": other}, ["dmm", "javdb"], web_of(fake), size_policy=SizePolicy()
        )

        assert len(paths) == 2
        assert sorted(u for u in fake.requested if u.startswith(DMM)) == stills(2)  # 其余 8 张没有请求

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["timeout", "500"])
    async def test_timeouts_and_5xx_do_not_stop_early(self, resource_store: ResourceStore, failure: str) -> None:
        fake = FakeWeb({}, default=failure)

        paths = await resource_store.acquire_extrafanart(
            {"dmm": stills(6)}, ["dmm"], web_of(fake), size_policy=SizePolicy()
        )

        assert paths == []
        assert sorted(fake.requested) == sorted(stills(6))  # 全部请求过

    @pytest.mark.asyncio
    async def test_one_gone_one_ok_keeps_going(self, resource_store: ResourceStore) -> None:
        urls = stills(5)
        fake = FakeWeb({urls[1]: noise_png(800, 450)}, default="redirect")

        paths = await resource_store.acquire_extrafanart({"dmm": urls}, ["dmm"], web_of(fake), size_policy=SizePolicy())

        assert len(paths) == 1
        assert sorted(fake.requested) == sorted(urls)

    @pytest.mark.asyncio
    async def test_gone_one_timeout_one_does_not_stop(self, resource_store: ResourceStore) -> None:
        urls = stills(4)
        fake = FakeWeb({urls[0]: "redirect", urls[1]: "timeout"}, default="redirect")

        await resource_store.acquire_extrafanart({"dmm": urls}, ["dmm"], web_of(fake), size_policy=SizePolicy())

        assert sorted(fake.requested) == sorted(urls)

    @pytest.mark.asyncio
    async def test_other_kind_is_still_tried(self, resource_store: ResourceStore) -> None:
        """jp-1 / jp-2 已下架时, 同站的小样图 (``xxx-N.jpg``, 另一类) 仍照常尝试."""
        sample = f"{DMM}-1.jpg"
        fake = FakeWeb({sample: noise_png(120, 90)}, default="redirect")
        urls = [*stills(5), sample]

        paths = await resource_store.acquire_extrafanart({"dmm": urls}, ["dmm"], web_of(fake), size_policy=SizePolicy())

        assert len(paths) == 1
        assert sample in fake.requested
        assert sorted(u for u in fake.requested if u != sample) == stills(2)
