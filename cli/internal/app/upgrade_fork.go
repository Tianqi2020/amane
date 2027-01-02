package app

import "fmt"

// (fork, Q350) 本版本改过上游代码, 从上游 Releases 下载替换会丢掉这些改动并绕过合并审查,
// 因此 upgrade 默认只提示, 不联网也不改文件. 上游的下载逻辑原样保留在 internal/upgrade,
// 只有上游自带的测试打开这个开关.
var upstreamUpgradeEnabled = false

// forkUpgradeNotice 是 upgrade 关闭时给用户的说明.
const forkUpgradeNotice = "这是改过的版本, 请合并上游后自己打包. upgrade 已关闭, 没有下载任何文件; " +
	"在源码根目录运行 just cli-build, 用 cli/dist 下的新程序替换当前程序."

// printForkUpgradeNotice 按成功退出: 保持现状是预期结果, 不是这次调用出错.
func (r *runner) printForkUpgradeNotice() error {
	_, err := fmt.Fprintln(r.env.Stdout, forkUpgradeNotice)
	return err
}
