import { describe, expect, it } from "vitest";
import {
  actorFilterSearchSchema,
  actorFilterValuesFromSearch,
  actorListQueryFromSearch,
  mergeActorFilterPatch,
  type ActorsBrowseSearch,
} from "@/lib/actors/browse";

const base = (extra: Record<string, unknown> = {}) =>
  actorFilterSearchSchema.parse(extra) as unknown as ActorsBrowseSearch;

describe("演员页「没有作品的演员」三态", () => {
  it("缺省不显示 (hide), show 显示 (include), only 只显示", () => {
    expect(actorListQueryFromSearch(base()).filmless).toBe("hide");
    expect(actorListQueryFromSearch(base({ filmless: "show" })).filmless).toBe("include");
    expect(actorListQueryFromSearch(base({ filmless: "only" })).filmless).toBe("only");
  });

  it("旧地址 include_filmless=true 当作显示; 三态优先", () => {
    expect(actorFilterValuesFromSearch(base({ include_filmless: true })).filmless).toBe("show");
    expect(
      actorFilterValuesFromSearch(base({ include_filmless: true, filmless: "only" })).filmless,
    ).toBe("only");
  });

  it("写进地址、读回来一致 (刷新 / 返回后还在); 改选项回到第 1 页并清掉旧参数", () => {
    const prev = { ...base({ include_filmless: true }), page: 4 } as ActorsBrowseSearch;
    const next = mergeActorFilterPatch(prev, { filmless: "only" });
    expect(next.page).toBe(1);
    expect(next.include_filmless).toBeUndefined();
    const reread = actorFilterSearchSchema.parse(JSON.parse(JSON.stringify(next)));
    expect(reread.filmless).toBe("only");
    expect(mergeActorFilterPatch(next, { filmless: undefined }).filmless).toBeUndefined();
  });

  it("非法值回到默认", () => {
    expect(base({ filmless: "zzz" }).filmless).toBeUndefined();
  });
});
