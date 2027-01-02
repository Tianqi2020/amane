// (fork) Q449 通用检查: 会删记录、改片库盘、改 115、写外部账号的操作, 每个提交处都要先经确认框.
// 新增这类按钮时把生成的接口名登记到 DANGEROUS; 不经确认又说得出理由的写进 EXEMPT.
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import ts from "typescript";
import { describe, expect, it } from "vitest";

/** 生成的接口名 (去掉 `Mutation` 后缀). */
const DANGEROUS = [
  // 115 账号
  "cloud115Apply",
  "cloud115Undo",
  "cloud115JobsUpload",
  "cloud115JobsUndiscard",
  "cloud115JobsCloud",
  "cloud115JobsCloudMove",
  "cloud115JobsAnotherPost",
  "cloud115JobsAccept",
  "cloud115JobsReplaceOldTask",
  "cloud115RepackStart",
  "cloud115RepackAbort",
  "cloud115RepackUndo",
  "transcodeUpload",
  // 挪文件、删文件、删记录
  "cloud115JobsRelocate",
  "transcodeReplace",
  "transcodeRestore",
  "transcodeDropOutput",
  "transcodeOriginalsMove",
  "deleteMedia",
  "deleteMetadata",
  "deleteLibrary",
  "deleteForumTracking",
  "deleteDiscardedDataOf",
  "purgeImageTrash",
  "purgeSources",
  "removeDuplicatePages",
  "removeDatabaseBackupSealed",
  "dismissDatabaseBackupNotice",
  "dismissMissingDatabaseBackups",
  "dismissManualOpsAlert",
  "uninstallPlugin",
  "lineageRescrape",
  // 外部账号
  "addDownloads",
  "cancelDownloads",
];

/** 不经 mutation、直接调的生成函数. */
const DIRECT = ["deleteMedia", "batchDeleteMedia", "purgeImageTrash"];

/** 名字里带这些的调用算确认框 (`confirm`、`askFirst`、`askUpload`、`useConfirmOriginals` 的结果等). */
const CONFIRMER = /^(confirm\w*|ask\w*)$/;

const SRC = resolve(__dirname, "../..");

function sources(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory())
      return entry.name === "client" || entry.name === "__tests__" ? [] : sources(path);
    return /\.tsx?$/.test(entry.name) ? [path] : [];
  });
}

function walk(node: ts.Node, visit: (node: ts.Node) => void): void {
  visit(node);
  node.forEachChild((child) => walk(child, visit));
}

const calleeName = (call: ts.CallExpression) =>
  ts.isPropertyAccessExpression(call.expression)
    ? call.expression.name.text
    : ts.isIdentifier(call.expression)
      ? call.expression.text
      : "";

const isConfirmCall = (node: ts.Node) =>
  ts.isCallExpression(node) && CONFIRMER.test(calleeName(node));

function contains(root: ts.Node, test: (node: ts.Node) => boolean): boolean {
  let found = false;
  walk(root, (node) => {
    found ||= test(node);
  });
  return found;
}

/** 这一层函数体里 (不算嵌套的函数) `pos` 之前等过确认框. */
function awaitsConfirmBefore(body: ts.Node, pos: number): boolean {
  let found = false;
  const visit = (node: ts.Node) => {
    if (ts.isFunctionLike(node)) return;
    found ||=
      ts.isAwaitExpression(node) && node.pos < pos && contains(node.expression, isConfirmCall);
    node.forEachChild(visit);
  };
  visit(body);
  return found;
}

/** `const go = () => …` 交给确认框的回调: 名字在确认框的参数里或它的 then 里用到. */
function handedToConfirm(name: string, file: ts.SourceFile): boolean {
  const uses = (node: ts.Node) => ts.isIdentifier(node) && node.text === name;
  return contains(file, (node) => {
    if (!ts.isCallExpression(node)) return false;
    if (isConfirmCall(node)) return node.arguments.some((arg) => contains(arg, uses));
    return (
      calleeName(node) === "then" &&
      contains(node.expression, isConfirmCall) &&
      node.arguments.some((arg) => contains(arg, uses))
    );
  });
}

