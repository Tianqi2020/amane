import { notifications } from "@mantine/notifications";
import { type ErrorComponentProps, SearchParamError, useRouter } from "@tanstack/react-router";
import { useEffect } from "react";
import { useTranslation } from "react-i18next";

import { ErrorFallback } from "@/components/error-boundary";
import { useResettingState } from "@/hooks/use-resetting-state";
import { invalidSearchKeys, repairSearch } from "@/lib/search-repair";
import { toneColor } from "@/lib/ui-colors";

interface Reopen {
  href: string;
  /** 被丢弃的参数名, 逗号分隔; 只改了写法时为空. */
  dropped: string;
}

/**
 * 单个页面出错时的界面 (fork), 作为路由的 defaultErrorComponent: 只替换页面区, 侧栏与顶栏照常可用.
 * 网址查询参数不合法时 (旧书签、手改网址) 去掉不合法的参数后重新打开本页, 不显示报错.
 */
export function RouteError({ error, reset }: ErrorComponentProps) {
  const { t } = useTranslation("common");
  const router = useRouter();

  // 每个错误只算一次: 换成新网址后、页面重新渲染前, 这里仍拿着旧错误, 再算会把其余条件也当成出错的参数.
  const [reopen] = useResettingState<Reopen | null>(() => {
    if (!(error instanceof SearchParamError)) return null;
    const { pathname, search, hash } = router.state.location;
    const repair = repairSearch(search, invalidSearchKeys(error.cause));
    if (repair === null) return null;
    return {
      href: `${pathname}${router.options.stringifySearch(repair.search)}${hash === "" ? "" : `#${hash}`}`,
      dropped: repair.dropped.join(", "),
    };
  }, error);

  useEffect(() => {
    if (reopen === null) return;
    if (reopen.dropped !== "") {
      notifications.show({
        id: "invalid-search-params",
        color: toneColor("warning"),
        message: t("errorBoundary.invalidParams", { params: reopen.dropped }),
      });
    }
    router.history.replace(reopen.href);
  }, [reopen, router, t]);

  if (reopen !== null) return null;
  return (
    <ErrorFallback
      message={error instanceof Error ? error.message : String(error)}
      onRetry={() => {
        reset();
        void router.invalidate();
      }}
    />
  );
}
