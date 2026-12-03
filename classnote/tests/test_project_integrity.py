# -*- coding: utf-8 -*-
"""
项目完整性测试：目录结构、.gitignore、架构约定、依赖清单。

这类测试保护的是"项目级别的不变量" —— 不是某个函数的输出，
而是"项目应该长成什么样"。它们能在重构、清理、改配置时发出警报。

对应手搓版 run_tests.py 的「4. 敏感文件必须被 gitignore」与
「6. 第二环零第三方依赖」。
"""
import ast
import glob
import os
import re
import sys

import pytest

# 应被忽略的敏感文件模式（防止 API Key 泄露）
SECRET_PATTERNS = [".env", "*.key", "secrets.*"]

# ★ 目录分层约定（2026-10-16 二次调整）
#   data/<课程>/notes/     ← 唯一留在 Obsidian 库里的东西（成品）
#   transcripts/<课程>/    ← 中间产物，搬出库
#   （原来的 data/<课程>/{audio,transcript}/ 已废弃）
NOTES_LAYER = "notes"
TRANSCRIPTS_DIR = "transcripts"



@pytest.fixture(scope="session")
def summarize_mod():
    """加载 summarize.py（本文件多处需要读 courses.yaml）。"""
    from conftest import load_module, SRC
    return load_module("summarize_integrity", SRC / "summarize.py")


@pytest.fixture(scope="session")
def data_dirs(summarize_mod, root):
    """data/ 下应存在的目录名集合。

    ★ 从 courses.yaml 的 `data_dir` 派生，而不是硬编码 ——
    这样以后把目录改成中文名（或再改名）都不需要改测试。
    """
    _, courses = summarize_mod.parse_courses_yaml(str(root / "courses.yaml"))
    # data_dir 省略时默认等于 id
    return {c.get("data_dir") or c["id"] for c in courses}


def _gitignore_lines(root):
    """读 .gitignore 的**有效规则行**（去注释与空行）。"""
    gi = root / ".gitignore"
    assert gi.is_file(), ".gitignore 不存在"
    with open(gi, encoding="utf-8") as f:
        return [l.strip() for l in f
                if l.strip() and not l.strip().startswith("#")]


# =====================================================================
# 安全回归
# =====================================================================
def _in_git_repo(root):
    """当前目录是否在一个 git 仓库里。

    ★ 为什么需要这个：
      模拟「全新 clone」时，把被跟踪的文件复制到一个普通目录
      里跑测试 —— 那里没有 .git，git 命令会报错。
      但那不代表测试失败，只是「没东西可查」。
    """
    import subprocess
    r = subprocess.run(["git", "rev-parse", "--git-dir"],
                       cwd=str(root), capture_output=True)
    return r.returncode == 0


def test_gitignore_covers_secrets(root):
    """.env 与密钥类文件必须在 .gitignore 中（防止 API Key 泄露）。

    为什么值得测：若哪天重构 .gitignore 把 .env 那行删了，
    API Key 就会进 Git 历史 —— 而这个错误是**不可逆**的。
    """
    joined = "\n".join(_gitignore_lines(root))
    for pat in SECRET_PATTERNS:
        assert pat in joined, f".gitignore 缺少 {pat}"


def test_gitignore_no_inline_comments(root):
    """★ .gitignore 不支持行尾注释 —— 实测踩过，会导致规则静默失效。

    曾出现 `output/    # 注释` 这种写法：整行被当作模式，
    导致 output/ 未被忽略、差点把 1.4MB 数据提交进去。
    """
    bad = []
    for i, line in enumerate(_gitignore_lines(root), 1):
        if re.search(r"\s#", line):
            bad.append(f"{line}")
    assert not bad, "发现行尾注释（会导致规则失效）: " + "; ".join(bad)


def test_output_dir_not_reintroduced(root):
    """`output/` 是已废弃的旧目录（内容已迁入 data/），不应再出现。

    历史：早期版本把结果写在 output/，后来改为 data/<课程>/。
    """
    out = root / "output"
    if not out.exists():
        return
    # 允许存在但必须为空（或仅 .gitkeep）
    files = [p for p in out.rglob("*")
             if p.is_file() and p.name != ".gitkeep"]
    assert not files, (
        f"output/ 里又出现了文件（应用 data/<课程>/）：{[str(f) for f in files[:3]]}")


