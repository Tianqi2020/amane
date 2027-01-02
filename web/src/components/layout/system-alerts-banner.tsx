import { Alert, Button, Group, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertTriangle } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import {
  getSystemAlertsQueryKey,
  dismissManualOpsAlertMutation,
  openCornerWindowMutation,
  retryLoginCircuitMutation,
  retryManualOpsMutation,
} from "@/client/@tanstack/react-query.gen";
import type { SystemAlertResponse } from "@/client";
import { BackgroundFailureActions } from "@/components/layout/background-failure-actions";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { useSystemAlerts } from "@/hooks/use-system-alerts";
import { isRecord } from "@/lib/utils";
import { confirm } from "@/lib/confirm";

/** (fork) 写盘恢复告警上列出的记录, 「知道了」「再试一次」带回. */
const seenTokens = (alert: SystemAlertResponse, key: "seen_kept" | "seen_offline") =>
  (alert.params[key] ?? "").split(",").filter(Boolean);

/**
 * 全局告警栏: 只扫描的库里的同番号提醒、站点登录失效 (已熔断、刮削暂停) 与设置里用到的可选依赖缺失, 每页顶部显示.
 * 文案按告警的 code 本地化; 「重试」只是解除熔断, 之后的刮削重新发请求.
 * (fork) 角落小窗等确认 (`corner_window_required`): 「打开验证窗口」在屏幕角落开小窗, 过了或超时才返回; 过了后端清掉这条告警.
 */
export function SystemAlertsBanner() {
  const { t, i18n } = useTranslation("common");
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { data } = useSystemAlerts();
  const retry = useAppMutation({
    mutationOptions: retryLoginCircuitMutation(),
    invalidates: [getSystemAlertsQueryKey()],
    onSuccess: () => {
      notifications.show({
        color: "teal",
        message: t("systemAlerts.retried"),
      });
      void queryClient.invalidateQueries({
        queryKey: getSystemAlertsQueryKey(),
      });
    },
  });

  const dismissOps = useAppMutation({
    mutationOptions: dismissManualOpsAlertMutation(),
    invalidates: [getSystemAlertsQueryKey()],
  });

  const retryOps = useAppMutation({
    mutationOptions: retryManualOpsMutation(),
    invalidates: [getSystemAlertsQueryKey()],
  });

  const openWindow = useAppMutation({
    mutationOptions: openCornerWindowMutation(),
    invalidates: [getSystemAlertsQueryKey()],
    onSuccess: (result) => {
      notifications.show(
        result.passed
          ? {
              color: "teal",
              message: t("systemAlerts.cornerWindowRequired.passed", {
                site: result.site,
              }),
            }
          : {
              color: "yellow",
              message: t("systemAlerts.cornerWindowRequired.failed", {
                site: result.site,
                code: result.code ?? "",
              }),
            },
      );
    },
    errorMessage: (error: unknown) =>
      isRecord(error) && error.detail === "corner_window_unavailable"
        ? t("systemAlerts.cornerWindowRequired.unavailable")
        : undefined,
  });

  const items = data?.items ?? [];
  if (items.length === 0) return null;
  return (
    <Stack gap="xs" mb="md">
      {items.map((alert) => (
        <Alert
          key={alert.key}
          color={alert.severity === "error" ? "red" : "yellow"}
          variant="filled"
          icon={<IconAlertTriangle size={18} />}
          title={alertTitle(t, alert)}
        >
          <Group gap="sm" justify="space-between" wrap="wrap">
            <Text size="sm">{alertBody(t, alert, i18n.language)}</Text>
            <AlertActions
              alert={alert}
              retrying={retry.isPending}
              onRetry={(site, account) =>
                retry.mutate(account ? { path: { site }, query: { account } } : { path: { site } })
              }
              opening={openWindow.isPending}
              onOpenWindow={(site) => openWindow.mutate({ path: { site } })}
              onDismiss={() => {
                const tokens = seenTokens(alert, "seen_kept");
                void confirm({
                  title: t("systemAlerts.manualOpsRecovered.dismiss"),
                  message: t("systemAlerts.manualOpsRecovered.dismissConfirm"),
                  confirmLabel: t("systemAlerts.manualOpsRecovered.dismiss"),
                }).then((ok) => {
                  if (ok) dismissOps.mutate({ body: { tokens } });
                });
              }}
              retryingOps={retryOps.isPending}
              onRetryOps={() =>
                retryOps.mutate({ body: { tokens: seenTokens(alert, "seen_offline") } })
              }
              onSettings={() =>
                void navigate({
                  to: "/settings",
                  search: { section: settingsSection(alert.code) },
                })
              }
            />
          </Group>
        </Alert>
      ))}
    </Stack>
  );
}

