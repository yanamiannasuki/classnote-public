/**
 * Markdown 清洗的**真实行为测试**。
 *
 * 为什么不满足于 `node --check`
 * -----------------------------
 * `node --check` 只能证明"语法没写错"，完全不能证明清洗有效 ——
 * 一个把 javascript: 直接放进 href 的实现也能通过语法检查。
 * 所以这里从 index.html 里**原样提取生产函数**（靠 TESTABLE_PURE_* 标记），
 * 用真实输入跑真实实现，断言输出里没有可执行的东西。
 *
 * 运行：
 *     node --test classnote-webui/tests/markdown-security.test.mjs
 *
 * 角色说明
 * --------
 * 笔记正文来自 LLM 输出，属于**不可信输入**；这里把攻击样例都当成真实输入来测。
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

// ---------------------------------------------------------------------------
// 从 index.html 提取纯函数
// ---------------------------------------------------------------------------

const HERE = path.dirname(fileURLToPath(import.meta.url));
const INDEX_HTML = path.join(HERE, '..', 'index.html');

const START = '// ==== TESTABLE_PURE_START ====';
const END = '// ==== TESTABLE_PURE_END ====';

function loadPureFunctions() {
  const html = fs.readFileSync(INDEX_HTML, 'utf8');
  const startAt = html.indexOf(START);
  const endAt = html.indexOf(END);
  assert.ok(startAt >= 0, `index.html 里找不到起始标记 ${START}`);
  assert.ok(endAt > startAt, `index.html 里找不到结束标记 ${END}`);

  const source = html.slice(startAt + START.length, endAt);
  // 只用标记之间的内容构造函数，不会碰到启动代码和 DOM 操作
  const factory = new Function(
    `${source}\nreturn { esc, escAttr, safeHref, inline };`
  );
  return factory();
}

const { esc, escAttr, safeHref, inline } = loadPureFunctions();

// 便于测试数据里构造地址，避免源码中出现完整邮箱字面量
const AT = String.fromCharCode(64);

// ---------------------------------------------------------------------------
// 危险协议：绝不能生成可点击链接
// ---------------------------------------------------------------------------

const DANGEROUS = [
  ['javascript:', 'javascript:alert(1)', '经典脚本协议'],
  ['大小写混淆', 'JaVaScRiPt:alert(1)', '协议名大小写不该绕过'],
  ['data:', 'data:text/html,hello', 'data URL 可承载 HTML'],
  ['vbscript:', 'vbscript:msgbox(1)', '老 IE 脚本协议'],
  ['file:', 'file:///C:/example', '本地文件协议'],
  ['前导空白', '  javascript:alert(1)', 'trim 后仍是危险协议'],
  ['前导制表符', '\tjavascript:alert(1)', '控制字符也要处理'],
];

for (const [name, url, why] of DANGEROUS) {
  test(`危险协议被拒绝：${name}（${why}）`, () => {
    const out = inline(`[click](${url})`);

    assert.ok(!/<a\b[^>]*>/.test(out), `不该生成链接：${out}`);
    assert.ok(!/href\s*=/i.test(out), `不该出现 href：${out}`);
    assert.ok(out.includes('click'), '链接文字应当保留下来');
  });
}

// 上面的样例大多含括号/空格，本来就不会被当成链接；补一个"能被解析成链接"的，
// 确认 safeHref 的协议拒绝真的在 inline 流程里生效（而不是靠正则没匹配上）。
for (const url of ['javascript:alert', 'data:text/html', 'vbscript:msgbox',
                   'file:///C:/x']) {
  test(`能被解析成链接的危险协议仍被拒绝：${url}`, () => {
    const out = inline(`[click](${url})`);

    assert.ok(!/<a\b[^>]*>/.test(out), `不该生成链接：${out}`);
    assert.ok(out.includes('click'), '应当只保留链接文字');
    assert.ok(!out.includes(url), `危险地址不该原样出现：${out}`);
  });
}

// 单独验证 safeHref：这些输入 inline 的正则可能拦不到，函数本身也必须挡住
test('safeHref 直接调用也拒绝危险协议', () => {
  for (const [, url] of DANGEROUS) {
    assert.equal(safeHref(url), null, `safeHref 没挡住 ${JSON.stringify(url)}`);
  }
});

test('safeHref 拒绝含控制字符的地址（防 java\\tscript: 规范化绕过）', () => {
  const controlCases = [
    'java\tscript:alert(1)',
    'java\nscript:alert(1)',
    'java\rscript:alert(1)',
    'java\u0000script:alert(1)',
    'java\u000Bscript:alert(1)',
  ];
  for (const url of controlCases) {
    assert.equal(safeHref(url), null,
      `控制字符地址没被拒绝：${JSON.stringify(url)}`);
  }
});

// ---------------------------------------------------------------------------
// 属性注入：不能逃出 href
//
// 说明：链接正则要求 URL 里没有空白，所以带空格的 payload 根本不会形成链接
// （会整段被转义成文字，同样安全）。真正要防的是**不含空白**的构造，
// 它会被当 URL 收进 href —— 这里断言最终标签**形状完全符合预期**。
// ---------------------------------------------------------------------------

/** 断言 out 里恰好有一个 <a>，且属性只有 href/target/rel 三个。 */
function assertSingleCleanAnchor(out, { expectHrefIncludes } = {}) {
  const anchors = out.match(/<a\b[^>]*>/g) || [];
  assert.equal(anchors.length, 1, `应该恰好一个 <a>：${out}`);

  const tag = anchors[0];
  const shape = /^<a href="([^"]*)" target="_blank" rel="noopener noreferrer">$/;
  const m = shape.exec(tag);
  assert.ok(m, `标签形状不对（可能被注入了额外属性）：${tag}`);

  const href = m[1];
  assert.ok(!href.includes('"'), `href 里不该出现裸双引号：${href}`);
  assert.ok(!href.includes('<'), `href 里不该出现裸尖括号：${href}`);
  if (expectHrefIncludes) {
    assert.ok(href.includes(expectHrefIncludes),
      `href 内容不符：${href}`);
  }

  // 整段输出里不能出现真实标签边界 —— 说明没有逃出属性
  assert.ok(!out.includes('<img'), `注入了 img 标签：${out}`);
  assert.ok(!out.includes('<svg'), `注入了 svg 标签：${out}`);
  assert.ok(!out.includes('<script'), `注入了 script 标签：${out}`);
}

