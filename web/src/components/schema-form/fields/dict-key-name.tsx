import { TextInput } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

/**
 * (fork) 可改名字典 (`x-renamable`) 的条目名: 失焦或回车时改名 (去掉首尾空格). 空名还原; 和别的条目重名时留着输入并说明.
 */
export function DictKeyName({
  name,
  taken,
  onRename,
}: {
  name: string;
  /** 现有的全部条目名. */
  taken: readonly string[];
  onRename: (next: string) => void;
}) {
  const { t } = useTranslation("common");
  const [draft, setDraft] = useState(name);
  const [duplicate, setDuplicate] = useState(false);
  const commit = () => {
    const next = draft.trim();
    if (next !== name && taken.includes(next)) {
      setDuplicate(true);
      return;
    }
    if (next === "" || next === name) setDraft(name);
    else onRename(next);
  };

  return (
    <TextInput
      size="xs"
      w={{ base: 140, sm: 200 }}
      aria-label={t("dictField.rename", { name })}
      value={draft}
      error={duplicate ? t("dictField.duplicate") : undefined}
      onChange={(event) => {
        setDraft(event.target.value);
        setDuplicate(false);
      }}
      onBlur={commit}
      onKeyDown={(event) => {
        if (event.nativeEvent.isComposing || event.keyCode === 229) return;
        if (event.key !== "Enter") return;
        event.preventDefault();
        commit();
      }}
    />
  );
}
