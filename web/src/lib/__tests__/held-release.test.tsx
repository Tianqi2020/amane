// (fork) Q440: 任务横幅按类型放行; 整理不跟别的类型一起放, 放之前再确认.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Notifications } from "@mantine/notifications";
import { act, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { HeldBanner } from "@/components/task/held-banner";
import i18n from "@/i18n";
import { confirm } from "@/lib/confirm";
import { renderAt } from "./route-harness";

vi.mock("@/lib/confirm", () => ({ confirm: vi.fn(async () => true) }));

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const released: unknown[] = [];

function serve(failCount = false) {
  released.length = 0;
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const req = input instanceof Request ? input : new Request(input);
      const path = new URL(req.url).pathname;
      if (path === "/api/tasks/worker/release") released.push(await req.json());
      const failed = failCount && path === "/api/tasks";
      return new Response(
        JSON.stringify(
          failed
            ? { detail: "boom" }
            : path === "/api/tasks"
              ? { items: [], total: 2 }
              : { held_types: ["organize", "actor_scrape", "scrape"], paused: false },
        ),
        { status: failed ? 500 : 200, headers: { "content-type": "application/json" } },
      );
    }) as typeof fetch,
  });
}

const click = (el: HTMLElement) => act(async () => el.click());

async function open() {
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <HeldBanner />
      <Notifications />
    </QueryClientProvider>,
  );
  await click(await screen.findByRole("button", { name: i18n.t("tasks:held.release") }));
}

const box = (type: "organize" | "actor_scrape" | "scrape") =>
  screen.findByRole<HTMLInputElement>("checkbox", {
    name: i18n.t("tasks:held.typeRow", { type: i18n.t(`tasks:filters.${type}`), count: 2 }),
  });

/** 弹窗里的提交钮 (横幅上的同名按钮在它前面). */
function submit() {
  const buttons = screen.getAllByRole<HTMLButtonElement>("button", {
    name: i18n.t("tasks:held.release"),
    hidden: true,
  });
  return buttons[buttons.length - 1];
}

beforeEach(async () => {
  vi.mocked(confirm).mockClear();
  vi.mocked(confirm).mockResolvedValue(true);
  document.body.innerHTML = "";
  await i18n.changeLanguage("zh-CN");
});

describe("HeldBanner: 按类型放行", () => {
  it("默认什么都不勾; 只放行选中的类型, 不带整理, 也不问整理", async () => {
    serve();
    await open();
    expect((await box("organize")).checked).toBe(false);
    expect((await box("scrape")).checked).toBe(false);
    expect(submit().disabled).toBe(true);
    await click(await box("actor_scrape"));
    await click(submit());
    await waitFor(() => expect(released).toEqual([{ types: ["actor_scrape"] }]));
    expect(confirm).not.toHaveBeenCalled();
  });

  it("勾整理会取消别的勾选, 勾别的会取消整理", async () => {
    serve();
    await open();
    await click(await box("scrape"));
    await click(await box("organize"));
    expect((await box("scrape")).checked).toBe(false);
    await click(await box("actor_scrape"));
    expect((await box("organize")).checked).toBe(false);
  });

  it.each([
    { ok: true, sent: [{ types: ["organize"] }] },
    { ok: false, sent: [] },
  ])("放行整理要再确认 ($ok)", async ({ ok, sent }) => {
    vi.mocked(confirm).mockResolvedValue(ok);
    serve();
    await open();
    await click(await box("organize"));
    await click(submit());
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    await waitFor(() => expect(released).toEqual(sent));
  });

  it("数排队任务失败时有提示, 不弹窗", async () => {
    serve(true);
    await open();
    expect(await screen.findByText("boom")).toBeTruthy();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(released).toEqual([]);
  });
});
