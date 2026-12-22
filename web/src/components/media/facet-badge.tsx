import { Badge } from "@mantine/core";
import { Link } from "@tanstack/react-router";
import type { ActorGender, FacetKind } from "@/client/types.gen";
import { GenderMark } from "@/components/media/gender-mark";
import { FACET_KIND_COLOR, metaSearchForFacet } from "@/lib/facets";
import { nameKindOfFacet, useShownNames } from "@/lib/localized-names"; // (fork)
import { useInheritedFrom } from "@/lib/origin";

/** 去掉锚点行高, 让徽章高度就是 flex 项高度. */
const BADGE_LINK_STYLE = { textDecoration: "none", display: "inline-flex", lineHeight: 1 } as const;

interface FacetBadgeProps {
  kind: FacetKind;
  /** Facet id - 未知 (未建立投影索引) 时为 null/undefined, 渲染为不可点击的纯文本徽章. */
  id: number | null | undefined;
  name: string;
  /** 仅 actor: 来自 Actor 实体. unknown / 缺省不画符号. */
  gender?: ActorGender | null;
  /** "catalog": 分类实体页 (actor → /actors/$id); "meta": 片库列表并附带该 facet 过滤. @default "catalog" */
  mode?: "meta" | "catalog";
  variant?: "filled" | "light" | "outline" | "dot" | "transparent";
  size?: "xs" | "sm" | "md" | "lg";
}

/** 默认为实体页; `mode="meta"` 时进入片库筛选. */
export function FacetBadge({
  kind,
  id,
  name,
  gender,
  mode = "catalog",
  variant = "light",
  size = "sm",
}: FacetBadgeProps) {
  // (fork) 详情页内的徽标: 把详情页收到的来处原样带下去.
  const inheritedFrom = useInheritedFrom();
  // (fork) 名称中文版: 只换显示文字, 链接与筛选仍按 id / 原名.
  const label = useShownNames()(nameKindOfFacet(kind), name).text;
  const color = FACET_KIND_COLOR[kind];
  const leftSection =
    kind === "actor" && (gender === "female" || gender === "male") ? (
      <GenderMark gender={gender} size={12} />
    ) : undefined;

  if (id == null) {
    return (
      <Badge color={color} variant={variant} size={size} leftSection={leftSection}>
        {label}
      </Badge>
    );
  }

  if (mode === "catalog") {
    if (kind === "actor") {
      return (
        <Link
          to="/actors/$actorId"
          params={{ actorId: String(id) }}
          search={inheritedFrom}
          style={BADGE_LINK_STYLE}
        >
          <Badge
            component="span"
            color={color}
            variant={variant}
            size={size}
            leftSection={leftSection}
            style={{ cursor: "pointer" }}
          >
            {label}
          </Badge>
        </Link>
      );
    }
    return (
      <Link
        to="/catalog/$kind/$facetId"
        params={{ kind, facetId: String(id) }}
        search={inheritedFrom}
        style={BADGE_LINK_STYLE}
      >
        <Badge
          component="span"
          color={color}
          variant={variant}
          size={size}
          style={{ cursor: "pointer" }}
        >
          {label}
        </Badge>
      </Link>
    );
  }

  return (
    // (fork) 在片库页里点也当作从别处进入: 不改掉记住的筛选, 见 lib/last-view.ts
    <Link
      to="/meta"
      search={metaSearchForFacet(kind, id)}
      state={{ lastView: "arrive" }}
      style={BADGE_LINK_STYLE}
    >
      <Badge
        component="span"
        color={color}
        variant={variant}
        size={size}
        leftSection={leftSection}
        style={{ cursor: "pointer" }}
      >
        {label}
      </Badge>
    </Link>
  );
}
