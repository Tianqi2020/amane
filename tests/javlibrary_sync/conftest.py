"""JavLibrary 状态同步测试的共享夹具: 真实页面存档 (已去掉账号名与他人评论)."""

from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")