# =====================================================================
# 目录结构
# =====================================================================
def test_data_dirs_structure(root, data_dirs):
    """本地 data/<课程>/notes/ 的结构约定。

    ★ 2026-10-20 政策变更：`data/` **整个不提交**。
      原因：目录名（data/<课程名>/）**本身就是一份课表** ——
      clone 下来光看目录名，就知道你修了哪些课。
      而目录是程序自动创建的，仓库里不需要留任何东西。

    所以本测试只校验**本机**目录结构是否与配置一致，
    没有 data/（刚 clone 下来的正常状态）就 skip。
    """
    data = root / "data"
    if not data.is_dir():
        pytest.skip(
            "没有 data/ —— 这是**刚 clone 下来的正常状态**。\n"
            "  目录会在第一次处理录音时自动创建。")

    # 忽略以 . 开头的（如 .obsidian —— 笔记软件建的库配置目录）
    actual = {p.name for p in data.iterdir()
              if p.is_dir() and not p.name.startswith(".")}
    assert actual == data_dirs, (
        f"课程目录与 courses.yaml 不符: 多了 {actual - data_dirs}，"
        f"少了 {data_dirs - actual}")

    for c in sorted(actual):
        p = data / c / NOTES_LAYER
        assert p.is_dir(), f"缺少目录 {c}/{NOTES_LAYER}"

    # data/ 下每个课程目录里只应有 notes/（中间产物在 transcripts/）
    for c in sorted(actual):
        subs = {p.name for p in (data / c).iterdir() if p.is_dir()}
        assert subs == {NOTES_LAYER}, (
            f"{c}/ 下只应有 {NOTES_LAYER}/，实际有 {subs}。"
            f"中间产物请放 {TRANSCRIPTS_DIR}/<课程>/")


def test_transcripts_live_outside_vault(root, data_dirs):
    """转写稿应在项目根的 transcripts/<课程>/ 下（不在 Obsidian 库里）。"""
    trans = root / TRANSCRIPTS_DIR
    if not trans.is_dir():
        pytest.skip(f"{TRANSCRIPTS_DIR}/ 尚未创建（首次使用时的正常状态）")
    actual = {p.name for p in trans.iterdir()
              if p.is_dir() and not p.name.startswith(".")}
    # 允许只建了部分课程目录，但不应出现 courses.yaml 之外的目录
    unknown = actual - data_dirs
    assert not unknown, f"{TRANSCRIPTS_DIR}/ 下有未知课程目录: {unknown}"


def test_whole_data_dir_is_ignored(root):
    """★ `data/` 整个目录必须被 git 忽略（不能只忽略文件）。

    为什么连目录都不留：
      目录名 data/<课程名>/ **本身就是一份课表**。
      clone 下来光看目录名就知道你修了哪些课。
      而目录是程序自动创建的，仓库里无需保留。

    判据：`git check-ignore` 的退出码（0 = 被忽略）。
    """
    import subprocess

    if not _in_git_repo(root):
        pytest.skip("不在 git 仓库里（模拟全新 clone 时的正常情况），跳过")

    probes = [
        "data/",
        "data/某门课/",
        "data/某门课/notes/x_笔记.md",
        "data/某门课/notes/.gitkeep",
    ]
    not_ignored = []
    for p in probes:
        r = subprocess.run(["git", "check-ignore", "-q", "--", p],
                           cwd=str(root), capture_output=True)
        if r.returncode != 0:
            not_ignored.append(p)
    assert not not_ignored, (
        f"以下路径未被忽略（会泄露课程目录结构）: {not_ignored}")

    # 而且确实没有任何 data/ 下的文件被跟踪
    r = subprocess.run(["git", "ls-files", "data/"],
                       cwd=str(root), capture_output=True,
                       encoding="utf-8", errors="replace")
    if r.returncode == 0:
        tracked = [l for l in (r.stdout or "").splitlines() if l.strip()]
        assert not tracked, f"data/ 下仍有被跟踪的文件: {tracked[:5]}"


