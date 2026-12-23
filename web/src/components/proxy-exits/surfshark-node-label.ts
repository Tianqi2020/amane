import type { NodeOption } from "@/client/types.gen";
import { cityName } from "./surfshark-city-names";

/** (fork) 国家或地区代码 → 界面语言的名称; 代码不合规范时原样返回. */
export function countryName(code: string, language: string): string {
  try {
    return new Intl.DisplayNames([language], { type: "region" }).of(code) ?? code;
  } catch {
    return code;
  }
}

/** 只比较文字和数字: 粘贴来的内容常带引号、空格或标点. */
const plain = (text: string) => text.toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");

/** 输入的文字能找到哪些选项; 只有标点时与没有输入一样, 返回全部. */
export function matchNodes<T extends { label: string }>(options: readonly T[], typed: string): T[] {
  const wanted = plain(typed);
  return options.filter((option) => plain(option.label).includes(wanted));
}

/** 下拉的选项: 按国家名、城市排列. `saved` 里不在列表中的节点 (已下架, 或列表没有取到) 排在最后, 只显示短名. */
export function nodeOptions(
  nodes: readonly Pick<NodeOption, "code" | "country_code" | "city" | "virtual">[],
  saved: readonly string[],
  language: string,
  virtualNote: string,
): { value: string; label: string }[] {
  const listed = nodes
    .map((node) => ({ ...node, country: countryName(node.country_code, language) }))
    .toSorted(
      (a, b) => a.country.localeCompare(b.country, language) || a.city.localeCompare(b.city),
    )
    .map((node) => ({
      value: node.code,
      label: `${node.country} · ${cityName(node.city, language)} (${node.code})${node.virtual ? ` · ${virtualNote}` : ""}`,
    }));
  const known = new Set(listed.map((option) => option.value));
  return [
    ...listed,
    ...saved.filter((code) => !known.has(code)).map((code) => ({ value: code, label: code })),
  ];
}
