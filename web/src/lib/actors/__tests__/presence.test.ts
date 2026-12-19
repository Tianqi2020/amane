import { describe, expect, it } from "vitest";
import {
  actorFilterSearchSchema,
  actorFilterValuesFromSearch,
  actorListQueryFromSearch,
  hasNonDefaultActorFilters,
  mergeActorFilterPatch,
  type ActorsBrowseSearch,
} from "@/lib/actors/browse";

const base = (extra: Record<string, unknown> = {}) =>
  actorFilterSearchSchema.parse(extra) as unknown as ActorsBrowseSearch;

describe("演员页「无信息 / 无头像 / 未知性别」三态", () => {
  it("缺省不限 (include), only 只显示, hide 不显示", () => {
    const q = actorListQueryFromSearch(base());
    expect([q.no_info, q.no_image, q.unknown_gender]).toEqual(["include", "include", "include"]);
    const only = actorListQueryFromSearch(
      base({ no_info: "only", no_image: "hide", unknown_gender: "only" }),
    );
    expect([only.no_info, only.no_image, only.unknown_gender]).toEqual(["only", "hide", "only"]);
  });

  it("旧地址 has_person / has_image 并入三态, 新参数优先", () => {
    const values = actorFilterValuesFromSearch(base({ has_person: "false", has_image: "true" }));
    expect(values.no_info).toBe("only");
    expect(values.no_image).toBe("hide");
    expect(
      actorFilterValuesFromSearch(base({ has_person: "false", no_info: "hide" })).no_info,
    ).toBe("hide");
  });

  it("写进地址、读回来一致; 改选项回到第 1 页并清掉旧参数; 算作非默认筛选", () => {
    const prev = { ...base({ has_person: "true" }), page: 3 } as ActorsBrowseSearch;
    const next = mergeActorFilterPatch(prev, { no_info: "only" });
    expect(next.page).toBe(1);
    expect(next.has_person).toBeUndefined();
    const reread = actorFilterSearchSchema.parse(JSON.parse(JSON.stringify(next)));
    expect(reread.no_info).toBe("only");
    expect(hasNonDefaultActorFilters(actorFilterValuesFromSearch(next))).toBe(true);
    expect(mergeActorFilterPatch(next, { no_info: undefined }).no_info).toBeUndefined();
  });

  it("非法值回到默认", () => {
    expect(base({ no_image: "zzz" }).no_image).toBeUndefined();
  });
});

describe("只看未知性别时不再带默认的性别筛选", () => {
  it("unknown_gender=only 不发 gender (默认女演员不叠加), 其余照常", () => {
    const only = actorFilterSearchSchema.parse({
      unknown_gender: "only",
    }) as unknown as ActorsBrowseSearch;
    expect(actorListQueryFromSearch(only).gender).toBeUndefined();
    expect(actorListQueryFromSearch(only).unknown_gender).toBe("only");
    const hide = actorFilterSearchSchema.parse({
      unknown_gender: "hide",
    }) as unknown as ActorsBrowseSearch;
    expect(actorListQueryFromSearch(hide).gender).toEqual(["female"]);
  });
});
