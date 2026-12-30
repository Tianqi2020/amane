// RC1 G10c-23: 对话里模型输出的 Markdown 图片直接加载外链. 前提: 模型输出 (或转述的网页内容) 里带外站图片地址.
// 对话页就是这样用的: agent-home.tsx 的 TextPart 只传 text, 不覆盖 img.
// 两条断言: 打开对话不应自动向外站发请求; 退一步, 至少要和评论正文一样不发 Referer、懒加载 (docs/dev/frontend.md「图片」).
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

it("does not load an external image by itself", () => {
  const sources = [...draw().querySelectorAll("img")].map((img) => img.getAttribute("src") ?? "");
  expect(sources.filter((src) => /^https?:\/\//.test(src))).toEqual([]);
});

it("sends no referrer and loads lazily if it does load one", () => {
  for (const img of draw().querySelectorAll("img")) {
    expect([img.getAttribute("referrerpolicy"), img.getAttribute("loading")]).toEqual([
      "no-referrer",
      "lazy",
    ]);
  }
});
