#!/usr/bin/env node
// (fork) 功能清单: 从源码里列出界面上的控件 (按钮、菜单项、开关、页签、输入框等) 与它们的文字, 和另一个提交比出增、减、搬动.
// 只出报告, 不设门槛. 用处: PR 里看出有没有丢按钮; 同步上游时看出上游新加了哪些入口, 见 docs/dev/upstream-sync.md.
//
//   node scripts/ui-inventory.mjs                 列出当前工作区每个文件的控件数
//   node scripts/ui-inventory.mjs --base <提交>    与该提交比较, 输出 Markdown
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const WEB = fileURLToPath(new URL("..", import.meta.url));
const LOCALE = join("src", "i18n", "locales", "zh-CN");
/** 组件名 → 报告里的叫法. 新的可交互公共件要在这里登记才会进清单. */
const KINDS = new Map(
  Object.entries({
    Button: "按钮",
    UnstyledButton: "按钮",
    FileButton: "按钮",
    ActionIcon: "图标按钮",
    HintedActionIcon: "图标按钮",
    "Menu.Item": "菜单项",
    "Tabs.Tab": "页签",
    NavLink: "导航项",
    Switch: "开关",
    Checkbox: "勾选",
    Radio: "单选",
    Chip: "标签按钮",
    SegmentedControl: "切换",
    EnumToggle: "切换",
    Select: "下拉框",
    MultiSelect: "下拉框",
    Autocomplete: "下拉框",
    TagsInput: "输入框",
    TextInput: "输入框",
    NumberInput: "输入框",
    PasswordInput: "输入框",
    Textarea: "输入框",
    Slider: "滑块",
  }),
);
const LABEL_PROPS = ["label", "aria-label", "title", "placeholder"];

function sourceFiles(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory())
      return entry.name === "client" || entry.name === "__tests__" ? [] : sourceFiles(path);
    return entry.name.endsWith(".tsx") && !entry.name.endsWith(".test.tsx") ? [path] : [];
  });
}

function loadLocale(root) {
  const dir = join(root, LOCALE);
  return Object.fromEntries(
    readdirSync(dir)
      .filter((name) => name.endsWith(".json"))
      .map((name) => [name.slice(0, -5), JSON.parse(readFileSync(join(dir, name), "utf8"))]),
  );
}

/** 一个表达式的文字: 字符串、t("键")、条件表达式两边; 认不出的返回源码片段, 免得两个不同的控件混成一个. */
function labelOf(node, locale, namespace) {
  if (ts.isStringLiteralLike(node)) return node.text;
  if (ts.isParenthesizedExpression(node)) return labelOf(node.expression, locale, namespace);
  if (ts.isConditionalExpression(node))
    return [node.whenTrue, node.whenFalse]
      .map((side) => labelOf(side, locale, namespace))
      .join(" / ");
  const [first] = ts.isCallExpression(node) ? node.arguments : [];
  if (ts.isCallExpression(node) && node.expression.getText() === "t" && first !== undefined) {
    if (ts.isStringLiteralLike(first)) {
      const [ns, key] = first.text.includes(":") ? first.text.split(":") : [namespace, first.text];
      const text = key.split(".").reduce((value, part) => value?.[part], locale[ns]);
      return typeof text === "string" ? text : first.text;
    }
  }
  return `{${node.getText().replace(/\s+/g, " ").slice(0, 60)}}`;
}

function childText(element, locale, namespace) {
  return element.children
    .flatMap((child) => {
      if (ts.isJsxText(child)) return child.text.trim() === "" ? [] : [child.text.trim()];
      if (ts.isJsxExpression(child) && child.expression !== undefined)
        return [labelOf(child.expression, locale, namespace)];
      return [];
    })
    .join(" ");
}

