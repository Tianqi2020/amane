"""(fork) 分类改动记录里写明是界面还是直接调接口."""

from fastapi import Request


def request_actor(request: Request) -> str:
    """浏览器发出的请求带 ``Origin`` / ``Sec-Fetch-*`` 头, 脚本直接调接口不带."""
    return "ui" if "origin" in request.headers or "sec-fetch-site" in request.headers else "api"
