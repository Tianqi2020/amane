"""(fork) 分类改动记录里写明是谁改的."""

from fastapi import Request

from ...operator_context import classify


def request_actor(request: Request) -> str:
    """取值见 ``amane.operator_context``."""
    return classify(request.headers)