type CommonT = ReturnType<typeof useTranslation<"common">>["t"];

/** 「打开设置」落到哪一节: 论坛告警 -> 论坛; 角落小窗 (设置在网络 / 浏览器里)、Surfshark 节点 -> 网络; 其余 -> 刮削. */
function settingsSection(code: string): string {
  if (code.startsWith("forum_")) return "forum";
  if (code === "corner_window_required" || code === "surfshark_unavailable") return "network";
  return "scraping";
}

/** 账号停用的恢复时间 (unix 秒) 按本地时区显示. */
function suspendedUntil(alert: SystemAlertResponse): string {
  const seconds = Number(alert.params.until);
  return Number.isFinite(seconds) && seconds > 0 ? new Date(seconds * 1000).toLocaleString() : "";
}

/** (fork) 站点名; 其他账号带上账号名. */
function siteLabel(alert: SystemAlertResponse): string {
  const { site = "", account } = alert.params;
  return account ? `${site} · ${account}` : site;
}

function alertTitle(t: CommonT, alert: SystemAlertResponse): string {
  const site = siteLabel(alert);
  if (alert.code === "background_failure") return alert.params.title ?? ""; // (fork)
  if (alert.code === "revive_skipped_writes") {
    return t("systemAlerts.reviveSkippedWrites.title", { value: alert.params.value ?? "" }); // (fork)
  }
  if (alert.code === "revive_skipped_account") {
    return t("systemAlerts.reviveSkippedAccount.title", { value: alert.params.value ?? "" }); // (fork)
  }
  if (alert.code === "site_login_lost") return t("systemAlerts.siteLoginLost.title", { site });
  if (alert.code === "site_account_suspended") {
    return t("systemAlerts.siteAccountSuspended.title", { site });
  }
  if (alert.code === "on_demand_fallback") {
    return t("systemAlerts.onDemandFallback.title", {
      sites: alert.params.sites ?? "",
    });
  }
  if (alert.code === "forum_login_required") return t("systemAlerts.forumLoginRequired.title");
  if (alert.code === "forum_challenge_required") {
    return t("systemAlerts.forumChallengeRequired.title");
  }
  if (alert.code === "corner_window_required") {
    return t("systemAlerts.cornerWindowRequired.title", { site });
  }
  if (alert.code === "surfshark_unavailable") {
    return t("systemAlerts.surfsharkUnavailable.title"); // (fork)
  }
  if (alert.code === "database_backup_cleanup") {
    return t("systemAlerts.backupCleanup.title"); // (fork)
  }
  if (alert.code === "database_backup_disk") return t("systemAlerts.backupDisk.title"); // (fork)
  if (alert.code === "database_backup_daily") return t("systemAlerts.backupDaily.title"); // (fork)
  if (alert.code === "manual_ops_recovered") return t("systemAlerts.manualOpsRecovered.title"); // (fork)
  if (alert.code === "cloud115_apply_stale") return t("systemAlerts.cloud115ApplyStale.title"); // (fork)
  if (alert.code === "library_io_stuck") {
    return t("systemAlerts.libraryIoStuck.title", { library: alert.params.library ?? "" }); // (fork)
  }
  if (alert.code === "library_trash_clear_stuck") {
    return t("systemAlerts.trashClearStuck.title", { library: alert.params.library ?? "" }); // (fork)
  }
  if (alert.code === "scan_only_duplicates") {
    return t("systemAlerts.scanOnlyDuplicates.title", {
      library: alert.params.library ?? "",
      groups: alert.params.count ?? "",
    });
  }
  if (alert.code === "missing_files_held") {
    return t("systemAlerts.missingFilesHeld.title", {
      library: alert.params.library ?? "",
      files: alert.params.count ?? "",
    });
  }
  if (alert.code === "cloud115_repack_stopped") {
    return t(
      alert.params.reason === "trial_done"
        ? "systemAlerts.repackStopped.trialDone"
        : "systemAlerts.repackStopped.title",
    );
  }
  if (alert.code === "cloud115_transfer_stopped") return t("systemAlerts.transferStopped.title");
  if (alert.code === "transcode_stopped") return t("systemAlerts.transcodeStopped.title"); // (fork)
  if (alert.code === "transcode_turn") return t("systemAlerts.transcodeTurn.title"); // (fork)
  // (fork) 没登记的代号不能说成缺依赖.
  if (alert.code !== "missing_dependency") return t("systemAlerts.unknown.title");
  return t("systemAlerts.missingDependency.title", {
    package: alert.params.package ?? "",
    fix: alert.params.fix ?? "",
  });
}

