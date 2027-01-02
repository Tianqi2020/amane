// (fork) 审核列表的多选: 表头复选框只作用于本页, 别页已选的条目保留.
import { useState } from "react";

export function usePageSelection(pageIds: readonly number[]) {
  const [selected, setSelected] = useState<ReadonlySet<number>>(new Set());
  const allOnPage = pageIds.length > 0 && pageIds.every((id) => selected.has(id));

  function change(ids: readonly number[], on: boolean) {
    setSelected((prev) => {
      const next = new Set(prev);
      for (const id of ids) {
        if (on) next.add(id);
        else next.delete(id);
      }
      return next;
    });
  }

  return {
    selected,
    allOnPage,
    toggle: (id: number, on: boolean) => change([id], on),
    togglePage: (on: boolean) => change(pageIds, on),
    clear: () => setSelected(new Set()),
  };
}
