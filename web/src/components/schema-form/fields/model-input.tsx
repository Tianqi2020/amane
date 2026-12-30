import { Autocomplete, Group, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import {
  FALLBACK_AUTO,
  isClaudeModel,
  isSameModel,
  LATEST_CLAUDE_MODELS,
  latestClaudeLine,
  PREVIOUS_CLAUDE_MODELS,
  previousClaudeLine,
  type LatestResolver,
} from "@/lib/claude-models";

/** 下拉里「不用备用」那一项的占位值: 选中后存空串 (下拉项的值不能为空). */
const NONE = "none";

export interface ModelInputProps {
  id?: string;
  value: string;
  onChange: (value: string) => void;
  resolver: LatestResolver;
  /** 给了就是「备用型号」输入框, 值为主用型号名 (可能为空). */
  fallbackOf?: string;
  /** 备用型号的下拉里要不要「不用备用」; 外面另有开关时不要. */
  allowNone?: boolean;
  placeholder?: string;
  label?: string;
  "aria-label"?: string;
}

/**
 * (fork) 模型名输入框: 可填任意名字; 用 Claude 时下拉里另有「最新 Opus」等, 备用型号还有「上一版」与「不用备用」.
 * 下面一行说明现在填的写法是什么意思.
 */
export function ModelInput({
  id,
  value,
  onChange,
  resolver,
  fallbackOf,
  allowNone = true,
  placeholder,
  label,
  "aria-label": ariaLabel,
}: ModelInputProps) {
  const { t } = useTranslation("settings");
  const isFallback = fallbackOf !== undefined;
  const latest = resolver === null ? [] : LATEST_CLAUDE_MODELS.map((m) => m.value);
  const data = isFallback
    ? [
        FALLBACK_AUTO,
        ...(allowNone ? [NONE] : []),
        ...latest,
        ...(resolver === null ? [] : PREVIOUS_CLAUDE_MODELS.map((m) => m.value)),
      ]
    : latest;

  const optionLabel = (option: string) => {
    if (option === FALLBACK_AUTO) return t("modelField.fallbackAuto");
    if (option === NONE) return t("modelField.fallbackNone");
    const previous = previousClaudeLine(option);
    if (previous !== undefined) return t("modelField.previous", { line: previous });
    return t("modelField.latest", { line: latestClaudeLine(option) });
  };

  const note = (): { color: string; text: string } | null => {
    const unsupported = { color: "yellow", text: t("modelField.unsupported") };
    const name = value.trim().toLowerCase();
    if (isFallback) {
      if (name === "") return { color: "dimmed", text: t("modelField.noteNone") };
      if (name === FALLBACK_AUTO) {
        // 主用还没填时照常说明自动的含义.
        const claude = fallbackOf.trim() === "" || isClaudeModel(fallbackOf);
        return {
          color: "dimmed",
          text: t(claude ? "modelField.noteAuto" : "modelField.noteAutoOther"),
        };
      }
      if (isSameModel(fallbackOf, value))
        return { color: "yellow", text: t("modelField.sameAsPrimary") };
      const previous = previousClaudeLine(value);
      if (previous !== undefined) {
        if (resolver === null) return unsupported;
        return { color: "dimmed", text: t("modelField.notePrevious", { line: previous }) };
      }
    }
    const line = latestClaudeLine(value);
    if (line === undefined) return null;
    if (resolver === null) return unsupported;
    const text =
      resolver === "claude_code"
        ? t("modelField.byClaudeCode", { line })
        : t("modelField.byApi", { line });
    return { color: "dimmed", text };
  };
  const shown = note();

  return (
    <>
      <Autocomplete
        id={id}
        label={label}
        aria-label={ariaLabel}
        value={value}
        placeholder={placeholder ?? (isFallback ? t("modelField.fallbackNone") : undefined)}
        onChange={(next) => onChange(isFallback && next === NONE ? "" : next)}
        data={data}
        // 默认按输入框里的字过滤, 已填着具体型号时就一个选项都不剩.
        filter={({ options }) => options}
        renderOption={({ option }) => (
          <Group gap="xs" wrap="nowrap">
            <Text size="sm">{optionLabel(option.value)}</Text>
            {option.value !== NONE && (
              <Text size="xs" c="dimmed">
                {option.value}
              </Text>
            )}
          </Group>
        )}
        comboboxProps={{ withinPortal: true }}
      />
      {shown && (
        <Text size="xs" c={shown.color} mt={4}>
          {shown.text}
        </Text>
      )}
    </>
  );
}
