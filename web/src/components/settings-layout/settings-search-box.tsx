/** (fork) 设置页的搜索框: 按名称、说明或关键词找某一项设置. 结果见 settings-search-results.tsx. */
import { CloseButton, TextInput } from "@mantine/core";
import { IconSearch } from "@tabler/icons-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

/** 停手这么久才写进地址, 边打字边改地址会拖慢输入. */
const COMMIT_MS = 150;

export function SettingsSearchBox({
  value,
  onChange,
}: {
  value: string;
  onChange: (next: string) => void;
}) {
  const { t } = useTranslation("settings");
  const [term, setTerm] = useState(value);
  const written = useRef(value);
  const timer = useRef<number | undefined>(undefined);
  // 地址从外面变了 (点了结果、按了返回) 才跟着改; 自己写进去的不回灌, 免得盖掉刚打的字.
  useEffect(() => {
    if (value === written.current) return;
    written.current = value;
    window.clearTimeout(timer.current);
    setTerm(value);
  }, [value]);
  useEffect(() => () => window.clearTimeout(timer.current), []);

  const commit = (next: string) => {
    window.clearTimeout(timer.current);
    if (next === written.current) return;
    written.current = next;
    onChange(next);
  };
  const change = (next: string) => {
    setTerm(next);
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => commit(next.trim()), COMMIT_MS);
  };
  const clear = () => {
    setTerm("");
    commit("");
  };
  return (
    <TextInput
      size="sm"
      type="search"
      value={term}
      placeholder={t("search.placeholder")}
      aria-label={t("search.label")}
      data-testid="settings-search"
      leftSection={<IconSearch size={14} />}
      rightSection={
        term ? <CloseButton size="sm" aria-label={t("search.clear")} onClick={clear} /> : null
      }
      onChange={(event) => change(event.currentTarget.value)}
      onKeyDown={(event) => {
        if (event.key === "Escape" && term !== "") {
          event.preventDefault();
          clear();
        }
        if (event.key === "Enter" && !event.nativeEvent.isComposing) commit(term.trim());
      }}
    />
  );
}
