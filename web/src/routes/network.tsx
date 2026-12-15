import { Button, Stack } from "@mantine/core";
import { IconWorldSearch } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import { browserBackendsQueryKey } from "@/client/@tanstack/react-query.gen";
import { PageHeader } from "@/components/common/page-header";
import { BrowserBackendPanel } from "@/components/network-check/browser-backend-panel";
import { NetworkCheckPanel } from "@/components/network-check/network-check-panel";
import { useNetworkCheck } from "@/hooks/use-network-check";

export const Route = createFileRoute("/network")({
  component: NetworkCheckPage,
});

/**
 * 网络检测.
 * 进入即检测: 没有结论时首屏直接是检测中 (圈 + 骨架行), 不留一个只有按钮、不承载信息的屏.
 * 页头只有标题, 页面自己说明自己是什么; 检测入口跟随结果 —— 有结果时在汇总里挨着「上次检测」,
 * 只有请求本身失败 (端点 4xx/5xx) 时才回到正中那个按钮, 同屏只有一个.
 */
function NetworkCheckPage() {
  const { t } = useTranslation("networkCheck");
  const queryClient = useQueryClient();
  const { report, checking, retryingSourceId, failed, check, retry } = useNetworkCheck();
  // 全量检测与行内重试共用同一个 mutation: 任一在途时就禁止发起第二个请求, 否则行状态会与实际请求错位.
  const busy = checking || retryingSourceId != null;
  // 只在进入页面时判断一次; ref 挡住 StrictMode 的第二次 effect 与后续重渲染.
  const autoStarted = useRef(false);

  useEffect(() => {
    if (autoStarted.current || report != null || failed || checking) {
      return;
    }
    autoStarted.current = true;
    check();
  }, [check, checking, failed, report]);

  return (
    <Stack gap="lg">
      {/* (fork) 界面统一: 标题区用 PageHeader, 去掉限宽. */}
      <PageHeader
        title={t("title")}
        actions={
          // (fork) 来源可访问性与浏览器后端是两个检测对象; 页头这个一次全跑, 各区块的按钮只重跑自己的对象.
          <Button
            size="sm"
            variant="default"
            leftSection={<IconWorldSearch size={16} />}
            disabled={busy}
            onClick={() => {
              check();
              void queryClient.invalidateQueries({ queryKey: browserBackendsQueryKey() });
            }}
          >
            {t("rerunAll")}
          </Button>
        }
      />

      <BrowserBackendPanel />

      <NetworkCheckPanel
        report={report}
        checking={checking}
        busy={busy}
        failed={failed}
        retryingSourceId={retryingSourceId}
        onCheck={check}
        onRetry={retry}
      />
    </Stack>
  );
}
