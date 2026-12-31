import { Alert, Badge, Button, FileInput, Group, Stack, Text, Textarea } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cancelLoginWindowMutation,
  getConfigQueryKey,
  getLoginWindowOptions,
  getLoginWindowQueryKey,
  importSiteCookiesMutation,
  listCookiesOptions,
  listCookiesQueryKey,
  startLoginWindowMutation,
  testSiteLoginMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  CookieImportResponse,
  CookieItemResponse,
  CookieStatus,
  LoginWindowResponse,
} from "@/client/types.gen";
import { extractErrorCode, extractErrorMessage } from "@/lib/api-error";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { notificationColor, toneColor } from "@/lib/ui-colors";

const COOKIE_IMPORT_MODES = ["replace", "merge"] as const;

const STATUS_COLOR: Record<CookieStatus, string> = {
  valid: toneColor("success"),
  expiring_soon: toneColor("warning"),
  expired: toneColor("danger"),
  session: toneColor("neutral"),
};

function formatExpiry(expires: number | null | undefined): string {
  return expires == null ? "" : new Date(expires * 1000).toLocaleDateString();
}

/** 站点设置里每个站的 Cookie 区: 状态提示、导入弹窗、测试登录. 只显示名字与过期时间, 不显示值. */
/** 停用到期时间 (unix 秒) 按本地时区显示. */
function formatUntil(seconds: number | null | undefined): string {
  return seconds != null ? new Date(seconds * 1000).toLocaleString() : "";
}

