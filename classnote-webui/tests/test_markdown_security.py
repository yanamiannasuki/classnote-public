# -*- coding: utf-8 -*-
"""把 Node 的 Markdown 安全测试接入 pytest。

为什么要有这层
--------------
清洗逻辑用 JavaScript 写在 `index.html` 里，`node --check` 只能证明语法有效，
**不能证明清洗有效**。真正的行为测试在 `markdown-security.test.mjs`
（从 index.html 里提取生产函数后跑攻击样例）。

本文件只负责：找到 node → 跑那个测试文件 → 把结果翻译成 pytest 的通过/失败。

约定
----
* 用 `shutil.which("node")` 找 node，找不到就 **skip**（不是 fail）——
  不让"没装 node"变成公开仓库里的红灯；
* 也支持环境变量 `CLASSNOTE_NODE` 指定解释器路径（CI 里可能不在 PATH）；
* 子进程输出重定向到临时文件，不使用管道。
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
JS_TEST = HERE / "markdown-security.test.mjs"
INDEX_HTML = HERE.parent / "index.html"


def find_node():
    """按优先级找一个 node 解释器。"""
    env_path = os.environ.get("CLASSNOTE_NODE")
    if env_path and Path(env_path).is_file():
        return env_path
    return shutil.which("node")


def test_index_html_has_extraction_markers():
    """index.html 必须保留 TESTABLE_PURE_* 标记，否则 JS 测试无从提取。"""
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert "// ==== TESTABLE_PURE_START ====" in html
    assert "// ==== TESTABLE_PURE_END ====" in html
    assert html.index("TESTABLE_PURE_START") < html.index("TESTABLE_PURE_END")


def test_markdown_security_behaviour(tmp_path):
    """跑真实的 Markdown 清洗行为测试（攻击样例见 .mjs 文件）。"""
    node = find_node()
    if not node:
        pytest.skip("没有可用的 node，跳过前端行为测试"
                    "（安装 Node.js 或设置 CLASSNOTE_NODE 后即可运行）")

    assert JS_TEST.is_file(), "缺少 JS 测试文件：%s" % JS_TEST

    log = tmp_path / "node-test.log"
    with open(log, "w", encoding="utf-8") as fh:
        proc = subprocess.run(
            [node, "--test", str(JS_TEST)],
            stdout=fh, stderr=subprocess.STDOUT,
            timeout=180, cwd=str(HERE.parent),
        )

    out = log.read_text(encoding="utf-8", errors="replace")
    tail = "\n".join(out.strip().splitlines()[-30:])

    assert proc.returncode == 0, "Markdown 安全测试失败：\n" + tail
    # 确认真的跑了用例，而不是文件为空导致的"零测试通过"
    assert "pass " in out or "# pass" in out, "没看到通过的用例：\n" + tail
    assert "fail 0" in out or "failed 0" in out, "有失败的用例：\n" + tail