function confirmed(call: ts.CallExpression, file: ts.SourceFile): boolean {
  for (let node: ts.Node = call.parent; node !== undefined; node = node.parent) {
    // confirm(…).then(() => 提交), askFirst(…, () => 提交)
    if (isConfirmCall(node)) return true;
    if (
      ts.isCallExpression(node) &&
      calleeName(node) === "then" &&
      contains(node.expression, isConfirmCall)
    )
      return true;
    // 弹窗的提交钮: 弹窗里写着范围和后果
    if (ts.isJsxAttribute(node) && node.name.getText(file) === "onSubmit") return true;
    // const ok = await confirm(…); … 提交 (两句要在同一层函数里)
    if (
      (ts.isArrowFunction(node) ||
        ts.isFunctionDeclaration(node) ||
        ts.isFunctionExpression(node)) &&
      node.body !== undefined &&
      awaitsConfirmBefore(node.body, call.pos)
    )
      return true;
    if (
      ts.isVariableDeclaration(node) &&
      ts.isIdentifier(node.name) &&
      node.initializer !== undefined &&
      ts.isArrowFunction(node.initializer) &&
      handedToConfirm(node.name.text, file)
    )
      return true;
  }
  return false;
}

interface Parsed {
  file: ts.SourceFile;
  /** 本文件里起了名字的 mutation: 声明处 → 接口名 (同一文件里可以有几个 `mutation`). */
  declared: Map<ts.Node, string>;
  /** 给别的文件用的: hook 返回对象里的键, 和直接返回一个 mutation 的 hook 名. */
  shared: Map<string, string>;
  hooks: Map<string, string>;
  imports: string[];
}

/** 按作用域找 `name` 的声明, 取它的接口名; 本文件没声明返回 null, 声明了但不是 mutation 返回 undefined. */
function lookup(name: ts.Identifier, declared: Map<ts.Node, string>): string | undefined | null {
  for (let scope: ts.Node = name.parent; scope !== undefined; scope = scope.parent) {
    if (!ts.isBlock(scope) && !ts.isSourceFile(scope)) continue;
    for (const statement of scope.statements) {
      if (!ts.isVariableStatement(statement)) continue;
      for (const item of statement.declarationList.declarations)
        if (ts.isIdentifier(item.name) && item.name.text === name.text) return declared.get(item);
    }
  }
  return null;
}

const localApi = (name: ts.Identifier, declared: Map<ts.Node, string>) =>
  lookup(name, declared) ?? undefined;

function resolveImport(from: string, spec: string): string | null {
  const base = spec.startsWith("@/")
    ? join(SRC, spec.slice(2))
    : spec.startsWith(".")
      ? join(dirname(from), spec)
      : null;
  if (base === null) return null;
  return [".ts", ".tsx"].map((ext) => base + ext).find((path) => existsSync(path)) ?? null;
}

function parse(path: string): Parsed {
  const file = ts.createSourceFile(
    path,
    readFileSync(path, "utf8"),
    ts.ScriptTarget.Latest,
    true,
    path.endsWith("x") ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
  );
  const declared = new Map<ts.Node, string>();
  const shared = new Map<string, string>();
  const hooks = new Map<string, string>();
  const imports: string[] = [];
  walk(file, (node) => {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
      const target = resolveImport(path, node.moduleSpecifier.text);
      if (target !== null) imports.push(target);
    }
    if (!ts.isCallExpression(node) || !calleeName(node).endsWith("Mutation")) return;
    const api = calleeName(node).replace(/Mutation$/, "");
    if (api === "use" || api === "useApp") return;
    for (let up: ts.Node = node.parent; up !== undefined; up = up.parent) {
      if (
        (ts.isPropertyAssignment(up) || ts.isVariableDeclaration(up)) &&
        ts.isIdentifier(up.name) &&
        up.name.text !== "mutationOptions"
      ) {
        declared.set(up, api);
        if (ts.isPropertyAssignment(up)) shared.set(up.name.text, api);
        return;
      }
      if (ts.isReturnStatement(up)) {
        let owner: ts.Node | undefined = up.parent;
        while (owner !== undefined && !ts.isFunctionDeclaration(owner)) owner = owner.parent;
        if (owner?.name !== undefined && !ts.isObjectLiteralExpression(up.expression!))
          hooks.set(owner.name.text, api);
      }
    }
  });
  // hook 里 `const apply = …; return { apply }`
  walk(file, (node) => {
    if (!ts.isShorthandPropertyAssignment(node)) return;
    const api = localApi(node.name, declared);
    if (api !== undefined) shared.set(node.name.text, api);
  });
  return { file, declared, shared, hooks, imports };
}

