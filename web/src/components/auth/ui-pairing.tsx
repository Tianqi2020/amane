// (fork, Q501) 本浏览器配对 (取界面令牌) 与批准别的浏览器. 约定见 docs/dev/api.md「界面专属凭据」.
import { Alert, Button, Group, PinInput, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconLock } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  approvePairRequestMutation,
  claimPairRequestMutation,
  createPairRequestMutation,
  getUiSessionOptions,
  launchPairingMutation,
  listUiSessionsQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { FormModal } from "@/components/common/form-modal";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { toneColor, notificationColor } from "@/lib/ui-colors";
import { setUiToken, UI_PAIR_REQUESTED_EVENT, UI_PAIRING_REQUIRED_EVENT } from "@/lib/ui-session";

/** 等配对完成时多久问一次. */
const POLL_MS = 2000;
const LOOPBACK_HOSTS = ["localhost", "127.0.0.1", "[::1]"] as const;

function hostHint(): (typeof LOOPBACK_HOSTS)[number] {
  return LOOPBACK_HOSTS.find((host) => host === window.location.hostname) ?? "localhost";
}

/** 配对状态; 令牌随查询结果放进内存. */
function useUiSession(refetchInterval: number | false = false) {
  const query = useQuery({ ...getUiSessionOptions(), refetchInterval, staleTime: 0 });
  const token = query.data?.header_token;
  useEffect(() => {
    if (query.data) setUiToken(token);
  }, [query.data, token]);
  return query;
}

function PairDialog({ onClose }: { onClose: () => void }) {
  const { t } = useTranslation("common");
  const [waiting, setWaiting] = useState(false);
  const [code, setCode] = useState<string | null>(null);
  const { data, refetch } = useUiSession(waiting ? POLL_MS : false);
  const launch = useAppMutation({
    mutationOptions: launchPairingMutation(),
    onSuccess: () => setWaiting(true),
  });
  const request = useAppMutation({
    mutationOptions: createPairRequestMutation(),
    onSuccess: (result) => setCode(result.code),
  });
  const claim = useAppMutation({
    mutationOptions: claimPairRequestMutation(),
    // 过期或失效: 收起配对码, 让用户重新申请
    errorMessage: () => {
      setCode(null);
      return t("uiSession.expired");
    },
    onSuccess: (result) => {
      if (!result.pending) void refetch();
    },
  });
  const askClaimed = claim.mutate;
  useEffect(() => {
    if (code === null) return;
    const timer = setInterval(() => askClaimed({}), POLL_MS);
    return () => clearInterval(timer);
  }, [code, askClaimed]);

  useEffect(() => {
    if (!data?.paired) return;
    notifications.show({ color: notificationColor("success"), message: t("uiSession.paired") });
    onClose();
  }, [data?.paired, onClose, t]);

  return (
    <FormModal opened size="simple" onClose={onClose} title={t("uiSession.modalTitle")}>
      <Stack gap="sm">
        {data?.launch_available ? (
          <>
            <Text size="sm">{t("uiSession.launchHint")}</Text>
            <Button
              loading={launch.isPending}
              onClick={() =>
                launch.mutate({
                  body: { host_hint: hostHint() },
                  headers: { "X-Amane-Launch": "1" },
                })
              }
            >
              {t("uiSession.launch")}
            </Button>
            {waiting ? (
              <Text size="sm" c="dimmed">
                {t("uiSession.launched")}
              </Text>
            ) : null}
          </>
        ) : null}
        <Button variant="default" loading={request.isPending} onClick={() => request.mutate({})}>
          {t("uiSession.useCode")}
        </Button>
        {code !== null ? (
          <>
            <Text size="sm">{t("uiSession.codeHint")}</Text>
            <Text size="xl" fw={700} ta="center" ff="monospace">
              {code}
            </Text>
          </>
        ) : null}
      </Stack>
    </FormModal>
  );
}

type PairAsk = { client: string | null; label: string };

function ApproveDialog({ ask, onClose }: { ask: PairAsk; onClose: () => void }) {
  const { t } = useTranslation("common");
  const [code, setCode] = useState("");
  const approve = useAppMutation({
    mutationOptions: approvePairRequestMutation(),
    invalidates: [listUiSessionsQueryKey()],
    successToast: (result) => t("uiSession.approved", { label: result.label }),
    onSuccess: onClose,
  });
  return (
    <FormModal
      opened
      size="simple"
      onClose={onClose}
      title={t("uiSession.approveTitle")}
      onSubmit={() => approve.mutate({ body: { code } })}
      submitting={approve.isPending}
      submitDisabled={code.length !== 6}
      submitLabel={t("uiSession.approve")}
    >
      <Stack gap="sm">
        <Text size="sm">
          {t("uiSession.approveBody", {
            client: ask.client ?? t("uiSession.thisComputer"),
            label: ask.label,
          })}
        </Text>
        <Group justify="center">
          <PinInput
            length={6}
            type="number"
            oneTimeCode
            aria-label={t("uiSession.code")}
            value={code}
            onChange={setCode}
          />
        </Group>
      </Stack>
    </FormModal>
  );
}

/** 每页顶部: 没配对时的提示与配对框; 配对了的在别的浏览器申请时弹输码框. */
export function UiPairingHost() {
  const { t } = useTranslation("common");
  const { data, refetch } = useUiSession();
  const [pairing, setPairing] = useState(false);
  const [ask, setAsk] = useState<PairAsk | null>(null);
  const paired = data?.paired === true;

  useEffect(() => {
    const onRequired = () => {
      setPairing(true);
      void refetch();
    };
    window.addEventListener(UI_PAIRING_REQUIRED_EVENT, onRequired);
    return () => window.removeEventListener(UI_PAIRING_REQUIRED_EVENT, onRequired);
  }, [refetch]);

  useEffect(() => {
    if (!paired) return;
    const onAsk = (event: Event) => {
      const detail = (event as CustomEvent<Partial<PairAsk>>).detail;
      setAsk({ client: detail.client ?? null, label: detail.label ?? "" });
    };
    window.addEventListener(UI_PAIR_REQUESTED_EVENT, onAsk);
    return () => window.removeEventListener(UI_PAIR_REQUESTED_EVENT, onAsk);
  }, [paired]);

  return (
    <>
      {data && data.required === true && data.paired === false ? (
        <Alert
          mb="md"
          color={toneColor("warning")}
          variant="light"
          icon={<IconLock size={18} />}
          title={t("uiSession.bannerTitle")}
        >
          <Group justify="space-between" align="center">
            <Text size="sm">{t("uiSession.bannerBody")}</Text>
            <Button size="xs" onClick={() => setPairing(true)}>
              {t("uiSession.pair")}
            </Button>
          </Group>
        </Alert>
      ) : null}
      {pairing && !paired ? <PairDialog onClose={() => setPairing(false)} /> : null}
      {ask ? <ApproveDialog ask={ask} onClose={() => setAsk(null)} /> : null}
    </>
  );
}
