import { TextInput } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

/**
 * (fork) 可改名字典 (`x-renamable`) 的条目名: 失焦或回车时改名, `onRename` 返回假 (空名、重名) 时还原.
 */
export function DictKeyName({
  name,
  onRename,
}: {
  name: string;
  onRename: (next: string) => boolean;
}) {
  const { t } = useTranslation("common");
  const [draft, setDraft] = useState(name);
  const commit = () => {
    const next = draft.trim();
    if (next === name || !onRename(next)) setDraft(name);
  };

  return (
    <TextInput
      size="xs"
      w={{ base: 140, sm: 200 }}
      aria-label={t("dictField.rename", { name })}
      value={draft}
      onChange={(event) => setDraft(event.target.value)}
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
