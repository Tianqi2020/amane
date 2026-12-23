"""(fork) 平时用别处那一份 (用户自己安装的, 或别的模块下载的), 更新后改用本程序下载的新版. 原来那一份不改动, 供退回."""

from __future__ import annotations

from .programs import Asset, GithubProgram

WAIFU2X_BUILTIN = "20250915"
"""``sr/tool.py`` 里下载地址对应的版本."""

WAIFU2X = GithubProgram(
    name="waifu2x",
    repo="nihui/waifu2x-ncnn-vulkan",
    version="",
    tag="{version}",
    binary="waifu2x-ncnn-vulkan",
    # Linux 用的是修正后的自建包, 不跟随官方的新版.
    assets={
        ("win32", "x86_64"): Asset("waifu2x-ncnn-vulkan-{version}-windows.zip", whole=True),
        ("darwin", "x86_64"): Asset("waifu2x-ncnn-vulkan-{version}-macos.zip", whole=True),
        ("darwin", "aarch64"): Asset("waifu2x-ncnn-vulkan-{version}-macos.zip", whole=True),
    },
)

OLLAMA = GithubProgram(
    name="ollama",
    repo="ollama/ollama",
    version="",
    # 只有 Windows 有解压就能用的包; 别的系统由用户的安装方式更新.
    assets={
        ("win32", "x86_64"): Asset("ollama-windows-amd64.zip", whole=True),
        ("win32", "aarch64"): Asset("ollama-windows-arm64.zip", whole=True),
    },
)
