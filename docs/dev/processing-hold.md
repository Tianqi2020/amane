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
- 不要自己拿番号字符串或 `hold_key` 比: 用 `holds()` / `held_numbers` / `touches()`, 写法差异由它们处理.
- 番号解析不出来的文件不归这里管, 由调用方决定.
- `marked_numbers` / `marked_metadata_ids` 只给界面显示用 (清单文件坏了也照常返回), 不能拿来放行.

## 番号写法

标记和要处理的番号两边都取一组键 (`db/holds.match_keys`), 有任一相同即命中; 宁可多拦:

- 大小写、全角、各种横线与长音符、点、下划线、空格、补零、门店码写法视为同一番号; FC2 的 `PPV` 词缀不计; 日期型番号的 `_` 与 `-` 相同.
- 版本 / 分段尾巴 (`-C` `-V` `-UC` `-4K` `-CD1` `中字` 等) 去掉后按本体再认一次, 所以命中番号就是全部版本.
- 再按文件名解析规则取一次键; 查路径时目录名与去扩展名的文件名本身也直接归一比一次.
- 没有字母数字的串 (如只写 `-`) 没有键: 清单里算坏行整份不导入, 接口返回 422.
- 库里没有一条对得上的番号照样加标记, `POST /api/holds` 的 `unmatched` 与列表项的 `matched` 标出来.

## 两道关

排任务时过滤 (批量排刮削、整理入队), 处理器处理到每一部之前再查一次; 打包、写盘、上传前紧挨着再查 (`repo.ensure_not_held`, 抛 `ProcessingHeld`).
跳过的部数写进任务结果的 `held`, 不算失败, 不自动重试.
先查后等库锁、或中间有长步骤 (解包) 的流程, 拿到锁后和动文件前要再查.

其它入口:

- 送大模型的内容 (系列种类判定、类别判定的样例与同片标签、名称中文版、系列查重) 组题时就排除.
- 智能助手 (`agent/sql.py`): 有生效标记时给每张表建临时视图挡住暂停影片的行, 不许写 `main.`; 查询点名问到只回「暂停处理」.
- 自动删除: 启动补删把暂停片留在待清清单; 回收目录到期清理不动含暂停片、认不出番号或没有台账的批次, 并在告警栏列出.
- 打开暂停片页面时本机没有的图不联网取.
- 解除后给这部片排一次离线重算.
- 不拦演员、分类整体改名: 名单和分类都指向条目本身, 改名时暂停影片显示的名字跟着变 (名单里的人不变), 不重刮、不重算、不换图.

新增任务类型要在 `tests/handlers/test_processing_hold.py` 的登记表里写明「会查暂停」(附证明用例) 或「不涉及」(附理由), 否则测试失败.

## 清单就绪与清单文件

- 第一次成功导入清单文件, 或 `POST /api/holds/initialize` 之后为 `READY`; 重启后保留, 全部解除后仍是 `READY`. 单独 `POST /api/holds` 加标记不改状态.
- 数据目录下的 `processing-holds.csv` (列 `number`、`reason`、`note`; `reason` 为 `age_unverified` 或 `other`) 在任何后台任务之前导入, 成功后改名 `processing-holds.imported-<时间>.csv`.
- 文件坏了整份不导入, 记错误, 不启动自动重跑 (分组通知触发的也不排); 读标记的流程停下报错, 直到文件修好并重启, 或调 `initialize` (确认库里现有标记就是全部). 调 `initialize` 后自动重跑要重启才恢复.

## 不挡的

扫描登记、查看、导出、审计等只读操作; 用户在界面手动删除影片或文件 (没有任何自动删除会动暂停的片).
