import { MantineProvider } from "@mantine/core";
import { fireEvent, render as rtlRender, screen, waitFor } from "@testing-library/react";
import type { ReactElement } from "react";
import { describe, expect, it, vi } from "vitest";
import type { SeriesWorkItem } from "@/client/types.gen";
import { FanartLightbox } from "@/components/media/fanart-lightbox";
import { WorkCard } from "@/components/series/series-works-section";
import { renderAt } from "./route-harness";

const render = (ui: ReactElement) => rtlRender(ui, { wrapper: MantineProvider });

function work(number: string, extra: Partial<SeriesWorkItem> = {}): SeriesWorkItem {
  return {
    id: 1,
    number,
    content_id: null,
    title: `${number} 的标题`,
    release: "2024-05-01",
    cover_url: null,
    metadata_id: null,
    library_cover_url: null,
    image_status: "not_found",
    cover_local: null,
    still_urls: [],
    actors: [],
    status: "missing",
    is_new: false,
    in_source: true,
    limited: false,
    kind: "original",
    kind_source: null,
    kind_of: null,
    kind_reason: null,
    edition_of: null,
    edition_form: null,
    other_editions: [],
    format: "2d",
    sources: ["dmm"],
    ...extra,
  };
}

function renderCard(target: SeriesWorkItem, all: SeriesWorkItem[]) {
  return renderAt(
    "/page",
    <WorkCard
      work={target}
      worksByNumber={new Map(all.map((w) => [w.number, w]))}
      onScrape={() => {}}
      scraping={false}
      onSetKind={() => {}}
      kindPending={false}
    />,
  );
}

const base = work("TEST-001", {
  other_editions: [
    { number: "TEST-001-B", content_id: null, title: "蓝光版标题", form: "bluray" },
    { number: "TEST-001-X", content_id: null, title: "查不到的版本", form: "dod" },
  ],
});
const blu = work("TEST-001-B", {
  id: 2,
  title: "蓝光版标题",
  kind: "edition",
  edition_form: "bluray",
  limited: true,
  other_editions: [{ number: "TEST-001", content_id: null, title: null, form: "original" }],
});

describe("作品卡: 其它版本", () => {
  it("「含其它版本」是独立一行, 不在番号行里", async () => {
    await renderCard(base, [base, blu]);
    const line = screen.getByTestId("other-editions-line");
    const numberRow = screen.getByTestId("work-number-row");
    expect(numberRow.contains(line)).toBe(false);
    expect(line.getAttribute("title")).toBeNull();
    expect(line.textContent).toContain("otherEditions");
  });

  it("悬停出现版本作品的番号和标题; 查不到的退回番号、标题、形态名; 悬浮卡里没有嵌套悬浮", async () => {
    await renderCard(base, [base, blu]);
    fireEvent.mouseEnter(screen.getByTestId("other-editions-line"));
    await waitFor(() => expect(screen.getAllByText("TEST-001-B").length).toBeGreaterThan(0));
    expect(screen.getByText("蓝光版标题")).toBeTruthy();
    expect(screen.getAllByText("TEST-001-X").length).toBeGreaterThan(0);
    expect(screen.getByText("查不到的版本")).toBeTruthy();
    expect(screen.getByText("edition.dod")).toBeTruthy();
    // 只有卡片自己那一行; 版本作品 (自己也有其它版本) 在悬浮窗里不再出现这一行.
    expect(screen.getAllByTestId("other-editions-line")).toHaveLength(1);
    // 只读: 悬浮卡里没有改种类菜单按钮、刮削按钮, 封面不能点.
    expect(screen.getAllByLabelText("kindMenu.title")).toHaveLength(1);
    expect(screen.getAllByText("section.scrape")).toHaveLength(1);
    expect(screen.queryByTestId("other-editions-more")).toBeNull(); // 不超过 5 个: 没有「还有 N 个」
  });

  it("版本超过 5 个时悬浮窗末尾提示还有几个", async () => {
    const many = work("TEST-010", {
      other_editions: Array.from({ length: 7 }, (_, i) => ({
        number: `TEST-010-${i}`,
        content_id: null,
        title: null,
        form: "dod",
      })),
    });
    await renderCard(many, [many]);
    fireEvent.mouseEnter(screen.getByTestId("other-editions-line"));
    await waitFor(() => expect(screen.getByTestId("other-editions-more")).toBeTruthy());
    expect(screen.getByTestId("other-editions-more").textContent).toContain("otherEditionsMore");
    expect(screen.queryByText("TEST-010-5")).toBeNull();
  });

  it("悬浮卡里的种类徽标没有提示框", async () => {
    const kinded = work("TEST-020-B", {
      id: 3,
      kind: "edition",
      kind_reason: "判定理由",
      edition_form: "bluray",
      limited: true,
    });
    const host = work("TEST-020", {
      other_editions: [{ number: "TEST-020-B", content_id: null, title: null, form: "bluray" }],
    });
    await renderCard(host, [host, kinded]);
    fireEvent.mouseEnter(screen.getByTestId("other-editions-line"));
    await waitFor(() => expect(screen.getAllByText("TEST-020-B").length).toBeGreaterThan(0));
    const badge = screen.getByText("kind.edition");
    fireEvent.mouseEnter(badge);
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByText("判定理由")).toBeNull();
  });

  it("没有其它版本时不渲染这一行", async () => {
    await renderCard(work("TEST-002"), []);
    expect(screen.queryByTestId("other-editions-line")).toBeNull();
  });
});

