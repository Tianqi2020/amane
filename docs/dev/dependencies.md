# 依赖项 (外部程序的状态、更新、设置与日志) (本 fork 自加)

> 页面: 设置 › 系统 › 依赖项. 后端 `src/amane/dependencies/`, 接口 `api/routes/dependencies.py`, 前端 `web/src/components/dependencies/`.

一个外部程序 = `items/` 里的一个 `Dependency`, 登记在 `registry.py::build_dependencies`. 列表、检查新版、自动更新、日志与界面都从登记表得出, 不为单个程序另写页面、端点或定时任务.

## 三类

| 类 | 谁来安装 | 更新 |
|---|---|---|
| `managed` | 本程序下载 | 继承 `items/managed.py::ManagedProgram` |
| `installed` | 用户 | 默认只提醒并给官方链接; 程序自带更新命令的 (Claude CLI) 可以代为执行 |
| `bundled` | 随本程序安装 | 只显示版本与是否可用 |

## 更新的顺序

下载 → 核对官方发布的 SHA-256 → 试运行新版 → 记录改用新版 → `activate` (如重启服务) → 删除更早的版本, 只留现在的和上一个.

- 发布页没有给出校验值时不更新.
- `TrialError` = 确认新版用不了: 留在原来的版本, 记入 `skipped`, 自动更新不再装这一版. 分不清是新版还是网络的问题时抛 `DependencyError`, 下次检查后再试.
- 用户退回的版本同样记入 `skipped`; 用户自己点更新不受 `skipped` 限制.
- `busy()` 有值时不更新: 用户点的返回 409, 自动更新留到下一次.
- 同一个程序同时只做一个操作; 程序关闭时中断, 未切换的保持原版本.

## 与使用方的约定

- camoufox 浏览器本体 (`items/camoufox.py`, 固定版本与校验值在 `net/camoufox_program.py`) 只装与 Python 包配套的那一版: 下载 → 核对 SHA-256 → 无界面启动一次拿到版本号 → 改用. 任何一步不过都留在原来的版本. 不查官方新版; 升级 camoufox 包时一起改固定版本与校验值. 每处启动浏览器都经 `launch_kwargs()`; 打包版没装时不让 camoufox 自己下载, 直接报错. 打包版带 camoufox 与 playwright 的 Python 包和指纹模型, 不带 patchright.

- 改用哪个版本只存在 `{data_dir}/tools/versions.json` (`records.py`). 使用方每次启动程序时经 `GithubProgram.updated_path` / `ensure_program` 取路径, 不缓存路径.
- 没有更新过的程序用代码里固定的版本与校验值 (`GithubProgram.version` / `assets`). `updated()` 只认比固定版本新的记录, 升级本程序后固定版本反超时自动改用固定版本.
- Ollama 与超分程序未经本页更新时, 用的是用户安装的那一份与 `sr/binary.py` 的内置版本.
- mihomo 试连占用 115 的专用线路, 期间 115 的传输经 `ConnectionHub.quiet` 停下; 同一把密钥不能同时连接同一个节点.
- Ollama 试运行在另一个端口, 不载入模型, 且必须带 `OLLAMA_NOPRUNE`: 否则会清理用户的模型文件.
- ffmpeg 正在[转码](transcode.md)或[取声纹](compilation.md)时不更新; 试运行同时检查显卡编码与画质分模型, 因此没有可用显卡时新版不会启用.

## 检查与自动更新

`service.py::DependencyService` 每隔 `dependencies.check_every_days` 天检查一次, 只查现在用得到的 (`wanted()`); 界面上的「检查更新」查全部. 关闭 `check_updates` 时自动更新一并停止. 自动更新只对 `dependencies.auto_update` 里选中的程序进行, 默认一个都不选.

检查结果与时间存在 `versions.json`, 不建表: 换数据目录时程序文件与版本记录一起搬.

## 日志

操作记录在 `{log_dir}/dependencies/<名字>.log` (`journal.py`), 与程序自己的输出 (`Dependency.output()`) 在同一个页签显示. 写入前不得含密钥、节点地址与代理地址.

## 增加一个程序

1. 在 `items/` 写一个 `Dependency`; 由本程序下载的只需给出 `GithubProgram` 与 `trial`.
2. 在 `registry.py` 登记一行.
3. 能更新的, 在 `config/manager.py::AutoUpdatable` 加一项, 并在 `settings.json` 的 `auto_update` 选项里补名字.
4. 在 `web/src/i18n/locales/*/dependencies.json` 的 `items` 补名称与用途.
5. 它的设置字段在 `layout.ts` 的 `dependencies` 页登记一块.

漏掉 3 或 4 时 `tests/dependencies/test_items.py::test_registry_matches_the_setting_and_the_texts` 失败.
