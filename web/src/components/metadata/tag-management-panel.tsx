// (fork) 标签管理: 原来分类页「标签」顶栏的「标签译名表」与「类别表」两个面板合成一个, 页签: 译名 / 类别 / 维护.
// 打码还原设置的入口在弹窗页脚 (页面上不另摆齿轮).
// 译名表面板里挂的三个维护动作 (修复译名、清理旧 NFO 标签、翻译残留标签) 放进「维护」页签; 各动作的确认流程不变.
import { Button, Group, Stack, Tabs, Text } from "@mantine/core";
import { IconTags } from "@tabler/icons-react";
import { useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { FormModal } from "@/components/common/form-modal";
import { SettingsLink } from "@/components/common/settings-link";
import { GenreCanonBody } from "@/components/metadata/genre-canon-panel";
import {
  LeftoverButtons,
  NfoTagRepairButton,
  RepairButton,
  TranslationTable,
} from "@/components/metadata/tag-translation-panel";

const TABS = ["translation", "genre", "maintenance"] as const;
type TagTab = (typeof TABS)[number];

function MaintenanceRow({
  title,
  description,
  children,
}: {
  title: string;
  description: string;
  children: ReactNode;
}) {
  return (
    <Group justify="space-between" align="flex-start" wrap="wrap" gap="sm">
      <Stack gap={2} style={{ flex: 1, minWidth: 220 }}>
        <Text fw={600} size="sm">
          {title}
        </Text>
        <Text size="xs" c="dimmed">
          {description}
        </Text>
      </Stack>
      <Group gap="xs" wrap="wrap" style={{ flexShrink: 0 }}>
        {children}
      </Group>
    </Group>
  );
}

function MaintenanceTab() {
  const { t } = useTranslation("metadata");
  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">
        {t("tagManagement.maintenanceIntro")}
      </Text>
      <MaintenanceRow
        title={t("tagTranslation.repair")}
        description={t("tagManagement.repairDesc")}
      >
        <RepairButton />
      </MaintenanceRow>
      <MaintenanceRow
        title={t("tagTranslation.nfoRepair")}
        description={t("tagManagement.nfoRepairDesc")}
      >
        <NfoTagRepairButton />
      </MaintenanceRow>
      <MaintenanceRow
        title={t("tagTranslation.leftover")}
        description={t("tagManagement.leftoverDesc")}
      >
        <LeftoverButtons />
      </MaintenanceRow>
    </Stack>
  );
}

export function TagManagementButton() {
  const { t } = useTranslation(["metadata", "common"]);
  const [opened, setOpened] = useState(false);
  const [tab, setTab] = useState<TagTab>("translation");
  return (
    <>
      <Button
        variant="default"
        leftSection={<IconTags size={16} />}
        onClick={() => setOpened(true)}
      >
        {t("tagManagement.open")}
      </Button>
      {/* 查看 / 维护型弹窗: 不传 onSubmit, 页脚只有「关闭」; md 以下全屏. */}
      <FormModal
        opened={opened}
        onClose={() => setOpened(false)}
        title={t("tagManagement.title")}
        cancelLabel={t("common:actions.close")}
        footerStart={
          <SettingsLink
            section="unmask"
            variant="text"
            label={t("common:settingsLink.unmaskSettings")}
          />
        }
      >
        <Tabs
          value={tab}
          onChange={(v) => setTab(TABS.find((x) => x === v) ?? "translation")}
          keepMounted={false}
        >
          <Tabs.List mb="sm">
            <Tabs.Tab value="translation">{t("tagManagement.tabs.translation")}</Tabs.Tab>
            <Tabs.Tab value="genre">{t("tagManagement.tabs.genre")}</Tabs.Tab>
            <Tabs.Tab value="maintenance">{t("tagManagement.tabs.maintenance")}</Tabs.Tab>
          </Tabs.List>
          <Tabs.Panel value="translation">
            <TranslationTable />
          </Tabs.Panel>
          <Tabs.Panel value="genre">
            <GenreCanonBody />
          </Tabs.Panel>
          <Tabs.Panel value="maintenance">
            <MaintenanceTab />
          </Tabs.Panel>
        </Tabs>
      </FormModal>
    </>
  );
}
