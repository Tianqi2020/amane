// (fork) 海报墙多选的开关与工具条. 状态见 `hooks/use-film-selection.ts`.
import { Button, Checkbox } from "@mantine/core";
import { IconChecks } from "@tabler/icons-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { MetadataListItem } from "@/client/types.gen";
import { SelectionBar } from "@/components/common/selection-bar";
import { BatchDiscardActions } from "@/components/metadata/batch-discard";
import { RetranslatePlotButton } from "@/components/metadata/retranslate-plot-button";
import { type FilmSelection, useAddFilms } from "@/hooks/use-film-selection";

/** 开关选择模式. 写出文字: 多选是不常用但要找得到的功能, 只有图标时没人发现. */
export function FilmSelectToggle({ selection }: { selection: FilmSelection }) {
  const { t } = useTranslation("metadata");
  return (
    <Button
      variant={selection.active ? "filled" : "default"}
      leftSection={<IconChecks size={16} />}
      aria-pressed={selection.active}
      onClick={selection.toggleMode}
    >
      {selection.active ? t("batchDiscard.selectModeExit") : t("batchDiscard.selectMode")}
    </Button>
  );
}

/** 对选中影片的批量操作: 补译简介、批量弃置、批量撤销弃置. */
export function FilmBatchActions({
  films,
  onSubmitted,
}: {
  films: readonly MetadataListItem[];
  onSubmitted: () => void;
}) {
  const { t } = useTranslation("metadata");
  return (
    <>
      <RetranslatePlotButton
        label={t("retranslate.selected")}
        disabled={films.length === 0}
        resolveIds={() => films.map((film) => film.id)}
      />
      <BatchDiscardActions items={films} onSubmitted={onSubmitted} />
    </>
  );
}

/** 一处的全部影片, 用于只加载了一部分时的「全选」. */
interface AllFilms {
  total: number;
  fetch: () => Promise<MetadataListItem[]>;
}

interface FilmSelectionBarProps {
  selection: FilmSelection;
  /** 这一处已加载的影片; 分散在各行、由各行自己全选时不传, 不出「全选」按钮. */
  loaded?: readonly MetadataListItem[];
  /** 不传时「全选」只选已加载的. */
  all?: AllFilms;
}

/** 选择模式开着时, 海报墙上方的工具条. */
export function FilmSelectionBar({ selection, loaded, all }: FilmSelectionBarProps) {
  const { t } = useTranslation("metadata");
  const { busy, addFilms } = useAddFilms(selection);
  if (!selection.active) return null;
  return (
    <SelectionBar count={selection.films.length} usableWhenEmpty={loaded !== undefined}>
      {loaded !== undefined && (
        <Button
          size="xs"
          variant="light"
          loading={busy}
          disabled={loaded.length === 0}
          // 没加载完时, 先取回全部再选.
          onClick={() =>
            void addFilms(all !== undefined && all.total > loaded.length ? all.fetch : loaded)
          }
        >
          {all === undefined
            ? t("batchDiscard.selectAllLoaded")
            : t("batchDiscard.selectAllFilms", { count: all.total })}
        </Button>
      )}
      <Button
        size="xs"
        variant="default"
        disabled={selection.films.length === 0}
        onClick={selection.clear}
      >
        {t("batchDiscard.clearSelection")}
      </Button>
      <FilmBatchActions films={selection.films} onSubmitted={selection.clear} />
    </SelectionBar>
  );
}

/** 系列行的「全选」: 选中 / 取消这个系列的全部影片, 只选了一部分时显示半选. */
export function FilmGroupCheckbox({
  selection,
  loaded,
  all,
  label,
}: {
  selection: FilmSelection;
  loaded: readonly MetadataListItem[];
  all: AllFilms;
  label: string;
}) {
  const { t } = useTranslation("metadata");
  const { busy, addFilms } = useAddFilms(selection);
  // 一行只加载前一部分影片, 全选时取回的整份要留着: 取消时按它取消, 不漏掉没显示的那些.
  const [whole, setWhole] = useState<readonly MetadataListItem[] | null>(null);
  const films = whole ?? loaded;
  const picked = films.filter((film) => selection.has(film.id)).length;
  const checked = picked > 0 && picked === films.length && films.length >= all.total;

  async function fetchWhole() {
    const fetched = await all.fetch();
    setWhole(fetched);
    return fetched;
  }

  return (
    <Checkbox
      size="xs"
      label={t("batchDiscard.selectSeries", { count: all.total })}
      aria-label={label}
      checked={checked}
      indeterminate={picked > 0 && !checked}
      disabled={busy || loaded.length === 0}
      onChange={() => {
        if (checked) selection.remove(films);
        // 上次取回的不拿来再选: 其间影片可能弃置或撤销过, 选中的要是现在的状态.
        else void addFilms(loaded.length >= all.total ? loaded : fetchWhole);
      }}
    />
  );
}
