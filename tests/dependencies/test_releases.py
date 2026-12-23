"""从官方网站的回答里取最新版."""

from __future__ import annotations

import json

import pytest

from amane.dependencies.base import DependencyError, Latest
from amane.dependencies.releases import github_latest, npm_latest, winrar_latest
from tests.dependencies.fakes import Site

SHA = "A" * 64


def release(tag: str, *, digest: str | None = f"sha256:{SHA}", **extra: object) -> dict[str, object]:
    version = tag.removeprefix("v")
    asset = {"name": f"tool-{version}.zip", "browser_download_url": f"https://dl.example/{version}", "digest": digest}
    return {"tag_name": tag, "html_url": f"https://notes.example/{tag}", "assets": [asset], **extra}


@pytest.mark.parametrize(
    ("releases", "found"),
    [
        pytest.param(
            [release("v1.9.0"), release("v1.10.0")],
            Latest("1.10.0", "https://notes.example/v1.10.0", "https://dl.example/1.10.0", SHA.lower()),
            id="按版本号取最大, 不按先后",
        ),
        pytest.param(
            [release("v3.0.0", prerelease=True), release("v2.0.0", draft=True), release("nightly"), release("1.0")],
            Latest("1.0", "https://notes.example/1.0", "https://dl.example/1.0", SHA.lower()),
            id="跳过测试版、草稿和不是版本号的",
        ),
        pytest.param(
            [release("v2.0.0", digest=None)], Latest("2.0.0", "https://notes.example/v2.0.0"), id="没有校验值只提醒"
        ),
        pytest.param(
            [release("v2.0.0", digest="md5:00")],
            Latest("2.0.0", "https://notes.example/v2.0.0"),
            id="别的校验算法只提醒",
        ),
        pytest.param(
            [release("v2.0.0", assets=[])], Latest("2.0.0", "https://notes.example/v2.0.0"), id="没有这台机器的安装包"
        ),
    ],
)
@pytest.mark.asyncio
async def test_github(releases: list[dict[str, object]], found: Latest) -> None:
    site = Site(pages={"/repos/maker/tool/releases": json.dumps(releases)})
    assert await github_latest(site, "maker/tool", "tool-{version}.zip") == found


@pytest.mark.parametrize(
    ("page", "says"),
    [
        ("[]", "没有正式版"),
        (json.dumps([release("2026-10-12-git-615b07170e")]), "没有正式版"),
        ("<html>", "认不出"),
        ('{"message": "x"}', "认不出"),
    ],
)
@pytest.mark.asyncio
async def test_github_without_a_usable_answer(page: str, says: str) -> None:
    with pytest.raises(DependencyError, match=says):
        await github_latest(Site(pages={"releases": page}), "maker/tool")


@pytest.mark.asyncio
async def test_github_looks_past_a_page_of_nightly_builds() -> None:
    pages = {"&page=1": json.dumps([release("2026-10-12-git-615b07170e")]), "&page=2": json.dumps([release("9.1")])}
    assert (await github_latest(Site(pages=pages), "maker/tool")).version == "9.1"


@pytest.mark.asyncio
async def test_npm_and_winrar() -> None:
    site = Site(
        pages={
            "registry.npmjs.org/@maker/cli/latest": '{"name": "@maker/cli", "version": "2.1.5"}',
            "rarlab.com": '<a href="/rar/winrar-x64-730sc.exe">中文</a> <a href="/rar/winrar-x64-730.exe">English</a>',
        }
    )
    assert (await npm_latest(site, "@maker/cli")).version == "2.1.5"
    assert await winrar_latest(site) == Latest("7.30", "https://www.rarlab.com/download.htm")
    for broken in (npm_latest(Site(pages={"npmjs": "{}"}), "x"), winrar_latest(Site(pages={"rarlab": "<html>"}))):
        with pytest.raises(DependencyError, match="认不出"):
            await broken
