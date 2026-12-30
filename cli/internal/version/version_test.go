package version

import "testing"

func TestCompare(t *testing.T) {
	cases := []struct {
		name string
		a, b string
		want int
		ok   bool
	}{
		{name: "相同", a: "0.22.1", b: "0.22.1", want: 0, ok: true},
		{name: "补丁更高", a: "0.22.2", b: "0.22.1", want: 1, ok: true},
		{name: "次版本更高", a: "0.23.0", b: "0.22.9", want: 1, ok: true},
		{name: "主版本更高", a: "1.0.0", b: "0.99.99", want: 1, ok: true},
		{name: "位缺失按 0", a: "0.22", b: "0.22.0", want: 0, ok: true},
		{name: "v 前缀", a: "v0.22.1", b: "0.22.0", want: 1, ok: true},
		// (fork, Q353) 预发布照 SemVer.
		{name: "预发布低于同号正式版", a: "0.22.1-rc1", b: "0.22.1", want: -1, ok: true},
		{name: "正式版高于预发布", a: "v0.22.1", b: "v0.22.1-rc.2", want: 1, ok: true},
		{name: "rc2 高于 rc1", a: "0.22.1-rc2", b: "0.22.1-rc1", want: 1, ok: true},
		{name: "序号按数值比", a: "0.22.1-rc.10", b: "0.22.1-rc.9", want: 1, ok: true},
		{name: "点分与归一化写法相同", a: "v0.22.1-rc.1", b: "0.22.1rc1", want: 0, ok: true},
		{name: "连字符与归一化写法相同", a: "0.22.1-rc1", b: "0.22.1rc1", want: 0, ok: true},
		{name: "beta 低于 rc", a: "0.22.1b2", b: "0.22.1rc1", want: -1, ok: true},
		{name: "alpha 低于 beta", a: "0.22.1-alpha.3", b: "0.22.1-beta.1", want: -1, ok: true},
		{name: "号段优先于预发布", a: "0.23.0-rc1", b: "0.22.9", want: 1, ok: true},
		{name: "本地改动后缀无法比较", a: "0.22.1+dirty", b: "0.22.1", want: 0, ok: false},
		{name: "未知后缀无法比较", a: "0.22.1-5-gabc123", b: "0.22.1", want: 0, ok: false},
		{name: "预发布缺序号无法比较", a: "0.22.1-rc", b: "0.22.1", want: 0, ok: false},
		{name: "无法解析", a: "dev", b: "0.22.1", want: 0, ok: false},
		{name: "空版本", a: "", b: "0.22.1", want: 0, ok: false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got, ok := Compare(c.a, c.b)
			if ok != c.ok || (ok && got != c.want) {
				t.Fatalf("Compare(%q, %q) = (%d, %v), 期望 (%d, %v)", c.a, c.b, got, ok, c.want, c.ok)
			}
		})
	}
}
