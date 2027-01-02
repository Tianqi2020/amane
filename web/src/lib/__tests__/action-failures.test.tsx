// (fork) Q445: 请求失败时要让用户看到, 不能报成功.
import { notifications } from "@mantine/notifications";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { MediaFileResponse } from "@/client/types.gen";
import { LibraryMediaTable } from "@/components/library/library-media-table";
import { RejudgeButton } from "@/components/reviews/rejudge-button";
import i18n from "@/i18n";
import { ConfirmHost } from "@/lib/confirm";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
Element.prototype.scrollTo ??= () => {};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

function serve(reply: (request: Request, path: string) => Promise<Response> | Response) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      return reply(request, new URL(request.url).pathname);
    }) as typeof fetch,
  });
}

const open = (element: React.ReactElement) =>
  renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmHost />
      {element}
    </QueryClientProvider>,
  );

const click = async (element: Element) => {
  await act(async () => {
    fireEvent.click(element);
  });
};

let shown: string[] = [];

beforeEach(async () => {
  await i18n.changeLanguage("zh-CN");
  vi.restoreAllMocks();
  shown = [];
  vi.spyOn(notifications, "show").mockImplementation((data) => {
    shown.push(String(data.message));
    return "id";
  });
});

const media = {
  id: 7,
  library_id: 1,
  path: "/lib/a.mp4",
  status: "scraped",
  number: "ABC-001",
  size: 100,
} as unknown as MediaFileResponse;

const table = () => (
  <LibraryMediaTable
    libraryId={1}
    libraryPath="/lib"
    items={[media]}
    isLoading={false}
    total={1}
    page={1}
    selectionScope="s"
    sortBy={undefined}
    order={undefined}
    onPageChange={() => {}}
    onSort={() => {}}
  />
);

describe("媒体表格: 单删与行内刮削失败", () => {
  it("刮削请求失败: 提示出错, 不报「已提交」", async () => {
    serve(() => json({ detail: "排不进队列" }, 500));
    await open(table());
    await click(screen.getAllByLabelText(i18n.t("library:actions.scrape"))[0]!);
    await waitFor(() => expect(shown).toContain("排不进队列"));
    expect(shown).not.toContain(i18n.t("common:toast.scrapeStarted"));
  });

  it("删除请求失败: 提示出错, 不报「已删除」", async () => {
    serve(() => json({ detail: "删不掉" }, 500));
    await open(table());
    await click(screen.getAllByLabelText(i18n.t("library:cleanup.deleteMenu"))[0]!);
    await click(await screen.findByText(i18n.t("library:cleanup.deleteRecord")));
    const dialog = await screen.findByRole("dialog");
    await click(within(dialog).getByRole("button", { name: i18n.t("common:actions.delete") }));
    await waitFor(() => expect(shown).toContain("删不掉"));
    expect(shown).not.toContain(i18n.t("common:toast.mediaDeleted"));
  });
});

describe("重审执行失败", () => {
  it("确认框已经关掉, 仍弹出错提示", async () => {
    serve(async (request) => {
      const body = request.method === "POST" ? await request.json() : {};
      if (body.dry_run === true)
        return json({
          preview: { total: 1, counts: {}, samples: {}, token: "t", preview_id: "p" },
        });
      return json({ detail: "重审排不上" }, 500);
    });
    await open(<RejudgeButton kind="unmask" />);
    await click(screen.getByText(i18n.t("nfoReviews:rejudge.button")));
    await click(await screen.findByText(i18n.t("nfoReviews:rejudge.confirm")));
    await waitFor(() => expect(shown).toContain("重审排不上"));
  });
});
