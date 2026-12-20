import { Badge, Button, Group, Popover, Stack, Text, TextInput, Tooltip } from "@mantine/core";
import { IconLanguage } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { setLocalizedNameMutation } from "@/client/@tanstack/react-query.gen";
import type { FacetKind, LocalizedNameItem, NameKind, NameOrigin } from "@/client/types.gen";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { useAppMutation } from "@/hooks/use-app-mutation";
import {
  invalidateLocalizedNames,
  type MapNameKind,
  nameKindOfFacet,
  type ShownName,
  useLocalizedNameMap,
  useNameZhSettings,
  useShownNames,
  useShownTitle,
  useTitleItem,
} from "@/lib/localized-names";
import { toneColor, type StatusTone } from "@/lib/ui-colors";

const ORIGIN_TONE: Record<NameOrigin, StatusTone> = {
  manual: "success",
  recognized: "success",
  rule: "neutral",
  machine: "warning",
};

/** 「机翻」小徽标: 中文版来自本机大模型, 未经核对. */
export function MachineMark() {
  const { t } = useTranslation("metadata");
  return (
    <Tooltip label={t("localizedNames.machineHint")}>
      <Badge size="xs" variant="light" color={toneColor("warning")}>
        {t("localizedNames.origin.machine")}
      </Badge>
    </Tooltip>
  );
}

function OriginBadge({ item }: { item: LocalizedNameItem | null | undefined }) {
  const { t } = useTranslation("metadata");
  if (!item) {
    return (
      <Badge size="sm" variant="outline" color={toneColor("neutral")}>
        {t("localizedNames.none")}
      </Badge>
    );
  }
  if (item.status === "failed") {
    return (
      <Badge size="sm" variant="light" color={toneColor("danger")}>
        {t("localizedNames.failed")}
      </Badge>
    );
  }
  return (
    <Badge size="sm" variant="light" color={toneColor(ORIGIN_TONE[item.origin])}>
      {t(`localizedNames.origin.${item.origin}`)}
    </Badge>
  );
}

interface EditorProps {
  kind: NameKind;
  original: string;
  item: LocalizedNameItem | null | undefined;
}

/** 手动填中文版 (最高优先, 生成任务不改它); 清空并保存 = 撤销手动, 按规则 / 机翻重新生成. */
function LocalizedNameEditor({ kind, original, item }: EditorProps) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const [opened, setOpened] = useState(false);
  const [value, setValue] = useState("");
  const save = useAppMutation({
    mutationOptions: setLocalizedNameMutation(),
    successToast: (_data, vars) =>
      vars.body.value ? t("metadata:localizedNames.saved") : t("metadata:localizedNames.reverted"),
    onSuccess: () => {
      invalidateLocalizedNames(queryClient);
      setOpened(false);
    },
  });
  const current = item?.status === "ok" ? (item.value ?? "") : "";
  const submit = (next: string | null) =>
    save.mutate({ body: { kind, name: original, value: next } });

  return (
    <Popover
      opened={opened}
      onChange={setOpened}
      position="bottom-start"
      withArrow
      trapFocus
      width={320}
    >
      <Popover.Target>
        <HintedActionIcon
          variant="subtle"
          color="gray"
          size="sm"
          label={t("metadata:localizedNames.edit")}
          onClick={() => {
            setValue(current);
            setOpened((o) => !o);
          }}
        >
          <IconLanguage size={16} />
        </HintedActionIcon>
      </Popover.Target>
      <Popover.Dropdown>
        <Stack gap="xs">
          <Group gap="xs" wrap="nowrap" justify="space-between">
            <Text size="sm" fw={600} truncate>
              {t("metadata:localizedNames.editTitle")}
            </Text>
            <OriginBadge item={item} />
          </Group>
          <Text size="xs" c="dimmed">
            {t("metadata:localizedNames.originalLabel", { name: original })}
          </Text>
          <TextInput
            size="sm"
            value={value}
            placeholder={t("metadata:localizedNames.placeholder")}
            onChange={(event) => setValue(event.currentTarget.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && value.trim()) submit(value.trim());
            }}
          />
          <Text size="xs" c="dimmed">
            {t("metadata:localizedNames.editHint")}
          </Text>
          <Group gap="xs" justify="flex-end">
            {item?.origin === "manual" && (
              <Button
                size="xs"
                variant="default"
                loading={save.isPending}
                onClick={() => submit(null)}
              >
                {t("metadata:localizedNames.revert")}
              </Button>
            )}
            <Button
              size="xs"
              loading={save.isPending}
              disabled={!value.trim() || value.trim() === current}
              onClick={() => submit(value.trim())}
            >
              {t("common:actions.save")}
            </Button>
          </Group>
        </Stack>
      </Popover.Dropdown>
    </Popover>
  );
}

function HeadingParts({
  kind,
  shown,
  item,
  editable,
  dimmed = false,
}: {
  kind: NameKind;
  shown: ShownName;
  item: LocalizedNameItem | null | undefined;
  editable: boolean;
  /** 影片详情的片名是灰色正文; 其余跟随标题字号. */
  dimmed?: boolean;
}) {
  return (
    <>
      {dimmed ? <Text c="dimmed">{shown.text}</Text> : <span>{shown.text}</span>}
      {shown.machine && shown.text !== shown.original && <MachineMark />}
      {editable && <LocalizedNameEditor kind={kind} original={shown.original} item={item} />}
    </>
  );
}

/**
 * 详情页标题里的名字 (演员、系列、片商、厂牌): 按显示设置拼好, 机翻标出, 启用时带手动改名按钮.
 * 未启用时只渲染原名, 与改动前一致.
 */
export function LocalizedHeadingName({ kind, original }: { kind: MapNameKind; original: string }) {
  const { settings, map } = useLocalizedNameMap();
  const shownNames = useShownNames();
  const shown = shownNames(kind, original);
  return (
    <HeadingParts
      kind={kind}
      shown={shown}
      item={map?.items?.[kind]?.[original]}
      editable={settings.enabled}
    />
  );
}

/** 分类详情标题 (fork 接入点): 四种有中文版的走 {@link LocalizedHeadingName}, 其余原样. */
export function FacetHeadingName({ kind, name }: { kind: FacetKind; name: string | undefined }) {
  const nameKind = nameKindOfFacet(kind);
  if (!name) return null;
  if (!nameKind) return <span>{name}</span>;
  return <LocalizedHeadingName kind={nameKind} original={name} />;
}

/** 影片详情的片名: 同上, 片名的中文版只有开了「片名也生成中文版」才有. */
export function LocalizedHeadingTitle({ title }: { title: string }) {
  const settings = useNameZhSettings();
  const shown = useShownTitle(title);
  const editable = settings.enabled && (settings.cfg?.translate_title ?? false);
  const item = useTitleItem(title, editable);
  return <HeadingParts kind="title" shown={shown} item={item.data} editable={editable} dimmed />;
}
