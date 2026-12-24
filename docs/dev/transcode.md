# 视频转码 (本 fork 自加)

> 页面: 「转码」 (`/transcode`) 与设置 › 转码. 后端 `src/amane/transcode/`, 接口 `api/routes/transcode.py`, 前端 `web/src/components/transcode/`.

用显卡把原档转成更小的 10 bit H265, 放进本机的输出文件夹. 换掉片库里的旧文件与传到 115 是另外两步, 各由用户决定.

## 约束

- 原档只读: 不改名、不移动、不删除. 例外是重新打包时留下的一份 (`TranscodeOrigin.REPACK`), 它是解开的副本, 用完删除.
- 转码不修改片库. 只有用户提交的 `TRANSCODE_REPLACE` 会替换片库里的文件或换回旧文件, 旧文件移到用户选的文件夹, 不删除. 常驻服务、定时任务与其他任务不得提交它.
- 输出文件夹与存放旧文件的文件夹必须在媒体库之外 (`folders.py::outside_libraries`), 否则扫描会把这些文件当成影片.
- 番号处于 [暂停处理](processing-hold.md) 时不读原档, 也不改片库 (`records.py::ensure_free`); 新增的步骤动文件之前须经同一判断.
- 影片一次只转一部. 显卡只能由 `gpu.py::GpuTurn` 申请.

## 流程

`transcode_jobs` 每行是一个视频文件, `status` 是能不能继续, `step` 是做到哪一步, 选定的参数与核对结果在 `plan` (`records.py::TranscodePlan`). 由常驻服务 `service.py::TranscodeService` 执行, 不是任务, 开关存 `transcode_state`.

试转片段选质量数值 (`quality.py`) → 分段编码 → 合并 → 核对 → 放进输出文件夹 → 与片库现有的一份比较 (`compare.py`)

- 画质目标是相对的: 先用很高的质量试转, 得到这部片能达到的分数, 再找低于它不超过设定分数的最大压缩. 不得改为只用一个绝对分数: 噪点多的片码率很高时分数也达不到.
- 画质分用 ffmpeg 自带的新版 VMAF 模型 (v1), 与旧版模型的分数不能相互比较. 更换模型须一并修改 `max_loss`、`max_loss_worst`、`good_enough` 的默认值与 `quality.py` 里的参数.
- 每一段按帧号切开并单独保存, 停止后从没编好的那一段继续. 原档、编码参数或切法变了时, 已编好的各段作废.
- 核对不通过时不放进输出文件夹. 比较的结论 (`TranscodeVerdict`) 决定能不能替换 (`REPLACEABLE`), 替换前另外核对两边的文件在比较之后没有变过.
- 影响全部影片的问题 (`TranscodeStop`) 使服务停下并登记告警 `transcode_stopped`, 只影响一部的记在该行, 接着转下一部.

## 与翻译共用显卡

本机翻译模型几乎占满显存, 两者不能同时运行, 翻译优先: 有用到翻译模型的任务在运行或排队, 或超分在运行时转码停下, 轮到转码时先卸载空闲的模型. 依据是 `sr/gpu_guard.py` 的同一套判断, 不使用模型的新任务类型须登记在 `_NON_LLM_TASKS`, 否则它排队时转码也会停下. 翻译一方不检查转码, 由转码每隔几秒检查一次并让出显卡.

## 与 115 的衔接

| 环节 | 位置 | 约定 |
|---|---|---|
| 取回以后转码 | `sources.py::fetched_jobs` | 取回记录里的 SHA-1 与来源直接沿用, 转码不重新计算 |
| 重新打包时留下原档 | `intake.py::Intake`, 由 `cloud115/repack/pipeline.py` 在新包打好以后调用 | 先移走文件夹再写表: 中途退出时文件夹没有对应的行, 启动时删除, 115 上的原档不受影响 |
| 空间不够 | `Intake.full` | 重新打包在下载之前询问, 占满时停在 `TRANSCODING`; 重新打包自己的空间预留不包含这部分 |
| 上传成品 | `cloud115/jobs/transcoded_upload.py` | 只传换进片库的, 读的是输出文件夹里的一份; 归在原档来源的转码版 |
| 弃置片的来源 | `cloud115/jobs/source.py` | 本程序转码的影片以 `transcode_jobs` 的记录为最先 |

- 同一番号只留来源级别最高的一份, 级别取自 `cloud115.versions`, 不另定取舍.
- 由 115 原档转码的, 该原档处于 `VERIFIED` 才能替换片库里的文件.
- 输出文件夹里的一份在换进片库并传到 115 之后, 或用户选择不传时删除. 删除之前核对片库里的那一份存在且大小一致.

## 替换片库里的文件

`replace.py::Replacer` 同时负责替换与换回, 几个位置先写进 `plan.swap`, 中断后重新执行同一任务时按磁盘上还有哪些文件继续; `plan.swap` 不为空时不得改动该行的比较结果与输出文件. 写盘一律经 `library/fsops.py`, 因此进入[成果清单](outputs.md)与测试模式的账本; 测试模式进行中不删除输出文件夹里的文件, 撤回时仍要用到.

新文件沿用旧文件的名字, 同名的 NFO 与字幕不需要修改. 扩展名不同时更新 `media_files.path`.

- 判断文件在不在一律用 `_there`: 网络盘断开时 `Path.exists()` 返回 False, 会把断开当成文件不存在.
- 换回时旧文件由存放的一份复制回片库, 换下来的新文件仍可再次替换. 片库里的文件在替换之后变过时不换回.

## ffmpeg

与[声纹](compilation.md)共用, 由 [依赖项](dependencies.md) 管理 (`dependencies/items/ffmpeg.py`), 程序内置的版本与校验值在 `program.py`. 只有 Windows 版由本程序下载. 必须含显卡编码与新版 VMAF 模型, `trial.py` 同时用于依赖项的试运行.

## 测试

`tests/transcode/` 用真实的 ffmpeg 与处理器编码器运行整个流程, 找不到合适的 ffmpeg 时这部分跳过; 显卡编码只核对命令行. 浏览器测试的数据在 `scripts/e2e/seed_transcode.py`.
