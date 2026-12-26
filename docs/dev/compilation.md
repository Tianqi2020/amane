# 合集识别 (本 fork 自加)

> 界面: 影片详情的「收录」「被收录」页签、片库的合集筛选与角标、设置 › 合集识别与设置 › 转码的「声纹」. 后端 `src/amane/compilation/`, 接口 `api/routes/compilations.py`, 前端 `web/src/components/compilation/`.

判断片库里哪些影片由别的影片合成, 并列出各收录了哪些. 分三种 (`kinds.py::CompilationKind`): 短片合并、精选总集编、重新剪辑.

## 约束

- 结论全部由 `judge.py::judge` 从已有的数据算出, 纯计算. 每次重算都从头写结果表, 新增的依据须作为它的输入, 禁止在别处直接修改 `movie_compilations` 或 `compilation_links`.
- 用户的修改单独存 `compilation_edits`, 重算后重新套用, 优先于任何依据.
- 只靠推断的关系在界面上标明, 不写标签、不写 NFO、不决定文件夹. 能对外使用的可靠程度只看 `kinds.py::TAG_LEVELS`.
- 演员名单只用来寻找原片, 收录关系不得反过来修改演员名单.
- 合集识别不删除、不移动文件. 移动只发生在用户发起的整理.

## 依据

| 依据 | 位置 | 约定 |
|---|---|---|
| avbase 名单 | `avbase.py`, 补查在 `lookup.py` | `children` 不等于收录名单: 同一部影片以别的番号再次发售、或拆成几段的也写在里面. 同一品番有 2 条以上且不是本片的分段才算, 晚于本片发售的一般不算: 站点把后来从本片剪出来的短片也写成 `children`; 相差不大的见下文 (`judge.py::_Library.listed`) |
| 商品简介 | `plot.py` | 已留存的网页里写明的番号或片名 |
| 反推 | `infer.py` | 同片商、同系列、更早发售, 演员逐位对应 |
| 声纹 | `sound/` | 合计对上 `match.py::MIN_SECONDS` 以上算已证实, 名单里没有的也补上. 没有对上时, 反推的降为「可能」, 网站写明的不变 |

- 收录关系的方向由两边的发售日决定, 站点自己的 `children` / `parents` 会写反. 发售日取站点上这个番号自己的, 片库的日期常差几天, 只在站点没有时用. 详情页的名单里每一条都带发售日, 不用再查. 从收录的一方与被收录的一方判断是同一个标准:
  - 名单里有一条还没到站点查过 (`lookup.py::unchecked_members`), 或收录方自己没查过, 先不下结论, 避免贴上错的标签; avbase 来源不可用时一直如此.
  - 查过却没有日期的, 同组有晚于本片的就不算, 否则跟着确知不晚的算; 一条日期也没有时不算.
  - 关闭补查时不会再有发售日, 没有日期的照名单算.
  - 组里晚于本片的都不超过 `judge.py::NEAR_DAYS` 天时, 按 (本片品番, 名单品番) 在片库全部名单上的多数决定整组算或不算; 判为不算还要求早的也在此范围内, 且不从被收录一方接回. 只有分得出先后的组投票; 票数为零仍按日期 (`judge.py::_Library._voted`).
  - 名单按片库换算后 (去掉简介写明剪自本片的) 不足两部不同作品的, 不算收录; 都是库里同一部而本片明显更短时算重新剪辑 (`judge.py::_Library.members`).
- 别名除同品番只有一条的以外, 还包括换番号再卖两次以上的: 本片不是合集时, 名单分组里晚于本片发售、页面不像合集且没有名单外的作品写它为 `parents` 的 (`judge.py::_Library._resold`). 只在恰好指向一部片时采用; 本片番号优先, 其次是同品番只有一条的.
- 暂停处理的番号不联网查, 影片原来的结果与标签都留着 (`service.py::_keep_held`).
- 搜索页的关系写在条目的 `relworks` 里, 只有番号; 详情页的写在条目外面, 带片名与发售日. 同一部作品两种都取到时, 名单以晚取得的为准, 缺的片名与发售日由另一份补 (`store.py::_merge`). 没写关系的不存, 不能当成「没有收录」, 否则以后不再查它; 整页都没写就按页面没有作品数据停下. 解析方法有改动时增加 `archive.py::_PARSER_VERSION`, 已留存的网页会从头再读一遍.
- 番号一律先经 `numbers.py::number_key` 换算再比较, 结果表、声纹库与用户修改用同一个键.
- avbase 的数据存 `compilations.db`, 声纹存 `sound_prints.db`, 都在数据目录, 不经 Alembic; 删除后重新获取即可.
- 种类标签由 `service.py::recompute` 增减, 用户手动加的「合集」标签不处理.

## 重算

`COMPILATION_SYNC` (`handlers/compilation_sync.py`) 读留存的网页、按设置补查 avbase、重算. 由 `auto.py::CompilationAuto` 在片库有变化或隔一天时提交, 用户也可以手动提交; 有新的声纹结果时由声纹服务提交一次不联网的. 联网的一次约半小时, 途中有新的声纹结果时先重算一次. 不联网的一次不得更新「上次补查」的记录, 否则后台循环会推迟补查. 片库标识里并有 `judge.py::RULES_VERSION` (`signature_with_rules`): 判定规则的改动使已有结果需要重算时增加它, 后台循环即按片库有变化处理. 附赠总集编碟的两碟装 (`series_kinds.py::is_bonus_disc_pack`) 不算合集, 查实的收录关系照留, 只有用户确认过收录才算.

