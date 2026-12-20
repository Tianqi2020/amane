import type { FacetKind } from "@/client/types.gen";
import { nameKindOfFacet, useShownNames } from "@/lib/localized-names";

/**
 * 列表 / 标签云里的名字 (fork 接入点): 演员、系列、片商、厂牌按显示设置换成中文版, 其余种类原样.
 * 只是一段文字, 外层的链接与样式不变.
 */
export function ShownName({ kind, name }: { kind: FacetKind; name: string }) {
  return <>{useShownNames()(nameKindOfFacet(kind), name).text}</>;
}
