// (fork) 转码页的显示小件: 路径、画面、大小的对比、画质分.
import { Anchor, Text } from "@mantine/core";
import { Link } from "@tanstack/react-router";
import type { TranscodeItem } from "@/client/types.gen";
import { formatFileSize } from "@/lib/utils";

/** 路径可能来自 Windows 或 Linux, 两种分隔符都认. */
export function splitPath(path: string): { folder: string; name: string } {
  const cut = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  return cut < 0
    ? { folder: "", name: path }
    : { folder: path.slice(0, cut), name: path.slice(cut + 1) };
}

const CODECS: Readonly<Record<string, string>> = { h264: "H264", hevc: "H265", av1: "AV1" };

export interface Picture {
  codec: string;
  width: number;
  height: number;
  fps?: number;
  bitrate?: number;
}

/** 「H264 · 1920x1080 · 59.94 fps · 6.0 Mbps」; 不知道的部分略去. */
export function pictureFacts(picture: Picture): string {
  return [
    CODECS[picture.codec] ?? picture.codec.toUpperCase(),
    picture.width > 0 ? `${picture.width}x${picture.height}` : "",
    picture.fps != null && picture.fps > 0 ? `${Number(picture.fps.toFixed(2))} fps` : "",
    picture.bitrate != null && picture.bitrate > 0
      ? `${(picture.bitrate / 1_000_000).toFixed(1)} Mbps`
      : "",
  ]
    .filter((part) => part !== "")
    .join(" · ");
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
  const label = [job.number ?? name, job.cd != null ? `CD${job.cd}` : ""]
    .filter((part) => part !== "")
    .join(" ");
  return (
    <>
      {job.metadata_id != null ? (
        <Anchor
          size="sm"
          renderRoot={(props) => (
            <Link
              to="/meta/$metadataId"
              params={{ metadataId: String(job.metadata_id) }}
              {...props}
            />
          )}
        >
          {label}
        </Anchor>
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
        <Text size="xs" c="dimmed" title={folder} style={{ overflowWrap: "anywhere" }}>
          {name}
        </Text>
      )}
    </>
  );
}