同一任务还给系列清单里没有日文标题的作品补标题 (`handlers/series_titles.py`): 片库同番号影片 (发售日冲突的是别的片, 不用) → avbase 缓存里核对是同一部的作品 → 缺的按番号补问 avbase (`lookup.py::plan_title_lookups`, 排在最后, 查过的词加前缀 `titles:`) → avbase 问过仍缺的问 javbus (`plan_javbus_lookups`; 明确没有或核对不上的记 `javbus:`, 同样隔 `RETRY_AFTER` 再问, 补到标题的不记; 残缺页、单个番号服务器错误或超时记 `javbus-retry:`, 一天后再问). javbus 用现有爬虫, 走它自己的限速与出口, 用 `lookup_requests` 剩下的额度 (一个番号算两个请求); avbase 被挡住时照常问; javbus 限速、拦截、验证页、连不上或连续 3 个服务器错误时停下、不记问过. 同号多部只看第一条. 结果直接写进清单, 不另存缓存. 核对同一部: 番号一致, 发售日与片长不冲突; 发售日比不了时演员不得冲突, 且演员或片长对得上. 演员只补空的; 例外: javbus 的名单至少两位且全在它的日文标题里、与已有名单一个人都不重合时换掉 (r18.dev 的演员会整批写错), 刷新清单不把旧名单写回来 (`series_numbers.py::keeps_named_cast`, 按清单行自己的标题判, 不另存标记). 改了标题的清单只按规则重新判种类, 不问大模型. 标题写明全部新拍 (`完全撮り下ろし`) 的, 「N枚組」不算合集关键词 (`series_kinds.py::_has_keyword`).

补查顺带记下作品的 DUGA 封面地址 (`avbase_works.covers`), 供封面偏小的影片换大图 (`covers.py`, 规则见 [lineage.md](lineage.md)「DUGA 大封面」):

- 站点上有、但存着的那份没记封面的 (`covers` 为空值, 早先存的), 由 `lookup.py::plan_cover_lookups` 排在收录关系之后再查, 查过的词加前缀 `covers:` 另记. 与收录关系共用每次的请求数与间隔.
- 旧库加上 `covers` 列时把留存网页从头再读一遍, 本机已有的不联网.
- 找到封面的影片由本任务排一次「只重做图片」, 排过的记在 `cover_offers`, 不重复排; 封面一时没下到的由刮削标成待重试 (`covers.py::defer_offer`), 隔一天再排.

## 声纹

常驻服务 `sound/service.py::SoundService`, 不是任务. 一次读一个视频, 先后为: 用户要求核对的、刚转码完成的、片库里现有的 (只在设定的时段).

- 声纹由 `sound/prints.py` 自己计算, 不使用模型与显卡. 算法或参数变化时须增加 `VERSION`, 不同版本的声纹不能相互比较.
- 同系列的影片共用片头与片尾的声音, 实测无关的影片最多对上 150 秒. 降低 `MIN_SECONDS` 之前须用真实影片重新测量.
- 转码后的一份由 `db/repos/sound.py::transcoded_sound_files` 从 `transcode_jobs` 读出, 转码不等待声纹, 也不知道它的结果.
- 需要比较哪些由 `sound/plan.py` 决定: 名单与推断里的, 加上有共同演员或同系列且更早发售的; 其中只有与合集或已知原片同一片商的才专门去取声纹 (一部都不知道时按演员), 其余的已有声纹时才比较. 短片合并不比较, 短片不会在片库里.
- 只读视频. 番号处于[暂停处理](processing-hold.md)、文件不在 (含网络盘断开)、没有 ffmpeg 或内存不足时稍后再试, 不记为失败; 读取出错的隔几天再试, 用户要求核对时马上再试.
- 读视频的系统调用在网络盘没有响应时不返回, 此时结束 ffmpeg 也不会马上退出. 因此读取一律经 `concurrency/detached.py::start_detached`, 超过期限就放下不等, 不得改用线程池: 卡住的线程会占住名额, 程序也退不出来. 没有响应的盘整个停一会, 其他盘照常读; 卡住的那一部隔一天再读.

## 总集编文件夹

`placement.py::apart_libraries` 按 `compilation.folder` 与 `series_folder` 把总集编分到单独的媒体库, 优先于来源库的「整理去向」「纠错去向」; 哪几种算总集编由 `folder_kinds` 决定, 115 归档分组的 `compilation` 用同一个设置 ([cloud115.md](cloud115.md)). 目标文件夹还不是媒体库时, 整理会按来源库的模板建一个.

## NFO

`compilation.list_in_plot` 打开时, `localized_names/nfo.py::nfo_view` 在写盘用的副本里把收录的番号加在简介末尾 (`contents.py`). 写 NFO 与过期检查共用这份副本, 库里的简介不变.

## 测试

`tests/compilation/` 的声音由 `voices.py` 合成, 比较是真的; 本机有 ffmpeg 时另有一项读真实文件. 浏览器测试的数据在 `scripts/e2e/seed_compilations.py`.
