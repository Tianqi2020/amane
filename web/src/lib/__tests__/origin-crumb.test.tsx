import { act, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { OriginCrumb } from "@/components/common/origin-crumb";
import { renderAt } from "./route-harness";

describe("OriginCrumb: 详情页第一节指回来处", () => {
  it("有合规 from 时指向来处, 点击走站内导航并保留来处的 search", async () => {
    const { router } = await renderAt(
      "/page",
      <OriginCrumb from="/nfo-reviews?tab=series&page=2" fallbackTo="/meta" fallbackLabel="影片" />,
    );
    const link = screen.getByRole("link");
    expect(link.getAttribute("href")).toBe("/nfo-reviews?tab=series&page=2");
    await act(async () => {
      link.click();
    });
    expect(router.history.location.pathname).toBe("/nfo-reviews");
    expect(router.history.location.search).toBe("?tab=series&page=2");
  });

  it("没有来处或来处不合规时回到固定入口 (含片库详情)", async () => {
    await renderAt(
      "/page",
      <OriginCrumb from="//evil.example" fallbackTo="/libraries" fallbackLabel="返回列表" />,
    );
    expect(screen.getByText("返回列表")).toBeTruthy();
  });
});
