// (fork) 整理会挪动真实文件: 提交前先问, 写明在哪个库、多少个文件.
import type { TFunction } from "i18next";
import { confirm } from "@/lib/confirm";

export function confirmOrganize(
  t: TFunction<["library", "common"]>,
  name: string,
  num: number,
  /** 整个库 (最多这么多: 没识别出影片、被挡住的不动) 还是勾选的几个. */
  scope: "library" | "selected",
): Promise<boolean> {
  return confirm({
    title: t("library:organize.tooltip"),
    message: t(
      scope === "library" ? "library:organize.confirmLibrary" : "library:organize.confirmSelected",
      {
        name,
        num,
      },
    ),
    confirmLabel: t("library:organize.confirm"),
  });
}
