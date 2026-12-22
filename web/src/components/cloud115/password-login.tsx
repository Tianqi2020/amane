// (fork) 用账号密码登录 115 的表单. 账号密码先存进设置再登录: 登录过期后, 后端用它自动重新登录.
import { Button, Group, PasswordInput, Stack, Text, TextInput } from "@mantine/core";
import { IconLogin2 } from "@tabler/icons-react";
import { type FormEvent, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cloud115PasswordLoginMutation,
  cloud115SmsLoginMutation,
  getConfigQueryKey,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import type { Cloud115PasswordLogin } from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";
import { useRefreshCloud115 } from "./use-cloud115";

const SMS_CODE = /^\d{4,8}$/;

export function PasswordLogin({
  saved,
  onDone,
  onScan,
  scanning,
}: {
  /** 设置里已有账号和密码: 直接登录, 不用再填. */
  saved: boolean;
  onDone: () => void;
  onScan: () => void;
  scanning: boolean;
}) {
  const { t } = useTranslation("cloud115");
  const { t: tc } = useTranslation("common");
  const refresh = useRefreshCloud115();
  const [editing, setEditing] = useState(false);
  const [account, setAccount] = useState("");
  const [password, setPassword] = useState("");
  const [askCode, setAskCode] = useState(false);
  const [code, setCode] = useState("");

  const onLogin = (data: Cloud115PasswordLogin) => {
    if (data.state === "sms_sent") {
      setCode("");
      setAskCode(true);
    } else {
      onDone();
    }
  };
  // 失败原因留在表单里显示, 不另弹提示
  const login = useAppMutation({
    mutationOptions: cloud115PasswordLoginMutation(),
    onSuccess: onLogin,
    errorMessage: () => null,
  });
  const sms = useAppMutation({
    mutationOptions: cloud115SmsLoginMutation(),
    onSuccess: onLogin,
    errorMessage: () => null,
  });
  const save = useAppMutation({
    mutationOptions: updateConfigMutation(),
    invalidates: [getConfigQueryKey()],
    onSuccess: () => {
      setEditing(false);
      setPassword("");
      refresh();
      login.mutate({});
    },
    errorMessage: () => null,
  });

  const busy = save.isPending || login.isPending || sms.isPending;
  const failure = save.error ?? sms.error ?? login.error;
  const showForm = !saved || editing;
  const start = () => {
    sms.reset();
    save.reset();
    login.mutate({});
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (askCode) {
      login.reset();
      sms.mutate({ body: { code: code.trim() } });
    } else if (showForm) {
      login.reset();
      save.mutate({
        body: { cloud115: { login_username: account.trim(), login_password: password } },
      });
    } else {
      start();
    }
  };
  const incomplete = askCode
    ? !SMS_CODE.test(code.trim())
    : showForm && (account.trim() === "" || password === "");

  return (
    <form onSubmit={submit}>
      <Stack gap="sm" maw="28rem">
        {askCode ? (
          <TextInput
            label={t("login.code")}
            description={t("login.codeHint")}
            value={code}
            onChange={(e) => setCode(e.currentTarget.value)}
            inputMode="numeric"
            autoComplete="one-time-code"
            autoFocus
          />
        ) : showForm ? (
          <>
            <TextInput
              label={t("login.account")}
              description={t("login.accountHint")}
              value={account}
              onChange={(e) => setAccount(e.currentTarget.value)}
              autoComplete="username"
            />
            <PasswordInput
              label={t("login.password")}
              value={password}
              onChange={(e) => setPassword(e.currentTarget.value)}
              autoComplete="current-password"
            />
          </>
        ) : (
          <Text size="sm">{t("login.savedHint")}</Text>
        )}
        {failure !== null && !busy && (
          <Text size="sm" c={toneColor("danger")} data-testid="cloud115-login-error">
            {extractErrorMessage(failure, tc("toast.operationFailed"))}
          </Text>
        )}
        <Group gap="xs">
          <Button
            type="submit"
            size="sm"
            leftSection={<IconLogin2 size={16} />}
            loading={busy}
            disabled={incomplete}
          >
            {t(askCode ? "login.submitCode" : "login.byPassword")}
          </Button>
          {askCode && (
            <>
              <Button size="sm" variant="default" disabled={busy} onClick={start}>
                {t("login.resend")}
              </Button>
              <Button size="sm" variant="default" disabled={busy} onClick={() => setAskCode(false)}>
                {t("login.cancel")}
              </Button>
            </>
          )}
          {!askCode && saved && (
            <Button
              size="sm"
              variant="default"
              disabled={busy}
              onClick={() => setEditing((value) => !value)}
            >
              {t(editing ? "login.cancel" : "login.change")}
            </Button>
          )}
          {!askCode && (
            <Button size="sm" variant="subtle" disabled={busy} loading={scanning} onClick={onScan}>
              {t("login.scan")}
            </Button>
          )}
        </Group>
      </Stack>
    </form>
  );
}