export function SiteCookiePanel({ site, account }: { site: string; account?: string | null }) {
  // (fork) 多账号站: 给了 account 就是那个账号的 Cookie 与登录窗口
  const target = useMemo(
    () => (account == null ? { path: { site } } : { path: { site }, query: { account } }),
    [site, account],
  );
  const { t } = useTranslation(["settings", "common"]);
  const queryClient = useQueryClient();
  const [opened, setOpened] = useState(false);
  const [text, setText] = useState("");
  const [mode, setMode] = useState<"replace" | "merge">("replace");
  const [result, setResult] = useState<CookieImportResponse | null>(null);

  const { data: list } = useQuery(listCookiesOptions(target));
  const items: CookieItemResponse[] = list?.items ?? [];
  const expired = items.filter((item) => item.status === "expired");
  const expiring = items.filter((item) => item.status === "expiring_soon");

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: listCookiesQueryKey(target) });
    void queryClient.invalidateQueries({ queryKey: getConfigQueryKey() });
  };

  const importMutation = useMutation({
    ...importSiteCookiesMutation(),
    onSuccess: (response) => {
      setResult(response);
      setText("");
      refresh();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("siteCookie.importFailed")),
        color: toneColor("danger"),
      }),
  });

  const testMutation = useMutation({
    ...testSiteLoginMutation(),
    onError: (err) =>
      notifications.show({
        message: ((message) =>
          message.includes("unknown_exit")
            ? t("siteCookie.login.unknownExit")
            : message.includes("account_disabled")
              ? t("siteCookie.accountDisabled")
              : message)(extractErrorMessage(err, t("siteCookie.testFailed"))),
        color: toneColor("danger"),
      }),
  });
  const test = testMutation.data;

  const testSummary = (() => {
    if (test == null) return null;
    if (test.state === "logged_in")
      return {
        color: toneColor("success"),
        text: t("siteCookie.test.loggedIn", { marker: test.marker }),
      };
    if (test.state === "logged_out")
      return {
        color: toneColor("danger"),
        text: t("siteCookie.test.loggedOut", { marker: test.marker }),
      };
    switch (test.reason) {
      case "unsupported":
        return { color: toneColor("neutral"), text: t("siteCookie.test.unsupported") };
      case "no_cookie":
        return { color: toneColor("warning"), text: t("siteCookie.test.noCookie") };
      case "suspended":
        return {
          color: toneColor("danger"),
          text: t("siteCookie.test.suspended", { until: formatUntil(test.suspended_until) }),
        };
      case "blocked":
        return {
          color: toneColor("warning"),
          text: t("siteCookie.test.blocked", { failure: test.failure }),
        };
      case "network":
        return {
          color: toneColor("warning"),
          text: t("siteCookie.test.network", { failure: test.failure }),
        };
      default:
        return { color: toneColor("warning"), text: t("siteCookie.test.noMarker") };
    }
  })();

  // 登录窗口: 只有声明了登录表单的站才有. 账号密码在上面的站点设置里填 (x-secret 字段, 不回显), 这里只管开窗与状态.
  const hasLoginForm = list?.has_login_form === true;
  const loginKey = getLoginWindowQueryKey(target);
  const { data: login } = useQuery({
    ...getLoginWindowOptions(target),
    enabled: hasLoginForm,
    refetchInterval: (query) => (query.state.data?.state === "running" ? 2000 : false),
  });
  const loginState = login?.state;
  const previousLoginState = useRef(loginState);
  useEffect(() => {
    // 窗口登录成功后 cookie 已存进设置: 刷新 cookie 列表与设置
    if (previousLoginState.current === "running" && loginState === "succeeded") {
      void queryClient.invalidateQueries({ queryKey: listCookiesQueryKey(target) });
      void queryClient.invalidateQueries({ queryKey: getConfigQueryKey() });
    }
    previousLoginState.current = loginState;
  }, [loginState, queryClient, target]);

  const onLoginResponse = (response: LoginWindowResponse) =>
    queryClient.setQueryData(loginKey, response);
  const startLoginMutation = useMutation({
    ...startLoginWindowMutation(),
    onSuccess: onLoginResponse,
    onError: (err) => {
      const message = extractErrorMessage(err, t("siteCookie.login.startFailed"));
      const suspended = extractErrorCode(err) === "account_suspended"; // (fork)
      const known = message.includes("missing_credentials")
        ? t("siteCookie.login.missingCredentials")
        : suspended || message.includes("account_suspended")
          ? t("siteCookie.login.suspended")
          : message.includes("unknown_exit")
            ? t("siteCookie.login.unknownExit")
            : message;
      notifications.show({ message: known, color: toneColor("danger") });
    },
  });
  const cancelLoginMutation = useMutation({
    ...cancelLoginWindowMutation(),
    onSuccess: onLoginResponse,
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });
  const loginSummary = (() => {
    switch (login?.state) {
      case "running":
        return { color: toneColor("progress"), text: t("siteCookie.login.running") };
      case "succeeded":
        return {
          color: toneColor("success"),
          text: t("siteCookie.login.succeeded", { names: (login.cookie_names ?? []).join(", ") }),
        };
      case "timeout":
        return { color: toneColor("warning"), text: t("siteCookie.login.timeout") };
      case "cancelled":
        return { color: toneColor("neutral"), text: t("siteCookie.login.cancelled") };
      case "failed": {
        const reason = login.reason ?? "";
        return {
          color: toneColor("danger"),
          text: t("siteCookie.login.failed", {
            reason: t(`siteCookie.login.reason.${reason}`, { defaultValue: reason }),
          }),
        };
      }
      default:
        return null;
    }
  })();

  const submit = () => importMutation.mutate({ ...target, body: { text, mode } });

  return (
    <Stack
      gap="xs"
      mt="md"
      data-testid={`site-cookie-${site}${account == null ? "" : `-${account}`}`}
    >
      <Group justify="space-between">
        <Text size="sm" fw={500}>
          {t("siteCookie.title")}
        </Text>
        <Group gap="xs">
          <Button
            size="xs"
            variant="light"
            onClick={() => {
              setResult(null);
              setOpened(true);
            }}
          >
            {t("siteCookie.import")}
          </Button>
          <Button
            size="xs"
            variant="default"
            loading={testMutation.isPending}
            onClick={() => testMutation.mutate(target)}
          >
            {t("siteCookie.testLogin")}
          </Button>
        </Group>
      </Group>

      {items.length > 0 && (
        <Group gap={6}>
          {items.map((item) => (
            <Badge key={item.name} color={STATUS_COLOR[item.status]} variant="light">
              {item.name}
              {item.expires != null ? ` · ${formatExpiry(item.expires)}` : ""}
            </Badge>
          ))}
        </Group>
      )}
      {expired.length > 0 && (
        <Alert color={toneColor("danger")} variant="light">
          {t("siteCookie.expired", { names: expired.map((item) => item.name).join(", ") })}
        </Alert>
      )}
      {expired.length === 0 && expiring.length > 0 && (
        <Alert color={toneColor("warning")} variant="light">
          {t("siteCookie.expiring", { names: expiring.map((item) => item.name).join(", ") })}
        </Alert>
      )}
      {hasLoginForm && (
        <Stack gap={4} data-testid={`site-login-${site}${account == null ? "" : `-${account}`}`}>
          <Group justify="space-between">
            <Text size="xs" c="dimmed" style={{ flex: 1 }}>
              {t("siteCookie.login.hint")}
            </Text>
            {login?.state === "running" ? (
              <Button
                size="xs"
                variant="default"
                loading={cancelLoginMutation.isPending}
                onClick={() => cancelLoginMutation.mutate(target)}
              >
                {t("siteCookie.login.cancel")}
              </Button>
            ) : (
              <Button
                size="xs"
                variant="light"
                loading={startLoginMutation.isPending}
                onClick={() => startLoginMutation.mutate(target)}
              >
                {t("siteCookie.login.button")}
              </Button>
            )}
          </Group>
          {loginSummary != null && (
            <Alert color={loginSummary.color} variant="light">
              {loginSummary.text}
            </Alert>
          )}
        </Stack>
      )}
      {testSummary != null && (
        <Alert color={testSummary.color} variant="light">
          <Stack gap={2}>
            <Text size="sm">{testSummary.text}</Text>
            {test != null && test.sent_cookies != null && test.sent_cookies.length > 0 && (
              <Text size="xs" c="dimmed">
                {t("siteCookie.test.sent", { names: test.sent_cookies.join(", ") })}
              </Text>
            )}
          </Stack>
        </Alert>
      )}

      <FormModal
        opened={opened}
        onClose={() => setOpened(false)}
        title={t("siteCookie.title")}
        size="simple"
        submitting={importMutation.isPending}
        submitDisabled={text.trim() === ""}
        submitLabel={t("siteCookie.doImport")}
        cancelLabel={t("siteCookie.close")}
        onSubmit={submit}
      >
        <Stack gap="md">
          <Text size="sm" c="dimmed">
            {t("siteCookie.hint")}
          </Text>
          <Textarea
            autosize
            minRows={5}
            maxRows={12}
            value={text}
            onChange={(event) => setText(event.currentTarget.value)}
            placeholder={t("siteCookie.placeholder")}
          />
          <FileInput
            clearable
            placeholder={t("siteCookie.pickFile")}
            onChange={(file) => {
              if (file != null) void file.text().then(setText);
            }}
          />
          <EnumToggle
            options={COOKIE_IMPORT_MODES}
            value={mode}
            onChange={setMode}
            getLabel={(value) => t(`siteCookie.mode.${value}`)}
          />
          {mode === "replace" && (
            <Text size="xs" c="dimmed">
              {t("siteCookie.replaceNote")}
            </Text>
          )}
          {result != null && result.suspended_until != null && (
            <Text size="sm" c={toneColor("danger")}>
              {t("siteCookie.suspendedNote", { until: formatUntil(result.suspended_until) })}
            </Text>
          )}
          {result != null && (
            <Stack gap={4}>
              <Text size="sm" fw={500}>
                {t("siteCookie.imported", { total: result.imported.length })}
              </Text>
              <Group gap={6}>
                {result.imported.map((item) => (
                  <Badge key={item.name} color={STATUS_COLOR[item.status]} variant="light">
                    {item.name}
                    {item.expires != null ? ` · ${formatExpiry(item.expires)}` : ""}
                  </Badge>
                ))}
              </Group>
              {result.skipped.length > 0 && (
                <Text size="xs" c="dimmed">
                  {t("siteCookie.skipped", {
                    items: result.skipped
                      .map((item) => `${item.name || "?"} (${item.domain ?? "-"})`)
                      .join(", "),
                  })}
                </Text>
              )}
            </Stack>
          )}
        </Stack>
      </FormModal>
    </Stack>
  );
}