const shown = () => screen.getByRole("img").getAttribute("alt");

describe("作品卡: 来源网站徽标", () => {
  it.each([
    { sources: ["dmm"] as const, badge: false },
    { sources: ["dmm", "mgstage"] as const, badge: false },
    { sources: ["mgstage"] as const, badge: true },
  ])("一览来源 $sources → MGSTAGE 徽标 $badge", async ({ sources, badge }) => {
    const target = work("TEST-002", { sources: [...sources] });
    await renderCard(target, [target]);
    expect(screen.queryByText("source.mgstage") !== null).toBe(badge);
  });
});

describe("看图: FanartLightbox", () => {
  const images = ["/a.jpg", "/b.jpg", "/c.jpg"];

  it("close 模式点图关闭, zoom 模式点图不关", async () => {
    const onClose = vi.fn();
    const { unmount } = render(
      <FanartLightbox images={images} imageClick="close" onClose={onClose} />,
    );
    expect(screen.getByRole("img").style.cursor).toBe("zoom-out");
    fireEvent.click(screen.getByRole("img"));
    expect(onClose).toHaveBeenCalledTimes(1);
    unmount();

    const onClose2 = vi.fn();
    render(<FanartLightbox images={images} onClose={onClose2} />);
    fireEvent.click(screen.getByRole("img"));
    expect(onClose2).not.toHaveBeenCalled();
  });

  it("close 模式: 四个方向键翻页 (循环), 点黑底关闭", () => {
    const onClose = vi.fn();
    render(<FanartLightbox images={images} imageClick="close" onClose={onClose} />);
    expect(shown()).toBe("fanart-0");
    fireEvent.keyDown(document.documentElement, { key: "ArrowDown" });
    expect(shown()).toBe("fanart-1");
    fireEvent.keyDown(document.documentElement, { key: "ArrowRight" });
    expect(shown()).toBe("fanart-2");
    fireEvent.keyDown(document.documentElement, { key: "ArrowRight" });
    expect(shown()).toBe("fanart-0");
    fireEvent.keyDown(document.documentElement, { key: "ArrowUp" });
    expect(shown()).toBe("fanart-2");
    fireEvent.keyDown(document.documentElement, { key: "ArrowLeft" });
    expect(shown()).toBe("fanart-1");
    expect(onClose).not.toHaveBeenCalled();
  });

  it("zoom 模式只有左右键翻页", () => {
    render(<FanartLightbox images={images} onClose={() => {}} />);
    fireEvent.keyDown(document.documentElement, { key: "ArrowDown" });
    expect(shown()).toBe("fanart-0");
    fireEvent.keyDown(document.documentElement, { key: "ArrowRight" });
    expect(shown()).toBe("fanart-1");
  });

  it("close 模式点两侧区翻页, 不关闭", () => {
    const onClose = vi.fn();
    render(<FanartLightbox images={images} imageClick="close" onClose={onClose} />);
    fireEvent.click(screen.getByTestId("lightbox-next-zone"));
    expect(shown()).toBe("fanart-1");
    fireEvent.click(screen.getByTestId("lightbox-prev-zone"));
    fireEvent.click(screen.getByTestId("lightbox-prev-zone"));
    expect(shown()).toBe("fanart-2");
    expect(onClose).not.toHaveBeenCalled();
  });

  it("刚滑动完补来的 click 不关闭、不翻页 (图、两侧区都一样)", () => {
    const onClose = vi.fn();
    render(<FanartLightbox images={images} imageClick="close" onClose={onClose} />);
    const root = screen.getByRole("img").closest("[tabindex='-1']") as HTMLElement;
    fireEvent.pointerDown(root, { pointerType: "touch", pointerId: 1, clientX: 300, clientY: 100 });
    fireEvent.pointerUp(root, { pointerType: "touch", pointerId: 1, clientX: 100, clientY: 100 });
    expect(shown()).toBe("fanart-1");
    fireEvent.click(screen.getByRole("img"));
    fireEvent.click(screen.getByTestId("lightbox-next-zone"));
    fireEvent.click(screen.getByTestId("lightbox-prev-zone"));
    expect(onClose).not.toHaveBeenCalled();
    expect(shown()).toBe("fanart-1");
  });

  it("防选中: 根节点 user-select none, img 不可拖, 按钮 mousedown 被阻止", () => {
    render(<FanartLightbox images={images} onClose={() => {}} />);
    const root = screen.getByRole("img").closest("[tabindex='-1']") as HTMLElement;
    expect(root).toBeTruthy();
    expect(root.style.userSelect).toBe("none");
    expect(document.activeElement).toBe(root);
    expect(screen.getByRole("img").getAttribute("draggable")).toBe("false");
    expect(fireEvent.mouseDown(screen.getByRole("img"))).toBe(false);
    for (const label of ["actions.close", "actions.previous", "actions.next"]) {
      expect(fireEvent.mouseDown(screen.getByLabelText(label))).toBe(false);
    }
  });

  it("关闭后焦点回到点开它的元素", () => {
    const opener = document.createElement("button");
    document.body.append(opener);
    opener.focus();
    const { unmount } = render(<FanartLightbox images={images} onClose={() => {}} />);
    expect(document.activeElement).not.toBe(opener);
    unmount();
    expect(document.activeElement).toBe(opener);
    opener.remove();
  });
});
