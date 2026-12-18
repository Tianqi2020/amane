import { act, cleanup, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { parseKinds, useSeriesListFilter } from "@/lib/series-list-filter";
import { renderAt } from "./route-harness";

function Probe() {
  const f = useSeriesListFilter();
  return (
    <div>
      <output data-testid="state">
        {JSON.stringify({ q: f.q, kinds: f.kinds, active: f.active, params: f.params })}
      </output>
      <button onClick={() => f.setKinds([...f.kinds, "reissue"])}>addReissue</button>
      <button onClick={() => f.setKinds(["reissue"])}>onlyReissue</button>
      <button onClick={() => f.setKinds(["original", "edition", "unsure"])}>backToDefault</button>
      <button onClick={() => f.setKinds([])}>none</button>
      <button onClick={() => f.setQuery("ミニ")}>search</button>
      <button onClick={() => f.setSub("true")}>sub</button>
      <button onClick={() => f.setGap("has_gap")}>gap</button>
      <button onClick={f.clear}>clear</button>
    </div>
  );
}

const click = async (name: string) => {
  await act(async () => {
    screen.getByText(name).click();
  });
};
const state = () => JSON.parse(screen.getByTestId("state").textContent ?? "{}");

describe("series-list-filter: 筛选条件存进地址", () => {
  it("默认勾选正片 / 版本 / 拿不准, 不写进地址, 参数里带全三项", async () => {
    const { router } = await renderAt("/page", <Probe />);
    expect(state().kinds).toEqual(["original", "edition", "unsure"]);
    expect(state().active).toBe(false);
    expect(state().params.kinds).toEqual(["original", "edition", "unsure"]);
    expect(router.state.location.search).toEqual({});
  });

  it("每种都能单独勾选; 改种类回到第 1 页; 回到默认勾选时不写进地址", async () => {
    const { router } = await renderAt("/page?page=3", <Probe />);
    await click("onlyReissue");
    expect(router.state.location.search).toEqual({ kinds: "reissue" });
    expect(state().params.kinds).toEqual(["reissue"]);
    await click("backToDefault");
    expect(router.state.location.search).toEqual({});
    await click("addReissue");
    expect(router.state.location.search).toEqual({ kinds: "original,edition,unsure,reissue" });
  });

  it("至少留一种: 取消最后一种当作没点", async () => {
    const { router } = await renderAt("/page?kinds=split", <Probe />);
    await click("none");
    expect(router.state.location.search).toEqual({ kinds: "split" });
  });

  it("刷新后条件还在: 搜索 / 缺口 / 订阅 / 种类都从地址读回, 变成接口参数", async () => {
    await renderAt(
      "/page?q=%E3%83%9F%E3%83%8B&kinds=split,compilation&gap=has_gap&sub=true",
      <Probe />,
    );
    expect(state().q).toBe("ミニ");
    expect(state().active).toBe(true);
    expect(state().params).toMatchObject({
      q: "ミニ",
      kinds: ["split", "compilation"],
      gap: "has_gap",
      subscribed: true,
    });
  });

  it("清空筛选只清筛选, 保留排序; 地址里的非法值回到默认", async () => {
    const { router } = await renderAt(
      "/page?q=a&sort=series&kinds=zzz&gap=bad&sub=maybe",
      <Probe />,
    );
    expect(state().kinds).toEqual(["original", "edition", "unsure"]);
    expect(state().params.gap).toBeUndefined();
    expect(state().params.subscribed).toBeUndefined();
    await click("search");
    await click("sub");
    expect(router.state.location.search).toMatchObject({ sub: true });
    await click("clear");
    expect(router.state.location.search).toEqual({ sort: "series" });
  });

  it("纯数字搜索词 (DMM 系列 ID) 从地址读回仍是字符串", async () => {
    await renderAt("/page?q=204", <Probe />);
    expect(state().q).toBe("204");
    expect(state().params.q).toBe("204");
  });

  it("parseKinds 按固定顺序、忽略未知项", () => {
    expect(parseKinds("split,original,x")).toEqual(["original", "split"]);
    expect(parseKinds(undefined)).toEqual(["original", "edition", "unsure"]);
    expect(parseKinds("")).toEqual(["original", "edition", "unsure"]);
  });
});

describe("筛选条件在页面重新挂载后仍在 (地址保存)", () => {
  it("卸载再按同一地址挂载, 条件相同", async () => {
    const url = "/page?q=%E3%83%9F%E3%83%8B&kinds=reissue&gap=complete";
    const first = await renderAt(url, <Probe />);
    const before = state();
    cleanup();
    void first;
    await renderAt(url, <Probe />);
    expect(state()).toEqual(before);
    expect(state().kinds).toEqual(["reissue"]);
  });
});
