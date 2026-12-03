# -*- coding: utf-8 -*-
"""
★ 长期防线：被跟踪的文件里不得出现敏感信息。

为什么要有这个测试
------------------------------------------------------------------
P1 阶段用 `.gitignore` 堵住了「哪些文件进版本库」，但漏掉了
**「文件内容里的字符串」** —— 源码注释、测试数据、文档举例里散落着
本机路径、真实的学校名/课程名，`git ls-files` 每一份都会在开源时被
原样带走。

人工扫一遍能发现，但下次有人手滑再写进去就没人拦了。
所以把扫描**固化成测试**：命中即失败。

★ 两类规则，分开存放（这一点很关键）
------------------------------------------------------------------
本文件会进入公开仓库，所以**它自己不能包含任何个人敏感词** ——
否则就等于把要防的东西公开了（这正是第一版的错误）。

  · `GENERIC`：通用规则，任何项目都适用，写在本文件里，随仓库公开。
    例如"Windows 用户目录绝对路径""疑似 API Key""疑似手机号/邮箱"。

  · 个人禁词：放在 `tests/forbidden.local.txt`（已被 .gitignore 排除）。
    内容是**你自己**的学校名、课程名、用户名等。
    公开仓库 / CI 里没有这个文件 —— 那时只跑通用规则，属于正常状态。

如何维护
--------
- 新增**通用**规则 → 改本文件的 `GENERIC`
- 新增**个人**禁词 → 只改 `tests/forbidden.local.txt`，**永远不要**改本文件
  （格式见 `forbidden.local.txt.example`）
"""
import re
import subprocess

import pytest

# 本文件自身会被扫描吗？不会（见下面的 SELF 排除）。
# 原因：GENERIC 里的路径类正则可能匹配到本文件里的示例文本，造成自匹配误报。
SELF = "tests/test_no_personal_info.py"

# 允许出现的例外行（误报白名单）
ALLOW_LINE_PATTERNS = [
    re.compile(r"tests/test_no_personal_info\.py"),
    # .env.example 里的占位符（含中文，不会匹配真实的 sk- key）
    re.compile(r"DEEPSEEK_API_KEY\s*=\s*sk-\S*填入"),
]

# ---------------------------------------------------------------------
# 通用规则：任何项目都适用，可以随仓库公开
# ---------------------------------------------------------------------
GENERIC = [
    (r"[A-Za-z]:\\Users\\[^\\\s\"']+", "Windows 用户目录绝对路径"),
    (r"sk-[A-Za-z0-9_\-]{20,}", "疑似真实 API Key"),
    (r"(?<!\d)1[3-9]\d{9}(?!\d)", "疑似手机号"),
    (r"[\w.\-]+@(?!users\.noreply\.github)[\w\-]+\.[\w.]{2,}", "疑似邮箱"),
]

# 个人禁词文件（本机才有；公开仓库里不存在）
LOCAL_FORBIDDEN = "forbidden.local.txt"


def _root():
    import os
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_personal_patterns():
    """读本机的个人禁词表。

    文件不存在时返回空列表 —— 这是公开仓库 / CI 的正常状态。
    格式：一行一个正则，`#` 开头为注释，空行忽略。
    """
    import io
    import os
    path = os.path.join(_root(), "tests", LOCAL_FORBIDDEN)
    if not os.path.isfile(path):
        return []
    out = []
    try:
        with io.open(path, encoding="utf-8") as fh:
            for line in fh:
                term = line.strip()
                if not term or term.startswith("#"):
                    continue
                out.append((term, "个人禁词（本地）"))
    except OSError:
        return []
    return out


def _tracked_files(root):
    r = subprocess.run(["git", "ls-files"], cwd=str(root),
                       capture_output=True, encoding="utf-8",
                       errors="replace")
    if r.returncode != 0:
        pytest.skip("git 不可用，跳过内容扫描")
    return [f for f in (r.stdout or "").splitlines() if f.strip()]


def _scan(root, patterns):
    """返回命中列表。patterns 是 [(正则, 说明), ...]。"""
    files = [f for f in _tracked_files(root) if f != SELF]
    hits = []
    for rel in files:
        p = root / rel
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # 二进制/编码异常文件跳过（本项目不涉及）
        for idx, line in enumerate(text.splitlines(), 1):
            if any(rx.search(line) for rx in ALLOW_LINE_PATTERNS):
                continue
            for pat, desc in patterns:
                try:
                    m = re.search(pat, line)
                except re.error:
                    continue  # 本地禁词表里写错正则时跳过这一行，别让整条防线崩
                if m:
                    hits.append(f"{rel}:{idx}  [{desc}] {m.group(0)!r}")
                    break  # 同一行只报一次
    return hits


# =====================================================================
# 一、通用规则（公开仓库 / CI 里也会跑）
# =====================================================================
def test_no_generic_secrets_in_tracked_files(root):
    """被跟踪的文件里不得出现绝对用户路径 / API Key / 手机号 / 邮箱。"""
    hits = _scan(root, GENERIC)
    assert not hits, (
        "发现通用敏感信息（这些文件会被开源带走）:\n  "
        + "\n  ".join(hits[:40])
        + (f"\n  …还有 {len(hits) - 40} 处" if len(hits) > 40 else ""))


def test_no_absolute_user_paths_in_python_sources(root):
    """源码里不得硬编码本机绝对路径（应改用 __file__ / sys.prefix / 环境变量）。"""
    bad = []
    for rel in _tracked_files(root):
        if rel == SELF or not rel.endswith(".py"):
            continue
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for idx, line in enumerate(text.splitlines(), 1):
            if re.search(r"[A-Za-z]:\\\\?Users\\\\", line):
                bad.append(f"{rel}:{idx}  {line.strip()[:80]}")
    assert not bad, "源码里发现硬编码的本机路径:\n  " + "\n  ".join(bad[:20])


# =====================================================================
# 二、个人规则（只在有 forbidden.local.txt 的机器上跑）
# =====================================================================
def test_no_personal_terms_from_local_list(root):
    """本机个人禁词（学校名、课程名、用户名等）不得出现在被跟踪文件里。

    ★ 没有 `tests/forbidden.local.txt` 时自动 skip —— 公开仓库正是如此。
    """
    patterns = load_personal_patterns()
    if not patterns:
        pytest.skip(
            f"没有 tests/{LOCAL_FORBIDDEN} —— 公开仓库 / CI 的正常状态。\n"
            f"  想做个人脱敏检查：copy tests/{LOCAL_FORBIDDEN}.example "
            f"tests/{LOCAL_FORBIDDEN}，再填入你自己的敏感词。")

    hits = _scan(root, patterns)
    assert not hits, (
        f"发现 {len(hits)} 处个人敏感词（来自 tests/{LOCAL_FORBIDDEN}）:\n  "
        + "\n  ".join(hits[:40])
        + (f"\n  …还有 {len(hits) - 40} 处" if len(hits) > 40 else ""))


def test_local_forbidden_file_is_not_tracked(root):
    """★ `tests/forbidden.local.txt` 绝不能被 git 跟踪（否则等于公开禁词表）。"""
    r = subprocess.run(["git", "ls-files", "--", f"tests/{LOCAL_FORBIDDEN}"],
                       cwd=str(root), capture_output=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        pytest.skip("git 不可用")
    tracked = (r.stdout or "").strip()
    assert not tracked, (
        f"tests/{LOCAL_FORBIDDEN} 被 git 跟踪了！它含明文个人禁词，"
        f"必须加进 .gitignore")
