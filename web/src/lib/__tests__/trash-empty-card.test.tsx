// (fork) 设置页「清空回收站」: 报批次数与占用, 确认框写明永久删除, 确认后才清; 有任务在跑时说明什么都没删.
import { MantineProvider } from "@mantine/core";
import { Notifications, notifications } from "@mantine/notifications";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { TrashEmptyCard } from "@/components/library/trash-empty-card";
import i18n from "@/i18n";
import { ConfirmHost } from "@/lib/confirm";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

function serve(busy = false, kept = 0, flaky = false, listed?: number) {
  const purged: unknown[] = [];
  let served = 0;
  let names = ["20260101-delete", "20260102-organize"];
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const req = input instanceof Request ? input : new Request(input);
      const path = new URL(req.url).pathname;
      if (path === "/api/libraries") return json({ items: [{ id: 3, name: "样例库" }] });
      if (path === "/api/libraries/3/image-trash/summary") {
        if (flaky && served++ > 0) return json({ detail: "回收目录读不出" }, 500);
        return json({
          batches: names.length,
          bytes: names.length * 1024,
          listed_bytes: listed ?? names.length * 1024,
          names,
        });
      }
      if (path === "/api/libraries/3/image-trash/purge") {
        purged.push(await req.json());
        if (busy) return json({ detail: "该库有整理或删除任务正在执行, 请稍后重试" }, 409);
        const count = names.length;
        names = [];
        return json({ batches: count, bytes: count * 1024, failed: [], kept });
      }
      return json({});
    }) as typeof fetch,
  });
  return purged;
}

async function open() {
  await i18n.changeLanguage("zh-CN");
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MantineProvider>
        <Notifications />
        <ConfirmHost />
        <TrashEmptyCard />
      </MantineProvider>
    </QueryClientProvider>,
  );
  const button = await screen.findByRole("button", { name: i18n.t("settings:trashEmpty.button") });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  return button;
}

async function press(element: HTMLElement) {
  await act(async () => {
    fireEvent.click(element);
  });
}

// 只在确认框里找: 行内的按钮同名, 而 Mantine 的共享门户节点跨用例保留, 不能按出现顺序取.
const confirmButton = () =>
  within(screen.getByRole("dialog")).getByRole("button", {
    name: i18n.t("settings:trashEmpty.button"),
  });

describe("设置页: 清空回收站", () => {
  afterEach(() => {
    notifications.clean();
    cleanup();
  });

  it("确认框写明永久删除并列出批次; 取消不清, 确认才清列出的批次", async () => {
    const purged = serve();
    const button = await open();
    await press(button);
    expect((await screen.findByText(/永久删除 2 批内容/)).textContent).toContain("不能撤销");
    await press(screen.getByText(i18n.t("common:actions.cancel")));
    expect(purged).toEqual([]);

    await press(button);
    await screen.findByText(/永久删除 2 批内容/);
    await press(confirmButton());
    await waitFor(() =>
      expect(purged).toEqual([{ batches: ["20260101-delete", "20260102-organize"] }]),
    );
    await screen.findByText(/已清空「样例库」的回收站/);
    await screen.findByText(i18n.t("settings:trashEmpty.empty"));
  });

  it("没列在名单里的批次没清时在结果里说明", async () => {
    serve(false, 1);
    await press(await open());
    await screen.findByText("20260101-delete");
    await press(confirmButton());
    await screen.findByText(
      new RegExp(i18n.t("settings:trashEmpty.kept", { kept: 1 }).slice(0, 8)),
    );
  });

  it("整理或删除任务在跑 (409): 说明什么都没删", async () => {
    serve(true);
    await press(await open());
    await screen.findByText(/永久删除 2 批内容/);
    await press(confirmButton());
    await screen.findByText(i18n.t("settings:trashEmpty.busy"));
  });

  it("确认框的大小只算这次清得掉的批次", async () => {
    serve(false, 0, false, 512);
    await press(await open());
    expect((await screen.findByText(/永久删除 2 批内容/)).textContent).toContain("512");
    await press(screen.getByText(i18n.t("common:actions.cancel")));
  });

  it("片库目录打不开: 说明打不开, 不写成回收站是空的, 清空按钮禁用", async () => {
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async (input: Request | string) => {
        const req = input instanceof Request ? input : new Request(input);
        if (new URL(req.url).pathname === "/api/libraries") {
          return json({ items: [{ id: 3, name: "样例库" }] });
        }
        return json({ batches: 0, bytes: 0, listed_bytes: 0, names: [], root_missing: true });
      }) as typeof fetch,
    });
    await i18n.changeLanguage("zh-CN");
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MantineProvider>
          <TrashEmptyCard />
        </MantineProvider>
      </QueryClientProvider>,
    );
    await screen.findByText(i18n.t("settings:trashEmpty.rootMissing"));
    expect(screen.queryByText(i18n.t("settings:trashEmpty.empty"))).toBeNull();
    const button = screen.getByRole("button", { name: i18n.t("settings:trashEmpty.button") });
    expect((button as HTMLButtonElement).disabled).toBe(true);
  });

  it("点清空时重新统计失败: 给提示, 不弹确认框也不清", async () => {
    const purged = serve(false, 0, true);
    await press(await open());
    await screen.findByText(
      i18n.t("settings:trashEmpty.recountFailed", { name: "样例库" }),
      undefined,
      { timeout: 10_000 },
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(purged).toEqual([]);
  }, 15_000);
});
