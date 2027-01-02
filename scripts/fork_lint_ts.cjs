// (fork) fork_lint.py 的前端解析部分: 用 web/ 里装好的 typescript 读语法树.
// 标准输入: {"typescript": 目录, "files": [{"path", "text", "lines": [要定位的行号]}]}
// 标准输出: 每个文件 {"trivia": 只有注释 / 空行 / import 的行, "asLines": as 断言的起止行,
//           "anchors": {行号: {"line": 能插注释的行, "jsx": 是否要写成 {/* */}, "headers": 外层函数首行}},
//           "tokens": 去掉注释后的记号串 (补标记前后比对用)}
"use strict";

let input = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  input += chunk;
});
process.stdin.on("end", () => {
  const request = JSON.parse(input);
  const ts = require(request.typescript);
  process.stdout.write(JSON.stringify(request.files.map((file) => analyze(ts, file))));
});

function analyze(ts, { path, text, lines }) {
  const kind = path.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
  const source = ts.createSourceFile(path, text, ts.ScriptTarget.Latest, true, kind);
  const lineOf = (pos) => source.getLineAndCharacterOfPosition(pos).line + 1;
  const code = new Set();
  const tokens = [];
  const asLines = [];

  const isCommentOnly = (node) => ts.isJsxExpression(node) && !node.expression;
  const isImport = (node) =>
    ts.isImportDeclaration(node) || (ts.isExportDeclaration(node) && node.moduleSpecifier !== undefined);

  const visit = (node, inImport) => {
    if (node.kind >= ts.SyntaxKind.FirstJSDocNode && node.kind <= ts.SyntaxKind.LastJSDocNode) return;
    if (isCommentOnly(node)) return;
    if (ts.isJsxText(node) && node.containsOnlyTriviaWhiteSpaces) return;
    const importing = inImport || isImport(node);
    if (ts.isAsExpression(node) && node.type.getText(source) !== "const") {
      asLines.push([lineOf(node.type.pos), lineOf(node.getStart(source)), lineOf(node.end)]);
    }
    const children = node.getChildren(source);
    if (children.length === 0) {
      const start = node.getStart(source);
      if (node.end <= start) return;
      tokens.push(node.getText(source));
      if (!importing) {
        for (let line = lineOf(start); line <= lineOf(node.end - 1); line += 1) code.add(line);
      }
      return;
    }
    for (const child of children) visit(child, importing);
  };
  visit(source, false);

  const total = source.getLineStarts().length;
  const trivia = [];
  for (let line = 1; line <= total; line += 1) if (!code.has(line)) trivia.push(line);

  const anchors = {};
  for (const line of lines) anchors[line] = anchor(ts, source, text, line, lineOf);
  return { trivia, asLines, anchors, tokens: tokens.join("\u0001") };
}

// 找一个能插注释的行: 落在多行字符串 / JSX 文字里就往上挪到它开始的地方.
function anchor(ts, source, text, line, lineOf) {
  const starts = source.getLineStarts();
  let current = line;
  for (;;) {
    let pos = starts[current - 1];
    while (pos < text.length && (text[pos] === " " || text[pos] === "\t")) pos += 1;
    const chain = [];
    const descend = (node) => {
      for (const child of node.getChildren(source)) {
        if (child.kind >= ts.SyntaxKind.FirstJSDocNode && child.kind <= ts.SyntaxKind.LastJSDocNode) continue;
        const start = child.kind === ts.SyntaxKind.JsxText ? child.pos : child.getStart(source);
        if (start < pos && pos < child.end) {
          chain.push(child);
          descend(child);
          return;
        }
      }
    };
    descend(source);
    const inner = chain[chain.length - 1];
    if (inner && inner.getChildren(source).length === 0) {
      // 落在一个记号中间 (模板字符串、JSX 文字)
      let holder = inner;
      if (ts.isJsxText(inner)) holder = inner.parent;
      else if (ts.isTemplateSpan(inner.parent)) holder = inner.parent.parent;
      const moved = lineOf(holder.getStart(source));
      if (moved < current) {
        current = moved;
        continue;
      }
    }
    let node = inner;
    while (node && node.kind === ts.SyntaxKind.SyntaxList) node = node.parent;
    const jsx = Boolean(node) && (ts.isJsxElement(node) || ts.isJsxFragment(node));
    const headers = chain
      .filter((item) => ts.isFunctionLike(item) || ts.isClassDeclaration(item) || ts.isVariableStatement(item))
      .map((item) => lineOf(item.getStart(source)));
    return { line: current, jsx, headers };
  }
}