def test_personal_data_is_not_committed(root):
    """约定（2026-10-20 起）：个人学习资料一律不提交。

    ★ 政策变更
    ------------------------------------------------------------------
    早期：`notes/` 里的笔记会提交（那时目标是"把笔记版本化"）。
    现在：为了把仓库开源，笔记改为**不提交** —— 笔记里含学校名、校区、
    老师、组员、课程安排等个人资料，不该进版本库，更不该进公开仓库。

    判据用 `git check-ignore` 的退出码（权威）：
      0 = 被忽略  1 = 未被忽略
    """
    import subprocess

    if not _in_git_repo(root):
        pytest.skip("不在 git 仓库里（模拟全新 clone 时的正常情况），跳过")

    def is_ignored(rel_path):
        """该路径是否会被 git 忽略（权威判据：check-ignore 的退出码）。"""
        r = subprocess.run(
            ["git", "check-ignore", "-q", "--", rel_path],
            cwd=str(root), capture_output=True)
        return r.returncode == 0

    # ---- 必须被忽略（个人资料）----
    must_ignore = [
        "data/某门课/notes/示例笔记.md",       # 个人课堂笔记
        "courses.yaml",                       # 个人课表
        "notes.md",                           # 个人开发日志
        "escalation-log.md",                  # 内部操作记录
        "prompts/courses/my-course.md",       # 从个人课堂提炼的课程包
        "transcripts/某门课/x.txt",
        "audio/某门课/x.m4a",
        ".env",
    ]
    wrongly_tracked = [p for p in must_ignore if not is_ignored(p)]
    assert not wrongly_tracked, (
        f"以下个人资料未被忽略，有泄露风险: {wrongly_tracked}")

    # ---- 必须**不**被忽略（要公开的模板）----
    must_track = [
        "courses.example.yaml",
        "prompts/courses/_template.md",
        "prompts/base.md",
        ".env.example",
    ]
    wrongly_ignored = [p for p in must_track if is_ignored(p)]
    assert not wrongly_ignored, (
        f"以下应公开的模板被误忽略: {wrongly_ignored}")


# =====================================================================
# 架构约定
# =====================================================================
def test_summarize_has_no_third_party_imports():
    """★ summarize.py 必须只用标准库（架构约定）。

    意义：用户只想"把已有逐字稿整理成笔记"时，不必安装
    faster-whisper / CUDA / PyAV —— 第二环是零依赖的。

    用 AST 而非文本搜索：文本搜索会被注释和字符串误导。
    """
    from conftest import SRC
    path = SRC / "summarize.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))

    std = set(sys.stdlib_module_names)
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                mods.add(a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            mods.add(node.module.split(".")[0])

    third = sorted(mods - std)
    assert not third, f"summarize.py 引入了第三方库: {third}"


def test_requirements_declares_key_packages(root):
    """requirements.txt 必须声明第一环的关键依赖，且版本固定。"""
    rq = root / "requirements.txt"
    assert rq.is_file(), "requirements.txt 不存在"
    content = rq.read_text(encoding="utf-8")

    for pkg in ("faster-whisper", "ctranslate2", "av", "numpy"):
        assert pkg in content, f"requirements.txt 缺少 {pkg}"

    assert re.search(r"faster-whisper==[\d.]+", content), \
        "faster-whisper 未固定版本（影响可复现性）"


def test_public_prompt_files_exist(root):
    """仓库里必须自带两个可用模板：base.md 与 courses/_template.md。

    ★ 原先这里断言「作者的 7 门课的课程包都必须存在」——
      但那些是作者自己的课程，不属于公开内容。
      公开仓库只保证两个模板存在；
      用户自己的课程包由 test_config 的契约测试校验。
    """
    assert (root / "prompts" / "base.md").is_file(), "缺少 prompts/base.md"

    tpl = root / "prompts" / "courses" / "_template.md"
    assert tpl.is_file(), "缺少 prompts/courses/_template.md"
    text = tpl.read_text(encoding="utf-8")
    assert "# 课程专属：" in text, "_template.md 缺少课程包标题格式"
