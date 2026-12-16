import { Stack, Tabs } from "@mantine/core";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { PageHeader } from "@/components/common/page-header";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { ForumLinksTab } from "@/components/forum/forum-links-tab";
import { ForumTrackingTab } from "@/components/forum/forum-tracking-tab";
import { useUrlEnum } from "@/lib/url-state";

const TABS = ["links", "tracking"] as const;

const forumLinksSearchSchema = z.object({
  tab: z.enum(TABS).catch("links").default("links"),
  /** 当前标签页的页码 (第 1 页不写进地址). */
  page: z.coerce.number().int().min(1).optional().catch(undefined),
});

export const Route = createFileRoute("/forum-links")({
  validateSearch: forumLinksSearchSchema,
  search: { middlewares: [stripSearchParams({ tab: "links" })] },
  component: ForumLinksPage,
});

function ForumLinksPage() {
  const { t } = useTranslation("forum");
  const [tab, setTab] = useUrlEnum("tab", TABS, "links");
  return (
    <Stack gap="md">
      <PageHeader title={t("links.title")} description={t("links.description")} />
      <Tabs
        value={tab}
        onChange={(value) => setTab(TABS.find((item) => item === value) ?? "links")}
      >
        <ScrollTabsList>
          {TABS.map((item) => (
            <Tabs.Tab key={item} value={item}>
              {t(`links.tabs.${item}`)}
            </Tabs.Tab>
          ))}
        </ScrollTabsList>
        <Tabs.Panel value="links" pt="md">
          <ForumLinksTab />
        </Tabs.Panel>
        <Tabs.Panel value="tracking" pt="md">
          <ForumTrackingTab />
        </Tabs.Panel>
      </Tabs>
    </Stack>
  );
}
