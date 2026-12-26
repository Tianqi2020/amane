import { useState, type Dispatch, type SetStateAction } from "react";

/**
 * (fork) 列表页搜索框的本地值. 地址里的搜索词变了 (清空、后退) 才跟着变; 写进地址时去掉的首尾空白
 * 不改掉框里正在打的内容.
 */
export function useSearchInput(q: string | undefined): [string, Dispatch<SetStateAction<string>>] {
  const [input, setInput] = useState(q ?? "");
  const [synced, setSynced] = useState(q);
  if (synced !== q) {
    setSynced(q);
    if ((q ?? "") !== input.trim()) setInput(q ?? "");
  }
  return [input, setInput];
}
