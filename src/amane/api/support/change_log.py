"""(fork) 分类改动记录里写明是谁改的."""

from fastapi import Request

from ..ui_session import request_operator


def request_actor(request: Request) -> str:
    """取值见 ``amane.operator_context``."""
    return request_operator(request)
