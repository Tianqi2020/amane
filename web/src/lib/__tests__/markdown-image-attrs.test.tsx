// (fork) Q466 G10c-23: 对话里模型输出的 Markdown 图片直接加载外链. 前提: 模型输出 (或转述的网页内容) 里带外站图片地址.
// 对话页就是这样用的: agent-home.tsx 的 TextPart 只传 text, 不覆盖 img.
// 断言: 和评论正文一样不发 Referer、懒加载 (docs/dev/frontend.md「图片」).
import { MantineProvider } from "@mantine/core";
import { render } from "@testing-library/react";
import { expect, it } from "vitest";
import { MarkdownContent } from "@/components/markdown/markdown-content";

const draw = () =>
  render(
    <MantineProvider>
      <MarkdownContent text="看这张 ![图](https://tracker.example/p.png?u=1)" />
    </MantineProvider>,
  ).container;

it("sends no referrer and loads lazily", () => {
  expect(draw().querySelectorAll("img")).toHaveLength(1);
  for (const img of draw().querySelectorAll("img")) {
    expect([img.getAttribute("referrerpolicy"), img.getAttribute("loading")]).toEqual([
      "no-referrer",
      "lazy",
    ]);
  }
});