test('不含空白的引号+标签构造：无法逃出 href', () => {
  // 没有空格和右括号，所以会被当成 URL 整体收进 href
  const evil = 'https://example.com/"><img/src=x/onerror=alert>';
  const out = inline(`[click](${evil})`);

  assertSingleCleanAnchor(out);
  assert.ok(out.includes('&quot;'), `引号应被编码成 &quot;：${out}`);
  assert.ok(out.includes('&lt;'), `尖括号应被编码：${out}`);
});

test('单引号构造：无法注入事件属性', () => {
  const evil = "https://example.com/'/onmouseover='alert";
  const out = inline(`[click](${evil})`);

  assertSingleCleanAnchor(out);
  assert.ok(out.includes('&#39;'), `单引号应被编码成 &#39;：${out}`);
});

test('带空格的构造根本不会当成链接（整段转义）', () => {
  const out = inline('[click](https://example.com/" onmouseover="alert(1))');

  assert.ok(!/<a\b[^>]*>/.test(out), `不该生成 <a>：${out}`);
  assert.ok(out.includes('&lt;') || !out.includes('<'), '尖括号被转义了才算安全');
  assert.ok(!/<img|<script/i.test(out), `注入了标签：${out}`);
});

test('标签结构没有被打断（生成的 a 标签数量正确）', () => {
  const evil = 'https://example.com/"><script>';
  const out = inline(`[click](${evil})`);

  assertSingleCleanAnchor(out);
  assert.ok(!out.includes('<script'), `注入了 script：${out}`);
});

test('escAttr 覆盖 & < > " 四个字符', () => {
  const out = escAttr('&<>"');
  assert.equal(out, '&amp;&lt;&gt;&quot;');
});

// ---------------------------------------------------------------------------
// 普通链接：必须保持可用
// ---------------------------------------------------------------------------

test('https 链接正常生成', () => {
  const out = inline('[site](https://example.com/path?q=1&b=2)');

  assert.ok(out.includes('<a '), `没生成链接：${out}`);
  assert.ok(out.includes('href="https://example.com/path?q=1&amp;b=2"'),
    `查询参数被破坏（& 应编码成 &amp;）：${out}`);
  assert.ok(out.includes('target="_blank"'), '缺少 target=_blank');
  assert.ok(out.includes('rel="noopener noreferrer"'), '缺少 rel 保护');
});

test('mailto 链接正常生成', () => {
  const url = 'mailto:' + 'user' + AT + 'example.com';
  const out = inline(`[mail](${url})`);

  assert.ok(out.includes('<a '), `没生成链接：${out}`);
  assert.ok(out.includes('href="mailto:'), `href 不对：${out}`);
});

test('相对链接与锚点保持可用', () => {
  for (const url of ['notes/下一讲.md', './a.md', '#锚点']) {
    const out = inline(`[x](${url})`);
    assert.ok(out.includes('<a '), `相对链接被误杀：${url} → ${out}`);
  }
});

// ---------------------------------------------------------------------------
// 文本与标签转义
// ---------------------------------------------------------------------------

test('HTML 标签作为文本被转义，不会注入', () => {
  const out = inline('这是 <img src=x onerror=alert(1)> 和 <script>alert(1)</script>');

  assert.ok(!out.includes('<img'), `注入了 img：${out}`);
  assert.ok(!out.includes('<script'), `注入了 script：${out}`);
  assert.ok(out.includes('&lt;img'), '应当转义成实体');
});

test('链接文字里的 HTML 也被转义', () => {
  const out = inline('[<img src=x onerror=alert(1)>](https://example.com)');

  assert.ok(!out.includes('<img'), `标签文字里的 img 被注入：${out}`);
  assert.ok(out.includes('&lt;img'), '链接文字应当被转义');
});

test('code 与强调语法仍工作', () => {
  assert.ok(inline('`a<b`').includes('<code>a&lt;b</code>'));
  assert.ok(inline('**粗**').includes('<strong>粗</strong>'));
});

// ---------------------------------------------------------------------------
// 反证：旧实现必须被这些断言抓出来
// ---------------------------------------------------------------------------

test('反证：旧实现的拼接方式会产出可点击的 javascript 链接', () => {
  // 复刻修复前的写法：先 esc 再直接拼 href、且 esc 不转义引号
  function oldInline(s) {
    const escOld = (x) => x.replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
    let t = escOld(s);
    t = t.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener">$1</a>');
    return t;
  }

  const bad = oldInline('[click](javascript:alert(1))');
  assert.ok(bad.includes('<a href="javascript:'), '反证不成立：旧实现居然安全');

  // 而现在的实现必须不产生链接
  const good = inline('[click](javascript:alert(1))');
  assert.ok(!good.includes('<a '), '新实现仍然生成了链接');
});
