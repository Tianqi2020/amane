import { Button, Group, Stack, Text } from "@mantine/core";
import { IconPlus } from "@tabler/icons-react";
import type { AnyFieldApi } from "@tanstack/react-form";
import { useTranslation } from "react-i18next";
import { useConfig } from "@/hooks/use-config";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { toneColor } from "@/lib/ui-colors";
import { DraggableChips } from "../schema-form/fields/draggable-chips";
import { FieldChrome } from "../schema-form/fields/field-chrome";
import type { ArrayJSONSchema, FieldProps } from "../schema-form/schema";

/** 站点出口列表里的保留写法 (与后端 `net/proxy_pool.py` 一致). */
const POOL_TOKEN = "@pool";
const DIRECT_TOKEN = "direct";
const GLOBAL_TOKEN = "global";

type Region = "jp" | "other" | "unknown";

interface ExitOption {
  value: string;
  label: string;
}

/**
 * 出口选择 (站点的出口、无账号站的默认出口): 有序多选; 字段的 `x-single-keys` 里列出的站点 (账号站) 只能选一个、不提供「池里全部」. 选项取自已保存的 `network.proxy_exits` (不是当前页未保存的编辑),
 * 另有「池里全部可用出口」「直连」「全局代理」(全局代理地址已设置时才出现).
 * 名字不在选项里 (池里没有这个出口) 的条目照样保留, 并在下方提示.
 */
export function ProxyExitPicker({
  name,
  schema,
  label,
  description,
  form,
  variant,
}: FieldProps<ArrayJSONSchema>) {
  const { t } = useTranslation("settings");
  const narrow = useNarrowViewport();
  const config = useConfig();
  const pool = config.data?.network?.proxy_exits ?? {};
  const hasGlobal = Boolean(config.data?.network?.proxy);

  const regionLabel = (region: Region | undefined) => {
    switch (region) {
      case "jp":
        return t("proxyExits.regionJp");
      case "other":
        return t("proxyExits.regionOther");
      default:
        return t("proxyExits.regionUnknown");
    }
  };

  // 绑定路径形如 scraping.site_config.<站点>.proxy_exits: 倒数第二段是站点
  const siteKey = name.split(".").at(-2);
  const single =
    schema["x-single"] === true ||
    (siteKey !== undefined && (schema["x-single-keys"] ?? []).includes(siteKey));

  const options: ExitOption[] = [
    ...(single ? [] : [{ value: POOL_TOKEN, label: t("proxyExits.pool") }]),
    { value: DIRECT_TOKEN, label: t("proxyExits.direct") },
    ...(hasGlobal ? [{ value: GLOBAL_TOKEN, label: t("proxyExits.global") }] : []),
    ...Object.entries(pool).map(([exitName, exit]) => ({
      value: exitName,
      label: `${exitName} · ${regionLabel(exit.region)}${exit.enabled === false ? ` (${t("proxyExits.disabled")})` : ""}`,
    })),
  ];
  const known = new Set(options.map((o) => o.value));
  // 已选了「全局代理」但全局代理地址被清空: 仍当作已知名字, 不报「不在池里」
  known.add(GLOBAL_TOKEN);

  return (
    <form.Field name={name}>
      {(field: AnyFieldApi) => {
        const value = Array.isArray(field.state.value) ? (field.state.value as string[]) : [];
        const missing = value.filter((item) => !known.has(item));
        const chipLabel = (item: string) => options.find((o) => o.value === item)?.label ?? item;
        const addable = options.filter((o) => !value.includes(o.value));
        const poolEmpty = config.isSuccess && Object.keys(pool).length === 0;

        return (
          <FieldChrome variant={variant} label={label} description={description}>
            <Stack gap={6}>
              {value.length > 0 ? (
                <DraggableChips
                  items={value}
                  getKey={(item) => item}
                  getLabel={chipLabel}
                  onChange={field.handleChange}
                  onDelete={(item) => field.handleChange(value.filter((v) => v !== item))}
                  // 触屏设备无法拖拽: 窄屏改由上移 / 下移按钮调整顺序
                  onMove={narrow ? field.handleChange : undefined}
                />
              ) : (
                <Text size="xs" c="dimmed">
                  {t(
                    schema["x-single"] === true
                      ? "proxyExits.emptyAccount"
                      : name.includes(".site_config.")
                        ? "proxyExits.empty"
                        : "proxyExits.emptyDefault",
                  )}
                </Text>
              )}
              {addable.length > 0 && (
                <Group gap={6} wrap="wrap">
                  {addable.map((opt) => (
                    <Button
                      key={opt.value}
                      type="button"
                      size="compact-xs"
                      variant="outline"
                      color="gray"
                      leftSection={<IconPlus size={12} />}
                      style={{ borderStyle: "dashed" }}
                      onClick={() =>
                        field.handleChange(single ? [opt.value] : [...value, opt.value])
                      }
                    >
                      {opt.label}
                    </Button>
                  ))}
                </Group>
              )}
              {single && (
                <Text size="xs" c={value.length > 1 ? `${toneColor("warning")}.8` : "dimmed"}>
                  {t(value.length > 1 ? "proxyExits.singleOnly" : "proxyExits.singleHint")}
                </Text>
              )}
              {missing.length > 0 && (
                <Text size="xs" c={`${toneColor("warning")}.8`}>
                  {t("proxyExits.missing", { names: missing.join(", ") })}
                </Text>
              )}
              {poolEmpty &&
                value.some((item) => item !== DIRECT_TOKEN && item !== GLOBAL_TOKEN) && (
                  <Text size="xs" c="dimmed">
                    {t("proxyExits.poolEmpty")}
                  </Text>
                )}
            </Stack>
          </FieldChrome>
        );
      }}
    </form.Field>
  );
}
