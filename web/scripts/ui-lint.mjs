#!/usr/bin/env node
// 界面规范检查 (fork). 规则与理由见 docs/dev/ui-guidelines.md.
//
// 只挡「新增」: 现有违例记在 scripts/ui-lint-baseline.json (按规则、按文件计数),
// 某文件某规则的计数超过基线才报错; 计数下降时提示收紧基线.
//
//   node scripts/ui-lint.mjs            检查 (接在 pnpm check 里)
//   node scripts/ui-lint.mjs --update   把基线改成当前计数 (只在确实修掉或经审核接受时用)
//   node scripts/ui-lint.mjs --list     列出全部当前违例的位置 (改存量时用)
import { readFileSync, readdirSync, statSync, writeFileSync } from "node:fs";
import { join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";

const WEB = fileURLToPath(new URL("..", import.meta.url));
const SRC = join(WEB, "src");
const BASELINE = join(WEB, "scripts", "ui-lint-baseline.json");

// 开标签: 从 `<Name` 到第一个不在 {...} / 引号内的 `>`; 足够应付本仓库的 JSX 写法.
function openTags(text, name) {
  const out = [];
  const re = new RegExp(`<${name}(?![\\w.])`, "g");
  let m;
  while ((m = re.exec(text))) {
    let depth = 0;
    let quote = null;
    let i = m.index + m[0].length;
    for (; i < text.length; i++) {
      const c = text[i];
      if (quote) {
        if (c === quote) quote = null;
        continue;
      }
      if (c === '"' || c === "'" || c === "`") quote = c;
      else if (c === "{") depth++;
      else if (c === "}") depth--;
      else if (c === ">" && depth === 0) break;
    }
    out.push({ index: m.index, tag: text.slice(m.index, i + 1) });
  }
  return out;
}

const OFF_PALETTE = "green|orange|lime|cyan|indigo|pink";

// 写死的英文: 读屏与提示类属性、输入占位、标签之间的正文. 只认「像句子或单词」的值,
// 代号、网址、示例值 (含数字、斜杠、下划线等) 不算.
const WORDS = String.raw`\(?[A-Za-z][A-Za-z ,.'()-]*`;
const UNTRANSLATED = [
  // label="Add entry" / aria-label={`Remove item ${n}`}
  new RegExp(
    String.raw`\s(?:label|aria-label|title|alt)=(?:"${WORDS}"|\{\`[A-Z][a-z]+ [^\`]*\`\})`,
    "g",
  ),
  // placeholder="(not set)" / placeholder={x ? "One value per line" : undefined}; 单个小写词多半是示例值
  /\splaceholder=(?:"|\{[^}\n]*?")\(?(?:[A-Z][a-z]+|[a-z]+ [a-z]+)[A-Za-z ,.'()-]*"/g,
  // <Button>\n Clear\n </Button>; `Item {index + 1}`
  /(?<=(?<![=\s])\s*>\s*)[A-Z][a-z]+(?: [a-z]+)*(?= *(?:\{[^{}\n]*\})?\s*<\/)/g,
];

// 品牌名与三围字母两种语言写法一样.
const BRAND = /^(?:Amane|TMDB|Surfshark)$|="(?:TMDB|B|W|H)"$/;

function untranslated(text) {
  return UNTRANSLATED.flatMap((re) =>
    [...text.matchAll(re)].filter((m) => !BRAND.test(m[0])).map((m) => m.index),
  );
}

/** @type {{id: string, desc: string, files: RegExp, skip?: RegExp, find: (text: string) => number[]}[]} */
const RULES = [
  {
    id: "bare-action-icon",
    desc: "纯图标按钮用 HintedActionIcon (带 Tooltip 说明), 不用裸 ActionIcon",
    files: /\.tsx$/,
    skip: /components[\\/]common[\\/]hinted-action-icon\.tsx$/,
    find: (t) => openTags(t, "ActionIcon").map((x) => x.index),
  },
  {
    id: "badge-circle",
    desc: "计数用 CountBadge, 不用 Badge circle (两位数以上被截断)",
    files: /\.tsx$/,
    find: (t) =>
      openTags(t, "Badge")
        .filter((x) => /\scircle(?=[\s/>=])/.test(x.tag))
        .map((x) => x.index),
  },
  {
    id: "badge-tt",
    desc: "主题已关闭 Badge 大写, 不要再传 tt",
    files: /\.tsx$/,
    find: (t) =>
      openTags(t, "Badge")
        .filter((x) => /\stt=/.test(x.tag))
        .map((x) => x.index),
  },
  {
    id: "raw-segmented",
    desc: "单选枚举用 EnumToggle, 三态用 TriStateSegment, 不用裸 SegmentedControl",
    files: /\.tsx$/,
    skip: /components[\\/]common[\\/](enum-toggle|tri-state-segment)\.tsx$/,
    find: (t) => openTags(t, "SegmentedControl").map((x) => x.index),
  },
  {
    id: "raw-pagination",
    desc: "分页用 ListPagination / ListToolbar, 不用裸 Pagination",
    files: /\.tsx$/,
    skip: /components[\\/]common[\\/](list-pagination|list-toolbar)\.tsx$/,
    find: (t) => openTags(t, "Pagination").map((x) => x.index),
  },
  {
    id: "raw-chip",
    desc: "多选枚举用 EnumToggle multiple, 不用 Chip",
    files: /\.tsx$/,
    find: (t) => openTags(t, "Chip").map((x) => x.index),
  },
  {
    id: "raw-modal",
    desc: "表单弹窗用 FormModal, 确认框用 lib/confirm; 其余 Modal (查看器、裁切等) 经审核记入基线",
    files: /\.tsx$/,
    skip: /components[\\/]common[\\/]form-modal\.tsx$/,
    find: (t) => openTags(t, "Modal").map((x) => x.index),
  },
  {
    id: "html-title",
    desc: "悬浮说明用 Mantine Tooltip / HintedActionIcon, 不用 HTML title",
    files: /\.tsx$/,
    find: (t) =>
      ["ActionIcon", "Button", "UnstyledButton", "button", "a", "Badge"].flatMap((n) =>
        openTags(t, n)
          .filter((x) => /\stitle=/.test(x.tag))
          .map((x) => x.index),
      ),
  },
  {
    id: "off-palette-color",
    desc: `状态色只用 teal/blue/yellow/red/gray (orange 只给测试模式, grape/violet 只作实体识别色), 不用 ${OFF_PALETTE.split("|").join("/")}`,
    files: /\.tsx?$/,
    skip: /lib[\\/]ui-colors\.ts$/,
    find: (t) => {
      const re = new RegExp(`\\bcolor(?:=\\{?|:\\s*)["'](?:${OFF_PALETTE})["']`, "g");
      return [...t.matchAll(re)].map((m) => m.index);
    },
  },
  {
    id: "page-maw",
    desc: "页面全宽左对齐, 路由根不限宽 (阅读型正文在内部容器限宽)",
    files: /routes[\\/][^\\/]+\.tsx$/,
    find: (t) =>
      ["Stack", "Container", "Box"].flatMap((n) =>
        openTags(t, n)
          .filter((x) => /\smaw=\{(9|1[0-9])\d\d\}/.test(x.tag) || n === "Container")
          .map((x) => x.index),
      ),
  },
  {
    id: "nested-page-header",
    desc: "带分页的页面: 页头 (PageHeader) 由路由页统一渲染, components/** 里的分页内容组件不得自己渲染; 分页自己的计数与操作放进 TabToolbar",
    files: /components[\\/].*\.tsx$/,
    skip: /components[\\/]common[\\/]page-header\.tsx$/,
    find: (t) => openTags(t, "PageHeader").map((x) => x.index),
  },
  {
    id: "host-outside-router",
    desc: "提示与确认框的容器只从 components/app-hosts.tsx 挂 (在路由里面), 否则里面的链接让整个界面白屏",
    files: /\.tsx$/,
    skip: /(components[\\/]app-hosts\.tsx|lib[\\/]confirm\.tsx|__tests__[\\/].*)$/,
    find: (t) =>
      ["Notifications", "ConfirmHost", "ModalsProvider"].flatMap((n) =>
        openTags(t, n).map((x) => x.index),
      ),
  },
  {
    id: "untranslated-text",
    desc: "界面文字与读屏标签走翻译 (t()), 不写死英文",
    files: /\.tsx$/,
    skip: /__tests__[\\/]/,
    find: (t) => untranslated(t),
  },
  {
    id: "zh-fullwidth-comma",
    desc: "zh-CN 文案标点跟上游: 逗号用半角「, 」",
    files: /i18n[\\/]locales[\\/]zh-CN[\\/][^\\/]+\.json$/,
    find: (t) => [...t.matchAll(/，/g)].map((m) => m.index),
  },
];

function walk(dir, acc = []) {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) {
      if (name === "client" || name === "node_modules") continue;
      walk(p, acc);
    } else if (/\.(tsx?|json)$/.test(name) && !name.endsWith(".gen.ts")) {
      acc.push(p);
    }
  }
  return acc;
}

function lineOf(text, index) {
  let n = 1;
  for (let i = 0; i < index; i++) if (text.charCodeAt(i) === 10) n++;
  return n;
}

const args = new Set(process.argv.slice(2));
/** @type {Record<string, Record<string, number>>} */
const current = {};
/** @type {Record<string, Record<string, number[]>>} */
const where = {};
for (const file of walk(SRC)) {
  const rel = relative(WEB, file).split(sep).join("/");
  const text = readFileSync(file, "utf8");
  for (const rule of RULES) {
    if (!rule.files.test(file) || rule.skip?.test(file)) continue;
    const hits = rule.find(text);
    if (!hits.length) continue;
    (current[rule.id] ??= {})[rel] = hits.length;
    (where[rule.id] ??= {})[rel] = hits.map((i) => lineOf(text, i)).toSorted((a, b) => a - b);
  }
}

if (args.has("--update")) {
  const sorted = Object.fromEntries(
    RULES.map((r) => [
      r.id,
      Object.fromEntries(
        Object.entries(current[r.id] ?? {}).toSorted(([a], [b]) => a.localeCompare(b)),
      ),
    ]),
  );
  writeFileSync(BASELINE, JSON.stringify(sorted, null, 2) + "\n");
  console.log(`ui-lint: 基线已更新 (${BASELINE})`);
  process.exit(0);
}

if (args.has("--list")) {
  for (const rule of RULES) {
    const files = where[rule.id] ?? {};
    const total = Object.values(current[rule.id] ?? {}).reduce((a, b) => a + b, 0);
    console.log(`\n# ${rule.id} (${total}) — ${rule.desc}`);
    for (const [f, lines] of Object.entries(files)) console.log(`  ${f}:${lines.join(",")}`);
  }
  process.exit(0);
}

/** @type {Record<string, Record<string, number>>} */
const baseline = JSON.parse(readFileSync(BASELINE, "utf8"));
const errors = [];
let shrinkable = 0;
for (const rule of RULES) {
  const cur = current[rule.id] ?? {};
  const base = baseline[rule.id] ?? {};
  for (const [f, n] of Object.entries(cur)) {
    const allowed = base[f] ?? 0;
    if (n > allowed) {
      errors.push(
        `${f}:${where[rule.id][f].join(",")}  [${rule.id}] ${n} 处 (基线 ${allowed}) — ${rule.desc}`,
      );
    }
  }
  for (const [f, n] of Object.entries(base)) if ((cur[f] ?? 0) < n) shrinkable++;
}
if (errors.length) {
  console.error("ui-lint: 有新增的界面规范违例 (docs/dev/ui-guidelines.md):\n" + errors.join("\n"));
  console.error(
    "确属规范允许的例外: 经审核后跑 `node scripts/ui-lint.mjs --update` 并在 PR 里写明理由.",
  );
  process.exit(1);
}
if (shrinkable) {
  console.log(`ui-lint: 通过; 有 ${shrinkable} 项比基线少, 可跑 --update 收紧基线.`);
}
