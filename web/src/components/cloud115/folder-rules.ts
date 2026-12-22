// (fork) 「来源」页的文件夹规则 (设置 cloud115.folder_rules) 与面包屑的纯函数.
import type { Cloud115FolderRule } from "@/client/types.gen";

/** 换掉同一文件夹的规则; 来源与「转码后」都没定的规则等于没有, 去掉. */
export function replaceRule(
  rules: readonly Cloud115FolderRule[],
  rule: Cloud115FolderRule,
): Cloud115FolderRule[] {
  const others = rules.filter((item) => item.path !== rule.path);
  if (!rule.version && !rule.transcoded) return others;
  return [...others, rule].toSorted((a, b) => ((a.path ?? "") < (b.path ?? "") ? -1 : 1));
}

/** 从选中的文件夹到 `path` 的逐级路径; 不在选中的文件夹里时从根目录算起. */
export function crumbs(path: string, roots: readonly string[]): { path: string; name: string }[] {
  const root = roots.find((item) => path === item || path.startsWith(`${item}/`)) ?? "";
  const below = path.slice(root.length).split("/").filter(Boolean);
  const start = root === "" ? [] : [{ path: root, name: root }];
  return below.reduce((done, name) => {
    const parent = done.at(-1)?.path ?? "";
    return [...done, { path: `${parent}/${name}`, name }];
  }, start);
}
