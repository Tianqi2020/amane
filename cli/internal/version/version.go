// Package version 比较本项目的版本号.
package version

import (
	"cmp"
	"regexp"
	"strconv"
	"strings"
)

// (fork, Q353) 版本形态: 点分数字, 可带预发布后缀 (-rc1, -rc.1, rc1; alpha / a 与 beta / b 同理).
// 不带连字符的写法是 pyproject 归一化后的版本号 (1.0.0rc1), 实例报告的和打进 CLI 的都是它.
var pattern = regexp.MustCompile(`^v?([0-9]+(?:\.[0-9]+)*)(?:-?(alpha|beta|rc|a|b)\.?([0-9]+))?$`)

// 预发布阶段的先后; 正式版排在所有预发布之后.
var stages = map[string]int{"a": 1, "alpha": 1, "b": 2, "beta": 2, "rc": 3}

const finalStage = 4

type parsed struct {
	release []int
	stage   int
	number  int
}

// Compare 比较两个版本, 返回 -1 / 0 / 1.
//
// 先按点分数字比较; 数字相同时照 SemVer: 预发布低于同号正式版, 预发布之间先比阶段
// (alpha < beta < rc) 再按数值比序号. 任何一侧不是上述形态时返回 ok=false,
// 调用方据此按「无法判断」处理, 不要把它当成相等.
func Compare(a, b string) (int, bool) {
	as, okA := parse(a)
	bs, okB := parse(b)
	if !okA || !okB {
		return 0, false
	}
	for i := 0; i < max(len(as.release), len(bs.release)); i++ {
		var av, bv int
		if i < len(as.release) {
			av = as.release[i]
		}
		if i < len(bs.release) {
			bv = bs.release[i]
		}
		if av != bv {
			return cmp.Compare(av, bv), true
		}
	}
	return cmp.Or(cmp.Compare(as.stage, bs.stage), cmp.Compare(as.number, bs.number)), true
}

// parse 对其它后缀 (+dirty, -dev, git describe 的尾巴) 一律判为无法解析: 只取数字前缀会让
// 改过的构建与正式版相等.
func parse(v string) (parsed, bool) {
	match := pattern.FindStringSubmatch(strings.TrimSpace(v))
	if match == nil {
		return parsed{}, false
	}
	out := parsed{stage: finalStage}
	for _, part := range strings.Split(match[1], ".") {
		n, err := strconv.Atoi(part)
		if err != nil {
			return parsed{}, false
		}
		out.release = append(out.release, n)
	}
	if match[2] != "" {
		n, err := strconv.Atoi(match[3])
		if err != nil {
			return parsed{}, false
		}
		out.stage, out.number = stages[match[2]], n
	}
	return out, true
}
