import { NumberInput } from "@mantine/core";
import { type KeyboardEvent, useState } from "react";
import { useTranslation } from "react-i18next";

const MIN_RATING = 0;
const MAX_RATING = 10;

interface UserRatingInputProps {
  /** 已保存的个人评分; 空表示没有. */
  value: number | null;
  disabled?: boolean;
  /** 失焦或回车时, 值与已保存的不同才调用; 清空传 `null`. */
  onCommit: (value: number | null) => void;
}

/** 个人评分输入 (0-10, 可清空); 提交走调用方的元数据保存, 本组件不发请求. */
export function UserRatingInput({ value, disabled, onCommit }: UserRatingInputProps) {
  const { t } = useTranslation("metadata");
  const [draft, setDraft] = useState<number | string>(value ?? "");

  // 已保存的值变化 (保存成功或别处修改) 时, 在渲染期间同步草稿, 不经 effect.
  const [syncedValue, setSyncedValue] = useState(value);
  if (syncedValue !== value) {
    setSyncedValue(value);
    setDraft(value ?? "");
  }

  function commit(raw: string) {
    const text = raw.trim();
    const parsed = text === "" ? null : Number(text);
    if (parsed !== null && Number.isNaN(parsed)) {
      setDraft(value ?? "");
      return;
    }
    const next = parsed === null ? null : Math.min(MAX_RATING, Math.max(MIN_RATING, parsed));
    setDraft(next ?? "");
    if (next !== value) onCommit(next);
  }

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "Enter") commit(event.currentTarget.value);
  }

  return (
    <NumberInput
      size="xs"
      w={120}
      min={MIN_RATING}
      max={MAX_RATING}
      step={0.5}
      decimalScale={2}
      value={draft}
      disabled={disabled}
      placeholder={t("detail.userRating.placeholder")}
      aria-label={t("detail.fields.userRating")}
      onChange={setDraft}
      onBlur={(event) => commit(event.currentTarget.value)}
      onKeyDown={handleKeyDown}
    />
  );
}
