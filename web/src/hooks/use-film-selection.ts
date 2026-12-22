import { notifications } from "@mantine/notifications";
import { useCallback, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import type { MetadataListItem } from "@/client/types.gen";
import type { PosterSelection } from "@/components/media/adaptive-poster-grid";
import { useLatestRef } from "@/hooks/use-latest-ref";
import { useResettingState } from "@/hooks/use-resetting-state";
import { extractErrorMessage } from "@/lib/api-error";

type Films = readonly MetadataListItem[];

const NOTHING: ReadonlyMap<number, MetadataListItem> = new Map();

export interface FilmSelection {
  scopeKey: string;
  /** 选择模式开着: 卡片显示勾选框, 点卡片是勾选而不是打开. */
  active: boolean;
  /** 已选的影片, 按勾选先后. */
  films: Films;
  has: (id: number) => boolean;
  /** 开关选择模式; 退出时清空. */
  toggleMode: () => void;
  toggle: (film: MetadataListItem) => void;
  add: (films: Films) => void;
  remove: (films: Films) => void;
  clear: () => void;
}

/**
 * (fork) 海报墙的多选: 片库影片、片库系列、分类 (含系列) 详情共用.
 * 记下影片本身而不只是编号: 系列页的影片分散在各行里, 批量操作要用到番号、标题与弃置状态.
 *
 * `scopeKey` 同 `useIdSelection`: 覆盖决定可见影片的全部条件, 一变就清空, 免得对屏幕外的影片批量操作.
 */
export function useFilmSelection(scopeKey: string): FilmSelection {
  const [active, setActive] = useState(false);
  const [selected, setSelected] = useResettingState(() => NOTHING, scopeKey);

  const add = useCallback(
    (films: Films) =>
      setSelected((prev) => new Map([...prev, ...films.map((film) => [film.id, film] as const)])),
    [setSelected],
  );
  const remove = useCallback(
    (films: Films) =>
      setSelected((prev) => {
        const next = new Map(prev);
        for (const film of films) next.delete(film.id);
        return next;
      }),
    [setSelected],
  );
  const toggle = useCallback(
    (film: MetadataListItem) =>
      setSelected((prev) => {
        const next = new Map(prev);
        if (!next.delete(film.id)) next.set(film.id, film);
        return next;
      }),
    [setSelected],
  );
  const clear = useCallback(() => setSelected(NOTHING), [setSelected]);

  return {
    scopeKey,
    active,
    films: useMemo(() => [...selected.values()], [selected]),
    has: useCallback((id) => selected.has(id), [selected]),
    toggleMode: () => {
      setActive(!active);
      clear();
    },
    toggle,
    add,
    remove,
    clear,
  };
}

/**
 * 把一批影片加进选择, 影片可以是现取的 (整个系列). 取回来之前换了筛选条件或退出了选择模式就作罢,
 * 免得把已经看不到的影片选上.
 */
export function useAddFilms(selection: FilmSelection) {
  const { t } = useTranslation("common");
  const latest = useLatestRef(selection);
  const [busy, setBusy] = useState(false);

  async function addFilms(source: Films | (() => Promise<Films>)) {
    if (typeof source !== "function") {
      selection.add(source);
      return;
    }
    const { scopeKey } = selection;
    setBusy(true);
    try {
      const films = await source();
      if (latest.current.active && latest.current.scopeKey === scopeKey) selection.add(films);
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("toast.operationFailed")),
        color: "red",
      });
    } finally {
      setBusy(false);
    }
  }

  return { busy, addFilms };
}

/**
 * 接到海报墙或系列行上; 没开选择模式时为 undefined. `items` 是这一处显示的影片, 须引用稳定:
 * 勾选回调只随它换新, 已加载的卡片才不会跟着每次勾选全部重渲染.
 */
export function usePosterSelection(
  selection: FilmSelection,
  items: Films,
): PosterSelection | undefined {
  const { active, has, toggle } = selection;
  const onToggle = useCallback(
    (id: number) => {
      const film = items.find((item) => item.id === id);
      if (film !== undefined) toggle(film);
    },
    [items, toggle],
  );
  return active ? { selected: { has }, onToggle } : undefined;
}
