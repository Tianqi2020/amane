import { useBlocker } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";

import { confirm } from "@/lib/confirm";

interface Destination {
  pathname: string;
  search: unknown;
}

/**
 * 换设置分页 (`section`) 或页内分页 (`tab`) 会卸载表单, 和换页一样算离开.
 * 设置页里只有依赖项用 `tab`, 它的设置表单一直留着 (dependency-page.tsx), 所以不算.
 */
function pageKey({ pathname, search }: Destination): string {
  const params: { section?: unknown; tab?: unknown } =
    typeof search === "object" && search !== null ? search : {};
  const tab = pathname === "/settings" ? undefined : params.tab;
  return [pathname, params.section, tab].map(String).join("#");
}

/** 同一次跳转只问一次: 一页里有几张没保存的表单时, 各自的守卫共用这一个回答. */
let pending: { target: string; stay: Promise<boolean> } | null = null;

/**
 * 有未保存的更改时, 离开本页 (含切换分页) 先确认 (fork). 只改同页的其它网址参数不算离开.
 * 关闭或刷新浏览器标签页由浏览器自己的提示拦下.
 */
export function useUnsavedGuard(dirty: boolean): void {
  const { t } = useTranslation("common");
  useBlocker({
    disabled: !dirty,
    enableBeforeUnload: dirty,
    shouldBlockFn: ({ current, next }) => {
      const target = pageKey(next);
      if (pageKey(current) === target) return false;
      if (pending?.target === target) return pending.stay;
      const stay = confirm({
        title: t("unsavedGuard.title"),
        message: t("unsavedGuard.message"),
        confirmLabel: t("unsavedGuard.leave"),
        cancelLabel: t("unsavedGuard.stay"),
      }).then((leave) => !leave);
      const asked = { target, stay };
      pending = asked;
      void stay.finally(() => {
        window.setTimeout(() => {
          if (pending === asked) pending = null;
        }, 0);
      });
      return stay;
    },
  });
}
