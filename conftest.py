"""仓库根 conftest: 加载全机测试排队插件 (说明见 docs/dev/testing.md「测试排队」)、临时文件夹清理插件和 CI 分片插件 (「CI 分片」).

放在根目录, 因此无论 `pytest` / `uv run pytest` / `python -m pytest` / `just test` 从哪里调用, 只要收集的
路径在本仓库内, 这里都会作为初始 conftest 加载, 插件在 xdist 解析 `-n` 之前就位.
"""

pytest_plugins = ["tests.pytest_slot_queue", "tests.pytest_tmp_cleanup", "tests.pytest_shard"]
