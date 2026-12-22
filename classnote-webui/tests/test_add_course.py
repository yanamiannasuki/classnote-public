# -*- coding: utf-8 -*-
"""`add_course` 的原子性、校验与回滚测试（DATA-02）。

要防的事故
----------
1. **半成品**：建完目录、写完提示词，最后写 YAML 失败 —— 留下孤儿目录和提示词。
2. **损坏配置**：值里有 `: `、`#`、引号时直接拼进 YAML，把整份配置毁掉。
   配置一坏，所有课程都读不出来。
3. **误删用户数据**：回滚逻辑写得太狠，把用户已有的目录一起删了。
4. **并发写坏**：两个请求同时改配置，互相覆盖。

测试全部在 tmp_path 里做，不碰真实课程数据。
"""
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

CLASSNOTE = Path(__file__).resolve().parent.parent.parent / "classnote"


BASE_YAML = """\
defaults:
  language: zh

courses:

  - id: existing
    data_dir: 已有课
    name: 已有课
    category: school
    prompt: prompts/courses/existing.md
    language: zh

  # ============ 校外 / 课外班课程 ============
"""

TEMPLATE = "# 课程提示词：<在这里填课程名>\n\n这是占位正文。\n"


def assert_gone(path, timeout=3.0):
    """断言路径**最终**不存在。

    ★ 为什么要轮询而不是立刻断言：Windows 上删除/收尾有延迟
      （杀毒扫描、索引器、上一轮删除的收尾）。
      轮询只是容忍这种延迟，不会掩盖"真的没删"——超时后照样失败。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not path.exists():
            return
        time.sleep(0.02)
    assert not path.exists(), "仍然存在（回滚没清掉）：%s" % path


@pytest.fixture
def project(tmp_path, server):
    """一个最小的临时项目根。"""
    root = tmp_path / "proj"
    (root / "data").mkdir(parents=True)
    (root / "prompts" / "courses").mkdir(parents=True)
    (root / "prompts" / "courses" / "_template.md").write_text(
        TEMPLATE, encoding="utf-8")
    (root / "courses.yaml").write_text(BASE_YAML, encoding="utf-8")
    return root


def read_yaml(root):
    return (root / "courses.yaml").read_text(encoding="utf-8")


def parse(root, server):
    return server._parse_courses(str(root))


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------

def test_add_course_creates_everything(project, server):
    info = server.add_course(str(project), "new-course", "新课程", "新课程")

    assert info["id"] == "new-course"
    assert info["dataDir"] == "新课程"

    for sub in ("data/新课程/notes", "transcripts/新课程", "audio/新课程"):
        assert (project / sub).is_dir(), "缺少目录 %s" % sub

    prompt = project / "prompts" / "courses" / "new-course.md"
    assert prompt.is_file()
    assert "新课程" in prompt.read_text(encoding="utf-8"), "模板占位符没被替换"

    _defaults, courses = parse(project, server)
    ids = [c["id"] for c in courses]
    assert "new-course" in ids
    assert "existing" in ids, "已有课程不能被弄丢"


def test_new_course_lands_before_outside_marker(project, server):
    """校内课要插在「校外课程」分隔线之前，保持分块整齐。"""
    server.add_course(str(project), "new-course", "新课程", "新课程")
    text = read_yaml(project)

    marker = "  # ============ 校外 / 课外班课程 ============"
    assert text.index("new-course") < text.index(marker)


def test_add_outside_course_appends_at_end(project, server):
    server.add_course(str(project), "outside-course", "校外课", "校外课",
                      category="outside")
    _defaults, courses = parse(project, server)
    assert courses[-1]["id"] == "outside-course"


# ---------------------------------------------------------------------------
# 校验：id / 数据目录 / 冲突
# ---------------------------------------------------------------------------

def test_duplicate_id_rejected_and_nothing_changes(project, server):
    before = read_yaml(project)
    with pytest.raises(ValueError, match="已存在"):
        server.add_course(str(project), "existing", "别的名字", "别的目录")
    assert read_yaml(project) == before, "被拒绝的请求不该改配置"
    assert not (project / "data" / "别的目录").exists()


def test_duplicate_data_dir_rejected(project, server):
    """不同 id 不能共用同一个数据目录（会混在一起）。"""
    before = read_yaml(project)
    with pytest.raises(ValueError, match="已被课程"):
        server.add_course(str(project), "another", "另一门", "已有课")
    assert read_yaml(project) == before


@pytest.mark.parametrize("bad_dir", [
    ".", "..", "a/b", "a\\b", "aux", "CON", "com1", "名字.",
    "带\x00控制符", "x" * 41, "有:冒号", "有*星号",
])
def test_invalid_data_dir_rejected(project, server, bad_dir):
    before = read_yaml(project)
    with pytest.raises(ValueError):
        server.add_course(str(project), "bad-dir", "名字", bad_dir)
    assert read_yaml(project) == before


@pytest.mark.parametrize("given,expected", [
    ("  名字  ", "名字"),      # 首尾空白被规范化掉（不是拒绝）
    ("名字 ", "名字"),
])
def test_data_dir_whitespace_is_normalized(project, server, given, expected):
    """首尾空白做**规范化**而不是拒绝 —— 用户手滑多敲个空格不该被判错。

    （末尾的"点"则必须拒绝：Windows 会静默去掉它，导致路径和预期不一致。）
    """
    info = server.add_course(str(project), "ws-course", "空白课", given)
    assert info["dataDir"] == expected
    assert (project / "data" / expected / "notes").is_dir()


def test_empty_data_dir_falls_back_to_name(project, server):
    """不传 data_dir 时用课程名 —— 这是有意的默认行为，不是错误。"""
    info = server.add_course(str(project), "fallback", "回退课", "")
    assert info["dataDir"] == "回退课"
    assert (project / "data" / "回退课" / "notes").is_dir()


@pytest.mark.parametrize("bad_id", ["", "Uppercase", "1start", "has space",
                                    "has_underscore", "x", "a" * 32])
def test_invalid_id_rejected(project, server, bad_id):
    with pytest.raises(ValueError):
        server.add_course(str(project), bad_id, "名字", "目录")


def test_existing_dirs_must_be_empty(project, server):
    """磁盘上已有同名且非空的目录 → 拒绝（避免把两门课的笔记混在一起）。"""
    notes = project / "data" / "占用的课" / "notes"
    notes.mkdir(parents=True)
    (notes / "旧笔记.md").write_text("x", encoding="utf-8")

    before = read_yaml(project)
    with pytest.raises(ValueError, match="不为空"):
        server.add_course(str(project), "occupy", "占用课", "占用的课")
    assert read_yaml(project) == before
    assert (notes / "旧笔记.md").is_file(), "绝不能删用户已有的笔记"


# ---------------------------------------------------------------------------
# YAML 转义：特殊字符不能毁掉配置
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "高数: 第二册",              # 含 ": "
    "第#3讲 记录",               # 含 #
    "- 实验课",                   # 以 - 开头
    "Tom's 物理课",               # 含单引号
    '带"双引号"的课',              # 含双引号
    "含 [方括号] 的课",            # 像行内列表
    "12345",                      # 纯数字
    "yes",                        # YAML 布尔字面量
])
def test_name_with_special_chars_round_trips(project, server, name):
    server.add_course(str(project), "special", name, "特殊课")

    _defaults, courses = parse(project, server)
    found = [c for c in courses if c["id"] == "special"]
    assert len(found) == 1, "配置被特殊字符弄坏了：%r" % read_yaml(project)
    assert found[0]["name"] == name, "读回的课程名和写入的不一致"
    # 原有课程也要还在
    assert any(c["id"] == "existing" for c in courses)


def test_name_with_newline_rejected(project, server):
    before = read_yaml(project)
    with pytest.raises(ValueError):
        server.add_course(str(project), "nl", "第一行\n第二行", "换行课")
    assert read_yaml(project) == before


# ---------------------------------------------------------------------------
# 失败回滚：只回滚本次新建的，且不误删已有内容
# ---------------------------------------------------------------------------

def test_failure_rolls_back_created_stuff(project, server, monkeypatch):
    """写 YAML 那一步失败 → 目录和提示词都要被清掉，配置保持不变。"""
    before = read_yaml(project)

    def boom(*a, **k):
        raise OSError("模拟磁盘写失败")

    monkeypatch.setattr(server, "atomic_write_text", boom)

    with pytest.raises(OSError):
        server.add_course(str(project), "will-fail", "要失败的课", "要失败的课")

    assert read_yaml(project) == before
    assert_gone(project / "data" / "要失败的课")
    assert_gone(project / "transcripts" / "要失败的课")
    assert_gone(project / "audio" / "要失败的课")
    assert_gone(project / "prompts" / "courses" / "will-fail.md")


def test_rollback_survives_transient_windows_locks(project, server, monkeypatch):
    """回滚必须扛得住 Windows 上**瞬时**的文件占用（WinError 32 / 5）。

    真实场景：提示词文件刚写完，杀毒软件正在扫描；或索引器刚打开过目录，
    `os.unlink` / `os.rmdir` 会短暂抛 PermissionError。

    旧实现 `except OSError: pass` —— **一次失败就永远放弃**，回滚不干净。
    这个 bug 在快机器上碰巧躲过，在慢磁盘 + 实时杀毒的环境下稳定复现
    （复查时就是这么暴露的：本机全绿、对方全红）。
    """
    import os as os_module

    before = read_yaml(project)
    monkeypatch.setattr(server, "atomic_write_text",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("模拟写失败")))

    real_unlink = os_module.unlink
    real_rmdir = os_module.rmdir
    # 前 3 次删除操作"被占用"，之后恢复正常
    remaining = {"n": 3}

    def flaky(fn):
        def wrapper(path, *a, **k):
            if remaining["n"] > 0:
                remaining["n"] -= 1
                raise PermissionError(13, "模拟共享冲突（WinError 32）", str(path))
            return fn(path, *a, **k)
        return wrapper

    with monkeypatch.context() as scoped:
        scoped.setattr(os_module, "unlink", flaky(real_unlink))
        scoped.setattr(os_module, "rmdir", flaky(real_rmdir))

        with pytest.raises(OSError):
            server.add_course(str(project), "locky", "被占用的课", "被占用的课")

    assert remaining["n"] == 0, "测试没真正制造出瞬时失败"
    assert read_yaml(project) == before
    assert_gone(project / "data" / "被占用的课")
    assert_gone(project / "transcripts" / "被占用的课")
    assert_gone(project / "audio" / "被占用的课")
    assert_gone(project / "prompts" / "courses" / "locky.md")


def test_rollback_reports_leftovers_instead_of_silently_failing(
        project, server, monkeypatch):
    """重试用尽仍清不掉时，必须把残留**报出来**，不能静默。

    （上一次踩的坑就是静默：测试只看"断言失败"，代码里却什么都没说。）
    """
    import os as os_module

    monkeypatch.setattr(server, "atomic_write_text",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("模拟写失败")))
    # 让删除永远失败
    monkeypatch.setattr(os_module, "unlink",
                        lambda *a, **k: (_ for _ in ()).throw(
                            PermissionError(13, "永远占用")))
    monkeypatch.setattr(os_module, "rmdir",
                        lambda *a, **k: (_ for _ in ()).throw(
                            PermissionError(13, "永远占用")))
    # 缩短预算，别让测试真的等 1.8 秒
    monkeypatch.setattr(server, "ROLLBACK_RETRIES", 2)
    monkeypatch.setattr(server, "ROLLBACK_RETRY_DELAY", 0.0)

    notes = []
    with pytest.raises(OSError) as excinfo:
        server.add_course(str(project), "stuck", "清不掉的课", "清不掉的课")
    notes = getattr(excinfo.value, "__notes__", [])

    assert any("回滚未能清理干净" in n for n in notes), \
        "残留没有报出来：notes=%r" % (notes,)


def test_rollback_keeps_preexisting_empty_dirs(project, server, monkeypatch):
    """回滚只能删**自己新建**的目录；用户已有的空目录不能碰。"""
    preexisting = project / "data" / "要失败的课" / "notes"
    preexisting.mkdir(parents=True)

    def boom(*a, **k):
        raise OSError("模拟失败")

    monkeypatch.setattr(server, "atomic_write_text", boom)

    with pytest.raises(OSError):
        server.add_course(str(project), "will-fail", "要失败的课", "要失败的课")

    assert preexisting.is_dir(), "用户预先建好的目录不该被删掉"


def test_rollback_does_not_delete_modified_file(project, server, monkeypatch):
    """提示词文件如果在失败前被人改过，回滚就不能删（内容不一致即跳过）。"""
    before = read_yaml(project)
    real_write = server.atomic_write_text
    prompt_path = project / "prompts" / "courses" / "race.md"

    def tamper_then_fail(path, text):
        # 模拟：提示词刚写完就被别的东西改了
        prompt_path.write_text("被别人改过了", encoding="utf-8")
        raise OSError("模拟失败")

    monkeypatch.setattr(server, "atomic_write_text", tamper_then_fail)

    with pytest.raises(OSError):
        server.add_course(str(project), "race", "竞态课", "竞态课")

    assert read_yaml(project) == before
    assert prompt_path.is_file(), "内容已被改动，回滚不该删它"


# ---------------------------------------------------------------------------
# 并发
# ---------------------------------------------------------------------------

def test_concurrent_same_id_only_one_wins(project, server):
    """两个线程同时建同一个 id：必须一个成功、一个报错，配置不能坏。"""
    results = []

    def worker():
        try:
            server.add_course(str(project), "race-course", "竞态课", "竞态课")
            results.append("ok")
        except ValueError as exc:
            results.append("rejected: %s" % exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == sorted(["ok"] + [r for r in results if r.startswith("rejected")])
    assert results.count("ok") == 1, "只应有一个成功：%r" % results

    _defaults, courses = parse(project, server)
    ids = [c["id"] for c in courses]
    assert ids.count("race-course") == 1, "配置里出现了重复条目：%r" % ids


# ---------------------------------------------------------------------------
# 提示词写入：同目录临时文件 + 原子发布（2026-12-22 审查修复）
# ---------------------------------------------------------------------------

def _prompt_temp_files(project):
    return sorted(p.name for p in (project / "prompts" / "courses").glob(".prompt-*"))


def test_prompt_write_failure_leaves_no_fragment_and_retry_works(project, server,
                                                                 monkeypatch):
    """提示词写到一半失败：不留半截文件、不留临时文件、配置不变、回滚干净、重试成功。"""
    before = read_yaml(project)
    prompts_dir = project / "prompts" / "courses"

    real_mkstemp = server.tempfile.mkstemp
    real_fdopen = server.os.fdopen
    prompt_fds = []

    def tracked_mkstemp(*a, **k):
        fd, path = real_mkstemp(*a, **k)
        if k.get("prefix") == ".prompt-":
            prompt_fds.append(fd)
        return fd, path

    def failing_fdopen(fd, *a, **k):
        real_file = real_fdopen(fd, *a, **k)
        if fd not in prompt_fds:
            return real_file

        class _HalfWriter:
            """写 10 个字符后模拟磁盘写满（fd 由真实文件持有，__exit__ 负责关闭）。"""
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                real_file.close()
                return False

            def write(self, s):
                real_file.write(s[:10])
                real_file.flush()
                raise OSError(28, "模拟磁盘写满")

            def flush(self):
                pass

            def fileno(self):
                return real_file.fileno()

        return _HalfWriter()

    with monkeypatch.context() as scoped:
        scoped.setattr(server.tempfile, "mkstemp", tracked_mkstemp)
        scoped.setattr(server.os, "fdopen", failing_fdopen)
        with pytest.raises(OSError):
            server.add_course(str(project), "halfway", "写一半的课", "写一半的课")

    assert prompt_fds, "测试没走到提示词写入路径"
    assert read_yaml(project) == before, "写失败时配置不能变"
    assert not (prompts_dir / "halfway.md").exists(), "不能留下半截提示词"
    assert _prompt_temp_files(project) == [], "临时文件必须清理干净"
    for sub in ("data/写一半的课", "transcripts/写一半的课", "audio/写一半的课"):
        assert_gone(project / sub)

    # 失败后重试必须成功（不会被残片/"提示词文件已存在"挡住）
    info = server.add_course(str(project), "halfway", "写一半的课", "写一半的课")
    assert info["id"] == "halfway"
    prompt = prompts_dir / "halfway.md"
    assert prompt.is_file()
    template = (prompts_dir / "_template.md").read_text(encoding="utf-8")
    assert prompt.read_text(encoding="utf-8") == template.replace("<在这里填课程名>", "写一半的课")
    assert _prompt_temp_files(project) == []
    _defaults, courses = parse(project, server)
    assert "halfway" in [c["id"] for c in courses]


def test_prompt_replace_failure_rolls_back_and_retry_works(project, server,
                                                           monkeypatch):
    """临时文件写好但最终发布（rename/link）失败：提示词/临时文件都不留，重试成功。"""
    before = read_yaml(project)
    prompts_dir = project / "prompts" / "courses"
    target = os.path.normcase(os.path.abspath(str(prompts_dir / "replacefail.md")))
    op_name = "rename" if os.name == "nt" else "link"
    real_op = getattr(os, op_name)

    def failing_op(src, dst, *a, **k):
        if os.path.normcase(os.path.abspath(str(dst))) == target:
            raise PermissionError(13, "模拟发布失败", str(dst))
        return real_op(src, dst, *a, **k)

    monkeypatch.setattr(server, "ATOMIC_WRITE_RETRY_DELAY", 0.0)   # 不真的等重试退避
    with monkeypatch.context() as scoped:
        scoped.setattr(server.os, op_name, failing_op)
        with pytest.raises(OSError):
            server.add_course(str(project), "replacefail", "替换失败的课", "替换失败的课")

    assert read_yaml(project) == before
    assert not (prompts_dir / "replacefail.md").exists()
    assert _prompt_temp_files(project) == [], "发布失败后临时文件要清掉"
    for sub in ("data/替换失败的课", "transcripts/替换失败的课", "audio/替换失败的课"):
        assert_gone(project / sub)

    info = server.add_course(str(project), "replacefail", "替换失败的课", "替换失败的课")
    assert info["id"] == "replacefail"
    assert (prompts_dir / "replacefail.md").is_file()
    assert _prompt_temp_files(project) == []


def test_existing_prompt_is_never_overwritten(project, server):
    """已有同名提示词：预检拒绝且内容/配置/目录不变；发布函数在竞态下也不覆盖。"""
    before = read_yaml(project)
    prompts_dir = project / "prompts" / "courses"
    taken = prompts_dir / "taken.md"
    user_text = "# 用户自己写的提示词\n\n不要覆盖我。\n"
    taken.write_text(user_text, encoding="utf-8")

    with pytest.raises(ValueError, match="提示词文件已存在"):
        server.add_course(str(project), "taken", "占用的课", "占用的课")

    assert taken.read_text(encoding="utf-8") == user_text
    assert read_yaml(project) == before
    for sub in ("data/占用的课", "transcripts/占用的课", "audio/占用的课"):
        assert not (project / sub).exists(), "预检失败时不能建目录：%s" % sub
    assert _prompt_temp_files(project) == []

    # 已有同名文件时，发布函数自身也拒绝（不依赖调用方的预检）
    with pytest.raises(ValueError, match="提示词文件已存在"):
        server._publish_prompt_file(str(taken), "prompts/courses/taken.md", "覆盖内容\n")
    assert taken.read_text(encoding="utf-8") == user_text
    assert _prompt_temp_files(project) == []


def test_prompt_publish_race_does_not_overwrite(project, server, monkeypatch):
    """真实竞态窗口：预检通过后、发布前目标文件被创建 → 必须失败，不能覆盖用户文件。"""
    before = read_yaml(project)
    prompts_dir = project / "prompts" / "courses"
    target = prompts_dir / "race2.md"
    op_name = "rename" if os.name == "nt" else "link"
    real_op = getattr(os, op_name)
    key = os.path.normcase(os.path.abspath(str(target)))
    injected = {"n": 0}

    def racing(src, dst, *a, **k):
        if os.path.normcase(os.path.abspath(str(dst))) == key and injected["n"] == 0:
            injected["n"] += 1
            Path(dst).write_text("# 用户提示词（竞态注入）\n", encoding="utf-8")
        return real_op(src, dst, *a, **k)

    with monkeypatch.context() as scoped:
        scoped.setattr(server.os, op_name, racing)
        with pytest.raises(ValueError, match="提示词文件已存在"):
            server.add_course(str(project), "race2", "竞态课", "竞态课")

    assert injected["n"] == 1, "测试没有命中发布竞态窗口"
    assert target.read_text(encoding="utf-8") == "# 用户提示词（竞态注入）\n", \
        "用户提示词被原子发布覆盖了"
    assert read_yaml(project) == before
    for sub in ("data/竞态课", "transcripts/竞态课", "audio/竞态课"):
        assert not (project / sub).exists()
    assert _prompt_temp_files(project) == [], "竞态失败后临时文件要清理"


def test_prompt_transient_publish_failure_is_retried(project, server, monkeypatch):
    """发布遇到 Windows 瞬时占用（杀软/索引器）：退避重试后成功，不再一次就失败。"""
    prompts_dir = project / "prompts" / "courses"
    target = prompts_dir / "retry2.md"
    op_name = "rename" if os.name == "nt" else "link"
    real_op = getattr(os, op_name)
    key = os.path.normcase(os.path.abspath(str(target)))
    calls = {"n": 0}

    def flaky(src, dst, *a, **k):
        if os.path.normcase(os.path.abspath(str(dst))) == key:
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError(13, "模拟瞬时占用（WinError 32）", str(dst))
        return real_op(src, dst, *a, **k)

    monkeypatch.setattr(server, "ATOMIC_WRITE_RETRY_DELAY", 0.0)
    with monkeypatch.context() as scoped:
        scoped.setattr(server.os, op_name, flaky)
        info = server.add_course(str(project), "retry2", "重试课", "重试课")

    assert info["id"] == "retry2"
    assert calls["n"] == 3, "瞬时占用应重试到第 3 次成功，实际尝试 %d 次" % calls["n"]
    assert target.is_file() and "重试课" in target.read_text(encoding="utf-8")
    assert _prompt_temp_files(project) == []


def test_prompt_fsync_failure_rolls_back(project, server, monkeypatch):
    """fsync 失败不能被静默吞掉：回滚干净、配置不变，重试成功。"""
    before = read_yaml(project)
    prompts_dir = project / "prompts" / "courses"

    def boom(fd):
        raise OSError(5, "模拟 fsync EIO")

    with monkeypatch.context() as scoped:
        scoped.setattr(server.os, "fsync", boom)
        with pytest.raises(OSError):
            server.add_course(str(project), "fsyncfail", "同步失败的课", "同步失败的课")

    assert read_yaml(project) == before
    assert not (prompts_dir / "fsyncfail.md").exists()
    assert _prompt_temp_files(project) == []
    for sub in ("data/同步失败的课", "transcripts/同步失败的课", "audio/同步失败的课"):
        assert not (project / sub).exists()
    info = server.add_course(str(project), "fsyncfail", "同步失败的课", "同步失败的课")
    assert info["id"] == "fsyncfail"
    assert (prompts_dir / "fsyncfail.md").is_file()


def test_makedirs_partial_failure_rolls_back_parent_dirs(project, server, monkeypatch):
    """建目录时外层成功、内层失败：已建的父目录也必须回滚（旧实现会留空壳）。"""
    before = read_yaml(project)
    real_makedirs = os.makedirs
    target_notes = os.path.normcase(
        os.path.abspath(str(project / "data" / "半成品课" / "notes")))
    injected = {"n": 0}

    def half_boom(path, *a, **k):
        if (os.path.normcase(os.path.abspath(str(path))) == target_notes
                and injected["n"] == 0):
            injected["n"] += 1
            real_makedirs(os.path.dirname(str(path)), exist_ok=True)  # 外层先建好
            raise OSError(28, "模拟内层创建失败")
        return real_makedirs(path, *a, **k)

    with monkeypatch.context() as scoped:
        scoped.setattr(server.os, "makedirs", half_boom)
        with pytest.raises(OSError):
            server.add_course(str(project), "halfmade", "半成品课", "半成品课")

    assert injected["n"] == 1, "测试没有命中内层目录创建"
    assert read_yaml(project) == before
    assert not (project / "data" / "半成品课").exists(), "已建的父目录空壳没有回滚"
    assert not (project / "prompts" / "courses" / "halfmade.md").exists()
    assert _prompt_temp_files(project) == []

    info = server.add_course(str(project), "halfmade", "半成品课", "半成品课")
    assert info["id"] == "halfmade"
    assert (project / "data" / "半成品课" / "notes").is_dir()



# ---------------------------------------------------------------------------
# 写入目录经过符号链接 / NTFS Junction：拒绝，不往项目外写（2026-12-22 加固）
# ---------------------------------------------------------------------------

def _make_junction(link, target):
    os.makedirs(os.path.dirname(os.path.abspath(str(link))), exist_ok=True)
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       capture_output=True)
    return r.returncode == 0


def _remove_junction(link):
    if os.path.isdir(str(link)):
        subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True)


def _junction_project(tmp_path, sub):
    """建一个最小项目，并把 `<sub>` 设为指向项目外的 Junction。"""
    root = tmp_path / "jproj"
    (root / "data").mkdir(parents=True)
    (root / "prompts" / "courses").mkdir(parents=True)
    (root / "src").mkdir()
    src = CLASSNOTE / "src" / "summarize.py"
    if src.is_file():
        shutil.copy2(str(src), str(root / "src" / "summarize.py"))
    (root / "prompts" / "courses" / "_template.md").write_text(TEMPLATE, encoding="utf-8")
    (root / "courses.yaml").write_text(BASE_YAML, encoding="utf-8")

    outside = tmp_path / ("outside_" + sub.replace("/", "_"))
    outside.mkdir()
    if sub == "prompts/courses":
        # 模板挪到"项目外"，让 junction 下的 prompts/courses 看起来是完整的
        (outside / "_template.md").write_text(TEMPLATE, encoding="utf-8")
        shutil.rmtree(str(root / "prompts" / "courses"))
    elif (root / sub).is_dir():
        os.rmdir(str(root / sub))          # 空目录（data）先让位给 Junction
    link = root / sub
    ok = _make_junction(link, outside)
    return root, outside, link, ok


@pytest.mark.parametrize("sub", ["audio", "transcripts", "data", "prompts/courses"])
def test_add_course_rejects_junction_write_dirs(tmp_path, server, sub):
    """data / transcripts / audio / prompts 任一层是 Junction：拒绝创建，项目外不落东西。"""
    root, outside, link, ok = _junction_project(tmp_path, sub)
    try:
        if not ok:
            pytest.skip("本环境不能创建 NTFS Junction")
        before = read_yaml(root)
        with pytest.raises(ValueError, match="符号链接或目录联接"):
            server.add_course(str(root), "junc", "链接课", "链接课")
        assert read_yaml(root) == before, "配置不能变"
        assert not (outside / "junc.md").exists(), "提示词不能写到项目外"
        assert not (outside / "链接课").exists(), "目录不能建到项目外"
        assert not (root / "data" / "链接课").exists()
        assert not (root / "audio" / "链接课").exists()
        assert not (root / "transcripts" / "链接课").exists()
        assert not list(outside.glob(".prompt-*")), "项目外不能留临时文件"
    finally:
        _remove_junction(link)


def test_add_course_recovers_after_junction_removed(tmp_path, server):
    """去掉 Junction 后可以正常创建（拒绝没有留下任何残留/配置改动）。"""
    root, outside, link, ok = _junction_project(tmp_path, "audio")
    try:
        if not ok:
            pytest.skip("本环境不能创建 NTFS Junction")
        with pytest.raises(ValueError, match="符号链接或目录联接"):
            server.add_course(str(root), "junc", "链接课", "链接课")
    finally:
        _remove_junction(link)
    info = server.add_course(str(root), "junc", "链接课", "链接课")
    assert info["id"] == "junc"
    assert (root / "audio" / "链接课").is_dir()
    assert (root / "prompts" / "courses" / "junc.md").is_file()
    _defaults, courses = parse(root, server)
    assert "junc" in [c["id"] for c in courses]
    assert not (outside / "链接课").exists()