const parsed = new Map(sources(SRC).map((path) => [path, parse(path)]));

const sites = [...parsed].flatMap(([path, { file, declared, imports }]) => {
  const imported = imports.flatMap((target) => parsed.get(target) ?? []);
  const visible = new Map(imported.flatMap((other) => [...other.shared]));
  const hooks = new Map(imported.flatMap((other) => [...other.hooks]));
  const fromHooks = new Map<ts.Node, string>(declared);
  walk(file, (node) => {
    if (
      ts.isVariableDeclaration(node) &&
      node.initializer !== undefined &&
      ts.isCallExpression(node.initializer)
    ) {
      const api = hooks.get(calleeName(node.initializer));
      if (api !== undefined) fromHooks.set(node, api);
    }
  });
  const found: { key: string; api: string; line: number; ok: boolean }[] = [];
  walk(file, (node) => {
    if (!ts.isCallExpression(node)) return;
    let api: string | undefined;
    if (ts.isIdentifier(node.expression) && DIRECT.includes(node.expression.text))
      api = node.expression.text;
    else if (
      ts.isPropertyAccessExpression(node.expression) &&
      /^mutate(Async)?$/.test(node.expression.name.text)
    ) {
      const target = node.expression.expression;
      if (ts.isPropertyAccessExpression(target)) api = visible.get(target.name.text);
      else if (ts.isIdentifier(target)) {
        const local = lookup(target, fromHooks);
        api = local === null ? visible.get(target.text) : local;
      }
    }
    if (api === undefined || !(DANGEROUS.includes(api) || DIRECT.includes(api))) return;
    const where = relative(SRC, path).replaceAll("\\", "/");
    const line = file.getLineAndCharacterOfPosition(node.getStart(file)).line + 1;
    found.push({ key: `${where}#${api}`, api, line, ok: confirmed(node, file) });
  });
  return found;
});

/** 不经确认框的提交处: `文件#接口名` → 理由. */
const EXEMPT: Record<string, string> = {
  "components/data-usage/page-dedupe-section.tsx#removeDuplicatePages":
    "预演列出要删的条数与恢复办法后, 点的就是确认钮; 请求带预演的条数与摘要",
  "components/data-usage/sources-purge-modal.tsx#purgeSources":
    "一处是只读预演 (dry_run), 一处是弹窗里看过预演后的确认钮",
  "components/library/trash-empty-card.tsx#purgeImageTrash":
    "封装函数 purgeBatches 里的调用; 它的提交在确认框之后 (见 trash-empty-card.test.tsx)",
  "components/cloud115/cloud-folder-modal.tsx#cloud115JobsCloudMove":
    "换文件夹弹窗提交后接着做: 弹窗里有写明部数、大小和原位置的勾选框",
  "components/cloud115/fetch-folder-modal.tsx#cloud115JobsRelocate":
    "换文件夹弹窗提交后接着做: 弹窗里有写明部数和大小的勾选框",
};

describe("危险操作先确认", () => {
  it("每个登记的接口都找得到提交处 (改名或搬走时这里跟着改)", () => {
    const seen = new Set(sites.map((site) => site.api));
    expect(
      [...DANGEROUS.filter((api) => !DIRECT.includes(api)), ...DIRECT].filter(
        (api) => !seen.has(api),
      ),
    ).toEqual([]);
  });

  it("每个提交处都经确认框", () => {
    const bare = sites
      .filter((site) => !site.ok && !(site.key in EXEMPT))
      .map((site) => `${site.key}:${site.line}`);
    expect(bare).toEqual([]);
  });

  it("免确认清单里没有多余的", () => {
    const bare = new Set(sites.filter((site) => !site.ok).map((site) => site.key));
    expect(Object.keys(EXEMPT).filter((key) => !bare.has(key))).toEqual([]);
  });
});
