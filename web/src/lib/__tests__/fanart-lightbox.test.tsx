import { MantineProvider } from "@mantine/core";
import { cleanup, fireEvent, render as rtlRender, screen } from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  FanartLightbox,
  FanartStrip,
  NO_SELECTION_CLASS,
} from "@/components/media/fanart-lightbox";

const render = (ui: ReactElement) => rtlRender(ui, { wrapper: MantineProvider });

afterEach(cleanup);

const images = ["/a.jpg", "/b.jpg", "/c.jpg"];

const shown = () => screen.getByRole("img").getAttribute("alt");

function overlay(): HTMLElement {
  const node = screen.getByRole("img").closest("[tabindex='-1']");
  if (!(node instanceof HTMLElement)) throw new Error("lightbox root not found");
  return node;
}

/** 让当前图按给定原始尺寸加载完成 (jsdom 不解码图片). */
function loadAs(width: number, height: number) {
  const img = screen.getByRole("img");
  Object.defineProperty(img, "naturalWidth", { value: width, configurable: true });
  Object.defineProperty(img, "naturalHeight", { value: height, configurable: true });
  fireEvent.load(img);
}

function selectSomeText(): Selection {
  const text = document.createElement("p");
  text.textContent = "页面上的文字";
  document.body.append(text);
  const range = document.createRange();
  range.selectNodeContents(text);
  const selection = window.getSelection();
  if (selection == null) throw new Error("no selection api");
  selection.removeAllRanges();
  selection.addRange(range);
  return selection;
}