function alertBody(t: CommonT, alert: SystemAlertResponse, language?: string): string {
  const site = siteLabel(alert);
  if (alert.code === "background_failure") {
    // (fork)
    return t("systemAlerts.backgroundFailure.body", {
      reason: alert.params.reason ?? "",
      hint: alert.params.hint ?? "",
    });
  }
  if (alert.code === "revive_skipped_writes") return t("systemAlerts.reviveSkippedWrites.body"); // (fork)
  if (alert.code === "revive_skipped_account") return t("systemAlerts.reviveSkippedAccount.body"); // (fork)
  if (alert.code === "site_login_lost") return t("systemAlerts.siteLoginLost.body", { site });
  if (alert.code === "site_account_suspended") {
    return t("systemAlerts.siteAccountSuspended.body", {
      site,
      until: suspendedUntil(alert),
    });
  }
  if (alert.code === "on_demand_fallback") {
    return t("systemAlerts.onDemandFallback.body", {
      sites: alert.params.sites ?? "",
    });
  }
  if (alert.code === "forum_login_required") return t("systemAlerts.forumLoginRequired.body");
  if (alert.code === "forum_challenge_required") {
    return t("systemAlerts.forumChallengeRequired.body");
  }
  if (alert.code === "corner_window_required") {
    return t("systemAlerts.cornerWindowRequired.body", { site });
  }
  if (alert.code === "surfshark_unavailable") {
    // (fork)
    return t("systemAlerts.surfsharkUnavailable.body", { reason: alert.params.reason ?? "" });
  }
  if (alert.code === "library_io_stuck") return t("systemAlerts.libraryIoStuck.body"); // (fork)
  if (alert.code === "library_trash_clear_stuck") return t("systemAlerts.trashClearStuck.body"); // (fork)
  if (alert.code === "cloud115_apply_stale") {
    return t("systemAlerts.cloud115ApplyStale.body", { value: alert.params.count ?? "" }); // (fork)
  }
  if (alert.code === "manual_ops_recovered") {
    // (fork)
    return t("systemAlerts.manualOpsRecovered.body", {
      finished: alert.params.finished ?? "0",
      reverted: alert.params.reverted ?? "0",
      kept: alert.params.kept ?? "0",
      detail: alert.params.detail ?? "",
    });
  }
  if (alert.code === "database_backup_disk") {
    // (fork)
    // (fork, Q619) 自动清理开着时不能还说「暂不自动清理」
    const key = alert.params.cleanup === "on" ? "bodyCleanupOn" : "body";
    return t(`systemAlerts.backupDisk.${key}`, {
      value: alert.params.count ?? "",
      size: alert.params.size ?? "",
      percent: alert.params.percent ?? "",
      free: alert.params.free ?? "",
    });
  }
  if (alert.code === "database_backup_daily") {
    // (fork)
    return t("systemAlerts.backupDaily.body", { detail: alert.params.detail ?? "" });
  }
  if (alert.code === "database_backup_cleanup") {
    // (fork)
    return alert.params.reason
      ? t("systemAlerts.backupCleanup.stopped", {
          detail: alert.params.detail || alert.params.reason,
        })
      : t("systemAlerts.backupCleanup.body", {
          value: alert.params.count ?? "",
          detail: alert.params.detail ?? "",
        });
  }
  if (alert.code === "scan_only_duplicates") {
    // (fork) 清单里的版本说明由后端拼好, 中英各一份.
    const english = language?.startsWith("en") ? alert.params.detail_en : undefined;
    return t("systemAlerts.scanOnlyDuplicates.body", {
      detail: english ?? alert.params.detail ?? "",
    });
  }
  if (alert.code === "missing_files_held") {
    return alert.params.reason === "empty_root"
      ? t("systemAlerts.missingFilesHeld.bodyEmptyRoot")
      : t("systemAlerts.missingFilesHeld.body");
  }
  if (alert.code === "cloud115_repack_stopped") {
    return alert.params.reason === "trial_done"
      ? t("systemAlerts.repackStopped.trialDoneBody")
      : t("systemAlerts.repackStopped.body", { detail: alert.params.detail ?? "" });
  }
  if (alert.code === "cloud115_transfer_stopped") {
    return t("systemAlerts.transferStopped.body", { detail: alert.params.detail ?? "" });
  }
  if (alert.code === "transcode_stopped") {
    // (fork)
    const reason: string = t(`transcode:stopped.${alert.params.reason}` as never, {
      defaultValue: alert.params.detail ?? "",
    });
    return t("systemAlerts.transcodeStopped.body", { reason });
  }
  if (alert.code === "transcode_turn") {
    // (fork)
    return t("systemAlerts.transcodeTurn.body", {
      count: Number(alert.params.count ?? 0),
      error: alert.params.error ?? "",
    });
  }
  // (fork)
  if (alert.code !== "missing_dependency") {
    return t("systemAlerts.unknown.body", { code: alert.code });
  }
  return t("systemAlerts.missingDependency.body", {
    package: alert.params.package ?? "",
    fix: alert.params.fix ?? "",
  });
}

