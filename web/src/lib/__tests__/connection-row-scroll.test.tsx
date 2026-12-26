// (fork) 设置页内点「去设置登录」: 换页的回顶之后仍要滚到指定的那一行.
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import { MantineProvider, Table } from "@mantine/core";
import { act, render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ConnectionItem } from "@/client/types.gen";
import { ConnectionRow } from "@/components/connections/connection-row";
import "./route-harness";

const item = {
  id: "forum:x999x",
  name: "x999x",
  level: "ok",
  last_verified_at: null,
} as unknown as ConnectionItem;

describe("状态表: 指到某一行", () => {
  it("换页回到顶部之后才滚, 不被盖掉", async () => {
    const calls: string[] = [];
    window.scrollTo = vi.fn(() => void calls.push("top")) as typeof window.scrollTo;
    Element.prototype.scrollIntoView = vi.fn(() => void calls.push("row"));
    const root = createRootRoute({ component: Outlet });
    const from = createRoute({ getParentRoute: () => root, path: "/from", component: () => null });
    const to = createRoute({
      getParentRoute: () => root,
      path: "/to",
      component: () => (
        <MantineProvider>
          <Table>
            <Table.Tbody>
              <ConnectionRow
                item={item}
                columns="key"
                actions={{ isTarget: () => true } as never}
              />
            </Table.Tbody>
          </Table>
        </MantineProvider>
      ),
    });
    const router = createRouter({
      routeTree: root.addChildren([from, to]),
      history: createMemoryHistory({ initialEntries: ["/from"] }),
      scrollRestoration: true,
    });
    await act(async () => {
      render(<RouterProvider router={router} />);
      await router.load();
    });
    calls.length = 0;
    await act(async () => {
      await router.navigate({ to: "/to" } as never);
      await new Promise((resolve) => setTimeout(resolve, 100));
    });
    expect(calls).toContain("top");
    expect(calls.at(-1)).toBe("row");
  });
});
