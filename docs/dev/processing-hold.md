# 暂停处理 (fork)

番号打上标记后, 会对这部片做事的流程都跳过它, 直到有人填写核实依据解除. 只按番号认: 同番号的各版本、多个条目、不在片库里的番号都算.
代码: `db/holds.py` (归一键、状态、异常)、`db/repos/processing_holds.py` (读写)、`app/holds_import.py` (启动导入).

## 别的模块怎么判断

按调用方要做的事选一个:

| 调用方 | 用法 | 清单未就绪 (`NOT_INITIALIZED`) | 读库失败 / 清单文件坏 |
| --- | --- | --- | --- |
| 把文件送出去或拿进来 (115、论坛下载) | `snapshot = await repo.processing_hold_snapshot()`, `snapshot.state` 不是 `READY` 就不执行; 再用 `snapshot.holds(番号)` | `holds()` 抛 `ProcessingHoldUnavailable` | 抛 `ProcessingHoldUnavailable`; 文件坏时状态按 `NOT_INITIALIZED` |
| 本地流程 (刮削、整理等) | `await repo.held_numbers(番号集)` / `repo.is_held(番号)` / `held_metadata_ids` / `held_media_ids` / `held_paths` / `held_films` | 按没有标记处理 (新装的程序没有清单) | 抛 `ProcessingHoldUnavailable`, 不放行 |

- 要比对很多文件时取一次快照, 在内存里比.
- `keys` 是归一键; 不要自己拿番号字符串比, 用 `holds()` 或 `hold_key()`.
- 番号解析不出来的文件不归这里管, 由调用方决定.
- `marked_numbers` / `marked_metadata_ids` 只给界面显示用 (清单文件坏了也照常返回), 不能拿来放行.

## 两道关

排任务时过滤 (批量排刮削、整理入队), 处理器处理到每一部之前再查一次; 打包、写盘、上传前紧挨着再查 (`repo.ensure_not_held`, 抛 `ProcessingHeld`).
跳过的部数写进任务结果的 `held`, 不算失败, 不自动重试.

新增任务类型要在 `tests/handlers/test_processing_hold.py` 的登记表里写明「会查暂停」(附证明用例) 或「不涉及」(附理由), 否则测试失败.

## 清单就绪与清单文件

- 第一次成功导入清单文件, 或 `POST /api/holds/initialize` 之后为 `READY`; 重启后保留, 全部解除后仍是 `READY`. 单独 `POST /api/holds` 加标记不改状态.
- 数据目录下的 `processing-holds.csv` (列 `number`、`reason`、`note`; `reason` 为 `age_unverified` 或 `other`) 在任何后台任务之前导入, 成功后改名 `processing-holds.imported-<时间>.csv`.
- 文件坏了整份不导入, 记错误, 不启动自动重跑; 读标记的流程停下报错, 直到文件修好并重启, 或调 `initialize` (确认库里现有标记就是全部). 调 `initialize` 后自动重跑要重启才恢复.

## 不挡的

扫描登记、查看、导出、审计等只读操作; 用户在界面手动删除影片或文件 (没有任何自动删除会动暂停的片).
