/**
 * (fork) 设置里「跳到某一项」: 地址参数 `?field=<设置路径>` (如 `scraping.site_config.javdb.cookie`).
 * 表单在每项外面标 `data-setting-path`; 折叠的「高级」与按站点分的条目从 context 读目标路径, 自己先展开.
 */
import { createContext, useContext, useEffect } from "react";
import classes from "./settings-focus.module.css";

/** 目标设置路径; 没有目标时为 null. */
export const SettingsFocusContext = createContext<string | null>(null);

/** 目标在 `path` 之内 (就是它或它下面的某一项) 时给出其余部分 (可能是空串), 否则 null. */
export function focusWithin(focus: string | null, path: string): string | null {
  if (focus === null) return null;
  if (focus === path) return "";
  return focus.startsWith(`${path}.`) ? focus.slice(path.length + 1) : null;
}

export function useSettingsFocus(): string | null {
  return useContext(SettingsFocusContext);
}

/** 内容可能晚一步才出现 (连接状态要等接口), 找不到就隔一会儿再找, 最多找这么久. */
const FIND_EVERY_MS = 60;
const FIND_FOR_MS = 4_000;

/** 从最具体的路径开始找, 找不到该项就退到它所在的上一级 (如某站的字段当前不显示, 停在那个站). */
function findField(root: ParentNode, path: string): HTMLElement | null {
  const parts = path.split(".");
  for (let length = parts.length; length > 1; length -= 1) {
    const hit = root.querySelector<HTMLElement>(
      `[data-setting-path="${CSS.escape(parts.slice(0, length).join("."))}"]`,
    );
    if (hit) return hit;
  }
  return null;
}

/** 打开带目标的地址后滚到那一项并闪一下. `nonce` 变了表示又跳了一次 (同一目标也算). */
export function useFlashField(path: string | null, nonce: string): void {
  useEffect(() => {
    if (path === null) return;
    const startedAt = Date.now();
    let flashed: HTMLElement | null = null;
    const stop = () => window.clearInterval(timer);
    const timer = window.setInterval(() => {
      const exact = document.querySelector<HTMLElement>(
        `[data-setting-path="${CSS.escape(path)}"]`,
      );
      const late = Date.now() - startedAt > FIND_FOR_MS;
      const target = exact ?? (late ? findField(document, path) : null);
      if (target === null) {
        if (late) stop();
        return;
      }
      // 折叠区展开有动画: 高度还是 0 时先等.
      if (target.offsetHeight === 0 && !late) return;
      stop();
      target.scrollIntoView({ block: "center", behavior: "auto" });
      target.classList.add(classes.flash);
      flashed = target;
    }, FIND_EVERY_MS);
    return () => {
      stop();
      flashed?.classList.remove(classes.flash);
    };
  }, [path, nonce]);
}