function AlertActions({
  alert,
  retrying,
  onRetry,
  opening,
  onOpenWindow,
  onDismiss,
  retryingOps,
  onRetryOps,
  onSettings,
}: {
  alert: SystemAlertResponse;
  retrying: boolean;
  onRetry: (site: string, account: string | undefined) => void;
  opening: boolean;
  onOpenWindow: (site: string) => void;
  onDismiss: () => void;
  retryingOps: boolean;
  onRetryOps: () => void;
  onSettings: () => void;
}) {
  const { t } = useTranslation("common");
  if (
    alert.code === "background_failure" ||
    alert.code === "revive_skipped_writes" ||
    alert.code === "revive_skipped_account"
  ) {
    return <BackgroundFailureActions alert={alert} />; // (fork)
  }
  if (alert.code === "manual_ops_recovered") {
    // (fork) 盘读不到留下的只能再试 (记录不能丢); 别的拿不准项用户处理完点掉 (只删记录)
    const offline = Number(alert.params.offline ?? 0);
    return (
      <Group gap="xs">
        {offline > 0 && (
          <Button
            size="xs"
            color="white"
            variant="white"
            c="yellow.9"
            loading={retryingOps}
            onClick={onRetryOps}
          >
            {t("systemAlerts.manualOpsRecovered.retry")}
          </Button>
        )}
        {Number(alert.params.kept ?? 0) > offline || offline === 0 ? (
          <Button size="xs" variant="outline" color="white" onClick={onDismiss}>
            {t("systemAlerts.manualOpsRecovered.dismiss")}
          </Button>
        ) : null}
      </Group>
    );
  }
  if (alert.code === "cloud115_repack_stopped" || alert.code === "cloud115_transfer_stopped") {
    const tab = alert.code === "cloud115_repack_stopped" ? "originals" : "transfers";
    return (
      <Button
        size="xs"
        variant="outline"
        color="white"
        renderRoot={(props) => <Link to="/cloud115" search={{ tab }} {...props} />}
      >
        {t("systemAlerts.repackStopped.open")}
      </Button>
    );
  }
  if (alert.code === "cloud115_apply_stale") {
    // (fork, R-94)
    return (
      <Button
        size="xs"
        variant="outline"
        color="white"
        renderRoot={(props) => <Link to="/cloud115" search={{ tab: "plan" }} {...props} />}
      >
        {t("systemAlerts.repackStopped.open")}
      </Button>
    );
  }
  if (alert.code === "transcode_stopped") {
    // (fork)
    return (
      <Button
        size="xs"
        variant="outline"
        color="white"
        renderRoot={(props) => <Link to="/transcode" {...props} />}
      >
        {t("systemAlerts.transcodeStopped.open")}
      </Button>
    );
  }
  if (alert.code === "transcode_turn") {
    // (fork)
    return (
      <Button
        size="xs"
        variant="outline"
        color="white"
        renderRoot={(props) => <Link to="/transcode" search={{ tab: "replace" }} {...props} />}
      >
        {t("systemAlerts.transcodeStopped.open")}
      </Button>
    );
  }
  if (
    alert.code === "database_backup_cleanup" ||
    alert.code === "database_backup_disk" ||
    alert.code === "database_backup_daily"
  ) {
    // (fork) 「占用与清理」是数据页的默认分页
    return (
      <Button
        size="xs"
        variant="outline"
        color="white"
        renderRoot={(props) => <Link to="/data" search={{ tab: "usage" }} {...props} />}
      >
        {t("systemAlerts.repackStopped.open")}
      </Button>
    );
  }
  if (alert.code === "corner_window_required") {
    // (fork) 用户点了才开窗: 开窗前先问 (设置 corner_window.confirm)
    return (
      <Group gap="xs">
        <Button
          size="xs"
          color="white"
          variant="white"
          c="yellow.9"
          loading={opening}
          onClick={() => onOpenWindow(alert.params.site ?? "")}
        >
          {t("systemAlerts.cornerWindowRequired.open")}
        </Button>
        <Button size="xs" variant="outline" color="white" onClick={onSettings}>
          {t("systemAlerts.openSettings")}
        </Button>
      </Group>
    );
  }
  if (alert.code === "site_account_suspended") {
    // 停用到期前重新导入 Cookie 与重试都没有用: 只给设置入口, 不给重试按钮.
    return (
      <Button size="xs" variant="outline" color="white" onClick={onSettings}>
        {t("systemAlerts.openSettings")}
      </Button>
    );
  }
  if (alert.code === "forum_login_required" || alert.code === "forum_challenge_required") {
    return (
      <Button size="xs" variant="outline" color="white" onClick={onSettings}>
        {t("systemAlerts.openSettings")}
      </Button>
    );
  }
  if (alert.code !== "site_login_lost") return null;
  return (
    <Group gap="xs">
      <Button
        size="xs"
        color="white"
        variant="white"
        c="red"
        loading={retrying}
        onClick={() => onRetry(alert.params.site ?? "", alert.params.account)}
      >
        {t("systemAlerts.retry")}
      </Button>
      <Button size="xs" variant="outline" color="white" onClick={onSettings}>
        {t("systemAlerts.openSettings")}
      </Button>
    </Group>
  );
}
