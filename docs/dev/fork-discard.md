# 弃置片的包与钥匙 (fork)

## 三种包

与视频 rar 同目录同主名: `<名>.rar` (视频与字幕)、`<名>.data` (项目数据: `metadata.json`、`movie.nfo`、封面海报)、`<名>.internal` (本机缓存文件, `manifest.json` 记番号、版本与原路径). 都是 rar (存储, 不压缩), 有密码时用 `-hp`, 文件名一起加密. `.internal` 校验通过并记进弃置记录后才删本机那份.

**名字** (`library/discard_pack.py::pack_stems`): `<番号>[ [<同号区分值>]][-CD<n>]`. 一律以番号开头, 同一部片的几个视频、同番号的另一部片全部放进同一个文件夹也不重名 (115 上放到已有同名文件的文件夹会直接覆盖). 分集号取自视频文件名, 几个视频没有分集号时依次编号, 只有一个视频又没有分集号时不加后缀; 这部片没退役的包里, 已经传到 115 的 (`uploaded_at` 有值) 和本机已经没有的 (可能传走了没回填) 名字都避开不用; 用户退役之后才能再用. 这条规则之前打的包名字不改, 照登记的路径认. 包内文件名不收控制字符与换行类字符, 全角空格等照收.

**补写** (`handlers/discard_data_pack.py`) 只补没有记录过的包. 弃置记录里写着、本机却没有的 `.data` / `.internal` 多半传走了: 跳过并写进任务结果, 登记不动, 本机剩下的缓存文件留着 (本机往往只剩零星几个文件, 同名再写一个残包, 上传时会盖掉 115 上完整的那个). `.internal` 各份内容相同, 有一份不在本机就整部跳过.

**`SHA1SUMS`**: 每个包里都有一份, 每行 `<SHA-1 大写> <字节数> <包内路径>` (UTF-8, LF). 视频包另附媒体信息 (`library/pack_io.py::MEDIA_NAME`, 读不出时没有), 不进弃置记录, 找包与还原时忽略. 打包前每个源文件读一遍算出 (rar 打包时自己还要读一遍). 解包时按它核对每个文件的大小与 SHA-1, 不符就报错, 核对完删掉, 不放回媒体库. 登记里有 `sha1` 的都是带清单的新包, 清单不见了就报错; 登记里没有 `sha1` 的旧包可以没有清单, 那时只有 `rar t`.

## 钥匙与包登记

- `discard.keys` 保存用过的每个密码 (编号、启用时间). 弃置记录和 `discard_packs` 表记每个包用的钥匙编号与密码指纹. 种类 (`DiscardPackKind`) 有 `video`、`data`、`internal` 和 `archive`; `archive` 是网盘上的原档, 不是弃置片, 总用默认密码.
- `discard_packs` 与影片没有外键: 撤销弃置、删除弃置片数据都不删行. 打包前先写一行 `writing` 占住钥匙; 同一路径换钥匙重写时旧行标 `replaced` (旧包可能已上传走). 本机的包传走后移走, 登记行也留着.
- 钥匙只有在没有包用它、不是当前密码、且没有弃置或补写任务排队 / 运行时才能删.

`discard_packs` 的字段:

| 字段 | 含义 |
|---|---|
| `number`、`variant` | 番号与同号区分值 |
| `kind` | 种类 |
| `path` | 写包时的本机完整路径; 之后不改 |
| `key_id`、`password_id` | 钥匙编号与密码指纹; 都空即没加密 |
| `written_at` | 写包时间; 同一位置重写时更新 |
| `state` | `writing` 正在写; `active` 正常; `restore_pending` 撤销弃置时缓存没还原成, 等用户补做; `replaced` 同一位置换钥匙重写过 |
| `retired_at` | 用户确认 115 上已删除的时间 |
| `size`、`sha1` | 写包并核对后的字节数与 SHA-1 (大写, 同 `cloud115_files.sha1`). 算不出来、旧包、启动时补登记的行为空 |
| `remote_id`、`remote_path`、`uploaded_at` | 115 上的文件 id (同 `cloud115_files.id`)、从 115 根算起的完整路径 (同 `cloud115_files.path`)、上传核对完的时间. 弃置流程不写 |

**上传后回填**: 上传前读一行 `DiscardPack`, 上传并核对后调 `repo.record_discard_pack_upload(pack.id, written_at=pack.written_at, sha1=…, size=…, remote_id=…, remote_path=…, uploaded_at=…)`. `sha1` 是**实际上传的那个文件**的 SHA-1 (上传时算的或 115 返回的, 大小写不论), 不要拿登记行里的值再传回来. 返回假就是没有回填, 有这几种:

- 行不在了, 或 `written_at` 变了: 其间这个位置重新写了包, 刚传的是旧文件;
- `sha1` 和登记的不一样: 传的不是登记的那个文件;
- 登记行的 `sha1` 为空 (旧包、启动时补登记的行) 时改比 `size`, 对不上; `size` 也为空就只看 `written_at`. 回填后 `sha1` 仍为空 —— 登记里有 `sha1` 表示包里带 `SHA1SUMS`, 旧包没有;
- 行是 `writing` 或 `replaced`.

