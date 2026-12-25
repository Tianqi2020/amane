// (fork) 115 网盘页的显示小件: 时间、中途停下的原因、清晰度与时长.
import { useTranslation } from "react-i18next";
import type { Cloud115FileItem } from "@/client/types.gen";
import type { StatusTone } from "@/lib/ui-colors";

/** 内容可靠到哪一步的颜色, 各处共用: 核对过、来源可信、未核实. */
export const TRUST_TONE = {
  checked: "success",
  trusted: "progress",
  untrusted: "warning",
} as const satisfies Record<string, StatusTone>;

export function formatTime(value: string | null | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? ""
    : date.toLocaleString(undefined, {
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      });
}

/** 中途停下的原因 (后端 ``StopReason``); 认不得的值原样显示. */
export function useStoppedLabel() {
  const { t } = useTranslation("cloud115");
  return (reason: string) => t(`stopped.${reason}` as never, { defaultValue: reason });
}

const pad = (n: number) => String(n).padStart(2, "0");

export function formatLength(seconds: number): string {
  const total = Math.round(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

/** 「1080P · 2:01:33」; 115 没给的部分略去. */
export function useVideoInfo() {
  const { t } = useTranslation("cloud115");
  return (file: Cloud115FileItem): string =>
    [
      file.definition != null
        ? t(`definition.${file.definition}` as never, { defaultValue: "" })
        : "",
      file.duration_s != null && file.duration_s > 0 ? formatLength(file.duration_s) : "",
    ]
      .filter((part) => part !== "")
      .join(" · ");
}
