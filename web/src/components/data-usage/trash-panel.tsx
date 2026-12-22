// (fork) 「数据 › 回收站」: 旧图片回收站 (可还原) 与整理后留在源目录里的旧文件 (挪进回收站), 按媒体库看.
// 两块内容就是媒体库「清理」弹窗原来的两个页签, 弹窗里只留一条到这里的直达.
import { Group, Paper, Select, Stack } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { listLibrariesOptions } from "@/client/@tanstack/react-query.gen";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { SettingsLink } from "@/components/common/settings-link";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { ImageTrashPanel } from "@/components/library/image-trash-panel";
import { LegacyCleanupDialog } from "@/components/library/legacy-cleanup-dialog";

export const TRASH_VIEWS = ["images", "legacy"] as const;
export type TrashView = (typeof TRASH_VIEWS)[number];

export function TrashPanel({
  libraryId,
  view,
  onChange,
}: {
  libraryId: number | undefined;
  view: TrashView;
  onChange: (next: { libraryId: number | undefined; view: TrashView }) => void;
}) {
  const { t } = useTranslation(["library", "common"]);
  const { data, isLoading } = useQuery(listLibrariesOptions());
  const libraries = data?.items ?? [];
  // 地址里的媒体库已被删除时退回第一个.
  const library = libraries.find((item) => item.id === libraryId) ?? libraries[0];
  if (library == null) {
    return isLoading ? null : <EmptyState message={t("trashPage.noLibrary")} />;
  }
  return (
    <Stack gap="md">
      <TabToolbar
        start={
          <Group gap="sm" wrap="wrap">
            <Select
              aria-label={t("trashPage.library")}
              data={libraries.map((item) => ({ value: String(item.id), label: item.name }))}
              value={String(library.id)}
              onChange={(value) => onChange({ libraryId: Number(value), view })}
              allowDeselect={false}
              w={220}
            />
            <EnumToggle
              options={TRASH_VIEWS}
              value={view}
              getLabel={(v) => t(`trashPage.views.${v}`)}
              onChange={(next) => onChange({ libraryId, view: next })}
            />
          </Group>
        }
        end={<SettingsLink section="cleanup" label={t("common:settingsLink.trashSettings")} />}
      />
      <Paper withBorder p="md">
        {/* 换库重新挂载: 勾选与预览只属于一个库. */}
        {view === "legacy" ? (
          <LegacyCleanupDialog
            key={library.id}
            library={library}
            opened
            embedded
            onClose={() => onChange({ libraryId, view: "images" })}
          />
        ) : (
          <ImageTrashPanel
            key={library.id}
            library={library}
            opened
            embedded
            onClose={() => undefined}
          />
        )}
      </Paper>
    </Stack>
  );
}