上传由 [cloud115.md](cloud115.md)「上传弃置包、云下载与取回」负责, 位置由它定, 这里不拼 115 路径.

`discard.archive_root` 是**本机**的等待上传文件夹; `cloud115.archive_root` 是 **115 上**的归档根. 两个设置互不相干.

## 取回后还原

撤销弃置、补做缓存还原先看登记的 `path` (`.internal` 在这里也核对番号与版本, 是别的片的就当没有); 那里没有时, 在当前 `discard.archive_root` 下 (含任意子文件夹) 按文件名找 (`library/pack_locate.py`), 登记过 `size` 的先比大小, 再打开核对: 视频包看里面的文件名与字节数是不是记录里那些, `.internal` 看清单里的番号与版本. 恰好一个对得上才用; 没有或不止一个都报出包名, 不猜. 所以从 115 取回的包放进等待上传文件夹的哪个子文件夹都行, 名字不能改. `GET /metadata/{id}/discard/archives` 里每个包的 `found_path` 是找到的位置.

撤销弃置时 `.internal` 不在本机, 视频照常放回, 缓存包标 `restore_pending`; 取回后在详情页补做 (`POST /metadata/{id}/discard/restore-internal`).

## 给别的模块用的打包函数

`media/packs.py`, 与弃置任务无关, 弃置流程自己也走它:

```python
job = PackJob(
    kind=DiscardPackKind.ARCHIVE,
    path=folder / f"{pack_stems(number, '', [cd])[0]}.rar",
    members=(("ABC-123.mp4", video), ("ABC-123.srt", subtitle)),  # (包内文件名, 来源文件或 bytes); 没给 tree 时只能平铺
    number="ABC-123",
    root=folder,
)
[packed] = await pack_files(repo, config.hot.discard, [job], cancel=stop, log=log)
files = await unpack(
    config.hot.discard,
    path,
    empty_dir,
    key_id=row.key_id,
    password_id=row.password_id,
    require_sums=row.sha1 is not None,
)
```

- `pack_files` 选钥匙、占住登记、打包加密 (带 `SHA1SUMS`)、核对、算包的 SHA-1、转成正式登记; 一批全成或全撤. 返回 `Packed` (路径、钥匙编号、指纹、大小与 SHA-1). 抛 `RarError`、`OSError` (位置被占是 `FileExistsError`)、`asyncio.CancelledError`; 抛出时写出的包、新建的目录和占住的登记都已撤掉. 源文件不动、不删.
- `register=False` 时登记停在 `writing`, 由调用方在自己的事务里转正; 之后的步骤失败时调 `withdraw_packs`.
- `check_pack` 只测包并列出文件; `unpack` 测包、解到空目录并核对. 两者按 `key_id`、再按 `password_id` 找密码, 都为 `None` 即没加密的旧包; 失败抛 `RarError`. `unpack` 的 `require_sums` 必填: 登记行有 `sha1` 传真 (没有 `SHA1SUMS` 就报错), 没有登记或 `sha1` 为空的旧包传假. `check_pack` 不解开, 不核对清单.
- 用它打包的新任务类型要加进 `DELETE /discard/keys/{id}` 检查的在跑任务里 (`api/routes/discard_keys.py`), 免得选好钥匙到占住登记之间钥匙被删.

## 退役、导出与导入

- **退役**: 用户在 115 上删掉包之后, 在设置 › 弃置的钥匙表里选中退役 (`POST /discard/keys/{id}/retire`), 要输入数量确认. 只记 `retired_at`, 不删行; 退役的包不再占着钥匙. `restore_pending` 的包退役后缓存补不回来, 列表里有提示.
- **导出** (`POST /discard/keys/export`): `keys.json` (含密码)、`packs.json` (全部登记)、`README.txt` 打成一个用主密钥加密的 rar, 直接下载, 服务器上不留副本. 界面里用户确认文件存好后 (`POST /discard/keys/export/saved`) 才记为已导出; 带同意原话的脚本导出当场记. 用 WinRAR 加主密钥也能手动解开.
- **导入** (`POST /discard/keys/import`): 按编号合并钥匙, 缺的包登记补上, 已有的不动. 编号相同但密码不同、条目看不懂时整个拒绝, 什么都不改.
- **主密钥**由用户在 Vaultwarden 里生成并保存 (20 到 127 个字符), 程序不生成、不保存, 不进日志与返回. 这组接口的 422 不带原始输入.
- 导出导入时明文只在系统临时目录的 `amane-export-<进程号>-*` / `amane-import-<进程号>-*` 里短暂存在; 进程被强杀留下的, 下次启动时清掉.

## 需要知道的几点

- 测试模式撤回不碰弃置记录和包登记, 只回退媒体文件. 撤回后, 打包时删掉的缓存文件会变成孤立文件.
- 早于指纹字段的旧记录撤销时仍会逐个试已知密码与空密码. 这是「按记录认钥匙」的唯一例外.
- 密码按既有做法经命令行参数传给 rar (本机其它进程能看到命令行).
- 解从 115 取回的包要 rar 7.12 及以上 (7.11 及以下有目录穿越漏洞). 版本低时启动日志和健康检查提示.
