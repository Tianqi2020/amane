// (fork) JavLibrary 同步 / 想要的单部失败类别与停止原因代号 → 界面说明.
// 代号来自后端 (`javlibrary_sync`, `net.errors.FailureReason`); 中英文文案是否齐全由 `tests/javlibrary_sync/test_failure_labels.py` 核对.

type Translate = (key: string, options?: Record<string, unknown>) => string;

/** 带数字的类别: 站点返回的错误码 / HTTP 状态码. */
const NUMBERED = /^(site_error|http)_(-?\d+)$/;

/** 没有对应文案的代号原样返回. ``t`` 要能读 ``tasks`` 命名空间. */
export function javlibraryFailureLabel(t: Translate, category: string): string {
  const numbered = NUMBERED.exec(category);
  if (numbered) {
    return t(`tasks:result.javlibraryFailure.${numbered[1]}`, {
      code: numbered[2],
      defaultValue: category,
    });
  }
  return t(`tasks:result.javlibraryFailure.${category}`, {
    // 下载列表的错误列也会记整个同步停下的原因
    defaultValue: t(`tasks:result.javlibrarySync.stopped.${category}`, { defaultValue: category }),
  });
}

/** (fork) 论坛搜索的失败类别: 论坛自己的代号在 ``result.forumFailure``, 网络类沿用上面的文案. */
export function forumFailureLabel(t: Translate, category: string): string {
  return t(`tasks:result.forumFailure.${category}`, {
    defaultValue: javlibraryFailureLabel(t, category),
  });
}
