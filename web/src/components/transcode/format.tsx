// (fork) 转码页的显示小件: 路径、画面、大小的对比、画质分.
import { Text, Tooltip } from "@mantine/core";
import type { TranscodeItem } from "@/client/types.gen";
import { OriginLink } from "@/components/common/origin-link";
import { formatFileSize, partLabel } from "@/lib/utils";
import { videoFactParts } from "@/lib/video-facts";

/** 触屏上点一下也能看到说明. */
const TOUCH_TOO = { hover: true, focus: true, touch: true };

/** 路径可能来自 Windows 或 Linux, 两种分隔符都认. */
export function splitPath(path: string): { folder: string; name: string } {
  const cut = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  return cut < 0
    ? { folder: "", name: path }
    : { folder: path.slice(0, cut), name: path.slice(cut + 1) };
}

export interface Picture {
  codec: string;
  width: number;
  height: number;
  fps?: number;
  bitrate?: number;
}

/** `path` 是否在 `folder` 里; 带盘符或 UNC 的路径不分大小写. */
export function isUnder(path: string, folder: string): boolean {
  const plain = (value: string) => {
    const slashed = value.replaceAll("\\", "/").replace(/\/+$/, "");
    return /^([a-z]:|\/\/)/i.test(slashed) ? slashed.toLowerCase() : slashed;
  };
  return plain(path).startsWith(`${plain(folder)}/`);
}

/** 「H264 · 1920x1080 · 59.94 fps · 6.0 Mbps」; 不知道的部分略去. */
export function pictureFacts(picture: Picture): string {
  return videoFactParts(picture).join(" · ");
}

/** 转后占转前的百分之几; 转前大小不知道时为空. */
export function percentOf(after: number, before: number): number | null {
  return before > 0 ? Math.round((after / before) * 100) : null;
}

/** 大小, 后面跟占 `before` 的百分之几. */
export function sizeOf(after: number, before: number): string {
  const percent = percentOf(after, before);
  return percent === null ? formatFileSize(after) : `${formatFileSize(after)} (${percent}%)`;
}

export function formatScore(score: number): string {
  return score.toFixed(1);
}

export function FilmName({ job }: { job: TranscodeItem }) {
  const { name, folder } = splitPath(job.source);
  const label = [job.number ?? name, partLabel(job.cd)].filter((part) => part !== "").join(" ");
  return (
    <>
      {job.metadata_id != null ? (
        <OriginLink kind="meta" id={job.metadata_id}>
          <Text size="sm">{label}</Text>
        </OriginLink>
      ) : (
        <Text size="sm" style={{ overflowWrap: "anywhere" }}>
          {label}
        </Text>
      )}
      {job.version != null && (
        <Text size="xs" c="dimmed">
          {job.version}
        </Text>
      )}
      {job.number != null && (
        <Tooltip label={folder} multiline maw={360} events={TOUCH_TOO} disabled={folder === ""}>
          <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
            {name}
          </Text>
        </Tooltip>
      )}
    </>
  );
}
