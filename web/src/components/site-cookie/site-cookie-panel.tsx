import {
  Alert,
  Badge,
  Button,
  FileInput,
  Group,
  Modal,
  SegmentedControl,
  Stack,
  Text,
  Textarea,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getConfigQueryKey,
  importSiteCookiesMutation,
  listCookiesOptions,
  listCookiesQueryKey,
  testSiteLoginMutation,
} from "@/client/@tanstack/react-query.gen";
import type { CookieImportResponse, CookieItemResponse, CookieStatus } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";

const STATUS_COLOR: Record<CookieStatus, string> = {
  valid: "teal",
  expiring_soon: "yellow",
  expired: "red",
  session: "gray",
};

function formatExpiry(expires: number | null | undefined): string {
  return expires == null ? "" : new Date(expires * 1000).toLocaleDateString();
}

/** 站点设置里每个站的 Cookie 区: 状态提示、导入弹窗、测试登录. 只显示名字与过期时间, 不显示值. */
/** 停用到期时间 (unix 秒) 按本地时区显示. */
function formatUntil(seconds: number | null | undefined): string {
  return seconds != null ? new Date(seconds * 1000).toLocaleString() : "";
}

export function SiteCookiePanel({ site }: { site: string }) {
  const { t } = useTranslation("settings");
  const queryClient = useQueryClient();
  const [opened, setOpened] = useState(false);
  const [text, setText] = useState("");
  const [mode, setMode] = useState<"replace" | "merge">("replace");
  const [result, setResult] = useState<CookieImportResponse | null>(null);

  const { data: list } = useQuery(listCookiesOptions({ path: { site } }));
  const items: CookieItemResponse[] = list?.items ?? [];
  const expired = items.filter((item) => item.status === "expired");
  const expiring = items.filter((item) => item.status === "expiring_soon");

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: listCookiesQueryKey({ path: { site } }) });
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
        color: "red",
      }),
  });

  const testMutation = useMutation({
    ...testSiteLoginMutation(),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("siteCookie.testFailed")),
        color: "red",
      }),
  });
  const test = testMutation.data;

  const testSummary = (() => {
    if (test == null) return null;
    if (test.state === "logged_in")
      return { color: "teal", text: t("siteCookie.test.loggedIn", { marker: test.marker }) };
    if (test.state === "logged_out")
      return { color: "red", text: t("siteCookie.test.loggedOut", { marker: test.marker }) };
    switch (test.reason) {
      case "unsupported":
        return { color: "gray", text: t("siteCookie.test.unsupported") };
      case "no_cookie":
        return { color: "yellow", text: t("siteCookie.test.noCookie") };
      case "suspended":
        return {
          color: "red",
          text: t("siteCookie.test.suspended", { until: formatUntil(test.suspended_until) }),
        };
      case "blocked":
        return { color: "yellow", text: t("siteCookie.test.blocked", { failure: test.failure }) };
      case "network":
        return { color: "yellow", text: t("siteCookie.test.network", { failure: test.failure }) };
      default:
        return { color: "yellow", text: t("siteCookie.test.noMarker") };
    }
  })();

  const submit = () => importMutation.mutate({ path: { site }, body: { text, mode } });

  return (
    <Stack gap="xs" mt="md" data-testid={`site-cookie-${site}`}>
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
            onClick={() => testMutation.mutate({ path: { site } })}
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
        <Alert color="red" variant="light">
          {t("siteCookie.expired", { names: expired.map((item) => item.name).join(", ") })}
        </Alert>
      )}
      {expired.length === 0 && expiring.length > 0 && (
        <Alert color="yellow" variant="light">
          {t("siteCookie.expiring", { names: expiring.map((item) => item.name).join(", ") })}
        </Alert>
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

      <Modal
        opened={opened}
        onClose={() => setOpened(false)}
        title={t("siteCookie.title")}
        size="lg"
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
          <SegmentedControl
            value={mode}
            onChange={(value) => setMode(value === "merge" ? "merge" : "replace")}
            data={[
              { value: "replace", label: t("siteCookie.mode.replace") },
              { value: "merge", label: t("siteCookie.mode.merge") },
            ]}
          />
          {result != null && result.suspended_until != null && (
            <Text size="sm" c="red">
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
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setOpened(false)}>
              {t("siteCookie.close")}
            </Button>
            <Button
              loading={importMutation.isPending}
              disabled={text.trim() === ""}
              onClick={submit}
            >
              {t("siteCookie.doImport")}
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Stack>
  );
}
