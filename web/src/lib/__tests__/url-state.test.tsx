import { act, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { OriginOverrideContext, useCurrentOrigin, useInheritedFrom } from "@/lib/origin";
import { useUrlEnum, useUrlFlag, useUrlPage, useUrlSort } from "@/lib/url-state";
import { renderAt } from "./route-harness";

const VIEWS = ["pending", "done"] as const;
const FIELDS = ["number", "path"] as const;

function Probe() {
  const [page, setPage] = useUrlPage();
  const [view, setView] = useUrlEnum("view", VIEWS, "pending");
  const [open, setOpen] = useUrlFlag("open");
  const { sortBy, order, onSort } = useUrlSort(FIELDS);
  return (
    <div>
      <output data-testid="state">{JSON.stringify({ page, view, open, sortBy, order })}</output>
      <button onClick={() => setPage(3)}>page3</button>
      <button onClick={() => setPage(1)}>page1</button>
      <button onClick={() => setView("done")}>done</button>
      <button onClick={() => setOpen(!open)}>toggle</button>
      <button onClick={() => onSort("number")}>sort</button>
    </div>
  );
}

const click = async (name: string) => {
  await act(async () => {
    screen.getByText(name).click();
  });
};
const state = () => JSON.parse(screen.getByTestId("state").textContent ?? "{}");

describe("url-state: 位置存进地址, 刷新或后退回来原样还在", () => {
  it("从地址读出页码 / 子视图 / 开关 / 排序", async () => {
    await renderAt("/page?page=4&view=done&open=1&sort=path&order=desc", <Probe />);
    expect(state()).toEqual({ page: 4, view: "done", open: true, sortBy: "path", order: "desc" });
  });

  it("地址里的非法值回到默认, 不报错", async () => {
    await renderAt("/page?page=-2&view=zzz&sort=nope", <Probe />);
    expect(state()).toEqual({ page: 1, view: "pending", open: false });
  });

  it("翻页写进地址, 第 1 页不写; 一律 replace 不往历史里堆", async () => {
    const { router, history } = await renderAt("/page", <Probe />);
    const before = history.length;
    await click("page3");
    expect(router.state.location.search).toEqual({ page: 3 });
    await click("page1");
    expect(router.state.location.search).toEqual({});
    expect(history.length).toBe(before);
  });

  it("切子视图时清掉页码, 开关与排序往返", async () => {
    const { router } = await renderAt("/page?page=5", <Probe />);
    await click("done");
    expect(router.state.location.search).toEqual({ view: "done" });
    await click("toggle");
    expect(router.state.location.search).toEqual({ view: "done", open: 1 });
    await click("sort");
    expect(router.state.location.search).toMatchObject({ sort: "number" });
    await click("toggle");
    expect(router.state.location.search).not.toHaveProperty("open");
  });
});

function FromProbe() {
  const from = useInheritedFrom();
  const here = useCurrentOrigin();
  return <output data-testid="from">{JSON.stringify({ from, here })}</output>;
}

describe("来处 (from)", () => {
  it("详情页收到的合规 from 原样带下去, 不合规的忽略", async () => {
    await renderAt("/page?from=%2Fnfo-reviews%3Ftab%3Dseries%26page%3D2", <FromProbe />);
    expect(JSON.parse(screen.getByTestId("from").textContent ?? "{}").from).toEqual({
      from: "/nfo-reviews?tab=series&page=2",
    });
  });

  it("协议相对的 from 被忽略", async () => {
    await renderAt("/page?from=%2F%2Fevil.example", <FromProbe />);
    expect(JSON.parse(screen.getByTestId("from").textContent ?? "{}").from).toEqual({});
  });

  it("页面自己没有 from 时, Provider 给的来处优先 (系列补全 / 查询预设里的影片指回本页)", async () => {
    await renderAt(
      "/page?tab=new",
      <OriginOverrideContext.Provider value="/series-gaps/9?tab=new">
        <FromProbe />
      </OriginOverrideContext.Provider>,
    );
    const got = JSON.parse(screen.getByTestId("from").textContent ?? "{}");
    expect(got.from).toEqual({ from: "/series-gaps/9?tab=new" });
    expect(got.here).toBe("/page?tab=new");
  });
});
