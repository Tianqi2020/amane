// (fork) 一组影片只先列前几部时的展开与收起.
import { Button } from "@mantine/core";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

/** 「展开全部 N 部」/「收起」. */
export function ShowAllFilmsButton({
  all,
  total,
  onToggle,
}: {
  all: boolean;
  total: number;
  onToggle: () => void;
}) {
  const { t } = useTranslation("common");
  return (
    <Button size="compact-xs" variant="subtle" aria-expanded={all} onClick={onToggle}>
      {all ? t("actions.collapse") : t("showAllFilms", { num: total })}
    </Button>
  );
}

/** 先列前 ``limit`` 条, 多出来的点「展开全部」列全, 可再收起. 放在会换行的 ``Group`` 里用. */
export function ExpandableFilms<T extends { metadata_id: number }>({
  films,
  limit,
  render,
}: {
  films: readonly T[];
  limit: number;
  render: (film: T) => ReactNode;
}) {
  const [all, setAll] = useState(false);
  return (
    <>
      {(all ? films : films.slice(0, limit)).map(render)}
      {films.length > limit && (
        <ShowAllFilmsButton
          all={all}
          // 同一部片可能分几条 (写法不同), 按部数写.
          total={new Set(films.map((film) => film.metadata_id)).size}
          onToggle={() => setAll(!all)}
        />
      )}
    </>
  );
}