/** 一棵源码树里的全部控件: [{file, kind, label}]. `root` 是含 src/ 的目录. */
function inventory(root) {
  const locale = loadLocale(root);
  return sourceFiles(join(root, "src")).flatMap((path) => {
    const text = readFileSync(path, "utf8");
    const source = ts.createSourceFile(path, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    const namespace = /useTranslation\(\s*\[?\s*["']([\w-]+)["']/.exec(text)?.[1] ?? "common";
    const file = relative(join(root, "src"), path).split(sep).join("/");
    const found = [];
    const visit = (node) => {
      if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
        const kind = KINDS.get(node.tagName.getText());
        if (kind !== undefined) {
          const props = new Map(
            node.attributes.properties
              .filter((prop) => ts.isJsxAttribute(prop) && prop.initializer !== undefined)
              .map((prop) => [prop.name.getText(), prop.initializer]),
          );
          const own = LABEL_PROPS.map((name) => props.get(name)).find((v) => v !== undefined);
          const value = own !== undefined && ts.isJsxExpression(own) ? own.expression : own;
          const inner = ts.isJsxOpeningElement(node)
            ? childText(node.parent, locale, namespace)
            : "";
          const label = value === undefined ? inner : labelOf(value, locale, namespace);
          found.push({ file, kind, label: label === "" ? "(无文字)" : label });
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(source);
    return found;
  });
}

function checkout(ref) {
  const dir = mkdtempSync(join(tmpdir(), "amane-ui-inventory-"));
  const archive = join(dir, "src.tar");
  execFileSync("git", ["archive", "--output", archive, ref, "src"], { cwd: WEB });
  execFileSync("tar", ["-xf", "src.tar"], { cwd: dir });
  if (!existsSync(join(dir, LOCALE))) throw new Error(`${ref} 里没有 web/${LOCALE}`);
  return dir;
}

const nameOf = (item) => `${item.kind}「${item.label}」`;
const placeOf = (item) => `${nameOf(item)} · ${item.file}`;

function count(items, keyOf) {
  const counts = new Map();
  for (const item of items) counts.set(keyOf(item), (counts.get(keyOf(item)) ?? 0) + 1);
  return counts;
}

/** `items` 里比 `others` 多出来的控件: 按「文件 + 控件」计数相减. */
function extra(items, others) {
  const left = count(others, placeOf);
  return items.filter((item) => {
    const remaining = left.get(placeOf(item)) ?? 0;
    left.set(placeOf(item), remaining - 1);
    return remaining <= 0;
  });
}

function section(title, lines) {
  if (lines.length === 0) return [];
  return [
    "",
    `<details><summary>${title} ${lines.length} 个</summary>`,
    "",
    ...lines,
    "",
    "</details>",
  ];
}

function report(before, after) {
  const removed = extra(before, after);
  const moved = [];
  const added = extra(after, before).filter((item) => {
    const at = removed.findIndex((other) => nameOf(other) === nameOf(item));
    if (at === -1) return true;
    const [from] = removed.splice(at, 1);
    moved.push(`- ${nameOf(item)}: ${from.file} → ${item.file}`);
    return false;
  });
  return [
    "## 界面控件变化",
    "",
    `改动前 ${before.length} 个, 改动后 ${after.length} 个. 只出报告, 不影响检查结果.`,
    ...section(
      "减少",
      removed.map((item) => `- ${placeOf(item)}`),
    ),
    ...section(
      "新增",
      added.map((item) => `- ${placeOf(item)}`),
    ),
    ...section("搬动", moved),
  ].join("\n");
}

const [flag, ref] = process.argv.slice(2);
const current = inventory(WEB);
if (flag === "--base" && ref !== undefined) {
  const dir = checkout(ref);
  try {
    console.log(report(inventory(dir), current));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
} else if (flag === undefined) {
  for (const [file, total] of [...count(current, (item) => item.file)].toSorted())
    console.log(`${String(total).padStart(4)}  ${file}`);
  console.log(`共 ${current.length} 个`);
} else {
  throw new Error("用法: node scripts/ui-inventory.mjs [--base <提交>]");
}
