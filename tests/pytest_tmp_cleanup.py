"""pytest 插件: 通过的测试当场删掉自己的临时文件夹 (``tmp_path``), 失败的留着备查.

整套测试的临时文件有好几 GB, pytest 默认留最近三次, 被强行结束的更久, 本机很快堆满. 不用自带的
``tmp_path_retention_policy = "failed"``: 它在 ``monkeypatch`` 还没撤的时候删, 换掉 ``os.rmdir`` 之类的测试会在收尾报错.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Generator

_PATH = pytest.StashKey[Path]()
_FAILED = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.failed:
        item.stash[_FAILED] = True
    path = (getattr(item, "funcargs", None) or {}).get("tmp_path")
    if isinstance(path, Path):
        item.stash[_PATH] = path
    return report


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Generator[None, object, object]:
    try:
        return (yield)
    finally:
        path = item.stash.get(_PATH, None)
        if path is not None and not item.stash.get(_FAILED, False):
            shutil.rmtree(path, ignore_errors=True)
