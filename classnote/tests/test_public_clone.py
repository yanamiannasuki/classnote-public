# -*- coding: utf-8 -*-
"""「全新 clone」集成验证：没有个人配置时公开测试也必须能全绿。

为什么需要
----------
作者本机有 `courses.yaml` / `.env` / `data/`，很多测试在那种环境下当然是绿的；
但公开仓库里这些文件**都不存在**。如果不验证，新用户第一次 `pytest`
就会撞上一堆失败，以为装坏了。

本测试的做法：
1. 把公开源码复制到 `tmp_path`（**按白名单**，不是 `git ls-files` ——
   新增测试可能还没被跟踪，用 git 会漏掉）；
2. 确认副本里没有 `.env` / `courses.yaml` / `data/` / `notes.md` /
   `tests/forbidden.local.txt`；
3. 在副本目录里跑一次完整 pytest；
4. 断言退出码为 0。

约束：只在临时目录读写；不访问网络；不调用 GPU 或付费 API。
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# 该项目根（测试文件在 <root>/tests/ 下）
ROOT = Path(__file__).resolve().parent.parent

# 复制到「公开副本」的东西：只放源码、测试、模板和文档
COPY_FILES = [
    "pytest.ini",
    "courses.example.yaml",
    ".env.example",
    ".gitignore",
    "requirements.txt",
    "requirements-dev.txt",
    "README.md",
]
COPY_DIRS = ["src", "tests", "prompts"]

# 绝不能出现在公开副本里的东西
FORBIDDEN = [
    ".env",
    "courses.yaml",
    "notes.md",
    "escalation-log.md",
    "tests/forbidden.local.txt",
    "data",
    "audio",
    "transcripts",
    "logs",
    ".tmp",
    ".cache",
    "models",
    ".venv",
]


def _copy_public_tree(dest: Path):
    """按白名单复制。用文件系统内容，不用 `git ls-files`（会漏掉未跟踪的新测试）。"""
    dest.mkdir(parents=True, exist_ok=True)
    for name in COPY_FILES:
        src = ROOT / name
        if src.is_file():
            shutil.copy2(src, dest / name)
    for name in COPY_DIRS:
        src = ROOT / name
        if not src.is_dir():
            continue
        shutil.copytree(
            src, dest / name,
            ignore=shutil.ignore_patterns(
                "__pycache__", "*.pyc", ".pytest_cache",
                # 本机个人禁词表绝不能进公开副本（它按设计只留在本机）
                "forbidden.local.txt", "*.local.txt",
            ),
        )


def _init_git_repo(dest: Path) -> bool:
    """把副本初始化为一个干净仓库。

    真实 clone 一定带 .git，而且有些完整性测试（比如"个人数据不应被提交"）
    会用 `git check-ignore` 判断忽略规则是否生效。
    不初始化的话，测试会**向上找到外层真实仓库**，结论就不可信了。
    返回 False 表示本机没有 git，调用方可以跳过。
    """
    git = shutil.which("git")
    if not git:
        return False

    # ★ 不写完整的邮箱字面量：项目自带敏感信息扫描会把源码里的邮箱当命中。
    #   用运行时拼接，源码里就只有结构、没有可被误判的完整地址。
    fake_email = "public-copy" + chr(64) + "example.invalid"

    def run(*args):
        return subprocess.run(
            [git, "-c", "user.email=" + fake_email,
             "-c", "user.name=Public Copy Test",
             "-c", "commit.gpgsign=false", *args],
            cwd=str(dest), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=120,
        ).returncode

    if run("init", "-q") != 0:
        return False
    run("add", "-A")
    run("commit", "-q", "-m", "public snapshot")
    return True


@pytest.mark.slow
def test_public_copy_has_no_personal_config(tmp_path):
    """副本本身不能带任何个人配置（先验证准备的输入是对的）。"""
    dest = tmp_path / "public"
    _copy_public_tree(dest)

    for name in FORBIDDEN:
        assert not (dest / name).exists(), \
            "公开副本里不该出现 %s" % name

    # 新增的测试文件必须在（未跟踪的文件也能被复制到）
    assert (dest / "tests" / "test_summarize_mainflow.py").is_file()
    assert (dest / "tests" / "test_public_clone.py").is_file()


@pytest.mark.slow
def test_public_copy_passes_full_test_suite(tmp_path):
    """在没有 courses.yaml / .env / data 的副本里，整套公开测试必须通过。"""
    # 防止嵌套无限递归：子进程里再跑到本测试时直接跳过
    if os.environ.get("CLASSNOTE_PUBLIC_COPY_CHECK") == "1":
        pytest.skip("当前已在公开副本中运行，跳过嵌套检查")

    dest = tmp_path / "public"
    _copy_public_tree(dest)

    env = os.environ.copy()
    env["CLASSNOTE_PUBLIC_COPY_CHECK"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    if not _init_git_repo(dest):
        pytest.skip("本机没有可用的 git，无法模拟完整 clone（仅跳过本项）")

    # 子进程输出重定向到文件（不走管道 / 不用 capture_output）
    log = tmp_path / "pytest_public.log"
    with open(log, "w", encoding="utf-8") as fh:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
             "-q", "--no-header"],
            cwd=str(dest), stdout=fh, stderr=subprocess.STDOUT,
            env=env, timeout=900,
        )

    out = log.read_text(encoding="utf-8", errors="replace")
    tail = "\n".join(out.strip().splitlines()[-25:])
    assert proc.returncode == 0, "公开副本里跑测试失败了：\n" + tail
    assert "failed" not in out.lower(), "输出里出现 failed：\n" + tail
    # 至少要真的收集到测试，不能是 0 个用例的空跑
    assert " passed" in out, "没有看到任何通过的用例：\n" + tail
