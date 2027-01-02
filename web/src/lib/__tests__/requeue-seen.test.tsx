// (fork) Q446: 「重新整理」真排时带上预演数到的文件.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { UnresolvedReviews } from "@/components/reviews/unresolved-reviews";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

describe("重新整理已放行的片", () => {
  it("确认后只发预演里的文件", async () => {
    const real: unknown[] = [];
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
        const request = new Request(input, init);
        const url = new URL(request.url);
        let body: unknown = { films: [], total: 0 };
        if (url.pathname.endsWith("/requeue-organize")) {
          if (url.searchParams.get("dry_run") === "false") real.push(await request.json());
          body = {
            queued_files: 2,
            films: 1,
            media_file_ids: [11, 12],
            dry_run: url.searchParams.get("dry_run") !== "false",
            organize_held: true,
          };
        }
        return new Response(JSON.stringify(body), {
          headers: { "content-type": "application/json" },
        });
      }) as typeof fetch,
    });
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <UnresolvedReviews />
      </QueryClientProvider>,
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /unresolved\.requeueButton/ }));
    });
    const go = await screen.findByRole("button", { name: /unresolved\.requeueDo/ });
    await act(async () => {
      fireEvent.click(go);
    });
    await waitFor(() => expect(real).toEqual([{ media_file_ids: [11, 12] }]));
  });
});
