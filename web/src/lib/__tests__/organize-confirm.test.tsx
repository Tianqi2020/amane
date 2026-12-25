// (fork) 「整理落盘」「批量整理」点下去先问: 会挪多少个文件、在哪个库.
import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { LibraryResponse } from "@/client/types.gen";
import { LibraryActionButtons } from "@/components/library/library-actions";
import i18n from "@/i18n";
import { ConfirmHost } from "@/lib/confirm";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const json = (body: unknown) =>
  new Response(JSON.stringify(body), { headers: { "content-type": "application/json" } });

function serve() {
  const submitted: unknown[] = [];
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const req = input instanceof Request ? input : new Request(input);
      const path = new URL(req.url).pathname;
      if (req.method === "POST" && path === "/api/tasks") submitted.push(await req.json());
      if (path === "/api/media") return json({ total: 1234, items: [] });
      return json({});
    }) as typeof fetch,
  });
  return submitted;
}

const library = { id: 3, name: "样例库", path: "/lib" } as unknown as LibraryResponse;

async function choose() {
  await act(async () => {
    fireEvent.click(screen.getByLabelText(i18n.t("library:actionGroups.menuLabel")));
  });
  await act(async () => {
    fireEvent.click(await screen.findByText(i18n.t("library:organize.tooltip")));
  });
}

describe("整理落盘: 先确认", () => {
  it("写明库名和文件数; 取消不提交, 确认才提交", async () => {
    await i18n.changeLanguage("zh-CN");
    const submitted = serve();
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <MantineProvider>
          <ConfirmHost />
          <LibraryActionButtons library={library} onConfigure={() => {}} hideScan />
        </MantineProvider>
      </QueryClientProvider>,
    );
    await choose();
    const message = await screen.findByText(/样例库/);
    expect(message.textContent).toContain("1234");
    await act(async () => {
      fireEvent.click(screen.getByText(i18n.t("common:actions.cancel")));
    });
    expect(submitted).toEqual([]);

    await choose();
    await screen.findByText(/样例库/);
    await act(async () => {
      fireEvent.click(screen.getByText(i18n.t("library:organize.confirm")));
    });
    await waitFor(() => expect(submitted).toEqual([{ type: "organize", library_id: 3 }]));
  });
});
