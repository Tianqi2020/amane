package app

import (
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

// (fork, Q350) 包级变量先于 init 求值, 这里记下出厂值.
var shippedUpstreamUpgradeEnabled = upstreamUpgradeEnabled

// 上游的 upgrade 测试验证下载与替换逻辑, 为它们打开开关, 上游测试文件不用改.
func init() { upstreamUpgradeEnabled = true }

func TestForkUpgradeDisabled(t *testing.T) {
	if shippedUpstreamUpgradeEnabled {
		t.Fatalf("出厂时上游自升级必须关闭")
	}
	upstreamUpgradeEnabled = shippedUpstreamUpgradeEnabled
	t.Cleanup(func() { upstreamUpgradeEnabled = true })

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("不应发出请求: %s", r.URL.Path)
		w.WriteHeader(http.StatusNotFound)
	}))
	t.Cleanup(srv.Close)

	for _, args := range [][]string{{"upgrade"}, {"upgrade", "--dry-run"}} {
		h := newHarness(t, "")
		target := h.writeFile("amane", "old")
		h.env.ExecutablePath = target
		h.env.UpgradeBaseURL = srv.URL + "/dl"
		h.env.UpgradeLatestURL = srv.URL + "/latest"
		h.env.HTTPClient = srv.Client()

		if code := h.run(args...); code != ExitOK {
			t.Fatalf("%v: 退出码为 %d, stderr: %s", args, code, h.errOut())
		}
		if !strings.Contains(h.out(), "请合并上游后自己打包") {
			t.Errorf("%v: 输出为 %q", args, h.out())
		}
		if got, err := os.ReadFile(target); err != nil || string(got) != "old" {
			t.Fatalf("%v: 不应改动文件: %q, %v", args, got, err)
		}
	}
}
