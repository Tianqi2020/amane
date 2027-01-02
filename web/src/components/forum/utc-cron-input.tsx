import { TextInput } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { CronPicker } from "@/components/cron-picker/cron-picker";
import { localExpressionToUtc, parseCron, utcExpressionToLocal } from "@/lib/cron";

/**
 * (fork) 按 UTC 存的定时 (论坛定时搜索): 每天 / 每周换成本机时间用选择器改, 存回 UTC; 其它写法仍按 UTC 手填.
 * 用哪种控件按打开时的值定, 手填到一半不换控件.
 */
export function UtcCronInput({
  value,
  onChange,
  id,
  label,
}: {
  value: string;
  onChange: (utc: string) => void;
  id?: string;
  /** 外层已经有标题时给空串. */
  label?: string;
}) {
  const { t } = useTranslation("forum");
  const [picker] = useState(() => ["daily", "weekly"].includes(parseCron(value).kind));
  if (picker) {
    return (
      <CronPicker
        label={label ?? t("download.enable.timeLabel")}
        value={utcExpressionToLocal(value)}
        onChange={(local) => onChange(localExpressionToUtc(local))}
        kinds={["daily", "weekly"]}
      />
    );
  }
  return (
    <TextInput
      id={id}
      label={t("download.enable.cronLabel")}
      description={t("download.enable.cronHint")}
      value={value}
      onChange={(event) => onChange(event.currentTarget.value)}
    />
  );
}