describe("看图: 点哪里关闭", () => {
  const cases: Array<{ target: string; click: () => void; closes: boolean; after: string }> = [
    {
      // (C-18, D0617) 图片点开已是最大化显示, 再点关闭
      target: "图片本身",
      click: () => fireEvent.click(screen.getByRole("img")),
      closes: true,
      after: "fanart-0",
    },
    {
      target: "图外黑底",
      click: () => fireEvent.click(overlay()),
      closes: true,
      after: "fanart-0",
    },
    {
      target: "顶部计数",
      click: () => fireEvent.click(screen.getByText("1 / 3")),
      closes: true,
      after: "fanart-0",
    },
    {
      target: "下一张按钮",
      click: () => fireEvent.click(screen.getByLabelText("actions.next")),
      closes: false,
      after: "fanart-1",
    },
    {
      target: "上一张按钮",
      click: () => fireEvent.click(screen.getByLabelText("actions.previous")),
      closes: false,
      after: "fanart-2",
    },
    {
      target: "关闭按钮",
      click: () => fireEvent.click(screen.getByLabelText("actions.close")),
      closes: true,
      after: "fanart-0",
    },
  ];
  it.each(cases)("点$target → 关闭 $closes", ({ click, closes, after }) => {
    const onClose = vi.fn();
    render(<FanartLightbox images={images} onClose={onClose} />);
    click();
    expect(onClose).toHaveBeenCalledTimes(closes ? 1 : 0);
    expect(shown()).toBe(after);
  });

  it("只有一张时没有翻页按钮, 点图与点黑底都关闭 (C-18)", () => {
    const onClose = vi.fn();
    render(<FanartLightbox images={["/a.jpg"]} onClose={onClose} />);
    expect(screen.queryByLabelText("actions.next")).toBeNull();
    expect(screen.queryByLabelText("actions.previous")).toBeNull();
    fireEvent.click(screen.getByRole("img"));
    expect(onClose).toHaveBeenCalledTimes(1);
    fireEvent.click(overlay());
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it("刚滑动完补来的 click 不关闭", () => {
    const onClose = vi.fn();
    render(<FanartLightbox images={images} onClose={onClose} />);
    fireEvent.pointerDown(overlay(), {
      pointerType: "touch",
      pointerId: 1,
      clientX: 300,
      clientY: 100,
    });
    fireEvent.pointerUp(overlay(), {
      pointerType: "touch",
      pointerId: 1,
      clientX: 100,
      clientY: 100,
    });
    expect(shown()).toBe("fanart-1");
    fireEvent.click(overlay());
    expect(onClose).not.toHaveBeenCalled();
  });

  it("触屏纵向拖动、鼠标拖动都不翻页", () => {
    render(<FanartLightbox images={images} onClose={() => {}} />);
    fireEvent.pointerDown(overlay(), {
      pointerType: "touch",
      pointerId: 1,
      clientX: 100,
      clientY: 100,
    });
    fireEvent.pointerUp(overlay(), {
      pointerType: "touch",
      pointerId: 1,
      clientX: 160,
      clientY: 400,
    });
    fireEvent.pointerDown(overlay(), {
      pointerType: "mouse",
      pointerId: 2,
      clientX: 300,
      clientY: 100,
    });
    fireEvent.pointerUp(overlay(), {
      pointerType: "mouse",
      pointerId: 2,
      clientX: 100,
      clientY: 100,
    });
    expect(shown()).toBe("fanart-0");
  });
});

describe("看图: 翻页首尾循环", () => {
  const steps: Array<{ key: string; expected: string }> = [
    { key: "ArrowRight", expected: "fanart-1" },
    { key: "ArrowRight", expected: "fanart-2" },
    { key: "ArrowRight", expected: "fanart-0" },
    { key: "ArrowLeft", expected: "fanart-2" },
    { key: "ArrowDown", expected: "fanart-0" },
    { key: "ArrowUp", expected: "fanart-2" },
  ];
  it("方向键依次翻页, 末张下一张回到首张、首张上一张到末张", () => {
    const onClose = vi.fn();
    render(<FanartLightbox images={images} onClose={onClose} />);
    for (const { key, expected } of steps) {
      fireEvent.keyDown(document.documentElement, { key });
      expect(shown()).toBe(expected);
    }
    expect(onClose).not.toHaveBeenCalled();
  });

  it("翻页按钮同样循环", () => {
    render(<FanartLightbox images={images} initialIndex={2} onClose={() => {}} />);
    fireEvent.click(screen.getByLabelText("actions.next"));
    expect(shown()).toBe("fanart-0");
    fireEvent.click(screen.getByLabelText("actions.previous"));
    expect(shown()).toBe("fanart-2");
  });

  it.each([
    { initialIndex: -3, expected: "fanart-0" },
    { initialIndex: 9, expected: "fanart-2" },
  ])("起始序号 $initialIndex 越界时夹到 $expected", ({ initialIndex, expected }) => {
    render(<FanartLightbox images={images} initialIndex={initialIndex} onClose={() => {}} />);
    expect(shown()).toBe(expected);
  });

  it("没有图时不渲染", () => {
    render(<FanartLightbox images={[]} onClose={() => {}} />);
    expect(screen.queryByRole("img")).toBeNull();
  });
});

describe("看图: 原尺寸", () => {
  it.each([
    { size: [2000, 1500], button: true },
    { size: [800, 600], button: false },
  ])("原图 $size → 有原尺寸按钮 $button", ({ size, button }) => {
    render(<FanartLightbox images={images} onClose={() => {}} />);
    loadAs(size[0], size[1]);
    expect(screen.queryByLabelText("lightbox.actualSize") !== null).toBe(button);
  });

  it("按钮切换原尺寸, 不关闭; 原尺寸下上下键不翻页, 左右键照常", () => {
    const onClose = vi.fn();
    render(<FanartLightbox images={images} onClose={onClose} />);
    loadAs(2000, 1500);
    fireEvent.click(screen.getByLabelText("lightbox.actualSize"));
    expect(screen.getByLabelText("lightbox.fitWindow")).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.keyDown(document.documentElement, { key: "ArrowDown" });
    expect(shown()).toBe("fanart-0");
    fireEvent.click(screen.getByLabelText("lightbox.fitWindow"));
    expect(screen.getByLabelText("lightbox.actualSize")).toBeTruthy();
    fireEvent.keyDown(document.documentElement, { key: "ArrowRight" });
    expect(shown()).toBe("fanart-1");
    // (C-18) 放大看的时候再点图也关闭
    fireEvent.click(screen.getByLabelText("lightbox.actualSize"));
    loadAs(2000, 1500);
    fireEvent.click(screen.getByRole("img"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

describe("看图: 不出现选区", () => {
  it("根节点 user-select none 并取得焦点, img 不可拖, 图与按钮的 mousedown 被阻止", () => {
    render(<FanartLightbox images={images} onClose={() => {}} />);
    expect(overlay().style.userSelect).toBe("none");
    expect(document.activeElement).toBe(overlay());
    expect(screen.getByRole("img").getAttribute("draggable")).toBe("false");
    expect(fireEvent.mouseDown(screen.getByRole("img"))).toBe(false);
    for (const label of ["actions.close", "actions.previous", "actions.next"]) {
      expect(fireEvent.mouseDown(screen.getByLabelText(label))).toBe(false);
    }
  });

  it("打开时清掉已有选区; 看图期间不许开始选择, 冒出来的选区立即清掉; 关闭后恢复", () => {
    const selection = selectSomeText();
    const { unmount } = render(<FanartLightbox images={images} onClose={() => {}} />);
    // 清掉后只剩焦点带来的光标 (Caret), 没有会盖蓝的选区.
    expect(selection.type).not.toBe("Range");
    expect(fireEvent(document, new Event("selectstart", { bubbles: true, cancelable: true }))).toBe(
      false,
    );

    selectSomeText();
    expect(selection.type).toBe("Range");
    fireEvent(document, new Event("selectionchange"));
    expect(selection.type).not.toBe("Range");

    unmount();
    expect(fireEvent(document, new Event("selectstart", { bubbles: true, cancelable: true }))).toBe(
      true,
    );
    selectSomeText();
    fireEvent(document, new Event("selectionchange"));
    expect(selection.type).toBe("Range");
    selection.removeAllRanges();
  });

  it("看图期间 <html> 带禁选样式类, 黑底上按下也不开始选择; 关闭后去掉", () => {
    const root = document.documentElement;
    const { unmount } = render(<FanartLightbox images={images} onClose={() => {}} />);
    expect(root.classList.contains(NO_SELECTION_CLASS)).toBe(true);
    expect(fireEvent.mouseDown(overlay())).toBe(false);
    unmount();
    expect(root.classList.contains(NO_SELECTION_CLASS)).toBe(false);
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

function imgOf(container: HTMLElement, src: string): HTMLImageElement {
  const node = container.querySelector(`img[src="${src}"]`);
  if (!(node instanceof HTMLImageElement)) throw new Error(`img ${src} not found`);
  return node;
}

describe("剧照条: 只显示能加载的图", () => {
  const stills = ["/a.jpg", "/b.jpg", "/c.jpg"];

  it("加载中与加载失败的都不出框, 计数只算加载成功的, 看图层只翻这些", () => {
    const onShownChange = vi.fn();
    const { container } = render(
      <FanartStrip images={stills} hideFailed onShownChange={onShownChange} />,
    );
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    expect(onShownChange).toHaveBeenLastCalledWith(0);

    fireEvent.load(imgOf(container, "/a.jpg"));
    fireEvent.error(imgOf(container, "/b.jpg"));
    expect(screen.getAllByRole("button")).toHaveLength(1);
    expect(screen.queryByText("imageNotFound")).toBeNull();
    expect(onShownChange).toHaveBeenLastCalledWith(1);

    fireEvent.load(imgOf(container, "/c.jpg"));
    const buttons = screen.getAllByRole("button");
    expect(buttons).toHaveLength(2);
    expect(onShownChange).toHaveBeenLastCalledWith(2);

    // 看图层只有 a、c 两张, 点第二个框打开的是第二张.
    fireEvent.click(buttons[1]);
    expect(screen.getByText("2 / 2")).toBeTruthy();
    expect(screen.getByRole("img", { name: "fanart-1" })).toBeTruthy();
  });

  it("全部失败时显示 empty, 计数为 0", () => {
    const onShownChange = vi.fn();
    const { container } = render(
      <FanartStrip
        images={stills}
        hideFailed
        onShownChange={onShownChange}
        empty={<span>没有剧照</span>}
      />,
    );
    for (const src of stills) fireEvent.error(imgOf(container, src));
    expect(screen.getByText("没有剧照")).toBeTruthy();
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    expect(onShownChange).toHaveBeenLastCalledWith(0);
  });

  it("不开 hideFailed 时每张都出框, 失败的显示「未找到图片」, 计数不算失败的", () => {
    const onShownChange = vi.fn();
    const { container } = render(<FanartStrip images={stills} onShownChange={onShownChange} />);
    expect(screen.getAllByRole("button")).toHaveLength(3);
    expect(onShownChange).toHaveBeenLastCalledWith(3);
    fireEvent.error(imgOf(container, "/b.jpg"));
    expect(screen.getAllByRole("button")).toHaveLength(3);
    expect(screen.getByText("imageNotFound")).toBeTruthy();
    expect(onShownChange).toHaveBeenLastCalledWith(2);
  });
});

describe("看图: 作品组里点图", () => {
  it("Q302: 左右各两个按钮 (翻剧照 / 换作品), 点图关闭 (C-18)", () => {
    const onClose = vi.fn();
    const items = [
      { number: "A-1", images: ["/a1.jpg", "/a1b.jpg"] },
      { number: "A-2", images: ["/a2.jpg"] },
    ];
    render(<FanartLightbox works={{ items, initialNumber: "A-1" }} onClose={onClose} />);
    for (const name of ["prevStill", "nextStill", "prevWork", "nextWork"]) {
      expect(screen.getByRole("button", { name: `lightbox.${name}` })).toBeTruthy();
    }
    fireEvent.click(screen.getByRole("img"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
