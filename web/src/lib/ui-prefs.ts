// (fork) 个人界面偏好: 跨次打开也该保持的开关 (例: 链接清单的「只显示第一个有结果的源」), 存在本机 localStorage.
// 分工: 页面的筛选 / 排序 / 页码这类「当前看什么」放地址 (`lib/url-state.ts`, 可分享、可回退);
// 「我习惯怎么看」放这里, 下次打开沿用, 不进地址.
import { useCallback, useSyncExternalStore } from "react";

const PREFIX = "amane.pref.";
const listeners = new Set<() => void>();

function read<T>(key: string, fallback: T): T {
  try {
    const raw = window.localStorage.getItem(PREFIX + key);
    return raw === null ? fallback : (JSON.parse(raw) as T);
  } catch {
    return fallback; // 隐私模式 / 存储不可用 / 内容损坏: 当作没存过
  }
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  window.addEventListener("storage", listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", listener);
  };
}

type Widen<T> = T extends boolean
  ? boolean
  : T extends number
    ? number
    : T extends string
      ? string
      : T;

/** 布尔 / 字符串 / 数字等 JSON 值的偏好; 与默认值相同时清掉存储, 不留垃圾. */
export function useLocalPref<T extends string | number | boolean>(
  key: string,
  fallback: T,
): [Widen<T>, (value: Widen<T>) => void] {
  // 快照取字符串: useSyncExternalStore 要求值稳定, 原始类型比较即可.
  const snapshot = useSyncExternalStore(subscribe, () => JSON.stringify(read(key, fallback)));
  const value = JSON.parse(snapshot) as Widen<T>;
  const setValue = useCallback(
    (next: Widen<T>) => {
      try {
        if (next === fallback) window.localStorage.removeItem(PREFIX + key);
        else window.localStorage.setItem(PREFIX + key, JSON.stringify(next));
      } catch {
        // 写不进去就只在本次打开内有效
      }
      for (const listener of listeners) listener();
    },
    [key, fallback],
  );
  return [value, setValue];
}

/**
 * 取值限定在 `allowed` 里的字符串偏好 (筛选下拉、分段控件); 存的值不在名单里 (版本升级去掉了选项) 当作没存过.
 * 用于「刷新 / 下次打开还停在上次选的筛选」的面板内筛选, 不进地址.
 */
export function useLocalEnumPref<T extends string>(
  key: string,
  allowed: readonly T[],
  fallback: T,
): [T, (value: T) => void] {
  const [raw, setRaw] = useLocalPref<string>(key, fallback);
  const value = (allowed as readonly string[]).includes(raw) ? (raw as T) : fallback;
  const setValue = useCallback((next: T) => setRaw(next), [setRaw]);
  return [value, setValue];
}
