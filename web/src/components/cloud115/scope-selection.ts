// (fork) 115 整理范围的勾选: 选中一个文件夹即包含它的子文件夹, 其中可以再去掉几个 (记为跳过);
// 「来源可信」只能标在选中的范围里.

export interface ScopeSelection {
  /** 要整理的文件夹 (从根目录写起的路径). */
  include: string[];
  /** 其中跳过的子文件夹. */
  exclude: string[];
  /** 其中内容核实过的. */
  trusted: string[];
}

const under = (path: string, folder: string) => path === folder || path.startsWith(`${folder}/`);

/** ``path`` 是否在 ``folders`` 之一里面 (含本身). */
export const isCovered = (folders: readonly string[], path: string): boolean =>
  folders.some((folder) => under(path, folder));

/** 是否由上级文件夹带上的 (自己没单独勾): 这时只能去上级改. */
export const isInherited = (folders: readonly string[], path: string): boolean =>
  isCovered(folders, path) && !folders.includes(path);

/** ``folders`` 里有没有 ``path`` 下级的. */
export const hasInside = (folders: readonly string[], path: string): boolean =>
  folders.some((folder) => isInherited([path], folder));

/** 是否要整理: 在选中的范围里, 又没有跳过. */
export const isIncluded = ({ include, exclude }: ScopeSelection, path: string): boolean =>
  isCovered(include, path) && !isCovered(exclude, path);

/** 加上时去掉已被它包含的下级, 免得同一处写两遍. */
const add = (folders: readonly string[], path: string): string[] =>
  isCovered(folders, path)
    ? [...folders]
    : [...folders.filter((folder) => !under(folder, path)), path].toSorted((a, b) =>
        a.localeCompare(b),
      );
const drop = (folders: readonly string[], path: string): string[] =>
  folders.filter((folder) => !under(folder, path));

export function setIncluded(selection: ScopeSelection, path: string, on: boolean): ScopeSelection {
  if (on)
    return {
      ...selection,
      include: add(selection.include, path),
      exclude: drop(selection.exclude, path),
    };
  // 由上级带上的去掉时, 上级保留, 只跳过这一个
  const inherited = isInherited(selection.include, path);
  return {
    include: inherited ? selection.include : drop(selection.include, path),
    exclude: inherited ? add(selection.exclude, path) : drop(selection.exclude, path),
    trusted: drop(selection.trusted, path),
  };
}

export function setTrusted(selection: ScopeSelection, path: string, on: boolean): ScopeSelection {
  if (on && !isIncluded(selection, path)) return selection;
  return {
    ...selection,
    trusted: on
      ? add(selection.trusted, path)
      : selection.trusted.filter((folder) => folder !== path),
  };
}

export const sameSelection = (a: ScopeSelection, b: ScopeSelection): boolean => {
  const key = (value: ScopeSelection) =>
    JSON.stringify([value.include.toSorted(), value.exclude.toSorted(), value.trusted.toSorted()]);
  return key(a) === key(b);
};
