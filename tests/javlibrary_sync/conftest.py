"""JavLibrary 状态同步测试的共享夹具: 真实页面存档 (已去掉账号名与他人评论)."""

from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def writes_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试默认当作写接口参数已核对 (硬闸 ``FAVORITE_TYPE_VERIFIED`` 为真); 闸门本身的用例自己改回假."""
    monkeypatch.setattr("amane.javlibrary_sync.gateway.FAVORITE_TYPE_VERIFIED", True)
