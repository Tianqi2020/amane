import { useBlocker } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";

import { confirm } from "@/lib/confirm";

interface Destination {
  pathname: string;
  search: unknown;
}

function pageKey({ pathname, search }: Destination): string {
  const section: unknown =
    typeof search === "object" && search !== null && "section" in search ? search.section : "";
  return `${pathname}#${String(section)}`;
}

/** 同一次跳转只问一次: 一页里有几张没保存的表单时, 各自的守卫共用这一个回答. */
let pending: { target: string; stay: Promise<boolean> } | null = null;

/**
 * 有未保存的更改时, 离开本页 (含切换设置分页) 先确认 (fork). 只改同页的其它网址参数不算离开.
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
