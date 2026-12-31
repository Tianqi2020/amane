import { Group } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { getDownloadByNumberOptions } from "@/client/@tanstack/react-query.gen";
import { DownloadBadge } from "./download-badge";
import { DownloadButton } from "./download-button";
import { downloadUi } from "./download-state";
import { useDownloadActions } from "./use-download-actions";

/**
 * 影片详情页头的下载控件: 没有视频的片 (只有资料或已弃置) 出「加入下载 / 重新下载」, 进行中的出角标与「取消下载」;
 * 片库里已有视频时什么都不出 (要换版本先弃置).
 */
export function MetaDownloadControl({ number }: { number: string }) {
  const query = useQuery(getDownloadByNumberOptions({ path: { number } }));
  const downloads = useDownloadActions("meta");
  const data = query.data;
  if (!data || data.in_library) return null;
  const ui = downloadUi({
    number: data.number,
    status: "metadata_only",
    discarded: data.discarded,
    archived: data.archived,
    cloudOnly: data.cloud_only,
    download: data.download,
  });
  return (
    <Group gap={6} wrap="nowrap" data-testid="meta-download-control">
      {ui.badge && (
        <DownloadBadge
          kind={ui.badge}
          number={ui.target}
          hasLinks={(data.download?.link_count ?? 0) > 0}
        />
      )}
      {ui.action !== "none" && (
        <DownloadButton
          size="sm"
          action={ui.action}
          loading={downloads.adding || downloads.canceling}
          onClick={() =>
            ui.action === "cancel" ? downloads.cancel([ui.target]) : downloads.add([ui.target])
          }
        />
      )}
    </Group>
  );
}
