// (fork) 两种语言没有空文案、没有缺键. 中文值等于键名的是提取工具按默认命名空间多生成的条目
// (实际用的是别的命名空间), 页面上不会出现, 不算.
import { describe, expect, it } from "vitest";

const FILES = import.meta.glob<Record<string, unknown>>("../../i18n/locales/*/*.json", {
  eager: true,
  import: "default",
});

function flat(value: Record<string, unknown>, prefix = ""): [string, string][] {
  return Object.entries(value).flatMap(([key, item]) =>
    typeof item === "object" && item !== null
      ? flat(item as Record<string, unknown>, `${prefix}${key}.`)
      : [[`${prefix}${key}`, String(item)] as [string, string]],
  );
}

function locale(lang: string): Map<string, string> {
  return new Map(
    Object.entries(FILES)
      .filter(([path]) => path.includes(`/locales/${lang}/`))
      .flatMap(([path, value]) => {
        const namespace = path.slice(path.lastIndexOf("/") + 1, -".json".length);
        return flat(value).map(([key, text]) => [`${namespace}:${key}`, text] as const);
      }),
  );
}

describe("翻译文件", () => {
  const zh = locale("zh-CN");
  const en = locale("en");
  const unused = (key: string) => zh.get(key) === key.slice(key.indexOf(":") + 1);

  it("没有空文案", () => {
    const empty = [...zh, ...en]
      .filter(([key, text]) => text === "" && !unused(key))
      .map(([key]) => key);
    expect(empty).toEqual([]);
  });

  it("两种语言的键一致 (复数后缀不计)", () => {
    const keys = (map: Map<string, string>) =>
      new Set([...map.keys()].map((key) => key.replace(/_(one|other)$/, "")));
    expect([...keys(zh)].toSorted()).toEqual([...keys(en)].toSorted());
  });
});
