"""剧照长边不足 400 像素的小图不采用 (F). 假网络, 不发真请求."""

import os
from io import BytesIO
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image

from amane.media import ResourceStore
from amane.media.placeholders import FANART_MIN_LONG_SIDE, SizePolicy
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


class TestSmallStills:
    URL = "https://img.example.test/samples/ab/abcd_l_0.jpg"  # 不用 javdb 图床: 它的图另过水印检查

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("size", "adopted"), [((147, 200), False), ((399, 300), False), ((400, 225), True), ((534, 800), True)]
    )
    async def test_long_side_floor(self, resource_store: ResourceStore, size: tuple[int, int], adopted: bool) -> None:
        # 随机噪点 PNG 的字节数远大于「疑似占位」的大小下限, 所以拒绝只可能出自像素判据
        fake = FakeWeb({self.URL: noise_png(*size)})

        paths = await resource_store.acquire_extrafanart(
            {"javdb": [self.URL]}, ["javdb"], web_of(fake), size_policy=SizePolicy()
        )

        assert bool(paths) is adopted
        assert (await resource_store.get_by_url(self.URL) is not None) is adopted

    @pytest.mark.asyncio
    async def test_small_image_falls_through_to_next_site(self, resource_store: ResourceStore) -> None:
        small, big = self.URL, "https://img.example.com/ok/1.jpg"
        fake = FakeWeb({small: noise_png(147, 200), big: noise_png(800, 450)})

        paths = await resource_store.acquire_extrafanart(
            {"javdb": [small], "other": [big]}, ["javdb", "other"], web_of(fake), size_policy=SizePolicy()
        )

        assert len(paths) == 1
        assert await resource_store.get_by_url(small) is None

    @pytest.mark.asyncio
    async def test_floor_is_configurable_and_off_at_zero(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb({self.URL: noise_png(147, 200)})
        policy = SizePolicy(fanart_min_long_side=0)

        paths = await resource_store.acquire_extrafanart(
            {"javdb": [self.URL]}, ["javdb"], web_of(fake), size_policy=policy
        )

        assert len(paths) == 1
        assert FANART_MIN_LONG_SIDE == 400

    @pytest.mark.asyncio
    async def test_dmm_small_samples_are_not_judged(self, resource_store: ResourceStore) -> None:
        """DMM 的 ``xxx-N.jpg`` 小样图 (类别 ``other``) 本来就小, 不按长边判."""
        sample = f"{DMM}-1.jpg"
        fake = FakeWeb({sample: noise_png(120, 90)})

        paths = await resource_store.acquire_extrafanart(
            {"dmm": [sample]}, ["dmm"], web_of(fake), size_policy=SizePolicy()
        )

        assert len(paths) == 1

    @pytest.mark.asyncio
    async def test_no_policy_no_judgement(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb({self.URL: noise_png(147, 200)})

        paths = await resource_store.acquire_extrafanart({"javdb": [self.URL]}, ["javdb"], web_of(fake))

        assert len(paths) == 1
