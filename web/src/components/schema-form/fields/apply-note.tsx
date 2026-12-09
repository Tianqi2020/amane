import { Text } from "@mantine/core";
import { createContext, useContext } from "react";
import { useTranslation } from "react-i18next";
import type { AmaneApplyTiming } from "../schema";

/** 当前字段的生效时机 (schema 的 `x-apply`), 由 FieldRouter 提供, FieldChrome 在说明旁显示. */
export const ApplyTimingContext = createContext<AmaneApplyTiming | undefined>(undefined);

export function ApplyNote() {
  const timing = useContext(ApplyTimingContext);
  const { t } = useTranslation("settings");
  if (timing === undefined) return null;
  const text = {
    restart: t("apply.restart"),
    next_import: t("apply.next_import"),
    new_items: t("apply.new_items"),
  }[timing];
  return (
    <Text size="xs" c="orange">
      {text}
    </Text>
  );
}
