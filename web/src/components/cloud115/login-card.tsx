import { Button, Center, Group, Loader, Paper, Stack, Text, Title } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconQrcode } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cloud115AccountOptions,
  cloud115LogoutMutation,
  cloud115QrcodeMutation,
} from "@/client/@tanstack/react-query.gen";
import { cloud115LoginStatus } from "@/client/sdk.gen";
import type {
  Cloud115Login,
  Cloud115LoginApp,
  Cloud115QrStatus,
  Cloud115QrToken,
} from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { notificationColor, toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";
import { formatTime } from "./format";
import { useRefreshCloud115 } from "./use-cloud115";

/** 状态接口由 115 挂起约 30 秒; 立刻返回或出错时隔这么久再问, 免得空转. */
const POLL_GAP_MS = 1_500;

/** 二维码与扫码状态. 组件卸载或换码时停止轮询. */
function QrPanel({
  token,
  onDone,
  onRefresh,
  onCancel,
  refreshing,
}: {
  token: Cloud115QrToken;
  onDone: () => void;
  onRefresh: () => void;
  onCancel: () => void;
  refreshing: boolean;
}) {
  const { t } = useTranslation("cloud115");
  const [status, setStatus] = useState<Cloud115QrStatus>("waiting");
  const [error, setError] = useState<string | null>(null);
  const [imageFailed, setImageFailed] = useState(false);
  const done = useRef(onDone);
  useEffect(() => {
    done.current = onDone;
  }, [onDone]);

  useEffect(() => {
    const abort = new AbortController();
    const poll = async () => {
      while (!abort.signal.aborted) {
        const { data, error: failure } = await cloud115LoginStatus({
          query: { uid: token.uid, time: token.time, sign: token.sign },
          signal: abort.signal,
        });
        if (abort.signal.aborted) return;
        if (data === undefined) {
          setError(extractErrorMessage(failure, ""));
        } else {
          setError(null);
          setStatus(data.status);
          if (data.status === "confirmed") {
            done.current();
            return;
          }
          if (data.status === "expired" || data.status === "canceled") return;
        }
        await new Promise((resolve) => setTimeout(resolve, POLL_GAP_MS));
      }
    };
    void poll();
    return () => abort.abort();
  }, [token]);

  const over = status === "expired" || status === "canceled";
  return (
    <Group gap="md" align="flex-start" wrap="wrap">
      <Center
        w={180}
        h={180}
        style={{
          flexShrink: 0,
          // 二维码要黑码白底才扫得出, 深色主题下也一样
          background: "var(--mantine-color-white)",
          border: "1px solid var(--mantine-color-default-border)",
          borderRadius: "var(--mantine-radius-md)",
          overflow: "hidden",
        }}
      >
        {imageFailed ? (
          <Text size="xs" c="dark" ta="center" p="sm">
            {t("login.qrFailed")}
          </Text>
        ) : (
          <img
            src={token.image_url}
            alt=""
            aria-label={t("login.scan")}
            width={172}
            height={172}
            style={{ opacity: over ? 0.15 : 1 }}
            onError={() => setImageFailed(true)}
          />
        )}
      </Center>
      <Stack gap="xs" style={{ flex: "1 1 14rem", minWidth: 0 }}>
        <Text
          size="sm"
          fw={600}
          c={over ? toneColor("warning") : status === "scanned" ? toneColor("progress") : undefined}
          data-testid="cloud115-qr-status"
        >
          {t(`login.status.${status}`)}
        </Text>
        {error !== null && (
          <Text size="sm" c={toneColor("danger")}>
            {error}
          </Text>
        )}
        <Group gap="xs">
          <Button
            size="xs"
            variant={over ? "filled" : "default"}
            loading={refreshing}
            onClick={onRefresh}
          >
            {t("login.refresh")}
          </Button>
          <Button size="xs" variant="default" onClick={onCancel}>
            {t("login.cancel")}
          </Button>
        </Group>
      </Stack>
    </Group>
  );
}

function LoggedIn({ login }: { login: Cloud115Login }) {
  const { t } = useTranslation("cloud115");
  const refresh = useRefreshCloud115();
  // 每次都会向 115 发请求, 只在点按钮时查
  const account = useQuery({ ...cloud115AccountOptions(), enabled: false, retry: false });
  const logout = useAppMutation({ mutationOptions: cloud115LogoutMutation(), onSuccess: refresh });
  const data = account.data;
  const check = async () => {
    const result = await account.refetch();
    // 查询时发现登录失效, 后端会清掉本机的登录信息
    if (result.isError) refresh();
  };
  return (
    <Group justify="space-between" align="flex-start" gap="sm" wrap="wrap">
      <Stack gap={2} style={{ flex: "1 1 16rem", minWidth: 0 }}>
        <Text size="sm" fw={600}>
          {login.user_name ?? login.user_id}
        </Text>
        <Text size="xs" c="dimmed">
          {t("login.since", {
            time: formatTime(login.logged_in_at),
            app: t(`app.${login.app}`),
          })}
        </Text>
        {data && !account.isError && (
          <Text size="sm">
            {[
              data.vip,
              data.space_total != null &&
                t("login.space", {
                  used: formatFileSize(data.space_used),
                  total: formatFileSize(data.space_total),
                }),
            ]
              .filter(Boolean)
              .join(" · ")}
          </Text>
        )}
        {account.isError && (
          <Text size="sm" c={toneColor("danger")}>
            {extractErrorMessage(account.error, t("loadFailed"))}
          </Text>
        )}
      </Stack>
      <Group gap="xs" style={{ flexShrink: 0 }}>
        <Button
          size="xs"
          variant="default"
          loading={account.isFetching}
          onClick={() => void check()}
        >
          {t("login.check")}
        </Button>
        <Button
          size="xs"
          variant="light"
          color={toneColor("danger")}
          loading={logout.isPending}
          onClick={() => {
            void confirm({
              title: t("login.logout"),
              message: t("login.logoutConfirm"),
              confirmLabel: t("login.logout"),
            }).then((ok) => {
              if (ok) logout.mutate({});
            });
          }}
        >
          {t("login.logout")}
        </Button>
      </Group>
    </Group>
  );
}

export function LoginCard({
  login,
  loginApp,
}: {
  login: Cloud115Login | null;
  loginApp: Cloud115LoginApp;
}) {
  const { t } = useTranslation("cloud115");
  const refresh = useRefreshCloud115();
  const [token, setToken] = useState<Cloud115QrToken | null>(null);
  const qrcode = useAppMutation({
    mutationOptions: cloud115QrcodeMutation(),
    onSuccess: setToken,
  });
  const start = () => qrcode.mutate({});
  return (
    <Paper withBorder radius="md" p="md">
      <Stack gap="sm">
        <Title order={4}>{t("login.title")}</Title>
        {login !== null ? (
          <LoggedIn login={login} />
        ) : (
          <>
            <Text size="sm" c="dimmed">
              {t("login.hint", { app: t(`app.${loginApp}`) })}
            </Text>
            {token !== null ? (
              <QrPanel
                key={token.uid}
                token={token}
                refreshing={qrcode.isPending}
                onRefresh={start}
                onCancel={() => setToken(null)}
                onDone={() => {
                  setToken(null);
                  notifications.show({
                    message: t("login.done"),
                    color: notificationColor("success"),
                  });
                  refresh();
                }}
              />
            ) : (
              <Group>
                <Button
                  size="sm"
                  leftSection={
                    qrcode.isPending ? <Loader size={14} color="white" /> : <IconQrcode size={16} />
                  }
                  disabled={qrcode.isPending}
                  onClick={start}
                >
                  {t("login.scan")}
                </Button>
              </Group>
            )}
          </>
        )}
      </Stack>
    </Paper>
  );
}
