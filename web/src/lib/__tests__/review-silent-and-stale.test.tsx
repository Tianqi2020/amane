// (fork) Q447: 出错要看得见, 重开弹窗回到默认, 一页的重审日志只请求一次.
import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { type ReactElement, useState } from "react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { MediaDeleteDialog } from "@/components/library/media-delete-dialog";
import { RejudgeNote } from "@/components/reviews/rejudge-note";
import { RejudgePreviewModal } from "@/components/reviews/rejudge-preview-modal";
import { constraintError } from "@/components/schema-form/schema/validation";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const open = (element: ReactElement) =>
  renderAt(
    "/page",
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <MantineProvider>{element}</MantineProvider>
    </QueryClientProvider>,
  );

function serve(reply: (url: URL) => Response) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: RequestInfo | URL, init?: RequestInit) =>
      reply(new URL(new Request(input, init).url))) as typeof fetch,
  });
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

describe("一页多行的重审日志", () => {
  it("合成一个请求, 各行拿到自己的那条", async () => {
    const seen: string[][] = [];
    serve((url) => {
      seen.push(url.searchParams.getAll("row_ids"));
      return json({
        total: 2,
        items: [1, 2].map((id) => ({ id, row_id: id, reason: `r${id}`, undone_at: null })),
      });
    });
    await open(
      <>
        <RejudgeNote kind="image" rowId={1} />
        <RejudgeNote kind="image" rowId={2} />
      </>,
    );
    await waitFor(() => expect(screen.getAllByText("rejudge.restore")).toHaveLength(2));
    expect(seen).toEqual([["1", "2"]]);
  });
});

describe("重审确认框", () => {
  it("关掉再开, 勾选回到默认", async () => {
    function Harness() {
      const [opened, setOpened] = useState(true);
      return (
        <>
          <button type="button" onClick={() => setOpened((v) => !v)}>
            toggle
          </button>
          <RejudgePreviewModal
            opened={opened}
            onClose={() => setOpened(false)}
            kind="facet_dedup"
            hint=""
            preview={{ total: 1, counts: { auto: 1 }, samples: {}, token: "t" } as never}
            submitting={false}
            expanding={false}
            error={null}
            onExpandAll={() => {}}
            onConfirm={() => {}}
          />
        </>
      );
    }
    await open(<Harness />);
    const box = () => screen.findByRole<HTMLInputElement>("checkbox");
    fireEvent.click(await box());
    expect((await box()).checked).toBe(true);
    const toggle = screen.getByText("toggle");
    await act(async () => {
      fireEvent.click(toggle);
    });
    await waitFor(() => expect(screen.queryByRole("checkbox")).toBeNull());
    await act(async () => {
      fireEvent.click(toggle);
    });
    expect((await box()).checked).toBe(false);
  });
});

describe("删除清单读不出来", () => {
  it("显示错误和重试, 不说成没有可删的", async () => {
    serve(() => json({ detail: "boom" }, 500));
    await open(
      <MediaDeleteDialog
        libraryId={1}
        mediaFileIds={[1]}
        includeWorkDir={false}
        opened
        onClose={() => {}}
        onDeleted={() => {}}
      />,
    );
    expect(await screen.findByRole("button", { name: "actions.retry" })).toBeTruthy();
    expect(screen.queryByText(/cleanup\.empty/)).toBeNull();
  });
});

describe("字段约束", () => {
  it("ajv 不接受的 schema 不抛错", () => {
    const schema = { type: "string", pattern: "(" } as never;
    expect(constraintError(schema, "a", ((key: string) => key) as never)).toBeUndefined();
  });
});
