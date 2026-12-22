// (fork) 「RSS 订阅」: 阅读 (/feeds) 与订阅源 (/feeds/sources) 是同一页的两个分页, 地址沿用上游, 页头与分页条在这里.
import { Group, Stack } from "@mantine/core";
import { createFileRoute, Outlet, useLocation, useSearch } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { EnumToggle } from "@/components/common/enum-toggle";
import { ListDefaultActions } from "@/components/common/list-default-actions";
import { PageHeader } from "@/components/common/page-header";
import { APP_SHELL_MAIN_HEIGHT } from "@/components/layout/app-shell-metrics";
import { feedListDefaults } from "@/lib/nav-defaults";
import { useUIStore } from "@/stores/ui";

const FEED_TABS = ["read", "sources"] as const;

export const Route = createFileRoute("/feeds")({
  component: FeedsLayout,
});

function FeedsLayout() {
  const { t } = useTranslation("common");
  const { pathname } = useLocation();
  const navigate = Route.useNavigate();
  const listDefaults = useUIStore((state) => state.listDefaults.feeds);
  const reading = useSearch({ from: "/feeds/", shouldThrow: false });
  const labels = { read: t("nav.feedsRead"), sources: t("nav.feedSources") } as const;
  // 两个分页各自写了 `APP_SHELL_MAIN_HEIGHT`: 在这个钉高的 flex 列里会缩到剩余高度, 不用改它们.
  return (
    <Stack gap="md" style={{ height: APP_SHELL_MAIN_HEIGHT, overflow: "hidden" }}>
      <div style={{ flexShrink: 0 }}>
        <PageHeader title={t("nav.rss")} />
      </div>
      <Group justify="space-between" wrap="nowrap" style={{ flexShrink: 0 }}>
        <EnumToggle
          options={FEED_TABS}
          value={pathname.startsWith("/feeds/sources") ? "sources" : "read"}
          getLabel={(v) => labels[v]}
          onChange={(next) =>
            void (next === "sources"
              ? navigate({ to: "/feeds/sources" })
              : navigate({ to: "/feeds", search: listDefaults ?? {} }))
          }
        />
        {reading != null && (
          <ListDefaultActions update={{ key: "feeds", value: feedListDefaults(reading) }} />
        )}
      </Group>
      <Outlet />
    </Stack>
  );
}
